"""CLI entry point: `python3 -m tools.hvac_afdd`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from tools.hvac_afdd.acquire import validate_ssh_host
from tools.hvac_afdd.engine import analyze_from_r2_live, analyze_from_sqlite, serialize_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.hvac_afdd",
        description="Deterministic read-only HVAC MBCx/AFDD diagnostic engine (pure Python 3 stdlib).",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", type=Path, help="Path to local frozen/live Home Assistant SQLite database.")
    src.add_argument("--r2-live", action="store_true", help="Stream read-only WAL snapshot via `ssh r2`.")
    parser.add_argument(
        "--whole-home-db",
        type=Path,
        default=None,
        help="Optional whole-home transitions SQLite database (with --db).",
    )
    parser.add_argument(
        "--fc03",
        type=Path,
        default=None,
        help="Optional raw FC03 CSV baseline path for register diff audit.",
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=None,
        help="Lookback hours (defaults to full anchor window for --db, or 48h for --r2-live).",
    )
    parser.add_argument("--ssh-host", default="r2", help="SSH host alias for --r2-live (default: r2).")
    parser.add_argument("--out", type=Path, default=None, help="Output JSON file path (default: stdout).")
    parser.add_argument("--compact", action="store_true", help="Emit minified single-line JSON.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.r2_live:
        try:
            ssh_host = validate_ssh_host(args.ssh_host)
        except ValueError as exc:
            parser.error(str(exc))
        hours = 48.0 if args.hours is None else args.hours
        report = analyze_from_r2_live(
            hours=hours,
            fc03_path=args.fc03,
            ssh_host=ssh_host,
        )
    else:
        report = analyze_from_sqlite(
            args.db,
            whole_home_db_path=args.whole_home_db,
            fc03_path=args.fc03,
            hours=args.hours,
        )
    payload = serialize_report(report, compact=args.compact)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
        if args.compact:
            sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
