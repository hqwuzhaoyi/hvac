"""Deterministic 8-domain HVAC MBCx/AFDD diagnostic engine and CLI orchestration."""

from __future__ import annotations

import bisect
import datetime
import hashlib
import json
import math
import statistics
from pathlib import Path
from typing import Any, Sequence

from tools.hvac_afdd.acquire import acquire_from_r2_live, acquire_from_sqlite
from tools.hvac_afdd.domain import (
    BASELINE_1049_WORDS,
    BASELINE_1050_WORDS,
    CHANNEL_WORD_ENTITIES,
    CORE_ENTITIES,
    CST,
    DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
    DISABLED_BY_INTEGRATION_REGISTERS,
    FC03_DRIFT_AUDIT_ADDRESSES,
    H6_AUTOMATION_ENTITIES,
    H6_CUTOVER_ISO,
    H6_CUTOVER_TS,
    H6_SCRIPT_ENTITIES,
    OCCUPANCY_SENSOR_ROOMS,
    REGISTER_SCALING,
    REGISTER_TO_RECORDER_ENTITY,
    SCHEMA_VERSION,
    SUPPLY_SETPOINT_POLICY,
    UNREAD_DYNAMIC_AUDIT_REGISTERS,
    V221_READ_ADDRESSES,
    ZONES,
    ZONES_BY_ADDR,
    AcquiredDataset,
    FC03Baseline,
    FPTStatus,
    HAEvent,
    PEStatus,
    day_cst,
    format_cst,
)
from tools.hvac_afdd.physics import (
    STD_ATM_BAR,
    STD_ATM_KPA,
    build_grid_segments,
    build_thermal_intervals,
    detect_away_pulses,
    detect_compressor_cycles,
    detect_hydronic_cycles,
    detect_temp_drops,
    dew_point_c,
    dist_summary,
    error_summary,
    eval_fopdt_holdout,
    evaluate_bit12_hysteresis,
    evaluate_r410a_residuals,
    fit_fopdt_post_mixing,
    fit_rc_trajectory_ode,
    humidity_ratio_g_kg,
    intersect_intervals,
    per_cycle_prewhitened_ccf,
    pooled_ccf,
    quantile,
    r410a_quantization_floor_bar,
    scan_cooccurrence_fisher,
    simulate_rc_trajectory,
    subtract_intervals,
    summer_condensation_matrix,
    union_intervals,
)


def _num_pts(dataset: AcquiredDataset, eid: str) -> list[tuple[float, float | None]]:
    return [
        (s.ts, float(s.numeric) if (s.numeric is not None and math.isfinite(s.numeric)) else None)
        for s in dataset.series.get(eid, ())
    ]


def _valid_num_pts(dataset: AcquiredDataset, eid: str) -> list[tuple[float, float]]:
    return [
        (s.ts, float(s.numeric))
        for s in dataset.series.get(eid, ())
        if s.numeric is not None and math.isfinite(s.numeric)
    ]


def _text_pts(dataset: AcquiredDataset, eid: str) -> list[tuple[float, str]]:
    return [
        (s.ts, s.state_text)
        for s in dataset.series.get(eid, ())
        if s.state_text not in (None, "", "unavailable", "unknown")
    ]


def _nullable_text_pts(dataset: AcquiredDataset, eid: str) -> list[tuple[float, str | None]]:
    return [
        (
            s.ts,
            None if s.state_text in (None, "", "unavailable", "unknown") else s.state_text,
        )
        for s in dataset.series.get(eid, ())
    ]


def _format_fpt03_late_latency(raw_late_lat: float) -> float:
    rounded_1 = round(raw_late_lat, 1)
    if rounded_1 > 900.0:
        return rounded_1
    for nd in (2, 3, 4):
        cand = round(raw_late_lat, nd)
        if cand > 900.0:
            return cand
    return raw_late_lat


def _raw_state_pts(dataset: AcquiredDataset, eid: str) -> list[tuple[float, str]]:
    return [
        (s.ts, s.state_text)
        for s in dataset.series.get(eid, ())
        if s.state_text not in (None, "")
    ]


def _attr_num_pts(dataset: AcquiredDataset, eid: str, attr_key: str, scale: float = 1.0) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for s in dataset.series.get(eid, ()):
        raw = s.attrs.get(attr_key)
        if raw is None:
            continue
        try:
            val = float(raw) * scale
        except (TypeError, ValueError):
            continue
        if math.isfinite(val):
            out.append((s.ts, val))
    return out


def _raw_attr_num_pts(
    dataset: AcquiredDataset, eid: str, attr_key: str, scale: float = 1.0
) -> list[tuple[float, float | None]]:
    out: list[tuple[float, float | None]] = []
    for s in dataset.series.get(eid, ()):
        if s.state_text in (None, "", "unavailable", "unknown"):
            out.append((s.ts, None))
            continue
        raw = s.attrs.get(attr_key)
        if raw is None:
            out.append((s.ts, None))
            continue
        try:
            val = float(raw) * scale
        except (TypeError, ValueError):
            out.append((s.ts, None))
            continue
        out.append((s.ts, val if math.isfinite(val) else None))
    return out


def _val_at(ts_arr: Sequence[float], val_arr: Sequence[Any], t: float) -> Any:
    i = bisect.bisect_right(ts_arr, t) - 1
    return val_arr[i] if i >= 0 else None


def _compute_cycling_and_residuals(
    dataset: AcquiredDataset,
) -> tuple[dict[str, Any], dict[str, Any], tuple[int, int, int, int], list[dict[str, object]]]:
    """Compute thermodynamic residuals, cycling KPIs, and aligned bit12 samples."""
    seg_tuples = [(s.start_ts, s.end_ts) for s in dataset.segments]
    raw_num: dict[str, Sequence[tuple[float, float | None]]] = {
        "1027": _num_pts(dataset, CORE_ENTITIES["outdoor_temp_1027"]),
        "1028": _num_pts(dataset, CORE_ENTITIES["outdoor_rh_1028"]),
        "1029": _num_pts(dataset, CORE_ENTITIES["proc_air_temp_1029"]),
        "1030": _num_pts(dataset, CORE_ENTITIES["proc_air_rh_1030"]),
        "1045": _num_pts(dataset, CORE_ENTITIES["ref_humidity_ratio_1045"]),
        "1046": _num_pts(dataset, CORE_ENTITIES["proc_humidity_ratio_1046"]),
        "1048": _num_pts(dataset, CORE_ENTITIES["stage_1048"]),
        "1050": _num_pts(dataset, CORE_ENTITIES["stage_word_1050"]),
        "1057": _num_pts(dataset, CORE_ENTITIES["supply_water_1057"]),
        "1143": _num_pts(dataset, CORE_ENTITIES["hydronic_1143"]),
        "1162": _num_pts(dataset, CORE_ENTITIES["low_sat_temp_1162"]),
        "1163": _num_pts(dataset, CORE_ENTITIES["low_pressure_1163"]),
        "1164": _num_pts(dataset, CORE_ENTITIES["high_sat_temp_1164"]),
        "1165": _num_pts(dataset, CORE_ENTITIES["high_pressure_1165"]),
    }
    for z in ZONES:
        raw_num[f"{z.group_base_addr}_t"] = _num_pts(dataset, z.temp_entity)
        raw_num[f"{z.group_base_addr}_h"] = _num_pts(dataset, z.rh_entity)
        raw_num[f"{z.group_base_addr}_d"] = _num_pts(dataset, z.dew_entity)

    grid10 = build_grid_segments(
        seg_tuples,
        raw_num,
        10.0,
        initial_lookback_sec=25.0,
        unbounded_keys=frozenset({"1143"}),
    )

    low_active_pairs: list[tuple[float, float]] = []
    high_active_pairs: list[tuple[float, float]] = []
    low_idle_pairs: list[tuple[float, float]] = []
    high_idle_pairs: list[tuple[float, float]] = []
    w_1045_errs: list[float] = []
    w_1046_errs: list[float] = []
    dp_errs: dict[str, list[float]] = {z.zone_id.value: [] for z in ZONES}
    dp_vals: dict[str, list[float]] = {z.zone_id.value: [] for z in ZONES}
    supply_margins: dict[str, list[float]] = {z.zone_id.value: [] for z in ZONES}

    total_sec = 0.0
    on_sec = 0.0
    on_durs: list[float] = []
    off_durs: list[float] = []
    bit12_durs: list[float] = []
    active_dps: list[float] = []
    starts = 0
    stops = 0
    bit12_rises = 0
    bit12_falls = 0
    bit0_sync_match = 0
    bit0_sync_total = 0
    bit0_1143_match = 0
    bit0_1143_total = 0
    by_day: dict[str, dict[str, Any]] = {}
    bit12_samples: list[dict[str, object]] = []

    for gs in grid10:
        seg_idx = int(gs["seg_idx"])  # type: ignore[arg-type]
        times: list[float] = gs["times"]  # type: ignore[assignment]
        cols: dict[str, list[float | None]] = gs["cols"]  # type: ignore[assignment]
        prev_on: bool | None = None
        cur_on_start: float | None = None
        cur_off_start: float | None = None
        prev_b12: int | None = None
        cur_b12_start: float | None = None

        for i, t in enumerate(times):
            v48 = cols["1048"][i]
            v50 = cols["1050"][i]
            v62, v63 = cols["1162"][i], cols["1163"][i]
            v64, v65 = cols["1164"][i], cols["1165"][i]
            v27, v28, v45 = cols["1027"][i], cols["1028"][i], cols["1045"][i]
            v29, v30, v46 = cols["1029"][i], cols["1030"][i], cols["1046"][i]
            v57, v143 = cols["1057"][i], cols["1143"][i]

            is_active = (
                v48 is not None
                and v48 > 0.0
                and v63 is not None
                and v65 is not None
                and (v65 - v63) >= 2.0
            )
            is_idle = v48 is not None and v48 == 0.0

            if v62 is not None and v63 is not None:
                if is_active:
                    low_active_pairs.append((v62, v63))
                elif is_idle:
                    low_idle_pairs.append((v62, v63))
            if v64 is not None and v65 is not None:
                if is_active:
                    high_active_pairs.append((v64, v65))
                elif is_idle:
                    high_idle_pairs.append((v64, v65))

            if v27 is not None and v28 is not None and v45 is not None:
                w_std = humidity_ratio_g_kg(v27, v28, STD_ATM_KPA)
                if w_std is not None:
                    w_1045_errs.append(v45 - w_std)
            if v29 is not None and v30 is not None and v46 is not None:
                w_std = humidity_ratio_g_kg(v29, v30, STD_ATM_KPA)
                if w_std is not None:
                    w_1046_errs.append(v46 - w_std)

            for z in ZONES:
                zt = cols[f"{z.group_base_addr}_t"][i]
                zh = cols[f"{z.group_base_addr}_h"][i]
                zd = cols[f"{z.group_base_addr}_d"][i]
                if zt is not None and zh is not None and zd is not None:
                    td_calc = dew_point_c(zt, zh)
                    if td_calc is not None:
                        dp_errs[z.zone_id.value].append(zd - td_calc)
                    dp_vals[z.zone_id.value].append(zd)
                    if v57 is not None and v143 is not None and v143 >= 0.5:
                        supply_margins[z.zone_id.value].append(v57 - zd)

            day = day_cst(t)
            d_rec = by_day.setdefault(day, {"total_min": 0.0, "on_min": 0.0, "starts": 0, "bit12_rises": 0})
            if v48 is not None:
                total_sec += 10.0
                d_rec["total_min"] += 10.0 / 60.0
                is_on = v48 > 0.0
                if is_on:
                    on_sec += 10.0
                    d_rec["on_min"] += 10.0 / 60.0
                    if v63 is not None and v65 is not None:
                        active_dps.append(v65 - v63)
                if prev_on is not None and is_on != prev_on:
                    if is_on:
                        starts += 1
                        d_rec["starts"] += 1
                        cur_on_start = t
                        if cur_off_start is not None:
                            off_durs.append((t - cur_off_start) / 60.0)
                    else:
                        stops += 1
                        cur_off_start = t
                        if cur_on_start is not None:
                            on_durs.append((t - cur_on_start) / 60.0)
                prev_on = is_on

                if v50 is not None:
                    iv50 = int(v50)
                    b0 = iv50 & 1
                    b12 = (iv50 >> 12) & 1
                    bit0_sync_total += 1
                    is_match = b0 == (1 if v48 == 0.0 else 0)
                    if is_match:
                        bit0_sync_match += 1
                    if v143 is not None and v143 >= 0.5:
                        bit0_1143_total += 1
                        if is_match:
                            bit0_1143_match += 1
                    if prev_b12 is not None and b12 != prev_b12:
                        if b12 == 1:
                            bit12_rises += 1
                            d_rec["bit12_rises"] += 1
                            cur_b12_start = t
                        else:
                            bit12_falls += 1
                            if cur_b12_start is not None:
                                bit12_durs.append((t - cur_b12_start) / 60.0)
                    prev_b12 = b12
                    bit12_samples.append({
                        "seg_idx": seg_idx,
                        "ts": t,
                        "day": day,
                        "bit12": b12,
                        "t1029": v29,
                        "s1048": v48,
                    })

    for d_rec in by_day.values():
        d_rec["total_min"] = round(d_rec["total_min"], 1)
        d_rec["on_min"] = round(d_rec["on_min"], 1)
        d_rec["duty_pct"] = round(d_rec["on_min"] / d_rec["total_min"] * 100.0, 2) if d_rec["total_min"] > 0 else 0.0

    winter_margins: dict[str, Any] = {}
    for z in ZONES:
        zk = z.zone_id.value
        dvs = sorted(dp_vals[zk])
        sm = sorted(supply_margins[zk])
        if not dvs:
            winter_margins[zk] = {"n": 0, "status": "UNTESTED"}
            continue
        dp_max = dvs[-1]
        dp_med = statistics.median(dvs)
        margin_max = round(15.0 - dp_max, 1)
        summer_status = "SAFE" if margin_max >= 2.0 else ("WARN_BUFFER" if margin_max >= 0.0 else "CONDENSATION_RISK")
        winter_margins[zk] = {
            "n": len(dvs),
            "dew_point_min_C": round(dvs[0], 1),
            "dew_point_median_C": round(dp_med, 1),
            "dew_point_p95_C": round(quantile(dvs, 0.95) or dp_max, 1),
            "dew_point_max_C": round(dp_max, 1),
            "margin_vs_1057_active_min_C": round(sm[0], 1) if sm else None,
            "margin_vs_1057_active_med_C": round(statistics.median(sm), 1) if sm else None,
            "margin_vs_summer_15C_at_winter_max_dp_C": margin_max,
            "margin_vs_summer_15C_at_winter_med_dp_C": round(15.0 - dp_med, 1),
            "summer_15C_status": summer_status,
        }

    w1045 = error_summary(w_1045_errs)
    w1046 = error_summary(w_1046_errs)
    residuals = {
        "r410a_model": f"Lemmon-2003_bubble_pL_std_{STD_ATM_BAR}bar",
        "r410a_quantization_floor_bar": r410a_quantization_floor_bar(),
        "r410a_low_active_1162_1163": evaluate_r410a_residuals(
            low_active_pairs, p_atm_bar=STD_ATM_BAR, curve="pL", anomaly_p95_threshold_bar=0.1
        ),
        "r410a_high_active_1164_1165": evaluate_r410a_residuals(
            high_active_pairs, p_atm_bar=STD_ATM_BAR, curve="pL", anomaly_p95_threshold_bar=0.1
        ),
        "r410a_low_idle_1162_1163": evaluate_r410a_residuals(
            low_idle_pairs, p_atm_bar=STD_ATM_BAR, curve="pL", anomaly_p95_threshold_bar=0.5
        ),
        "r410a_high_idle_1164_1165": evaluate_r410a_residuals(
            high_idle_pairs, p_atm_bar=STD_ATM_BAR, curve="pL", anomaly_p95_threshold_bar=0.5
        ),
        "humidity_ratio_1045_std_patm": {
            **w1045,
            "threshold_g_kg": 0.2,
            "status": "UNTESTED" if w1045.get("n", 0) == 0 else ("FAIL" if float(w1045["abs_mae"]) > 0.2 else "PASS"),
        },
        "humidity_ratio_1046_std_patm": {
            **w1046,
            "threshold_g_kg": 0.2,
            "status": "UNTESTED" if w1046.get("n", 0) == 0 else ("FAIL" if float(w1046["abs_mae"]) > 0.2 else "PASS"),
        },
        "dew_point_residuals_C": {
            zk: {
                **err_summary,
                "threshold_C": 0.3,
                "status": "UNTESTED" if err_summary.get("n", 0) == 0 else ("FAIL" if float(err_summary["abs_mae"]) > 0.3 else "PASS"),
            }
            for zk, err_summary in ((zk, error_summary(errs)) for zk, errs in sorted(dp_errs.items()))
        },
        "anti_condensation_margins": {
            "winter_observed_and_vs_15C": winter_margins,
            "summer_15C_supply_scenarios": summer_condensation_matrix(15.0),
        },
    }

    short_lt5 = sum(1 for d in on_durs if d < 5.0)
    short_lt10 = sum(1 for d in on_durs if d < 10.0)
    total_h = total_sec / 3600.0
    cycling_kpis = {
        "observed_hours": round(total_h, 2),
        "compressor_starts": starts,
        "compressor_stops": stops,
        "starts_per_hour": round(starts / total_h, 2) if total_h > 0 else 0.0,
        "duty_cycle_pct": round(on_sec / total_sec * 100.0, 2) if total_sec > 0 else 0.0,
        "on_duration_min": dist_summary(on_durs, 2),
        "off_duration_min": dist_summary(off_durs, 2),
        "short_cycle_lt5m_count": short_lt5,
        "short_cycle_lt10m_count": short_lt10,
        "short_cycle_lt10m_pct": round(short_lt10 / len(on_durs) * 100.0, 2) if on_durs else 0.0,
        "active_dp_bar": dist_summary(active_dps, 2),
        "bit12_rises": bit12_rises,
        "bit12_falls": bit12_falls,
        "bit12_duration_min": dist_summary(bit12_durs, 2),
        "bit0_1048_zero_sync_unconditional_pct": round(bit0_sync_match / bit0_sync_total * 100.0, 4) if bit0_sync_total else None,
        "bit0_1048_zero_sync_when_1143_eq1_pct": round(bit0_1143_match / bit0_1143_total * 100.0, 4) if bit0_1143_total else None,
        "by_day": dict(sorted(by_day.items())),
    }
    return residuals, cycling_kpis, (bit0_sync_match, bit0_sync_total, bit0_1143_match, bit0_1143_total), bit12_samples


