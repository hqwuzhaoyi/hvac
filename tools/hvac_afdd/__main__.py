"""CLI entry point: `python3 -m tools.hvac_afdd`."""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from tools.hvac_afdd.acquire import validate_ssh_host
from tools.hvac_afdd.domain import CST, DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C
from tools.hvac_afdd.engine import (
    analyze_from_r2_live,
    analyze_from_sqlite,
    evaluate_anomalies,
    serialize_report,
)

_PRECHECK_TTL_SEC = 86400.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.hvac_afdd",
        description="Deterministic read-only HVAC MBCx/AFDD diagnostic engine (pure Python 3 stdlib).",
    )
    src = parser.add_mutually_exclusive_group(required=False)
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
    parser.add_argument(
        "--study-threshold",
        type=float,
        default=DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
        help="Study steady-state under-temp alert threshold in °C (default: 3.0).",
    )
    parser.add_argument(
        "--precheck-anomaly",
        action="store_true",
        help="Watchdog precheck mode: exit 0 on trigger/new anomaly, exit 2 if nothing new, exit 1 on error.",
    )
    parser.add_argument(
        "--always-run-hour",
        type=int,
        default=None,
        help="CST hour (0..23) forcing --precheck-anomaly to exit 0 immediately before DB/SSH access.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Optional JSON fingerprint dedup state file with 24h TTL for --precheck-anomaly.",
    )
    parser.add_argument(
        "--now-cst",
        type=str,
        default=None,
        help="Optional ISO-8601 CST reference timestamp for deterministic --precheck-anomaly evaluation.",
    )
    return parser


def _resolve_now_cst(raw: str | None) -> datetime.datetime:
    if raw is None:
        return datetime.datetime.now(CST)
    dt = datetime.datetime.fromisoformat(raw)
    return dt.replace(tzinfo=CST) if dt.tzinfo is None else dt.astimezone(CST)


def _load_seen_state(path: Path) -> dict[str, float]:
    if not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(obj, dict) or not isinstance(obj.get("seen"), dict):
        return {}
    out: dict[str, float] = {}
    for fp, raw_ts in obj["seen"].items():
        if not isinstance(fp, str):
            continue
        try:
            ts = float(raw_ts)
        except (TypeError, ValueError):
            continue
        if math.isfinite(ts):
            out[fp] = ts
    return out


