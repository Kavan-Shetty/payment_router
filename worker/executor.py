"""
worker/executor.py
------------------
Execution worker: runs payment attempts, handles retries and failover.

Retry policy
------------
  Attempt 1  →  primary gateway
  Attempt 2  →  primary gateway  (retry on failure)
  Attempt 3  →  fallback gateway (failover on second failure)

Every attempt (success or failure) is persisted to the `attempts` table
so the full execution history is available for auditing and debugging.

The worker is synchronous and blocking.  In a production system you
would move this to an async task queue (Celery, ARQ, etc.).
"""

import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from gateways.adapters import call_gateway
from db.models import get_conn

logger = logging.getLogger(__name__)

# Hard timeout budget per attempt (ms).  Enforced by gateway adapter simulation.
ATTEMPT_TIMEOUT_MS = 5000


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

def execute_payment(
    tx_id: str,
    primary_gateway_id: str,
    fallback_gateway_id: Optional[str],
    amount: float,
    method: str,
    simulate_sleep: bool = True,
) -> dict:
    """
    Run the payment through the gateway chain.

    Returns a result dict:
        gateway_id      : gateway that ultimately accepted / rejected
        success         : bool
        latency_ms      : latency of the successful/final attempt
        response_code   : gateway response code
        attempt_no      : which attempt number succeeded
        failover        : True if fallback gateway was used
        all_attempts    : list of all attempt results
    """
    all_attempts = []

    # ---- Attempt 1: primary ------------------------------------------------
    logger.info("[%s] Attempt 1 → %s", tx_id[:8], primary_gateway_id)
    result = _run_attempt(
        tx_id, primary_gateway_id, amount, method, attempt_no=1,
        simulate_sleep=simulate_sleep,
    )
    all_attempts.append(result)
    if result["success"]:
        return _build_result(result, failover=False, all_attempts=all_attempts)

    # ---- Attempt 2: retry on primary ---------------------------------------
    logger.info("[%s] Attempt 2 (retry) → %s", tx_id[:8], primary_gateway_id)
    result = _run_attempt(
        tx_id, primary_gateway_id, amount, method, attempt_no=2,
        simulate_sleep=simulate_sleep,
    )
    all_attempts.append(result)
    if result["success"]:
        return _build_result(result, failover=False, all_attempts=all_attempts)

    # ---- Attempt 3: failover to backup ------------------------------------
    if fallback_gateway_id:
        logger.info("[%s] Attempt 3 (failover) → %s", tx_id[:8], fallback_gateway_id)
        result = _run_attempt(
            tx_id, fallback_gateway_id, amount, method, attempt_no=3,
            simulate_sleep=simulate_sleep,
        )
        all_attempts.append(result)
        return _build_result(result, failover=True, all_attempts=all_attempts)

    # No fallback available — return final failure
    logger.warning("[%s] All attempts failed, no fallback available", tx_id[:8])
    return _build_result(result, failover=False, all_attempts=all_attempts)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _run_attempt(
    tx_id: str,
    gateway_id: str,
    amount: float,
    method: str,
    attempt_no: int,
    simulate_sleep: bool,
) -> dict:
    """Call the gateway adapter and persist the attempt record."""
    raw = call_gateway(gateway_id, amount, method, simulate_sleep=simulate_sleep)

    attempt_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    conn = get_conn()
    conn.execute(
        """
        INSERT INTO attempts
            (id, tx_id, gateway_id, attempt_no, status, latency_ms, response_code, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            attempt_id,
            tx_id,
            gateway_id,
            attempt_no,
            "success" if raw["success"] else "failed",
            raw["latency_ms"],
            raw["response_code"],
            now,
        ),
    )
    conn.commit()

    logger.debug(
        "[%s] attempt=%d gateway=%s success=%s latency=%dms code=%s",
        tx_id[:8], attempt_no, gateway_id,
        raw["success"], raw["latency_ms"], raw["response_code"],
    )
    return {**raw, "attempt_no": attempt_no, "attempt_id": attempt_id}


def _build_result(
    last_attempt: dict,
    failover: bool,
    all_attempts: list[dict],
) -> dict:
    return {
        "gateway_id":    last_attempt["gateway_id"],
        "success":       last_attempt["success"],
        "latency_ms":    last_attempt["latency_ms"],
        "response_code": last_attempt["response_code"],
        "attempt_no":    last_attempt["attempt_no"],
        "failover":      failover,
        "all_attempts":  all_attempts,
    }
