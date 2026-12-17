"""Boundary acquisition, read-only WAL SQLite queries, R2 streaming, and timeline segmentation."""

from __future__ import annotations

import csv
import datetime
import gzip
import json
import math
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote

from tools.hvac_afdd.domain import (
    CORE_ENTITIES,
    CST,
    DISABLED_BY_INTEGRATION_REGISTERS,
    H6_AUTOMATION_ENTITIES,
    KNOWN_HVAC_INTERNAL_ENTITIES,
    OCCUPANCY_SENSOR_ROOMS,
    ZONES,
    AcquiredDataset,
    ContinuousSegment,
    FC03Baseline,
    HAEvent,
    StateSample,
    all_required_entity_ids,
)

R2_HA_DIR = "/home/prajna/workspace/hass"
R2_DB_PATH = f"{R2_HA_DIR}/home-assistant_v2.db"
R2_ENTITY_REG_PATH = f"{R2_HA_DIR}/.storage/core.entity_registry"

_TARGET_EVENT_TYPES: tuple[str, ...] = (
    "call_service",
    "automation_triggered",
    "homeassistant_start",
    "homeassistant_stop",
    "script_started",
)

# Discrete/stateful entities whose last value prior to window_start_ts should be carried in causally.
_PRE_WINDOW_CARRY_ENTITIES: tuple[str, ...] = (
    CORE_ENTITIES["connection"],
    CORE_ENTITIES["home_mode_1034"],
    CORE_ENTITIES["run_mode_1041"],
    CORE_ENTITIES["heating_setpoint_1062"],
    CORE_ENTITIES["fan_speed_1047"],
    CORE_ENTITIES["hydronic_1143"],
    CORE_ENTITIES["whole_home_presence"],
    CORE_ENTITIES["apple_home_presence"],
    CORE_ENTITIES["dual_away_confirmed"],
    CORE_ENTITIES["lock_opened_event"],
    CORE_ENTITIES["weather_fallback"],
    *OCCUPANCY_SENSOR_ROOMS.keys(),
    *(z.climate_entity_legacy for z in ZONES),
    *(z.setpoint_entity for z in ZONES),
    *(z.temp_entity for z in ZONES),
)

_EPISODE_ORIGIN_ENTITIES: tuple[str, ...] = (
    CORE_ENTITIES["home_mode_1034"],
    CORE_ENTITIES["run_mode_1041"],
    CORE_ENTITIES["hydronic_1143"],
)

