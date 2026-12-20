"""
Live Chart Scanner — OANDA with yfinance fallback
FIX #59/#60/#61 working base + DUAL STAGE + get_current_spread + Bug Fixes (#1-#9) + Bug Fixes #10-#14
"""
import os
import sys
import logging
import threading
import requests
import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta
from typing import Optional, Any, Dict, List, Tuple
import time
import urllib3
import concurrent.futures

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("scanner")
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

# ---------- Config ----------
OANDA_API_KEY = os.environ.get("OANDA_API_KEY", "fac56b390858dae67276c78779aa037a-d39df1fb96dcfa1097476ec86e22e86f")
OANDA_BASE_URL = "https://api-fxpractice.oanda.com"
OANDA_INSECURE_RETRY = os.environ.get("OANDA_INSECURE_RETRY", "0").strip() == "1"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "9178114200:AAFiPUmLQwh2u2TAujibEtD53-1mkAfkg4s")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "7475843376")
TELEGRAM_ENABLED = True

_sent_alerts = set()
_stage1_last_alert: Dict[str, float] = {}
_alert_lock = threading.Lock()
_mss_history = []

# ---------- NEWS FILTER ----------
_news_cache = {"data": None, "ts": 0, "blocked_until": 0}
NEWS_CACHE_TTL = 14400
NEWS_BACKOFF_TIME = 3600

def is_news_blackout(symbol: str) -> Optional[str]:
    global _news_cache
    if "USD" not in symbol.upper() and "XAU" not in symbol.upper():
        return None
    now_ts = time.time()
    now_utc = datetime.now(timezone.utc)
    if now_ts < _news_cache.get("blocked_until", 0):
        return None
    if _news_cache["data"] and (now_ts - _news_cache["ts"]) < NEWS_CACHE_TTL:
        events = _news_cache["data"]
    else:
        def _fetch_news():
            from biquote import Biquote
            bq = Biquote()
            return bq.calendar(importance="high", countries="US")
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(_fetch_news)
        try:
            raw_events = future.result(timeout=4)
        except Exception as e:
            executor.shutdown(wait=False, cancel_futures=True)
            logger.warning(f"Failed to fetch Biquote news: {e}")
            _news_cache["blocked_until"] = now_ts + NEWS_BACKOFF_TIME
            return None
        else:
            executor.shutdown(wait=False, cancel_futures=True)
        try:
            events = []
            for e in raw_events:
                time_val = e.get("date") or e.get("time") or e.get("datetime")
                if not time_val:
                    continue
                if isinstance(time_val, datetime):
                    time_str = time_val.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    time_str = str(time_val).replace("T", " ").replace("Z", "")
                events.append({
                    "title": e.get("title") or e.get("event") or "High Impact News",
                    "date": time_str
                })
            _news_cache["data"] = events
            _news_cache["ts"] = now_ts
            logger.info(f"✅ Fetched {len(events)} high-impact events from Biquote")
        except Exception as e:
            logger.warning(f"Failed to parse Biquote news: {e}")
            _news_cache["blocked_until"] = now_ts + NEWS_BACKOFF_TIME
            return None
    for event in events:
        try:
            event_time_str = event.get("date")
            if not event_time_str:
                continue
            event_time = datetime.strptime(event_time_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            blackout_start = event_time - timedelta(minutes=30)
            blackout_end = event_time + timedelta(minutes=30)
            if blackout_start <= now_utc <= blackout_end:
                title = event.get("title", "High Impact News")
                return f"NEWS BLACKOUT: {title} at {event_time.strftime('%H:%M')} UTC"
        except Exception as e:
            logger.debug(f"Error parsing event time '{event_time_str}': {e}")
            continue
    return None

def fmt_price(price: float) -> str:
    if price > 500:
        return f"{price:.2f}"
    return f"{price:.5f}"

def send_telegram_alert(message: str):
    if not TELEGRAM_ENABLED or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    for attempt in range(3):
        try:
            r = requests.post(url, json=payload, timeout=5)
            if r.status_code == 200:
                return
            logger.warning(f"Telegram API error: {r.status_code} - {r.text}")
        except Exception as e:
            logger.warning(f"Telegram alert attempt {attempt+1} failed: {e}")
        time.sleep(1)

MIN_RR = 2.0
FORMING_TTL = 120
FAILURE_TTL = 180
_CACHE_MAX = 256
_ANALYZE_TTL = 90
_RESULT_TTL = 10
SPREAD_TTL = 60

INSTRUMENT_MAP = {
    "XAUUSD": "XAU_USD", "XAGUSD": "XAG_USD", "EURUSD": "EUR_USD", "GBPUSD": "GBP_USD",
    "USDJPY": "USD_JPY", "AUDUSD": "AUD_USD", "BTCUSD": "BTC_USD", "ETHUSD": "ETH_USD",
    "NAS100": "NAS100_USD", "US100": "NAS100_USD", "US30": "US30_USD", "JPN225": "JP225_USD",
    "DXY": "USD_INDEX"
}
GRANULARITY_MAP = {"15m": "M15", "1h": "H1", "4h": "H4", "1d": "D"}
YF_FALLBACK = {
    "XAUUSD": "GC=F", "XAGUSD": "SI=F", "EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X", "AUDUSD": "AUDUSD=X", "BTCUSD": "BTC-USD", "ETHUSD": "ETH-USD",
    "NAS100": "NQ=F", "US100": "NQ=F", "US30": "YM=F", "JPN225": "^N225",
    "DXY": "DX-Y.NYB"
}
YF_PERIOD = {"15m": "60d", "1h": "180d", "4h": "730d", "1d": "5y"}
CRYPTO_SYMBOLS = {"BTCUSD", "ETHUSD"}
INDEX_SYMBOLS = {"NAS100", "US100", "US30", "JPN225"}

_df_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
_bias_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_failure_cache: Dict[str, Tuple[float, bool]] = {}
_forming_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
_analyze_cache: Dict[str, Dict[str, Any]] = {}
_result_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_spread_cache: Dict[str, Tuple[float, float]] = {}
_cache_lock = threading.RLock()
_analyze_locks: Dict[str, threading.Lock] = {}
_analyze_locks_guard = threading.Lock()
_scan_sem = threading.Semaphore(6)

def _cache_get(cache: Dict, key: Any, ttl: float):
    with _cache_lock:
        if key in cache:
            ts, val = cache[key]
            if time.time() - ts < ttl:
                return val
    return None

def _cache_set(cache: Dict, key: Any, val: Any) -> None:
    with _cache_lock:
        cache[key] = (time.time(), val)
        if len(cache) > _CACHE_MAX:
            oldest = min(cache, key=lambda k: cache[k][0])
            cache.pop(oldest, None)

def _get_analyze_lock(symbol: str, timeframe: str) -> threading.Lock:
    key = f"{symbol.upper()}_{timeframe}"
    with _analyze_locks_guard:
        if key not in _analyze_locks:
            _analyze_locks[key] = threading.Lock()
        return _analyze_locks[key]

def _result_key(symbol: str, timeframe: str, use_ema_filter: bool, use_idm_filter: bool, use_htf_pd_filter: bool, use_dxy_filter: bool) -> str:
    return f"{symbol.upper()}_{timeframe}_{int(bool(use_ema_filter))}{int(bool(use_idm_filter))}{int(bool(use_htf_pd_filter))}{int(bool(use_dxy_filter))}"

def safe_float(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        if np.isnan(f) or np.isinf(f):
            return default
        return f
    except Exception:
        return default

def safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default

TF_PARAMS = {
    "15m": {"swing_left": 3, "swing_right": 3, "ob_impulse_mult": 1.2, "ob_range_mult": 1.0,
            "min_fvg_quality": 0.8, "max_pools": 6, "pool_min_range_pct": 0.05,
            "ob_max_size_atr_mult": 2.5, "mss_max_swing_age": 100},
    "1h": {"swing_left": 4, "swing_right": 4, "ob_impulse_mult": 1.3, "ob_range_mult": 1.1,
           "min_fvg_quality": 0.9, "max_pools": 5, "pool_min_range_pct": 0.10,
           "ob_max_size_atr_mult": 2.5, "mss_max_swing_age": 60},
    "4h": {"swing_left": 5, "swing_right": 5, "ob_impulse_mult": 1.5, "ob_range_mult": 1.2,
           "min_fvg_quality": 1.0, "max_pools": 4, "pool_min_range_pct": 0.20,
           "ob_max_size_atr_mult": 2.5, "mss_max_swing_age": 40},
    "1d": {"swing_left": 7, "swing_right": 7, "ob_impulse_mult": 1.7, "ob_range_mult": 1.4,
           "min_fvg_quality": 1.2, "max_pools": 3, "pool_min_range_pct": 0.30,
           "ob_max_size_atr_mult": 2.5, "mss_max_swing_age": 20},
}

def tf_params(timeframe: str) -> Dict[str, Any]:
    return TF_PARAMS.get(timeframe, TF_PARAMS["15m"])

try:
    from zoneinfo import ZoneInfo
    _NY_TZ = ZoneInfo("America/New_York")
    _LONDON_TZ = ZoneInfo("Europe/London")
except Exception:
    try:
        import pytz
        _NY_TZ = pytz.timezone("America/New_York")
        _LONDON_TZ = pytz.timezone("Europe/London")
    except Exception:
        _NY_TZ = None
        _LONDON_TZ = None
        logger.warning("zoneinfo/pytz unavailable; killzone times may be DST-inaccurate.")

def current_killzone(symbol: str = "") -> str:
    if symbol.upper() in CRYPTO_SYMBOLS:
        return "CRYPTO 24/7 🔥"
    now_utc = datetime.now(timezone.utc)
    now_est = now_utc.astimezone(_NY_TZ) if _NY_TZ is not None else now_utc - timedelta(hours=5)
    weekday = now_est.weekday()
    hour = now_est.hour
    if weekday == 5:
        return "OFF-SESSION (WEEKEND)"
    if weekday == 6 and hour < 17:
        return "OFF-SESSION (WEEKEND)"
    if weekday == 4 and hour >= 17:
        return "OFF-SESSION (WEEKEND)"
    if 2 <= hour < 5:
        return "LONDON KILLZONE 🔥"
    if 8 <= hour < 11:
        return "NY AM KILLZONE 🔥"
    if 13 <= hour < 16:
        return "NY PM KILLZONE"
    if 20 <= hour < 24 or hour < 1:
        return "ASIAN SESSION"
    return "OFF-SESSION"

def in_killzone(symbol: str = "") -> bool:
    if symbol.upper() in CRYPTO_SYMBOLS:
        return True
    return "KILLZONE" in current_killzone(symbol)

def oanda_request(url: str, headers: Dict[str, str], params: Optional[dict] = None,
                  retries: int = 1, allow_insecure: bool = False):
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=5, verify=True)
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                logger.warning("OANDA 429 rate-limited on %s", url)
                return None
            r.raise_for_status()
            return r
        except (requests.exceptions.ConnectionError, requests.exceptions.SSLError, requests.exceptions.Timeout):
            if attempt == 0 and allow_insecure:
                try:
                    logger.warning("OANDA retry with verify=False (OANDA_INSECURE_RETRY=1)")
                    r = requests.get(url, headers=headers, params=params, timeout=5, verify=False)
                    if r.status_code == 404:
                        return None
                    if r.status_code == 429:
                        logger.warning("OANDA 429 (insecure retry) on %s", url)
                        return None
                    r.raise_for_status()
                    return r
                except Exception as e:
                    logger.debug("OANDA retry (insecure) failed: %s", e)
            time.sleep(0.5)
        except requests.exceptions.HTTPError as e:
            logger.debug("OANDA HTTP error: %s", e)
            return None
        except Exception as e:
            logger.debug("OANDA unexpected error: %s", e)
            time.sleep(0.5)
    return None

def _forming_get(symbol: str, timeframe: str) -> Optional[dict]:
    key = (symbol.upper(), timeframe)
    with _cache_lock:
        entry = _forming_cache.get(key)
        if entry and (time.time() - entry["ts"]) < FORMING_TTL:
            return entry["data"]
    return None

def _forming_put(symbol: str, timeframe: str, data: dict) -> None:
    with _cache_lock:
        _forming_cache[(symbol.upper(), timeframe)] = {"data": data, "ts": time.time()}
        if len(_forming_cache) > _CACHE_MAX:
            oldest = min(_forming_cache, key=lambda k: _forming_cache[k]["ts"])
            _forming_cache.pop(oldest, None)

def fetch_from_oanda(symbol: str, timeframe: str) -> Tuple[Optional[pd.DataFrame], Optional[float], str]:
    if not OANDA_API_KEY:
        return None, None, "OANDA_API_KEY not set"
    instrument = INSTRUMENT_MAP.get(symbol.upper())
    granularity = GRANULARITY_MAP.get(timeframe, "H1")
    if not instrument:
        return None, None, "Unknown symbol"
    headers = {"Authorization": f"Bearer {OANDA_API_KEY}"}
    url = f"{OANDA_BASE_URL}/v3/instruments/{instrument}/candles"
    params = {"granularity": granularity, "count": 500, "price": "M"}
    r = oanda_request(url, headers, params, allow_insecure=OANDA_INSECURE_RETRY)
    if r is None:
        return None, None, "OANDA connection failed"
    try:
        candles_raw = r.json().get("candles", [])
    except Exception as e:
        return None, None, f"Invalid JSON: {e}"
    if not candles_raw:
        return None, None, "No candles returned"
    rows = []
    live_price = None
    for c in candles_raw:
        mid = c.get("mid", {})
        if not mid:
            continue
        complete = c.get("complete", True)
        if not complete:
            p = safe_float(mid.get("c", 0))
            if p > 0:
                live_price = p
                try:
                    _forming_put(symbol, timeframe, {
                        "time": pd.to_datetime(c["time"]),
                        "open": safe_float(mid["o"]),
                        "high": safe_float(mid["h"]),
                        "low": safe_float(mid["l"]),
                        "close": safe_float(mid["c"]),
                    })
                except Exception as e:
                    logger.debug("forming-candle cache write failed: %s", e)
            continue
        try:
            rows.append({
                "time": pd.to_datetime(c["time"]),
                "open": safe_float(mid["o"]),
                "high": safe_float(mid["h"]),
                "low": safe_float(mid["l"]),
                "close": safe_float(mid["c"]),
            })
        except Exception as e:
            logger.debug("skip malformed candle: %s", e)
            continue
    if len(rows) < 50:
        return None, None, "Not enough OANDA candles"
    df = pd.DataFrame(rows).set_index("time").sort_index()
    df = df[~df.index.duplicated(keep="last")].dropna()
    return df, live_price, "OANDA"

def fetch_from_yahoo(symbol: str, timeframe: str) -> Tuple[Optional[pd.DataFrame], Optional[float], str]:
    try:
        import yfinance as yf
    except ImportError:
        return None, None, "yfinance not installed"
    ticker = YF_FALLBACK.get(symbol.upper())
    if not ticker:
        return None, None, "No fallback ticker"
    if timeframe == "4h":
        yf_interval = "1h"
        yf_period = "730d"
        needs_resample = True
    else:
        yf_interval = timeframe
        yf_period = YF_PERIOD.get(timeframe, "180d")
        needs_resample = False
    def _download():
        return yf.download(ticker, period=yf_period, interval=yf_interval,
                           progress=False, auto_adjust=False, threads=False)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_download)
    try:
        df = future.result(timeout=6)
    except concurrent.futures.TimeoutError:
        executor.shutdown(wait=False, cancel_futures=True)
        return None, None, "Yahoo API Timed Out (Skipped)"
    except Exception as e:
        executor.shutdown(wait=False, cancel_futures=True)
        return None, None, f"Yahoo error: {str(e)[:100]}"
    else:
        executor.shutdown(wait=False, cancel_futures=True)
    try:
        if df is None or df.empty:
            return None, None, "Yahoo returned no data"
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df.columns = [c.lower() for c in df.columns]
        df = df[["open", "high", "low", "close"]].dropna()
        if needs_resample:
            df = df.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        if len(df) < 50:
            return None, None, "Yahoo not enough data"
        return df, None, "YAHOO (fallback)"
    except Exception as e:
        return None, None, f"Yahoo error: {str(e)[:100]}"

