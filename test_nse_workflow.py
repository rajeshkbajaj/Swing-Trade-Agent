"""Offline tests for official NSE screening, conservative risk checks and UI."""
from datetime import date, datetime
import io
from unittest.mock import Mock
import zipfile

import pandas as pd
import pytest
import requests
from streamlit.testing.v1 import AppTest

import nse_workflow as nse
import scan_picks_log


@pytest.fixture(autouse=True)
def _isolated_pick_log(tmp_path, monkeypatch):
    monkeypatch.setattr(scan_picks_log, "LOG_FILE", tmp_path / "nse_picks_log.json")


def _history():
    return pd.DataFrame({
        "Date": pd.date_range("2026-09-01", periods=21, freq="B"),
        "Close": [99.] * 20 + [110.],
        "High": [100.] * 20 + [111.],
        "Volume": [100.] * 20 + [200.],
        "Delivery %": [40.] * 20 + [50.],
    })


def _equity(symbol="TEST", **changes):
    return {"symbol": symbol, "series": "EQ", "lastPrice": 95, "yearHigh": 100,
            "pChange": 1, "totalTradedVolume": 200, **changes}


def _gainer(symbol="TEST", **changes):
    return {"symbol": symbol, "week1volChange": 2, "week2volChange": 4, **changes}


def test_ranking_uses_both_horizons_and_excludes_strategy_indices():
    rows = [{"key": "SECTORAL INDICES", "index": name,
             "percentChange": day, "perChange30d": month}
            for name, day, month in [("A", 3, 10), ("B", 2, 20), ("C", 1, 5)]]
    rows += [{"key": "STRATEGY INDICES", "index": "OTHER", "percentChange": 10, "perChange30d": 50}]
    df = nse.rank_sectors(rows)
    assert df["Index"].tolist() == ["B", "A", "C"]
    assert df["Strength"].between(0, 100).all()


def test_candidate_thresholds_and_overlapping_constituents():
    near, candidates = nse.screen_candidates(
        {"A": [_equity()], "B": [_equity()]}, [_gainer()], 5, 2)
    assert len(near) == len(candidates) == 1
    assert candidates.iloc[0]["Indices"] == "A, B"
    assert candidates.iloc[0]["Below high %"] == 5


@pytest.mark.parametrize("changes", [
    {"pChange": 0}, {"pChange": -1}, {"lastPrice": 94.99},
    {"lastPrice": 101}, {"yearHigh": 0}, {"series": "BE"},
    {"priority": 1}, {"lastPrice": "-"},
])
def test_invalid_or_nonqualifying_equity_excluded(changes):
    _, candidates = nse.screen_candidates({"A": [_equity(**changes)]}, [_gainer()])
    assert candidates.empty


@pytest.mark.parametrize("gainers", [[], [_gainer(week1volChange=1.99)],
                                    [_gainer(week2volChange=1.99)], [_gainer(week2volChange="-")]])
def test_missing_or_low_volume_does_not_confirm(gainers):
    near, candidates = nse.screen_candidates({"A": [_equity()]}, gainers)
    assert len(near) == 1
    assert candidates.empty


def test_delivery_uses_prior_sessions_and_exact_thresholds():
    df = nse.delivery_signals(_history(), threshold=50, uplift=1.25)
    last = df.iloc[-1]
    assert last["Prior 20D delivery %"] == 40
    assert last["1W volume x"] == last["2W volume x"] == 2
    assert bool(last["20D price breakout"])
    assert bool(last["Delivery confirmed"])
    assert not df.iloc[:-1]["Delivery confirmed"].any()


@pytest.mark.parametrize("column,value", [
    ("Delivery %", 49.99), ("Volume", 149.99), ("Close", 100), ("Delivery %", None),
])
def test_delivery_requires_every_filter(column, value):
    df = _history()
    df.loc[20, column] = value
    assert not bool(nse.delivery_signals(df).iloc[-1]["Delivery confirmed"])


def test_short_delivery_history_is_not_confirmed():
    df = nse.delivery_signals(_history().iloc[1:])
    assert df["Prior 20D delivery %"].isna().all()
    assert not df["Delivery confirmed"].any()


def test_incomplete_today_excluded_until_18_ist():
    df = _history()
    day = df.iloc[-1]["Date"]
    before = datetime(day.year, day.month, day.day, 17, 59, tzinfo=nse.IST)
    after = before.replace(hour=18, minute=0)
    assert len(nse.completed_history(df, before)) == 20
    assert len(nse.completed_history(df, after)) == 21


def test_normalization_prefers_exchange_trade_date_over_utc_timestamp():
    df = nse.normalize_history(pd.DataFrame([{
        "mTIMESTAMP": "17-Nov-2026", "CH_TIMESTAMP": "2026-11-16T18:30:00.000Z",
        "CH_CLOSING_PRICE": "1,000", "CH_TRADE_HIGH_PRICE": 1010,
        "CH_TOT_TRADED_QTY": 200, "COP_DELIV_PERC": "50",
    }]))
    assert df.iloc[0]["Date"] == pd.Timestamp("2026-11-17")
    assert df.iloc[0]["Close"] == 1000


CSV = (b"SYMBOL,SERIES,DATE1,CLOSE_PRICE,HIGH_PRICE,TTL_TRD_QNTY,DELIV_QTY\n"
       b"TEST,EQ,17-Nov-2026,100,101,200,100\n"
       b"OTHER,BE,17-Nov-2026,100,101,200,150\n")


def test_eod_csv_and_zip_normalize_delivery_quantity():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("report.csv", CSV)
    for content, name in [(CSV, "report.csv"), (data.getvalue(), "report.zip")]:
        frame = nse.read_eod_report(content, name)
        assert frame["Symbol"].tolist() == ["TEST"]
        assert frame.iloc[0]["Delivery %"] == 50


def test_udiff_without_delivery_is_not_confirmation():
    content = b"TckrSymb,SctySrs,TradDt,ClsPric,HghPric,TtlTradgVol\nTEST,EQ,2026-11-17,100,101,200\n"
    with pytest.raises(nse.NSEError, match="no delivery"):
        nse.read_eod_report(content, "udiff.csv")


def test_rejects_bad_zip_and_invalid_dates():
    with pytest.raises(nse.NSEError, match="Invalid report ZIP"):
        nse.read_eod_report(b"not a zip", "a.zip")
    with pytest.raises(nse.NSEError, match="trading dates"):
        nse.read_eod_report(CSV.replace(b"17-Nov-2026", b"no-date"), "a.csv")


def test_preopen_requires_positive_gap_and_matched_volume():
    rows = [{"metadata": {"symbol": sym, "series": "EQ", "pChange": gap,
                          "finalQuantity": qty, "totalTurnover": 100}}
            for sym, gap, qty in [("GOOD", 1, 100), ("LOW", 3, 99), ("DOWN", -1, 100), ("OUT", 2, 500)]]
    df = nse.preopen_candidates(rows, {"GOOD", "LOW", "DOWN"}, 100)
    assert df["Symbol"].tolist() == ["GOOD"]


def test_missing_or_mismatched_session_dates_rejected():
    for stamps in ({"A": None}, {"A": "18-Nov-2026", "B": "17-Nov-2026"}, {}):
        with pytest.raises(nse.NSEError):
            nse.require_same_session(stamps)
    assert nse.require_same_session({"A": "18-Nov-2026 15:30", "B": "2026-11-18 15:31:00"}) == date(2026, 11, 18)


def _risk_client(monkeypatch, meetings=None, actions=None, regulation=None):
    client = nse.NSEClient()
    def get(path, params, source):
        if source == "equities":
            return regulation if regulation is not None else [
                {"symbol": "TEST", "regAction": None, "regNote": None, "status": "A"}]
        result = meetings if source == "meetings" else actions
        if isinstance(result, Exception):
            raise result
        return result if result is not None else []
    monkeypatch.setattr(client, "get", get)
    return client


def test_risk_covers_both_window_boundaries_and_all_meeting_purposes(monkeypatch):
    meetings = [{"bm_symbol": "TEST", "bm_date": "18-Nov-2026", "bm_purpose": "Fund raising"}]
    actions = [{"symbol": "TEST", "exDate": "03-Dec-2026", "subject": "Dividend"},
               {"symbol": "TEST", "exDate": "04-Dec-2026", "subject": "Bonus"}]
    with _risk_client(monkeypatch, meetings, actions) as client:
        risk = client.risk("TEST", date(2026, 11, 18), 15)
    assert risk["Surveillance"] == "No indicator reported"
    assert risk["Events"] == "EVENT RISK"
    assert len(risk["event_rows"]) == 2


def test_missing_calendar_or_surveillance_never_means_clear(monkeypatch):
    with _risk_client(monkeypatch, meetings=nse.NSEError("Offline"), regulation=[]) as client:
        risk = client.risk("TEST", date(2026, 11, 18), 15)
    assert risk["Surveillance"] == risk["Events"] == "UNVERIFIED"
    assert len(risk["errors"]) == 2


def test_surveillance_flag_and_partial_event_coverage(monkeypatch):
    regulation = [{"symbol": "TEST", "regAction": "ASM", "regNote": None, "status": "A"}]
    meetings = [{"bm_symbol": "TEST", "bm_date": "19-Nov-2026", "bm_purpose": "Results"}]
    with _risk_client(monkeypatch, meetings, nse.NSEError("Offline"), regulation) as client:
        risk = client.risk("TEST", date(2026, 11, 18), 15)
    assert "AVOID" in risk["Surveillance"]
    assert "coverage incomplete" in risk["Events"]