_SSH_HOST_RE = re.compile(r"\A(?:[A-Za-z0-9][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def validate_ssh_host(ssh_host: str) -> str:
    """Validate SSH destination strictly against option injection, whitespace, and control chars."""
    if not isinstance(ssh_host, str) or not _SSH_HOST_RE.match(ssh_host):
        raise ValueError(f"Invalid SSH host destination: {ssh_host!r}")
    return ssh_host

_CORE_CONTINUITY_ENTITIES: tuple[str, ...] = (
    CORE_ENTITIES["proc_air_temp_1029"],
    CORE_ENTITIES["stage_1048"],
    CORE_ENTITIES["stage_word_1050"],
    CORE_ENTITIES["supply_water_1057"],
    CORE_ENTITIES["return_water_1060"],
    *(z.temp_entity for z in ZONES),
)

_KEEP_ATTR_KEYS = frozenset({"temperature", "pressure", "event_type", "操作方式"})

# Remote script executed via `ssh <host> python3 -`. Strictly read-only, zero files written on R2.
_R2_LIVE_SCRIPT = r'''
import datetime
import gzip
import json
import math
import os
import sqlite3
import sys

DB_PATH = "/home/prajna/workspace/hass/home-assistant_v2.db"
ENTITY_REG_PATH = "/home/prajna/workspace/hass/.storage/core.entity_registry"
TZ = datetime.timezone(datetime.timedelta(hours=8))

params = json.loads(sys.stdin.read())
hours = float(params["hours"])
target_eids = list(params["target_eids"])
pre_eids = list(params["pre_eids"])
origin_eids = set(params.get("origin_eids", []))
hydronic_eid = str(params.get("hydronic_eid", ""))
event_types = list(params["event_types"])


def _norm_origin(eid, state):
    if state is None:
        return None
    s = str(state).strip()
    if not s or s in ("unavailable", "unknown"):
        return None
    if eid == hydronic_eid:
        try:
            v = float(s)
        except ValueError:
            return None
        if not math.isfinite(v):
            return None
        return "1" if v >= 0.5 else "0"
    return s

hvac_registry = []
extra_hvac_eids = []
if os.path.exists(ENTITY_REG_PATH):
    with open(ENTITY_REG_PATH, "r", encoding="utf-8") as f:
        reg_entities = json.load(f).get("data", {}).get("entities", [])
    for ent in reg_entities:
        if ent.get("platform") == "hvac_modbus":
            eid = ent["entity_id"]
            hvac_registry.append({
                "entity_id": eid,
                "unique_id": ent.get("unique_id"),
                "disabled_by": ent.get("disabled_by"),
            })
            if ent.get("disabled_by") is None:
                extra_hvac_eids.append(eid)

all_eids = sorted(set(target_eids) | set(extra_hvac_eids))

conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5.0)
conn.execute("PRAGMA query_only = ON")
conn.execute("PRAGMA busy_timeout = 5000")
cur = conn.cursor()

window_end_ts = cur.execute("SELECT MAX(last_updated_ts) FROM states").fetchone()[0]
if window_end_ts is None:
    raise RuntimeError("R2 Recorder states table is empty")
window_end_ts = float(window_end_ts)
# Compute boundary explicitly with +08:00 timezone awareness in Python (never SQLite strftime).
end_dt = datetime.datetime.fromtimestamp(window_end_ts, TZ)
start_dt = end_dt - datetime.timedelta(hours=hours)
window_start_ts = start_dt.timestamp()

meta_rows = cur.execute("SELECT entity_id, metadata_id FROM states_meta").fetchall()
eid_to_mid = {eid: mid for eid, mid in meta_rows}
mid_to_eid = {mid: eid for eid, mid in meta_rows}

mids = sorted(eid_to_mid[e] for e in all_eids if e in eid_to_mid)
state_rows = []
if mids:
    ph = ",".join("?" for _ in mids)
    state_rows = cur.execute(
        f"SELECT metadata_id, last_updated_ts, state, attributes_id "
        f"FROM states WHERE metadata_id IN ({ph}) AND last_updated_ts BETWEEN ? AND ? "
        f"ORDER BY metadata_id, last_updated_ts",
        (*mids, window_start_ts, window_end_ts),
    ).fetchall()

pre_rows = []
for eid in pre_eids:
    mid = eid_to_mid.get(eid)
    if mid is None:
        continue
    if eid in origin_eids:
        best = None
        target_norm = None
        for row in cur.execute(
            "SELECT metadata_id, last_updated_ts, state, attributes_id "
            "FROM states WHERE metadata_id=? AND last_updated_ts < ? "
            "ORDER BY last_updated_ts DESC",
            (mid, window_start_ts),
        ):
            if best is None:
                best = row
                target_norm = _norm_origin(eid, row[2])
                if target_norm is None:
                    break
            elif _norm_origin(eid, row[2]) == target_norm:
                best = row
            else:
                break
        if best is not None:
            pre_rows.append(best)
    else:
        row = cur.execute(
            "SELECT metadata_id, last_updated_ts, state, attributes_id "
            "FROM states WHERE metadata_id=? AND last_updated_ts < ? "
            "ORDER BY last_updated_ts DESC LIMIT 1",
            (mid, window_start_ts),
        ).fetchone()
        if row is not None:
            pre_rows.append(row)

combined_rows = pre_rows + state_rows
attr_ids = sorted({r[3] for r in combined_rows if r[3] is not None})
attrs = {}
if attr_ids:
    for i in range(0, len(attr_ids), 900):
        chunk = attr_ids[i : i + 900]
        ph_a = ",".join("?" for _ in chunk)
        for aid, js in cur.execute(
            f"SELECT attributes_id, shared_attrs FROM state_attributes WHERE attributes_id IN ({ph_a})",
            chunk,
        ).fetchall():
            attrs[str(aid)] = js

ph_et = ",".join("?" for _ in event_types)
et_rows = cur.execute(
    f"SELECT event_type_id, event_type FROM event_types WHERE event_type IN ({ph_et})",
    event_types,
).fetchall()
et_id_to_name = {etid: name for etid, name in et_rows}
event_rows = []
event_data = {}
if et_id_to_name:
    ph_id = ",".join("?" for _ in et_id_to_name)
    event_rows = cur.execute(
        f"SELECT event_type_id, time_fired_ts, data_id "
        f"FROM events WHERE event_type_id IN ({ph_id}) AND time_fired_ts BETWEEN ? AND ? "
        f"ORDER BY time_fired_ts, event_id",
        (*sorted(et_id_to_name.keys()), window_start_ts - 3600.0, window_end_ts),
    ).fetchall()
    dids = sorted({r[2] for r in event_rows if r[2] is not None})
    for i in range(0, len(dids), 900):
        chunk = dids[i : i + 900]
        ph_d = ",".join("?" for _ in chunk)
        for did, sd in cur.execute(
            f"SELECT data_id, shared_data FROM event_data WHERE data_id IN ({ph_d})",
            chunk,
        ).fetchall():
            event_data[str(did)] = sd

# Stream whole-home transitions grouped by metadata_id without writing anything to R2.
wh_transitions = {}
last_mid = None
last_valid = None
cur_ts = []
for mid, ts, st in cur.execute(
    "SELECT metadata_id, last_updated_ts, state FROM states "
    "WHERE last_updated_ts BETWEEN ? AND ? "
    "ORDER BY metadata_id, last_updated_ts",
    (window_start_ts, window_end_ts),
).fetchall():
    if mid != last_mid:
        if last_mid is not None and len(cur_ts) >= 2:
            eid = mid_to_eid.get(last_mid)
            if eid is not None:
                wh_transitions[eid] = cur_ts
        last_mid = mid
        last_valid = None
        cur_ts = []
    if st in ("unavailable", "unknown", None):
        continue
    if st != last_valid:
        if last_valid is not None:
            cur_ts.append(ts)
        last_valid = st
if last_mid is not None and len(cur_ts) >= 2:
    eid = mid_to_eid.get(last_mid)
    if eid is not None:
        wh_transitions[eid] = cur_ts

conn.close()

payload = {
    "window_start_ts": window_start_ts,
    "window_end_ts": window_end_ts,
    "hvac_registry": hvac_registry,
    "mid_to_eid": {str(mid): mid_to_eid[mid] for mid in mids if mid in mid_to_eid},
    "states": combined_rows,
    "attrs": attrs,
    "events": [[et_id_to_name[r[0]], r[1], r[2]] for r in event_rows if r[0] in et_id_to_name],
    "event_data": event_data,
    "whole_home_transitions": wh_transitions,
}
raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
sys.stdout.buffer.write(gzip.compress(raw, compresslevel=6))
'''


def open_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """Open SQLite database strictly read-only with WAL awareness (never immutable=1)."""
    resolved = db_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def parse_fc03_csv(csv_path: Path) -> FC03Baseline:
    """Parse raw 165-frame FC03 CSV baseline strictly read-only."""
    resolved = csv_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"FC03 baseline CSV not found: {resolved}")
    with resolved.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"FC03 baseline CSV is empty: {resolved}")
    addrs = tuple(sorted(int(k) for k in rows[0].keys() if k.isdigit()))
    raw_series: dict[int, tuple[int, ...]] = {
        addr: tuple(int(row[str(addr)]) for row in rows)
        for addr in addrs
    }
    return FC03Baseline(frame_count=len(rows), addresses=addrs, raw_series=raw_series)


