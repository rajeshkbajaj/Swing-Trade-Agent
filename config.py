# Either point to a public Chartink scanner URL/slug (auto-extracts the clause)
# OR set SCAN_CLAUSE directly. SCANNER_URL takes priority if set.
#
# PRIMARY: VCP (Volatility Contraction Pattern) breakouts. These pre-align with
# our scoring rules (uptrend + clean base + pivot breakout + volatility
# contraction), so far more names survive the MIN_SCORE gate and the ML filter.
#
# SECONDARY (wider net, more noise): daily-volume-gainers-5. Only worth using
# when the regime is 🟢 RISK_ON and the VCP shortlist is thin. Most hits from
# it will be extended / weekly-downtrend names that our scorer penalises.
SCANNER_URL = "https://chartink.com/screener/vcp-breakout-pattern"

# Paste the Chartink scanner's scan_clause here (Chartink's SPA no longer
# embeds it in the page HTML, so we can't auto-extract it). Open the scanner
# in a browser -> "Edit Scan" -> copy the Scan Clause textbox and paste below.
#
# The default below is a best-effort approximation of the secondary
# https://chartink.com/screener/daily-volume-gainers-5 scanner
# ("today's volume >= 5x the 20-day average volume, in cash stocks"). It is
# only used as a fallback clause; the primary flow drives the VCP URL above
# through the Playwright extractor.
CHARTINK_SCAN_CLAUSE = (
    "( {cash} ( latest volume >= 5 * latest sma( volume , 20 ) "
    "and latest close >= 20 ) )"
)

# Fallback raw scan clause (used only if SCANNER_URL is None / fails).
SCAN_CLAUSE = "( {cash} ( latest close > latest sma( latest close , 50 ) ) )"

# Top N stocks to return after scoring
TOP_N = 10

# Max parallel threads when downloading OHLCV
MAX_WORKERS = 24

# History window for indicators
HISTORY_PERIOD = "6mo"
HISTORY_INTERVAL = "1d"

# Risk parameters (ATR multiples)
STOP_LOSS_ATR_MULT = 1.5
TARGET_ATR_MULT = 3.0

# Minimum acceptable risk-reward on a fresh signal. Trades below this are
# DROPPED (not just displayed with a warning). A 1.5 floor ensures you never
# take a setup where a losing trade wipes more than 1.5 winning trades'
# expectancy. Set to 0 to disable the gate and see everything.
MIN_RISK_REWARD = 1.5

# --- Data caching (avoids re-downloading from Yahoo on every scan) ---
CACHE_ENABLED = True
CACHE_TTL_MINUTES = 60          # re-use cached OHLCV for this long
CACHE_DIR = ".cache"

# --- Intraday stability: score on completed daily bars only ------------------
# Yahoo's daily feed includes TODAY's still-forming candle during market hours.
# Scoring on that partial bar makes RSI/ADX/ATR%/volume (and therefore the ML
# probability) drift through the session, so the "Rules + ML" set changes on
# every re-scan. With this ON we drop today's forming bar until the session is
# settled (after MARKET_CLOSE_IST_HOUR), so results are stable all day and match
# the backtest's "enter at next bar" semantics.
SCORE_ON_COMPLETED_BARS = True
MARKET_CLOSE_IST_HOUR = 16      # after 16:00 IST today's daily bar is final

# --- Instrument filtering ---
# Drop indices / ETFs / liquid & gilt funds that pollute the stock list
# (e.g. NIFTY*, BANKNIFTY, GILT*, *ETF, *LIQUID, *BEES).
EXCLUDE_NON_EQUITY = True

# --- Relative strength benchmark ---
BENCHMARK_SYMBOL = "^NSEI"      # NIFTY 50 index on Yahoo Finance

# --- Position sizing ---
ACCOUNT_SIZE = 100000.0         # total trading capital (₹)
RISK_PER_TRADE_PCT = 1.0        # % of capital risked per trade