def fetch_data_with_live(symbol: str, timeframe: str) -> Tuple[Optional[pd.DataFrame], Optional[float], str, bool]:
    df, live_px, src = fetch_from_oanda(symbol, timeframe)
    if df is not None:
        if symbol.upper() == "XAUUSD" and safe_float(df["close"].values[-1]) < 1000:
            logger.warning("Corrupted OANDA data for XAUUSD. Rejecting.")
        else:
            return df, live_px, src, bool(live_px and live_px > 0)
    if symbol.upper() in INDEX_SYMBOLS:
        return None, None, "OANDA failed (Market Closed or Wrong Ticker)", False
    df2, _, src2 = fetch_from_yahoo(symbol, timeframe)
    if df2 is not None:
        last_close = safe_float(df2["close"].values[-1])
        if symbol.upper() == "XAUUSD" and last_close < 1000:
            logger.warning("Corrupted YAHOO data for XAUUSD. Rejecting.")
            return None, None, "Corrupted Data (Price < 1000)", False
        return df2, last_close, src2, False
    return None, None, f"{src} / {src2}", False

def _fetch_with_live_cached(symbol: str, timeframe: str) -> Tuple[Optional[pd.DataFrame], Optional[float], str, bool]:
    key = f"{symbol.upper()}_{timeframe}"
    with _cache_lock:
        entry = _analyze_cache.get(key)
        if entry and (time.time() - entry["ts"]) < _ANALYZE_TTL:
            return entry["df"], entry["live_px"], entry["source"], entry["is_tick"]
    df, live_px, source, is_tick = fetch_data_with_live(symbol, timeframe)
    with _cache_lock:
        _analyze_cache[key] = {"df": df, "live_px": live_px, "source": source, "is_tick": is_tick, "ts": time.time()}
        if len(_analyze_cache) > _CACHE_MAX:
            oldest = min(_analyze_cache, key=lambda k: _analyze_cache[k]["ts"])
            _analyze_cache.pop(oldest, None)
    return df, live_px, source, is_tick

def fetch_data(symbol: str, timeframe: str) -> Tuple[Optional[pd.DataFrame], str]:
    df, _, src, _ = fetch_data_with_live(symbol, timeframe)
    return df, src

def fetch_live_price(symbol: str, timeframe: str) -> Optional[float]:
    _, live_px, _, _ = fetch_data_with_live(symbol, timeframe)
    return live_px

def fetch_data_cached(symbol: str, timeframe: str, ttl: int = 300) -> Tuple[pd.DataFrame, str]:
    key = f"{symbol}_{timeframe}"
    cached = _cache_get(_df_cache, key, ttl)
    if cached is not None:
        return cached, "CACHE"
    if _cache_get(_failure_cache, key, FAILURE_TTL) is not None:
        return pd.DataFrame(), "CACHE_FAILURE"
    df, _, src, _ = fetch_data_with_live(symbol, timeframe)
    if df is None or df.empty:
        _cache_set(_failure_cache, key, True)
        return pd.DataFrame(), src
    _cache_set(_df_cache, key, df)
    return df, src

# ==========================================
# get_current_spread — OANDA BA candles, cached 60s
# ==========================================
def get_current_spread(symbol: str) -> float:
    key = symbol.upper()
    with _cache_lock:
        entry = _spread_cache.get(key)
        if entry and (time.time() - entry[0]) < SPREAD_TTL:
            return entry[1]

    instrument = INSTRUMENT_MAP.get(symbol.upper())
    if not instrument or not OANDA_API_KEY:
        return 0.0

    headers = {"Authorization": f"Bearer {OANDA_API_KEY}"}
    url = f"{OANDA_BASE_URL}/v3/instruments/{instrument}/candles"
    params = {"granularity": "M1", "count": 1, "price": "BA"}

    r = oanda_request(url, headers, params, allow_insecure=OANDA_INSECURE_RETRY)
    if r is None:
        return 0.0

    try:
        candles = r.json().get("candles", [])
        if not candles:
            return 0.0
        c = candles[-1]
        bid_obj = c.get("bid", {})
        ask_obj = c.get("ask", {})
        bid = safe_float(bid_obj.get("c", 0))
        ask = safe_float(ask_obj.get("c", 0))
        if bid > 0 and ask > 0 and ask > bid:
            spread = ask - bid
            with _cache_lock:
                _spread_cache[key] = (time.time(), spread)
            return spread
    except Exception as e:
        logger.debug("get_current_spread failed for %s: %s", symbol, e)

    return 0.0
# ==========================================

