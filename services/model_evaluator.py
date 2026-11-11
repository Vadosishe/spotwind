import time
import datetime
import math
import sys
from pathlib import Path
from typing import Dict, Any, List

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import get_connection, get_latest_forecast_snapshots
from config import get_spot_by_id

def evaluate_models_for_spot(spot_id: str, days: int = 3) -> Dict[str, Any]:
    """
    Compares archived forecasts vs actual station readings.
    Calculates MAE, Bias (overestimating vs underestimating), and ranking.
    """
    spot = get_spot_by_id(spot_id)
    if not spot or not spot.get("station_id"):
        return {"error": "У спота нет привязанной метеостанции"}

    station_id = spot["station_id"]
    cutoff_ts = int(time.time()) - (days * 86400)

    conn = get_connection()
    cursor = conn.cursor()

    # Get hourly aggregated actual readings
    # strftime('%Y-%m-%dT%H:00', datetime(timestamp, 'unixepoch', 'localtime'))
    cursor.execute("""
        SELECT 
            strftime('%Y-%m-%dT%H:00', datetime(timestamp, 'unixepoch', '+3 hours')) as hour_str,
            AVG(wind_avg) as actual_avg,
            MAX(wind_max) as actual_gust
        FROM station_readings
        WHERE station_id = ? AND timestamp >= ?
        GROUP BY hour_str
        ORDER BY hour_str ASC
    """, (station_id, cutoff_ts))
    actual_rows = {row["hour_str"]: {"avg": row["actual_avg"], "gust": row["actual_gust"]} for row in cursor.fetchall()}

    if not actual_rows:
        conn.close()
        return {"spot": spot["name"], "evaluated_hours": 0, "message": "Недостаточно данных с датчика"}

    # Get latest forecast snapshots for those hours (deduplicating multiple fetch cycles)
    cursor.execute("""
        SELECT target_time, model, wind_speed, wind_gust, MAX(fetch_time)
        FROM forecast_snapshots
        WHERE spot_id = ?
        GROUP BY target_time, model
    """, (spot_id,))
    forecast_rows = cursor.fetchall()
    conn.close()

    model_stats: Dict[str, Dict[str, Any]] = {}

    for row in forecast_rows:
        t_target = row["target_time"]
        model = row["model"]
        if t_target in actual_rows:
            act_avg = actual_rows[t_target]["avg"]
            f_spd = row["wind_speed"]
            err = f_spd - act_avg

            if model not in model_stats:
                model_stats[model] = {
                    "errors": [],
                    "abs_errors": [],
                    "count": 0
                }
            model_stats[model]["errors"].append(err)
            model_stats[model]["abs_errors"].append(abs(err))
            model_stats[model]["count"] += 1

    results = []
    model_labels = {
        "ecmwf_ifs025": "ECMWF (Красный Windy)",
        "ecmwf_aifs025_single": "ECMWF AIFS (ИИ Нейросеть)",
        "icon_seamless": "DWD ICON (Германия)",
        "gfs_seamless": "NOAA GFS (США)"
    }

    for m_key, stat in model_stats.items():
        cnt = stat["count"]
        if cnt > 0:
            mae = sum(stat["abs_errors"]) / cnt
            bias = sum(stat["errors"]) / cnt
            rmse = math.sqrt(sum(e**2 for e in stat["errors"]) / cnt)
            bias_str = f"Завышает на {abs(bias):.1f} м/с" if bias > 0.3 else (f"Занижает на {abs(bias):.1f} м/с" if bias < -0.3 else "Точная средняя")
            results.append({
                "model_key": m_key,
                "model_name": model_labels.get(m_key, m_key),
                "samples": cnt,
                "mae": round(mae, 2),
                "rmse": round(rmse, 2),
                "bias": round(bias, 2),
                "bias_description": bias_str
            })

    results.sort(key=lambda x: x["mae"])

    return {
        "spot": spot["name"],
        "evaluated_hours": len(actual_rows),
        "rankings": results
    }

if __name__ == "__main__":
    from pprint import pprint
    res = evaluate_models_for_spot("polyana")
    pprint(res)