@pytest.mark.parametrize("action,info", [
    ("Scrip PE is greater than 50 for prev. 4 trailing Qtrs.", True),
    ("Close to Close price mov. was greater than 25% in prev. 1 mth.", True),
    ("Long Term ASM Stage I", False),
    ("Some new NSE indicator", False),
])
def test_only_known_informational_flags_are_downgraded(monkeypatch, action, info):
    regulation = [{"symbol": "TEST", "regAction": action, "regNote": None, "status": "A"}]
    with _risk_client(monkeypatch, regulation=regulation) as client:
        risk = client.risk("TEST", date(2026, 11, 18), 15)
    assert (risk["Surveillance"] == "No indicator reported") is info
    assert (risk["Info flags"] == action) is info


def test_informational_flag_is_a_reason_but_does_not_exclude(monkeypatch):
    risk = {"Surveillance": "No indicator reported", "Events": "No scheduled events reported",
            "Info flags": "Scrip PE is greater than 50 for prev. 4 trailing Qtrs.", "event_rows": [], "errors": []}
    with _automated_client(monkeypatch, risk=risk) as client:
        row = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "PASSES FILTERS"
    assert "informational flag" in row["Reasons"] and "Scrip PE" in row["Reasons"]


def test_malformed_event_records_are_unverified(monkeypatch):
    with _risk_client(monkeypatch, meetings=[{"unexpected": "schema"}]) as client:
        risk = client.risk("TEST", date(2026, 11, 18), 15)
    assert risk["Events"] == "UNVERIFIED"


def test_auto_switches_to_browser_once_and_audits_transport(monkeypatch):
    with nse.NSEClient() as client:
        get = Mock(side_effect=requests.ConnectionError("blocked"))
        monkeypatch.setattr(client.session, "get", get)
        browser = Mock(return_value={"data": []})
        monkeypatch.setattr(client, "_browser_json", browser)
        client.get("/api/allIndices")
        client.get("/api/allIndices")
        assert get.call_count == 1
        assert browser.call_count == 2
        assert all(row["transport"] == "Playwright" for row in client.audit)


def test_api_only_does_not_launch_browser(monkeypatch):
    with nse.NSEClient("API only") as client:
        monkeypatch.setattr(client.session, "get", Mock(side_effect=requests.Timeout("offline")))
        with pytest.raises(nse.NSEError, match="API request failed"):
            client.get("/api/allIndices")
        assert client._worker is None


def test_equity_feed_resolves_official_index_codes_once_per_batch(monkeypatch):
    with nse.NSEClient() as client:
        get = Mock(side_effect=[
            {"data": {"Sectoral": {"NIFTY HEALTHCARE INDEX": "NIFTY HEALTHCARE"}}},
            {"data": {"data": [_equity()], "timestamp": "18-Nov-2026"}},
            {"data": {"data": [_equity()], "timestamp": "18-Nov-2026"}},
        ])
        monkeypatch.setattr(client, "get", get)
        client.equities("NIFTY HEALTHCARE INDEX")
        client.equities("NIFTY HEALTHCARE INDEX")
        assert get.call_count == 3
        assert get.call_args.args[1]["symbol"] == "NIFTY HEALTHCARE"


def test_symbol_validation_and_url_encoding(monkeypatch):
    assert nse.symbol_input(" m&m.ns ") == "M&M"
    for value in ("", "A/B", "A?symbol=B"):
        with pytest.raises(nse.NSEError):
            nse.symbol_input(value)
    with nse.NSEClient("API only") as client:
        response = Mock()
        response.json.return_value = []
        get = Mock(return_value=response)
        monkeypatch.setattr(client.session, "get", get)
        client.get("/api/test", {"symbol": "M&M"})
        assert "symbol=M%26M" in get.call_args.args[0]


def test_nse_ui_is_idle_until_requested_and_renders_full_workflow(monkeypatch):
    get = Mock(side_effect=AssertionError("Unexpected network request"))
    monkeypatch.setattr(nse.NSEClient, "get", get)
    app = AppTest.from_string("from nse_tab import render\nrender()").run()
    assert not app.exception
    assert app.header[0].value == "NSE automated swing scanner"
    assert any(b.label == "Run complete NSE analysis" for b in app.button)
    assert not app.checkbox
    assert not app.get("link_button")
    assert get.call_count == 0


def test_nse_ui_runs_all_steps_and_renders_chart_without_navigation(monkeypatch):
    client = _automated_client(monkeypatch)
    import nse_tab
    monkeypatch.setattr(nse_tab, "NSEClient", Mock(return_value=client))
    monkeypatch.setattr(nse_tab, "datetime", Mock(now=Mock(return_value=SCAN_NOW)))
    app = AppTest.from_string("from nse_tab import render\nrender()").run()
    app.number_input(key="nse_auto_account").set_value(100000.)
    app.number_input(key="nse_auto_cash").set_value(100000.)
    next(b for b in app.button if b.label == "Run complete NSE analysis").click().run()
    assert not app.exception
    scan = app.session_state["nse_automated_scan"]
    assert len(scan["results"]) == 1
    assert scan["results"].iloc[0]["Status"] == "PASSES FILTERS"
    assert app.dataframe[0].value.iloc[0]["Day %"] == 1
    assert app.dataframe[0].value.iloc[0]["Live check"] == "Within entry zone"
    assert any(m.label == "Live check" and m.value == "Within entry zone" for m in app.metric)
    assert "2R hit rate %" in app.dataframe[0].value.columns
    assert any(m.label == "NIFTY 50 trend" and m.value == "Uptrend" for m in app.metric)
    assert any(s.value == "How these rules did across all analyzed stocks" for s in app.subheader)
    app.selectbox(key="nse_top_n").set_value("Top 5").run()
    assert not app.exception and len(app.dataframe[0].value) == 1
    assert not any(s.value == "How this setup worked on this stock in the past year" for s in app.subheader)
    app.toggle(key="nse_passing_only").set_value(True).run()
    assert not app.exception and len(app.dataframe[0].value) == 1
    app.toggle(key="nse_all_columns").set_value(True).run()
    assert not app.exception
    assert client.history.call_count == client.risk.call_count == 1
    assert len(app.get("vega_lite_chart")) == 3
    assert not app.get("link_button")
    assert not app.checkbox
    app.run()
    assert client.history.call_count == 1


def test_execution_sizing_respects_exact_risk_and_cash_caps():
    plan = nse.execution_risk_plan(100000, 100000, 1, 100, 95, 110)
    assert plan["Quantity"] == 200
    assert plan["Planned risk"] == 1000
    assert plan["Account risk %"] == 1
    assert plan["Meets minimum R:R"]
    assert plan["Minimum 1:2 target"] == 110
    cash_capped = nse.execution_risk_plan(100000, 999, 2, 100, 95, 110)
    assert cash_capped["Quantity"] == 9
    assert cash_capped["Capital required"] == 900


def test_execution_rejects_sub_two_reward_risk_and_handles_zero_shares():
    plan = nse.execution_risk_plan(100000, 100000, 1, 100, 95, 109.99)
    assert not plan["Meets minimum R:R"]
    assert nse.execution_risk_plan(100, 100, 1, 100, 95, 110)["Quantity"] == 0
    assert nse.execution_risk_plan(100000, 0, 1, 100, 95, 110)["Quantity"] == 0


@pytest.mark.parametrize("changes", [
    {"account": 0}, {"cash": -1}, {"risk_pct": 0.99}, {"risk_pct": 2.01},
    {"stop": 100}, {"stop": 101}, {"stop": 0}, {"target": 99},
    {"entry": float("nan")}, {"account": float("inf")},
])
def test_execution_invalid_inputs_raise(changes):
    values = dict(account=100000, cash=100000, risk_pct=1, entry=100, stop=95, target=110)
    values.update(changes)
    with pytest.raises(nse.NSEError):
        nse.execution_risk_plan(**values)


def test_execution_decimal_boundary_does_not_oversize_or_understate_rr():
    plan = nse.execution_risk_plan(100, 100, 1, 1.1, 1, 1.3)
    assert plan["Quantity"] == 10
    assert plan["Meets minimum R:R"]
    assert plan["Planned risk"] == 1


def _chart_history():
    closes = [100 + i * 0.1 for i in range(69)] + [120.]
    return pd.DataFrame({
        "Date": pd.bdate_range(end="2026-11-17", periods=70),
        "Open": [x - 0.2 for x in closes], "Close": closes,
        "High": [x + 0.5 for x in closes], "Low": [x - 0.5 for x in closes],
        "Volume": [100.] * 69 + [400.], "Delivery %": [40.] * 69 + [60.],
    })


def _scan_history():
    """A liquid, orderly breakout that is not extended above EMA20, for full-scan tests."""
    frame = _chart_history()
    frame.loc[69, ["Open", "High", "Low", "Close"]] = [108.3, 109., 108., 108.5]
    frame["Volume"] *= 1e5
    return frame


def _nifty_history(periods=260, daily=0.0002):
    closes = [20000 * (1 + daily) ** i for i in range(periods)]
    return pd.DataFrame({
        "Date": pd.bdate_range(end="2026-11-17", periods=periods),
        "Open": closes, "High": [x * 1.002 for x in closes], "Low": [x * 0.998 for x in closes], "Close": closes,
    })