# --- Quality / liquidity gate (applied before a stock can be picked) ---
# These keep illiquid micro-caps and dead/lottery-ticket volatility out of the
# results. They are enforced both in the live scorer and the backtest so the
# two stay consistent. Set ENABLE_QUALITY_FILTERS = False to disable entirely.
ENABLE_QUALITY_FILTERS = True
MIN_PRICE = 50.0                # reject penny stocks below this close (₹)
MIN_TURNOVER_CR = 5.0           # min 20-day avg daily turnover (price×vol), ₹ crore
ATR_PCT_MIN = 0.015             # min ATR as a fraction of price (avoid dead names)
ATR_PCT_MAX = 0.10              # max ATR as a fraction of price (avoid wild names)

# --- Fundamental quality overlay (live picks only; cached because yfinance info is slow) ---
# Fundamentals are best used as a quality overlay for swing trades, not as the
# primary timing engine. Missing data is treated neutrally so good technical
# setups are not rejected only because Yahoo lacks a field for an NSE stock.
ENABLE_FUNDAMENTALS = True
FUNDAMENTAL_CACHE_TTL_DAYS = 7
FUNDAMENTAL_WEIGHT = 0.15        # final live score = technical*(1-w) + fundamental*w
ENABLE_FUNDAMENTAL_FILTER = False
MIN_FUNDAMENTAL_SCORE = 40       # used only if ENABLE_FUNDAMENTAL_FILTER=True
MIN_MARKET_CAP_CR = 1000.0       # prefer at least mid/small-cap liquidity/coverage
MAX_TRAILING_PE = 80.0           # soft valuation sanity cap; very high PE gets no points
MIN_ROE_PCT = 8.0                # profitability quality threshold
MAX_DEBT_TO_EQUITY = 150.0       # yfinance usually reports debt/equity as percent

# ---- A+ deep-dive (a_plus_analysis.py) ----
# Overall = tech*w_tech + fund*w_fund + holding*w_hold. Must sum to 1.0.
A_PLUS_WEIGHTS = {"tech": 0.55, "fund": 0.30, "hold": 0.15}
# Shareholding changes once a quarter, so it is cached much longer than prices.
SHAREHOLDING_CACHE_TTL_DAYS = 7

# --- Market regime filter (NIFTY 200-EMA + India VIX) ------------------------
# Rationale: rule-based swing longs work well when the broad market is trending
# up and vol is contained; they whipsaw in risk-off tapes. This filter gates
# and/or size-adjusts new entries based on regime. Applied in both live scoring
# and backtest so results stay consistent.
ENABLE_REGIME_FILTER = True
REGIME_BENCHMARK = "^NSEI"           # NIFTY 50
REGIME_EMA_LEN = 200                 # long-term trend gauge
REGIME_SLOPE_LOOKBACK = 21           # ~1 month slope of the EMA
REGIME_VIX_SYMBOL = "^INDIAVIX"      # India VIX on Yahoo
REGIME_VIX_HIGH = 22.0               # above -> risk-off vol
REGIME_VIX_ELEVATED = 17.0           # above -> half size
# What the scorer / backtest does in each regime:
#   RISK_ON   -> full size, no penalty
#   NEUTRAL   -> half size, +5 score penalty (be picky)
#   RISK_OFF  -> skip new longs entirely (unless overridden)
REGIME_SKIP_ON_RISK_OFF = True
REGIME_NEUTRAL_SIZE_MULT = 0.5
REGIME_NEUTRAL_SCORE_PENALTY = 5


# --- Earnings blackout -------------------------------------------------------
# Skip entries within +/- N calendar days of the next earnings release to avoid
# gap risk on ATR-based stops. Data from yfinance Ticker.calendar; missing data
# is treated as "unknown" and does NOT block the trade (fail-open, so a Yahoo
# outage never silently zeros out picks).
ENABLE_EARNINGS_BLACKOUT = True
EARNINGS_BLACKOUT_DAYS = 3
EARNINGS_CACHE_TTL_DAYS = 3


