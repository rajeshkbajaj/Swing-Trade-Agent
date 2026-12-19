"""Professional Stock Analyzer - Detailed analysis for individual stocks."""
from __future__ import annotations

import pandas as pd
import streamlit as st
import yfinance as yf

import config
import data_cache
import fundamentals
import sector_lookup
from swing_scorer import (
    StockScore,
    analyze,
    analyze_bearish,
    drop_forming_bar,
    prefetch_history,
)
from diagnostics import exception_summary, log_exception


def _download_stock_data(symbol: str) -> pd.DataFrame | None:
    """Download 6 months of stock data for analysis."""
    try:
        # Try cache first
        cached = data_cache.load(symbol)
        if cached is not None and len(cached) >= 60:
            return cached
        
        # Download from Yahoo Finance
        df = yf.download(
            f"{symbol}.NS",
            period="6mo",
            interval="1d",
            progress=False,
            auto_adjust=False,
        )
        
        if df is None or df.empty or len(df) < 60:
            return None
        
        # Flatten MultiIndex if needed
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        
        # Cache for future use
        data_cache.save(symbol, df)
        return df
    except Exception as e:
        log_path = log_exception(f"Stock analyzer download {symbol}", e)
        st.error(f"❌ Error downloading {symbol}: {exception_summary(e)}")
        return None


def _get_current_price(df: pd.DataFrame) -> float:
    """Get the most recent closing price."""
    if df is None or df.empty or "Close" not in df.columns:
        return 0.0
    return float(df["Close"].iloc[-1])


def _format_score(score: int, is_bullish: bool = True) -> tuple[str, str]:
    """Return emoji and label for a score.
    
    For BULLISH setups: target is ABOVE entry (buy to sell higher)
    For BEARISH setups: target is BELOW entry (sell to buy lower)
    """
    if is_bullish:
        # LONG setup: higher target = good
        if score >= 80:
            return "🟢", "STRONG BUY"
        elif score >= 70:
            return "🟡", "BUY"
        elif score >= 60:
            return "🟠", "MODERATE BUY"
        elif score >= 50:
            return "🔵", "NEUTRAL"
        elif score >= 40:
            return "🟣", "WEAK SELL"
        else:
            return "🔴", "STRONG SELL"
    else:
        # SHORT setup: lower target = good
        if score >= 80:
            return "🔴", "STRONG SELL"
        elif score >= 70:
            return "🟣", "SELL"
        elif score >= 60:
            return "🟠", "MODERATE SELL"
        elif score >= 50:
            return "🔵", "NEUTRAL"
        elif score >= 40:
            return "🟡", "WEAK SELL"
        else:
            return "🟢", "STRONG BUY"


def _create_analysis_grid(stock_score: StockScore, is_bullish: bool = True) -> None:
    """Display key metrics in a professional grid."""
    col1, col2, col3, col4 = st.columns(4)
    
    target_pct = ((stock_score.target / stock_score.price - 1) * 100)
    stop_pct = ((1 - stock_score.stop_loss / stock_score.price) * 100)
    
    # For SHORT setups, invert the perception
    if not is_bullish:
        target_pct = -target_pct  # DOWN is GOOD for SHORT
        stop_pct = -stop_pct
    
    with col1:
        st.metric("📊 Technical Score", f"{stock_score.technical_score}/100", 
                 delta=None, delta_color="normal")
    with col2:
        st.metric("💰 Current Price", f"₹{stock_score.price:.2f}", 
                 delta=None, delta_color="normal")
    with col3:
        target_arrow = "↓" if not is_bullish else "↑"
        st.metric("🎯 Target Price", f"₹{stock_score.target:.2f}", 
                 delta=f"{target_arrow} {abs(target_pct):.1f}%")
    with col4:
        stop_arrow = "↑" if not is_bullish else "↓"
        st.metric("⛔ Stop Loss", f"₹{stock_score.stop_loss:.2f}", 
                 delta=f"{stop_arrow} {abs(stop_pct):.1f}%", 
                 delta_color="inverse")


def _create_recommendation_card(stock_score: StockScore, is_bullish: bool = True) -> None:
    """Display the buy/sell recommendation card."""
    emoji, label = _format_score(stock_score.score, is_bullish)
    
    with st.container(border=True):
        st.markdown(f"# {emoji} {label}")
        st.markdown(f"**Overall Score:** `{stock_score.score}/100`")
        
        col1, col2 = st.columns(2)
        with col1:
            st.markdown(f"**Risk/Reward Ratio:** {stock_score.risk_reward:.2f}:1")
        with col2:
            st.markdown(f"**Confidence:** {stock_score.confidence}")
        
        if stock_score.qty > 0:
            st.markdown(f"**Suggested Quantity:** {stock_score.qty}")


