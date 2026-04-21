"""
gateways/adapters.py
--------------------
Mock sandbox connectors for Razorpay, Stripe, Cashfree, and PayU.

Each adapter simulates:
  - Realistic latency drawn from a Gaussian distribution
  - Method-specific success rate variations
  - Realistic error codes weighted by frequency
  - Occasional timeout spikes (long tail latency)

In a real system you would swap call_gateway() with actual HTTP calls
to each provider's sandbox API.  The interface stays identical.
"""

import random
import time
import uuid
import logging
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Gateway behavioural profiles
# ---------------------------------------------------------------------------

@dataclass
class GatewayProfile:
    """Describes the simulated behaviour of one gateway."""
    base_success_rate: float          # probability of success [0, 1]
    base_latency_ms: float            # Gaussian mean latency
    latency_std_ms: float             # Gaussian std-dev
    timeout_rate: float               # probability of a timeout spike
    timeout_latency_ms: float         # latency when timeout occurs
    method_modifiers: dict = field(default_factory=dict)  # {method: delta_success}
    error_weights: dict = field(default_factory=dict)     # {error_code: weight}


GATEWAY_PROFILES: dict[str, GatewayProfile] = {
    "razorpay": GatewayProfile(
        base_success_rate=0.92,
        base_latency_ms=180,
        latency_std_ms=35,
        timeout_rate=0.02,
        timeout_latency_ms=4500,
        method_modifiers={"upi": +0.03, "card": 0.0, "netbanking": -0.02},
        error_weights={
            "INSUFFICIENT_FUNDS": 40,
            "DECLINED":           30,
            "GATEWAY_ERROR":      20,
            "TIMEOUT":            10,
        },
    ),
    "stripe": GatewayProfile(
        base_success_rate=0.96,
        base_latency_ms=220,
        latency_std_ms=45,
        timeout_rate=0.01,
        timeout_latency_ms=5000,
        method_modifiers={"card": +0.02, "upi": -0.10, "netbanking": -0.15},
        error_weights={
            "CARD_DECLINED":      35,
            "INSUFFICIENT_FUNDS": 35,
            "GATEWAY_ERROR":      20,
            "TIMEOUT":            10,
        },
    ),
    "cashfree": GatewayProfile(
        base_success_rate=0.88,
        base_latency_ms=140,
        latency_std_ms=30,
        timeout_rate=0.03,
        timeout_latency_ms=4000,
        method_modifiers={"upi": +0.05, "card": -0.01, "netbanking": +0.02},
        error_weights={
            "DECLINED":           40,
            "INSUFFICIENT_FUNDS": 30,
            "TIMEOUT":            20,
            "GATEWAY_ERROR":      10,
        },
    ),
    "payu": GatewayProfile(
        base_success_rate=0.85,
        base_latency_ms=160,
        latency_std_ms=40,
        timeout_rate=0.04,
        timeout_latency_ms=4800,
        method_modifiers={"upi": +0.04, "netbanking": +0.03, "card": -0.01},
        error_weights={
            "DECLINED":           35,
            "INSUFFICIENT_FUNDS": 35,
            "GATEWAY_ERROR":      20,
            "TIMEOUT":            10,
        },
    ),
}

SUPPORTED_GATEWAYS = set(GATEWAY_PROFILES.keys())

# ---------------------------------------------------------------------------
# Core adapter
# ---------------------------------------------------------------------------

def call_gateway(
    gateway_id: str,
    amount: float,
    method: str,
    simulate_sleep: bool = True,
) -> dict:
    """
    Simulate a payment attempt against a gateway sandbox.

    Parameters
    ----------
    gateway_id      : one of razorpay | stripe | cashfree | payu
    amount          : transaction amount (INR)
    method          : upi | card | netbanking
    simulate_sleep  : set False in tests to skip the actual sleep

    Returns
    -------
    dict with keys:
        gateway_id, success, latency_ms, response_code, attempt_id, error
    """
    if gateway_id not in GATEWAY_PROFILES:
        raise ValueError(f"Unknown gateway: {gateway_id!r}. "
                         f"Valid: {sorted(GATEWAY_PROFILES)}")

    profile = GATEWAY_PROFILES[gateway_id]

    # --- Latency simulation ---
    if random.random() < profile.timeout_rate:
        latency_ms = int(random.gauss(profile.timeout_latency_ms, 200))
    else:
        latency_ms = int(random.gauss(profile.base_latency_ms, profile.latency_std_ms))
    latency_ms = max(30, latency_ms)   # floor at 30ms

    if simulate_sleep:
        time.sleep(latency_ms / 1000)

    # --- Success rate simulation ---
    modifier = profile.method_modifiers.get(method, 0.0)
    effective_rate = min(0.99, max(0.01, profile.base_success_rate + modifier))

    # Very large amounts are slightly harder to authorise
    if amount > 50_000:
        effective_rate *= 0.97

    success = random.random() < effective_rate

    # --- Error code ---
    error_code: Optional[str] = None
    if not success:
        codes  = list(profile.error_weights.keys())
        weights = list(profile.error_weights.values())
        error_code = random.choices(codes, weights=weights, k=1)[0]

    attempt_id = str(uuid.uuid4())
    logger.debug(
        "[%s] gateway=%s method=%s amount=%.2f latency=%dms success=%s code=%s",
        attempt_id[:8], gateway_id, method, amount, latency_ms, success, error_code
    )

    return {
        "gateway_id":    gateway_id,
        "success":       success,
        "latency_ms":    latency_ms,
        "response_code": "SUCCESS" if success else error_code,
        "attempt_id":    attempt_id,
        "error":         error_code,
    }


def get_profile(gateway_id: str) -> GatewayProfile:
    """Return the profile for a gateway (useful for tests / inspection)."""
    return GATEWAY_PROFILES[gateway_id]
