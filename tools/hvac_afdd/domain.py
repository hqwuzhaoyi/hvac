"""Canonical domain registry, state machine, and typed data boundaries for HVAC AFDD."""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

SCHEMA_VERSION = "1.0.0"
CST = datetime.timezone(datetime.timedelta(hours=8))

DEFAULT_STUDY_UNDERTEMP_THRESHOLD_C: float = 3.0
SUPPLY_SETPOINT_POLICY: str = "hold_1062_pending_hydraulic_balance"
BASELINE_1049_WORDS: frozenset[int] = frozenset({0x8104, 0x8504, 0xA104, 0xA504})
BASELINE_1050_WORDS: frozenset[int] = frozenset({0, 1, 4, 5, 8, 9, 12, 13, 4100, 4101, 4104, 4105, 4108, 4109})

# Cutover timestamp when the redesigned H6 presence/setback/recovery/lock-fallback logic went live.
H6_CUTOVER_ISO = "2026-12-15T13:24:42+08:00"
H6_CUTOVER_TS = datetime.datetime(2026, 12, 15, 13, 24, 42, tzinfo=CST).timestamp()


def format_cst(ts: float) -> str:
    """Format a POSIX timestamp in explicit +08:00 ISO-8601 notation."""
    return datetime.datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def day_cst(ts: float) -> str:
    """Format a POSIX timestamp as a YYYY-MM-DD calendar date in +08:00."""
    return datetime.datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d")


class ZonePhysicalId(str, Enum):
    """Canonical physical zone identifiers decoupling register groups from legacy slug swaps."""

    BEDROOM_2_1085 = "1085_ciwo"
    LIVING_1095 = "1095_keting"
    STUDY_1105 = "1105_shufang"
    MASTER_1117 = "1117_zhuwo"


class OperatingRegime(str, Enum):
    """Causal HVAC operating regime inside a continuous segment."""

    OFF_AWAY_IDLE = "away_idle"
    HEATING_ACTIVE = "heating_on"
    HEATING_COAST = "heating_coast"
    COOLING_ACTIVE = "cooling_on"
    VENT_OR_DEHUM = "vent_dehum"
    SEGMENT_BREAK = "segment_break"


class PEStatus(str, Enum):
    """Persistence-of-Excitation coverage classification."""

    EXCITED = "EXCITED"
    PARTIAL_EXCITED = "PARTIAL_EXCITED"
    PE_UNEXCITED = "PE_UNEXCITED"


class FPTStatus(str, Enum):
    """Functional Performance Testing outcome."""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    UNTESTED = "UNTESTED"


@dataclass(frozen=True)
class ZoneSpec:
    """Canonical definition of a conditioned room and its bound entities."""

    zone_id: ZonePhysicalId
    physical_room_cn: str
    group_base_addr: int
    temp_entity: str
    diag_temp_entity: str
    rh_entity: str
    dew_entity: str
    setpoint_entity: str
    demand_entity: str
    climate_entity_legacy: str
    radiant_switch_legacy: str
    home_target_c: float
    away_target_c: float
    ref_temp_entities: tuple[str, ...] = ()


