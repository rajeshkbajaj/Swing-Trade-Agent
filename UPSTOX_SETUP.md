# 🔗 Upstox Integration — Setup Guide

Connect your Upstox account to the swing-trade agent for **live quotes**,
**account/margin checks**, and **optional real order placement**.

Everything is **fail-soft**: if Upstox isn't configured or is down, the agent
keeps working on Yahoo data. Order placement is **dry-run by default**.

---

## What you get

| Feature | What it does |
|---|---|
| **Live LTP quotes** | Real broker prices for the Paper Broker equity mark (instead of Yahoo's delayed feed). |
| **Funds & margin** | See real available margin to sanity-check position sizing. |
| **Order placement** | Optionally fire the agent's picks as real BUY + SL-M orders. OFF by default. |

The agent stays a **decision-support tool** — you review and approve everything.

---

## Step 1 · Create an Upstox API app (one-time, ~5 min)

1. Log in to the **Upstox Developer Console**: <https://account.upstox.com/developer/apps>
2. Click **New App**.
3. Fill in:
   - **App name:** `swing-trade-agent` (anything)
   - **Redirect URL:** `http://localhost:8501`
     ⚠️ This **must exactly match** `UPSTOX_REDIRECT_URI`. Since the app runs on
     Streamlit's default port 8501, use `http://localhost:8501`.
   - **Postback URL:** leave blank (optional).
4. Save. You'll get an **API Key** (client_id) and **API Secret** (client_secret).

---

## Step 2 · Give the agent your credentials

**Recommended — environment variables** (never commit secrets). In PowerShell,
before launching Streamlit:

```powershell
$env:UPSTOX_API_KEY="your_api_key_here"
$env:UPSTOX_API_SECRET="your_api_secret_here"
$env:UPSTOX_REDIRECT_URI="http://localhost:8501"
streamlit run app.py
```

**Alternative — config.py** (fine for a private local machine):

```python
UPSTOX_API_KEY = "your_api_key_here"
UPSTOX_API_SECRET = "your_api_secret_here"
UPSTOX_REDIRECT_URI = "http://localhost:8501"
```

---

## Step 3 · Log in (once per day)

Upstox access tokens **expire daily** (~03:30 IST), so this is a quick daily step.

1. Open the app → **📊 Paper Broker** tab → expand **🔗 Upstox broker**.
2. Click **🔐 Open Upstox login** → log in → approve.
3. Your browser redirects to something like:
   ```
   http://localhost:8501/?code=abcd1234xyz&state=swingagent
   ```
   (The page may show a Streamlit error — that's fine, we only need the code.)
4. Copy the **`code`** value (the part between `code=` and `&`).
5. Paste it into **"Paste the `code` from the redirect URL"** → click
   **🔓 Exchange code for token**.
6. Badge turns **🟢 connected**. Done for the day.

The token is cached in `.cache/upstox_token.json` and auto-expires overnight.

---

## Step 4 · Use it

### Live quotes for paper trading
- In the **🔗 Upstox broker** panel, toggle **Use Upstox live quotes for
  mark-to-market** ON.
- Now **🔄 Mark-to-market** values your open positions at real Upstox LTP.

### Check funds
- Click **💰 Refresh funds** to see available margin.

### Live quote spot-check
- Click **📈 Live quote check** to confirm quotes are flowing.

---

## Step 5 · (Optional) Place real orders

**This places REAL orders with REAL money. Use only after 30+ days of paper
trading and with full understanding of the risk.**

Two locks protect you:

1. In `config.py`, set:
   ```python
   UPSTOX_ALLOW_LIVE_ORDERS = True
   ```
2. In the **🧾 Send orders to Upstox** panel (bottom of Paper Broker tab), tick
   **⚠️ Transmit as LIVE orders**.

Only when **both** are true does clicking **🚀 Send orders** transmit. Otherwise
it's a **dry-run** that shows you the exact order payloads without sending.

For each open paper position it builds:
- A **BUY MARKET** (delivery / CNC) order for the position quantity.
- A **SELL SL-M** stop order at your trailing stop price.

Verify every order in the **Upstox mobile app / web** immediately after sending.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Badge shows **⚪ not configured** | API key/secret not found. Set env vars and restart. |
| Token exchange fails | Check the redirect URI matches **exactly** (`http://localhost:8501`), and that the code hasn't expired (they're single-use, valid a few minutes). |
| Quotes return empty | Market may be closed, or the symbol isn't in Upstox's NSE master. Instruments cache refreshes daily. |
| "no instrument_key for X" | The trading symbol didn't match Upstox's master. Some symbols differ (e.g. `M&M`). |
| Token stops working mid-day | Rare; just log out and log in again. |

---

## Security notes

- **Never commit** your API secret or `.cache/upstox_token.json` to git.
- The token is a **daily bearer token** — treat it like a password.
- Order placement is **double-locked** (config flag + UI checkbox) and
  **dry-run by default**.
- This integration only uses official Upstox API v2 endpoints over HTTPS.

---

## API reference

- Upstox API docs: <https://upstox.com/developer/api-documentation/>
- Endpoints used: `login/authorization`, `market-quote/ltp`,
  `user/get-funds-and-margin`, `portfolio/*`, `order/place`.

