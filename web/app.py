"""
FastAPI Web Server for Real-Time 6L Butterfly Pricing Engine Dashboard.
Supports both stateful localhost WebSocket streaming and stateless Vercel serverless polling.
"""
import asyncio
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from typing import Dict, List, Optional, Tuple

import requests
from dotenv import set_key
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from config import engine_config, upstox_config
from engine.matrix import PricingMatrix
from feed.simulator import SimulatorFeed
from feed.upstox_feed import (
    UpstoxMarketFeed,
    UpstoxTokenExpiredError,
    clear_profile_cache,
    verify_upstox_token,
)

possible_static_dirs = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"),
    os.path.join(os.getcwd(), "web", "static"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "static"),
    "/var/task/web/static",
]
STATIC_DIR = possible_static_dirs[0]
for d in possible_static_dirs:
    if os.path.exists(os.path.join(d, "index.html")):
        STATIC_DIR = d
        break

# Localhost singleton engine state
matrix = PricingMatrix(initial_spot=engine_config.default_spot)
feed = None
feed_mode = "Simulator"
auth_error: Optional[str] = None
token_expired_flag = False
active_connections: List[WebSocket] = []

# Isolated warm-container pools for Vercel serverless (prevents sim/live or cross-user contamination)
_VERCEL_LOCK = threading.RLock()
_VERCEL_MATRICES: Dict[str, PricingMatrix] = {}
_VERCEL_FEEDS: Dict[str, object] = {}
_MAX_VERCEL_SESSIONS = 16


def _is_vercel_env() -> bool:
    return bool(os.getenv("VERCEL"))


LOCK_COOKIE_NAME = "butterfly_lock_session"
LOCK_SESSION_TTL_SEC = 86400  # 24 hours max validity per signed session cookie


def _get_app_passcode() -> str:
    return (os.getenv("APP_PASSCODE") or engine_config.app_passcode or "6262").strip()


def _lock_signing_key() -> bytes:
    # Deterministic across serverless Lambda instances so unlocked cookies stay valid
    material = (
        os.getenv("APP_PASSCODE_SECRET", "")
        or os.getenv("UPSTOX_API_SECRET", "")
        or "butterfly-6l-lock-key-v1"
    ) + ":" + _get_app_passcode()
    return hashlib.sha256(material.encode("utf-8")).digest()