# --- Backtest realism (costs, slippage, exits) -------------------------------
# Real-world round-trip cost in India for retail: brokerage + STT + exchange +
# GST + stamp ~= 0.20-0.30% of notional. Slippage on breakouts easily adds
# another 0.10-0.15%. Ignoring this makes backtests look better than reality.
BACKTEST_COST_PCT = 0.0025           # 0.25% round-trip on notional
BACKTEST_SLIPPAGE_PCT = 0.0010       # 0.10% adverse slippage at entry & exit

# Trailing / partial-profit exit. Locks in gains on trending winners.
ENABLE_TRAILING_EXIT = True
PARTIAL_PROFIT_R = 1.5               # take 1/2 off at 1.5R, move stop to BE
CHANDELIER_ATR_MULT = 3.0            # trail remainder by high - 3*ATR


# --- Advanced signals (breakout / multi-timeframe / sector RS) ---------------
# All computed inside scoring.compute_features() so backtest and live share
# the same logic. Weights match the "expert trader" prescription:
#
#   Pivot-high breakout on volume ......... +12
#   Volatility contraction (bottom 20%) ... +8
#   Clean base (15-40d, <25% deep) ........ +10
#   Weekly bullish (RSI>50 & > EMA20) ..... +10
#   Weekly EMA20 falling .................. -10
#   RS line at 63-day high ................ +10
#   Top-3 sector by 63d RS ................ +5 (applied post-scoring in app)
#
# Toggle SECTOR_RS_TOP_K / SECTOR_RS_MIN_MEMBERS to tune the sector boost.
SECTOR_RS_TOP_K = 3
SECTOR_RS_MIN_MEMBERS = 2            # ignore sectors with fewer scored stocks


# --- Scoring v2 (evidence-based re-weighting) --------------------------------
# The original score_row weights were hand-tuned on mean-reversion intuition.
# `research/component_audit.py` measured every rule against 147k bars of forward EXCESS
# return (stock minus the F&O average that day) and found several weights have
# the wrong sign -- most importantly the overbought / over-extended PENALTIES,
# which were the two strongest POSITIVE predictors in the sample.
#
# v2 keeps only the changes that were sign-stable across both halves of the
# sample, and deliberately does NOT flip the penalties into large bonuses
# (that would bet everything on the momentum regime continuing).
#
# OFF by default: flip to True, or A/B it via `python -m research.scoring_ab_test`.
SCORING_V2 = False


# --- ML meta-labeler (Lopez de Prado technique) ------------------------------
# Trained via the "ML Filter" tab; used as an opt-in filter in Pro Scan.
# The model predicts P(target-hit-before-stop) given features at the signal
# bar. If P >= ML_MIN_PROB we take the trade, else we skip it. Fails OPEN
# when the model file is absent, so the base flow always works.
ML_MODEL_PATH = ".cache/meta_model.joblib"
ML_MIN_PROB = 0.55                   # threshold to take a signal
ML_TRAINING_MIN_SCORE = 60           # widen the training set beyond MIN_SCORE
ML_TRAINING_MAX_HOLD = 15


# --- Upstox broker integration (optional) ------------------------------------
# Official Upstox API v2. Used for LIVE quotes, account funds/positions, and
# (optionally) real order placement. Everything fails soft -> the agent works
# without it and falls back to Yahoo. See UPSTOX_SETUP.md.
#
# PREFER setting these as environment variables (never commit real secrets):
#   $env:UPSTOX_API_KEY="..."; $env:UPSTOX_API_SECRET="..."
# The values below are only a fallback for local dev.
UPSTOX_API_KEY = "616ae7d5-2571-4851-b831-2e707cc2b6c9"                  # your app's API key (client_id)
UPSTOX_API_SECRET = "3epo9ux03f"               # your app's API secret (client_secret)
UPSTOX_REDIRECT_URI = "http://localhost:8501"  # must match the app's redirect URL
# Safety: order placement stays a DRY RUN unless you explicitly flip this AND
# pass dry_run=False from the UI. Keeps you from firing live orders by accident.
UPSTOX_ALLOW_LIVE_ORDERS = False


