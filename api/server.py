"""
api/server.py
-------------
Pure-stdlib HTTP/JSON API server.  No external framework required.

Endpoints
---------
POST  /payments/simulate          Simulate a payment end-to-end
GET   /payments/{tx_id}           Fetch transaction details
GET   /router/decision/{tx_id}    Full routing decision trace
GET   /metrics/gateways           Live gateway performance stats
POST  /router/weights             Update scoring weights (live, no restart)
POST  /gateways/{id}/toggle       Enable / disable a gateway
GET   /gateways                   List all gateways
GET   /health                     Health check

Architecture
------------
Uses http.server.ThreadingHTTPServer so each request runs in its own
thread.  SQLite WAL mode means reads don't block writes.

In production you would swap this for FastAPI/uvicorn — the business
logic in router/, worker/, and metrics/ is completely independent of
the transport layer.
"""

import json
import uuid
import logging
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from db.models import get_conn, init_db
from router.engine import (
    filter_gateways, score_gateways, build_decision,
    get_weights, set_weights, VALID_METHODS,
)
from worker.executor import execute_payment
from metrics.service import update_stats, get_summary, get_all_stats

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------

class PaymentRouterHandler(BaseHTTPRequestHandler):
    """Route HTTP requests to handler methods."""

    # Silence default request logging (we use our own)
    def log_message(self, fmt, *args):
        logger.debug("HTTP %s", fmt % args)

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _read_json(self) -> Optional[dict]:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON: {exc}") from exc

    def _send_json(self, status: int, body: dict):
        payload = json.dumps(body, indent=2, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, message: str):
        self._send_json(status, {"error": message, "status": status})

    def _path_parts(self) -> list[str]:
        return [p for p in urlparse(self.path).path.split("/") if p]

    # ------------------------------------------------------------------ #
    # GET dispatcher
    # ------------------------------------------------------------------ #

    def do_GET(self):
        parts = self._path_parts()
        try:
            if parts == ["health"]:
                self._handle_health()
            elif parts == ["gateways"]:
                self._handle_list_gateways()
            elif parts == ["metrics", "gateways"]:
                self._handle_metrics()
            elif len(parts) == 2 and parts[0] == "payments":
                self._handle_get_payment(parts[1])
            elif len(parts) == 3 and parts[:2] == ["router", "decision"]:
                self._handle_get_decision(parts[2])
            else:
                self._error(404, f"No route for GET /{'/'.join(parts)}")
        except Exception as exc:
            logger.error("Unhandled error: %s\n%s", exc, traceback.format_exc())
            self._error(500, str(exc))

    # ------------------------------------------------------------------ #
    # POST dispatcher
    # ------------------------------------------------------------------ #

    def do_POST(self):
        parts = self._path_parts()
        try:
            body = self._read_json()
            if parts == ["payments", "simulate"]:
                self._handle_simulate(body)
            elif parts == ["router", "weights"]:
                self._handle_update_weights(body)
            elif len(parts) == 3 and parts[0] == "gateways" and parts[2] == "toggle":
                self._handle_toggle_gateway(parts[1])
            else:
                self._error(404, f"No route for POST /{'/'.join(parts)}")
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:
            logger.error("Unhandled error: %s\n%s", exc, traceback.format_exc())
            self._error(500, str(exc))

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # ------------------------------------------------------------------ #
    # GET handlers
    # ------------------------------------------------------------------ #

    def _handle_health(self):
        conn = get_conn()
        tx_count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        self._send_json(200, {
            "status":  "ok",
            "db":      "connected",
            "transactions": tx_count,
        })

    def _handle_list_gateways(self):
        conn = get_conn()
        rows = conn.execute("SELECT * FROM gateways").fetchall()
        self._send_json(200, [dict(r) for r in rows])

    def _handle_metrics(self):
        self._send_json(200, get_summary())

    def _handle_get_payment(self, tx_id: str):
        conn = get_conn()
        tx = conn.execute(
            "SELECT * FROM transactions WHERE id=?", (tx_id,)
        ).fetchone()
        if not tx:
            return self._error(404, f"Transaction {tx_id!r} not found")

        attempts = conn.execute(
            "SELECT * FROM attempts WHERE tx_id=? ORDER BY attempt_no",
            (tx_id,),
        ).fetchall()

        self._send_json(200, {
            "transaction": dict(tx),
            "attempts":    [dict(a) for a in attempts],
        })

    def _handle_get_decision(self, tx_id: str):
        conn = get_conn()
        d = conn.execute(
            "SELECT * FROM routing_decisions WHERE tx_id=?", (tx_id,)
        ).fetchone()
        if not d:
            return self._error(404, f"Decision for tx {tx_id!r} not found")

        row = dict(d)
        # Parse JSON fields back to native types for cleaner output
        try:
            row["ranked_gateways"] = json.loads(row.pop("ranked_gateways_json"))
        except Exception:
            pass
        try:
            row["weights"] = json.loads(row.pop("weights_json"))
        except Exception:
            pass

        self._send_json(200, row)

    # ------------------------------------------------------------------ #
    # POST handlers
    # ------------------------------------------------------------------ #

    def _handle_simulate(self, body: dict):
        # --- Validate request ---
        required = {"amount", "method", "merchant_id", "idempotency_key"}
        missing = required - body.keys()
        if missing:
            raise ValueError(f"Missing fields: {sorted(missing)}")

        amount          = float(body["amount"])
        method          = body["method"].lower()
        merchant_id     = body["merchant_id"]
        idempotency_key = body["idempotency_key"]

        if amount <= 0:
            raise ValueError("amount must be positive")
        if method not in VALID_METHODS:
            raise ValueError(f"method must be one of: {sorted(VALID_METHODS)}")

        conn = get_conn()

        # --- Idempotency check ---
        existing_tx = conn.execute(
            "SELECT * FROM transactions WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing_tx:
            logger.info("Idempotent return for key=%s", idempotency_key)
            existing_decision = conn.execute(
                "SELECT * FROM routing_decisions WHERE tx_id=?",
                (existing_tx["id"],),
            ).fetchone()
            return self._send_json(200, {
                "cached":      True,
                "tx_id":       existing_tx["id"],
                "status":      existing_tx["status"],
                "gateway_used": existing_tx["selected_gateway"],
                "reason":      existing_decision["chosen_reason"] if existing_decision else "",
            })

        # --- Filter and score gateways ---
        all_gw = [dict(r) for r in conn.execute("SELECT * FROM gateways").fetchall()]
        eligible = filter_gateways(all_gw, method, merchant_id)
        if not eligible:
            raise ValueError(f"No active gateways support method={method!r}")

        stats  = get_all_stats()
        ranked = score_gateways(eligible, stats)
        primary, fallback, reason = build_decision(ranked, get_weights())

        # --- Persist routing decision ---
        tx_id = str(uuid.uuid4())
        ranked_json = json.dumps([
            {"id": g["id"], "name": g["name"], "score": g["score"],
             "breakdown": g["score_breakdown"]}
            for g in ranked
        ])
        conn.execute(
            "INSERT INTO routing_decisions VALUES (?,?,?,?)",
            (tx_id, ranked_json, json.dumps(get_weights()), reason),
        )
        conn.commit()

        # --- Execute payment ---
        result = execute_payment(
            tx_id=tx_id,
            primary_gateway_id=primary["id"],
            fallback_gateway_id=fallback["id"] if fallback else None,
            amount=amount,
            method=method,
        )

        # --- Calculate cost ---
        final_gw_id = result["gateway_id"]
        final_gw    = next((g for g in all_gw if g["id"] == final_gw_id), primary)
        cost = round(amount * (final_gw["fee_percent"] / 100) + final_gw["fixed_fee"], 2)

        # --- Persist transaction ---
        status = "success" if result["success"] else "failed"
        conn.execute(
            """
            INSERT INTO transactions
                (id, idempotency_key, amount, method, merchant_id,
                 selected_gateway, status, error_code, latency_ms, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                tx_id, idempotency_key, amount, method, merchant_id,
                final_gw_id, status,
                result.get("error") if not result["success"] else None,
                result["latency_ms"],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()

        # --- Update rolling metrics ---
        update_stats(final_gw_id, result["success"], result["latency_ms"], cost)

        logger.info(
            "Payment %s: gateway=%s status=%s latency=%dms attempt=%d failover=%s",
            tx_id[:8], final_gw_id, status,
            result["latency_ms"], result["attempt_no"], result["failover"],
        )

        self._send_json(200, {
            "tx_id":           tx_id,
            "status":          status,
            "gateway_used":    final_gw_id,
            "failover":        result["failover"],
            "attempt_no":      result["attempt_no"],
            "latency_ms":      result["latency_ms"],
            "cost":            cost,
            "reason":          reason,
            "ranked_gateways": [
                {"id": g["id"], "score": g["score"]} for g in ranked
            ],
        })

    def _handle_update_weights(self, body: dict):
        if not body:
            raise ValueError("Request body is empty")
        updated = set_weights({k: float(v) for k, v in body.items()})
        self._send_json(200, {"message": "Weights updated", "weights": updated})

    def _handle_toggle_gateway(self, gw_id: str):
        conn = get_conn()
        row = conn.execute("SELECT * FROM gateways WHERE id=?", (gw_id,)).fetchone()
        if not row:
            return self._error(404, f"Gateway {gw_id!r} not found")
        new_state = 0 if row["active"] else 1
        conn.execute("UPDATE gateways SET active=? WHERE id=?", (new_state, gw_id))
        conn.commit()
        self._send_json(200, {
            "gateway": gw_id,
            "active":  bool(new_state),
            "message": f"{gw_id} {'enabled' if new_state else 'disabled'}",
        })


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------

def create_server(host: str = "0.0.0.0", port: int = 8000) -> ThreadingHTTPServer:
    init_db()
    server = ThreadingHTTPServer((host, port), PaymentRouterHandler)
    return server


def run_server(host: str = "0.0.0.0", port: int = 8000):
    server = create_server(host, port)
    logger.info("Payment Router API listening on http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down…")
        server.shutdown()
