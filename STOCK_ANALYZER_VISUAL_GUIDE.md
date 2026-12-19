# Stock Analyzer - Visual Workflow

## 🎯 Input to Output Flow

```
┌─────────────────────────────────────────────────────────────┐
│                   STOCK ANALYZER TAB                        │
└─────────────────────────────────────────────────────────────┘
                              ↓
                    ┌─────────────────┐
                    │  Enter Symbol   │
                    │  (e.g., "TCS")  │
                    └─────────────────┘
                              ↓
                    ┌─────────────────┐
                    │  Click Analyze  │
                    └─────────────────┘
                              ↓
        ┌──────────────────────┴──────────────────────┐
        ↓                                              ↓
   ┌────────────────┐                        ┌──────────────────┐
   │ Download Data  │                        │ Load Indicators  │
   │ (6 months)     │                        │ (EMA, RSI, ADX)  │
   └────────────────┘                        └──────────────────┘
        ↓                                              ↓
   ┌────────────────┐                        ┌──────────────────┐
   │ Cache in Use   │                        │ Apply 25 Rules   │
   │ (60-min TTL)   │                        │ (Scoring Logic)  │
   └────────────────┘                        └──────────────────┘
        ↓                                              ↓
        └──────────────────────┬──────────────────────┘
                              ↓
                    ┌─────────────────┐
                    │  Calculate Score│
                    │   + Risk/Reward │
                    └─────────────────┘
                              ↓
        ┌──────────────────────┴──────────────────────┐
        ↓                                              ↓
   ┌────────────────┐                        ┌──────────────────┐
   │ Bullish Setup  │                        │ Bearish Setup    │
   │   (Score ≥60)  │                        │  (Score <60)     │
   └────────────────┘                        └──────────────────┘
        ↓                                              ↓
   ┌────────────────┐                        ┌──────────────────┐
   │ Fundamental    │                        │ Fundamental      │
   │ Enrichment     │                        │ Enrichment       │
   │ (Optional)     │                        │ (Optional)       │
   └────────────────┘                        └──────────────────┘
        ↓                                              ↓
        └──────────────────────┬──────────────────────┘
                              ↓
                ┌─────────────────────────────┐
                │  Display Results (4 Tabs)   │
                └─────────────────────────────┘
                    ↓          ↓         ↓        ↓
            ┌──────────┬────────┬────────┬────────┐
            ↓          ↓        ↓        ↓        ↓
         Tab1       Tab2      Tab3    Tab4
      Recommend  Technical  Funda-  Chart
                Analysis    mentals
```

## 📊 Recommendation Tab Output

```
┌────────────────────────────────────────────────────────────┐
│  🔬 Professional Stock Analyzer                            │
├────────────────────────────────────────────────────────────┤
│                                                             │
│  TCS  (or any stock name)                                 │
│                                                             │
│  🟡 BUY | Score 72/100                                    │
│  ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━   │
│                                                             │
│  📊 Trading Recommendation                                │
│  ┌──────────────────────────────────────────────────────┐ │
│  │ 🟡 BUY | Score: 72/100 | Confidence: HIGH           │ │
│  │                                                      │ │
│  │ Entry Level      Target         Stop Loss           │ │
│  │ ₹3400           ₹3900 ↑ 14.7%  ₹3100 ↓ 8.8%       │ │
│  │                                                      │ │
│  │ Risk/Reward: 1.6:1 (Favorable)                     │ │
│  │ Quantity: 10 shares (for 1% risk)                  │ │
│  └──────────────────────────────────────────────────────┘ │
│                                                             │
│  📈 Entry & Exit Levels                                   │
│  ┌──────────────────────────────────────────────────────┐ │
│  │ Entry: ₹3400 (Current Price)                       │ │
│  │ Target: ₹3900 ↑ (Expected High)                    │ │
│  │ Stop: ₹3100 ↓ (Risk Limit)                         │ │
│  └──────────────────────────────────────────────────────┘ │
│                                                             │
│  🛡️ Risk Management                                       │
│  ┌────────────────────────────────────────────────────┐ │
│  │ • Max Risk per trade: ₹300 (1%)                    │ │
│  │ • Max Profit Target: ₹500 (1.6× your risk)        │ │
│  │ • Recommended holding: 3-10 trading days          │ │
│  │ • Alternative Setup: SHORT SETUP Score 45/100    │ │
│  └────────────────────────────────────────────────────┘ │
│                                                             │
│  [⭐ Add to Watchlist] [📋 Export] [🔄 Another]           │
└────────────────────────────────────────────────────────────┘
```

## 📈 Technical Analysis Tab Output

```
┌────────────────────────────────────────────────────────────┐
│  Analysis Breakdown                                         │
├────────────────────────────────────────────────────────────┤
│                                                             │
│  ✅ BULLISH SIGNALS (Expandable)                           │
│  ┌──────────────────────────────────────────────────────┐ │
│  │ ✅ Price above EMA20 (₹3400 > ₹3350)               │ │
│  │ ✅ EMA20 above EMA50 (₹3350 > ₹3250)               │ │
│  │ ✅ RSI healthy (58, in 45-75 zone)                  │ │
│  │ ✅ Volume spike (5M vs 2.5M avg)                    │ │
│  │ ✅ Near 52-week high (3400 vs 3380 high)           │ │
│  │ ✅ Weekly chart bullish                             │ │
│  │ ✅ Outperforming NIFTY by 3%                        │ │
│  │ ✅ Volatility contracted (pre-breakout)             │ │
│  └──────────────────────────────────────────────────────┘ │
│                                                             │
│  ⚠️ BEARISH SIGNALS (Expandable)                          │
│  ┌──────────────────────────────────────────────────────┐ │
│  │ ⚠️ Extended 8% above EMA20 (minor risk)             │ │
│  │ ⚠️ Volume declining last 2 days                     │ │
│  └──────────────────────────────────────────────────────┘ │
│                                                             │
│  Technical Indicators                                       │
│  ┌────────────────────────────────────────────────────┐ │
│  │ Price: ₹3400          Risk/Reward: 1.6:1           │ │
│  │ Target: ₹3900         Confidence: HIGH             │ │
│  │ Stop Loss: ₹3100      ML Probability: 68%          │ │
│  └────────────────────────────────────────────────────┘ │
│                                                             │
└────────────────────────────────────────────────────────────┘
```