def _compute_lags(dataset: AcquiredDataset) -> dict[str, Any]:
    """Compute routed per-cycle prewhitened CCF lags and 1143 post-mixing FOPDT health."""
    long_segs = [(s.start_ts, s.end_ts) for s in dataset.segments if s.duration_min >= 10.0]
    raw_series: dict[str, Sequence[tuple[float, float | None]]] = {
        "1057": _num_pts(dataset, CORE_ENTITIES["supply_water_1057"]),
        "1060": _num_pts(dataset, CORE_ENTITIES["return_water_1060"]),
        "1048": _num_pts(dataset, CORE_ENTITIES["stage_1048"]),
        "1029": _num_pts(dataset, CORE_ENTITIES["proc_air_temp_1029"]),
        "1163": _num_pts(dataset, CORE_ENTITIES["low_pressure_1163"]),
        "1165": _num_pts(dataset, CORE_ENTITIES["high_pressure_1165"]),
        "1143": _num_pts(dataset, CORE_ENTITIES["hydronic_1143"]),
    }

    gs10 = build_grid_segments(long_segs, raw_series, 10.0, initial_lookback_sec=0.0)
    gs30 = build_grid_segments(long_segs, raw_series, 30.0, initial_lookback_sec=0.0)

    # Filter grid segments where 1057/1060 actually have non-None data for hydronic CCF.
    def _has_hydronic(gs: dict[str, object]) -> bool:
        cols = gs["cols"]  # type: ignore[assignment]
        return any(v is not None for v in cols["1057"]) and any(v is not None for v in cols["1060"])

    hyd_gs10 = [gs for gs in gs10 if _has_hydronic(gs)]
    hyd_gs30 = [gs for gs in gs30 if _has_hydronic(gs)]

    comp_cycles_10 = detect_compressor_cycles(gs10, 10.0)
    comp_cycles_30 = detect_compressor_cycles(gs30, 30.0)
    hyd_cycles_30 = detect_hydronic_cycles(hyd_gs30, 30.0)

    lag_1048_dp_10s = per_cycle_prewhitened_ccf(gs10, comp_cycles_10, "1048", "dp", 10.0, max_lag_sec=300)
    lag_1057_1060_30s = per_cycle_prewhitened_ccf(hyd_gs30, hyd_cycles_30, "1057", "1060", 30.0, max_lag_sec=420)
    lag_dp_1029_30s = per_cycle_prewhitened_ccf(gs30, comp_cycles_30, "dp", "1029", 30.0, max_lag_sec=300)
    neg_hyd_30s = per_cycle_prewhitened_ccf(
        hyd_gs30, hyd_cycles_30, "dp", "1057", 30.0, max_lag_sec=300, is_neg_control=True
    )
    pooled_raw_neg = pooled_ccf(hyd_gs10, "dp", "1057", 10.0, 600, diff=False)
    pooled_diff_neg = pooled_ccf(hyd_gs10, "dp", "1057", 10.0, 300, diff=True)

    # Dynamic 1143 0->1 step detection for post-mixing (+3m..+45m) FOPDT fit.
    h143_pts = _valid_num_pts(dataset, CORE_ENTITIES["hydronic_1143"])
    step_events: list[float] = []
    for seg in dataset.segments:
        prev_val: float | None = None
        for ts, val in h143_pts:
            if ts < seg.start_ts:
                prev_val = val
                continue
            if ts > seg.end_ts:
                break
            if prev_val is not None and prev_val < 0.5 and val >= 0.5:
                step_events.append(ts)
            prev_val = val

    post_mix_windows: list[tuple[str, list[float], list[float], dict[str, Any]]] = []
    skipped_windows: list[dict[str, Any]] = []
    for t_step in step_events:
        w0 = t_step + 180.0
        w1 = t_step + 2700.0
        ts_str = format_cst(t_step)
        gs_match = next(
            (g for g in gs10 if float(g["start_ts"]) <= t_step <= float(g["end_ts"])),  # type: ignore[arg-type]
            None,
        )
        if gs_match is None:
            gs_match = next(
                (g for g in gs10 if float(g["start_ts"]) <= w1 and float(g["end_ts"]) >= w0),  # type: ignore[arg-type]
                None,
            )
        if gs_match is None:
            skipped_windows.append({
                "step_cst": ts_str,
                "reason": "no_covering_segment",
                "actual_start_offset_sec": None,
                "actual_end_offset_sec": None,
                "actual_duration_sec": 0.0,
                "n_valid_pairs": 0,
                "n_missing_pairs": 0,
                "max_gap_sec": None,
                "contiguous": False,
                "truncated": True,
            })
            continue
        times: list[float] = gs_match["times"]  # type: ignore[assignment]
        cols: dict[str, list[float | None]] = gs_match["cols"]  # type: ignore[assignment]
        in_w_count = 0
        valid_pts: list[tuple[float, float, float]] = []
        for idx, t in enumerate(times):
            if w0 <= t <= w1:
                in_w_count += 1
                u_v, y_v = cols["1057"][idx], cols["1060"][idx]
                if u_v is not None and y_v is not None:
                    valid_pts.append((t, u_v, y_v))

        n_missing_pairs = in_w_count - len(valid_pts)
        if valid_pts:
            actual_start_offset = round(valid_pts[0][0] - t_step, 1)
            actual_end_offset = round(valid_pts[-1][0] - t_step, 1)
            actual_duration = round(valid_pts[-1][0] - valid_pts[0][0], 1)
            gaps = [valid_pts[i + 1][0] - valid_pts[i][0] for i in range(len(valid_pts) - 1)]
            max_gap = round(max(gaps), 1) if gaps else 0.0
        else:
            actual_start_offset = None
            actual_end_offset = None
            actual_duration = 0.0
            max_gap = None
        contiguous = n_missing_pairs == 0 and len(valid_pts) >= 2 and max_gap is not None and max_gap <= 10.5
        start_ok = actual_start_offset is not None and 180.0 <= actual_start_offset <= 190.5
        end_ok = actual_end_offset is not None and 2689.5 <= actual_end_offset <= 2700.0
        truncated = not (start_ok and end_ok)
        cov = {
            "actual_start_offset_sec": actual_start_offset,
            "actual_end_offset_sec": actual_end_offset,
            "actual_duration_sec": actual_duration,
            "n_valid_pairs": len(valid_pts),
            "n_missing_pairs": n_missing_pairs,
            "max_gap_sec": max_gap,
            "contiguous": contiguous,
            "truncated": truncated,
        }
        if n_missing_pairs > 0 or (max_gap is not None and max_gap > 10.5):
            skipped_windows.append({"step_cst": ts_str, "reason": "gap_detected", **cov})
            continue
        if actual_duration < 1800.0 or len(valid_pts) < 181:
            skipped_windows.append({"step_cst": ts_str, "reason": "insufficient_duration", **cov})
            continue
        if truncated:
            skipped_windows.append({"step_cst": ts_str, "reason": "truncated_window", **cov})
            continue
        post_mix_windows.append((
            ts_str,
            [u for _, u, _ in valid_pts],
            [y for _, _, y in valid_pts],
            cov,
        ))

    if post_mix_windows:
        fopdt_joint = fit_fopdt_post_mixing([(u, y) for _, u, y, _ in post_mix_windows], dt=10.0)
        per_step = {
            ts_str: {**fit_fopdt_post_mixing([(u, y)], dt=10.0), **cov}
            for ts_str, u, y, cov in post_mix_windows
        }
        holdout = None
        if len(post_mix_windows) >= 2:
            f0 = per_step[post_mix_windows[0][0]]
            holdout = eval_fopdt_holdout(
                post_mix_windows[1][1],
                post_mix_windows[1][2],
                int(f0["theta_sec"]),
                int(f0["tau_sec"]),
                float(f0["K_gain"]),
                float(f0["offset_c"]),
                dt=10.0,
            )
        fopdt_block: dict[str, Any] = {
            "status": "EXCITED",
            "window": "T_step+3m .. T_step+45m (post-initial-mixing)",
            "joint_fit": fopdt_joint,
            "per_step": per_step,
            "step1_to_step2_holdout": holdout,
            "skipped_windows": skipped_windows,
        }
    else:
        fopdt_block = {
            "status": PEStatus.PE_UNEXCITED.value,
            "window": "T_step+3m .. T_step+45m (post-initial-mixing)",
            "n_steps": 0,
            "skipped_windows": skipped_windows,
        }

    return {
        "recommended_method": "per_cycle_prewhitened_ccf + post_mixing_fopdt",
        "grid_routing": {"1048->dp": "10s", "1057->1060": "30s", "dp->1029": "30s"},
        "per_cycle_10s": {
            "1048->dp": lag_1048_dp_10s,
        },
        "per_cycle_30s": {
            "1057->1060": lag_1057_1060_30s,
            "dp->1029": lag_dp_1029_30s,
            "dp_vs_1057_neg_on_hydronic": neg_hyd_30s,
        },
        "raw_pooled_neg_ctrl_max_abs_r": pooled_raw_neg.get("max_abs_r"),
        "pooled_prewhitened_neg_ctrl_max_abs_r": pooled_diff_neg.get("max_abs_r"),
        "fopdt_1143_post_mixing": fopdt_block,
    }


def _compute_zone_gain(
    dataset: AcquiredDataset,
    drop_masks_by_addr: dict[int, list[tuple[float, float]]],
) -> dict[str, Any]:
    """Fit 2-param RC Trajectory-ODE model per canonical physical zone."""
    p57 = _valid_num_pts(dataset, CORE_ENTITIES["supply_water_1057"])
    p27 = _valid_num_pts(dataset, CORE_ENTITIES["outdoor_temp_1027"])
    pyh = _attr_num_pts(dataset, CORE_ENTITIES["weather_fallback"], "temperature")
    outdoor_source = "1027" if len(p27) >= 2 else ("weather.yu_hua_tai" if len(pyh) >= 2 else "missing")
    tout_pts = p27 if len(p27) >= 2 else pyh

    h143 = _valid_num_pts(dataset, CORE_ENTITIES["hydronic_1143"])
    h143_ts = [p[0] for p in h143]
    h143_vals = [p[1] for p in h143]

    # Identify active hydronic heating episodes inside continuous segments (>=60m).
    active_wins: list[tuple[float, float]] = []
    for seg in dataset.segments:
        if seg.duration_min < 60.0:
            continue
        cuts = [seg.start_ts] + [t for t in h143_ts if seg.start_ts < t < seg.end_ts] + [seg.end_ts]
        for a, b in zip(cuts[:-1], cuts[1:]):
            v = _val_at(h143_ts, h143_vals, a + 1.0)
            if v is not None and v >= 0.5:
                is_step = any(abs(t - a) < 1.0 and val >= 0.5 for t, val in h143)
                w0 = a + 600.0 if is_step else a
                if (b - w0) >= 3600.0:
                    active_wins.append((w0, b))

    # Prefer overnight heating episodes (19:55..09:20 CST) when multi-day data exists so
    # daytime solar/occupancy gains do not wash out envelope RC balance.
    overnight_wins: list[tuple[float, float]] = []
    for a, b in active_wins:
        d0 = day_cst(a)
        d1 = day_cst(b)
        cur_d = datetime.date.fromisoformat(d0) - datetime.timedelta(days=1)
        end_d = datetime.date.fromisoformat(d1) + datetime.timedelta(days=1)
        while cur_d <= end_d:
            n_start = datetime.datetime(cur_d.year, cur_d.month, cur_d.day, 19, 55, 0, tzinfo=CST).timestamp()
            n_end = datetime.datetime(cur_d.year, cur_d.month, cur_d.day, 9, 20, 0, tzinfo=CST).timestamp() + 86400.0
            lo, hi = max(a, n_start), min(b, n_end)
            if (hi - lo) >= 3600.0:
                overnight_wins.append((lo, hi))
            cur_d += datetime.timedelta(days=1)

    episodes = overnight_wins if overnight_wins else active_wins
    if len(episodes) >= 3:
        train_eps = episodes[:-1]
        holdout_ep: tuple[float, float] | None = episodes[-1]
    elif len(episodes) == 2:
        train_eps = [episodes[0]]
        holdout_ep = episodes[1]
    else:
        train_eps = episodes
        holdout_ep = None

    zones_out: dict[str, Any] = {}
    ranking_rows: list[dict[str, Any]] = []
    unexcited_zones: list[dict[str, Any]] = []

    for z in ZONES:
        tz = _valid_num_pts(dataset, z.temp_entity)
        tgt = _valid_num_pts(dataset, z.setpoint_entity)
        masks = drop_masks_by_addr.get(z.group_base_addr, [])
        train_ivs = [
            build_thermal_intervals(tz, p57, tout_pts, tgt, a, b, drop_masks=masks, dt_sec=600.0)
            for a, b in train_eps
        ]
        fit = fit_rc_trajectory_ode(train_ivs)
        holdout_metrics: dict[str, Any] = {"n_pts": 0}
        if holdout_ep is not None and fit.get("n_intervals", 0):
            h_ivs = build_thermal_intervals(
                tz, p57, tout_pts, tgt, holdout_ep[0], holdout_ep[1], drop_masks=masks, dt_sec=600.0
            )
            holdout_metrics = simulate_rc_trajectory(
                h_ivs, float(fit["a_h_inv"] or 0.0), float(fit["b_h_inv"] or 0.0)
            )

        # Fallback fit with weather.yu_hua_tai if available.
        fallback_fit: dict[str, Any] | None = None
        if outdoor_source == "1027" and len(pyh) >= 2:
            fb_ivs = [
                build_thermal_intervals(tz, p57, pyh, tgt, a, b, drop_masks=masks, dt_sec=600.0)
                for a, b in train_eps
            ]
            fallback_fit = fit_rc_trajectory_ode(fb_ivs)

        zones_out[z.zone_id.value] = {
            "zone_id": z.zone_id.value,
            "physical_room_cn": z.physical_room_cn,
            "group_base_addr": z.group_base_addr,
            "temp_entity": z.temp_entity,
            "climate_entity_legacy": z.climate_entity_legacy,
            "traj_ode_rc": fit,
            "traj_ode_rc_yuhuatai_fallback": fallback_fit,
            "holdout_mae_C": holdout_metrics,
        }
        if fit.get("status") == PEStatus.EXCITED.value and int(fit.get("n_intervals") or 0) > 0:
            ranking_rows.append({
                "zone_id": z.zone_id.value,
                "physical_room_cn": z.physical_room_cn,
                "group_base_addr": z.group_base_addr,
                "a_h_inv": fit["a_h_inv"],
                "b_h_inv": fit["b_h_inv"],
                "eta": fit["eta"],
                "t_eq_at_36_2_C": fit["t_eq_at_36_2_C"],
            })
        else:
            unexcited_zones.append({
                "zone_id": z.zone_id.value,
                "physical_room_cn": z.physical_room_cn,
                "group_base_addr": z.group_base_addr,
                "status": fit.get("status", PEStatus.PE_UNEXCITED.value),
                "n_intervals": int(fit.get("n_intervals") or 0),
            })

    ranking = sorted(
        ranking_rows,
        key=lambda r: (
            -(float(r["t_eq_at_36_2_C"]) if r["t_eq_at_36_2_C"] is not None else -999.0),
            -float(r["eta"] or 0.0),
            -float(r["a_h_inv"] or 0.0),
        ),
    )
    return {
        "recommended_model": "2param_RC_1027_TrajectoryODE",
        "outdoor_source_used": outdoor_source,
        "training_windows": [
            {"start_cst": format_cst(a), "end_cst": format_cst(b)} for a, b in train_eps
        ],
        "holdout_window": (
            {"start_cst": format_cst(holdout_ep[0]), "end_cst": format_cst(holdout_ep[1])}
            if holdout_ep is not None
            else None
        ),
        "zones": zones_out,
        "hydraulic_effectiveness_ranking": ranking,
        "unexcited_zones": unexcited_zones,
    }


