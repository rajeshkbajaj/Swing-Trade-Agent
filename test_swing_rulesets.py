from datetime import datetime

import numpy as np
import pandas as pd
import pytest

import swing_rulesets as sr


def _frame(close, volume=2e6):
    close = pd.Series(close, dtype=float)
    idx = pd.bdate_range("2024-01-01", periods=len(close))
    return pd.DataFrame({"Open": close.values - 0.2, "High": close.values + 0.5, "Low": close.values - 0.5,
                         "Close": close.values, "Volume": volume}, index=idx)


def _uptrend(n=400):
    rng = np.random.default_rng(0)
    return _frame(100 * np.exp(np.cumsum(0.003 + rng.normal(0, 0.01, n))))


def test_backtest_hits_target_stop_and_time_exit():
    def run(df):
        sig = pd.Series(False, index=df.index)
        sig.iloc[2] = True
        return sr.backtest(df, sig, pd.Series(98.8, index=df.index), hold=5)

    # entry = next open 99.8, risk 1, target 101.8 reached on bar 5 (high 103.5)
    assert run(_frame([100] * 3 + [100, 101, 103] + [100] * 30)) == [2.0]
    assert run(_frame([100] * 3 + [100, 98] + [100] * 30)) == [pytest.approx(-2.0)]  # gap below stop
    assert run(_frame([100] * 40)) == [pytest.approx(0.2)]


def test_backtest_skips_signals_without_full_window_and_spaces_trades():
    df = _frame([100] * 30)
    sig = pd.Series(True, index=df.index)
    stop = pd.Series(90.0, index=df.index)
    trades = sr.backtest(df, sig, stop, hold=10)
    assert len(trades) == 2  # entries at signal 0 and 10; signal 20 lacks a full window


@pytest.mark.parametrize("rule", list(sr.RULESETS))
def test_every_rule_set_returns_checks_and_sane_table(rule):
    df = _uptrend()
    checks, stop = sr.evaluate(df, rule, df["Close"] * 0 + 100)
    assert checks.dtypes.eq(bool).all() and len(checks) == len(df)
    assert not checks.iloc[:5].all(axis=1).any()  # warm-up bars never signal
    table = sr.analyze({"UP": df, "SHORT": df.iloc[:50], "MISSING": None}, rule, None)
    assert list(table["Symbol"])[-2:] in (["SHORT", "MISSING"], ["MISSING", "SHORT"])
    row = table[table["Symbol"] == "UP"].iloc[0]
    assert row["Status"] in (sr.PASS, sr.NEAR, sr.WATCH)
    if pd.notna(row["Stop"]):
        assert row["Target 3R"] > row["Target 2R"] > row["Entry"] > row["Stop"]


def test_downtrend_fails_trend_rules():
    df = _frame(np.linspace(300, 100, 400))
    for rule in ("Minervini Trend Template", "52-week-high momentum", "Weinstein Stage 2"):
        assert sr.analyze({"DOWN": df}, rule)["Status"].iloc[0] == sr.WATCH


def test_weinstein_uses_only_completed_weeks():
    df = _uptrend()
    full, _ = sr.evaluate(df, "Weinstein Stage 2")
    cut, _ = sr.evaluate(df.iloc[:-3], "Weinstein Stage 2")
    pd.testing.assert_frame_equal(full.iloc[:-3], cut)


def test_completed_bars_drops_forming_bar_only_during_session():
    df = _frame([1.0, 2.0])
    day = df.index[-1]
    assert len(sr.completed_bars(df, datetime(day.year, day.month, day.day, 14, 0, tzinfo=sr.IST))) == 1
    assert len(sr.completed_bars(df, datetime(day.year, day.month, day.day, 16, 0, tzinfo=sr.IST))) == 2


def test_pooled_summary():
    t = pd.DataFrame({"_trades": [[2.0, -1.0], [0.5]]})
    s = sr.pooled_summary(t)
    assert s["trades"] == 3 and s["hit_rate"] == pytest.approx(100 / 3) and s["avg_r"] == pytest.approx(0.5)
    assert sr.pooled_summary(pd.DataFrame({"Symbol": ["X"]}))["trades"] == 0


@pytest.mark.parametrize("label,hold", [("1 month (~21 sessions)", 21), ("3 months (~63 sessions)", 63)])
def test_longer_holds_use_longer_window_and_3r_target(label, hold):
    assert sr.HOLD_OPTIONS[label] == hold
    assert sr.target_r_for(20) == sr.target_r_for(21) == 2.0 and sr.target_r_for(42) == 3.0
    df = _uptrend()
    row = sr.analyze({"UP": df}, "Weinstein Stage 2", hold=hold).iloc[0]
    assert pd.Timestamp(row["Exit by (approx)"]) == df.index[-1] + pd.offsets.BDay(hold)
    assert "Target hit rate %" in row.index


APP = """
import numpy as np, pandas as pd, swing_rulesets as sr, nse_tab
def fake(symbols, now=None, progress=None):
    idx = pd.bdate_range("2023-01-02", periods=500)
    rng = np.random.default_rng(1)
    def frame():
        c = 100 * np.exp(np.cumsum(0.002 + rng.normal(0, 0.012, 500)))
        return pd.DataFrame({"Open": c * 0.998, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 3e6},
                            index=idx)
    return {s: frame() for s in symbols}, pd.Series(np.linspace(100, 130, 500), index=idx)
sr.fetch_histories = fake
scan = {"results": pd.DataFrame({"Symbol": ["AAA", "BBB", "CCC"], "Status": ["WATCH", "PASSES FILTERS", "EXCLUDED"]})}
nse_tab._rule_picks_section(scan)
"""


def test_nse_tab_rule_picks_section_runs_every_choice():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_string(APP, default_timeout=60).run()
    assert not at.exception
    assert "skipping 1 EXCLUDED" in " ".join(c.value for c in at.caption)
    at.button(key="nse_alt_go").click().run()
    assert not at.exception and at.session_state["nse_alt_res"]["symbols"] == ["AAA", "BBB"]
    for rule in at.selectbox(key="nse_swing_rule").options:
        for hold in at.selectbox(key="nse_swing_hold").options:
            at.selectbox(key="nse_swing_rule").select(rule)
            at.selectbox(key="nse_swing_hold").select(hold).run()
            assert not at.exception, (rule, hold)
