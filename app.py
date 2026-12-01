import os
import sys
import time
import secrets
import logging
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Response, Query, HTTPException, Header
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import load_spots, get_spot_by_id, get_default_spot, STATION_POLL_INTERVAL_MINUTES, FORECAST_POLL_INTERVAL_MINUTES, get_ice_media_dir
from db import init_db, get_latest_station_reading, get_station_history, purge_old_data, get_max_station_timestamp, get_latest_forecast_fetch_time
from services.station_collector import collect_all_stations
from services.forecast_service import update_spot_forecast, update_all_forecasts
from services.chart_generator import generate_forecast_chart, generate_history_analysis_chart
from services.model_evaluator import evaluate_models_for_spot, record_all_daily_model_accuracy
from services.gear_calculator import calculate_gear_sizes
from services.vk_bot import start_vk_bot_thread, is_vk_bot_alive
from services.alert_service import check_all_live_spikes, check_all_evening_forecasts, check_all_ice_events
from services.water_level_service import fetch_water_level_online, get_water_level_summary
from services.ice_data import update_all_ice_spots, get_spot_ice_detail, get_all_ice_summaries, recompute_spot_ice

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("app")

scheduler = BackgroundScheduler(timezone="Europe/Moscow")

def poll_stations_and_check_alerts():
    collect_all_stations()
    try:
        check_all_live_spikes()
    except Exception as e:
        logger.error(f"Error checking live wind alerts: {e}")

def poll_ice_and_water():
    """Periodic (3h) background refresh and recomputation of water temperature and ice state."""
    try:
        res = update_all_ice_spots(fetch_remote=True)
        check_all_ice_events(res.get("summaries", {}))
    except Exception:
        logger.exception("Error during periodic ice update job")

def run_initial_sync():
    logger.info("Running initial background data sync...")
    try:
        collect_all_stations()
        update_all_forecasts()
        fetch_water_level_online()
        poll_ice_and_water()
        logger.info("Initial background sync completed.")
    except Exception as e:
        logger.error(f"Error during initial sync: {e}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing database...")
    init_db()

    # Run initial sync in background thread so server starts listening instantly
    import threading
    threading.Thread(target=run_initial_sync, daemon=True, name="InitialSyncThread").start()

    # Add scheduler jobs
    scheduler.add_job(poll_stations_and_check_alerts, 'interval', minutes=STATION_POLL_INTERVAL_MINUTES, id="collector")
    scheduler.add_job(update_all_forecasts, 'interval', minutes=FORECAST_POLL_INTERVAL_MINUTES, id="forecaster")
    scheduler.add_job(poll_ice_and_water, 'interval', hours=3, id="ice_monitor")
    scheduler.add_job(fetch_water_level_online, CronTrigger(hour="9,14,20", minute=15, timezone="Europe/Moscow"), id="water_level_poll")
    scheduler.add_job(check_all_evening_forecasts, CronTrigger(hour=20, minute=0, timezone="Europe/Moscow"), id="evening_alert")
    scheduler.add_job(purge_old_data, CronTrigger(hour=3, minute=0, timezone="Europe/Moscow"), id="db_purge")
    scheduler.add_job(record_all_daily_model_accuracy, CronTrigger(hour=4, minute=0, timezone="Europe/Moscow"), id="model_accuracy_calc")
    scheduler.start()
    logger.info("Scheduler started for stations, forecasts, ice, alerts, and water level.")

    # Start VK bot in background thread
    start_vk_bot_thread()

    yield

    scheduler.shutdown()
    logger.info("App shutdown complete.")

app = FastAPI(title="SpotChecker API", lifespan=lifespan)

from services.alert_service import check_live_wind_spike

INTERNAL_PUSH_TOKEN = os.getenv("INTERNAL_PUSH_TOKEN", "").strip()