def _automated_client(monkeypatch, history=None, equities=None, risk=None, nifty=None, sector_trends=None):
    client = nse.NSEClient("API only")
    client.index_dates = {"previousDay": "17-Nov-2026"}
    sectors = nse.rank_sectors([{"key": "SECTORAL INDICES", "index": "NIFTY TEST",
                                "percentChange": 2, "perChange30d": 10}])
    monkeypatch.setattr(client, "indices", Mock(return_value=(sectors, "18-Nov-2026 15:30")))
    nifty = nifty if nifty is not None else _nifty_history()
    sector_trends = sector_trends or {}

    def index_history(index, *args, **kwargs):
        if index == nse.BENCHMARK:
            return nifty
        return _nifty_history(daily=-0.002) if sector_trends.get(index) == "down" else _nifty_history()

    monkeypatch.setattr(client, "index_history", Mock(side_effect=index_history))
    monkeypatch.setattr(client, "equities", Mock(return_value=(
        equities if equities is not None else [_equity(lastPrice=108.5, yearHigh=112)],
        "18-Nov-2026 15:30")))
    monkeypatch.setattr(client, "volume", Mock(return_value=([], "18-Nov-2026 15:30")))
    monkeypatch.setattr(client, "preopen", Mock(return_value=([], "18-Nov-2026 09:08")))
    monkeypatch.setattr(client, "history", Mock(return_value=history if history is not None else _scan_history()))
    monkeypatch.setattr(client, "split_factors", Mock(return_value=[]))
    monkeypatch.setattr(client, "risk", Mock(return_value=risk or {
        "Surveillance": "No indicator reported", "Events": "No scheduled events reported",
        "event_rows": [], "errors": [],
    }))
    return client


SCAN_NOW = datetime(2026, 11, 18, 16, tzinfo=nse.IST)


def test_chart_breakout_emas_delivery_and_plan_are_automatic():
    frame, summary = nse.chart_analysis(_chart_history())
    assert summary["Trend passed"]
    assert summary["Setup"] == "Breakout"
    assert summary["Volume passed"] and summary["Delivery passed"]
    assert summary["Stop"] < frame.iloc[-1]["Low"]
    assert summary["Target 2R"] == pytest.approx(summary["Entry"] + 2 * (summary["Entry"] - summary["Stop"]))
    assert nse.execution_risk_plan(100000, 100000, 1, summary["Entry"], summary["Stop"],
                                   summary["Target 2R"])["Meets minimum R:R"]
    assert frame.iloc[-1]["Resistance"] == pytest.approx(_chart_history().iloc[:-1]["High"].tail(20).max())
    # Earlier candles cannot depend on the final candle.
    earlier = nse.chart_analysis(_chart_history().iloc[:-1])[0]
    pd.testing.assert_series_equal(frame.iloc[:-1]["EMA20"], earlier["EMA20"])


def _pullback_history():
    frame = _chart_history()
    close = 109.
    ema20 = nse.ema(pd.concat([frame["Close"], pd.Series([close])], ignore_index=True), 20).iloc[-1]
    return pd.concat([frame, pd.DataFrame([{
        "Date": pd.Timestamp("2026-11-18"), "Open": close + 0.2, "Close": close,
        "High": close + 0.5, "Low": ema20, "Volume": 50., "Delivery %": 50.,
    }])], ignore_index=True)


def test_low_volume_pullback_uses_prior_accumulation_not_todays_breakout_volume():
    frame, summary = nse.chart_analysis(_pullback_history())
    assert summary["Trend passed"]
    assert summary["Setup"] == "20 EMA pullback"
    assert summary["Delivery passed"] and summary["Volume passed"]
    assert frame.iloc[-1]["1W volume x"] < 1
    assert summary["Stop"] < frame.tail(5)["Low"].min()


def test_pullback_after_unconfirmed_breakout_is_a_setup():
    frame = _pullback_history()
    frame.loc[69, "Delivery %"] = 40
    assert nse.chart_analysis(frame)[1]["Setup"] == "20 EMA pullback"


def test_pullback_without_prior_breakout_is_not_a_setup():
    frame = _pullback_history()
    frame.loc[69, "Open"] = 120.1
    _, summary = nse.chart_analysis(frame)
    assert summary["Setup"] == "None"
    assert summary["Entry"] is None


def _after_breakout(*bars):
    extra = pd.DataFrame(bars, columns=["Open", "High", "Low", "Close"])
    extra["Date"] = pd.bdate_range("2026-11-18", periods=len(extra))
    extra["Volume"], extra["Delivery %"] = 100., 40.
    return pd.concat([_chart_history(), extra], ignore_index=True)


def test_recent_breakout_that_holds_is_a_setup_with_latest_close_entry():
    frame, summary = nse.chart_analysis(_after_breakout((120.2, 121., 120., 120.5), (120.6, 121.5, 120.3, 121.)))
    assert summary["Setup"] == "Breakout" and summary["Signal date"] == "2026-11-17"
    assert summary["Volume passed"] and summary["Delivery passed"]
    assert summary["Entry"] == 121.
    assert summary["Stop"] == pytest.approx(119.38)  # breakout candle low 119.5 less 0.1%, floored
    assert "2026-11-17" in summary["Stop reference"]


def test_breakout_older_than_window_or_closing_below_its_low_is_not_a_setup():
    failed = _after_breakout((119.8, 120., 118.8, 119.))
    assert nse.chart_analysis(failed)[1]["Setup"] == "None"
    held = (120.2, 121., 120., 120.5)
    assert nse.chart_analysis(_after_breakout(*[held] * 4))[1]["Setup"] == "Breakout"
    assert nse.chart_analysis(_after_breakout(*[held] * 5))[1]["Setup"] == "None"


def test_breakout_reasons_separate_volume_from_delivery():
    frame = _chart_history()
    frame.loc[69, "Volume"] = 140.
    summary = nse.chart_analysis(frame)[1]
    assert not summary["Volume passed"] and summary["Delivery passed"]
    frame = _chart_history()
    frame.loc[69, "Delivery %"] = 45.
    summary = nse.chart_analysis(frame)[1]
    assert summary["Volume passed"] and not summary["Delivery passed"]


def test_one_and_a_half_times_volume_and_average_delivery_pass_by_default():
    frame = _chart_history()
    frame.loc[69, ["Volume", "Delivery %"]] = [150., 50.]
    summary = nse.chart_analysis(frame)[1]
    assert summary["Volume passed"] and summary["Delivery passed"]


@pytest.mark.parametrize("column,value", [("Volume", 300.), ("Low", 90.)])
def test_pullback_rejects_high_volume_or_deep_ema_violation(column, value):
    frame = _pullback_history()
    frame.loc[70, column] = value
    assert nse.chart_analysis(frame)[1]["Setup"] == "None"


def test_clean_breakout_rejects_bearish_candle():
    frame = _chart_history()
    frame.loc[69, "Open"] = 120.1
    assert nse.chart_analysis(frame)[1]["Setup"] == "None"


def test_falling_ema50_does_not_pass_trend():
    frame = _chart_history()
    frame["Close"] = [200 - i for i in range(69)] + [140.]
    frame["Open"] = frame["Close"] - 0.2
    frame["High"] = frame["Close"] + 0.5
    frame["Low"] = frame["Close"] - 0.5
    assert not nse.chart_analysis(frame)[1]["Trend passed"]


@pytest.mark.parametrize("mutation", [
    lambda df: df.head(50), lambda df: df.drop(columns="Low"),
    lambda df: df.assign(Volume=0), lambda df: df.assign(Close=float("nan")),
    lambda df: df.assign(High=1), lambda df: df.assign(**{"Delivery %": float("nan")}),
])
def test_incomplete_or_invalid_chart_data_never_confirms(mutation):
    with pytest.raises(nse.NSEError):
        nse.chart_analysis(mutation(_chart_history()))


def test_expected_completed_session_respects_18_ist_and_weekend_metadata():
    assert nse.expected_eod_session("18-Nov-2026 15:30", "17-Nov-2026", SCAN_NOW) == date(2026, 11, 17)
    assert nse.expected_eod_session("18-Nov-2026 15:30", "17-Nov-2026", SCAN_NOW.replace(hour=18)) == date(2026, 11, 18)
    monday = datetime(2026, 11, 16, 10, tzinfo=nse.IST)
    assert nse.expected_eod_session("16-Nov-2026", "13-Nov-2026", monday) == date(2026, 11, 13)
    with pytest.raises(nse.NSEError):
        nse.expected_eod_session("18-Nov-2026", None, SCAN_NOW)


def test_complete_scan_computes_missing_top25_volume_and_sizes_trade(monkeypatch):
    with _automated_client(monkeypatch) as client:
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    row = scan["results"].iloc[0]
    assert row["Status"] == "PASSES FILTERS"
    assert row["1W volume x"] == row["2W volume x"] == 4
    assert row["Quantity"] > 0
    assert row["Planned risk"] <= 1000
    assert scan["details"]["TEST"]["history"].shape[0] == 70


def test_scan_fetches_older_history_for_ema_warmup_and_keeps_red_pullback_candidates(monkeypatch):
    with _automated_client(monkeypatch, equities=[_equity(lastPrice=108.5, yearHigh=112, pChange=-1)]) as client:
        scan = nse.run_automated_scan(client, now=SCAN_NOW)
    assert scan["analyzed_count"] == 1
    assert (SCAN_NOW.date() - client.history.call_args.args[1]).days >= 365
    assert scan["results"].iloc[0]["Status"] == "FILTERS PASS / NO SIZE"
    assert scan["results"].iloc[0]["Day %"] == -1


