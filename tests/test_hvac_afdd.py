"""Behavior, independent-oracle, and fault-injection tests for the deterministic HVAC AFDD engine."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Iterable
from unittest import mock

from tools.hvac_afdd import (
    BASELINE_1049_WORDS,
    BASELINE_1050_WORDS,
    CST,
    DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
    H6_CUTOVER_TS,
    SCHEMA_VERSION,
    SUPPLY_SETPOINT_POLICY,
    ZONES_BY_ADDR,
    EngineStateMachine,
    FPTStatus,
    OperatingRegime,
    PEStatus,
    acquire_from_r2_live,
    analyze_from_sqlite,
    ashrae_pws_kpa,
    dew_point_c,
    evaluate_anomalies,
    evaluate_bit12_hysteresis,
    evaluate_r410a_residuals,
    fit_rc_trajectory_ode,
    humidity_ratio_g_kg,
    per_cycle_prewhitened_ccf,
    r410a_psat_gauge_bar,
    scan_cooccurrence_fisher,
    serialize_report,
    summer_condensation_margin,
    supercooled_dew_point_c,
    validate_ssh_host,
)
from tools.hvac_afdd.__main__ import main as cli_main
from tools.hvac_afdd.physics import (
    build_grid_segments,
    detect_compressor_cycles,
    detect_hydronic_cycles,
    pooled_ccf,
)

# Literal canonical zone tuples independent of domain.py registry internals.
# (addr, temp_eid, rh_eid, dew_eid, setpoint_eid, climate_eid, radiant_eid, home_c, away_c)
_LITERAL_ZONES: tuple[tuple[int, str, str, str, str, str, str, float, float], ...] = (
    (
        1085,
        "sensor.ke_ting_wen_du",
        "sensor.ke_ting_shi_du",
        "sensor.ke_ting_lu_dian",
        "sensor.1085_zu_mu_biao_wen_du_1094",
        "climate.ke_ting_heng_wen_qi",
        "switch.ke_ting_fu_she",
        24.0,
        18.0,
    ),
    (
        1095,
        "sensor.zhu_wo_wen_du",
        "sensor.zhu_wo_shi_du",
        "sensor.zhu_wo_lu_dian",
        "sensor.1095_zu_mu_biao_wen_du_1104",
        "climate.zhu_wo_heng_wen_qi",
        "switch.zhu_wo_fu_she",
        25.0,
        18.0,
    ),
    (
        1105,
        "sensor.ci_wo_wen_du",
        "sensor.ci_wo_shi_du",
        "sensor.ci_wo_lu_dian",
        "sensor.1105_zu_mu_biao_wen_du_1113",
        "climate.ci_wo_heng_wen_qi",
        "switch.ci_wo_fu_she",
        26.0,
        18.0,
    ),
    (
        1117,
        "sensor.shu_fang_wen_du",
        "sensor.shu_fang_shi_du",
        "sensor.shu_fang_lu_dian",
        "sensor.1117_zu_mu_biao_wen_du_1115",
        "climate.shu_fang_heng_wen_qi",
        "switch.shu_fang_fu_she",
        25.0,
        18.0,
    ),
)

# Published Lemmon (2003) / NIST R410A bubble-point gauge pressures (bar = p_abs - 1.01325).
_NIST_R410A_PL_GAUGE_TABLE: tuple[tuple[float, float], ...] = (
    (-10.0, 4.7328),
    (-5.0, 5.7924),
    (-4.0, 6.0210),
    (-3.0, 6.2553),
    (-2.0, 6.4955),
    (0.0, 6.9938),
    (5.0, 8.3488),
    (10.0, 9.8698),
    (15.0, 11.5694),
    (20.0, 13.4613),
    (25.0, 15.5592),
    (30.0, 17.8782),
    (35.0, 20.4339),
    (40.0, 23.2432),
)
_NIST_PL_MAP = dict(_NIST_R410A_PL_GAUGE_TABLE)

# Published ASHRAE Handbook Fundamentals Ch. 1 SI Hyland-Wexler pws reference values (kPa).
_ASHRAE_PWS_TABLE: tuple[tuple[float, float, bool], ...] = (
    (-10.0, 0.25990, True),
    (-2.0, 0.51772, True),
    (0.0, 0.61121, True),
    (20.0, 2.33880, True),
    (25.0, 3.16922, True),
)


def _indep_magnus_w_g_kg(temp_c: float, rh_pct: float) -> float:
    """Independent Magnus saturation approximation for synthetic fixture construction."""
    pws_kpa = 0.61094 * math.exp((17.625 * temp_c) / (243.04 + temp_c))
    pw = (rh_pct / 100.0) * pws_kpa
    return 621.945 * pw / (101.325 - pw)


def _indep_magnus_dp_c(temp_c: float, rh_pct: float) -> float:
    """Independent Magnus dew-point formula for synthetic fixture construction."""
    gamma = math.log(rh_pct / 100.0) + (17.625 * temp_c) / (243.04 + temp_c)
    return (243.04 * gamma) / (17.625 - gamma)


def _create_mini_recorder_db(
    db_path: Path,
    states_spec: Iterable[tuple[str, float, str, dict[str, object] | None]],
    events_spec: Iterable[tuple[str, float, dict[str, object] | None]] = (),
) -> None:
    """Create a realistic Home Assistant Recorder SQLite schema fixture."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("CREATE TABLE states_meta (metadata_id INTEGER PRIMARY KEY, entity_id TEXT UNIQUE)")
        cur.execute("CREATE TABLE state_attributes (attributes_id INTEGER PRIMARY KEY, shared_attrs TEXT)")
        cur.execute(
            "CREATE TABLE states (state_id INTEGER PRIMARY KEY, metadata_id INTEGER, state TEXT, "
            "attributes_id INTEGER, last_changed_ts REAL, last_updated_ts REAL)"
        )
        cur.execute("CREATE TABLE event_types (event_type_id INTEGER PRIMARY KEY, event_type TEXT UNIQUE)")
        cur.execute("CREATE TABLE event_data (data_id INTEGER PRIMARY KEY, shared_data TEXT)")
        cur.execute(
            "CREATE TABLE events (event_id INTEGER PRIMARY KEY, event_type_id INTEGER, "
            "time_fired_ts REAL, data_id INTEGER)"
        )

        eid_map: dict[str, int] = {}
        attr_map: dict[str, int] = {}
        for eid, ts, st, attrs in states_spec:
            if eid not in eid_map:
                mid = len(eid_map) + 1
                eid_map[eid] = mid
                cur.execute("INSERT INTO states_meta VALUES (?, ?)", (mid, eid))
            else:
                mid = eid_map[eid]
            aid: int | None = None
            if attrs is not None:
                js = json.dumps(attrs, sort_keys=True, ensure_ascii=False)
                if js not in attr_map:
                    aid = len(attr_map) + 1
                    attr_map[js] = aid
                    cur.execute("INSERT INTO state_attributes VALUES (?, ?)", (aid, js))
                else:
                    aid = attr_map[js]
            cur.execute(
                "INSERT INTO states (metadata_id, state, attributes_id, last_changed_ts, last_updated_ts) "
                "VALUES (?, ?, ?, ?, ?)",
                (mid, st, aid, ts, ts),
            )

        et_map: dict[str, int] = {}
        ed_map: dict[str, int] = {}
        for et, ts, data in events_spec:
            if et not in et_map:
                etid = len(et_map) + 1
                et_map[et] = etid
                cur.execute("INSERT INTO event_types VALUES (?, ?)", (etid, et))
            else:
                etid = et_map[et]
            did: int | None = None
            if data is not None:
                js = json.dumps(data, sort_keys=True, ensure_ascii=False)
                if js not in ed_map:
                    did = len(ed_map) + 1
                    ed_map[js] = did
                    cur.execute("INSERT INTO event_data VALUES (?, ?)", (did, js))
                else:
                    did = ed_map[js]
            cur.execute(
                "INSERT INTO events (event_type_id, time_fired_ts, data_id) VALUES (?, ?, ?)",
                (etid, ts, did),
            )

        cur.execute("CREATE INDEX ix_states_metadata_id_last_updated_ts ON states (metadata_id, last_updated_ts)")
        cur.execute("CREATE INDEX ix_events_time_fired_ts ON events (time_fired_ts)")
        conn.commit()
    finally:
        conn.close()


def _baseline_hvac_rows(t0: float, duration_min: int = 40) -> list[tuple[str, float, str, dict[str, object] | None]]:
    """Generate clean continuous HVAC heating rows on a 10s cadence from independent physical tables."""
    rows: list[tuple[str, float, str, dict[str, object] | None]] = [
        ("sensor.hvac_lian_jie_zhuang_tai", t0, "connected", None),
        ("select.yun_xing_mo_shi", t0, "制热", None),
        ("sensor.lian_dong_hou_xuan_yuan_zi_1143", t0, "1", None),
        ("switch.jia_shi_gong_neng", t0, "off", None),
        ("switch.chu_wei_fu_she", t0, "on", None),
        ("weather.yu_hua_tai", t0, "cloudy", {"temperature": 3.0, "pressure": 1020.0}),
    ]
    for _, _, _, _, sp_eid, cli_eid, rad_eid, home_c, _ in _LITERAL_ZONES:
        rows.append((rad_eid, t0, "on", None))
        rows.append((sp_eid, t0, str(home_c), None))
        rows.append((cli_eid, t0, "heat", {"temperature": home_c}))
    for addr in range(1134, 1141):
        rows.append((f"sensor.tong_dao_yuan_zi_{addr}", t0, "1", None))

    steps = duration_min * 6
    for k in range(steps + 1):
        t = t0 + k * 10.0
        comp_on = (k % 90) < 60
        s48 = 25 if comp_on else 0
        t29 = 35.6 if comp_on else 29.0
        b12 = 1 if t29 >= 35.1 else 0
        b0 = 1 if s48 == 0 else 0
        s50 = (b12 << 12) | b0
        t62 = -3.0 if comp_on else 5.0
        p63 = round(_NIST_PL_MAP[t62], 1)
        t64 = 40.0 if comp_on else 25.0
        p65 = round(_NIST_PL_MAP[t64], 1)

        rows.extend([
            ("sensor.ji_cun_qi_1048_dai_he_yan", t, str(s48), None),
            ("sensor.jie_duan_zi_1050", t, str(s50), None),
            ("sensor.chu_li_ce_kong_qi_wen_du_1029", t, f"{t29:.1f}", None),
            ("sensor.chu_li_ce_kong_qi_xiang_dui_shi_du_1030", t, "35.0", None),
            ("sensor.shi_wai_wen_du", t, "2.0", None),
            ("sensor.shi_wai_shi_du", t, "75.0", None),
            ("sensor.man_bian_wen_du_hou_xuan_1057", t, "36.0", None),
            ("sensor.man_bian_wen_du_hou_xuan_1060", t, "34.0", None),
            ("sensor.di_ce_bao_he_wen_du_1162", t, f"{t62:.1f}", None),
            ("sensor.di_ce_biao_ya_1163", t, f"{p63:.1f}", None),
            ("sensor.gao_ce_bao_he_wen_du_1164", t, f"{t64:.1f}", None),
            ("sensor.gao_ce_biao_ya_1165", t, f"{p65:.1f}", None),
        ])
        w_ref = _indep_magnus_w_g_kg(2.0, 75.0)
        w_proc = _indep_magnus_w_g_kg(t29, 35.0)
        rows.append(("sensor.can_kao_ce_han_shi_liang_1045", t, f"{w_ref:.2f}", None))
        rows.append(("sensor.chu_li_ce_han_shi_liang_1046", t, f"{w_proc:.2f}", None))
        for _, temp_eid, rh_eid, dew_eid, _, _, _, _, _ in _LITERAL_ZONES:
            zt = 23.0 + 0.002 * k
            zh = 45.0
            zd = _indep_magnus_dp_c(zt, zh)
            rows.append((temp_eid, t, f"{zt:.1f}", None))
            rows.append((rh_eid, t, f"{zh:.1f}", None))
            rows.append((dew_eid, t, f"{zd:.1f}", None))
    return rows


class ThermodynamicReferenceTest(unittest.TestCase):
    """Verify Lemmon R410A, ASHRAE Ch. 1 §5 psychrometrics (frost vs supercooled dew), and 15C margin."""

    def test_r410a_lemmon_pl_against_nist_table(self) -> None:
        for temp_c, ref_gauge_bar in _NIST_R410A_PL_GAUGE_TABLE:
            calc = r410a_psat_gauge_bar(temp_c, curve="pL")
            self.assertAlmostEqual(calc, ref_gauge_bar, delta=0.05)

    def test_ashrae_pws_humidity_ratio_frost_point_and_supercooled_dew_point(self) -> None:
        # 1) Independent ASHRAE Hyland-Wexler saturation vapor pressure table check
        for temp_c, ref_kpa, allow_ice in _ASHRAE_PWS_TABLE:
            self.assertAlmostEqual(ashrae_pws_kpa(temp_c, allow_ice=allow_ice), ref_kpa, delta=0.001)

        # 2) Above-freezing conditions: humidity ratio matches saturated W(T_dp, 100%)
        for temp_c, rh_pct in ((10.0, 60.0), (20.0, 45.0), (25.0, 50.0), (26.0, 55.0)):
            td = dew_point_c(temp_c, rh_pct)
            self.assertIsNotNone(td)
            assert td is not None
            w_air = humidity_ratio_g_kg(temp_c, rh_pct)
            w_sat_at_td = humidity_ratio_g_kg(td, 100.0)
            assert w_air is not None and w_sat_at_td is not None
            self.assertLess(abs(w_air - w_sat_at_td), 0.005)
            td_back = dew_point_c(td, 100.0)
            assert td_back is not None
            self.assertLess(abs(td_back - td), 0.01)

        # 3) P2-3 Audit Reference Points:
        # 5C / 40% RH -> frost point over ice = -6.63723 C, W = 2.14957 g/kg; supercooled dew = -7.47754 C
        td_5_40 = dew_point_c(5.0, 40.0)
        w_5_40 = humidity_ratio_g_kg(5.0, 40.0)
        sc_5_40 = supercooled_dew_point_c(5.0, 40.0)
        assert td_5_40 is not None and w_5_40 is not None and sc_5_40 is not None
        self.assertAlmostEqual(td_5_40, -6.63723, delta=0.01)
        self.assertAlmostEqual(w_5_40, 2.14957, delta=0.01)
        self.assertLess(abs(w_5_40 - (humidity_ratio_g_kg(td_5_40, 100.0) or 0.0)), 0.002)
        self.assertAlmostEqual(sc_5_40, -7.47754, delta=0.01)

        # -2C / 80% RH -> ASHRAE ice-basis RH gives -4.64363 C (W = 2.55268 g/kg);
        # WMO liquid-basis RH over ice gives -4.41442 C (W = 2.60322 g/kg);
        # explicit supercooled liquid dew point gives -4.98419 C.
        td_ice = dew_point_c(-2.0, 80.0, rh_basis="ashrae_ice_below_zero")
        w_ice = humidity_ratio_g_kg(-2.0, 80.0, rh_basis="ashrae_ice_below_zero")
        td_wmo_frost = dew_point_c(-2.0, 80.0, rh_basis="wmo_liquid")
        w_wmo = humidity_ratio_g_kg(-2.0, 80.0, rh_basis="wmo_liquid")
        sc_neg2 = supercooled_dew_point_c(-2.0, 80.0)
        assert all(v is not None for v in (td_ice, w_ice, td_wmo_frost, w_wmo, sc_neg2))
        assert td_ice is not None and w_ice is not None and td_wmo_frost is not None and w_wmo is not None and sc_neg2 is not None
        self.assertAlmostEqual(td_ice, -4.64363, delta=0.01)
        self.assertAlmostEqual(w_ice, 2.55268, delta=0.01)
        self.assertLess(abs(w_ice - (humidity_ratio_g_kg(td_ice, 100.0) or 0.0)), 0.002)
        self.assertAlmostEqual(td_wmo_frost, -4.41442, delta=0.01)
        self.assertAlmostEqual(w_wmo, 2.60322, delta=0.01)
        self.assertLess(abs(w_wmo - (humidity_ratio_g_kg(td_wmo_frost, 100.0) or 0.0)), 0.002)
        self.assertAlmostEqual(sc_neg2, -4.98419, delta=0.01)

        # 4) 0C ice/liquid seam stability check
        td_seam = dew_point_c(10.0, 49.8)
        assert td_seam is not None
        self.assertAlmostEqual(td_seam, 0.0, delta=0.1)
        w_seam = humidity_ratio_g_kg(10.0, 49.8)
        w_seam_sat = humidity_ratio_g_kg(td_seam, 100.0)
        assert w_seam is not None and w_seam_sat is not None
        self.assertLess(abs(w_seam - w_seam_sat), 0.002)

    def test_summer_15c_condensation_margin_classification(self) -> None:
        safe = summer_condensation_margin(25.0, 45.0, 15.0)
        warn = summer_condensation_margin(25.0, 50.0, 15.0)
        risk = summer_condensation_margin(25.0, 55.0, 15.0)
        risk26 = summer_condensation_margin(26.0, 55.0, 15.0)
        self.assertEqual(safe["status"], "SAFE")
        self.assertAlmostEqual(float(safe["margin_C"]), 2.75, delta=0.05)
        self.assertEqual(warn["status"], "WARN_BUFFER")
        self.assertAlmostEqual(float(warn["margin_C"]), 1.14, delta=0.05)
        self.assertEqual(risk["status"], "CONDENSATION_RISK")
        self.assertLess(float(risk["margin_C"]), 0.0)
        self.assertEqual(risk26["status"], "CONDENSATION_RISK")
        self.assertAlmostEqual(float(risk26["margin_C"]), -1.27, delta=0.05)


class LagDriftFaultInjectionTest(unittest.TestCase):
    """Detect hydronic lag drift (150s -> 330s) while suppressing decoupled slow-ramp correlation."""

    def _run_lag_pair(self, lag_sec: int) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        dt = 30.0
        t0 = 1_797_300_000.0
        n_steps = 600
        lag_steps = int(round(lag_sec / dt))
        p57: list[tuple[float, float]] = []
        p60: list[tuple[float, float]] = []
        pdp: list[tuple[float, float]] = []
        for i in range(n_steps):
            t = t0 + i * dt
            ramp = 0.04 * i
            v57 = round(26.0 + ramp + 3.0 * math.sin(2.0 * math.pi * i / 60.0), 1)
            j = max(0, i - lag_steps)
            v60 = round(24.0 + 0.04 * j + 2.8 * math.sin(2.0 * math.pi * j / 60.0), 1)
            vdp = round(8.0 + 0.04 * i + 2.0 * math.sin(2.0 * math.pi * i / 14.0 + 1.1), 1)
            p57.append((t, v57))
            p60.append((t, v60))
            pdp.append((t, vdp))

        gs = build_grid_segments([(t0, t0 + (n_steps - 1) * dt)], {"1057": p57, "1060": p60, "dp": pdp}, dt)
        cycles = detect_hydronic_cycles(gs, dt)
        coupled = per_cycle_prewhitened_ccf(gs, cycles, "1057", "1060", dt, max_lag_sec=420)
        neg_ctrl = per_cycle_prewhitened_ccf(gs, cycles, "dp", "1057", dt, max_lag_sec=300, is_neg_control=True)
        raw_pooled = pooled_ccf(gs, "dp", "1057", dt, 300, diff=False)
        return coupled, neg_ctrl, raw_pooled

    def test_hydronic_lag_drift_150s_to_330s_and_negative_control(self) -> None:
        base_ccf, neg_ccf, raw_neg = self._run_lag_pair(150)
        drifted_ccf, _, _ = self._run_lag_pair(330)

        self.assertGreaterEqual(int(base_ccf["valid_cycles"]), 6)
        self.assertEqual(base_ccf["lag_sec"]["median"], 150.0)
        self.assertEqual(drifted_ccf["lag_sec"]["median"], 330.0)
        self.assertGreaterEqual(float(drifted_ccf["peak_r"]["median"]), 0.7)

        self.assertGreater(abs(float(raw_neg["max_abs_r"])), 0.5)
        self.assertLess(abs(float(neg_ccf["r_at_lag0"]["median"])), 0.2)
        self.assertLess(float(neg_ccf["peak_r"]["median"]), 0.2)


