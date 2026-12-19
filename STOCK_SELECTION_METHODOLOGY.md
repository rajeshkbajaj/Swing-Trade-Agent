# Stock Selection Methodology - Swing Trade Agent Analysis

## Overview
This swing-trade-agent uses a **systematic, rule-based approach** to select stocks for swing trading. It's not arbitrary picking - every stock gets scored on a 0-100 scale based on **15+ technical and fundamental criteria**.

---

## How Stocks Are Selected - Step by Step

### **Step 1: Source the Initial Shortlist (Chartink Scanner)**
The system starts by pulling candidate stocks from a **Chartink technical scanner**:
- **Primary Scanner**: VCP (Volatility Contraction Pattern) breakout pattern
- **Secondary Scanner**: Daily volume gainers (when market is risk-on)
- **Fallback Clause**: Close > 50-day SMA (if scanner unavailable)

**Key Point**: The agent doesn't pick random stocks; it starts with stocks that already show technical setup (volume spike + volatility contraction + breakout pattern).

---

## **Step 2: The 0-100 Scoring System**

Every candidate stock is scored on **25 specific bullish/bearish criteria**. Here's the complete breakdown:

### **TREND & MOMENTUM (Core Signals - 70 points max)**

| Signal | Points | What It Means |
|---|---:|---|
| **Uptrend Stack**: Price > EMA20 > EMA50 | +25 | Stock is in confirmed uptrend |
| **RSI 50-65** (healthy momentum) | +20 | Not overbought, not oversold - sweet spot |
| **RSI 45-50** (recovery) | +10 | Bouncing from oversold conditions |
| **MACD Above Signal Line** | +15 | Momentum indicator confirms bullish |
| **ADX > 25** (strong trend) | +15 | Trend is strong and reliable |
| **ADX 20-25** (trend forming) | +8 | Trend is building strength |

### **VOLUME & PRICE SIGNALS (35 points max)**

| Signal | Points | What It Means |
|---|---:|---|
| **Volume > 1.2× 20-day avg** | +15 | Volume surge = conviction buying |
| **Close > 20-day mean price** | +10 | Price above short-term average |
| **At/near 52-week high** (≥98%) | +10 | Breakout signal - new highs |
| **Within 10% of 52-week high** | +5 | Close to breakout zone |
| **Pivot-high breakout on 1.5× vol** | +12 | Darvas box breakout with volume confirmation |

### **ADVANCED PATTERN SIGNALS (28 points max)**

| Signal | Points | What It Means |
|---|---:|---|
| **Volatility Contracted** (ATR% in bottom 20% of 63d) | +8 | "Spring loaded" - coiled for breakout |
| **Clean Base Structure** (15-40d old, ≤25% drawdown) | +10 | Healthy consolidation before breakout |
| **Weekly RSI > 50 AND > EMA20** | +10 | Multi-timeframe confirmation |
| **RS Line at 63-day High** (vs NIFTY) | +10 | Stock outperforming index |
| **Outperforming NIFTY by >5%** (63d) | +10 | Relative strength confirmation |
| **Top-3 Sector by 63-day RS** | +5 | Sector is hot, riding sector momentum |

### **PENALTY SIGNALS (Reduce Score)**

| Signal | Penalty | What It Means |
|---|---:|---|
| **RSI > 75** (overbought) | −10 | Too extended, risk of pullback |
| **Extended >12% above EMA20** | −8 | Chasing risk - too far from support |
| **Weekly EMA20 Falling** | −10 | Weekly downtrend = bull trap risk |
| **Lagging NIFTY by >5%** (63d) | −5 | Underperforming market |

---

## **Step 3: Quality Gates (Hard Filters - Must Pass)**

Before a stock even gets scored, it must pass these **liquidity/quality gates**:

| Gate | Minimum | Purpose |
|---|---:|---|
| **Minimum Price** | ₹50 | Avoid penny stocks |
| **Average Daily Turnover** | ₹5 crore | Ensure liquidity |
| **ATR % (Volatility)** | 1.5% - 10% | Avoid dead/hyper-volatile names |

*If a stock fails these gates, it's rejected immediately regardless of technical score.*

---

## **Step 4: Risk Management Calculations**

For each qualified stock, the system computes:

```
Stop Loss = Price - (1.5 × ATR)
Target    = Price + (3.0 × ATR)
Risk/Reward Ratio = (Target - Price) / (Price - Stop Loss)
                  ≈ 1:2 (standard)
```

**Minimum R:R Threshold**: 1.5:1 (strict gate - trades below this are **rejected**)

---

## **Step 5: Optional Filters (Pro Features)**

