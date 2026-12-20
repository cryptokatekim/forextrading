import synthetic_engine
import time

# Update this to match your account balance
BANKROLL = 10000.0 

# The engine expects the MT5 symbol name, which is exactly "R_75" in our engine config
SYMBOL = "R_75"
TIMEFRAME = "5m" # You can change this to "15m" if you want fewer, higher-quality signals

print(f"🚀 Starting Synthetic Scanner for {SYMBOL} on {TIMEFRAME}...")
print(f"💰 Bankroll set to ${BANKROLL}\n")

while True:
    try:
        # Run the analysis
        result = synthetic_engine.analyze(SYMBOL, timeframe=TIMEFRAME)
        
        # Check for errors (like MT5 disconnecting)
        if "error" in result:
            print(f"❌ Error: {result['error']}")
        else:
            setup = result.get("setup")
            current_price = result.get("last_price")
            
            if setup:
                # A setup was found!
                print("\n" + "="*40)
                print(f"🚨 {setup['strategy']} SETUP FOUND 🚨")
                print(f"Direction: {setup['direction']}")
                print(f"Entry: {setup['entry']}")
                print(f"SL: {setup['sl']}")
                print(f"TP1: {setup['tp1']}")
                print(f"TP2: {setup['tp2']}")
                print(f"Confidence: {setup['confidence']}")
                print(f"Kelly Stake: ${setup.get('kelly_stake_usd', 0.0)}")
                
                mc = setup.get('monte_carlo_stats', {})
                print(f"Max DD Est: {mc.get('avg_max_drawdown_pct')}%")
                print("="*40 + "\n")
            else:
                # No setup right now
                print(f"[{time.strftime('%H:%M:%S')}] Scanning {SYMBOL}... No setup. Price: {current_price}")
                
    except Exception as e:
        print(f"Error running engine: {e}")
        
    # Wait 60 seconds before scanning again
    time.sleep(60)