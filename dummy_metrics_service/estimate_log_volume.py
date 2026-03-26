#!/usr/bin/env python3
"""
Estimate log throughput and disk usage for dummy_metrics_service/app.py.

Each service thread sleeps uniformly in [TICK_MIN, TICK_MAX] seconds between
log lines. Mean interval per line is (TICK_MIN + TICK_MAX) / 2.

Usage:
  python estimate_log_volume.py
  python estimate_log_volume.py --tick-min 0.01 --tick-max 0.1 --services 3
  TICK_MIN=0.5 TICK_MAX=2.0 SERVICES=auth,payments,orders python estimate_log_volume.py

Defaults match app.py (SimulatorConfig).
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Tuple


def _parse_services_arg(s: str) -> int:
    """Accept '3' or 'auth,payments,orders' (count comma-separated names)."""
    s = s.strip()
    if "," in s:
        return len([x for x in s.split(",") if x.strip()])
    return max(1, int(s))


def _env_or(name: str, default: str) -> str:
    return os.getenv(name, default)


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0 or unit == "TB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.2f} PB"


def compute(
    tick_min: float,
    tick_max: float,
    num_services: int,
    bytes_per_line: float,
) -> Tuple[float, float, float, float, float, float]:
    """
    Returns:
      mean_interval_s, logs_per_s_per_service, logs_per_s_total,
      logs_per_hour, logs_per_day, bytes_per_day
    """
    if tick_min <= 0 or tick_max <= 0:
        raise ValueError("TICK_MIN and TICK_MAX must be positive")
    if tick_min > tick_max:
        tick_min, tick_max = tick_max, tick_min
    mean_interval = (tick_min + tick_max) / 2.0
    per_service = 1.0 / mean_interval
    total_per_s = per_service * num_services
    per_hour = total_per_s * 3600.0
    per_day = total_per_s * 86400.0
    bytes_day = per_day * bytes_per_line
    return mean_interval, per_service, total_per_s, per_hour, per_day, bytes_day


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Estimate log volume for dummy_metrics_service (uniform sleep between ticks)."
    )
    parser.add_argument(
        "--tick-min",
        type=float,
        default=float(_env_or("TICK_MIN", "0.5")),
        help="TICK_MIN (default: env TICK_MIN or 0.5, same as app.py)",
    )
    parser.add_argument(
        "--tick-max",
        type=float,
        default=float(_env_or("TICK_MAX", "2.0")),
        help="TICK_MAX (default: env TICK_MAX or 2.0)",
    )
    parser.add_argument(
        "--services",
        type=str,
        default=_env_or("SERVICES", "auth,payments,orders"),
        help="Number of services, or comma-separated names (default: 3 services)",
    )
    parser.add_argument(
        "--bytes-per-line",
        type=float,
        default=450.0,
        help="Average JSON log line size in bytes (typical 300–600; default 450)",
    )

    args = parser.parse_args()
    n = _parse_services_arg(args.services)

    try:
        mean_i, lps_svc, lps_tot, lph, lpd, bpd = compute(
            args.tick_min, args.tick_max, n, args.bytes_per_line
        )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    # Instantaneous min/max rates (when sleep hits tick_max vs tick_min)
    r_min = n / args.tick_max  # slowest: longest sleep
    r_max = n / args.tick_min  # fastest: shortest sleep

    print("Log volume estimate (dummy_metrics_service)")
    print("=" * 50)
    print(f"  TICK_MIN / TICK_MAX:     {args.tick_min} / {args.tick_max} s")
    print(f"  Mean sleep interval:     {mean_i:.4f} s  (per log line, per service)")
    print(f"  Number of services:    {n}")
    print(f"  Bytes per line (assumed): {args.bytes_per_line:.0f}")
    print()
    print("Throughput (mean)")
    print(f"  Logs/s per service:    {lps_svc:.4f}")
    print(f"  Logs/s total:          {lps_tot:.4f}")
    print(f"  Logs/hour:             {lph:,.0f}")
    print(f"  Logs/day:              {lpd:,.0f}")
    print()
    print("Throughput (instantaneous range — uniform random sleep)")
    print(f"  Logs/s total (min):    {r_min:.4f}  (every service sleeps {args.tick_max}s)")
    print(f"  Logs/s total (max):    {r_max:.4f}  (every service sleeps {args.tick_min}s)")
    print()
    print("Disk (logs only — not Prometheus TSDB)")
    print(f"  Per day:               {human_bytes(bpd)}")
    print(f"  Per month (~30d):      {human_bytes(bpd * 30)}")
    print()
    print("Formulas")
    print("  mean_interval = (TICK_MIN + TICK_MAX) / 2")
    print("  logs/s per service ≈ 1 / mean_interval")
    print("  logs/s total ≈ N × logs/s per service")
    print()
    print("Note: Prometheus scrapes /metrics separately; log volume affects disk and")
    print("      any log stack (e.g. Loki), not scrape cardinality of metrics.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