# Single source of truth resolving legacy .storage/core.entity_registry slug mismatches:
# 1085 -> 次卧 (legacy ke_ting slug), 1095 -> 客厅 (legacy zhu_wo slug),
# 1105 -> 开放式书房 (legacy ci_wo slug), 1117 -> 主卧 (legacy shu_fang slug).
ZONES: tuple[ZoneSpec, ...] = (
    ZoneSpec(
        zone_id=ZonePhysicalId.BEDROOM_2_1085,
        physical_room_cn="次卧",
        group_base_addr=1085,
        temp_entity="sensor.ke_ting_wen_du",
        diag_temp_entity="sensor.1085_zu_shi_wen_1085",
        rh_entity="sensor.ke_ting_shi_du",
        dew_entity="sensor.ke_ting_lu_dian",
        setpoint_entity="sensor.1085_zu_mu_biao_wen_du_1094",
        demand_entity="sensor.1085_zu_xu_qiu_hou_xuan_1091",
        climate_entity_legacy="climate.ke_ting_heng_wen_qi",
        radiant_switch_legacy="switch.ke_ting_fu_she",
        home_target_c=24.0,
        away_target_c=18.0,
        ref_temp_entities=("sensor.xiaomi_cn_735355168_mp4_temperature_p_3_2",),
    ),
    ZoneSpec(
        zone_id=ZonePhysicalId.LIVING_1095,
        physical_room_cn="客厅",
        group_base_addr=1095,
        temp_entity="sensor.zhu_wo_wen_du",
        diag_temp_entity="sensor.1095_zu_shi_wen_1095",
        rh_entity="sensor.zhu_wo_shi_du",
        dew_entity="sensor.zhu_wo_lu_dian",
        setpoint_entity="sensor.1095_zu_mu_biao_wen_du_1104",
        demand_entity="sensor.1095_zu_xu_qiu_hou_xuan_1100",
        climate_entity_legacy="climate.zhu_wo_heng_wen_qi",
        radiant_switch_legacy="switch.zhu_wo_fu_she",
        home_target_c=25.0,
        away_target_c=18.0,
        ref_temp_entities=(
            "sensor.zhimi_cn_686072867_sa4_temperature_p_3_7",
            "sensor.dmaker_cn_548415327_p28_temperature_p_9_1",
        ),
    ),
    ZoneSpec(
        zone_id=ZonePhysicalId.STUDY_1105,
        physical_room_cn="开放式书房",
        group_base_addr=1105,
        temp_entity="sensor.ci_wo_wen_du",
        diag_temp_entity="sensor.1105_zu_shi_wen_1105",
        rh_entity="sensor.ci_wo_shi_du",
        dew_entity="sensor.ci_wo_lu_dian",
        setpoint_entity="sensor.1105_zu_mu_biao_wen_du_1113",
        demand_entity="sensor.1105_zu_xu_qiu_hou_xuan_1112",
        climate_entity_legacy="climate.ci_wo_heng_wen_qi",
        radiant_switch_legacy="switch.ci_wo_fu_she",
        home_target_c=26.0,
        away_target_c=18.0,
        ref_temp_entities=("sensor.zhimi_cn_591489691_mp4_temperature_p_3_7",),
    ),
    ZoneSpec(
        zone_id=ZonePhysicalId.MASTER_1117,
        physical_room_cn="主卧",
        group_base_addr=1117,
        temp_entity="sensor.shu_fang_wen_du",
        diag_temp_entity="sensor.1117_zu_shi_wen_1117",
        rh_entity="sensor.shu_fang_shi_du",
        dew_entity="sensor.shu_fang_lu_dian",
        setpoint_entity="sensor.1117_zu_mu_biao_wen_du_1115",
        demand_entity="sensor.1117_zu_xu_qiu_hou_xuan_1122",
        climate_entity_legacy="climate.shu_fang_heng_wen_qi",
        radiant_switch_legacy="switch.shu_fang_fu_she",
        home_target_c=25.0,
        away_target_c=18.0,
        ref_temp_entities=("sensor.xiaomi_cn_780517919_va3_temperature_p_3_7",),
    ),
)

ZONES_BY_ID: dict[ZonePhysicalId, ZoneSpec] = {z.zone_id: z for z in ZONES}
ZONES_BY_ADDR: dict[int, ZoneSpec] = {z.group_base_addr: z for z in ZONES}

