# NSE Tab - How to Use

## 1. Open the dashboard

Open **http://localhost:8501** and select **NSE** in the section navigation.
The heading should read **NSE automated swing scanner**.

If the dashboard is not running, open PowerShell in the project folder:

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py --server.port=8501
```

The scanner fetches and analyzes official NSE data inside your project.
You do not need to navigate to NSE or a separate charting website.
It is a research tool: **it does not place orders**.

## 2. Quick start

1. Choose **Leading sectors**, **3** strongest sectors, and a maximum of
   **20** stocks.
2. Keep the initial filters at **5%** below the 52-week high, **1.5x** breakout
   volume, and **50%** minimum delivery.
3. Enter your **account equity** and **available cash** if you want position
   sizing. Otherwise, leave account equity at zero.
4. Choose your planned entry date, a **maximum holding window** of 3-90
   calendar days (default 30), and **Auto** data transport.
5. Click **Run complete NSE analysis**.
6. Read the result's **Status** and **Reasons**, then select a stock under
   **Inspect stock inside dashboard** to inspect its chart and calculations.

**Changing controls does not update an existing result. Run the analysis again.**
The saved-scan caption identifies the settings and dates used.

## 3. Understand the scan settings

| Setting | Meaning |
|---|---|
| Scan universe | **Leading sectors** automatically selects leaders that are positive on the day and over 30 days and whose index is above its 20- and 50-day averages (others are skipped with a warning). **Chosen sectors** scans the sectors you pick (with a warning if a pick is not in an uptrend). **NIFTY 500** uses that index's constituents instead. |
| Strongest sectors | Leading sectors only: scan the top 1, 2, 3 (default), 4 or 5 ranked sectors. Fewer is more focused; more gives more candidates. |
| Sectors to scan | Chosen sectors only: pick 1-6 sector indices, such as NIFTY IT or NIFTY PHARMA, or themes such as NIFTY INDIA DEFENCE, NIFTY CAPITAL MARKETS or NIFTY INDIA RAILWAYS PSU. Themes also count in Leading sectors ranking. |
| Maximum near-high stocks to analyze | Limits detailed history and risk checks to 1-500 stocks; default 20. This is not a request for that many passing trades. |
| Within 52-week high (%) | Maximum distance below the high, adjustable from 2% to 5%. A 5% setting includes stocks from 0% through 5% below their high. Stocks above the reported high are not included. |
| Breakout volume multiple (1W and 2W) | Required multiple of both preceding 5-session and 10-session average volumes on the breakout day; default 1.5x, adjustable from 1.5x to 20x. |
| Minimum delivery (%) | Minimum delivery ratio on a qualifying breakout candle; default 50%, adjustable from 45% to 100%. |
| Account equity (INR; 0 skips sizing) | Account value used to calculate the per-trade risk budget. Zero skips position sizing. |
| Available cash (INR) | Cash available to fund the position without leverage. This can be lower than account equity. |
| Maximum account risk per trade (%) | Planned entry-to-stop loss as a percentage of account equity; selectable from 1% to 2%. |
| Planned entry date | Start of the corporate-event screening window, not a scheduled order. |
| Maximum holding window (calendar days) | The longest you may hold, from 3 to 90 days (default 30). Board meetings and corporate-action ex-dates are checked from entry through entry plus the selected days, including both endpoints. Above 15 days, the long-hold rules in section 8 also apply. You can still exit earlier at Target 2R. |
| Data transport | **Auto** tries official APIs and then background Playwright. **API only** does not launch a browser. **Playwright** uses background Chromium. |
| Minimum avg daily traded value (₹ crore) | 20-day average of close x volume, in crore rupees; default 10, 0 to 1000. Stocks below it are **EXCLUDED** as thinly traded. 0 turns the check off. |
| Max stretch above EMA20 (ATR) | How far the close may be above EMA20, in ATR14 units; default 3, adjustable from 1.5 to 5. Stocks above it are **WATCH**: wait for a pullback rather than chase. |

These settings are specific to the NSE tab. Use this form's account and risk
inputs rather than assuming the dashboard's general sidebar settings apply.

## 4. What the project does automatically

### Sector selection and stock screening

The scanner ranks eligible indices using equal-weight daily-return and
30-day-return percentile ranks. In Leading sectors mode, it selects up to
the chosen number of indices positive on **both** horizons.
If none qualify, it reports that rather than forcing stock picks.

Only EQ-series constituents within the selected 52-week-high distance proceed.
Stocks down on the day can still proceed because a pullback need not be green.
Overlapping index memberships are combined into one stock analysis.

Near-high stocks are prioritized by available live 2-week volume multiple,
then distance to the high. The analysis limit applies after this prioritization.

NSE's live volume-gainers feed covers only 25 names. Missing live ratios are
not treated as zero: the scanner calculates volume ratios from daily history
for every stock that reaches detailed analysis.

### Market filter and relative strength

Most swing breakouts fail when the overall market is falling. The scanner
downloads about 420 days of official NIFTY 50 history and requires its latest
completed close to be above a rising 50-day EMA (higher than 5 sessions ago)
and above its 200-day EMA. When it is not, every setup is shown as **WATCH**
and a warning appears. If NIFTY 50 history cannot be verified, stocks are
**UNVERIFIED**. The **Market filter** panel shows the trend and, for context
only, how many NIFTY 500 stocks advanced today.

A stock must also beat NIFTY 50: its 3-month (63-session) return minus the
NIFTY 50 return (**RS 3M vs NIFTY**) must be positive, and so must the
6-month (126-session) figure when that much history exists. Otherwise it is **WATCH**.

### Daily chart and delivery checks

The scanner requests about one year of official history in 90-day chunks,
because NSE returns only the latest ~70 sessions for longer ranges.
At least **51 completed candles** are required for EMA slope checks.

| Rule | Automatic interpretation |
|---|---|
| Trend alignment | Latest completed close is above EMA20 and EMA50, and each EMA is higher than in the preceding session. |
| Clean breakout | Close is above the highest high of the preceding 20 sessions, and close is above that candle's open. |
| Recent breakout | A clean breakout in the latest **5** sessions (the latest one counts), with every close since then above both the broken 20-session high and the breakout candle low. A delivery-confirmed breakout is preferred over a newer unconfirmed one. **Signal date** shows the breakout day. |
| Breakout volume | On the breakout day, volume meets the selected multiple of both preceding 5-session and 10-session averages. |
| Breakout delivery | On the breakout day, delivery meets the selected minimum and is at least its preceding 20-session average. |
| Low-volume EMA20 pullback | Candle low is within **1%** of EMA20, close is above EMA20, and volume is at most **80%** of its preceding 20-session average. Any clean bullish breakout must have occurred in the preceding **20 sessions**. |
| Not extended | (Close - EMA20) / ATR14 is at most the selected stretch limit (**Stretch (ATR)**). |
| Liquidity | 20-day average traded value (**Avg value (₹ cr)**) meets the selected crore minimum. |

Volume, delivery and resistance baselines exclude the candle being evaluated.
For example, with a 40% prior delivery average and a 50% minimum setting,
the breakout needs at least `max(50%, 40%) = 50%` delivery.

The reference entry is always the latest completed close, even when the
breakout happened a few sessions earlier. The breakout stop stays at the
breakout candle low, so an older breakout means a wider stop and a smaller
quantity. Check **Live check** to avoid chasing an extended price.

For pullbacks, passing volume/delivery means the low-volume pullback rule
and prior accumulation requirement passed. It does **not** mean the pullback
candle itself had high volume or a new delivery spike.

### Surveillance and event checks

For each analyzed stock, the scanner checks NSE regulatory indicators, all
reported board-meeting purposes, and corporate-action ex-dates in the holding
window. A reported surveillance flag or scheduled event excludes the stock.

Two NSE **informational** indicators do not exclude the stock: "Scrip PE is
greater than 50" and "Close to Close price movement greater than 25%". They
appear in **Reasons** and as a warning in the detail view. Any other or
unrecognised indicator, such as ASM, GSM or trade-for-trade, still excludes it.

An unavailable required feed is **UNVERIFIED**, not a clean result.
No reported event does not guarantee that a new announcement will not appear.

## 5. When to run the scanner

**After 18:00 IST** is the intended time for reviewing the current trading
session's completed price/delivery signals. NSE publication can still be delayed.

Before 18:00 IST, today's candle is excluded. Daily chart analysis uses the
previous completed exchange session while sector rankings, near-high selection
and quotes can reflect the current session.

Always distinguish:

| Date or price | What it represents |
|---|---|
| Saved scan timestamp | When this scan was requested, in IST. |
| Expected completed report | Exchange session the daily history must match. |
| Analysis date | Actual completed candle used for the technical signal. |
| Latest quote | Market-feed snapshot; not necessarily the signal candle close. |
| Reference entry | Signal candle's close; not a current executable price. |

NSE previous-session metadata is used to handle weekends and holidays.
History that does not match the expected session is not accepted.
Rerun older saved scans before relying on signals or event checks.

**Pre-open context:** review the dated matching snapshot at **09:08-09:15 IST**.
It shows positive gaps with at least 100,000 matched shares in the chosen
universe. It is context, not a required pass condition or proof of institutional buying.

## 6. Read the results

The counters show **Near-high stocks**, **Analyzed**, **All rules + sizing pass**,
and **Not yet analyzed**.
If stocks remain unprocessed, increase the analysis limit and rerun if needed.
They have not passed or failed the detailed rules yet.

| Status | Meaning and next action |
|---|---|
| PASSES FILTERS | Chart, setup-specific volume/delivery, reported regulatory/event checks, and positive position sizing passed. Inspect dates, prices and reasons; this is not an order or guaranteed trade. |
| FILTERS PASS / NO SIZE | Signal and reported risk checks passed, but equity was omitted or cash/risk budget did not permit a positive whole-share position. Review account inputs and rerun. |
| WATCH | Required data was available, but the market filter, relative strength, extension limit or a technical/setup rule failed. Read Reasons; do not treat it as a confirmed setup. |
| EXCLUDED | A surveillance indicator or scheduled holding-window event was reported, or the stock is thinly traded. Inspect the risk details. |
| UNVERIFIED | Required history, NIFTY 50 market data, delivery or risk checks could not be verified. Read the displayed errors and rerun when data is available. |

Results are ordered by status, then **Expected R** (highest first), then
3-month relative strength, then distance below the 52-week high. Use the
**Show** selector (All / Top 5 / Top 10) to focus on the best-ranked few.
A **Breakout** setup label alone does not mean volume, delivery or overall
status passed. Entry/stop/target levels can appear for a WATCH stock too.

**Zero passing stocks is a valid result.** The scanner does not manufacture trades.
**No rule set is 100% accurate.** A good swing system wins roughly 40-55% of
trades and makes money because 2R winners are bigger than 1R losers.

### Past 2R hit rate

The shortlist shows **Past 2R hit rate**, **Past signals** and **Avg R** for
each stock. They come from replaying the same rules (including the market,
relative-strength, extension and liquidity checks, and the weekly trend and
ATR stop for holds above 15 days) on every earlier day in the downloaded history:

- You only see a signal after the close, so the replay buys at the **next
  session's open**. The stop comes from the signal candle; Target 2R is
  recalculated from the actual fill.
- Opens at or below the stop, or more than 3% above the signal close, are
  skipped (**Skipped signals**), matching the Live check chase limit.
- One trade at a time; a new signal is ignored while a trade is open.
- A trade ends at the first stop or Target 2R touch, or at the last close
  inside the holding window counted from the entry day (**Time exit**). If one
  candle touches both, it counts as stopped. Gaps through a level fill at that day's open.
- **Avg R** is the average result in multiples of the planned risk, after
  0.25% round-trip charges and 0.05% slippage on each side:
  about +2 is a full target, about -1 is a full stop.
- Trades whose window has not finished yet (**Still open**) are listed but not counted.

**Expected R** blends a stock's own Avg R with the average of all analyzed
stocks, as if it had 5 extra trades at that average, so a stock with one lucky
trade does not rank first. It needs at least 10 closed past trades across all
analyzed stocks; analyze more stocks if it is blank. The **How these rules did
across all analyzed stocks** panel shows the pooled trades, hit rate, Avg R
and the last 91 days versus earlier. A sharp recent drop means the setup is
working less well in current conditions.

Use these figures to compare candidates, not as a win probability. Fewer than
5 past signals for one stock is anecdotal. Stocks were picked because they are
near a high now, which flatters their past results. The figures never change
a stock's status.

## 7. Inspect a stock without leaving the dashboard

Choose a name under **Inspect stock inside dashboard**.

The detail view contains:

- Daily candlesticks with EMA20, EMA50 and prior 20-session resistance.
- Reference entry, stop and 2R target guide lines when a setup exists.
- Volume versus its prior 20-session average.
- Delivery percentage versus its prior 20-session average.
- A calculated pass/fail rule table, reasons, surveillance status and events.
- A **Daily OHLC, EMA, volume and delivery calculations** expander with CSV export.

Hover over the chart for values. The price chart supports zooming and panning.
Use **Sector rankings**, **Pre-open matched-order context**, and
**Source provenance and retrieval times** for supporting evidence.

## 8. Interpret stops, targets and quantity

| Output | Calculation |
|---|---|
| Breakout stop | 0.1% below the breakout candle low, rounded downward to two decimal places. |
| Pullback stop | 0.1% below the lowest low of the latest 5 sessions, rounded downward to two decimal places. |
| Target 2R | Reference entry plus twice the entry-to-stop distance, rounded upward to two decimal places. This is the book-profit level. |
| Risk budget | Account equity multiplied by the selected risk percentage. |
| Maximum whole shares | Smaller of risk-budget-based quantity and cash-affordable quantity, rounded down. |
| Planned loss | Quantity multiplied by reference entry minus stop. |

### Holds longer than 15 days (up to 90)

When the maximum holding window is above 15 days, the scanner changes three things:

| Output | Calculation |
|---|---|
| Weekly trend rule | The latest weekly close must be above a rising 10-week EMA. If it is not, the stock is **WATCH**. |
| Stop | The lower of the setup stop above and **2x ATR14** below entry, buffered 0.1% lower, so normal daily swings over a month do not stop you out early. A wider stop means a smaller quantity for the same risk. |
| Target 3R | Reference entry plus three times the entry-to-stop distance: an optional stretch target. |

Suggested exit plan: book profit at Target 2R, or move the stop to entry and
hold for Target 3R. Exit if the stop is hit or on the last day of the window.

A 30-day window often includes quarterly-result board meetings, so more stocks
may be **EXCLUDED** than with a shorter window.

Illustration only:

```text
Account equity:     INR 100,000
Available cash:     INR  50,000
Risk setting:       1%
Reference entry:    INR 100
Derived stop:       INR  95
Risk per share:     INR   5

