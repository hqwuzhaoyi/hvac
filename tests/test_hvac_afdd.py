"""Behavior and fault-injection tests for the deterministic HVAC AFDD engine."""

from __future__ import annotations

import csv
import datetime
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Iterable

from tools.hvac_afdd import (
    CST,
    H6_CUTOVER_TS,
    SCHEMA_VERSION,
    ZONES_BY_ADDR,
    EngineStateMachine,
    FPTStatus,
    OperatingRegime,
    PEStatus,
    analyze_from_sqlite,
    dew_point_c,
    evaluate_bit12_hysteresis,
    evaluate_r410a_residuals,
    humidity_ratio_g_kg,
    per_cycle_prewhitened_ccf,
    r410a_psat_gauge_bar,
    scan_cooccurrence_fisher,
    serialize_report,
    summer_condensation_margin,
)
from tools.hvac_afdd.physics import (
    build_grid_segments,
    detect_hydronic_cycles,
    pooled_ccf,
)


def _create_mini_recorder_db(
    db_path: Path,
    states_spec: Iterable[tuple[str, float, str, dict[str, object] | None]],
    events_spec: Iterable[tuple[str, float, dict[str, object] | None]] = (),
) -> None:
    """Create a realistic Home Assistant Recorder SQLite schema fixture."""
    conn = sqlite3.connect(db_path)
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
    conn.close()


def _baseline_hvac_rows(t0: float, duration_min: int = 40) -> list[tuple[str, float, str, dict[str, object] | None]]:
    """Generate clean continuous HVAC heating rows on a 10s cadence."""
    rows: list[tuple[str, float, str, dict[str, object] | None]] = [
        ("sensor.hvac_lian_jie_zhuang_tai", t0, "connected", None),
        ("select.yun_xing_mo_shi", t0, "制热", None),
        ("sensor.lian_dong_hou_xuan_yuan_zi_1143", t0, "1", None),
        ("switch.jia_shi_gong_neng", t0, "off", None),
        ("switch.chu_wei_fu_she", t0, "on", None),
        ("weather.yu_hua_tai", t0, "cloudy", {"temperature": 3.0, "pressure": 1020.0}),
    ]
    for z in ZONES_BY_ADDR.values():
        rows.append((z.radiant_switch_legacy, t0, "on", None))
        rows.append((z.setpoint_entity, t0, str(z.home_target_c), None))
        rows.append((z.climate_entity_legacy, t0, "heat", {"temperature": z.home_target_c}))
    for addr in range(1134, 1141):
        rows.append((f"sensor.tong_dao_yuan_zi_{addr}", t0, "1", None))

    steps = duration_min * 6
    for k in range(steps + 1):
        t = t0 + k * 10.0
        # Alternating compressor ON (10m) / OFF (5m)
        comp_on = (k % 90) < 60
        s48 = 25 if comp_on else 0
        t29 = 35.6 if comp_on else 29.0
        b12 = 1 if t29 >= 35.1 else 0
        b0 = 1 if s48 == 0 else 0
        s50 = (b12 << 12) | b0
        t62 = -3.0 if comp_on else 5.0
        p63 = round(r410a_psat_gauge_bar(t62), 1)
        t64 = 40.0 if comp_on else 25.0
        p65 = round(r410a_psat_gauge_bar(t64), 1)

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
        w_ref = humidity_ratio_g_kg(2.0, 75.0)
        w_proc = humidity_ratio_g_kg(t29, 35.0)
        assert w_ref is not None and w_proc is not None
        rows.append(("sensor.can_kao_ce_han_shi_liang_1045", t, f"{w_ref:.2f}", None))
        rows.append(("sensor.chu_li_ce_han_shi_liang_1046", t, f"{w_proc:.2f}", None))
        for z in ZONES_BY_ADDR.values():
            zt = 23.0 + 0.002 * k
            zh = 45.0
            zd = dew_point_c(zt, zh)
            assert zd is not None
            rows.append((z.temp_entity, t, f"{zt:.1f}", None))
            rows.append((z.rh_entity, t, f"{zh:.1f}", None))
            rows.append((z.dew_entity, t, f"{zd:.1f}", None))
    return rows