@pytest.mark.parametrize("change,expected", [(2.75, 2.75), (0, 0), ("-", None)])
def test_scan_preserves_daily_quote_change_in_results_and_details(monkeypatch, change, expected):
    with _automated_client(monkeypatch, equities=[_equity(lastPrice=108.5, yearHigh=112, pChange=change)]) as client:
        scan = nse.run_automated_scan(client, now=SCAN_NOW)
    actual = scan["results"].iloc[0]["Day %"]
    detail = scan["details"]["TEST"]["summary"]["Day %"]
    if expected is None:
        assert pd.isna(actual) and pd.isna(detail)
    else:
        assert actual == detail == expected


@pytest.mark.parametrize("price,expected_gap,expected_check", [
    (100, 0, "Within entry zone"), (103, 3, "Within entry zone"),
    (103.5, 3.5, "Extended >3% above entry"), (95, -5, "Below stop - setup invalidated"),
    (94, -6, "Below stop - setup invalidated"), (float("nan"), None, "Live quote unavailable"),
])
def test_live_entry_check_flags_invalidated_and_extended_quotes(price, expected_gap, expected_check):
    gap, check = nse.live_entry_check(price, 100, 95)
    assert check == expected_check
    assert gap == (None if expected_gap is None else pytest.approx(expected_gap))


def test_live_entry_check_without_plan():
    assert nse.live_entry_check(100, None, None) == (None, "No trade plan")


def test_long_hold_widens_stop_to_atr_and_adds_stretch_target():
    frame, short = nse.chart_analysis(_chart_history())
    _, long = nse.chart_analysis(_chart_history(), holding_days=30)
    assert short["Target 3R"] is None and short["Hold mode"] == "Short swing"
    assert long["Hold mode"] == "Up to 30-day hold" and long["Weekly trend passed"]
    assert long["Stop"] <= long["Entry"] - 2 * long["ATR14"]
    assert long["Stop"] < short["Stop"]
    assert "ATR14" in long["Stop reference"]
    assert long["Target 3R"] == pytest.approx(long["Entry"] + 3 * (long["Entry"] - long["Stop"]), abs=0.01)
    assert "day 30" in long["Exit plan"]


def test_long_hold_keeps_structure_stop_when_it_is_already_wider():
    frame = _chart_history()
    frame.loc[69, "Low"] = 110.
    _, summary = nse.chart_analysis(frame, holding_days=30)
    assert summary["Stop reference"] == "Breakout candle low (2026-11-17)"


def test_falling_weekly_trend_fails_long_hold():
    frame = _chart_history()
    frame["Close"] = [200 - i for i in range(69)] + [140.]
    frame["Open"] = frame["Close"] - 0.2
    frame["High"] = frame["Close"] + 0.5
    frame["Low"] = frame["Close"] - 0.5
    assert not nse.chart_analysis(frame, holding_days=30)[1]["Weekly trend passed"]


def test_scan_long_hold_requires_weekly_trend_and_checks_30_day_events(monkeypatch):
    frame = _chart_history()
    frame["Close"] = [200 - i for i in range(69)] + [140.]
    frame["Open"] = frame["Close"] - 0.2
    frame["High"] = frame["Close"] + 0.5
    frame["Low"] = frame["Close"] - 0.5
    frame["Volume"] *= 1e5
    with _automated_client(monkeypatch, history=frame) as client:
        long = nse.run_automated_scan(client, holding_days=30, now=SCAN_NOW)["results"].iloc[0]
        assert client.risk.call_args.args[2] == 30
        short = nse.run_automated_scan(client, holding_days=15, now=SCAN_NOW)["results"].iloc[0]
    assert long["Status"] == short["Status"] == "WATCH"
    assert "10-week EMA" in long["Reasons"]
    assert "10-week EMA" not in short["Reasons"]


def test_scan_long_hold_passes_with_rising_weekly_trend(monkeypatch):
    with _automated_client(monkeypatch) as client:
        row = nse.run_automated_scan(client, account=100000, cash=100000, holding_days=30,
                                     now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "PASSES FILTERS"
    assert row["Target 3R"] > row["Target 2R"] > row["Entry"] > row["Stop"]
    assert {"Past signals", "2R hit rate %", "Avg R"} <= set(row.index)
    assert row["Past signals"] >= 0


FLAT = (100., 100.5, 99.5, 100.2)
SIGNAL = (99., 100.5, 99., 100.)  # stop 98.90, 2R target 102.20, risk 1.10


def _replay_frame(bars, signal_days=(0,), weekly=True):
    frame = pd.DataFrame(bars, columns=["Open", "High", "Low", "Close"])
    frame.insert(0, "Date", pd.bdate_range("2026-01-05", periods=len(frame)))
    flags = [i in signal_days for i in range(len(frame))]
    frame["Trend aligned"] = frame["Clean breakout"] = frame["Delivery breakout"] = flags
    frame["Breakout confirmed"] = flags
    frame["Breakout age"] = [0. if flag else float("nan") for flag in flags]
    frame["Breakout low"] = frame["Low"]
    frame["Low-volume pullback"] = False
    frame["Weekly trend"] = weekly
    frame["ATR14"] = 1.
    return frame


@pytest.mark.parametrize("next_bar,outcome,r,target", [
    ((100., 102.5, 99.5, 102.), "Hit 2R", 2., 102.2),
    ((100., 101., 98.5, 99.), "Stopped", -1., 102.2),
    ((100., 103., 98., 100.), "Stopped", -1., 102.2),  # both levels on one candle: conservative
    # A gap up within the chase limit fills at the open and recalculates the 2R target from the fill.
    ((102., 108.5, 101.5, 108.), "Hit 2R", 2., 108.2),
])
def test_hit_rate_replay_outcomes(next_bar, outcome, r, target):
    trades, stats = nse.historical_hit_rate(_replay_frame([SIGNAL, next_bar] + [FLAT] * 15),
                                            cost_pct=0, slippage_pct=0)
    assert trades["Outcome"].tolist() == [outcome]
    assert trades.iloc[0]["Entry"] == next_bar[0] and trades.iloc[0]["Entry date"] == "2026-01-06"
    assert trades.iloc[0]["Target 2R"] == pytest.approx(target)
    assert trades.iloc[0]["R"] == pytest.approx(r)
    assert stats["Past signals"] == 1
    assert stats["2R hit rate %"] == (100. if outcome == "Hit 2R" else 0.)


@pytest.mark.parametrize("next_bar", [(97., 97.5, 96., 97.), (103.5, 104., 103., 103.5)])
def test_hit_rate_skips_gaps_below_stop_or_beyond_chase_limit(next_bar):
    trades, stats = nse.historical_hit_rate(_replay_frame([SIGNAL, next_bar] + [FLAT] * 15))
    assert trades.empty
    assert stats["Skipped signals"] == 1 and stats["Past signals"] == 0


def test_hit_rate_r_is_after_costs_and_slippage():
    bars = [SIGNAL, (100., 102.5, 99.5, 102.)] + [FLAT] * 15
    trades, _ = nse.historical_hit_rate(_replay_frame(bars), cost_pct=0.25, slippage_pct=0.05)
    expected = (102.2 * 0.9995 - 100 * 1.0005 - 100 * 0.0025) / 1.1
    assert trades.iloc[0]["R"] == pytest.approx(expected)
    assert trades.iloc[0]["R"] < 2


def test_hit_rate_time_exit_uses_last_close_in_calendar_window():
    trades, stats = nse.historical_hit_rate(_replay_frame([SIGNAL] + [FLAT] * 15), holding_days=15,
                                            cost_pct=0, slippage_pct=0)
    trade = trades.iloc[0]
    assert trade["Outcome"] == "Time exit"
    assert trade["Exit date"] == "2026-01-21" and trade["Days held"] == 15
    assert trade["R"] == pytest.approx(0.2 / 1.1)
    assert stats["2R hit rate %"] == 0


def test_hit_rate_excludes_unfinished_trades_and_the_current_candle():
    trades, stats = nse.historical_hit_rate(_replay_frame([SIGNAL] + [FLAT] * 3 + [SIGNAL], signal_days=(0, 4)))
    assert trades["Outcome"].tolist() == ["Still open"]
    assert stats == {"Past signals": 0, "2R hit rate %": None, "Avg R": None, "Skipped signals": 0}


def test_hit_rate_requires_market_rs_extension_and_liquidity_when_present():
    bars = [SIGNAL, (100., 102.5, 99.5, 102.)] + [FLAT] * 15
    for column in ("Market uptrend", "RS passed", "Not extended", "Liquid"):
        frame = _replay_frame(bars)
        frame[column] = False
        assert nse.historical_hit_rate(frame)[0].empty, column
        frame[column] = True
        assert len(nse.historical_hit_rate(frame)[0]) == 1, column


def test_hit_rate_takes_one_trade_at_a_time():
    bars = [SIGNAL, SIGNAL, (100., 102.5, 99.5, 102.)] + [FLAT] * 15
    trades, _ = nse.historical_hit_rate(_replay_frame(bars, signal_days=(0, 1)))
    assert len(trades) == 1 and trades.iloc[0]["Signal date"] == "2026-01-05"


def test_hit_rate_long_hold_requires_weekly_trend_and_uses_atr_stop():
    bars = [SIGNAL] + [FLAT] * 25
    assert nse.historical_hit_rate(_replay_frame(bars, weekly=False), holding_days=30)[0].empty
    trades, _ = nse.historical_hit_rate(_replay_frame(bars), holding_days=30)
    assert trades.iloc[0]["Stop"] == 97.90


def test_scan_flags_live_quote_below_stop_without_changing_rule_status(monkeypatch):
    with _automated_client(monkeypatch, equities=[_equity(lastPrice=107, yearHigh=110)]) as client:
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    row = scan["results"].iloc[0]
    assert row["Status"] == "PASSES FILTERS"
    assert row["Live check"] == "Below stop - setup invalidated"
    assert row["Live vs entry %"] == pytest.approx((107 - row["Entry"]) / row["Entry"] * 100)


def test_scan_incomplete_history_and_unavailable_risk_are_unverified(monkeypatch):
    risk = {"Surveillance": "UNVERIFIED", "Events": "UNVERIFIED", "event_rows": [], "errors": ["Offline"]}
    with _automated_client(monkeypatch, history=_chart_history().head(50), risk=risk) as client:
        scan = nse.run_automated_scan(client, now=SCAN_NOW)
    assert scan["results"].iloc[0]["Status"] == "UNVERIFIED"
    assert "Offline" in scan["results"].iloc[0]["Reasons"]
    assert client.risk.call_count == 1


def test_scan_stale_history_never_passes(monkeypatch):
    with _automated_client(monkeypatch, history=_chart_history().iloc[:-1]) as client:
        scan = nse.run_automated_scan(client, now=SCAN_NOW)
    assert scan["results"].iloc[0]["Status"] == "UNVERIFIED"
    assert "expected completed session" in scan["results"].iloc[0]["Reasons"]


def test_scan_blocks_events_even_when_chart_passes(monkeypatch):
    risk = {"Surveillance": "No indicator reported", "Events": "EVENT RISK", "event_rows": [], "errors": []}
    with _automated_client(monkeypatch, risk=risk) as client:
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    assert scan["results"].iloc[0]["Status"] == "EXCLUDED"


def test_scan_reports_limit_and_does_not_claim_unprocessed_stocks_pass(monkeypatch):
    equities = [_equity(sym, lastPrice=108.5, yearHigh=112) for sym in ("FIRST", "SECOND")]
    with _automated_client(monkeypatch, equities=equities) as client:
        scan = nse.run_automated_scan(client, max_stocks=1, now=SCAN_NOW)
    assert scan["eligible_count"] == 2
    assert scan["analyzed_count"] == scan["deferred_count"] == 1
    assert any("not analyzed" in warning for warning in scan["warnings"])


def test_scan_optional_feeds_fail_explicitly_but_history_can_confirm(monkeypatch):
    with _automated_client(monkeypatch) as client:
        client.volume.side_effect = nse.NSEError("volume offline")
        client.preopen.side_effect = nse.NSEError("preopen offline")
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    assert sum("offline" in warning for warning in scan["warnings"]) == 2
    assert scan["results"].iloc[0]["Status"] == "PASSES FILTERS"


def test_nifty500_scope_and_no_positive_sector_behavior(monkeypatch):
    with _automated_client(monkeypatch) as client:
        sectors = client.indices.return_value[0].copy()
        sectors["Day %"] = -1
        client.indices.return_value = (sectors, "18-Nov-2026 15:30")
        scan = nse.run_automated_scan(client, now=SCAN_NOW)
        assert not scan["selected"] and scan["results"].empty
        client.history.assert_not_called()
        scan = nse.run_automated_scan(client, scope="NIFTY 500", now=SCAN_NOW)
        assert scan["selected"] == ["NIFTY 500"]
        client.equities.assert_called_once_with("NIFTY 500")


def _multi_sector_client(monkeypatch):
    client = _automated_client(monkeypatch)
    rows = [{"key": "SECTORAL INDICES", "index": f"NIFTY S{i}", "percentChange": 6 - i, "perChange30d": 10 - i}
            for i in range(6)]
    rows.append({"key": "SECTORAL INDICES", "index": "NIFTY WEAK", "percentChange": -1, "perChange30d": -2})
    client.indices.return_value = (nse.rank_sectors(rows), "18-Nov-2026 15:30")
    return client


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5])
def test_leading_sectors_scans_requested_count(monkeypatch, count):
    with _multi_sector_client(monkeypatch) as client:
        scan = nse.run_automated_scan(client, sector_count=count, now=SCAN_NOW)
    assert scan["selected"] == [f"NIFTY S{i}" for i in range(count)]