def _load_climate_target_series(
    dataset: AcquiredDataset,
) -> dict[str, tuple[list[float], list[float | None]]]:
    out: dict[str, tuple[list[float], list[float | None]]] = {}
    for z in ZONES:
        pts = _raw_attr_num_pts(dataset, z.climate_entity_legacy, "temperature")
        out[z.climate_entity_legacy] = ([p[0] for p in pts], [p[1] for p in pts])
    return out


def _extract_hvac_presence_warnings(events: Sequence[HAEvent], t0: float, t1: float) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for ev in events:
        if not (t0 <= ev.ts <= t1) or ev.event_type != "call_service":
            continue
        if ev.data.get("domain") != "system_log":
            continue
        sd = ev.data.get("service_data")
        if not isinstance(sd, dict):
            continue
        if sd.get("logger") == "hvac_presence_automation" or "三恒" in str(sd.get("message", "")):
            hits.append({"ts": ev.ts, "cst": format_cst(ev.ts), "message": sd.get("message")})
    return hits


def _count_hvac_rewrite_calls(events: Sequence[HAEvent], t0: float, t1: float) -> int:
    target_entities = {
        CORE_ENTITIES["home_mode_1034"],
        CORE_ENTITIES["heating_setpoint_1062"],
        CORE_ENTITIES["fan_speed_1047"],
        *(z.climate_entity_legacy for z in ZONES),
    }
    count = 0
    for ev in events:
        if not (t0 < ev.ts < t1) or ev.event_type != "call_service":
            continue
        domain = ev.data.get("domain")
        service = ev.data.get("service")
        if (domain, service) not in (
            ("switch", "turn_on"),
            ("switch", "turn_off"),
            ("climate", "set_temperature"),
            ("number", "set_value"),
        ):
            continue
        sd = ev.data.get("service_data")
        eids = sd.get("entity_id") if isinstance(sd, dict) else None
        if isinstance(eids, str):
            eids_list = [eids]
        elif isinstance(eids, list):
            eids_list = [str(x) for x in eids]
        else:
            eids_list = []
        if any(e in target_entities for e in eids_list):
            count += 1
    return count


def _near_restart(ts: float, restart_windows: Sequence[tuple[float, float]]) -> bool:
    return any((a - 5.0) <= ts <= (b + 30.0) for a, b in restart_windows)