def _create_lock_cookie_value() -> str:
    issued = str(int(time.time()))
    sig = hmac.new(_lock_signing_key(), issued.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{issued}.{sig}"


def _is_lock_cookie_valid(cookie_val: Optional[str]) -> bool:
    if not cookie_val or "." not in cookie_val:
        return False
    parts = cookie_val.split(".", 1)
    if len(parts) != 2:
        return False
    issued_str, sig = parts
    if not issued_str.isdigit():
        return False
    issued_ts = int(issued_str)
    if abs(time.time() - issued_ts) > LOCK_SESSION_TTL_SEC:
        return False
    expected = hmac.new(_lock_signing_key(), issued_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _is_request_unlocked(request: Request) -> bool:
    return _is_lock_cookie_valid(request.cookies.get(LOCK_COOKIE_NAME))


def _locked_response() -> JSONResponse:
    return JSONResponse(
        content={"locked": True, "error": "Dashboard is locked. Enter passcode to unlock."},
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )


def _short_token_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _get_server_upstox_token() -> Optional[str]:
    """
    Returns server-configured Upstox token, preferring the 1-year UPSTOX_ANALYTICS_TOKEN
    over the daily UPSTOX_ACCESS_TOKEN.
    """
    tok = (
        os.getenv("UPSTOX_ANALYTICS_TOKEN", "").strip()
        or upstox_config.analytics_token.strip()
        or os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        or upstox_config.access_token.strip()
    )
    return tok or None


def _extract_request_token(request: Request, query_token: Optional[str] = None) -> Optional[str]:
    """
    Reads the Upstox bearer token securely from request headers first:
      1. Authorization: Bearer <token>
      2. X-Upstox-Token: <token>
      3. ?token=<token> (deprecated fallback only)
    """
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        if tok:
            return tok
    x_tok = request.headers.get("x-upstox-token", "").strip()
    if x_tok:
        return x_tok
    if query_token and query_token.strip():
        return query_token.strip()
    return None


def _get_vercel_session(session_key: str) -> PricingMatrix:
    with _VERCEL_LOCK:
        m = _VERCEL_MATRICES.get(session_key)
        if m is None:
            if len(_VERCEL_MATRICES) >= _MAX_VERCEL_SESSIONS:
                # Evict oldest session key (keep "sim" if possible)
                for old_k in list(_VERCEL_MATRICES.keys()):
                    if old_k != "sim":
                        _VERCEL_MATRICES.pop(old_k, None)
                        _VERCEL_FEEDS.pop(old_k, None)
                        break
            m = PricingMatrix(initial_spot=engine_config.default_spot)
            _VERCEL_MATRICES[session_key] = m
        return m


def _apply_batch(quotes, target_matrix: PricingMatrix, source_feed=None):
    """
    Applies incoming quotes to `target_matrix` using `source_feed.spot` (never clobbering
    with an unrelated global feed).
    """
    if source_feed is not None:
        spot = getattr(source_feed, "spot", 0.0)
        if spot and spot > 0:
            target_matrix.set_spot(spot)
    target_matrix.update_quotes_batch(quotes)
    target_matrix.recompute_all()


def on_batch(quotes):
    """Callback used by the persistent local feed."""
    _apply_batch(quotes, target_matrix=matrix, source_feed=feed)


def init_feed(prefer_upstox: bool = True, custom_token: Optional[str] = None):
    global feed, feed_mode, auth_error, token_expired_flag
    if feed:
        try:
            feed.stop()
        except Exception:
            pass

    current_spot = matrix.spot if matrix.spot > 10000 else engine_config.default_spot
    req = matrix.get_required_strikes()
    req_strikes = req["current"].union(req["next"])

    is_vercel = _is_vercel_env()
    token = custom_token or _get_server_upstox_token()
    if prefer_upstox and token and not is_vercel:
        try:
            user_name = verify_upstox_token(token, use_cache=False)
            feed = UpstoxMarketFeed(access_token=token, required_strikes=req_strikes, matrix=matrix)
            feed_mode = f"Upstox Live ({user_name})"
            auth_error = None
            token_expired_flag = False
            print(f"[Feed] Upstox Live authenticated successfully as: {user_name}")
        except UpstoxTokenExpiredError as e:
            print(f"[Feed] Upstox token expired: {e}. Falling back to Simulator.")
            auth_error = "Upstox Access Token Expired (401 Unauthorized). Switched to Simulator Feed. Click 'Login to Upstox' to generate today's live token."
            token_expired_flag = True
            feed = SimulatorFeed(required_strikes=req_strikes, initial_spot=current_spot, tick_interval=0.5)
            feed_mode = "Simulator (Upstox Token Expired)"
        except Exception as e:
            print(f"[Feed] Upstox connection error: {e}. Falling back to Simulator.")
            auth_error = f"Upstox connection issue: {str(e)[:120]}. Running Simulator Feed."
            token_expired_flag = False
            feed = SimulatorFeed(required_strikes=req_strikes, initial_spot=current_spot, tick_interval=0.5)
            feed_mode = "Simulator (Upstox Unavailable)"
    else:
        feed = SimulatorFeed(required_strikes=req_strikes, initial_spot=current_spot, tick_interval=0.5)
        feed_mode = "Simulator"
        auth_error = None
        token_expired_flag = False

    feed.on_batch(on_batch)
    if hasattr(feed, "generate_all_quotes"):
        try:
            initial_quotes = feed.generate_all_quotes()
            _apply_batch(initial_quotes, target_matrix=matrix, source_feed=feed)
        except Exception:
            pass

    # Serverless (Vercel) cannot run background loop threads
    if not is_vercel:
        try:
            feed.start()
        except Exception as e:
            print(f"[Feed] feed.start() error: {e}")


@asynccontextmanager
async def lifespan(application: FastAPI):
    if not _is_vercel_env():
        init_feed(prefer_upstox=True)
    yield
    if feed:
        try:
            feed.stop()
        except Exception:
            pass


app = FastAPI(title="6L butterfly", lifespan=lifespan)


def _find_file(filename: str) -> Optional[str]:
    p = os.path.join(STATIC_DIR, filename)
    if os.path.exists(p):
        return p
    for root, _, files in os.walk(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
        if filename in files:
            return os.path.join(root, filename)
    return None


@app.get("/favicon.ico")
def get_favicon():
    return Response(content=b"", media_type="image/x-icon", status_code=200)


@app.get("/", response_class=HTMLResponse)
@app.get("/api/index", response_class=HTMLResponse)
@app.get("/api", response_class=HTMLResponse)
def get_index():
    path = _find_file("index.html")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read(), headers={"Cache-Control": "no-cache"})
    return HTMLResponse(content="<h1>6L butterfly Dashboard</h1><p>Index template loading...</p>", status_code=200)


@app.get("/static/app.js")
@app.get("/app.js")
def get_app_js():
    path = _find_file("app.js")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return Response(content=f.read(), media_type="application/javascript", headers={"Cache-Control": "no-cache"})
    return Response(content="// app.js", status_code=200)


@app.get("/static/style.css")
@app.get("/style.css")
def get_style_css():
    path = _find_file("style.css")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return Response(content=f.read(), media_type="text/css", headers={"Cache-Control": "no-cache"})
    return Response(content="/* style.css */", status_code=200)


try:
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
except Exception:
    pass


def _get_redirect_uri(request: Optional[Request] = None) -> str:
    env_uri = os.getenv("UPSTOX_REDIRECT_URI", "").strip()
    if env_uri:
        return env_uri
    if _is_vercel_env():
        if request is not None:
            host = request.headers.get("x-forwarded-host") or request.headers.get("host")
            if host:
                return f"https://{host}/callback"
        return "https://butterfly-sooty.vercel.app/callback"
    return upstox_config.redirect_uri or "http://localhost:8000/callback"


@app.get("/login")
def login_redirect(request: Request):
    api_key = os.getenv("UPSTOX_API_KEY", upstox_config.api_key).strip()
    if not api_key:
        return HTMLResponse(
            "<h2 style='color:red;font-family:sans-serif'>UPSTOX_API_KEY is not configured. "
            "Set it in .env (local) or Vercel Environment Variables.</h2>",
            status_code=500,
        )

    redirect_uri = _get_redirect_uri(request)
    oauth_state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": api_key,
        "redirect_uri": redirect_uri,
        "state": oauth_state,
    }
    login_url = f"https://api.upstox.com/v2/login/authorization/dialog?{urllib.parse.urlencode(params)}"
    resp = RedirectResponse(url=login_url)
    resp.set_cookie(
        key="upstox_oauth_state",
        value=oauth_state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=_is_vercel_env(),
    )
    return resp


@app.get("/callback")
def oauth_callback(request: Request, code: str, state: Optional[str] = None):
    expected_state = request.cookies.get("upstox_oauth_state")
    if expected_state and (not state or not secrets.compare_digest(expected_state, state)):
        return HTMLResponse(
            "<h2 style='color:red;font-family:sans-serif'>OAuth state mismatch (possible CSRF). "
            "Please restart login from the dashboard.</h2>",
            status_code=400,
        )

    api_key = os.getenv("UPSTOX_API_KEY", upstox_config.api_key).strip()
    api_secret = os.getenv("UPSTOX_API_SECRET", upstox_config.api_secret).strip()
    redirect_uri = _get_redirect_uri(request)

    token_url = "https://api.upstox.com/v2/login/authorization/token"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "6L-Butterfly-Engine/2.0",
    }
    post_data = {
        "code": code,
        "client_id": api_key,
        "client_secret": api_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }

    try:
        resp = requests.post(token_url, data=post_data, headers=headers, timeout=12)
        body = resp.json() if resp.content else {}
        access_token = str(body.get("access_token", "") or "")

        if not resp.ok or not access_token:
            safe_err = html.escape(json.dumps(body)[:400])
            return HTMLResponse(
                f"<h2 style='color:red;font-family:sans-serif'>Token exchange failed (HTTP {resp.status_code}): {safe_err}</h2>",
                status_code=400,
            )

        clear_profile_cache(access_token)

        # On localhost: update .env in-place (preserving other variables) + start live feed
        if not _is_vercel_env():
            env_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
            try:
                if not os.path.exists(env_file):
                    with open(env_file, "w", encoding="utf-8") as f:
                        f.write("# Upstox API v2 Credentials\n")
                set_key(env_file, "UPSTOX_API_KEY", api_key)
                set_key(env_file, "UPSTOX_API_SECRET", api_secret)
                set_key(env_file, "UPSTOX_REDIRECT_URI", redirect_uri)
                set_key(env_file, "UPSTOX_ACCESS_TOKEN", access_token)
            except Exception as env_err:
                print(f"[OAuth] Non-fatal .env save error: {env_err}")

            os.environ["UPSTOX_ACCESS_TOKEN"] = access_token
            upstox_config.access_token = access_token
            init_feed(prefer_upstox=True, custom_token=access_token)

        # Safely JSON-encode token for inline script (prevents XSS / script breakout)
        safe_token_js = json.dumps(access_token)
        response = HTMLResponse(f"""
<!DOCTYPE html>
<html>
<head><title>6L butterfly - Upstox Connected</title></head>
<body style="font-family: sans-serif; background: #0a0e17; color: #fff;
             display: flex; align-items: center; justify-content: center; height: 100vh; margin:0;">
  <div style="background: #121826; padding: 40px; border-radius: 12px;
              border: 1px solid #10b981; text-align: center; max-width: 420px;">
    <h2 style="color: #10b981; margin-bottom: 12px;">Upstox Connected!</h2>
    <p style="color: #94a3b8; margin-bottom: 8px;">
      Live access token generated. Saving and redirecting to dashboard...
    </p>
    <p id="status" style="color: #38bdf8; font-size: 0.85rem;">Activating live feed...</p>
  </div>
  <script>
    try {{
      localStorage.setItem('upstox_access_token', {safe_token_js});
      localStorage.setItem('butterfly_feed_mode', 'live');
      document.getElementById('status').textContent = 'Token saved. Redirecting...';
    }} catch (e) {{
      document.getElementById('status').textContent = 'Could not save to localStorage: ' + e;
    }}
    setTimeout(() => {{ window.location.href = '/'; }}, 1200);
  </script>
</body>
</html>
""")
        response.delete_cookie("upstox_oauth_state")
        return response

    except Exception as e:
        safe_msg = html.escape(str(e))
        return HTMLResponse(
            f"<h2 style='color:red;font-family:sans-serif'>OAuth error: {safe_msg}</h2>",
            status_code=500,
        )