def test_chosen_sectors_scans_picks_and_warns_on_weak_or_unknown(monkeypatch):
    with _multi_sector_client(monkeypatch) as client:
        scan = nse.run_automated_scan(client, scope="Chosen sectors",
                                      chosen_sectors=["NIFTY S4", "NIFTY WEAK", "NIFTY GHOST", "NIFTY S4"],
                                      now=SCAN_NOW)
    assert scan["selected"] == ["NIFTY S4", "NIFTY WEAK"]
    assert [c.args[0] for c in client.equities.call_args_list] == ["NIFTY S4", "NIFTY WEAK"]
    assert any("NIFTY GHOST" in w for w in scan["warnings"])
    assert any("NIFTY WEAK" in w and "30-day" in w for w in scan["warnings"])
    assert not any("NIFTY S4" in w for w in scan["warnings"])


def test_dashboard_scope_switches_sector_control(monkeypatch):
    app = AppTest.from_string("from nse_tab import render\nrender()").run()
    assert [s.label for s in app.selectbox if s.label == "Strongest sectors"]
    assert list(app.selectbox(key="nse_auto_sector_count").options) == ["3", "1", "2", "4", "5"]
    app.radio(key="nse_auto_scope").set_value("Chosen sectors").run()
    assert not [s for s in app.selectbox if s.label == "Strongest sectors"]
    assert app.multiselect(key="nse_auto_sectors").label == "Sectors to scan"
    app.radio(key="nse_auto_scope").set_value("NIFTY 500").run()
    assert not app.multiselect and not [s for s in app.selectbox if s.label == "Strongest sectors"]


def test_marketwide_event_feeds_loaded_only_once_for_multiple_symbols(monkeypatch):
    with _risk_client(monkeypatch) as client:
        original = client.get
        get = Mock(side_effect=original)
        monkeypatch.setattr(client, "get", get)
        client.risk("TEST", date(2026, 11, 18), 15)
        client.risk("SECOND", date(2026, 11, 18), 15)
        # Two individual surveillance requests, one request per calendar feed.
        assert get.call_count == 4


def test_background_playwright_never_opens_visible_browser(monkeypatch):
    import playwright.sync_api
    launcher = Mock()
    runtime = launcher.start.return_value
    browser = runtime.chromium.launch.return_value
    page = browser.new_context.return_value.new_page.return_value
    page.evaluate.return_value = {"payload": {"data": []}}
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", Mock(return_value=launcher))
    with nse.NSEClient("Playwright") as client:
        assert client.get("/api/allIndices") == {"data": []}
    runtime.chromium.launch.assert_called_once_with(headless=True)
    browser.close.assert_called_once()
    runtime.stop.assert_called_once()


def test_single_stock_history_failure_does_not_hide_other_stock_results(monkeypatch):
    equities = [_equity(sym, lastPrice=108.5, yearHigh=112) for sym in ("FIRST", "SECOND")]
    with _automated_client(monkeypatch, equities=equities) as client:
        client.history.side_effect = [nse.NSEError("History offline"), _scan_history()]
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    assert sorted(scan["results"]["Status"]) == ["PASSES FILTERS", "UNVERIFIED"]
    assert client.risk.call_count == 2
    assert scan["analyzed_count"] == 2


@pytest.mark.parametrize("changes", [
    {"max_distance": 1}, {"min_volume": 1}, {"threshold": 0},
    {"uplift": 0.99}, {"uplift": float("nan")}, {"holding_days": 91}, {"min_volume": 1.4},
    {"sector_count": 0}, {"sector_count": 6}, {"scope": "Everything"},
    {"scope": "Chosen sectors"}, {"scope": "Chosen sectors", "chosen_sectors": [f"S{i}" for i in range(7)]},
])
def test_automated_scan_rejects_invalid_settings_before_fetch(monkeypatch, changes):
    with _automated_client(monkeypatch) as client:
        with pytest.raises(nse.NSEError):
            nse.run_automated_scan(client, now=SCAN_NOW, **changes)
        client.indices.assert_not_called()


def test_failed_rerun_clears_previous_dashboard_results(monkeypatch):
    import nse_tab
    client = _automated_client(monkeypatch)
    monkeypatch.setattr(nse_tab, "NSEClient", Mock(return_value=client))
    monkeypatch.setattr(nse_tab, "datetime", Mock(now=Mock(return_value=SCAN_NOW)))
    app = AppTest.from_string("from nse_tab import render\nrender()").run()
    next(b for b in app.button if b.label == "Run complete NSE analysis").click().run()
    assert "nse_automated_scan" in app.session_state
    client.indices.side_effect = nse.NSEError("NSE blocked")
    next(b for b in app.button if b.label == "Run complete NSE analysis").click().run()
    assert not app.exception
    assert "nse_automated_scan" not in app.session_state
    assert any("NSE blocked" in error.value for error in app.error)


def test_chart_reports_stretch_liquidity_and_relative_strength():
    bench = nse.market_trend(_nifty_history())
    _, summary = nse.chart_analysis(_scan_history(), benchmark=bench, min_turnover_cr=10)
    assert summary["Extension passed"] and summary["Stretch (ATR)"] <= nse.MAX_STRETCH_ATR
    assert summary["Liquidity passed"] and summary["Avg value (₹ cr)"] > 10
    assert summary["Market passed"] and summary["RS passed"]
    assert summary["RS 3M %"] > 0 and summary["RS 6M %"] is None  # only 70 sessions of stock history
    _, jumped = nse.chart_analysis(_chart_history(), min_turnover_cr=10)
    assert not jumped["Extension passed"] and jumped["Stretch (ATR)"] > 3
    assert not jumped["Liquidity passed"]
    assert jumped["Market passed"] is None and jumped["RS passed"] is None
    assert jumped["Setup"] == "Breakout"  # new checks never change the chart setup itself


