"""
Open-Meteo data fetcher, SQLite caching, multi-model season runner, and ensemble summary
builder for water temperature and ice thickness monitoring.
"""

import urllib.request
import urllib.error
import json
import re
import time
import datetime
import logging
import statistics
from typing import List, Dict, Any, Optional

from config import load_spots, get_spot_by_id, get_msk_now, msk_from_timestamp
from db import (
    save_ice_inputs,
    get_ice_inputs,
    get_ice_inputs_min_time,
    get_ice_reports,
    save_ice_state,
    get_ice_state,
    get_station_temp_bias,
)
from services.ice_service import run_season, classify, DISCLAIMER_TEXT

logger = logging.getLogger("ice_data")

ICE_MODELS = [
    "ecmwf_ifs025",
    "ecmwf_aifs025_single",
    "icon_seamless",
    "gfs_seamless",
]

ICE_MODEL_LABELS = {
    "ecmwf_ifs025": "ECMWF IFS",
    "ecmwf_aifs025_single": "ECMWF AIFS",
    "icon_seamless": "DWD ICON",
    "gfs_seamless": "NOAA GFS",
}


class OpenMeteoRateLimitError(Exception):
    """Raised when Open-Meteo responds with HTTP 429 Too Many Requests."""


def fetch_ice_weather(
    lat: float,
    lon: float,
    past_days: int = 92,
    forecast_days: int = 7,
) -> Optional[Dict[str, Any]]:
    """Fetches hourly meteorological inputs for all 4 weather models from Open-Meteo."""
    models_arg = ",".join(ICE_MODELS)
    hourly_vars = "temperature_2m,wind_speed_10m,cloud_cover,shortwave_radiation,snowfall,rain,precipitation"
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        f"&hourly={hourly_vars}&models={models_arg}"
        f"&past_days={past_days}&forecast_days={forecast_days}"
        f"&wind_speed_unit=ms&timezone=Europe%2FMoscow"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "WindForecastBot/2.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                status = getattr(resp, "status", 200)
                if status == 429:
                    raise OpenMeteoRateLimitError(f"Open-Meteo HTTP 429 for {lat},{lon}")
                if status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except OpenMeteoRateLimitError:
            raise
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise OpenMeteoRateLimitError(f"Open-Meteo HTTP 429 for {lat},{lon}: {e}") from e
            if attempt == 0:
                time.sleep(1.0)
                continue
            logger.error(f"Failed to fetch Open-Meteo ice data for {lat},{lon}: {e}")
        except Exception as e:
            if getattr(e, "code", None) == 429:
                raise OpenMeteoRateLimitError(f"Open-Meteo HTTP 429 for {lat},{lon}: {e}") from e
            if attempt == 0:
                time.sleep(1.0)
                continue
            logger.error(f"Failed to fetch Open-Meteo ice data for {lat},{lon}: {e}")
    return None


def _get_hourly_val(hourly: Dict[str, Any], var: str, m_key: str, idx: int) -> Optional[float]:
    arr = hourly.get(f"{var}_{m_key}")
    if isinstance(arr, list) and idx < len(arr) and arr[idx] is not None:
        return float(arr[idx])
    arr_plain = hourly.get(var)
    if isinstance(arr_plain, list) and idx < len(arr_plain) and arr_plain[idx] is not None:
        return float(arr_plain[idx])
    return None


def _cross_model_mean(hourly: Dict[str, Any], var: str, idx: int) -> Optional[float]:
    vals = []
    for mk in ICE_MODELS:
        v = _get_hourly_val(hourly, var, mk, idx)
        if v is not None:
            vals.append(v)
    return (sum(vals) / len(vals)) if vals else None