def _resolve_vercel_state(
    mode: Optional[str],
    req_token: Optional[str],
    fetch_quotes: bool = True,
) -> Tuple[PricingMatrix, float, str, Optional[str], bool]:
    """
    Resolves the isolated PricingMatrix and current market quotes for a Vercel serverless request.
    Automatically uses browser token header OR server UPSTOX_ANALYTICS_TOKEN / UPSTOX_ACCESS_TOKEN.
    Returns (target_matrix, spot, effective_feed_mode, effective_auth_error, is_token_expired).
    """
    effective_token = req_token or _get_server_upstox_token()
    use_live = bool(effective_token) and mode != "sim"
    effective_auth_error: Optional[str] = None
    is_token_expired = False

    if use_live and effective_token:
        session_key = f"live:{_short_token_id(effective_token)}"
        target_matrix = _get_vercel_session(session_key)
        try:
            user_name = verify_upstox_token(effective_token, use_cache=True)

            with _VERCEL_LOCK:
                live_feed = _VERCEL_FEEDS.get(session_key)
                if not isinstance(live_feed, UpstoxMarketFeed) or live_feed.access_token != effective_token:
                    req_s = target_matrix.get_required_strikes()
                    req_strikes = req_s["current"].union(req_s["next"])
                    live_feed = UpstoxMarketFeed(
                        access_token=effective_token,
                        required_strikes=req_strikes,
                        matrix=target_matrix,
                    )
                    _VERCEL_FEEDS[session_key] = live_feed

            if fetch_quotes or not target_matrix.quotes_map:
                real_quotes = live_feed.fetch_quotes_snapshot()
                if real_quotes:
                    _apply_batch(real_quotes, target_matrix=target_matrix, source_feed=live_feed)
                elif live_feed.spot > 0:
                    target_matrix.set_spot(live_feed.spot)

            spot = live_feed.spot if live_feed.spot > 0 else target_matrix.spot
            return target_matrix, spot, f"Upstox Live ({user_name})", None, False

        except UpstoxTokenExpiredError as e:
            clear_profile_cache(effective_token)
            effective_auth_error = f"{e} Update UPSTOX_ANALYTICS_TOKEN or click 'Login Upstox (Live)'."
            is_token_expired = True
        except Exception as e:
            # Transient error: do NOT mark token_expired so browser keeps its valid token
            effective_auth_error = f"Upstox API temporarily unreachable ({str(e)[:90]}). Showing Simulator fallback."
            is_token_expired = False

    # Simulator session (isolated from live sessions)
    sim_matrix = _get_vercel_session("sim")
    with _VERCEL_LOCK:
        sim_feed = _VERCEL_FEEDS.get("sim")
        if not isinstance(sim_feed, SimulatorFeed):
            req_s = sim_matrix.get_required_strikes()
            req_strikes = req_s["current"].union(req_s["next"])
            sim_feed = SimulatorFeed(
                required_strikes=req_strikes,
                initial_spot=sim_matrix.spot if sim_matrix.spot > 10000 else engine_config.default_spot,
                tick_interval=0.5,
            )
            _VERCEL_FEEDS["sim"] = sim_feed

    if fetch_quotes or not sim_matrix.quotes_map:
        import random
        sim_feed.spot = round(sim_feed.spot + random.gauss(0, 0.35), 2)
        quotes = sim_feed.generate_all_quotes()
        _apply_batch(quotes, target_matrix=sim_matrix, source_feed=sim_feed)

    sim_mode_label = (
        "Simulator (Upstox Token Expired)" if is_token_expired
        else ("Simulator (Upstox Unavailable)" if effective_auth_error else "Simulator")
    )
    return sim_matrix, sim_feed.spot, sim_mode_label, effective_auth_error, is_token_expired