def _compute_fpt_matrix(
    dataset: AcquiredDataset,
    residuals: dict[str, Any],
    cycling_kpis: dict[str, Any],
) -> list[dict[str, Any]]:
    """Compute core FPT-01..05,07 and H6 cutover-split H6-01..05 acceptance matrix."""
    pts_home = _text_pts(dataset, CORE_ENTITIES["home_mode_1034"])
    ts_home, v_home = zip(*pts_home) if pts_home else ((), ())
    pts_home_raw = _nullable_text_pts(dataset, CORE_ENTITIES["home_mode_1034"])
    ts_home_raw, v_home_raw = zip(*pts_home_raw) if pts_home_raw else ((), ())
    pts_1062 = _num_pts(dataset, CORE_ENTITIES["heating_setpoint_1062"])
    ts_1062, v_1062 = zip(*pts_1062) if pts_1062 else ((), ())
    pts_fan = _num_pts(dataset, CORE_ENTITIES["fan_speed_1047"])
    ts_fan, v_fan = zip(*pts_fan) if pts_fan else ((), ())
    pts_1143 = _num_pts(dataset, CORE_ENTITIES["hydronic_1143"])
    ts_1143, v_1143 = zip(*pts_1143) if pts_1143 else ((), ())
    pts_mode = _text_pts(dataset, CORE_ENTITIES["run_mode_1041"])
    ts_mode, v_mode = zip(*pts_mode) if pts_mode else ((), ())
    pts_qw = _text_pts(dataset, CORE_ENTITIES["whole_home_presence"])
    ts_qw, v_qw = zip(*pts_qw) if pts_qw else ((), ())
    pts_apple = _text_pts(dataset, CORE_ENTITIES["apple_home_presence"])
    ts_apple, v_apple = zip(*pts_apple) if pts_apple else ((), ())
    pts_dual = _text_pts(dataset, CORE_ENTITIES["dual_away_confirmed"])
    ts_dual, v_dual = zip(*pts_dual) if pts_dual else ((), ())
    climates = _load_climate_target_series(dataset)

    restart_windows: list[tuple[float, float]] = []
    stop_t: float | None = None
    for ev in dataset.events:
        if ev.event_type == "homeassistant_stop":
            stop_t = ev.ts
        elif ev.event_type == "homeassistant_start":
            restart_windows.append((stop_t if stop_t is not None else ev.ts - 10.0, ev.ts))
            stop_t = None

    # Core FPT-01..03 transitions across home_mode_1034 (separated into pre vs post H6 cutover).
    away_checks: list[dict[str, Any]] = []
    home_checks: list[dict[str, Any]] = []
    away_missing_evidence: list[str] = []
    home_missing_evidence: list[str] = []
    away_censored_count = 0
    home_censored_count = 0
    fpt03_trials: list[tuple[float | None, bool]] = []
    fpt03_censored_count = 0
    fpt03_missing_evidence: list[str] = []
    fpt03_already_active: list[str] = []
    prev_st: str | None = None
    for i_home, (t, st) in enumerate(zip(ts_home, v_home)):
        if t < dataset.window_start_ts:
            prev_st = st
            continue
        if prev_st is not None and st != prev_st and not _near_restart(t, restart_windows):
            t_chk = t + 90.0
            window_epoch = "post_h6_cutover" if t >= H6_CUTOVER_TS else "pre_h6_cutover"
            if st == "off":
                if t_chk > dataset.window_end_ts:
                    away_censored_count += 1
                else:
                    s_1062 = _val_at(ts_1062, v_1062, t_chk)
                    s_fan = _val_at(ts_fan, v_fan, t_chk)
                    room_tgts = {eid: _val_at(c_ts, c_v, t_chk) for eid, (c_ts, c_v) in climates.items()}
                    readbacks = (
                        s_1062,
                        s_fan,
                        *(room_tgts.get(z.climate_entity_legacy) for z in ZONES),
                    )
                    if not any(v is not None for v in readbacks):
                        away_missing_evidence.append(format_cst(t))
                    else:
                        ok = (
                            s_1062 == 32.0
                            and s_fan == 50.0
                            and all(room_tgts.get(z.climate_entity_legacy) == z.away_target_c for z in ZONES)
                        )
                        away_checks.append({
                            "ts": t,
                            "cst": format_cst(t),
                            "epoch": window_epoch,
                            "passed": ok,
                            "1062": s_1062,
                            "fan": s_fan,
                            "rooms": room_tgts,
                        })
            elif st == "on":
                next_off_ts: float | None = None
                for j_home in range(i_home + 1, len(ts_home)):
                    if v_home[j_home] == "off":
                        next_off_ts = ts_home[j_home]
                        break
                t_deadline = t + 900.0
                early_off = next_off_ts is not None and next_off_ts <= t_deadline
                idx_143 = bisect.bisect_left(ts_1143, t)
                k_end = (
                    bisect.bisect_left(ts_1143, next_off_ts)
                    if early_off and next_off_ts is not None
                    else bisect.bisect_right(ts_1143, t_deadline)
                )
                pre_val: float | None = v_1143[idx_143 - 1] if idx_143 > 0 else None
                prev_val = pre_val
                seen_low_in_window = pre_val is not None and pre_val < 0.5
                raw_lat_in_window: float | None = None
                for k in range(idx_143, k_end):
                    ts_k, val_k = ts_1143[k], v_1143[k]
                    if val_k is not None and val_k >= 0.5 and prev_val is not None and prev_val < 0.5:
                        raw_lat_in_window = ts_k - t
                        break
                    if val_k is not None and val_k < 0.5:
                        seen_low_in_window = True
                    prev_val = val_k

                lat_143: float | None = None
                if raw_lat_in_window is not None:
                    lat_143 = round(raw_lat_in_window, 1)
                    fpt03_trials.append((lat_143, True))
                elif not seen_low_in_window:
                    if pre_val is not None and pre_val >= 0.5:
                        fpt03_already_active.append(format_cst(t))
                    else:
                        fpt03_missing_evidence.append(format_cst(t))
                else:
                    if early_off or t_deadline > dataset.window_end_ts:
                        fpt03_censored_count += 1
                    else:
                        end_val = _val_at(ts_1143, v_1143, t_deadline)
                        if end_val is None or end_val >= 0.5:
                            fpt03_missing_evidence.append(format_cst(t))
                        else:
                            prev_late: float | None = end_val
                            for k in range(k_end, len(ts_1143)):
                                ts_k, val_k = ts_1143[k], v_1143[k]
                                if next_off_ts is not None and ts_k >= next_off_ts:
                                    break
                                if val_k is not None and val_k >= 0.5 and prev_late is not None and prev_late < 0.5:
                                    lat_143 = _format_fpt03_late_latency(ts_k - t)
                                    break
                                prev_late = val_k
                            fpt03_trials.append((lat_143, False))

                if t_chk > dataset.window_end_ts:
                    home_censored_count += 1
                else:
                    s_1062 = _val_at(ts_1062, v_1062, t_chk)
                    s_fan = _val_at(ts_fan, v_fan, t_chk)
                    room_tgts = {eid: _val_at(c_ts, c_v, t_chk) for eid, (c_ts, c_v) in climates.items()}
                    readbacks = (
                        s_1062,
                        s_fan,
                        *(room_tgts.get(z.climate_entity_legacy) for z in ZONES),
                    )
                    if not any(v is not None for v in readbacks):
                        home_missing_evidence.append(format_cst(t))
                    else:
                        ok = (
                            s_1062 == 36.0
                            and s_fan == 75.0
                            and all(room_tgts.get(z.climate_entity_legacy) == z.home_target_c for z in ZONES)
                        )
                        home_checks.append({
                            "ts": t,
                            "cst": format_cst(t),
                            "epoch": window_epoch,
                            "passed": ok,
                            "1062": s_1062,
                            "fan": s_fan,
                            "rooms": room_tgts,
                            "interlock_1143_latency_sec": lat_143,
                        })
        prev_st = st

    # Last hvac_apply_home_heating trigger timestamps for 30m guard tracking.
    home_heating_ts = [
        ev.ts
        for ev in dataset.events
        if (
            (ev.event_type == "script_started" and ev.data.get("entity_id") == H6_SCRIPT_ENTITIES["home_heating"])
            or (
                ev.event_type == "call_service"
                and ev.data.get("domain") == "script"
                and ev.data.get("service") == "hvac_apply_home_heating"
            )
        )
    ]

    def _last_home_heating_before(t: float) -> float | None:
        idx = bisect.bisect_right(home_heating_ts, t) - 1
        return home_heating_ts[idx] if idx >= 0 else None

    def _is_heating_at(t: float) -> bool:
        mode = _val_at(ts_mode, v_mode, t)
        return mode in ("制热", "2", None)

    def _verify_away_landing(t: float) -> dict[str, Any] | None:
        t_chk = t + 90.0
        hm = _val_at(ts_home_raw, v_home_raw, t_chk)
        s_1062 = _val_at(ts_1062, v_1062, t_chk)
        s_fan = _val_at(ts_fan, v_fan, t_chk)
        rooms = {z.climate_entity_legacy: _val_at(*climates[z.climate_entity_legacy], t_chk) for z in ZONES}
        warns = _extract_hvac_presence_warnings(dataset.events, t, t + 120.0)
        readbacks = (
            s_1062,
            s_fan,
            *(rooms[z.climate_entity_legacy] for z in ZONES),
        )
        independent_fault = (hm is not None and hm != "off") or len(warns) > 0
        if not independent_fault and not any(v is not None for v in readbacks):
            return None
        ok = (
            hm == "off"
            and s_1062 == 32.0
            and s_fan == 50.0
            and all(rooms[z.climate_entity_legacy] == z.away_target_c for z in ZONES)
            and len(warns) == 0
        )
        return {"cst": format_cst(t), "passed": ok, "home_mode": hm, "1062": s_1062, "fan": s_fan, "warnings": len(warns)}

    def _has_away_setback_execution(t0: float, t1: float) -> bool:
        return any(
            t0 <= ev.ts <= t1
            and (
                (ev.event_type == "script_started" and ev.data.get("entity_id") == H6_SCRIPT_ENTITIES["away_setback"])
                or (
                    ev.event_type == "automation_triggered"
                    and ev.data.get("entity_id") == H6_AUTOMATION_ENTITIES["away_setback"]
                )
                or (
                    ev.event_type == "call_service"
                    and ev.data.get("domain") == "script"
                    and ev.data.get("service") == "hvac_apply_away_setback"
                )
            )
            for ev in dataset.events
        )

    def _continuous_on_intervals(
        ts_seq: Sequence[float],
        val_seq: Sequence[str],
        end_ts: float,
    ) -> list[tuple[float, float, bool]]:
        intervals: list[tuple[float, float, bool]] = []
        on_start: float | None = None
        for t, st in zip(ts_seq, val_seq):
            if st == "on" and on_start is None:
                on_start = t
            elif st != "on" and on_start is not None:
                intervals.append((on_start, t, True))
                on_start = None
        if on_start is not None:
            intervals.append((on_start, end_ts, False))
        return intervals

    h6_eval_start_ts = max(H6_CUTOVER_TS, dataset.window_start_ts)
    raw_qw_pts = _raw_state_pts(dataset, CORE_ENTITIES["whole_home_presence"])
    ts_qw_raw, v_qw_raw = zip(*raw_qw_pts) if raw_qw_pts else ((), ())

    room_occ_series: dict[str, tuple[tuple[float, ...], tuple[str, ...], str]] = {}
    for occ_eid, room_label in OCCUPANCY_SENSOR_ROOMS.items():
        raw_pts = _raw_state_pts(dataset, occ_eid)
        if raw_pts and any(st not in ("unavailable", "unknown") for _, st in raw_pts):
            ots, ovs = zip(*raw_pts)
            room_occ_series[occ_eid] = (ots, ovs, room_label)
    distinct_rooms_observed = len({room_label for _, _, room_label in room_occ_series.values()})
    has_room_occ_history = distinct_rooms_observed >= 2
    qw_on_intervals = _continuous_on_intervals(ts_qw_raw, v_qw_raw, dataset.window_end_ts)

    def _qualify_lock_fallback(unlock_ts: float) -> float | None:
        # (i) First room occupancy transitions to "on" in (unlock_ts, unlock_ts + 180s].
        first_cands: list[tuple[float, str]] = []
        for occ_eid in sorted(room_occ_series):
            ots, ovs, room_label = room_occ_series[occ_eid]
            for i, (t, st) in enumerate(zip(ots, ovs)):
                if t <= unlock_ts:
                    continue
                if t > unlock_ts + 180.0:
                    break
                if st == "on" and (i == 0 or ovs[i - 1] != "on"):
                    first_cands.append((t, room_label))
                    break
        if not first_cands:
            return None
        t1, zone_1 = min(first_cands, key=lambda x: (x[0], x[1]))

        # (ii) A second distinct room is "on" with last transition >= unlock_ts at <= unlock_ts + 300s
        # (automations.yaml latches zone_1 as a room label and requires no overlap with zone_1).
        two_room_cands: list[float] = []
        for ots, ovs, room_label in room_occ_series.values():
            if room_label == zone_1:
                continue
            for on_s, on_e, closed in _continuous_on_intervals(ots, ovs, dataset.window_end_ts):
                if on_s < unlock_ts or on_s > unlock_ts + 300.0:
                    continue
                t_both = max(t1, on_s)
                if t_both > unlock_ts + 300.0:
                    continue
                if (t_both < on_e) if closed else (t_both <= on_e):
                    two_room_cands.append(t_both)
        if not two_room_cands:
            return None
        t_two_rooms = min(two_room_cands)

        # (iii) quan_wu_you_ren continuously "on" >= 120s and (t - unlock_ts) >= 120s in [t_two_rooms, unlock_ts + 360s].
        fire_cands: list[float] = []
        for qw_s, qw_e, closed in qw_on_intervals:
            if (qw_e - qw_s) < 120.0:
                continue
            lo = max(t_two_rooms, qw_s + 120.0, unlock_ts + 120.0)
            hi = min(qw_e - 1e-6 if closed else qw_e, unlock_ts + 360.0)
            if lo > hi:
                continue
            check_pts = {lo}
            for seq in (ts_home, ts_apple, ts_mode):
                for ts_cand in seq:
                    if lo < ts_cand <= hi:
                        check_pts.add(ts_cand)
            for cand_t in sorted(check_pts):
                if (
                    _val_at(ts_qw_raw, v_qw_raw, cand_t) == "on"
                    and _val_at(ts_home, v_home, cand_t) == "off"
                    and _val_at(ts_apple, v_apple, cand_t) == "off"
                    and _is_heating_at(cand_t)
                ):
                    fire_cands.append(cand_t)
                    break
        return min(fire_cands) if fire_cands else None

    # Build post-cutover dual_away rising edges and continuous both-off 20m episodes.
    dual_rises_post: list[float] = []
    prev_d: str | None = None
    for t, st in zip(ts_dual, v_dual):
        if t >= H6_CUTOVER_TS and st == "on" and prev_d in ("off", "unknown") and not _near_restart(t, restart_windows):
            dual_rises_post.append(t)
        prev_d = st

    # Derive both-off intervals post-cutover from whole_home + apple presence.
    both_off_20m_edges: list[tuple[float, float]] = []  # (edge_20m_ts, episode_end_ts)
    pres_ts = sorted({t for t in (*ts_qw, *ts_apple) if t >= H6_CUTOVER_TS - 1800.0})
    if pres_ts:
        both_start: float | None = None
        for t in pres_ts:
            qw = _val_at(ts_qw, v_qw, t)
            ap = _val_at(ts_apple, v_apple, t)
            if qw == "off" and ap == "off":
                if both_start is None:
                    both_start = max(t, H6_CUTOVER_TS)
            else:
                if both_start is not None:
                    if (t - both_start) >= 1200.0:
                        both_off_20m_edges.append((both_start + 1200.0, t))
                    both_start = None
        if both_start is not None and (dataset.window_end_ts - both_start) >= 1200.0:
            both_off_20m_edges.append((both_start + 1200.0, dataset.window_end_ts))

    # Merge dual_away rising edges and inferred 20m edges (deduplicated within 90s).
    # Keep all independent corroborated home-heating (zai_jia_mo_shi == "on") episodes even if
    # dual_away persisted "on" across HA startup; restrict persistence filtering strictly to already-away.
    filtered_both_off = [
        (edge_t, end_t)
        for edge_t, end_t in both_off_20m_edges
        if (
            _val_at(ts_home, v_home, edge_t) == "on"
            or _val_at(ts_dual, v_dual, (edge_t - 1200.0) + 5.0) != "on"
        )
    ]
    candidate_20m_edges: list[tuple[float, float]] = list(filtered_both_off)
    for dt_rise in dual_rises_post:
        if not any(abs(dt_rise - et) <= 90.0 for et, _ in candidate_20m_edges):
            idx_next = bisect.bisect_right(ts_dual, dt_rise)
            end_on = dataset.window_end_ts
            for k in range(idx_next, len(ts_dual)):
                if v_dual[k] != "on":
                    end_on = ts_dual[k]
                    break
            candidate_20m_edges.append((dt_rise, end_on))
    candidate_20m_edges.sort(key=lambda x: x[0])

    h6_01_trials: list[dict[str, Any]] = []
    h6_02_trials: list[dict[str, Any]] = []
    h6_01_missing_evidence: list[str] = []
    h6_02_missing_evidence: list[str] = []
    h6_03_missing_evidence: list[str] = []
    h6_04_missing_evidence: list[str] = []
    already_away_dual_rearm_intercepted: list[str] = []
    already_away_duplicate_setbacks: list[str] = []
    missed_away_setbacks: list[str] = []
    censored_incomplete_trials: dict[str, int] = {
        "H6-01": 0,
        "H6-02": 0,
        "H6-03": 0,
        "H6-04": 0,
        "H6-05": 0,
    }

    for edge_ts, ep_end_ts in candidate_20m_edges:
        if edge_ts < H6_CUTOVER_TS:
            continue
        hm_at_edge = _val_at(ts_home, v_home, edge_ts)
        if hm_at_edge == "off":
            if edge_ts < h6_eval_start_ts:
                continue
            obs_end = min(edge_ts + 90.0, dataset.window_end_ts)
            dup_exec = _has_away_setback_execution(edge_ts - 2.0, obs_end)
            rearm_warns = _extract_hvac_presence_warnings(dataset.events, edge_ts - 2.0, obs_end)
            if dup_exec:
                already_away_duplicate_setbacks.append(format_cst(edge_ts))
            elif (edge_ts + 90.0) > dataset.window_end_ts:
                censored_incomplete_trials["H6-05"] += 1
            elif len(rearm_warns) == 0:
                already_away_dual_rearm_intercepted.append(format_cst(edge_ts))
            continue
        if hm_at_edge != "on" or not _is_heating_at(edge_ts):
            continue
        last_hh = _last_home_heating_before(edge_ts)
        if last_hh is not None and (edge_ts - last_hh) < 1800.0:
            t_catchup = last_hh + 1800.0
            if t_catchup < h6_eval_start_ts:
                continue
            if t_catchup > dataset.window_end_ts:
                if ep_end_ts >= dataset.window_end_ts and _val_at(ts_home, v_home, dataset.window_end_ts) == "on":
                    censored_incomplete_trials["H6-02"] += 1
            elif ep_end_ts >= t_catchup and _val_at(ts_home, v_home, t_catchup - 1.0) == "on":
                if (t_catchup + 120.0) > dataset.window_end_ts:
                    censored_incomplete_trials["H6-02"] += 1
                else:
                    res = _verify_away_landing(t_catchup)
                    if res is None:
                        h6_02_missing_evidence.append(format_cst(t_catchup))
                    else:
                        h6_02_trials.append(res)
                        if not res["passed"]:
                            missed_away_setbacks.append(format_cst(t_catchup))
        else:
            if edge_ts < h6_eval_start_ts:
                continue
            if (edge_ts + 120.0) > dataset.window_end_ts:
                censored_incomplete_trials["H6-01"] += 1
            else:
                res = _verify_away_landing(edge_ts)
                if res is None:
                    h6_01_missing_evidence.append(format_cst(edge_ts))
                else:
                    h6_01_trials.append(res)
                    if not res["passed"]:
                        missed_away_setbacks.append(format_cst(edge_ts))

    # H6-03: Apple off->on recovery while zai_jia_mo_shi == off & heating (post-cutover).
    h6_03_trials: list[dict[str, Any]] = []
    prev_ap: str | None = None
    for t, st in zip(ts_apple, v_apple):
        if t < h6_eval_start_ts:
            prev_ap = st
            continue
        if prev_ap == "off" and st == "on" and not _near_restart(t, restart_windows):
            hm_pre = _val_at(ts_home, v_home, t - 0.5)
            if hm_pre == "off" and _is_heating_at(t):
                if (t + 120.0) > dataset.window_end_ts:
                    censored_incomplete_trials["H6-03"] += 1
                    prev_ap = st
                    continue
                t_chk = t + 90.0
                hm_post = _val_at(ts_home_raw, v_home_raw, t_chk)
                s_1062 = _val_at(ts_1062, v_1062, t_chk)
                s_fan = _val_at(ts_fan, v_fan, t_chk)
                rooms = {z.climate_entity_legacy: _val_at(*climates[z.climate_entity_legacy], t_chk) for z in ZONES}
                rewrites = _count_hvac_rewrite_calls(dataset.events, t + 45.0, t + 85.0)
                warns = _extract_hvac_presence_warnings(dataset.events, t, t + 120.0)
                automation_started = any(
                    (t - 2.0) <= ev.ts <= (t + 10.0)
                    and ev.event_type == "automation_triggered"
                    and ev.data.get("entity_id") == H6_AUTOMATION_ENTITIES["home_recovery"]
                    for ev in dataset.events
                )
                script_ran = any(
                    (t - 2.0) <= ev.ts <= (t + 10.0)
                    and (
                        (ev.event_type == "script_started" and ev.data.get("entity_id") == H6_SCRIPT_ENTITIES["home_heating"])
                        or (ev.event_type == "call_service" and ev.data.get("domain") == "script" and ev.data.get("service") == "hvac_apply_home_heating")
                    )
                    for ev in dataset.events
                )
                readbacks = (
                    s_1062,
                    s_fan,
                    *(rooms[z.climate_entity_legacy] for z in ZONES),
                )
                independent_fault = (
                    (not script_ran)
                    or (rewrites > 0)
                    or (len(warns) > 0)
                    or (hm_post is not None and hm_post != "on")
                )
                if not independent_fault and not any(v is not None for v in readbacks):
                    h6_03_missing_evidence.append(format_cst(t))
                else:
                    ok = (
                        hm_post == "on"
                        and s_1062 == 36.0
                        and s_fan == 75.0
                        and all(rooms[z.climate_entity_legacy] == z.home_target_c for z in ZONES)
                        and rewrites == 0
                        and len(warns) == 0
                        and script_ran
                    )
                    h6_03_trials.append({
                        "cst": format_cst(t),
                        "passed": ok,
                        "automation_started": automation_started,
                        "script_ran": script_ran,
                        "rewrites_at_60s": rewrites,
                        "warnings": len(warns),
                        "1062": s_1062,
                        "fan": s_fan,
                        "rooms": rooms,
                    })
        prev_ap = st

    # H6-04 & H6-05 lock/single-source protection checks (post-cutover).
    apple_recovery_ts = [
        ev.ts
        for ev in dataset.events
        if ev.event_type == "automation_triggered"
        and ev.data.get("entity_id") == H6_AUTOMATION_ENTITIES["home_recovery"]
    ]
    h6_04_trials: list[dict[str, Any]] = []
    insufficient_evidence_unlocks: list[dict[str, Any]] = []
    indoor_unlock_suppressed = 0
    indoor_unlock_false_triggers = 0
    home_ext_unlock_suppressed = 0
    home_ext_unlock_false_triggers = 0

    lock_samples = dataset.series.get(CORE_ENTITIES["lock_opened_event"], ())
    unlock_records: list[Any] = []
    prev_lock_st: str | None = None
    for s in lock_samples:
        if s.state_text in (None, "", "unavailable", "unknown"):
            continue
        if s.ts < H6_CUTOVER_TS:
            prev_lock_st = s.state_text
            continue
        if prev_lock_st is not None and s.state_text != prev_lock_st:
            unlock_records.append(s)
        prev_lock_st = s.state_text

    owned_autos_by_idx: list[list[float]] = [[] for _ in unlock_records]
    owned_heating_by_idx: list[list[float]] = [[] for _ in unlock_records]
    assigned_auto_events: list[tuple[float, int]] = []

    all_lock_auto_ts = sorted(
        ev.ts
        for ev in dataset.events
        if ev.event_type == "automation_triggered"
        and ev.data.get("entity_id") == H6_AUTOMATION_ENTITIES["lock_fallback"]
    )
    for t_auto in all_lock_auto_ts:
        owner_idx: int | None = None
        for idx, u in enumerate(unlock_records):
            if (u.ts - 1.0) <= t_auto <= (u.ts + 365.0):
                owner_idx = idx
        if owner_idx is not None:
            owned_autos_by_idx[owner_idx].append(t_auto)
            assigned_auto_events.append((t_auto, owner_idx))

    all_non_apple_heating_ts = sorted(
        ev.ts
        for ev in dataset.events
        if (
            (ev.event_type == "script_started" and ev.data.get("entity_id") == H6_SCRIPT_ENTITIES["home_heating"])
            or (
                ev.event_type == "call_service"
                and ev.data.get("domain") == "script"
                and ev.data.get("service") == "hvac_apply_home_heating"
            )
        )
        and not any(abs(ev.ts - ap_t) <= 5.0 for ap_t in apple_recovery_ts)
    )
    for t_heat in all_non_apple_heating_ts:
        owner_idx = None
        for t_auto, a_owner in assigned_auto_events:
            u_a = unlock_records[a_owner]
            if t_auto <= t_heat <= (t_auto + 375.0) and u_a.ts < t_heat <= (u_a.ts + 375.0):
                owner_idx = a_owner
        if owner_idx is None:
            for idx, u in enumerate(unlock_records):
                if u.ts < t_heat <= (u.ts + 375.0):
                    owner_idx = idx
        if owner_idx is not None:
            owned_heating_by_idx[owner_idx].append(t_heat)

    for idx, s in enumerate(unlock_records):
        if s.ts < h6_eval_start_ts:
            continue
        assert s.state_text is not None
        ev_type = s.attrs.get("event_type")
        method = s.attrs.get("操作方式")
        is_fresh = True
        try:
            ev_dt = s.state_text.replace("Z", "+00:00")
            ev_ts_parsed = datetime.datetime.fromisoformat(ev_dt).timestamp()
            is_fresh = abs(s.ts - ev_ts_parsed) <= 120.0
        except Exception:
            is_fresh = False

        owned_autos = owned_autos_by_idx[idx]
        owned_heating = owned_heating_by_idx[idx]
        lock_obs_end = min(s.ts + 365.0, dataset.window_end_ts)
        false_trigger = any(
            (s.ts - 1.0) <= t <= lock_obs_end for t in owned_autos
        ) or any(s.ts < t <= lock_obs_end for t in owned_heating)
        hm_now = _val_at(ts_home, v_home, s.ts)
        ap_now = _val_at(ts_apple, v_apple, s.ts)
        if ev_type == "开锁" and (method in (11, None) or not is_fresh):
            if false_trigger:
                indoor_unlock_false_triggers += 1
            elif (s.ts + 365.0) > dataset.window_end_ts:
                censored_incomplete_trials["H6-05"] += 1
            else:
                indoor_unlock_suppressed += 1
        elif ev_type == "开锁" and is_fresh and method not in (11, None):
            if hm_now != "off" or ap_now != "off":
                if false_trigger:
                    home_ext_unlock_false_triggers += 1
                elif (s.ts + 365.0) > dataset.window_end_ts:
                    censored_incomplete_trials["H6-05"] += 1
                else:
                    home_ext_unlock_suppressed += 1
            elif _is_heating_at(s.ts):
                def _eval_h6_04_landing(
                    t_land: float,
                    qualified_ts: float | None,
                    *,
                    heating_executed: bool,
                    false_execution: bool = False,
                    premature_execution: bool = False,
                ) -> None:
                    if not false_execution and not premature_execution and (t_land + 120.0) > dataset.window_end_ts:
                        censored_incomplete_trials["H6-04"] += 1
                        return
                    t_chk = min(t_land + 90.0, dataset.window_end_ts)
                    warn_end = min(t_land + 120.0, dataset.window_end_ts)
                    hm_post = _val_at(ts_home_raw, v_home_raw, t_chk)
                    s_1062 = _val_at(ts_1062, v_1062, t_chk)
                    s_fan = _val_at(ts_fan, v_fan, t_chk)
                    rooms = {z.climate_entity_legacy: _val_at(*climates[z.climate_entity_legacy], t_chk) for z in ZONES}
                    warns = _extract_hvac_presence_warnings(dataset.events, s.ts, warn_end)
                    auto_started = bool(owned_autos)
                    readbacks = (
                        s_1062,
                        s_fan,
                        *(rooms[z.climate_entity_legacy] for z in ZONES),
                    )
                    independent_fault = (
                        false_execution
                        or premature_execution
                        or (not auto_started)
                        or (not heating_executed)
                        or (len(warns) > 0)
                        or (hm_post is not None and hm_post != "on")
                    )
                    if not independent_fault and not any(v is not None for v in readbacks):
                        insufficient_evidence_unlocks.append({
                            "cst": format_cst(s.ts),
                            "reason": "missing_landing_telemetry",
                            "qualified_cst": format_cst(qualified_ts) if qualified_ts is not None else None,
                            "automation_started": auto_started,
                            "heating_executed": heating_executed,
                            "home_mode_post": hm_post,
                            "warnings": len(warns),
                        })
                        h6_04_missing_evidence.append(format_cst(s.ts))
                        return
                    passed = (
                        not false_execution
                        and not premature_execution
                        and auto_started
                        and heating_executed
                        and hm_post == "on"
                        and s_1062 == 36.0
                        and s_fan == 75.0
                        and all(rooms[z.climate_entity_legacy] == z.home_target_c for z in ZONES)
                        and not warns
                    )
                    h6_04_trials.append({
                        "cst": format_cst(s.ts),
                        "qualified_cst": format_cst(qualified_ts) if qualified_ts is not None else None,
                        "passed": passed,
                        "automation_started": auto_started,
                        "heating_script_executed": heating_executed,
                        "false_fallback_execution": false_execution,
                        "premature_fallback_execution": premature_execution,
                        "home_mode_post": hm_post,
                        "1062": s_1062,
                        "fan": s_fan,
                        "warnings": len(warns),
                    })

                if not has_room_occ_history:
                    insufficient_evidence_unlocks.append({
                        "cst": format_cst(s.ts),
                        "reason": "missing_room_occupancy_history",
                        "distinct_rooms_observed": distinct_rooms_observed,
                        "automation_started": bool(owned_autos),
                        "heating_executed": bool(owned_heating),
                        "heating_executed_cst": format_cst(owned_heating[0]) if owned_heating else None,
                    })
                else:
                    t_fire = _qualify_lock_fallback(s.ts)
                    if t_fire is not None:
                        premature_heating_events = [t for t in owned_heating if t < (t_fire - 1.0)]
                        post_qual_heating_events = [t for t in owned_heating if t >= (t_fire - 1.0)]
                        if premature_heating_events:
                            _eval_h6_04_landing(
                                premature_heating_events[0],
                                t_fire,
                                heating_executed=True,
                                false_execution=True,
                                premature_execution=True,
                            )
                        elif (s.ts + 360.0) > dataset.window_end_ts and not post_qual_heating_events:
                            censored_incomplete_trials["H6-04"] += 1
                        else:
                            t_land = post_qual_heating_events[0] if post_qual_heating_events else t_fire
                            _eval_h6_04_landing(
                                t_land,
                                t_fire,
                                heating_executed=bool(post_qual_heating_events),
                                false_execution=False,
                                premature_execution=False,
                            )
                    elif owned_heating:
                        _eval_h6_04_landing(
                            owned_heating[0],
                            None,
                            heating_executed=True,
                            false_execution=True,
                            premature_execution=False,
                        )
                    elif (s.ts + 360.0) > dataset.window_end_ts:
                        censored_incomplete_trials["H6-04"] += 1

    # H6-05 single-source Apple drop protection post-cutover.
    apple_single_drop_protected = 0
    apple_single_drop_false_setbacks = 0
    prev_ap = None
    for t, st in zip(ts_apple, v_apple):
        if t < h6_eval_start_ts:
            prev_ap = st
            continue
        if prev_ap == "on" and st == "off" and not _near_restart(t, restart_windows):
            if _val_at(ts_qw, v_qw, t) == "on" and _val_at(ts_home, v_home, t) == "on":
                if (t + 120.0) > dataset.window_end_ts:
                    censored_incomplete_trials["H6-05"] += 1
                else:
                    apple_single_drop_protected += 1
                    if _val_at(ts_home, v_home, t + 120.0) == "off" and _val_at(ts_qw, v_qw, t + 120.0) == "on":
                        apple_single_drop_false_setbacks += 1
        prev_ap = st

    post_warnings = _extract_hvac_presence_warnings(dataset.events, h6_eval_start_ts, dataset.window_end_ts)
    h6_05_faults = (
        apple_single_drop_false_setbacks
        + indoor_unlock_false_triggers
        + home_ext_unlock_false_triggers
        + len(already_away_duplicate_setbacks)
        + len(missed_away_setbacks)
        + len(post_warnings)
    )
    h6_05_observations = (
        apple_single_drop_protected
        + indoor_unlock_suppressed
        + home_ext_unlock_suppressed
        + len(already_away_dual_rearm_intercepted)
        + len(h6_01_trials)
        + len(h6_02_trials)
    )
    if h6_05_faults > 0:
        h6_05_status = FPTStatus.FAIL.value
    elif h6_05_observations > 0:
        h6_05_status = FPTStatus.PASS.value
    else:
        h6_05_status = FPTStatus.UNTESTED.value

    def _status_from_trials(trials: list[dict[str, Any]], key: str = "passed") -> str:
        if not trials:
            return FPTStatus.UNTESTED.value
        return FPTStatus.PASS.value if all(bool(x.get(key)) for x in trials) else FPTStatus.FAIL.value

    def _epoch_split(trials: list[dict[str, Any]], key: str = "passed") -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for ep in ("pre_h6_cutover", "post_h6_cutover"):
            sub = [x for x in trials if x.get("epoch") == ep]
            out[ep] = {"trials": len(sub), "passed": sum(1 for x in sub if x.get(key))}
        return out

    winter_margins = residuals["anti_condensation_margins"]["winter_observed_and_vs_15C"]
    dp_maxes = [v["dew_point_max_C"] for v in winter_margins.values() if "dew_point_max_C" in v]
    max_dp_winter = max(dp_maxes) if dp_maxes else None
    active_dp_med = cycling_kpis["active_dp_bar"].get("median")
    bit0_1143_pct = cycling_kpis.get("bit0_1048_zero_sync_when_1143_eq1_pct")
    fpt03_latencies = [lat for lat, _ in fpt03_trials]
    fpt03_passed = sum(1 for _, ok in fpt03_trials if ok)
    fpt03_status = (
        FPTStatus.UNTESTED.value
        if not fpt03_trials
        else (FPTStatus.PASS.value if fpt03_passed == len(fpt03_trials) else FPTStatus.FAIL.value)
    )

    return [
        {
            "test_id": "FPT-01",
            "name": "Away Setback Landing (scripts.yaml hvac_apply_away_setback)",
            "source_ref": "scripts.yaml:hvac_apply_away_setback",
            "expected": "1034=0 -> 1062=32.0C, fan=50%, 4 rooms=18.0C within 90s",
            "trials": len(away_checks),
            "passed": sum(1 for x in away_checks if x["passed"]),
            "censored_incomplete_trials": away_censored_count,
            "missing_evidence_count": len(away_missing_evidence),
            "missing_evidence_cst": away_missing_evidence,
            "epoch_split": _epoch_split(away_checks),
            "status": _status_from_trials(away_checks),
            "details": away_checks,
        },
        {
            "test_id": "FPT-02",
            "name": "Home Heating Recovery Landing (scripts.yaml hvac_apply_home_heating)",
            "source_ref": "scripts.yaml:hvac_apply_home_heating",
            "expected": "1034=1 -> 1062=36.0C, fan=75%, rooms=24/25/26/25C within 90s",
            "trials": len(home_checks),
            "passed": sum(1 for x in home_checks if x["passed"]),
            "censored_incomplete_trials": home_censored_count,
            "missing_evidence_count": len(home_missing_evidence),
            "missing_evidence_cst": home_missing_evidence,
            "epoch_split": _epoch_split(home_checks),
            "status": _status_from_trials(home_checks),
            "details": home_checks,
        },
        {
            "test_id": "FPT-03",
            "name": "1143 Hydronic Interlock Latency after 1034=1",
            "source_ref": "sensor.lian_dong_hou_xuan_yuan_zi_1143",
            "expected": "1143 transitions 0->1 within 15 min (900s) of home heating activation",
            "trials": len(fpt03_trials),
            "passed": fpt03_passed,
            "censored_incomplete_trials": fpt03_censored_count,
            "missing_evidence_count": len(fpt03_missing_evidence),
            "missing_evidence_cst": fpt03_missing_evidence,
            "already_active_count": len(fpt03_already_active),
            "already_active_cst": fpt03_already_active,
            "status": fpt03_status,
            "latencies_sec": fpt03_latencies,
        },
        {
            "test_id": "FPT-04",
            "name": "1050 bit0 <-> (1048 == 0) Synchronization (Active 1143==1 vs All)",
            "source_ref": "sensor.jie_duan_zi_1050 / sensor.ji_cun_qi_1048_dai_he_yan",
            "expected": ">= 99.5% causal match when hydronic demand 1143==1",
            "unconditional_sync_pct": cycling_kpis.get("bit0_1048_zero_sync_unconditional_pct"),
            "conditional_1143_eq1_sync_pct": bit0_1143_pct,
            "status": (
                FPTStatus.UNTESTED.value
                if bit0_1143_pct is None
                else (FPTStatus.PASS.value if float(bit0_1143_pct) >= 99.5 else FPTStatus.WARN.value)
            ),
        },
        {
            "test_id": "FPT-05",
            "name": "Active Compressor Refrigerant Differential Pressure (1048 > 0)",
            "source_ref": "1165 - 1163",
            "expected": "Active median dp >= 10.0 bar",
            "active_dp_median_bar": active_dp_med,
            "status": (
                FPTStatus.UNTESTED.value
                if active_dp_med is None
                else (FPTStatus.PASS.value if float(active_dp_med) >= 10.0 else FPTStatus.FAIL.value)
            ),
        },
        {
            "test_id": "FPT-07",
            "name": "Radiant Anti-Condensation Dew-Point Safety Margin",
            "source_ref": "1088/1098/1108/1120 vs 15.0C summer benchmark",
            "expected": "Max observed dew point < 15.0C",
            "max_observed_dp_C": max_dp_winter,
            "margin_to_15C_C": round(15.0 - max_dp_winter, 1) if max_dp_winter is not None else None,
            "status": (
                FPTStatus.UNTESTED.value
                if max_dp_winter is None
                else (FPTStatus.PASS.value if max_dp_winter < 15.0 else FPTStatus.FAIL.value)
            ),
        },
        {
            "test_id": "H6-01",
            "cutover_cst": H6_CUTOVER_ISO,
            "name": "Post-Cutover Dual-Source Away Setback (20m off while zai_jia_mo_shi==on)",
            "source_ref": "template.yaml:hvac_dual_away_confirmed + automations.yaml:li_jia_kong_tiao_diao_di",
            "expected": "Both off >=20m in home heating (outside 30m guard) lands away setback cleanly",
            "trials": len(h6_01_trials),
            "passed": sum(1 for x in h6_01_trials if x["passed"]),
            "censored_incomplete_trials": censored_incomplete_trials["H6-01"],
            "missing_evidence_count": len(h6_01_missing_evidence),
            "missing_evidence_cst": h6_01_missing_evidence,
            "status": _status_from_trials(h6_01_trials),
            "details": h6_01_trials,
        },
        {
            "test_id": "H6-02",
            "cutover_cst": H6_CUTOVER_ISO,
            "name": "Post-Cutover 30m Post-Home-Heating Guard Catch-Up Template",
            "source_ref": "automations.yaml:li_jia_kong_tiao_diao_di (template trigger)",
            "expected": "20m edge blocked by 30m guard catches up on schedule at 30m expiry if still away",
            "trials": len(h6_02_trials),
            "passed": sum(1 for x in h6_02_trials if x["passed"]),
            "censored_incomplete_trials": censored_incomplete_trials["H6-02"],
            "missing_evidence_count": len(h6_02_missing_evidence),
            "missing_evidence_cst": h6_02_missing_evidence,
            "status": _status_from_trials(h6_02_trials),
            "details": h6_02_trials,
        },
        {
            "test_id": "H6-03",
            "cutover_cst": H6_CUTOVER_ISO,
            "name": "Post-Cutover Apple Home Recovery + 60s Verify (0 rewrites, 0 alerts)",
            "source_ref": "automations.yaml:dao_jia_kong_tiao_hui_fu + scripts.yaml:hvac_apply_home_heating",
            "expected": "Apple off->on while away heating lands 36C/75%/24-25-26-25 with 0 60s rewrites & 0 warnings",
            "trials": len(h6_03_trials),
            "passed": sum(1 for x in h6_03_trials if x["passed"]),
            "censored_incomplete_trials": censored_incomplete_trials["H6-03"],
            "missing_evidence_count": len(h6_03_missing_evidence),
            "missing_evidence_cst": h6_03_missing_evidence,
            "status": _status_from_trials(h6_03_trials),
            "details": h6_03_trials,
        },
        {
            "test_id": "H6-04",
            "cutover_cst": H6_CUTOVER_ISO,
            "name": "Post-Cutover Away Exterior Lock-Open Presence Fallback",
            "source_ref": "automations.yaml:dao_jia_kai_suo_dou_di",
            "expected": "Fresh exterior unlock while away & Apple off + 2-room 2m occupancy lands home heating",
            "trials": len(h6_04_trials),
            "passed": sum(1 for x in h6_04_trials if x["passed"]),
            "censored_incomplete_trials": censored_incomplete_trials["H6-04"],
            "missing_evidence_count": len(h6_04_missing_evidence),
            "missing_evidence_cst": h6_04_missing_evidence,
            "insufficient_evidence_unlocks": insufficient_evidence_unlocks,
            "status": _status_from_trials(h6_04_trials),
            "details": h6_04_trials,
        },
        {
            "test_id": "H6-05",
            "cutover_cst": H6_CUTOVER_ISO,
            "name": "Post-Cutover Guardrails & Dedup (Single-Source, Indoor Unlock, Already-Away Rearm)",
            "source_ref": "automations.yaml:li_jia_kong_tiao_diao_di + dao_jia_kai_suo_dou_di",
            "expected": "0 false triggers/setbacks, 0 missed away setbacks, 0 alerts; already-away dual rearm dedup intercepted",
            "apple_single_drop_protected_count": apple_single_drop_protected,
            "apple_single_drop_false_setbacks": apple_single_drop_false_setbacks,
            "indoor_unlock_suppressed_count": indoor_unlock_suppressed,
            "indoor_unlock_false_triggers": indoor_unlock_false_triggers,
            "home_state_exterior_unlock_suppressed_count": home_ext_unlock_suppressed,
            "home_state_unlock_false_triggers": home_ext_unlock_false_triggers,
            "already_away_dual_rearm_intercepted_count": len(already_away_dual_rearm_intercepted),
            "already_away_dual_rearm_intercepted_cst": already_away_dual_rearm_intercepted,
            "already_away_duplicate_setbacks": already_away_duplicate_setbacks,
            "missed_away_setbacks": missed_away_setbacks,
            "censored_incomplete_trials": censored_incomplete_trials["H6-05"],
            "presence_automation_warnings": post_warnings,
            "status": h6_05_status,
        },
    ]


