"""
tests/test_router.py
--------------------
Unit tests for the routing engine: filtering, scoring, weight management.
"""

import sys
import os
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from router.engine import (
    filter_gateways,
    score_gateways,
    build_decision,
    get_weights,
    set_weights,
    VALID_METHODS,
    _normalize,
)

# ---------------------------------------------------------------------------
# Sample data fixtures
# ---------------------------------------------------------------------------

GATEWAYS = [
    {"id": "razorpay",  "name": "Razorpay",  "active": 1, "fee_percent": 2.0, "fixed_fee": 3.00,
     "supports_upi": 1, "supports_card": 1, "supports_netbanking": 1},
    {"id": "stripe",    "name": "Stripe",    "active": 1, "fee_percent": 2.9, "fixed_fee": 0.30,
     "supports_upi": 0, "supports_card": 1, "supports_netbanking": 0},
    {"id": "cashfree",  "name": "Cashfree",  "active": 1, "fee_percent": 1.9, "fixed_fee": 2.00,
     "supports_upi": 1, "supports_card": 1, "supports_netbanking": 1},
    {"id": "payu",      "name": "PayU",      "active": 1, "fee_percent": 2.0, "fixed_fee": 2.50,
     "supports_upi": 1, "supports_card": 1, "supports_netbanking": 1},
    {"id": "disabled",  "name": "Disabled",  "active": 0, "fee_percent": 1.0, "fixed_fee": 1.00,
     "supports_upi": 1, "supports_card": 1, "supports_netbanking": 1},
]

STATS = {
    "razorpay": {"success_rate": 0.92, "p95_latency_ms": 200.0, "avg_cost": 23.0, "sample_size": 100},
    "stripe":   {"success_rate": 0.96, "p95_latency_ms": 240.0, "avg_cost": 31.2, "sample_size": 100},
    "cashfree": {"success_rate": 0.88, "p95_latency_ms": 155.0, "avg_cost": 21.0, "sample_size": 100},
    "payu":     {"success_rate": 0.85, "p95_latency_ms": 175.0, "avg_cost": 22.5, "sample_size": 100},
    "disabled": {"success_rate": 0.99, "p95_latency_ms": 100.0, "avg_cost": 10.0, "sample_size": 100},
}


# ---------------------------------------------------------------------------
# Tests: filter_gateways
# ---------------------------------------------------------------------------

class TestFilterGateways(unittest.TestCase):

    def test_upi_excludes_stripe(self):
        result = filter_gateways(GATEWAYS, "upi")
        ids = [g["id"] for g in result]
        self.assertNotIn("stripe", ids)
        self.assertIn("razorpay", ids)
        self.assertIn("cashfree", ids)
        self.assertIn("payu", ids)

    def test_card_includes_stripe(self):
        result = filter_gateways(GATEWAYS, "card")
        ids = [g["id"] for g in result]
        self.assertIn("stripe", ids)

    def test_inactive_gateway_excluded(self):
        result = filter_gateways(GATEWAYS, "upi")
        ids = [g["id"] for g in result]
        self.assertNotIn("disabled", ids)

    def test_netbanking_excludes_stripe(self):
        result = filter_gateways(GATEWAYS, "netbanking")
        ids = [g["id"] for g in result]
        self.assertNotIn("stripe", ids)

    def test_invalid_method_raises(self):
        with self.assertRaises(ValueError):
            filter_gateways(GATEWAYS, "crypto")

    def test_merchant_exclusion(self):
        from router.engine import MERCHANT_RULES
        MERCHANT_RULES["merchant_x"] = {"exclude": ["payu"]}
        result = filter_gateways(GATEWAYS, "upi", merchant_id="merchant_x")
        ids = [g["id"] for g in result]
        self.assertNotIn("payu", ids)
        del MERCHANT_RULES["merchant_x"]

    def test_merchant_prefer_ordering(self):
        from router.engine import MERCHANT_RULES
        MERCHANT_RULES["merchant_y"] = {"prefer": ["payu"]}
        result = filter_gateways(GATEWAYS, "upi", merchant_id="merchant_y")
        self.assertEqual(result[0]["id"], "payu")
        del MERCHANT_RULES["merchant_y"]

    def test_all_inactive_returns_empty(self):
        inactive = [dict(g, active=0) for g in GATEWAYS]
        result = filter_gateways(inactive, "card")
        self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# Tests: score_gateways
# ---------------------------------------------------------------------------