def _build_state_payload(
    target_matrix: PricingMatrix,
    spot: float,
    mode_str: str,
    err_str: Optional[str],
    is_expired: bool,
) -> dict:
    all_combos = [c[2] for c in target_matrix.combos_current] + [c[2] for c in target_matrix.combos_next]
    return {
        "spot": spot,
        "atm_strike": target_matrix.atm,
        "feed_mode": mode_str,
        "auth_error": err_str,
        "token_expired": is_expired,
        "server_token_configured": bool(_get_server_upstox_token()),
        "current_expiry_date": target_matrix.current_expiry_date,
        "next_expiry_date": target_matrix.next_expiry_date,
        "lot_size": target_matrix.lot_size,
        "current": target_matrix.to_table_data("current"),
        "next": target_matrix.to_table_data("next"),
        "combos_current": [c[2] for c in target_matrix.combos_current],
        "combos_next": [c[2] for c in target_matrix.combos_next],
        "sell_signals": target_matrix.get_active_sell_signals(),
        "churn_leaderboards": {
            c: target_matrix.churn_tracker.get_stats_for_combo(c, limit=5) for c in all_combos
        },
        "churn_leaderboard": target_matrix.churn_tracker.get_stats_for_combo("500/200", limit=5),
    }


@app.get("/api/auth-status")
def get_auth_status(request: Request):
    return JSONResponse(
        content={"unlocked": _is_request_unlocked(request)},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/unlock")
async def unlock_dashboard(request: Request):
    passcode = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            passcode = str(body.get("passcode", "") or "").strip()
    except Exception:
        passcode = str(request.query_params.get("passcode", "") or "").strip()

    expected = _get_app_passcode()
    if not passcode or not hmac.compare_digest(passcode, expected):
        return JSONResponse(
            content={"unlocked": False, "error": "Incorrect passcode. Please try again."},
            status_code=401,
            headers={"Cache-Control": "no-store"},
        )

    resp = JSONResponse(
        content={"unlocked": True},
        headers={"Cache-Control": "no-store"},
    )
    # Session cookie (clears when browser closes; persists across tab refreshes)
    resp.set_cookie(
        key=LOCK_COOKIE_NAME,
        value=_create_lock_cookie_value(),
        httponly=True,
        samesite="lax",
        secure=_is_vercel_env(),
    )
    return resp


@app.post("/api/lock")
def lock_dashboard():
    resp = JSONResponse(
        content={"unlocked": False},
        headers={"Cache-Control": "no-store"},
    )
    resp.delete_cookie(LOCK_COOKIE_NAME)
    return resp


@app.post("/api/switch-feed")
def switch_feed(request: Request, mode: str = "sim", token: Optional[str] = None):
    """
    Switch feed mode on localhost (persists in server process).
    On Vercel, validates the requested mode/token statelessly.
    """
    if not _is_request_unlocked(request):
        return _locked_response()
    req_token = _extract_request_token(request, token)
    if _is_vercel_env():
        _, _, eff_mode, eff_err, is_exp = _resolve_vercel_state(mode=mode, req_token=req_token, fetch_quotes=False)
        return {"feed_mode": eff_mode, "auth_error": eff_err, "token_expired": is_exp}

    if mode in ("upstox", "live"):
        init_feed(prefer_upstox=True, custom_token=req_token or None)
    else:
        init_feed(prefer_upstox=False)
    return {"feed_mode": feed_mode, "auth_error": auth_error, "token_expired": token_expired_flag}


@app.get("/api/strategy-details")
def get_strategy_details(
    request: Request,
    center: float,
    gap: int,
    wing: int,
    expiry: str = "current",
    mode: Optional[str] = None,
    token: Optional[str] = None,
):
    """
    Returns exact 6 legs and price computation for the 'Add Strategy' modal.
    """
    if not _is_request_unlocked(request):
        return _locked_response()
    if _is_vercel_env():
        req_token = _extract_request_token(request, token)
        target_matrix, _, _, _, _ = _resolve_vercel_state(mode=mode, req_token=req_token, fetch_quotes=False)
    else:
        target_matrix = matrix

    res, exp_date, lot_size = target_matrix.get_strategy_result(center=center, gap=gap, wing=wing, expiry=expiry)

    legs_data = []
    for leg in res.legs:
        q = leg.quote
        legs_data.append({
            "leg_number": leg.leg_number,
            "instrument": "OPTIDX",
            "symbol": engine_config.symbol,
            "expiry": exp_date,
            "lot_size": lot_size,
            "option_type": leg.option_type,
            "strike": leg.strike,
            "action": leg.action,
            "ratio": leg.ratio,
            "is_bidding": leg.is_bidding,
            "bid": q.bid if q else 0.0,
            "ask": q.ask if q else 0.0,
            "ltp": q.ltp if q else 0.0,
        })

    return {
        "center": center,
        "gap": gap,
        "wing": wing,
        "expiry_date": exp_date,
        "lot_size": lot_size,
        "bcmp": res.bcmp,
        "scmp": res.scmp,
        "spread": res.spread,
        "legs": legs_data,
    }


@app.get("/api/churn-stats")
def get_churn_stats(
    request: Request,
    combo: str = "500/200",
    mode: Optional[str] = None,
    token: Optional[str] = None,
):
    if not _is_request_unlocked(request):
        return _locked_response()
    if _is_vercel_env():
        req_token = _extract_request_token(request, token)
        target_matrix, _, _, _, _ = _resolve_vercel_state(mode=mode, req_token=req_token, fetch_quotes=False)
    else:
        target_matrix = matrix

    stats = target_matrix.churn_tracker.get_all_active_churns(target_matrix.centers, combo_label=combo)
    return {
        "combo": combo,
        "atm_strike": target_matrix.atm,
        "strikes": stats,
    }


@app.get("/api/strike-swings")
def get_strike_swings(
    request: Request,
    strike: float,
    combo: str = "500/200",
    mode: Optional[str] = None,
    token: Optional[str] = None,
):
    if not _is_request_unlocked(request):
        return _locked_response()
    if _is_vercel_env():
        req_token = _extract_request_token(request, token)
        target_matrix, _, _, _, _ = _resolve_vercel_state(mode=mode, req_token=req_token, fetch_quotes=False)
    else:
        target_matrix = matrix

    stat_dict = target_matrix.churn_tracker.get_strike_stat(combo, strike)
    if stat_dict:
        return stat_dict
    return {
        "strike": strike,
        "combo_label": combo,
        "churn_count": 0,
        "current_price": 0.0,
        "current_direction": "FLAT",
        "min_price": 0.0,
        "max_price": 0.0,
        "price_range": 0.0,
        "current_phase": "INITIALIZING",
        "completed_churns": [],
    }


@app.get("/api/matrix-state")
def get_matrix_state(request: Request, mode: Optional[str] = None, token: Optional[str] = None):
    """
    Returns the current matrix state.
    Tokens should be passed via Authorization: Bearer or X-Upstox-Token header.
    """
    if not _is_request_unlocked(request):
        return _locked_response()
    req_token = _extract_request_token(request, token)

    if _is_vercel_env():
        target_matrix, spot, eff_mode, eff_err, is_exp = _resolve_vercel_state(
            mode=mode, req_token=req_token, fetch_quotes=True
        )
        payload = _build_state_payload(target_matrix, spot, eff_mode, eff_err, is_exp)
        return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})

    # Localhost persistent process
    spot = getattr(feed, "spot", matrix.spot) if feed else matrix.spot
    if spot > 0:
        matrix.set_spot(spot)
    payload = _build_state_payload(matrix, spot, feed_mode, auth_error, token_expired_flag)
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})


# Pre-initialize simulator session on Vercel module load (no background threads)
if _is_vercel_env():
    try:
        _resolve_vercel_state(mode="sim", req_token=None, fetch_quotes=True)
    except Exception as _e:
        print(f"[Vercel startup] non-fatal warm init error: {_e}")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # On Vercel serverless, reject WebSockets so clients immediately use
    # isolated /api/matrix-state HTTP polling with UPSTOX_ANALYTICS_TOKEN.
    if _is_vercel_env():
        await websocket.close(code=1008)
        return

    if not _is_lock_cookie_valid(websocket.cookies.get(LOCK_COOKIE_NAME)):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    active_connections.append(websocket)
    try:
        while True:
            spot = getattr(feed, "spot", matrix.spot or engine_config.default_spot)
            if spot > 0:
                matrix.set_spot(spot)
            data = _build_state_payload(matrix, spot, feed_mode, auth_error, token_expired_flag)
            await websocket.send_json(data)
            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        if websocket in active_connections:
            active_connections.remove(websocket)