def find_swings(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    params = tf_params(timeframe)
    left = params["swing_left"]
    right = params["swing_right"]
    df = df.copy()
    highs = df["high"].values
    lows = df["low"].values
    n = len(df)
    sh_raw = np.zeros(n, dtype=bool)
    sl_raw = np.zeros(n, dtype=bool)
    for i in range(left, n - right):
        window_h = highs[i - left:i + right + 1]
        window_l = lows[i - left:i + right + 1]
        if np.isclose(highs[i], window_h.max()):
            sh_raw[i] = True
        if np.isclose(lows[i], window_l.min()):
            sl_raw[i] = True
    def _dedupe_plateaus(marks: np.ndarray) -> np.ndarray:
        out = np.zeros_like(marks)
        idx = np.where(marks)[0]
        if len(idx) == 0:
            return out
        splits = np.where(np.diff(idx) > 1)[0] + 1
        groups = np.split(idx, splits)
        for g in groups:
            out[g[len(g) // 2]] = True
        return out
    df["sh"] = _dedupe_plateaus(sh_raw)
    df["sl"] = _dedupe_plateaus(sl_raw)
    return df

def detect_structure(df: pd.DataFrame) -> Dict[str, Any]:
    sh_idx = [i for i, v in enumerate(df["sh"].values) if v]
    sl_idx = [i for i, v in enumerate(df["sl"].values) if v]
    sh_prices = [safe_float(df["high"].values[i]) for i in sh_idx]
    sl_prices = [safe_float(df["low"].values[i]) for i in sl_idx]
    if len(sh_prices) < 2 or len(sl_prices) < 2:
        return {"trend": "RANGING", "swing_highs": [], "swing_lows": [],
                "bos": None, "choch": None, "last_high": None,
                "last_low": None, "prev_high": None, "prev_low": None}
    highs = sh_prices[-3:]
    lows = sl_prices[-3:]
    hh = len(highs) >= 2 and highs[-1] > highs[-2]
    hl = len(lows) >= 2 and lows[-1] > lows[-2]
    lh = len(highs) >= 2 and highs[-1] < highs[-2]
    ll = len(lows) >= 2 and lows[-1] < lows[-2]
    if hl and not ll:
        trend = "BULLISH"
    elif lh and not hh:
        trend = "BEARISH"
    elif hh and hl:
        trend = "BULLISH"
    elif lh and ll:
        trend = "BEARISH"
    else:
        trend = "RANGING"
    last_high = safe_float(highs[-1]) if highs else None
    prev_high = safe_float(highs[-2]) if len(highs) >= 2 else None
    last_low = safe_float(lows[-1]) if lows else None
    prev_low = safe_float(lows[-2]) if len(lows) >= 2 else None
    last_close = safe_float(df["close"].values[-1])
    bos = None
    choch = None
    if trend == "BULLISH" and last_high and last_close > last_high:
        bos = {"type": "BOS_BULL", "level": last_high}
    elif trend == "BEARISH" and last_low and last_close < last_low:
        bos = {"type": "BOS_BEAR", "level": last_low}
    elif trend == "BULLISH" and prev_low and last_close < prev_low:
        choch = {"type": "CHOCH_BEAR", "level": prev_low}
    elif trend == "BEARISH" and prev_high and last_close > prev_high:
        choch = {"type": "CHOCH_BULL", "level": prev_high}
    sh_out = [{"index": safe_int(sh_idx[i]), "price": safe_float(sh_prices[i])}
              for i in range(max(0, len(sh_idx) - 10), len(sh_idx))]
    sl_out = [{"index": safe_int(sl_idx[i]), "price": safe_float(sl_prices[i])}
              for i in range(max(0, len(sl_idx) - 10), len(sl_idx))]
    return {"trend": trend, "last_high": last_high, "prev_high": prev_high,
            "last_low": last_low, "prev_low": prev_low, "bos": bos, "choch": choch,
            "swing_highs": sh_out, "swing_lows": sl_out}

def find_break_bar(closes: np.ndarray, level: float, bullish: bool, start: int) -> int:
    n = len(closes)
    start = max(0, min(start, n))
    for i in range(start, n):
        c = safe_float(closes[i])
        if (bullish and c > level) or (not bullish and c < level):
            return i
    return n - 1

def detect_mss(df: pd.DataFrame, structure: Dict[str, Any], timeframe: str = "15m") -> Optional[dict]:
    sh = structure["swing_highs"]
    sl = structure["swing_lows"]
    if not sh or not sl:
        return None
    last_close = safe_float(df["close"].values[-1])
    atr = safe_float((df["high"] - df["low"]).rolling(14).mean().iloc[-1], 0.5)
    if atr <= 0:
        return None
    params = tf_params(timeframe)
    max_swing_age = params.get("mss_max_swing_age", 100)
    max_trigger_distance = atr * 1.5
    n = len(df)
    closes = df["close"].values
    last_high = sh[-1]
    last_low = sl[-1]
    prev_high_price = structure.get("prev_high")
    prev_low_price = structure.get("prev_low")
    mss = None
    if last_low["index"] > last_high["index"]:
        if (n - 1 - safe_int(last_high["index"])) > max_swing_age:
            return None
        target_high = safe_float(last_high["price"])
        if last_close > target_high:
            break_idx = find_break_bar(closes, target_high, True, safe_int(last_high["index"]) + 1)
            mss = {"type": "MSS_BULL", "level": target_high, "break_index": break_idx,
                   "description": f"Price closed above swing high at {target_high:.2f} — bullish reversal confirmed"}
        elif prev_high_price and len(sh) >= 2:
            prev_high_idx = safe_int(sh[-2]["index"])
            if (n - 1 - prev_high_idx) <= max_swing_age:
                distance = abs(prev_high_price - last_close)
                if last_close > prev_high_price and distance <= max_trigger_distance:
                    break_idx = find_break_bar(closes, prev_high_price, True, prev_high_idx + 1)
                    mss = {"type": "MSS_BULL", "level": safe_float(prev_high_price), "break_index": break_idx,
                           "description": f"Price closed above prior swing high at {prev_high_price:.2f} — early bullish shift"}
    elif last_high["index"] > last_low["index"]:
        if (n - 1 - safe_int(last_low["index"])) > max_swing_age:
            return None
        target_low = safe_float(last_low["price"])
        if last_close < target_low:
            break_idx = find_break_bar(closes, target_low, False, safe_int(last_low["index"]) + 1)
            mss = {"type": "MSS_BEAR", "level": target_low, "break_index": break_idx,
                   "description": f"Price closed below swing low at {target_low:.2f} — bearish reversal confirmed"}
        elif prev_low_price and len(sl) >= 2:
            prev_low_idx = safe_int(sl[-2]["index"])
            if (n - 1 - prev_low_idx) <= max_swing_age:
                distance = abs(last_close - prev_low_price)
                if last_close < prev_low_price and distance <= max_trigger_distance:
                    break_idx = find_break_bar(closes, prev_low_price, False, prev_low_idx + 1)
                    mss = {"type": "MSS_BEAR", "level": safe_float(prev_low_price), "break_index": break_idx,
                           "description": f"Price closed below prior swing low at {prev_low_price:.2f} — early bearish shift"}
    if mss:
        break_candle = df.iloc[mss["break_index"]]
        total_range = safe_float(break_candle["high"]) - safe_float(break_candle["low"])
        if total_range > 0:
            if mss["type"] == "MSS_BULL":
                upper_wick = safe_float(break_candle["high"]) - max(safe_float(break_candle["open"]), safe_float(break_candle["close"]))
                if upper_wick > (total_range * 0.4):
                    mss["quality"] = "weak"
            elif mss["type"] == "MSS_BEAR":
                lower_wick = min(safe_float(break_candle["open"]), safe_float(break_candle["close"])) - safe_float(break_candle["low"])
                if lower_wick > (total_range * 0.4):
                    mss["quality"] = "weak"
    return mss

def detect_recent_sweep(df: pd.DataFrame, structure: Dict[str, Any], lookback: int = 40) -> Optional[dict]:
    sh = structure.get("swing_highs", [])
    sl = structure.get("swing_lows", [])
    if not sh and not sl:
        return None
    n = len(df)
    if n < 5:
        return None
    start = max(1, n - lookback)
    recent_sweeps = []
    for i in range(start, n):
        row = df.iloc[i]
        close = safe_float(row["close"])
        high = safe_float(row["high"])
        low = safe_float(row["low"])
        if close <= 0:
            continue
        for h in sh:
            hi_idx = safe_int(h["index"])
            if hi_idx >= i:
                continue
            swept_price = safe_float(h["price"])
            if swept_price <= 0:
                continue
            if high > swept_price and close < swept_price:
                recent_sweeps.append({"type": "BSL_SWEEP", "index": i, "swept_price": swept_price, "swing_index": hi_idx})
                break
        for l in sl:
            li_idx = safe_int(l["index"])
            if li_idx >= i:
                continue
            swept_price = safe_float(l["price"])
            if swept_price <= 0:
                continue
            if low < swept_price and close > swept_price:
                recent_sweeps.append({"type": "SSL_SWEEP", "index": i, "swept_price": swept_price, "swing_index": li_idx})
                break
    if not recent_sweeps:
        return None
    bsl_list = [s for s in recent_sweeps if s["type"] == "BSL_SWEEP"]
    ssl_list = [s for s in recent_sweeps if s["type"] == "SSL_SWEEP"]
    return {"latest": recent_sweeps[-1], "bsl": bsl_list[-1] if bsl_list else None, "ssl": ssl_list[-1] if ssl_list else None}

def get_previous_day_hl(symbol: str) -> Tuple[Optional[float], Optional[float]]:
    try:
        d1_df, _ = fetch_data_cached(symbol, "1d", ttl=1800)
        if d1_df is None or len(d1_df) < 2:
            return None, None
        now_utc_date = datetime.now(timezone.utc).date()
        for i in range(len(d1_df) - 1, -1, -1):
            ts = d1_df.index[i]
            try:
                ts_date = ts.date() if hasattr(ts, "date") else None
            except Exception:
                ts_date = None
            if ts_date is not None and ts_date < now_utc_date:
                row = d1_df.iloc[i]
                return safe_float(row["high"]), safe_float(row["low"])
    except Exception as e:
        logger.warning("get_previous_day_hl failed for %s: %s", symbol, e)
    return None, None

def get_daily_open(symbol: str) -> Optional[float]:
    try:
        d1_df, _ = fetch_data_cached(symbol, "1d", ttl=1800)
        if d1_df is not None and not d1_df.empty:
            return safe_float(d1_df["open"].values[-1])
    except Exception as e:
        logger.warning("get_daily_open failed for %s: %s", symbol, e)
    return None

def get_session_ranges(df: pd.DataFrame, symbol: str = "", timeframe: str = "15m") -> Dict[str, Any]:
    if symbol.upper() in CRYPTO_SYMBOLS or timeframe in ("4h", "1d"):
        return {}
    try:
        ts0 = df.index[0]
        if getattr(ts0, "tzinfo", None) is None:
            idx_ts = np.array([int(t.replace(tzinfo=timezone.utc).timestamp()) for t in df.index], dtype=np.int64)
        else:
            idx_ts = np.array([int(t.timestamp()) for t in df.index], dtype=np.int64)
    except Exception as e:
        logger.warning("session range index conversion failed: %s", e)
        return {}
    now_utc = datetime.now(timezone.utc)
    now_ts = int(now_utc.timestamp())
    today_start_utc = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_ts = int(today_start_utc.timestamp())
    sessions_def = {"ASIA": (0, 8, None), "LONDON": (8, 17, _LONDON_TZ), "NY": (8, 17, _NY_TZ)}
    highs = df["high"].values
    lows = df["low"].values
    result: Dict[str, Any] = {}
    for name, (start_h, end_h, tz) in sessions_def.items():
        if tz is not None:
            try:
                local_now = now_utc.astimezone(tz)
                start_local = local_now.replace(hour=start_h, minute=0, second=0, microsecond=0)
                end_local = local_now.replace(hour=end_h, minute=0, second=0, microsecond=0)
                start_ts = int(start_local.timestamp())
                end_ts = int(end_local.timestamp())
            except Exception:
                start_ts = today_start_ts + start_h * 3600
                end_ts = today_start_ts + end_h * 3600
        else:
            start_ts = today_start_ts + start_h * 3600
            end_ts = today_start_ts + end_h * 3600
        if now_ts < start_ts:
            continue
        effective_end_ts = min(end_ts, now_ts)
        mask = (idx_ts >= start_ts) & (idx_ts < effective_end_ts)
        if not mask.any():
            continue
        result[name] = {
            "high": safe_float(np.max(highs[mask])), "low": safe_float(np.min(lows[mask])),
            "start": int(start_ts), "end": int(effective_end_ts), "ongoing": bool(now_ts < end_ts),
        }
    return result

def compute_dealing_range(df: pd.DataFrame, structure: Dict[str, Any], timeframe: str) -> Optional[dict]:
    atr = safe_float((df["high"] - df["low"]).rolling(14).mean().iloc[-1], 0.5)
    if atr <= 0:
        return None
    sh = structure.get("swing_highs", [])
    sl = structure.get("swing_lows", [])
    swings = []
    for h in sh:
        swings.append({"index": safe_int(h["index"]), "price": safe_float(h["price"]), "type": "H"})
    for l in sl:
        swings.append({"index": safe_int(l["index"]), "price": safe_float(l["price"]), "type": "L"})
    swings.sort(key=lambda s: s["index"])
    if len(swings) >= 2:
        for i in range(len(swings) - 1, 0, -1):
            a = swings[i]
            for j in range(i - 1, -1, -1):
                b = swings[j]
                if b["type"] == a["type"]:
                    continue
                distance = abs(a["price"] - b["price"])
                if distance >= atr * 3.0:
                    high = max(a["price"], b["price"])
                    low = min(a["price"], b["price"])
                    return {"high": high, "low": low, "mid": (high + low) / 2,
                            "start_index": b["index"], "end_index": a["index"],
                            "size_atr": distance / atr, "fallback": False}
    n = len(df)
    sub = df.iloc[max(0, n - 100):]
    high = safe_float(sub["high"].max())
    low = safe_float(sub["low"].min())
    if high > low:
        return {"high": high, "low": low, "mid": (high + low) / 2,
                "start_index": max(0, n - 100), "end_index": n - 1,
                "size_atr": (high - low) / atr, "fallback": True}
    return None

def count_ob_touches(df: pd.DataFrame, impulse_index: int, ob_top: float, ob_bottom: float) -> int:
    touches = 0
    in_zone = False
    start = min(impulse_index + 1, len(df) - 1)
    for i in range(start, len(df)):
        row = df.iloc[i]
        touched = (row["low"] <= ob_top) and (row["high"] >= ob_bottom)
        if touched and not in_zone:
            touches += 1
            in_zone = True
        elif not touched:
            in_zone = False
    return touches

def _ranges_overlap(a_top: float, a_bottom: float, b_top: float, b_bottom: float, threshold: float = 0.5) -> bool:
    a_hi, a_lo = max(a_top, a_bottom), min(a_top, a_bottom)
    b_hi, b_lo = max(b_top, b_bottom), min(b_top, b_bottom)
    a_size = a_hi - a_lo
    b_size = b_hi - b_lo
    if a_size <= 0 or b_size <= 0:
        return False
    overlap_hi = min(a_hi, b_hi)
    overlap_lo = max(a_lo, b_lo)
    if overlap_hi <= overlap_lo:
        return False
    return ((overlap_hi - overlap_lo) / min(a_size, b_size)) >= threshold

def find_order_blocks(df: pd.DataFrame, timeframe: str, lookback: int = 300) -> List[dict]:
    params = tf_params(timeframe)
    impulse_mult = params["ob_impulse_mult"]
    range_mult = params["ob_range_mult"]
    max_ob_atr = params["ob_max_size_atr_mult"]
    obs = []
    body = (df["close"] - df["open"]).abs()
    avg_body = body.rolling(30).mean()
    atr = (df["high"] - df["low"]).rolling(14).mean()
    start = max(4, len(df) - lookback)
    for i in range(start, len(df)):
        c = df.iloc[i]
        a = avg_body.iloc[i]
        atr_v = atr.iloc[i]
        if pd.isna(a) or pd.isna(atr_v) or a == 0:
            continue
        cur_body = abs(c["close"] - c["open"])
        cur_range = c["high"] - c["low"]
        if not (cur_body > a * impulse_mult and cur_range > atr_v * range_mult):
            continue
        impulse_bullish = c["close"] > c["open"]
        ob_idx = None
        for k in range(1, 4):
            j = i - k
            if j < 0:
                break
            candidate = df.iloc[j]
            candidate_bullish = candidate["close"] > candidate["open"]
            if impulse_bullish and not candidate_bullish:
                ob_idx = j
                break
            elif not impulse_bullish and candidate_bullish:
                ob_idx = j
                break
        if ob_idx is None:
            continue
        ob_candle = df.iloc[ob_idx]
        impulse_ratio = safe_float(cur_body / a)
        ob_top = safe_float(ob_candle["high"])
        ob_bottom = safe_float(ob_candle["low"])
        if (ob_top - ob_bottom) > atr_v * max_ob_atr:
            continue
        touches = count_ob_touches(df, i, ob_top, ob_bottom)
        obs.append({"type": "OB_BULL" if impulse_bullish else "OB_BEAR", "index": ob_idx,
                    "impulse_index": i, "top": ob_top, "bottom": ob_bottom,
                    "label": "Bullish OB" if impulse_bullish else "Bearish OB",
                    "impulse": impulse_ratio, "quality": impulse_ratio, "touches": touches})
    kept = []
    bull_count = 0
    bear_count = 0
    for ob in reversed(obs):
        if ob["type"] == "OB_BULL" and bull_count >= 2:
            continue
        if ob["type"] == "OB_BEAR" and bear_count >= 2:
            continue
        if any(_ranges_overlap(ob["top"], ob["bottom"], k["top"], k["bottom"]) for k in kept):
            continue
        kept.append(ob)
        if ob["type"] == "OB_BULL":
            bull_count += 1
        else:
            bear_count += 1
        if bull_count >= 2 and bear_count >= 2:
            break
    return kept

# ==========================================
# BUG FIX #10: find_breaker_blocks accepts obs param to prevent duplication
# ==========================================
def find_breaker_blocks(df: pd.DataFrame, timeframe: str, lookback: int = 300, obs: Optional[List[dict]] = None) -> List[dict]:
    base_obs = obs if obs is not None else find_order_blocks(df, timeframe, lookback)
    breakers = []
    for ob in base_obs:
        start_i = ob["impulse_index"] + 1
        end_i = len(df)
        is_broken = False
        if ob["type"] == "OB_BEAR":
            for j in range(start_i, end_i):
                if safe_float(df.iloc[j]["close"]) > ob["top"]:
                    is_broken = True
                    ob["type"] = "BREAKER_BULL"
                    ob["label"] = "Bullish Breaker"
                    break
        elif ob["type"] == "OB_BULL":
            for j in range(start_i, end_i):
                if safe_float(df.iloc[j]["close"]) < ob["bottom"]:
                    is_broken = True
                    ob["type"] = "BREAKER_BEAR"
                    ob["label"] = "Bearish Breaker"
                    break
        if is_broken:
            breakers.append(ob)
    return breakers
# ==========================================

def detect_sfp(df: pd.DataFrame, structure: Dict[str, Any]) -> Optional[dict]:
    sh = structure.get("swing_highs", [])
    sl = structure.get("swing_lows", [])
    if not sh or not sl:
        return None
    n = len(df)
    if n < 2:
        return None
    last_candle = df.iloc[-1]
    if sh:
        recent_sh = sh[-1]
        if safe_float(last_candle["high"]) > safe_float(recent_sh["price"]) and safe_float(last_candle["close"]) < safe_float(recent_sh["price"]):
            rng = safe_float(last_candle["high"]) - safe_float(last_candle["low"])
            upper_wick = safe_float(last_candle["high"]) - max(safe_float(last_candle["open"]), safe_float(last_candle["close"]))
            if rng > 0 and (upper_wick / rng) > 0.4:
                return {"type": "BEARISH_SFP", "level": safe_float(recent_sh["price"]), "index": n - 1}
    if sl:
        recent_sl = sl[-1]
        if safe_float(last_candle["low"]) < safe_float(recent_sl["price"]) and safe_float(last_candle["close"]) > safe_float(recent_sl["price"]):
            rng = safe_float(last_candle["high"]) - safe_float(last_candle["low"])
            lower_wick = min(safe_float(last_candle["open"]), safe_float(last_candle["close"])) - safe_float(last_candle["low"])
            if rng > 0 and (lower_wick / rng) > 0.4:
                return {"type": "BULLISH_SFP", "level": safe_float(recent_sl["price"]), "index": n - 1}
    return None

def find_fvgs(df: pd.DataFrame, timeframe: str, lookback: int = 300) -> List[dict]:
    params = tf_params(timeframe)
    min_quality = params["min_fvg_quality"]
    fvgs = []
    atr_series = (df["high"] - df["low"]).rolling(14).mean()
    start = max(2, len(df) - lookback)
    for i in range(start, len(df)):
        c1 = df.iloc[i - 2]
        c3 = df.iloc[i]
        atr_v = safe_float(atr_series.iloc[i], 1.0)
        if c1["high"] < c3["low"]:
            size = safe_float(c3["low"] - c1["high"])
            quality = size / atr_v if atr_v > 0 else 0
            if min_quality <= quality <= 3.0:
                fvgs.append({"type": "FVG_BULL", "index": i - 1, "top": safe_float(c3["low"]),
                             "bottom": safe_float(c1["high"]), "label": "Bullish FVG",
                             "size": size, "quality": quality, "touches": 0})
        if c1["low"] > c3["high"]:
            size = safe_float(c1["low"] - c3["high"])
            quality = size / atr_v if atr_v > 0 else 0
            if min_quality <= quality <= 3.0:
                fvgs.append({"type": "FVG_BEAR", "index": i - 1, "top": safe_float(c1["low"]),
                             "bottom": safe_float(c3["high"]), "label": "Bearish FVG",
                             "size": size, "quality": quality, "touches": 0})
    fresh = []
    for fvg in reversed(fvgs):
        filled = False
        for j in range(fvg["index"] + 2, len(df)):
            row = df.iloc[j]
            if row["low"] <= fvg["bottom"] and row["high"] >= fvg["top"]:
                filled = True
                break
        if not filled:
            fresh.append(fvg)
        if len(fresh) >= 2:
            break
    return fresh

def find_inversion_fvgs(df: pd.DataFrame, timeframe: str, lookback: int = 300) -> List[dict]:
    params = tf_params(timeframe)
    min_quality = params["min_fvg_quality"]
    ifvgs = []
    atr_series = (df["high"] - df["low"]).rolling(14).mean()
    start = max(2, len(df) - lookback)
    for i in range(start, len(df)):
        c1 = df.iloc[i - 2]
        c3 = df.iloc[i]
        atr_v = safe_float(atr_series.iloc[i], 1.0)
        if c1["high"] < c3["low"]:
            size = safe_float(c3["low"] - c1["high"])
            quality = size / atr_v if atr_v > 0 else 0
            if min_quality <= quality <= 3.0:
                top = safe_float(c3["low"])
                bottom = safe_float(c1["high"])
                broken = False
                for j in range(i + 1, len(df)):
                    if safe_float(df.iloc[j]["close"]) < bottom:
                        broken = True
                        break
                if broken:
                    ifvgs.append({"type": "IFVG_BEAR", "index": i - 1, "top": top, "bottom": bottom,
                                  "label": "Bearish IFVG", "size": size, "quality": quality, "touches": 0})
        if c1["low"] > c3["high"]:
            size = safe_float(c1["low"] - c3["high"])
            quality = size / atr_v if atr_v > 0 else 0
            if min_quality <= quality <= 3.0:
                top = safe_float(c1["low"])
                bottom = safe_float(c3["high"])
                broken = False
                for j in range(i + 1, len(df)):
                    if safe_float(df.iloc[j]["close"]) > top:
                        broken = True
                        break
                if broken:
                    ifvgs.append({"type": "IFVG_BULL", "index": i - 1, "top": top, "bottom": bottom,
                                  "label": "Bullish IFVG", "size": size, "quality": quality, "touches": 0})
    return ifvgs[-2:]

def find_liquidity_pools(df: pd.DataFrame, structure: Dict[str, Any], timeframe: str) -> List[dict]:
    params = tf_params(timeframe)
    min_range_pct = params["pool_min_range_pct"]
    max_pools = params["max_pools"]
    pools = []
    sh = structure["swing_highs"]
    sl = structure["swing_lows"]
    last_price = safe_float(df["close"].values[-1])
    def swing_qualifies(price_a: float, price_b: float) -> bool:
        if price_a == 0:
            return False
        return (abs(price_a - price_b) / price_a * 100) < 0.15
    def swing_is_significant(price: float) -> bool:
        if price == 0 or last_price == 0:
            return False
        return abs(price - last_price) / last_price * 100 >= min_range_pct
    bsl_candidates = [s for s in sh if s["price"] > last_price and swing_is_significant(s["price"])]
    used = set()
    for i in range(len(bsl_candidates)):
        if i in used:
            continue
        for j in range(i + 1, len(bsl_candidates)):
            if j in used:
                continue
            if swing_qualifies(bsl_candidates[i]["price"], bsl_candidates[j]["price"]):
                pools.append({"type": "BSL", "price": max(bsl_candidates[i]["price"], bsl_candidates[j]["price"]),
                              "index": max(bsl_candidates[i]["index"], bsl_candidates[j]["index"]),
                              "label": "Buy-side Liquidity"})
                used.add(i)
                used.add(j)
                break
    ssl_candidates = [s for s in sl if s["price"] < last_price and swing_is_significant(s["price"])]
    used = set()
    for i in range(len(ssl_candidates)):
        if i in used:
            continue
        for j in range(i + 1, len(ssl_candidates)):
            if j in used:
                continue
            if swing_qualifies(ssl_candidates[i]["price"], ssl_candidates[j]["price"]):
                pools.append({"type": "SSL", "price": min(ssl_candidates[i]["price"], ssl_candidates[j]["price"]),
                              "index": max(ssl_candidates[i]["index"], ssl_candidates[j]["index"]),
                              "label": "Sell-side Liquidity"})
                used.add(i)
                used.add(j)
                break
    bsl_out = sorted([p for p in pools if p["type"] == "BSL"], key=lambda p: p["price"])[:max_pools]
    ssl_out = sorted([p for p in pools if p["type"] == "SSL"], key=lambda p: p["price"], reverse=True)[:max_pools]
    return bsl_out + ssl_out

def premium_discount(df: pd.DataFrame, structure: Dict[str, Any], current_price: Optional[float] = None,
                     dealing_range: Optional[dict] = None) -> Optional[dict]:
    if dealing_range:
        high = safe_float(dealing_range["high"])
        low = safe_float(dealing_range["low"])
    else:
        sh = structure["swing_highs"]
        sl = structure["swing_lows"]
        if not sh or not sl:
            return None
        high = safe_float(sh[-1]["price"])
        low = safe_float(sl[-1]["price"])
    if high <= low:
        return None
    mid = (high + low) / 2
    px = safe_float(current_price) if (current_price and current_price > 0) else safe_float(df["close"].values[-1])
    return {"high": high, "low": low, "mid": mid, "position": "PREMIUM" if px > mid else "DISCOUNT", "current_price": px}

def get_dxy_trend() -> str:
    try:
        dxy_df, _ = fetch_data_cached("DXY", "1h", ttl=1800)
        if dxy_df is not None and len(dxy_df) >= 50:
            dxy_df = find_swings(dxy_df, "1h")
            dxy_struct = detect_structure(dxy_df)
            return dxy_struct["trend"]
    except Exception as e:
        logger.warning(f"Failed to fetch DXY trend: {e}")
    return "RANGING"

def _fetch_d1_bias(symbol: str) -> Tuple[str, List[dict]]:
    d1_trend = "RANGING"
    obs = []
    try:
        d1_df, _ = fetch_data_cached(symbol, "1d", ttl=1800)
        if d1_df is not None and len(d1_df) >= 50:
            d1_df = find_swings(d1_df, "1d")
            d1_struct = detect_structure(d1_df)
            d1_trend = d1_struct["trend"]
            for ob in find_order_blocks(d1_df, "1d", lookback=50):
                ob["tf"] = "D1"
                obs.append(ob)
    except Exception as e:
        logger.warning("get_bias(D1) failed for %s: %s", symbol, e)
    return d1_trend, obs

def _fetch_h4_bias(symbol: str) -> Tuple[str, List[dict], List[dict], Optional[str]]:
    h4_trend = "RANGING"
    levels = []
    obs = []
    h4_pd = None
    try:
        h4_df, _ = fetch_data_cached(symbol, "4h", ttl=300)
        if h4_df is not None and len(h4_df) >= 50:
            h4_df = find_swings(h4_df, "4h")
            h4_struct = detect_structure(h4_df)
            h4_trend = h4_struct["trend"]
            h4_dr = compute_dealing_range(h4_df, h4_struct, "4h")
            if h4_dr:
                last_close = safe_float(h4_df["close"].values[-1])
                h4_mid = (h4_dr["high"] + h4_dr["low"]) / 2
                h4_pd = "PREMIUM" if last_close > h4_mid else "DISCOUNT"
            for h in h4_struct.get("swing_highs", []):
                levels.append({"type": "H4_HIGH", "price": safe_float(h["price"])})
            for l in h4_struct.get("swing_lows", []):
                levels.append({"type": "H4_LOW", "price": safe_float(l["price"])})
            for ob in find_order_blocks(h4_df, "4h", lookback=100):
                ob["tf"] = "H4"
                obs.append(ob)
    except Exception as e:
        logger.warning("get_bias(H4) failed for %s: %s", symbol, e)
    return h4_trend, levels, obs, h4_pd

def _fetch_h1_bias(symbol: str) -> str:
    h1_trend = "RANGING"
    try:
        h1_df, _ = fetch_data_cached(symbol, "1h", ttl=300)
        if h1_df is not None and len(h1_df) >= 50:
            h1_df = find_swings(h1_df, "1h")
            h1_struct = detect_structure(h1_df)
            h1_trend = h1_struct["trend"]
    except Exception as e:
        logger.warning("get_bias(H1) failed for %s: %s", symbol, e)
    return h1_trend

def get_bias(symbol: str) -> Dict[str, Any]:
    cached = _cache_get(_bias_cache, symbol, 300)
    if cached is not None:
        return cached
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        f_d1 = executor.submit(_fetch_d1_bias, symbol)
        f_h4 = executor.submit(_fetch_h4_bias, symbol)
        f_h1 = executor.submit(_fetch_h1_bias, symbol)
        d1_trend, d1_obs = f_d1.result()
        h4_trend, h4_levels, h4_obs, h4_pd = f_h4.result()
        h1_trend = f_h1.result()
    htf_obs = d1_obs + h4_obs
    strong_buy = (d1_trend == "BULLISH" and h4_trend == "BULLISH" and h1_trend != "BEARISH")
    strong_sell = (d1_trend == "BEARISH" and h4_trend == "BEARISH" and h1_trend != "BULLISH")
    weak_buy = (d1_trend == "BULLISH" and h4_trend == "RANGING") or (d1_trend == "RANGING" and h4_trend == "BULLISH")
    weak_sell = (d1_trend == "BEARISH" and h4_trend == "RANGING") or (d1_trend == "RANGING" and h4_trend == "BEARISH")
    conflict = (d1_trend == "BULLISH" and h4_trend == "BEARISH") or (d1_trend == "BEARISH" and h4_trend == "BULLISH")
    neutral = (d1_trend == "RANGING" and h4_trend == "RANGING")
    allow_buy = strong_buy or weak_buy or neutral
    allow_sell = strong_sell or weak_sell or neutral
    if strong_buy:
        tier, reason = "STRONG", "D1 + H4 both BULLISH — strong BUY bias"
    elif strong_sell:
        tier, reason = "STRONG", "D1 + H4 both BEARISH — strong SELL bias"
    elif weak_buy:
        tier, reason = "WEAK", f"Partial BULLISH (D1={d1_trend}, H4={h4_trend}) — BUY at reduced size"
    elif weak_sell:
        tier, reason = "WEAK", f"Partial BEARISH (D1={d1_trend}, H4={h4_trend}) — SELL at reduced size"
    elif conflict:
        tier, reason = "CONFLICT", f"HTF CONFLICT (D1={d1_trend}, H4={h4_trend}, H1={h1_trend}) — no trade"
    else:
        tier, reason = "NEUTRAL", "D1 + H4 both RANGING — range conditions, MSS required"
    result = {"d1_trend": d1_trend, "h4_trend": h4_trend, "h1_trend": h1_trend,
              "h4_levels": h4_levels, "htf_obs": htf_obs,
              "allow_buy": allow_buy, "allow_sell": allow_sell,
              "tier": tier, "reason": reason, "h4_pd": h4_pd}
    _cache_set(_bias_cache, symbol, result)
    return result

def pick_tp_swing(structure: Dict[str, Any], entry: float, direction: str) -> Tuple[Optional[float], Optional[float]]:
    highs = sorted([h["price"] for h in structure.get("swing_highs", []) if h["price"] > 0])
    lows = sorted([l["price"] for l in structure.get("swing_lows", []) if l["price"] > 0])
    if direction == "BUY":
        targets = [p for p in highs if p > entry]
        if targets:
            tp1 = targets[0]
            tp2 = targets[1] if len(targets) >= 2 else entry + (tp1 - entry) * 1.5
            return tp1, tp2
        return None, None
    targets = sorted([p for p in lows if p < entry], reverse=True)
    if targets:
        tp1 = targets[0]
        tp2 = targets[1] if len(targets) >= 2 else entry - (entry - tp1) * 1.5
        return tp1, tp2
    return None, None

SCORE_WEIGHTS_EXACT = {
    "MSS Confirmed": 3, "HTF Bias": 2, "HTF PD": 2, "In Killzone": 2,
    "Displacement": 2, "OB Fresh": 2, "Sequence Valid": 2, "Session Sweep": 2,
    "Unicorn Zone": 2, "Daily Open Align": 1, "Strong Displacement": 2,
    "IDM Swept": 3, "SFP Detected": 3, "Breaker Confluence": 2, "IFVG Confluence": 2,
}
SCORE_WEIGHTS_PREFIX = {"Sweep of ": 2, "Price in ": 2, "R:R": 1}

def score_checklist(checklist: List[Dict[str, Any]]) -> int:
    pts = 0
    for c in checklist:
        if not c.get("pass"):
            continue
        lbl = c.get("label", "")
        if lbl in SCORE_WEIGHTS_EXACT:
            pts += SCORE_WEIGHTS_EXACT[lbl]
            continue
        for prefix, weight in SCORE_WEIGHTS_PREFIX.items():
            if lbl.startswith(prefix):
                pts += weight
                break
    return pts

def build_checklist(direction: str, mss: Optional[dict], bias: Optional[dict],
                    pd: Optional[dict], killzone_ok: bool, zone: dict, rr: float,
                    sweep: Optional[dict] = None, sessions: Optional[dict] = None,
                    atr: float = 1.0, daily_open: Optional[float] = None,
                    is_unicorn: bool = False, idm_swept: bool = False,
                    sfp: Optional[dict] = None, breaker_confluence: bool = False,
                    ifvg_confluence: bool = False) -> List[Dict[str, Any]]:
    checklist = []
    bias_tier = bias.get("tier", "NEUTRAL") if bias else "UNKNOWN"
    d1 = bias.get("d1_trend") if bias else "RANGING"
    h4 = bias.get("h4_trend") if bias else "RANGING"
    aligned = (direction == "BUY" and d1 == "BULLISH") or (direction == "SELL" and d1 == "BEARISH")
    if bias_tier == "STRONG" and aligned:
        checklist.append({"label": "HTF Bias", "pass": True, "detail": f"STRONG — D1+H4 {d1}"})
    elif bias_tier == "WEAK" and aligned:
        checklist.append({"label": "HTF Bias", "pass": True, "detail": f"WEAK — {d1}/{h4}"})
    else:
        checklist.append({"label": "HTF Bias", "pass": False, "detail": f"{bias_tier} — {d1}/{h4}"})
    htf_pd = bias.get("h4_pd") if bias else None
    if htf_pd:
        aligned_pd = (direction == "BUY" and htf_pd == "DISCOUNT") or (direction == "SELL" and htf_pd == "PREMIUM")
        checklist.append({"label": "HTF PD", "pass": aligned_pd, "detail": f"H4 {htf_pd}"})
    mss_ok = bool(mss) and ((mss["type"] == "MSS_BULL" and direction == "BUY") or (mss["type"] == "MSS_BEAR" and direction == "SELL"))
    checklist.append({"label": "MSS Confirmed", "pass": mss_ok, "detail": (mss["type"].replace("MSS_", "") if mss else "No MSS")})
    wanted_key = "ssl" if direction == "BUY" else "bsl"
    wrong_key = "bsl" if direction == "BUY" else "ssl"
    sweep_match = sweep.get(wanted_key) if isinstance(sweep, dict) else None
    sweep_wrong = sweep.get(wrong_key) if isinstance(sweep, dict) else None
    sweep_ok = bool(sweep_match)
    sweep_label = "Sweep of SSL" if direction == "BUY" else "Sweep of BSL"
    if sweep_match:
        side = "SSL" if sweep_match["type"] == "SSL_SWEEP" else "BSL"
        sweep_detail = f"{side} @ {fmt_price(sweep_match['swept_price'])}"
    elif sweep_wrong:
        side = "SSL" if sweep_wrong["type"] == "SSL_SWEEP" else "BSL"
        sweep_detail = f"{side} only — wrong side for {direction}"
    else:
        sweep_detail = "No recent sweep"
    checklist.append({"label": sweep_label, "pass": sweep_ok, "detail": sweep_detail})
    checklist.append({"label": "IDM Swept", "pass": idm_swept, "detail": "Inducement confirmed" if idm_swept else "First break — high fakeout risk"})
    want = "DISCOUNT" if direction == "BUY" else "PREMIUM"
    pd_ok = bool(pd) and pd["position"] == want
    checklist.append({"label": f"Price in {want}", "pass": pd_ok, "detail": (pd["position"] if pd else "Unknown")})
    checklist.append({"label": "In Killzone", "pass": bool(killzone_ok), "detail": "Active" if killzone_ok else "Outside session"})
    q = safe_float(zone.get("quality", 0))
    checklist.append({"label": "Displacement", "pass": q >= 2.0, "detail": f"{q:.1f}x avg body"})
    touches = safe_int(zone.get("touches", 0))
    checklist.append({"label": "OB Fresh", "pass": touches <= 1, "detail": "Untapped" if touches == 0 else f"Tapped {touches}x"})
    checklist.append({"label": f"R:R >= {MIN_RR:.1f}", "pass": rr >= MIN_RR, "detail": f"1 : {rr:.2f}"})
    seq_ok = False
    seq_detail = "No Sweep/MSS"
    if mss and sweep and sweep.get("latest"):
        mss_idx = mss.get("break_index", 0)
        sweep_idx = sweep["latest"]["index"]
        if sweep_idx < mss_idx and (mss_idx - sweep_idx) <= 15:
            seq_ok = True
            seq_detail = f"Valid ({mss_idx - sweep_idx} bars)"
        elif sweep_idx < mss_idx:
            seq_detail = f"Sweep too old ({mss_idx - sweep_idx} bars)"
    checklist.append({"label": "Sequence Valid", "pass": seq_ok, "detail": seq_detail})
    sess_sweep = False
    sess_detail = "No session swept"
    if sweep and sweep.get("latest") and sessions:
        swept_px = sweep["latest"]["swept_price"]
        tol = atr * 0.2
        if "ASIA" in sessions:
            if abs(swept_px - sessions["ASIA"]["high"]) <= tol:
                sess_sweep = True
                sess_detail = "Swept Asia High"
            elif abs(swept_px - sessions["ASIA"]["low"]) <= tol:
                sess_sweep = True
                sess_detail = "Swept Asia Low"
        if not sess_sweep and "LONDON" in sessions:
            if abs(swept_px - sessions["LONDON"]["high"]) <= tol:
                sess_sweep = True
                sess_detail = "Swept London High"
            elif abs(swept_px - sessions["LONDON"]["low"]) <= tol:
                sess_sweep = True
                sess_detail = "Swept London Low"
    checklist.append({"label": "Session Sweep", "pass": sess_sweep, "detail": sess_detail})
    checklist.append({"label": "Unicorn Zone", "pass": is_unicorn, "detail": "OB+FVG Overlap" if is_unicorn else "No overlap"})
    if daily_open:
        do_ok = (direction == "BUY" and zone.get("top", 0) > daily_open) or (direction == "SELL" and zone.get("bottom", 0) < daily_open)
        checklist.append({"label": "Daily Open Align", "pass": do_ok, "detail": f"Open: {fmt_price(daily_open)}"})
    weak_wick = (mss and mss.get("quality") == "weak")
    checklist.append({"label": "Strong Displacement", "pass": not weak_wick, "detail": "Weak wick detected" if weak_wick else "Clean body"})
    if sfp:
        sfp_aligned = (direction == "BUY" and sfp["type"] == "BULLISH_SFP") or (direction == "SELL" and sfp["type"] == "BEARISH_SFP")
        checklist.append({"label": "SFP Detected", "pass": sfp_aligned, "detail": f"{sfp['type']} at {fmt_price(sfp['level'])}"})
    checklist.append({"label": "Breaker Confluence", "pass": breaker_confluence, "detail": "Zone aligns with Breaker Block" if breaker_confluence else "No Breaker alignment"})
    checklist.append({"label": "IFVG Confluence", "pass": ifvg_confluence, "detail": "Zone aligns with IFVG" if ifvg_confluence else "No IFVG alignment"})
    return checklist

def detect_smt_divergence(symbol: str, timeframe: str, structure: Dict[str, Any]) -> str:
    if symbol.upper() != "XAUUSD":
        return "N/A - Only for XAUUSD"
    corr_symbol = "XAGUSD"
    corr_df, _ = fetch_data_cached(corr_symbol, timeframe, ttl=300)
    if corr_df is None or len(corr_df) < 50:
        return "NO DATA (XAGUSD)"
    corr_df = find_swings(corr_df, timeframe)
    corr_structure = detect_structure(corr_df)
    sh = structure.get("swing_highs", [])
    sl = structure.get("swing_lows", [])
    corr_sh = corr_structure.get("swing_highs", [])
    corr_sl = corr_structure.get("swing_lows", [])
    if len(sh) < 2 or len(sl) < 2 or len(corr_sh) < 2 or len(corr_sl) < 2:
        return "INSUFFICIENT SWINGS"
    if sh[-1]["price"] > sh[-2]["price"] and corr_sh[-1]["price"] < corr_sh[-2]["price"]:
        return "BEARISH SMT (XAUUSD HH, XAGUSD LH)"
    if sl[-1]["price"] < sl[-2]["price"] and corr_sl[-1]["price"] > corr_sl[-2]["price"]:
        return "BULLISH SMT (XAUUSD LL, XAGUSD HL)"
    return "NO DIVERGENCE DETECTED"

def compute_ote_levels(structure: Dict[str, Any]) -> Optional[dict]:
    sh = structure.get("swing_highs", [])
    sl = structure.get("swing_lows", [])
    if not sh or not sl:
        return None
    swings = [{"index": h["index"], "price": h["price"], "type": "H"} for h in sh] + \
             [{"index": l["index"], "price": l["price"], "type": "L"} for l in sl]
    if len(swings) < 2:
        return None
    swings.sort(key=lambda x: x["index"])
    last_swing = swings[-1]
    prev_swing = swings[-2]
    if last_swing["type"] == prev_swing["type"]:
        return None
    range_val = abs(last_swing["price"] - prev_swing["price"])
    if range_val == 0:
        return None
    if last_swing["type"] == "H":
        ote_61_8 = last_swing["price"] - range_val * 0.618
        ote_79_0 = last_swing["price"] - range_val * 0.79
    else:
        ote_61_8 = last_swing["price"] + range_val * 0.618
        ote_79_0 = last_swing["price"] + range_val * 0.79
    return {"top": round(max(ote_61_8, ote_79_0), 4),
            "bottom": round(min(ote_61_8, ote_79_0), 4),
            "label": "OTE Zone (61.8% - 79.0%)"}

# ==========================================
# BUG FIX #11: wick interference — window increased from 3 to 5 candles
# ==========================================
def _stage1_wick_interference(df: pd.DataFrame, top: float, bottom: float, direction: str, atr: float, sweep_idx: int = -1) -> bool:
    try:
        n = len(df)
        start = max(0, n - 5)
        for i in range(start, n):
            if i == sweep_idx:
                continue
            row = df.iloc[i]
            hi = safe_float(row["high"])
            lo = safe_float(row["low"])
            op = safe_float(row["open"])
            cl = safe_float(row["close"])
            rng = hi - lo
            if rng <= 0:
                continue
            upper = hi - max(op, cl)
            lower = min(op, cl) - lo
            if direction == "BUY":
                if lower > rng * 0.5 and lo < bottom - atr * 0.3 and cl > bottom:
                    return True
            else:
                if upper > rng * 0.5 and hi > top + atr * 0.3 and cl < top:
                    return True
    except Exception:
        return False
    return False
# ==========================================

# ==========================================
# BUG FIX #3 (previous): zone quality scoring for sorting
# ==========================================
def _stage1_zone_quality(z: dict, fvgs: List[dict], direction: str) -> Tuple[int, str]:
    ztype = z.get("type", "")
    if ztype in ("BREAKER_BULL", "BREAKER_BEAR"):
        return 3, "Breaker (RBS/SBR)"
    if ztype in ("FVG_BULL", "FVG_BEAR"):
        return 1, "FVG"
    unicorn = False
    for f in fvgs:
        if f["type"] == ("FVG_BULL" if direction == "BUY" else "FVG_BEAR"):
            if _ranges_overlap(z["top"], z["bottom"], f["top"], f["bottom"], 0.5):
                unicorn = True
                break
    if unicorn:
        return 3, "Unicorn (OB+FVG)"
    return 2, "OB"
# ==========================================

def compute_stage1_setups(df: pd.DataFrame, structure: Dict[str, Any], obs: List[dict], breakers: List[dict],
                           fvgs: List[dict], ifvgs: List[dict], pools: List[dict], pd_zones: Optional[dict],
                           timeframe: str, symbol: str, bias: Optional[dict], killzone_ok: bool,
                           sweep: Optional[dict], sfp: Optional[dict], current_spread: float,
                           sessions: Optional[dict], daily_open: Optional[float],
                           use_ema_filter: bool, use_htf_pd_filter: bool, use_dxy_filter: bool) -> Tuple[Optional[dict], Optional[dict]]:
    if "WEEKEND" in current_killzone(symbol) and symbol.upper() not in CRYPTO_SYMBOLS:
        return None, None
    if is_news_blackout(symbol):
        return None, None
    if not bias or df is None or len(df) < 50:
        return None, None
    atr = safe_float((df["high"] - df["low"]).rolling(14).mean().iloc[-1], 0.5)
    if atr <= 0:
        return None, None
    if current_spread > (atr * 0.15):
        return None, None
    atr_series = (df["high"] - df["low"]).rolling(14).mean()
    median_atr = safe_float(atr_series.median(), atr)
    if median_atr > 0 and atr > (median_atr * 2.5):
        return None, None
    recent_high = safe_float(df["high"].tail(20).max())
    recent_low = safe_float(df["low"].tail(20).min())
    if (recent_high - recent_low) < (atr * 2.5):
        return None, None
    # BUG FIX #12: ema_200 and dxy_trend computed only when needed
    ema_200 = None
    if use_ema_filter:
        ema_200 = df["close"].ewm(span=200, adjust=False).mean().iloc[-1]
    dxy_trend = "RANGING"
    if use_dxy_filter and symbol.upper() == "XAUUSD":
        dxy_trend = get_dxy_trend()
    last = df.iloc[-1]
    last_open = safe_float(last["open"])
    last_close = safe_float(last["close"])
    def _one(direction: str) -> Optional[dict]:
        if direction == "BUY":
            zones = [o for o in obs if o["type"] == "OB_BULL"] + \
                    [b for b in breakers if b["type"] == "BREAKER_BULL"] + \
                    [f for f in fvgs if f["type"] == "FVG_BULL"]
            sweep_side = sweep.get("ssl") if isinstance(sweep, dict) else None
        else:
            zones = [o for o in obs if o["type"] == "OB_BEAR"] + \
                    [b for b in breakers if b["type"] == "BREAKER_BEAR"] + \
                    [f for f in fvgs if f["type"] == "FVG_BEAR"]
            sweep_side = sweep.get("bsl") if isinstance(sweep, dict) else None
        if not sweep_side:
            return None
        sweep_idx = safe_int(sweep_side.get("index", -1))
        if sweep_idx < 0 or (len(df) - 1 - sweep_idx) > 2:
            return None
        swept_price = safe_float(sweep_side.get("swept_price", 0))
        if swept_price <= 0:
            return None
        scored_zones = []
        for z in zones:
            base_pts, poi_type_label = _stage1_zone_quality(z, fvgs, direction)
            touches_sort = safe_int(z.get("touches", 0))
            sort_score = base_pts + (1 if touches_sort == 0 else 0)
            scored_zones.append((sort_score, base_pts, poi_type_label, z))
        scored_zones.sort(key=lambda x: x[0], reverse=True)
        for sort_score, base_score, poi_type, z in scored_zones:
            top = safe_float(z.get("top", 0))
            bottom = safe_float(z.get("bottom", 0))
            if top <= 0 or bottom <= 0 or top <= bottom:
                continue
            touches = safe_int(z.get("touches", 0))
            if touches > 1:
                continue
            zone_edge = bottom if direction == "BUY" else top
            if abs(swept_price - zone_edge) > atr * 0.3:
                continue
            sfp_aligned = bool(sfp) and ((direction == "BUY" and sfp["type"] == "BULLISH_SFP") or (direction == "SELL" and sfp["type"] == "BEARISH_SFP"))
            rejection = False
            if direction == "BUY":
                rejection = (last_close > last_open) and (bottom - 0.25 * atr <= last_close <= top + 0.25 * atr)
            else:
                rejection = (last_close < last_open) and (bottom - 0.25 * atr <= last_close <= top + 0.25 * atr)
            if not sfp_aligned and not rejection:
                continue
            mid = (top + bottom) / 2
            if abs(last_close - mid) > atr * 1.0:
                continue
            entry = last_close
            sweep_candle = df.iloc[sweep_idx]
            if direction == "BUY":
                invalidation = min(safe_float(sweep_candle["low"]), bottom)
            else:
                invalidation = max(safe_float(sweep_candle["high"]), top)
            buffer = max(0.5 * atr, 2.5 * current_spread)
            if symbol.upper() == "XAUUSD":
                buffer = max(buffer, 0.75 * atr)
            sl = invalidation - buffer if direction == "BUY" else invalidation + buffer
            risk = abs(entry - sl)
            if risk <= 0:
                continue
            tp1, tp2 = pick_tp_swing(structure, entry, direction)
            if tp1 is None:
                continue
            pdh, pdl = get_previous_day_hl(symbol)
            if direction == "BUY" and pdh and pdh > tp1 and pdh > tp2:
                tp2 = pdh
            if direction == "SELL" and pdl and pdl < tp1 and pdl < tp2:
                tp2 = pdl
            rr = abs(tp1 - entry) / risk
            if rr < MIN_RR:
                continue
            if use_ema_filter and ema_200 is not None:
                if direction == "BUY" and last_close < ema_200:
                    continue
                if direction == "SELL" and last_close > ema_200:
                    continue
            if use_htf_pd_filter and bias.get("h4_pd"):
                if direction == "BUY" and bias["h4_pd"] == "PREMIUM":
                    continue
                if direction == "SELL" and bias["h4_pd"] == "DISCOUNT":
                    continue
            if use_dxy_filter and symbol.upper() == "XAUUSD":
                if direction == "BUY" and dxy_trend == "BULLISH":
                    continue
                if direction == "SELL" and dxy_trend == "BEARISH":
                    continue
            bias_conflict = False
            if direction == "BUY":
                bias_conflict = (bias.get("h4_trend") == "BEARISH") or (not bias.get("allow_buy", True))
            else:
                bias_conflict = (bias.get("h4_trend") == "BULLISH") or (not bias.get("allow_sell", True))
            wick_interf = _stage1_wick_interference(df, top, bottom, direction, atr, sweep_idx)
            pts = base_score
            pts += 2 if touches == 0 else 1
            pts += 2
            pts += 2 if sfp_aligned else 1
            pts += 0 if bias_conflict else 2
            pts += 1 if rr >= MIN_RR else 0
            if wick_interf:
                pts -= 1
            if pts >= 8:
                confidence = "HIGH"
            elif pts >= 6:
                confidence = "MEDIUM"
            else:
                confidence = "LOW"
            if pts < 4:
                continue
            if bias_conflict and confidence == "HIGH":
                confidence = "MEDIUM"
            checklist = [
                {"label": "Valid POI", "pass": True, "detail": f"{poi_type} {fmt_price(bottom)} — {fmt_price(top)}"},
                {"label": "Freshness", "pass": touches == 0, "detail": "Fresh" if touches == 0 else "Tapped once"},
                {"label": "Liquidity Sweep", "pass": True, "detail": f"{sweep_side['type']} @ {fmt_price(swept_price)}"},
                {"label": "LTF Confirmation", "pass": True, "detail": "SFP" if sfp_aligned else "Rejection close"},
                {"label": "No Chasing", "pass": True, "detail": "Price inside POI zone"},
                {"label": "In Killzone", "pass": bool(killzone_ok), "detail": "Active" if killzone_ok else "Outside session"},
                {"label": "Bias Alignment", "pass": not bias_conflict, "detail": "Aligned" if not bias_conflict else "COUNTER-TREND"},
                {"label": "Wick Interference", "pass": not wick_interf, "detail": "None" if not wick_interf else "Detected — downgraded"},
                {"label": f"R:R >= {MIN_RR:.1f}", "pass": rr >= MIN_RR, "detail": f"1 : {rr:.2f}"},
            ]
            return {
                "direction": direction, "stage": "STAGE_1_EARLY",
                "entry": entry, "sl": sl, "invalidation": invalidation,
                "tp1": tp1, "tp2": tp2, "rr": rr,
                "confidence": confidence, "zone_type": poi_type, "poi_type": poi_type,
                "poi_top": top, "poi_bottom": bottom, "poi_index": safe_int(z.get("index", 0)),
                "sweep_price": swept_price, "sweep_index": sweep_idx,
                "sweep_type": sweep_side.get("type", ""),
                "confirmation": "SFP" if sfp_aligned else "REJECTION_CLOSE",
                "bias_conflict": bias_conflict, "counter_trend": bias_conflict,
                "wick_interference": wick_interf,
                "sl_basis": "structural (sweep wick/POI extreme + buffer)",
                "tp1_basis": "nearest swing/mean", "tp2_basis": "next swing/liquidity",
                "checklist": checklist, "score": pts,
                "reasons": [f"{'✅' if c['pass'] else '⚠️'} {c['label']} — {c['detail']}" for c in checklist],
            }
        return None
    return _one("BUY"), _one("SELL")

def generate_scenarios(df: pd.DataFrame, structure: Dict[str, Any], obs: List[dict], breakers: List[dict],
                       fvgs: List[dict], ifvgs: List[dict], pools: List[dict], pd_zones: Optional[dict],
                       timeframe: str, mss: Optional[dict] = None, symbol: str = "",
                       bias: Optional[dict] = None, killzone_ok: bool = True,
                       sweep: Optional[dict] = None, use_ema_filter: bool = True,
                       sessions: Optional[dict] = None, daily_open: Optional[float] = None,
                       use_idm_filter: bool = True, use_htf_pd_filter: bool = True,
                       use_dxy_filter: bool = True, sfp: Optional[dict] = None,
                       current_spread: float = 0.0) -> Tuple[Optional[dict], Optional[dict], Optional[dict], Optional[dict], Optional[str]]:
    atr = safe_float((df["high"] - df["low"]).rolling(14).mean().iloc[-1], 0.5)
    current_price = safe_float(df["close"].values[-1])
    tolerance = atr * 0.5
    min_risk = atr * 0.5
    recent_atr = (df["high"] - df["low"]).rolling(14).mean()
    atr_median = safe_float(recent_atr.median(), atr)
    vol_ratio = atr / atr_median if atr_median > 0 else 1.0
    vol_factor = min(max(vol_ratio, 1.0), 1.5)
    max_risk = atr * 5.0 * vol_factor
    warning_msg = None
    if "WEEKEND" in current_killzone(symbol) and symbol.upper() not in CRYPTO_SYMBOLS:
        return None, None, None, None, "⚠️ BLOCKED: Market is closed (Weekend)."
    news_block = is_news_blackout(symbol)
    if news_block:
        return None, None, None, None, news_block
    if not bias:
        return None, None, None, None, warning_msg
    bias_tier = bias.get("tier", "NEUTRAL")
    recent_high = safe_float(df["high"].tail(20).max())
    recent_low = safe_float(df["low"].tail(20).min())
    if (recent_high - recent_low) < (atr * 2.5):
        return None, None, None, None, "⚠️ BLOCKED: Market is ranging (Low Volatility)."
    if current_spread > (atr * 0.15):
        return None, None, None, None, f"⚠️ BLOCKED: Spread too wide ({current_spread:.2f})"
    if use_ema_filter:
        ema_200 = df["close"].ewm(span=200, adjust=False).mean().iloc[-1]
        if mss:
            if mss["type"] == "MSS_BEAR" and current_price > ema_200:
                warning_msg = "⚠️ BLOCKED SELL: Price is above 200 EMA (Bullish Momentum)"
                return None, None, None, None, warning_msg
            if mss["type"] == "MSS_BULL" and current_price < ema_200:
                warning_msg = "⚠️ BLOCKED BUY: Price is below 200 EMA (Bearish Momentum)"
                return None, None, None, None, warning_msg
    dxy_trend = "RANGING"
    if use_dxy_filter and symbol.upper() == "XAUUSD":
        dxy_trend = get_dxy_trend()
    if use_dxy_filter:
        if dxy_trend == "BULLISH" and mss and mss["type"] == "MSS_BULL":
            return None, None, None, None, "⚠️ BLOCKED BUY: DXY is strongly BULLISH."
        if dxy_trend == "BEARISH" and mss and mss["type"] == "MSS_BEAR":
            return None, None, None, None, "⚠️ BLOCKED SELL: DXY is strongly BEARISH."
    if not mss:
        return None, None, None, None, warning_msg
    idm_swept = False
    if mss["type"] == "MSS_BEAR":
        if sweep and sweep.get("bsl") and sweep["bsl"]["index"] < mss["break_index"]:
            idm_swept = True
    elif mss["type"] == "MSS_BULL":
        if sweep and sweep.get("ssl") and sweep["ssl"]["index"] < mss["break_index"]:
            idm_swept = True
    if use_idm_filter and not idm_swept:
        return None, None, None, None, "⚠️ BLOCKED: First break of structure. No Inducement (IDM) detected. High risk of Judas Swing."
    htf_pd = bias.get("h4_pd") if bias else None
    if use_htf_pd_filter and htf_pd:
        if mss["type"] == "MSS_BULL" and htf_pd == "PREMIUM":
            return None, None, None, None, "⚠️ BLOCKED BUY: Price is in H4 PREMIUM zone. HTF Confluence failed."
        if mss["type"] == "MSS_BEAR" and htf_pd == "DISCOUNT":
            return None, None, None, None, "⚠️ BLOCKED SELL: Price is in H4 DISCOUNT zone. HTF Confluence failed."
    recent = df.tail(3)
    displacement_bear = False
    displacement_bull = False
    for _, row in recent.iterrows():
        rng = safe_float(row["high"]) - safe_float(row["low"])
        if rng <= atr * 2.5:
            continue
        if safe_float(row["close"]) < safe_float(row["open"]):
            displacement_bear = True
        else:
            displacement_bull = True
    last_candle = df.iloc[-1]
    last_is_bear = safe_float(last_candle["close"]) < safe_float(last_candle["open"])
    last_is_bull = safe_float(last_candle["close"]) > safe_float(last_candle["open"])
    if mss["type"] == "MSS_BULL":
        if displacement_bear and last_is_bear:
            return None, None, None, None, "⚠️ DO NOT BUY: recent massive bearish displacement contradicts bullish MSS. Setup invalidated."
        allow_buy = True
        allow_sell = False
    elif mss["type"] == "MSS_BEAR":
        if displacement_bull and last_is_bull:
            return None, None, None, None, "⚠️ DO NOT SELL: recent massive bullish displacement contradicts bearish MSS. Setup invalidated."
        allow_buy = False
        allow_sell = True
    else:
        return None, None, None, None, warning_msg
    def build_setup(direction: str, zone: dict, entry: float, sl: float, tp1: float, tp2: float) -> Optional[dict]:
        risk = abs(entry - sl)
        if risk <= 0:
            return None
        rr = abs(tp1 - entry) / risk
        if rr < MIN_RR:
            return None
        is_mss_driven = bool(mss) and ((mss["type"] == "MSS_BULL" and direction == "BUY") or (mss["type"] == "MSS_BEAR" and direction == "SELL"))
        if bias_tier == "NEUTRAL" and not is_mss_driven:
            return None
        is_unicorn = False
        if "OB" in zone["label"]:
            for f in fvgs:
                if f["type"] == ("FVG_BULL" if direction == "BUY" else "FVG_BEAR"):
                    if _ranges_overlap(zone["top"], zone["bottom"], f["top"], f["bottom"], 0.5):
                        is_unicorn = True
                        break
        breaker_confluence = False
        for b in breakers:
            if b["type"] == ("BREAKER_BULL" if direction == "BUY" else "BREAKER_BEAR"):
                if _ranges_overlap(zone["top"], zone["bottom"], b["top"], b["bottom"], 0.5):
                    breaker_confluence = True
                    break
        ifvg_confluence = False
        for f in ifvgs:
            if f["type"] == ("IFVG_BULL" if direction == "BUY" else "IFVG_BEAR"):
                if _ranges_overlap(zone["top"], zone["bottom"], f["top"], f["bottom"], 0.5):
                    ifvg_confluence = True
                    break
        checklist = build_checklist(direction, mss, bias, pd_zones, killzone_ok, zone, rr,
                                    sweep=sweep, sessions=sessions, atr=atr, daily_open=daily_open,
                                    is_unicorn=is_unicorn, idm_swept=idm_swept, sfp=sfp,
                                    breaker_confluence=breaker_confluence, ifvg_confluence=ifvg_confluence)
        pts = score_checklist(checklist)
        if pts >= 10:
            confidence = "HIGH"
        elif pts >= 6:
            confidence = "MEDIUM"
        elif pts >= 4:
            confidence = "LOW"
        else:
            if not is_mss_driven:
                return None
            confidence = "LOW"
        htf_bias_check = next((c for c in checklist if c["label"] == "HTF Bias"), None)
        if htf_bias_check and not htf_bias_check["pass"]:
            if confidence == "HIGH":
                confidence = "MEDIUM"
            elif confidence == "MEDIUM":
                confidence = "LOW"
        if bias_tier in ("NEUTRAL", "WEAK") and confidence == "HIGH":
            confidence = "MEDIUM"
        if bias_tier == "CONFLICT" and not is_mss_driven:
            confidence = "LOW"
        if not is_mss_driven:
            if confidence == "LOW" or bias_tier == "CONFLICT":
                return None
        else:
            if confidence == "LOW":
                confidence = "MEDIUM"
        reasons = [f"{'✅' if c['pass'] else '⚠️'} {c['label']} — {c['detail']}" for c in checklist]
        return {"direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": rr,
                "zone_type": zone["label"], "confidence": confidence,
                "zone_quality": safe_float(zone.get("quality", 0)),
                "checklist": checklist, "score": pts, "reasons": reasons,
                "sl_basis": "structural (POI/sweep + buffer)", "tp_basis": "next swing",
                "stage": "STAGE_2_MSS_PULLBACK"}
    buy_setup = None
    sell_setup = None
    planned_buy = None
    planned_sell = None
    if allow_buy or (mss and mss["type"] == "MSS_BULL"):
        bull_zones = sorted([o for o in obs if o["type"] == "OB_BULL"] + [f for f in fvgs if f["type"] == "FVG_BULL"],
                            key=lambda z: (z.get("quality", 0), z["top"]), reverse=True)
        for zone in bull_zones:
            if safe_int(zone.get("touches", 0)) > 1:
                continue
            entry = safe_float(zone["top"])
            zone_bottom = safe_float(zone["bottom"])
            invalidation = zone_bottom
            if sweep and sweep.get("ssl"):
                sp = safe_float(sweep["ssl"].get("swept_price", 0))
                if sp > 0 and sp <= zone_bottom + atr * 0.5:
                    invalidation = min(invalidation, sp)
            buffer = max(0.5 * atr, 2.5 * current_spread)
            if symbol.upper() == "XAUUSD":
                buffer = max(buffer, 0.75 * atr)
            sl = invalidation - buffer
            risk = entry - sl
            if risk < min_risk:
                continue
            if risk > max_risk:
                continue
            tp1, tp2 = pick_tp_swing(structure, entry, "BUY")
            if tp1 is None:
                continue
            pdh, pdl = get_previous_day_hl(symbol)
            if pdh and pdh > tp1 and pdh > tp2:
                tp2 = pdh
            setup = build_setup("BUY", zone, entry, sl, tp1, tp2)
            if setup:
                setup["invalidation"] = invalidation
                if planned_buy is None:
                    planned_buy = setup
                if (zone_bottom - tolerance) <= current_price <= (entry + tolerance):
                    buy_setup = setup
                    break
    if allow_sell or (mss and mss["type"] == "MSS_BEAR"):
        bear_zones = sorted([o for o in obs if o["type"] == "OB_BEAR"] + [f for f in fvgs if f["type"] == "FVG_BEAR"],
                            key=lambda z: (z.get("quality", 0), -z["bottom"]), reverse=True)
        for zone in bear_zones:
            if safe_int(zone.get("touches", 0)) > 1:
                continue
            entry = safe_float(zone["bottom"])
            zone_top = safe_float(zone["top"])
            invalidation = zone_top
            if sweep and sweep.get("bsl"):
                sp = safe_float(sweep["bsl"].get("swept_price", 0))
                if sp > 0 and sp >= zone_top - atr * 0.5:
                    invalidation = max(invalidation, sp)
            buffer = max(0.5 * atr, 2.5 * current_spread)
            if symbol.upper() == "XAUUSD":
                buffer = max(buffer, 0.75 * atr)
            sl = invalidation + buffer
            risk = sl - entry
            if risk < min_risk:
                continue
            if risk > max_risk:
                continue
            tp1, tp2 = pick_tp_swing(structure, entry, "SELL")
            if tp1 is None:
                continue
            pdh, pdl = get_previous_day_hl(symbol)
            if pdl and pdl < tp1 and pdl < tp2:
                tp2 = pdl
            setup = build_setup("SELL", zone, entry, sl, tp1, tp2)
            if setup:
                setup["invalidation"] = invalidation
                if planned_sell is None:
                    planned_sell = setup
                if (entry - tolerance) <= current_price <= (zone_top + tolerance):
                    sell_setup = setup
                    break
    return buy_setup, sell_setup, planned_buy, planned_sell, warning_msg

def compute_correlations(symbols: List[str], timeframe: str = '1h', lookback: int = 200) -> Dict[str, Any]:
    series: Dict[str, np.ndarray] = {}
    for sym in symbols:
        df, _ = fetch_data_cached(sym, timeframe, ttl=300)
        if df is not None and len(df) >= 50:
            rets = df['close'].tail(lookback + 1).pct_change().dropna()
            if len(rets) > 0:
                series[sym] = rets.values
    if len(series) < 2:
        return {'error': 'Not enough data to compute correlations'}
    min_len = min(len(v) for v in series.values())
    if min_len < 30:
        return {'error': 'Not enough overlapping data'}
    for k in series:
        series[k] = series[k][-min_len:]
    syms = list(series.keys())
    matrix = []
    for a in syms:
        row = []
        for b in syms:
            try:
                c = np.corrcoef(series[a], series[b])[0, 1]
                row.append(round(float(c), 2))
            except Exception:
                row.append(0.0)
        matrix.append(row)
    return {'symbols': syms, 'matrix': matrix, 'timeframe': timeframe, 'basis': 'pct_change'}

def _build_candles(df: pd.DataFrame, symbol: str, timeframe: str) -> List[Dict[str, Any]]:
    candles = []
    df_tail = df.tail(400)
    for idx, row in df_tail.iterrows():
        try:
            t = safe_int(idx.timestamp())
            if t <= 0:
                continue
            o, h, l, c = safe_float(row["open"]), safe_float(row["high"]), safe_float(row["low"]), safe_float(row["close"])
            if o <= 0 or c <= 0:
                continue
            candles.append({"time": t, "open": o, "high": h, "low": l, "close": c})
        except Exception:
            continue
    fc = _forming_get(symbol, timeframe)
    if fc is not None:
        try:
            t = safe_int(fc["time"].timestamp())
            if t > 0:
                candles.append({"time": t, "open": safe_float(fc["open"]), "high": safe_float(fc["high"]),
                                "low": safe_float(fc["low"]), "close": safe_float(fc["close"])})
        except Exception:
            pass
    return candles

def _build_swing_markers(df: pd.DataFrame, swings: List[dict]) -> List[Dict[str, Any]]:
    markers = []
    for s in swings:
        i = safe_int(s["index"])
        if 0 <= i < len(df):
            try:
                t = safe_int(df.index[i].timestamp())
                if t > 0:
                    markers.append({"time": t, "price": safe_float(s["price"])})
            except Exception:
                continue
    return markers

def _analyze_inner(symbol: str, timeframe: str, use_ema_filter: bool = True, use_idm_filter: bool = True,
                   use_htf_pd_filter: bool = True, use_dxy_filter: bool = True) -> Dict[str, Any]:
    df, live_px, used_source, is_tick = _fetch_with_live_cached(symbol, timeframe)
    if df is None or df.empty:
        return {"error": f"Could not fetch {symbol} {timeframe}: {used_source}"}
    last_closed = safe_float(df["close"].values[-1])
    current_px = live_px if (live_px and live_px > 0) else last_closed
    df = find_swings(df, timeframe)
    structure = detect_structure(df)
    dealing_range = compute_dealing_range(df, structure, timeframe)
    pd_zones = premium_discount(df, structure, current_px, dealing_range=dealing_range)
    mss = detect_mss(df, structure, timeframe)
    sweep = detect_recent_sweep(df, structure, lookback=40)
    pools = find_liquidity_pools(df, structure, timeframe)
    # BUG FIX #10: pass obs to breaker detector, split into pure obs + breakers
    all_zones = find_order_blocks(df, timeframe)
    breakers = find_breaker_blocks(df, timeframe, obs=all_zones)
    obs = [z for z in all_zones if z["type"] in ("OB_BULL", "OB_BEAR")]
    fvgs = find_fvgs(df, timeframe)
    ifvgs = find_inversion_fvgs(df, timeframe)
    sfp = detect_sfp(df, structure)
    pdh, pdl = get_previous_day_hl(symbol)
    sessions = get_session_ranges(df, symbol, timeframe)
    daily_open = get_daily_open(symbol)
    killzone_ok = in_killzone(symbol)
    bias = get_bias(symbol)
    if not mss and bias and bias.get("tier") in ("STRONG", "WEAK"):
        bos = structure.get("bos")
        if bos:
            if bias["h4_trend"] == "BULLISH" and bos["type"] == "BOS_BULL":
                mss = {"type": "MSS_BULL", "level": bos["level"], "break_index": len(df) - 1, "description": "BOS Continuation (Trend)"}
            elif bias["h4_trend"] == "BEARISH" and bos["type"] == "BOS_BEAR":
                mss = {"type": "MSS_BEAR", "level": bos["level"], "break_index": len(df) - 1, "description": "BOS Continuation (Trend)"}
    smt_result = detect_smt_divergence(symbol, timeframe, structure)
    ote_result = compute_ote_levels(structure)
    current_spread = get_current_spread(symbol)
    buy_setup, sell_setup, planned_buy, planned_sell, warning_msg = generate_scenarios(
        df, structure, obs, breakers, fvgs, ifvgs, pools, pd_zones, timeframe, mss,
        symbol=symbol, bias=bias, killzone_ok=killzone_ok, sweep=sweep,
        use_ema_filter=use_ema_filter, sessions=sessions, daily_open=daily_open,
        use_idm_filter=use_idm_filter, use_htf_pd_filter=use_htf_pd_filter,
        use_dxy_filter=use_dxy_filter, sfp=sfp, current_spread=current_spread
    )
    stage1_buy, stage1_sell = compute_stage1_setups(
        df, structure, obs, breakers, fvgs, ifvgs, pools, pd_zones, timeframe, symbol, bias,
        killzone_ok, sweep, sfp, current_spread, sessions, daily_open,
        use_ema_filter, use_htf_pd_filter, use_dxy_filter
    )
    killzone = current_killzone(symbol)
    tg_instant_setup = None
    hard_blocked = False
    if "WEEKEND" in current_killzone(symbol) and symbol.upper() not in CRYPTO_SYMBOLS:
        hard_blocked = True
    if is_news_blackout(symbol):
        hard_blocked = True
    if mss and not hard_blocked:
        atr = safe_float((df["high"] - df["low"]).rolling(14).mean().iloc[-1], 0.5)
        direction = "BUY" if mss["type"] == "MSS_BULL" else "SELL"
        entry = current_px
        if direction == "BUY":
            sl = mss["level"] - (atr * 0.3)
            risk = entry - sl
            if risk <= 0:
                risk = atr * 0.5
                sl = entry - risk
            tp1 = entry + (risk * 2.0)
            bsl_targets = sorted([p["price"] for p in pools if p["type"] == "BSL" and p["price"] > tp1])
            tp2 = bsl_targets[0] if bsl_targets else entry + (risk * 3.0)
            tp_basis = "liquidity" if bsl_targets else "fixed 1:3"
        else:
            sl = mss["level"] + (atr * 0.3)
            risk = sl - entry
            if risk <= 0:
                risk = atr * 0.5
                sl = entry + risk
            tp1 = entry - (risk * 2.0)
            ssl_targets = sorted([p["price"] for p in pools if p["type"] == "SSL" and p["price"] < tp1], reverse=True)
            tp2 = ssl_targets[0] if ssl_targets else entry - (risk * 3.0)
            tp_basis = "liquidity" if ssl_targets else "fixed 1:3"
        tg_instant_setup = {"direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": 2.0,
                            "zone_type": f"INSTANT {mss['type']}", "confidence": "INSTANT",
                            "checklist": [], "score": 10, "reasons": [], "sl_basis": "MSS level", "tp_basis": tp_basis}
    candles = _build_candles(df, symbol, timeframe)
    sh_markers = _build_swing_markers(df, structure["swing_highs"])
    sl_markers = _build_swing_markers(df, structure["swing_lows"])
    def idx_to_ts(i: int) -> Optional[int]:
        i = max(0, min(safe_int(i), len(df) - 1))
        try:
            t = safe_int(df.index[i].timestamp())
            return t if t > 0 else None
        except Exception:
            return None
    ob_out = []
    for z in obs:
        t = idx_to_ts(z["index"])
        if t is None:
            continue
        ob_out.append({"type": z["type"], "top": safe_float(z["top"]), "bottom": safe_float(z["bottom"]),
                       "time": t, "label": z["label"], "strength": safe_float(z.get("impulse", 0)),
                       "touches": safe_int(z.get("touches", 0)), "kind": "OB"})
    for b in breakers:
        t = idx_to_ts(b["index"])
        if t is None:
            continue
        ob_out.append({"type": b["type"], "top": safe_float(b["top"]), "bottom": safe_float(b["bottom"]),
                       "time": t, "label": b["label"], "strength": safe_float(b.get("impulse", 0)),
                       "touches": safe_int(b.get("touches", 0)), "kind": "BREAKER"})
    fvg_out = []
    for z in fvgs:
        t = idx_to_ts(z["index"])
        if t is None:
            continue
        fvg_out.append({"type": z["type"], "top": safe_float(z["top"]), "bottom": safe_float(z["bottom"]),
                        "time": t, "label": z["label"], "size": safe_float(z.get("size", 0)), "kind": "FVG"})
    for f in ifvgs:
        t = idx_to_ts(f["index"])
        if t is None:
            continue
        fvg_out.append({"type": f["type"], "top": safe_float(f["top"]), "bottom": safe_float(f["bottom"]),
                        "time": t, "label": f["label"], "size": safe_float(f.get("size", 0)), "kind": "IFVG"})
    pools_out = []
    for p in pools:
        t = idx_to_ts(p["index"])
        if t is None:
            continue
        pools_out.append({"type": p["type"], "price": safe_float(p["price"]), "time": t, "label": p["label"]})
    mss_out = None
    if mss:
        break_idx = safe_int(mss.get("break_index", len(df) - 1))
        mss_time = idx_to_ts(break_idx)
        if mss_time is not None:
            mss_out = {"type": mss["type"], "level": safe_float(mss["level"]), "description": mss["description"],
                       "time": mss_time, "break_index": break_idx, "quality": mss.get("quality", "strong")}
    sweep_out = None
    if sweep and sweep.get("latest"):
        latest = sweep["latest"]
        sweep_time = idx_to_ts(latest["index"])
        if sweep_time is not None:
            sweep_out = {"type": latest["type"], "time": sweep_time, "swept_price": safe_float(latest["swept_price"]),
                         "index": safe_int(latest["index"])}
    sfp_out = None
    if sfp:
        sfp_time = idx_to_ts(sfp["index"])
        if sfp_time is not None:
            sfp_out = {"type": sfp["type"], "level": safe_float(sfp["level"]), "time": sfp_time}
    pending_alerts = []
    with _alert_lock:
        if len(_sent_alerts) > 1000:
            _sent_alerts.clear()
            _stage1_last_alert.clear()
        if warning_msg and "NEWS BLACKOUT" in warning_msg:
            alert_key = f"{symbol}_news_blackout_{datetime.now(timezone.utc).strftime('%Y%m%d%H')}"
            if alert_key not in _sent_alerts:
                _sent_alerts.add(alert_key)
                pending_alerts.append(f"🛑 *{symbol} - MACRO WARNING* 🛑\n\n{warning_msg}\n\n_Scanner is locked. Do not trade._")
        rank_map = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
        stage1_sorted = sorted(
            [s for s in [stage1_buy, stage1_sell] if s],
            key=lambda s: (rank_map.get(s.get("confidence", "LOW"), 0), s.get("score", 0)),
            reverse=True
        )
        for s1 in stage1_sorted:
            if s1.get("counter_trend"):
                continue
            if s1.get("confidence") not in ("MEDIUM", "HIGH"):
                continue
            direction = s1["direction"]
            if direction == "BUY" and not bias.get("allow_buy", True):
                continue
            if direction == "SELL" and not bias.get("allow_sell", True):
                continue
            # BUG FIX #13: dedup key includes poi bounds for uniqueness
            key = f"{symbol}_stage1_{direction}_{s1['sweep_index']}_{s1['poi_index']}_{s1['poi_bottom']:.2f}_{s1['poi_top']:.2f}_{s1['entry']:.2f}"
            now = time.time()
            if key in _sent_alerts:
                continue
            if now - _stage1_last_alert.get(symbol, 0) < 1200:
                continue
            _sent_alerts.add(key)
            _stage1_last_alert[symbol] = now
            pending_alerts.append(
                f"⚡ *{symbol} — STAGE 1 POI SWEEP (EARLY ENTRY)*\n\n"
                f"POI: {s1['poi_type']} {fmt_price(s1['poi_bottom'])} — {fmt_price(s1['poi_top'])}\n"
                f"Sweep: {s1['sweep_type']} @ {fmt_price(s1['sweep_price'])}\n"
                f"Confirmation: {s1['confirmation']}\n"
                f"Entry: {fmt_price(s1['entry'])}\n"
                f"Invalidation: {fmt_price(s1['invalidation'])}\n"
                f"SL: {fmt_price(s1['sl'])}\n"
                f"TP1: {fmt_price(s1['tp1'])}\n"
                f"TP2: {fmt_price(s1['tp2'])}\n"
                f"R:R: 1 : {s1['rr']:.2f}\n"
                f"Confidence: {s1['confidence']}\n"
                f"Bias: {bias.get('tier')} (D1:{bias.get('d1_trend')} H4:{bias.get('h4_trend')} H1:{bias.get('h1_trend')})\n"
                f"⚠️ EARLY ENTRY — MSS NOT YET CONFIRMED"
            )
            break
        if mss_out:
            if symbol.upper() == "XAUUSD" and mss_out["level"] < 1000:
                logger.warning(f"Skipping MSS alert for {symbol} - Invalid level {mss_out['level']}")
            else:
                if "BOS" in mss_out["description"]:
                    alert_key = f"{symbol}_bos_{mss_out['type']}_{mss_out['level']:.4f}"
                else:
                    alert_key = f"{symbol}_mss_{mss_out['time']}_{mss_out['type']}"
                if alert_key not in _sent_alerts:
                    _sent_alerts.add(alert_key)
                    signal_label = "BOS CONTINUATION" if "BOS" in mss_out["description"] else mss_out['type'].replace("_", " ")
                    if warning_msg:
                        pending_alerts.append(f"⚠️ *{symbol} - {signal_label} (BLOCKED)* ⚠️\n\n{warning_msg}\n\n_Structure broke, but setup was filtered out by rules. Do not trade._")
                    else:
                        if mss_out.get("quality") == "weak":
                            pending_alerts.append(f"⚠️ *{symbol} - {signal_label} (FAKEOUT WARNING)* ⚠️\n\nPrice closed at {fmt_price(mss_out['level'])}\nBias: {bias['tier']} (D1:{bias['d1_trend']} H4:{bias['h4_trend']} H1:{bias['h1_trend']})\n\n🛑 *Rejection Wick detected.*\n_This is likely a Judas Swing. No setup sent. Do not trade._")
                        else:
                            msg = f"🚨 *{symbol} - {signal_label}* 🚨\n\nPrice closed at {fmt_price(mss_out['level'])}\nBias: {bias['tier']} (D1:{bias['d1_trend']} H4:{bias['h4_trend']} H1:{bias['h1_trend']})\nSession: {killzone}\n"
                            if tg_instant_setup:
                                is_counter_trend = (tg_instant_setup["direction"] == "BUY" and not bias.get("allow_buy")) or (tg_instant_setup["direction"] == "SELL" and not bias.get("allow_sell"))
                                status_label = "⚡ INSTANT MSS" + (" (⚠️ COUNTER-TREND)" if is_counter_trend else "")
                                direction_emoji = "🟢 BUY" if tg_instant_setup["direction"] == "BUY" else "🔴 SELL"
                                msg += (f"\n\n🎯 *{direction_emoji} SETUP ({status_label})*\n"
                                        f"Entry: {fmt_price(tg_instant_setup['entry'])}\n"
                                        f"SL: {fmt_price(tg_instant_setup['sl'])}\n"
                                        f"TP1: {fmt_price(tg_instant_setup['tp1'])}\n"
                                        f"TP2: {fmt_price(tg_instant_setup['tp2'])} ({tg_instant_setup.get('tp_basis', 'next swing')})\n"
                                        f"R:R: 1 : {tg_instant_setup['rr']:.2f}\n\n"
                                        f"Zone: {tg_instant_setup['zone_type']}")
                            else:
                                msg += "\n\n🎯 *Setup Alert:* Risk/Reward not met. Do not trade."
                            pending_alerts.append(msg)
    for _msg in pending_alerts:
        send_telegram_alert(_msg)
    return {
        "symbol": symbol, "timeframe": timeframe, "ticker": used_source,
        "last_price": last_closed, "live_price": live_px, "live_price_is_tick": bool(is_tick),
        "structure": structure, "bias": bias, "mss": mss_out, "sweep": sweep_out, "sfp": sfp_out,
        "pdh": pdh, "pdl": pdl, "sessions": sessions, "dealing_range": dealing_range,
        "pools": pools_out, "obs": ob_out, "fvgs": fvg_out, "premium_discount": pd_zones,
        "buy_setup": buy_setup, "sell_setup": sell_setup,
        "stage1_buy_setup": stage1_buy, "stage1_sell_setup": stage1_sell,
        "warning": warning_msg, "killzone": killzone, "candles": candles,
        "swing_high_markers": sh_markers, "swing_low_markers": sl_markers,
        "smt_divergence": smt_result, "ote_levels": ote_result, "daily_open": daily_open,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "data_source": used_source, "mss_history": _mss_history,
        "current_spread": current_spread,
    }

def analyze(symbol: str, timeframe: str, use_ema_filter: bool = True, use_idm_filter: bool = True,
            use_htf_pd_filter: bool = True, use_dxy_filter: bool = True) -> Dict[str, Any]:
    rkey = _result_key(symbol, timeframe, use_ema_filter, use_idm_filter, use_htf_pd_filter, use_dxy_filter)
    now = time.time()
    with _cache_lock:
        entry = _result_cache.get(rkey)
        if entry and (now - entry[0]) < _RESULT_TTL:
            return entry[1]
    acquired_sem = False
    try:
        _scan_sem.acquire()
        acquired_sem = True
        lock = _get_analyze_lock(symbol, timeframe)
        with lock:
            now = time.time()
            with _cache_lock:
                entry = _result_cache.get(rkey)
                if entry and (now - entry[0]) < _RESULT_TTL:
                    return entry[1]
            try:
                res = _analyze_inner(symbol, timeframe, use_ema_filter, use_idm_filter, use_htf_pd_filter, use_dxy_filter)
            except Exception as e:
                logger.exception("analyze() failed for %s %s", symbol, timeframe)
                res = {"error": f"analyze failed for {symbol} {timeframe}: {e}", "symbol": symbol, "timeframe": timeframe}
            if isinstance(res, dict) and "error" not in res:
                with _cache_lock:
                    _result_cache[rkey] = (time.time(), res)
                    if len(_result_cache) > _CACHE_MAX:
                        oldest = min(_result_cache, key=lambda k: _result_cache[k][0])
                        _result_cache.pop(oldest, None)
            return res
    finally:
        if acquired_sem:
            _scan_sem.release()

def generate_pre_market_plan(symbol: str):
    logger.info(f"Generating Pre-Market Plan for {symbol}...")
    bias = get_bias(symbol)
    pdh, pdl = get_previous_day_hl(symbol)
    daily_open = get_daily_open(symbol)
    d1_df, _ = fetch_data_cached(symbol, "1d", ttl=1800)
    h4_df, _ = fetch_data_cached(symbol, "4h", ttl=300)
    last_price = 0.0
    if d1_df is not None and not d1_df.empty:
        last_price = safe_float(d1_df["close"].values[-1])
    htf_obs = bias.get("htf_obs", [])
    htf_obs = sorted(htf_obs, key=lambda x: abs(x["top"] - last_price) if x["type"] == "OB_BULL" else abs(x["bottom"] - last_price))
    res_msg = f"📋 *PRE-MARKET GAME PLAN: {symbol}* 📋\n\n"
    res_msg += f"Current Price: `{fmt_price(last_price)}`\n"
    res_msg += f"Daily Open: `{fmt_price(daily_open) if daily_open else 'N/A'}`\n"
    res_msg += f"D1 Trend: *{bias['d1_trend']}*\nH4 Trend: *{bias['h4_trend']}*\nH1 Trend: *{bias['h1_trend']}*\n"
    res_msg += f"Bias Tier: *{bias['tier']}*\n\n"
    if pdh and pdl:
        res_msg += f"🔑 *Key Levels:*\nPDH: `{fmt_price(pdh)}`\nPDL: `{fmt_price(pdl)}`\n\n"
    if htf_obs:
        res_msg += "🎯 *Nearest HTF Zones:*\n"
        for ob in htf_obs[:3]:
            zone_type = "Supply (Sell)" if ob["type"] == "OB_BEAR" else "Demand (Buy)"
            res_msg += f"- {ob['tf']} {zone_type}: `{fmt_price(ob['bottom'])} - {fmt_price(ob['top'])}`\n"
        res_msg += "\n"
    res_msg += "🧠 *Game Plan:*\n"
    if bias['tier'] == "STRONG":
        res_msg += "Look for 15m MSS in direction of the trend. Target the next HTF zone. Do not counter-trend."
    elif bias['tier'] == "CONFLICT":
        res_msg += "HTF Conflict detected. Wait for H1 and H4 to align before taking trades."
    else:
        res_msg += "Market is ranging. Wait for price to sweep PDH/PDL or HTF zones. Use the scanner for precise MSS entries."
    send_telegram_alert(res_msg)
    logger.info("Pre-Market Plan sent to Telegram.")
    return res_msg

# Tests
def _run_structural_tests():
    np.random.seed(42)
    n = 300
    prices = 100 + np.cumsum(np.random.randn(n) * 0.5)
    df = pd.DataFrame({"open": prices + np.random.randn(n) * 0.1,
                       "high": prices + np.abs(np.random.randn(n)) * 0.5,
                       "low": prices - np.abs(np.random.randn(n)) * 0.5,
                       "close": prices + np.random.randn(n) * 0.2},
                      index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"))
    df_swings = find_swings(df, "15m")
    assert "sh" in df_swings.columns and "sl" in df_swings.columns
    struct = detect_structure(df_swings)
    assert struct["trend"] in ("BULLISH", "BEARISH", "RANGING")
    obs = find_order_blocks(df_swings, "15m")
    assert isinstance(obs, list)
    breakers = find_breaker_blocks(df_swings, "15m")
    assert isinstance(breakers, list)
    fvgs = find_fvgs(df_swings, "15m")
    assert isinstance(fvgs, list)
    ifvgs = find_inversion_fvgs(df_swings, "15m")
    assert isinstance(ifvgs, list)
    pools = find_liquidity_pools(df_swings, struct, "15m")
    seen = set()
    for p in pools:
        key = (p["type"], round(p["price"], 5))
        assert key not in seen, f"Duplicate pool {key}"
        seen.add(key)
    dr = compute_dealing_range(df_swings, struct, "15m")
    assert dr is None or ("high" in dr and "low" in dr)
    assert _ranges_overlap(10, 10, 5, 8) is False
    assert _ranges_overlap(10, 5, 9, 6) is True
    assert isinstance(current_killzone("XAUUSD"), str)
    assert isinstance(current_killzone("BTCUSD"), str)
    fake_checklist = [
        {"label": "MSS Confirmed", "pass": True, "detail": ""},
        {"label": "HTF Bias", "pass": True, "detail": ""},
        {"label": "HTF PD", "pass": True, "detail": ""},
        {"label": "Sweep of SSL", "pass": True, "detail": ""},
        {"label": "IDM Swept", "pass": True, "detail": ""},
        {"label": "Price in DISCOUNT", "pass": True, "detail": ""},
        {"label": "In Killzone", "pass": True, "detail": ""},
        {"label": "Displacement", "pass": True, "detail": ""},
        {"label": "OB Fresh", "pass": True, "detail": ""},
        {"label": "R:R >= 2.0", "pass": True, "detail": ""},
        {"label": "Sequence Valid", "pass": True, "detail": ""},
        {"label": "Session Sweep", "pass": True, "detail": ""},
        {"label": "Unicorn Zone", "pass": True, "detail": ""},
        {"label": "Daily Open Align", "pass": True, "detail": ""},
        {"label": "Strong Displacement", "pass": True, "detail": ""},
        {"label": "SFP Detected", "pass": True, "detail": ""},
        {"label": "Breaker Confluence", "pass": True, "detail": ""},
        {"label": "IFVG Confluence", "pass": True, "detail": ""},
    ]
    assert score_checklist(fake_checklist) == 37, f"got {score_checklist(fake_checklist)}"
    assert "US100" in INSTRUMENT_MAP
    assert "US100" in YF_FALLBACK
    assert "US100" in INDEX_SYMBOLS
    logger.info("✅ Structural tests passed")

def _run_fix_regression_tests():
    closes = np.array([100.0, 101.0, 102.0, 111.0, 105.0, 106.0, 107.0, 108.0])
    assert find_break_bar(closes, 110.0, True, 0) == 3
    assert find_break_bar(closes, 110.0, True, 3) == 3
    assert find_break_bar(closes, 110.0, True, 4) == len(closes) - 1
    assert find_break_bar(closes, 103.0, False, 4) == len(closes) - 1
    plateau_n = 30
    tail_highs = np.linspace(100, 90, plateau_n)
    tail_lows = np.linspace(95, 85, plateau_n)
    tail_opens = np.linspace(99, 89, plateau_n)
    tail_closes = np.linspace(99, 89, plateau_n)
    highs = np.concatenate(([100, 110, 110, 110, 100], tail_highs))
    lows = np.concatenate(([95, 105, 105, 105, 95], tail_lows))
    opens = np.concatenate(([99, 108, 108, 108, 99], tail_opens))
    closes_arr = np.concatenate(([99, 108, 108, 108, 99], tail_closes))
    df_p = pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes_arr},
                        index=pd.date_range("2024-01-01", periods=len(highs), freq="15min", tz="UTC"))
    df_swings = find_swings(df_p, "15m")
    sh_idx = [i for i, v in enumerate(df_swings["sh"].values) if v]
    assert len(sh_idx) == 1
    assert 1 <= sh_idx[0] <= 3
    np.random.seed(0)
    n = 300
    common_trend = np.linspace(100, 200, n)
    a = common_trend + np.random.randn(n) * 0.5
    b = common_trend + np.random.randn(n) * 0.5
    assert np.corrcoef(a, b)[0, 1] > 0.95
    ret_a = np.diff(a) / a[:-1]
    ret_b = np.diff(b) / b[:-1]
    assert abs(np.corrcoef(ret_a, ret_b)[0, 1]) < 0.2
    logger.info("✅ Fix regression tests passed")

def _make_golden_ohlc() -> pd.DataFrame:
    n = 50
    opens = np.full(n, 100.0)
    highs = np.full(n, 100.4)
    lows = np.full(n, 99.6)
    closes = np.full(n, 100.0)
    opens[30], closes[30] = 100.5, 99.5
    highs[30], lows[30] = 100.8, 99.3
    opens[31], closes[31] = 99.6, 103.5
    highs[31], lows[31] = 104.0, 99.5
    for i in range(32, n):
        opens[i], closes[i] = 103.8, 104.0
        highs[i], lows[i] = 104.5, 103.5
    return pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes},
                        index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"))

def _run_golden_fixture_test(mod):
    import unittest.mock as mock
    with _cache_lock:
        _forming_cache.clear()
        _df_cache.clear()
        _bias_cache.clear()
        _failure_cache.clear()
        _analyze_cache.clear()
        _result_cache.clear()
        _spread_cache.clear()
    golden_df = _make_golden_ohlc()
    obs = find_order_blocks(golden_df.copy(), "15m")
    assert len(obs) >= 1
    assert any(o["type"] == "OB_BULL" for o in obs)
    fvgs = find_fvgs(golden_df.copy(), "15m")
    assert len(fvgs) >= 1
    assert any(f["type"] == "FVG_BULL" for f in fvgs)
    neutral_bias = {"d1_trend": "RANGING", "h4_trend": "RANGING", "h1_trend": "RANGING",
                    "h4_levels": [], "htf_obs": [], "h4_pd": "DISCOUNT",
                    "allow_buy": True, "allow_sell": True, "tier": "NEUTRAL", "reason": "mock"}
    with mock.patch.object(mod, "fetch_data_with_live", return_value=(golden_df.copy(), None, "GOLDEN", False)), \
         mock.patch.object(mod, "fetch_data_cached", return_value=(golden_df.copy(), "GOLDEN")), \
         mock.patch.object(mod, "get_bias", return_value=neutral_bias), \
         mock.patch.object(mod, "get_dxy_trend", return_value="RANGING"), \
         mock.patch.object(mod, "get_current_spread", return_value=0.0):
        result = analyze("XAUUSD", "15m")
    assert "error" not in result
    assert len(result["obs"]) >= 1
    assert len(result["fvgs"]) >= 1
    logger.info("✅ Golden fixture test passed")

def _run_sweep_per_side_test():
    n = 30
    opens = np.full(n, 100.0)
    highs = np.full(n, 100.5)
    lows = np.full(n, 99.5)
    closes = np.full(n, 100.0)
    highs[10] = 101.0
    lows[15] = 99.0
    highs[20] = 101.5
    closes[20] = 100.8
    lows[22] = 98.5
    closes[22] = 99.3
    df = pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes},
                      index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"))
    structure = {"swing_highs": [{"index": 10, "price": 101.0}],
                 "swing_lows": [{"index": 15, "price": 99.0}]}
    sweep = detect_recent_sweep(df, structure, lookback=30)
    assert sweep is not None
    assert sweep["bsl"] is not None and sweep["bsl"]["index"] == 20
    assert sweep["ssl"] is not None and sweep["ssl"]["index"] == 22
    assert sweep["latest"]["index"] == 22
    zone = {"quality": 2.5, "touches": 0}
    buy_cl = build_checklist("BUY", None, None, None, True, zone, 2.0, sweep=sweep, sessions={}, atr=1.0)
    sell_cl = build_checklist("SELL", None, None, None, True, zone, 2.0, sweep=sweep, sessions={}, atr=1.0)
    buy_sweep = next(c for c in buy_cl if c["label"].startswith("Sweep of"))
    sell_sweep = next(c for c in sell_cl if c["label"].startswith("Sweep of"))
    assert buy_sweep["pass"] is True
    assert sell_sweep["pass"] is True
    logger.info("✅ Sweep per-side test passed")

