#!/usr/bin/env python3
"""
simulate.py
-----------
CLI batch simulator and load tester for the Payment Gateway Router.

Sends N payment simulation requests and prints a live progress summary,
then outputs a final report showing routing distribution and metrics.

Usage
-----
    python simulate.py                          # 20 UPI payments
    python simulate.py --count 100              # 100 payments
    python simulate.py --method card            # card payments
    python simulate.py --method netbanking      # netbanking payments
    python simulate.py --count 50 --workers 4  # concurrent load test
    python simulate.py --url http://localhost:9000  # custom server URL
    python simulate.py --demo                   # mixed-method demo run

The server must be running before you call this script:
    python main.py
"""

import argparse
import json
import time
import uuid
import sys
import os
import urllib.request
import urllib.error
import threading
from collections import defaultdict, Counter


BASE_URL = "http://127.0.0.1:8000"

# ANSI
RESET  = "\033[0m"
BOLD   = "\033[1m"
GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
DIM    = "\033[2m"


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------

def _post(url: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body).encode()
    req  = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except Exception:
            return exc.code, {"error": str(exc)}
    except Exception as exc:
        return 0, {"error": str(exc)}


# ---------------------------------------------------------------------------
# Single payment
# ---------------------------------------------------------------------------

def simulate_one(
    base_url: str,
    method: str = "upi",
    amount: float = None,
) -> dict:
    amount = amount or round(100 + (uuid.uuid4().int % 9900), 2)
    status, body = _post(f"{base_url}/payments/simulate", {
        "amount":          amount,
        "method":          method,
        "merchant_id":     f"merchant_{uuid.uuid4().int % 10}",
        "idempotency_key": str(uuid.uuid4()),
    })
    return {"http_status": status, **body}


# ---------------------------------------------------------------------------
# Batch runner
# ---------------------------------------------------------------------------

def run_batch(
    count: int,
    method: str,
    workers: int,
    base_url: str,
) -> list[dict]:
    results   = []
    lock      = threading.Lock()
    completed = [0]

    def _worker():
        while True:
            with lock:
                if completed[0] >= count:
                    return
                idx = completed[0]
                completed[0] += 1

            result = simulate_one(base_url, method)
            with lock:
                results.append(result)
                _print_progress(idx + 1, count, result)

    threads = [threading.Thread(target=_worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    return results


def _print_progress(current: int, total: int, result: dict):
    status  = result.get("status", "error")
    gateway = result.get("gateway_used", "?")
    latency = result.get("latency_ms", 0)
    colour  = GREEN if status == "success" else RED
    bar_filled = int((current / total) * 30)
    bar = f"{'█' * bar_filled}{'░' * (30 - bar_filled)}"
    sys.stdout.write(
        f"\r  [{bar}] {current:>4}/{total}  "
        f"{colour}{status:<8}{RESET}  "
        f"{CYAN}{gateway:<12}{RESET}  "
        f"{DIM}{latency}ms{RESET}      "
    )
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def print_report(results: list[dict], method: str, elapsed: float):
    total    = len(results)
    success  = sum(1 for r in results if r.get("status") == "success")
    failed   = total - success
    failovers = sum(1 for r in results if r.get("failover"))
    avg_lat  = sum(r.get("latency_ms", 0) for r in results) / total if total else 0
    avg_cost = sum(r.get("cost", 0) for r in results) / total if total else 0

    gw_counts = Counter(r.get("gateway_used", "unknown") for r in results)

    print(f"\n\n{BOLD}{CYAN}{'═' * 60}{RESET}")
    print(f"{BOLD}  Simulation Report — {method.upper()}{RESET}")
    print(f"{CYAN}{'═' * 60}{RESET}")
    print(f"  Total payments   : {BOLD}{total}{RESET}")
    print(f"  Success          : {GREEN}{success}{RESET}  ({success/total*100:.1f}%)")
    print(f"  Failed           : {RED}{failed}{RESET}  ({failed/total*100:.1f}%)")
    print(f"  Failovers        : {YELLOW}{failovers}{RESET}")
    print(f"  Avg latency      : {avg_lat:.0f}ms")
    print(f"  Avg cost         : ₹{avg_cost:.2f}")
    print(f"  Elapsed          : {elapsed:.1f}s")
    print(f"  Throughput       : {total/elapsed:.1f} payments/sec")
    print()
    print(f"{BOLD}  Routing Distribution{RESET}")
    print(f"  {'─' * 40}")
    for gw, cnt in gw_counts.most_common():
        pct = cnt / total * 100
        bar = f"{GREEN}{'█' * int(pct / 2)}{'░' * (50 - int(pct / 2))}{RESET}"
        print(f"  {gw:<12} {bar[:30]} {BOLD}{cnt:>4}{RESET}  ({pct:.1f}%)")

    print()
    print(f"{BOLD}  Sample Decision Trace{RESET}")
    print(f"  {'─' * 40}")
    sample = next((r for r in results if r.get("reason")), None)
    if sample:
        print(f"  TX    : {sample.get('tx_id', '')[:12]}…")
        print(f"  Reason: {DIM}{sample.get('reason', '')[:80]}…{RESET}")

    print(f"{CYAN}{'═' * 60}{RESET}\n")


# ---------------------------------------------------------------------------
# Demo: mixed method run
# ---------------------------------------------------------------------------

def run_demo(base_url: str):
    print(f"\n{BOLD}  Demo: Mixed-method batch (15 UPI + 10 card + 5 netbanking){RESET}\n")
    all_results = []
    for method, count in [("upi", 15), ("card", 10), ("netbanking", 5)]:
        print(f"  {BOLD}{method.upper()}{RESET}")
        results = run_batch(count, method, workers=2, base_url=base_url)
        all_results.extend(results)
    print_report(all_results, "mixed", elapsed=1)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Payment Gateway Router — Batch Simulator",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--count",   type=int, default=20,
                        help="Number of payments to simulate")
    parser.add_argument("--method",  default="upi",
                        choices=["upi", "card", "netbanking"],
                        help="Payment method")
    parser.add_argument("--workers", type=int, default=1,
                        help="Concurrent worker threads")
    parser.add_argument("--url",     default=BASE_URL,
                        help="Router API base URL")
    parser.add_argument("--demo",    action="store_true",
                        help="Run a mixed-method demo")
    args = parser.parse_args()

    # Check server is reachable
    try:
        req = urllib.request.Request(f"{args.url}/health")
        with urllib.request.urlopen(req, timeout=3) as resp:
            health = json.loads(resp.read())
            print(f"\n  {GREEN}✓{RESET} Server reachable — {health.get('transactions', 0)} existing transactions\n")
    except Exception as exc:
        print(f"\n  {RED}✗ Cannot reach server at {args.url}{RESET}")
        print(f"    Start it with: python main.py\n")
        sys.exit(1)

    if args.demo:
        run_demo(args.url)
        return

    print(f"  Simulating {BOLD}{args.count}{RESET} {args.method.upper()} payments "
          f"with {args.workers} worker(s)…\n")

    t0      = time.time()
    results = run_batch(args.count, args.method, args.workers, args.url)
    elapsed = time.time() - t0

    print_report(results, args.method, elapsed)


if __name__ == "__main__":
    main()