CORE_ENTITIES: dict[str, str] = {
    "connection": "sensor.hvac_lian_jie_zhuang_tai",
    "outdoor_temp_1027": "sensor.shi_wai_wen_du",
    "outdoor_rh_1028": "sensor.shi_wai_shi_du",
    "proc_air_temp_1029": "sensor.chu_li_ce_kong_qi_wen_du_1029",
    "proc_air_rh_1030": "sensor.chu_li_ce_kong_qi_xiang_dui_shi_du_1030",
    "system_power_1033": "switch.xi_tong_dian_yuan",
    "home_mode_1034": "switch.zai_jia_mo_shi",
    "run_mode_1041": "select.yun_xing_mo_shi",
    "ref_humidity_ratio_1045": "sensor.can_kao_ce_han_shi_liang_1045",
    "proc_humidity_ratio_1046": "sensor.chu_li_ce_han_shi_liang_1046",
    "fan_speed_1047": "number.xin_feng_feng_su",
    "stage_1048": "sensor.ji_cun_qi_1048_dai_he_yan",
    "stage_word_1049": "sensor.xin_feng_ji_zhuang_tai_ma",
    "stage_word_1050": "sensor.jie_duan_zi_1050",
    "supply_water_1057": "sensor.man_bian_wen_du_hou_xuan_1057",
    "return_water_1060": "sensor.man_bian_wen_du_hou_xuan_1060",
    "ambient_cand_1061": "sensor.huan_wen_hou_xuan_1061",
    "heating_setpoint_1062": "number.zhi_re_gong_shui_she_ding_dian",
    "cooling_setpoint_1066": "number.zhi_leng_gong_shui_she_ding_dian",
    "setpoint_mirror_1069": "sensor.she_ding_jing_xiang_hou_xuan_1069",
    "kitchen_radiant_1133": "switch.chu_wei_fu_she",
    "hydronic_1143": "sensor.lian_dong_hou_xuan_yuan_zi_1143",
    "avg_humidity_1152": "sensor.ping_jun_shi_du_hou_xuan_1152",
    "low_sat_temp_1162": "sensor.di_ce_bao_he_wen_du_1162",
    "low_pressure_1163": "sensor.di_ce_biao_ya_1163",
    "high_sat_temp_1164": "sensor.gao_ce_bao_he_wen_du_1164",
    "high_pressure_1165": "sensor.gao_ce_biao_ya_1165",
    "slow_temp_1166": "sensor.man_bian_wen_du_hou_xuan_1166",
    "humidifier_1168": "switch.jia_shi_gong_neng",
    "weather_fallback": "weather.yu_hua_tai",
    "whole_home_presence": "input_boolean.quan_wu_you_ren",
    "apple_home_presence": "input_boolean.applejia_ting_you_ren",
    "dual_away_confirmed": "binary_sensor.kong_diao_shuang_yuan_wu_ren_que_ren",
    "lock_opened_event": "event.loock_cn_1034598629_t1_lock_opened_e_2_1",
}

CHANNEL_WORD_ENTITIES: tuple[str, ...] = tuple(
    f"sensor.tong_dao_yuan_zi_{addr}" for addr in range(1134, 1141)
)

H6_AUTOMATION_ENTITIES: dict[str, str] = {
    "away_setback": "automation.quan_wu_kong_diao_chi_jia_mo_shi_diao_di",
    "home_recovery": "automation.quan_wu_dao_jia_kong_diao_hui_fu",
    "lock_fallback": "automation.quan_wu_men_suo_dao_jia_cun_zai_dou_di",
}

H6_SCRIPT_ENTITIES: dict[str, str] = {
    "away_setback": "script.hvac_apply_away_setback",
    "home_heating": "script.hvac_apply_home_heating",
}

OCCUPANCY_SENSOR_ROOMS: dict[str, str] = {
    "binary_sensor.linp_cn_1009370131_hb01_occupancy_status_p_2_1": "书房",
    "binary_sensor.linp_cn_1009370175_hb01_occupancy_status_p_2_1": "书房",
    "binary_sensor.linp_cn_1084659147_hb01_occupancy_status_p_2_1": "阳台",
    "binary_sensor.linp_cn_blt_3_1kg016elk4k00_es2_occupancy_status_p_2_1078": "主卧",
    "binary_sensor.linp_cn_blt_3_1nrl6p2m84801_es5b_occupancy_status_p_2_1078": "餐桌",
    "binary_sensor.xiaomi_cn_820720333_p1_occupancy_status_p_2_1": "客厅",
    "binary_sensor.xiaomi_cn_blt_3_1hnu2qesck800_03_occupancy_status_p_2_1078": "客卫",
    "binary_sensor.xiaomi_cn_blt_3_1j71id2bccg00_03_occupancy_status_p_2_1078": "浴室",
}

