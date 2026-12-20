import MetaTrader5 as mt5

# Initialize the connection to the running MT5 terminal
if not mt5.initialize():
    print(f"initialize() failed, error code: {mt5.last_error()}")
    quit()

# Get account info
account_info = mt5.account_info()
if account_info is not None:
    print(f"✅ Connected to account: {account_info.login}")
    print(f"✅ Balance: {account_info.balance}")

# Check if we can see Volatility 75
symbol_info = mt5.symbol_info("Volatility 75 Index")
if symbol_info is not None:
    print(f"✅ Found Symbol: {symbol_info.name}")
    print(f"✅ Current Bid: {symbol_info.bid}")
else:
    print("❌ Could not find Volatility 75 Index")

mt5.shutdown()