def _parse_numeric(state_text: str | None) -> float | None:
    if state_text in (None, "", "unavailable", "unknown"):
        return None
    try:
        return float(state_text)
    except ValueError:
        return None


def _parse_attrs_map(raw_attrs: dict[str, str]) -> dict[str, dict[str, Any]]:
    parsed: dict[str, dict[str, Any]] = {}
    for aid_key, js in raw_attrs.items():
        if not js:
            continue
        try:
            obj = json.loads(js)
        except Exception:
            continue
        if isinstance(obj, dict):
            kept = {k: obj[k] for k in _KEEP_ATTR_KEYS if k in obj}
            if kept:
                parsed[aid_key] = kept
    return parsed


def _parse_event_data_map(raw_data: dict[str, str]) -> dict[str, dict[str, Any]]:
    parsed: dict[str, dict[str, Any]] = {}
    for did_key, js in raw_data.items():
        if not js:
            continue
        try:
            obj = json.loads(js)
        except Exception:
            continue
        if isinstance(obj, dict):
            parsed[did_key] = obj
    return parsed


def _build_series_from_rows(
    rows: Sequence[Sequence[Any]],
    mid_to_eid: dict[str, str],
    attrs_by_id: dict[str, dict[str, Any]],
) -> dict[str, tuple[StateSample, ...]]:
    grouped: dict[str, list[StateSample]] = {}
    for mid, ts, st, aid in rows:
        eid = mid_to_eid.get(str(mid))
        if eid is None:
            continue
        attrs = attrs_by_id.get(str(aid), {}) if aid is not None else {}
        grouped.setdefault(eid, []).append(
            StateSample(
                ts=float(ts),
                state_text=st,
                numeric=_parse_numeric(st),
                attrs=attrs,
            )
        )
    out: dict[str, tuple[StateSample, ...]] = {}
    for eid, samples in grouped.items():
        samples.sort(key=lambda s: s.ts)
        out[eid] = tuple(samples)
    return out


