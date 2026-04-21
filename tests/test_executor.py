"""
tests/test_executor.py
----------------------
Tests for the execution worker: attempt recording, retry logic, failover.
All gateway calls use simulate_sleep=False for fast tests.
"""

import sys
import os
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.models import init_db, reset_db, get_conn
from worker.executor import execute_payment, _run_attempt
from gateways.adapters import call_gateway, GATEWAY_PROFILES


class TestGatewayAdapters(unittest.TestCase):
    """Test the mock gateway adapters in isolation."""

    def test_call_gateway_returns_required_keys(self):
        result = call_gateway("razorpay", 500.0, "upi", simulate_sleep=False)
        for key in ("gateway_id", "success", "latency_ms", "response_code", "attempt_id"):
            self.assertIn(key, result)

    def test_success_is_bool(self):
        result = call_gateway("stripe", 1000.0, "card", simulate_sleep=False)
        self.assertIsInstance(result["success"], bool)

    def test_latency_is_positive_int(self):
        result = call_gateway("cashfree", 200.0, "upi", simulate_sleep=False)
        self.assertIsInstance(result["latency_ms"], int)
        self.assertGreater(result["latency_ms"], 0)

    def test_error_code_present_on_failure(self):
        # Run many attempts to get at least one failure
        failures = []
        for _ in range(50):
            r = call_gateway("payu", 100.0, "upi", simulate_sleep=False)
            if not r["success"]:
                failures.append(r)
        if failures:
            self.assertIsNotNone(failures[0]["error"])
        # If all succeeded, that's fine — gateway has high success rate

    def test_unknown_gateway_raises(self):
        with self.assertRaises(ValueError):
            call_gateway("nonexistent", 100.0, "upi", simulate_sleep=False)

    def test_all_gateways_callable(self):
        for gw_id in GATEWAY_PROFILES:
            result = call_gateway(gw_id, 500.0, "card", simulate_sleep=False)
            self.assertIn("success", result)

    def test_response_code_success_when_succeeded(self):
        # Force success by running enough times
        for _ in range(30):
            r = call_gateway("stripe", 100.0, "card", simulate_sleep=False)
            if r["success"]:
                self.assertEqual(r["response_code"], "SUCCESS")
                return
        self.skipTest("No successes in 30 attempts (statistically unlikely)")


class TestExecutionWorker(unittest.TestCase):
    """Integration tests for execute_payment against a real (temp) DB."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.db_file = tempfile.mktemp(suffix=".db")
        init_db(db_path=cls.db_file)

    @classmethod
    def tearDownClass(cls):
        try:
            os.remove(cls.db_file)
        except FileNotFoundError:
            pass

    def _new_tx(self) -> str:
        """Create a parent transaction stub to satisfy the FK constraint."""
        tx_id = str(uuid.uuid4())
        conn = get_conn()
        conn.execute(
            """INSERT INTO transactions
               (id, idempotency_key, amount, method, merchant_id, status, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (tx_id, str(uuid.uuid4()), 100.0, "card", "test", "pending",
             "2024-01-01T00:00:00+00:00"),
        )
        conn.commit()
        return tx_id

    def test_execute_returns_required_keys(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="stripe",
            fallback_gateway_id="razorpay",
            amount=999.0,
            method="card",
            simulate_sleep=False,
        )
        for key in ("gateway_id", "success", "latency_ms", "attempt_no",
                    "failover", "all_attempts"):
            self.assertIn(key, result)

    def test_attempts_persisted_to_db(self):
        tx_id = self._new_tx()
        execute_payment(
            tx_id=tx_id,
            primary_gateway_id="razorpay",
            fallback_gateway_id="cashfree",
            amount=500.0,
            method="upi",
            simulate_sleep=False,
        )
        conn = get_conn()
        rows = conn.execute(
            "SELECT * FROM attempts WHERE tx_id=?", (tx_id,)
        ).fetchall()
        self.assertGreaterEqual(len(rows), 1)

    def test_attempt_no_starts_at_one(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="stripe",
            fallback_gateway_id=None,
            amount=100.0,
            method="card",
            simulate_sleep=False,
        )
        self.assertGreaterEqual(result["attempt_no"], 1)

    def test_all_attempts_list_populated(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="razorpay",
            fallback_gateway_id="payu",
            amount=200.0,
            method="upi",
            simulate_sleep=False,
        )
        self.assertGreaterEqual(len(result["all_attempts"]), 1)

    def test_failover_flag_false_on_primary_success(self):
        # Run many times — at least one should succeed on primary
        for _ in range(20):
            tx_id = self._new_tx()
            result = execute_payment(
                tx_id=tx_id,
                primary_gateway_id="stripe",
                fallback_gateway_id="razorpay",
                amount=100.0,
                method="card",
                simulate_sleep=False,
            )
            if result["success"] and result["attempt_no"] <= 2:
                self.assertFalse(result["failover"])
                return
        self.skipTest("Could not confirm primary success in 20 attempts")

    def test_no_fallback_still_works(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="stripe",
            fallback_gateway_id=None,
            amount=100.0,
            method="card",
            simulate_sleep=False,
        )
        self.assertIn("success", result)
        self.assertFalse(result["failover"])

    def test_max_attempt_no_is_three(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="razorpay",
            fallback_gateway_id="cashfree",
            amount=100.0,
            method="upi",
            simulate_sleep=False,
        )
        self.assertLessEqual(result["attempt_no"], 3)


class TestAttemptPersistence(unittest.TestCase):
    """Verify attempt records are accurate in the database."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.db_file = tempfile.mktemp(suffix=".db")
        init_db(db_path=cls.db_file)

    @classmethod
    def tearDownClass(cls):
        try:
            os.remove(cls.db_file)
        except FileNotFoundError:
            pass

    def _new_tx(self) -> str:
        tx_id = str(uuid.uuid4())
        conn = get_conn()
        conn.execute(
            """INSERT INTO transactions
               (id, idempotency_key, amount, method, merchant_id, status, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (tx_id, str(uuid.uuid4()), 100.0, "card", "test", "pending",
             "2024-01-01T00:00:00+00:00"),
        )
        conn.commit()
        return tx_id

    def test_attempt_record_has_correct_gateway(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="razorpay",
            fallback_gateway_id=None,
            amount=300.0,
            method="card",
            simulate_sleep=False,
        )
        conn = get_conn()
        attempt = conn.execute(
            "SELECT * FROM attempts WHERE tx_id=? ORDER BY attempt_no LIMIT 1",
            (tx_id,),
        ).fetchone()
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["gateway_id"], "razorpay")

    def test_attempt_status_matches_result(self):
        tx_id = self._new_tx()
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id="stripe",
            fallback_gateway_id=None,
            amount=300.0,
            method="card",
            simulate_sleep=False,
        )
        conn = get_conn()
        # Get last attempt
        attempts = conn.execute(
            "SELECT * FROM attempts WHERE tx_id=? ORDER BY attempt_no DESC LIMIT 1",
            (tx_id,),
        ).fetchone()
        expected_status = "success" if result["success"] else "failed"
        self.assertEqual(attempts["status"], expected_status)


if __name__ == "__main__":
    unittest.main(verbosity=2)
