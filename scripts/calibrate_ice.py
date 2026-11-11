#!/usr/bin/env python3
"""
Historical Phase A calibration script using Open-Meteo ERA5 reanalysis archive (2018-2025)
against observed freeze-up dates in `ice_history.json`.

Usage:
  python scripts/calibrate_ice.py [--spot polyana] [--history ice_history.json] [--apply]
"""

import argparse
import datetime
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import load_spots
from services.ice_service import _build_state, estimate_initial_t_w0, step_phase_a

DEFAULT_DEPTH_GRID = [round(0.5 * i, 1) for i in range(1, 17)]  # 0.5 .. 8.0 m


def parse_era5_hourly(raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    hourly = raw.get("hourly", {})
    times = hourly.get("time", [])
    if not times:
        return []
    t_arr = hourly.get("temperature_2m", [])
    w_arr = hourly.get("wind_speed_10m", [])
    c_arr = hourly.get("cloud_cover", [])
    sw_arr = hourly.get("shortwave_radiation", [])
    sf_arr = hourly.get("snowfall", [])
    rn_arr = hourly.get("rain", [])

    rows: List[Dict[str, Any]] = []
    for i, t_str in enumerate(times):
        t_val = t_arr[i] if i < len(t_arr) else None
        w_val = w_arr[i] if i < len(w_arr) else None
        if t_val is None or w_val is None:
            continue
        rows.append({
            "time": str(t_str),
            "t_air": float(t_val),
            "wind": max(0.0, float(w_val)),
            "cloud": float(c_arr[i]) if i < len(c_arr) and c_arr[i] is not None else 50.0,
            "sw": float(sw_arr[i]) if i < len(sw_arr) and sw_arr[i] is not None else 0.0,
            "snowfall_cm": float(sf_arr[i]) if i < len(sf_arr) and sf_arr[i] is not None else 0.0,
            "rain_mm": float(rn_arr[i]) if i < len(rn_arr) and rn_arr[i] is not None else 0.0,
        })
    return rows


def fetch_era5_season(lat: float, lon: float, year: int) -> Optional[List[Dict[str, Any]]]:
    start_date = f"{year}-08-18"
    end_date = f"{year + 1}-02-01"
    vars_arg = "temperature_2m,wind_speed_10m,cloud_cover,shortwave_radiation,snowfall,rain,precipitation"
    url = (
        f"https://archive-api.open-meteo.com/v1/archive?latitude={lat}&longitude={lon}"
        f"&start_date={start_date}&end_date={end_date}&hourly={vars_arg}"
        f"&wind_speed_unit=ms&timezone=Europe%2FMoscow"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "SpotCheckerIceCalib/1.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status == 200:
                    raw = json.loads(resp.read().decode("utf-8"))
                    return parse_era5_hourly(raw)
        except Exception as e:
            if attempt == 0:
                time.sleep(1.5)
                continue
            print(f"[ERROR] ERA5 fetch failed for {lat},{lon} season {year}: {e}")
    return None


def simulate_freeze_date_phase_a(inputs: List[Dict[str, Any]], params: Dict[str, Any], season_year: int) -> Optional[str]:
    if not inputs:
        return None
    sept_pref = f"{season_year}-09-01"
    start_idx = 0
    for idx, h in enumerate(inputs):
        if str(h.get("time", "")).startswith(sept_pref):
            start_idx = idx
            break
    t_w0 = estimate_initial_t_w0(inputs, start_idx=start_idx)
    state = _build_state(str(inputs[start_idx]["time"]), "A", t_w0, 0.0, 0.0, 0.0, 0, False)

    for hour in inputs[start_idx:]:
        state = step_phase_a(state, hour, params)
        if state["phase"] == "B":
            return state["time"][:10]
    return None


def calibrate_spot(
    spot: Dict[str, Any],
    history_dates: Dict[str, str],
    era5_fetcher: Callable[[float, float, int], Optional[List[Dict[str, Any]]]] = fetch_era5_season,
    depth_grid: Optional[List[float]] = None,
) -> Optional[Dict[str, Any]]:
    valid_years = {
        int(y): str(d).strip()
        for y, d in (history_dates or {}).items()
        if str(y).isdigit() and isinstance(d, str) and len(d.strip()) == 10
    }
    if not valid_years:
        return None

    grid = depth_grid or DEFAULT_DEPTH_GRID
    season_inputs: Dict[int, List[Dict[str, Any]]] = {}
    for year in sorted(valid_years.keys()):
        rows = era5_fetcher(spot["latitude"], spot["longitude"], year)
        if rows:
            season_inputs[year] = rows

    if not season_inputs:
        return None

    base_params = dict(spot.get("ice", {}))
    best_result = None

    for d_m in grid:
        params = {**base_params, "depth_mixed_m": float(d_m)}
        yearly_rows = []
        abs_errors = []

        for year, fact_date_str in sorted(valid_years.items()):
            if year not in season_inputs:
                continue
            pred_date_str = simulate_freeze_date_phase_a(season_inputs[year], params, year)
            if pred_date_str:
                d_fact = datetime.date.fromisoformat(fact_date_str)
                d_pred = datetime.date.fromisoformat(pred_date_str)
                err_days = (d_pred - d_fact).days
            else:
                err_days = 90
            abs_errors.append(abs(err_days))
            yearly_rows.append({
                "year": year,
                "fact_date": fact_date_str,
                "pred_date": pred_date_str,
                "error_days": err_days,
            })

        if not abs_errors:
            continue
        mae_days = sum(abs_errors) / len(abs_errors)
        candidate = {
            "spot_id": spot["id"],
            "spot_name": spot["name"],
            "best_depth_mixed_m": float(d_m),
            "mae_days": round(mae_days, 2),
            "years": yearly_rows,
        }
        if best_result is None or candidate["mae_days"] < best_result["mae_days"]:
            best_result = candidate

    return best_result


def format_calibration_table(res: Dict[str, Any]) -> str:
    lines = [
        f"=== Калибровка: {res['spot_name']} ({res['spot_id']}) ===",
        f"Оптимальная depth_mixed_m = {res['best_depth_mixed_m']} м | Средняя ошибка (MAE) = {res['mae_days']} дн.",
        "Сезон | Факт       | Прогноз    | Ошибка (дн.)",
        "------+------------+------------+-------------",
    ]
    for r in res["years"]:
        pred = r["pred_date"] or "нет ледост."
        err = f"{r['error_days']:+d}"
        lines.append(f"{r['year']}  | {r['fact_date']} | {pred:<10} | {err}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Calibrate spot depth_mixed_m against ERA5 and ice_history.json")
    parser.add_argument("--spot", help="Specific spot_id to calibrate", default=None)
    parser.add_argument("--history", help="Path to ice_history.json", default=str(BASE_DIR / "ice_history.json"))
    parser.add_argument("--apply", action="store_true", help="Write calibrated depth_mixed_m back to spots.json")
    args = parser.parse_args()

    hist_path = Path(args.history)
    if not hist_path.exists():
        print(f"Файл истории не найден: {hist_path}")
        sys.exit(1)

    with open(hist_path, "r", encoding="utf-8") as f:
        history_all = json.load(f)

    spots = load_spots()
    updated = False
    any_calibrated = False

    for s in spots:
        sid = s["id"]
        if not s.get("ice", {}).get("enabled"):
            continue
        if args.spot and sid != args.spot:
            continue
        spot_hist = history_all.get(sid, {})
        res = calibrate_spot(s, spot_hist)
        if not res:
            print(f"[{sid}] Пропущено: нет заполненных дат в {hist_path.name} (используется depth_mixed_m={s['ice']['depth_mixed_m']} м).")
            continue
        any_calibrated = True
        print(format_calibration_table(res))
        print()
        if args.apply:
            s["ice"]["depth_mixed_m"] = res["best_depth_mixed_m"]
            updated = True

    if not any_calibrated:
        print("Нет ни одной заполненной фактической даты. Заполните ice_history.json и запустите снова.")

    if args.apply and updated:
        spots_file = BASE_DIR / "spots.json"
        with open(spots_file, "w", encoding="utf-8") as f:
            json.dump(spots, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"Обновлено в {spots_file}")


if __name__ == "__main__":
    main()
