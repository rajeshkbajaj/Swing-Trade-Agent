import threading
from datetime import date

import results_calendar as rc


def test_staleness_normal_cycle_not_penalised():
    assert rc._staleness_penalty("2026-06-30", date(2026, 11, 14)) == (False, 0)
    assert rc._staleness_penalty("2026-06-30", date(2027, 1, 7))[1] < 0
    assert rc._staleness_penalty("2026-01-01", date(2026, 12, 1)) == (True, -20)


def test_quarter_gap():
    assert rc._quarter_gap("2026-09-30", "2027-01-20") is None
    assert rc._quarter_gap("2026-12-31", "2027-01-20") == "reported"
    assert rc._quarter_gap("2026-06-30", "2027-01-20") == "missing"
    assert rc._quarter_gap(None, "2027-01-20") is None


def test_pending_row_not_graded():
    edge, grade, _ = rc.compute_result_edge(
        rc.ResultForecast(symbol="X", note="pending (Phase 2 not yet complete)"))
    assert edge is None and grade == "— pending"
    df = rc._rows_to_df([rc.ResultForecast(symbol="X", note="pending")])
    assert df["Result Edge"].isna().all()


def test_already_reported_quarter_is_penalised():
    base = dict(symbol="X", predicted_revenue_cr=100.0, predicted_eps=5.0,
                yoy_revenue_growth_pct=20, predicted_revenue_growth_pct=20,
                n_quarters=12, confidence=80)
    ok, _, _ = rc.compute_result_edge(rc.ResultForecast(**base))
    bad, _, why = rc.compute_result_edge(rc.ResultForecast(**base, quarter_mismatch="reported"))
    assert bad == ok - 25 and "already reported" in why


def test_thin_screener_does_not_trip_breaker():
    st = rc._ScanState("never")
    for _ in range(5):
        st.record_screener(True)
    assert st.screener_available()
    st.record_screener(False)
    st.record_screener(False)
    assert not st.screener_available()


def test_scan_states_are_independent():
    a, b = rc._ScanState("always"), rc._ScanState("never")
    a.disable_screener()
    assert b.screener_available() and a.mc_mode == "always" and b.mc_mode == "never"


def test_eps_loss_base_has_no_growth():
    fc = rc.ResultForecast(symbol="X")
    revs = [110, 105, 100, 95, 100, 96, 92, 88]
    eps = [2.0, 1.5, 1.0, -0.5, -1.0, 0.5, 0.4, 0.3]
    rc._populate_forecast(fc, "X", revs, eps, None)
    assert fc.yoy_eps_growth_pct is None
    assert fc.predicted_eps_growth_pct is None


def test_cache_put_is_thread_safe(monkeypatch, tmp_path):
    monkeypatch.setattr(rc, "_CACHE_FILE", tmp_path / "c.json")
    monkeypatch.setattr(rc, "_CACHE_MEM", None)
    errors = []

    def writer(i):
        try:
            for j in range(200):
                rc._cache_put(f"S{i}_{j}", {"ts": 1e12, "data": {}})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for _ in range(20):
        rc._save_cache(force=True)
    for t in ts:
        t.join()
    rc._save_cache(force=True)
    assert not errors
    assert len(rc._load_cache()) == 800


def test_predictions_log_quarter_end_snaps_to_month_end(monkeypatch):
    import predictions_log as pl
    store = {}
    monkeypatch.setattr(pl, "_load", lambda: store)
    monkeypatch.setattr(pl, "_save", lambda d: None)
    pl.log_prediction("X", "2026-09-30", 100.0, 1.0)
    assert any(r["target_quarter_end"] == "2026-12-31" for r in store.values())


def _populated(announce):
    fc = rc.ResultForecast(symbol="X", announce_date=announce)
    revs = [110, 105, 100, 95, 100, 96, 92, 88, 90, 86]
    eps = [2.0, 1.9, 1.8, 1.7, 1.8, 1.7, 1.6, 1.5, 1.6, 1.5]
    return rc._populate_forecast(fc, "X", revs, eps, "2026-09-30")