def test_market_trend_requires_close_above_rising_emas_and_200_sessions():
    assert nse.market_trend(_nifty_history()).iloc[-1]["Market uptrend"]
    assert not nse.market_trend(_nifty_history(daily=-0.001)).iloc[-1]["Market uptrend"]
    with pytest.raises(nse.NSEError):
        nse.market_trend(_nifty_history(periods=150))


def test_index_history_is_fetched_in_chunks_and_normalized(monkeypatch):
    client = nse.NSEClient("API only")
    row = lambda day, close: {"EOD_INDEX_NAME": "NIFTY 50", "EOD_OPEN_INDEX_VAL": close,
                              "EOD_HIGH_INDEX_VAL": close + 1, "EOD_LOW_INDEX_VAL": close - 1,
                              "EOD_CLOSE_INDEX_VAL": close, "EOD_TIMESTAMP": day}
    get = Mock(side_effect=[{"data": [row("02-JAN-2026", 100), row("01-JAN-2026", 99)]},
                            {"data": [row("02-JAN-2026", 100), row("02-APR-2026", 101)]}])
    monkeypatch.setattr(client, "get", get)
    frame = client.index_history("NIFTY 50", date(2026, 1, 1), date(2026, 4, 30))
    assert get.call_count == 2
    assert get.call_args_list[0].args[1] == {"indexType": "NIFTY 50", "from": "01-01-2026", "to": "31-03-2026"}
    assert frame["Close"].tolist() == [99, 100, 101]
    assert frame["Date"].is_monotonic_increasing
    get.side_effect = [{"error": True, "showMessage": "Please select date range not more than 365 days."}]
    with pytest.raises(nse.NSEError, match="365"):
        client.index_history("NIFTY 50", date(2026, 1, 1), date(2026, 1, 31))
    with pytest.raises(nse.NSEError):
        nse.normalize_index_history([row("02-JAN-2026", 100) | {"EOD_INDEX_NAME": "NIFTY BANK"}], "NIFTY 50")
    with pytest.raises(nse.NSEError):
        nse.normalize_index_history([], "NIFTY 50")


def test_market_breadth_is_informational_and_tolerates_missing_data():
    rows = [{"index": "NIFTY 500", "advances": "276", "declines": "223", "unchanged": "1"}]
    breadth = nse.market_breadth(rows)
    assert breadth["Advances"] == 276 and breadth["Total"] == 500
    assert breadth["Advancing %"] == pytest.approx(55.2)
    assert nse.market_breadth([]) is None
    assert nse.market_breadth([{"index": "NIFTY 500", "advances": "-"}]) is None


def test_expected_r_shrinks_small_samples_toward_universe():
    assert nse.expected_r(2.0, 1, 0.5) == pytest.approx((2 + nse.PRIOR_TRADES * 0.5) / (1 + nse.PRIOR_TRADES))
    assert nse.expected_r(None, 0, 0.4) == 0.4
    assert nse.expected_r(1.0, 3, None) is None


def test_pooled_backtest_splits_recent_and_earlier_closed_trades():
    table = lambda *rows: pd.DataFrame(rows, columns=["Outcome", "R", "Exit date"])
    pooled = nse.pooled_backtest({
        "A": table(("Hit 2R", 2.0, "2026-11-01"), ("Stopped", -1.0, "2026-03-01")),
        "B": table(("Still open", None, None), ("Time exit", 0.5, "2026-10-20")),
        "C": table(),
    }, date(2026, 11, 18))
    assert pooled["Trades"] == 3 and pooled["Stocks"] == 2
    assert pooled["2R hit rate %"] == pytest.approx(100 / 3)
    assert pooled["Avg R"] == pytest.approx(0.5)
    assert pooled["Recent trades"] == 2 and pooled["Recent avg R"] == pytest.approx(1.25)
    assert pooled["Earlier trades"] == 1 and pooled["Earlier avg R"] == -1.0
    empty = nse.pooled_backtest({}, date(2026, 11, 18))
    assert empty["Trades"] == 0 and empty["Avg R"] is None


def test_scan_reports_market_and_universe_and_expected_r(monkeypatch):
    with _automated_client(monkeypatch) as client:
        client.breadth = {"Advances": 300}
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    assert scan["market"]["Uptrend"] and scan["market"]["Date"] == "2026-11-17"
    assert scan["breadth"] == {"Advances": 300}
    assert scan["universe"]["Trades"] >= 0
    assert (SCAN_NOW.date() - client.index_history.call_args.args[1]).days == nse.BENCHMARK_DAYS
    row = scan["results"].iloc[0]
    assert {"Expected R", "RS 3M %", "Stretch (ATR)", "Avg value (₹ cr)", "Skipped signals"} <= set(row.index)
    assert pd.isna(row["Expected R"])  # a single stock can't supply the 10 pooled trades needed
    assert any("Expected R needs" in warning for warning in scan["warnings"])


def test_scan_downtrend_market_turns_setups_into_watch(monkeypatch):
    with _automated_client(monkeypatch, nifty=_nifty_history(daily=-0.001)) as client:
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    row = scan["results"].iloc[0]
    assert row["Status"] == "WATCH" and "not in an uptrend" in row["Reasons"]
    assert any("not in an uptrend" in warning for warning in scan["warnings"])


def test_scan_without_market_data_is_unverified(monkeypatch):
    with _automated_client(monkeypatch) as client:
        client.index_history.side_effect = nse.NSEError("index offline")
        scan = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)
    assert scan["results"].iloc[0]["Status"] == "UNVERIFIED"
    assert "index offline" in scan["results"].iloc[0]["Reasons"]
    with _automated_client(monkeypatch, nifty=_nifty_history().iloc[:-1]) as client:
        scan = nse.run_automated_scan(client, now=SCAN_NOW)
    assert scan["results"].iloc[0]["Status"] == "UNVERIFIED"


def test_scan_underperformer_is_watch(monkeypatch):
    with _automated_client(monkeypatch, nifty=_nifty_history(daily=0.004)) as client:
        row = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "WATCH" and "Not outperforming" in row["Reasons"]


