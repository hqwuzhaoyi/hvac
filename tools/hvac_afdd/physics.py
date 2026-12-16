"""Pure thermodynamic, signal-processing, ODE, and forensic statistics algorithms.

Zero I/O, zero Home Assistant or Modbus framework dependencies, pure Python 3 stdlib.
"""

from __future__ import annotations

import bisect
import math
import statistics
from typing import Iterable, Sequence

from tools.hvac_afdd.domain import EngineStateMachine, PEStatus

# Lemmon (2003) R410A saturation ancillaries (CoolProp reference)
_R410A_TC_K = 344.494
_R410A_PC_BAR = 49.012
_R410A_PL_N = (-7.2818, 2.5093, -3.2695, -2.8022)
_R410A_PL_T = (1.0, 1.8, 2.4, 4.9)
_R410A_PV_N = (-7.4411, 1.9883, -2.4925, -3.2633)
_R410A_PV_T = (1.0, 1.6, 2.4, 5.0)
STD_ATM_KPA = 101.325
STD_ATM_BAR = 1.01325

# ASHRAE HOF Hyland-Wexler saturation water vapor pressure constants (Pa, K)
_ASHRAE_ICE_C = (
    -5674.5359,
    6.3925247,
    -0.009677843,
    6.2215701e-7,
    2.0747825e-9,
    -9.484024e-13,
    4.1635019,
)
_ASHRAE_LIQ_C = (
    -5800.2206,
    1.3914993,
    -0.048640239,
    4.1764768e-5,
    -1.4452093e-8,
    6.5459673,
)


def quantile(sorted_vals: Sequence[float], q: float) -> float | None:
    """Linear-interpolated quantile over an already sorted sequence."""
    n = len(sorted_vals)
    if n == 0:
        return None
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    w = pos - lo
    return float(sorted_vals[lo] * (1.0 - w) + sorted_vals[hi] * w)


def dist_summary(vals: Sequence[float], digits: int = 2) -> dict[str, float | int | None]:
    """Deterministic distribution summary (min/p25/median/p75/p95/max)."""
    if not vals:
        return {"n": 0}
    s = sorted(float(v) for v in vals)
    p25 = quantile(s, 0.25)
    p75 = quantile(s, 0.75)
    p95 = quantile(s, 0.95)
    return {
        "n": len(s),
        "min": round(s[0], digits),
        "p25": round(p25, digits) if p25 is not None else None,
        "median": round(statistics.median(s), digits),
        "p75": round(p75, digits) if p75 is not None else None,
        "p95": round(p95, digits) if p95 is not None else None,
        "max": round(s[-1], digits),
        "iqr": round(p75 - p25, digits) if (p25 is not None and p75 is not None) else None,
    }


def error_summary(signed_errs: Sequence[float], digits: int = 4) -> dict[str, float | int]:
    """Summarize signed and absolute residuals deterministically."""
    if not signed_errs:
        return {"n": 0}
    s_e = sorted(float(e) for e in signed_errs)
    abs_e = sorted(abs(e) for e in s_e)
    n = len(abs_e)
    p95 = quantile(abs_e, 0.95) or 0.0
    return {
        "n": n,
        "signed_median": round(statistics.median(s_e), digits),
        "signed_mean": round(sum(s_e) / n, digits),
        "abs_median": round(statistics.median(abs_e), digits),
        "abs_mae": round(sum(abs_e) / n, digits),
        "abs_p95": round(p95, digits),
        "abs_max": round(abs_e[-1], digits),
    }


def pearson_r(xs: Sequence[float], ys: Sequence[float], min_samples: int = 5) -> float | None:
    """Compute Pearson correlation coefficient with degeneracy guard."""
    n = len(xs)
    if n < min_samples or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = 0.0
    vx = 0.0
    vy = 0.0
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        num += dx * dy
        vx += dx * dx
        vy += dy * dy
    den = math.sqrt(vx * vy)
    if den <= 1e-12:
        return None
    return max(-1.0, min(1.0, num / den))


# ---------------------------------------------------------------------------
# Thermodynamics: Lemmon (2003) R410A + ASHRAE Hyland-Wexler Psychrometrics
# ---------------------------------------------------------------------------

def r410a_psat_abs_bar(temp_c: float, curve: str = "pL") -> float:
    """Compute R410A saturation pressure in bar(abs) using Lemmon (2003) ancillaries."""
    tk = temp_c + 273.15
    if tk >= _R410A_TC_K:
        return _R410A_PC_BAR
    theta = max(0.0, 1.0 - tk / _R410A_TC_K)
    tau_r = _R410A_TC_K / tk

    def _eval(n_arr: tuple[float, ...], t_arr: tuple[float, ...]) -> float:
        s = sum(n * (theta ** t) for n, t in zip(n_arr, t_arr))
        return _R410A_PC_BAR * math.exp(tau_r * s)

    if curve == "pL":
        return _eval(_R410A_PL_N, _R410A_PL_T)
    if curve == "pV":
        return _eval(_R410A_PV_N, _R410A_PV_T)
    if curve == "mid":
        return 0.5 * (_eval(_R410A_PL_N, _R410A_PL_T) + _eval(_R410A_PV_N, _R410A_PV_T))
    raise ValueError(f"Unsupported R410A curve selector: {curve!r}")


def r410a_psat_gauge_bar(
    temp_c: float,
    p_atm_bar: float = STD_ATM_BAR,
    curve: str = "pL",
) -> float:
    """Compute R410A saturation gauge pressure in bar(g)."""
    return r410a_psat_abs_bar(temp_c, curve=curve) - p_atm_bar


def r410a_quantization_floor_bar() -> dict[str, float]:
    """Theoretical half-LSB quantization error floor for 0.1 bar / 0.1°C registers."""
    dpdt_low = r410a_psat_abs_bar(-3.5, "pL") - r410a_psat_abs_bar(-4.5, "pL")
    dpdt_high = r410a_psat_abs_bar(40.5, "pL") - r410a_psat_abs_bar(39.5, "pL")
    return {
        "pressure_half_lsb": 0.05,
        "temp_half_lsb_C": 0.05,
        "dpdt_at_neg4C_bar_per_C": round(dpdt_low, 4),
        "dpdt_at_40C_bar_per_C": round(dpdt_high, 4),
        "combined_max_quant_error_low_bar": round(0.05 + 0.05 * dpdt_low, 4),
        "combined_max_quant_error_high_bar": round(0.05 + 0.05 * dpdt_high, 4),
    }


