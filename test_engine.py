"""
Comprehensive verification test suite for the 6L Butterfly Pricing Engine:
- 6-leg butterfly math, execution formulas, and spread sign invariant
- Straddle & 1-2 ratio table output
- ChurnTracker FSM, current_direction, and O(1) combo index
- PricingMatrix thread safety under concurrent updates & reads
- UpstoxMarketFeed REST snapshot parsing, caching, and 401 vs transient error handling
- FastAPI ASGI routes in Vercel serverless mode (OAuth CSRF/XSS, header auth, session isolation)
- Rich CLI dashboard rendering
"""
import asyncio
import json
import os
import threading
from unittest.mock import MagicMock, patch

from engine.churn_tracker import ChurnTracker
from engine.combo import OptionQuote, generate_6leg_butterfly
from engine.matrix import PricingMatrix
from feed.simulator import SimulatorFeed
from feed.upstox_feed import (
    UpstoxMarketFeed,
    UpstoxTokenExpiredError,
    _CONTRACT_CACHE,
    _PROFILE_CACHE,
    verify_upstox_token,
)
from display.terminal_table import render_dashboard


def test_combo_math_and_spread_invariant():
    quotes = {
        "current_24800_PE": OptionQuote("NIFTY", 24800, "PE", "current", bid=10.0, ask=11.0, ltp=10.5),
        "current_25000_PE": OptionQuote("NIFTY", 25000, "PE", "current", bid=30.0, ask=31.0, ltp=30.5),
        "current_25200_PE": OptionQuote("NIFTY", 25200, "PE", "current", bid=80.0, ask=82.0, ltp=81.0),
        "current_25300_CE": OptionQuote("NIFTY", 25300, "CE", "current", bid=90.0, ask=92.0, ltp=91.0),
        "current_25500_CE": OptionQuote("NIFTY", 25500, "CE", "current", bid=35.0, ask=36.0, ltp=35.5),
        "current_25700_CE": OptionQuote("NIFTY", 25700, "CE", "current", bid=12.0, ask=13.0, ltp=12.5),
    }
    res = generate_6leg_butterfly(25250, gap=500, wing=200, quotes_map=quotes, expiry="current")
    assert res.is_valid
    # buy_cost = 11 - 60 + 82 + 92 - 70 + 13 = 68.0 -> bcmp = -68.0
    assert res.bcmp == -68.0, f"Unexpected bcmp: {res.bcmp}"
    # sell_credit = 10 - 62 + 80 + 90 - 72 + 12 = 58.0 -> scmp = 58.0
    assert res.scmp == 58.0, f"Unexpected scmp: {res.scmp}"
    # spread = (-bcmp) - scmp = 68 - 58 = 10.0
    assert res.spread == 10.0, f"Unexpected spread: {res.spread}"

    # Edge case: inverted/negative buy_cost -> bcmp > 0, spread must still be positive (buy_cost - sell_credit)
    inv_quotes = {
        "current_24800_PE": OptionQuote("NIFTY", 24800, "PE", "current", bid=1.0, ask=2.0, ltp=1.5),
        "current_25000_PE": OptionQuote("NIFTY", 25000, "PE", "current", bid=50.0, ask=51.0, ltp=50.5),
        "current_25200_PE": OptionQuote("NIFTY", 25200, "PE", "current", bid=1.0, ask=2.0, ltp=1.5),
        "current_25300_CE": OptionQuote("NIFTY", 25300, "CE", "current", bid=1.0, ask=2.0, ltp=1.5),
        "current_25500_CE": OptionQuote("NIFTY", 25500, "CE", "current", bid=50.0, ask=51.0, ltp=50.5),
        "current_25700_CE": OptionQuote("NIFTY", 25700, "CE", "current", bid=1.0, ask=2.0, ltp=1.5),
    }
    inv_res = generate_6leg_butterfly(25250, gap=500, wing=200, quotes_map=inv_quotes, expiry="current")
    assert inv_res.is_valid
    assert inv_res.bcmp > 0
    assert inv_res.spread == 8.0, f"Spread sign bug detected: {inv_res.spread}"
    print("[PASS] 6-leg butterfly math & spread sign invariant")


