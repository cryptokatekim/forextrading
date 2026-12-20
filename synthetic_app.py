from flask import Flask, render_template, request, jsonify
import synthetic_engine
import logging

app = Flask(__name__)

# Suppress Flask logging to keep the console clean
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

@app.route('/')
def index():
    return render_template('synthetic_scanner.html')

@app.route('/api/scan')
def api_scan():
    symbol = request.args.get('symbol', 'R_75')
    timeframe = request.args.get('tf', '5m')
    
    try:
        result = synthetic_engine.analyze(symbol, timeframe)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)})

# --- NEW: Background Scanner for ALL pairs ---
@app.route('/api/scan_all')
def api_scan_all():
    timeframe = request.args.get('tf', '15m')
    setups = []
    
    # Scan every symbol in the engine's dictionary
    for sym in synthetic_engine.SYNTHETIC_SYMBOLS.keys():
        try:
            # We only care about the setup, so we don't need the full candle data
            res = synthetic_engine.analyze(sym, timeframe)
            if res and "setup" in res and res["setup"] is not None:
                setups.append({
                    "symbol": sym,
                    "name": res["name"],
                    "setup": res["setup"]
                })
        except Exception:
            continue
            
    return jsonify({"setups": setups})

if __name__ == '__main__':
    print("🚀 Starting Synthetic Web UI on http://127.0.0.1:5007")
    app.run(host='0.0.0.0', port=5007, debug=False)