def evaluate_r410a_residuals(
    pairs: Sequence[tuple[float, float]],
    *,
    p_atm_bar: float = STD_ATM_BAR,
    curve: str = "pL",
    anomaly_p95_threshold_bar: float = 0.1,
) -> dict[str, float | int | bool | str]:
    """Evaluate gauge pressure residuals (P_meas - P_sat_gauge) over (T_sat, P_gauge) pairs."""
    if not pairs:
        return {
            "n": 0,
            "threshold_bar": anomaly_p95_threshold_bar,
            "anomaly_detected": False,
            "status": "UNTESTED",
        }
    errs = [p_g - r410a_psat_gauge_bar(t_sat, p_atm_bar=p_atm_bar, curve=curve) for t_sat, p_g in pairs]
    summary = error_summary(errs, digits=4)
    abs_p95 = float(summary["abs_p95"])
    anomaly = abs_p95 > anomaly_p95_threshold_bar
    return {
        **summary,
        "threshold_bar": anomaly_p95_threshold_bar,
        "anomaly_detected": anomaly,
        "status": "FAIL" if anomaly else "PASS",
    }


def ashrae_pws_kpa(temp_c: float, allow_ice: bool = True) -> float:
    """ASHRAE Hyland-Wexler saturation water vapor pressure in kPa."""
    tk = temp_c + 273.15
    if allow_ice and temp_c < 0.0:
        c1, c2, c3, c4, c5, c6, c7 = _ASHRAE_ICE_C
        ln_p = (
            c1 / tk
            + c2
            + c3 * tk
            + c4 * tk * tk
            + c5 * (tk ** 3)
            + c6 * (tk ** 4)
            + c7 * math.log(tk)
        )
    else:
        c8, c9, c10, c11, c12, c13 = _ASHRAE_LIQ_C
        ln_p = (
            c8 / tk
            + c9
            + c10 * tk
            + c11 * tk * tk
            + c12 * (tk ** 3)
            + c13 * math.log(tk)
        )
    return math.exp(ln_p) / 1000.0


def _dln_pws_dt(temp_c: float, allow_ice: bool = True) -> float:
    tk = temp_c + 273.15
    if allow_ice and temp_c < 0.0:
        c1, _, c3, c4, c5, c6, c7 = _ASHRAE_ICE_C
        return -c1 / (tk * tk) + c3 + 2.0 * c4 * tk + 3.0 * c5 * tk * tk + 4.0 * c6 * (tk ** 3) + c7 / tk
    c8, _, c10, c11, c12, c13 = _ASHRAE_LIQ_C
    return -c8 / (tk * tk) + c10 + 2.0 * c11 * tk + 3.0 * c12 * tk * tk + c13 / tk


_VALID_RH_BASES = ("ashrae_ice_below_zero", "wmo_liquid")


def humidity_ratio_g_kg(
    temp_c: float,
    rh_pct: float,
    p_atm_kpa: float = STD_ATM_KPA,
    *,
    rh_basis: str = "ashrae_ice_below_zero",
) -> float | None:
    """Compute humidity ratio W (g water / kg dry air) at standard or specified pressure."""
    if rh_basis not in _VALID_RH_BASES:
        raise ValueError(f"Unsupported rh_basis: {rh_basis!r}")
    if rh_pct < 0.0:
        return None
    allow_ice = rh_basis == "ashrae_ice_below_zero"
    pw = max(1e-7, (rh_pct / 100.0) * ashrae_pws_kpa(temp_c, allow_ice=allow_ice))
    if pw >= p_atm_kpa - 0.1:
        return None
    return 621.945 * pw / (p_atm_kpa - pw)


def dew_point_c(
    temp_c: float,
    rh_pct: float,
    *,
    over_ice_below_zero: bool = True,
    rh_basis: str = "ashrae_ice_below_zero",
) -> float | None:
    """Invert ASHRAE Hyland-Wexler via safeguarded Newton-Raphson (<0.01°C precision).

    Defaults to ASHRAE Handbook Fundamentals Ch. 1 §5 convention (frost point over ice
    for saturation temperatures < 0°C, liquid water for >= 0°C, and ice-based RH below 0°C).
    """
    if rh_basis not in _VALID_RH_BASES:
        raise ValueError(f"Unsupported rh_basis: {rh_basis!r}")
    if rh_pct <= 0.1:
        return None
    input_allow_ice = rh_basis == "ashrae_ice_below_zero"
    pw_kpa = (rh_pct / 100.0) * ashrae_pws_kpa(temp_c, allow_ice=input_allow_ice)
    target_ln_p = math.log(pw_kpa * 1000.0)

    def _residual(t: float) -> float:
        return math.log(ashrae_pws_kpa(t, allow_ice=over_ice_below_zero) * 1000.0) - target_ln_p

    lo, hi = -100.0, 120.0
    while _residual(lo) > 0.0 and lo > -200.0:
        lo -= 50.0
    while _residual(hi) < 0.0 and hi < 250.0:
        hi += 50.0

    denom = 243.04 + temp_c
    if abs(denom) > 1e-6:
        gamma = math.log(rh_pct / 100.0) + (17.625 * temp_c) / denom
        td = (243.04 * gamma) / (17.625 - gamma) if abs(17.625 - gamma) > 1e-6 else 0.5 * (lo + hi)
    else:
        td = 0.5 * (lo + hi)
    if not (lo < td < hi):
        td = 0.5 * (lo + hi)

    for _ in range(60):
        val = _residual(td)
        if abs(val) < 1e-11 or (hi - lo) < 1e-9:
            break
        if val < 0.0:
            lo = td
        else:
            hi = td
        deriv = _dln_pws_dt(td, allow_ice=over_ice_below_zero)
        cand = td - val / deriv if abs(deriv) > 1e-12 else 0.5 * (lo + hi)
        td = cand if lo < cand < hi else 0.5 * (lo + hi)
    return td


def supercooled_dew_point_c(temp_c: float, rh_pct: float) -> float | None:
    """Explicit liquid-water supercooled dew point below 0°C (WMO liquid RH basis)."""
    return dew_point_c(temp_c, rh_pct, over_ice_below_zero=False, rh_basis="wmo_liquid")


def summer_condensation_margin(
    temp_c: float,
    rh_pct: float,
    supply_water_c: float = 15.0,
) -> dict[str, float | str | None]:
    """Compute summer radiant anti-condensation margin relative to supply water temperature."""
    td = dew_point_c(temp_c, rh_pct)
    if td is None:
        return {
            "room_temp_C": round(temp_c, 2),
            "rh_pct": round(rh_pct, 1),
            "dew_point_C": None,
            "margin_C": None,
            "status": "UNTESTED",
        }
    margin = supply_water_c - td
    if margin >= 2.0:
        status = "SAFE"
    elif margin >= 0.0:
        status = "WARN_BUFFER"
    else:
        status = "CONDENSATION_RISK"
    return {
        "room_temp_C": round(temp_c, 2),
        "rh_pct": round(rh_pct, 1),
        "dew_point_C": round(td, 2),
        "margin_C": round(margin, 2),
        "status": status,
    }


def summer_condensation_matrix(supply_water_c: float = 15.0) -> list[dict[str, float | str | None]]:
    """Standard summer 15.0°C supply-water risk matrix across indoor temp/RH operating points."""
    rows: list[dict[str, float | str | None]] = []
    for t_air in (24.0, 25.0, 26.0, 27.0):
        for rh in (45.0, 50.0, 55.0, 60.0, 65.0, 70.0):
            row = summer_condensation_margin(t_air, rh, supply_water_c=supply_water_c)
            row["margin_15C_minus_dp_C"] = row.pop("margin_C")
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Causal Per-Segment ZOH Resampling, Prewhitened CCF & Post-Mixing FOPDT
# ---------------------------------------------------------------------------

