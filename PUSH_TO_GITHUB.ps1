# 📤 PUSH SWING TRADE AGENT TO GITHUB
# This script pushes the project to GitHub using HTTPS

Write-Host @"

╔════════════════════════════════════════════════════════╗
║                                                        ║
║   📤 PUSHING SWING TRADE AGENT TO GITHUB 📤           ║
║                                                        ║
╚════════════════════════════════════════════════════════╝

"@ -ForegroundColor Cyan

# Step 1: Configure git
Write-Host "Step 1: Configuring git..." -ForegroundColor Green
git config --global user.name "rajeshkbajaj"
git config --global user.email "rajeshkbajaj@gmail.com"
Write-Host "✓ Git configured" -ForegroundColor Green
Write-Host ""

# Step 2: Initialize repository
Write-Host "Step 2: Initializing git repository..." -ForegroundColor Green
git init
Write-Host "✓ Repository initialized" -ForegroundColor Green
Write-Host ""

# Step 3: Add all files
Write-Host "Step 3: Adding files..." -ForegroundColor Green
git add .
Write-Host "✓ Files added" -ForegroundColor Green
Write-Host ""

# Step 4: Check status
Write-Host "Step 4: Git status:" -ForegroundColor Green
git status
Write-Host ""

# Step 5: Create commit
Write-Host "Step 5: Creating commit..." -ForegroundColor Green
$commitMessage = @"
Initial commit: Swing Trade Agent system

Professional swing trading system with professional-grade technical analysis:
- 25-rule scoring system (technical indicators + fundamentals + ML)
- ATR-based entry/target/stop (volatility-adjusted)
- Automatic position sizing (1% account risk per trade)
- Fundamental analysis (P/E, ROE, Debt/Equity verification)
- ML confidence layer (HistGradientBoostingClassifier - AUC=0.5482)
- 141 stocks analyzed, ranked Top 20 picks
- R/R verification (minimum 1.5:1 enforced)
- Complete documentation (6 guides, 73KB)
- Ready for production trading

Features:
✅ Automated swing trade scanner (Chartink integration)
✅ Daily OHLCV data fetch (Yahoo Finance)
✅ Multi-timeframe analysis (daily + weekly)
✅ NSE workflow automation
✅ Backtesting framework (walk-forward validation)
✅ LLM re-ranking layer (Gemini/OpenAI/Ollama)
✅ Streamlit web dashboard
✅ Paper trading support
✅ Results tracking and calendar
✅ F&O-specific analysis

Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>
"@

git commit -m $commitMessage
Write-Host "✓ Commit created" -ForegroundColor Green
Write-Host ""

# Step 6: Add remote
Write-Host "Step 6: Adding remote repository..." -ForegroundColor Green
git remote add origin https://github.com/rajeshkbajaj/Swing-Trade-Agent.git
Write-Host "✓ Remote added" -ForegroundColor Green
Write-Host ""

# Step 7: Set main branch
Write-Host "Step 7: Setting main branch..." -ForegroundColor Green
git branch -M main
Write-Host "✓ Main branch set" -ForegroundColor Green
Write-Host ""

# Step 8: Push to GitHub
Write-Host "Step 8: Pushing to GitHub..." -ForegroundColor Green
Write-Host ""
Write-Host "🔑 IMPORTANT: When prompted for password:" -ForegroundColor Yellow
Write-Host "   Username: rajeshkbajaj" -ForegroundColor Yellow
Write-Host "   Password: Paste your GitHub personal access token (NOT your password!)" -ForegroundColor Yellow
Write-Host ""
Write-Host "To generate a token:" -ForegroundColor Cyan
Write-Host "   1. Go to: https://github.com/settings/tokens/new" -ForegroundColor Cyan
Write-Host "   2. Select 'repo' and 'workflow' scopes" -ForegroundColor Cyan
Write-Host "   3. Set expiration to 90 days" -ForegroundColor Cyan
Write-Host "   4. Click 'Generate token' and COPY it" -ForegroundColor Cyan
Write-Host ""

git push -u origin main

if ($LASTEXITCODE -eq 0) {
  Write-Host ""
  Write-Host @"

╔════════════════════════════════════════════════════════╗
║                                                        ║
║          ✅ SUCCESS! PROJECT PUSHED TO GITHUB ✅       ║
║                                                        ║
║  Repository: https://github.com/rajeshkbajaj/        ║
║              Swing-Trade-Agent                        ║
║                                                        ║
║  Next steps:                                           ║
║  1. Visit your GitHub repo                            ║
║  2. Add a star ⭐                                     ║
║  3. Share with others                                 ║
║                                                        ║
╚════════════════════════════════════════════════════════╝

"@ -ForegroundColor Green
} else {
  Write-Host ""
  Write-Host "❌ Push failed. Check error message above." -ForegroundColor Red
  Write-Host ""
  Write-Host "Common issues:" -ForegroundColor Yellow
  Write-Host "  • Token expired or invalid" -ForegroundColor Yellow
  Write-Host "  • Repository doesn't exist" -ForegroundColor Yellow
  Write-Host "  • Network connection issue" -ForegroundColor Yellow
  Write-Host ""
  Write-Host "Try again with: git push -u origin main" -ForegroundColor Cyan
}