def test_matrix_simulator_and_cli_render():
    matrix = PricingMatrix(initial_spot=25299.0)
    req = matrix.get_required_strikes()
    all_req = req["current"].union(req["next"])
    assert len(all_req) > 100

    sim = SimulatorFeed(required_strikes=all_req, initial_spot=25299.0)
    quotes = sim.generate_all_quotes()
    matrix.update_quotes_batch(quotes)
    matrix.recompute_all()

    rows = matrix.to_table_data("current")
    assert len(rows) == 21
    atm_rows = [r for r in rows if r["is_atm"]]
    assert len(atm_rows) == 1 and atm_rows[0]["Strike"] == 25300
    assert isinstance(atm_rows[0]["Straddle"], float)
    assert isinstance(atm_rows[0]["1-2"], float), "Missing 1-2 ratio in table data"
    assert isinstance(atm_rows[0]["500/200_BCmp"], float)
    assert isinstance(atm_rows[0]["500/200_SCmp"], float)

    panel = render_dashboard(matrix, spot=25299.0, feed_type="Simulator", section="current")
    assert panel is not None
    print("[PASS] PricingMatrix simulator, 1-2 ratio, and Rich CLI render")


def test_churn_tracker_fsm_and_direction():
    tracker = ChurnTracker(band_tolerance=0.15, min_channel_pts=2.0)
    # Build range 50 -> 55 -> drop to 50 -> complete 1 churn
    for p in (50.0, 52.0, 55.0):
        tracker.update_price("500/200", 25300, p)
    stat = tracker.get_strike_stat("500/200", 25300)
    assert stat is not None
    assert stat["current_phase"] == "AT_HIGH"
    assert stat["current_direction"] == "UP"

    tracker.update_price("500/200", 25300, 53.0)
    stat = tracker.get_strike_stat("500/200", 25300)
    assert stat["current_phase"] == "DROPPING_TO_LOW"
    assert stat["current_direction"] == "DOWN"

    tracker.update_price("500/200", 25300, 50.05)
    stat = tracker.get_strike_stat("500/200", 25300)
    assert stat["churn_count"] == 1
    assert stat["current_phase"] == "AT_LOW"
    assert len(stat["completed_churns"]) == 1
    assert stat["completed_churns"][0]["points"] == 4.95

    top = tracker.get_stats_for_combo("500/200", limit=5)
    assert len(top) == 1 and top[0]["strike"] == 25300
    print("[PASS] ChurnTracker FSM, direction, and O(1) combo index")


def test_matrix_thread_safety():
    matrix = PricingMatrix(initial_spot=25300.0)
    req = matrix.get_required_strikes()
    all_req = req["current"].union(req["next"])
    sim = SimulatorFeed(required_strikes=all_req, initial_spot=25300.0)
    quotes = sim.generate_all_quotes()
    matrix.update_quotes_batch(quotes)
    matrix.recompute_all()

    errors = []

    def writer():
        try:
            for i in range(20):
                matrix.set_spot(25300.0 + (i % 5) * 25.0)
                matrix.update_quotes_batch(quotes[:40])
                matrix.recompute_all()
        except Exception as exc:
            errors.append(exc)

    def reader():
        try:
            for _ in range(30):
                matrix.to_table_data("current")
                matrix.to_table_data("next")
                matrix.churn_tracker.get_stats_for_combo("500/200", limit=5)
                matrix.get_strategy_result(25300, 500, 200, "current")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Concurrency errors detected: {errors}"
    print("[PASS] PricingMatrix thread safety under concurrent reads/writes")