class CompressorCycleFilteringTest(unittest.TestCase):
    """Verify minimum >=60s duration and no bridging across segment breaks."""

    def test_interrupted_and_short_cycles_filtered_out(self) -> None:
        dt = 10.0
        t0 = 1_797_300_000.0
        # Seg 1: clean 70s ON cycle (k=2..8 -> 7 ticks = 70s) and short 50s ON cycle (k=12..16 -> 50s)
        s1_pts = []
        for k in range(25):
            on = (2 <= k <= 8) or (12 <= k <= 16)
            s1_pts.append((t0 + k * dt, 25.0 if on else 0.0))
        # Seg 2 & 3: a 70s ON period split across a segment break into 30s + 40s halves -> 0 valid cycles
        t_b = t0 + 1000.0
        s2_pts = [(t_b + k * dt, 25.0 if k >= 5 else 0.0) for k in range(8)]  # 5..7 = 30s ON at end of seg 2
        t_c = t_b + 200.0
        s3_pts = [(t_c + k * dt, 25.0 if k <= 3 else 0.0) for k in range(8)]  # 0..3 = 40s ON at start of seg 3

        gs_clean = build_grid_segments([(t0, t0 + 240.0)], {"1048": s1_pts}, dt)
        cycles_clean = detect_compressor_cycles(gs_clean, dt)
        self.assertEqual(len(cycles_clean), 1)
        self.assertGreaterEqual(cycles_clean[0][5], 60.0)

        gs_split = build_grid_segments(
            [(t_b, t_b + 70.0), (t_c, t_c + 70.0)],
            {"1048": s2_pts + s3_pts},
            dt,
        )
        self.assertEqual(detect_compressor_cycles(gs_split, dt), [])


class RefrigerantProbeBiasTest(unittest.TestCase):
    """Detect +3.0C probe bias on 1162 against independent NIST R410A table values."""

    def test_probe_bias_positive_and_clean_negative_control(self) -> None:
        clean_pairs = [(t, round(p_g, 1)) for t, p_g in _NIST_R410A_PL_GAUGE_TABLE for _ in range(3)]
        biased_pairs = [(t + 3.0, round(p_g, 1)) for t, p_g in _NIST_R410A_PL_GAUGE_TABLE for _ in range(3)]

        clean_res = evaluate_r410a_residuals(clean_pairs)
        biased_res = evaluate_r410a_residuals(biased_pairs)

        self.assertFalse(clean_res["anomaly_detected"])
        self.assertEqual(clean_res["status"], "PASS")
        self.assertLessEqual(float(clean_res["abs_p95"]), 0.1)

        self.assertTrue(biased_res["anomaly_detected"])
        self.assertEqual(biased_res["status"], "FAIL")
        self.assertGreater(float(biased_res["abs_p95"]), 0.1)


class ThermalRCDegradationOracleTest(unittest.TestCase):
    """Verify 2-param RC Trajectory-ODE against independent exact exponential solution & unexcited empty input."""

    def _simulate_exact_ode(
        self,
        *,
        a_true: float,
        b_true: float,
        n_steps: int = 36,
        dt_sec: float = 600.0,
    ) -> list[dict[str, float]]:
        dt_h = dt_sec / 3600.0
        k_tot = a_true + b_true
        t_room = 21.0
        ivs: list[dict[str, float]] = []
        for idx in range(n_steps):
            t57 = 36.0 if idx < 18 else 29.0
            tout = 2.0 + 1.5 * math.sin(idx / 5.0)
            t_eq = (a_true * t57 + b_true * tout) / k_tot
            t_next = t_eq + (t_room - t_eq) * math.exp(-k_tot * dt_h)
            ivs.append({
                "t0": idx * dt_sec,
                "t1": (idx + 1) * dt_sec,
                "tz0": t_room,
                "tz1": t_next,
                "t57": t57,
                "tout": tout,
                "tgt": 25.0,
                "dt_h": dt_h,
            })
            t_room = t_next
        return ivs

    def test_rc_degradation_detection_and_unexcited_status(self) -> None:
        empty_fit = fit_rc_trajectory_ode([])
        self.assertEqual(empty_fit["status"], PEStatus.PE_UNEXCITED.value)
        self.assertIsNone(empty_fit["a_h_inv"])
        self.assertIsNone(empty_fit["b_h_inv"])
        self.assertIsNone(empty_fit["eta"])
        self.assertIsNone(empty_fit["t_eq_at_36_2_C"])
        self.assertIsNone(empty_fit["train_traj_rmse_C"])

        healthy = fit_rc_trajectory_ode([self._simulate_exact_ode(a_true=0.24, b_true=0.10)])
        degraded = fit_rc_trajectory_ode([self._simulate_exact_ode(a_true=0.12, b_true=0.10)])
        self.assertEqual(healthy["status"], PEStatus.EXCITED.value)
        self.assertEqual(degraded["status"], PEStatus.EXCITED.value)
        self.assertAlmostEqual(float(healthy["a_h_inv"]), 0.24, delta=0.015)
        self.assertAlmostEqual(float(healthy["b_h_inv"]), 0.10, delta=0.015)
        self.assertAlmostEqual(float(degraded["a_h_inv"]), 0.12, delta=0.015)
        self.assertLess(float(degraded["a_h_inv"]), float(healthy["a_h_inv"]) * 0.65)
        self.assertLess(float(degraded["eta"]), float(healthy["eta"]))


class WholeHomeCooccurrenceForensicsTest(unittest.TestCase):
    """Verify event-level 10-min Fisher + BH FDR detects real triggers and suppresses bursty traps."""

    def test_synchronized_switch_detected_vs_independent_and_burst_trap(self) -> None:
        t0 = 1_797_200_000.0
        bg_intervals = [(t0, t0 + 72.0 * 3600.0)]
        drop_ts = [t0 + (6 + 10 * i) * 3600.0 for i in range(6)]

        trigger_ts = [t - 120.0 for t in drop_ts]
        burst_ts = [drop_ts[0] - 100.0 + 5.0 * k for k in range(25)] + [t0 + 1800.0]
        transitions: dict[str, list[float]] = {
            "switch.balcony_window": trigger_ts,
            "sensor.bursty_mi_home_trap": burst_ts,
        }
        for idx in range(100):
            transitions[f"sensor.bg_noise_{idx}"] = [t0 + (idx + 1) * 900.0, t0 + (idx + 1) * 1800.0]

        pos_scan = scan_cooccurrence_fisher(drop_ts, transitions, bg_intervals, frozenset())
        self.assertEqual(pos_scan["status"], "TESTED")
        sig_eids = [item["entity_id"] for item in pos_scan["sig_non_hvac_fdr"]]
        self.assertIn("switch.balcony_window", sig_eids)
        self.assertNotIn("sensor.bursty_mi_home_trap", sig_eids)

        transitions_clean = {k: v for k, v in transitions.items() if k != "switch.balcony_window"}
        neg_scan = scan_cooccurrence_fisher(drop_ts, transitions_clean, bg_intervals, frozenset())
        self.assertEqual(neg_scan["status"], "TESTED")
        self.assertEqual(neg_scan["sig_non_hvac_count"], 0)
        self.assertEqual(neg_scan["sig_non_hvac_fdr"], [])

        no_ev = scan_cooccurrence_fisher([], transitions, bg_intervals, frozenset())
        self.assertEqual(no_ev["status"], "NO_EVENTS")


class Bit12HysteresisStateMachineTest(unittest.TestCase):
    """Verify causal bit12 latch entry/coast/exit, 40s vs 35s persistence, and 12-16 zero FP."""

    def test_state_machine_entry_coast_exit_and_segment_reset(self) -> None:
        sm = EngineStateMachine()
        sm.reset_for_segment(1)
        regime = sm.step(10.0, 35.8, 0.0)
        self.assertFalse(sm.bit12_virtual_latch)
        self.assertEqual(regime, OperatingRegime.OFF_AWAY_IDLE)

        regime = sm.step(20.0, 35.1, 24.0, hydronic_1143=1.0)
        self.assertTrue(sm.bit12_virtual_latch)
        self.assertEqual(regime, OperatingRegime.HEATING_ACTIVE)

        regime = sm.step(30.0, 34.0, 0.0, hydronic_1143=1.0)
        self.assertTrue(sm.bit12_virtual_latch)
        self.assertEqual(regime, OperatingRegime.HEATING_COAST)

        sm.step(40.0, 33.0, 0.0, hydronic_1143=1.0)
        self.assertFalse(sm.bit12_virtual_latch)

        sm.step(50.0, 35.5, 30.0, hydronic_1143=1.0)
        self.assertTrue(sm.bit12_virtual_latch)
        sm.reset_for_segment(2)
        self.assertFalse(sm.bit12_virtual_latch)

    def test_dec16_low_peak_regime_zero_false_positives(self) -> None:
        samples = [
            {"seg_idx": 1, "ts": 1000.0 + 10.0 * k, "day": "2026-12-16", "bit12": 0, "t1029": min(34.9, 28.0 + 0.3 * k), "s1048": 30.0}
            for k in range(40)
        ]
        res = evaluate_bit12_hysteresis(samples)
        self.assertEqual(res["sample_fp"], 0)
        self.assertEqual(res["event_fp"], 0)
        self.assertEqual(res["pred_events"], 0)

    def test_end_to_end_bit12_40s_vs_35s_persistence(self) -> None:
        # Direct 5s-sampled state-machine check distinguishing exact 35s vs 40s entry persistence
        grid_35 = [
            {"seg_idx": 0, "ts": float(ts), "day": "2026-12-16", "bit12": 0, "t1029": 35.5 if 10 <= ts <= 45 else 30.0, "s1048": 25.0}
            for ts in range(0, 80, 5)
        ]
        grid_40 = [
            {"seg_idx": 0, "ts": float(ts), "day": "2026-12-16", "bit12": 0, "t1029": 35.5 if 10 <= ts <= 50 else 30.0, "s1048": 25.0}
            for ts in range(0, 80, 5)
        ]
        self.assertEqual(evaluate_bit12_hysteresis(grid_35, persist_sec=40.0)["pred_events"], 0)
        self.assertEqual(evaluate_bit12_hysteresis(grid_40, persist_sec=40.0)["pred_events"], 1)

        t0 = float(math.ceil((H6_CUTOVER_TS + 60.0) / 10.0) * 10)
        with tempfile.TemporaryDirectory() as tmp:
            for pulse_sec, expected_events in ((35.0, 0), (40.0, 1)):
                db = Path(tmp) / f"pulse_{int(pulse_sec)}.sqlite"
                rows: list[tuple[str, float, str, dict[str, object] | None]] = [
                    ("sensor.hvac_lian_jie_zhuang_tai", t0, "connected", None),
                    ("select.yun_xing_mo_shi", t0, "制热", None),
                    ("sensor.lian_dong_hou_xuan_yuan_zi_1143", t0, "1", None),
                ]
                for step in range(25):
                    t = t0 + step * 10.0
                    in_pulse = 20.0 <= (t - t0) <= (20.0 + pulse_sec)
                    rows.append(("sensor.chu_li_ce_kong_qi_wen_du_1029", t, "35.5" if in_pulse else "30.0", None))
                    rows.append(("sensor.ji_cun_qi_1048_dai_he_yan", t, "25" if in_pulse else "0", None))
                    rows.append(("sensor.jie_duan_zi_1050", t, "1", None))
                _create_mini_recorder_db(db, rows)
                rep = analyze_from_sqlite(db)
                self.assertEqual(
                    rep["drop_forensics"]["bit12_classifier"]["persist_40s_entry_gated"]["pred_events"],
                    expected_events,
                    f"pulse_sec={pulse_sec}",
                )