# v2.2.1 Modbus polling ranges from custom_components/hvac_modbus/registers.py
V221_REGISTER_RANGES: tuple[tuple[int, int], ...] = (
    (1024, 30),
    (1062, 10),
    (1085, 40),
    (1133, 2),
    (1161, 10),
)
V221_OPTIONAL_RANGES: tuple[tuple[int, int], ...] = (
    (1057, 1),
    (1060, 2),
    (1135, 6),
    (1143, 1),
    (1152, 1),
)
V221_READ_ADDRESSES: frozenset[int] = frozenset(
    addr
    for start, count in (V221_REGISTER_RANGES + V221_OPTIONAL_RANGES)
    for addr in range(start, start + count)
)

# Register audit lists locked from Wave 1 FC03 diff.
UNREAD_DYNAMIC_AUDIT_REGISTERS: tuple[int, ...] = (1155, 1156)
DISABLED_BY_INTEGRATION_REGISTERS: dict[int, str] = {
    1031: "sensor.zhuang_tai_yuan_ma_1031",
    1051: "sensor.jie_duan_yuan_zhi_1051",
    1052: "sensor.jie_duan_yuan_zhi_1052",
    1161: "sensor.wen_du_hou_xuan_1161",
}

# Scaling (factor, signed) for FC03 raw register decoding (mirrors hvac_modbus registers.py).
REGISTER_SCALING: dict[int, tuple[float, bool]] = {
    1024: (1.0, False),
    1026: (1.0, False),
    1027: (0.1, True),
    1028: (0.1, False),
    1029: (0.1, True),
    1030: (0.1, False),
    1031: (1.0, False),
    1033: (1.0, False),
    1034: (1.0, False),
    1035: (0.1, True),
    1036: (0.1, True),
    1037: (1.0, False),
    1039: (0.1, True),
    1040: (1.0, True),
    1041: (1.0, False),
    1045: (0.01, False),
    1046: (0.01, False),
    1047: (1.0, False),
    1048: (1.0, False),
    1049: (1.0, False),
    1050: (1.0, False),
    1051: (1.0, False),
    1052: (1.0, False),
    1057: (0.1, True),
    1060: (0.1, True),
    1061: (0.1, True),
    1062: (0.1, True),
    1066: (0.1, True),
    1069: (0.1, True),
    1085: (0.1, True),
    1086: (0.1, True),
    1087: (0.1, False),
    1088: (0.1, True),
    1091: (1.0, False),
    1093: (1.0, False),
    1094: (0.5, True),
    1095: (0.1, True),
    1096: (0.1, True),
    1097: (0.1, False),
    1098: (0.1, True),
    1100: (1.0, False),
    1103: (1.0, False),
    1104: (0.5, True),
    1105: (0.1, True),
    1106: (0.1, True),
    1107: (0.1, False),
    1108: (0.1, True),
    1112: (1.0, False),
    1113: (0.5, True),
    1114: (1.0, False),
    1115: (0.5, True),
    1116: (1.0, False),
    1117: (0.1, True),
    1118: (0.1, True),
    1119: (0.1, False),
    1120: (0.1, True),
    1122: (1.0, False),
    1133: (1.0, False),
    **{addr: (1.0, False) for addr in range(1134, 1141)},
    1143: (1.0, False),
    1152: (0.1, False),
    1161: (0.1, True),
    1162: (0.1, True),
    1163: (0.1, False),
    1164: (0.1, True),
    1165: (0.1, False),
    1166: (0.1, True),
    1168: (1.0, False),
}

