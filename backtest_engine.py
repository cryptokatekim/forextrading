"""
Ultra-Lightweight backtest engine for Render Free Tier.
"""
import os
import sys
import gc
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pandas as pd
import numpy as np
import scanner_engine as se
from datetime import datetime, timezone

def run_backtest(symbol, timeframe, starting_balance=1000.0, risk_per_trade=0.01,
                 window_size=150, entry_wait_bars=20, max_hold_bars=100,
                 analysis_step=10, min_rr=1.5): # Reduced sizes to prevent timeout
    
    try:
        df, src = se.fetch_data(symbol, timeframe)
        if df is None or len(df) < 100:
            return {"error": f"Not enough data from {src}"}

        # --- AGGRESSIVE MEMORY SAFEGUARD ---
        # Cut data to the last 500 bars to ensure it runs in <5 seconds
        max_bars = 500
        if len(df) > max_bars:
            df = df.tail(max_bars).copy()

        df = se.find_swings(df, timeframe)

        trades = []
        balance = starting_balance
        equity_curve = [{"time": int(df.index[0].timestamp()), "balance": round(balance, 2)}]

        start_i = max(50, window_size)
        end_i = len(df) - 1
        i = start_i
        skipped_no_entry = 0
        skipped_low_rr = 0
        analyzed = 0

        while i < end_i:
            analyzed += 1
            if analyzed % 20 == 0:
                gc.collect() # Free up memory

            window = df.iloc[max(0, i - window_size):i + 1].copy()
            if len(window) < 50:
                i += analysis_step
                continue

            try:
                structure = se.detect_structure(window)
                mss = se.detect_mss(window, structure)
                pools = se.find_liquidity_pools(window, structure, timeframe)
                obs = se.find_order_blocks(window, timeframe)
                fvgs = se.find_fvgs(window, timeframe, lookback=50)
                last_close = float(window["close"].values[-1])
                pd_zones = se.premium_discount(window, structure, last_close)
                bias = {"d1_trend": "BULLISH", "h4_trend": "BULLISH", "allow_buy": True, "allow_sell": True, "reason": "backtest"}
                
                buy, sell = se.generate_scenarios(
                    window, structure, obs, fvgs, pools, pd_zones,
                    timeframe, mss, symbol=symbol, bias=bias, killzone_ok=True
                )
            except Exception:
                i += analysis_step
                continue

            setup = None
            if buy and sell:
                setup = buy if buy["rr"] >= sell["rr"] else sell
            elif buy:
                setup = buy
            elif sell:
                setup = sell

            if not setup:
                i += analysis_step
                continue

            direction = setup["direction"]
            entry = float(setup["entry"])
            sl = float(setup["sl"])
            tp1 = float(setup["tp1"])
            tp2 = float(setup["tp2"])
            risk_points = abs(entry - sl)
            if risk_points <= 0:
                i += analysis_step
                continue

            reward_1 = abs(tp1 - entry)
            if reward_1 < risk_points * min_rr:
                skipped_low_rr += 1
                i += analysis_step
                continue

            trigger_idx = None
            for j in range(i + 1, min(i + 1 + entry_wait_bars, end_i)):
                bar = df.iloc[j]
                if direction == "BUY" and float(bar["low"]) <= entry:
                    trigger_idx = j; break
                elif direction == "SELL" and float(bar["high"]) >= entry:
                    trigger_idx = j; break

            if trigger_idx is None:
                skipped_no_entry += 1
                i += analysis_step
                continue

            outcome = None
            exit_price = entry
            exit_idx = trigger_idx
            for k in range(trigger_idx + 1, min(trigger_idx + max_hold_bars, end_i)):
                bar = df.iloc[k]
                high = float(bar["high"])
                low = float(bar["low"])

                if direction == "BUY":
                    if low <= sl: outcome, exit_price, exit_idx = "SL", sl, k; break
                    if high >= tp2: outcome, exit_price, exit_idx = "TP2", tp2, k; break
                    if high >= tp1: outcome, exit_price, exit_idx = "TP1", tp1, k; break
                else:
                    if high >= sl: outcome, exit_price, exit_idx = "SL", sl, k; break
                    if low <= tp2: outcome, exit_price, exit_idx = "TP2", tp2, k; break
                    if low <= tp1: outcome, exit_price, exit_idx = "TP1", tp1, k; break

            if outcome is None:
                i = exit_idx + 1
                continue

            if outcome == "SL": r_multiple = -1.0
            elif outcome == "TP1": r_multiple = abs(tp1 - entry) / risk_points
            else: r_multiple = abs(tp2 - entry) / risk_points

            pnl_dollars = r_multiple * (balance * risk_per_trade)
            balance += pnl_dollars

            trades.append({
                "entry_time": int(df.index[trigger_idx].timestamp()),
                "exit_time": int(df.index[exit_idx].timestamp()),
                "direction": direction, "entry": round(entry, 2), "sl": round(sl, 2),
                "tp1": round(tp1, 2), "tp2": round(tp2, 2), "outcome": outcome,
                "r_multiple": round(r_multiple, 2), "pnl": round(pnl_dollars, 2),
                "balance": round(balance, 2), "confidence": setup.get("confidence", "MEDIUM"),
                "zone_type": setup.get("zone_type", ""), "bars_held": exit_idx - trigger_idx,
            })
            equity_curve.append({"time": int(df.index[exit_idx].timestamp()), "balance": round(balance, 2)})
            i = exit_idx + 1

        total = len(trades)
        if total == 0:
            return {
                "symbol": symbol, "timeframe": timeframe, "data_source": src, "total_trades": 0,
                "skipped_no_entry": skipped_no_entry, "skipped_low_rr": skipped_low_rr,
                "win_rate": 0, "profit_factor": 0, "final_balance": round(balance, 2),
                "starting_balance": starting_balance, "net_pnl": round(balance - starting_balance, 2),
                "trades": [], "equity_curve": equity_curve, "bars_analyzed": analyzed,
                "note": "No setups triggered."
            }

        wins = [t for t in trades if t["outcome"] in ("TP1", "TP2")]
        losses = [t for t in trades if t["outcome"] == "SL"]
        gross_win = sum(t["pnl"] for t in wins)
        gross_loss = abs(sum(t["pnl"] for t in losses))

        win_rate = len(wins) / total * 100
        profit_factor = (gross_win / gross_loss) if gross_loss > 0 else 999
        avg_r = sum(t["r_multiple"] for t in trades) / total

        return {
            "symbol": symbol, "timeframe": timeframe, "data_source": src, "total_trades": total,
            "wins": len(wins), "losses": len(losses), "skipped_no_entry": skipped_no_entry,
            "skipped_low_rr": skipped_low_rr, "bars_analyzed": analyzed,
            "win_rate": round(win_rate, 1), "profit_factor": round(profit_factor, 2),
            "avg_r_multiple": round(avg_r, 2), "final_balance": round(balance, 2),
            "starting_balance": starting_balance, "net_pnl": round(balance - starting_balance, 2),
            "trades": trades[-100:], "equity_curve": equity_curve,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        return {"error": f"Backtest failed: {str(e)}"}

def backtest(symbol, timeframe, **kwargs):
    return run_backtest(symbol, timeframe, **kwargs)