def segment_timeline(
    window_start_ts: float,
    window_end_ts: float,
    events: Sequence[HAEvent],
    conn_samples: Sequence[StateSample],
    core_numeric_timestamps: Sequence[float],
    *,
    min_segment_sec: float = 60.0,
) -> tuple[tuple[ContinuousSegment, ...], tuple[tuple[float, float], ...]]:
    """Split [window_start_ts, window_end_ts] on HA restarts, Modbus drops, and >60s gaps."""
    bad: list[tuple[float, float, str]] = []

    stop_t: float | None = None
    for ev in sorted(events, key=lambda e: e.ts):
        if ev.event_type == "homeassistant_stop":
            stop_t = ev.ts
        elif ev.event_type == "homeassistant_start" and stop_t is not None:
            bad.append((stop_t - 10.0, ev.ts + 20.0, "ha_restart"))
            stop_t = None

    down_t: float | None = None
    conn_sorted = sorted(conn_samples, key=lambda s: s.ts)
    for idx, sample in enumerate(conn_sorted):
        if sample.ts < window_start_ts - 120.0 or sample.ts > window_end_ts:
            continue
        if sample.state_text != "connected":
            if down_t is None:
                down_t = sample.ts
        else:
            if down_t is not None:
                bad.append((down_t - 10.0, sample.ts + 20.0, "modbus_disconnect"))
                down_t = None
            elif idx > 0 or sample.ts > (window_start_ts + 5.0):
                # Connected state row mid-stream indicates an integration reload.
                bad.append((sample.ts - 15.0, sample.ts + 20.0, "integration_reload"))
    if down_t is not None:
        bad.append((down_t - 10.0, window_end_ts, "modbus_disconnect_open"))

    ts_sorted = sorted(t for t in core_numeric_timestamps if window_start_ts <= t <= window_end_ts)
    for i in range(1, len(ts_sorted)):
        gap = ts_sorted[i] - ts_sorted[i - 1]
        if gap > 60.0:
            bad.append((ts_sorted[i - 1], ts_sorted[i], f"joint_gap_{gap:.1f}s"))

    bad.sort(key=lambda item: (item[0], item[1]))
    merged: list[list[Any]] = []
    for a, b, reason in bad:
        if not merged or a > merged[-1][1]:
            merged.append([a, b, [reason]])
        else:
            merged[-1][1] = max(merged[-1][1], b)
            if reason not in merged[-1][2]:
                merged[-1][2].append(reason)

    segments: list[ContinuousSegment] = []
    cur_t = window_start_ts
    for a, b, reasons in merged:
        if b <= window_start_ts:
            continue
        if a > cur_t + min_segment_sec:
            end_seg = min(a, window_end_ts)
            if end_seg > cur_t + min_segment_sec:
                segments.append(
                    ContinuousSegment(
                        seg_id=len(segments) + 1,
                        start_ts=cur_t,
                        end_ts=end_seg,
                        break_reasons=tuple(reasons),
                    )
                )
        cur_t = max(cur_t, b)
    if window_end_ts > cur_t + min_segment_sec:
        segments.append(
            ContinuousSegment(
                seg_id=len(segments) + 1,
                start_ts=cur_t,
                end_ts=window_end_ts,
                break_reasons=("window_end",),
            )
        )

    bad_pairs = tuple((float(a), float(b)) for a, b, _ in merged)
    return tuple(segments), bad_pairs


