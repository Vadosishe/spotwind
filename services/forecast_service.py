import urllib.request
import json
import math
import time
import logging
import sys
from pathlib import Path
from typing import List, Dict, Any, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from collections import defaultdict
from config import load_spots, get_spot_by_id
from db import save_forecasts, get_latest_forecast_snapshots, save_forecast_verification

logger = logging.getLogger("forecast_service")

# In-memory TTL cache for forecast responses to prevent Open-Meteo 503 throttling
FORECAST_CACHE: Dict[str, Any] = {}
FORECAST_CACHE_TTL = 900  # 15 minutes

# 4 Reliable core models (ECMWF IFS, ECMWF AIFS AI, DWD ICON, NOAA GFS)
MODEL_NAMES = {
    "ecmwf_ifs025": "ECMWF IFS (Красный Windy)",
    "ecmwf_aifs025_single": "ECMWF AIFS (ИИ Нейросеть)",
    "icon_seamless": "DWD ICON (Германия)",
    "gfs_seamless": "NOAA GFS (США)"
}

def dir_to_compass(deg: float) -> str:
    val = int((deg / 22.5) + 0.5)
    arr = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"]
    return arr[(val % 16)]

def circular_mean_direction(deg_list: List[float]) -> float:
    if not deg_list:
        return 0.0
    sin_sum = sum(math.sin(math.radians(d)) for d in deg_list)
    cos_sum = sum(math.cos(math.radians(d)) for d in deg_list)
    mean_rad = math.atan2(sin_sum, cos_sum)
    mean_deg = math.degrees(mean_rad)
    return (mean_deg + 360.0) % 360.0

def evaluate_shore_safety(wind_dir_deg: float, shore_facing_deg: Optional[float]) -> Dict[str, str]:
    if shore_facing_deg is None:
        return {"type": "unknown", "label": "Ориентация берега не задана", "safety": "neutral", "color": "#94a3b8"}

    diff = abs(wind_dir_deg - shore_facing_deg) % 360
    if diff > 180:
        diff = 360 - diff

    if diff <= 35:
        return {
            "type": "onshore",
            "label": "К берегу (Onshore)",
            "safety": "safe",
            "color": "#eab308",
            "description": "Ветер направлен к берегу. Безопасно для возвращения на сушу, возможен прибой."
        }
    elif 35 < diff <= 65:
        return {
            "type": "side_on",
            "label": "Под углом к берегу (Side-onshore)",
            "safety": "ideal",
            "color": "#10b981",
            "description": "Идеальный и безопасный курс: комфортное катание и надежный возврат к берегу."
        }
    elif 65 < diff <= 115:
        return {
            "type": "sideshore",
            "label": "Вдоль берега (Sideshore)",
            "safety": "ideal",
            "color": "#10b981",
            "description": "Ветер направлен параллельно береговой линии. Классическое комфортное направление."
        }
    elif 115 < diff <= 145:
        return {
            "type": "side_off",
            "label": "Под углом от берега (Side-offshore)",
            "safety": "caution",
            "color": "#f97316",
            "description": "Ветер под углом относит от суши. Требуется повышенное внимание и уверенный возврат."
        }
    else:
        return {
            "type": "offshore",
            "label": "От берега (Offshore)",
            "safety": "danger",
            "color": "#ef4444",
            "description": "Ветер направлен от берега в открытую воду. Высокий риск уноса! Не кататься без страховки."
        }

def calculate_wind_quality(avg_speed: float, max_gust: float) -> Dict[str, Any]:
    if avg_speed <= 0.5:
        return {"gust_factor": 1.0, "label": "Штиль", "color": "#94a3b8"}
    gf = max_gust / avg_speed
    if gf < 1.30:
        return {"gust_factor": round(gf, 2), "label": "Ровный (ламинарный)", "color": "#10b981"}
    elif gf <= 1.55:
        return {"gust_factor": round(gf, 2), "label": "Умеренно порывистый", "color": "#38bdf8"}
    else:
        return {"gust_factor": round(gf, 2), "label": "Порывистый", "color": "#f59e0b"}

def calculate_felt_wind(wind_speed: float, temp_c: Optional[float]) -> float:
    """Adjusts wind speed for air density (cold air carries more force)."""
    if temp_c is None:
        return wind_speed
    kelvin = temp_c + 273.15
    if kelvin <= 0:
        return wind_speed
    density_factor = math.sqrt(288.15 / kelvin)
    return round(wind_speed * density_factor, 1)