def test_quarter_check_reapplies_when_announce_date_changes():
    fc = _populated("2027-01-20")
    assert fc.quarter_mismatch == "" and fc.confidence == fc.confidence_base
    fc.announce_date = "2026-10-20"          # quarter already in data
    rc._apply_quarter_check(fc)
    assert fc.quarter_mismatch == "reported" and fc.confidence <= 20
    assert fc.note.startswith("announced quarter already in data")
    fc.announce_date = "2027-01-20"          # back to normal -> fully restored
    rc._apply_quarter_check(fc)
    assert fc.quarter_mismatch == "" and fc.confidence == fc.confidence_base
    assert "already in data" not in fc.note


def test_quarter_check_leaves_stub_notes_alone():
    stub = rc.ResultForecast(symbol="X", note="pending (Phase 2 not yet complete)")
    rc._apply_quarter_check(stub)
    assert stub.note.startswith("pending")


def _offline(monkeypatch):
    monkeypatch.setattr(rc, "_mc_quarterly", lambda s: None)
    monkeypatch.setattr(rc, "_price_return_20d", lambda s: None)
    monkeypatch.setattr(rc, "_sector_signal", lambda s, st=None: ("", None))


_HIST = ([110, 105, 100, 95, 100, 96, 92, 88], [2.0, 1.9, 1.8, 1.7, 1.8, 1.7, 1.6, 1.5])