def parse_ice_weather_response(
    raw_data: Dict[str, Any],
    now_str: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Parses multi-model Open-Meteo response into per-model clean hourly rows.
    Handles missing radiation/snow/cloud on individual models via cross-model or precip fallbacks.
    For historical hours (<= now_str), backfills missing model archive hours from other models
    so every model runs from the same season start.
    """
    hourly = raw_data.get("hourly", {})
    times = hourly.get("time", [])
    if not times:
        return {}

    if now_str is None:
        now_str = get_msk_now().strftime("%Y-%m-%dT%H:00")

    result: Dict[str, List[Dict[str, Any]]] = {m: [] for m in ICE_MODELS}

    for i, t_str in enumerate(times):
        is_past = str(t_str) <= now_str
        fallback_t = _cross_model_mean(hourly, "temperature_2m", i)
        fallback_w = _cross_model_mean(hourly, "wind_speed_10m", i)
        fallback_c = _cross_model_mean(hourly, "cloud_cover", i)
        fallback_sw = _cross_model_mean(hourly, "shortwave_radiation", i)
        fallback_sf = _cross_model_mean(hourly, "snowfall", i)
        fallback_rn = _cross_model_mean(hourly, "rain", i)
        fallback_pr = _cross_model_mean(hourly, "precipitation", i)

        for m_key in ICE_MODELS:
            t_val = _get_hourly_val(hourly, "temperature_2m", m_key, i)
            w_val = _get_hourly_val(hourly, "wind_speed_10m", m_key, i)

            if t_val is None and is_past:
                t_val = fallback_t
            if w_val is None and is_past:
                w_val = fallback_w

            # Future hours beyond a model's forecast horizon are skipped rather than fabricated
            if t_val is None or w_val is None:
                continue

            c_val = _get_hourly_val(hourly, "cloud_cover", m_key, i)
            if c_val is None:
                c_val = fallback_c if fallback_c is not None else 50.0

            sw_val = _get_hourly_val(hourly, "shortwave_radiation", m_key, i)
            if sw_val is None:
                sw_val = fallback_sw if fallback_sw is not None else 0.0

            sf_val = _get_hourly_val(hourly, "snowfall", m_key, i)
            rn_val = _get_hourly_val(hourly, "rain", m_key, i)
            pr_val = _get_hourly_val(hourly, "precipitation", m_key, i)
            if pr_val is None:
                pr_val = fallback_pr

            if sf_val is None:
                if fallback_sf is not None:
                    sf_val = fallback_sf
                elif pr_val is not None and t_val <= 0.0:
                    sf_val = pr_val * 1.0
                else:
                    sf_val = 0.0

            if rn_val is None:
                if fallback_rn is not None:
                    rn_val = fallback_rn
                elif pr_val is not None and t_val > 0.0:
                    rn_val = pr_val
                else:
                    rn_val = 0.0

            result[m_key].append({
                "time": str(t_str),
                "t_air": round(float(t_val), 2),
                "wind": round(max(0.0, float(w_val)), 2),
                "cloud": round(max(0.0, min(100.0, float(c_val))), 1),
                "sw": round(max(0.0, float(sw_val)), 1),
                "snowfall_cm": round(max(0.0, float(sf_val)), 3),
                "rain_mm": round(max(0.0, float(rn_val)), 3),
            })

    return result


def choose_ice_past_days(spot_id: str, now_dt: Optional[datetime.datetime] = None) -> int:
    """Uses past_days=92 on first/incomplete load, or past_days=2 when >30d history already exists."""
    min_time = get_ice_inputs_min_time(spot_id)
    if not min_time:
        return 92
    if now_dt is None:
        now_dt = get_msk_now()
    cutoff_str = (now_dt - datetime.timedelta(days=30)).strftime("%Y-%m-%dT%H:00")
    return 2 if min_time <= cutoff_str else 92


def refresh_spot_ice_inputs(spot: Dict[str, Any]) -> bool:
    """Downloads incremental (past_days=2) or full season (past_days=92) + forecast_days=7 inputs."""
    spot_id = spot["id"]
    past_days = choose_ice_past_days(spot_id)
    raw = fetch_ice_weather(spot["latitude"], spot["longitude"], past_days=past_days, forecast_days=7)
    if not raw:
        return False
    parsed = parse_ice_weather_response(raw)
    saved_any = False
    for m_key, rows in parsed.items():
        if rows:
            cnt = save_ice_inputs(spot_id, m_key, rows)
            if cnt > 0:
                saved_any = True
    return saved_any


def _fmt_ddmm(time_str: str) -> str:
    return f"{time_str[8:10]}.{time_str[5:7]}"


def _format_date_range(date_strs: List[str]) -> Optional[str]:
    if not date_strs:
        return None
    unique_sorted = sorted(set(date_strs))
    d_min = _fmt_ddmm(unique_sorted[0])
    d_max = _fmt_ddmm(unique_sorted[-1])
    return d_min if d_min == d_max else f"{d_min}–{d_max}"


def _pick_state_at_or_before(history: List[Dict[str, Any]], target_str: str) -> Dict[str, Any]:
    chosen = history[0]
    for st in history:
        if st["time"] <= target_str:
            chosen = st
        else:
            break
    return chosen


def _find_future_threshold_time(
    history: List[Dict[str, Any]],
    now_str: str,
    predicate,
) -> Optional[str]:
    for st in history:
        if st["time"] >= now_str and predicate(st):
            return st["time"]
    return None


def recompute_spot_ice(spot: Dict[str, Any], now_ts: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    Runs the full season simulation across all 4 models from stored `ice_inputs` + `ice_reports`,
    updates `ice_state` cache in DB, and returns the unified spot summary.
    """
    ice_params = spot.get("ice")
    if not ice_params or not ice_params.get("enabled"):
        return None

    spot_id = spot["id"]
    if now_ts is None:
        now_ts = int(time.time())
    now_dt = msk_from_timestamp(now_ts)
    now_str = now_dt.strftime("%Y-%m-%dT%H:00")
    win_start_str = (now_dt - datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:00")
    win_end_str = (now_dt + datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:00")

    reports = get_ice_reports(spot_id, limit=200)
    # Chronological list of reports (ascending) for assimilation
    reports_asc = sorted(reports, key=lambda r: int(r.get("reported_at", 0) or 0))

    model_results: Dict[str, Dict[str, Any]] = {}
    reference_inputs: Optional[List[Dict[str, Any]]] = None

    for m_key in ICE_MODELS:
        inputs = get_ice_inputs(spot_id, m_key)
        if not inputs:
            continue
        if reference_inputs is None:
            reference_inputs = inputs

        history = run_season(inputs, ice_params, reports=reports_asc)
        if not history:
            continue

        cur_state = _pick_state_at_or_before(history, now_str)
        end_state = history[-1]

        freeze_time = _find_future_threshold_time(history, now_str, lambda s: s["phase"] == "B")
        reach_7_time = _find_future_threshold_time(history, now_str, lambda s: s["h_eff_cm"] >= 7.0)
        reach_15_time = _find_future_threshold_time(history, now_str, lambda s: s["h_eff_cm"] >= 15.0)

        window_series = [
            {
                "time": s["time"],
                "phase": s["phase"],
                "t_w": round(s["t_w"], 2),
                "h_black_cm": s["h_black_cm"],
                "h_white_cm": s["h_white_cm"],
                "h_s_cm": s["h_s_cm"],
                "h_eff_cm": s["h_eff_cm"],
            }
            for s in history
            if win_start_str <= s["time"] <= win_end_str
        ]

        input_temp_map = {h["time"]: h.get("t_air") for h in inputs}
        for row in window_series:
            row["t_air"] = input_temp_map.get(row["time"])

        model_summary = {
            "model": m_key,
            "label": ICE_MODEL_LABELS.get(m_key, m_key),
            "current": cur_state,
            "forecast_end": end_state,
            "freeze_time": freeze_time,
            "reach_7_time": reach_7_time,
            "reach_15_time": reach_15_time,
            "series": window_series,
        }
        save_ice_state(spot_id, m_key, now_ts, model_summary)
        model_results[m_key] = model_summary

    if not model_results:
        return None

    return _assemble_spot_ice_summary(
        spot=spot,
        model_results=model_results,
        reports=reports,
        reference_inputs=reference_inputs or [],
        now_ts=now_ts,
        computed_at=now_ts,
    )


def _format_public_author_name(raw_name: Optional[str]) -> str:
    """Returns first name only for public API/web UI, or 'Райдер' if absent/anonymous."""
    name = (raw_name or "").strip()
    if not name:
        return "Райдер"
    first = name.split()[0]
    if not first or re.fullmatch(r"id\d+", first, re.IGNORECASE) or first.lower() in ("участник", "аноним"):
        return "Райдер"
    return first


def _format_public_reports(
    reports: List[Dict[str, Any]],
    spot_id: Optional[str] = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """Formats ice reports for public API/website without peer_id or surname."""
    formatted: List[Dict[str, Any]] = []
    for rep in reports[:limit]:
        r_dt = msk_from_timestamp(int(rep["reported_at"]))
        formatted.append({
            "id": rep.get("id"),
            "spot_id": rep.get("spot_id") or spot_id,
            "author_name": _format_public_author_name(rep.get("author_name")),
            "reported_at": int(rep["reported_at"]),
            "time_msk": r_dt.strftime("%d.%m %H:%M"),
            "kind": rep.get("kind"),
            "value": rep.get("value"),
            "value2": rep.get("value2"),
            "value3": rep.get("value3"),
            "photo_url": rep.get("photo_url"),
        })
    return formatted


def _assemble_spot_ice_summary(
    spot: Dict[str, Any],
    model_results: Dict[str, Dict[str, Any]],
    reports: List[Dict[str, Any]],
    reference_inputs: Optional[List[Dict[str, Any]]],
    now_ts: int,
    computed_at: int,
    include_series: bool = True,
) -> Dict[str, Any]:
    spot_id = spot["id"]
    ice_params = spot.get("ice", {})

    cur_states = [mr["current"] for mr in model_results.values()]
    end_states = [mr["forecast_end"] for mr in model_results.values()]

    cur_t_w_vals = [float(s["t_w"]) for s in cur_states]
    cur_h_eff_vals = [float(s["h_eff_cm"]) for s in cur_states]
    cur_h_black_vals = [float(s["h_black_cm"]) for s in cur_states]
    cur_h_white_vals = [float(s["h_white_cm"]) for s in cur_states]
    cur_h_s_vals = [float(s["h_s_cm"]) for s in cur_states]
    end_h_eff_vals = [float(s["h_eff_cm"]) for s in end_states]

    # Pick representative median state by h_eff_cm (or t_w when open water)
    ranked_cur = sorted(cur_states, key=lambda s: (s["h_eff_cm"], -s["t_w"]))
    mid_state = dict(ranked_cur[len(ranked_cur) // 2])
    mid_state["t_w"] = round(statistics.median(cur_t_w_vals), 2)
    mid_state["h_eff_cm"] = round(statistics.median(cur_h_eff_vals), 1)
    mid_state["h_black_cm"] = round(statistics.median(cur_h_black_vals), 1)
    mid_state["h_white_cm"] = round(statistics.median(cur_h_white_vals), 1)
    mid_state["h_s_cm"] = round(statistics.median(cur_h_s_vals), 1)
    mid_state["bear_kg"] = round(3.5 * (mid_state["h_eff_cm"] ** 2), 1) if mid_state["h_eff_cm"] > 0 else 0.0
    mid_state["slush_flooding"] = any(bool(s.get("slush_flooding") or s.get("slush_recent")) for s in cur_states)
    div_candidates = [s.get("divergent_report") for s in cur_states if s.get("divergent_report")]
    if div_candidates:
        mid_state["divergent_report"] = div_candidates[0]

    freeze_dates = [mr["freeze_time"] for mr in model_results.values() if mr.get("freeze_time")]
    reach_7_dates = [mr["reach_7_time"] for mr in model_results.values() if mr.get("reach_7_time")]
    reach_15_dates = [mr["reach_15_time"] for mr in model_results.values() if mr.get("reach_15_time")]

    freeze_range = _format_date_range(freeze_dates)
    reach_7_range = _format_date_range(reach_7_dates)
    reach_15_range = _format_date_range(reach_15_dates)

    status = classify(
        mid_state,
        reports=reports,
        params=ice_params,
        now_ts=now_ts,
        inputs=reference_inputs,
        freeze_date_range=freeze_range,
    )
    if isinstance(status.get("report"), dict) and status["report"].get("reported_at") is not None:
        status["report"] = _format_public_reports([status["report"]], spot_id=spot_id, limit=1)[0]

    hourly_series = []
    per_model = {}
    formatted_reports: List[Dict[str, Any]] = []
    station_temp_bias = None

    if include_series:
        # Combine hourly series across models for chart rendering (-7d..+7d)
        by_time: Dict[str, List[Dict[str, Any]]] = {}
        for mr in model_results.values():
            for pt in mr.get("series", []):
                by_time.setdefault(pt["time"], []).append(pt)

        for t_val in sorted(by_time.keys()):
            pts = by_time[t_val]
            tw_list = [p["t_w"] for p in pts]
            he_list = [p["h_eff_cm"] for p in pts]
            ta_list = [p["t_air"] for p in pts if p.get("t_air") is not None]
            hourly_series.append({
                "time": t_val,
                "t_w_mid": round(statistics.median(tw_list), 2),
                "t_w_min": round(min(tw_list), 2),
                "t_w_max": round(max(tw_list), 2),
                "h_eff_mid_cm": round(statistics.median(he_list), 1),
                "h_eff_min_cm": round(min(he_list), 1),
                "h_eff_max_cm": round(max(he_list), 1),
                "t_air_mid": round(statistics.median(ta_list), 1) if ta_list else None,
            })

        for m_key, mr in model_results.items():
            c = mr["current"]
            per_model[m_key] = {
                "label": mr["label"],
                "phase": c["phase"],
                "t_w": round(c["t_w"], 2),
                "h_black_cm": round(c["h_black_cm"], 1),
                "h_white_cm": round(c["h_white_cm"], 1),
                "h_s_cm": round(c["h_s_cm"], 1),
                "h_eff_cm": round(c["h_eff_cm"], 1),
                "forecast_end_eff_cm": round(mr["forecast_end"]["h_eff_cm"], 1),
                "forecast_end_t_w": round(mr["forecast_end"]["t_w"], 2),
                "freeze_time": mr.get("freeze_time"),
                "reach_7_time": mr.get("reach_7_time"),
                "reach_15_time": mr.get("reach_15_time"),
            }

        formatted_reports = _format_public_reports(reports, spot_id=spot_id, limit=10)
        station_temp_bias = get_station_temp_bias(spot_id, days=7)

    return {
        "spot_id": spot_id,
        "spot_name": spot["name"],
        "water_body": spot.get("water_body", ""),
        "computed_at": computed_at,
        "params": ice_params,
        "status": status,
        "current": {
            "phase": mid_state["phase"],
            "t_w": round(mid_state["t_w"], 1),
            "t_w_range": [round(min(cur_t_w_vals), 1), round(max(cur_t_w_vals), 1)],
            "h_eff_cm": round(mid_state["h_eff_cm"], 1),
            "h_eff_range_cm": [round(min(cur_h_eff_vals), 1), round(max(cur_h_eff_vals), 1)],
            "h_black_cm": round(mid_state["h_black_cm"], 1),
            "h_white_cm": round(mid_state["h_white_cm"], 1),
            "h_s_cm": round(mid_state["h_s_cm"], 1),
            "bear_kg": mid_state["bear_kg"],
            "slush_note": status.get("slush_note"),
        },
        "forecast_7d": {
            "h_eff_range_cm": [round(min(end_h_eff_vals), 1), round(max(end_h_eff_vals), 1)],
            "t_w_range": [
                round(min(s["t_w"] for s in end_states), 1),
                round(max(s["t_w"] for s in end_states), 1),
            ],
            "freeze_date_range": freeze_range,
            "date_7cm_range": reach_7_range,
            "date_15cm_range": reach_15_range,
        },
        "models": per_model,
        "reports": formatted_reports,
        "station_temp_bias": station_temp_bias,
        "series": hourly_series,
        "disclaimer": DISCLAIMER_TEXT,
    }


def get_spot_ice_summary(
    spot_id: str,
    allow_compute: bool = True,
    include_series: bool = True,
) -> Optional[Dict[str, Any]]:
    """Loads cached ice summary from `ice_state` or computes it from `ice_inputs`."""
    spot = get_spot_by_id(spot_id)
    if not spot or not spot.get("ice", {}).get("enabled"):
        return None

    cached = get_ice_state(spot_id)
    now_ts = int(time.time())
    if cached:
        max_computed = max(v["computed_at"] for v in cached.values())
        model_results = {m: v["data"] for m, v in cached.items()}
        reports = get_ice_reports(spot_id, limit=50)
        # Re-read only the last 4d of reference inputs, and only if fresh reports exist for thaw validation
        fresh_cutoff_ts = now_ts - 3 * 86400
        has_recent_reports = any(int(r.get("reported_at", 0) or 0) >= fresh_cutoff_ts for r in reports)
        first_m = next(iter(model_results.keys()), None) if has_recent_reports else None
        if first_m:
            ref_start = (msk_from_timestamp(now_ts) - datetime.timedelta(days=4)).strftime("%Y-%m-%dT%H:00")
            ref_inputs = get_ice_inputs(spot_id, first_m, start_time=ref_start)
        else:
            ref_inputs = []
        # If reports changed more recently than cached computation, recompute cleanly
        latest_rep_ts = int(reports[0]["reported_at"]) if reports else 0
        if latest_rep_ts <= max_computed and (now_ts - max_computed) < 14400:
            return _assemble_spot_ice_summary(
                spot=spot,
                model_results=model_results,
                reports=reports,
                reference_inputs=ref_inputs,
                now_ts=now_ts,
                computed_at=max_computed,
                include_series=include_series,
            )

    if allow_compute:
        recomputed = recompute_spot_ice(spot, now_ts=now_ts)
        if recomputed:
            return recomputed

    return None


def get_spot_ice_detail(spot_id: str, allow_fetch: bool = False) -> Optional[Dict[str, Any]]:
    """
    Returns detailed ice summary for a spot.
    If no ice_inputs exist yet and `allow_fetch=True`, fetches Open-Meteo once cleanly.
    """
    spot = get_spot_by_id(spot_id)
    if not spot:
        return None
    if not spot.get("ice", {}).get("enabled"):
        return {
            "enabled": False,
            "spot_id": spot_id,
            "spot_name": spot["name"],
            "water_body": spot.get("water_body", ""),
            "message": "Для этого спота мониторинг льда и воды отключён.",
        }

    summary = get_spot_ice_summary(spot_id, allow_compute=True)
    if not summary and allow_fetch:
        try:
            if refresh_spot_ice_inputs(spot):
                summary = recompute_spot_ice(spot)
        except OpenMeteoRateLimitError as e:
            logger.warning(f"Open-Meteo HTTP 429 during on-demand ice fetch for {spot_id}: {e}")

    if not summary:
        return {
            "enabled": True,
            "spot_id": spot_id,
            "spot_name": spot["name"],
            "water_body": spot.get("water_body", ""),
            "params": spot.get("ice", {}),
            "status": None,
            "current": None,
            "models": {},
            "reports": _format_public_reports(get_ice_reports(spot_id, limit=10), spot_id=spot_id),
            "series": [],
            "disclaimer": DISCLAIMER_TEXT,
            "message": "Данные по льду обновляются, попробуйте через минуту.",
        }
    return {"enabled": True, **summary}


def get_all_ice_summaries() -> Dict[str, Any]:
    """Returns brief ice status cards for all ice-enabled water spots."""
    spots = load_spots()
    items = []
    for s in spots:
        if not s.get("ice", {}).get("enabled"):
            continue
        summary = get_spot_ice_summary(s["id"], allow_compute=True, include_series=False)
        if summary:
            items.append({
                "spot_id": summary["spot_id"],
                "spot_name": summary["spot_name"],
                "water_body": summary["water_body"],
                "exposure": summary["params"].get("exposure"),
                "current_risk": bool(summary["params"].get("current_risk")),
                "computed_at": summary["computed_at"],
                "status": summary["status"],
                "current": summary["current"],
                "forecast_7d": summary["forecast_7d"],
            })
        else:
            items.append({
                "spot_id": s["id"],
                "spot_name": s["name"],
                "water_body": s.get("water_body", ""),
                "exposure": s["ice"].get("exposure"),
                "current_risk": bool(s["ice"].get("current_risk")),
                "computed_at": None,
                "status": None,
                "current": None,
                "forecast_7d": None,
            })
    return {
        "spots": items,
        "disclaimer": DISCLAIMER_TEXT,
    }


def update_all_ice_spots(fetch_remote: bool = True) -> Dict[str, Any]:
    """
    Periodic (3h) job helper: downloads fresh inputs for ice-enabled spots and recomputes state.
    Sleeps 1s between spots; stops immediately on HTTP 429 until next scheduled run.
    Errors on a single spot do not block remaining spots.
    """
    spots = [s for s in load_spots() if s.get("ice", {}).get("enabled")]
    updated = 0
    failed = 0
    rate_limited = False
    summaries: Dict[str, Dict[str, Any]] = {}

    for idx, s in enumerate(spots):
        if fetch_remote and idx > 0:
            time.sleep(1.0)
        sid = s["id"]
        try:
            if fetch_remote:
                refresh_spot_ice_inputs(s)
            res = recompute_spot_ice(s)
            if res:
                summaries[sid] = res
                updated += 1
        except OpenMeteoRateLimitError as e:
            rate_limited = True
            failed += 1
            logger.warning(
                f"Open-Meteo HTTP 429 rate limit reached on spot {sid}; "
                f"stopping ice update cycle until next scheduled run: {e}"
            )
            break
        except Exception as e:
            failed += 1
            logger.error(f"Error updating ice data for spot {sid}: {e}", exc_info=True)

    return {
        "updated": updated,
        "failed": failed,
        "rate_limited": rate_limited,
        "summaries": summaries,
    }
