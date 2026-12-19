"""Offline tests for the A+ deep-dive: shareholding parsing/scoring, weights,
and the fundamentals cache row shape. No network access required."""
from __future__ import annotations

import a_plus_analysis as apa
import fundamentals
import screener_client


SHP_HTML = (
    '<html><body><section id="shareholding"><table><thead><tr><th></th>'
    "<th>Dec 2025</th><th>Sep 2025</th><th>Jun 2025</th><th>Mar 2025</th>"
    "<th>Dec 2024</th></tr></thead><tbody>"
    "<tr><td>Promoters+</td><td>50.00%</td><td>50.20%</td><td>50.40%</td>"
    "<td>50.60%</td><td>51.00%</td></tr>"
    "<tr><td>FIIs+</td><td>22.00%</td><td>20.00%</td><td>19.00%</td>"
    "<td>18.00%</td><td>17.00%</td></tr>"
    "<tr><td>DIIs+</td><td>12.00%</td><td>12.10%</td><td>12.00%</td>"
    "<td>12.00%</td><td>12.00%</td></tr>"
    "<tr><td>Public+</td><td>16.00%</td><td>17.70%</td><td>18.60%</td>"
    "<td>19.40%</td><td>20.00%</td></tr>"
    "</tbody></table></section></body></html>"
)


def test_parse_shareholding_orders_oldest_first():
    d = screener_client._parse_shareholding(SHP_HTML)
    assert d is not None
    assert d["quarters"][0] == "Dec 2024"
    assert d["quarters"][-1] == "Dec 2025"
    # Oldest-first: promoter goes 51.0 -> 50.0 across the window.
    assert d["rows"]["promoters"][0] == 51.0
    assert d["rows"]["promoters"][-1] == 50.0


def test_parse_shareholding_missing_section_returns_none():
    assert screener_client._parse_shareholding("<html><body></body></html>") is None


def test_score_holding_uses_4q_trend_and_reports_it():
    data = screener_client._parse_shareholding(SHP_HTML)
    out = apa.score_holding(data)
    # 4Q FII change is 22-17 = +5pp -> accumulation note with 4Q label.
    assert out["FII 4Q Δ"] == 5.0
    assert "FIIs accumulating" in out["Holding Notes"]
    assert "4Q" in out["Holding Notes"]
    assert out["Holding Qtr"] == "Dec 2025"
    assert 0 <= out["Holding Score"] <= 100


def test_score_holding_short_history_falls_back_to_qoq():
    data = {"quarters": ["Jun 2025", "Sep 2025"],
            "rows": {"promoters": [50.0, 51.5], "fiis": [20.0, 21.0]}}
    out = apa.score_holding(data)
    assert out["Promoter 4Q Δ"] is None
    assert "QoQ" in out["Holding Notes"]
    assert "Promoters buying" in out["Holding Notes"]


def test_score_holding_none_is_unavailable():
    out = apa.score_holding(None)
    assert out["Holding Score"] is None
    assert out["Holding Notes"] == "shareholding unavailable"


def test_weights_normalise_to_one(monkeypatch):
    monkeypatch.setattr(apa.config, "A_PLUS_WEIGHTS",
                        {"tech": 2, "fund": 1, "hold": 1}, raising=False)
    t, f, h = apa._weights()
    assert abs(t + f + h - 1.0) < 1e-9
    assert abs(t - 0.5) < 1e-9


def test_fundamental_score_round_trips_company_fields():
    fs = fundamentals.FundamentalScore(
        symbol="TEST", score=60, company="Test Ltd", sector="Energy",
        industry="Oil", high_52w=120.0, low_52w=80.0, beta=1.1,
    )
    restored = fundamentals.FundamentalScore(**fs.to_dict())
    assert restored.company == "Test Ltd"
    assert restored.sector == "Energy"
    assert restored.beta == 1.1