## 🏢 Fundamentals Tab Output

```
┌────────────────────────────────────────────────────────────┐
│  Fundamental Analysis                                       │
├────────────────────────────────────────────────────────────┤
│                                                             │
│  P/E Ratio      ROE %         D/E Ratio    Market Cap     │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────┐  │
│  │  18.5    │  │  22.3%   │  │   0.45   │  │ 15,500   │  │
│  │          │  │  Good    │  │ Lower    │  │ Cr.      │  │
│  │ Fair     │  │ >15%     │  │ Better   │  │          │  │
│  │ Avg:20   │  │          │  │          │  │          │  │
│  └──────────┘  └──────────┘  └──────────┘  └──────────┘  │
│                                                             │
│  Interpretation:                                            │
│  • Valuation is reasonable (P/E < average)                │
│  • Profitability is strong (ROE > 15%)                    │
│  • Leverage is healthy (D/E < 0.5)                        │
│  • Large-cap stock (stable, liquid)                       │
│  • VERDICT: Fundamentals SUPPORT the trade               │
│                                                             │
└────────────────────────────────────────────────────────────┘
```

## 📉 Chart Tab Output

```
┌────────────────────────────────────────────────────────────┐
│  Price Chart (Last 6 Months)                              │
├────────────────────────────────────────────────────────────┤
│                                                             │
│  Price (₹)                                                │
│  3600  │                                    ╱╲ ╱╲        │
│  3500  │                               ╱╲ ╱    ╲╱        │
│  3400  │  ─ ─ ─ ─ ─ ─ ─ ─ ─ EMA20 → ╱  ╲╱              │
│  3300  │      ╱─────── ─ ─ ─ EMA50   ╱                   │
│  3200  │    ╱╱     Uptrend!         ╱                    │
│  3100  │   ╱╱                      ╱                     │
│  3000  │ ═══════════════════════════                     │
│        │ Jan  Feb  Mar  Apr  May  Jun                    │
│                                                             │
│  Volume (M)                                               │
│    6   │                               ║ ║ ║ ║            │
│    5   │                           ║ ║ ║ ║ ║ ║           │
│    4   │   ║   ║           ║ ║ ║ ║ ║ ║ ║ ║ ║           │
│    3   │   ║   ║   ║   ║   ║ ║ ║ ║ ║ ║ ║ ║ ║           │
│    2   │___|___|___|___|___|_|_|_|_|_|_|_|_|_           │
│        │ Jan  Feb  Mar  Apr  May  Jun                    │
│                                                             │
│ Chart Features:                                            │
│ • Blue line = EMA20 (momentum)                            │
│ • Orange line = EMA50 (trend)                             │
│ • Red/Green candles = Price action                        │
│ • Volume bars = Buying conviction                         │
│                                                             │
└────────────────────────────────────────────────────────────┘
```

## 🎯 Action Buttons

```
┌─────────────────────────────────────────────────┐
│          Action Buttons (Bottom)                 │
├─────────────────────────────────────────────────┤
│                                                 │
│  [⭐ Add to Watchlist]  [📋 Export]  [🔄 New]  │
│                                                 │
│  ⭐ Saves stock for future analysis             │
│  📋 Downloads results as CSV                    │
│  🔄 Clears input for next analysis              │
│                                                 │
└─────────────────────────────────────────────────┘
```

## 📊 Scoring Color Codes

```
Score Range    Color    Signal           Action
─────────────────────────────────────────────────
80-100         🟢       STRONG BUY       TAKE IT
70-80          🟡       BUY              TAKE (if R/R good)
60-70          🟠       MODERATE         SELECTIVE
50-60          🔵       NEUTRAL          PASS
40-50          🟣       WEAK SELL        AVOID
<40            🔴       STRONG SELL      AVOID
```

## 🔄 Workflow Loop

```
Day 1 Morning:
└─→ Open Stock Analyzer
    └─→ Type "INFY"
        └─→ Click Analyze
            └─→ Score: 68 🟠
                └─→ Read Signals
                    └─→ Check Fundamentals
                        └─→ View Chart
                            └─→ DECISION: PASS (wait for confirmation)

Day 2 Morning:
└─→ Open Stock Analyzer
    └─→ Type "TCS"
        └─→ Click Analyze
            └─→ Score: 75 🟡
                └─→ Read Signals
                    └─→ Check Fundamentals
                        └─→ View Chart
                            └─→ DECISION: BUY!
                                └─→ Entry: ₹3400
                                    Target: ₹3900
                                    Stop: ₹3100
                                    └─→ TAKE TRADE

Week Later:
└─→ Check Results
    ├─→ Trade 1 (INFY): +2.3% ✓
    ├─→ Trade 2 (TCS): +4.1% ✓
    ├─→ Trade 3 (HDFC): -1.5% ✗
    └─→ Win Rate: 2/3 (66%) - PROFITABLE!
```

---

**Visual Guide Complete! 🎉**

For detailed instructions, see `STOCK_ANALYZER_GUIDE.md`