def test_mismatched_quarter_is_not_logged(monkeypatch):
    calls = []
    _offline(monkeypatch)
    monkeypatch.setattr(rc, "log_prediction", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(rc, "nse_next_result_date", lambda s: "2026-10-20")
    monkeypatch.setattr(rc, "_load_history", lambda s, st=None, with_basis=False: (
        *_HIST, "2026-09-30", "Screener", 10.0, "consolidated"))
    fc = rc._compute_symbol("X")
    assert fc.quarter_mismatch == "reported" and not calls
    assert fc.financials_basis == "consolidated"


def test_cache_rows_from_old_schema_are_not_fresh():
    import time
    assert not rc._fresh({"ts": time.time(), "data": {}})
    assert rc._fresh({"v": rc._CACHE_SCHEMA, "ts": time.time(), "data": {}})


def test_failed_fetch_keeps_last_good_row_and_source_switch_noted(monkeypatch, tmp_path):
    _offline(monkeypatch)
    monkeypatch.setattr(rc, "log_prediction", lambda *a, **k: None)
    monkeypatch.setattr(rc, "nse_next_result_date", lambda s: None)
    monkeypatch.setattr(rc, "_CACHE_FILE", tmp_path / "c.json")
    monkeypatch.setattr(rc, "_CACHE_MEM", {"X": {"v": 0, "ts": 0,
                        "data": {"symbol": "X", "financials_source": "Screener"}}})
    real_compute = rc._compute_symbol
    monkeypatch.setattr(rc, "_compute_symbol", lambda s, st=None: rc.ResultForecast(symbol=s))
    rc.forecast_symbol("X", use_cache=False)
    assert rc._load_cache()["X"]["data"]["financials_source"] == "Screener"
    monkeypatch.setattr(rc, "_compute_symbol", real_compute)
    monkeypatch.setattr(rc, "_load_history", lambda s, st=None, with_basis=False: (
        *_HIST, "2026-09-30", "MoneyControl", None, "standalone"))
    fc = rc.forecast_symbol("X", use_cache=False)
    assert "source switched from Screener" in fc.note


def test_mape_to_conf_curve():
    assert rc._mape_to_conf(25) == 50
    assert rc._mape_to_conf(5) > 90 and rc._mape_to_conf(60) < 5


def test_timing_two_days_is_not_neutral():
    base = dict(symbol="X", predicted_revenue_cr=1.0, n_quarters=8, confidence=60)
    two, _, _ = rc.compute_result_edge(rc.ResultForecast(**base, days_away=2))
    one, _, _ = rc.compute_result_edge(rc.ResultForecast(**base, days_away=1))
    assert two > one


import pytest
import predictions_log as pl


@pytest.fixture(autouse=True)
def _neutral_calibration(monkeypatch):
    # Don't let the real predictions log change edge scores in tests.
    monkeypatch.setattr(rc, "_EDGE_CALIB", {"ts": 1e18, "mults": {}, "detail": {}})
    monkeypatch.setattr(rc, "_runup_stats", lambda s: None)


def _base_fc(**kw):
    d = dict(symbol="X", predicted_revenue_cr=100.0, predicted_eps=5.0,
             predicted_revenue_growth_pct=10, n_quarters=12, confidence=60)
    d.update(kw)
    return rc.ResultForecast(**d)


def test_beat_stats():
    q = [{"eps_beat": "beat"}, {"eps_beat": "miss"}, {"rev_beat": "beat"},
         {"eps_beat": "inline"}, {}]
    assert rc._beat_stats(q) == (50.0, 4)
    assert rc._beat_stats(q[:3]) == (None, 3)


def test_external_signals_move_edge():
    base, _, _ = rc.compute_result_edge(_base_fc())
    up, _, why = rc.compute_result_edge(_base_fc(beat_rate_pct=80, sector_score=70,
                                                 sector_index="NIFTY IT"))
    assert up == base + 12 and "beats 80%" in why and "sector tailwind" in why
    run, _, why = rc.compute_result_edge(_base_fc(price_ret_20d_pct=20))
    assert run == base - 6 and "priced in" in why


def test_calibration_scales_projection_weight(monkeypatch):
    base, _, _ = rc.compute_result_edge(_base_fc())
    monkeypatch.setattr(rc, "_EDGE_CALIB", {"ts": 1e18, "mults": {"proj_rev": 0.0}, "detail": {}})
    off, _, _ = rc.compute_result_edge(_base_fc())
    assert off == base - int(12 * 0.9)


def test_calib_mult_shrinks_to_default():
    assert pl._calib_mult(5, 5) == 1.0               # too few samples
    assert pl._calib_mult(50, 100) < 0.3             # coin flip -> near zero
    assert pl._calib_mult(80, 100) > 1.0             # 80% hit -> up-weighted
    rows = {str(i): {"predicted_revenue_growth_pct": 5, "actual_revenue_cr": 90,
                     "same_q_ly_revenue_cr": 100} for i in range(40)}
    cal = pl.edge_weight_calibration(rows)
    # One-sided outcomes: skill can't be measured -> default weight.
    assert cal["proj_rev"]["n"] == 40 and cal["proj_rev"]["mult"] == 1.0
    # Always-"up" on mostly-growing companies: raw hit 80%, balanced 50%.
    for i in range(160):
        rows[f"u{i}"] = {"predicted_revenue_growth_pct": 5, "actual_revenue_cr": 110,
                         "same_q_ly_revenue_cr": 100}
    cal = pl.edge_weight_calibration(rows)["proj_rev"]
    assert cal["hit_pct"] == 80.0 and cal["balanced_pct"] == 50.0 and cal["mult"] < 0.3
    rows["x"] = {"predicted_revenue_growth_pct": 5, "actual_revenue_cr": 110,
                 "same_q_ly_revenue_cr": 100, "financials_basis": "consolidated",
                 "actual_basis": "standalone"}
    assert pl.edge_weight_calibration(rows)["proj_rev"]["n"] == 200


def test_basis_switch_trims_confidence():
    fc = rc.ResultForecast(symbol="X")
    rc._populate_forecast(fc, "X", [110, 105, 100, 95, 100, 96, 92, 88],
                          [2.0, 1.9, 1.8, 1.7, 1.6, 1.5, 1.4, 1.3], "2026-09-30")
    fc.financials_source, fc.financials_basis = "Screener", "standalone"
    before = fc.confidence
    rc._note_source_switch(fc, {"financials_source": "Screener",
                                "financials_basis": "consolidated"})
    assert fc.confidence == max(0, before - 10) or fc.quarter_mismatch
    assert "basis switched consolidated->standalone" in fc.note
    rc._apply_quarter_check(fc)   # re-application keeps the note
    assert "basis switched" in fc.note


def test_load_history_basis_tuple(monkeypatch):
    q = [{"quarter_end": f"2026-0{i}-30", "revenue_cr": 1.0, "eps": 1.0,
          "basis": "consolidated"} for i in range(1, 7)]
    monkeypatch.setattr(rc, "_screener_quarterly", lambda s: q)
    st = rc._ScanState("never")
    assert len(rc._load_history("X", st)) == 5
    assert rc._load_history("X", st, with_basis=True)[-1] == "consolidated"


def test_match_quarter_returns_basis():
    q = [{"quarter_end": "2026-09-30", "revenue_cr": 10, "eps": 1, "basis": "standalone"}]
    assert pl._match_quarter(q, "2026-09-30")[2] == "2026-09-30"
    assert len(pl._match_quarter(q, "2026-09-30")) == 4
    assert pl._match_quarter(q, "2026-09-30", with_basis=True)[4] == "standalone"
    assert pl._match_quarter(None, "2026-09-30", with_basis=True) == (None,) * 5


def test_price_return_from_cache(tmp_path, monkeypatch):
    import pandas as pd
    import data_cache
    p = tmp_path / "X.pkl"
    pd.DataFrame({"Close": [100.0] * 10 + [100.0 + i for i in range(21)]}).to_pickle(p)
    monkeypatch.setattr(data_cache, "_path", lambda s: p)
    assert rc._price_return_20d("X") == 20.0


# ---------------------------------------------------------------- main-issue fixes
def _no_mape(monkeypatch):
    monkeypatch.setattr(rc, "symbol_mape", lambda s: (None, 0))


def test_guardrail_penalty_applies_to_backtest_confidence(monkeypatch):
    _no_mape(monkeypatch)
    revs = [110, 105, 100, 95, 100, 96, 92, 88, 90, 86, 84, 80]
    eps = [2.0, 1.9, 1.8, 1.7, 1.8, 1.7, 1.6, 1.5, 1.6, 1.5, 1.4, 1.4]
    monkeypatch.setattr(rc, "detect_one_off", lambda v, idx=3: False)
    monkeypatch.setattr(rc, "detect_structural_break", lambda v: False)
    clean = rc._populate_forecast(rc.ResultForecast(symbol="X"), "X", revs, eps, "2026-09-30")
    monkeypatch.setattr(rc, "detect_one_off", lambda v, idx=3: True)
    flagged = rc._populate_forecast(rc.ResultForecast(symbol="X"), "X", revs, eps, "2026-09-30")
    assert clean.confidence_source != "heuristic"
    assert flagged.flag_one_off_base
    assert flagged.confidence_base < clean.confidence_base


def test_one_failing_detector_does_not_skip_staleness(monkeypatch):
    _no_mape(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(rc, "detect_one_off", boom)
    revs, eps = _HIST
    fc = rc._populate_forecast(rc.ResultForecast(symbol="X"), "X", list(revs), list(eps), "2020-03-31")
    assert fc.flag_stale_data and not fc.flag_one_off_base


def test_stale_sector_snapshot_is_ignored(monkeypatch):
    import sector_trends
    from datetime import datetime, timedelta
    old = (datetime.now() - timedelta(days=10)).isoformat(timespec="seconds")
    new = datetime.now().isoformat(timespec="seconds")
    monkeypatch.setattr(sector_trends, "load_state", lambda: (["o"], old))
    assert rc._fresh_sector_outlooks() == []
    assert rc._ScanState().sector_outlooks() == []
    monkeypatch.setattr(sector_trends, "load_state", lambda: (["o"], new))
    assert rc._fresh_sector_outlooks() == ["o"]


def _mc_rows(basis):
    return [{"quarter_end": f"2026-0{i}-30", "revenue_cr": 1.0, "eps": 1.0, "basis": basis}
            for i in range(1, 6)]


def test_mc_transient_consolidated_failure_keeps_basis(monkeypatch):
    import time
    import moneycontrol_client as mc
    store = {"X": {"v": mc._QUARTERLY_SCHEMA, "ts": time.time() - 2 * 86400,
                   "quarters": _mc_rows("consolidated")}}
    monkeypatch.setattr(mc, "_breaker_ok", lambda: True)
    monkeypatch.setattr(mc, "_resolve_mc_code", lambda s: "XX")
    monkeypatch.setattr(mc, "_load_json", lambda f: store)
    monkeypatch.setattr(mc, "_save_json", lambda f, d: None)
    monkeypatch.setattr(mc, "_fresh", lambda r: False)
    monkeypatch.setattr(mc, "_fetch_quarterly_raw",
                        lambda code, bases=("C", "S"): None if bases == ("C",) else _mc_rows("standalone"))
    assert mc.fetch_quarterly("X")[0]["basis"] == "consolidated"
    # Consolidated recovers on retry -> fresh consolidated rows.
    monkeypatch.setattr(mc, "_fetch_quarterly_raw",
                        lambda code, bases=("C", "S"): _mc_rows("consolidated" if bases == ("C",) else "standalone"))
    assert mc.fetch_quarterly("X")[0]["basis"] == "consolidated"
    # Long-gone consolidated data -> accept the standalone switch.
    store["X"]["ts"] = time.time() - 60 * 86400
    monkeypatch.setattr(mc, "_fetch_quarterly_raw",
                        lambda code, bases=("C", "S"): None if bases == ("C",) else _mc_rows("standalone"))
    assert mc.fetch_quarterly("X")[0]["basis"] == "standalone"


def _scan_env(monkeypatch, forecast):
    from datetime import timedelta
    today = date.today()
    nse = {"AAA": (today + timedelta(days=3)).isoformat(),
           "BBB": (today + timedelta(days=40)).isoformat()}
    monkeypatch.setattr(rc, "refresh_nse_calendar", lambda force=False: nse)
    monkeypatch.setattr(rc, "_cheap_announce", lambda s, allow_yahoo=False: (None, ""))
    monkeypatch.setattr(rc, "_save_cache", lambda *a, **k: None)
    monkeypatch.setattr(rc, "forecast_symbol", forecast)
    import screener_client
    monkeypatch.setattr(screener_client, "probe", lambda timeout=4.0: True)
    return nse


def test_upcoming_results_end_to_end(monkeypatch):
    def fake(sym, use_cache=True, state=None):
        # Stale cached date must be overridden by the fresh NSE date.
        return rc.ResultForecast(symbol=sym, announce_date="2000-01-01", days_away=-9,
                                 predicted_revenue_cr=1.0, n_quarters=8, confidence=60)
    nse = _scan_env(monkeypatch, fake)
    df = rc.upcoming_results(["aaa", "BBB", "CCC", "AAA"], days_ahead=15,
                             use_moneycontrol="never")
    assert list(df["Symbol"]) == ["AAA"]
    assert df.iloc[0]["Announce"] == nse["AAA"] and df.iloc[0]["Days"] == 3
    assert df.attrs["phase2_completed"] == 1 and not df.attrs["phase2_timed_out"]


def test_upcoming_results_timeout_keeps_stub(monkeypatch):
    import threading as _th
    gate = _th.Event()

    def slow(sym, use_cache=True, state=None):
        gate.wait(5)
        return rc.ResultForecast(symbol=sym)
    _scan_env(monkeypatch, slow)
    try:
        df = rc.upcoming_results(["AAA"], use_moneycontrol="never", phase2_timeout_s=0.3)
    finally:
        gate.set()
    assert df.attrs["phase2_timed_out"] and list(df["Symbol"]) == ["AAA"]
    assert df.iloc[0]["Note"].startswith("pending: scan time limit")


# ---------------------------------------------------------------- run-up (Step 1)
import pandas as pd
import runup_history as rh


def _series(start, vals):
    idx = pd.bdate_range(start, periods=len(vals))
    return pd.Series([float(v) for v in vals], index=idx)


def test_window_return_exits_before_announce():
    px = _series("2026-01-05", range(100, 130))        # +1 per session
    # Entry 2026-01-07 (102), announce 2026-01-14 -> exit 01-13 close (106).
    assert rh.window_return(px, "2026-01-07", "2026-01-14") == (round((106 / 102 - 1) * 100, 2), 4)
    # Fixed window: 3 sessions before the exit session.
    assert rh.window_return(px, None, "2026-01-14", window=3) == (round((106 / 103 - 1) * 100, 2), 3)
    assert rh.window_return(px, "2026-01-14", "2026-01-14") is None     # no holding period
    assert rh.window_return(px, None, "2027-06-01", window=3) is None   # price gap


@pytest.fixture
def _rh_offline(monkeypatch, tmp_path):
    monkeypatch.setattr(rh, "_CACHE_FILE", tmp_path / "ru.json")
    monkeypatch.setattr(rh, "_MEM", None)


def test_runup_stats_vs_nifty(monkeypatch, _rh_offline):
    px = _series("2025-01-01", [100 + i for i in range(400)])
    flat = _series("2025-01-01", [100] * 400)
    dates = [d.date().isoformat() for d in px.index[[50, 100, 150, 200, 250]]]
    monkeypatch.setattr(rh, "past_result_dates", lambda s, use_cache=True: dates)
    monkeypatch.setattr(rh, "closes_for", lambda s: px)
    monkeypatch.setattr(rh, "bench_closes", lambda: flat)
    st = rh.runup_stats("X", window=10)
    assert st["n"] == 5 and st["hit_pct"] == 100.0 and st["avg_excess_pct"] > 0
    monkeypatch.setattr(rh, "past_result_dates", lambda s, use_cache=True: dates[:3])
    assert rh.runup_stats("Y", window=10) is None        # < 4 events


def test_backfill_runups_grades_vs_nifty(monkeypatch):
    px = _series("2026-09-01", [100 + i for i in range(60)])
    bench = _series("2026-09-01", [100] * 60)
    store = {"X|2026-09-30": {"symbol": "X", "target_quarter_end": "2026-09-30",
                              "predicted_at": "2026-10-05T10:00:00", "result_grade": "A watch"},
             "Y|2026-09-30": {"symbol": "Y", "target_quarter_end": "2026-09-30",
                              "predicted_at": "2026-10-20T10:00:00", "result_grade": "B possible"}}
    monkeypatch.setattr(pl, "_load", lambda: store)
    monkeypatch.setattr(pl, "_save", lambda d: None)
    monkeypatch.setattr(rh, "announce_for_quarter", lambda s, q: "2026-10-16")
    monkeypatch.setattr(rh, "closes_for", lambda s: px)
    monkeypatch.setattr(rh, "bench_closes", lambda: bench)
    att, graded = pl.backfill_runups(today=date(2026, 12, 1))
    x = store["X|2026-09-30"]
    assert (att, graded) == (2, 1)
    assert x["runup_announce_date"] == "2026-10-16" and x["runup_ret_pct"] > 0
    assert x["runup_excess_pct"] == x["runup_ret_pct"] and x["runup_nifty_pct"] == 0.0
    assert store["Y|2026-09-30"]["runup_na"].startswith("predicted on/after")
    sc = pl.runup_scorecard(store)
    assert sc["overall"]["n"] == 1 and sc["by_grade"][0]["grade"] == "A"
    assert pl.backfill_runups(today=date(2026, 12, 1)) == (0, 0)      # idempotent


def test_log_prediction_tracks_postponed_announce(monkeypatch):
    store = {}
    monkeypatch.setattr(pl, "_load", lambda: store)
    monkeypatch.setattr(pl, "_save", lambda d: None)
    pl.log_prediction("X", "2026-09-30", 100.0, 1.0, announce_date="2027-01-20")
    pl.log_prediction("X", "2026-09-30", 999.0, 9.0, announce_date="2027-01-27")
    row = store["X|2026-12-31"]
    assert row["announce_date"] == "2027-01-27" and row["predicted_revenue_cr"] == 100.0


def test_runup_history_attached_and_shown(monkeypatch):
    monkeypatch.setattr(rc, "_runup_stats", lambda s: {"avg_pct": 3.0, "avg_excess_pct": 1.5,
                                                       "hit_pct": 75.0, "n": 8})
    fc = _base_fc()
    rc._attach_runup_history(fc)
    row = rc._rows_to_df([fc]).iloc[0]
    assert row["Past Run-up %"] == 1.5 and row["Run-up Hit %"] == 75.0 and row["Run-ups"] == 8
    # Display-only: the score must not change.
    assert rc.compute_result_edge(fc)[0] == rc.compute_result_edge(_base_fc())[0]