class H6CutoverAndGuardrailsTest(unittest.TestCase):
    """Verify H6 cutover, P1/P2 audit regressions (restart/stuck/duplicate/short/lock), and guardrails."""

    def _fpt_by_id(self, report: dict[str, object]) -> dict[str, dict[str, object]]:
        return {item["test_id"]: item for item in report["fpt_matrix"]}  # type: ignore[index]

    def test_h6_cutover_untested_recovery_and_already_away_rearm_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h6_dedup.sqlite"
            t_pre = H6_CUTOVER_TS - 3600.0
            t_post = H6_CUTOVER_TS + 120.0

            rows = _baseline_hvac_rows(t_pre, duration_min=100)
            rows = [r for r in rows if not (r[0] == "switch.zai_jia_mo_shi" or r[0].startswith("climate."))]
            rows.extend([
                ("switch.zai_jia_mo_shi", t_pre, "on", None),
                ("input_boolean.quan_wu_you_ren", t_pre, "on", None),
                ("input_boolean.applejia_ting_you_ren", t_pre, "on", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_pre, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t_pre, "36.0", None),
                ("number.xin_feng_feng_su", t_pre, "75", None),
                ("switch.zai_jia_mo_shi", t_pre + 60.0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t_pre + 70.0, "32.0", None),
                ("number.xin_feng_feng_su", t_pre + 70.0, "50", None),
                ("input_boolean.quan_wu_you_ren", t_pre + 60.0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t_pre + 60.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_pre + 1260.0, "on", None),
                ("input_boolean.quan_wu_you_ren", t_post + 60.0, "on", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_post + 60.0, "off", None),
                ("input_boolean.quan_wu_you_ren", t_post + 180.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_post + 1380.0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t_post + 1800.0, "on", None),
                ("switch.zai_jia_mo_shi", t_post + 1801.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t_post + 1801.0, "36.0", None),
                ("number.xin_feng_feng_su", t_post + 1801.0, "75", None),
            ])
            for _, _, _, _, _, cli_eid, _, home_c, away_c in _LITERAL_ZONES:
                rows.append((cli_eid, t_pre, "heat", {"temperature": home_c}))
                rows.append((cli_eid, t_pre + 70.0, "heat", {"temperature": away_c}))
                rows.append((cli_eid, t_post + 1801.0, "heat", {"temperature": home_c}))

            events = [
                ("automation_triggered", t_post + 1800.0, {"entity_id": "automation.quan_wu_dao_jia_kong_diao_hui_fu"}),
                ("script_started", t_post + 1800.5, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            rep = analyze_from_sqlite(db)
            fpt = self._fpt_by_id(rep)

            self.assertEqual(fpt["H6-01"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt["H6-02"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt["H6-03"]["status"], FPTStatus.PASS.value)
            self.assertEqual(fpt["H6-04"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt["H6-05"]["status"], FPTStatus.PASS.value)
            self.assertEqual(fpt["H6-05"]["already_away_dual_rearm_intercepted_count"], 1)

    def test_h6_missed_away_setback_and_warning_trigger_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h6_fail.sqlite"
            t0 = H6_CUTOVER_TS + 60.0
            rows = _baseline_hvac_rows(t0, duration_min=35)
            rows.extend([
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0, "36.0", None),
                ("number.xin_feng_feng_su", t0, "75", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 1200.0, "on", None),
            ])
            events = [
                (
                    "call_service",
                    t0 + 1220.0,
                    {
                        "domain": "system_log",
                        "service": "write",
                        "service_data": {"logger": "hvac_presence_automation", "message": "离家降载未落地"},
                    },
                )
            ]
            _create_mini_recorder_db(db, rows, events)
            rep = analyze_from_sqlite(db)
            fpt = self._fpt_by_id(rep)

            self.assertEqual(fpt["H6-01"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt["H6-05"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(len(fpt["H6-05"]["missed_away_setbacks"]), 1)

    def test_h6_restart_and_stuck_dual_away_still_detect_missed_home_setbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t0 = H6_CUTOVER_TS + 3600.0
            # Case A: HA restart near episode start + dual_away stays ON while zai_jia_mo_shi == ON
            db_restart = Path(tmp) / "restart.sqlite"
            rows_r = _baseline_hvac_rows(t0, duration_min=40) + [
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0 + 1.0, "on", None),
                ("input_boolean.quan_wu_you_ren", t0 + 45.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 46.0, "on", None),
            ]
            events_r = [
                ("homeassistant_stop", t0 + 10.0, None),
                ("homeassistant_start", t0 + 45.0, None),
            ]
            _create_mini_recorder_db(db_restart, rows_r, events_r)
            rep_r = analyze_from_sqlite(db_restart)
            fpt_r = self._fpt_by_id(rep_r)
            self.assertEqual(fpt_r["H6-01"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt_r["H6-05"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(len(fpt_r["H6-05"]["missed_away_setbacks"]), 1)

            # Case B: dual_away stuck ON from t0 while zai_jia_mo_shi == ON (no events)
            db_stuck = Path(tmp) / "stuck.sqlite"
            rows_s = _baseline_hvac_rows(t0, duration_min=40) + [
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "on", None),
            ]
            _create_mini_recorder_db(db_stuck, rows_s)
            rep_s = analyze_from_sqlite(db_stuck)
            fpt_s = self._fpt_by_id(rep_s)
            self.assertEqual(fpt_s["H6-01"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt_s["H6-05"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(len(fpt_s["H6-05"]["missed_away_setbacks"]), 1)

    def test_h6_already_away_duplicate_setback_execution_fails_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "duplicate.sqlite"
            t0 = H6_CUTOVER_TS + 3600.0
            rows = _baseline_hvac_rows(t0, duration_min=40) + [
                ("switch.zai_jia_mo_shi", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 1200.0, "on", None),
            ]
            events = [
                ("script_started", t0 + 1201.0, {"entity_id": "script.hvac_apply_away_setback"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            rep = analyze_from_sqlite(db)
            fpt = self._fpt_by_id(rep)

            self.assertEqual(fpt["H6-05"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt["H6-05"]["already_away_dual_rearm_intercepted_count"], 0)
            self.assertEqual(len(fpt["H6-05"]["already_away_duplicate_setbacks"]), 1)

    def test_h6_deadline_censoring_short_window_and_unexcited_domains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t0 = H6_CUTOVER_TS + 3600.0
            # Short 20m window ending right at the 20m edge -> censored, NOT failed
            db_short = Path(tmp) / "short.sqlite"
            rows_sh = _baseline_hvac_rows(t0, duration_min=20) + [
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
            ]
            _create_mini_recorder_db(db_short, rows_sh)
            rep = analyze_from_sqlite(db_short)
            fpt = self._fpt_by_id(rep)
            self.assertEqual(fpt["H6-01"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt["H6-01"]["censored_incomplete_trials"], 1)
            self.assertEqual(fpt["H6-05"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt["H6-05"]["missed_away_setbacks"], [])

            # Unexcited RC & NO_EVENTS forensics on short clean DB
            self.assertEqual(rep["zone_gain"]["hydraulic_effectiveness_ranking"], [])
            self.assertEqual(len(rep["zone_gain"]["unexcited_zones"]), 4)
            for zdata in rep["zone_gain"]["zones"].values():
                self.assertEqual(zdata["traj_ode_rc"]["status"], PEStatus.PE_UNEXCITED.value)
                self.assertIsNone(zdata["traj_ode_rc"]["eta"])
            verdict = rep["drop_forensics"]["whole_home_cooccurrence_verdict"]
            self.assertEqual(verdict["verdict"], "NO_EVENTS")
            for sc in verdict["scans"].values():
                self.assertEqual(sc["status"], "NO_EVENTS")

            # Also verify H6-03 & H6-05 rearm censoring 30s before window end
            db_tail = Path(tmp) / "tail.sqlite"
            rows_tail = _baseline_hvac_rows(t0, duration_min=30) + [
                ("switch.zai_jia_mo_shi", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "on", None),
                ("input_boolean.quan_wu_you_ren", t0 + 570.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 1770.0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t0 + 1770.0, "on", None),
            ]
            _create_mini_recorder_db(db_tail, rows_tail)
            fpt_tail = self._fpt_by_id(analyze_from_sqlite(db_tail))
            self.assertEqual(fpt_tail["H6-03"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_tail["H6-03"]["censored_incomplete_trials"], 1)
            self.assertEqual(fpt_tail["H6-05"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_tail["H6-05"]["already_away_dual_rearm_intercepted_count"], 0)
            self.assertEqual(fpt_tail["H6-05"]["censored_incomplete_trials"], 1)

    def test_h6_04_lock_fallback_causal_room_occupancy_and_missing_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t0 = H6_CUTOVER_TS + 3600.0
            unlock_t = t0 + 300.0

            def _unlock_rows() -> list[tuple[str, float, str, dict[str, object] | None]]:
                return [
                    ("switch.zai_jia_mo_shi", t0, "off", None),
                    ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                    ("input_boolean.quan_wu_you_ren", t0, "off", None),
                    ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                    ("number.zhi_re_gong_shui_she_ding_dian", t0, "32.0", None),
                    ("number.xin_feng_feng_su", t0, "50", None),
                    (
                        "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                        t0 + 60.0,
                        datetime.datetime.fromtimestamp(t0 + 60.0, CST).isoformat(),
                        {"event_type": "开锁", "操作方式": 1},
                    ),
                    (
                        "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                        unlock_t,
                        datetime.datetime.fromtimestamp(unlock_t, CST).isoformat(),
                        {"event_type": "开锁", "操作方式": 1},
                    ),
                ]

            # 1) Missing room occupancy history + momentary quan_wu (10..200s) -> UNTESTED + insufficient_evidence_unlocks
            db_missing = Path(tmp) / "lock_missing.sqlite"
            rows_m = _baseline_hvac_rows(t0, duration_min=40) + _unlock_rows() + [
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 200.0, "off", None),
            ]
            _create_mini_recorder_db(db_missing, rows_m)
            fpt_m = self._fpt_by_id(analyze_from_sqlite(db_missing))
            self.assertEqual(fpt_m["H6-04"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(len(fpt_m["H6-04"]["insufficient_evidence_unlocks"]), 1)
            self.assertEqual(fpt_m["H6-04"]["insufficient_evidence_unlocks"][0]["reason"], "missing_room_occupancy_history")

            # 2) Momentary spike (<120s continuous quan_wu or only 1 room) with room sensors present -> UNTESTED
            db_spike = Path(tmp) / "lock_spike.sqlite"
            rows_sp = _baseline_hvac_rows(t0, duration_min=40) + _unlock_rows() + [
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 10.0, "on", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", unlock_t + 30.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 110.0, "off", None),
            ]
            _create_mini_recorder_db(db_spike, rows_sp)
            fpt_sp = self._fpt_by_id(analyze_from_sqlite(db_spike))
            self.assertEqual(fpt_sp["H6-04"]["status"], FPTStatus.UNTESTED.value)

            # 3) Qualified 2 distinct rooms + >=120s continuous quan_wu WITHOUT fallback -> FAIL
            db_miss_fb = Path(tmp) / "lock_miss_fb.sqlite"
            rows_q = _baseline_hvac_rows(t0, duration_min=40) + _unlock_rows() + [
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 15.0, "on", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", unlock_t + 45.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 15.0, "on", None),
            ]
            _create_mini_recorder_db(db_miss_fb, rows_q)
            fpt_mf = self._fpt_by_id(analyze_from_sqlite(db_miss_fb))
            self.assertEqual(fpt_mf["H6-04"]["status"], FPTStatus.FAIL.value)

            # 4) Qualified 2 distinct rooms + >=120s continuous quan_wu WITH automation start + script -> PASS
            db_pass = Path(tmp) / "lock_pass.sqlite"
            rows_p = list(rows_q) + [
                ("switch.zai_jia_mo_shi", unlock_t + 140.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", unlock_t + 140.0, "36.0", None),
                ("number.xin_feng_feng_su", unlock_t + 140.0, "75", None),
            ]
            for _, _, _, _, _, cli_eid, _, home_c, away_c in _LITERAL_ZONES:
                rows_p.append((cli_eid, t0, "heat", {"temperature": away_c}))
                rows_p.append((cli_eid, unlock_t + 140.0, "heat", {"temperature": home_c}))
            events_p = [
                ("automation_triggered", unlock_t + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                ("script_started", unlock_t + 135.5, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db_pass, rows_p, events_p)
            fpt_p = self._fpt_by_id(analyze_from_sqlite(db_pass))
            self.assertEqual(fpt_p["H6-04"]["status"], FPTStatus.PASS.value)
            self.assertTrue(fpt_p["H6-04"]["details"][0]["automation_started"])
            self.assertTrue(fpt_p["H6-04"]["details"][0]["heating_script_executed"])

            # 5) P1-3a: automation starts at unlock+0.1s + qualified, states change WITHOUT heating script -> FAIL
            db_start_only = Path(tmp) / "lock_start_only.sqlite"
            _create_mini_recorder_db(
                db_start_only,
                rows_p,
                [("automation_triggered", unlock_t + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"})],
            )
            fpt_so = self._fpt_by_id(analyze_from_sqlite(db_start_only))
            self.assertEqual(fpt_so["H6-04"]["status"], FPTStatus.FAIL.value)
            self.assertFalse(fpt_so["H6-04"]["details"][0]["heating_script_executed"])

            # 6) P1-3a: automation starts at unlock+0.1s + timeout (50s spike < 120s) + no script -> UNTESTED
            db_timeout = Path(tmp) / "lock_timeout.sqlite"
            rows_to = _baseline_hvac_rows(t0, duration_min=40) + _unlock_rows() + [
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 15.0, "on", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", unlock_t + 45.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 60.0, "off", None),
            ]
            events_to = [
                ("automation_triggered", unlock_t + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
            ]
            _create_mini_recorder_db(db_timeout, rows_to, events_to)
            fpt_to = self._fpt_by_id(analyze_from_sqlite(db_timeout))
            self.assertEqual(fpt_to["H6-04"]["status"], FPTStatus.UNTESTED.value)

            # 7) P1-3a negative check: script fires WITHOUT qualification -> FAIL (false_fallback_execution=True)
            db_false_exec = Path(tmp) / "lock_false_exec.sqlite"
            _create_mini_recorder_db(
                db_false_exec,
                rows_to,
                events_to + [("script_started", unlock_t + 70.0, {"entity_id": "script.hvac_apply_home_heating"})],
            )
            fpt_fe = self._fpt_by_id(analyze_from_sqlite(db_false_exec))
            self.assertEqual(fpt_fe["H6-04"]["status"], FPTStatus.FAIL.value)
            self.assertTrue(fpt_fe["H6-04"]["details"][0]["false_fallback_execution"])

            # 8) P1-3b: sequential non-overlapping rooms (room1 +15..30s, room2 +45s) -> FAIL if script omitted, PASS if executed
            db_walk = Path(tmp) / "lock_walk.sqlite"
            rows_w = _baseline_hvac_rows(t0, duration_min=40) + _unlock_rows() + [
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 15.0, "on", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 30.0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", unlock_t + 45.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
            ]
            _create_mini_recorder_db(db_walk, rows_w)
            self.assertEqual(self._fpt_by_id(analyze_from_sqlite(db_walk))["H6-04"]["status"], FPTStatus.FAIL.value)

            # 9) P1-3c: unavailable interrupts two 50s quan_wu holds -> UNTESTED
            db_dropout = Path(tmp) / "lock_dropout.sqlite"
            rows_do = list(rows_q) + [
                ("input_boolean.quan_wu_you_ren", unlock_t + 65.0, "unavailable", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 115.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 165.0, "off", None),
            ]
            _create_mini_recorder_db(db_dropout, rows_do)
            self.assertEqual(self._fpt_by_id(analyze_from_sqlite(db_dropout))["H6-04"]["status"], FPTStatus.UNTESTED.value)

            # 10) P1-3c: single room sensor only -> UNTESTED with distinct_rooms_observed == 1
            db_partial = Path(tmp) / "lock_partial.sqlite"
            rows_pt = _baseline_hvac_rows(t0, duration_min=40) + _unlock_rows() + [
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 15.0, "on", None),
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
            ]
            _create_mini_recorder_db(db_partial, rows_pt)
            fpt_pt = self._fpt_by_id(analyze_from_sqlite(db_partial))
            self.assertEqual(fpt_pt["H6-04"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_pt["H6-04"]["insufficient_evidence_unlocks"][0]["reason"], "missing_room_occupancy_history")
            self.assertEqual(fpt_pt["H6-04"]["insufficient_evidence_unlocks"][0]["distinct_rooms_observed"], 1)

    def test_h6_05_indoor_unlock_censoring_and_hours_window_bounding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t0 = float(math.ceil((H6_CUTOVER_TS + 3600.0) / 10.0) * 10)
            # P2-1: indoor unlock 10s before window end -> censored UNTESTED unless false trigger occurs
            db_indoor = Path(tmp) / "indoor_tail.sqlite"
            base_rows = _baseline_hvac_rows(t0, duration_min=30) + [
                ("switch.zai_jia_mo_shi", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "on", None),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 60.0,
                    datetime.datetime.fromtimestamp(t0 + 60.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 1790.0,
                    datetime.datetime.fromtimestamp(t0 + 1790.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 11},
                ),
            ]
            _create_mini_recorder_db(db_indoor, base_rows)
            fpt_in = self._fpt_by_id(analyze_from_sqlite(db_indoor))
            self.assertEqual(fpt_in["H6-05"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_in["H6-05"]["indoor_unlock_suppressed_count"], 0)
            self.assertEqual(fpt_in["H6-05"]["censored_incomplete_trials"], 1)

            # Negative check: false lock fallback inside the 10s tail still fails H6-05
            db_in_fail = Path(tmp) / "indoor_tail_fail.sqlite"
            _create_mini_recorder_db(
                db_in_fail,
                base_rows,
                [("automation_triggered", t0 + 1795.0, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"})],
            )
            fpt_if = self._fpt_by_id(analyze_from_sqlite(db_in_fail))
            self.assertEqual(fpt_if["H6-05"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt_if["H6-05"]["indoor_unlock_false_triggers"], 1)

            # P2-2: clipping miss DB to final 6m (--hours 0.1) excludes pre-window 20m missed setback edge
            db_miss = Path(tmp) / "miss_clip.sqlite"
            rows_miss = _baseline_hvac_rows(t0, duration_min=40) + [
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
            ]
            _create_mini_recorder_db(db_miss, rows_miss)
            fpt_full = self._fpt_by_id(analyze_from_sqlite(db_miss))
            fpt_clip = self._fpt_by_id(analyze_from_sqlite(db_miss, hours=0.1))
            self.assertEqual(fpt_full["H6-01"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt_clip["H6-01"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_clip["H6-05"]["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_clip["H6-05"]["missed_away_setbacks"], [])

    def test_h6_04_premature_heating_before_qualification_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "early.sqlite"
            t0 = float(math.ceil((H6_CUTOVER_TS + 3600.0) / 10.0) * 10)
            unlock_t = t0 + 300.0
            rows = _baseline_hvac_rows(t0, duration_min=30) + [
                ("switch.zai_jia_mo_shi", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 60.0,
                    datetime.datetime.fromtimestamp(t0 + 60.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    unlock_t,
                    datetime.datetime.fromtimestamp(unlock_t, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 15.0, "on", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", unlock_t + 45.0, "on", None),
                ("switch.zai_jia_mo_shi", unlock_t + 140.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", unlock_t + 140.0, "36.0", None),
                ("number.xin_feng_feng_su", unlock_t + 140.0, "75", None),
            ]
            for _, _, _, _, _, cli_eid, _, home_c, away_c in _LITERAL_ZONES:
                rows.append((cli_eid, t0, "heat", {"temperature": away_c}))
                rows.append((cli_eid, unlock_t + 140.0, "heat", {"temperature": home_c}))
            # Script executes at unlock+60s (70s before qualification at unlock+130s)
            events = [
                ("automation_triggered", unlock_t + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                ("script_started", unlock_t + 60.0, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            fpt = self._fpt_by_id(analyze_from_sqlite(db))
            self.assertEqual(fpt["H6-04"]["status"], FPTStatus.FAIL.value)
            self.assertTrue(fpt["H6-04"]["details"][0]["premature_fallback_execution"])
            self.assertTrue(fpt["H6-04"]["details"][0]["false_fallback_execution"])

    def test_h6_04_single_room_history_with_heating_call_stays_untested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "one_room_with_call.sqlite"
            t0 = float(math.ceil((H6_CUTOVER_TS + 3600.0) / 10.0) * 10)
            unlock_t = t0 + 300.0
            rows = _baseline_hvac_rows(t0, duration_min=30) + [
                ("switch.zai_jia_mo_shi", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 60.0,
                    datetime.datetime.fromtimestamp(t0 + 60.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    unlock_t,
                    datetime.datetime.fromtimestamp(unlock_t, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                ("input_boolean.quan_wu_you_ren", unlock_t + 10.0, "on", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_t + 15.0, "on", None),
                ("switch.zai_jia_mo_shi", unlock_t + 140.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", unlock_t + 140.0, "36.0", None),
                ("number.xin_feng_feng_su", unlock_t + 140.0, "75", None),
            ]
            for _, _, _, _, _, cli_eid, _, home_c, away_c in _LITERAL_ZONES:
                rows.append((cli_eid, t0, "heat", {"temperature": away_c}))
                rows.append((cli_eid, unlock_t + 140.0, "heat", {"temperature": home_c}))
            events = [
                ("automation_triggered", unlock_t + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                ("script_started", unlock_t + 135.1, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            fpt = self._fpt_by_id(analyze_from_sqlite(db))
            self.assertEqual(fpt["H6-04"]["status"], FPTStatus.UNTESTED.value)
            ins = fpt["H6-04"]["insufficient_evidence_unlocks"]
            self.assertEqual(len(ins), 1)
            self.assertEqual(ins[0]["reason"], "missing_room_occupancy_history")
            self.assertEqual(ins[0]["distinct_rooms_observed"], 1)
            self.assertTrue(ins[0]["automation_started"])
            self.assertTrue(ins[0]["heating_executed"])
            self.assertIsNotNone(ins[0]["heating_executed_cst"])

    def test_h6_04_h6_05_multiple_unlocks_exclusive_event_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "multiple_unlocks.sqlite"
            t0 = float(math.ceil((H6_CUTOVER_TS + 3600.0) / 10.0) * 10)
            indoor_t = t0 + 260.0
            ext_t = t0 + 300.0  # 40s after indoor unlock
            rows = _baseline_hvac_rows(t0, duration_min=30) + [
                ("switch.zai_jia_mo_shi", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 60.0,
                    datetime.datetime.fromtimestamp(t0 + 60.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    indoor_t,
                    datetime.datetime.fromtimestamp(indoor_t, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 11},
                ),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    ext_t,
                    datetime.datetime.fromtimestamp(ext_t, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 1},
                ),
                ("input_boolean.quan_wu_you_ren", ext_t + 10.0, "on", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", ext_t + 15.0, "on", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", ext_t + 45.0, "on", None),
                ("switch.zai_jia_mo_shi", ext_t + 140.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", ext_t + 140.0, "36.0", None),
                ("number.xin_feng_feng_su", ext_t + 140.0, "75", None),
            ]
            for _, _, _, _, _, cli_eid, _, home_c, away_c in _LITERAL_ZONES:
                rows.append((cli_eid, t0, "heat", {"temperature": away_c}))
                rows.append((cli_eid, ext_t + 140.0, "heat", {"temperature": home_c}))
            events = [
                ("automation_triggered", ext_t + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                ("script_started", ext_t + 135.1, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            fpt = self._fpt_by_id(analyze_from_sqlite(db))
            self.assertEqual(fpt["H6-04"]["status"], FPTStatus.PASS.value)
            self.assertEqual(fpt["H6-05"]["status"], FPTStatus.PASS.value)
            self.assertEqual(fpt["H6-05"]["indoor_unlock_suppressed_count"], 1)
            self.assertEqual(fpt["H6-05"]["indoor_unlock_false_triggers"], 0)

    def test_h6_02_guarded_catchup_in_window_detected_under_hours_clip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "guard_clip.sqlite"
            t0 = float(math.ceil((H6_CUTOVER_TS + 3600.0) / 10.0) * 10)
            rows = _baseline_hvac_rows(t0, duration_min=40) + [
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
            ]
            # home_heating guard at t0 means 20m edge at t0+20m is blocked until t0+30m,
            # which falls INSIDE a 15-minute (--hours 0.25 -> [t0+25m, t0+40m]) trailing window!
            events = [
                ("script_started", t0, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            fpt = self._fpt_by_id(analyze_from_sqlite(db, hours=0.25))
            self.assertEqual(fpt["H6-02"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(fpt["H6-05"]["status"], FPTStatus.FAIL.value)
            self.assertEqual(len(fpt["H6-05"]["missed_away_setbacks"]), 1)
            self.assertEqual(
                fpt["H6-05"]["missed_away_setbacks"][0],
                datetime.datetime.fromtimestamp(t0 + 1800.0, CST).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            )

    def test_h6_all_branches_pass_when_valid_samples_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h6_full_pass.sqlite"
            t0 = H6_CUTOVER_TS + 60.0
            rows = _baseline_hvac_rows(t0, duration_min=130)
            rows = [r for r in rows if not r[0].startswith("climate.")]
            rows.extend([
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0, "off", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0, "36.0", None),
                ("number.xin_feng_feng_su", t0, "75", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 1200.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 1202.0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 1202.0, "32.0", None),
                ("number.xin_feng_feng_su", t0 + 1202.0, "50", None),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 1400.0,
                    datetime.datetime.fromtimestamp(t0 + 1400.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 2},
                ),
                (
                    "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
                    t0 + 1500.0,
                    datetime.datetime.fromtimestamp(t0 + 1500.0, CST).isoformat(),
                    {"event_type": "开锁", "操作方式": 2},
                ),
                ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", t0 + 1515.0, "on", None),
                ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", t0 + 1545.0, "on", None),
                ("input_boolean.quan_wu_you_ren", t0 + 1520.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 1680.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 1680.0, "36.0", None),
                ("number.xin_feng_feng_su", t0 + 1680.0, "75", None),
                ("input_boolean.quan_wu_you_ren", t0 + 2300.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 2300.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 3500.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 3802.0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 3802.0, "32.0", None),
                ("number.xin_feng_feng_su", t0 + 3802.0, "50", None),
                ("input_boolean.applejia_ting_you_ren", t0 + 4200.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 4201.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 4201.0, "36.0", None),
                ("number.xin_feng_feng_su", t0 + 4201.0, "75", None),
            ])
            for _, _, _, _, _, cli_eid, _, home_c, away_c in _LITERAL_ZONES:
                rows.append((cli_eid, t0, "heat", {"temperature": home_c}))
                rows.append((cli_eid, t0 + 1202.0, "heat", {"temperature": away_c}))
                rows.append((cli_eid, t0 + 1680.0, "heat", {"temperature": home_c}))
                rows.append((cli_eid, t0 + 3802.0, "heat", {"temperature": away_c}))
                rows.append((cli_eid, t0 + 4201.0, "heat", {"temperature": home_c}))

            events = [
                ("automation_triggered", t0 + 1500.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                ("script_started", t0 + 1645.1, {"entity_id": "script.hvac_apply_home_heating"}),
                ("script_started", t0 + 2000.0, {"entity_id": "script.hvac_apply_home_heating"}),
                ("automation_triggered", t0 + 4200.0, {"entity_id": "automation.quan_wu_dao_jia_kong_diao_hui_fu"}),
                ("script_started", t0 + 4200.2, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            rep = analyze_from_sqlite(db)
            fpt = self._fpt_by_id(rep)

            for h6_id in ("H6-01", "H6-02", "H6-03", "H6-04", "H6-05"):
                self.assertEqual(fpt[h6_id]["status"], FPTStatus.PASS.value, f"{h6_id} details: {fpt[h6_id]}")


class OfflineHoursClippingAndFOPDTTest(unittest.TestCase):
    """Verify P2-5 offline --hours whole-home clipping and P2-6 FOPDT continuous coverage gating."""

    def test_offline_hours_clips_whole_home_fisher_background(self) -> None:
        t0 = 1_797_200_000.0
        rows = _baseline_hvac_rows(t0, duration_min=600)  # 10 hours
        # Inject early-only non-HVAC toggles strictly in hours 0..2, plus persistent bg toggles across 0..10h
        rows = [r for r in rows if r[0] != "sensor.zhu_wo_wen_du"]
        for k in range(600 * 6 + 1):
            t = t0 + k * 10.0
            base = 23.0
            # Two temperature drops on 1095 in hour 8 and hour 9
            if 2880 <= k <= 2910:
                base -= 2.2 * (k - 2880) / 30.0
            elif 2910 < k <= 2940:
                base -= 2.2 * (1.0 - (k - 2910) / 30.0)
            elif 3240 <= k <= 3270:
                base -= 2.2 * (k - 3240) / 30.0
            elif 3270 < k <= 3300:
                base -= 2.2 * (1.0 - (k - 3270) / 30.0)
            rows.append(("sensor.zhu_wo_wen_du", t, f"{base:.2f}", None))

        for m in range(6):
            rows.append(("switch.early_only_noise", t0 + m * 600.0, "on" if m % 2 == 0 else "off", None))
        for h in range(40):
            rows.append(("switch.persistent_bg", t0 + h * 900.0, "on" if h % 2 == 0 else "off", None))

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "clip.sqlite"
            _create_mini_recorder_db(db, rows)
            rep_full = analyze_from_sqlite(db)
            rep_4h = analyze_from_sqlite(db, hours=4.0)
            rep_wh_4h = analyze_from_sqlite(db, whole_home_db_path=db, hours=4.0)

            sc_full = rep_full["drop_forensics"]["whole_home_cooccurrence_verdict"]["scans"]["1095_drops_onset_bg"]
            sc_4h = rep_4h["drop_forensics"]["whole_home_cooccurrence_verdict"]["scans"]["1095_drops_onset_bg"]
            sc_wh_4h = rep_wh_4h["drop_forensics"]["whole_home_cooccurrence_verdict"]["scans"]["1095_drops_onset_bg"]
            self.assertGreater(sc_full["bg_minutes"], 500.0)
            self.assertLessEqual(sc_4h["bg_minutes"], 240.0)
            self.assertLessEqual(sc_wh_4h["bg_minutes"], 240.0)
            self.assertGreater(sc_full["n_entities_tested_ge2"], sc_4h["n_entities_tested_ge2"])
            self.assertEqual(sc_4h["n_entities_tested_ge2"], sc_wh_4h["n_entities_tested_ge2"])

    def test_fopdt_rejects_short_and_gapped_windows_and_accepts_continuous(self) -> None:
        dt = 10.0

        def _fopdt_db(db_path: Path, mode: str) -> None:
            t0 = 1_797_300_000.0
            dur_min = 17 if mode == "short" else (37 if mode == "tail" else 52)
            steps = dur_min * 6
            step_k = 12  # t_step = t0 + 120s
            theta_steps = 2  # 20s
            tau_sec = 180.0
            k_gain = 0.8
            offset_c = 4.0
            y = offset_c + k_gain * 26.0
            u_hist: list[float] = []
            rows: list[tuple[str, float, str, dict[str, object] | None]] = [
                ("sensor.hvac_lian_jie_zhuang_tai", t0, "connected", None),
                ("select.yun_xing_mo_shi", t0, "制热", None),
                ("sensor.lian_dong_hou_xuan_yuan_zi_1143", t0, "0", None),
                ("switch.jia_shi_gong_neng", t0, "off", None),
                ("switch.chu_wei_fu_she", t0, "on", None),
                ("sensor.shi_wai_wen_du", t0, "2.0", None),
            ]
            for _, temp_eid, rh_eid, dew_eid, sp_eid, cli_eid, rad_eid, home_c, _ in _LITERAL_ZONES:
                rows.extend([
                    (rad_eid, t0, "on", None),
                    (sp_eid, t0, str(home_c), None),
                    (cli_eid, t0, "heat", {"temperature": home_c}),
                    (temp_eid, t0, "23.0", None),
                    (rh_eid, t0, "45.0", None),
                    (dew_eid, t0, "10.3", None),
                ])

            for k in range(steps + 1):
                t = t0 + k * dt
                if k == step_k:
                    rows.append(("sensor.lian_dong_hou_xuan_yuan_zi_1143", t, "1", None))
                u = 36.0 if k >= step_k + 36 else 26.0
                u_hist.append(u)
                u_del = u_hist[max(0, k - theta_steps)]
                y_target = offset_c + k_gain * u_del
                y = y_target + (y - y_target) * math.exp(-dt / tau_sec)
                rows.extend([
                    ("sensor.ji_cun_qi_1048_dai_he_yan", t, "25", None),
                    ("sensor.jie_duan_zi_1050", t, "1", None),
                    ("sensor.chu_li_ce_kong_qi_wen_du_1029", t, "35.5", None),
                    ("sensor.di_ce_bao_he_wen_du_1162", t, "-3.0", None),
                    ("sensor.di_ce_biao_ya_1163", t, "6.3", None),
                    ("sensor.gao_ce_bao_he_wen_du_1164", t, "40.0", None),
                    ("sensor.gao_ce_biao_ya_1165", t, "23.2", None),
                    ("sensor.man_bian_wen_du_hou_xuan_1057", t, f"{u:.2f}", None),
                ])
                if mode == "gap" and (step_k + 60) <= k <= (step_k + 80):
                    rows.append(("sensor.man_bian_wen_du_hou_xuan_1060", t, "unavailable", None))
                else:
                    rows.append(("sensor.man_bian_wen_du_hou_xuan_1060", t, f"{y:.2f}", None))
            _create_mini_recorder_db(db_path, rows)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_short = tmp_dir / "fopdt_short.sqlite"
            db_tail = tmp_dir / "fopdt_tail.sqlite"
            db_gap = tmp_dir / "fopdt_gap.sqlite"
            db_ok = tmp_dir / "fopdt_ok.sqlite"
            _fopdt_db(db_short, "short")
            _fopdt_db(db_tail, "tail")
            _fopdt_db(db_gap, "gap")
            _fopdt_db(db_ok, "ok")

            f_short = analyze_from_sqlite(db_short)["lags"]["fopdt_1143_post_mixing"]
            self.assertEqual(f_short["status"], PEStatus.PE_UNEXCITED.value)
            self.assertEqual(f_short["skipped_windows"][0]["reason"], "insufficient_duration")

            f_tail = analyze_from_sqlite(db_tail)["lags"]["fopdt_1143_post_mixing"]
            self.assertEqual(f_tail["status"], PEStatus.PE_UNEXCITED.value)
            self.assertEqual(f_tail["skipped_windows"][0]["reason"], "truncated_window")
            self.assertTrue(f_tail["skipped_windows"][0]["truncated"])
            self.assertLess(f_tail["skipped_windows"][0]["actual_end_offset_sec"], 2689.5)

            f_gap = analyze_from_sqlite(db_gap)["lags"]["fopdt_1143_post_mixing"]
            self.assertEqual(f_gap["status"], PEStatus.PE_UNEXCITED.value)
            self.assertEqual(f_gap["skipped_windows"][0]["reason"], "gap_detected")
            self.assertGreater(f_gap["skipped_windows"][0]["n_missing_pairs"], 0)
            self.assertFalse(f_gap["skipped_windows"][0]["contiguous"])

            f_ok = analyze_from_sqlite(db_ok)["lags"]["fopdt_1143_post_mixing"]
            self.assertEqual(f_ok["status"], "EXCITED")
            self.assertEqual(f_ok["skipped_windows"], [])
            step_entry = next(iter(f_ok["per_step"].values()))
            self.assertTrue(step_entry["contiguous"])
            self.assertFalse(step_entry["truncated"])
            self.assertEqual(step_entry["n_missing_pairs"], 0)
            self.assertGreaterEqual(step_entry["actual_duration_sec"], 2500.0)


class SSHHostValidationTest(unittest.TestCase):
    """Verify P1-4 SSH destination allowlist & CLI/API rejection prior to subprocess invocation."""

    def test_ssh_host_allowlist_and_rejection_without_spawning(self) -> None:
        for ok_host in ("r2", "prajna@r2", "user.name@192.168.2.10", "hvac-host_01"):
            self.assertEqual(validate_ssh_host(ok_host), ok_host)

        bad_hosts = ("-oProxyCommand=id", "-v", "", "-u@r2", "r2;id", "r2 host", "r2\nid", "a@b@c")
        for bad in bad_hosts:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                validate_ssh_host(bad)

        with mock.patch("tools.hvac_afdd.acquire.subprocess.run") as mock_run:
            with self.assertRaises(ValueError):
                acquire_from_r2_live(ssh_host="-oProxyCommand=id")
            mock_run.assert_not_called()

            with mock.patch("sys.stderr"):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main(["--r2-live", "--ssh-host", "-oProxyCommand=id"])
            self.assertEqual(ctx.exception.code, 2)
            mock_run.assert_not_called()


class PersistenceOfExcitationTest(unittest.TestCase):
    """Verify PE_UNEXCITED vs EXCITED gating on channel words 1134..1140."""

    def test_channel_words_pe_unexcited_then_excited_on_toggle(self) -> None:
        t0 = 1_797_300_000.0
        with tempfile.TemporaryDirectory() as tmp:
            db_const = Path(tmp) / "pe_const.sqlite"
            rows_const = _baseline_hvac_rows(t0, duration_min=15)
            _create_mini_recorder_db(db_const, rows_const)
            rep_const = analyze_from_sqlite(db_const)
            reg_const = {r["regime"]: r["status"] for r in rep_const["pe_coverage"]["regime_matrix"]}
            self.assertEqual(reg_const["channel_words_1134_1140"], PEStatus.PE_UNEXCITED.value)
            self.assertEqual(reg_const["cooling_mode_1041_1"], PEStatus.PE_UNEXCITED.value)

            db_tog = Path(tmp) / "pe_toggle.sqlite"
            rows_tog = list(rows_const) + [
                ("sensor.tong_dao_yuan_zi_1135", t0 + 120.0, "2", None),
                ("sensor.tong_dao_yuan_zi_1135", t0 + 240.0, "1", None),
            ]
            _create_mini_recorder_db(db_tog, rows_tog)
            rep_tog = analyze_from_sqlite(db_tog)
            reg_tog = {r["regime"]: r["status"] for r in rep_tog["pe_coverage"]["regime_matrix"]}
            self.assertEqual(reg_tog["channel_words_1134_1140"], PEStatus.EXCITED.value)


class EndToEndDeterminismTest(unittest.TestCase):
    """Verify end-to-end CLI/API determinism, canonical zone registry, FC03 audit, and probe bias."""

    def test_end_to_end_determinism_canonical_registry_and_fc03_diff(self) -> None:
        self.assertEqual(ZONES_BY_ADDR[1085].physical_room_cn, "次卧")
        self.assertEqual(ZONES_BY_ADDR[1085].climate_entity_legacy, "climate.ke_ting_heng_wen_qi")
        self.assertEqual(ZONES_BY_ADDR[1095].physical_room_cn, "客厅")
        self.assertEqual(ZONES_BY_ADDR[1095].climate_entity_legacy, "climate.zhu_wo_heng_wen_qi")
        self.assertEqual(ZONES_BY_ADDR[1105].physical_room_cn, "开放式书房")
        self.assertEqual(ZONES_BY_ADDR[1105].climate_entity_legacy, "climate.ci_wo_heng_wen_qi")
        self.assertEqual(ZONES_BY_ADDR[1117].physical_room_cn, "主卧")
        self.assertEqual(ZONES_BY_ADDR[1117].climate_entity_legacy, "climate.shu_fang_heng_wen_qi")

        t0 = 1_797_300_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db = tmp_dir / "mini.sqlite"
            fc03 = tmp_dir / "fc03.csv"

            rows = _baseline_hvac_rows(t0, duration_min=20)
            _create_mini_recorder_db(db, rows)

            addrs = list(range(1024, 1176))
            with fc03.open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["segment", "time_Asia_Shanghai", *[str(a) for a in addrs]])
                frame1 = [0] * len(addrs)
                frame2 = [0] * len(addrs)
                frame1[1154 - 1024], frame2[1154 - 1024] = 0, 5  # unexpected unread dynamic address
                frame1[1155 - 1024], frame2[1155 - 1024] = 12, 126
                frame1[1156 - 1024], frame2[1156 - 1024] = 68, 87
                frame1[1161 - 1024], frame2[1161 - 1024] = 317, 698
                w.writerow(["1", "2026-12-13 20:37:22", *frame1])
                w.writerow(["1", "2026-12-13 20:37:33", *frame2])

            fc03_sha_before = hashlib.sha256(fc03.read_bytes()).hexdigest()
            db_sha_before = hashlib.sha256(db.read_bytes()).hexdigest()

            rep1 = analyze_from_sqlite(db, fc03_path=fc03)
            rep2 = analyze_from_sqlite(db, fc03_path=fc03)
            s1 = serialize_report(rep1, compact=True)
            s2 = serialize_report(rep2, compact=True)
            self.assertEqual(s1, s2)
            self.assertEqual(rep1["report_sha256"], rep2["report_sha256"])
            self.assertEqual(rep1["schema_version"], SCHEMA_VERSION)
            for domain in (
                "window",
                "residuals",
                "lags",
                "zone_gain",
                "cycling_kpis",
                "fpt_matrix",
                "pe_coverage",
                "fc03_diff",
                "drop_forensics",
            ):
                self.assertIn(domain, rep1)

            unread_by_addr = {item["address"]: item for item in rep1["fc03_diff"]["unread_dynamic_registers"]}
            self.assertEqual(sorted(unread_by_addr.keys()), [1154, 1155, 1156])
            self.assertFalse(unread_by_addr[1154]["expected_audit"])
            self.assertTrue(unread_by_addr[1155]["expected_audit"])
            self.assertTrue(unread_by_addr[1156]["expected_audit"])

            cli1 = subprocess.run(
                [sys.executable, "-B", "-m", "tools.hvac_afdd", "--db", str(db), "--fc03", str(fc03), "--compact"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            self.assertEqual(cli1.stdout.strip(), s1)
            self.assertEqual(hashlib.sha256(fc03.read_bytes()).hexdigest(), fc03_sha_before)
            self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), db_sha_before)

            biased_rows = [
                (eid, ts, f"{float(st) + 3.0:.1f}" if eid == "sensor.di_ce_bao_he_wen_du_1162" else st, attrs)
                for eid, ts, st, attrs in rows
            ]
            db_bias = tmp_dir / "biased.sqlite"
            _create_mini_recorder_db(db_bias, biased_rows)
            rep_bias = analyze_from_sqlite(db_bias)
            self.assertTrue(rep_bias["residuals"]["r410a_low_active_1162_1163"]["anomaly_detected"])
            self.assertEqual(rep_bias["residuals"]["r410a_low_active_1162_1163"]["status"], "FAIL")


def _clean_watchdog_rows(
    t0: float,
    *,
    duration_min: int = 30,
    home_mode: str = "on",
    hydronic: str = "1",
    extra_rows: Iterable[tuple[str, float, str, dict[str, object] | None]] = (),
) -> list[tuple[str, float, str, dict[str, object] | None]]:
    """Build baseline rows using real hardware baseline 1049/1050 words and clean thermals."""
    rows = [
        (eid, ts, "4104" if eid == "sensor.jie_duan_zi_1050" and st == "4096" else ("4105" if eid == "sensor.jie_duan_zi_1050" and st == "4097" else st), attrs)
        for eid, ts, st, attrs in _baseline_hvac_rows(t0, duration_min=duration_min)
        if eid != "sensor.lian_dong_hou_xuan_yuan_zi_1143"
    ]
    rows.extend([
        ("switch.zai_jia_mo_shi", t0, home_mode, None),
        ("sensor.lian_dong_hou_xuan_yuan_zi_1143", t0, hydronic, None),
        ("sensor.xin_feng_ji_zhuang_tai_ma", t0, "0x8104", None),
        ("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 60.0, "0xA104", None),
        ("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 120.0, "0x8504", None),
        ("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 180.0, "0xA504", None),
        ("sensor.she_ding_jing_xiang_hou_xuan_1069", t0, "36.0", None),
    ])
    rows.extend(extra_rows)
    return rows


def _study_comfort_rows(
    t0: float,
    *,
    home_mode: str = "on",
    segments: Iterable[tuple[float, float, str | None]],
    ref_temp: str = "22.1",
) -> list[tuple[str, float, str, dict[str, object] | None]]:
    """Build synthetic SQLite rows with custom 1105 study temperature pieces (end-offset in min, val)."""
    total_end_sec = max(end_m for _, end_m, _ in segments) * 60.0
    duration_min = max(30, int(round(total_end_sec / 60.0)))
    rows = _clean_watchdog_rows(
        t0,
        duration_min=duration_min,
        home_mode=home_mode,
        hydronic="1",
    )
    # Replace dense study temp/dew rows so step-hold study temperatures follow `segments` accurately.
    rows = [r for r in rows if r[0] not in ("sensor.ci_wo_wen_du", "sensor.ci_wo_lu_dian")]
    rows.append(("sensor.zhimi_cn_591489691_mp4_temperature_p_3_7", t0, ref_temp, None))
    for start_m, end_m, temp_val in segments:
        t_start = t0 + start_m * 60.0
        st = "unavailable" if temp_val is None else temp_val
        rows.append(("sensor.ci_wo_wen_du", t_start, st, None))
        if temp_val is not None:
            zd = _indep_magnus_dp_c(float(temp_val), 45.0)
            rows.append(("sensor.ci_wo_lu_dian", t_start, f"{zd:.1f}", None))
        # Ensure at least one interior/end sample cleanly anchors segment boundary inside total span.
        t_mid = t0 + 0.5 * (start_m + end_m) * 60.0
        if temp_val is not None and end_m > start_m + 1.0:
            rows.append(("sensor.ci_wo_wen_du", t_mid, st, None))
    rows.append(("sensor.ci_wo_wen_du", t0 + total_end_sec, st if segments else "22.5", None))
    return rows


class ComfortAlertsTest(unittest.TestCase):
    """Verify steady-state study under-temperature comfort alerts and continuity resets."""

    def test_away_and_warmup_stay_pe_unexcited(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 10, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            db_away = Path(tmp) / "away.sqlite"
            rows_away = _study_comfort_rows(t0, home_mode="off", segments=[(0.0, 200.0, "20.0")])
            _create_mini_recorder_db(db_away, rows_away)
            rep_away = analyze_from_sqlite(db_away)
            st_away = rep_away["comfort_alerts"]["study_1105"]
            self.assertEqual(st_away["status"], PEStatus.PE_UNEXCITED.value)
            self.assertFalse(st_away["alert"])

            db_warm = Path(tmp) / "warmup.sqlite"
            rows_warm = _study_comfort_rows(t0, home_mode="on", segments=[(0.0, 90.0, "21.0")])
            _create_mini_recorder_db(db_warm, rows_warm)
            rep_warm = analyze_from_sqlite(db_warm)
            st_warm = rep_warm["comfort_alerts"]["study_1105"]
            self.assertEqual(st_warm["status"], PEStatus.PE_UNEXCITED.value)
            self.assertFalse(st_warm["alert"])
            self.assertEqual(
                rep_warm["comfort_alerts"]["policy"]["supply_setpoint_policy"],
                SUPPLY_SETPOINT_POLICY,
            )

    def test_steady_2_5c_deficit_ok_and_3_5c_sustained_alerts(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 18, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            db_ok = Path(tmp) / "ok_25.sqlite"
            # 2h warmup (0..120m) + 60m steady at 23.5C (26.0 - 23.5 = 2.5C < 3.0C)
            rows_ok = _study_comfort_rows(t0, home_mode="on", segments=[(0.0, 180.0, "23.5")])
            _create_mini_recorder_db(db_ok, rows_ok)
            rep_ok = analyze_from_sqlite(db_ok)
            st_ok = rep_ok["comfort_alerts"]["study_1105"]
            self.assertEqual(st_ok["status"], "OK")
            self.assertFalse(st_ok["alert"])
            self.assertEqual(st_ok["median_deficit_C"], 2.5)
            self.assertEqual(st_ok["latest_deficit_C"], 2.5)
            self.assertEqual(st_ok["sustained_ge_threshold_min"], 0.0)
            self.assertFalse(any(a["kind"] == "study_undertemp_3c" for a in evaluate_anomalies(rep_ok)))

            db_alert = Path(tmp) / "alert_35.sqlite"
            # 2h warmup + 60m steady at 22.5C (26.0 - 22.5 = 3.5C >= 3.0C) + independent ref 22.2C
            rows_alert = _study_comfort_rows(
                t0, home_mode="on", segments=[(0.0, 180.0, "22.5")], ref_temp="22.2"
            )
            _create_mini_recorder_db(db_alert, rows_alert)
            rep_alert = analyze_from_sqlite(db_alert)
            st_alert = rep_alert["comfort_alerts"]["study_1105"]
            self.assertEqual(st_alert["status"], "ALERT")
            self.assertTrue(st_alert["alert"])
            self.assertEqual(st_alert["steady_duration_min"], 60.0)
            self.assertEqual(st_alert["sustained_ge_threshold_min"], 60.0)
            self.assertEqual(st_alert["latest_deficit_C"], 3.5)
            self.assertEqual(st_alert["independent_ref_temp_C"], 22.2)
            self.assertEqual(
                rep_alert["comfort_alerts"]["policy"]["supply_setpoint_policy"],
                "hold_1062_pending_hydraulic_balance",
            )
            self.assertEqual(
                rep_alert["comfort_alerts"]["zones"]["1105_shufang"]["status"],
                "ALERT",
            )
            anoms = [a for a in evaluate_anomalies(rep_alert) if a["kind"] == "study_undertemp_3c"]
            self.assertEqual(len(anoms), 1)
            self.assertEqual(anoms[0]["fingerprint"], "study_undertemp_3c:2026-12-16T18:00:00+08:00")

    def test_unavailable_gap_and_below_threshold_dip_reset_continuous_streak(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 18, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            # 2h warmup + 20m @ 22.5C + 2m unavailable + 20m @ 22.5C -> streak resets to 20m < 30m!
            db_gap = Path(tmp) / "gap_reset.sqlite"
            rows_gap = _study_comfort_rows(
                t0,
                home_mode="on",
                segments=[
                    (0.0, 140.0, "22.5"),
                    (140.0, 142.0, None),
                    (142.0, 162.0, "22.5"),
                ],
            )
            _create_mini_recorder_db(db_gap, rows_gap)
            rep_gap = analyze_from_sqlite(db_gap)
            st_gap = rep_gap["comfort_alerts"]["study_1105"]
            self.assertEqual(st_gap["status"], "OK")
            self.assertFalse(st_gap["alert"])
            self.assertEqual(st_gap["steady_duration_min"], 40.0)
            self.assertEqual(st_gap["sustained_ge_threshold_min"], 20.0)
            self.assertEqual(st_gap["max_sustained_ge_threshold_min"], 20.0)

            # 2h warmup + 35m @ 22.5C + 5m @ 24.0C (2.0C < 3.0C) + 20m @ 22.5C -> trailing streak 20m -> OK!
            db_dip = Path(tmp) / "dip_reset.sqlite"
            rows_dip = _study_comfort_rows(
                t0,
                home_mode="on",
                segments=[
                    (0.0, 155.0, "22.5"),
                    (155.0, 160.0, "24.0"),
                    (160.0, 180.0, "22.5"),
                ],
            )
            _create_mini_recorder_db(db_dip, rows_dip)
            rep_dip = analyze_from_sqlite(db_dip)
            st_dip = rep_dip["comfort_alerts"]["study_1105"]
            self.assertEqual(st_dip["status"], "OK")
            self.assertFalse(st_dip["alert"])
            self.assertEqual(st_dip["sustained_ge_threshold_min"], 20.0)
            self.assertEqual(st_dip["max_sustained_ge_threshold_min"], 35.0)

    def test_ended_conditions_missing_mode_raw_carry_and_sliding_origin_stability(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()

        def _row(eid: str, mins: float, val: str) -> tuple[str, float, str, None]:
            return (eid, t0 + 60.0 * mins, val, None)

        def _comfort_base(total_min: int, extra: Iterable[tuple[str, float, str, None]], *, include_mode: bool = True) -> list[tuple[str, float, str, None]]:
            # Include clean baseline thermals across 4 zones + 1048 samples every 10s so segment reaches t_end.
            rows = _clean_watchdog_rows(t0, duration_min=total_min, home_mode="on", hydronic="1")
            rows = [
                r for r in rows
                if r[0] not in ("sensor.ci_wo_wen_du", "sensor.ci_wo_lu_dian", "sensor.1105_zu_mu_biao_wen_du_1113")
                and (include_mode or r[0] != "select.yun_xing_mo_shi")
            ]
            dp_23 = f"{_indep_magnus_dp_c(23.0, 45.0):.1f}"
            rows.extend([
                _row("sensor.ci_wo_wen_du", 0.0, "23.0"),
                _row("sensor.ci_wo_lu_dian", 0.0, dp_23),
                _row("sensor.1105_zu_mu_biao_wen_du_1113", 0.0, "26.0"),
                _row("sensor.1105_zu_mu_biao_wen_du_1113", float(total_min), "26.0"),
                *extra,
            ])
            return rows

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # 1) Away at min 160 -> trailing 0.0, historical max 40.0, latest 3.0, OK
            db_away = d / "away.sqlite"
            _create_mini_recorder_db(db_away, _comfort_base(180, [_row("switch.zai_jia_mo_shi", 160.0, "off")]))
            st_away = analyze_from_sqlite(db_away)["comfort_alerts"]["study_1105"]
            self.assertEqual((st_away["status"], st_away["alert"], st_away["sustained_ge_threshold_min"], st_away["max_sustained_ge_threshold_min"], st_away["latest_deficit_C"]), ("OK", False, 0.0, 40.0, 3.0))

            # 2) Cooling at min 160 -> OK, precheck exit 2
            db_cool = d / "cool.sqlite"
            _create_mini_recorder_db(db_cool, _comfort_base(180, [_row("select.yun_xing_mo_shi", 160.0, "制冷")]))
            st_cool = analyze_from_sqlite(db_cool)["comfort_alerts"]["study_1105"]
            self.assertEqual((st_cool["status"], st_cool["alert"], st_cool["sustained_ge_threshold_min"], st_cool["max_sustained_ge_threshold_min"], st_cool["latest_deficit_C"]), ("OK", False, 0.0, 40.0, 3.0))
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--db", str(db_cool), "--precheck-anomaly"]), 2)

            # 3) Unavailable at min 160 -> latest None, sustained 0.0, OK, exit 2
            db_tail = d / "tail.sqlite"
            _create_mini_recorder_db(db_tail, _comfort_base(180, [_row("sensor.ci_wo_wen_du", 160.0, "unavailable")]))
            st_tail = analyze_from_sqlite(db_tail)["comfort_alerts"]["study_1105"]
            self.assertEqual((st_tail["status"], st_tail["alert"], st_tail["sustained_ge_threshold_min"], st_tail["max_sustained_ge_threshold_min"], st_tail["latest_deficit_C"]), ("OK", False, 0.0, 40.0, None))
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--db", str(db_tail), "--precheck-anomaly"]), 2)

            # 4) Recovery at exact window end (25.0 vs 26.0 -> deficit 1.0) -> OK, exit 2
            db_end = d / "end.sqlite"
            _create_mini_recorder_db(db_end, _comfort_base(180, [_row("sensor.ci_wo_wen_du", 180.0, "25.0")]))
            st_end = analyze_from_sqlite(db_end)["comfort_alerts"]["study_1105"]
            self.assertEqual((st_end["status"], st_end["alert"], st_end["sustained_ge_threshold_min"], st_end["max_sustained_ge_threshold_min"], st_end["latest_deficit_C"]), ("OK", False, 0.0, 60.0, 1.0))
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--db", str(db_end), "--precheck-anomaly"]), 2)

            # 5) Missing heating mode -> PE_UNEXCITED, exit 2
            db_miss = d / "missingmode.sqlite"
            _create_mini_recorder_db(db_miss, _comfort_base(180, [], include_mode=False))
            st_miss = analyze_from_sqlite(db_miss)["comfort_alerts"]["study_1105"]
            self.assertEqual((st_miss["status"], st_miss["alert"], st_miss["latest_deficit_C"]), (PEStatus.PE_UNEXCITED.value, False, None))
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--db", str(db_miss), "--precheck-anomaly"]), 2)

            # 6) Pre-window raw 'unknown' carry-in preserved across --hours 0.75 (carry2 scenario)
            db_carry = d / "carry2.sqlite"
            _create_mini_recorder_db(
                db_carry,
                [
                    r for r in _comfort_base(
                        180,
                        [
                            _row("sensor.1105_zu_mu_biao_wen_du_1113", 130.0, "unknown"),
                            _row("sensor.ci_wo_wen_du", 136.0, "23.0"),
                        ],
                    )
                    if not (r[0] == "sensor.1105_zu_mu_biao_wen_du_1113" and r[1] > t0 + 130.0 * 60.0)
                ],
            )
            st_carry = analyze_from_sqlite(db_carry, hours=0.75)["comfort_alerts"]["study_1105"]
            self.assertEqual((st_carry["status"], st_carry["alert"], st_carry["steady_duration_min"]), (PEStatus.PE_UNEXCITED.value, False, 0.0))
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--db", str(db_carry), "--hours", "0.75", "--precheck-anomaly"]), 2)

            # 7) Sliding lookbacks (5.01h then 4.99h) past redundant 1143=1 at +60m share origin 12:00 and dedup
            db_slide = d / "slide2.sqlite"
            _create_mini_recorder_db(
                db_slide,
                _comfort_base(360, [_row("sensor.lian_dong_hou_xuan_yuan_zi_1143", 60.0, "1.0"), _row("sensor.ci_wo_wen_du", 62.0, "23.0")]),
            )
            state_slide = d / "slide_state.json"
            buf_501, buf_499 = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", buf_501):
                rc_501 = cli_main([
                    "--db", str(db_slide), "--hours", "5.01", "--precheck-anomaly",
                    "--state-file", str(state_slide), "--now-cst", "2026-12-16T18:00:00+08:00",
                ])
            with mock.patch("sys.stdout", buf_499):
                rc_499 = cli_main([
                    "--db", str(db_slide), "--hours", "4.99", "--precheck-anomaly",
                    "--state-file", str(state_slide), "--now-cst", "2026-12-16T18:00:00+08:00",
                ])
            self.assertEqual(rc_501, 0)
            self.assertEqual(rc_499, 2)
            p_501 = json.loads(buf_501.getvalue().strip())
            p_499 = json.loads(buf_499.getvalue().strip())
            self.assertEqual([a["fingerprint"] for a in p_501["new_anomalies"]], ["study_undertemp_3c:2026-12-16T12:00:00+08:00"])
            self.assertEqual(p_499["suppressed_seen_count"], 1)
            rep_499 = analyze_from_sqlite(db_slide, hours=4.99)
            self.assertEqual(rep_499["comfort_alerts"]["study_1105"]["episode_start_cst"], "2026-12-16T12:00:00+08:00")
            self.assertEqual(rep_499["comfort_alerts"]["study_1105"]["steady_duration_min"], 240.0)

    def test_fpt01_absent_readbacks_verified_landing_wrong_setting_and_censored_via_cli(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()

        def _row(eid: str, mins: float, val: str, attrs: dict[str, object] | None = None) -> tuple[str, float, str, dict[str, object] | None]:
            return (eid, t0 + 60.0 * mins, val, attrs)

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # Clean baseline without any climate/1062/fan rows, transitioning to away at min 160 (180m window).
            clean_away_rows = _clean_watchdog_rows(t0, duration_min=180, home_mode="on", hydronic="1")
            clean_away_rows = [
                r for r in clean_away_rows
                if r[0] not in (
                    "climate.ke_ting_heng_wen_qi",
                    "climate.zhu_wo_heng_wen_qi",
                    "climate.ci_wo_heng_wen_qi",
                    "climate.shu_fang_heng_wen_qi",
                    "number.zhi_re_gong_shui_she_ding_dian",
                    "number.xin_feng_feng_su",
                )
            ] + [_row("switch.zai_jia_mo_shi", 160.0, "off")]

            # 1) Wholly absent landing readbacks -> FPT-01 UNTESTED, study alert False, CLI exits 2!
            db_absent = d / "away_absent_readbacks.sqlite"
            _create_mini_recorder_db(db_absent, clean_away_rows)
            rep_abs = analyze_from_sqlite(db_absent)
            self.assertFalse(rep_abs["comfort_alerts"]["study_1105"]["alert"])
            fpt_abs = {item["test_id"]: item for item in rep_abs["fpt_matrix"]}["FPT-01"]
            self.assertEqual(fpt_abs["status"], FPTStatus.UNTESTED.value)
            self.assertEqual(fpt_abs["trials"], 0)
            self.assertEqual(fpt_abs["missing_evidence_count"], 1)
            self.assertEqual(fpt_abs["missing_evidence_cst"], ["2026-12-16T14:40:00+08:00"])
            buf_abs = io.StringIO()
            with mock.patch("sys.stdout", buf_abs):
                rc_abs = cli_main(["--db", str(db_absent), "--precheck-anomaly"])
            self.assertEqual(rc_abs, 2)
            self.assertFalse(json.loads(buf_abs.getvalue().strip())["trigger"])

            # 2) Valid away landing readbacks at +10s -> FPT-01 PASS, CLI exits 2!
            db_verified = d / "away_verified.sqlite"
            verified_rows = list(clean_away_rows) + [
                _row("number.zhi_re_gong_shui_she_ding_dian", 160.0 + 10.0 / 60.0, "32.0"),
                _row("number.xin_feng_feng_su", 160.0 + 10.0 / 60.0, "50"),
                _row("climate.ke_ting_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
                _row("climate.zhu_wo_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
                _row("climate.ci_wo_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
                _row("climate.shu_fang_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
            ]
            _create_mini_recorder_db(db_verified, verified_rows)
            fpt_ver = {item["test_id"]: item for item in analyze_from_sqlite(db_verified)["fpt_matrix"]}["FPT-01"]
            self.assertEqual((fpt_ver["status"], fpt_ver["trials"], fpt_ver["passed"], fpt_ver["missing_evidence_count"]), (FPTStatus.PASS.value, 1, 1, 0))
            buf_ver = io.StringIO()
            with mock.patch("sys.stdout", buf_ver):
                rc_ver = cli_main(["--db", str(db_verified), "--precheck-anomaly"])
            self.assertEqual(rc_ver, 2)
            self.assertFalse(json.loads(buf_ver.getvalue().strip())["trigger"])

            # 3) Observed wrong landing setting (1062 still 36.0 at +90s) -> FPT-01 FAIL, CLI exits 0!
            db_wrong = d / "away_wrong_1062.sqlite"
            wrong_rows = list(clean_away_rows) + [
                _row("number.zhi_re_gong_shui_she_ding_dian", 160.0 + 10.0 / 60.0, "36.0"),
                _row("number.xin_feng_feng_su", 160.0 + 10.0 / 60.0, "50"),
                _row("climate.ke_ting_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
                _row("climate.zhu_wo_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
                _row("climate.ci_wo_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
                _row("climate.shu_fang_heng_wen_qi", 160.0 + 10.0 / 60.0, "heat", {"temperature": 18.0}),
            ]
            _create_mini_recorder_db(db_wrong, wrong_rows)
            fpt_wrg = {item["test_id"]: item for item in analyze_from_sqlite(db_wrong)["fpt_matrix"]}["FPT-01"]
            self.assertEqual((fpt_wrg["status"], fpt_wrg["trials"], fpt_wrg["passed"]), (FPTStatus.FAIL.value, 1, 0))
            buf_wrg = io.StringIO()
            with mock.patch("sys.stdout", buf_wrg):
                rc_wrg = cli_main(["--db", str(db_wrong), "--precheck-anomaly"])
            self.assertEqual(rc_wrg, 0)
            res_wrg = json.loads(buf_wrg.getvalue().strip())
            self.assertTrue(res_wrg["trigger"])
            self.assertEqual([a["fingerprint"] for a in res_wrg["new_anomalies"]], ["fpt_fail:FPT-01:2026-12-16T14:40:00+08:00"])

            # 4) Censored incomplete landing window (<90s before window end) -> FPT-01 UNTESTED, CLI exits 2!
            db_cens = d / "away_censored.sqlite"
            cens_rows = [r for r in clean_away_rows if r[0] != "switch.zai_jia_mo_shi" or r[1] == t0] + [
                _row("switch.zai_jia_mo_shi", 179.5, "off"),
                _row("number.zhi_re_gong_shui_she_ding_dian", 179.5 + 10.0 / 60.0, "36.0"),
            ]
            _create_mini_recorder_db(db_cens, cens_rows)
            fpt_cens = {item["test_id"]: item for item in analyze_from_sqlite(db_cens)["fpt_matrix"]}["FPT-01"]
            self.assertEqual((fpt_cens["status"], fpt_cens["trials"], fpt_cens["censored_incomplete_trials"]), (FPTStatus.UNTESTED.value, 0, 1))
            buf_cens = io.StringIO()
            with mock.patch("sys.stdout", buf_cens):
                rc_cens = cli_main(["--db", str(db_cens), "--precheck-anomaly"])
            self.assertEqual(rc_cens, 2)


class PrecheckAndAnomaliesTest(unittest.TestCase):
    """Verify evaluate_anomalies across all 5 kinds and CLI --precheck-anomaly state/TTL handling."""

    def test_always_run_hour_short_circuits_without_touching_source_or_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_db = Path(tmp) / "definitely_missing.sqlite"
            state_file = Path(tmp) / "seen.json"
            original_state = '{"seen":{"existing":1797400000.0}}'
            state_file.write_text(original_state, encoding="utf-8")
            out_buf = io.StringIO()
            with mock.patch("sys.stdout", out_buf):
                rc = cli_main([
                    "--precheck-anomaly",
                    "--always-run-hour",
                    "7",
                    "--now-cst",
                    "2026-12-17T07:30:00+08:00",
                    "--db",
                    str(missing_db),
                    "--state-file",
                    str(state_file),
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue().strip())
            self.assertTrue(payload["trigger"])
            self.assertEqual(payload["reason"], "always_run_hour")
            self.assertEqual(payload["hour_cst"], 7)
            self.assertEqual(payload["new_anomalies"], [])
            self.assertEqual(state_file.read_text(encoding="utf-8"), original_state)

    def test_path_collision_symlink_and_output_failure_do_not_corrupt_state(self) -> None:
        t0 = datetime.datetime(2026, 12, 17, 0, 30, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            db_fault = d / "fault.sqlite"
            _create_mini_recorder_db(
                db_fault,
                list(_clean_watchdog_rows(t0, duration_min=30))
                + [("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 300.0, "0x9104", None)],
            )
            db_bytes = db_fault.read_bytes()

            # 1) --state-file == --db (exact & parent/../alias string) -> exit 1, DB untouched
            with mock.patch("sys.stderr", io.StringIO()):
                rc_same = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--state-file", str(db_fault)])
                rc_norm = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--state-file", f"{d}/sub/../fault.sqlite"])
            self.assertEqual((rc_same, rc_norm), (1, 1))
            self.assertEqual(db_fault.read_bytes(), db_bytes)

            # 2) --state-file == --out on forced hour -> exit 1, existing state intact
            alias_state = d / "alias.json"
            alias_orig = '{"seen":{"keep":1797400000.0}}'
            alias_state.write_text(alias_orig, encoding="utf-8")
            with mock.patch("sys.stderr", io.StringIO()):
                rc_alias = cli_main([
                    "--precheck-anomaly", "--always-run-hour", "7", "--now-cst", "2026-12-17T07:00:00+08:00",
                    "--state-file", str(alias_state), "--out", str(alias_state),
                ])
            self.assertEqual(rc_alias, 1)
            self.assertEqual(alias_state.read_text(encoding="utf-8"), alias_orig)

            # 3) Symlink --state-file or --out -> exit 1, symlink & target intact
            tgt = d / "real_target.json"
            tgt.write_text("preserve", encoding="utf-8")
            lnk_state = d / "link_state.json"
            lnk_state.symlink_to(tgt)
            with mock.patch("sys.stderr", io.StringIO()):
                rc_lnk1 = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--state-file", str(lnk_state)])
                rc_lnk2 = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--out", str(lnk_state)])
            self.assertEqual((rc_lnk1, rc_lnk2), (1, 1))
            self.assertTrue(lnk_state.is_symlink())
            self.assertEqual(tgt.read_text(encoding="utf-8"), "preserve")

            # 4) Failed output delivery (both existing dir and post-analysis write failure) preserves lost.json; retry exits 0
            lost_state = d / "lost.json"
            out_dir = d / "existing_out_dir"
            out_dir.mkdir()
            blocking_file = d / "not_a_dir"
            blocking_file.write_text("block", encoding="utf-8")
            with mock.patch("sys.stderr", io.StringIO()):
                rc_dir = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--state-file", str(lost_state), "--out", str(out_dir)])
                rc_post = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--state-file", str(lost_state), "--out", str(blocking_file / "out.json")])
            self.assertEqual((rc_dir, rc_post), (1, 1))
            self.assertFalse(lost_state.exists())

            retry_buf = io.StringIO()
            with mock.patch("sys.stdout", retry_buf):
                rc_retry = cli_main(["--precheck-anomaly", "--db", str(db_fault), "--state-file", str(lost_state)])
            self.assertEqual(rc_retry, 0)
            self.assertTrue(lost_state.exists())
            self.assertEqual(json.loads(retry_buf.getvalue().strip())["new_anomalies"][0]["fingerprint"], "new_excitation:1049:0x9104:2026-12-17")

    def test_cli_study_threshold_override_triggers_at_lower_threshold(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 18, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            db_ok = Path(tmp) / "ok_25.sqlite"
            rows_ok = _study_comfort_rows(t0, home_mode="on", segments=[(0.0, 180.0, "23.5")])
            _create_mini_recorder_db(db_ok, rows_ok)
            buf_def = io.StringIO()
            with mock.patch("sys.stdout", buf_def):
                rc_def = cli_main([
                    "--precheck-anomaly",
                    "--now-cst",
                    "2026-12-16T21:00:00+08:00",
                    "--db",
                    str(db_ok),
                ])
            self.assertEqual(rc_def, 2)
            buf_low = io.StringIO()
            with mock.patch("sys.stdout", buf_low):
                rc_low = cli_main([
                    "--precheck-anomaly",
                    "--now-cst",
                    "2026-12-16T21:00:00+08:00",
                    "--db",
                    str(db_ok),
                    "--study-threshold",
                    "2.0",
                ])
            self.assertEqual(rc_low, 0)
            res_low = json.loads(buf_low.getvalue().strip())
            self.assertEqual(res_low["new_anomalies"][0]["kind"], "study_undertemp_3c")

    def test_precheck_error_returns_exit_1_not_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("sys.stderr"):
                rc_bad_hr = cli_main([
                    "--precheck-anomaly",
                    "--always-run-hour",
                    "25",
                    "--db",
                    str(Path(tmp) / "x.sqlite"),
                ])
                rc_missing = cli_main([
                    "--precheck-anomaly",
                    "--always-run-hour",
                    "7",
                    "--now-cst",
                    "2026-12-17T09:00:00+08:00",
                    "--db",
                    str(Path(tmp) / "missing.sqlite"),
                ])
                rc_bad_type = cli_main([
                    "--precheck-anomaly",
                    "--always-run-hour",
                    "notint",
                ])
            self.assertEqual(rc_bad_hr, 1)
            self.assertEqual(rc_missing, 1)
            self.assertEqual(rc_bad_type, 1)

    def test_precheck_clean_db_exits_2_and_defrost_1049_ttl_dedup_cycle(self) -> None:
        t0 = datetime.datetime(2026, 12, 17, 0, 30, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_clean = tmp_dir / "clean.sqlite"
            db_defrost = tmp_dir / "defrost_0x9104.sqlite"
            db_second = tmp_dir / "defrost_0xB104.sqlite"
            state_file = tmp_dir / "watchdog_state.json"
            out_file = tmp_dir / "cli_out.json"

            clean_rows = _clean_watchdog_rows(t0, duration_min=30)
            _create_mini_recorder_db(db_clean, clean_rows)
            _create_mini_recorder_db(
                db_defrost,
                list(clean_rows) + [("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 900.0, "0x9104", None)],
            )
            _create_mini_recorder_db(
                db_second,
                list(clean_rows)
                + [
                    ("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 900.0, "0x9104", None),
                    ("sensor.xin_feng_ji_zhuang_tai_ma", t0 + 930.0, "0xB104", None),
                ],
            )

            # Baseline constants sanity check.
            self.assertEqual(BASELINE_1049_WORDS, frozenset({0x8104, 0x8504, 0xA104, 0xA504}))
            self.assertEqual(
                BASELINE_1050_WORDS,
                frozenset({0, 1, 4, 5, 8, 9, 12, 13, 4100, 4101, 4104, 4105, 4108, 4109}),
            )

            # 1) Clean DB without --state-file exits 2 and writes zero files in directory.
            entries_before = sorted(p.name for p in tmp_dir.iterdir())
            buf_clean = io.StringIO()
            with mock.patch("sys.stdout", buf_clean):
                rc_clean = cli_main([
                    "--precheck-anomaly",
                    "--now-cst",
                    "2026-12-17T06:00:00+08:00",
                    "--db",
                    str(db_clean),
                ])
            self.assertEqual(rc_clean, 2)
            self.assertEqual(sorted(p.name for p in tmp_dir.iterdir()), entries_before)
            res_clean = json.loads(buf_clean.getvalue().strip())
            self.assertFalse(res_clean["trigger"])
            self.assertEqual(res_clean["reason"], "no_new_anomalies")
            self.assertEqual(res_clean["new_anomalies"], [])

            # 2) Corrupt state file is tolerated cleanly & atomically replaced.
            state_file.write_text("{not-valid-json", encoding="utf-8")
            rc_1 = cli_main([
                "--precheck-anomaly",
                "--now-cst",
                "2026-12-17T06:00:00+08:00",
                "--db",
                str(db_defrost),
                "--state-file",
                str(state_file),
                "--out",
                str(out_file),
            ])
            self.assertEqual(rc_1, 0)
            res_1 = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(res_1["trigger"])
            self.assertEqual(res_1["reason"], "new_anomalies")
            self.assertEqual(
                [a["fingerprint"] for a in res_1["new_anomalies"]],
                ["new_excitation:1049:0x9104:2026-12-17"],
            )
            self.assertTrue(state_file.exists())

            # 3) Exact 86399s within 24h TTL exits 2 (suppressed).
            rc_2 = cli_main([
                "--precheck-anomaly",
                "--now-cst",
                "2026-12-18T05:59:59+08:00",
                "--db",
                str(db_defrost),
                "--state-file",
                str(state_file),
                "--out",
                str(out_file),
            ])
            self.assertEqual(rc_2, 2)
            res_2 = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(res_2["trigger"])
            self.assertEqual(res_2["suppressed_seen_count"], 1)

            # 4) Injecting distinct 0xB104 within 24h TTL triggers ONLY 0xB104.
            rc_new = cli_main([
                "--precheck-anomaly",
                "--now-cst",
                "2026-12-18T05:59:59+08:00",
                "--db",
                str(db_second),
                "--state-file",
                str(state_file),
                "--out",
                str(out_file),
            ])
            self.assertEqual(rc_new, 0)
            res_new = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(
                [a["fingerprint"] for a in res_new["new_anomalies"]],
                ["new_excitation:1049:0xB104:2026-12-17"],
            )
            self.assertEqual(res_new["suppressed_seen_count"], 1)

            # 5) Exact 86400s boundary expires 0x9104 and triggers again while 0xB104 stays within TTL.
            rc_exp = cli_main([
                "--precheck-anomaly",
                "--now-cst",
                "2026-12-18T06:00:00+08:00",
                "--db",
                str(db_defrost),
                "--state-file",
                str(state_file),
                "--out",
                str(out_file),
            ])
            self.assertEqual(rc_exp, 0)
            res_exp = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(res_exp["suppressed_seen_count"], 0)
            self.assertEqual(
                [a["fingerprint"] for a in res_exp["new_anomalies"]],
                ["new_excitation:1049:0x9104:2026-12-17"],
            )

    def test_evaluate_anomalies_real_biased_p95_format_noop_and_five_categories(self) -> None:
        t0 = datetime.datetime(2026, 12, 17, 1, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Normalization: 1134 changing '1' -> '1.0' only must NOT emit new_excitation (exit 2).
            db_fmt = Path(tmp) / "format_norm.sqlite"
            rows_fmt = _clean_watchdog_rows(
                t0,
                duration_min=30,
                extra_rows=[("sensor.tong_dao_yuan_zi_1134", t0 + 300.0, "1.0", None)],
            )
            _create_mini_recorder_db(db_fmt, rows_fmt)
            rep_fmt = analyze_from_sqlite(db_fmt)
            self.assertEqual(evaluate_anomalies(rep_fmt), [])
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--db", str(db_fmt), "--precheck-anomaly"]), 2)

            # 2) Real biased 1162 probe in SQLite verifies abs_p95 & summary string without fabricated keys.
            db_bias = Path(tmp) / "bias.sqlite"
            rows_bias = [
                (eid, ts, "0" if eid == "sensor.di_ce_bao_he_wen_du_1162" else st, attrs)
                for eid, ts, st, attrs in _clean_watchdog_rows(t0, duration_min=30)
            ]
            _create_mini_recorder_db(db_bias, rows_bias)
            rep_bias = analyze_from_sqlite(db_bias)
            expected_p95 = rep_bias["residuals"]["r410a_low_active_1162_1163"]["abs_p95"]
            self.assertGreater(expected_p95, 0.5)
            bias_anoms = {a["fingerprint"]: a for a in evaluate_anomalies(rep_bias)}
            self.assertIn("residual:r410a_low_active", bias_anoms)
            self.assertEqual(bias_anoms["residual:r410a_low_active"]["details"]["abs_p95"], expected_p95)
            self.assertEqual(bias_anoms["residual:r410a_low_active"]["details"]["p95_bar"], expected_p95)
            self.assertIn(f"P95={expected_p95} bar", bias_anoms["residual:r410a_low_active"]["summary"])

            # 3) Word/channel excitations in SQLite.
            db_exc = Path(tmp) / "excitations.sqlite"
            rows_exc = _clean_watchdog_rows(
                t0,
                duration_min=30,
                extra_rows=[
                    ("sensor.jie_duan_zi_1050", t0 + 300.0, "4106", None),
                    ("switch.jia_shi_gong_neng", t0 + 320.0, "on", None),
                    ("sensor.she_ding_jing_xiang_hou_xuan_1069", t0 + 340.0, "34.5", None),
                    ("sensor.tong_dao_yuan_zi_1135", t0 + 360.0, "2", None),
                ],
            )
            _create_mini_recorder_db(db_exc, rows_exc)
            rep_exc = analyze_from_sqlite(db_exc)
            fps_exc = [a["fingerprint"] for a in evaluate_anomalies(rep_exc)]
            self.assertEqual(
                fps_exc,
                sorted([
                    "new_excitation:1050:4106:2026-12-17",
                    "new_excitation:humidifier_1168:2026-12-17",
                    "new_excitation:sensor.tong_dao_yuan_zi_1135:2026-12-17",
                    "new_excitation:setpoint_mirror_1069:2026-12-17",
                ]),
            )

        synthetic_report = {
            "as_of_cst": "2026-12-17T08:00:00+08:00",
            "comfort_alerts": {
                "policy": {
                    "study_undertemp_threshold_C": DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C,
                    "supply_setpoint_policy": SUPPLY_SETPOINT_POLICY,
                },
                "study_1105": {
                    "zone_id": "1105_shufang",
                    "alert": True,
                    "episode_start_cst": "2026-12-17T01:00:00+08:00",
                    "latest_deficit_C": 4.1,
                    "sustained_ge_threshold_min": 45.0,
                    "independent_ref_temp_C": 19.4,
                },
            },
            "fpt_matrix": [
                {
                    "test_id": "H6-01",
                    "name": "Away Setback",
                    "status": FPTStatus.FAIL.value,
                    "details": [{"cst": "2026-12-17T07:10:00+08:00", "passed": False}],
                }
            ],
            "residuals": {
                "humidity_ratio_1045_std_patm": {"status": "FAIL", "abs_mae": 0.8},
                "dew_point_residuals_C": {"1085_ciwo": {"status": "FAIL", "abs_mae": 0.9}},
                "anti_condensation_margins": {
                    "winter_observed_and_vs_15C": {
                        "1105_shufang": {"summer_15C_status": "CONDENSATION_RISK", "dew_point_max_C": 16.2}
                    }
                },
            },
            "drop_forensics": {
                "whole_home_cooccurrence_verdict": {
                    "verdict": "COOCCURRENCE_DETECTED",
                    "total_events_scanned": 3,
                    "total_sig_non_hvac_fdr_count": 1,
                }
            },
            "pe_coverage": {},
        }
        anoms = evaluate_anomalies(synthetic_report)
        self.assertEqual(
            [a["fingerprint"] for a in anoms],
            sorted([
                "cooccurrence_detected",
                "fpt_fail:H6-01:2026-12-17T07:10:00+08:00",
                "residual:anti_condensation:1105_shufang",
                "residual:psychrometric_dew_point_1085_ciwo",
                "residual:psychrometric_humidity_ratio_1045",
                "study_undertemp_3c:2026-12-17T01:00:00+08:00",
            ]),
        )


class FPTLandingInvalidationAndInterlockTest(unittest.TestCase):
    """Verify invalidation timestamps, mixed-order history, and rising-edge gating in FPT-01..03."""

    @staticmethod
    def _build_fpt_fixture(
        t0: float,
        *,
        total_sec: int,
        transitions: list[tuple[float, str]],
        readbacks: list[tuple[str, float, str, dict[str, object] | None]],
        hydronic: list[tuple[float, str]],
        extra_rows: list[tuple[str, float, str, dict[str, object] | None]] = (),
    ) -> list[tuple[str, float, str, dict[str, object] | None]]:
        rows: list[tuple[str, float, str, dict[str, object] | None]] = [
            ("sensor.ji_cun_qi_1048_dai_he_yan", t0 + float(s), "0", None)
            for s in range(0, total_sec + 1, 30)
        ]
        if total_sec % 30 != 0:
            rows.append(("sensor.ji_cun_qi_1048_dai_he_yan", t0 + float(total_sec), "0", None))
        for sec, st in transitions:
            rows.append(("switch.zai_jia_mo_shi", t0 + float(sec), st, None))
        for eid, sec, st, attrs in readbacks:
            rows.append((eid, t0 + float(sec), st, attrs))
        for sec, st in hydronic:
            rows.append(("sensor.lian_dong_hou_xuan_yuan_zi_1143", t0 + float(sec), st, None))
        for eid, sec, st, attrs in extra_rows:
            rows.append((eid, t0 + float(sec), st, attrs))
        return rows

    @staticmethod
    def _cli_precheck(db_path: Path) -> tuple[int, dict[str, object]]:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["--db", str(db_path), "--precheck-anomaly"])
        return rc, json.loads(buf.getvalue().strip())

    def test_invalidated_pretransition_unchanged_and_partial_invalidations(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()
        landing_eids = (
            "number.zhi_re_gong_shui_she_ding_dian",
            "number.xin_feng_feng_su",
            "climate.ke_ting_heng_wen_qi",
            "climate.zhu_wo_heng_wen_qi",
            "climate.ci_wo_heng_wen_qi",
            "climate.shu_fang_heng_wen_qi",
        )
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # 1) off_invalidated, on_invalidated, stale_wrong -> UNTESTED, trials=0, missing=1, exit 2
            for name, target_st, pre_vals, hyd in (
                ("off_invalidated", "off", (32.0, 50, 18.0, 18.0, 18.0, 18.0), []),
                ("on_invalidated", "on", (36.0, 75, 24.0, 25.0, 26.0, 25.0), [(0, "0"), (110, "1")]),
                ("stale_wrong", "off", (36.0, 50, 18.0, 18.0, 18.0, 18.0), []),
            ):
                other = "on" if target_st == "off" else "off"
                rb: list[tuple[str, int, str, dict[str, object] | None]] = []
                for idx, (eid, val) in enumerate(zip(landing_eids, pre_vals)):
                    rb.append((eid, 20, str(int(val)) if idx < 2 else "heat", None if idx < 2 else {"temperature": val}))
                    rb.append((eid, 90, "unavailable", None))
                p = d / f"{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(
                        t0, total_sec=300, transitions=[(0, other), (100, target_st)], readbacks=rb, hydronic=hyd
                    ),
                )
                rep = analyze_from_sqlite(p)
                fpt = {x["test_id"]: x for x in rep["fpt_matrix"]}
                tid = "FPT-01" if target_st == "off" else "FPT-02"
                self.assertEqual(
                    (fpt[tid]["status"], fpt[tid]["trials"], fpt[tid]["missing_evidence_count"]),
                    (FPTStatus.UNTESTED.value, 0, 1),
                )
                rc, out = self._cli_precheck(p)
                self.assertEqual(rc, 2)
                self.assertFalse(out["trigger"])

            # 2) Unchanged valid pre-transition readings remain eligible -> PASS, exit 2
            rb_pre_ok = [
                (eid, 20, str(int(val)) if idx < 2 else "heat", None if idx < 2 else {"temperature": val})
                for idx, (eid, val) in enumerate(zip(landing_eids, (32.0, 50, 18.0, 18.0, 18.0, 18.0)))
            ]
            p_pre_ok = d / "unchanged_pre_ok.sqlite"
            _create_mini_recorder_db(
                p_pre_ok,
                self._build_fpt_fixture(t0, total_sec=300, transitions=[(0, "on"), (100, "off")], readbacks=rb_pre_ok, hydronic=[]),
            )
            fpt_ok = {x["test_id"]: x for x in analyze_from_sqlite(p_pre_ok)["fpt_matrix"]}["FPT-01"]
            self.assertEqual((fpt_ok["status"], fpt_ok["trials"], fpt_ok["passed"]), (FPTStatus.PASS.value, 1, 1))
            rc_ok, _ = self._cli_precheck(p_pre_ok)
            self.assertEqual(rc_ok, 2)

            # 3) Unchanged wrong pre-transition 1062=36 -> FAIL, exit 0
            rb_pre_bad = [
                (eid, 20, str(int(val)) if idx < 2 else "heat", None if idx < 2 else {"temperature": val})
                for idx, (eid, val) in enumerate(zip(landing_eids, (36.0, 50, 18.0, 18.0, 18.0, 18.0)))
            ]
            p_pre_bad = d / "unchanged_pre_bad.sqlite"
            _create_mini_recorder_db(
                p_pre_bad,
                self._build_fpt_fixture(t0, total_sec=300, transitions=[(0, "on"), (100, "off")], readbacks=rb_pre_bad, hydronic=[]),
            )
            rc_bad, out_bad = self._cli_precheck(p_pre_bad)
            self.assertEqual(rc_bad, 0)
            self.assertEqual([a["fingerprint"] for a in out_bad["new_anomalies"]], ["fpt_fail:FPT-01:2026-12-16T12:01:40+08:00"])

            # 4) Partial invalidation (5 unavailable, 1 observed wrong) -> FAIL, exit 0
            rb_part = [(landing_eids[0], 105, "36.0", None)] + [(eid, 90, "unavailable", None) for eid in landing_eids[1:]]
            p_part = d / "partial_wrong.sqlite"
            _create_mini_recorder_db(
                p_part,
                self._build_fpt_fixture(t0, total_sec=300, transitions=[(0, "on"), (100, "off")], readbacks=rb_part, hydronic=[]),
            )
            fpt_part = {x["test_id"]: x for x in analyze_from_sqlite(p_part)["fpt_matrix"]}["FPT-01"]
            self.assertEqual((fpt_part["status"], fpt_part["trials"], fpt_part["passed"]), (FPTStatus.FAIL.value, 1, 0))
            rc_part, out_part = self._cli_precheck(p_part)
            self.assertEqual(rc_part, 0)
            self.assertEqual([a["fingerprint"] for a in out_part["new_anomalies"]], ["fpt_fail:FPT-01:2026-12-16T12:01:40+08:00"])

    def test_mixed_order_both_directions_and_both_orderings(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()
        landing_eids = (
            "number.zhi_re_gong_shui_she_ding_dian",
            "number.xin_feng_feng_su",
            "climate.ke_ting_heng_wen_qi",
            "climate.zhu_wo_heng_wen_qi",
            "climate.ci_wo_heng_wen_qi",
            "climate.shu_fang_heng_wen_qi",
        )
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for target_st in ("off", "on"):
                other = "on" if target_st == "off" else "off"
                tid = "FPT-01" if target_st == "off" else "FPT-02"
                opp_tid = "FPT-02" if target_st == "off" else "FPT-01"
                good_vals = (36.0, 75, 24.0, 25.0, 26.0, 25.0) if target_st == "on" else (32.0, 50, 18.0, 18.0, 18.0, 18.0)
                bad_vals = (36.0, 75, 24.0, 25.0, 25.0, 25.0) if target_st == "on" else (32.0, 50, 18.0, 18.0, 25.0, 18.0)
                hyd = [(0, "0"), (110, "1"), (300, "0"), (510, "1")] if target_st == "on" else []

                for mode in ("missing_then_pass", "missing_then_fail", "pass_then_missing", "fail_then_missing"):
                    is_pass = mode.endswith("pass") or mode.startswith("pass")
                    vals = good_vals if is_pass else bad_vals
                    first_sample = mode.startswith(("pass", "fail"))
                    rb: list[tuple[str, int, str, dict[str, object] | None]] = []
                    for idx, (eid, val) in enumerate(zip(landing_eids, vals)):
                        t_rb = 110 if first_sample else 510
                        rb.append((eid, t_rb, str(int(val)) if idx < 2 else "heat", None if idx < 2 else {"temperature": val}))
                        if first_sample:
                            rb.append((eid, 270, "unavailable", None))
                    p = d / f"{target_st}_{mode}.sqlite"
                    _create_mini_recorder_db(
                        p,
                        self._build_fpt_fixture(
                            t0,
                            total_sec=1200,
                            transitions=[(0, other), (100, target_st), (300, other), (500, target_st)],
                            readbacks=rb,
                            hydronic=hyd,
                        ),
                    )
                    rep = analyze_from_sqlite(p)
                    fpt = {x["test_id"]: x for x in rep["fpt_matrix"]}
                    expected_st = FPTStatus.PASS.value if is_pass else FPTStatus.FAIL.value
                    expected_passed = 1 if is_pass else 0
                    self.assertEqual(
                        (fpt[tid]["status"], fpt[tid]["trials"], fpt[tid]["passed"], fpt[tid]["missing_evidence_count"]),
                        (expected_st, 1, expected_passed, 1),
                        msg=f"{target_st}_{mode}",
                    )
                    self.assertEqual(
                        (fpt[opp_tid]["status"], fpt[opp_tid]["trials"], fpt[opp_tid]["missing_evidence_count"]),
                        (FPTStatus.UNTESTED.value, 0, 1),
                        msg=f"{target_st}_{mode} opp",
                    )
                    rc, out = self._cli_precheck(p)
                    if is_pass:
                        self.assertEqual(rc, 2)
                        self.assertFalse(out["trigger"])
                    else:
                        self.assertEqual(rc, 0)
                        self.assertEqual(len(out["new_anomalies"]), 1)
                        expected_ts = "2026-12-16T12:01:40+08:00" if first_sample else "2026-12-16T12:08:20+08:00"
                        self.assertEqual(out["new_anomalies"][0]["fingerprint"], f"fpt_fail:{tid}:{expected_ts}")

    def test_fpt03_genuine_rising_edge_and_invalidation_cases(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cases = [
                ("on_alreadyon", 300, [(0, "1"), (110, "1.0")], FPTStatus.UNTESTED.value, 0, 0, 0, 0, 1, [], 2),
                ("on_rise_10s", 300, [(0, "0"), (110, "1")], FPTStatus.PASS.value, 1, 1, 0, 0, 0, [10.0], 2),
                ("on_late_901s", 1200, [(0, "0"), (1001, "1")], FPTStatus.FAIL.value, 1, 0, 0, 0, 0, [901.0], 0),
                ("interlock899", 999, [(0, "0")], FPTStatus.UNTESTED.value, 0, 0, 1, 0, 0, [], 2),
                ("interlock900", 1000, [(0, "0")], FPTStatus.FAIL.value, 1, 0, 0, 0, 0, [None], 0),
                ("on_noedge", 1200, [], FPTStatus.UNTESTED.value, 0, 0, 0, 1, 0, [], 2),
                ("on_unavail_deadline", 1200, [(0, "0"), (200, "unavailable")], FPTStatus.UNTESTED.value, 0, 0, 0, 1, 0, [], 2),
                ("on_unavail_masked_rise", 1200, [(0, "0"), (105, "unavailable"), (120, "1")], FPTStatus.UNTESTED.value, 0, 0, 0, 1, 0, [], 2),
            ]
            for name, total_sec, hyd, st, tr, pas, cen, mis, act, lats, exp_rc in cases:
                p = d / f"{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(
                        t0, total_sec=total_sec, transitions=[(0, "off"), (100, "on")], readbacks=[], hydronic=hyd
                    ),
                )
                rep = analyze_from_sqlite(p)
                fpt3 = {x["test_id"]: x for x in rep["fpt_matrix"]}["FPT-03"]
                self.assertEqual(
                    (
                        fpt3["status"],
                        fpt3["trials"],
                        fpt3["passed"],
                        fpt3["censored_incomplete_trials"],
                        fpt3["missing_evidence_count"],
                        fpt3["already_active_count"],
                        fpt3["latencies_sec"],
                    ),
                    (st, tr, pas, cen, mis, act, lats),
                    msg=name,
                )
                rc, out = self._cli_precheck(p)
                self.assertEqual(rc, exp_rc, msg=name)
                if exp_rc == 0:
                    self.assertEqual(out["new_anomalies"][0]["fingerprint"], "fpt_fail:FPT-03:failed_1/1")

    def test_fpt03_deadline_first_subsecond_and_cycle_isolation(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cases: list[tuple[str, list[tuple[float, str]], list[tuple[float, str]], str, int, int, int, int, list[float | None], int, str | None]] = [
                (
                    "high_later",
                    [(0, "off"), (100, "on")],
                    [(0, "1"), (110, "1.0"), (1400, "0"), (1410, "1")],
                    FPTStatus.UNTESTED.value,
                    0,
                    0,
                    0,
                    1,
                    [],
                    2,
                    None,
                ),
                (
                    "high_falls",
                    [(0, "off"), (100, "on")],
                    [(0, "1"), (110, "1.0"), (1400, "0")],
                    FPTStatus.UNTESTED.value,
                    0,
                    0,
                    0,
                    1,
                    [],
                    2,
                    None,
                ),
                (
                    "gap_later",
                    [(0, "off"), (100, "on")],
                    [(0, "0"), (105, "unavailable"), (1400, "0"), (1410, "1")],
                    FPTStatus.UNTESTED.value,
                    0,
                    0,
                    1,
                    0,
                    [],
                    2,
                    None,
                ),
                (
                    "gap_newrise",
                    [(0, "off"), (100, "on")],
                    [(0, "0"), (105, "unknown"), (120, "1"), (200, "0"), (210, "1")],
                    FPTStatus.PASS.value,
                    1,
                    1,
                    0,
                    0,
                    [110.0],
                    2,
                    None,
                ),
                (
                    "exact_900",
                    [(0, "off"), (100, "on")],
                    [(0, "0"), (1000.0, "1")],
                    FPTStatus.PASS.value,
                    1,
                    1,
                    0,
                    0,
                    [900.0],
                    2,
                    None,
                ),
                (
                    "fraction_900_04",
                    [(0, "off"), (100, "on")],
                    [(0, "0"), (1000.04, "1")],
                    FPTStatus.FAIL.value,
                    1,
                    0,
                    0,
                    0,
                    [900.04],
                    0,
                    "fpt_fail:FPT-03:failed_1/1",
                ),
                (
                    "on_late_901",
                    [(0, "off"), (100, "on")],
                    [(0, "0"), (1001.0, "1")],
                    FPTStatus.FAIL.value,
                    1,
                    0,
                    0,
                    0,
                    [901.0],
                    0,
                    "fpt_fail:FPT-03:failed_1/1",
                ),
                (
                    "miss_does_not_borrow_next_cycle",
                    [(0, "off"), (100, "on"), (1200, "off"), (1300, "on")],
                    [(0, "0"), (1310, "1")],
                    FPTStatus.FAIL.value,
                    2,
                    1,
                    0,
                    0,
                    [None, 10.0],
                    0,
                    "fpt_fail:FPT-03:failed_1/2",
                ),
            ]
            for name, trans, hyd, st, tr, pas, mis, act, lats, exp_rc, exp_fp in cases:
                p = d / f"{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(t0, total_sec=2100, transitions=trans, readbacks=[], hydronic=hyd),
                )
                rep = analyze_from_sqlite(p)
                fpt3 = {x["test_id"]: x for x in rep["fpt_matrix"]}["FPT-03"]
                self.assertEqual(
                    (
                        fpt3["status"],
                        fpt3["trials"],
                        fpt3["passed"],
                        fpt3["missing_evidence_count"],
                        fpt3["already_active_count"],
                        fpt3["latencies_sec"],
                    ),
                    (st, tr, pas, mis, act, lats),
                    msg=name,
                )
                rc, out = self._cli_precheck(p)
                self.assertEqual(rc, exp_rc, msg=name)
                if exp_fp is not None:
                    self.assertEqual([a["fingerprint"] for a in out["new_anomalies"]], [exp_fp], msg=name)
                else:
                    self.assertFalse(out["trigger"], msg=name)

    def test_h6_missing_landing_telemetry_controls_and_negative_faults(self) -> None:
        t0 = H6_CUTOVER_TS + 3600.0
        landing_eids = (
            "number.zhi_re_gong_shui_she_ding_dian",
            "number.xin_feng_feng_su",
            "climate.ke_ting_heng_wen_qi",
            "climate.zhu_wo_heng_wen_qi",
            "climate.ci_wo_heng_wen_qi",
            "climate.shu_fang_heng_wen_qi",
        )
        away_vals = (32.0, 50, 18.0, 18.0, 18.0, 18.0)
        home_vals = (36.0, 75, 24.0, 25.0, 26.0, 25.0)

        def _rb(vals: tuple[float, ...], sec: float) -> list[tuple[str, float, str, dict[str, object] | None]]:
            return [
                (eid, sec, str(int(val)) if idx < 2 else "heat", None if idx < 2 else {"temperature": val})
                for idx, (eid, val) in enumerate(zip(landing_eids, vals))
            ]

        def _unavail(sec: float, *, count: int = 6, state: str = "unavailable") -> list[tuple[str, float, str, dict[str, object] | None]]:
            return [(eid, sec, state, None) for eid in landing_eids[:count]]

        def _warn_ev(sec: float) -> list[tuple[str, float, dict[str, object] | None]]:
            return [(
                "call_service",
                t0 + sec,
                {
                    "domain": "system_log",
                    "service": "write",
                    "service_data": {"logger": "hvac_presence_automation", "message": "fault"},
                },
            )]

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # --- Path 1: H6-01 (20m dual-source away) ---
            def _run_h6_01(
                name: str,
                *,
                hm_off: bool = True,
                hm_unavail: bool = False,
                rb: list[tuple[str, float, str, dict[str, object] | None]] = (),
                events: list[tuple[str, float, dict[str, object] | None]] = (),
            ) -> tuple[dict[str, dict[str, object]], int, dict[str, object]]:
                trans: list[tuple[float, str]] = [(0, "on")]
                if hm_off:
                    trans.append((1202, "off"))
                if hm_unavail:
                    trans.append((1220, "unavailable"))
                extra: list[tuple[str, float, str, dict[str, object] | None]] = [
                    ("select.yun_xing_mo_shi", 0, "制热", None),
                    ("input_boolean.applejia_ting_you_ren", 0, "off", None),
                    ("input_boolean.quan_wu_you_ren", 0, "off", None),
                    *rb,
                ]
                p = d / f"h6_01_{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(t0, total_sec=2100, transitions=trans, readbacks=[], hydronic=[], extra_rows=extra),
                    events,
                )
                rep = analyze_from_sqlite(p)
                rc, out = self._cli_precheck(p)
                return {x["test_id"]: x for x in rep["fpt_matrix"]}, rc, out

            fpt_ok, rc_ok, _ = _run_h6_01("pass", rb=_rb(away_vals, 1210))
            self.assertEqual((fpt_ok["H6-01"]["status"], fpt_ok["H6-05"]["status"], rc_ok), ("PASS", "PASS", 2))

            for inv_name, hm_unavail in (("unavail_rb", False), ("unavail_rb_and_hm", True)):
                fpt_inv, rc_inv, out_inv = _run_h6_01(
                    inv_name, hm_unavail=hm_unavail, rb=_rb(away_vals, 1210) + _unavail(1220)
                )
                self.assertEqual(
                    (
                        fpt_inv["H6-01"]["status"],
                        fpt_inv["H6-01"]["trials"],
                        fpt_inv["H6-01"]["missing_evidence_count"],
                        fpt_inv["H6-05"]["status"],
                        fpt_inv["H6-05"]["missed_away_setbacks"],
                        rc_inv,
                        out_inv["trigger"],
                    ),
                    ("UNTESTED", 0, 1, "UNTESTED", [], 2, False),
                    msg=inv_name,
                )

            for bad_name, hm_off, rb, evs in (
                ("wrong_rb", True, _rb((36.0, 50, 18.0, 18.0, 18.0, 18.0), 1210), []),
                ("missed_hm", False, _rb(away_vals, 1210) + _unavail(1220), []),
                ("warn", True, _rb(away_vals, 1210) + _unavail(1220), _warn_ev(1230)),
                ("partial_unavail", True, _rb(away_vals, 1210) + _unavail(1220, count=5), []),
            ):
                fpt_b, rc_b, out_b = _run_h6_01(bad_name, hm_off=hm_off, rb=rb, events=evs)
                self.assertEqual((fpt_b["H6-01"]["status"], fpt_b["H6-05"]["status"], rc_b), ("FAIL", "FAIL", 0), msg=bad_name)
                self.assertTrue(any(a["fingerprint"].startswith("fpt_fail:H6-01:") for a in out_b["new_anomalies"]), msg=bad_name)

            # --- Path 2: H6-02 (30m post-home-heating guard catch-up) ---
            def _run_h6_02(
                name: str,
                *,
                hm_off: bool = True,
                rb: list[tuple[str, float, str, dict[str, object] | None]] = (),
            ) -> tuple[dict[str, dict[str, object]], int, dict[str, object]]:
                trans: list[tuple[float, str]] = [(0, "on")] + ([(1802, "off")] if hm_off else [])
                extra: list[tuple[str, float, str, dict[str, object] | None]] = [
                    ("select.yun_xing_mo_shi", 0, "制热", None),
                    ("input_boolean.applejia_ting_you_ren", 0, "off", None),
                    ("input_boolean.quan_wu_you_ren", 0, "off", None),
                    *rb,
                ]
                events = [("script_started", t0, {"entity_id": "script.hvac_apply_home_heating"})]
                p = d / f"h6_02_{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(t0, total_sec=2100, transitions=trans, readbacks=[], hydronic=[], extra_rows=extra),
                    events,
                )
                rep = analyze_from_sqlite(p)
                rc, out = self._cli_precheck(p)
                return {x["test_id"]: x for x in rep["fpt_matrix"]}, rc, out

            fpt_g_ok, rc_g_ok, _ = _run_h6_02("pass", rb=_rb(away_vals, 1810))
            self.assertEqual((fpt_g_ok["H6-02"]["status"], fpt_g_ok["H6-05"]["status"], rc_g_ok), ("PASS", "PASS", 2))

            fpt_g_inv, rc_g_inv, out_g_inv = _run_h6_02("unavail", rb=_rb(away_vals, 1810) + _unavail(1820))
            self.assertEqual(
                (
                    fpt_g_inv["H6-02"]["status"],
                    fpt_g_inv["H6-02"]["trials"],
                    fpt_g_inv["H6-02"]["missing_evidence_count"],
                    fpt_g_inv["H6-05"]["status"],
                    fpt_g_inv["H6-05"]["missed_away_setbacks"],
                    rc_g_inv,
                    out_g_inv["trigger"],
                ),
                ("UNTESTED", 0, 1, "UNTESTED", [], 2, False),
            )

            for bad_name, hm_off, rb in (
                ("missed_hm", False, _rb(away_vals, 1810) + _unavail(1820)),
                ("partial_unavail", True, _rb(away_vals, 1810) + _unavail(1820, count=5)),
            ):
                fpt_gb, rc_gb, out_gb = _run_h6_02(bad_name, hm_off=hm_off, rb=rb)
                self.assertEqual((fpt_gb["H6-02"]["status"], fpt_gb["H6-05"]["status"], rc_gb), ("FAIL", "FAIL", 0), msg=bad_name)
                self.assertTrue(any(a["fingerprint"].startswith("fpt_fail:H6-02:") for a in out_gb["new_anomalies"]), msg=bad_name)

            # --- Path 3: H6-03 (Apple off->on recovery) ---
            def _run_h6_03(
                name: str,
                *,
                hm_on: bool = True,
                rb: list[tuple[str, float, str, dict[str, object] | None]] = (),
                events: list[tuple[str, float, dict[str, object] | None]] = (),
            ) -> tuple[dict[str, dict[str, object]], int, dict[str, object]]:
                trans: list[tuple[float, str]] = [(0, "off")] + ([(102, "on")] if hm_on else [])
                extra: list[tuple[str, float, str, dict[str, object] | None]] = [
                    ("select.yun_xing_mo_shi", 0, "制热", None),
                    ("input_boolean.applejia_ting_you_ren", 0, "off", None),
                    ("input_boolean.applejia_ting_you_ren", 100, "on", None),
                    *rb,
                ]
                p = d / f"h6_03_{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(
                        t0, total_sec=1200, transitions=trans, readbacks=[], hydronic=[(0, "0"), (110, "1")], extra_rows=extra
                    ),
                    events,
                )
                rep = analyze_from_sqlite(p)
                rc, out = self._cli_precheck(p)
                return {x["test_id"]: x for x in rep["fpt_matrix"]}, rc, out

            hh_ev = [("script_started", t0 + 101.0, {"entity_id": "script.hvac_apply_home_heating"})]
            fpt_a_ok, rc_a_ok, _ = _run_h6_03("pass", rb=_rb(home_vals, 110), events=hh_ev)
            self.assertEqual((fpt_a_ok["H6-03"]["status"], rc_a_ok), ("PASS", 2))

            fpt_a_inv, rc_a_inv, out_a_inv = _run_h6_03("unavail", rb=_rb(home_vals, 110) + _unavail(120), events=hh_ev)
            self.assertEqual(
                (
                    fpt_a_inv["H6-03"]["status"],
                    fpt_a_inv["H6-03"]["trials"],
                    fpt_a_inv["H6-03"]["missing_evidence_count"],
                    rc_a_inv,
                    out_a_inv["trigger"],
                ),
                ("UNTESTED", 0, 1, 2, False),
            )

            rewrite_ev = [(
                "call_service",
                t0 + 160.0,
                {"domain": "number", "service": "set_value", "service_data": {"entity_id": "number.xin_feng_feng_su"}},
            )]
            for bad_name, hm_on, rb, evs in (
                ("no_script", True, _rb(home_vals, 110) + _unavail(120), []),
                ("rewrite_60s", True, _rb(home_vals, 110) + _unavail(120), hh_ev + rewrite_ev),
                ("warn", True, _rb(home_vals, 110) + _unavail(120), hh_ev + _warn_ev(130)),
                ("missed_hm", False, _rb(home_vals, 110) + _unavail(120), hh_ev),
                ("partial_unavail", True, _rb(home_vals, 110) + _unavail(120, count=5), hh_ev),
            ):
                fpt_ab, rc_ab, out_ab = _run_h6_03(bad_name, hm_on=hm_on, rb=rb, events=evs)
                self.assertEqual((fpt_ab["H6-03"]["status"], rc_ab), ("FAIL", 0), msg=bad_name)
                self.assertTrue(any(a["fingerprint"].startswith("fpt_fail:H6-03:") for a in out_ab["new_anomalies"]), msg=bad_name)

            # --- Path 4: H6-04 (away exterior lock fallback) ---
            def _run_h6_04(
                name: str,
                *,
                hm_on: bool = True,
                with_script: bool = True,
                rb: list[tuple[str, float, str, dict[str, object] | None]] = (),
                extra_evs: list[tuple[str, float, dict[str, object] | None]] = (),
            ) -> tuple[dict[str, dict[str, object]], int, dict[str, object]]:
                unlock_sec = 300.0
                trans: list[tuple[float, str]] = [(0, "off")] + ([(440, "on")] if hm_on else [])
                lock_pre_iso = datetime.datetime.fromtimestamp(t0 + 60.0, CST).isoformat()
                lock_iso = datetime.datetime.fromtimestamp(t0 + unlock_sec, CST).isoformat()
                extra: list[tuple[str, float, str, dict[str, object] | None]] = [
                    ("select.yun_xing_mo_shi", 0, "制热", None),
                    ("input_boolean.applejia_ting_you_ren", 0, "off", None),
                    ("input_boolean.quan_wu_you_ren", 0, "off", None),
                    ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", 0, "off", None),
                    ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", 0, "off", None),
                    ("event.loock_cn_1034598629_t1_lock_opened_e_2_1", 60, lock_pre_iso, {"event_type": "开锁", "操作方式": 1}),
                    ("event.loock_cn_1034598629_t1_lock_opened_e_2_1", unlock_sec, lock_iso, {"event_type": "开锁", "操作方式": 1}),
                    ("binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1", unlock_sec + 15.0, "on", None),
                    ("binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1", unlock_sec + 45.0, "on", None),
                    ("input_boolean.quan_wu_you_ren", unlock_sec + 15.0, "on", None),
                    *rb,
                ]
                evs: list[tuple[str, float, dict[str, object] | None]] = [
                    ("automation_triggered", t0 + unlock_sec + 0.1, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                    *extra_evs,
                ]
                if with_script:
                    evs.append(("script_started", t0 + unlock_sec + 135.5, {"entity_id": "script.hvac_apply_home_heating"}))
                p = d / f"h6_04_{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(
                        t0, total_sec=1200, transitions=trans, readbacks=[], hydronic=[(0, "0"), (460, "1")], extra_rows=extra
                    ),
                    evs,
                )
                rep = analyze_from_sqlite(p)
                rc, out = self._cli_precheck(p)
                return {x["test_id"]: x for x in rep["fpt_matrix"]}, rc, out

            fpt_l_ok, rc_l_ok, out_l_ok = _run_h6_04("pass", rb=_rb(home_vals, 440))
            self.assertEqual((fpt_l_ok["H6-04"]["status"], rc_l_ok, out_l_ok["trigger"]), ("PASS", 2, False))

            fpt_l_inv, rc_l_inv, out_l_inv = _run_h6_04("unavail", rb=_rb(home_vals, 440) + _unavail(450, state="unknown"))
            self.assertEqual(
                (
                    fpt_l_inv["H6-04"]["status"],
                    fpt_l_inv["H6-04"]["trials"],
                    fpt_l_inv["H6-04"]["missing_evidence_count"],
                    rc_l_inv,
                    out_l_inv["trigger"],
                ),
                ("UNTESTED", 0, 1, 2, False),
            )
            self.assertEqual(
                (
                    len(fpt_l_inv["H6-04"]["insufficient_evidence_unlocks"]),
                    fpt_l_inv["H6-04"]["insufficient_evidence_unlocks"][0]["reason"],
                    fpt_l_inv["H6-04"]["insufficient_evidence_unlocks"][0]["automation_started"],
                    fpt_l_inv["H6-04"]["insufficient_evidence_unlocks"][0]["heating_executed"],
                    fpt_l_inv["H6-04"]["insufficient_evidence_unlocks"][0]["home_mode_post"],
                ),
                (1, "missing_landing_telemetry", True, True, "on"),
            )

            for bad_name, hm_on, with_script, rb, evs in (
                ("wrong_rb", True, True, _rb(away_vals, 440), []),
                ("no_script", True, False, _rb(home_vals, 440) + _unavail(450, state="unknown"), []),
                ("missed_hm", False, True, _rb(home_vals, 440) + _unavail(450, state="unknown"), []),
                ("warn", True, True, _rb(home_vals, 440) + _unavail(450, state="unknown"), _warn_ev(460)),
                ("partial_unavail", True, True, _rb(home_vals, 440) + _unavail(450, count=5, state="unknown"), []),
            ):
                fpt_lb, rc_lb, out_lb = _run_h6_04(bad_name, hm_on=hm_on, with_script=with_script, rb=rb, extra_evs=evs)
                self.assertEqual((fpt_lb["H6-04"]["status"], rc_lb), ("FAIL", 0), msg=bad_name)
                self.assertTrue(any(a["fingerprint"].startswith("fpt_fail:H6-04:") for a in out_lb["new_anomalies"]), msg=bad_name)

    def test_fpt03_early_cycle_termination_and_off_boundaries(self) -> None:
        t0 = datetime.datetime(2026, 12, 16, 12, 0, 0, tzinfo=CST).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cases: list[tuple[str, list[tuple[float, str]], list[tuple[float, str]], str, int, int, int, list[float | None], int, str | None]] = [
                (
                    "early_off",
                    [(0, "off"), (100, "on"), (300, "off"), (500, "on")],
                    [(0, "0"), (510, "1")],
                    FPTStatus.PASS.value,
                    1,
                    1,
                    1,
                    [10.0],
                    2,
                    None,
                ),
                (
                    "rise_away",
                    [(0, "off"), (100, "on"), (300, "off")],
                    [(0, "0"), (510, "1")],
                    FPTStatus.UNTESTED.value,
                    0,
                    0,
                    1,
                    [],
                    2,
                    None,
                ),
                (
                    "off_deadline",
                    [(0, "off"), (100, "on"), (300, "off")],
                    [(0, "0")],
                    FPTStatus.UNTESTED.value,
                    0,
                    0,
                    1,
                    [],
                    2,
                    None,
                ),
                (
                    "before_off",
                    [(0, "off"), (100, "on"), (300, "off")],
                    [(0, "0"), (299, "1")],
                    FPTStatus.PASS.value,
                    1,
                    1,
                    0,
                    [199.0],
                    2,
                    None,
                ),
                (
                    "at_exact_off",
                    [(0, "off"), (100, "on"), (300, "off")],
                    [(0, "0"), (300, "1")],
                    FPTStatus.UNTESTED.value,
                    0,
                    0,
                    1,
                    [],
                    2,
                    None,
                ),
                (
                    "proven",
                    [(0, "off"), (100, "on"), (1200, "off"), (1300, "on")],
                    [(0, "0"), (1310, "1")],
                    FPTStatus.FAIL.value,
                    2,
                    1,
                    0,
                    [None, 10.0],
                    0,
                    "fpt_fail:FPT-03:failed_1/2",
                ),
            ]
            for name, trans, hyd, st, tr, pas, cen, lats, exp_rc, exp_fp in cases:
                p = d / f"{name}.sqlite"
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(t0, total_sec=2400, transitions=trans, readbacks=[], hydronic=hyd),
                )
                rep = analyze_from_sqlite(p)
                fpt3 = {x["test_id"]: x for x in rep["fpt_matrix"]}["FPT-03"]
                self.assertEqual(
                    (
                        fpt3["status"],
                        fpt3["trials"],
                        fpt3["passed"],
                        fpt3["censored_incomplete_trials"],
                        fpt3["latencies_sec"],
                    ),
                    (st, tr, pas, cen, lats),
                    msg=name,
                )
                rc, out = self._cli_precheck(p)
                self.assertEqual(rc, exp_rc, msg=name)
                if exp_fp is not None:
                    self.assertEqual([a["fingerprint"] for a in out["new_anomalies"]], [exp_fp], msg=name)
                else:
                    self.assertFalse(out["trigger"], msg=name)

    def test_h6_03_automation_triggered_only_fails_and_script_controls_pass(self) -> None:
        t0 = H6_CUTOVER_TS + 3600.0
        landing_eids = (
            "number.zhi_re_gong_shui_she_ding_dian",
            "number.xin_feng_feng_su",
            "climate.ke_ting_heng_wen_qi",
            "climate.zhu_wo_heng_wen_qi",
            "climate.ci_wo_heng_wen_qi",
            "climate.shu_fang_heng_wen_qi",
        )
        home_vals = (36.0, 75, 24.0, 25.0, 26.0, 25.0)
        valid_rb: list[tuple[str, float, str, dict[str, object] | None]] = [
            (eid, 110.0, str(int(val)) if idx < 2 else "heat", None if idx < 2 else {"temperature": val})
            for idx, (eid, val) in enumerate(zip(landing_eids, home_vals))
        ]
        inval_rb: list[tuple[str, float, str, dict[str, object] | None]] = valid_rb + [
            (eid, 120.0, "unavailable", None) for eid in landing_eids
        ]
        auto_ev = ("automation_triggered", t0 + 101.0, {"entity_id": "automation.quan_wu_dao_jia_kong_diao_hui_fu"})
        script_ev = ("script_started", t0 + 101.0, {"entity_id": "script.hvac_apply_home_heating"})
        call_ev = ("call_service", t0 + 101.5, {"domain": "script", "service": "hvac_apply_home_heating"})

        cases = [
            ("triggeronly", inval_rb, [auto_ev], FPTStatus.FAIL.value, 1, 0, 0, True, False, 0),
            ("triggeronly_valid", valid_rb, [auto_ev], FPTStatus.FAIL.value, 1, 0, 0, True, False, 0),
            ("noscript", inval_rb, [], FPTStatus.FAIL.value, 1, 0, 0, False, False, 0),
            ("script_started_valid", valid_rb, [script_ev], FPTStatus.PASS.value, 1, 1, 0, False, True, 2),
            ("call_service_with_trigger_valid", valid_rb, [auto_ev, call_ev], FPTStatus.PASS.value, 1, 1, 0, True, True, 2),
            ("script_started_inval", inval_rb, [script_ev], FPTStatus.UNTESTED.value, 0, 0, 1, None, None, 2),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name, rb, evs, exp_status, exp_trials, exp_passed, exp_missing, exp_auto, exp_script, exp_rc in cases:
                p = d / f"h6_03_{name}.sqlite"
                extra: list[tuple[str, float, str, dict[str, object] | None]] = [
                    ("select.yun_xing_mo_shi", 0, "制热", None),
                    ("input_boolean.applejia_ting_you_ren", 0, "off", None),
                    ("input_boolean.applejia_ting_you_ren", 100, "on", None),
                    *rb,
                ]
                _create_mini_recorder_db(
                    p,
                    self._build_fpt_fixture(
                        t0,
                        total_sec=2100,
                        transitions=[(0, "off"), (102, "on")],
                        readbacks=[],
                        hydronic=[(0, "0"), (110, "1")],
                        extra_rows=extra,
                    ),
                    evs,
                )
                rep = analyze_from_sqlite(p)
                h6_03 = {x["test_id"]: x for x in rep["fpt_matrix"]}["H6-03"]
                self.assertEqual(
                    (h6_03["status"], h6_03["trials"], h6_03["passed"], h6_03["missing_evidence_count"]),
                    (exp_status, exp_trials, exp_passed, exp_missing),
                    msg=name,
                )
                if exp_auto is not None:
                    self.assertEqual(h6_03["details"][0]["automation_started"], exp_auto, msg=name)
                    self.assertEqual(h6_03["details"][0]["script_ran"], exp_script, msg=name)
                rc, out = self._cli_precheck(p)
                self.assertEqual(rc, exp_rc, msg=name)
                if exp_rc == 0:
                    self.assertTrue(
                        any(a["fingerprint"].startswith("fpt_fail:H6-03:") for a in out["new_anomalies"]),
                        msg=name,
                    )
                else:
                    self.assertFalse(out["trigger"], msg=name)


if __name__ == "__main__":
    unittest.main()
