"""
Pure physics simulation and status classification for lake/river water cooling,
freeze-up, ice growth/melting, snow/white-ice flooding, and user report assimilation.

Based strictly on ICE_SPEC.md (Zubov differential congelation + two-layer thermal stratification).
This module performs NO database or network I/O.
"""

import datetime
from typing import List, Dict, Any, Optional

DT_SEC = 3600.0
RHO_W_C_W = 4.18e6   # J / (m^3 * K)
RHO_W = 1000.0       # kg / m^3
RHO_I = 917.0        # kg / m^3
RHO_S = 330.0        # kg / m^3
L_FUSION = 334000.0  # J / kg
K_I = 2.2            # W / (m * K)
DEFAULT_K_S = 0.2    # W / (m * K)
ZUBOV_A = 8e-4       # Zubov growth coefficient (m^2 / (C * day))
ZUBOV_B = 0.5        # Zubov linear thermal boundary term (m)

DISCLAIMER_TEXT = (
    "Толщина неоднородна: течения, устья, камыши, промоины. "
    "Модель — не замер. Проверяйте пешнёй, берите спасалки."
)


def _calc_h_air(wind_ms: float) -> float:
    return 5.0 + 4.5 * max(0.0, float(wind_ms))


def _calc_lw_net(cloud_pct: float) -> float:
    cloud = max(0.0, min(1.0, float(cloud_pct) / 100.0))
    return -(90.0 - 75.0 * cloud)


def _build_state(
    t_str: str,
    phase: str,
    t_w: float,
    h_black: float,
    h_white: float,
    h_s: float,
    calm_cold_streak: int = 0,
    slush_flooding: bool = False,
) -> Dict[str, Any]:
    hb = max(0.0, float(h_black))
    hw = max(0.0, float(h_white))
    hs = max(0.0, float(h_s))
    h_eff = hb + 0.5 * hw
    h_eff_cm = round(h_eff * 100.0, 2)
    bear_kg = round(3.5 * (h_eff_cm ** 2), 1) if h_eff_cm > 0 else 0.0
    return {
        "time": t_str,
        "phase": phase,
        "t_w": round(max(0.0, float(t_w)), 4),
        "h_black": hb,
        "h_white": hw,
        "h_s": hs,
        "h_eff": h_eff,
        "h_black_cm": round(hb * 100.0, 2),
        "h_white_cm": round(hw * 100.0, 2),
        "h_s_cm": round(hs * 100.0, 2),
        "h_eff_cm": h_eff_cm,
        "bear_kg": bear_kg,
        "calm_cold_streak": int(calm_cold_streak),
        "slush_flooding": bool(slush_flooding),
    }


