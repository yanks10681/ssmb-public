import os
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

ET = ZoneInfo("America/New_York")

# Discord channels
DISCORD_WEBHOOK_URL  = os.getenv("DISCORD_WEBHOOK_URL")   # 30m swing signals
DISCORD_BRIEFING_URL = os.getenv("DISCORD_BRIEFING_URL")  # calendar / briefing
DISCORD_INTRADAY_URL = os.getenv("DISCORD_INTRADAY_URL")  # 5m intraday signals
DISCORD_OPTIONS_URL       = os.getenv("DISCORD_OPTIONS_URL")        # index options signals
DISCORD_BREAKING_NEWS_URL = os.getenv("DISCORD_BREAKING_NEWS_URL")  # Mila breaking news alerts

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")

# Tradovate instruments supported for direct execution
TRADOVATE_INSTRUMENTS = {"MES1!", "MYM1!", "MNQ1!", "MCL1!", "MGC1!"}

# Per-instrument contract quantity — override via env vars e.g. TRADOVATE_QTY_MNQ=2
TRADOVATE_QTY_MAP = {
    "MNQ1!": int(os.getenv("TRADOVATE_QTY_MNQ", 2)),
    "MYM1!": int(os.getenv("TRADOVATE_QTY_MYM", 4)),
    "MES1!": int(os.getenv("TRADOVATE_QTY_MES", 1)),
    "MCL1!": int(os.getenv("TRADOVATE_QTY_MCL", 1)),
    "MGC1!": int(os.getenv("TRADOVATE_QTY_MGC", 1)),
}

# Risk management
DAILY_LOSS_LIMIT       = float(os.getenv("DAILY_LOSS_LIMIT", 200))
CONSECUTIVE_LOSS_LIMIT = int(os.getenv("CONSECUTIVE_LOSS_LIMIT", 3))
NEWS_WINDOW_MINUTES    = int(os.getenv("NEWS_WINDOW_MINUTES", 30))

# Tradier (options data + execution)
TRADIER_API_TOKEN  = os.getenv("TRADIER_API_TOKEN")
TRADIER_BASE_URL   = os.getenv("TRADIER_BASE_URL", "https://api.tradier.com")    # market data — always live
TRADIER_TRADING_URL= os.getenv("TRADIER_TRADING_URL", TRADIER_BASE_URL)          # order execution — set to sandbox for testing
TRADIER_ACCOUNT_ID = os.getenv("TRADIER_ACCOUNT_ID", "")
ADRIENNE_EXECUTE      = os.getenv("ADRIENNE_EXECUTE", "false").lower() == "true"
ADRIENNE_QTY          = int(os.getenv("ADRIENNE_QTY",          "1"))
ADRIENNE_QTY_MAX      = int(os.getenv("ADRIENNE_QTY_MAX",      "5"))
ADRIENNE_T1_CLOSE_PCT = float(os.getenv("ADRIENNE_T1_CLOSE_PCT", "0.50"))
ADRIENNE_STOP_PCT     = float(os.getenv("ADRIENNE_STOP_PCT",     "0.50"))
ADRIENNE_IV_CRUSH_THR = float(os.getenv("ADRIENNE_IV_CRUSH_THR", "0.70"))
ADRIENNE_THETA_THR    = float(os.getenv("ADRIENNE_THETA_THR",    "0.80"))

# Signal commentary agent (Mando/Fredo async AI analysis)
SIGNAL_COMMENTARY = os.getenv("SIGNAL_COMMENTARY", "false").lower() == "true"

# Social sentiment (Mila — StockTwits + Google Trends)
STOCKTWITS_APP_KEY            = os.getenv("STOCKTWITS_APP_KEY")          # optional, raises rate limit
SOCIAL_SUPPRESS_ENABLED       = os.getenv("SOCIAL_SUPPRESS_ENABLED", "false").lower() == "true"
SOCIAL_POLL_INTERVAL_STOCKTWITS = int(os.getenv("SOCIAL_POLL_INTERVAL_STOCKTWITS", "30"))
SOCIAL_POLL_INTERVAL_TRENDING   = int(os.getenv("SOCIAL_POLL_INTERVAL_TRENDING", "120"))

# Marketaux quota management (free tier: 100 req/day, 3 articles/req)
MARKETAUX_DAILY_LIMIT   = int(os.getenv("MARKETAUX_DAILY_LIMIT",   "95"))   # safe cap below 100
MARKETAUX_RTH_INTERVAL  = int(os.getenv("MARKETAUX_RTH_INTERVAL",  "420"))  # 7 min during RTH
MARKETAUX_PRE_INTERVAL  = int(os.getenv("MARKETAUX_PRE_INTERVAL",  "840"))  # 14 min pre-market
MARKETAUX_POST_INTERVAL = int(os.getenv("MARKETAUX_POST_INTERVAL", "480"))  # 8 min post-market
MARKETAUX_OFF_INTERVAL  = int(os.getenv("MARKETAUX_OFF_INTERVAL",  "2880")) # 48 min overnight

# Rate limiting
RATE_LIMIT        = int(os.getenv("RATE_LIMIT", 10))        # requests
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", 60)) # seconds

# IP whitelisting
# TradingView webhook IPs — https://www.tradingview.com/support/solutions/43000529348
ENABLE_IP_WHITELIST = os.getenv("ENABLE_IP_WHITELIST", "false").lower() == "true"
TRADINGVIEW_IPS = {
    "52.89.214.238",
    "34.212.75.30",
    "54.218.53.128",
    "52.32.178.7",
}
