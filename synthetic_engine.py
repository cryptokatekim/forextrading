"""
Synthetic Indices Engine — MetaTrader 5 Integration
"""
import os
import sys
import time
import math
import random
import numpy as np
import pandas as pd
from datetime import datetime, timezone

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

# --- CONFIG ---
SYNTHETIC_SYMBOLS = {
    "R_10":     {"name": "Volatility 10",  "kind": "reversion"},
    "R_25":     {"name": "Volatility 25",  "kind": "reversion"},
    "R_50":     {"name": "Volatility 50",  "kind": "reversion"},
    "R_75":     {"name": "Volatility 75",  "kind": "reversion"},
    "R_100":    {"name": "Volatility 100", "kind": "reversion"},
    "JD10":     {"name": "Jump 10",        "kind": "reversion"},
    "JD25":     {"name": "Jump 25",        "kind": "reversion"},
    "JD50":     {"name": "Jump 50",        "kind": "reversion"},
    "JD75":     {"name": "Jump 75",        "kind": "reversion"},
    "JD100":    {"name": "Jump 100",       "kind": "reversion"},
    "BOOM500":  {"name": "Boom 500",       "kind": "spike"},
    "BOOM1000": {"name": "Boom 1000",      "kind": "spike"},
    "CRASH500": {"name": "Crash 500",      "kind": "spike"},
    "CRASH1000":{"name": "Crash 1000",     "kind": "spike"},
    "STPRNG":   {"name": "Step Index",     "kind": "step"},
}

MT5_SYMBOL_MAP = {
    "R_10": "Volatility 10 Index", "R_25": "Volatility 25 Index", "R_50": "Volatility 50 Index",
    "R_75": "Volatility 75 Index", "R_100": "Volatility 100 Index", "JD10": "Jump 10 Index",
    "JD25": "Jump 25 Index", "JD50": "Jump 50 Index", "JD75": "Jump 75 Index", "JD100": "Jump 100 Index",
    "BOOM500": "Boom 500 Index", "BOOM1000": "Boom 1000 Index", "CRASH500": "Crash 500 Index",
    "CRASH1000": "Crash 1000 Index", "STPRNG": "Step Index",
}

TF_GRANULARITY = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400}

_cache = {}
CACHE_TTL = 45
MAX_SPREAD_MULTIPLIER = 1.5 

def _cache_get(key):
    if key in _cache:
        ts, val = _cache[key]
        if time.time() - ts < CACHE_TTL: return val
    return None

def _cache_set(key, val):
    _cache[key] = (time.time(), val)

def _safe_float(v, default=0.0):
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f): return default
        return f
    except Exception: return default

def _ensure_mt5_connected():
    if mt5 is None: return False, "MetaTrader5 module not installed."
    if not mt5.terminal_info():
        if not mt5.initialize(): return False, f"MT5 initialize() failed."
    return True, "Connected"

def fetch_candles(symbol, timeframe, count=500):
    if symbol not in SYNTHETIC_SYMBOLS: return None, f"Unknown symbol {symbol}"
    mt5_symbol = MT5_SYMBOL_MAP.get(symbol, symbol)
    key = f"{mt5_symbol}_{timeframe}_{count}"
    cached = _cache_get(key)
    if cached is not None: return cached, "MT5 (CACHE)"

    ok, msg = _ensure_mt5_connected()
    if not ok: return None, msg

    tf_map = {"1m": mt5.TIMEFRAME_M1, "5m": mt5.TIMEFRAME_M5, "15m": mt5.TIMEFRAME_M15, "1h": mt5.TIMEFRAME_H1, "4h": mt5.TIMEFRAME_H4}
    mt5_tf = tf_map.get(timeframe, mt5.TIMEFRAME_M5)

    if not mt5.symbol_select(mt5_symbol, True): return None, f"Symbol {mt5_symbol} not found."
    rates = mt5.copy_rates_from_pos(mt5_symbol, mt5_tf, 0, count)
    
    if rates is None or len(rates) == 0: return None, f"No data for {mt5_symbol}."

    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s', utc=True)
    df.set_index('time', inplace=True)
    df = df[['open', 'high', 'low', 'close', 'tick_volume']]

    if len(df) < 50: return None, "Not enough candles."
    _cache_set(key, df)
    return df, "MT5"

def get_current_spread(symbol):
    ok, msg = _ensure_mt5_connected()
    if not ok: return 0.0
    mt5_symbol = MT5_SYMBOL_MAP.get(symbol, symbol)
    info = mt5.symbol_info(mt5_symbol)
    if info is None: return 0.0
    return float(info.spread) * info.point

