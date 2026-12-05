"""
Live Upstox API v2 / v3 Market Data Feed.
- REST operations (profile check, option contracts, live/closing quote snapshots) use direct
  HTTP calls via `requests` so Vercel serverless never needs `upstox-python-sdk` (avoiding
  its legacy Python-2 `uuid` PyPI dependency).
- Local persistent mode optionally uses `upstox-python-sdk` MarketDataStreamerV3 for
  real-time Protobuf WebSocket ticks, with an automatic REST-polling fallback if the SDK
  is not installed.
"""
import hashlib
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Set, Tuple, Optional, Any

import requests

try:
    import upstox_client
    from upstox_client.feeder import MarketDataStreamerV3
except Exception:
    upstox_client = None
    MarketDataStreamerV3 = None

from .base import BaseMarketFeed
from engine.combo import OptionQuote
from config import upstox_config, engine_config

UPSTOX_API_BASE = "https://api.upstox.com/v2"
NIFTY_INDEX_KEY = "NSE_INDEX|Nifty 50"
IST = timezone(timedelta(hours=5, minutes=30))

# Warm-container in-memory caches (shared safely across requests within one process)
_CACHE_LOCK = threading.RLock()
_PROFILE_CACHE: Dict[str, Tuple[str, float]] = {}  # token_hash -> (user_name, expires_at)
_CONTRACT_CACHE: Dict[str, Dict[str, Any]] = {}    # "YYYY-MM-DD" -> contract metadata + maps

PROFILE_CACHE_TTL_SEC = 600.0    # 10 minutes
CONTRACT_CACHE_TTL_SEC = 3600.0  # 60 minutes


class UpstoxTokenExpiredError(Exception):
    """Raised strictly when Upstox rejects the bearer token (HTTP 401 / invalid token)."""


def _extract_val(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _upstox_headers(access_token: str) -> Dict[str, str]:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}",
        "User-Agent": "6L-Butterfly-Engine/2.0",
    }


def _check_response_auth(resp: requests.Response) -> None:
    if resp.status_code == 401:
        raise UpstoxTokenExpiredError("Upstox access token expired or unauthorized (HTTP 401).")
    if resp.status_code == 403:
        raise UpstoxTokenExpiredError("Upstox access forbidden (HTTP 403). Please re-authenticate.")