REGISTER_TO_RECORDER_ENTITY: dict[int, str] = {
    1027: CORE_ENTITIES["outdoor_temp_1027"],
    1028: CORE_ENTITIES["outdoor_rh_1028"],
    1029: CORE_ENTITIES["proc_air_temp_1029"],
    1030: CORE_ENTITIES["proc_air_rh_1030"],
    1045: CORE_ENTITIES["ref_humidity_ratio_1045"],
    1046: CORE_ENTITIES["proc_humidity_ratio_1046"],
    1048: CORE_ENTITIES["stage_1048"],
    1050: CORE_ENTITIES["stage_word_1050"],
    1057: CORE_ENTITIES["supply_water_1057"],
    1060: CORE_ENTITIES["return_water_1060"],
    1061: CORE_ENTITIES["ambient_cand_1061"],
    1085: ZONES_BY_ADDR[1085].temp_entity,
    1095: ZONES_BY_ADDR[1095].temp_entity,
    1105: ZONES_BY_ADDR[1105].temp_entity,
    1117: ZONES_BY_ADDR[1117].temp_entity,
    1152: CORE_ENTITIES["avg_humidity_1152"],
    1162: CORE_ENTITIES["low_sat_temp_1162"],
    1163: CORE_ENTITIES["low_pressure_1163"],
    1164: CORE_ENTITIES["high_sat_temp_1164"],
    1165: CORE_ENTITIES["high_pressure_1165"],
    1166: CORE_ENTITIES["slow_temp_1166"],
}

FC03_DRIFT_AUDIT_ADDRESSES: tuple[int, ...] = (
    1027, 1028, 1029, 1030, 1045, 1046, 1057, 1060, 1061,
    1085, 1095, 1105, 1117, 1152, 1162, 1163, 1164, 1165, 1166,
)

# Additional enabled hvac_modbus entities (observations, air-quality, limits, legacy unpopulated)
# tracked for complete 110-entity PE coverage & internal-exclusion auditing.
HVAC_ADDITIONAL_ENTITIES: tuple[str, ...] = (
    "number.jia_shi_qi_dong_shi_du_qi_dian",
    "sensor.1048_ben_ci_jia_zai_fei_ling_qi_dong_ci_shu",
    "sensor.1048_ben_ci_jia_zai_fei_ling_shi_chang",
    "sensor.1085_zu_liang_xiao_shi_hui_wen_ti_shi",
    "sensor.1085_zu_mu_biao_jian_shi_wen",
    "sensor.1095_zu_liang_xiao_shi_hui_wen_ti_shi",
    "sensor.1095_zu_mu_biao_jian_shi_wen",
    "sensor.1105_zu_liang_xiao_shi_hui_wen_ti_shi",
    "sensor.1105_zu_mu_biao_jian_shi_wen",
    "sensor.1117_zu_liang_xiao_shi_hui_wen_ti_shi",
    "sensor.1117_zu_mu_biao_jian_shi_wen",
    "sensor.ci_wo_mian_ban_fu_she",
    "sensor.ci_wo_mian_ban_wen_du",
    "sensor.ci_wo_she_ji_ji_zhun_wen",
    "sensor.jia_shi_ting_zhi_shang_xian",
    "sensor.ke_ting_mian_ban_fu_she",
    "sensor.ke_ting_mian_ban_wen_du",
    "sensor.ke_ting_she_ji_ji_zhun_wen",
    "sensor.leng_mei_ya_chai_gao_ce_jian_di_ce",
    "sensor.shi_nei_co2",
    "sensor.shi_nei_pm2_5",
    "sensor.shu_fang_mian_ban_fu_she",
    "sensor.shu_fang_mian_ban_wen_du",
    "sensor.shu_fang_she_ji_ji_zhun_wen",
    "sensor.xin_feng_gong_shui_wen_du",
    "sensor.xin_feng_hui_shui_wen_du",
    "sensor.xin_feng_ji_song_feng_kou_shi_du",
    "sensor.xin_feng_ji_ya_suo_ji_dian_liu",
    "sensor.xin_feng_ji_zheng_ji_dian_liu",
    "sensor.xin_feng_ya_suo_ji_pin_lu",
    "sensor.yue_ke_gong_shui_wen_du",
    "sensor.yue_ke_hui_shui_wen_du",
    "sensor.yue_ke_yun_xing_mo_shi_fan_kui",
    "sensor.zhi_leng_song_feng_wen_du_she_ding",
    "sensor.zhi_re_song_feng_wen_du_xia_xian",
    "sensor.zhu_wo_mian_ban_fu_she",
    "sensor.zhu_wo_mian_ban_wen_du",
    "sensor.zhu_wo_she_ji_ji_zhun_wen",
)