def _parse_word_int(text: str | None) -> int | None:
    """Parse hex ('0x8104') or decimal ('4104') register word state into an integer."""
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned or cleaned in ("unavailable", "unknown"):
        return None
    if cleaned.lower().startswith("0x"):
        try:
            return int(cleaned, 16)
        except ValueError:
            return None
    try:
        return int(cleaned, 10)
    except ValueError:
        try:
            val = float(cleaned)
        except ValueError:
            return None
        return int(round(val)) if math.isfinite(val) and abs(val - round(val)) < 1e-6 else None


def _compute_pe_coverage(dataset: AcquiredDataset, bit12_samples: Sequence[dict[str, object]]) -> dict[str, Any]:
    """Compute Persistence-of-Excitation coverage across modes, valves, channels, and entities."""
    def _distinct(eid: str) -> list[str]:
        return sorted({
            s.state_text
            for s in dataset.series.get(eid, ())
            if s.ts >= dataset.window_start_ts and s.state_text not in (None, "", "unavailable", "unknown")
        })

    hvac_ents = dataset.hvac_registry_entities
    disabled_ents = sorted(e["entity_id"] for e in hvac_ents if e.get("disabled_by") is not None)
    enabled_ents = sorted(e["entity_id"] for e in hvac_ents if e.get("disabled_by") is None)

    dynamic_eids: list[dict[str, Any]] = []
    constant_eids: list[dict[str, Any]] = []
    unpopulated_eids: list[str] = []
    for eid in enabled_ents:
        dv = _distinct(eid)
        if not dv:
            unpopulated_eids.append(eid)
        elif len(dv) == 1:
            constant_eids.append({"entity_id": eid, "value": dv[0]})
        else:
            dynamic_eids.append({"entity_id": eid, "distinct_count": len(dv)})

    run_modes = _distinct(CORE_ENTITIES["run_mode_1041"])
    mode_set = set(run_modes)

    # Away setback PE across observed calendar days.
    home_pts = [s for s in _text_pts(dataset, CORE_ENTITIES["home_mode_1034"]) if s[0] >= dataset.window_start_ts]
    home_trans_days = {
        day_cst(home_pts[i][0])
        for i in range(1, len(home_pts))
        if home_pts[i][1] != home_pts[i - 1][1]
    }
    observed_days = {day_cst(float(r["ts"])) for r in bit12_samples} or {
        day_cst(dataset.window_start_ts),
        day_cst(dataset.window_end_ts),
    }
    if not home_trans_days:
        away_pe = PEStatus.PE_UNEXCITED.value
    elif home_trans_days >= observed_days:
        away_pe = PEStatus.EXCITED.value
    else:
        away_pe = PEStatus.PARTIAL_EXCITED.value

    radiant_eids = [z.radiant_switch_legacy for z in ZONES] + [CORE_ENTITIES["kitchen_radiant_1133"]]
    radiant_pe = (
        PEStatus.EXCITED.value
        if any(len(_distinct(eid)) >= 2 for eid in radiant_eids)
        else PEStatus.PE_UNEXCITED.value
    )
    humidifier_eid = CORE_ENTITIES["humidifier_1168"]
    humidifier_vals = _distinct(humidifier_eid)
    hum_active_days = sorted({
        day_cst(s.ts)
        for s in dataset.series.get(humidifier_eid, ())
        if s.ts >= dataset.window_start_ts
        and s.state_text not in (None, "", "unavailable", "unknown", "off", "0")
    })
    humidifier_pe = (
        PEStatus.EXCITED.value
        if (len(humidifier_vals) >= 2 or hum_active_days)
        else PEStatus.PE_UNEXCITED.value
    )

    mirror_eid = CORE_ENTITIES["setpoint_mirror_1069"]
    vals_1069 = sorted({
        round(float(s.numeric), 2)
        for s in dataset.series.get(mirror_eid, ())
        if s.ts >= dataset.window_start_ts and s.numeric is not None and math.isfinite(s.numeric)
    })
    non_36_days = sorted({
        day_cst(s.ts)
        for s in dataset.series.get(mirror_eid, ())
        if s.ts >= dataset.window_start_ts
        and s.numeric is not None
        and math.isfinite(s.numeric)
        and abs(s.numeric - 36.0) > 1e-6
    })
    mirror_1069_pe = PEStatus.EXCITED.value if non_36_days else PEStatus.PE_UNEXCITED.value

    def _norm_chan(text: str | None, numeric: float | None = None) -> str | None:
        return _normalize_channel_word(text, numeric)

    channel_details = {
        eid: sorted({
            norm
            for s in dataset.series.get(eid, ())
            if s.ts >= dataset.window_start_ts
            and (norm := _norm_chan(s.state_text, s.numeric)) is not None
        })
        for eid in CHANNEL_WORD_ENTITIES
    }
    non_one_days_by_entity: dict[str, list[str]] = {}
    for eid in CHANNEL_WORD_ENTITIES:
        n1_days = sorted({
            day_cst(s.ts)
            for s in dataset.series.get(eid, ())
            if s.ts >= dataset.window_start_ts
            and (norm := _norm_chan(s.state_text, s.numeric)) is not None
            and norm != "1"
        })
        if n1_days:
            non_one_days_by_entity[eid] = n1_days
    channels_pe = (
        PEStatus.EXCITED.value
        if (any(len(vals) >= 2 for vals in channel_details.values()) or bool(non_one_days_by_entity))
        else PEStatus.PE_UNEXCITED.value
    )

    # Register 1049 (fresh_air status word) and 1050 (stage word) non-baseline word tracking.
    obs_1049_hex: set[str] = set()
    non_base_1049: dict[tuple[str, str], dict[str, Any]] = {}
    for s in dataset.series.get(CORE_ENTITIES["stage_word_1049"], ()):
        if s.ts < dataset.window_start_ts:
            continue
        word_val = _parse_word_int(s.state_text)
        if word_val is None:
            continue
        whex = f"0x{word_val:04X}"
        obs_1049_hex.add(whex)
        if word_val not in BASELINE_1049_WORDS:
            d = day_cst(s.ts)
            rec = non_base_1049.get((whex, d))
            if rec is None:
                non_base_1049[(whex, d)] = {
                    "word_hex": whex,
                    "word_int": word_val,
                    "day_cst": d,
                    "first_ts": s.ts,
                    "count": 1,
                }
            else:
                rec["first_ts"] = min(float(rec["first_ts"]), s.ts)
                rec["count"] = int(rec["count"]) + 1

    non_base_1049_list = [
        {
            "word_hex": rec["word_hex"],
            "word_int": rec["word_int"],
            "day_cst": rec["day_cst"],
            "first_cst": format_cst(float(rec["first_ts"])),
            "count": rec["count"],
        }
        for _, rec in sorted(non_base_1049.items())
    ]

    obs_1050: set[int] = set()
    non_base_1050: dict[tuple[int, str], dict[str, Any]] = {}
    for s in dataset.series.get(CORE_ENTITIES["stage_word_1050"], ()):
        if s.ts < dataset.window_start_ts:
            continue
        word_val = _parse_word_int(s.state_text)
        if word_val is None:
            continue
        obs_1050.add(word_val)
        if word_val not in BASELINE_1050_WORDS:
            d = day_cst(s.ts)
            rec = non_base_1050.get((word_val, d))
            if rec is None:
                non_base_1050[(word_val, d)] = {
                    "word": word_val,
                    "day_cst": d,
                    "first_ts": s.ts,
                    "count": 1,
                }
            else:
                rec["first_ts"] = min(float(rec["first_ts"]), s.ts)
                rec["count"] = int(rec["count"]) + 1

    non_base_1050_list = [
        {
            "word": rec["word"],
            "day_cst": rec["day_cst"],
            "first_cst": format_cst(float(rec["first_ts"])),
            "count": rec["count"],
        }
        for _, rec in sorted(non_base_1050.items())
    ]

    b12_days = {str(r["day"]) for r in bit12_samples if int(r["bit12"]) == 1}  # type: ignore[arg-type]
    if not b12_days:
        b12_pe = PEStatus.PE_UNEXCITED.value
    elif observed_days and b12_days >= observed_days:
        b12_pe = PEStatus.EXCITED.value
    else:
        b12_pe = PEStatus.PARTIAL_EXCITED.value

    regimes = [
        {"regime": "heating_mode_1041_2", "status": PEStatus.EXCITED.value if ("制热" in mode_set or "2" in mode_set) else PEStatus.PE_UNEXCITED.value, "observed_values": run_modes},
        {"regime": "cooling_mode_1041_1", "status": PEStatus.EXCITED.value if ("制冷" in mode_set or "1" in mode_set) else PEStatus.PE_UNEXCITED.value, "observed_values": []},
        {"regime": "ventilation_mode_1041_3", "status": PEStatus.EXCITED.value if ("通风" in mode_set or "3" in mode_set) else PEStatus.PE_UNEXCITED.value, "observed_values": []},
        {"regime": "dehumidification_mode_1041_4", "status": PEStatus.EXCITED.value if ("除湿" in mode_set or "4" in mode_set) else PEStatus.PE_UNEXCITED.value, "observed_values": []},
        {"regime": "away_setback_cycle", "status": away_pe, "transition_days": sorted(home_trans_days)},
        {"regime": "zone_radiant_valves_1093_1103_1114_1116_1133", "status": radiant_pe},
        {
            "regime": "humidifier_1168",
            "status": humidifier_pe,
            "observed_values": humidifier_vals,
            "active_days": hum_active_days,
        },
        {
            "regime": "setpoint_mirror_1069",
            "status": mirror_1069_pe,
            "observed_values": vals_1069,
            "non_36_days": non_36_days,
        },
        {
            "regime": "channel_words_1134_1140",
            "status": channels_pe,
            "distinct_values_by_entity": channel_details,
            "non_one_days_by_entity": non_one_days_by_entity,
        },
        {"regime": "bit12_high_air_temp_event_1050", "status": b12_pe, "active_days": sorted(b12_days)},
    ]

    return {
        "hvac_modbus_total_entities": len(hvac_ents),
        "enabled_entities": len(enabled_ents),
        "disabled_by_integration_count": len(disabled_ents),
        "disabled_entities": disabled_ents,
        "dynamic_enabled_count": len(dynamic_eids),
        "constant_populated_count": len(constant_eids),
        "constant_populated_entities": constant_eids,
        "legacy_unpopulated_count": len(unpopulated_eids),
        "legacy_unpopulated_entities": unpopulated_eids,
        "regime_matrix": regimes,
        "excitation_watch": {
            "stage_word_1049": {
                "baseline_hex": sorted(f"0x{w:04X}" for w in BASELINE_1049_WORDS),
                "observed_words_hex": sorted(obs_1049_hex),
                "non_baseline_observations": non_base_1049_list,
            },
            "stage_word_1050": {
                "baseline_words": sorted(BASELINE_1050_WORDS),
                "observed_words": sorted(obs_1050),
                "non_baseline_observations": non_base_1050_list,
            },
            "humidifier_1168": {
                "status": humidifier_pe,
                "active_days": hum_active_days,
            },
            "setpoint_mirror_1069": {
                "status": mirror_1069_pe,
                "observed_values": vals_1069,
                "non_36_days": non_36_days,
            },
            "channel_words_1134_1140": {
                "status": channels_pe,
                "non_one_days_by_entity": non_one_days_by_entity,
            },
        },
    }