@app.post("/api/internal/station-readings")
def push_station_readings(payload: dict, x_internal_token: str = Header(default="")):
    """Allows pushing 1chip or water_probe readings from an authorized external probe."""
    token = os.getenv("INTERNAL_PUSH_TOKEN", "").strip()
    if not token or not secrets.compare_digest(x_internal_token, token):
        raise HTTPException(status_code=403, detail="Forbidden")
    from db import save_station_readings_batch, save_ice_report
    source = payload.get("source", "bridge")
    station_id = payload.get("station_id")
    spot_id = payload.get("spot_id")
    readings = payload.get("readings", [])

    if source == "water_probe":
        target_spots = []
        if spot_id:
            sp = get_spot_by_id(spot_id)
            if sp:
                target_spots.append(sp)
        elif station_id:
            target_spots = [s for s in load_spots() if s.get("station_id") == station_id]
        if not target_spots or not readings:
            raise HTTPException(status_code=400, detail="Invalid water_probe payload")
        inserted = 0
        for r in readings:
            wt = r.get("water_temp", r.get("temperature"))
            if wt is None:
                continue
            wt_val = float(wt)
            if wt_val < -0.5 or wt_val > 25.0:
                continue
            ts = int(r.get("timestamp") or time.time())
            for sp in target_spots:
                save_ice_report(sp["id"], 0, "Датчик воды", ts, "water_temp", value=wt_val)
                inserted += 1
        for sp in target_spots:
            try:
                recompute_spot_ice(sp)
            except Exception:
                logger.exception(f"water_probe recompute failed for {sp['id']}")
        return {"status": "ok", "inserted": inserted}

    if not station_id or not readings:
        raise HTTPException(status_code=400, detail="Invalid payload")
    inserted = save_station_readings_batch(station_id, readings, source=source)
    for s in load_spots():
        if s.get("station_id") == station_id:
            try:
                check_live_wind_spike(s["id"])
            except Exception:
                logger.exception("live spike check failed")
    return {"status": "ok", "inserted": inserted}

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://wind.cross-roads.pro"],
    allow_credentials=False,
    allow_methods=["GET", "HEAD"],
    allow_headers=["*"],
)

HTML_PATH = BASE_DIR / "web" / "templates" / "index.html"
HELP_PATH = BASE_DIR / "web" / "templates" / "help.html"

@app.get("/", response_class=HTMLResponse)
@app.head("/", response_class=HTMLResponse)
def get_index():
    if not HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    with open(HTML_PATH, "r", encoding="utf-8") as f:
        return f.read()

@app.get("/help", response_class=HTMLResponse)
@app.get("/guide", response_class=HTMLResponse)
@app.head("/help", response_class=HTMLResponse)
@app.head("/guide", response_class=HTMLResponse)
def get_help():
    if not HELP_PATH.exists():
        raise HTTPException(status_code=404, detail="help.html not found")
    with open(HELP_PATH, "r", encoding="utf-8") as f:
        return f.read()

@app.get("/api/spots")
def get_spots():
    return load_spots()

@app.get("/api/spots/comparison")
def get_spots_comparison_endpoint():
    from services.spot_comparator import compare_spots_today
    return compare_spots_today()

@app.get("/api/cherepovets/summary")
def get_cherepovets_summary_endpoint():
    from services.cherepovets_summary import get_cherepovets_summary
    return get_cherepovets_summary()

@app.get("/api/spots/{spot_id}/current")
def get_current(spot_id: str):
    spot = get_spot_by_id(spot_id)
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    reading = get_latest_station_reading(spot_id)
    return reading or {}

@app.get("/api/spots/{spot_id}/forecast")
def get_forecast(spot_id: str):
    spot = get_spot_by_id(spot_id)
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    f_data = update_spot_forecast(spot_id)
    return f_data or []

@app.get("/api/spots/{spot_id}/history")
def get_history(spot_id: str, hours: int = Query(72, ge=1, le=168)):
    spot = get_spot_by_id(spot_id)
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    history = get_station_history(spot_id, hours=hours)
    return history

@app.get("/api/spots/{spot_id}/chart/forecast.png")
def get_forecast_chart_png(spot_id: str, hours: int = Query(48, ge=6, le=72)):
    spot = get_spot_by_id(spot_id)
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    f_data = update_spot_forecast(spot_id)
    if not f_data:
        raise HTTPException(status_code=500, detail="Unable to generate forecast")
    st_readings = get_station_history(spot_id, hours=14) if spot.get("station_id") else None
    png_bytes = generate_forecast_chart(spot["name"], f_data, hours=hours, station_readings=st_readings)
    return Response(content=png_bytes, media_type="image/png")