def step_phase_a(state: Dict[str, Any], hour: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Hourly thermal balance step during open-water cooling / shuga waiting phase.
    Transitions to Phase B ('B') once T_w <= 0.05 °C and calm + T_a < -1 °C
    holds for at least 6 consecutive hours.
    """
    t_air = float(hour.get("t_air", 0.0) or 0.0)
    wind = max(0.0, float(hour.get("wind", 0.0) or 0.0))
    cloud_pct = float(hour.get("cloud", 0.0) or 0.0)
    sw = max(0.0, float(hour.get("sw", 0.0) or 0.0))
    t_str = str(hour.get("time", state.get("time", "")))

    t_w = max(0.0, float(state.get("t_w", 0.0)))
    streak = int(state.get("calm_cold_streak", 0))

    depth_mixed = max(0.2, float(params.get("depth_mixed_m", 3.0)))
    depth_surface = max(0.1, float(params.get("depth_surface_m", 0.5)))
    exposure = params.get("exposure", "closed")
    wind_calm_limit = 4.0 if exposure == "open" else 5.0

    h_v = _calc_h_air(wind)
    lw_net = _calc_lw_net(cloud_pct)
    q = 0.93 * sw + lw_net + h_v * (t_air - t_w)

    # Reverse thermal stratification below 4 °C in calm conditions
    d_eff = depth_surface if (t_w < 4.0 and wind < 4.0) else depth_mixed
    dt_w = q * DT_SEC / (RHO_W_C_W * d_eff)
    t_w_new = max(0.0, t_w + dt_w)

    if t_w_new <= 0.05:
        if wind < wind_calm_limit and t_air < -1.0:
            streak += 1
        else:
            streak = 0

        if streak >= 6:
            # Transition into Phase B and execute first ice growth step
            b_init = _build_state(
                t_str=t_str,
                phase="B",
                t_w=0.0,
                h_black=0.0,
                h_white=0.0,
                h_s=0.0,
                calm_cold_streak=streak,
                slush_flooding=False,
            )
            return step_phase_b(b_init, hour, params)

        return _build_state(
            t_str=t_str,
            phase="shuga",
            t_w=t_w_new,
            h_black=0.0,
            h_white=0.0,
            h_s=0.0,
            calm_cold_streak=streak,
            slush_flooding=False,
        )

    return _build_state(
        t_str=t_str,
        phase="A",
        t_w=t_w_new,
        h_black=0.0,
        h_white=0.0,
        h_s=0.0,
        calm_cold_streak=0,
        slush_flooding=False,
    )


def step_phase_b(state: Dict[str, Any], hour: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Hourly ice growth, snow accumulation/scouring, hydrostatic white-ice flooding,
    and above-zero melting step (Ashton energy-balance equation).
    """
    t_air = float(hour.get("t_air", 0.0) or 0.0)
    wind = max(0.0, float(hour.get("wind", 0.0) or 0.0))
    cloud_pct = float(hour.get("cloud", 0.0) or 0.0)
    sw = max(0.0, float(hour.get("sw", 0.0) or 0.0))
    snowfall_cm = max(0.0, float(hour.get("snowfall_cm", 0.0) or 0.0))
    rain_mm = max(0.0, float(hour.get("rain_mm", 0.0) or 0.0))
    t_str = str(hour.get("time", state.get("time", "")))

    h_black = max(0.0, float(state.get("h_black", 0.0)))
    h_white = max(0.0, float(state.get("h_white", 0.0)))
    h_s = max(0.0, float(state.get("h_s", 0.0)))

    exposure = params.get("exposure", "closed")
    k_s = float(params.get("k_s", DEFAULT_K_S))
    zubov_a = float(params.get("zubov_a", ZUBOV_A))
    zubov_b = float(params.get("zubov_b", ZUBOV_B))

    # 1. Snow accumulation, compaction, and wind scouring
    h_s += snowfall_cm / 100.0
    h_s *= 0.996
    if exposure == "open" and wind > 8.0:
        h_s *= 0.9

    # 2. Heat exchange coefficients & radiation cap
    h_v = _calc_h_air(wind)
    h_ia = h_v + 4.0
    lw_net = _calc_lw_net(cloud_pct)
    t_a_eff = max(t_air + lw_net / h_ia, t_air - 3.0)

    # 3. Bottom congelation growth (differential Zubov) or top melting
    if t_air > 0.0:
        sw_factor = 1.0 if h_s <= 1e-6 else 0.2
        melt_m = (h_ia * t_air + 0.5 * 0.93 * sw * sw_factor) * DT_SEC / (RHO_I * L_FUSION)
        rem = max(0.0, melt_m)

        # Snow melts 3x faster in thickness than ice
        if h_s > 0.0 and rem > 0.0:
            snow_melted = min(h_s, rem * 3.0)
            h_s -= snow_melted
            rem -= snow_melted / 3.0

        if h_white > 0.0 and rem > 0.0:
            w_melted = min(h_white, rem)
            h_white -= w_melted
            rem -= w_melted

        if h_black > 0.0 and rem > 0.0:
            b_melted = min(h_black, rem)
            h_black -= b_melted
            rem -= b_melted

        # Rain during above-zero weather erodes an extra 2 mm ice per mm rain
        if rain_mm > 0.0:
            rain_melt = rain_mm * 0.002
            if h_white > 0.0:
                w_r = min(h_white, rain_melt)
                h_white -= w_r
                rain_melt -= w_r
            if h_black > 0.0 and rain_melt > 0.0:
                b_r = min(h_black, rain_melt)
                h_black -= b_r

    elif t_a_eff < 0.0:
        h_snow_eq = h_s * (K_I / k_s)
        dh_black = zubov_a * (-t_a_eff / 24.0) / (2.0 * (h_black + h_white + h_snow_eq) + zubov_b)
        h_black += dh_black

    # 4. Hydrostatic overload check: snow weight exceeds ice buoyancy -> flooding -> white ice
    flooded = False
    max_snow_m = ((h_black + h_white) * (RHO_W - RHO_I)) / RHO_S
    if (h_black + h_white) > 0.0 and h_s > max_snow_m:
        overload_m = h_s - max_snow_m
        h_white += overload_m * 0.5
        h_s -= overload_m
        flooded = True

    # 5. Complete meltout -> back to Phase A with T_w = 0.5 °C
    if (h_black + h_white) <= 1e-6:
        return _build_state(
            t_str=t_str,
            phase="A",
            t_w=0.5,
            h_black=0.0,
            h_white=0.0,
            h_s=0.0,
            calm_cold_streak=0,
            slush_flooding=False,
        )

    return _build_state(
        t_str=t_str,
        phase="B",
        t_w=0.0,
        h_black=h_black,
        h_white=h_white,
        h_s=h_s,
        calm_cold_streak=0,
        slush_flooding=flooded,
    )


def _format_hour_msk(ts: int) -> str:
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%dT%H:00")


def _parse_report_hour(report: Dict[str, Any]) -> str:
    if report.get("hour_str"):
        return str(report["hour_str"])
    ts = report.get("reported_at")
    if ts is None:
        return ""
    return _format_hour_msk(int(ts))


def _report_eff_cm(rep: Dict[str, Any]) -> float:
    if rep.get("kind") != "thickness":
        return 0.0
    tot = max(0.0, min(100.0, float(rep.get("value", 0.0) or 0.0)))
    wh = max(0.0, min(tot, float(rep.get("value2") or 0.0)))
    return (tot - wh) + 0.5 * wh


def _is_divergent_from_model(rep_eff_cm: float, model_eff_cm: float) -> bool:
    return (rep_eff_cm > 2.0 * model_eff_cm) and ((rep_eff_cm - model_eff_cm) >= 8.0)


def _is_corroborated_thickness_report(
    rep: Dict[str, Any],
    all_reports: Optional[List[Dict[str, Any]]],
    window_sec: int = 48 * 3600,
) -> bool:
    """True when another distinct author reported a consistent thickness within 48h."""
    if not all_reports or rep.get("kind") != "thickness":
        return False
    pa = rep.get("peer_id")
    ta = int(rep.get("reported_at", 0) or 0)
    eff_a = _report_eff_cm(rep)
    if pa is None or pa <= 0 or eff_a <= 0.0:
        return False
    for other in all_reports:
        if other.get("kind") != "thickness":
            continue
        pb = other.get("peer_id")
        tb = int(other.get("reported_at", 0) or 0)
        if pb is None or pb <= 0 or pb == pa:
            continue
        if abs(tb - ta) > window_sec:
            continue
        eff_b = _report_eff_cm(other)
        # Corroborated if second author also confirms thick ice consistent with outlier
        if eff_b > 0.0 and min(eff_a, eff_b) >= 0.6 * max(eff_a, eff_b):
            return True
    return False


def _apply_report_to_state(state: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    kind = report.get("kind", "")
    t_str = str(state.get("time", ""))

    if kind == "thickness":
        total_cm = max(0.0, min(100.0, float(report.get("value", 0.0) or 0.0)))
        if total_cm <= 0.0:
            return _build_state(t_str, "A", 0.5, 0.0, 0.0, 0.0, 0, False)
        white_cm = float(report.get("value2") or 0.0)
        white_cm = max(0.0, min(total_cm, white_cm))
        black_cm = max(0.0, total_cm - white_cm)
        snow_cm = report.get("value3")
        h_s = max(0.0, float(snow_cm) / 100.0) if snow_cm is not None else state.get("h_s", 0.0)
        return _build_state(
            t_str=t_str,
            phase="B",
            t_w=0.0,
            h_black=black_cm / 100.0,
            h_white=white_cm / 100.0,
            h_s=h_s,
            calm_cold_streak=0,
            slush_flooding=state.get("slush_flooding", False),
        )

    if kind == "open_water":
        t_w = max(0.5, float(state.get("t_w", 0.5)))
        return _build_state(t_str, "A", t_w, 0.0, 0.0, 0.0, 0, False)

    if kind in ("shuga", "shore_ice"):
        t_w = min(0.05, max(0.0, float(state.get("t_w", 0.0))))
        return _build_state(t_str, "shuga", t_w, 0.0, 0.0, 0.0, 0, False)

    if kind == "water_temp":
        val = max(0.0, min(25.0, float(report.get("value", 0.0) or 0.0)))
        return _build_state(t_str, "A", val, 0.0, 0.0, 0.0, 0, False)

    return state


def estimate_initial_t_w0(inputs: List[Dict[str, Any]], start_idx: int = 0) -> float:
    """Computes T_w0 = mean T_air over 14 days prior to start + 2 °C (clamped >= 0)."""
    if not inputs:
        return 10.0
    pre_slice = inputs[max(0, start_idx - 14 * 24):start_idx]
    if not pre_slice:
        pre_slice = inputs[start_idx:start_idx + 24]
    temps = [float(h["t_air"]) for h in pre_slice if h.get("t_air") is not None]
    if not temps:
        return 10.0
    return max(0.0, round(sum(temps) / len(temps) + 2.0, 2))


def run_season(
    inputs: List[Dict[str, Any]],
    params: Dict[str, Any],
    reports: Optional[List[Dict[str, Any]]] = None,
    initial_state: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Simulates an entire season hour-by-hour from Sept 1 (or start of inputs if later)
    using saved weather inputs and assimilating chronological human/probe reports.
    """
    if not inputs:
        return []

    sorted_inputs = sorted(inputs, key=lambda h: str(h.get("time", "")))

    # Locate September 1 start if pre-season August data is present
    start_idx = 0
    if initial_state is None:
        first_year = str(sorted_inputs[0].get("time", ""))[:4]
        last_year = str(sorted_inputs[-1].get("time", ""))[:4]
        # Prefer Sept 1 of the autumn year if present in the input series
        sept_prefix_candidates = [f"{first_year}-09-01", f"{last_year}-09-01"]
        for idx, h in enumerate(sorted_inputs):
            t_val = str(h.get("time", ""))
            if any(t_val.startswith(pref) for pref in sept_prefix_candidates):
                start_idx = idx
                break

        t_w0 = estimate_initial_t_w0(sorted_inputs, start_idx=start_idx)
        cur_state = _build_state(
            t_str=str(sorted_inputs[start_idx].get("time", "")),
            phase="A",
            t_w=t_w0,
            h_black=0.0,
            h_white=0.0,
            h_s=0.0,
            calm_cold_streak=0,
            slush_flooding=False,
        )
    else:
        cur_state = dict(initial_state)

    # Index reports by target MSK hour string
    reports_by_hour: Dict[str, List[Dict[str, Any]]] = {}
    if reports:
        sorted_reps = sorted(reports, key=lambda r: int(r.get("reported_at", 0) or 0))
        for rep in sorted_reps:
            h_key = _parse_report_hour(rep)
            if h_key:
                reports_by_hour.setdefault(h_key, []).append(rep)

    season_hours = sorted_inputs[start_idx:]
    history: List[Dict[str, Any]] = []
    flood_countdown = 0
    active_divergent: Optional[Dict[str, Any]] = None
    divergent_thaw_hours = 0

    for hour in season_hours:
        h_time = str(hour.get("time", ""))
        if cur_state["phase"] == "B":
            cur_state = step_phase_b(cur_state, hour, params)
            if cur_state.get("slush_flooding"):
                flood_countdown = 24
            elif flood_countdown > 0:
                flood_countdown -= 1
        else:
            cur_state = step_phase_a(cur_state, hour, params)
            flood_countdown = 0

        if active_divergent is not None and float(hour.get("t_air", 0.0) or 0.0) > 0.0:
            divergent_thaw_hours += 1
            if divergent_thaw_hours > 6:
                active_divergent = None

        if h_time in reports_by_hour:
            for rep in reports_by_hour[h_time]:
                if rep.get("kind") == "thickness":
                    rep_eff = _report_eff_cm(rep)
                    model_eff = float(cur_state.get("h_eff_cm", 0.0))
                    if _is_divergent_from_model(rep_eff, model_eff) and not _is_corroborated_thickness_report(rep, reports):
                        active_divergent = {
                            **rep,
                            "rep_eff_cm": round(rep_eff, 1),
                            "model_h_eff_cm": round(model_eff, 1),
                        }
                        divergent_thaw_hours = 0
                        continue
                    active_divergent = None
                    divergent_thaw_hours = 0
                else:
                    active_divergent = None
                    divergent_thaw_hours = 0

                cur_state = _apply_report_to_state(cur_state, rep)
                if cur_state["phase"] != "B":
                    flood_countdown = 0

        if cur_state["phase"] == "B" and (cur_state.get("slush_flooding") or flood_countdown > 0):
            cur_state = dict(cur_state)
            cur_state["slush_recent"] = True
        if active_divergent is not None:
            cur_state = dict(cur_state)
            cur_state["divergent_report"] = active_divergent

        history.append(cur_state)

    return history


def _report_thaw_hours(report: Dict[str, Any], inputs: Optional[List[Dict[str, Any]]], now_time_str: str) -> int:
    if not inputs:
        return 0
    rep_hour = _parse_report_hour(report)
    if not rep_hour:
        return 0
    thaw = 0
    for h in inputs:
        t_val = str(h.get("time", ""))
        if rep_hour < t_val <= now_time_str:
            t_air = h.get("t_air")
            if t_air is not None and float(t_air) > 0.0:
                thaw += 1
    return thaw


def get_valid_fresh_reports(
    reports: Optional[List[Dict[str, Any]]],
    now_ts: int,
    inputs: Optional[List[Dict[str, Any]]] = None,
    kinds: Optional[tuple] = None,
) -> List[Dict[str, Any]]:
    """
    Returns all valid reports matching `kinds` that are <= 3 days old
    and have accumulated <= 6 thaw hours (T_a > 0) since reporting, newest first.
    """
    if not reports:
        return []
    now_str = _format_hour_msk(now_ts)
    candidates = sorted(reports, key=lambda r: int(r.get("reported_at", 0) or 0), reverse=True)
    valid: List[Dict[str, Any]] = []
    for rep in candidates:
        if kinds and rep.get("kind") not in kinds:
            continue
        rep_ts = int(rep.get("reported_at", 0) or 0)
        if rep_ts <= 0 or (now_ts - rep_ts) > 3 * 86400:
            continue
        if _report_thaw_hours(rep, inputs, now_str) > 6:
            continue
        valid.append(rep)
    return valid


def get_valid_fresh_report(
    reports: Optional[List[Dict[str, Any]]],
    now_ts: int,
    inputs: Optional[List[Dict[str, Any]]] = None,
    kinds: Optional[tuple] = None,
) -> Optional[Dict[str, Any]]:
    valid = get_valid_fresh_reports(reports, now_ts, inputs=inputs, kinds=kinds)
    return valid[0] if valid else None


def get_wetsuit_advice(t_w: float) -> str:
    if t_w >= 18.0:
        return "Вода тёплая: достаточно короткого гидрика 2–3 мм или шорт."
    if t_w >= 12.0:
        return "Вода прохладная: гидрик 4/3 мм, для длинных сессий — 5/4 мм."
    if t_w >= 6.0:
        return "Холодная вода: зимний гидрик 5/4–6/5 мм с шлемом, ботинками и перчатками."
    return "Ледяная вода: только сухой гидрокостюм (сухарь) с термобельём, шлемом и варежками!"


def _has_green_verification(
    valid_thick_reps: List[Dict[str, Any]],
    all_reports: Optional[List[Dict[str, Any]]],
    h_eff_model_cm: float,
) -> tuple[bool, Optional[Dict[str, Any]]]:
    """
    Checks L2 verification rules for green status:
      (a) fresh thickness report >= 15 cm WITH photo, OR
      (b) two thickness reports >= 15 cm from distinct authors within 48h.
    Uncorroborated divergent reports do not qualify.
    """
    non_divergent_15 = []
    for rep in valid_thick_reps:
        eff = _report_eff_cm(rep)
        if eff < 15.0:
            continue
        if _is_divergent_from_model(eff, h_eff_model_cm) and not _is_corroborated_thickness_report(rep, all_reports):
            continue
        non_divergent_15.append(rep)

    for rep in non_divergent_15:
        if rep.get("photo_url"):
            return True, rep

    for i in range(len(non_divergent_15)):
        ra = non_divergent_15[i]
        pa = ra.get("peer_id")
        if pa is None or pa <= 0:
            continue
        ta = int(ra.get("reported_at", 0) or 0)
        for j in range(i + 1, len(non_divergent_15)):
            rb = non_divergent_15[j]
            pb = rb.get("peer_id")
            if pb is None or pb <= 0 or pb == pa:
                continue
            tb = int(rb.get("reported_at", 0) or 0)
            if abs(ta - tb) <= 48 * 3600:
                return True, ra

    return False, None


def classify(
    state: Dict[str, Any],
    reports: Optional[List[Dict[str, Any]]] = None,
    params: Optional[Dict[str, Any]] = None,
    now_ts: Optional[int] = None,
    inputs: Optional[List[Dict[str, Any]]] = None,
    freeze_date_range: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Produces rider-facing status badge, color, advice, source marker, and safety disclaimer.
    Green ('snowkite_ready') requires current_risk == False AND either:
      (a) valid fresh report >= 15 cm with photo, or
      (b) two valid reports >= 15 cm from distinct authors within 48h.
    """
    params = params or {}
    if now_ts is None:
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

    current_risk = bool(params.get("current_risk", False))
    phase = state.get("phase", "A")
    t_w = float(state.get("t_w", 0.0))
    h_eff_cm = float(state.get("h_eff_cm", 0.0))
    h_black_cm = float(state.get("h_black_cm", 0.0))
    h_white_cm = float(state.get("h_white_cm", 0.0))
    h_s_cm = float(state.get("h_s_cm", 0.0))
    bear_kg = float(state.get("bear_kg", 0.0))
    slush_flooding = bool(state.get("slush_flooding") or state.get("slush_recent"))

    valid_thick_reps = get_valid_fresh_reports(reports, now_ts, inputs=inputs, kinds=("thickness",))
    fresh_ice_rep = valid_thick_reps[0] if valid_thick_reps else None
    fresh_shuga_rep = get_valid_fresh_report(reports, now_ts, inputs=inputs, kinds=("shuga", "shore_ice"))
    fresh_open_rep = get_valid_fresh_report(reports, now_ts, inputs=inputs, kinds=("open_water",))

    latest_qual_rep = get_valid_fresh_report(
        reports, now_ts, inputs=inputs, kinds=("thickness", "shuga", "shore_ice", "open_water")
    )
    slush_note = "Наледь / мокрый снег на льду" if slush_flooding else None

    # Check if latest fresh report diverged drastically from model (> 2x and >= +8 cm) without corroboration
    div_rep = state.get("divergent_report")
    if div_rep:
        div_ts = int(div_rep.get("reported_at", 0) or 0)
        still_present = (reports is None) or any(
            int(r.get("reported_at", 0) or 0) == div_ts and r.get("peer_id") == div_rep.get("peer_id")
            for r in (reports or [])
        )
        if not still_present or (now_ts - div_ts) > 3 * 86400 or _is_corroborated_thickness_report(div_rep, reports):
            div_rep = None

    if div_rep is None and fresh_ice_rep:
        r_eff = _report_eff_cm(fresh_ice_rep)
        if _is_divergent_from_model(r_eff, h_eff_cm) and not _is_corroborated_thickness_report(fresh_ice_rep, reports):
            div_rep = {**fresh_ice_rep, "rep_eff_cm": round(r_eff, 1), "model_h_eff_cm": round(h_eff_cm, 1)}

    if div_rep is not None:
        rep_id_tag = f"#{div_rep['id']} " if div_rep.get("id") else ""
        r_eff = float(div_rep.get("rep_eff_cm", _report_eff_cm(div_rep)))
        m_eff = float(div_rep.get("model_h_eff_cm", h_eff_cm))
        return {
            "code": "discrepant_report",
            "emoji": "⚠️",
            "color": "amber",
            "label": "⚠️ Замер расходится с моделью — нужен второй замер",
            "advice": (
                f"Замер {rep_id_tag}({r_eff:.1f} см) более чем вдвое и на {max(0.0, r_eff - m_eff):.1f} см "
                f"превышает модель ({m_eff:.1f} см) и не применён автоматически. Нужен второй независимый замер."
            ),
            "source": "модель",
            "report": div_rep,
            "slush_note": slush_note,
            "bear_kg": bear_kg,
            "disclaimer": DISCLAIMER_TEXT,
        }

    if phase == "shuga" or (fresh_shuga_rep and (not fresh_ice_rep or fresh_shuga_rep["reported_at"] >= fresh_ice_rep["reported_at"])):
        return {
            "code": "shuga",
            "emoji": "❄️",
            "color": "amber",
            "label": "❄️ Шуга / забереги",
            "advice": "Идёт ледостав, шуга у берега. На воду и на лёд выходить нельзя.",
            "source": "замер" if fresh_shuga_rep else "модель",
            "report": fresh_shuga_rep,
            "slush_note": None,
            "bear_kg": 0.0,
            "disclaimer": DISCLAIMER_TEXT,
        }

    if phase == "A" or (fresh_open_rep and (not fresh_ice_rep or fresh_open_rep["reported_at"] >= fresh_ice_rep["reported_at"])):
        if t_w > 4.0:
            return {
                "code": "open_water",
                "emoji": "🌊",
                "color": "blue",
                "label": "🌊 Открытая вода",
                "advice": f"Температура воды ~{t_w:.1f} °C. {get_wetsuit_advice(t_w)}",
                "source": "замер" if fresh_open_rep else "модель",
                "report": fresh_open_rep,
                "slush_note": None,
                "bear_kg": 0.0,
                "disclaimer": DISCLAIMER_TEXT,
            }
        freeze_hint = f"Ледостав ожидается ~{freeze_date_range}" if freeze_date_range else "Вода близка к ледоставу, ждём тихого мороза"
        return {
            "code": "cooling",
            "emoji": "🥶",
            "color": "blue",
            "label": "🥶 Вода остывает",
            "advice": f"Температура воды ~{t_w:.1f} °C. {freeze_hint}. {get_wetsuit_advice(t_w)}",
            "source": "модель",
            "report": None,
            "slush_note": None,
            "bear_kg": 0.0,
            "disclaimer": DISCLAIMER_TEXT,
        }

    # Phase B — ice exists
    if h_eff_cm < 7.0:
        return {
            "code": "thin_ice",
            "emoji": "⚠️",
            "color": "red",
            "label": "⚠️ Тонкий лёд",
            "advice": f"Эффективная толщина {h_eff_cm:.1f} см (< 7 см). Выход на лёд запрещён!",
            "source": "замер" if fresh_ice_rep else "модель",
            "report": fresh_ice_rep,
            "slush_note": slush_note,
            "bear_kg": bear_kg,
            "disclaimer": DISCLAIMER_TEXT,
        }

    if h_eff_cm < 15.0:
        return {
            "code": "first_ice",
            "emoji": "🟡",
            "color": "yellow",
            "label": "🟡 Первый лёд",
            "advice": f"Толщина ~{h_eff_cm:.1f} см (чёрный {h_black_cm:.1f}, белый {h_white_cm:.1f}, снег {h_s_cm:.1f} см). Только у берега, с проверкой пешнёй, нужен замер.",
            "source": "замер" if fresh_ice_rep else "модель",
            "report": fresh_ice_rep,
            "slush_note": slush_note,
            "bear_kg": bear_kg,
            "disclaimer": DISCLAIMER_TEXT,
        }

    # h_eff_cm >= 15.0 -> verify strict green gate
    green_ok, verifying_rep = _has_green_verification(valid_thick_reps, reports, h_eff_cm)
    if green_ok and verifying_rep:
        ver_eff_cm = _report_eff_cm(verifying_rep)
        if current_risk:
            return {
                "code": "model_ready",
                "emoji": "🟡",
                "color": "yellow",
                "label": "🟡 Осторожно: течение / устье",
                "advice": f"Свежий замер: {ver_eff_cm:.1f} см (по расчёту {h_eff_cm:.1f} см), но у спота повышенный риск промоин из-за течения — статус ограничен жёлтым.",
                "source": "замер",
                "report": verifying_rep,
                "slush_note": slush_note,
                "bear_kg": bear_kg,
                "disclaimer": DISCLAIMER_TEXT,
            }
        return {
            "code": "snowkite_ready",
            "emoji": "🟢",
            "color": "green",
            "label": "🟢 Сноукайт",
            "advice": f"Подтверждено замером ({ver_eff_cm:.1f} см эфф.), нагрузка до ~{bear_kg:.0f} кг. Следите за промоинами и берите спасалки.",
            "source": "замер",
            "report": verifying_rep,
            "slush_note": slush_note,
            "bear_kg": bear_kg,
            "disclaimer": DISCLAIMER_TEXT,
        }

    hint = "ждём замер с фото или подтверждение от второго автора." if fresh_ice_rep else "ждём подтверждающий замер с места (с фото или от двух человек)."
    return {
        "code": "model_ready",
        "emoji": "🟡",
        "color": "yellow",
        "label": "🟡 Модель: лёд держит",
        "advice": f"По модели {h_eff_cm:.1f} см (безопасная оценка), {hint}",
        "source": "модель",
        "report": latest_qual_rep,
        "slush_note": slush_note,
        "bear_kg": bear_kg,
        "disclaimer": DISCLAIMER_TEXT,
    }