def _scale_raw_register(addr: int, raw_int: int) -> float:
    scaling, signed = REGISTER_SCALING.get(addr, (1.0, False))
    val = raw_int - 0x10000 if (signed and raw_int >= 0x8000) else raw_int
    return val * scaling


def _compute_fc03_diff(dataset: AcquiredDataset) -> dict[str, Any]:
    fc03: FC03Baseline | None = dataset.fc03
    if fc03 is None:
        return {"fc03_frames": 0, "status": FPTStatus.UNTESTED.value}

    disabled_by_eid = {e["entity_id"]: e.get("disabled_by") for e in dataset.hvac_registry_entities}
    dynamic_in_fc03: list[int] = []
    unread_dynamic: list[dict[str, Any]] = []
    read_but_disabled_dynamic: list[dict[str, Any]] = []

    for addr in fc03.addresses:
        raws = fc03.raw_series[addr]
        is_dyn = min(raws) != max(raws)
        if not is_dyn:
            continue
        dynamic_in_fc03.append(addr)
        is_read = addr in V221_READ_ADDRESSES
        if not is_read:
            unread_dynamic.append({
                "address": addr,
                "expected_audit": addr in UNREAD_DYNAMIC_AUDIT_REGISTERS,
                "fc03_raw_min": min(raws),
                "fc03_raw_max": max(raws),
                "distinct": len(set(raws)),
            })
        elif addr in DISABLED_BY_INTEGRATION_REGISTERS:
            eid = DISABLED_BY_INTEGRATION_REGISTERS[addr]
            dis = disabled_by_eid.get(eid, "integration")
            if dis is not None:
                read_but_disabled_dynamic.append({
                    "address": addr,
                    "entity_id": eid,
                    "disabled_by": dis,
                    "fc03_raw_min": min(raws),
                    "fc03_raw_max": max(raws),
                })

    drift_table: list[dict[str, Any]] = []
    for addr in FC03_DRIFT_AUDIT_ADDRESSES:
        if addr not in fc03.raw_series:
            continue
        fc_scaled = [_scale_raw_register(addr, x) for x in fc03.raw_series[addr]]
        fc_min = round(min(fc_scaled), 2)
        fc_med = round(statistics.median(fc_scaled), 2)
        fc_max = round(max(fc_scaled), 2)
        eid = REGISTER_TO_RECORDER_ENTITY.get(addr)
        rec_vals = [
            v for t, v in _valid_num_pts(dataset, eid) if t >= dataset.window_start_ts
        ] if eid else []
        rec_min = round(min(rec_vals), 2) if rec_vals else None
        rec_med = round(statistics.median(rec_vals), 2) if rec_vals else None
        rec_max = round(max(rec_vals), 2) if rec_vals else None
        exceeded_below = rec_min is not None and rec_min < fc_min
        exceeded_above = rec_max is not None and rec_max > fc_max
        drift_table.append({
            "address": addr,
            "entity_id": eid,
            "fc03_min": fc_min,
            "fc03_med": fc_med,
            "fc03_max": fc_max,
            "rec_n": len(rec_vals),
            "rec_min": rec_min,
            "rec_med": rec_med,
            "rec_max": rec_max,
            "med_drift": round(rec_med - fc_med, 2) if rec_med is not None else None,
            "exceeded_below": exceeded_below,
            "exceeded_above": exceeded_above,
            "range_exceeded": exceeded_below or exceeded_above,
        })

    return {
        "status": "AUDITED",
        "fc03_frames": fc03.frame_count,
        "fc03_addr_range": [fc03.addresses[0], fc03.addresses[-1]],
        "fc03_total_addrs": len(fc03.addresses),
        "fc03_dynamic_addrs_count": len(dynamic_in_fc03),
        "v221_read_addrs_in_range": sum(1 for a in fc03.addresses if a in V221_READ_ADDRESSES),
        "v221_unread_addrs_in_range": sum(1 for a in fc03.addresses if a not in V221_READ_ADDRESSES),
        "unread_dynamic_registers": unread_dynamic,
        "read_but_disabled_dynamic_registers": read_but_disabled_dynamic,
        "baseline_vs_recorder_drift": drift_table,
    }


def _indep_delta(pts: Sequence[tuple[float, float]], t0: float, t1: float) -> float | None:
    sub = [v for t, v in pts if (t0 - 180.0) <= t <= (t1 + 180.0)]
    if len(sub) >= 2:
        return round(min(sub) - sub[0], 2)
    b = [v for t, v in pts if t <= t0]
    a = [v for t, v in pts if t <= (t1 + 120.0)]
    if b and a:
        return round(a[-1] - b[-1], 2)
    return None