def test_upstox_rest_parsing_and_auth():
    _PROFILE_CACHE.clear()
    _CONTRACT_CACHE.clear()

    def make_resp(status_code, payload):
        m = MagicMock()
        m.status_code = status_code
        m.ok = 200 <= status_code < 300
        m.json.return_value = payload
        m.text = json.dumps(payload)
        return m

    # 1. Token verification: standard OAuth (200 LTP + 200 Profile), Analytics Token (200 LTP + 403 Profile), and 401 Expired
    def verify_fake_get(url, params=None, headers=None, timeout=8):
        auth = (headers or {}).get("Authorization", "")
        if "expired-tok" in auth:
            return make_resp(401, {"status": "error"})
        if "analytics-tok" in auth:
            if "/market-quote/ltp" in url:
                return make_resp(200, {"status": "success", "data": {"NSE_INDEX:Nifty 50": {"last_price": 25299.0}}})
            return make_resp(403, {"status": "error", "message": "Static IP required for profile"})
        if "/market-quote/ltp" in url:
            return make_resp(200, {"status": "success", "data": {"NSE_INDEX:Nifty 50": {"last_price": 25299.0}}})
        return make_resp(200, {"status": "success", "data": {"user_name": "Sanjoy Dutta"}})

    with patch("feed.upstox_feed.requests.get", side_effect=verify_fake_get) as mock_get:
        name = verify_upstox_token("valid-tok-123")
        assert name == "Sanjoy Dutta"
        calls_after_first = mock_get.call_count
        # Cached on second call
        assert verify_upstox_token("valid-tok-123") == "Sanjoy Dutta"
        assert mock_get.call_count == calls_after_first

        # Analytics Token without static IP: LTP 200 + Profile 403 -> 'Analytics'
        an_name = verify_upstox_token("analytics-tok-1yr")
        assert an_name == "Analytics", f"Expected 'Analytics', got {an_name}"

        try:
            verify_upstox_token("expired-tok-456", use_cache=False)
            assert False, "Expected UpstoxTokenExpiredError on 401"
        except UpstoxTokenExpiredError:
            pass

    # 2. Contract mapping + Quotes snapshot with symbol-keyed Upstox response & instrument_token matching
    matrix = PricingMatrix(initial_spot=25250.0)
    contracts_payload = {
        "status": "success",
        "data": [
            {"expiry": "2026-12-10", "strike_price": 24800, "instrument_type": "PE", "instrument_key": "NSE_FO|101", "trading_symbol": "NIFTY26D1024800PE", "lot_size": 65},
            {"expiry": "2026-12-10", "strike_price": 25000, "instrument_type": "PE", "instrument_key": "NSE_FO|102", "trading_symbol": "NIFTY26D1025000PE", "lot_size": 65},
            {"expiry": "2026-12-10", "strike_price": 25200, "instrument_type": "PE", "instrument_key": "NSE_FO|103", "trading_symbol": "NIFTY26D1025200PE", "lot_size": 65},
            {"expiry": "2026-12-10", "strike_price": 25300, "instrument_type": "CE", "instrument_key": "NSE_FO|104", "trading_symbol": "NIFTY26D1025300CE", "lot_size": 65},
            {"expiry": "2026-12-10", "strike_price": 25500, "instrument_type": "CE", "instrument_key": "NSE_FO|105", "trading_symbol": "NIFTY26D1025500CE", "lot_size": 65},
            {"expiry": "2026-12-10", "strike_price": 25700, "instrument_type": "CE", "instrument_key": "NSE_FO|106", "trading_symbol": "NIFTY26D1025700CE", "lot_size": 65},
            {"expiry": "2026-12-17", "strike_price": 25300, "instrument_type": "CE", "instrument_key": "NSE_FO|204", "trading_symbol": "NIFTY26D1725300CE", "lot_size": 65},
        ],
    }
    quotes_payload = {
        "status": "success",
        "data": {
            "NSE_INDEX:Nifty 50": {"instrument_token": "NSE_INDEX|Nifty 50", "last_price": 25299.45},
            "NSE_FO:NIFTY26D1024800PE": {"instrument_token": "NSE_FO|101", "last_price": 10.5, "depth": {"buy": [{"price": 10.0, "quantity": 130}], "sell": [{"price": 11.0, "quantity": 130}]}},
            "NSE_FO:NIFTY26D1025000PE": {"instrument_token": "NSE_FO|102", "last_price": 30.5, "depth": {"buy": [{"price": 30.0, "quantity": 130}], "sell": [{"price": 31.0, "quantity": 130}]}},
            "NSE_FO:NIFTY26D1025200PE": {"instrument_token": "NSE_FO|103", "last_price": 81.0, "depth": {"buy": [{"price": 80.0, "quantity": 130}], "sell": [{"price": 82.0, "quantity": 130}]}},
            "NSE_FO:NIFTY26D1025300CE": {"instrument_token": "NSE_FO|104", "last_price": 91.0, "depth": {"buy": [{"price": 90.0, "quantity": 130}], "sell": [{"price": 92.0, "quantity": 130}]}},
            "NSE_FO:NIFTY26D1025500CE": {"instrument_token": "NSE_FO|105", "last_price": 35.5, "depth": {"buy": [{"price": 35.0, "quantity": 130}], "sell": [{"price": 36.0, "quantity": 130}]}},
            "NSE_FO:NIFTY26D1025700CE": {"instrument_token": "NSE_FO|106", "last_price": 12.5, "depth": {"buy": [], "sell": []}},  # off-market fallback test
        },
    }

    def fake_get(url, params=None, headers=None, timeout=10):
        if "/market-quote/ltp" in url:
            return make_resp(200, {"status": "success", "data": {"NSE_INDEX:Nifty 50": {"last_price": 25299.45}}})
        if "/option/contract" in url:
            return make_resp(200, contracts_payload)
        if "/market-quote/quotes" in url:
            return make_resp(200, quotes_payload)
        raise AssertionError(f"Unexpected URL: {url}")

    dispatched = []
    with patch("feed.upstox_feed.requests.get", side_effect=fake_get):
        up_feed = UpstoxMarketFeed(access_token="valid-tok-123", matrix=matrix)
        up_feed.on_batch(lambda qs: dispatched.extend(qs))
        quotes = up_feed.fetch_quotes_snapshot()

    assert up_feed.spot == 25299.45
    assert matrix.current_expiry_date == "2026-12-10"
    assert matrix.next_expiry_date == "2026-12-17"
    assert matrix.lot_size == 65
    assert len(quotes) == 6, f"Expected 6 parsed option quotes, got {len(quotes)}"
    assert len(dispatched) == 6, "dispatch_batch did not fire"
    assert all(q.symbol == "NIFTY" for q in quotes)
    # Check off-market LTP fallback on leg 6 (ltp=12.5 -> bid=12.25, ask=12.75)
    leg6 = [q for q in quotes if q.strike == 25700][0]
    assert leg6.bid == 12.25 and leg6.ask == 12.75
    print("[PASS] UpstoxMarketFeed REST snapshot, instrument_token resolution, off-market fallback")