def _create_reasons_section(stock_score: StockScore) -> None:
    """Display bullish and bearish reasons."""
    if not stock_score.reasons:
        return
    
    st.subheader("📋 Technical Analysis Reasons")
    
    # Separate positive and negative reasons
    bullish_reasons = [r for r in stock_score.reasons if not r.startswith("❌")]
    bearish_reasons = [r for r in stock_score.reasons if r.startswith("❌")]
    
    if bullish_reasons:
        with st.expander("✅ Bullish Signals", expanded=True):
            for reason in bullish_reasons:
                st.markdown(f"• {reason}")
    
    if bearish_reasons:
        with st.expander("⚠️ Bearish Signals", expanded=False):
            for reason in bearish_reasons:
                st.markdown(f"• {reason}")


def _create_fundamentals_section(symbol: str) -> None:
    """Display fundamental analysis if available."""
    st.subheader("🏢 Fundamental Analysis")
    
    try:
        with st.spinner("Loading fundamentals..."):
            fund_data = fundamentals.get_fundamentals(symbol)
        
        if fund_data:
            col1, col2, col3, col4 = st.columns(4)
            
            with col1:
                pe = fund_data.get("trailing_pe")
                if pe:
                    st.metric("P/E Ratio", f"{pe:.2f}", delta="Market average: ~20")
                else:
                    st.metric("P/E Ratio", "N/A")
            
            with col2:
                roe = fund_data.get("roe_pct")
                if roe:
                    st.metric("ROE %", f"{roe:.1f}%", delta="Good: >15%")
                else:
                    st.metric("ROE %", "N/A")
            
            with col3:
                de = fund_data.get("debt_to_equity")
                if de:
                    st.metric("D/E Ratio", f"{de:.2f}", delta="Lower is better")
                else:
                    st.metric("D/E Ratio", "N/A")
            
            with col4:
                mcap = fund_data.get("market_cap_cr")
                if mcap:
                    st.metric("Market Cap (Cr)", f"₹{mcap:,.0f}")
                else:
                    st.metric("Market Cap", "N/A")
    except Exception as e:
        st.warning(f"Could not load fundamentals: {exception_summary(e)}")


def _create_chart_section(symbol: str, df: pd.DataFrame) -> None:
    """Display price chart with key indicators."""
    st.subheader("📈 Price Chart (Last 6 Months)")
    
    if df is None or df.empty:
        st.warning("No chart data available")
        return
    
    try:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
        
        # Prepare data
        df_plot = df.tail(120).copy()
        
        # Create figure with secondary y-axis
        fig = make_subplots(
            rows=2, cols=1,
            shared_xaxes=True,
            vertical_spacing=0.1,
            row_heights=[0.7, 0.3],
            subplot_titles=("Price Action", "Volume")
        )
        
        # Add candlestick
        fig.add_trace(
            go.Candlestick(
                x=df_plot.index,
                open=df_plot["Open"],
                high=df_plot["High"],
                low=df_plot["Low"],
                close=df_plot["Close"],
                name="OHLC",
                increasing_line_color="green",
                decreasing_line_color="red"
            ),
            row=1, col=1
        )
        
        # Add EMAs if available
        if "EMA20" in df_plot.columns:
            fig.add_trace(
                go.Scatter(
                    x=df_plot.index,
                    y=df_plot["EMA20"],
                    name="EMA20",
                    line=dict(color="blue", width=1),
                    opacity=0.7
                ),
                row=1, col=1
            )
        
        if "EMA50" in df_plot.columns:
            fig.add_trace(
                go.Scatter(
                    x=df_plot.index,
                    y=df_plot["EMA50"],
                    name="EMA50",
                    line=dict(color="orange", width=1),
                    opacity=0.7
                ),
                row=1, col=1
            )
        
        # Add volume
        fig.add_trace(
            go.Bar(
                x=df_plot.index,
                y=df_plot["Volume"],
                name="Volume",
                marker_color="rgba(0,100,200,0.3)"
            ),
            row=2, col=1
        )
        
        fig.update_xaxes(title_text="Date", row=2, col=1)
        fig.update_yaxes(title_text="Price (₹)", row=1, col=1)
        fig.update_yaxes(title_text="Volume", row=2, col=1)
        
        fig.update_layout(
            height=600,
            xaxis_rangeslider_visible=False,
            hovermode="x unified"
        )
        
        st.plotly_chart(fig, use_container_width=True)
    except Exception as e:
        st.warning(f"Could not display chart: {exception_summary(e)}")


