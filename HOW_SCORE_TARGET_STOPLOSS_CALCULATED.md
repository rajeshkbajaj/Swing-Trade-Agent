# 📊 How Score, Target Price & Stop Loss Are Calculated

## 🎯 Overview

The Stock Analyzer uses a **multi-layered technical analysis framework** to calculate:
1. **Score** (0-100) - Setup strength
2. **Target Price** - Profit target
3. **Stop Loss** - Risk level

This is NOT using Pro Scan code, but rather a **custom swing-trading scoring system** called `swing_scorer` integrated with technical indicators.

---

## 1️⃣ SCORE Calculation (0-100)

### Where It Comes From

**File**: `scoring.py` → `score_row()` function

The score is calculated from **15+ technical indicators** that measure:
- Price structure & momentum
- Trend strength  
- Volume & volatility
- Technical pattern recognition
- Risk/reward characteristics

### Technical Indicators Used

```python
# Core Technical Indicators
1. EMA20 (20-day Exponential Moving Average)
   - Shows short-term trend direction
   
2. EMA50 (50-day Exponential Moving Average)
   - Shows medium-term trend direction
   
3. RSI (Relative Strength Index) - 14 period
   - Momentum oscillator (0-100)
   - <30 = oversold, >70 = overbought
   
4. ADX (Average Directional Index) - 14 period
   - Measures trend strength (0-100)
   - >25 = strong trend, <20 = weak trend
   
5. ATR (Average True Range) - 14 period
   - Volatility measure
   - Used for target/stop calculation too!
   
6. MACD (Moving Average Convergence Divergence)
   - Momentum indicator
   - Checks if bullish/bearish aligned
   
7. Volume Indicators
   - VOL_AVG20 (20-day average volume)
   - Liquidity screening
   
8. 20-day Price Mean
   - Base structure analysis
   
9. 252-day High/Low (1-year range)
   - Support/resistance levels
   - 63-day return
   
10. Relative Strength vs NIFTY benchmark
    - Sector/market outperformance bonus
    
11. Breakout Structure Indicators
    - ATR volatility percentile (coil detection)
    - Days since 63-day high
    - Pullback depth
```

### Score Formula (Simplified)

The analyzer checks multiple conditions and assigns points:

```
TOTAL_SCORE = Base_Technical_Score + Bonuses - Penalties

Where:
Base_Technical_Score = Sum of all bullish conditions met
  ✅ EMA20 > EMA50 (uptrend)                              +points
  ✅ Price > EMA20 (above trend)                          +points
  ✅ RSI between 50-80 (momentum but not overbought)      +points
  ✅ ADX > 25 (strong trend)                              +points
  ✅ MACD > signal line (bullish)                         +points
  ✅ Volume > 20-day average (conviction)                 +points
  ✅ Price above 20-day mean (not extended)               +points
  ✅ Setup within 3-8 week base structure                 +points
  ✅ Volatility contracted (pre-breakout coil)            +points
  ✅ Not at 52-week extreme (pullback)                    +points

BONUSES:
  🎁 Sector in relative strength top tier                 +points
  🎁 Relative strong performance vs NIFTY                 +points
  
PENALTIES:
  ⚠️ Market regime RISK_OFF                              -points
```

### Score Interpretation

| Score | Strength | Action | Confidence |
|-------|----------|--------|------------|
| **80-100** | VERY STRONG | ✅ Take it | **HIGH** |
| **70-79** | STRONG | ✅ Take it | Medium |
| **60-69** | MODERATE | ⚠️ Selective | Medium |
| **50-59** | NEUTRAL | ⏸️ WAIT | Low |
| **40-49** | WEAK | ❌ Avoid | **LOW** |
| **<40** | VERY WEAK | ❌ AVOID | **LOW** |

### Example: TCS Score = 58/100

```
TCS Technical Breakdown:
✅ EMA20 rising (uptrend)
✅ Price above EMA20
⚠️ RSI at 48 (not strong momentum)
✅ ADX = 22 (trend weakening)
✅ MACD bullish but weak
✅ Volume normal
⚠️ Price at extended level (above mean)
❌ Outside optimal base structure
-----------
Result: 58/100 = NEUTRAL (wait for better setup)
```

---

## 2️⃣ TARGET PRICE Calculation

### Formula

```python
# BULLISH (Long) Setup
Target = Close_Price + (TARGET_ATR_MULT × ATR)

# BEARISH (Short) Setup  
Target = Close_Price - (TARGET_ATR_MULT × ATR)

Where:
  Close_Price = Current closing price
  ATR = Average True Range (volatility measure)
  TARGET_ATR_MULT = Config value (default: 3.0)
```

### How ATR Works

**ATR** = Average True Range over last 14 days

```
True Range = Max of:
  1) High - Low (today's range)
  2) High - Close (yesterday's close to high)
  3) Close (yesterday's) - Low (today's low)

ATR = Average of True Range over 14 days
```

