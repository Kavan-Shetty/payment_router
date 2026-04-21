"""
metrics/service.py
------------------
Rolling gateway performance metrics using Exponential Moving Average (EMA).

Why EMA over simple average?
  - Recent data weighs more — reflects current gateway health, not history
  - O(1) update per transaction — no need to replay all records
  - Smooths noise without introducing large windows of stale data

EMA formula
  new_stat = alpha * new_value + (1 - alpha) * old_stat

Alpha controls recency sensitivity:
  - Higher alpha → more reactive to recent changes
  - Lower alpha  → more stable, slower to adapt

Default alpha=0.1 is a good balance for payment routing.
"""

import logging
import threading
from datetime import datetime, timezone

from db.models import get_conn

logger = logging.getLogger(__name__)

# EMA smoothing factor
EMA_ALPHA = 0.10

# Seed stats used before any real transactions arrive
DEFAULT_STATS: dict[str, dict] = {
    "razorpay": {
        "success_rate":   0.92,
        "p95_latency_ms": 200.0,
        "avg_cost":       23.0,
        "sample_size":    100,
    },
    "stripe": {
        "success_rate":   0.96,
        "p95_latency_ms": 240.0,
        "avg_cost":       31.2,
        "sample_size":    100,
    },
    "cashfree": {
        "success_rate":   0.88,
        "p95_latency_ms": 155.0,
        "avg_cost":       21.0,
        "sample_size":    100,
    },
    "payu": {
        "success_rate":   0.85,
        "p95_latency_ms": 175.0,
        "avg_cost":       22.5,
        "sample_size":    100,
    },
}

_stats_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

def get_all_stats() -> dict[str, dict]:
    """
    Return current stats for all gateways.
    Falls back to DEFAULT_STATS for gateways with no recorded data yet.
    """
    conn = get_conn()
    rows = conn.execute("SELECT * FROM gateway_stats").fetchall()
    stats = {}
    for row in rows:
        stats[row["gateway_id"]] = dict(row)

    # Merge defaults for any gateway not yet in stats
    for gw_id, defaults in DEFAULT_STATS.items():
        if gw_id not in stats:
            stats[gw_id] = {
                "gateway_id":     gw_id,
                "updated_at":     None,
                **defaults,
            }

    return stats


def get_gateway_stats(gateway_id: str) -> dict:
    """Return stats for a single gateway."""
    return get_all_stats().get(gateway_id, {})


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

def update_stats(
    gateway_id: str,
    success: bool,
    latency_ms: int,
    cost: float,
) -> None:
    """
    Update rolling stats for one gateway after a completed attempt.

    Uses EMA to update success_rate, p95_latency_ms, and avg_cost.
    The p95_latency_ms is approximated as an EMA of observed latencies
    (a proper p95 would require storing all recent samples — good extension).
    """
    with _stats_lock:
        conn = get_conn()
        existing = conn.execute(
            "SELECT * FROM gateway_stats WHERE gateway_id = ?",
            (gateway_id,),
        ).fetchone()

        now = datetime.now(timezone.utc).isoformat()

        if existing:
            old = dict(existing)
            n = old["sample_size"]
            alpha = EMA_ALPHA

            new_sr  = alpha * int(success)  + (1 - alpha) * old["success_rate"]
            new_lat = alpha * latency_ms    + (1 - alpha) * old["p95_latency_ms"]
            new_cost = alpha * cost         + (1 - alpha) * old["avg_cost"]

            conn.execute(
                """
                UPDATE gateway_stats
                SET success_rate=?, p95_latency_ms=?, avg_cost=?,
                    sample_size=?, updated_at=?
                WHERE gateway_id=?
                """,
                (new_sr, new_lat, new_cost, n + 1, now, gateway_id),
            )
        else:
            # First real data point: blend 50/50 with defaults
            defaults = DEFAULT_STATS.get(gateway_id, {
                "success_rate": 0.90, "p95_latency_ms": 250.0, "avg_cost": 25.0
            })
            alpha = 0.5  # more weight on first real data point
            new_sr   = alpha * int(success) + (1 - alpha) * defaults["success_rate"]
            new_lat  = alpha * latency_ms   + (1 - alpha) * defaults["p95_latency_ms"]
            new_cost = alpha * cost         + (1 - alpha) * defaults["avg_cost"]

            conn.execute(
                "INSERT INTO gateway_stats VALUES (?,?,?,?,?,?)",
                (gateway_id, new_sr, new_lat, new_cost, 1, now),
            )

        conn.commit()

    logger.debug(
        "Stats updated: gateway=%s success=%s latency=%dms cost=%.2f",
        gateway_id, success, latency_ms, cost,
    )


# ---------------------------------------------------------------------------
# Aggregated summary for dashboard
# ---------------------------------------------------------------------------

def get_summary() -> dict:
    """
    Return a high-level summary across all gateways.
    Used by the CLI dashboard and the /metrics/gateways endpoint.
    """
    stats = get_all_stats()
    conn  = get_conn()

    total_tx   = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    success_tx = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE status='success'"
    ).fetchone()[0]
    failed_tx  = total_tx - success_tx
    failovers  = conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE attempt_no=3"
    ).fetchone()[0]

    return {
        "total_transactions": total_tx,
        "success_count":      success_tx,
        "failed_count":       failed_tx,
        "failover_count":     failovers,
        "overall_success_rate": round(success_tx / total_tx, 4) if total_tx else 0,
        "gateways":           stats,
    }