def _compute_drop_forensics(
    dataset: AcquiredDataset,
    bit12_samples: Sequence[dict[str, object]],
) -> tuple[dict[str, Any], dict[int, list[tuple[float, float]]]]:
    """Compute bit12 hysteresis evaluation, drop/pulse detection, and Fisher+BH FDR scans."""
    bit12_entry_gated = evaluate_bit12_hysteresis(
        bit12_samples, entry_temp_c=35.1, exit_temp_c=33.0, persist_sec=0.0, entry_gate_1048=True
    )
    bit12_persist_40s = evaluate_bit12_hysteresis(
        bit12_samples, entry_temp_c=35.1, exit_temp_c=33.0, persist_sec=40.0, entry_gate_1048=True
    )
    days = sorted({str(r["day"]) for r in bit12_samples})
    by_day_eval = {
        d: evaluate_bit12_hysteresis(
            [r for r in bit12_samples if r["day"] == d],
            entry_temp_c=35.1,
            exit_temp_c=33.0,
            persist_sec=0.0,
            entry_gate_1048=True,
        )
        for d in days
    }

    # Earliest timestamp covered by whole-home transitions or primary window.
    if dataset.whole_home_start_ts is not None:
        scan_start_ts = dataset.whole_home_start_ts
    else:
        wh_min_candidates = [ts_list[0] for ts_list in dataset.whole_home_transitions.values() if ts_list]
        scan_start_ts = min(wh_min_candidates) if wh_min_candidates else dataset.window_start_ts
        scan_start_ts = min(scan_start_ts, dataset.window_start_ts)
    base_intervals = subtract_intervals([(scan_start_ts, dataset.window_end_ts)], dataset.bad_intervals)

    p1095 = _valid_num_pts(dataset, ZONES_BY_ADDR[1095].temp_entity)
    p1117 = _valid_num_pts(dataset, ZONES_BY_ADDR[1117].temp_entity)
    drops_1095 = detect_temp_drops(p1095, 1800.0, 1.5, scan_start_ts)
    drops_1117 = detect_temp_drops(p1117, 3600.0, 1.5, scan_start_ts)

    lr_refs = ZONES_BY_ADDR[1095].ref_temp_entities
    lr_pur = _valid_num_pts(dataset, lr_refs[0]) if len(lr_refs) >= 1 else []
    lr_fan = _valid_num_pts(dataset, lr_refs[1]) if len(lr_refs) >= 2 else []
    mb_refs = ZONES_BY_ADDR[1117].ref_temp_entities
    mb_pur = _valid_num_pts(dataset, mb_refs[0]) if len(mb_refs) >= 1 else []

    for ev in drops_1095:
        ev["onset_str"] = format_cst(ev["onset_ts"])  # type: ignore[assignment]
        ev["trough_str"] = format_cst(ev["trough_ts"])  # type: ignore[assignment]
        ev["purifier_sa4_delta_C"] = _indep_delta(lr_pur, ev["onset_ts"], ev["trough_ts"])  # type: ignore[assignment]
        ev["fan_p28_delta_C"] = _indep_delta(lr_fan, ev["onset_ts"], ev["trough_ts"])  # type: ignore[assignment]

    for ev in drops_1117:
        ev["onset_str"] = format_cst(ev["onset_ts"])  # type: ignore[assignment]
        ev["trough_str"] = format_cst(ev["trough_ts"])  # type: ignore[assignment]
        ev["purifier_va3_delta_C"] = _indep_delta(mb_pur, ev["onset_ts"], ev["trough_ts"])  # type: ignore[assignment]

    # Build clean away intervals for regime-matched 1166 pulse forensics.
    away_raw: list[tuple[float, float]] = []
    away_start: float | None = None
    for ts, st in _text_pts(dataset, CORE_ENTITIES["home_mode_1034"]):
        if st == "off" and away_start is None:
            away_start = ts
        elif st == "on" and away_start is not None:
            away_raw.append((away_start, ts))
            away_start = None
    if away_start is not None:
        away_raw.append((away_start, dataset.window_end_ts))
    away_intervals = intersect_intervals(base_intervals, union_intervals(away_raw))

    p1166 = _valid_num_pts(dataset, CORE_ENTITIES["slow_temp_1166"])
    pulses_1166 = detect_away_pulses(p1166, away_intervals)
    for ev in pulses_1166:
        ev["onset_str"] = format_cst(ev["onset_ts"])  # type: ignore[assignment]

    t_1166_start = p1166[0][0] if p1166 else dataset.window_start_ts
    away_1166_bg = intersect_intervals(away_intervals, [(t_1166_start, dataset.window_end_ts)])

    scans = {
        "1095_drops_onset_bg": scan_cooccurrence_fisher(
            [float(e["onset_ts"]) for e in drops_1095],
            dataset.whole_home_transitions,
            base_intervals,
            dataset.hvac_internal_entities,
            background_regime="all_clean_regimes",
        ),
        "1095_drops_trough_bg": scan_cooccurrence_fisher(
            [float(e["trough_ts"]) for e in drops_1095],
            dataset.whole_home_transitions,
            base_intervals,
            dataset.hvac_internal_entities,
            background_regime="all_clean_regimes",
        ),
        "1117_drops_onset_bg": scan_cooccurrence_fisher(
            [float(e["onset_ts"]) for e in drops_1117],
            dataset.whole_home_transitions,
            base_intervals,
            dataset.hvac_internal_entities,
            background_regime="all_clean_regimes",
        ),
        "1166_pulses_away_bg": scan_cooccurrence_fisher(
            [float(e["onset_ts"]) for e in pulses_1166],
            dataset.whole_home_transitions,
            away_1166_bg,
            dataset.hvac_internal_entities,
            background_regime="away_regime_only",
        ),
    }
    total_events = sum(int(sc["n_events"]) for sc in scans.values())
    total_sig = sum(int(sc["sig_non_hvac_count"]) for sc in scans.values())
    if total_events == 0:
        forensic_verdict = "NO_EVENTS"
    elif total_sig > 0:
        forensic_verdict = "COOCCURRENCE_DETECTED"
    else:
        forensic_verdict = "NO_EXTERNAL_TRIGGER"

    drop_masks: dict[int, list[tuple[float, float]]] = {
        1085: [],
        1095: [(float(ev["onset_ts"]) - 300.0, float(ev["trough_ts"]) + 1500.0) for ev in drops_1095],
        1105: [],
        1117: [(float(ev["onset_ts"]) - 300.0, float(ev["trough_ts"]) + 1500.0) for ev in drops_1117],
    }

    forensics = {
        "bit12_classifier": {
            "recommended_rule": "1029 >= 35.1C AND 1048 > 0 -> latch ON until 1029 <= 33.0C (no exit gate on 1048)",
            "entry_gated": bit12_entry_gated,
            "persist_40s_entry_gated": bit12_persist_40s,
            "by_day": by_day_eval,
        },
        "anomaly_events": {
            "1095_drops_count": len(drops_1095),
            "1095_drops": drops_1095,
            "1117_drops_count": len(drops_1117),
            "1117_drops": drops_1117,
            "1166_away_pulses_count": len(pulses_1166),
            "1166_away_pulses": pulses_1166,
        },
        "whole_home_cooccurrence_verdict": {
            "total_events_scanned": total_events,
            "total_sig_non_hvac_fdr_count": total_sig,
            "verdict": forensic_verdict,
            "scans": scans,
        },
    }
    return forensics, drop_masks


def _weighted_median(weighted_vals: Sequence[tuple[float, float]]) -> float | None:
    """Compute exact weighted median over (value, weight_sec) step-hold intervals."""
    valid = sorted((float(v), float(w)) for v, w in weighted_vals if w > 0.0)
    if not valid:
        return None
    half = sum(w for _, w in valid) * 0.5
    cum = 0.0
    for idx, (val, w) in enumerate(valid):
        cum += w
        if cum > half + 1e-9:
            return val
        if abs(cum - half) <= 1e-9 and idx + 1 < len(valid):
            return 0.5 * (val + valid[idx + 1][0])
    return valid[-1][0]


def _normalize_channel_word(text: str | None, numeric: float | None = None) -> str | None:
    """Normalize channel-word representations so '1' and '1.0' compare equal."""
    if text in (None, "", "unavailable", "unknown"):
        return None
    if numeric is not None and math.isfinite(numeric):
        val = float(numeric)
    else:
        cleaned = str(text).strip()
        try:
            val = float(cleaned)
        except ValueError:
            return cleaned
        if not math.isfinite(val):
            return cleaned
    if abs(val - round(val)) <= 1e-6:
        return str(int(round(val)))
    return f"{val:g}"


def _collapse_raw_runs(
    pts: Sequence[tuple[float, Any]],
    norm_fn: Any,
) -> list[tuple[float, Any]]:
    """Collapse consecutive duplicate state rows while keeping earliest run timestamp."""
    out: list[tuple[float, Any]] = []
    prev_norm: Any = object()
    for ts, val in pts:
        cur_norm = norm_fn(val)
        if out and cur_norm == prev_norm:
            continue
        out.append((ts, val))
        prev_norm = cur_norm
    return out


def _causal_origin_for_episode(
    ep_start: float,
    seg_start_ts: float,
    ts_home_raw: Sequence[float],
    ts_mode_raw: Sequence[float],
    ts_1143_raw: Sequence[float],
) -> float:
    """Recover true pre-segment episode origin when state carry-in predates segment start."""
    if abs(ep_start - seg_start_ts) > 1.0:
        return ep_start
    candidates: list[float] = []
    for ts_arr in (ts_home_raw, ts_mode_raw, ts_1143_raw):
        idx = bisect.bisect_right(ts_arr, ep_start) - 1
        if idx < 0:
            return ep_start
        candidates.append(float(ts_arr[idx]))
    return max(candidates) if candidates else ep_start


def _compute_comfort_alerts(
    dataset: AcquiredDataset,
    drop_masks: dict[int, list[tuple[float, float]]],
    study_threshold_c: float = DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
) -> dict[str, Any]:
    """Evaluate steady-state home-heating zone temperature deficits after 2h warmup."""
    home_raw = _collapse_raw_runs(
        _raw_state_pts(dataset, CORE_ENTITIES["home_mode_1034"]),
        lambda s: None if s in (None, "", "unavailable", "unknown") else str(s).strip(),
    )
    mode_raw = _collapse_raw_runs(
        _raw_state_pts(dataset, CORE_ENTITIES["run_mode_1041"]),
        lambda s: None if s in (None, "", "unavailable", "unknown") else str(s).strip(),
    )
    h143_raw = _collapse_raw_runs(
        _num_pts(dataset, CORE_ENTITIES["hydronic_1143"]),
        lambda v: None if (v is None or not math.isfinite(float(v))) else (1 if float(v) >= 0.5 else 0),
    )

    ts_home_raw = [p[0] for p in home_raw]
    v_home_raw = [p[1] for p in home_raw]
    ts_mode_raw = [p[0] for p in mode_raw]
    v_mode_raw = [p[1] for p in mode_raw]
    ts_1143_raw = [p[0] for p in h143_raw]
    v_1143_raw = [p[1] for p in h143_raw]

    def _is_active_at(t: float) -> bool:
        hm = _val_at(ts_home_raw, v_home_raw, t)
        if hm != "on":
            return False
        mode = _val_at(ts_mode_raw, v_mode_raw, t)
        if mode not in ("制热", "2"):
            return False
        v143 = _val_at(ts_1143_raw, v_1143_raw, t)
        return v143 is not None and v143 >= 0.5

    # Build continuous steady-state episodes per segment (skipping first 7200s warmup).
    steady_episodes: list[tuple[float, float, float]] = []
    for seg in dataset.segments:
        cuts = sorted(
            {seg.start_ts, seg.end_ts}
            | {t for t in ts_home_raw if seg.start_ts < t < seg.end_ts}
            | {t for t in ts_mode_raw if seg.start_ts < t < seg.end_ts}
            | {t for t in ts_1143_raw if seg.start_ts < t < seg.end_ts}
        )
        raw_active: list[tuple[float, float]] = []
        for a, b in zip(cuts[:-1], cuts[1:]):
            if b > a and _is_active_at(a):
                if raw_active and abs(a - raw_active[-1][1]) <= 1e-6:
                    raw_active[-1] = (raw_active[-1][0], b)
                else:
                    raw_active.append((a, b))
        for ep_start, ep_end in raw_active:
            ep_origin = _causal_origin_for_episode(
                ep_start,
                seg.start_ts,
                ts_home_raw,
                ts_mode_raw,
                ts_1143_raw,
            )
            ss_start = max(ep_start, ep_origin + 7200.0)
            if ep_end > ss_start + 1e-6:
                steady_episodes.append((ep_origin, ss_start, ep_end))

    t_end = float(dataset.window_end_ts)
    active_at_end = _is_active_at(t_end)
    zones_out: dict[str, Any] = {}
    for z in ZONES:
        temp_raw = _num_pts(dataset, z.temp_entity)
        sp_raw = _num_pts(dataset, z.setpoint_entity)
        ts_t = [p[0] for p in temp_raw]
        v_t = [p[1] for p in temp_raw]
        ts_sp = [p[0] for p in sp_raw]
        v_sp = [p[1] for p in sp_raw]
        z_masks = list(drop_masks.get(z.group_base_addr, []))

        clean_spans: list[tuple[float, float, float]] = []
        for ep_origin, ss_start, ep_end in steady_episodes:
            span_cuts = sorted(
                {ss_start, ep_end}
                | {t for t in ts_t if ss_start < t < ep_end}
                | {t for t in ts_sp if ss_start < t < ep_end}
            )
            invalid_spans: list[tuple[float, float]] = []
            for a, b in zip(span_cuts[:-1], span_cuts[1:]):
                if b <= a:
                    continue
                if _val_at(ts_t, v_t, a) is None or _val_at(ts_sp, v_sp, a) is None:
                    invalid_spans.append((a, b))
            bad_z = union_intervals(z_masks + invalid_spans)
            for c0, c1 in subtract_intervals([(ss_start, ep_end)], bad_z):
                if c1 > c0 + 1e-6:
                    clean_spans.append((ep_origin, c0, c1))

        clean_sec = 0.0
        weighted_deficits: list[tuple[float, float]] = []
        max_deficit: float | None = None
        latest_ts: float | None = None
        latest_ep_origin: float | None = None
        cur_streak_sec = 0.0
        max_streak_sec = 0.0
        prev_c1: float | None = None

        for ep_origin, c0, c1 in clean_spans:
            if prev_c1 is not None and c0 > prev_c1 + 1e-6:
                cur_streak_sec = 0.0
            piece_cuts = sorted(
                {c0, c1}
                | {t for t in ts_t if c0 < t < c1}
                | {t for t in ts_sp if c0 < t < c1}
            )
            for p0, p1 in zip(piece_cuts[:-1], piece_cuts[1:]):
                dt = p1 - p0
                if dt <= 0.0:
                    continue
                actual = _val_at(ts_t, v_t, p0)
                target = _val_at(ts_sp, v_sp, p0)
                if actual is None or target is None:
                    cur_streak_sec = 0.0
                    continue
                deficit = float(target) - float(actual)
                clean_sec += dt
                weighted_deficits.append((deficit, dt))
                max_deficit = deficit if max_deficit is None else max(max_deficit, deficit)
                latest_ts = p1
                latest_ep_origin = ep_origin
                if deficit >= float(study_threshold_c) - 1e-9:
                    cur_streak_sec += dt
                    max_streak_sec = max(max_streak_sec, cur_streak_sec)
                else:
                    cur_streak_sec = 0.0
            prev_c1 = c1

        end_temp = _val_at(ts_t, v_t, t_end)
        end_sp = _val_at(ts_sp, v_sp, t_end)
        end_masked = any((a - 1e-6) <= t_end <= (b + 1e-6) for a, b in z_masks)
        end_valid = (end_temp is not None) and (end_sp is not None) and (not end_masked)
        end_deficit: float | None = (float(end_sp) - float(end_temp)) if end_valid else None
        end_in_steady = bool(active_at_end and end_valid and clean_spans and abs(clean_spans[-1][2] - t_end) <= 1e-6)
        trailing_streak_sec = (
            cur_streak_sec
            if (end_in_steady and end_deficit is not None and end_deficit >= float(study_threshold_c) - 1e-9)
            else 0.0
        )

        ref_temp_c: float | None = None
        if z.group_base_addr == 1105 and z.ref_temp_entities:
            ref_pts = _valid_num_pts(dataset, z.ref_temp_entities[0])
            if ref_pts:
                ref_ts = [p[0] for p in ref_pts]
                ref_vals = [p[1] for p in ref_pts]
                ref_lookup_t = t_end if end_in_steady else (latest_ts if latest_ts is not None else t_end)
                rv = _val_at(ref_ts, ref_vals, ref_lookup_t)
                if rv is not None:
                    ref_temp_c = round(float(rv), 2)

        ep_cst = (
            format_cst(clean_spans[-1][0])
            if clean_spans
            else (format_cst(steady_episodes[-1][0]) if steady_episodes else None)
        )
        steady_min = round(clean_sec / 60.0, 2)
        if clean_sec < 1800.0 - 1e-6 or latest_ep_origin is None:
            entry: dict[str, Any] = {
                "zone_id": z.zone_id.value,
                "physical_room_cn": z.physical_room_cn,
                "group_base_addr": z.group_base_addr,
                "status": PEStatus.PE_UNEXCITED.value,
                "alert": False,
                "episode_start_cst": ep_cst,
                "steady_duration_min": steady_min,
                "median_deficit_C": None,
                "max_deficit_C": None,
                "latest_deficit_C": None,
                "sustained_ge_threshold_min": 0.0,
                "max_sustained_ge_threshold_min": round(max_streak_sec / 60.0, 2),
            }
        else:
            med_def = _weighted_median(weighted_deficits)
            is_study = z.group_base_addr == 1105
            is_alert = bool(
                is_study
                and active_at_end
                and end_in_steady
                and trailing_streak_sec >= 1800.0 - 1e-6
                and end_deficit is not None
                and end_deficit >= float(study_threshold_c) - 1e-9
            )
            entry = {
                "zone_id": z.zone_id.value,
                "physical_room_cn": z.physical_room_cn,
                "group_base_addr": z.group_base_addr,
                "status": "ALERT" if is_alert else "OK",
                "alert": is_alert,
                "episode_start_cst": ep_cst,
                "steady_duration_min": steady_min,
                "median_deficit_C": round(float(med_def), 2) if med_def is not None else None,
                "max_deficit_C": round(float(max_deficit), 2) if max_deficit is not None else None,
                "latest_deficit_C": round(float(end_deficit), 2) if end_deficit is not None else None,
                "sustained_ge_threshold_min": round(trailing_streak_sec / 60.0, 2),
                "max_sustained_ge_threshold_min": round(max_streak_sec / 60.0, 2),
            }
        if z.group_base_addr == 1105 and z.ref_temp_entities:
            entry["independent_ref_entity"] = z.ref_temp_entities[0]
            entry["independent_ref_temp_C"] = ref_temp_c
        zones_out[z.zone_id.value] = entry

    return {
        "policy": {
            "study_undertemp_threshold_C": round(float(study_threshold_c), 3),
            "supply_setpoint_policy": SUPPLY_SETPOINT_POLICY,
        },
        "study_1105": dict(zones_out[ZONES_BY_ADDR[1105].zone_id.value]),
        "zones": zones_out,
    }