# Entities belonging to HVAC internals/automations (excluded from external co-occurrence triggers).
KNOWN_HVAC_INTERNAL_ENTITIES: frozenset[str] = frozenset(
    {
        *CORE_ENTITIES.values(),
        *CHANNEL_WORD_ENTITIES,
        *HVAC_ADDITIONAL_ENTITIES,
        *DISABLED_BY_INTEGRATION_REGISTERS.values(),
        *H6_AUTOMATION_ENTITIES.values(),
        *H6_SCRIPT_ENTITIES.values(),
        *(f for z in ZONES for f in (
            z.temp_entity,
            z.diag_temp_entity,
            z.rh_entity,
            z.dew_entity,
            z.setpoint_entity,
            z.demand_entity,
            z.climate_entity_legacy,
            z.radiant_switch_legacy,
        )),
    }
    - {
        CORE_ENTITIES["weather_fallback"],
        CORE_ENTITIES["whole_home_presence"],
        CORE_ENTITIES["apple_home_presence"],
        CORE_ENTITIES["dual_away_confirmed"],
        CORE_ENTITIES["lock_opened_event"],
    }
)


def all_required_entity_ids() -> tuple[str, ...]:
    """Return sorted unique entity IDs required by the diagnostic engine."""
    eids: set[str] = set(CORE_ENTITIES.values())
    eids.update(CHANNEL_WORD_ENTITIES)
    eids.update(HVAC_ADDITIONAL_ENTITIES)
    eids.update(DISABLED_BY_INTEGRATION_REGISTERS.values())
    eids.update(OCCUPANCY_SENSOR_ROOMS.keys())
    for z in ZONES:
        eids.update((
            z.temp_entity,
            z.diag_temp_entity,
            z.rh_entity,
            z.dew_entity,
            z.setpoint_entity,
            z.demand_entity,
            z.climate_entity_legacy,
            z.radiant_switch_legacy,
        ))
        eids.update(z.ref_temp_entities)
    return tuple(sorted(eids))


@dataclass(frozen=True)
class ContinuousSegment:
    """Contiguous HVAC monitoring interval without HA restarts or >60s telemetry gaps."""

    seg_id: int
    start_ts: float
    end_ts: float
    break_reasons: tuple[str, ...] = ()

    @property
    def duration_min(self) -> float:
        return round((self.end_ts - self.start_ts) / 60.0, 2)


@dataclass(frozen=True)
class StateSample:
    """Typed boundary record from HA Recorder states + parsed attributes."""

    ts: float
    state_text: str | None
    numeric: float | None = None
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HAEvent:
    """Typed boundary record from HA Recorder events + parsed JSON payload."""

    ts: float
    event_type: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FC03Baseline:
    """Read-only parsed 165-frame raw FC03 register baseline."""

    frame_count: int
    addresses: tuple[int, ...]
    raw_series: dict[int, tuple[int, ...]]


@dataclass(frozen=True)
class AcquiredDataset:
    """Complete read-only boundary payload handed to the deterministic engine."""

    source: str
    window_start_ts: float
    window_end_ts: float
    segments: tuple[ContinuousSegment, ...]
    bad_intervals: tuple[tuple[float, float], ...]
    series: dict[str, tuple[StateSample, ...]]
    events: tuple[HAEvent, ...]
    whole_home_transitions: dict[str, tuple[float, ...]]
    hvac_internal_entities: frozenset[str]
    hvac_registry_entities: tuple[dict[str, Any], ...] = ()
    fc03: FC03Baseline | None = None
    whole_home_start_ts: float | None = None