def calculate_wind_chill(temp_c: Optional[float], wind_speed_ms: float) -> Optional[float]:
    if temp_c is None:
        return None
    if temp_c > 10.0 or wind_speed_ms < 1.3:
        return round(temp_c, 1)
    v_kmh = wind_speed_ms * 3.6
    chill = 13.12 + 0.6215 * temp_c - 11.37 * (v_kmh ** 0.16) + 0.3965 * temp_c * (v_kmh ** 0.16)
    return round(chill, 1)

def fetch_spot_forecast(lat: float, lon: float) -> Optional[Dict[str, Any]]:
    models_arg = "ecmwf_ifs025,ecmwf_aifs025_single,icon_seamless,gfs_seamless"
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        f"&hourly=wind_speed_10m,wind_gusts_10m,wind_direction_10m,temperature_2m,precipitation,weather_code"
        f"&models={models_arg}&past_days=3&wind_speed_unit=ms&timezone=Europe%2FMoscow"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "WindForecastBot/2.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            if attempt == 0:
                time.sleep(1.0)
                continue
            logger.error(f"Failed to fetch forecast from Open-Meteo for {lat},{lon}: {e}")
    return None

def process_forecast_data(raw_data: Dict[str, Any], shore_facing_deg: Optional[float] = None) -> List[Dict[str, Any]]:
    hourly = raw_data.get("hourly", {})
    times = hourly.get("time", [])
    if not times:
        return []

    result = []
    prev_speed = None
    prev_dir = None

    for i, t_str in enumerate(times):
        models = {}
        speeds = []
        gusts = []
        dirs = []
        temps = []
        precips = []
        w_codes = []

        for m_key, m_label in MODEL_NAMES.items():
            sp_key = f"wind_speed_10m_{m_key}"
            gu_key = f"wind_gusts_10m_{m_key}"
            di_key = f"wind_direction_10m_{m_key}"
            te_key = f"temperature_2m_{m_key}"
            pr_key = f"precipitation_{m_key}"
            wc_key = f"weather_code_{m_key}"

            sp = hourly.get(sp_key, [None])[i]
            gu = hourly.get(gu_key, [None])[i]
            di = hourly.get(di_key, [None])[i]
            te = hourly.get(te_key, [None])[i]
            pr = hourly.get(pr_key, [None])[i]
            wc = hourly.get(wc_key, [None])[i]

            if sp is not None:
                models[m_key] = {
                    "label": m_label,
                    "wind_speed": float(sp),
                    "wind_gust": float(gu) if gu is not None else float(sp),
                    "wind_dir": float(di) if di is not None else 0.0,
                    "wind_dir_compass": dir_to_compass(float(di)) if di is not None else "",
                    "temperature": float(te) if te is not None else None,
                    "precipitation": float(pr) if pr is not None else 0.0,
                    "weather_code": int(wc) if wc is not None else 0
                }
                speeds.append(float(sp))
                if gu is not None:
                    gusts.append(float(gu))
                if di is not None:
                    dirs.append(float(di))
                if te is not None:
                    temps.append(float(te))
                if pr is not None:
                    precips.append(float(pr))
                if wc is not None:
                    w_codes.append(int(wc))

        if not speeds:
            continue

        avg_speed = sum(speeds) / len(speeds)
        max_gust = max(gusts) if gusts else avg_speed
        mean_dir = circular_mean_direction(dirs)
        spread = max(speeds) - min(speeds)

        avg_precip = round(sum(precips) / len(precips), 2) if precips else 0.0
        primary_w_code = max(set(w_codes), key=w_codes.count) if w_codes else 0

        # Cloud front / Squall detection ("прилетит кирпич")
        # Triggered by convective weather (rain/thunderstorms) combined with significant gusts
        is_squall_risk = False
        squall_label = None
        if (avg_precip >= 0.8 or primary_w_code in [80, 81, 82, 95, 96, 99]) and (max_gust - avg_speed >= 3.2 or max_gust >= 10.0):
            is_squall_risk = True
            if primary_w_code in [95, 96, 99]:
                squall_label = "Грозовой фронт («кирпич»)"
            else:
                squall_label = "Ливневый шквал (туча)"

        if spread < 1.5:
            agreement = "high"
            agreement_color = "#10b981"
            agreement_label = "Модели согласны"
        elif spread <= 3.0:
            agreement = "medium"
            agreement_color = "#f59e0b"
            agreement_label = "Умеренные расхождения"
        else:
            agreement = "low"
            agreement_color = "#ef4444"
            agreement_label = "Высокий разброс моделей"

        is_zakison = False
        if prev_speed is not None and (prev_speed - avg_speed) >= 3.0:
            is_zakison = True

        is_shift = False
        if prev_dir is not None:
            diff = abs(mean_dir - prev_dir)
            if diff > 180:
                diff = 360 - diff
            if diff >= 45.0:
                is_shift = True

        prev_speed = avg_speed
        prev_dir = mean_dir

        mean_temp = round(sum(temps)/len(temps), 1) if temps else None
        quality = calculate_wind_quality(avg_speed, max_gust)
        shore_safety = evaluate_shore_safety(mean_dir, shore_facing_deg)
        chill_temp = calculate_wind_chill(mean_temp, avg_speed)

        # Physical minimum wind estimate
        min_wind = max(0.5, round(2 * avg_speed - max_gust, 1))

        result.append({
            "target_time": t_str,
            "models": models,
            "consensus": {
                "wind_speed": round(avg_speed, 1),
                "wind_gust": round(max_gust, 1),
                "wind_min": min_wind,
                "wind_dir": round(mean_dir, 0),
                "wind_dir_compass": dir_to_compass(mean_dir),
                "speed_spread": round(spread, 1),
                "agreement": agreement,
                "agreement_color": agreement_color,
                "agreement_label": agreement_label,
                "is_zakison": is_zakison,
                "is_shift": is_shift,
                "wind_quality": quality,
                "shore_safety": shore_safety,
                "temperature": mean_temp,
                "wind_chill": chill_temp,
                "precipitation": avg_precip,
                "weather_code": primary_w_code,
                "squall_risk": is_squall_risk,
                "squall_label": squall_label
            }
        })

    return result