def compute_indicators(df, bb_period=20, bb_std=2.0, rsi_period=14, atr_period=14):
    df = df.copy()
    df["ma"] = df["close"].rolling(bb_period).mean()
    df["sd"] = df["close"].rolling(bb_period).std()
    df["bb_up"] = df["ma"] + bb_std * df["sd"]
    df["bb_dn"] = df["ma"] - bb_std * df["sd"]
    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0).rolling(rsi_period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(rsi_period).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))
    tr = pd.concat([df["high"] - df["low"], (df["high"] - df["close"].shift()).abs(), (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    df["atr"] = tr.rolling(atr_period).mean()
    df["vol_ma"] = df["tick_volume"].rolling(20).mean()
    return df

def _last(df, col):
    try: return _safe_float(df[col].iloc[-1], 0.0)
    except Exception: return 0.0

def _efficiency_ratio(closes, n=20):
    if len(closes) < n + 1: return 0.0
    window = closes[-(n + 1):]
    net = abs(window[-1] - window[0])
    path = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
    return net / path if path > 0 else 0.0

def _consecutive_beyond_band(df, side, max_check=6):
    count = 0
    for i in range(len(df) - 1, max(len(df) - 1 - max_check, 0), -1):
        c = _safe_float(df["close"].iloc[i])
        u = _safe_float(df["bb_up"].iloc[i])
        l = _safe_float(df["bb_dn"].iloc[i])
        if side == "upper" and u > 0 and c > u: count += 1
        elif side == "lower" and l > 0 and c < l: count += 1
        else: break
    return count

def _rejection_candle(df):
    if len(df) < 2: return None
    last = df.iloc[-1]
    o, h, l, c = _safe_float(last["open"]), _safe_float(last["high"]), _safe_float(last["low"]), _safe_float(last["close"])
    body = abs(c - o); rng = h - l
    if rng <= 0: return None
    if (h - max(o, c)) > body * 1.5 and (h - max(o, c)) > rng * 0.5: return "bearish"
    if (min(o, c) - l) > body * 1.5 and (min(o, c) - l) > rng * 0.5: return "bullish"
    return None

def _rsi_divergence(df, direction):
    if len(df) < 4: return False
    try:
        h_now, h_prev = _safe_float(df["high"].iloc[-1]), _safe_float(df["high"].iloc[-2])
        l_now, l_prev = _safe_float(df["low"].iloc[-1]), _safe_float(df["low"].iloc[-2])
        rsi_now, rsi_prev = _safe_float(df["rsi"].iloc[-1]), _safe_float(df["rsi"].iloc[-2])
        if direction == "SELL": return h_now > h_prev and rsi_now < rsi_prev
        else: return l_now < l_prev and rsi_now > rsi_prev
    except Exception: return False

def calculate_kelly_stake(win_rate, rr, bankroll=1000.0, kelly_fraction=0.5):
    if rr <= 0 or win_rate <= 0: return 0.0
    kelly_pct = win_rate - ((1.0 - win_rate) / rr)
    if kelly_pct <= 0: return 0.0 
    safe_kelly = min(kelly_pct * kelly_fraction, 0.05)
    return round(bankroll * safe_kelly, 2)

def run_monte_carlo(win_rate, rr, num_trades=100, num_simulations=1000):
    if win_rate <= 0 or rr <= 0: return {"error": "Invalid win rate"}
    max_drawdowns = []; final_balances = []
    for _ in range(num_simulations):
        balance = 1000.0; peak = balance; max_dd = 0.0
        for _ in range(num_trades):
            risk_amt = balance * 0.01
            if random.random() < win_rate: balance += risk_amt * rr
            else: balance -= risk_amt
            if balance > peak: peak = balance
            dd = (peak - balance) / peak
            if dd > max_dd: max_dd = dd
        max_drawdowns.append(max_dd * 100); final_balances.append(balance)
    return {
        "avg_max_drawdown_pct": round(sum(max_drawdowns) / len(max_drawdowns), 1),
        "worst_max_drawdown_pct": round(max(max_drawdowns), 1),
        "avg_final_balance": round(sum(final_balances) / len(final_balances), 2),
        "profit_probability_pct": round((sum(1 for b in final_balances if b > 1000.0) / len(final_balances)) * 100, 1),
    }

def strategy_reversion(df, symbol, h1_trend, current_spread, reject_reasons):
    df = compute_indicators(df)
    if len(df) < 50: reject_reasons.append("Not enough data"); return None

    close, ma, up, dn, sd, rsi, atr = _last(df, "close"), _last(df, "ma"), _last(df, "bb_up"), _last(df, "bb_dn"), _last(df, "sd"), _last(df, "rsi"), _last(df, "atr")
    if ma <= 0 or sd <= 0 or atr <= 0 or close <= 0: reject_reasons.append("Invalid indicator values"); return None

    if current_spread > (atr * 0.15): reject_reasons.append(f"Spread too wide ({current_spread:.2f} > {atr*0.15:.2f})"); return None
    
    median_atr = df["atr"].median()
    if median_atr > 0 and atr > (median_atr * 2.5): reject_reasons.append("ATR too high (extreme volatility)"); return None

    er = _efficiency_ratio(df["close"].values, n=20)
    if er > 0.50: reject_reasons.append(f"Market trending too hard (ER {er:.2f} > 0.50)"); return None

    bandwidth_pct = ((up - dn) / ma) * 100 if ma > 0 else 0
    if bandwidth_pct < 0.10: reject_reasons.append("Bands squeezing (low volatility)"); return None

    direction = None
    if close > up and rsi >= 68: direction = "SELL"
    elif close < dn and rsi <= 32: direction = "BUY"
    
    if not direction: 
        reject_reasons.append(f"Price not at extreme bands (RSI: {rsi:.1f})")
        return None

    last_candle, prev_candle = df.iloc[-1], df.iloc[-2]
    sweep_fail = None
    if direction == "SELL" and _safe_float(prev_candle["high"]) > up and _safe_float(prev_candle["close"]) < up: sweep_fail = "bearish"
    elif direction == "BUY" and _safe_float(prev_candle["low"]) < dn and _safe_float(prev_candle["close"]) > dn: sweep_fail = "bullish"

    if direction == "SELL" and sweep_fail != "bearish": reject_reasons.append("No SFP sweep on upper band"); return None
    if direction == "BUY" and sweep_fail != "bullish": reject_reasons.append("No SFP sweep on lower band"); return None

    if direction == "BUY" and h1_trend == "BEARISH": reject_reasons.append("H1 Trend filter conflict (Buy against Bearish)"); return None
    if direction == "SELL" and h1_trend == "BULLISH": reject_reasons.append("H1 Trend filter conflict (Sell against Bullish)"); return None

    side = "upper" if direction == "SELL" else "lower"
    if _consecutive_beyond_band(df, side, max_check=6) > 3: reject_reasons.append("Price hugging band (trend, not reversion)"); return None

    last_open, last_close = _safe_float(last_candle["open"]), _safe_float(last_candle["close"])
    if direction == "SELL" and last_close >= last_open: reject_reasons.append("Waiting for red rejection candle close"); return None 
    if direction == "BUY" and last_close <= last_open: reject_reasons.append("Waiting for green rejection candle close"); return None 

    rejection = _rejection_candle(df)
    rejection_ok = (rejection == "bearish" and direction == "SELL") or (rejection == "bullish" and direction == "BUY")
    divergence_ok = _rsi_divergence(df, direction)

    rsi_now, rsi_prev = _safe_float(df["rsi"].iloc[-1]), _safe_float(df["rsi"].iloc[-2])
    rsi_turning = (rsi_now < rsi_prev) if direction == "SELL" else (rsi_now > rsi_prev)

    z = (close - ma) / sd if sd > 0 else 0
    vol_ratio = atr / df["atr"].median()
    dynamic_sl_mult = min(max(1.8 * vol_ratio, 1.8), 4.0) 

    entry = close
    if direction == "BUY": sl = entry - dynamic_sl_mult * atr; tp1 = ma; tp2 = up
    else: sl = entry + dynamic_sl_mult * atr; tp1 = ma; tp2 = dn

    risk = abs(entry - sl)
    rr = abs(tp1 - entry) / risk if risk > 0 else 0
    if rr < 1.5: reject_reasons.append(f"R:R too low ({rr:.2f} < 1.5)"); return None

    last_vol = _safe_float(last_candle["tick_volume"])
    vol_ma = _safe_float(last_candle["vol_ma"])
    vol_confirm = last_vol > (vol_ma * 1.2)

    if not vol_confirm: reject_reasons.append("Volume too low on rejection candle"); return None

    pts = sum(1 for c in [
        h1_trend == ("BEARISH" if direction == "SELL" else "BULLISH"),
        True, True, vol_confirm, True, (z >= 2.0 if direction == "SELL" else z <= -2.0),
        er <= 0.40, (rejection_ok or divergence_ok)
    ] if c)
    
    confidence = "HIGH" if pts >= 7 else "MEDIUM"
    est_win_rate = 0.68 if confidence == "HIGH" else 0.58
    kelly_stake = calculate_kelly_stake(est_win_rate, rr, bankroll=1000.0)
    mc_stats = run_monte_carlo(est_win_rate, rr)

    return {
        "direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": rr,
        "confidence": confidence, "strategy": "Mean Reversion (SFP + Vol)", "score": pts, "total": 8,
        "note": f"Fade extreme deviation after SFP sweep (Z={z:.2f}, ER={er:.2f}).",
        "kelly_stake_usd": kelly_stake, "monte_carlo_stats": mc_stats
    }

def strategy_spike(df, symbol, symbol_type, h1_trend, current_spread, reject_reasons):
    df = compute_indicators(df)
    body = (df["close"] - df["open"]).abs()
    avg_body = body.rolling(30).mean()
    atr = _last(df, "atr")
    
    if current_spread > (atr * 0.20): reject_reasons.append(f"Spread too wide ({current_spread:.2f})"); return None
    median_atr = df["atr"].median()
    if median_atr > 0 and atr > (median_atr * 2.5): reject_reasons.append("ATR too high"); return None

    spike_idx, spike_dir, spike_vol, spike_vol_ma = None, None, 0.0, 0.0
    for i in range(len(df) - 3, len(df)):
        if i < 30: continue
        b, a = _safe_float(body.iloc[i]), _safe_float(avg_body.iloc[i])
        if a > 0 and b > a * 3.0:
            spike_idx = i; spike_dir = "UP" if df["close"].iloc[i] > df["open"].iloc[i] else "DOWN"
            spike_vol = _safe_float(df["tick_volume"].iloc[i]); spike_vol_ma = _safe_float(df["vol_ma"].iloc[i])

    if spike_idx is None: reject_reasons.append("No spike detected recently"); return None
    if spike_idx == len(df) - 1: reject_reasons.append("Spike just happened, waiting for close"); return None
    if spike_vol_ma > 0 and spike_vol < (spike_vol_ma * 1.5): reject_reasons.append("Spike volume too low (fakeout)"); return None

    direction = "SELL" if spike_dir == "UP" else "BUY"
    spike_candle = df.iloc[spike_idx]
    spike_high, spike_low = _safe_float(spike_candle["high"]), _safe_float(spike_candle["low"])
    spike_range = spike_high - spike_low
    current_close = _safe_float(df["close"].iloc[-1])
    
    if spike_dir == "UP":
        if not (spike_high - (spike_range * 0.618) <= current_close <= spike_high - (spike_range * 0.5)): reject_reasons.append("Price not in 50-61.8% retracement zone"); return None
    else:
        if not (spike_low + (spike_range * 0.5) <= current_close <= spike_low + (spike_range * 0.618)): reject_reasons.append("Price not in 50-61.8% retracement zone"); return None

    last_candle = df.iloc[-1]
    last_close, last_open = _safe_float(last_candle["close"]), _safe_float(last_candle["open"])
    if direction == "SELL" and last_close >= last_open: reject_reasons.append("Waiting for red candle close"); return None
    if direction == "BUY" and last_close <= last_open: reject_reasons.append("Waiting for green candle close"); return None

    entry = current_close
    dynamic_sl_mult = min(max(1.5 * (atr / df["atr"].median()), 1.5), 3.0)
    if direction == "BUY": sl = entry - dynamic_sl_mult * atr; tp1 = entry + 1.0 * atr; tp2 = entry + 2.0 * atr
    else: sl = entry + dynamic_sl_mult * atr; tp1 = entry - 1.0 * atr; tp2 = entry - 2.0 * atr

    risk = abs(entry - sl)
    rr = abs(tp1 - entry) / risk if risk > 0 else 0
    if rr < 1.5: reject_reasons.append(f"R:R too low ({rr:.2f})"); return None

    est_win_rate = 0.70
    return {
        "direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": rr,
        "confidence": "HIGH", "strategy": "Spike Fade (Fib+Vol)",
        "note": "Fade the high-volume spike at the 50-61.8% Fib retracement.",
        "kelly_stake_usd": calculate_kelly_stake(est_win_rate, rr, 1000.0), "monte_carlo_stats": run_monte_carlo(est_win_rate, rr)
    }

def strategy_step(df, symbol, h1_trend, current_spread, reject_reasons):
    df = compute_indicators(df)
    close, atr, ma = _last(df, "close"), _last(df, "atr"), _last(df, "ma")
    if current_spread > (atr * 0.15): reject_reasons.append(f"Spread too wide"); return None
    
    lookback = min(60, len(df) - 1)
    recent = df.iloc[-lookback:]
    range_high, range_low = _safe_float(recent["high"].max()), _safe_float(recent["low"].min())
    if range_high <= range_low: reject_reasons.append("Invalid range"); return None

    direction = None
    if close >= range_high * 0.999: direction = "SELL"
    elif close <= range_low * 1.001: direction = "BUY"
    if not direction: reject_reasons.append("Price not at range boundary"); return None

    if direction == "BUY" and h1_trend == "BEARISH": reject_reasons.append("H1 conflict"); return None
    if direction == "SELL" and h1_trend == "BULLISH": reject_reasons.append("H1 conflict"); return None

    last_candle = df.iloc[-1]
    if direction == "SELL" and _safe_float(last_candle["close"]) >= _safe_float(last_candle["open"]): reject_reasons.append("Waiting for red close"); return None
    if direction == "BUY" and _safe_float(last_candle["close"]) <= _safe_float(last_candle["open"]): reject_reasons.append("Waiting for green close"); return None

    entry = close; dynamic_sl_mult = min(max(1.5 * (atr / df["atr"].median()), 1.5), 3.0)
    if direction == "BUY": sl = entry - dynamic_sl_mult * atr; tp1 = ma; tp2 = range_high
    else: sl = entry + dynamic_sl_mult * atr; tp1 = ma; tp2 = range_low

    risk = abs(entry - sl); rr = abs(tp1 - entry) / risk if risk > 0 else 0
    if rr < 1.5: reject_reasons.append(f"R:R too low ({rr:.2f})"); return None

    est_win_rate = 0.65
    return {
        "direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "rr": rr,
        "confidence": "HIGH", "strategy": "Range Fade", "note": "Fade the boundary — target the mean",
        "kelly_stake_usd": calculate_kelly_stake(est_win_rate, rr, 1000.0), "monte_carlo_stats": run_monte_carlo(est_win_rate, rr)
    }

def analyze(symbol, timeframe="5m"):
    if symbol not in SYNTHETIC_SYMBOLS: return {"error": f"Unknown symbol {symbol}"}
    meta = SYNTHETIC_SYMBOLS[symbol]
    reject_reasons = [] # <--- NEW: Track why we reject
    
    if datetime.now(timezone.utc).hour == 0: return {"error": "Blocked: Server reset hour (00:00 UTC)."}

    df, src = fetch_candles(symbol, timeframe)
    if df is None: return {"error": f"Fetch error: {src}"}

    current_spread = get_current_spread(symbol)
    h1_trend = "RANGING"
    h1_df, _ = fetch_candles(symbol, "1h")
    if h1_df is not None and len(h1_df) >= 50:
        h1_df = compute_indicators(h1_df)
        if _last(h1_df, "close") > _last(h1_df, "ma"): h1_trend = "BULLISH"
        elif _last(h1_df, "close") < _last(h1_df, "ma"): h1_trend = "BEARISH"

    kind = meta["kind"]
    setup = None
    if kind == "reversion": setup = strategy_reversion(df, symbol, h1_trend, current_spread, reject_reasons)
    elif kind == "spike": setup = strategy_spike(df, symbol, kind, h1_trend, current_spread, reject_reasons)
    elif kind == "step": setup = strategy_step(df, symbol, h1_trend, current_spread, reject_reasons)

    tail = df.tail(300)
    candles = [{"time": int(idx.timestamp()), "open": _safe_float(r["open"]), "high": _safe_float(r["high"]), "low": _safe_float(r["low"]), "close": _safe_float(r["close"]), "volume": _safe_float(r["tick_volume"])} for idx, r in tail.iterrows()]
    
    dfi = compute_indicators(df)
    tail_i = dfi.tail(300)
    ma_line, up_line, dn_line = [], [], []
    for idx, r in tail_i.iterrows():
        t = int(idx.timestamp())
        if pd.notna(r["ma"]): ma_line.append({"time": t, "value": _safe_float(r["ma"])})
        if pd.notna(r["bb_up"]): up_line.append({"time": t, "value": _safe_float(r["bb_up"])})
        if pd.notna(r["bb_dn"]): dn_line.append({"time": t, "value": _safe_float(r["bb_dn"])})

    return {
        "symbol": symbol, "name": meta["name"], "kind": kind, "timeframe": timeframe,
        "data_source": src, "last_price": _safe_float(df["close"].iloc[-1]), "setup": setup,
        "reject_reasons": reject_reasons if not setup else [], # Output the reasons
        "candles": candles, "ma_line": ma_line, "bb_up_line": up_line, "bb_dn_line": dn_line,
        "current_spread": current_spread, "generated_at": datetime.now(timezone.utc).isoformat(),
    }