def _fpt_fail_discriminator(item: dict[str, Any]) -> str:
    """Derive deterministic timestamp or count suffix for a FAIL item in fpt_matrix."""
    details = item.get("details")
    if isinstance(details, list) and details:
        failing = [d for d in details if isinstance(d, dict) and not d.get("passed", True)]
        csts = sorted(str(d["cst"]) for d in failing if d.get("cst"))
        if csts:
            return csts[-1]
        return f"failed_{len(failing)}"
    ts_candidates: list[str] = []
    for key in ("missed_away_setbacks", "already_away_duplicate_setbacks"):
        vals = item.get(key)
        if isinstance(vals, list):
            ts_candidates.extend(str(v) for v in vals if v)
    warns = item.get("presence_automation_warnings")
    if isinstance(warns, list):
        for w in warns:
            if isinstance(w, dict) and w.get("cst"):
                ts_candidates.append(str(w["cst"]))
    if ts_candidates:
        return sorted(ts_candidates)[-1]
    if str(item.get("test_id")) == "H6-05":
        return (
            f"false_{int(item.get('apple_single_drop_false_setbacks') or 0)}"
            f"_{int(item.get('indoor_unlock_false_triggers') or 0)}"
            f"_{int(item.get('home_state_unlock_false_triggers') or 0)}"
        )
    if "trials" in item and "passed" in item:
        trials = int(item.get("trials") or 0)
        passed = int(item.get("passed") or 0)
        return f"failed_{max(trials - passed, 0)}/{trials}"
    if item.get("active_dp_median_bar") is not None:
        return f"dp_{item['active_dp_median_bar']}"
    if item.get("max_observed_dp_C") is not None:
        return f"dp_{item['max_observed_dp_C']}"
    return "fail"


def evaluate_anomalies(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Evaluate a finished AFDD report deterministically into sorted anomaly records."""
    found: dict[str, dict[str, Any]] = {}

    def _add(kind: str, fingerprint: str, severity: str, summary: str, details: dict[str, Any]) -> None:
        if fingerprint not in found:
            found[fingerprint] = {
                "kind": kind,
                "fingerprint": fingerprint,
                "severity": severity,
                "summary": summary,
                "details": details,
            }

    # 1. Study steady-state under-temperature comfort alert.
    comfort = report.get("comfort_alerts") or {}
    study = comfort.get("study_1105") or (comfort.get("zones") or {}).get("1105_shufang") or {}
    if study.get("alert") is True:
        ep_cst = str(study.get("episode_start_cst") or "unknown")
        policy = comfort.get("policy") or {}
        _add(
            "study_undertemp_3c",
            f"study_undertemp_3c:{ep_cst}",
            "warning",
            f"Study (1105) steady-state under-temp alert (episode {ep_cst}, latest deficit {study.get('latest_deficit_C')}C).",
            {
                "zone_id": study.get("zone_id", "1105_shufang"),
                "episode_start_cst": ep_cst,
                "latest_deficit_C": study.get("latest_deficit_C"),
                "sustained_ge_threshold_min": study.get("sustained_ge_threshold_min"),
                "independent_ref_temp_C": study.get("independent_ref_temp_C"),
                "supply_setpoint_policy": policy.get("supply_setpoint_policy", SUPPLY_SETPOINT_POLICY),
            },
        )

    # 2. Functional Performance Test failures.
    for item in report.get("fpt_matrix") or []:
        if not isinstance(item, dict) or item.get("status") != FPTStatus.FAIL.value:
            continue
        test_id = str(item.get("test_id") or "unknown")
        suffix = _fpt_fail_discriminator(item)
        _add(
            "fpt_fail",
            f"fpt_fail:{test_id}:{suffix}",
            "error",
            f"{test_id} failed ({item.get('name', test_id)}).",
            {
                "test_id": test_id,
                "name": item.get("name"),
                "suffix": suffix,
            },
        )

    # 3. Physical residual and anti-condensation failures.
    res = report.get("residuals") or {}
    for key, side in (
        ("r410a_low_active_1162_1163", "low_active"),
        ("r410a_high_active_1164_1165", "high_active"),
        ("r410a_low_idle_1162_1163", "low_idle"),
        ("r410a_high_idle_1164_1165", "high_idle"),
    ):
        entry = res.get(key)
        if isinstance(entry, dict) and entry.get("status") == FPTStatus.FAIL.value:
            p95 = entry.get("abs_p95") if entry.get("abs_p95") is not None else entry.get("abs_p95_bar")
            _add(
                "residual_fail",
                f"residual:r410a_{side}",
                "error",
                f"R410A saturation residual FAIL on {key} (P95={p95} bar).",
                {"key": key, "abs_p95": p95, "p95_bar": p95},
            )
    for key, side in (
        ("humidity_ratio_1045_std_patm", "humidity_ratio_1045"),
        ("humidity_ratio_1046_std_patm", "humidity_ratio_1046"),
    ):
        entry = res.get(key)
        if isinstance(entry, dict) and entry.get("status") == FPTStatus.FAIL.value:
            _add(
                "residual_fail",
                f"residual:psychrometric_{side}",
                "error",
                f"Psychrometric residual FAIL on {key} (MAE={entry.get('abs_mae')} g/kg).",
                {"key": key, "abs_mae": entry.get("abs_mae")},
            )
    dp_res = res.get("dew_point_residuals_C") or {}
    if isinstance(dp_res, dict):
        for zk, entry in sorted(dp_res.items()):
            if isinstance(entry, dict) and entry.get("status") == FPTStatus.FAIL.value:
                _add(
                    "residual_fail",
                    f"residual:psychrometric_dew_point_{zk}",
                    "error",
                    f"Zone {zk} dew-point residual FAIL (MAE={entry.get('abs_mae')}C).",
                    {"zone_id": zk, "abs_mae": entry.get("abs_mae")},
                )
    winter_margins = ((res.get("anti_condensation_margins") or {}).get("winter_observed_and_vs_15C")) or {}
    if isinstance(winter_margins, dict):
        for zk, entry in sorted(winter_margins.items()):
            if isinstance(entry, dict) and (
                entry.get("summer_15C_status") == "CONDENSATION_RISK"
                or entry.get("status") == "CONDENSATION_RISK"
            ):
                _add(
                    "residual_fail",
                    f"residual:anti_condensation:{zk}",
                    "error",
                    f"Zone {zk} anti-condensation margin CONDENSATION_RISK.",
                    {
                        "zone_id": zk,
                        "dew_point_max_C": entry.get("dew_point_max_C"),
                        "margin_vs_summer_15C_at_winter_max_dp_C": entry.get("margin_vs_summer_15C_at_winter_max_dp_C"),
                    },
                )

    # 4. Whole-home external co-occurrence trigger detection.
    wh_verdict = ((report.get("drop_forensics") or {}).get("whole_home_cooccurrence_verdict")) or {}
    if wh_verdict.get("verdict") == "COOCCURRENCE_DETECTED":
        _add(
            "cooccurrence_detected",
            "cooccurrence_detected",
            "warning",
            "Whole-home Fisher+BH FDR scan detected non-HVAC co-occurrence triggers.",
            {
                "total_events_scanned": wh_verdict.get("total_events_scanned"),
                "total_sig_non_hvac_fdr_count": wh_verdict.get("total_sig_non_hvac_fdr_count"),
            },
        )

    # 5. New Persistence-of-Excitation detections.
    pe = report.get("pe_coverage") or {}
    watch = pe.get("excitation_watch") or {}
    regimes_by_name = {
        r.get("regime"): r
        for r in (pe.get("regime_matrix") or [])
        if isinstance(r, dict) and r.get("regime")
    }
    fallback_day = str(report.get("as_of_cst") or "")[:10] or "unknown"

    for obs in (watch.get("stage_word_1049") or {}).get("non_baseline_observations") or []:
        if not isinstance(obs, dict):
            continue
        whex = str(obs.get("word_hex") or "")
        dcst = str(obs.get("day_cst") or fallback_day)
        _add(
            "new_excitation",
            f"new_excitation:1049:{whex}:{dcst}",
            "info",
            f"Register 1049 observed non-baseline word {whex} on {dcst}.",
            obs,
        )

    for obs in (watch.get("stage_word_1050") or {}).get("non_baseline_observations") or []:
        if not isinstance(obs, dict):
            continue
        word = obs.get("word")
        dcst = str(obs.get("day_cst") or fallback_day)
        _add(
            "new_excitation",
            f"new_excitation:1050:{word}:{dcst}",
            "info",
            f"Register 1050 observed non-baseline word {word} on {dcst}.",
            obs,
        )

    hum = watch.get("humidifier_1168") or regimes_by_name.get("humidifier_1168") or {}
    if hum.get("status") in (PEStatus.EXCITED.value, PEStatus.PARTIAL_EXCITED.value):
        for dcst in (hum.get("active_days") or [fallback_day]):
            _add(
                "new_excitation",
                f"new_excitation:humidifier_1168:{dcst}",
                "info",
                f"Humidifier 1168 showed active excitation on {dcst}.",
                {"regime": "humidifier_1168", "day_cst": str(dcst), "status": hum.get("status")},
            )

    m1069 = watch.get("setpoint_mirror_1069") or regimes_by_name.get("setpoint_mirror_1069") or {}
    if m1069.get("status") in (PEStatus.EXCITED.value, PEStatus.PARTIAL_EXCITED.value):
        for dcst in (m1069.get("non_36_days") or [fallback_day]):
            _add(
                "new_excitation",
                f"new_excitation:setpoint_mirror_1069:{dcst}",
                "info",
                f"Register 1069 departed 36.0C baseline on {dcst}.",
                {
                    "regime": "setpoint_mirror_1069",
                    "day_cst": str(dcst),
                    "observed_values": m1069.get("observed_values"),
                },
            )

    ch = watch.get("channel_words_1134_1140") or regimes_by_name.get("channel_words_1134_1140") or {}
    if ch.get("status") in (PEStatus.EXCITED.value, PEStatus.PARTIAL_EXCITED.value):
        n1_by_entity = ch.get("non_one_days_by_entity") or {}
        if isinstance(n1_by_entity, dict) and n1_by_entity:
            for eid, days in sorted(n1_by_entity.items()):
                for dcst in (days or [fallback_day]):
                    _add(
                        "new_excitation",
                        f"new_excitation:{eid}:{dcst}",
                        "info",
                        f"Channel word {eid} left baseline value 1 on {dcst}.",
                        {"entity_id": eid, "day_cst": str(dcst)},
                    )
        else:
            distinct_by_e = (regimes_by_name.get("channel_words_1134_1140") or {}).get("distinct_values_by_entity") or {}
            emitted_ch = False
            if isinstance(distinct_by_e, dict):
                for eid, vals in sorted(distinct_by_e.items()):
                    if isinstance(vals, list) and any(
                        _normalize_channel_word(str(v)) not in (None, "1") for v in vals
                    ):
                        emitted_ch = True
                        _add(
                            "new_excitation",
                            f"new_excitation:{eid}:{fallback_day}",
                            "info",
                            f"Channel word {eid} excited ({vals}).",
                            {"entity_id": eid, "day_cst": fallback_day, "values": vals},
                        )
            if not emitted_ch:
                _add(
                    "new_excitation",
                    f"new_excitation:channel_words_1134_1140:{fallback_day}",
                    "info",
                    "Channel words 1134-1140 showed excitation.",
                    {"regime": "channel_words_1134_1140", "day_cst": fallback_day},
                )

    return sorted(found.values(), key=lambda x: (str(x["kind"]), str(x["fingerprint"])))


def analyze_dataset(
    dataset: AcquiredDataset,
    *,
    study_threshold_c: float = DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
) -> dict[str, Any]:
    """Run all deterministic AFDD domains on an AcquiredDataset."""
    residuals, cycling_kpis, _, bit12_samples = _compute_cycling_and_residuals(dataset)
    lags = _compute_lags(dataset)
    drop_forensics, drop_masks = _compute_drop_forensics(dataset, bit12_samples)
    zone_gain = _compute_zone_gain(dataset, drop_masks)
    comfort_alerts = _compute_comfort_alerts(dataset, drop_masks, study_threshold_c=study_threshold_c)
    fpt_matrix = _compute_fpt_matrix(dataset, residuals, cycling_kpis)
    pe_coverage = _compute_pe_coverage(dataset, bit12_samples)
    fc03_diff = _compute_fc03_diff(dataset)

    report_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "as_of_ts": round(dataset.window_end_ts, 6),
        "as_of_cst": format_cst(dataset.window_end_ts),
        "window": {
            "source": dataset.source,
            "start_ts": round(dataset.window_start_ts, 6),
            "end_ts": round(dataset.window_end_ts, 6),
            "start_cst": format_cst(dataset.window_start_ts),
            "end_cst": format_cst(dataset.window_end_ts),
            "h6_cutover_cst": H6_CUTOVER_ISO,
            "continuous_segments_count": len(dataset.segments),
            "continuous_segments": [
                {
                    "seg_id": s.seg_id,
                    "start_ts": round(s.start_ts, 6),
                    "end_ts": round(s.end_ts, 6),
                    "start_cst": format_cst(s.start_ts),
                    "end_cst": format_cst(s.end_ts),
                    "duration_min": s.duration_min,
                    "break_reasons": list(s.break_reasons),
                }
                for s in dataset.segments
            ],
        },
        "residuals": residuals,
        "lags": lags,
        "zone_gain": zone_gain,
        "comfort_alerts": comfort_alerts,
        "cycling_kpis": cycling_kpis,
        "fpt_matrix": fpt_matrix,
        "pe_coverage": pe_coverage,
        "fc03_diff": fc03_diff,
        "drop_forensics": drop_forensics,
    }
    canonical = json.dumps(report_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    report_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {**report_body, "report_sha256": report_sha256}


def analyze_from_sqlite(
    db_path: Path | str,
    *,
    whole_home_db_path: Path | str | None = None,
    fc03_path: Path | str | None = None,
    hours: float | None = None,
    study_threshold_c: float = DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
) -> dict[str, Any]:
    """Read local SQLite database read-only and return deterministic AFDD report."""
    dataset = acquire_from_sqlite(
        db_path,
        whole_home_db_path=whole_home_db_path,
        fc03_path=fc03_path,
        hours=hours,
    )
    return analyze_dataset(dataset, study_threshold_c=study_threshold_c)


def analyze_from_r2_live(
    *,
    hours: float = 48.0,
    fc03_path: Path | str | None = None,
    ssh_host: str = "r2",
    study_threshold_c: float = DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
) -> dict[str, Any]:
    """Stream read-only WAL data via `ssh r2` and return deterministic AFDD report."""
    dataset = acquire_from_r2_live(hours=hours, fc03_path=fc03_path, ssh_host=ssh_host)
    return analyze_dataset(dataset, study_threshold_c=study_threshold_c)


def serialize_report(report: dict[str, Any], *, compact: bool = False) -> str:
    """Serialize AFDD report deterministically (sort_keys=True)."""
    if compact:
        return json.dumps(report, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