class ThermodynamicReferenceTest(unittest.TestCase):
    """Verify pure-stdlib Lemmon R410A, ASHRAE psychrometrics, and 15C condensation margin."""

    def test_r410a_lemmon_pl_precision_and_quantization(self) -> None:
        p_neg4 = r410a_psat_gauge_bar(-4.0, curve="pL")
        p_40 = r410a_psat_gauge_bar(40.0, curve="pL")
        self.assertAlmostEqual(p_neg4, 6.02, delta=0.1)
        self.assertAlmostEqual(p_40, 23.22, delta=0.1)

    def test_ashrae_humidity_ratio_and_dew_point_inversion(self) -> None:
        # Above-freezing indoor conditions: humidity ratio at (T, RH) equals saturated W at T_dp.
        for temp_c, rh_pct in ((10.0, 60.0), (20.0, 45.0), (25.0, 50.0), (26.0, 55.0)):
            td = dew_point_c(temp_c, rh_pct)
            self.assertIsNotNone(td)
            assert td is not None
            w_air = humidity_ratio_g_kg(temp_c, rh_pct)
            w_sat_at_td = humidity_ratio_g_kg(td, 100.0)
            self.assertIsNotNone(w_air)
            self.assertIsNotNone(w_sat_at_td)
            assert w_air is not None and w_sat_at_td is not None
            self.assertLess(abs(w_air - w_sat_at_td), 0.005)
            td_back = dew_point_c(td, 100.0)
            assert td_back is not None
            self.assertLess(abs(td_back - td), 0.01)

        # Sub-zero winter outdoor condition: verify dew/frost-point inversion accuracy (< 0.01 C).
        td_sub = dew_point_c(-2.0, 80.0)
        assert td_sub is not None
        td_sub_back = dew_point_c(td_sub, 100.0)
        assert td_sub_back is not None
        self.assertLess(abs(td_sub_back - td_sub), 0.01)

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
        # 5 hours = 600 steps (10 cycles of 30m period)
        n_steps = 600
        lag_steps = int(round(lag_sec / dt))
        p57: list[tuple[float, float]] = []
        p60: list[tuple[float, float]] = []
        pdp: list[tuple[float, float]] = []
        for i in range(n_steps):
            t = t0 + i * dt
            # Strong shared diurnal slow ramp (24 C total) + cyclic hydronic swing (30m period = 60 steps)
            ramp = 0.04 * i
            v57 = round(26.0 + ramp + 3.0 * math.sin(2.0 * math.pi * i / 60.0), 1)
            j = max(0, i - lag_steps)
            v60 = round(24.0 + 0.04 * j + 2.8 * math.sin(2.0 * math.pi * j / 60.0), 1)
            # Decoupled signal sharing the same strong slow ramp, plus asynchronous oscillation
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

        # Raw pooled Pearson shows strong spurious ramp correlation, while prewhitened stays < 0.2.
        self.assertGreater(abs(float(raw_neg["max_abs_r"])), 0.5)
        self.assertLess(abs(float(neg_ccf["r_at_lag0"]["median"])), 0.2)
        self.assertLess(float(neg_ccf["peak_r"]["median"]), 0.2)


class RefrigerantProbeBiasTest(unittest.TestCase):
    """Detect +3.0C probe bias on 1162 via R410A residual P95 > 0.1 bar vs clean control."""

    def test_probe_bias_positive_and_clean_negative_control(self) -> None:
        clean_pairs = [(-4.0 + 0.2 * i, round(r410a_psat_gauge_bar(-4.0 + 0.2 * i), 1)) for i in range(40)]
        biased_pairs = [(-4.0 + 0.2 * i + 3.0, round(r410a_psat_gauge_bar(-4.0 + 0.2 * i), 1)) for i in range(40)]

        clean_res = evaluate_r410a_residuals(clean_pairs)
        biased_res = evaluate_r410a_residuals(biased_pairs)

        self.assertFalse(clean_res["anomaly_detected"])
        self.assertEqual(clean_res["status"], "PASS")
        self.assertLessEqual(float(clean_res["abs_p95"]), 0.1)

        self.assertTrue(biased_res["anomaly_detected"])
        self.assertEqual(biased_res["status"], "FAIL")
        self.assertGreater(float(biased_res["abs_p95"]), 0.1)


