# Payment Gateway Router

A production-grade payment routing simulator built in **pure Python** (zero external dependencies).

Routes each payment to the best gateway using a weighted scoring formula across success rate, latency, and cost — then explains exactly why that route was chosen.

## Architecture

```
payment_router/
├── db/
│   ├── __init__.py
│   └── models.py          # SQLite schema, seed data, connection pool
├── gateways/
│   ├── __init__.py
│   └── adapters.py        # Mock sandbox connectors (Razorpay, Stripe, Cashfree, PayU)
├── router/
│   ├── __init__.py
│   └── engine.py          # Scoring formula, gateway filtering, ranking
├── worker/
│   ├── __init__.py
│   └── executor.py        # Attempt execution, retry logic, failover
├── metrics/
│   ├── __init__.py
│   └── service.py         # Rolling stats updates, aggregation
├── api/
│   ├── __init__.py
│   └── server.py          # Pure stdlib HTTP server, all 6 endpoints
├── dashboard/
│   ├── __init__.py
│   └── cli.py             # Live terminal dashboard (ANSI)
├── tests/
│   ├── __init__.py
│   ├── test_router.py
│   ├── test_executor.py
│   └── test_api.py
├── main.py                # Entry point — starts API server
├── simulate.py            # CLI batch simulator for load testing
└── requirements.txt       # Zero runtime deps (stdlib only)
```

## Routing Formula

```
score = w1 * success_rate + w2 * (1 - latency_norm) + w3 * (1 - cost_norm)
```

- **success_rate** — rolling average from gateway_stats (exponential moving average)
- **latency_norm** — p95 latency normalized across eligible gateways [0, 1]
- **cost_norm** — per-transaction cost normalized across eligible gateways [0, 1]
- **weights** — tunable at runtime via `POST /router/weights` without restart

## Quick Start

```bash
# Start the API server (default port 8000)
python main.py

# In another terminal — run the live dashboard
python -m dashboard.cli

# In another terminal — simulate 50 payments
python simulate.py --count 50 --method upi
```

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/payments/simulate` | Simulate a payment end-to-end |
| GET | `/payments/{tx_id}` | Fetch transaction details |
| GET | `/router/decision/{tx_id}` | Full routing decision trace |
| GET | `/metrics/gateways` | Live gateway performance stats |
| POST | `/router/weights` | Update scoring weights live |
| POST | `/gateways/{id}/toggle` | Enable / disable a gateway |
| GET | `/gateways` | List all gateways and status |
| GET | `/health` | Health check |

## Example Request

```bash
curl -X POST http://localhost:8000/payments/simulate \
  -H "Content-Type: application/json" \
  -d '{
    "amount": 999.0,
    "method": "upi",
    "merchant_id": "merchant_42",
    "idempotency_key": "order-abc-001"
  }'
```

```json
{
  "tx_id": "a3f2...",
  "status": "success",
  "gateway_used": "cashfree",
  "failover": false,
  "attempt_no": 1,
  "latency_ms": 143,
  "cost": 21.0,
  "reason": "Cashfree scored highest (0.7821) — success_rate=0.91, p95_latency=148ms, cost=₹21.00. Fallback: Razorpay (0.7341).",
  "ranked_gateways": [
    {"id": "cashfree", "score": 0.7821},
    {"id": "razorpay", "score": 0.7341},
    {"id": "payu",     "score": 0.6910}
  ]
}
```

## Live Weight Tuning

```bash
# Prioritise cost savings
curl -X POST http://localhost:8000/router/weights \
  -H "Content-Type: application/json" \
  -d '{"success": 0.3, "latency": 0.2, "cost": 0.5}'

# Prioritise reliability
curl -X POST http://localhost:8000/router/weights \
  -H "Content-Type: application/json" \
  -d '{"success": 0.7, "latency": 0.2, "cost": 0.1}'
```

## Running Tests

```bash
python -m tests.test_router
python -m tests.test_executor
python -m tests.test_api
# or all at once:
python -m unittest discover tests/
```

## Gateway Profiles (Mock)

| Gateway | Base Success | Base Latency | Fee |
|---------|-------------|--------------|-----|
| Razorpay | 92% | 180ms | 2.0% + ₹3.00 |
| Stripe | 96% | 220ms | 2.9% + ₹0.30 |
| Cashfree | 88% | 140ms | 1.9% + ₹2.00 |
| PayU | 85% | 160ms | 2.0% + ₹2.50 |

## Retry & Failover Policy

1. Attempt 1 → primary gateway
2. Attempt 2 → primary gateway (retry)
3. Attempt 3 → fallback gateway (failover)

All attempts are recorded in the `attempts` table. The routing decision trace is stored in `routing_decisions`.

## Idempotency

Every request requires an `idempotency_key`. Duplicate keys return the original transaction immediately without creating a new attempt.

## Nice Next Upgrades

- Merchant-specific routing rules (per-merchant weight overrides)
- A/B routing strategy experiments (canary traffic splits)
- Fraud risk signal in scoring (velocity checks, bin analysis)
- Cost cap enforcement per merchant and payment method
- Webhook delivery simulation
- Prometheus metrics export