def _extract_transitions_from_sqlite(
    conn: sqlite3.Connection,
    t_start: float,
    t_end: float,
) -> dict[str, tuple[float, ...]]:
    """Extract consecutive-deduplicated transition timestamps across all entities in SQLite."""
    cur = conn.cursor()
    tables = {
        r[0]
        for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    table = "states_3d" if "states_3d" in tables else "states"
    mid_to_eid = dict(cur.execute("SELECT metadata_id, entity_id FROM states_meta").fetchall())
    transitions: dict[str, tuple[float, ...]] = {}
    last_mid: int | None = None
    last_valid: str | None = None
    cur_ts: list[float] = []
    for mid, ts, st in cur.execute(
        f"SELECT metadata_id, last_updated_ts, state FROM {table} "
        f"WHERE last_updated_ts BETWEEN ? AND ? ORDER BY metadata_id, last_updated_ts",
        (t_start, t_end),
    ):
        if mid != last_mid:
            if last_mid is not None and len(cur_ts) >= 2:
                eid = mid_to_eid.get(last_mid)
                if eid is not None:
                    transitions[eid] = tuple(cur_ts)
            last_mid = mid
            last_valid = None
            cur_ts = []
        if st in ("unavailable", "unknown", None):
            continue
        if st != last_valid:
            if last_valid is not None:
                cur_ts.append(float(ts))
            last_valid = st
    if last_mid is not None and len(cur_ts) >= 2:
        eid = mid_to_eid.get(last_mid)
        if eid is not None:
            transitions[eid] = tuple(cur_ts)
    return transitions


def _resolve_hvac_internal_set(
    hvac_registry: Sequence[dict[str, Any]],
) -> frozenset[str]:
    dynamic = {str(item["entity_id"]) for item in hvac_registry if item.get("entity_id")}
    return frozenset(set(KNOWN_HVAC_INTERNAL_ENTITIES) | dynamic | set(H6_AUTOMATION_ENTITIES.values()))


def _default_registry_from_states_meta(eid_to_mid: dict[str, int]) -> tuple[dict[str, Any], ...]:
    """Synthesize registry metadata cleanly when running offline without .storage."""
    disabled_set = set(DISABLED_BY_INTEGRATION_REGISTERS.values())
    eids = {
        eid
        for eid in eid_to_mid
        if eid in KNOWN_HVAC_INTERNAL_ENTITIES and not eid.startswith(("automation.", "script."))
    } | disabled_set
    return tuple(
        {
            "entity_id": eid,
            "disabled_by": "integration" if eid in disabled_set else None,
        }
        for eid in sorted(eids)
    )


def _normalize_origin_state(eid: str, state: str | None) -> str | None:
    """Normalize state value for episode-origin equivalence (merging '1'/'1.0' on 1143)."""
    if state is None:
        return None
    cleaned = str(state).strip()
    if not cleaned or cleaned in ("unavailable", "unknown"):
        return None
    if eid == CORE_ENTITIES["hydronic_1143"]:
        try:
            val = float(cleaned)
        except ValueError:
            return None
        if not math.isfinite(val):
            return None
        return "1" if val >= 0.5 else "0"
    return cleaned


def _assemble_dataset(
    *,
    source: str,
    window_start_ts: float,
    window_end_ts: float,
    series: dict[str, tuple[StateSample, ...]],
    events: tuple[HAEvent, ...],
    whole_home_transitions: dict[str, tuple[float, ...]],
    hvac_registry: tuple[dict[str, Any], ...],
    fc03: FC03Baseline | None,
    whole_home_start_ts: float | None = None,
) -> AcquiredDataset:
    hvac_enabled = {
        str(item["entity_id"])
        for item in hvac_registry
        if item.get("entity_id") and item.get("disabled_by") is None
    }
    continuity_eids = hvac_enabled or set(_CORE_CONTINUITY_ENTITIES)
    core_ts: list[float] = []
    for eid in continuity_eids:
        for s in series.get(eid, ()):
            if s.state_text not in (None, "", "unavailable", "unknown") and window_start_ts <= s.ts <= window_end_ts:
                core_ts.append(s.ts)

    conn_samples = series.get(CORE_ENTITIES["connection"], ())
    segments, bad_intervals = segment_timeline(
        window_start_ts,
        window_end_ts,
        events,
        conn_samples,
        core_ts,
    )
    return AcquiredDataset(
        source=source,
        window_start_ts=window_start_ts,
        window_end_ts=window_end_ts,
        segments=segments,
        bad_intervals=bad_intervals,
        series=series,
        events=events,
        whole_home_transitions=whole_home_transitions,
        hvac_internal_entities=_resolve_hvac_internal_set(hvac_registry),
        hvac_registry_entities=hvac_registry,
        fc03=fc03,
        whole_home_start_ts=whole_home_start_ts,
    )


def acquire_from_sqlite(
    db_path: Path | str,
    *,
    whole_home_db_path: Path | str | None = None,
    fc03_path: Path | str | None = None,
    hours: float | None = None,
) -> AcquiredDataset:
    """Read local frozen or live HA Recorder SQLite via single read-only WAL connection."""
    db = Path(db_path)
    fc03 = parse_fc03_csv(Path(fc03_path)) if fc03_path is not None else None

    conn = open_sqlite_readonly(db)
    try:
        cur = conn.cursor()
        max_row = cur.execute("SELECT MAX(last_updated_ts), MIN(last_updated_ts) FROM states").fetchone()
        if max_row is None or max_row[0] is None:
            raise ValueError(f"SQLite states table is empty: {db}")
        window_end_ts = float(max_row[0])
        db_min_ts = float(max_row[1])

        meta_rows = cur.execute("SELECT entity_id, metadata_id FROM states_meta").fetchall()
        eid_to_mid = {str(eid): int(mid) for eid, mid in meta_rows}
        mid_to_eid = {str(mid): str(eid) for eid, mid in meta_rows}

        if hours is not None:
            window_start_ts = datetime.datetime.fromtimestamp(window_end_ts, CST) - datetime.timedelta(hours=float(hours))
            window_start_ts_f = window_start_ts.timestamp()
        else:
            anchor_eids = (
                CORE_ENTITIES["stage_1048"],
                CORE_ENTITIES["proc_air_temp_1029"],
                CORE_ENTITIES["stage_word_1050"],
            )
            anchor_mids = [eid_to_mid[e] for e in anchor_eids if e in eid_to_mid]
            if anchor_mids:
                ph_a = ",".join("?" for _ in anchor_mids)
                row_min = cur.execute(
                    f"SELECT MIN(last_updated_ts) FROM states "
                    f"WHERE metadata_id IN ({ph_a}) AND state NOT IN ('unavailable', 'unknown')",
                    anchor_mids,
                ).fetchone()
                window_start_ts_f = float(row_min[0]) if row_min and row_min[0] is not None else db_min_ts
            else:
                window_start_ts_f = db_min_ts

        query_start_ts = db_min_ts if hours is None else window_start_ts_f
        target_eids = all_required_entity_ids()
        target_mids = sorted(eid_to_mid[e] for e in target_eids if e in eid_to_mid)
        state_rows: list[tuple[Any, ...]] = []
        if target_mids:
            ph = ",".join("?" for _ in target_mids)
            state_rows = cur.execute(
                f"SELECT metadata_id, last_updated_ts, state, attributes_id "
                f"FROM states WHERE metadata_id IN ({ph}) AND last_updated_ts BETWEEN ? AND ? "
                f"ORDER BY metadata_id, last_updated_ts",
                (*target_mids, query_start_ts, window_end_ts),
            ).fetchall()

        pre_rows: list[tuple[Any, ...]] = []
        origin_eid_set = set(_EPISODE_ORIGIN_ENTITIES)
        for eid in _PRE_WINDOW_CARRY_ENTITIES:
            mid = eid_to_mid.get(eid)
            if mid is None:
                continue
            if eid in origin_eid_set:
                best: tuple[Any, ...] | None = None
                target_norm: str | None = None
                for row in cur.execute(
                    "SELECT metadata_id, last_updated_ts, state, attributes_id "
                    "FROM states WHERE metadata_id=? AND last_updated_ts < ? "
                    "ORDER BY last_updated_ts DESC",
                    (mid, query_start_ts),
                ):
                    if best is None:
                        best = row
                        target_norm = _normalize_origin_state(eid, row[2])
                        if target_norm is None:
                            break
                    elif _normalize_origin_state(eid, row[2]) == target_norm:
                        best = row
                    else:
                        break
                if best is not None:
                    pre_rows.append(best)
            else:
                row = cur.execute(
                    "SELECT metadata_id, last_updated_ts, state, attributes_id "
                    "FROM states WHERE metadata_id=? AND last_updated_ts < ? "
                    "ORDER BY last_updated_ts DESC LIMIT 1",
                    (mid, query_start_ts),
                ).fetchone()
                if row is not None:
                    pre_rows.append(row)

        combined_rows = pre_rows + state_rows
        attr_ids = sorted({int(r[3]) for r in combined_rows if r[3] is not None})
        raw_attrs: dict[str, str] = {}
        for i in range(0, len(attr_ids), 900):
            chunk = attr_ids[i : i + 900]
            ph_attr = ",".join("?" for _ in chunk)
            for aid, js in cur.execute(
                f"SELECT attributes_id, shared_attrs FROM state_attributes WHERE attributes_id IN ({ph_attr})",
                chunk,
            ).fetchall():
                raw_attrs[str(aid)] = str(js)

        ph_et = ",".join("?" for _ in _TARGET_EVENT_TYPES)
        et_rows = cur.execute(
            f"SELECT event_type_id, event_type FROM event_types WHERE event_type IN ({ph_et})",
            _TARGET_EVENT_TYPES,
        ).fetchall()
        et_id_to_name = {int(etid): str(name) for etid, name in et_rows}
        raw_events: list[tuple[int, float, int | None]] = []
        raw_event_data: dict[str, str] = {}
        if et_id_to_name:
            ph_id = ",".join("?" for _ in et_id_to_name)
            raw_events = cur.execute(
                f"SELECT event_type_id, time_fired_ts, data_id FROM events "
                f"WHERE event_type_id IN ({ph_id}) AND time_fired_ts BETWEEN ? AND ? "
                f"ORDER BY time_fired_ts, event_id",
                (*sorted(et_id_to_name.keys()), window_start_ts_f - 3600.0, window_end_ts),
            ).fetchall()
            dids = sorted({int(r[2]) for r in raw_events if r[2] is not None})
            for i in range(0, len(dids), 900):
                chunk = dids[i : i + 900]
                ph_d = ",".join("?" for _ in chunk)
                for did, sd in cur.execute(
                    f"SELECT data_id, shared_data FROM event_data WHERE data_id IN ({ph_d})",
                    chunk,
                ).fetchall():
                    raw_event_data[str(did)] = str(sd)

        if whole_home_db_path is None:
            wh_start = window_start_ts_f if hours is not None else min(window_start_ts_f, db_min_ts)
            wh_transitions = _extract_transitions_from_sqlite(conn, wh_start, window_end_ts)
            whole_home_start_ts: float = wh_start
        else:
            wh_transitions = {}
            whole_home_start_ts = window_start_ts_f
    finally:
        conn.close()

    if whole_home_db_path is not None:
        wh_conn = open_sqlite_readonly(Path(whole_home_db_path))
        try:
            if hours is not None:
                wh_start = window_start_ts_f
            else:
                wh_min_row = wh_conn.execute(
                    "SELECT MIN(last_updated_ts) FROM "
                    + (
                        "states_3d"
                        if wh_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='states_3d'"
                        ).fetchone()
                        else "states"
                    )
                ).fetchone()
                wh_start = float(wh_min_row[0]) if wh_min_row and wh_min_row[0] is not None else window_start_ts_f
            wh_transitions = _extract_transitions_from_sqlite(wh_conn, wh_start, window_end_ts)
            whole_home_start_ts = wh_start
        finally:
            wh_conn.close()

    attrs_by_id = _parse_attrs_map(raw_attrs)
    event_data_by_id = _parse_event_data_map(raw_event_data)
    series = _build_series_from_rows(combined_rows, mid_to_eid, attrs_by_id)
    events = tuple(
        HAEvent(
            ts=float(ts),
            event_type=et_id_to_name[int(etid)],
            data=event_data_by_id.get(str(did), {}) if did is not None else {},
        )
        for etid, ts, did in raw_events
        if int(etid) in et_id_to_name
    )
    hvac_registry = _default_registry_from_states_meta(eid_to_mid)
    return _assemble_dataset(
        source=f"sqlite:{db}",
        window_start_ts=window_start_ts_f,
        window_end_ts=window_end_ts,
        series=series,
        events=events,
        whole_home_transitions=wh_transitions,
        hvac_registry=hvac_registry,
        fc03=fc03,
        whole_home_start_ts=whole_home_start_ts,
    )