class WholeHomeCooccurrenceForensicsTest(unittest.TestCase):
    """Verify event-level 10-min Fisher + BH FDR detects real triggers and suppresses bursty traps."""

    def test_synchronized_switch_detected_vs_independent_and_burst_trap(self) -> None:
        t0 = 1_797_200_000.0
        bg_intervals = [(t0, t0 + 72.0 * 3600.0)]  # 72h -> ~432 10-min bins
        # 6 synchronized drops spaced evenly across 72h
        drop_ts = [t0 + (6 + 10 * i) * 3600.0 for i in range(6)]

        # Fault trigger: switch toggles 2m before every single drop, zero times otherwise
        trigger_ts = [t - 120.0 for t in drop_ts]
        # Bursty decoy: emits 25 transitions clustered inside a single 10-min window of drop 0 + 1 unrelated bin
        burst_ts = [drop_ts[0] - 100.0 + 5.0 * k for k in range(25)] + [t0 + 1800.0]
        # Unrelated noisy entities (400 entities with regular background flips)
        transitions: dict[str, list[float]] = {
            "switch.balcony_window": trigger_ts,
            "sensor.bursty_mi_home_trap": burst_ts,
        }
        for idx in range(100):
            transitions[f"sensor.bg_noise_{idx}"] = [t0 + (idx + 1) * 900.0, t0 + (idx + 1) * 1800.0]

        pos_scan = scan_cooccurrence_fisher(drop_ts, transitions, bg_intervals, frozenset())
        sig_eids = [item["entity_id"] for item in pos_scan["sig_non_hvac_fdr"]]
        self.assertIn("switch.balcony_window", sig_eids)
        self.assertNotIn("sensor.bursty_mi_home_trap", sig_eids)

        # Clean paired negative control: independent drops + same bursty single-window trap
        transitions_clean = {k: v for k, v in transitions.items() if k != "switch.balcony_window"}
        neg_scan = scan_cooccurrence_fisher(drop_ts, transitions_clean, bg_intervals, frozenset())
        self.assertEqual(neg_scan["sig_non_hvac_count"], 0)
        self.assertEqual(neg_scan["sig_non_hvac_fdr"], [])


class Bit12HysteresisStateMachineTest(unittest.TestCase):
    """Verify causal bit12 latch entry/coast/exit and 12-16 low-peak zero false positives."""

    def test_state_machine_entry_coast_exit_and_segment_reset(self) -> None:
        sm = EngineStateMachine()
        sm.reset_for_segment(1)
        # High temp without compressor active (1048=0) must NOT latch bit12.
        regime = sm.step(10.0, 35.8, 0.0)
        self.assertFalse(sm.bit12_virtual_latch)
        self.assertEqual(regime, OperatingRegime.OFF_AWAY_IDLE)

        # Entry: T1029 >= 35.1 and 1048 > 0 latches ON.
        regime = sm.step(20.0, 35.1, 24.0, hydronic_1143=1.0)
        self.assertTrue(sm.bit12_virtual_latch)
        self.assertEqual(regime, OperatingRegime.HEATING_ACTIVE)

        # Coast hold: 1048 drops to 0 while T1029 == 34.0 > 33.0 -> latch remains True!
        regime = sm.step(30.0, 34.0, 0.0, hydronic_1143=1.0)
        self.assertTrue(sm.bit12_virtual_latch)
        self.assertEqual(regime, OperatingRegime.HEATING_COAST)

        # Exit: T1029 <= 33.0 clears latch even with 1048 == 0.
        sm.step(40.0, 33.0, 0.0, hydronic_1143=1.0)
        self.assertFalse(sm.bit12_virtual_latch)

        # Segment break resets latched state cleanly.
        sm.step(50.0, 35.5, 30.0, hydronic_1143=1.0)
        self.assertTrue(sm.bit12_virtual_latch)
        sm.reset_for_segment(2)
        self.assertFalse(sm.bit12_virtual_latch)

    def test_dec16_low_peak_regime_zero_false_positives(self) -> None:
        # Simulate 12-16 regime: compressor active (1048=30), high_sat=42.7C, but 1029 peaks at 34.9C.
        samples = [
            {"seg_idx": 1, "ts": 1000.0 + 10.0 * k, "day": "2026-12-16", "bit12": 0, "t1029": min(34.9, 28.0 + 0.3 * k), "s1048": 30.0}
            for k in range(40)
        ]
        res = evaluate_bit12_hysteresis(samples)
        self.assertEqual(res["sample_fp"], 0)
        self.assertEqual(res["event_fp"], 0)
        self.assertEqual(res["pred_events"], 0)


