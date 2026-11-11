import time
import datetime
import math
import sys
import logging
from contextlib import closing
from pathlib import Path
from typing import Dict, Any, List, Optional

logger = logging.getLogger("model_evaluator")

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import get_connection, get_latest_forecast_snapshots
from config import get_spot_by_id, load_spots, get_msk_now

def evaluate_models_for_spot(spot_id: str, days: int = 3) -> Dict[str, Any]:
    """
    Compares archived forecasts vs actual station readings.
    Evaluates forecast_verif (with lead-time buckets 1-12h, 13-24h, 25-48h)
    against actual past station observations.
    """
    spot = get_spot_by_id(spot_id)
    if not spot or not spot.get("station_id"):
        return {"error": "У спота нет привязанной метеостанции"}

    station_id = spot["station_id"]
    cutoff_ts = int(time.time()) - (days * 86400)
    now_str = get_msk_now().strftime("%Y-%m-%dT%H:00")

    with closing(get_connection()) as conn:
        cursor = conn.cursor()

        # Get hourly aggregated actual readings from station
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
            return {"spot": spot["name"], "evaluated_hours": 0, "message": "Недостаточно данных с датчика"}

        # 1. Primary evaluation: forecast_verif table (proper lead-time forecasts)
        cursor.execute("""
            SELECT target_time, model, wind_speed, wind_gust, lead_h
            FROM forecast_verif
            WHERE spot_id = ? AND issued_at >= ? AND target_time <= ?
        """, (spot_id, cutoff_ts, now_str))
        verif_rows = cursor.fetchall()

        using_verif = len(verif_rows) > 0

        if not using_verif:
            # Fallback to forecast_snapshots if verification history is not yet populated
            cursor.execute("""
                SELECT target_time, model, wind_speed, wind_gust, 0 as lead_h
                FROM forecast_snapshots
                WHERE spot_id = ? AND target_time <= ?
                GROUP BY target_time, model
            """, (spot_id, now_str))
            forecast_rows = cursor.fetchall()
        else:
            forecast_rows = verif_rows

    model_stats: Dict[str, Dict[str, Any]] = {}

    for row in forecast_rows:
        t_target = row["target_time"]
        model = row["model"]
        lead_h = int(row["lead_h"])
        if t_target in actual_rows:
            act_avg = actual_rows[t_target]["avg"]
            f_spd = row["wind_speed"]
            err = f_spd - act_avg

            if model not in model_stats:
                model_stats[model] = {
                    "errors": [],
                    "abs_errors": [],
                    "count": 0,
                    "buckets": {
                        "1_12h": {"errors": [], "abs_errors": []},
                        "13_24h": {"errors": [], "abs_errors": []},
                        "25_48h": {"errors": [], "abs_errors": []}
                    }
                }
            model_stats[model]["errors"].append(err)
            model_stats[model]["abs_errors"].append(abs(err))
            model_stats[model]["count"] += 1

            if 1 <= lead_h <= 12:
                model_stats[model]["buckets"]["1_12h"]["errors"].append(err)
                model_stats[model]["buckets"]["1_12h"]["abs_errors"].append(abs(err))
            elif 13 <= lead_h <= 24:
                model_stats[model]["buckets"]["13_24h"]["errors"].append(err)
                model_stats[model]["buckets"]["13_24h"]["abs_errors"].append(abs(err))
            elif 25 <= lead_h <= 48:
                model_stats[model]["buckets"]["25_48h"]["errors"].append(err)
                model_stats[model]["buckets"]["25_48h"]["abs_errors"].append(abs(err))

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

            bucket_res = {}
            for b_name, b_data in stat["buckets"].items():
                b_cnt = len(b_data["errors"])
                if b_cnt > 0:
                    bucket_res[b_name] = {
                        "samples": b_cnt,
                        "mae": round(sum(b_data["abs_errors"]) / b_cnt, 2),
                        "bias": round(sum(b_data["errors"]) / b_cnt, 2)
                    }

            results.append({
                "model_key": m_key,
                "model_name": model_labels.get(m_key, m_key),
                "samples": cnt,
                "mae": round(mae, 2),
                "rmse": round(rmse, 2),
                "bias": round(bias, 2),
                "bias_description": bias_str,
                "buckets": bucket_res
            })

    results.sort(key=lambda x: x["mae"])

    return {
        "spot": spot["name"],
        "evaluated_hours": len(actual_rows),
        "source": "forecast_verif" if using_verif else "forecast_snapshots",
        "rankings": results
    }

def record_daily_model_accuracy(spot_id: str, date_str: Optional[str] = None, days: int = 2):
    """
    Computes daily accuracy for spot_id and stores into model_accuracy table.
    """
    if not date_str:
        date_str = get_msk_now().date().strftime("%Y-%m-%d")

    eval_res = evaluate_models_for_spot(spot_id, days=days)
    if "rankings" not in eval_res or not eval_res["rankings"]:
        return

    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        for r in eval_res["rankings"]:
            try:
                cursor.execute("""
                    INSERT INTO model_accuracy (spot_id, date, model, mae_speed, rmse_speed, samples_count)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(spot_id, date, model) DO UPDATE SET
                        mae_speed = excluded.mae_speed,
                        rmse_speed = excluded.rmse_speed,
                        samples_count = excluded.samples_count
                """, (spot_id, date_str, r["model_key"], r["mae"], r["rmse"], r["samples"]))
            except Exception:
                pass
        conn.commit()

def record_all_daily_model_accuracy():
    """Calculates daily accuracy for all spots with attached stations."""
    spots = load_spots()
    for s in spots:
        if s.get("station_id"):
            try:
                record_daily_model_accuracy(s["id"])
            except Exception as e:
                logger.error(f"Error recording daily accuracy for {s['id']}: {e}")

if __name__ == "__main__":
    from pprint import pprint
    res = evaluate_models_for_spot("polyana")
    pprint(res)
