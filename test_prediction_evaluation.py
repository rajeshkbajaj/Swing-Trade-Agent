from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import predictions_log as pl


class PredictionEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        pl._LOG_FILE = base / "predictions_log.json"
        pl._SCORECARD_CACHE_FILE = base / "prediction_scorecard_cache.json"
        pl._MEM_DATA = None
        pl._MEM_MTIME = 0.0

    def tearDown(self) -> None:
        pl._MEM_DATA = None
        pl._MEM_MTIME = 0.0
        self._tmp.cleanup()

    def _save_rows(self, rows: dict[str, dict]) -> None:
        pl._save(rows)
        pl._MEM_DATA = None
        pl._MEM_MTIME = 0.0

    def test_scorecard_uses_same_quarter_last_year_baseline(self) -> None:
        self._save_rows({
            "ABC|2024-09-30": {
                "symbol": "ABC",
                "target_quarter_end": "2024-09-30",
                "predicted_at": "2024-07-01T09:00:00",
                "predicted_revenue_cr": 110.0,
                "predicted_eps": 11.0,
                "actual_revenue_cr": 105.0,
                "actual_eps": 10.0,
                "actual_filled_at": "2024-10-20T09:00:00",
                "result_grade": "A watch",
                "result_edge": 78,
                "prev_revenue_cr": 120.0,
                "prev_eps": 12.0,
                "same_q_ly_revenue_cr": 100.0,
                "same_q_ly_eps": 9.0,
                "financials_source": "Screener",
                "actual_source": "Screener",
                "actual_quarter_end": "2024-09-30",
                "actual_gap_days": 0,
                "confidence": 80,
            }
        })

        rows = pl.scorecard()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["Naive Revenue (same q LY)"], 100.0)
        self.assertEqual(row["Prev Revenue (₹cr)"], 120.0)
        self.assertAlmostEqual(row["Rev Naive Err %"], 4.8, places=1)
        self.assertEqual(row["Grade Call"], "OK")
        self.assertEqual(row["Quarter Match"], "exact")
        self.assertEqual(row["Eval Cohort"], "headline")

    def test_headline_metrics_only_use_clean_rows(self) -> None:
        self._save_rows({
            "AAA|2024-09-30": {
                "symbol": "AAA",
                "target_quarter_end": "2024-09-30",
                "predicted_at": "2024-07-01T09:00:00",
                "predicted_revenue_cr": 102.0,
                "predicted_eps": 10.2,
                "actual_revenue_cr": 100.0,
                "actual_eps": 10.0,
                "actual_filled_at": "2024-10-20T09:00:00",
                "result_grade": "A watch",
                "prev_revenue_cr": 95.0,
                "same_q_ly_revenue_cr": 90.0,
                "prev_eps": 9.5,
                "same_q_ly_eps": 9.0,
                "financials_source": "Screener",
                "actual_source": "Screener",
                "actual_quarter_end": "2024-09-30",
                "actual_gap_days": 0,
                "confidence": 78,
            },
            "BBB|2024-09-30": {
                "symbol": "BBB",
                "target_quarter_end": "2024-09-30",
                "predicted_at": "2024-07-01T09:00:00",
                "predicted_revenue_cr": 140.0,
                "predicted_eps": 14.0,
                "actual_revenue_cr": 100.0,
                "actual_eps": 10.0,
                "actual_filled_at": "2024-10-19T09:00:00",
                "result_grade": "A watch",
                "prev_revenue_cr": 110.0,
                "same_q_ly_revenue_cr": 100.0,
                "prev_eps": 11.0,
                "same_q_ly_eps": 10.0,
                "financials_source": "Screener",
                "actual_source": "MoneyControl",
                "actual_quarter_end": "2024-09-30",
                "actual_gap_days": 0,
                "confidence": 78,
            },
            "CCC|2024-09-30": {
                "symbol": "CCC",
                "target_quarter_end": "2024-09-30",
                "predicted_at": "2024-07-01T09:00:00",
                "predicted_revenue_cr": 103.0,
                "predicted_eps": 10.3,
                "actual_revenue_cr": 100.0,
                "actual_eps": 10.0,
                "actual_filled_at": "2024-10-18T09:00:00",
                "result_grade": "A watch",
                "prev_revenue_cr": 98.0,
                "same_q_ly_revenue_cr": 95.0,
                "prev_eps": 9.8,
                "same_q_ly_eps": 9.5,
                "financials_source": "Screener",
                "actual_source": "Screener",
                "actual_quarter_end": "2024-10-20",
                "actual_gap_days": 20,
                "confidence": 78,
            },
        })

        summary = pl.scorecard_summary()
        self.assertEqual(summary["n_graded"], 3)
        self.assertEqual(summary["headline_n"], 1)
        self.assertEqual(summary["same_source_n"], 2)
        self.assertEqual(summary["cross_source_n"], 1)
        self.assertEqual(summary["review_n"], 2)
        self.assertEqual(summary["review_cross_source_n"], 1)
        self.assertEqual(summary["review_quarter_mismatch_n"], 1)
        self.assertEqual(summary["headline_rev_hit_rate"], 100.0)
        self.assertAlmostEqual(summary["headline_rev_mape"], 2.0, places=1)


if __name__ == "__main__":
    unittest.main()