### **A. Market Regime Filter** (Based on NIFTY + VIX)
```
RISK_ON  (NIFTY > 200EMA, VIX < 17)    → Full size, no penalty
NEUTRAL  (Mixed trend OR VIX 17-22)    → Half size, -5 score penalty
RISK_OFF (NIFTY < 200EMA, VIX > 22)    → SKIP new longs entirely
```

### **B. Earnings Blackout**
Stocks within **3 days** of earnings are skipped to avoid gap-risk blowouts on ATR stops.

### **C. ML Meta-Labeler Filter** (Optional)
A trained machine-learning model predicts: *"Given THIS setup, what's the probability of hitting the target before the stop?"*
- Only takes trades if P(win) > 55%

### **D. Fundamental Quality Overlay** (Optional)
Blends technical score (85%) with fundamental score (15%):
- Market cap, P/E, ROE, Debt/Equity, Margins, Growth
- Missing data is treated **neutrally** (doesn't auto-reject)

---

## **Step 6: Ranking & Position Sizing**

Stocks are ranked by **final score (0-100)** and **top N are selected** (default top 10).

**Position Size Calculation** (Fixed-Fractional):
```
Risk Per Trade = 1% of account capital
Shares = Risk Amount / (Entry Price - Stop Loss)
```
Example: If account = ₹100,000, risk = ₹1,000
- Entry = ₹500, Stop = ₹480 → Risk = ₹20/share → Qty = 50 shares

---

## **Summary: A Score of 85 vs 60**

### **Score 85 Stock** = "High Confidence" Trade
- ✓ Uptrend confirmed (price > EMA20 > EMA50)
- ✓ Strong momentum (RSI 50-65, MACD bullish)
- ✓ Volume surge confirmed
- ✓ Pivot breakout on volume
- ✓ Clean base structure
- ✓ Weekly bullish confirmation
- ✓ Outperforming index
- ✓ Adequate R:R (≥1.5)
- ✓ Market regime = RISK_ON
- **→ High probability swing setup**

### **Score 60 Stock** = "Medium/Weak Confidence" Trade
- ~ Has 3-4 positive signals
- ~ Missing some key confirmations
- ~ May have penalty signals (-5 to -10 pts)
- ~ Market regime may be NEUTRAL
- **→ Lower conviction; smaller position or skip**

---

## **How to Analyze Your Telegram Stocks**

Using this methodology, here's what you'd evaluate:

### **For Your Options List:**
```
GVT&D 4300 CE @ 135  → Is the stock in uptrend? Volume surge? RSI zone? Clean base?
SUPREMEIND 3400 CE @ 120 → Check weekly confirmation, RS vs NIFTY
DRREDDY 1200 CE @ 14 → Already at/near 52-week high? Extended risk?
KAYNES TECH 3700 PE @ 199 → Why a PUT? Is this regime RISK_OFF?
```

### **For Your Futures/Equity Cash List:**
Check each stock for:
1. **Trend** (price > EMA20 > EMA50?)
2. **Momentum** (RSI in 45-75 zone?)
3. **Volume** (surge on recent move?)
4. **Pattern** (pivot breakout? Clean base?)
5. **Confirmation** (Weekly bullish? RS at new high?)
6. **Market Regime** (Is NIFTY uptrending? VIX <17?)

---

## **The Analyst's Strategy (Likely)**

A SEBI-registered analyst using THIS framework would:

1. **Run the Chartink VCP scanner** each morning → Get 30-50 candidates
2. **Auto-score all** using these 25 rules → Get top 10-15 qualified picks
3. **Manual layer** (experience) → Review setups, filter by sector rotation, market regime
4. **Pick 3-5 best conviction** → Post to Telegram with entry/stop/target
5. **Backtest monthly** → Validate the rules are still profitable

**The picks are NOT random; they're filtered through a deterministic system.**

---

## **Key Insights About This Methodology**

✅ **Systematic** - Same rules applied every time → reproducible
✅ **Explainable** - You see exactly WHY a stock scored 85 (specific reasons listed)
✅ **Validated** - Can be backtested on 2 years of history to see: win%, avg return, drawdown
✅ **Risk-First** - Stop-loss, target, and R:R computed before entry
✅ **Regime-Aware** - Skips or downsizes trades in choppy markets
✅ **Scalable** - Can be run on 50-100 stocks in seconds

---

## **Next Steps: Validate Your Picks**

To reverse-engineer the analyst's picks:

1. **Get 6 months OHLCV** for each stock from Yahoo Finance
2. **Compute the score** using the 25 rules above
3. **Compare**:
   - If all your Telegram picks score ≥70 → You've found their method
   - If not, the analyst may be using private data (insider fundamentals, algo signals, etc.)

---

**Disclaimer**: This is decision-support software, not financial advice. Always backtest before trading and size positions to your risk tolerance.