def test_scan_thinly_traded_is_excluded_and_extended_is_watch(monkeypatch):
    with _automated_client(monkeypatch) as client:
        row = nse.run_automated_scan(client, min_turnover_cr=500, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "EXCLUDED" and "Thinly traded" in row["Reasons"]
    with _automated_client(monkeypatch) as client:
        row = nse.run_automated_scan(client, min_turnover_cr=0, max_stretch_atr=1, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "WATCH" and "ATR above EMA20" in row["Reasons"]


@pytest.mark.parametrize("changes", [{"min_turnover_cr": -1}, {"max_stretch_atr": 0.5},
                                     {"max_stretch_atr": float("nan")}])
def test_scan_rejects_invalid_new_settings(monkeypatch, changes):
    with _automated_client(monkeypatch) as client:
        with pytest.raises(nse.NSEError):
            nse.run_automated_scan(client, now=SCAN_NOW, **changes)
        client.indices.assert_not_called()


def test_symbol_scan_applies_swing_rules_to_given_list(monkeypatch):
    with _automated_client(monkeypatch) as client:
        scan = nse.run_symbol_scan(client, {"TEST": 108.5}, holding_days=20, account=100000,
                                   cash=100000, source="F&O scan", now=SCAN_NOW)
        assert client.risk.call_args.args[2] == 20
    row = scan["results"].iloc[0]
    assert scan["analyzed_count"] == 1 and scan["selected"] == ["F&O scan"]
    assert row["Symbol"] == "TEST" and row["Status"] == "PASSES FILTERS"
    assert row["Latest quote"] == 108.5
    assert row["Target 3R"] > row["Target 2R"] > row["Entry"] > row["Stop"]
    assert scan["market"] is not None


@pytest.mark.parametrize("symbols,changes", [([], {}), ([f"S{i}" for i in range(101)], {}),
                                             (["TEST"], {"holding_days": 91}),
                                             (["TEST"], {"max_stretch_atr": 0.5})])
def test_symbol_scan_rejects_invalid_input_before_fetch(monkeypatch, symbols, changes):
    with _automated_client(monkeypatch) as client:
        with pytest.raises(nse.NSEError):
            nse.run_symbol_scan(client, symbols, now=SCAN_NOW, **changes)
        client.indices.assert_not_called()


def test_fno_swing_section_uses_bull_rows_from_section_3(monkeypatch, tmp_path):
    import fno_tab
    monkeypatch.setattr(fno_tab, "SCAN_CSV", tmp_path / "missing.csv")
    fno_tab.st.session_state["fno_scan_res"] = pd.DataFrame(
        {"symbol": ["AAA", "BBB", "AAA"], "direction": ["BULL", "BEAR", "BULL"], "close": [10.0, 20.0, 10.0]})
    try:
        assert fno_tab._scan_bull_symbols() == {"AAA": 10.0}
        del fno_tab.st.session_state["fno_scan_res"]
        assert fno_tab._scan_bull_symbols() == {}
    finally:
        fno_tab.st.session_state.pop("fno_scan_res", None)


def test_stock_history_is_fetched_in_chunks_because_nse_truncates_long_ranges(monkeypatch):
    client = nse.NSEClient("API only")
    row = lambda day, close: {"CH_SYMBOL": "TEST", "CH_SERIES": "EQ", "mTIMESTAMP": day,
                              "CH_OPENING_PRICE": close, "CH_TRADE_HIGH_PRICE": close + 1,
                              "CH_TRADE_LOW_PRICE": close - 1, "CH_CLOSING_PRICE": close,
                              "CH_TOT_TRADED_QTY": 1000, "COP_DELIV_QTY": 500, "COP_DELIV_PERC": 50}
    get = Mock(side_effect=[{"data": [row("02-Jan-2026", 100)]}, {"data": []},
                            {"data": [row("02-Apr-2026", 101), row("02-Jan-2026", 100)]}])
    monkeypatch.setattr(client, "get", get)
    frame = client.history("TEST", date(2026, 1, 1), date(2026, 7, 29))
    assert get.call_count == 3
    assert [c.args[1]["from"] for c in get.call_args_list] == ["01-01-2026", "01-04-2026", "30-06-2026"]
    assert frame["Close"].tolist() == [100, 101]
    get.side_effect = [{"data": []}]
    with pytest.raises(nse.NSEError):
        client.history("TEST", date(2026, 1, 1), date(2026, 1, 31))


def test_scan_accepts_90_day_hold_and_checks_events_over_it(monkeypatch):
    with _automated_client(monkeypatch) as client:
        row = nse.run_automated_scan(client, holding_days=90, now=SCAN_NOW)["results"].iloc[0]
        assert client.risk.call_args.args[2] == 90
    assert row["Hold mode"] == "Up to 90-day hold"


def test_thematic_defence_index_is_ranked_and_choosable():
    rows = [{"key": "THEMATIC INDICES", "index": "NIFTY INDIA DEFENCE", "percentChange": 3, "perChange30d": 5},
            {"key": "THEMATIC INDICES", "index": "NIFTY RANDOM THEME", "percentChange": 9, "perChange30d": 9},
            {"key": "SECTORAL INDICES", "index": "NIFTY IT", "percentChange": 1, "perChange30d": 1}]
    assert list(nse.rank_sectors(rows)["Index"]) == ["NIFTY INDIA DEFENCE", "NIFTY IT"]
    assert "NIFTY INDIA DEFENCE" in nse.SECTOR_CHOICES


def test_index_history_accepts_nse_short_name_only_when_given():
    rows = [{**{k: "1,000" for k in nse.INDEX_HISTORY_COLUMNS}, "EOD_TIMESTAMP": "27-NOV-2026",
             "EOD_INDEX_NAME": "NIFTY IND DEFENCE"}]
    with pytest.raises(nse.NSEError):
        nse.normalize_index_history(rows, "NIFTY INDIA DEFENCE")
    assert len(nse.normalize_index_history(rows, "NIFTY INDIA DEFENCE", "NIFTY IND DEFENCE")) == 1


def test_leading_sectors_skip_indices_below_their_averages(monkeypatch):
    with _multi_sector_client(monkeypatch) as client:
        client.index_history.side_effect = lambda index, *a, **k: (
            _nifty_history(daily=-0.002) if index == "NIFTY S0" else _nifty_history())
        scan = nse.run_automated_scan(client, sector_count=2, now=SCAN_NOW)
    assert scan["selected"] == ["NIFTY S1", "NIFTY S2"]
    assert any("NIFTY S0" in w and "20/50-day" in w for w in scan["warnings"])


def test_sector_uptrend_uses_live_value_for_today():
    client = Mock()
    client.index_history.return_value = _nifty_history(daily=-0.002)
    client.index_symbols = {"NIFTY IND": "NIFTY IND SHORT"}
    client.index_last = {"NIFTY IND": 99999}
    assert nse.sector_uptrend(client, "NIFTY IND", date(2026, 11, 18)) is True
    assert client.index_history.call_args.args[3] == "NIFTY IND SHORT"
    client.index_last = {}
    assert nse.sector_uptrend(client, "NIFTY IND", date(2026, 11, 18)) is False


def test_chosen_sector_in_downtrend_is_scanned_with_warning(monkeypatch):
    with _multi_sector_client(monkeypatch) as client:
        client.index_history.side_effect = lambda index, *a, **k: (
            _nifty_history(daily=-0.002) if index == "NIFTY S1" else _nifty_history())
        scan = nse.run_automated_scan(client, scope="Chosen sectors", chosen_sectors=["NIFTY S1"], now=SCAN_NOW)
    assert scan["selected"] == ["NIFTY S1"]
    assert any("NIFTY S1" in w and "not in an uptrend" in w for w in scan["warnings"])

# --- Scanner hardening: parity, sizing, splits, events, forward log ---------------------------


def test_sector_ranking_weights_the_30_day_trend_over_one_day():
    rows = [{"key": "SECTORAL INDICES", "index": "SPIKE", "percentChange": 5, "perChange30d": 1},
            {"key": "SECTORAL INDICES", "index": "TREND", "percentChange": 1, "perChange30d": 5}]
    assert nse.rank_sectors(rows)["Index"].tolist() == ["TREND", "SPIKE"]


@pytest.mark.parametrize("atr14,expected_stop", [(1.0, 98.90), (4.0, 97.90)])
def test_stop_is_never_tighter_than_minimum_distance(atr14, expected_stop):
    entry, stop, target, _, basis = nse._trade_levels(100., 99.8, atr14, False, "Breakout candle low (x)")
    assert stop == pytest.approx(expected_stop)
    assert target == pytest.approx(entry + 2 * (entry - stop), abs=0.01)
    assert "Minimum stop distance" in basis
    assert nse._trade_levels(100., 97., 1.0, False, "Breakout candle low (x)")[4] == "Breakout candle low (x)"


def test_chart_adds_near_high_column_only_when_screen_is_used():
    frame, _ = nse.chart_analysis(_chart_history(), max_distance=5)
    assert bool(frame.iloc[-1]["Near high"])
    assert "Near high" not in nse.chart_analysis(_chart_history())[0]


@pytest.mark.parametrize("column", ["Near high", "Sector uptrend"])
def test_hit_rate_applies_live_screen_and_sector_filters(column):
    bars = [SIGNAL, (100., 102.5, 99.5, 102.)] + [FLAT] * 15
    frame = _replay_frame(bars)
    frame[column] = False
    assert nse.historical_hit_rate(frame)[0].empty
    frame[column] = True
    assert len(nse.historical_hit_rate(frame)[0]) == 1


def test_sector_trend_is_point_in_time_and_unknown_days_fail():
    trend = pd.Series([float("nan"), True, False],
                      index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-08"]), dtype=object)
    frame = pd.DataFrame({"Date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06",
                                                  "2026-01-07", "2026-01-08"])})
    assert nse.attach_sector_trend(frame, trend)["Sector uptrend"].tolist() == [False, False, True, True, False]


def test_sector_trend_series_warms_up_emas():
    client = Mock(index_history=Mock(return_value=_nifty_history()))
    series = nse.sector_trend_series(client, "NIFTY TEST", date(2025, 1, 1), date(2026, 11, 17))
    assert series.iloc[:49].isna().all() and bool(series.iloc[-1])
    client.index_history.return_value = _nifty_history(periods=40)
    assert nse.sector_trend_series(client, "NIFTY TEST", date(2025, 1, 1), date(2026, 11, 17)) is None


def test_scan_feeds_sector_trend_into_backtest_and_warns_when_missing(monkeypatch):
    with _automated_client(monkeypatch, sector_trends={"NIFTY TEST": "down"}) as client:
        scan = nse.run_automated_scan(client, scope="Chosen sectors", chosen_sectors=["NIFTY TEST"], now=SCAN_NOW)
    frame = scan["details"]["TEST"]["history"]
    assert "Sector uptrend" in frame and not frame["Sector uptrend"].iloc[-1]
    assert "Near high" in frame
    with _automated_client(monkeypatch) as client:
        real = client.index_history.side_effect
        client.index_history.side_effect = lambda index, *a, **k: (
            _nifty_history(periods=30) if index != nse.BENCHMARK else real(index, *a, **k))
        scan = nse.run_automated_scan(client, scope="Chosen sectors", chosen_sectors=["NIFTY TEST"], now=SCAN_NOW)
    assert any("sector-uptrend filter" in w for w in scan["warnings"])


@pytest.mark.parametrize("subject,factor", [
    ("Face Value Split (Sub-Division) - From Rs10/- Per Share To Re 1/- Per Share", 10),
    ("Face Value Split (Sub-Division) - From Rs 2/- Per Share To Re 1/- Per Share", 2),
    ("Bonus 1:1", 2), ("Bonus 4:1", 5), ("Bonus 1:2", 1.5),
    ("Dividend - Rs 22 Per Share", None), ("Annual General Meeting", None), (None, None),
])
def test_split_factor_parses_nse_subjects(subject, factor):
    assert nse.split_factor(subject) == (pytest.approx(factor) if factor else None)


def test_client_split_factors_combines_same_day_actions_and_dedupes(monkeypatch):
    rows = [{"symbol": "TEST", "exDate": "16-Jun-2025",
             "subject": "Face Value Split (Sub-Division) - From Rs 2/- Per Share To Re 1/- Per Share"},
            {"symbol": "TEST", "exDate": "16-Jun-2025", "subject": "Bonus 4:1"},
            {"symbol": "TEST", "exDate": "16-Jun-2025", "subject": "Bonus 4:1"},
            {"symbol": "TEST", "exDate": "30-May-2025", "subject": "Dividend - Rs 44 Per Share"},
            {"symbol": "OTHER", "exDate": "01-Jan-2025", "subject": "Bonus 1:1"}]
    with nse.NSEClient("API only") as client:
        get = Mock(return_value=rows)
        monkeypatch.setattr(client, "get", get)
        assert client.split_factors("TEST", date(2025, 1, 1), date(2026, 1, 1)) == [(date(2025, 6, 16), 10.0)]
        assert get.call_args.args[1]["symbol"] == "TEST"


def _unadjusted(frame, at=30, factor=2.):
    frame = frame.copy()
    frame.loc[:at - 1, ["Open", "High", "Low", "Close"]] *= factor
    frame.loc[:at - 1, "Volume"] /= factor
    return frame, frame.loc[at, "Date"].date()


def test_adjust_for_splits_restores_continuous_prices():
    original = _scan_history()
    raw, ex_date = _unadjusted(original)
    assert nse.unadjusted_gap(raw) is not None
    adjusted = nse.adjust_for_splits(raw, [(ex_date, 2.)])
    pd.testing.assert_frame_equal(adjusted, original)
    assert nse.unadjusted_gap(adjusted) is None


def test_scan_adjusts_known_split_and_rejects_unexplained_gap(monkeypatch):
    raw, ex_date = _unadjusted(_scan_history())
    with _automated_client(monkeypatch, history=raw) as client:
        client.split_factors.return_value = [(ex_date, 2.)]
        row = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "PASSES FILTERS" and "adjusted for a split/bonus" in row["Reasons"]
    with _automated_client(monkeypatch, history=raw) as client:
        client.split_factors.side_effect = nse.NSEError("actions offline")
        row = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "UNVERIFIED"
    assert "unadjusted split" in row["Reasons"] and "actions offline" in row["Reasons"]


def test_dividend_only_action_is_noted_not_excluded(monkeypatch):
    actions = [{"symbol": "TEST", "exDate": "03-Dec-2026", "subject": "Interim Dividend - Rs 5 Per Share"}]
    with _risk_client(monkeypatch, actions=actions) as client:
        risk = client.risk("TEST", date(2026, 11, 18), 30)
    assert risk["Events"] == "No scheduled events reported"
    assert "Interim Dividend" in risk["Minor events"] and len(risk["event_rows"]) == 1
    assert not nse.is_dividend_only("Dividend - Rs 2 And Bonus 1:1")
    assert not nse.is_dividend_only("Annual General Meeting")


def test_scan_reports_ex_dividend_note_without_excluding(monkeypatch):
    risk = {"Surveillance": "No indicator reported", "Events": "No scheduled events reported",
            "Minor events": "Dividend - Rs 5 Per Share (ex-date 2026-11-25)", "event_rows": [], "errors": []}
    with _automated_client(monkeypatch, risk=risk) as client:
        row = nse.run_automated_scan(client, account=100000, cash=100000, now=SCAN_NOW)["results"].iloc[0]
    assert row["Status"] == "PASSES FILTERS" and "Ex-dividend" in row["Reasons"]


def test_cash_is_shared_across_picks_best_first(monkeypatch):
    equities = [_equity(sym, lastPrice=108.5, yearHigh=112) for sym in ("FIRST", "SECOND")]
    with _automated_client(monkeypatch, equities=equities) as client:
        scan = nse.run_automated_scan(client, account=100000, cash=15000, now=SCAN_NOW)
    table = scan["results"]
    assert table["Status"].tolist() == ["PASSES FILTERS", "FILTERS PASS / NO SIZE"]
    assert table.iloc[0]["Capital required"] <= 15000 and table.iloc[1]["Quantity"] == 0
    assert "already committed" in table.iloc[1]["Reasons"]
    assert nse.PASS_REASON not in table.iloc[1]["Reasons"]
    assert scan["details"][table.iloc[1]["Symbol"]]["summary"]["Status"] == "FILTERS PASS / NO SIZE"
    assert scan["allocation"]["Sized picks"] == 1
    assert scan["allocation"]["Capital committed"] + scan["allocation"]["Cash left"] == pytest.approx(15000)


def test_total_planned_risk_is_capped(monkeypatch):
    equities = [_equity(f"S{i}", lastPrice=108.5, yearHigh=112) for i in range(4)]
    with _automated_client(monkeypatch, equities=equities) as client:
        scan = nse.run_automated_scan(client, account=100000, cash=10_000_000, risk_pct=2, now=SCAN_NOW)
    statuses = scan["results"]["Status"].tolist()
    assert statuses.count("PASSES FILTERS") == 3
    assert scan["allocation"]["Total risk %"] <= nse.MAX_PORTFOLIO_RISK_PCT
    assert "portfolio cap" in scan["results"].iloc[3]["Reasons"]


def _pick(**changes):
    return {"symbol": "TEST", "analysis_date": "2026-11-17", "setup": "Breakout", "entry_ref": 100.,
            "stop": 98., "target2": 104., "holding_days": 15, "expected_r": 0.4, **changes}


def _bars(*rows, start="2026-11-18"):
    frame = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"])
    frame.insert(0, "Date", pd.bdate_range(start, periods=len(rows)))
    return frame


def test_pick_log_records_rule_passing_picks_once(monkeypatch):
    table = pd.DataFrame([
        {"Symbol": "A", "Status": "PASSES FILTERS", "Entry": 100., "Stop": 98., "Target 2R": 104.,
         "Signal date": "2026-11-17", "Analysis date": "2026-11-17", "Setup": "Breakout", "Expected R": 0.3},
        {"Symbol": "B", "Status": "WATCH", "Entry": None, "Stop": None, "Target 2R": None},
    ])
    scan = {"results": table, "created_ist": "2026-11-18T16:00:00+05:30"}
    assert scan_picks_log.log_picks(scan, {"holding_days": 20}) == 1
    assert scan_picks_log.log_picks(scan, {"holding_days": 20}) == 0
    (pick,) = scan_picks_log._load().values()
    assert pick["symbol"] == "A" and pick["holding_days"] == 20 and pick["expected_r"] == 0.3


@pytest.mark.parametrize("bars,today,outcome,r", [
    (_bars((100.5, 101., 100., 100.8), (101., 106., 100.5, 105.)), date(2026, 11, 20), "Hit 2R", 2.0),
    (_bars((100.5, 101., 97., 97.5)), date(2026, 11, 20), "Stopped", -1.0),
    (_bars((103.5, 104., 103., 103.5)), date(2026, 11, 20), "Skipped (gapped above chase limit)", None),
    (_bars((97., 97.5, 96., 97.)), date(2026, 11, 20), "Skipped (gapped below stop)", None),
    (_bars((50., 51., 49.5, 50.5)), date(2026, 11, 20), "Void (price basis changed)", None),
    (_bars(*[(100.5, 101., 100., 101.)] * 12), date(2026, 12, 10), "Time exit", 0.5 / 2.5),
])
def test_grade_pick_replays_scanner_trade_rules(bars, today, outcome, r):
    graded = scan_picks_log.grade_pick(_pick(), bars, today, cost_pct=0, slippage_pct=0)
    assert graded["outcome"] == outcome
    assert graded["r"] == (pytest.approx(r) if r is not None else None)


def test_grade_pick_waits_while_trade_is_open():
    bars = _bars((100.5, 101., 100., 100.8), (100.8, 101.5, 100.2, 101.))
    assert scan_picks_log.grade_pick(_pick(), bars, date(2026, 11, 20)) is None
    assert scan_picks_log.grade_pick(_pick(), bars.iloc[:0], date(2026, 11, 20)) is None


def test_grade_picks_and_scorecard_compare_live_with_expected(monkeypatch):
    scan_picks_log._save({"A|1": _pick(symbol="A"), "B|1": _pick(symbol="B", setup="20 EMA pullback"),
                          "C|1": _pick(symbol="C", analysis_date="2026-11-19"), "D|1": _pick(symbol="D")})
    bars = {"A": _bars((100.5, 106., 100., 105.)), "B": _bars((100.5, 101., 97., 97.5))}

    def fetch(symbol, start):
        if symbol == "D":
            raise ValueError("no data")
        return bars[symbol]
    attempted, graded = scan_picks_log.grade_picks(fetch, today=date(2026, 11, 19))
    assert (attempted, graded) == (3, 2)
    data = scan_picks_log._load()
    assert "outcome" not in data["C|1"] and "grade_error" in data["D|1"]
    card = scan_picks_log.scorecard()
    assert card["Closed"] == 2 and card["Open"] == 2 and card["2R hit rate %"] == 50
    assert card["Predicted Expected R"] == pytest.approx(0.4)
    assert set(card["by_setup"]["Setup"]) == {"Breakout", "20 EMA pullback"}
    assert scan_picks_log.scorecard({})["Logged"] == 0


def test_nse_ui_logs_passing_picks_for_the_tracker(monkeypatch):
    client = _automated_client(monkeypatch)
    import nse_tab
    monkeypatch.setattr(nse_tab, "NSEClient", Mock(return_value=client))
    monkeypatch.setattr(nse_tab, "datetime", Mock(now=Mock(return_value=SCAN_NOW)))
    app = AppTest.from_string("from nse_tab import render\nrender()").run()
    app.number_input(key="nse_auto_account").set_value(100000.)
    app.number_input(key="nse_auto_cash").set_value(100000.)
    next(b for b in app.button if b.label == "Run complete NSE analysis").click().run()
    assert not app.exception
    (pick,) = scan_picks_log._load().values()
    assert pick["symbol"] == "TEST" and pick["holding_days"] == nse.DEFAULT_HOLDING_DAYS
    assert any(m.label == "Sized picks" and m.value == "1" for m in app.metric)
    assert any(m.label == "Closed trades" for m in app.metric)