def _save_seen_state_atomic(path: Path, seen: dict[str, float]) -> None:
    if path.is_symlink():
        raise ValueError(f"--state-file must not be a symlink: {path}")
    if path.exists() and path.is_dir():
        raise ValueError(f"--state-file points to an existing directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"seen": dict(sorted(seen.items()))},
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _paths_overlap(a: Path, b: Path) -> bool:
    norm_a = os.path.abspath(os.path.normpath(str(a)))
    norm_b = os.path.abspath(os.path.normpath(str(b)))
    if norm_a == norm_b:
        return True
    if a.resolve(strict=False) == b.resolve(strict=False):
        return True
    if a.exists() and b.exists():
        try:
            return os.path.samefile(a, b)
        except OSError:
            return False
    return False


def _validate_io_paths(args: argparse.Namespace) -> None:
    write_targets: list[tuple[str, Path]] = []
    for flag, path in (("--state-file", args.state_file), ("--out", args.out)):
        if path is None:
            continue
        if path.is_symlink():
            raise ValueError(f"{flag} must not be a symlink: {path}")
        if path.exists() and path.is_dir():
            raise ValueError(f"{flag} points to an existing directory: {path}")
        write_targets.append((flag, path))

    if args.state_file is not None and args.out is not None and _paths_overlap(args.state_file, args.out):
        raise ValueError(f"--state-file and --out must not collide: {args.state_file} vs {args.out}")

    read_inputs: list[tuple[str, Path]] = [
        (flag, path)
        for flag, path in (
            ("--db", args.db),
            ("--whole-home-db", args.whole_home_db),
            ("--fc03", args.fc03),
        )
        if path is not None
    ]
    for w_flag, w_path in write_targets:
        for r_flag, r_path in read_inputs:
            if _paths_overlap(w_path, r_path):
                raise ValueError(f"{w_flag} must not collide with {r_flag}: {w_path} vs {r_path}")


def _write_output(payload: str, out_path: Path | None, *, append_newline: bool) -> None:
    if out_path is not None:
        if out_path.is_symlink():
            raise ValueError(f"--out must not be a symlink: {out_path}")
        if out_path.exists() and out_path.is_dir():
            raise ValueError(f"--out points to an existing directory: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        text = payload + ("\n" if append_newline else "")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", suffix=".tmp", dir=str(out_path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, out_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    else:
        sys.stdout.write(payload)
        if append_newline:
            sys.stdout.write("\n")
        sys.stdout.flush()


def _run_precheck(args: argparse.Namespace) -> int:
    if not math.isfinite(args.study_threshold) or args.study_threshold <= 0.0:
        raise ValueError(f"--study-threshold must be positive finite, got {args.study_threshold!r}")
    if args.always_run_hour is not None and not (0 <= args.always_run_hour <= 23):
        raise ValueError(f"--always-run-hour must be in 0..23, got {args.always_run_hour!r}")
    _validate_io_paths(args)
    now_dt = _resolve_now_cst(args.now_cst)

    # Short-circuit BEFORE any DB/SSH/acquisition work when CST hour matches --always-run-hour.
    if args.always_run_hour is not None and now_dt.hour == args.always_run_hour:
        out_obj: dict[str, Any] = {
            "trigger": True,
            "reason": "always_run_hour",
            "hour_cst": now_dt.hour,
            "new_anomalies": [],
        }
        _write_output(serialize_report(out_obj, compact=True), args.out, append_newline=True)
        return 0

    if not args.r2_live and args.db is None:
        raise ValueError("one of the arguments --db --r2-live is required")

    if args.r2_live:
        ssh_host = validate_ssh_host(args.ssh_host)
        hours = 48.0 if args.hours is None else args.hours
        report = analyze_from_r2_live(
            hours=hours,
            fc03_path=args.fc03,
            ssh_host=ssh_host,
            study_threshold_c=args.study_threshold,
        )
    else:
        report = analyze_from_sqlite(
            args.db,
            whole_home_db_path=args.whole_home_db,
            fc03_path=args.fc03,
            hours=args.hours,
            study_threshold_c=args.study_threshold,
        )

    anomalies = evaluate_anomalies(report)
    seen = _load_seen_state(args.state_file) if args.state_file is not None else {}
    now_ts = now_dt.timestamp()
    active_seen = {
        fp: ts for fp, ts in seen.items() if 0.0 <= (now_ts - ts) < _PRECHECK_TTL_SEC
    }
    new_anomalies = [a for a in anomalies if a["fingerprint"] not in active_seen]
    suppressed_seen_count = len(anomalies) - len(new_anomalies)

    if new_anomalies:
        out_obj = {
            "trigger": True,
            "reason": "new_anomalies",
            "new_anomalies": new_anomalies,
            "suppressed_seen_count": suppressed_seen_count,
        }
        rc = 0
    else:
        out_obj = {
            "trigger": False,
            "reason": "no_new_anomalies",
            "new_anomalies": [],
            "suppressed_seen_count": suppressed_seen_count,
        }
        rc = 2

    # Deliver and flush output BEFORE committing seen-state so output errors never drop anomalies.
    _write_output(serialize_report(out_obj, compact=True), args.out, append_newline=True)

    if args.state_file is not None:
        for item in new_anomalies:
            active_seen[item["fingerprint"]] = float(now_ts)
        _save_seen_state_atomic(args.state_file, active_seen)

    return rc


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    precheck_requested = "--precheck-anomaly" in raw_argv
    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        if precheck_requested:
            return 1 if exc.code else 0
        raise
    if args.precheck_anomaly:
        try:
            return _run_precheck(args)
        except Exception as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 1

    if not args.r2_live and args.db is None:
        parser.error("one of the arguments --db --r2-live is required")
    if not math.isfinite(args.study_threshold) or args.study_threshold <= 0.0:
        parser.error("--study-threshold must be a positive finite number")
    if args.always_run_hour is not None and not (0 <= args.always_run_hour <= 23):
        parser.error("--always-run-hour must be between 0 and 23")
    try:
        _validate_io_paths(args)
    except ValueError as exc:
        parser.error(str(exc))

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
            study_threshold_c=args.study_threshold,
        )
    else:
        report = analyze_from_sqlite(
            args.db,
            whole_home_db_path=args.whole_home_db,
            fc03_path=args.fc03,
            hours=args.hours,
            study_threshold_c=args.study_threshold,
        )
    payload = serialize_report(report, compact=args.compact)
    _write_output(payload, args.out, append_newline=bool(args.compact and args.out is None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
