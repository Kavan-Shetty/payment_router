"""
tests/test_metrics.py
---------------------
Unit tests for the metrics service: EMA updates, stat retrieval, summary.
"""

import sys
import os
import unittest
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.models import init_db, get_conn
from metrics.service import (
    get_all_stats,
    get_gateway_stats,
    update_stats,
    get_summary,
    DEFAULT_STATS,
    EMA_ALPHA,
)


class TestMetricsService(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_file = tempfile.mktemp(suffix="_metrics_test.db")
        init_db(db_path=cls.db_file)

    @classmethod
    def tearDownClass(cls):
        try:
            os.remove(cls.db_file)
        except FileNotFoundError:
            pass

    def test_get_all_stats_returns_all_gateways(self):
        stats = get_all_stats()
        for gw_id in ("razorpay", "stripe", "cashfree", "payu"):
            self.assertIn(gw_id, stats)

    def test_default_stats_used_before_any_data(self):
        stats = get_all_stats()
        for gw_id, defaults in DEFAULT_STATS.items():
            self.assertAlmostEqual(
                stats[gw_id]["success_rate"],
                defaults["success_rate"],
                places=2,
            )

    def test_update_stats_creates_record(self):
        update_stats("razorpay", success=True, latency_ms=180, cost=23.0)
        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM gateway_stats WHERE gateway_id='razorpay'"
        ).fetchone()
        self.assertIsNotNone(row)

    def test_update_increments_sample_size(self):
        # Reset by reading current sample size
        conn = get_conn()
        before = conn.execute(
            "SELECT sample_size FROM gateway_stats WHERE gateway_id='cashfree'"
        ).fetchone()
        before_n = before["sample_size"] if before else 0

        update_stats("cashfree", success=True, latency_ms=140, cost=21.0)

        after = conn.execute(
            "SELECT sample_size FROM gateway_stats WHERE gateway_id='cashfree'"
        ).fetchone()
        self.assertGreater(after["sample_size"], before_n)

    def test_ema_success_rate_moves_toward_new_value(self):
        # Force a very low success rate record for payu
        conn = get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO gateway_stats VALUES (?,?,?,?,?,?)",
            ("payu", 0.50, 180.0, 22.5, 100, "2024-01-01T00:00:00+00:00"),
        )
        conn.commit()

        update_stats("payu", success=True, latency_ms=160, cost=22.5)

        row = conn.execute(
            "SELECT success_rate FROM gateway_stats WHERE gateway_id='payu'"
        ).fetchone()

        # EMA should have moved UP from 0.50 toward 1.0
        self.assertGreater(row["success_rate"], 0.50)
        # But not all the way to 1.0 (EMA is gradual)
        self.assertLess(row["success_rate"], 1.0)

    def test_ema_formula_correct(self):
        # Manually verify EMA calculation
        conn = get_conn()
        old_sr = 0.80
        conn.execute(
            "INSERT OR REPLACE INTO gateway_stats VALUES (?,?,?,?,?,?)",
            ("stripe", old_sr, 240.0, 31.2, 50, "2024-01-01T00:00:00+00:00"),
        )
        conn.commit()

        new_success = True  # value = 1.0
        update_stats("stripe", success=new_success, latency_ms=220, cost=31.2)

        expected_sr = EMA_ALPHA * 1.0 + (1 - EMA_ALPHA) * old_sr
        row = conn.execute(
            "SELECT success_rate FROM gateway_stats WHERE gateway_id='stripe'"
        ).fetchone()
        self.assertAlmostEqual(row["success_rate"], expected_sr, places=5)

    def test_get_gateway_stats_single(self):
        update_stats("razorpay", success=True, latency_ms=190, cost=23.0)
        stats = get_gateway_stats("razorpay")
        self.assertIn("success_rate", stats)
        self.assertIn("p95_latency_ms", stats)

    def test_get_summary_fields(self):
        summary = get_summary()
        for field in ("total_transactions", "success_count",
                      "failed_count", "failover_count",
                      "overall_success_rate", "gateways"):
            self.assertIn(field, summary)

    def test_summary_overall_rate_between_zero_and_one(self):
        summary = get_summary()
        rate = summary["overall_success_rate"]
        self.assertGreaterEqual(rate, 0.0)
        self.assertLessEqual(rate, 1.0)

    def test_latency_moves_toward_new_value(self):
        conn = get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO gateway_stats VALUES (?,?,?,?,?,?)",
            ("cashfree", 0.88, 500.0, 21.0, 50, "2024-01-01T00:00:00+00:00"),
        )
        conn.commit()

        update_stats("cashfree", success=True, latency_ms=100, cost=21.0)

        row = conn.execute(
            "SELECT p95_latency_ms FROM gateway_stats WHERE gateway_id='cashfree'"
        ).fetchone()
        # EMA of 500 toward 100 should decrease
        self.assertLess(row["p95_latency_ms"], 500.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