@app.get("/api/spots/{spot_id}/chart/history.png")
def get_history_chart_png(spot_id: str, hours: int = Query(14, ge=1, le=72)):
    spot = get_spot_by_id(spot_id)
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    history = get_station_history(spot_id, hours=hours)
    png_bytes = generate_history_analysis_chart(spot["name"], history, hours=hours)
    return Response(content=png_bytes, media_type="image/png")

@app.get("/api/spots/{spot_id}/accuracy")
def get_accuracy(spot_id: str, days: int = Query(3, ge=1, le=7)):
    return evaluate_models_for_spot(spot_id, days=days)

@app.get("/api/calculator")
def get_gear_recommendations(wind: float = Query(..., ge=1.0, le=40.0), weight: float = Query(80.0, ge=30.0, le=160.0)):
    return calculate_gear_sizes(wind, weight)

@app.get("/api/water-level")
@app.get("/api/water_level")
def get_water_level_endpoint():
    return get_water_level_summary()

@app.get("/api/ice")
def get_all_ice_endpoint():
    return get_all_ice_summaries()

@app.get("/api/spots/{spot_id}/ice")
def get_spot_ice_endpoint(spot_id: str):
    spot = get_spot_by_id(spot_id)
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    return get_spot_ice_detail(spot_id, allow_fetch=True)

@app.get("/media/ice/{report_id}.jpg")
def get_ice_media_photo(report_id: int):
    media_dir = get_ice_media_dir().resolve()
    photo_path = (media_dir / f"{int(report_id)}.jpg").resolve()
    if photo_path.parent != media_dir or not photo_path.is_file():
        raise HTTPException(status_code=404, detail="Photo not found")
    return Response(
        content=photo_path.read_bytes(),
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )

@app.get("/health")
@app.head("/health")
def healthcheck():
    """System healthcheck: station data age, forecast fetch age, and VK bot thread status."""
    now_ts = int(time.time())
    station_max_age = int(os.getenv("HEALTH_STATION_MAX_AGE_SEC", "1800"))
    metar_max_age = int(os.getenv("HEALTH_METAR_MAX_AGE_SEC", "5400"))
    forecast_max_age = int(os.getenv("HEALTH_FORECAST_MAX_AGE_SEC", "7200"))

    station_ids = sorted({s.get("station_id") for s in load_spots() if s.get("station_id")})
    stations_status = {}
    issues = []

    for sid in station_ids:
        max_age = metar_max_age if (sid.isalpha() and len(sid) == 4) else station_max_age
        last_ts = get_max_station_timestamp(sid)
        age = max(0, now_ts - last_ts) if last_ts > 0 else None
        healthy = (age is not None) and (age <= max_age)
        stations_status[sid] = {
            "last_timestamp": last_ts if last_ts > 0 else None,
            "age_seconds": age,
            "max_age_seconds": max_age,
            "healthy": healthy
        }
        if not healthy:
            issues.append(f"station:{sid}")

    last_fc_ts = get_latest_forecast_fetch_time()
    fc_age = max(0, now_ts - last_fc_ts) if last_fc_ts > 0 else None
    fc_healthy = (fc_age is not None) and (fc_age <= forecast_max_age)
    if not fc_healthy:
        issues.append("forecast")

    from services import vk_bot
    import config
    vk_enabled = bool(getattr(vk_bot, "VK_GROUP_TOKEN", "") or getattr(config, "VK_GROUP_TOKEN", ""))
    vk_alive = is_vk_bot_alive()
    vk_healthy = (not vk_enabled) or vk_alive
    if not vk_healthy:
        issues.append("vk_bot")

    payload = {
        "status": "ok" if not issues else "degraded",
        "timestamp": now_ts,
        "stations": stations_status,
        "forecast": {
            "last_fetch_timestamp": last_fc_ts if last_fc_ts > 0 else None,
            "age_seconds": fc_age,
            "max_age_seconds": forecast_max_age,
            "healthy": fc_healthy
        },
        "vk_bot": {
            "enabled": vk_enabled,
            "alive": vk_alive,
            "healthy": vk_healthy
        },
        "issues": issues
    }
    status_code = 200 if (fc_healthy and vk_healthy) else 503
    return JSONResponse(status_code=status_code, content=payload)
