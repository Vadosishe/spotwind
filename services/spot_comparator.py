import datetime
from typing import Dict, Any, List, Optional
from config import load_spots, get_spot_by_id, get_msk_now
from db import get_latest_station_reading
from services.forecast_service import update_spot_forecast, evaluate_shore_safety, dir_to_compass

def is_water_spot(spot: Dict[str, Any]) -> bool:
    """Checks if the spot is an actual water spot with a shoreline."""
    if not spot:
        return False
    if spot.get("water_body") == "Суша / Аэродром":
        return False
    if spot.get("shore_facing_deg") is None:
        return False
    return True

def compare_spots_today() -> Dict[str, Any]:
    """
    Checks all water-related spots and ranks them for riding.
    Returns the Top-5 spots based on wind speed, gusts, and shore safety.
    """
    now_dt = get_msk_now()
    all_spots = load_spots()
    water_spots = [s for s in all_spots if is_water_spot(s)]
    results = []

    for spot in water_spots:
        sid = spot["id"]
        reading = get_latest_station_reading(sid)
        has_live = reading and not reading.get("is_stale", False)

        fc = update_spot_forecast(sid)
        if not fc and not reading:
            continue

        near_fc = None
        if fc:
            min_diff = datetime.timedelta(days=999)
            for r in fc:
                try:
                    rdt = datetime.datetime.fromisoformat(r["target_time"])
                    diff = abs(rdt - now_dt)
                    if diff < min_diff:
                        min_diff = diff
                        near_fc = r["consensus"]
                except Exception:
                    pass
            if not near_fc:
                near_fc = fc[0]["consensus"]

        if not near_fc and not reading:
            continue

        spd = reading["wind_avg"] if has_live else (near_fc["wind_speed"] if near_fc else 0.0)
        gst = reading["wind_max"] if has_live else (near_fc["wind_gust"] if near_fc else spd)
        wdir = reading["wind_dir"] if has_live else (near_fc["wind_dir"] if near_fc else 0.0)
        wdir_compass = dir_to_compass(wdir)

        shore = evaluate_shore_safety(wdir, spot.get("shore_facing_deg"))

        # Scoring
        base_score = min(spd, 15.0) * 7.0
        if spd < 4.0:
            base_score -= 35
        elif spd < 5.0:
            base_score -= 15
        elif spd >= 6.5:
            base_score += 15

        if shore["safety"] == "ideal":
            safety_score = 30
            shore_status = "Под углом к берегу (Side-on)"
            verdict = "Отлично"
            badge_color = "#10b981"
        elif shore["safety"] == "safe":
            safety_score = 20
            shore_status = "Вдоль берега / Прижим"
            verdict = "Подходит"
            badge_color = "#38bdf8"
        elif shore["safety"] == "caution":
            safety_score = -10
            shore_status = "Под углом от берега"
            verdict = "С осторожностью"
            badge_color = "#f59e0b"
        else: # danger (offshore)
            safety_score = -60
            shore_status = "Отжимной в море (Offshore)"
            verdict = "Опасно (отжим)"
            badge_color = "#ef4444"

        if spd < 4.5 and verdict in ["Отлично", "Подходит"]:
            verdict = "Слабый ветер"
            badge_color = "#94a3b8"

        # Sensor verification bonus
        sensor_bonus = 8 if has_live else 0
        total_score = round(base_score + safety_score + sensor_bonus, 1)

        results.append({
            "spot_id": spot["id"],
            "name": spot["name"],
            "water_body": spot.get("water_body", ""),
            "speed": round(spd, 1),
            "gust": round(gst, 1),
            "wind_dir": int(wdir),
            "wind_dir_compass": wdir_compass,
            "has_live": has_live,
            "shore_status": shore_status,
            "shore_safety": shore["safety"],
            "verdict": verdict,
            "badge_color": badge_color,
            "score": total_score
        })

    results.sort(key=lambda x: x["score"], reverse=True)
    top_5 = results[:5]
    top_spot = results[0] if results else None

    return {
        "timestamp": int(now_dt.timestamp()),
        "time_str": now_dt.strftime("%H:%M"),
        "top_spot": top_spot,
        "top_5": top_5,
        "spots": top_5,
        "all_water_spots": results
    }

def format_spot_comparison_text(comp: Dict[str, Any]) -> str:
    spots = comp.get("top_5", comp.get("spots", []))
    if not spots:
        return "⚠️ Не удалось собрать данные по водным спотам."

    lines = [f"🏄 ТОП-5 СПОТОВ ДЛЯ КАТАНИЯ ({comp['time_str']} МСК):\n"]
    for i, s in enumerate(spots[:5], 1):
        src_tag = "1chip датчик" if s["has_live"] else "модели"
        lines.append(f"{i}. {s['name']} ({s['water_body']})")
        lines.append(f"   Ветер: {s['speed']:.1f} м/с (порывы {s['gust']:.1f}) · {s['wind_dir_compass']} {s['wind_dir']}° [{src_tag}]")
        lines.append(f"   К берегу: {s['shore_status']} · {s['verdict']}")
        lines.append("")

    return "\n".join(lines).strip()