def verify_upstox_token(access_token: str, use_cache: bool = True) -> str:
    """
    Validates an Upstox token (works for BOTH 1-year Analytics Tokens and daily OAuth tokens).
    - Validates market-data access directly via GET /v2/market-quote/ltp (no static IP required).
    - Optionally queries GET /v2/user/profile for the user's display name; if profile returns
      403 (normal for Analytics Tokens without a whitelisted static IP), gracefully returns 'Analytics'.
    Raises UpstoxTokenExpiredError on 401/403 on market-data endpoint; RuntimeError on transient network errors.
    """
    if not access_token:
        raise UpstoxTokenExpiredError("Upstox access token is missing.")

    t_hash = _token_hash(access_token)
    now = time.time()
    if use_cache:
        with _CACHE_LOCK:
            cached = _PROFILE_CACHE.get(t_hash)
            if cached and cached[1] > now:
                return cached[0]

    # 1. Primary check: market-quote/ltp works for BOTH Analytics Tokens (no static IP) and OAuth tokens
    try:
        ltp_resp = requests.get(
            f"{UPSTOX_API_BASE}/market-quote/ltp",
            params={"symbol": NIFTY_INDEX_KEY},
            headers=_upstox_headers(access_token),
            timeout=8,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Network error contacting Upstox API: {exc}") from exc

    _check_response_auth(ltp_resp)
    if not ltp_resp.ok:
        raise RuntimeError(f"Upstox LTP API returned HTTP {ltp_resp.status_code}: {ltp_resp.text[:160]}")

    # 2. Optional display-name lookup (best-effort; 403 on Analytics Token without static IP is expected)
    display_name = "Analytics"
    try:
        prof_resp = requests.get(
            f"{UPSTOX_API_BASE}/user/profile",
            headers=_upstox_headers(access_token),
            timeout=4,
        )
        if prof_resp.ok:
            data = (prof_resp.json() or {}).get("data") or {}
            name = data.get("user_name") or data.get("email")
            if name:
                display_name = str(name)
    except Exception:
        pass

    with _CACHE_LOCK:
        _PROFILE_CACHE[t_hash] = (display_name, now + PROFILE_CACHE_TTL_SEC)

    return display_name


def clear_profile_cache(access_token: Optional[str] = None) -> None:
    with _CACHE_LOCK:
        if access_token:
            _PROFILE_CACHE.pop(_token_hash(access_token), None)
        else:
            _PROFILE_CACHE.clear()


class UpstoxMarketFeed(BaseMarketFeed):
    def __init__(
        self,
        access_token: Optional[str] = None,
        required_strikes: Optional[Set[Tuple[float, str]]] = None,
        symbol: str = "NIFTY",
        target_expiry: Optional[str] = None,
        matrix: Optional[Any] = None,
    ):
        super().__init__()
        self.access_token = access_token or upstox_config.best_token
        self.required_strikes = required_strikes or set()
        self.symbol = symbol
        self.target_expiry = target_expiry
        self.matrix = matrix

        # Spot price tracking
        self.spot: float = engine_config.default_spot

        # Mapping: instrument_key ("NSE_FO|51834") -> (strike, option_type, expiry_tag)
        self.instrument_map: Dict[str, Tuple[float, str, str]] = {}
        # Mapping: trading_symbol ("NIFTY26DEC25000CE") -> (strike, option_type, expiry_tag)
        self.trading_symbol_map: Dict[str, Tuple[float, str, str]] = {}
        # Mapping: (expiry_tag, strike, option_type) -> instrument_key
        self.strike_to_instrument: Dict[Tuple[str, float, str], str] = {}

        self.streamer: Optional[Any] = None
        self._is_connected = False
        self._poll_running = False
        self._poll_thread: Optional[threading.Thread] = None
        self.available_expiries: List[str] = []
        self.lot_size: int = engine_config.default_lot_size

    def _apply_cached_contracts(self) -> bool:
        today_key = datetime.now(IST).strftime("%Y-%m-%d")
        now = time.time()
        with _CACHE_LOCK:
            cached = _CONTRACT_CACHE.get(today_key)
            if not cached or cached.get("expires_at", 0) <= now:
                return False
            self.instrument_map = dict(cached["instrument_map"])
            self.trading_symbol_map = dict(cached["trading_symbol_map"])
            self.strike_to_instrument = dict(cached["strike_to_instrument"])
            self.available_expiries = list(cached["available_expiries"])
            self.lot_size = int(cached.get("lot_size", engine_config.default_lot_size))
        self._sync_matrix_metadata()
        return bool(self.instrument_map)

    def _sync_matrix_metadata(self) -> None:
        if self.matrix and hasattr(self.matrix, "set_metadata"):
            curr_exp = self.available_expiries[0] if len(self.available_expiries) > 0 else None
            next_exp = self.available_expiries[1] if len(self.available_expiries) > 1 else None
            self.matrix.set_metadata(
                current_exp=curr_exp,
                next_exp=next_exp,
                lot_size=self.lot_size,
            )

    def _fetch_spot_rest(self) -> float:
        """Fetches live/closing NIFTY 50 spot via direct Upstox REST LTP endpoint."""
        resp = requests.get(
            f"{UPSTOX_API_BASE}/market-quote/ltp",
            params={"symbol": NIFTY_INDEX_KEY},
            headers=_upstox_headers(self.access_token),
            timeout=8,
        )
        _check_response_auth(resp)
        if resp.ok:
            data = resp.json().get("data") or {}
            for _, v in data.items():
                price = _extract_val(v, "last_price")
                if price and float(price) > 0:
                    self.spot = float(price)
                    return self.spot
        return self.spot

    def fetch_and_map_instruments(self, force_refresh: bool = False) -> None:
        """
        Loads NIFTY option contracts directly via Upstox REST API (/v2/option/contract).
        Automatically tags the closest expiry as 'current' and the second as 'nxt'.
        Uses an in-memory cache so warm serverless containers avoid repeated heavy downloads.
        """
        if not self.access_token:
            raise UpstoxTokenExpiredError("Upstox access token is missing.")

        if not force_refresh and self._apply_cached_contracts():
            return

        print("[Upstox Feed] Fetching active NIFTY option contracts via REST API...")

        # 1. Fetch live/closing spot first so required_strikes centers around real spot
        try:
            spot = self._fetch_spot_rest()
            if spot > 0:
                print(f"[Upstox Feed] Live NIFTY Spot: {spot}")
        except UpstoxTokenExpiredError:
            clear_profile_cache(self.access_token)
            raise
        except Exception as e:
            print(f"[Upstox Feed] Spot pre-fetch warning: {e}")

        if self.matrix and self.spot > 0:
            self.matrix.set_spot(self.spot)
            req = self.matrix.get_required_strikes()
            self.required_strikes = req["current"].union(req["next"])

        # 2. Fetch active option contracts
        resp = requests.get(
            f"{UPSTOX_API_BASE}/option/contract",
            params={"instrument_key": NIFTY_INDEX_KEY},
            headers=_upstox_headers(self.access_token),
            timeout=10,
        )
        _check_response_auth(resp)
        if not resp.ok:
            raise RuntimeError(f"Failed to fetch option contracts (HTTP {resp.status_code}): {resp.text[:160]}")

        contracts = resp.json().get("data") or []
        expiries = sorted({str(_extract_val(c, "expiry", ""))[:10] for c in contracts if _extract_val(c, "expiry")})
        self.available_expiries = expiries
        current_exp = expiries[0] if len(expiries) > 0 else ""
        next_exp = expiries[1] if len(expiries) > 1 else ""

        print(f"[Upstox Feed] Expiries detected -> Current: {current_exp}, Next: {next_exp}")

        inst_map: Dict[str, Tuple[float, str, str]] = {}
        sym_map: Dict[str, Tuple[float, str, str]] = {}
        strike_map: Dict[Tuple[str, float, str], str] = {}
        detected_lot = self.lot_size

        for c in contracts:
            exp_str = str(_extract_val(c, "expiry", ""))[:10]
            if exp_str not in (current_exp, next_exp):
                continue

            expiry_tag = "current" if exp_str == current_exp else "nxt"
            strike = float(_extract_val(c, "strike_price", 0.0) or 0.0)
            opt_type = str(_extract_val(c, "instrument_type", ""))  # 'CE' or 'PE'
            inst_key = str(_extract_val(c, "instrument_key", ""))
            trading_sym = str(_extract_val(c, "trading_symbol", "") or "")
            lot = _extract_val(c, "lot_size")
            if lot and int(lot) > 0:
                detected_lot = int(lot)

            if not inst_key or opt_type not in ("CE", "PE") or strike <= 0:
                continue

            meta = (strike, opt_type, expiry_tag)
            inst_map[inst_key] = meta
            if trading_sym:
                sym_map[trading_sym] = meta
                sym_map[f"NSE_FO:{trading_sym}"] = meta
            strike_map[(expiry_tag, strike, opt_type)] = inst_key

        self.instrument_map = inst_map
        self.trading_symbol_map = sym_map
        self.strike_to_instrument = strike_map
        self.lot_size = detected_lot
        self._sync_matrix_metadata()

        today_key = datetime.now(IST).strftime("%Y-%m-%d")
        with _CACHE_LOCK:
            _CONTRACT_CACHE[today_key] = {
                "instrument_map": dict(inst_map),
                "trading_symbol_map": dict(sym_map),
                "strike_to_instrument": dict(strike_map),
                "available_expiries": list(expiries),
                "lot_size": detected_lot,
                "expires_at": time.time() + CONTRACT_CACHE_TTL_SEC,
            }

        print(f"[Upstox Feed] Mapped {len(self.instrument_map)} contracts (lot_size={self.lot_size}) for {current_exp} & {next_exp}.")

    def _resolve_quote_mapping(self, response_key: str, q_data: Any) -> Optional[Tuple[float, str, str]]:
        """
        Matches an entry from Upstox /v2/market-quote/quotes back to (strike, opt_type, exp_tag).
        Upstox returns keys like 'NSE_FO:NIFTY26DEC25000CE' while the payload carries
        'instrument_token': 'NSE_FO|51834'.
        """
        inst_token = _extract_val(q_data, "instrument_token")
        if inst_token:
            mapped = self.instrument_map.get(str(inst_token))
            if mapped:
                return mapped

        mapped = self.instrument_map.get(response_key)
        if mapped:
            return mapped

        normalized = response_key.replace(":", "|")
        mapped = self.instrument_map.get(normalized)
        if mapped:
            return mapped

        mapped = self.trading_symbol_map.get(response_key)
        if mapped:
            return mapped

        symbol_field = _extract_val(q_data, "symbol")
        if symbol_field:
            mapped = self.trading_symbol_map.get(str(symbol_field))
            if mapped:
                return mapped

        if ":" in response_key:
            suffix = response_key.split(":", 1)[1]
            mapped = self.trading_symbol_map.get(suffix)
            if mapped:
                return mapped

        return None

    def fetch_quotes_snapshot(self) -> List[OptionQuote]:
        """
        Fetches live or closing option quotes + NIFTY 50 spot via Upstox REST API.
        Batches up to 450 instruments per HTTP request so warm Vercel polls take 1-2 API calls.
        """
        if not self.access_token:
            raise UpstoxTokenExpiredError("Upstox access token is missing.")

        if not self.instrument_map:
            self.fetch_and_map_instruments()

        if not self.instrument_map:
            return []

        # Collect required instrument keys (prefer active matrix strikes if available)
        req_strikes = self.required_strikes
        if self.matrix:
            req = self.matrix.get_required_strikes()
            req_strikes = req["current"].union(req["next"])
            self.required_strikes = req_strikes

        keys_to_fetch: List[str] = []
        seen_keys: Set[str] = set()
        for strike, opt_type in req_strikes:
            for tag in ("current", "nxt"):
                key = self.strike_to_instrument.get((tag, strike, opt_type))
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    keys_to_fetch.append(key)

        if not keys_to_fetch:
            keys_to_fetch = list(self.instrument_map.keys())[:250]

        # Include NIFTY 50 Index in the first batch to update spot in the same round-trip
        if NIFTY_INDEX_KEY not in seen_keys:
            keys_to_fetch.insert(0, NIFTY_INDEX_KEY)

        quotes_list: List[OptionQuote] = []
        spot_updated = False
        chunk_size = 450  # Upstox /v2/market-quote/quotes supports up to 500 symbols per call

        for i in range(0, len(keys_to_fetch), chunk_size):
            chunk = keys_to_fetch[i:i + chunk_size]
            resp = requests.get(
                f"{UPSTOX_API_BASE}/market-quote/quotes",
                params={"symbol": ",".join(chunk)},
                headers=_upstox_headers(self.access_token),
                timeout=10,
            )
            _check_response_auth(resp)
            if not resp.ok:
                print(f"[Upstox REST] quotes chunk HTTP {resp.status_code}: {resp.text[:160]}")
                continue

            data_dict = resp.json().get("data") or {}
            for resp_key, q_data in data_dict.items():
                inst_token = str(_extract_val(q_data, "instrument_token", "") or "")
                if inst_token == NIFTY_INDEX_KEY or "Nifty 50" in resp_key:
                    index_ltp = float(_extract_val(q_data, "last_price", 0.0) or 0.0)
                    if index_ltp > 0:
                        self.spot = index_ltp
                        spot_updated = True
                        if self.matrix:
                            self.matrix.set_spot(self.spot)
                    continue

                mapped_info = self._resolve_quote_mapping(resp_key, q_data)
                if not mapped_info:
                    continue

                strike, opt_type, exp_tag = mapped_info
                ltp = float(_extract_val(q_data, "last_price", 0.0) or 0.0)
                bid = 0.0
                ask = 0.0
                bid_qty = 0
                ask_qty = 0
                depth = _extract_val(q_data, "depth", None)
                if depth:
                    buy_list = _extract_val(depth, "buy", []) or []
                    sell_list = _extract_val(depth, "sell", []) or []
                    if buy_list:
                        bid = float(_extract_val(buy_list[0], "price", 0.0) or 0.0)
                        bid_qty = int(_extract_val(buy_list[0], "quantity", 0) or 0)
                    if sell_list:
                        ask = float(_extract_val(sell_list[0], "price", 0.0) or 0.0)
                        ask_qty = int(_extract_val(sell_list[0], "quantity", 0) or 0)

                # Off-market fallback (after 3:30 PM IST): order depth is 0.0; derive tight synthetic
                # bid/ask around official closing LTP so strategy spreads still display realistically.
                if (bid <= 0.0 or ask <= 0.0) and ltp > 0.0:
                    bid = round(max(0.05, ltp - 0.25), 2)
                    ask = round(ltp + 0.25, 2)

                if bid > 0.0 or ask > 0.0 or ltp > 0.0:
                    quotes_list.append(OptionQuote(
                        symbol=self.symbol,
                        strike=strike,
                        option_type=opt_type,
                        expiry=exp_tag,
                        bid=bid,
                        ask=ask,
                        ltp=ltp,
                        bid_qty=bid_qty,
                        ask_qty=ask_qty,
                        volume=int(_extract_val(q_data, "volume", 0) or 0),
                        oi=int(_extract_val(q_data, "oi", 0) or 0),
                    ))

        if not spot_updated:
            try:
                spot = self._fetch_spot_rest()
                if spot > 0 and self.matrix:
                    self.matrix.set_spot(spot)
            except UpstoxTokenExpiredError:
                raise
            except Exception as e:
                print(f"[Upstox REST] fallback spot fetch error: {e}")

        if quotes_list:
            self.dispatch_batch(quotes_list)

        return quotes_list

    def start(self):
        if not self.access_token:
            raise ValueError("Upstox access_token is missing! Set UPSTOX_ACCESS_TOKEN in .env.")

        if not self.instrument_map:
            self.fetch_and_map_instruments()

        # Populate initial closing/live quotes immediately via REST snapshot
        try:
            self.fetch_quotes_snapshot()
        except Exception as e:
            print(f"[Upstox Feed] Initial REST snapshot warning: {e}")

        # Build list of instrument keys to subscribe
        keys_to_subscribe = set()
        for strike, opt_type in self.required_strikes:
            for tag in ("current", "nxt"):
                key = self.strike_to_instrument.get((tag, strike, opt_type))
                if key:
                    keys_to_subscribe.add(key)

        if not keys_to_subscribe:
            keys_to_subscribe = set(list(self.instrument_map.keys())[:150])

        keys_list = list(keys_to_subscribe)

        if upstox_client is None or MarketDataStreamerV3 is None:
            print("[Upstox Feed] upstox-python-sdk not installed; starting REST polling fallback (2s interval)...")
            self._poll_running = True
            self._poll_thread = threading.Thread(target=self._rest_poll_loop, daemon=True)
            self._poll_thread.start()
            return

        print(f"[Upstox Feed] Initializing WebSocket streamer for {len(keys_list)} option instruments...")

        configuration = upstox_client.Configuration()
        configuration.access_token = self.access_token
        api_client = upstox_client.ApiClient(configuration)

        self.streamer = MarketDataStreamerV3(api_client)
        self.streamer.auto_reconnect(True, interval=2, retry_count=500)
        self.streamer.on(self.streamer.Event["OPEN"], self._on_open)
        self.streamer.on(self.streamer.Event["MESSAGE"], self._on_message)
        self.streamer.on(self.streamer.Event["ERROR"], self._on_error)
        self.streamer.on(self.streamer.Event["CLOSE"], self._on_close)

        if NIFTY_INDEX_KEY not in keys_list:
            keys_list.append(NIFTY_INDEX_KEY)

        self._keys_to_subscribe = keys_list
        threading.Thread(target=self.streamer.connect, daemon=True).start()

    def _rest_poll_loop(self):
        while self._poll_running:
            time.sleep(2.0)
            try:
                self.fetch_quotes_snapshot()
            except UpstoxTokenExpiredError as e:
                print(f"[Upstox REST Poll] {e} Stopping poll loop.")
                self._poll_running = False
                break
            except Exception as e:
                print(f"[Upstox REST Poll] Error: {e}")

    def _on_open(self):
        print(f"[Upstox Feed] WebSocket connected! Subscribing to {len(self._keys_to_subscribe)} instruments in FULL mode...")
        self._is_connected = True
        if self._keys_to_subscribe:
            self.streamer.subscribe(self._keys_to_subscribe, self.streamer.Mode["FULL"])

    def _on_message(self, message):
        feeds = message.get("feeds", {})
        batch = []

        # Check for NIFTY Index spot update
        if NIFTY_INDEX_KEY in feeds:
            nifty_feed = feeds[NIFTY_INDEX_KEY]
            ff = nifty_feed.get("fullFeed", {})
            idx_ff = ff.get("indexFF", {}) or ff.get("marketFF", {})
            nifty_ltp = float(idx_ff.get("ltpc", {}).get("ltp", 0.0))
            if nifty_ltp > 0:
                self.spot = nifty_ltp

        for inst_key, feed_data in feeds.items():
            if inst_key not in self.instrument_map:
                continue

            strike, opt_type, expiry_tag = self.instrument_map[inst_key]

            full_feed = feed_data.get("fullFeed", {})
            market_ff = full_feed.get("marketFF", {})
            market_level = market_ff.get("marketLevel", {})
            bid_ask_quote = market_level.get("bidAskQuote", [])

            ltp = float(market_ff.get("ltpc", {}).get("ltp", 0.0))

            best_bid = 0.0
            best_ask = 0.0
            bid_qty = 0
            ask_qty = 0

            for q in bid_ask_quote:
                bp = float(q.get("bidP", 0.0))
                bq = int(q.get("bidQ", 0))
                if bp > best_bid:
                    best_bid = bp
                    bid_qty = bq

                ap = float(q.get("askP", 0.0))
                aq = int(q.get("askQ", 0))
                if ap > 0 and (best_ask == 0.0 or ap < best_ask):
                    best_ask = ap
                    ask_qty = aq

            if best_bid > 0 or best_ask > 0 or ltp > 0:
                quote = OptionQuote(
                    symbol=self.symbol,
                    strike=strike,
                    option_type=opt_type,
                    expiry=expiry_tag,
                    bid=best_bid,
                    ask=best_ask,
                    ltp=ltp,
                    bid_qty=bid_qty,
                    ask_qty=ask_qty,
                )
                batch.append(quote)
                self.dispatch_quote(quote)

        if batch:
            self.dispatch_batch(batch)

    def _on_error(self, error):
        print(f"[Upstox Feed Error] {error}")

    def _on_close(self, code, reason):
        print(f"[Upstox Feed Closed] Code: {code}, Reason: {reason}")
        self._is_connected = False

    def stop(self):
        self._poll_running = False
        if self.streamer:
            try:
                self.streamer.disconnect()
            except Exception:
                pass
        self._is_connected = False
