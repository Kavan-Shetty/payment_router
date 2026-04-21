"""
dashboard/cli.py
----------------
Live terminal dashboard using raw ANSI escape codes.
Zero external dependencies — works anywhere Python runs.

Layout
------
  ┌─────────────────── Payment Router Dashboard ───────────────────┐
  │  Summary bar: total | success | failed | failovers             │
  ├──────────────────────────────────────────────────────────────── │
  │  Gateway Metrics table (live rolling stats)                    │
  ├──────────────────────────────────────────────────────────────── │
  │  Recent Transactions (last 15)                                 │
  ├──────────────────────────────────────────────────────────────── │
  │  Routing Weights                                               │
  └────────────────────────────────────────────────────────────────┘

Usage
-----
    python -m dashboard.cli               # refresh every 1s
    python -m dashboard.cli --interval 2  # refresh every 2s
    python -m dashboard.cli --once        # print once and exit
"""

import sys
import time
import argparse
import logging
from datetime import datetime, timezone

from db.models import get_conn, init_db
from metrics.service import get_summary
from router.engine import get_weights

# ANSI colour helpers
RESET  = "\033[0m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
RED    = "\033[91m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
WHITE  = "\033[97m"
BLUE   = "\033[94m"

BAR_WIDTH = 72   # total dashboard width


def _clear():
    sys.stdout.write("\033[H\033[2J")
    sys.stdout.flush()


def _hr(char="─"):
    return char * BAR_WIDTH


def _center(text: str, width: int = BAR_WIDTH) -> str:
    """Centre text, stripping ANSI codes for width calculation."""
    import re
    clean = re.sub(r"\033\[[0-9;]*m", "", text)
    pad = max(0, width - len(clean))
    return " " * (pad // 2) + text + " " * (pad - pad // 2)


def _colour_rate(rate: float) -> str:
    pct = rate * 100
    colour = GREEN if pct >= 90 else (YELLOW if pct >= 80 else RED)
    return f"{colour}{pct:5.1f}%{RESET}"


def _colour_status(status: str) -> str:
    if status == "success":
        return f"{GREEN}success{RESET}"
    return f"{RED}{status}{RESET}"


def _bar(rate: float, width: int = 20) -> str:
    filled = int(rate * width)
    colour = GREEN if rate >= 0.90 else (YELLOW if rate >= 0.80 else RED)
    return f"{colour}{'█' * filled}{'░' * (width - filled)}{RESET}"


def _weight_bar(value: float, width: int = 30) -> str:
    filled = int(value * width)
    return f"{CYAN}{'▓' * filled}{'░' * (width - filled)}{RESET}"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_dashboard() -> str:
    lines = []
    now   = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    conn  = get_conn()

    # ---- Header -----------------------------------------------------------
    lines.append(f"{BOLD}{CYAN}{_hr('═')}{RESET}")
    lines.append(_center(f"{BOLD}{WHITE}⬡  Payment Gateway Router — Live Dashboard{RESET}"))
    lines.append(_center(f"{DIM}{now}{RESET}"))
    lines.append(f"{CYAN}{_hr('═')}{RESET}")

    # ---- Summary -----------------------------------------------------------
    summary = get_summary()
    total   = summary["total_transactions"]
    success = summary["success_count"]
    failed  = summary["failed_count"]
    failovs = summary["failover_count"]
    overall = summary["overall_success_rate"]

    lines.append("")
    lines.append(
        f"  {BOLD}Total{RESET} {WHITE}{total:>6}{RESET}   "
        f"{BOLD}Success{RESET} {GREEN}{success:>6}{RESET}   "
        f"{BOLD}Failed{RESET} {RED}{failed:>6}{RESET}   "
        f"{BOLD}Failovers{RESET} {YELLOW}{failovs:>5}{RESET}   "
        f"{BOLD}Overall rate{RESET} {_colour_rate(overall)}"
    )
    lines.append("")

    # ---- Gateway metrics table --------------------------------------------
    lines.append(f"{BOLD}{BLUE}  Gateway Metrics{RESET}")
    lines.append(f"  {_hr('─')[:68]}")

    col = f"  {'Gateway':<12} {'Success Rate':<22} {'P95 Latency':>12} {'Avg Cost':>10} {'Samples':>8}"
    lines.append(f"{BOLD}{DIM}{col}{RESET}")
    lines.append(f"  {_hr('─')[:68]}")

    for gw_id, stats in summary["gateways"].items():
        sr    = stats["success_rate"]
        lat   = stats["p95_latency_ms"]
        cost  = stats["avg_cost"]
        n     = stats["sample_size"]
        lines.append(
            f"  {gw_id.capitalize():<12} "
            f"{_bar(sr)} {_colour_rate(sr)} "
            f"{YELLOW}{lat:>8.0f}ms{RESET} "
            f"{CYAN}₹{cost:>7.2f}{RESET} "
            f"{DIM}{n:>8}{RESET}"
        )

    lines.append("")

    # ---- Recent transactions ----------------------------------------------
    lines.append(f"{BOLD}{BLUE}  Recent Transactions (last 15){RESET}")
    lines.append(f"  {_hr('─')[:68]}")

    txn_col = (
        f"  {'TX ID':<10} {'Method':<12} {'Amount':>8} "
        f"{'Gateway':<12} {'Status':<18} {'Latency':>9}"
    )
    lines.append(f"{BOLD}{DIM}{txn_col}{RESET}")
    lines.append(f"  {_hr('─')[:68]}")

    rows = conn.execute(
        "SELECT * FROM transactions ORDER BY created_at DESC LIMIT 15"
    ).fetchall()

    if not rows:
        lines.append(f"  {DIM}No transactions yet.  Run simulate.py to generate some.{RESET}")
    else:
        for tx in rows:
            lines.append(
                f"  {tx['id'][:8]:<10} "
                f"{tx['method']:<12} "
                f"₹{tx['amount']:>7.2f} "
                f"{tx['selected_gateway'] or '—':<12} "
                f"{_colour_status(tx['status']):<28} "
                f"{tx['latency_ms'] or 0:>6}ms"
            )

    lines.append("")

    # ---- Routing weights --------------------------------------------------
    lines.append(f"{BOLD}{BLUE}  Routing Weights{RESET}")
    lines.append(f"  {_hr('─')[:68]}")
    weights = get_weights()
    for key, val in weights.items():
        lines.append(
            f"  {key:<10} {_weight_bar(val)} {BOLD}{val:.2f}{RESET}"
        )

    lines.append("")
    lines.append(f"{DIM}{_hr('─')}{RESET}")
    lines.append(f"  {DIM}Ctrl+C to exit  |  weights: POST /router/weights  |  toggle: POST /gateways/{{id}}/toggle{RESET}")
    lines.append(f"{DIM}{_hr('─')}{RESET}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Payment Router CLI Dashboard")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="Refresh interval in seconds (default: 1)")
    parser.add_argument("--once", action="store_true",
                        help="Print once and exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    init_db()

    if args.once:
        print(render_dashboard())
        return

    try:
        while True:
            _clear()
            print(render_dashboard())
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"\n{DIM}Dashboard stopped.{RESET}")


if __name__ == "__main__":
    main()