@dataclass
class EngineStateMachine:
    """Causal per-segment HVAC state machine with 1050 bit12 hysteresis latch.

    Must be reset at segment_break boundaries so derivatives and timers never bridge downtime.
    """

    segment_id: int = 0
    regime: OperatingRegime = OperatingRegime.SEGMENT_BREAK
    compressor_on: bool = False
    compressor_on_since_ts: float = 0.0
    bit12_virtual_latch: bool = False
    hydronic_1143: int = 0
    hydronic_step_ts: float | None = None
    _high_temp_since_ts: float | None = None

    def reset_for_segment(
        self,
        segment_id: int,
        initial_bit12: bool = False,
        hydronic_1143: int = 0,
    ) -> None:
        """Reset all causal timers and derivatives at a continuous segment boundary."""
        self.segment_id = segment_id
        self.regime = OperatingRegime.SEGMENT_BREAK
        self.compressor_on = False
        self.compressor_on_since_ts = 0.0
        self.bit12_virtual_latch = initial_bit12
        self.hydronic_1143 = hydronic_1143
        self.hydronic_step_ts = None
        self._high_temp_since_ts = None

    def step(
        self,
        ts: float,
        temp_1029: float | None,
        stage_1048: float | None,
        hydronic_1143: float | None = None,
        run_mode: str | None = None,
        home_mode_on: bool | None = None,
        *,
        entry_temp_c: float = 35.1,
        exit_temp_c: float = 33.0,
        persist_sec: float = 0.0,
        entry_gate_1048: bool = True,
    ) -> OperatingRegime:
        """Advance state machine causally by one sample.

        bit12 hysteresis rule:
          - Entry: T1029 >= entry_temp_c AND (1048 > 0 if entry_gate_1048) sustained >= persist_sec
          - Hold: remains latched during fan coast-down (1048 == 0) while T1029 > exit_temp_c
          - Exit: T1029 <= exit_temp_c (NO exit gate on 1048 > 0)
        """
        if hydronic_1143 is not None:
            new_h = 1 if hydronic_1143 >= 0.5 else 0
            if self.hydronic_1143 == 0 and new_h == 1:
                self.hydronic_step_ts = ts
            self.hydronic_1143 = new_h

        is_comp_on = stage_1048 is not None and stage_1048 > 0.0
        if is_comp_on and not self.compressor_on:
            self.compressor_on_since_ts = ts
        elif not is_comp_on:
            self.compressor_on_since_ts = 0.0
        self.compressor_on = is_comp_on

        if not self.bit12_virtual_latch:
            entry_cond = (
                temp_1029 is not None
                and temp_1029 >= entry_temp_c
                and (not entry_gate_1048 or is_comp_on)
            )
            if entry_cond:
                if persist_sec <= 0.0:
                    self.bit12_virtual_latch = True
                    self._high_temp_since_ts = None
                else:
                    if self._high_temp_since_ts is None:
                        self._high_temp_since_ts = ts
                    if (ts - self._high_temp_since_ts) >= persist_sec:
                        self.bit12_virtual_latch = True
                        self._high_temp_since_ts = None
            else:
                self._high_temp_since_ts = None
        else:
            if temp_1029 is not None and temp_1029 <= exit_temp_c:
                self.bit12_virtual_latch = False
                self._high_temp_since_ts = None

        if run_mode in ("制冷", "1"):
            self.regime = OperatingRegime.COOLING_ACTIVE
        elif run_mode in ("通风", "除湿", "3", "4"):
            self.regime = OperatingRegime.VENT_OR_DEHUM
        elif self.hydronic_1143 == 0 and home_mode_on is False:
            self.regime = OperatingRegime.OFF_AWAY_IDLE
        elif is_comp_on:
            self.regime = OperatingRegime.HEATING_ACTIVE
        elif self.hydronic_1143 == 1:
            self.regime = OperatingRegime.HEATING_COAST
        else:
            self.regime = OperatingRegime.OFF_AWAY_IDLE
        return self.regime