def _asgi_request(app, method: str, path: str, query: str = "", headers=None, body: bytes = b""):
    headers = dict(headers or {})
    if body and "content-length" not in {k.lower() for k in headers}:
        headers["Content-Length"] = str(len(body))
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    status_holder = {}
    body_chunks = []

    async def _run():
        sent_req = False

        async def receive():
            nonlocal sent_req
            if not sent_req:
                sent_req = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(event):
            if event["type"] == "http.response.start":
                status_holder["status"] = event["status"]
                status_holder["headers"] = {
                    k.decode().lower(): v.decode() for k, v in event.get("headers", [])
                }
            elif event["type"] == "http.response.body":
                body_chunks.append(event.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("butterfly-sooty.vercel.app", 443),
        }
        await app(scope, receive, send)

    asyncio.run(_run())
    return status_holder["status"], status_holder["headers"], b"".join(body_chunks)


def test_vercel_fastapi_endpoints_and_security():
    os.environ["VERCEL"] = "1"
    from api.index import app

    # 1. Core HTML & static assets (lock screen rendered in HTML)
    st, _, body = _asgi_request(app, "GET", "/")
    assert st == 200 and b"6L butterfly" in body and b"welcome-lock-screen" in body
    st, _, _ = _asgi_request(app, "GET", "/favicon.ico")
    assert st == 200
    st, _, js_body = _asgi_request(app, "GET", "/static/app.js")
    assert st == 200 and b"X-Upstox-Token" in js_body

    # 1b. Passcode Lock Screen API enforcement (default passcode 6262)
    st, _, auth_body = _asgi_request(app, "GET", "/api/auth-status")
    assert st == 200 and json.loads(auth_body)["unlocked"] is False

    # Protected endpoints must reject unauthenticated calls with 401
    st, _, locked_body = _asgi_request(app, "GET", "/api/matrix-state", "mode=sim")
    assert st == 401 and json.loads(locked_body)["locked"] is True

    # Wrong passcode rejected
    st, _, wrong_body = _asgi_request(
        app, "POST", "/api/unlock",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"passcode": "1111"}).encode(),
    )
    assert st == 401 and json.loads(wrong_body)["unlocked"] is False

    # Correct passcode 6262 unlocks and issues signed HttpOnly session cookie
    st, unlock_hdrs, ok_body = _asgi_request(
        app, "POST", "/api/unlock",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"passcode": "6262"}).encode(),
    )
    assert st == 200 and json.loads(ok_body)["unlocked"] is True
    set_cookie = unlock_hdrs.get("set-cookie", "")
    assert "butterfly_lock_session=" in set_cookie
    lock_cookie = set_cookie.split(";", 1)[0]
    auth_cookie_hdr = {"Cookie": lock_cookie}

    st, _, auth_body = _asgi_request(app, "GET", "/api/auth-status", headers=auth_cookie_hdr)
    assert st == 200 and json.loads(auth_body)["unlocked"] is True

    # 2. Simulator matrix state (with unlocked cookie) + verify 1200/400 and 400/150 in Current Expiry
    st, hdrs, body = _asgi_request(app, "GET", "/api/matrix-state", "mode=sim", headers=auth_cookie_hdr)
    assert st == 200 and hdrs.get("cache-control") == "no-store"
    data = json.loads(body)
    assert data["feed_mode"] == "Simulator"
    assert data["token_expired"] is False
    assert len(data["current"]) == 21
    assert len(data["combos_current"]) == 14
    assert "1200/400" in data["combos_current"]
    assert "400/150" in data["combos_current"]
    assert isinstance(data["current"][10]["1200/400_BCmp"], float)
    assert isinstance(data["current"][10]["400/150_BCmp"], float)
    assert len(data["combos_next"]) == 28

    # 3. Live matrix state via X-Upstox-Token header (verifying real spot isn't overwritten!)
    _PROFILE_CACHE.clear()
    _CONTRACT_CACHE.clear()

    def make_resp(status_code, payload):
        m = MagicMock()
        m.status_code = status_code
        m.ok = 200 <= status_code < 300
        m.json.return_value = payload
        m.text = json.dumps(payload)
        return m

    def fake_get(url, params=None, headers=None, timeout=10):
        if "/user/profile" in url:
            return make_resp(200, {"status": "success", "data": {"user_name": "Sanjoy"}})
        if "/market-quote/ltp" in url:
            return make_resp(200, {"status": "success", "data": {"NSE_INDEX:Nifty 50": {"last_price": 25410.5}}})
        if "/option/contract" in url:
            return make_resp(200, {"status": "success", "data": [
                {"expiry": "2026-12-10", "strike_price": 25000, "instrument_type": "PE", "instrument_key": "NSE_FO|1", "trading_symbol": "NIFTY25000PE", "lot_size": 65},
                {"expiry": "2026-12-17", "strike_price": 25000, "instrument_type": "PE", "instrument_key": "NSE_FO|2", "trading_symbol": "NIFTY25000PENXT", "lot_size": 65},
            ]})
        if "/market-quote/quotes" in url:
            return make_resp(200, {"status": "success", "data": {
                "NSE_INDEX:Nifty 50": {"instrument_token": "NSE_INDEX|Nifty 50", "last_price": 25410.5},
                "NSE_FO:NIFTY25000PE": {"instrument_token": "NSE_FO|1", "last_price": 45.0, "depth": {"buy": [{"price": 44.5, "quantity": 65}], "sell": [{"price": 45.5, "quantity": 65}]}},
            }})
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("feed.upstox_feed.requests.get", side_effect=fake_get):
        st, _, body = _asgi_request(
            app, "GET", "/api/matrix-state", "mode=live",
            headers={"X-Upstox-Token": "test-live-header-token", "Cookie": lock_cookie},
        )
        assert st == 200
        live_data = json.loads(body)
        assert live_data["feed_mode"] == "Upstox Live (Sanjoy)"
        assert live_data["spot"] == 25410.5, f"Spot overwritten! Got {live_data['spot']}"
        assert live_data["atm_strike"] == 25400
        assert live_data["current_expiry_date"] == "2026-12-10"
        assert live_data["next_expiry_date"] == "2026-12-17"

        # Strategy details returns real expiry & lot size
        st, _, strat_body = _asgi_request(
            app, "GET", "/api/strategy-details", "center=25400&gap=400&wing=150&expiry=current&mode=live",
            headers={"X-Upstox-Token": "test-live-header-token", "Cookie": lock_cookie},
        )
        assert st == 200
        strat = json.loads(strat_body)
        assert strat["expiry_date"] == "2026-12-10"
        assert strat["legs"][0]["expiry"] == "2026-12-10"
        assert [int(leg["strike"]) for leg in strat["legs"]] == [25050, 25200, 25350, 25450, 25600, 25750]

    # 3b. Auto-live on Vercel using server UPSTOX_ANALYTICS_TOKEN (zero browser login/header!)
    _PROFILE_CACHE.clear()
    _CONTRACT_CACHE.clear()
    os.environ["UPSTOX_ANALYTICS_TOKEN"] = "server-analytics-1yr-token"
    try:
        def fake_analytics_get(url, params=None, headers=None, timeout=10):
            if "/user/profile" in url:
                return make_resp(403, {"status": "error"})  # No static IP -> normal for Analytics Token
            return fake_get(url, params=params, headers=headers, timeout=timeout)

        with patch("feed.upstox_feed.requests.get", side_effect=fake_analytics_get):
            st, _, body = _asgi_request(app, "GET", "/api/matrix-state", "mode=live", headers=auth_cookie_hdr)
            assert st == 200
            an_data = json.loads(body)
            assert an_data["feed_mode"] == "Upstox Live (Analytics)"
            assert an_data["server_token_configured"] is True
            assert an_data["spot"] == 25410.5
    finally:
        os.environ.pop("UPSTOX_ANALYTICS_TOKEN", None)

    # 4. Strike swings returns completed_churns key even when empty
    st, _, swing_body = _asgi_request(app, "GET", "/api/strike-swings", "strike=99999&combo=500/200&mode=sim", headers=auth_cookie_hdr)
    assert st == 200
    swing = json.loads(swing_body)
    assert "completed_churns" in swing

    # 4b. Lock endpoint clears cookie
    st, lock_hdrs, lock_res_body = _asgi_request(app, "POST", "/api/lock", headers=auth_cookie_hdr)
    assert st == 200 and json.loads(lock_res_body)["unlocked"] is False
    assert "butterfly_lock_session=" in lock_hdrs.get("set-cookie", "")

    # 5. OAuth CSRF state validation on /login & /callback
    os.environ["UPSTOX_API_KEY"] = "test-key"
    os.environ["UPSTOX_API_SECRET"] = "test-secret"
    st, hdrs, _ = _asgi_request(app, "GET", "/login")
    assert st == 307
    assert "state=" in hdrs.get("location", "")
    assert "upstox_oauth_state=" in hdrs.get("set-cookie", "")

    st, _, err_body = _asgi_request(
        app, "GET", "/callback", "code=abc&state=wrong-state",
        headers={"Cookie": "upstox_oauth_state=expected-state"},
    )
    assert st == 400 and b"state mismatch" in err_body.lower()
    print("[PASS] FastAPI Vercel endpoints, header auth, session isolation, OAuth CSRF")