def causal_lookup(
    ts_arr: Sequence[float],
    val_arr: Sequence[float | None],
    min_ts: float,
    t: float,
) -> float | None:
    """Strictly causal zero-order hold lookup at timestamp t bounded by min_ts."""
    i = bisect.bisect_right(ts_arr, t) - 1
    while i >= 0 and ts_arr[i] >= min_ts:
        if val_arr[i] is not None:
            return val_arr[i]
        i -= 1
    return None


def zoh_resample_segment(
    pts: Sequence[tuple[float, float | None]],
    seg_start: float,
    seg_end: float,
    dt: float,
    *,
    initial_lookback_sec: float | None = 0.0,
) -> tuple[list[float], list[float | None]]:
    """Causal zero-order hold resampling on grid dt inside [seg_start, seg_end].

    Never bridges across downtime gaps when initial_lookback_sec >= 0.
    For slow COV-only discrete signals (e.g., 1143/1034), initial_lookback_sec=None
    carries the latest valid pre-segment state causally.
    """
    grid_start = math.ceil(seg_start / dt) * dt
    grid_end = math.floor(seg_end / dt) * dt
    times: list[float] = []
    vals: list[float | None] = []
    idx = 0
    n = len(pts)
    cur_val: float | None = None

    while idx < n and pts[idx][0] < seg_start:
        ts_p, v_p = pts[idx]
        if initial_lookback_sec is None or ts_p >= (seg_start - initial_lookback_sec):
            cur_val = v_p
        idx += 1

    t = grid_start
    while t <= grid_end + 1e-6:
        while idx < n and pts[idx][0] <= t:
            cur_val = pts[idx][1]
            idx += 1
        times.append(t)
        vals.append(cur_val)
        t += dt
    return times, vals