Risk budget:        100,000 x 1% = INR 1,000
Risk-based size:    floor(1,000 / 5) = 200 shares
Cash-based size:    floor(50,000 / 100) = 500 shares
Maximum quantity:  min(200, 500) = 200 shares
Capital required:  INR 20,000
Planned stop loss: INR  1,000
2R target:         INR 110
```

The target is a **planning level, not a forecast**. If the eventual fill differs
from the reference entry, the displayed risk and reward no longer apply.
The tab does not recalculate quantities from an actual broker fill.

Sizing is independent for each stock: the scanner does **not** reserve cash
or manage aggregate portfolio exposure across multiple picks.
Fees, slippage, gaps and liquidity constraints are excluded.
Actual losses can exceed the planned stop risk. Verify exchange tick sizes
and order requirements separately before entering any broker order.

## 9. Download results and use bulk EOD reports

Use **Download CSV** beneath the relevant table to export:

| Export | Contents |
|---|---|
| `nse_automated_analysis.csv` | Analyzed stocks, statuses, reasons, chart metrics and available sizing fields. |
| `nse_<SYMBOL>_daily_analysis.csv` | Stock-level daily data and calculated indicators. |
| `nse_sector_rankings.csv` | Ranked index performance. |
| `nse_preopen.csv` | Available pre-open matched-order context. |

Open **Bulk NSE EOD reports - download or analyze here** to:

1. Choose a trading date and click **Fetch full bhavcopy + security delivery**.
2. Alternatively, upload a combined delivery CSV or ZIP containing one CSV.
3. Set the bulk delivery shortlist threshold and inspect/export the table.
4. Use **Download original report** to save the source file.

Today's EOD download is not requested before 18:00 IST. Weekends, exchange
holidays or publication delays may mean no report exists.
The upload limit is 30 MB; ZIPs must contain exactly one CSV no larger than
30 MB after decompression. Uploaded files are not authenticated.

**Bulk delivery results are a separate shortlist, not the automated chart
scanner's confirmed picks.** A CM-UDiFF file without delivery fields cannot
confirm accumulation and is rejected for delivery analysis.

## 10. Troubleshooting

| Situation | What to do |
|---|---|
| Old NSE links/manual checklist still appear | Refresh the local dashboard and select NSE again. Confirm the heading is NSE automated swing scanner. |
| No positive leading sectors | This can be valid. NIFTY 500 is available as a broader, different universe; it does not imply sector confirmation. |
| No stocks meet the near-high screen | Review the universe and distance setting. A strict screen can legitimately return no stocks. |
| Many WATCH results | Read Reasons. A near-high stock can lack volume, delivery, trend or entry confirmation. |
| FILTERS PASS / NO SIZE | Enter account equity and available cash, or inspect whether one share exceeds the risk/cash budget; rerun. |
| Latest history does not match expected completed session | NSE history may not yet be published or may be stale. Retry later; do not interpret this as confirmation. |
| Insufficient candles or missing delivery | The stock's required history is incomplete. The scanner cannot verify it. |
| API request fails | Auto can try background Playwright. NSE may block either transport. |
| Playwright cannot launch | Install Chromium using the command below. Browser installation does not resolve every NSE access/network block. |
| Scan takes longer with a large limit | Each analyzed stock needs historical and regulatory data. Lower the limit for an initial review; deferred stocks remain explicitly unprocessed. |
| Previous results disappear after a failed rerun | Intentional: the previous scan is cleared so failed fresh analysis is not confused with older successful results. |

Install the project's Playwright browser from PowerShell:

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

The Playwright fallback is headless: it should not open a visible NSE window.
If NSE blocks both transports, the dashboard reports the failure instead of
silently switching to another data provider.

## 11. Important limitations

- Results are session snapshots, not continuously refreshed or guaranteed to
  survive a dashboard/server restart. Export CSVs when needed.
- Requests are triggered by the scan/report buttons. Inspecting existing
  results does not fetch fresh market data.
- Historical prices are unadjusted. Splits, bonuses and other corporate
  actions can distort EMAs, resistance and volume comparisons.
- The scanner's definition of resistance and pullback is deterministic.
  It does not recognize every discretionary chart pattern.
- Volume and delivery do not establish the identity of institutional buyers.
- A reported clear surveillance/event check is not a guarantee against new
  restrictions or announcements.
- No order execution, broker synchronization or portfolio risk allocation
  is performed.
