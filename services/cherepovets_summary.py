import time
import datetime
from typing import Dict, Any, List, Optional
import math
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

if sys.stdout:
    sys.stdout.reconfigure(encoding='utf-8')

from config import load_spots, get_spot_by_id, get_msk_now
from services.forecast_service import update_spot_forecast, evaluate_shore_safety, dir_to_compass
from db import get_latest_station_reading

CHEREPOVETS_SPOT_IDS = [
    "polyana",
    "vichelovo",
    "gorodishhe",
    "kostyaevka",
    "myaksa",
    "kostinskoe",
    "sheksna_city",
    "sheksna_reservoir",
    "suda_mouth"
]

def get_cherepovets_summary() -> Dict[str, Any]:
    """
    Aggregates multi-model forecasts and live sensors across all Cherepovets spots
    to produce a comprehensive executive verdict:
    1. Overall day riding status (green/yellow/red)
    2. Best time window
    3. Spot ranking (top recommended spots vs spots to avoid)
    4. Recommended gear sizes (80kg rider)
    5. Real-time comparison: Water (Polyana) vs Land (Airport ULWC)
    """
    now = get_msk_now()
    all_spots = {s["id"]: s for s in load_spots()}

    # 1. Base forecast for Polyana (key water spot)
    polyana_forecast = update_spot_forecast("polyana")
    if not polyana_forecast:
        return {"error": "Не удалось получить прогноз для Череповца"}

    # Filter daylight hours for today (or next 24h)
    next_24h = []
    for row in polyana_forecast:
        dt = datetime.datetime.fromisoformat(row["target_time"])
        if dt >= now - datetime.timedelta(hours=1) and len(next_24h) < 24:
            next_24h.append(row)

    if not next_24h:
        next_24h = polyana_forecast[:24]

    # Find daylight hours (08:00 - 21:00)
    daylight_rows = []
    for r in next_24h:
        dt = datetime.datetime.fromisoformat(r["target_time"])
        if 8 <= dt.hour <= 21:
            daylight_rows.append(r)

    eval_rows = daylight_rows if daylight_rows else next_24h[:12]

    # Find peak and average speeds
    speeds = [r["consensus"]["wind_speed"] for r in eval_rows]
    gusts = [r["consensus"]["wind_gust"] for r in eval_rows]
    max_spd = max(speeds) if speeds else 0.0
    max_gst = max(gusts) if gusts else max_spd
    avg_day_spd = round(sum(speeds) / len(speeds), 1) if speeds else 0.0

    # Determine Best Window
    good_indices = [i for i, spd in enumerate(speeds) if spd >= 5.5]
    if good_indices and len(good_indices) > 1:
        start_dt = datetime.datetime.fromisoformat(eval_rows[good_indices[0]]["target_time"])
        end_dt = datetime.datetime.fromisoformat(eval_rows[good_indices[-1]]["target_time"])
        window_str = f"{start_dt.strftime('%H:00')} – {end_dt.strftime('%H:00')}"
        win_rows = [eval_rows[i] for i in good_indices]
    else:
        # Top 3-hour window around peak
        peak_idx = speeds.index(max_spd) if speeds else 0
        p_start = max(0, peak_idx - 1)
        p_end = min(len(eval_rows) - 1, peak_idx + 1)
        start_dt = datetime.datetime.fromisoformat(eval_rows[p_start]["target_time"])
        end_dt = datetime.datetime.fromisoformat(eval_rows[p_end]["target_time"])
        if start_dt.strftime('%H:00') != end_dt.strftime('%H:00'):
            window_str = f"{start_dt.strftime('%H:00')} – {end_dt.strftime('%H:00')}"
        else:
            window_str = f"около {start_dt.strftime('%H:00')}"
        win_rows = eval_rows[p_start:p_end+1]

    # Dominant wind direction in the best window
    win_dirs = [r["consensus"]["wind_dir"] for r in win_rows]
    if win_dirs:
        sin_sum = sum(math.sin(math.radians(d)) for d in win_dirs)
        cos_sum = sum(math.cos(math.radians(d)) for d in win_dirs)
        dom_dir_deg = round((math.degrees(math.atan2(sin_sum, cos_sum)) + 360.0) % 360.0, 0)
    else:
        dom_dir_deg = eval_rows[0]["consensus"]["wind_dir"]

    dom_compass = dir_to_compass(dom_dir_deg)

    # 2. Overall Status
    if max_spd >= 14.0 or max_gst >= 18.0:
        status_code = "storm"
        status_title = "ШТОРМ / ПЕРЕДОЗ"
        status_badge = "bg-purple-950 text-purple-300 border-purple-800"
        status_color = "#a855f7"
        status_icon = "fa-triangle-exclamation"
    elif max_spd >= 6.5 and len(good_indices) >= 2:
        status_code = "riding"
        status_title = "КАТАЛКА ЕСТЬ"
        status_badge = "bg-emerald-950 text-emerald-300 border-emerald-800"
        status_color = "#10b981"
        status_icon = "fa-circle-check"
    elif max_spd >= 4.8:
        status_code = "lightwind"
        status_title = "ЛАЙТВИНД / ПОГРАНИЧНЫЙ"
        status_badge = "bg-amber-950 text-amber-300 border-amber-800"
        status_color = "#f59e0b"
        status_icon = "fa-wind"
    else:
        status_code = "calm"
        status_title = "ШТИЛЬ (НЕТ ВЕТРА)"
        status_badge = "bg-slate-800 text-slate-400 border-slate-700"
        status_color = "#64748b"
        status_icon = "fa-circle-pause"

    # 3. Spot Recommender for Cherepovets
    recommended_spots = []
    caution_spots = []
    danger_spots = []

    for sid in CHEREPOVETS_SPOT_IDS:
        s = all_spots.get(sid)
        if not s:
            continue
        shore_eval = evaluate_shore_safety(dom_dir_deg, s.get("shore_facing_deg"))
        s_info = {
            "id": s["id"],
            "name": s["name"],
            "water_body": s["water_body"],
            "safety_type": shore_eval["type"],
            "safety_label": shore_eval["label"],
            "safety_color": shore_eval["color"],
            "description": shore_eval["description"]
        }
        if shore_eval["safety"] == "ideal":
            recommended_spots.append(s_info)
        elif shore_eval["safety"] == "safe":
            recommended_spots.append(s_info)
        elif shore_eval["safety"] == "caution":
            caution_spots.append(s_info)
        elif shore_eval["safety"] == "danger":
            danger_spots.append(s_info)

    # 4. Gear Calculator (for 80kg rider at max_spd)
    ref_spd = max_spd if max_spd > 0 else 5.0
    # Twintip kite
    twintip_kite = round(min(17.0, max(6.0, (135.0 / ref_spd))), 0)
    # Wingfoil wing & foil
    wing_size = round(min(7.0, max(2.8, (27.0 / ref_spd))), 1)
    if ref_spd >= 10.0:
        foil_size = "900–1050 см²"
    elif ref_spd >= 7.0:
        foil_size = "1100–1350 см²"
    else:
        foil_size = "1500–1800 см² (лайтвинд)"
    # Kitefoil
    kitefoil_size = round(min(12.0, max(3.5, (60.0 / ref_spd))), 0)

    gear = {
        "rider_weight_kg": 80,
        "kite_twintip": f"{int(twintip_kite)} м²",
        "wingfoil": f"{wing_size} м²",
        "wing_foil_area": foil_size,
        "kite_foil": f"{int(kitefoil_size)} м²"
    }

    # 5. Live Comparison: Water (Polyana 0340) vs Land (Airport ULWC)
    polyana_live = get_latest_station_reading("polyana")
    airport_live = get_latest_station_reading("airport_cherepovets")

    live_comparison = {}
    if polyana_live:
        live_comparison["water_polyana"] = {
            "speed": polyana_live["wind_avg"],
            "gust": polyana_live["wind_max"],
            "dir": polyana_live["wind_dir"],
            "dir_compass": dir_to_compass(polyana_live["wind_dir"]),
            "temp": polyana_live.get("temperature"),
            "timestamp": polyana_live["timestamp"]
        }
    if airport_live:
        live_comparison["land_airport"] = {
            "speed": airport_live["wind_avg"],
            "gust": airport_live["wind_max"],
            "dir": airport_live["wind_dir"],
            "dir_compass": dir_to_compass(airport_live["wind_dir"]),
            "temp": airport_live.get("temperature"),
            "timestamp": airport_live["timestamp"]
        }

    if polyana_live and airport_live:
        water_spd = polyana_live["wind_avg"]
        land_spd = airport_live["wind_avg"]
        diff = round(water_spd - land_spd, 1)
        diff_str = f"+{diff} м/с на воде" if diff >= 0 else f"{diff} м/с"
        live_comparison["water_acceleration"] = {
            "diff_ms": diff,
            "label": diff_str,
            "comment": "Разгон ветра над гладью Рыбинского водохранилища" if diff > 0 else "Ветер на суше сопоставим с водой"
        }

    # 6. Confidence and Models Summary
    spreads = [r["consensus"]["speed_spread"] for r in win_rows]
    avg_spread = round(sum(spreads) / len(spreads), 1) if spreads else 1.0
    if avg_spread <= 1.5:
        confidence = {"level": "high", "label": "Высокая (модели единогласны)", "pct": 90, "color": "#10b981"}
    elif avg_spread <= 3.0:
        confidence = {"level": "medium", "label": "Умеренная (небольшие расхождения)", "pct": 75, "color": "#f59e0b"}
    else:
        confidence = {"level": "low", "label": "Низкая (модели расходятся)", "pct": 50, "color": "#ef4444"}

    # Human verdict phrase
    if status_code == "riding":
        human_verdict = (
            f"Отличные условия в окне {window_str}. "
            f"Ожидается {round(max_spd*0.8, 1)}–{max_spd} м/с с порывами до {max_gst} м/с, направление {dom_compass}. "
            f"Рекомендуемые споты: {', '.join([s['name'] for s in recommended_spots[:2]])}."
        )
    elif status_code == "lightwind":
        human_verdict = (
            f"Пограничный ветер в окне {window_str} (максимум {max_spd} м/с, порывы {max_gst} м/с). "
            f"Подойдет для вингфойла, гидрофойла и больших кайтов. Лучший берег: {', '.join([s['name'] for s in recommended_spots[:2]])}."
        )
    elif status_code == "storm":
        human_verdict = (
            f"Штормовое предупреждение: ветер до {max_spd} м/с, шквалы до {max_gst} м/с! "
            f"Катание только для опытных райдеров на штормовых размерах снаряжения."
        )
    else:
        human_verdict = f"Ветер слабый (до {max_spd} м/с), устойчивой ветровой тяги для глиссирования нет."

    return {
        "status": {
            "code": status_code,
            "title": status_title,
            "badge_class": status_badge,
            "color": status_color,
            "icon": status_icon
        },
        "best_window": {
            "window_str": window_str,
            "peak_speed": max_spd,
            "peak_gust": max_gst,
            "dominant_direction": dom_compass,
            "dominant_deg": dom_dir_deg
        },
        "spot_recommendations": {
            "top": recommended_spots,
            "caution": caution_spots,
            "danger": danger_spots
        },
        "gear": gear,
        "live_comparison": live_comparison,
        "confidence": confidence,
        "human_verdict": human_verdict,
        "generated_at": now.strftime("%H:%M")
    }

if __name__ == "__main__":
    from pprint import pprint
    res = get_cherepovets_summary()
    pprint(res)