def build_grid_segments(
    segments: Sequence[tuple[float, float]],
    raw_series: dict[str, Sequence[tuple[float, float | None]]],
    dt: float,
    *,
    initial_lookback_sec: float | None = 0.0,
    unbounded_keys: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    """Resample multi-channel series per continuous segment and derive dp & 1048_bin."""
    grid_segs: list[dict[str, object]] = []
    for seg_idx, (s0, s1) in enumerate(segments, start=1):
        cols: dict[str, list[float | None]] = {}
        times: list[float] = []
        for k, pts in raw_series.items():
            lb = None if k in unbounded_keys else initial_lookback_sec
            t_arr, v_arr = zoh_resample_segment(pts, s0, s1, dt, initial_lookback_sec=lb)
            if not times:
                times = t_arr
            cols[k] = v_arr
        if "1165" in cols and "1163" in cols:
            cols["dp"] = [
                round(v65 - v63, 2) if (v65 is not None and v63 is not None) else None
                for v65, v63 in zip(cols["1165"], cols["1163"])
            ]
        if "1048" in cols:
            cols["1048_bin"] = [
                (1.0 if v48 > 0.0 else 0.0) if v48 is not None else None
                for v48 in cols["1048"]
            ]
        grid_segs.append({"seg_idx": seg_idx, "start_ts": s0, "end_ts": s1, "times": times, "cols": cols})
    return grid_segs


def pooled_ccf(
    grid_segs: Sequence[dict[str, object]],
    x_key: str,
    y_key: str,
    dt: float,
    max_lag_sec: int,
    *,
    diff: bool = False,
) -> dict[str, float | int | None]:
    """Compute segment-aware pooled CCF (raw or first-differenced) across lags."""
    max_k = int(round(max_lag_sec / dt))
    results: list[tuple[float, float, int]] = []
    for k in range(-max_k, max_k + 1):
        xs: list[float] = []
        ys: list[float] = []
        for gs in grid_segs:
            cols = gs["cols"]  # type: ignore[assignment]
            x_raw: list[float | None] = cols[x_key]
            y_raw: list[float | None] = cols[y_key]
            n = len(x_raw)
            if diff:
                start_i = 1 + max(0, -k)
                end_i = n - max(0, k)
                for i in range(start_i, end_i):
                    j = i + k
                    x1, x0 = x_raw[i], x_raw[i - 1]
                    y1, y0 = y_raw[j], y_raw[j - 1]
                    if x1 is not None and x0 is not None and y1 is not None and y0 is not None:
                        xs.append(x1 - x0)
                        ys.append(y1 - y0)
            else:
                start_i = max(0, -k)
                end_i = n - max(0, k)
                for i in range(start_i, end_i):
                    j = i + k
                    xv, yv = x_raw[i], y_raw[j]
                    if xv is not None and yv is not None:
                        xs.append(xv)
                        ys.append(yv)
        r = pearson_r(xs, ys)
        if r is not None:
            results.append((round(k * dt, 3), r, len(xs)))
    if not results:
        return {"best_lag_sec": None, "best_r": None, "max_abs_r": None, "n_samples": 0}
    best_signed = max(results, key=lambda z: z[1])
    best_abs = max(results, key=lambda z: abs(z[1]))
    r0 = next((z[1] for z in results if z[0] == 0.0), None)
    return {
        "best_lag_sec": best_signed[0],
        "best_r": round(best_signed[1], 4),
        "r_at_lag0": round(r0, 4) if r0 is not None else None,
        "max_abs_lag_sec": best_abs[0],
        "max_abs_r": round(abs(best_abs[1]), 4),
        "max_abs_r_signed": round(best_abs[1], 4),
        "n_samples": best_signed[2],
    }


def detect_compressor_cycles(
    grid_segs: Sequence[dict[str, object]],
    dt: float,
    *,
    stage_bin_key: str = "1048_bin",
    min_dur_sec: float = 60.0,
) -> list[tuple[int, int, int, float, float, float]]:
    """Detect compressor cycles (0 -> >0 -> 0) inside continuous grid segments."""
    pre_steps = int(round(180.0 / dt))
    post_steps = int(round(240.0 / dt))
    cycles: list[tuple[int, int, int, float, float, float]] = []
    for gs_idx, gs in enumerate(grid_segs):
        cols = gs["cols"]  # type: ignore[assignment]
        times: list[float] = gs["times"]  # type: ignore[assignment]
        b: list[float | None] = cols[stage_bin_key]
        n = len(b)
        i = 1
        while i < n:
            if b[i] == 1.0 and b[i - 1] == 0.0:
                start_i = i
                while i < n and b[i] == 1.0:
                    i += 1
                if i < n and b[i] == 0.0:
                    stop_i = i
                    dur_s = (stop_i - start_i) * dt
                    if dur_s >= min_dur_sec:
                        w0 = max(1, start_i - pre_steps)
                        w1 = min(n, stop_i + post_steps)
                        cycles.append((gs_idx, w0, w1, times[start_i], times[stop_i], dur_s))
            else:
                i += 1
    for idx in range(1, len(cycles)):
        prev = cycles[idx - 1]
        curr = cycles[idx]
        if prev[0] == curr[0] and prev[2] > curr[1]:
            mid = (prev[2] + curr[1]) // 2
            cycles[idx - 1] = (prev[0], prev[1], mid, prev[3], prev[4], prev[5])
            cycles[idx] = (curr[0], mid, curr[2], curr[3], curr[4], curr[5])
    return cycles


def detect_hydronic_cycles(
    grid_segs: Sequence[dict[str, object]],
    dt: float,
    *,
    supply_key: str = "1057",
) -> list[tuple[int, int, int, float, float, float]]:
    """Detect hydronic thermal swing cycles between local supply troughs."""
    cycles: list[tuple[int, int, int, float, float, float]] = []
    min_gap_steps = int(round(20.0 * 60.0 / dt))
    half_win = int(round(4.0 * 60.0 / dt))
    rad = int(round(8.0 * 60.0 / dt))
    for gs_idx, gs in enumerate(grid_segs):
        cols = gs["cols"]  # type: ignore[assignment]
        times: list[float] = gs["times"]  # type: ignore[assignment]
        v57: list[float | None] = cols[supply_key]
        n = len(v57)
        valid_count = sum(1 for v in v57 if v is not None)
        if valid_count < min_gap_steps * 2:
            continue
        sm: list[float | None] = [None] * n
        for i in range(n):
            if v57[i] is None:
                continue
            vals = [v57[j] for j in range(max(0, i - half_win), min(n, i + half_win + 1)) if v57[j] is not None]
            if vals:
                sm[i] = sum(vals) / len(vals)
        troughs: list[int] = []
        for i in range(rad, n - rad):
            s_i = sm[i]
            if s_i is None:
                continue
            local = [sm[j] for j in range(i - rad, i + rad + 1) if sm[j] is not None]
            if len(local) < rad:
                continue
            if s_i == min(local) and (max(local) - s_i) >= 0.6:
                if not troughs or (i - troughs[-1]) >= min_gap_steps:
                    troughs.append(i)
                elif s_i < (sm[troughs[-1]] or s_i):
                    troughs[-1] = i
        for k in range(len(troughs) - 1):
            a, b = troughs[k], troughs[k + 1]
            sub = [v57[j] for j in range(a, b) if v57[j] is not None]
            if sub and max(sub) > 25.0 and (max(sub) - min(sub)) >= 1.5:
                cycles.append((gs_idx, max(1, a), b, times[a], times[b], (b - a) * dt))
    return cycles


def per_cycle_prewhitened_ccf(
    grid_segs: Sequence[dict[str, object]],
    cycles: Sequence[tuple[int, int, int, float, float, float]],
    x_key: str,
    y_key: str,
    dt: float,
    *,
    max_lag_sec: int = 300,
    is_neg_control: bool = False,
) -> dict[str, object]:
    """Estimate lag distribution via per-cycle first-difference prewhitened CCF."""
    max_k = int(round(max_lag_sec / dt))
    lags_signed: list[float] = []
    r_signed: list[float] = []
    lags_abs: list[float] = []
    r_abs: list[float] = []
    r_lag0: list[float] = []
    skipped = 0

    for gs_idx, w0, w1, _, _, _ in cycles:
        cols = grid_segs[gs_idx]["cols"]  # type: ignore[assignment]
        x_raw: list[float | None] = cols[x_key]
        y_raw: list[float | None] = cols[y_key]
        dx: list[float | None] = [None] * (w1 - w0)
        dy: list[float | None] = [None] * (w1 - w0)
        for idx, i in enumerate(range(w0, w1)):
            if x_raw[i] is not None and x_raw[i - 1] is not None:
                dx[idx] = x_raw[i] - x_raw[i - 1]
            if y_raw[i] is not None and y_raw[i - 1] is not None:
                dy[idx] = y_raw[i] - y_raw[i - 1]
        dx_valid = [v for v in dx if v is not None]
        dy_valid = [v for v in dy if v is not None]
        if len(dx_valid) < 8 or len(dy_valid) < 8:
            skipped += 1
            continue
        if max(abs(v) for v in dx_valid) == 0.0 or max(abs(v) for v in dy_valid) == 0.0:
            skipped += 1
            continue

        m = len(dx)
        lag_rs: list[tuple[float, float]] = []
        for k in range(-max_k, max_k + 1):
            xs: list[float] = []
            ys: list[float] = []
            for idx in range(max(0, -k), min(m, m - k)):
                j = idx + k
                dxv, dyv = dx[idx], dy[j]
                if dxv is not None and dyv is not None:
                    xs.append(dxv)
                    ys.append(dyv)
            r = pearson_r(xs, ys)
            if r is not None:
                lag_rs.append((round(k * dt, 3), r))
        if not lag_rs:
            skipped += 1
            continue

        b_pos = max(lag_rs, key=lambda z: (z[1], -abs(z[0])))
        b_abs = max(lag_rs, key=lambda z: (abs(z[1]), -abs(z[0])))
        r0 = next((z[1] for z in lag_rs if z[0] == 0.0), None)
        lags_signed.append(b_pos[0])
        r_signed.append(b_pos[1])
        lags_abs.append(b_abs[0])
        r_abs.append(abs(b_abs[1]))
        if r0 is not None:
            r_lag0.append(r0)

    res: dict[str, object] = {
        "total_cycles": len(cycles),
        "valid_cycles": len(lags_signed),
        "skipped_flat_or_short": skipped,
        "lag_sec": dist_summary(lags_signed, digits=1),
        "peak_r": dist_summary(r_signed, digits=4),
        "frac_r_ge_0_3": round(sum(1 for r in r_signed if r >= 0.3) / len(r_signed), 4) if r_signed else None,
        "frac_lag_nonneg": round(sum(1 for l in lags_signed if l >= 0.0) / len(lags_signed), 4) if lags_signed else None,
        "r_at_lag0": dist_summary(r_lag0, digits=4),
    }
    if is_neg_control:
        res["neg_ctrl_max_abs_r"] = dist_summary(r_abs, digits=4)
        res["neg_ctrl_abs_lag_sec"] = dist_summary(lags_abs, digits=1)
    return res


def _solve_2x2_kc(
    basis_rows: Sequence[tuple[float, float, float]],
    k_bounds: tuple[float, float] = (0.5, 1.2),
    c_bounds: tuple[float, float] = (-6.0, 6.0),
) -> tuple[float, float]:
    """Closed-form OLS solve for y_obs ~ K * f_u + c * f_1 + y0_term."""
    s11 = sum(bu * bu for bu, _, _ in basis_rows)
    s22 = sum(bc * bc for _, bc, _ in basis_rows)
    s12 = sum(bu * bc for bu, bc, _ in basis_rows)
    sy1 = sum(bu * rhs for bu, _, rhs in basis_rows)
    sy2 = sum(bc * rhs for _, bc, rhs in basis_rows)
    det = s11 * s22 - s12 * s12
    if abs(det) <= 1e-12:
        k = max(k_bounds[0], min(k_bounds[1], sy1 / s11 if s11 > 1e-12 else 0.89))
        return k, 0.0
    k = (sy1 * s22 - sy2 * s12) / det
    c = (s11 * sy2 - s12 * sy1) / det
    k = max(k_bounds[0], min(k_bounds[1], k))
    c = max(c_bounds[0], min(c_bounds[1], c))
    return k, c


def _eval_fopdt_windows(
    windows: Sequence[tuple[Sequence[float], Sequence[float]]],
    theta_sec: int,
    tau_sec: int,
    dt: float,
    *,
    fixed_kc: tuple[float, float] | None = None,
) -> tuple[float, float, float, float]:
    """Simulate Euler-discrete FOPDT across post-mixing windows and return (rmse, r2, K, c)."""
    d_steps = int(round(theta_sec / dt))
    alpha = min(1.0, dt / float(tau_sec))
    basis_rows: list[tuple[float, float, float]] = []
    if fixed_kc is None:
        for u_arr, y_arr in windows:
            bu = 0.0
            bc = 0.0
            b0 = y_arr[0]
            basis_rows.append((bu, bc, y_arr[0] - b0))
            for k in range(1, len(y_arr)):
                u_in = u_arr[max(0, k - d_steps)]
                bu = bu + alpha * (u_in - bu)
                bc = bc + alpha * (1.0 - bc)
                b0 = b0 + alpha * (0.0 - b0)
                basis_rows.append((bu, bc, y_arr[k] - b0))
        k_val, c_val = _solve_2x2_kc(basis_rows)
    else:
        k_val, c_val = fixed_kc

    y_all = [y for _, y_arr in windows for y in y_arr]
    mean_y = sum(y_all) / len(y_all)
    sq_err = 0.0
    ss_tot = 0.0
    tot_n = 0
    for u_arr, y_arr in windows:
        y_sim = y_arr[0]
        for k in range(len(y_arr)):
            u_in = u_arr[max(0, k - d_steps)]
            if k > 0:
                y_sim = y_sim + alpha * (k_val * u_in + c_val - y_sim)
            err = y_arr[k] - y_sim
            sq_err += err * err
            ss_tot += (y_arr[k] - mean_y) ** 2
            tot_n += 1
    rmse = math.sqrt(sq_err / tot_n) if tot_n > 0 else 999.0
    r2 = 1.0 - (sq_err / ss_tot) if ss_tot > 1e-12 else 0.0
    return rmse, r2, k_val, c_val


def fit_fopdt_post_mixing(
    windows: Sequence[tuple[Sequence[float], Sequence[float]]],
    dt: float = 10.0,
) -> dict[str, float | int]:
    """Fit post-mixing FOPDT (K, tau, theta, offset_c, rmse) on 1143 0->1 step windows."""
    valid_wins = [(u, y) for u, y in windows if len(u) == len(y) and len(y) >= 10]
    if not valid_wins:
        return {"n_windows": 0}
    best: tuple[float, float, int, int, float, float] | None = None
    for theta in range(0, 121, 10):
        for tau in range(40, 601, 20):
            rmse, r2, k_val, c_val = _eval_fopdt_windows(valid_wins, theta, tau, dt)
            if best is None or rmse < best[0]:
                best = (rmse, r2, theta, tau, k_val, c_val)
    assert best is not None
    _, _, th0, ta0, _, _ = best
    for theta in range(max(0, th0 - 20), th0 + 21, 10):
        for tau in range(max(20, ta0 - 30), ta0 + 31, 5):
            rmse, r2, k_val, c_val = _eval_fopdt_windows(valid_wins, theta, tau, dt)
            if rmse < best[0]:
                best = (rmse, r2, theta, tau, k_val, c_val)
    rmse, r2, theta, tau, k_val, c_val = best
    return {
        "n_windows": len(valid_wins),
        "theta_sec": int(theta),
        "tau_sec": int(tau),
        "K_gain": round(k_val, 4),
        "offset_c": round(c_val, 3),
        "half_rise_lag_sec": round(theta + tau * math.log(2.0), 1),
        "rmse_C": round(rmse, 4),
        "r2": round(r2, 5),
    }


def eval_fopdt_holdout(
    u_arr: Sequence[float],
    y_arr: Sequence[float],
    theta_sec: int,
    tau_sec: int,
    k_gain: float,
    offset_c: float,
    dt: float = 10.0,
) -> dict[str, float]:
    """Evaluate fitted FOPDT parameters out-of-sample on a holdout step window."""
    rmse, r2, _, _ = _eval_fopdt_windows(
        [(u_arr, y_arr)],
        theta_sec,
        tau_sec,
        dt,
        fixed_kc=(k_gain, offset_c),
    )
    return {"rmse_C": round(rmse, 4), "r2": round(r2, 5)}


# ---------------------------------------------------------------------------
# 2-Parameter Zone Thermal Balance RC Model (Trajectory-ODE)
# ---------------------------------------------------------------------------

def zoh_interval_mean(
    pts_ts: Sequence[float],
    pts_val: Sequence[float],
    t0: float,
    t1: float,
) -> float | None:
    """Exact time-weighted zero-order-hold integral mean over [t0, t1]."""
    if not pts_ts:
        return None
    if t1 <= t0:
        i = bisect.bisect_right(pts_ts, t0) - 1
        return pts_val[i] if i >= 0 else None
    i = bisect.bisect_right(pts_ts, t0) - 1
    if i < 0:
        return None
    cur_t = t0
    cur_v = pts_val[i]
    acc = 0.0
    j = i + 1
    while j < len(pts_ts) and pts_ts[j] < t1:
        nxt_t = pts_ts[j]
        acc += cur_v * (nxt_t - cur_t)
        cur_t = nxt_t
        cur_v = pts_val[j]
        j += 1
    acc += cur_v * (t1 - cur_t)
    return acc / (t1 - t0)


def build_thermal_intervals(
    tz_pts: Sequence[tuple[float, float]],
    t57_pts: Sequence[tuple[float, float]],
    tout_pts: Sequence[tuple[float, float]],
    tgt_pts: Sequence[tuple[float, float]],
    win_start: float,
    win_end: float,
    *,
    drop_masks: Sequence[tuple[float, float]] = (),
    dt_sec: float = 600.0,
) -> list[dict[str, float]]:
    """Construct clean dt_sec integration intervals inside [win_start, win_end]."""
    tz_ts = [p[0] for p in tz_pts]
    tz_v = [p[1] for p in tz_pts]
    t57_ts = [p[0] for p in t57_pts]
    t57_v = [p[1] for p in t57_pts]
    tout_ts = [p[0] for p in tout_pts]
    tout_v = [p[1] for p in tout_pts]
    tgt_ts = [p[0] for p in tgt_pts]
    tgt_v = [p[1] for p in tgt_pts]

    rows: list[dict[str, float]] = []
    t = win_start
    dt_h = dt_sec / 3600.0
    while t + dt_sec <= win_end + 1e-6:
        t_next = t + dt_sec
        masked = any(not (t_next <= ma or t >= mb) for ma, mb in drop_masks)
        if not masked:
            i0 = bisect.bisect_right(tz_ts, t) - 1
            i1 = bisect.bisect_right(tz_ts, t_next) - 1
            it = bisect.bisect_right(tgt_ts, t) - 1
            tz0 = tz_v[i0] if i0 >= 0 else None
            tz1 = tz_v[i1] if i1 >= 0 else None
            tgt = tgt_v[it] if it >= 0 else None
            t57_m = zoh_interval_mean(t57_ts, t57_v, t, t_next)
            tout_m = zoh_interval_mean(tout_ts, tout_v, t, t_next)
            if None not in (tz0, tz1, t57_m, tout_m):
                assert tz0 is not None and tz1 is not None
                assert t57_m is not None and tout_m is not None
                rows.append({
                    "t0": t,
                    "t1": t_next,
                    "tz0": tz0,
                    "tz1": tz1,
                    "tgt": tgt if tgt is not None else 25.0,
                    "t57": t57_m,
                    "tout": tout_m,
                    "dt_h": dt_h,
                })
        t = t_next
    return rows


def _eval_rc_trajectory_rmse(
    iv_lists: Sequence[Sequence[dict[str, float]]],
    a: float,
    b: float,
) -> float:
    sq = 0.0
    n = 0
    k_tot = a + b
    for ivs in iv_lists:
        if not ivs:
            continue
        sim_t = ivs[0]["tz0"]
        for idx, iv in enumerate(ivs):
            if idx > 0 and abs(iv["t0"] - ivs[idx - 1]["t1"]) > 1.0:
                sim_t = iv["tz0"]
            if k_tot > 1e-9:
                t_eq = (a * iv["t57"] + b * iv["tout"]) / k_tot
                sim_t = t_eq + (sim_t - t_eq) * math.exp(-k_tot * iv["dt_h"])
            err = sim_t - iv["tz1"]
            sq += err * err
            n += 1
    return math.sqrt(sq / n) if n > 0 else 999.0


def fit_rc_trajectory_ode(
    iv_lists: Sequence[Sequence[dict[str, float]]],
) -> dict[str, float | int | str | None]:
    """Fit 2-param thermal balance RC model dT/dt = a*(T57 - T) - b*(T - Tout) via Trajectory-ODE."""
    non_empty = [ivs for ivs in iv_lists if ivs]
    n_iv = sum(len(ivs) for ivs in non_empty)
    if n_iv == 0:
        return {
            "status": PEStatus.PE_UNEXCITED.value,
            "a_h_inv": None,
            "b_h_inv": None,
            "eta": None,
            "t_eq_at_36_2_C": None,
            "train_traj_rmse_C": None,
            "n_intervals": 0,
        }
    a_grid = [round(i * 0.002, 4) for i in range(0, 26)] + [round(0.05 + i * 0.01, 4) for i in range(1, 31)]
    b_grid = [round(i * 0.002, 4) for i in range(0, 26)] + [round(0.05 + i * 0.01, 4) for i in range(1, 21)]
    best: tuple[float, float, float] | None = None
    for a in a_grid:
        for b in b_grid:
            rmse = _eval_rc_trajectory_rmse(non_empty, a, b)
            if best is None or rmse < best[0]:
                best = (rmse, a, b)
    assert best is not None
    _, a0, b0 = best
    for da in range(-10, 11):
        a = round(max(0.0, a0 + da * 0.001), 4)
        for db in range(-10, 11):
            b = round(max(0.0, b0 + db * 0.001), 4)
            rmse = _eval_rc_trajectory_rmse(non_empty, a, b)
            if rmse < best[0]:
                best = (rmse, a, b)
    rmse, a, b = best
    k_tot = a + b
    eta = (a / k_tot) if k_tot > 0.0 else 0.0
    t_eq = ((a * 36.0 + b * 2.0) / k_tot) if k_tot > 0.0 else None
    return {
        "status": PEStatus.EXCITED.value,
        "a_h_inv": round(a, 4),
        "b_h_inv": round(b, 4),
        "eta": round(eta, 4),
        "t_eq_at_36_2_C": round(t_eq, 2) if t_eq is not None else None,
        "train_traj_rmse_C": round(rmse, 4),
        "n_intervals": n_iv,
    }


def simulate_rc_trajectory(
    intervals: Sequence[dict[str, float]],
    a: float,
    b: float,
) -> dict[str, float | int | None]:
    """Simulate exact Trajectory-ODE forward across clean contiguous intervals."""
    if not intervals:
        return {"n_pts": 0, "first_2h_mae_C": None, "full_mae_C": None, "full_rmse_C": None}
    t0 = intervals[0]["t0"]
    sim_t = intervals[0]["tz0"]
    errs: list[float] = []
    errs_2h: list[float] = []
    k_tot = a + b
    for idx, iv in enumerate(intervals):
        if idx > 0 and abs(iv["t0"] - intervals[idx - 1]["t1"]) > 1.0:
            sim_t = iv["tz0"]
        if k_tot > 1e-9:
            t_eq = (a * iv["t57"] + b * iv["tout"]) / k_tot
            sim_t = t_eq + (sim_t - t_eq) * math.exp(-k_tot * iv["dt_h"])
        err = sim_t - iv["tz1"]
        errs.append(err)
        if iv["t1"] - t0 <= 7200.0 + 1.0:
            errs_2h.append(err)
    mae = sum(abs(e) for e in errs) / len(errs)
    rmse = math.sqrt(sum(e * e for e in errs) / len(errs))
    mae_2h = sum(abs(e) for e in errs_2h) / len(errs_2h) if errs_2h else None
    return {
        "n_pts": len(errs),
        "first_2h_mae_C": round(mae_2h, 4) if mae_2h is not None else None,
        "full_mae_C": round(mae, 4),
        "full_rmse_C": round(rmse, 4),
        "final_err_C": round(errs[-1], 3),
    }


# ---------------------------------------------------------------------------
# Event Forensics: bit12 Hysteresis, Drops/Pulses & Fisher + BH FDR Co-occurrence
# ---------------------------------------------------------------------------

def evaluate_bit12_hysteresis(
    grid_samples: Sequence[dict[str, object]],
    *,
    entry_temp_c: float = 35.1,
    exit_temp_c: float = 33.0,
    persist_sec: float = 0.0,
    entry_gate_1048: bool = True,
) -> dict[str, object]:
    """Evaluate causal EngineStateMachine bit12 latch vs observed 1050 bit12."""
    if not grid_samples:
        return {
            "n_samples": 0,
            "sample_tp": 0,
            "sample_fp": 0,
            "sample_fn": 0,
            "sample_prec": 1.0,
            "sample_rec": 1.0,
            "sample_f1": 1.0,
            "pred_events": 0,
            "true_events": 0,
            "event_tp": 0,
            "event_fp": 0,
            "event_fn": 0,
            "event_prec": 1.0,
            "event_rec": 1.0,
            "median_edge_err_sec": None,
        }

    sm = EngineStateMachine()
    preds: list[int] = []
    prev_seg: int | None = None
    for row in grid_samples:
        seg_idx = int(row["seg_idx"])  # type: ignore[arg-type]
        ts = float(row["ts"])  # type: ignore[arg-type]
        if seg_idx != prev_seg:
            sm.reset_for_segment(seg_idx, initial_bit12=False)
            prev_seg = seg_idx
        sm.step(
            ts,
            row.get("t1029"),  # type: ignore[arg-type]
            row.get("s1048"),  # type: ignore[arg-type]
            entry_temp_c=entry_temp_c,
            exit_temp_c=exit_temp_c,
            persist_sec=persist_sec,
            entry_gate_1048=entry_gate_1048,
        )
        preds.append(1 if sm.bit12_virtual_latch else 0)

    tp = fp = fn = 0
    pred_rise_ts: list[float] = []
    true_rise_ts: list[float] = []
    for i, (row, p) in enumerate(zip(grid_samples, preds)):
        y = int(row["bit12"])  # type: ignore[arg-type]
        if p == 1 and y == 1:
            tp += 1
        elif p == 1 and y == 0:
            fp += 1
        elif p == 0 and y == 1:
            fn += 1
        if i > 0 and grid_samples[i]["seg_idx"] == grid_samples[i - 1]["seg_idx"]:
            if p == 1 and preds[i - 1] == 0:
                pred_rise_ts.append(float(row["ts"]))  # type: ignore[arg-type]
            if y == 1 and int(grid_samples[i - 1]["bit12"]) == 0:  # type: ignore[arg-type]
                true_rise_ts.append(float(row["ts"]))  # type: ignore[arg-type]

    prec = tp / (tp + fp) if (tp + fp) > 0 else (1.0 if fn == 0 else 0.0)
    rec = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0.0 else 0.0

    matched_t: set[int] = set()
    errs: list[float] = []
    for pt in pred_rise_ts:
        best_ti: int | None = None
        best_dt = 9999.0
        for ti, tt in enumerate(true_rise_ts):
            if ti in matched_t:
                continue
            dt_abs = abs(pt - tt)
            if dt_abs <= 90.0 and dt_abs < best_dt:
                best_dt = dt_abs
                best_ti = ti
        if best_ti is not None:
            matched_t.add(best_ti)
            errs.append(abs(pt - true_rise_ts[best_ti]))

    e_tp = len(matched_t)
    e_fp = len(pred_rise_ts) - e_tp
    e_fn = len(true_rise_ts) - e_tp
    e_prec = e_tp / len(pred_rise_ts) if pred_rise_ts else (1.0 if not true_rise_ts else 0.0)
    e_rec = e_tp / len(true_rise_ts) if true_rise_ts else 1.0
    return {
        "n_samples": len(grid_samples),
        "sample_tp": tp,
        "sample_fp": fp,
        "sample_fn": fn,
        "sample_prec": round(prec, 4),
        "sample_rec": round(rec, 4),
        "sample_f1": round(f1, 4),
        "pred_events": len(pred_rise_ts),
        "true_events": len(true_rise_ts),
        "event_tp": e_tp,
        "event_fp": e_fp,
        "event_fn": e_fn,
        "event_prec": round(e_prec, 4),
        "event_rec": round(e_rec, 4),
        "median_edge_err_sec": round(statistics.median(errs), 1) if errs else None,
    }


def detect_temp_drops(
    pts: Sequence[tuple[float, float]],
    win_sec: float,
    thresh_c: float,
    start_ts: float,
) -> list[dict[str, float]]:
    """Detect abrupt temperature drops (>= thresh_c within sliding win_sec)."""
    drops: list[dict[str, float]] = []
    j = 0
    for i, (t, v) in enumerate(pts):
        if t < start_ts:
            continue
        while j < i and pts[j][0] < (t - win_sec):
            j += 1
        mx_t, mx_v = max(pts[j : i + 1], key=lambda x: x[1])
        d = mx_v - v
        if d >= thresh_c:
            rec = {
                "onset_ts": mx_t,
                "trough_ts": t,
                "peak_C": round(mx_v, 1),
                "trough_C": round(v, 1),
                "drop_C": round(d, 1),
            }
            if not drops or (t - drops[-1]["trough_ts"]) > win_sec:
                drops.append(rec)
            elif d > drops[-1]["drop_C"]:
                drops[-1] = rec
    return drops


def detect_away_pulses(
    pts: Sequence[tuple[float, float]],
    away_intervals: Sequence[tuple[float, float]],
    *,
    lookback_sec: float = 120.0,
    thresh_c: float = 2.0,
    dedup_sec: float = 600.0,
) -> list[dict[str, float]]:
    """Detect abrupt positive pulses (e.g. 1166) occurring inside away intervals."""
    pulses: list[dict[str, float]] = []
    for i in range(1, len(pts)):
        t, v = pts[i]
        if not in_intervals(t, away_intervals):
            continue
        j = i - 1
        while j > 0 and (t - pts[j][0]) < lookback_sec:
            j -= 1
        pre_vals = [pts[k][1] for k in range(j, i)]
        if not pre_vals:
            continue
        pre_min = min(pre_vals)
        dv = v - pre_min
        if dv >= thresh_c:
            if not pulses or (t - pulses[-1]["onset_ts"]) > dedup_sec:
                pulses.append({
                    "onset_ts": t,
                    "pre_min_C": round(pre_min, 1),
                    "jump_C": round(v, 1),
                    "delta_C": round(dv, 1),
                })
    return pulses


def union_intervals(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Merge overlapping [a, b] intervals."""
    s = sorted((a, b) for a, b in intervals if b > a)
    if not s:
        return []
    merged: list[list[float]] = [[s[0][0], s[0][1]]]
    for a, b in s[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def intersect_intervals(
    a_list: Sequence[tuple[float, float]],
    b_list: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Intersect two sorted disjoint interval lists."""
    res: list[tuple[float, float]] = []
    i = j = 0
    while i < len(a_list) and j < len(b_list):
        lo = max(a_list[i][0], b_list[j][0])
        hi = min(a_list[i][1], b_list[j][1])
        if lo < hi:
            res.append((lo, hi))
        if a_list[i][1] < b_list[j][1]:
            i += 1
        else:
            j += 1
    return res


def subtract_intervals(
    base_list: Sequence[tuple[float, float]],
    bad_list: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Subtract bad_list intervals from base_list intervals."""
    res = list(base_list)
    for ba, bb in bad_list:
        nxt: list[tuple[float, float]] = []
        for a, b in res:
            if bb <= a or ba >= b:
                nxt.append((a, b))
            else:
                if a < ba:
                    nxt.append((a, ba))
                if bb < b:
                    nxt.append((bb, b))
        res = nxt
    return res


def in_intervals(ts: float, intervals: Sequence[tuple[float, float]]) -> bool:
    """Binary search check whether ts lies within sorted disjoint intervals."""
    lo, hi = 0, len(intervals) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        a, b = intervals[mid]
        if a <= ts <= b:
            return True
        if ts < a:
            hi = mid - 1
        else:
            lo = mid + 1
    return False


def fisher_exact_right_tail(a: int, b: int, c: int, d: int) -> float:
    """One-sided Fisher exact test right tail P(X >= a) for 2x2 table [[a, b], [c, d]]."""
    n = a + b + c + d
    if n <= 0:
        return 1.0
    r1 = a + b
    c1 = a + c
    lg = math.lgamma
    denom = lg(n + 1) - lg(r1 + 1) - lg(n - r1 + 1)
    hi = min(r1, c1)
    lps: list[float] = []
    for x in range(max(a, r1 + c1 - n), hi + 1):
        lp = (
            (lg(c1 + 1) - lg(x + 1) - lg(c1 - x + 1))
            + (lg(n - c1 + 1) - lg(r1 - x + 1) - lg(n - c1 - (r1 - x) + 1))
            - denom
        )
        lps.append(lp)
    if not lps:
        return 1.0
    mx = max(lps)
    return min(1.0, math.exp(mx) * sum(math.exp(lp - mx) for lp in lps))


def benjamini_hochberg_fdr(p_values: Sequence[float]) -> list[float]:
    """Benjamini-Hochberg step-up adjusted q-values preserving input order."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda x: x[1])
    q_vals = [1.0] * m
    prev = 1.0
    for rank in range(m, 0, -1):
        idx, p = indexed[rank - 1]
        q = min(prev, p * m / rank)
        q_vals[idx] = min(1.0, q)
        prev = q
    return q_vals


def _count_window_hits(ts_sorted: Sequence[float], windows: Sequence[tuple[float, float]]) -> int:
    hits = 0
    n = len(ts_sorted)
    for a, b in windows:
        idx = bisect.bisect_left(ts_sorted, a)
        if idx < n and ts_sorted[idx] <= b:
            hits += 1
    return hits


def scan_cooccurrence_fisher(
    event_ts_list: Sequence[float],
    transitions_by_entity: dict[str, Sequence[float]],
    bg_intervals: Sequence[tuple[float, float]],
    hvac_internal_entities: frozenset[str],
    *,
    win_radius_sec: float = 300.0,
    bin_sec: float = 600.0,
    fdr_alpha: float = 0.05,
    background_regime: str = "all_clean_regimes",
) -> dict[str, object]:
    """Scan whole-home transitions in 10-min event windows vs matched background bins.

    Uses event-level 10-min window presence (eliminating bursty sensor cluster inflation)
    with one-sided Fisher exact test and Benjamini-Hochberg FDR across all tested entities.
    """
    if not event_ts_list or not bg_intervals:
        status = "NO_EVENTS" if not event_ts_list else "NO_BACKGROUND"
        return {
            "status": status,
            "background_regime": background_regime,
            "n_events": len(event_ts_list),
            "win_minutes": 0.0,
            "bg_minutes": round(sum(b - a for a, b in bg_intervals) / 60.0, 2),
            "n_bg_10min_bins": 0,
            "n_entities_tested_ge2": 0,
            "n_entities_with_hit": 0,
            "sig_non_hvac_count": 0,
            "sig_non_hvac_fdr": [],
            "top_non_hvac": [],
            "top_hvac_internal": [],
        }

    ev_windows = sorted((t - win_radius_sec, t + win_radius_sec) for t in event_ts_list)
    win_iv = intersect_intervals(bg_intervals, union_intervals(ev_windows))
    t_win = sum(b - a for a, b in win_iv)
    t_bg = sum(b - a for a, b in bg_intervals)
    p_win = (t_win / t_bg) if t_bg > 0.0 else 0.0

    bg_outside = subtract_intervals(bg_intervals, win_iv)
    bg_bins: list[tuple[float, float]] = []
    for a, b in bg_outside:
        t = a
        while t + bin_sec <= b:
            bg_bins.append((t, t + bin_sec))
            t += bin_sec

    n_ev = len(ev_windows)
    n_bg_bins = len(bg_bins)
    n_tested = 0
    candidates: list[dict[str, object]] = []

    for eid, ts_seq in transitions_by_entity.items():
        bg_ts = [t for t in ts_seq if in_intervals(t, bg_intervals)]
        k_tot = len(bg_ts)
        if k_tot < 2:
            continue
        n_tested += 1
        k_win = sum(1 for t in bg_ts if in_intervals(t, win_iv))
        if k_win == 0:
            continue
        ev_hit = _count_window_hits(bg_ts, ev_windows)
        if ev_hit == 0:
            continue
        bg_hit = _count_window_hits(bg_ts, bg_bins)
        p_fisher = fisher_exact_right_tail(ev_hit, n_ev - ev_hit, bg_hit, n_bg_bins - bg_hit)
        expected = k_tot * p_win
        lift = (k_win / expected) if expected > 0.0 else 0.0
        candidates.append({
            "entity_id": eid,
            "is_hvac_internal": eid in hvac_internal_entities,
            "k_win": k_win,
            "k_total_bg": k_tot,
            "ev_hit": ev_hit,
            "n_events": n_ev,
            "bg_bins_hit": bg_hit,
            "n_bg_bins": n_bg_bins,
            "lift": round(lift, 3),
            "p_fisher": p_fisher,
        })

    # Pad BH denominator with p=1.0 for every tested entity that had 0 hits.
    p_all = [float(c["p_fisher"]) for c in candidates] + [1.0] * max(0, n_tested - len(candidates))
    q_vals = benjamini_hochberg_fdr(p_all)[: len(candidates)]
    for c, q in zip(candidates, q_vals):
        c["p_fisher"] = round(float(c["p_fisher"]), 6)
        c["q_fisher"] = round(q, 4)

    non_hvac = sorted(
        (c for c in candidates if not c["is_hvac_internal"]),
        key=lambda c: (float(c["q_fisher"]), float(c["p_fisher"]), -float(c["lift"]), str(c["entity_id"])),
    )
    hvac_int = sorted(
        (c for c in candidates if c["is_hvac_internal"]),
        key=lambda c: (float(c["q_fisher"]), float(c["p_fisher"]), -float(c["lift"]), str(c["entity_id"])),
    )
    sig_non_hvac = [c for c in non_hvac if float(c["q_fisher"]) < fdr_alpha]
    return {
        "status": "TESTED",
        "background_regime": background_regime,
        "n_events": n_ev,
        "win_minutes": round(t_win / 60.0, 2),
        "bg_minutes": round(t_bg / 60.0, 2),
        "n_bg_10min_bins": n_bg_bins,
        "n_entities_tested_ge2": n_tested,
        "n_entities_with_hit": len(candidates),
        "sig_non_hvac_count": len(sig_non_hvac),
        "sig_non_hvac_fdr": sig_non_hvac[:20],
        "top_non_hvac": non_hvac[:10],
        "top_hvac_internal": hvac_int[:10],
    }