def render() -> None:
    """Main render function for Stock Analyzer tab."""
    st.markdown("# 🔬 Professional Stock Analyzer")
    st.markdown(
        "Enter a stock symbol to get detailed technical analysis, buy/sell recommendations, "
        "and comprehensive trading signals."
    )
    
    st.divider()
    
    # Input section
    col1, col2 = st.columns([3, 1])
    with col1:
        symbol_input = st.text_input(
            "Stock Symbol",
            placeholder="Enter stock name (e.g., TCS, INFY, RELIANCE, HDFCBANK)",
            label_visibility="collapsed"
        )
    with col2:
        st.write("")
        analyze_btn = st.button("🔍 Analyze", use_container_width=True, type="primary")
    
    if analyze_btn or symbol_input:
        symbol = symbol_input.strip().upper() if symbol_input else None
        
        if not symbol:
            st.warning("Please enter a stock symbol")
            return
        
        with st.spinner(f"Analyzing {symbol}..."):
            # Download data
            df = _download_stock_data(symbol)
            if df is None:
                st.error(f"❌ Could not download data for {symbol}. Please check the symbol and try again.")
                st.info("💡 Tip: Use NSE stock symbols like TCS, INFY, RELIANCE, etc.")
                return
            
            # Drop forming bar
            df = drop_forming_bar(df)
            
            # Analyze bullish setup
            prefetch_history([symbol])
            bullish_score = analyze(symbol)
            
            # Analyze bearish setup
            bearish_score = analyze_bearish(symbol)
            
            # Determine which is more relevant
            use_bullish = bullish_score and bullish_score.score >= (bearish_score.score if bearish_score else 0)
            stock_score = bullish_score if use_bullish else bearish_score
            
            if not stock_score:
                st.error(f"❌ Could not analyze {symbol}")
                return
        
        # Display recommendation
        st.markdown(f"## {symbol}")
        
        # Create tabs for different views
        tab1, tab2, tab3, tab4 = st.tabs([
            "📊 Recommendation",
            "📈 Technical Analysis",
            "🏢 Fundamentals",
            "📉 Chart"
        ])
        
        with tab1:
            st.markdown("### Trading Recommendation")
            _create_recommendation_card(stock_score, use_bullish)
            
            st.markdown("### Entry & Exit Levels")
            col1, col2, col3 = st.columns(3)
            with col1:
                setup_type = "SELL" if not use_bullish else "BUY"
                st.info(f"**{setup_type} at:** ₹{stock_score.price:.2f}")
            with col2:
                target_arrow = "↓" if not use_bullish else "↑"
                st.success(f"**Target:** ₹{stock_score.target:.2f} {target_arrow}")
            with col3:
                stop_arrow = "↑" if not use_bullish else "↓"
                st.error(f"**Stop Loss:** ₹{stock_score.stop_loss:.2f} {stop_arrow}")
            
            st.markdown("### Risk Management")
            _create_analysis_grid(stock_score, use_bullish)
            
            # Alternative setup (bearish if bullish was shown, or bullish if bearish was shown)
            other_score = bearish_score if use_bullish else bullish_score
            if other_score and other_score.score >= 40:
                st.markdown(f"### Alternative Setup")
                setup_type = "SHORT SETUP" if other_score.score < 50 else "LONG SETUP"
                st.warning(
                    f"**{setup_type}** - Score: {other_score.score}/100\n"
                    f"Entry: ₹{other_score.price:.2f} | "
                    f"Target: ₹{other_score.target:.2f} | "
                    f"Stop: ₹{other_score.stop_loss:.2f}"
                )
        
        with tab2:
            st.markdown("### Analysis Breakdown")
            _create_reasons_section(stock_score)
            
            # Detailed metrics
            st.markdown("### Technical Indicators")
            col1, col2 = st.columns(2)
            
            with col1:
                st.markdown(f"**Price:** ₹{stock_score.price:.2f}")
                st.markdown(f"**Target:** ₹{stock_score.target:.2f}")
                st.markdown(f"**Stop Loss:** ₹{stock_score.stop_loss:.2f}")
            
            with col2:
                st.markdown(f"**Risk/Reward:** {stock_score.risk_reward:.2f}:1")
                st.markdown(f"**Confidence:** {stock_score.confidence}")
                setup_text = "🟢 Bullish (BUY)" if use_bullish else "🔴 Bearish (SELL)"
                st.markdown(f"**Setup Type:** {setup_text}")
            
            if stock_score.ml_prob:
                st.markdown(f"**ML Win Probability:** {stock_score.ml_prob*100:.1f}%")
        
        with tab3:
            _create_fundamentals_section(symbol)
        
        with tab4:
            _create_chart_section(symbol, df)
        
        # Action buttons
        st.divider()
        col1, col2, col3 = st.columns(3)
        with col1:
            if st.button("⭐ Add to Watchlist", use_container_width=True):
                st.success(f"✅ {symbol} added to watchlist")
        with col2:
            if st.button("📋 Export Analysis", use_container_width=True):
                # Export to CSV
                export_data = {
                    "Symbol": [symbol],
                    "Score": [stock_score.score],
                    "Price": [stock_score.price],
                    "Target": [stock_score.target],
                    "Stop Loss": [stock_score.stop_loss],
                    "Risk/Reward": [stock_score.risk_reward],
                    "Recommendation": [_format_score(stock_score.score)[1]],
                }
                df_export = pd.DataFrame(export_data)
                csv = df_export.to_csv(index=False)
                st.download_button(
                    label="📥 Download CSV",
                    data=csv,
                    file_name=f"{symbol}_analysis.csv",
                    mime="text/csv"
                )
        with col3:
            if st.button("🔄 Analyze Another", use_container_width=True):
                st.rerun()