def process_forecast_snapshots(snapshots: List[Dict[str, Any]], shore_facing_deg: Optional[float] = None) -> List[Dict[str, Any]]:
    """Reconstructs the full forecast format from stored database snapshots."""
    if not snapshots:
        return []

    by_time = defaultdict(dict)
    for row in snapshots:
        t_str = row["target_time"]
        m_key = row["model"]
        by_time[t_str][m_key] = row

    sorted_times = sorted(by_time.keys())
    result = []
    prev_speed = None
    prev_dir = None

    for t_str in sorted_times:
        time_models = by_time[t_str]
        models = {}
        speeds = []
        gusts = []
        dirs = []
        temps = []
        precips = []
        w_codes = []

        for m_key, m_label in MODEL_NAMES.items():
            if m_key in time_models:
                row = time_models[m_key]
                sp = row["wind_speed"]
                gu = row.get("wind_gust")
                di = row.get("wind_dir", 0.0)
                te = row.get("temperature")
                pr = row.get("precipitation", 0.0)
                wc = row.get("weather_code", 0)

                if sp is not None:
                    models[m_key] = {
                        "label": m_label,
                        "wind_speed": float(sp),
                        "wind_gust": float(gu) if gu is not None else float(sp),
                        "wind_dir": float(di) if di is not None else 0.0,
                        "wind_dir_compass": dir_to_compass(float(di)) if di is not None else "",
                        "temperature": float(te) if te is not None else None,
                        "precipitation": float(pr) if pr is not None else 0.0,
                        "weather_code": int(wc) if wc is not None else 0
                    }
                    speeds.append(float(sp))
                    if gu is not None:
                        gusts.append(float(gu))
                    if di is not None:
                        dirs.append(float(di))
                    if te is not None:
                        temps.append(float(te))
                    if pr is not None:
                        precips.append(float(pr))
                    if wc is not None:
                        w_codes.append(int(wc))

        if not speeds:
            continue

        avg_speed = sum(speeds) / len(speeds)
        max_gust = max(gusts) if gusts else avg_speed
        mean_dir = circular_mean_direction(dirs)
        spread = max(speeds) - min(speeds)

        if spread < 1.5:
            agreement = "high"
            agreement_color = "#10b981"
            agreement_label = "Модели согласны"
        elif spread <= 3.0:
            agreement = "medium"
            agreement_color = "#f59e0b"
            agreement_label = "Умеренные расхождения"
        else:
            agreement = "low"
            agreement_color = "#ef4444"
            agreement_label = "Высокий разброс моделей"

        is_zakison = False
        if prev_speed is not None and (prev_speed - avg_speed) >= 3.0:
            is_zakison = True

        is_shift = False
        if prev_dir is not None:
            diff = abs(mean_dir - prev_dir)
            if diff > 180:
                diff = 360 - diff
            if diff >= 45.0:
                is_shift = True

        prev_speed = avg_speed
        prev_dir = mean_dir

        mean_temp = round(sum(temps)/len(temps), 1) if temps else None
        quality = calculate_wind_quality(avg_speed, max_gust)
        shore_safety = evaluate_shore_safety(mean_dir, shore_facing_deg)
        chill_temp = calculate_wind_chill(mean_temp, avg_speed)
        min_wind = max(0.5, round(2 * avg_speed - max_gust, 1))

        avg_precip = round(sum(precips) / len(precips), 2) if precips else 0.0
        primary_w_code = max(set(w_codes), key=w_codes.count) if w_codes else 0

        # Convective storm / Squall detection for fallback snapshots
        is_squall_risk = False
        squall_label = None
        if (avg_precip >= 0.8 or primary_w_code in [80, 81, 82, 95, 96, 99]) and (max_gust - avg_speed >= 3.2 or max_gust >= 10.0):
            is_squall_risk = True
            if primary_w_code in [95, 96, 99]:
                squall_label = "Грозовой фронт («кирпич»)"
            else:
                squall_label = "Ливневый шквал (туча)"

        result.append({
            "target_time": t_str,
            "models": models,
            "consensus": {
                "wind_speed": round(avg_speed, 1),
                "wind_gust": round(max_gust, 1),
                "wind_min": min_wind,
                "wind_dir": round(mean_dir, 0),
                "wind_dir_compass": dir_to_compass(mean_dir),
                "speed_spread": round(spread, 1),
                "agreement": agreement,
                "agreement_color": agreement_color,
                "agreement_label": agreement_label,
                "is_zakison": is_zakison,
                "is_shift": is_shift,
                "wind_quality": quality,
                "shore_safety": shore_safety,
                "temperature": mean_temp,
                "wind_chill": chill_temp,
                "precipitation": avg_precip,
                "weather_code": primary_w_code,
                "squall_risk": is_squall_risk,
                "squall_label": squall_label
            }
        })

    return result

