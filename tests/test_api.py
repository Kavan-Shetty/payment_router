"""
tests/test_api.py
-----------------
Integration tests for the HTTP API layer.
Starts a real ThreadingHTTPServer on a free port and fires real HTTP requests
using urllib (stdlib only — no httpx/requests needed).

Each test class gets a fresh database so tests are fully isolated.
"""

import sys
import os
import json
import time
import uuid
import threading
import unittest
import urllib.request
import urllib.error
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _get_free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def _http(method: str, url: str, body: dict = None) -> tuple[int, dict]:
    """Minimal HTTP helper returning (status_code, parsed_json)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _start_server(db_path: str) -> tuple:
    """Start a test server on a free port. Returns (server, base_url, thread)."""
    from db.models import init_db
    init_db(db_path=db_path)

    from api.server import create_server
    port   = _get_free_port()
    server = create_server("127.0.0.1", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.05)   # tiny settle time
    return server, f"http://127.0.0.1:{port}", thread


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class ApiTestCase(unittest.TestCase):
    server = None
    base   = None

    @classmethod
    def setUpClass(cls):
        cls.db_file = tempfile.mktemp(suffix="_test.db")
        cls.server, cls.base, cls.thread = _start_server(cls.db_file)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        try:
            os.remove(cls.db_file)
        except FileNotFoundError:
            pass

    def _simulate(self, method="upi", amount=500.0, key=None):
        return _http("POST", f"{self.base}/payments/simulate", {
            "amount":          amount,
            "method":          method,
            "merchant_id":     "test_merchant",
            "idempotency_key": key or str(uuid.uuid4()),
        })


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class TestHealth(ApiTestCase):

    def test_health_returns_200(self):
        status, body = _http("GET", f"{self.base}/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_health_has_db_connected(self):
        _, body = _http("GET", f"{self.base}/health")
        self.assertEqual(body["db"], "connected")


# ---------------------------------------------------------------------------
# Gateway list
# ---------------------------------------------------------------------------

class TestGatewayList(ApiTestCase):

    def test_returns_four_gateways(self):
        status, body = _http("GET", f"{self.base}/gateways")
        self.assertEqual(status, 200)
        self.assertEqual(len(body), 4)

    def test_gateway_has_required_fields(self):
        _, body = _http("GET", f"{self.base}/gateways")
        gw = body[0]
        for field in ("id", "name", "active", "fee_percent", "fixed_fee"):
            self.assertIn(field, gw)


# ---------------------------------------------------------------------------
# POST /payments/simulate
# ---------------------------------------------------------------------------

class TestSimulatePayment(ApiTestCase):

    def test_successful_simulate_returns_200(self):
        status, body = self._simulate("upi")
        self.assertEqual(status, 200)

    def test_response_has_required_fields(self):
        _, body = self._simulate("card")
        for field in ("tx_id", "status", "gateway_used", "failover",
                      "attempt_no", "latency_ms", "cost", "reason",
                      "ranked_gateways"):
            self.assertIn(field, body, f"Missing field: {field}")

    def test_status_is_success_or_failed(self):
        _, body = self._simulate("upi")
        self.assertIn(body["status"], ("success", "failed"))

    def test_latency_is_positive(self):
        _, body = self._simulate("card")
        self.assertGreater(body["latency_ms"], 0)

    def test_cost_is_positive(self):
        _, body = self._simulate("upi", amount=1000.0)
        self.assertGreater(body["cost"], 0)

    def test_ranked_gateways_sorted_by_score(self):
        _, body = self._simulate("card")
        scores = [g["score"] for g in body["ranked_gateways"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_reason_is_non_empty_string(self):
        _, body = self._simulate("upi")
        self.assertIsInstance(body["reason"], str)
        self.assertGreater(len(body["reason"]), 10)

    def test_upi_gateway_supports_upi(self):
        # Stripe does not support UPI — should never be selected for UPI
        for _ in range(5):
            _, body = self._simulate("upi")
            self.assertNotEqual(body["gateway_used"], "stripe")

    def test_missing_field_returns_400(self):
        status, body = _http("POST", f"{self.base}/payments/simulate", {
            "amount": 100.0,
            "method": "upi",
            # Missing merchant_id and idempotency_key
        })
        self.assertEqual(status, 400)

    def test_invalid_method_returns_400(self):
        status, _ = _http("POST", f"{self.base}/payments/simulate", {
            "amount": 100.0,
            "method": "bitcoin",
            "merchant_id": "m1",
            "idempotency_key": str(uuid.uuid4()),
        })
        self.assertEqual(status, 400)

    def test_negative_amount_returns_400(self):
        status, _ = _http("POST", f"{self.base}/payments/simulate", {
            "amount": -50.0,
            "method": "upi",
            "merchant_id": "m1",
            "idempotency_key": str(uuid.uuid4()),
        })
        self.assertEqual(status, 400)

    def test_netbanking_not_routed_to_stripe(self):
        for _ in range(5):
            _, body = self._simulate("netbanking")
            self.assertNotEqual(body["gateway_used"], "stripe")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

class TestIdempotency(ApiTestCase):

    def test_same_key_returns_cached(self):
        key = f"idem-{uuid.uuid4()}"
        _, first  = self._simulate(key=key)
        _, second = self._simulate(key=key)
        self.assertTrue(second.get("cached"))

    def test_cached_tx_id_matches(self):
        key = f"idem-{uuid.uuid4()}"
        _, first  = self._simulate(key=key)
        _, second = self._simulate(key=key)
        self.assertEqual(first["tx_id"], second["tx_id"])

    def test_different_keys_create_different_transactions(self):
        _, first  = self._simulate(key=f"k1-{uuid.uuid4()}")
        _, second = self._simulate(key=f"k2-{uuid.uuid4()}")
        self.assertNotEqual(first["tx_id"], second["tx_id"])


# ---------------------------------------------------------------------------
# GET /payments/{tx_id}
# ---------------------------------------------------------------------------

class TestGetPayment(ApiTestCase):

    def test_get_existing_transaction(self):
        _, sim = self._simulate()
        tx_id = sim["tx_id"]
        status, body = _http("GET", f"{self.base}/payments/{tx_id}")
        self.assertEqual(status, 200)
        self.assertIn("transaction", body)
        self.assertEqual(body["transaction"]["id"], tx_id)

    def test_get_nonexistent_returns_404(self):
        status, _ = _http("GET", f"{self.base}/payments/{uuid.uuid4()}")
        self.assertEqual(status, 404)

    def test_response_includes_attempts(self):
        _, sim = self._simulate()
        _, body = _http("GET", f"{self.base}/payments/{sim['tx_id']}")
        self.assertIn("attempts", body)
        self.assertIsInstance(body["attempts"], list)
        self.assertGreaterEqual(len(body["attempts"]), 1)


# ---------------------------------------------------------------------------
# GET /router/decision/{tx_id}
# ---------------------------------------------------------------------------

class TestGetDecision(ApiTestCase):

    def test_decision_exists_after_simulate(self):
        _, sim = self._simulate()
        status, body = _http("GET", f"{self.base}/router/decision/{sim['tx_id']}")
        self.assertEqual(status, 200)

    def test_decision_has_reason(self):
        _, sim = self._simulate()
        _, body = _http("GET", f"{self.base}/router/decision/{sim['tx_id']}")
        self.assertIn("chosen_reason", body)

    def test_decision_has_ranked_gateways(self):
        _, sim = self._simulate()
        _, body = _http("GET", f"{self.base}/router/decision/{sim['tx_id']}")
        self.assertIn("ranked_gateways", body)

    def test_decision_has_weights(self):
        _, sim = self._simulate()
        _, body = _http("GET", f"{self.base}/router/decision/{sim['tx_id']}")
        self.assertIn("weights", body)

    def test_nonexistent_decision_returns_404(self):
        status, _ = _http("GET", f"{self.base}/router/decision/{uuid.uuid4()}")
        self.assertEqual(status, 404)


# ---------------------------------------------------------------------------
# GET /metrics/gateways
# ---------------------------------------------------------------------------

class TestMetrics(ApiTestCase):

    def test_metrics_returns_200(self):
        status, _ = _http("GET", f"{self.base}/metrics/gateways")
        self.assertEqual(status, 200)

    def test_metrics_has_gateways_key(self):
        _, body = _http("GET", f"{self.base}/metrics/gateways")
        self.assertIn("gateways", body)

    def test_metrics_has_summary_fields(self):
        _, body = _http("GET", f"{self.base}/metrics/gateways")
        for field in ("total_transactions", "success_count",
                      "failed_count", "overall_success_rate"):
            self.assertIn(field, body)

    def test_metrics_update_after_simulate(self):
        _, before = _http("GET", f"{self.base}/metrics/gateways")
        self._simulate()
        _, after  = _http("GET", f"{self.base}/metrics/gateways")
        self.assertGreater(
            after["total_transactions"],
            before["total_transactions"],
        )


# ---------------------------------------------------------------------------
# POST /router/weights
# ---------------------------------------------------------------------------

class TestUpdateWeights(ApiTestCase):

    def test_valid_weights_accepted(self):
        status, body = _http("POST", f"{self.base}/router/weights", {
            "success": 0.6, "latency": 0.2, "cost": 0.2,
        })
        self.assertEqual(status, 200)
        self.assertIn("weights", body)

    def test_invalid_sum_rejected(self):
        status, _ = _http("POST", f"{self.base}/router/weights", {
            "success": 0.5, "latency": 0.5, "cost": 0.5,
        })
        self.assertEqual(status, 400)

    def test_weights_affect_routing(self):
        # Set weights to strongly favour cost → Stripe (highest cost) should rank lower
        _http("POST", f"{self.base}/router/weights", {
            "success": 0.05, "latency": 0.05, "cost": 0.90,
        })
        for _ in range(5):
            _, body = self._simulate("card")
            gw_ids = [g["id"] for g in body["ranked_gateways"]]
            if gw_ids:
                # Stripe should not be top-ranked when cost dominates
                self.assertNotEqual(gw_ids[0], "stripe")

        # Reset
        _http("POST", f"{self.base}/router/weights", {
            "success": 0.5, "latency": 0.3, "cost": 0.2,
        })

    def test_empty_body_rejected(self):
        status, _ = _http("POST", f"{self.base}/router/weights", {})
        self.assertEqual(status, 400)


# ---------------------------------------------------------------------------
# POST /gateways/{id}/toggle
# ---------------------------------------------------------------------------

class TestToggleGateway(ApiTestCase):

    def test_toggle_disables_gateway(self):
        # Enable first
        _http("POST", f"{self.base}/gateways/payu/toggle")
        _, gws = _http("GET", f"{self.base}/gateways")
        payu_before = next(g for g in gws if g["id"] == "payu")
        # Toggle
        status, body = _http("POST", f"{self.base}/gateways/payu/toggle")
        self.assertEqual(status, 200)
        _, gws_after = _http("GET", f"{self.base}/gateways")
        payu_after = next(g for g in gws_after if g["id"] == "payu")
        self.assertNotEqual(payu_before["active"], payu_after["active"])
        # Restore
        _http("POST", f"{self.base}/gateways/payu/toggle")

    def test_toggle_nonexistent_returns_404(self):
        status, _ = _http("POST", f"{self.base}/gateways/fakegw/toggle")
        self.assertEqual(status, 404)

    def test_disabled_gateway_not_selected(self):
        # Disable stripe
        _http("POST", f"{self.base}/gateways/stripe/toggle")
        for _ in range(5):
            _, body = self._simulate("card")
            self.assertNotEqual(body["gateway_used"], "stripe")
        # Re-enable
        _http("POST", f"{self.base}/gateways/stripe/toggle")


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)
