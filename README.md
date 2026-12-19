# Swing-Trade Agent

Self-contained Python agent that:
1. Pulls a stock shortlist from a **Chartink** scanner (URL or scan clause).
2. Downloads daily OHLCV from Yahoo Finance.
3. Scores each stock 0-100 on swing-trade quality (trend, momentum, volume, ATR-based R:R).
4. Prints the **top 10** with entry / stop-loss / target and saves a JSON snapshot.
5. (Optional) Adds **LLM commentary** explaining the picks.
6. (Optional) Runs a **backtest** to validate the scoring rules on history.

This project has **zero dependency** on the surrounding workspace - move the folder anywhere.

## Setup

```powershell
cd swing-trade-agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Configure

Open `config.py`:

```python
SCANNER_URL = "https://chartink.com/screener/vcp-breakout-pattern"
SCAN_CLAUSE = "..."   # fallback only - used if SCANNER_URL fails
TOP_N = 10
```

> The VCP (Volatility Contraction Pattern) scanner is the default because its
> hits pre-align with our scoring rules. `daily-volume-gainers-5` is kept as
> a secondary "wider net" option in the sidebar — use it only in a 🟢 RISK_ON
> regime when the VCP shortlist is thin. Whichever source you pick, always
> apply the ML filter (Step 3b) before trading.

## Run the daily agent

### Official NSE workflow

For setup, daily usage, settings, result interpretation and troubleshooting,
see the **[NSE Tab User Guide](NSE_USER_GUIDE.md)**.

The Streamlit app has a separate **NSE** section. Click **Run complete NSE
analysis** to run the entire workflow **inside the project**; no external NSE
pages, chart websites, or manual checkboxes are required. The dashboard:

- Automatically selects the strongest 1-5 indices positive on both daily and
  30-day returns, scans sectors you choose, or scans NIFTY 500. Strength equally weights daily/30-day
  percentile ranks.
- Screens constituents within 2-5% of their 52-week highs. Red days remain
  eligible for low-volume pullbacks. The user-selected analysis limit defaults
  to 20; analyzed and deferred counts are displayed explicitly.
- Fetches up to a year of official daily OHLC, volume and delivery history
  for shortlisted names and calculates all chart rules. NSE's top-25 live
  volume feed prioritizes candidates, but missing ratios are calculated from
  daily history rather than treated as zero.
- Automatically checks surveillance indicators, board meetings and corporate
  action ex-dates over the selected 3-15-calendar-day holding window. Market-wide
  calendar responses are reused within the scan.
- Displays per-stock reasons, embedded candlestick/EMA/resistance charts,
  volume/delivery charts, calculated stops, indicative 2R targets and CSV exports.
  Pre-open positive gaps with >=100,000 matched shares appear as dated context.

**Automatic chart rules:** close above rising EMA20 and EMA50 (each higher than
the preceding session); a bullish daily close above the previous 20-session
high; >=2x both prior 5/10-session average volumes; and delivery >=50% (adjustable)
and >=1.2x the preceding 20-session delivery average. Alternatively, a pullback
requires a low within 1% of EMA20, close above EMA20, volume <=80% of its prior
20-session average, and a delivery-confirmed breakout in the preceding 10 sessions.
Stops are buffered 0.1% below the breakout candle low or the pullback's most
recent 5-session low. The target is an arithmetic **2R planning level**, not
a price forecast.

Enter account equity and available cash to calculate whole-share, unleveraged
position sizes using the selected 1-2% account-risk cap. Leaving equity at zero
skips sizing, and cannot produce a fully sized pass. Sizing is per trade, not
a portfolio allocation. Fees, slippage and gaps are excluded; actual losses
can exceed the planned stop risk. **No orders are placed.**

At least 51 completed candles are required for EMA slopes. Today's candle is
excluded before 18:00 IST; history must match the expected completed exchange
session (using NSE's previous-session metadata, including weekends/holidays).
Missing, stale or incomplete required feeds are **UNVERIFIED**, not a pass.
Prices are unadjusted, so corporate actions can distort indicators.

All requests are user-triggered; results and settings stay in the current
Streamlit session with source URLs and retrieval timestamps. **Auto** uses
official NSE APIs, falling back to isolated **background headless Playwright**
when blocked. It never navigates the user's browser to NSE.
**API only** and **Playwright** are also selectable. Install the browser once:

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

The EOD panel downloads NSE's combined Full Bhavcopy and Security Deliverable
CSV, or accepts an official CSV/ZIP upload. CM-UDiFF reports without delivery
fields are explicitly rejected for delivery analysis. Report publication may
be delayed; holidays have no report. NSE can block either transport, in which
case the UI displays the error rather than substituting third-party data.
Volume/delivery are screening evidence, **not proof of institutional buying**.

```powershell
python main.py
```

Output:
- Rich table: Symbol · Score · Price · SL · Target · R:R · Reasons.
- `output/top_<timestamp>.json` for downstream use.

## Run with LLM re-ranking (optional, recommended)

`llm_rerank.py` **changes the
ranking**: it asks an LLM to score each candidate 0-100 and emit a
TRADE / WATCH / SKIP verdict, then blends that with the deterministic rule
score to produce a final ranking.

The LLM layer is **entirely opt-in**. Nothing here calls an LLM by default:
the Streamlit sidebar checkbox `Enable LLM re-rank` starts off, and even
when enabled the re-rank only runs when you click **Run LLM re-rank**.
Safe to use on shared / office machines -- no request is issued unless
you explicitly ask for one.

Why it works: the rule scorer is the floor (it filters out junk and computes
SL / target deterministically); the LLM only re-weights conviction on the
already-vetted shortlist. With `--alpha 0.6`, the rule score still owns 60%
of the final number, so a hallucinating LLM cannot promote a bad name very
far. Set `--alpha 1.0` to ignore the LLM entirely, `0.0` to follow it blindly.

### Cloud (Gemini Flash -- default, free personal tier)
Get a personal key at https://aistudio.google.com/apikey (Google account,
free tier, ~15 requests/min). **Use your own key, not an office / shared one.**
```powershell
$env:GEMINI_API_KEY="AIza..."
python llm_rerank.py                                # gemini-2.0-flash, alpha=0.6
python llm_rerank.py --model gemini-1.5-flash       # older / cheaper
```

### Cloud (OpenAI, paid)
```powershell
$env:LLM_PROVIDER="openai"
$env:OPENAI_API_KEY="sk-..."
python llm_rerank.py                                # gpt-4o-mini, alpha=0.6
```

### Local & free (Ollama)
```powershell
# one-time
# 1) install Ollama from https://ollama.com
# 2) ollama pull llama3.1            (or qwen2.5, mistral, phi3, ...)
$env:LLM_PROVIDER="ollama"
$env:LLM_MODEL="llama3.1"
python llm_rerank.py
```

Output:
- Rich table: Symbol · Final · Rule · LLM · Verdict · Price · SL · TGT · R:R · Thesis / Risk.
- `output/llm_ranked_<timestamp>.json` for downstream use.

What's fed to the LLM (per candidate):
- Symbol, rule score, technical sub-score, fundamental sub-score and reasons
- Price, ATR-based SL / target, R:R
- Fundamentals: market cap (Cr), P/E, ROE %, D/E
- Recent action: last 10 closes, last 5 volumes, 10-day % change,
  distance from 52-week high/low

## Run a backtest (optional)

```powershell
python backtest.py                      # default NIFTY-ish universe
python backtest.py my_symbols.txt       # custom: one symbol per line
```

The backtester walks 2 years of history, fires a paper trade whenever the
score crosses `MIN_SCORE` (default 70), exits on SL / target / 15-day timeout,
and reports:
- trades, win rate, average R, best/worst R, expectancy, days held,
- outcome breakdown (TARGET / STOP / TIME).

Tune `MIN_SCORE`, `MAX_HOLD_DAYS`, and the ATR multiples in the file/`config.py`
to find a stable rule set.

## Launch the web dashboard

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

Then open http://localhost:8501. The dashboard lets you:
- Edit the Chartink URL / clause, `TOP_N`, workers, and ATR multiples in the sidebar.
- **🔎 Scan** tab – fetch + score the universe, view ranked picks, save / download JSON & CSV, including dedicated F&O-only and Nifty 50-only lists.
- **🧪 Backtest** tab – choose a universe (default / F&O / last scan / custom), tune `MIN_SCORE`, `MAX_HOLD_DAYS`, lookback, and run – see summary metrics, outcome breakdown, and the full trade log (CSV download).
- **🗂 History** tab – browse and download any previously saved `output/*.json` snapshot.

## How scoring works

`swing_scorer.py` awards points for each bullish criterion that fires on the latest candle:

| Signal | Points |
|---|---:|
| Price > EMA20 > EMA50 (uptrend stack) | 25 |
| RSI 50-65 (healthy momentum) | 20 |
| RSI 45-50 (recovery) | 10 |
| MACD above signal line | 15 |
| ADX > 25 (strong trend) | 15 |
| ADX 20-25 (trend forming) | 8 |
| Volume > 1.2x 20-day avg | 15 |
| Close > 20-day mean | 10 |
| **Pivot-high breakout on ≥1.5× volume (20d)** | **+12** |
| **Volatility contracted (ATR% in bottom 20% of 63d)** | **+8** |
| **Clean base (15–40 days since 63d high, ≤25% deep)** | **+10** |
| **Weekly bullish (RSI > 50 AND close > EMA20)** | **+10** |
| **RS line at 63-day high (Minervini)** | **+10** |
| **Top-3 sector by 63d RS** | **+5** |
| Weekly EMA20 falling | −10 |
| Extended >12% above EMA20 (chase risk) | −8 |
| Overbought RSI (>75) | −10 |
| Lagging NIFTY by >5% (63d) | −5 |

Score is clamped 0–100.


Stop-loss = `price - 1.5 * ATR`, Target = `price + 3.0 * ATR` -> default R:R ~ 1:2.

## Market regime filter

Rule-based swing longs whipsaw in downtrends. Before every scan the agent
classifies the market using **NIFTY vs its 200-day EMA** and **India VIX**:

| Regime | Trigger | Effect |
|---|---|---|
| RISK_ON | NIFTY > 200EMA, EMA rising, VIX < 17 | Full size, no penalty |
| NEUTRAL | Mixed trend OR VIX ≥ 17 | ½ size, −5 to score |
| RISK_OFF | NIFTY < 200EMA and falling, OR VIX ≥ 22 | Skip new longs |

Tune / disable in `config.py` (`ENABLE_REGIME_FILTER`, `REGIME_VIX_HIGH`, etc.).
Both the live scanner and the backtest use the same rules, applied
point-in-time in the backtester so historical numbers reflect the same filter.

## Earnings blackout

Entries within `EARNINGS_BLACKOUT_DAYS` (default 3) of the next results date
are skipped to avoid gap risk that would blow through the ATR stop. Data is
pulled from `yfinance.Ticker.earnings_dates` / `.calendar`, cached for 3 days.
Missing data fails **open** (trade allowed) — a Yahoo outage will not silently
zero out the whole watchlist.

## Trailing / partial-profit exits (backtest)

`ENABLE_TRAILING_EXIT = True` in `config.py` swaps the fixed 3×ATR target for:

1. Take 1/2 off at **1.5R**, move stop to breakeven.
2. Trail the remainder by **Chandelier Exit** = `rolling_high − 3×ATR`.
3. Time-exit at `MAX_HOLD_DAYS` if still open.

The backtest also enters on the **next bar's open** (not signal-day close) and
subtracts realistic **round-trip cost** (`BACKTEST_COST_PCT`, default 0.25%)
and **slippage** (`BACKTEST_SLIPPAGE_PCT`, default 0.10%) at both entry and
exit. Set these to zero for an idealised backtest.


## Files

```
swing-trade-agent/
├── app.py               # Streamlit dashboard shell: sidebar, shared helpers, section router
├── ui_tabs/             # one render() module per dashboard section (scan, results, paper, ...)
├── nse_tab.py / nse_workflow.py   # NSE automated swing scanner
├── scan_picks_log.py    # forward log + grading of scanner picks
├── results_calendar.py  # results run-up calendar and forecasts
├── runup_history.py     # past result run-ups and grading
├── predictions_log.py   # forecast log and scorecard
├── fno_tab.py           # F&O / Telegram-call tab
├── chartink_client.py   # scanner fetch (URL or clause, CSRF-aware)
├── swing_scorer.py      # indicators + scoring
├── main.py              # CLI orchestrator (also used by llm_rerank)
├── llm_rerank.py        # optional LLM re-ranking layer (Gemini / OpenAI / Groq / GitHub / Ollama)
├── backtest.py          # historical validation harness
├── json_store.py        # crash-safe JSON writes for every cache/log/state file
├── config.py            # all tunables
├── research/            # one-off studies: python -m research.<name>
├── requirements.txt
└── output/              # saved JSON results and research reports
```

## Disclaimer

This is decision-support software, **not financial advice**. Backtest before trading and always size positions to your risk tolerance.