def update_spot_forecast(spot_id: str, force: bool = False) -> Optional[List[Dict[str, Any]]]:
    spot = get_spot_by_id(spot_id)
    if not spot:
        return None

    now_ts = time.time()
    if not force and spot_id in FORECAST_CACHE:
        cached_ts, cached_data = FORECAST_CACHE[spot_id]
        if (now_ts - cached_ts) < FORECAST_CACHE_TTL:
            return cached_data

    shore_deg = spot.get("shore_facing_deg")
    raw = fetch_spot_forecast(spot["latitude"], spot["longitude"])
    if raw:
        processed = process_forecast_data(raw, shore_facing_deg=shore_deg)
        fetch_ts = int(now_ts)

        db_rows = []
        for hour in processed:
            t_target = hour["target_time"]
            for m_key, m_val in hour["models"].items():
                db_rows.append({
                    "target_time": t_target,
                    "model": m_key,
                    "wind_speed": m_val["wind_speed"],
                    "wind_gust": m_val.get("wind_gust"),
                    "wind_dir": m_val["wind_dir"],
                    "temperature": m_val.get("temperature"),
                    "precipitation": m_val.get("precipitation", 0.0),
                    "weather_code": m_val.get("weather_code", 0)
                })

        try:
            save_forecasts(spot_id, fetch_ts, db_rows)
            save_forecast_verification(spot_id, fetch_ts, db_rows)
        except Exception as e:
            logger.warning(f"Error saving forecast snapshots/verification for {spot_id}: {e}")

        FORECAST_CACHE[spot_id] = (now_ts, processed)
        return processed

    # Fallback to SQLite cached snapshots if Open-Meteo failed (503 / timeout)
    logger.warning(f"Open-Meteo unavailable for {spot_id}, checking SQLite snapshot fallback...")
    try:
        snapshots = get_latest_forecast_snapshots(spot_id)
        if snapshots:
            processed = process_forecast_snapshots(snapshots, shore_facing_deg=shore_deg)
            if processed:
                # Cache fallback for 5 minutes so we don't spam Open-Meteo on every single hit
                FORECAST_CACHE[spot_id] = (now_ts - (FORECAST_CACHE_TTL - 300), processed)
                logger.info(f"Successfully recovered forecast for {spot_id} from SQLite snapshots ({len(processed)} hours)")
                return processed
    except Exception as e:
        logger.error(f"Error restoring forecast snapshots for {spot_id}: {e}")

    # Last resort: return expired in-memory cache if available
    if spot_id in FORECAST_CACHE:
        logger.warning(f"Returning stale in-memory forecast cache for {spot_id}")
        return FORECAST_CACHE[spot_id][1]

    return None

def update_all_forecasts():
    spots = load_spots()
    for s in spots:
        try:
            update_spot_forecast(s["id"], force=True)
            time.sleep(0.5)
        except Exception as e:
            logger.error(f"Error updating forecast for {s['id']}: {e}")