**What it means:**
- Higher ATR = Stock is more volatile → target is further
- Lower ATR = Stock is less volatile → target is closer

### Example: TCS Target Calculation

```
Current Price: ₹2540
ATR: 71.33 (volatility)
TARGET_ATR_MULT: 3.0

BULLISH Target = 2540 + (3.0 × 71.33)
               = 2540 + 213.99
               = ₹2754 (rounded to 2764)

Profit if Target Hit: ₹2764 - ₹2540 = ₹224
Profit %: (224 / 2540) × 100 = 8.8% ✅
```

### Why Use ATR?

✅ **Dynamic** - Adjusts for stock volatility
✅ **Profit-centered** - Based on market conditions, not arbitrary %
✅ **Professional** - Standard in professional trading
✅ **Swing-trade friendly** - Captures multi-day moves
✅ **Risk-adjusted** - Higher volatility = higher reward opportunity

---

## 3️⃣ STOP LOSS Calculation

### Formula

```python
# BULLISH (Long) Setup
Stop_Loss = Close_Price - (STOP_LOSS_ATR_MULT × ATR)

# BEARISH (Short) Setup
Stop_Loss = Close_Price + (STOP_LOSS_ATR_MULT × ATR)

Where:
  Close_Price = Current closing price
  ATR = Average True Range
  STOP_LOSS_ATR_MULT = Config value (default: 1.5)
```

### Example: TCS Stop Loss Calculation

```
Current Price: ₹2540
ATR: 71.33
STOP_LOSS_ATR_MULT: 1.5

BULLISH Stop = 2540 - (1.5 × 71.33)
             = 2540 - 106.99
             = ₹2433.01 (rounded to 2428)

Loss if Stop Hit: ₹2540 - ₹2428 = ₹112
Loss %: (112 / 2540) × 100 = 4.4% ✅
```

### Stop Loss Logic

**Purpose**: Define the "setup broke" point
- If price breaks below stop → pattern failed → exit trade
- Protects against false setups
- Keeps losses manageable

---

## 4️⃣ CONFIG SETTINGS (Customizable)

These values are in `config.py` and can be adjusted:

```python
# Risk Management
ACCOUNT_SIZE = 100,000  # ₹ in your account
RISK_PER_TRADE_PCT = 1.0  # 1% per trade = ₹1000

# ATR Multipliers (control target/stop distance)
TARGET_ATR_MULT = 3.0  # Target = Price + 3×ATR
STOP_LOSS_ATR_MULT = 1.5  # Stop = Price - 1.5×ATR

# Quality Gates
MIN_VOLUME = 50_000  # Daily volume minimum
MIN_ATR_PCT = 0.5  # Volatility minimum (% of price)
MIN_RISK_REWARD = 1.5  # Must be at least 1.5:1 ratio
```

### How to Customize

**Want targets FURTHER away?** → Increase `TARGET_ATR_MULT` (e.g., 3.5 instead of 3.0)
**Want tighter stops?** → Increase `STOP_LOSS_ATR_MULT` (e.g., 2.0 instead of 1.5)
**Want more risk per trade?** → Increase `RISK_PER_TRADE_PCT` (e.g., 2.0 instead of 1.0)

---

## 5️⃣ POSITION SIZE CALCULATION

### Formula

```python
Risk_Per_Trade = Account_Size × (Risk_Per_Trade_PCT / 100)
Risk_Per_Share = Entry_Price - Stop_Loss_Price
Quantity = Risk_Per_Trade ÷ Risk_Per_Share

Result = int(Quantity)  # Round down to whole shares
```

### Example: TCS Position Size

```
Account Size: ₹100,000
Risk Per Trade: 1% = ₹1,000
Entry: ₹2540
Stop: ₹2428
Risk Per Share: ₹2540 - ₹2428 = ₹112

Quantity = ₹1,000 ÷ ₹112 = 8.93 shares
Final Qty: 8 shares (rounded down)

If stopped out:
Loss = 8 × ₹112 = ₹896 (< ₹1,000 ✓)

If target hit:
Profit = 8 × (₹2764 - ₹2540) = 8 × ₹224 = ₹1,792
```

---

## 6️⃣ RISK/REWARD RATIO CALCULATION

### Formula

```python
Risk = Entry_Price - Stop_Loss_Price
Reward = Target_Price - Entry_Price
Risk/Reward = Reward ÷ Risk

Example:
Risk = 2540 - 2428 = 112
Reward = 2764 - 2540 = 224
R/R = 224 ÷ 112 = 2.0:1
```

