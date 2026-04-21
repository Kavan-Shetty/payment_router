#!/usr/bin/env python3
"""
main.py
-------
Entry point for the Payment Gateway Router API server.

Usage
-----
    python main.py                        # default host=0.0.0.0 port=8000
    python main.py --port 9000
    python main.py --host 127.0.0.1 --port 8080
    python main.py --log-level DEBUG

Environment variables
---------------------
    ROUTER_HOST      override bind host
    ROUTER_PORT      override bind port
    ROUTER_DB_PATH   override SQLite database path (default: router.db)
    ROUTER_LOG_LEVEL override log level (DEBUG / INFO / WARNING)
"""

import argparse
import logging
import os
import sys


def main():
    parser = argparse.ArgumentParser(
        description="Payment Gateway Router — API Server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--host", default=os.environ.get("ROUTER_HOST", "0.0.0.0"),
        help="Bind host",
    )
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("ROUTER_PORT", 8000)),
        help="Bind port",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("ROUTER_LOG_LEVEL", "INFO").upper(),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    logger = logging.getLogger("main")
    logger.info("Starting Payment Gateway Router")
    logger.info("DB path : %s", os.environ.get("ROUTER_DB_PATH", "router.db"))
    logger.info("Bind    : http://%s:%d", args.host, args.port)
    logger.info("")
    logger.info("Endpoints:")
    logger.info("  POST  /payments/simulate")
    logger.info("  GET   /payments/{tx_id}")
    logger.info("  GET   /router/decision/{tx_id}")
    logger.info("  GET   /metrics/gateways")
    logger.info("  POST  /router/weights")
    logger.info("  POST  /gateways/{id}/toggle")
    logger.info("  GET   /gateways")
    logger.info("  GET   /health")
    logger.info("")

    from api.server import run_server
    run_server(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
