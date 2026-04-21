"""
db/models.py
------------
SQLite schema definitions, seed data, and a thread-safe connection helper.

Tables
------
gateways          — gateway config: fees, supported methods, active flag
transactions      — one row per payment attempt (idempotency-keyed)
attempts          — individual gateway calls (retries + failovers)
gateway_stats     — rolling performance metrics per gateway
routing_decisions — full decision trace for explainability
"""

import sqlite3
import threading
import os
import logging

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("ROUTER_DB_PATH", "router.db")

# Shared connection with lock — safe for multi-threaded stdlib server
_conn_lock = threading.Lock()
_shared_conn: sqlite3.Connection = None


def get_conn() -> sqlite3.Connection:
    """Return a shared SQLite connection (thread-safe via check_same_thread=False)."""
    global _shared_conn
    with _conn_lock:
        if _shared_conn is None:
            _shared_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _shared_conn.row_factory = sqlite3.Row
            _shared_conn.execute("PRAGMA journal_mode=WAL")
            _shared_conn.execute("PRAGMA synchronous=NORMAL")
            _shared_conn.execute("PRAGMA foreign_keys=ON")
        return _shared_conn


def close_conn():
    """Close and reset the shared connection."""
    global _shared_conn
    with _conn_lock:
        if _shared_conn:
            _shared_conn.close()
            _shared_conn = None


def reset_conn(db_path: str = None):
    """Close existing connection and optionally switch to a new DB path."""
    global DB_PATH, _shared_conn
    with _conn_lock:
        if _shared_conn:
            _shared_conn.close()
            _shared_conn = None
        if db_path:
            DB_PATH = db_path


def init_db(db_path: str = None):
    """
    Create all tables and seed gateway data.
    Safe to call multiple times (uses IF NOT EXISTS + INSERT OR IGNORE).
    """
    if db_path:
        reset_conn(db_path)

    conn = get_conn()

    conn.executescript("""
    -- ------------------------------------------------------------------ --
    --  gateways                                                           --
    -- ------------------------------------------------------------------ --
    CREATE TABLE IF NOT EXISTS gateways (
        id                  TEXT PRIMARY KEY,
        name                TEXT NOT NULL,
        active              INTEGER NOT NULL DEFAULT 1,
        fee_percent         REAL NOT NULL,
        fixed_fee           REAL NOT NULL,
        supports_upi        INTEGER NOT NULL DEFAULT 0,
        supports_card       INTEGER NOT NULL DEFAULT 0,
        supports_netbanking INTEGER NOT NULL DEFAULT 0
    );

    -- ------------------------------------------------------------------ --
    --  transactions                                                        --
    -- ------------------------------------------------------------------ --
    CREATE TABLE IF NOT EXISTS transactions (
        id                TEXT PRIMARY KEY,
        idempotency_key   TEXT UNIQUE NOT NULL,
        amount            REAL NOT NULL,
        method            TEXT NOT NULL,
        merchant_id       TEXT NOT NULL,
        selected_gateway  TEXT,
        status            TEXT NOT NULL DEFAULT 'pending',
        error_code        TEXT,
        latency_ms        INTEGER,
        created_at        TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_tx_idempotency
        ON transactions(idempotency_key);

    CREATE INDEX IF NOT EXISTS idx_tx_created
        ON transactions(created_at DESC);

    -- ------------------------------------------------------------------ --
    --  attempts                                                            --
    -- ------------------------------------------------------------------ --
    CREATE TABLE IF NOT EXISTS attempts (
        id            TEXT PRIMARY KEY,
        tx_id         TEXT NOT NULL,
        gateway_id    TEXT NOT NULL,
        attempt_no    INTEGER NOT NULL,
        status        TEXT NOT NULL,
        latency_ms    INTEGER NOT NULL,
        response_code TEXT,
        created_at    TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_attempts_tx
        ON attempts(tx_id);

    -- ------------------------------------------------------------------ --
    --  gateway_stats (rolling EMA per gateway)                            --
    -- ------------------------------------------------------------------ --
    CREATE TABLE IF NOT EXISTS gateway_stats (
        gateway_id      TEXT PRIMARY KEY,
        success_rate    REAL NOT NULL,
        p95_latency_ms  REAL NOT NULL,
        avg_cost        REAL NOT NULL,
        sample_size     INTEGER NOT NULL DEFAULT 0,
        updated_at      TEXT NOT NULL
    );

    -- ------------------------------------------------------------------ --
    --  routing_decisions (full trace for explainability)                  --
    -- ------------------------------------------------------------------ --
    CREATE TABLE IF NOT EXISTS routing_decisions (
        tx_id                TEXT PRIMARY KEY,
        ranked_gateways_json TEXT NOT NULL,
        weights_json         TEXT NOT NULL,
        chosen_reason        TEXT NOT NULL
    );
    """)

    # Seed gateway catalogue
    gateways = [
        # id          name         active  fee%   fixed  upi  card  nb
        ("razorpay",  "Razorpay",  1,      2.0,   3.00,  1,   1,    1),
        ("stripe",    "Stripe",    1,      2.9,   0.30,  0,   1,    0),
        ("cashfree",  "Cashfree",  1,      1.9,   2.00,  1,   1,    1),
        ("payu",      "PayU",      1,      2.0,   2.50,  1,   1,    1),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO gateways VALUES (?,?,?,?,?,?,?,?)",
        gateways,
    )
    conn.commit()
    logger.info("Database initialised at %s", DB_PATH)


def reset_db(db_path: str = None):
    """Drop all tables and re-initialise. Useful for testing."""
    if db_path:
        reset_conn(db_path)
    conn = get_conn()
    conn.executescript("""
        DROP TABLE IF EXISTS routing_decisions;
        DROP TABLE IF EXISTS attempts;
        DROP TABLE IF EXISTS transactions;
        DROP TABLE IF EXISTS gateway_stats;
        DROP TABLE IF EXISTS gateways;
    """)
    conn.commit()
    init_db()