**Interpretation**:
- 2.0:1 = Profit potential is 2× the loss risk → ✅ GOOD
- 1.0:1 = Profit potential = loss risk → ⚠️ MARGINAL
- 0.5:1 = Profit potential < loss risk → ❌ BAD (don't take)

**Hard Filter**: Setups with R/R < `MIN_RISK_REWARD` are automatically rejected!

---

## 7️⃣ FUNDAMENTAL SCORE (Optional Overlay)

### Where It Comes From

**File**: `fundamentals.py` → Fetches from yfinance

```python
# Fundamental Metrics
1. P/E Ratio (trailing)
   - Earnings valuation
   
2. ROE % (Return on Equity)
   - Profitability measure
   
3. Debt-to-Equity Ratio
   - Financial leverage
   
4. Market Cap
   - Company size
```

### Score Blending

```python
Final_Score = (Technical_Score × 0.85) + (Fundamental_Score × 0.15)

Meaning:
- Technical = 85% weight (most important)
- Fundamentals = 15% weight (quality overlay)
```

This creates a "quality-adjusted" score that favors financially healthy companies.

---

## 8️⃣ COMPLETE DATA FLOW

```
┌─────────────────────────────────────────────────┐
│ INPUT: Stock Symbol (e.g., "TCS")               │
└──────────────────┬──────────────────────────────┘
                   │
         ┌─────────▼─────────┐
         │ Download 6 months  │
         │ historical OHLCV   │
         │ from Yahoo Finance │
         └─────────┬──────────┘
                   │
         ┌─────────▼──────────────┐
         │ Compute Features:      │
         │ EMA20, EMA50, RSI,     │
         │ ADX, ATR, MACD, etc.   │
         └─────────┬──────────────┘
                   │
         ┌─────────▼──────────────┐
         │ Quality Gate Check:    │
         │ ✓ Min volume           │
         │ ✓ Min ATR %            │
         │ ✓ Not penny stock      │
         └─────────┬──────────────┘
                   │
         ┌─────────▼──────────────┐
         │ Score the Setup        │
         │ → Technical Score      │
         │   (0-100)              │
         └──────────┬─────────────┘
                    │
    ┌───────────────┴───────────────┐
    │                               │
    ▼                               ▼
┌─────────────┐          ┌────────────────┐
│ Fetch Fund  │          │ Calculate ATR  │
│ Metrics     │          │ from OHLCV     │
└──────┬──────┘          └────────┬───────┘
       │                         │
       └───────────┬─────────────┘
                   │
         ┌─────────▼──────────────┐
         │ Calculate:             │
         │ Target = Price ± 3×ATR │
         │ Stop = Price ∓ 1.5×ATR │
         │ R/R = Reward ÷ Risk    │
         └─────────┬──────────────┘
                   │
         ┌─────────▼──────────────┐
         │ Blend Scores:          │
         │ Final = Tech 85% +     │
         │ Fund 15%               │
         └─────────┬──────────────┘
                   │
         ┌─────────▼──────────────┐
         │ Calculate Position Qty │
         │ Risk = ₹1000, shares   │
         └─────────┬──────────────┘
                   │
         ┌─────────▼──────────────┐
         │ OUTPUT: StockScore     │
         │ ✓ Score (0-100)        │
         │ ✓ Target Price         │
         │ ✓ Stop Loss            │
         │ ✓ Position Size        │
         │ ✓ Risk/Reward Ratio    │
         │ ✓ Confidence Level     │
         └────────────────────────┘
```

---

## 🎓 Key Concepts Summary

| Concept | Purpose | Calculation |
|---------|---------|-------------|
| **Score** | Setup strength | 15+ technical indicators |
| **Target** | Profit level | Price ± 3×ATR |
| **Stop Loss** | Risk boundary | Price ∓ 1.5×ATR |
| **ATR** | Volatility | 14-day true range average |
| **Risk/Reward** | Trade quality gate | Reward ÷ Risk |
| **Position Size** | Capital allocation | Account_Risk ÷ Per_Share_Risk |
| **Confidence** | Trust level | Based on score brackets |

---

## ⚙️ NOT Using Pro Scan Code

The Stock Analyzer has its **own independent scoring system** (`swing_scorer.py` + `scoring.py`):

| Feature | Stock Analyzer | Pro Scan |
|---------|---|---|
| **Score Logic** | Custom (15+ indicators) | Chartink's rules |
| **Code Base** | Swing-Trader's own Python | External service |
| **Indicators** | EMA, RSI, ADX, ATR, MACD, volume, structure | Varies by scan |
| **Target/Stop** | ATR-based (dynamic) | Scanner-specific |
| **Customizable** | Yes (config.py) | Limited |

**However**: Both follow professional swing-trading principles (Minervini, Darvas style).

---

## 🎯 Bottom Line

**Score** = Technical health (0-100)
**Target** = ATR × 3 above entry (dynamic profit level)
**Stop** = ATR × 1.5 below entry (dynamic risk boundary)

All three adjust automatically based on **current market volatility**!

---

## 📚 Source Files

- `swing_scorer.py` - Main scoring orchestrator
- `scoring.py` - Scoring rules & feature engineering
- `indicators.py` - Technical indicator calculations
- `config.py` - Customizable parameters
- `fundamentals.py` - Financial data overlay