class TestScoreGateways(unittest.TestCase):

    def setUp(self):
        # Reset to default weights before each test
        set_weights({"success": 0.5, "latency": 0.3, "cost": 0.2})

    def test_returns_sorted_descending(self):
        eligible = [g for g in GATEWAYS if g["active"]]
        scored = score_gateways(eligible, STATS)
        scores = [g["score"] for g in scored]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_score_between_zero_and_one(self):
        eligible = [g for g in GATEWAYS if g["active"]]
        scored = score_gateways(eligible, STATS)
        for g in scored:
            self.assertGreaterEqual(g["score"], 0.0)
            self.assertLessEqual(g["score"], 1.0)

    def test_empty_eligible_returns_empty(self):
        result = score_gateways([], STATS)
        self.assertEqual(result, [])

    def test_single_gateway_gets_score(self):
        single = [GATEWAYS[0]]
        scored = score_gateways(single, STATS)
        self.assertEqual(len(scored), 1)
        self.assertIn("score", scored[0])

    def test_high_success_weight_favours_stripe(self):
        # Stripe has highest success rate (0.96) and only supports card.
        # Use card-eligible gateways and dramatically boost success weight.
        set_weights({"success": 0.98, "latency": 0.01, "cost": 0.01})
        eligible = [g for g in GATEWAYS if g["active"] and g["supports_card"]]
        # Override stats so stripe is clearly best on success
        boosted_stats = {**STATS, "stripe": {**STATS["stripe"], "success_rate": 0.99}}
        scored = score_gateways(eligible, boosted_stats)
        self.assertEqual(scored[0]["id"], "stripe")

    def test_high_cost_weight_avoids_stripe(self):
        # Stripe has highest cost — when cost matters most, it should rank lower
        set_weights({"success": 0.1, "latency": 0.1, "cost": 0.8})
        eligible = [g for g in GATEWAYS if g["active"] and g["supports_card"]]
        scored = score_gateways(eligible, STATS)
        self.assertNotEqual(scored[0]["id"], "stripe")

    def test_score_breakdown_keys_present(self):
        eligible = [GATEWAYS[0]]
        scored = score_gateways(eligible, STATS)
        breakdown = scored[0]["score_breakdown"]
        self.assertIn("success_contrib", breakdown)
        self.assertIn("latency_contrib", breakdown)
        self.assertIn("cost_contrib", breakdown)

    def test_missing_stats_uses_defaults(self):
        # Gateway with no stats entry should still score
        eligible = [{"id": "unknown_gw", "name": "Unknown", "active": 1,
                     "supports_upi": 1, "supports_card": 1, "supports_netbanking": 1,
                     "fee_percent": 2.0, "fixed_fee": 2.0}]
        scored = score_gateways(eligible, {})
        self.assertEqual(len(scored), 1)


# ---------------------------------------------------------------------------
# Tests: build_decision
# ---------------------------------------------------------------------------

class TestBuildDecision(unittest.TestCase):

    def _make_scored(self, gw_ids):
        ranked = []
        for i, gid in enumerate(gw_ids):
            ranked.append({
                "id": gid, "name": gid.capitalize(),
                "score": round(0.9 - i * 0.05, 4),
                "score_breakdown": {},
                "_stats": {"success_rate": 0.9, "p95_latency_ms": 200, "avg_cost": 22},
            })
        return ranked

    def test_primary_is_first(self):
        ranked = self._make_scored(["cashfree", "razorpay", "payu"])
        primary, _, _ = build_decision(ranked, get_weights())
        self.assertEqual(primary["id"], "cashfree")

    def test_fallback_is_second(self):
        ranked = self._make_scored(["cashfree", "razorpay", "payu"])
        _, fallback, _ = build_decision(ranked, get_weights())
        self.assertEqual(fallback["id"], "razorpay")

    def test_no_fallback_when_single(self):
        ranked = self._make_scored(["cashfree"])
        _, fallback, _ = build_decision(ranked, get_weights())
        self.assertIsNone(fallback)

    def test_reason_contains_gateway_name(self):
        ranked = self._make_scored(["cashfree", "razorpay"])
        _, _, reason = build_decision(ranked, get_weights())
        self.assertIn("Cashfree", reason)

    def test_reason_contains_score(self):
        ranked = self._make_scored(["cashfree", "razorpay"])
        _, _, reason = build_decision(ranked, get_weights())
        self.assertIn("0.9000", reason)

    def test_reason_mentions_fallback(self):
        ranked = self._make_scored(["cashfree", "razorpay"])
        _, _, reason = build_decision(ranked, get_weights())
        self.assertIn("Fallback", reason)


# ---------------------------------------------------------------------------
# Tests: weight management
# ---------------------------------------------------------------------------

class TestWeightManagement(unittest.TestCase):

    def tearDown(self):
        set_weights({"success": 0.5, "latency": 0.3, "cost": 0.2})

    def test_set_weights_updates_correctly(self):
        set_weights({"success": 0.6, "latency": 0.2, "cost": 0.2})
        w = get_weights()
        self.assertAlmostEqual(w["success"], 0.6)
        self.assertAlmostEqual(w["latency"], 0.2)
        self.assertAlmostEqual(w["cost"], 0.2)

    def test_weights_not_summing_to_one_raises(self):
        with self.assertRaises(ValueError):
            set_weights({"success": 0.5, "latency": 0.5, "cost": 0.5})

    def test_negative_weight_raises(self):
        with self.assertRaises(ValueError):
            set_weights({"success": 1.1, "latency": -0.1, "cost": 0.0})

    def test_missing_key_raises(self):
        with self.assertRaises(ValueError):
            set_weights({"success": 0.5, "latency": 0.5})

    def test_weights_sum_tolerance(self):
        # Should pass with tiny floating point rounding
        set_weights({"success": 0.3333, "latency": 0.3333, "cost": 0.3334})


# ---------------------------------------------------------------------------
# Tests: _normalize helper
# ---------------------------------------------------------------------------

class TestNormalize(unittest.TestCase):

    def test_min_normalizes_to_zero(self):
        self.assertAlmostEqual(_normalize(10, 10, 50), 0.0)

    def test_max_normalizes_to_one(self):
        self.assertAlmostEqual(_normalize(50, 10, 50), 1.0)

    def test_midpoint(self):
        self.assertAlmostEqual(_normalize(30, 10, 50), 0.5)

    def test_zero_range_returns_zero(self):
        self.assertAlmostEqual(_normalize(10, 10, 10), 0.0)


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)