def _run_cache_eviction_test():
    test_cache: Dict[str, Tuple[float, int]] = {}
    for i in range(_CACHE_MAX + 10):
        _cache_set(test_cache, f"key_{i}", i)
    assert len(test_cache) == _CACHE_MAX
    assert f"key_{_CACHE_MAX + 9}" in test_cache
    assert "key_0" not in test_cache
    assert "key_9" not in test_cache
    assert "key_10" in test_cache
    logger.info("✅ Cache eviction test passed")

def _run_429_test():
    import unittest.mock as mock
    fake = mock.MagicMock()
    fake.status_code = 429
    fake.raise_for_status = mock.MagicMock()
    with mock.patch.object(requests, "get", return_value=fake) as mock_get:
        result = oanda_request("https://example.com", {"Authorization": "Bearer test"})
    assert result is None
    assert mock_get.call_count == 1
    fake.raise_for_status.assert_not_called()
    logger.info("✅ 429 handling test passed")

def _run_analyze_test(mod):
    import unittest.mock as mock
    with mod._cache_lock:
        mod._forming_cache.clear()
        mod._df_cache.clear()
        mod._bias_cache.clear()
        mod._failure_cache.clear()
        mod._analyze_cache.clear()
        mod._result_cache.clear()
        mod._spread_cache.clear()
    np.random.seed(7)
    n = 300
    prices = 2000 + np.cumsum(np.random.randn(n) * 2)
    mock_df = pd.DataFrame({"open": prices + np.random.randn(n) * 0.5,
                            "high": prices + np.abs(np.random.randn(n)) * 1.0,
                            "low": prices - np.abs(np.random.randn(n)) * 1.0,
                            "close": prices + np.random.randn(n) * 0.5},
                           index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"))
    fake_bias = {"d1_trend": "BULLISH", "h4_trend": "BULLISH", "h1_trend": "BULLISH",
                 "h4_levels": [], "htf_obs": [], "h4_pd": "DISCOUNT",
                 "allow_buy": True, "allow_sell": False, "tier": "STRONG", "reason": "mock"}
    with mock.patch.object(mod, "fetch_data_with_live", return_value=(mock_df.copy(), 2050.0, "MOCK", False)), \
         mock.patch.object(mod, "fetch_data_cached", return_value=(mock_df.copy(), "MOCK")), \
         mock.patch.object(mod, "get_bias", return_value=fake_bias), \
         mock.patch.object(mod, "get_dxy_trend", return_value="RANGING"), \
         mock.patch.object(mod, "get_current_spread", return_value=0.0):
        result = analyze("XAUUSD", "15m")
    assert isinstance(result, dict)
    assert "error" not in result
    assert result.get("symbol") == "XAUUSD"
    assert isinstance(result.get("candles"), list) and len(result["candles"]) > 0
    assert "stage1_buy_setup" in result and "stage1_sell_setup" in result
    logger.info("✅ analyze() end-to-end test passed")

# ==========================================
# BUG FIX #14: dedicated Stage 1 test
# ==========================================
def _run_stage1_test(mod):
    import unittest.mock as mock
    with _cache_lock:
        _forming_cache.clear()
        _df_cache.clear()
        _bias_cache.clear()
        _failure_cache.clear()
        _analyze_cache.clear()
        _result_cache.clear()
        _spread_cache.clear()
    np.random.seed(11)
    n = 80
    prices = 100 + np.cumsum(np.random.randn(n) * 0.3)
    df = pd.DataFrame({
        "open": prices + np.random.randn(n) * 0.1,
        "high": prices + np.abs(np.random.randn(n)) * 0.4,
        "low": prices - np.abs(np.random.randn(n)) * 0.4,
        "close": prices + np.random.randn(n) * 0.15,
    }, index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"))
    df_swings = find_swings(df, "15m")
    structure = detect_structure(df_swings)
    obs = find_order_blocks(df_swings, "15m")
    fvgs = find_fvgs(df_swings, "15m")
    ifvgs = find_inversion_fvgs(df_swings, "15m")
    pools = find_liquidity_pools(df_swings, structure, "15m")
    neutral_bias = {"d1_trend": "RANGING", "h4_trend": "RANGING", "h1_trend": "RANGING",
                    "h4_levels": [], "htf_obs": [], "h4_pd": None,
                    "allow_buy": True, "allow_sell": True, "tier": "NEUTRAL", "reason": "mock"}
    with mock.patch.object(mod, "get_dxy_trend", return_value="RANGING"), \
         mock.patch.object(mod, "get_previous_day_hl", return_value=(None, None)):
        s1_buy, s1_sell = compute_stage1_setups(
            df_swings, structure, obs, [], fvgs, ifvgs, pools, None,
            "15m", "XAUUSD", neutral_bias, True,
            None, None, 0.0, {}, None,
            True, True, True
        )
    for s in (s1_buy, s1_sell):
        if s is not None:
            assert isinstance(s, dict)
            assert "entry" in s and "sl" in s and "tp1" in s and "rr" in s
            assert s["stage"] == "STAGE_1_EARLY"
            assert s["rr"] >= MIN_RR
            assert "poi_bottom" in s and "poi_top" in s
    logger.info("✅ Stage 1 function test passed (no crash)")
# ==========================================

def _run_smoke_test():
    _run_structural_tests()
    _run_fix_regression_tests()
    _run_golden_fixture_test(sys.modules[__name__])
    _run_sweep_per_side_test()
    _run_cache_eviction_test()
    _run_429_test()
    _run_analyze_test(sys.modules[__name__])
    _run_stage1_test(sys.modules[__name__])
    logger.info("✅ All smoke tests passed")

if __name__ == "__main__":
    if "--test" in sys.argv:
        _run_smoke_test()
    elif "--plan" in sys.argv:
        generate_pre_market_plan("XAUUSD")