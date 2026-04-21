"""
router/engine.py
----------------
Core routing intelligence.

Responsibilities
----------------
1. Filter gateways by payment method + active status + merchant rules
2. Score each eligible gateway:
       score = w1*success_rate + w2*(1-latency_norm) + w3*(1-cost_norm)
3. Rank and return primary + fallback selection
4. Build a human-readable decision reason string
5. Expose weight management (runtime-tunable, no restart needed)

Design notes
------------
- Normalization is done across the *eligible* set only so that the
  winning gateway is always the best among available options, not
  globally best on an absolute scale.
- Weights are stored in a module-level dict and protected by a Lock so
  that the POST /router/weights endpoint can update them safely under
  concurrent traffic.
- A merchant_rules dict allows per-merchant gateway preferences or
  exclusions (hook point for the "nice next upgrade" feature).
"""

import threading
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Runtime-tunable weights  (sum must equal 1.0)
# ---------------------------------------------------------------------------

_weights_lock = threading.Lock()

WEIGHTS: dict[str, float] = {
    "success": 0.50,
    "latency": 0.30,
    "cost":    0.20,
}


def get_weights() -> dict[str, float]:
    with _weights_lock:
        return dict(WEIGHTS)


def set_weights(new_weights: dict[str, float]) -> dict[str, float]:
    """
    Update routing weights atomically.
    Raises ValueError if weights don't sum to ~1.0.
    """
    total = sum(new_weights.values())
    if abs(total - 1.0) > 0.005:
        raise ValueError(f"Weights must sum to 1.0, got {total:.4f}")
    if any(v < 0 for v in new_weights.values()):
        raise ValueError("All weights must be non-negative")
    required = {"success", "latency", "cost"}
    if not required.issubset(new_weights.keys()):
        raise ValueError(f"Weights must include keys: {required}")
    with _weights_lock:
        WEIGHTS.update(new_weights)
    logger.info("Routing weights updated: %s", WEIGHTS)
    return get_weights()


# ---------------------------------------------------------------------------
# Merchant rules  (placeholder for per-merchant routing overrides)
# ---------------------------------------------------------------------------

# Structure: { merchant_id: { "exclude": [...], "prefer": [...] } }
MERCHANT_RULES: dict[str, dict] = {}


def set_merchant_rules(merchant_id: str, rules: dict):
    MERCHANT_RULES[merchant_id] = rules


# ---------------------------------------------------------------------------
# Method → column mapping
# ---------------------------------------------------------------------------

METHOD_COLUMN = {
    "upi":        "supports_upi",
    "card":       "supports_card",
    "netbanking": "supports_netbanking",
}

VALID_METHODS = set(METHOD_COLUMN.keys())


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------

def filter_gateways(
    all_gateways: list[dict],
    method: str,
    merchant_id: Optional[str] = None,
) -> list[dict]:
    """
    Return only gateways that are:
      - active
      - support the requested payment method
      - not excluded by merchant rules
    """
    if method not in VALID_METHODS:
        raise ValueError(f"Unsupported method {method!r}. Valid: {VALID_METHODS}")

    col = METHOD_COLUMN[method]

    merchant_rules = MERCHANT_RULES.get(merchant_id or "", {})
    excluded = set(merchant_rules.get("exclude", []))

    eligible = [
        gw for gw in all_gateways
        if gw.get("active") and gw.get(col) and gw["id"] not in excluded
    ]

    # Apply prefer ordering hint (move preferred to front, others follow)
    preferred = merchant_rules.get("prefer", [])
    if preferred:
        front = [gw for gw in eligible if gw["id"] in preferred]
        rest  = [gw for gw in eligible if gw["id"] not in preferred]
        eligible = front + rest

    logger.debug("Filtered gateways for method=%s merchant=%s: %s",
                 method, merchant_id, [g["id"] for g in eligible])
    return eligible


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _normalize(value: float, min_val: float, max_val: float) -> float:
    """Min-max normalize to [0, 1].  Returns 0 if range is zero."""
    denom = max_val - min_val
    if denom < 1e-9:
        return 0.0
    return (value - min_val) / denom


def score_gateways(
    eligible: list[dict],
    stats: dict[str, dict],
) -> list[dict]:
    """
    Score each eligible gateway and return them sorted best-first.

    Each returned dict is the gateway dict augmented with:
      - score          : final weighted score [0, 1]
      - score_breakdown: dict of component contributions

    Parameters
    ----------
    eligible : list of gateway dicts (from DB)
    stats    : dict keyed by gateway_id → {success_rate, p95_latency_ms, avg_cost, ...}
    """
    if not eligible:
        return []

    w = get_weights()

    # Pull stats for each eligible gateway (fall back to neutral defaults)
    gw_stats = []
    for gw in eligible:
        gid = gw["id"]
        s = stats.get(gid, {})
        gw_stats.append({
            "gw":           gw,
            "success_rate": s.get("success_rate",   0.90),
            "latency":      s.get("p95_latency_ms", 300.0),
            "cost":         s.get("avg_cost",       25.0),
        })

    # Compute normalization bounds across eligible set
    latencies = [g["latency"] for g in gw_stats]
    costs     = [g["cost"]    for g in gw_stats]
    lat_min,  lat_max  = min(latencies), max(latencies)
    cost_min, cost_max = min(costs),     max(costs)

    scored = []
    for item in gw_stats:
        lat_norm  = _normalize(item["latency"], lat_min, lat_max)
        cost_norm = _normalize(item["cost"],    cost_min, cost_max)

        success_contrib = w["success"] * item["success_rate"]
        latency_contrib = w["latency"] * (1 - lat_norm)
        cost_contrib    = w["cost"]    * (1 - cost_norm)
        total_score     = success_contrib + latency_contrib + cost_contrib

        scored.append({
            **item["gw"],
            "score": round(total_score, 6),
            "score_breakdown": {
                "success_contrib": round(success_contrib, 4),
                "latency_contrib": round(latency_contrib, 4),
                "cost_contrib":    round(cost_contrib,    4),
            },
            "_stats": {
                "success_rate":   item["success_rate"],
                "p95_latency_ms": item["latency"],
                "avg_cost":       item["cost"],
            },
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    logger.debug("Scored gateways: %s",
                 [(g["id"], g["score"]) for g in scored])
    return scored


# ---------------------------------------------------------------------------
# Decision builder
# ---------------------------------------------------------------------------

def build_decision(
    ranked: list[dict],
    weights: dict[str, float],
) -> tuple[dict, Optional[dict], str]:
    """
    Given a ranked list of scored gateways, return:
      (primary, fallback, reason_string)
    """
    primary  = ranked[0]
    fallback = ranked[1] if len(ranked) > 1 else None

    s = primary["_stats"]
    reason = (
        f"{primary['name']} scored highest ({primary['score']:.4f}) — "
        f"success_rate={s['success_rate']*100:.1f}%, "
        f"p95_latency={s['p95_latency_ms']:.0f}ms, "
        f"avg_cost=\u20b9{s['avg_cost']:.2f}. "
        f"Weights: success={weights['success']}, "
        f"latency={weights['latency']}, cost={weights['cost']}."
    )
    if fallback:
        reason += f" Fallback: {fallback['name']} ({fallback['score']:.4f})."

    return primary, fallback, reason