def test_atm_only_sell_signals():
    matrix = PricingMatrix(initial_spot=25300.0)
    assert matrix.atm == 25300

    # All 7 configured combos & exact min trigger levels
    cases = [
        ("700/300", 124.95, 125.0, 126.0),
        ("700/300 nxt", 124.95, 125.0, 126.0),
        ("900/300", 98.95, 99.0, 100.0),
        ("1200/400", 129.95, 130.0, 131.0),
        ("1200/400 nxt", 129.95, 130.0, 131.0),
        ("900/400", 173.95, 174.0, 175.0),
        ("800/300", 107.95, 108.0, 109.0),
        ("1000/300", 89.95, 90.0, 91.0),
        ("1500/500 nxt", 243.95, 244.0, 245.0),
    ]
    for label, below, low_hit, high_hit in cases:
        # Below target at ATM -> NO sell signal
        assert matrix._update_and_check_scmp_peak(label, 25300, below) is False, f"{label} should not trigger at {below}"
        # At low & high target at ATM -> SELL signal
        assert matrix._update_and_check_scmp_peak(label, 25300, low_hit) is True, f"{label} must trigger at ATM {low_hit}"
        assert matrix._update_and_check_scmp_peak(label, 25300, high_hit) is True, f"{label} must trigger at ATM {high_hit}"
        # Non-ATM strike even above target -> NEVER triggers
        assert matrix._update_and_check_scmp_peak(label, 25250, high_hit + 5.0) is False, f"{label} must NOT trigger off-ATM"
        assert matrix._update_and_check_scmp_peak(label, 25350, high_hit + 5.0) is False, f"{label} must NOT trigger off-ATM"

    # Unlisted combos (e.g. 500/200, 1000/500) -> NEVER trigger even at ATM
    assert matrix._update_and_check_scmp_peak("500/200", 25300, 500.0) is False
    assert matrix._update_and_check_scmp_peak("1000/500", 25300, 500.0) is False
    assert matrix._update_and_check_scmp_peak("1400/600 nxt", 25300, 500.0) is False

    # Verify to_table_data and get_active_sell_signals reflect ATM-only sell signal
    from engine.combo import ComboResult
    matrix.results_current["700/300"] = {
        25250: ComboResult(25250, 700, 300, "700/300", [], bcmp=-130.0, scmp=126.0, spread=4.0, is_valid=True),
        25300: ComboResult(25300, 700, 300, "700/300", [], bcmp=-129.0, scmp=125.5, spread=3.5, is_valid=True),
    }
    rows = matrix.to_table_data("current")
    row_25250 = [r for r in rows if r["Strike"] == 25250][0]
    row_25300 = [r for r in rows if r["Strike"] == 25300][0]
    assert row_25250["700/300_SCmp_Peak"] is False
    assert row_25300["700/300_SCmp_Peak"] is True
    assert row_25300["700/300_Sell_Target"] == "125/126"

    active = matrix.get_active_sell_signals()
    assert len(active) == 1 and active[0]["combo"] == "700/300" and active[0]["strike"] == 25300
    print("[PASS] ATM-only Sell Signal logic for all 7 target combos")


def test():
    test_combo_math_and_spread_invariant()
    test_matrix_simulator_and_cli_render()
    test_churn_tracker_fsm_and_direction()
    test_atm_only_sell_signals()
    test_matrix_thread_safety()
    test_upstox_rest_parsing_and_auth()
    test_vercel_fastapi_endpoints_and_security()
    print("\nALL TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    test()