class H6CutoverAndGuardrailsTest(unittest.TestCase):
    """Verify 2026-12-15T13:24:42+08:00 H6 cutover, UNTESTED, dedup, and FAIL detection."""

    def _fpt_by_id(self, report: dict[str, object]) -> dict[str, dict[str, object]]:
        return {item["test_id"]: item for item in report["fpt_matrix"]}  # type: ignore[index]

    def test_h6_cutover_untested_recovery_and_already_away_rearm_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h6_dedup.sqlite"
            t_pre = H6_CUTOVER_TS - 3600.0
            t_post = H6_CUTOVER_TS + 120.0

            rows = _baseline_hvac_rows(t_pre, duration_min=90)
            # Replace pre-cutover climate/home_mode with pre away->home and post already-away blip + Apple recovery.
            rows = [r for r in rows if not (r[0] == "switch.zai_jia_mo_shi" or r[0].startswith("climate."))]
            rows.extend([
                ("switch.zai_jia_mo_shi", t_pre, "on", None),
                ("input_boolean.quan_wu_you_ren", t_pre, "on", None),
                ("input_boolean.applejia_ting_you_ren", t_pre, "on", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_pre, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t_pre, "36.0", None),
                ("number.xin_feng_feng_su", t_pre, "75", None),
                # Pre-cutover away transition (must belong to FPT-01 pre_h6_cutover, not H6-01)
                ("switch.zai_jia_mo_shi", t_pre + 60.0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t_pre + 70.0, "32.0", None),
                ("number.xin_feng_feng_su", t_pre + 70.0, "50", None),
                ("input_boolean.quan_wu_you_ren", t_pre + 60.0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t_pre + 60.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_pre + 1260.0, "on", None),
                # Post-cutover while already zai_jia_mo_shi==off: radar short blip turns dual_away off then re-arms 20m later
                ("input_boolean.quan_wu_you_ren", t_post + 60.0, "on", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_post + 60.0, "off", None),
                ("input_boolean.quan_wu_you_ren", t_post + 180.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t_post + 1380.0, "on", None),
                # Post-cutover H6-03 Apple recovery at t_post + 1800
                ("input_boolean.applejia_ting_you_ren", t_post + 1800.0, "on", None),
                ("switch.zai_jia_mo_shi", t_post + 1801.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t_post + 1801.0, "36.0", None),
                ("number.xin_feng_feng_su", t_post + 1801.0, "75", None),
            ])
            for z in ZONES_BY_ADDR.values():
                rows.append((z.climate_entity_legacy, t_pre, "heat", {"temperature": z.home_target_c}))
                rows.append((z.climate_entity_legacy, t_pre + 70.0, "heat", {"temperature": z.away_target_c}))
                rows.append((z.climate_entity_legacy, t_post + 1801.0, "heat", {"temperature": z.home_target_c}))

            events = [
                (
                    "automation_triggered",
                    t_post + 1800.0,
                    {"entity_id": "automation.quan_wu_dao_jia_kong_diao_hui_fu"},
                ),
                (
                    "script_started",
                    t_post + 1800.5,
                    {"entity_id": "script.hvac_apply_home_heating"},
                ),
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
                # Dual away fires after 20m while zai_jia_mo_shi is ON, yet zai_jia_mo_shi FAILS to switch off!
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

    def test_h6_all_branches_pass_when_valid_samples_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "h6_full_pass.sqlite"
            t0 = H6_CUTOVER_TS + 60.0
            rows = _baseline_hvac_rows(t0, duration_min=130)
            rows = [r for r in rows if not r[0].startswith("climate.")]
            rows.extend([
                # 1) H6-01: dual off for 20m at t0+1200 while zai_jia_mo_shi=on -> clean setback
                ("switch.zai_jia_mo_shi", t0, "on", None),
                ("input_boolean.quan_wu_you_ren", t0, "off", None),
                ("input_boolean.applejia_ting_you_ren", t0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0, "36.0", None),
                ("number.xin_feng_feng_su", t0, "75", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 1200.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 1202.0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 1202.0, "32.0", None),
                ("number.xin_feng_feng_su", t0 + 1202.0, "50", None),
                # 2) H6-04: away fresh exterior unlock at t0+1500 -> lock fallback recovers at t0+1680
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
                ("input_boolean.quan_wu_you_ren", t0 + 1520.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 1680.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 1680.0, "36.0", None),
                ("number.xin_feng_feng_su", t0 + 1680.0, "75", None),
                # 3) H6-02: 30m guard block -> both off at t0+2400 (20m edge at t0+3600 vs guard until t0+3480?
                # Trigger home_heating at t0+2000 so guard lasts until t0+3800; 20m edge at t0+3500 catches up at t0+3800!)
                ("input_boolean.quan_wu_you_ren", t0 + 2300.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 2300.0, "off", None),
                ("binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren", t0 + 3500.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 3802.0, "off", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 3802.0, "32.0", None),
                ("number.xin_feng_feng_su", t0 + 3802.0, "50", None),
                # 4) H6-03: Apple recovery at t0+4200
                ("input_boolean.applejia_ting_you_ren", t0 + 4200.0, "on", None),
                ("switch.zai_jia_mo_shi", t0 + 4201.0, "on", None),
                ("number.zhi_re_gong_shui_she_ding_dian", t0 + 4201.0, "36.0", None),
                ("number.xin_feng_feng_su", t0 + 4201.0, "75", None),
            ])
            for z in ZONES_BY_ADDR.values():
                rows.append((z.climate_entity_legacy, t0, "heat", {"temperature": z.home_target_c}))
                rows.append((z.climate_entity_legacy, t0 + 1202.0, "heat", {"temperature": z.away_target_c}))
                rows.append((z.climate_entity_legacy, t0 + 1680.0, "heat", {"temperature": z.home_target_c}))
                rows.append((z.climate_entity_legacy, t0 + 3802.0, "heat", {"temperature": z.away_target_c}))
                rows.append((z.climate_entity_legacy, t0 + 4201.0, "heat", {"temperature": z.home_target_c}))

            events = [
                ("automation_triggered", t0 + 1678.0, {"entity_id": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di"}),
                ("script_started", t0 + 2000.0, {"entity_id": "script.hvac_apply_home_heating"}),
                ("automation_triggered", t0 + 4200.0, {"entity_id": "automation.quan_wu_dao_jia_kong_diao_hui_fu"}),
                ("script_started", t0 + 4200.2, {"entity_id": "script.hvac_apply_home_heating"}),
            ]
            _create_mini_recorder_db(db, rows, events)
            rep = analyze_from_sqlite(db)
            fpt = self._fpt_by_id(rep)

            for h6_id in ("H6-01", "H6-02", "H6-03", "H6-04", "H6-05"):
                self.assertEqual(fpt[h6_id]["status"], FPTStatus.PASS.value, f"{h6_id} details: {fpt[h6_id]}")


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
        # Canonical physical room vs legacy slug fix checks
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

            # Minimal 2-frame FC03 covering 1024..1175 with dynamic 1155/1156 and 1161
            addrs = list(range(1024, 1176))
            with fc03.open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["segment", "time_Asia_Shanghai", *[str(a) for a in addrs]])
                frame1 = [0] * len(addrs)
                frame2 = [0] * len(addrs)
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

            unread_addrs = [item["address"] for item in rep1["fc03_diff"]["unread_dynamic_registers"]]
            self.assertEqual(unread_addrs, [1155, 1156])

            # Also check CLI subprocess output matches identically and leaves source files untouched.
            cli1 = subprocess.run(
                [sys.executable, "-m", "tools.hvac_afdd", "--db", str(db), "--fc03", str(fc03), "--compact"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            self.assertEqual(cli1.stdout.strip(), s1)
            self.assertEqual(hashlib.sha256(fc03.read_bytes()).hexdigest(), fc03_sha_before)
            self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), db_sha_before)

            # Inject +3.0 C bias on 1162 into a second SQLite copy -> end-to-end R410A FAIL.
            biased_rows = [
                (eid, ts, f"{float(st) + 3.0:.1f}" if eid == "sensor.di_ce_bao_he_wen_du_1162" else st, attrs)
                for eid, ts, st, attrs in rows
            ]
            db_bias = tmp_dir / "biased.sqlite"
            _create_mini_recorder_db(db_bias, biased_rows)
            rep_bias = analyze_from_sqlite(db_bias)
            self.assertTrue(rep_bias["residuals"]["r410a_low_active_1162_1163"]["anomaly_detected"])
            self.assertEqual(rep_bias["residuals"]["r410a_low_active_1162_1163"]["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