def acquire_from_r2_live(
    *,
    hours: float = 48.0,
    fc03_path: Path | str | None = None,
    ssh_host: str = "r2",
) -> AcquiredDataset:
    """Acquire read-only WAL snapshot from R2 via `ssh r2 python3 -B` with zero R2 disk writes."""
    host = validate_ssh_host(ssh_host)
    if hours <= 0.0:
        raise ValueError(f"hours must be positive, got {hours}")
    fc03 = parse_fc03_csv(Path(fc03_path)) if fc03_path is not None else None

    params = {
        "hours": float(hours),
        "target_eids": list(all_required_entity_ids()),
        "pre_eids": list(_PRE_WINDOW_CARRY_ENTITIES),
        "origin_eids": list(_EPISODE_ORIGIN_ENTITIES),
        "hydronic_eid": CORE_ENTITIES["hydronic_1143"],
        "event_types": list(_TARGET_EVENT_TYPES),
    }
    remote_cmd = (
        "python3 -B -c 'import json,sys; "
        "src=sys.stdin.readline(); "
        "exec(compile(json.loads(src), \"<r2_ro>\", \"exec\"))'"
    )
    stdin_payload = (json.dumps(_R2_LIVE_SCRIPT) + "\n" + json.dumps(params)).encode("utf-8")
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "--", host, remote_cmd],
        input=stdin_payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    data = json.loads(gzip.decompress(proc.stdout).decode("utf-8"))

    attrs_by_id = _parse_attrs_map(data["attrs"])
    event_data_by_id = _parse_event_data_map(data["event_data"])
    series = _build_series_from_rows(data["states"], data["mid_to_eid"], attrs_by_id)
    events = tuple(
        HAEvent(
            ts=float(ts),
            event_type=str(et),
            data=event_data_by_id.get(str(did), {}) if did is not None else {},
        )
        for et, ts, did in data["events"]
    )
    wh_transitions = {
        str(eid): tuple(float(t) for t in ts_list)
        for eid, ts_list in data["whole_home_transitions"].items()
    }
    hvac_registry = tuple(data.get("hvac_registry", []))
    return _assemble_dataset(
        source=f"r2_live:{host}:{hours:g}h",
        window_start_ts=float(data["window_start_ts"]),
        window_end_ts=float(data["window_end_ts"]),
        series=series,
        events=events,
        whole_home_transitions=wh_transitions,
        hvac_registry=hvac_registry,
        fc03=fc03,
        whole_home_start_ts=float(data["window_start_ts"]),
    )
