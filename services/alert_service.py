import datetime
import logging
import sys
import time
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import load_spots, get_spot_by_id, get_msk_now, get_admin_peer_ids
from db import (
    get_latest_station_reading,
    get_station_history,
    get_last_alert_time,
    has_alert,
    record_alert,
    get_ice_subscribers_for_event,
)
from services.forecast_service import update_spot_forecast, dir_to_compass
from services.chart_generator import generate_forecast_chart
from services.vk_bot import broadcast_alert, send_direct_messages
from services.ice_service import DISCLAIMER_TEXT

logger = logging.getLogger("alert_service")

# Memory to prevent duplicate alerts per spot
LAST_LIVE_ALERTS = {}
LAST_EVENING_ALERTS = {}

def check_live_wind_spike(spot_id: str = "polyana"):
    """
    Checks if wind on the spot just surged to rideable levels.
    Triggers alert only once per session surge (with 3-hour debounce).
    """
    global LAST_LIVE_ALERTS
    spot = get_spot_by_id(spot_id)
    if not spot:
        return
    station_id = spot.get("station_id")
    if not station_id or station_id == "ULWC":
        return

    reading = get_latest_station_reading(spot_id)
    if not reading or reading.get("is_stale", False):
        return

    now_ts = reading["timestamp"]
    avg_s = reading["wind_avg"]
    max_g = reading["wind_max"]
    raw_dir = reading.get("wind_dir")
    dir_imp = reading.get("dir_imputed", 0)
    direction = int(raw_dir) if raw_dir is not None else None

    # Safety guard: reject physically anomalous readings
    if avg_s is None or max_g is None or avg_s < 0 or avg_s > 25.0 or max_g > 35.0 or avg_s > (max_g + 0.5):
        logger.warning(f"Rejecting live spike alert for {spot_id} on anomalous reading: avg={avg_s}, max={max_g}")
        return

    last_ts = max(LAST_LIVE_ALERTS.get(spot_id, 0), get_last_alert_time(spot_id, "live"))
    if (now_ts - last_ts) < 10800:
        return

    history = get_station_history(spot_id, hours=2)
    if len(history) >= 4:
        prev = history[-4:-1]
        past_avg = sum(h["wind_avg"] for h in prev) / len(prev)
        if past_avg < 5.0 and avg_s >= 5.5:
            if not record_alert(spot_id, "live", str(now_ts), now_ts):
                return
            LAST_LIVE_ALERTS[spot_id] = now_ts
            if direction is not None:
                compass = dir_to_compass(direction)
                dir_str = f"{compass} ({direction}°)"
                if dir_imp == 1:
                    dir_str += " · направление по аэропорту"
            else:
                dir_str = "неизвестно"
            msg = (
                f"🚨 РАЗДУЛО НА СПОТЕ · {spot['name'].upper()}!\n\n"
                f"Метеостанция 1chip зафиксировала включение ветра:\n"
                f"💨 Средний: {avg_s:.1f} м/с\n"
                f"💥 Порывы: {max_g:.1f} м/с\n"
                f"🧭 Направление: {dir_str}\n\n"
                f"Кто свободен — собираем снарягу! 🏄‍♂️"
            )
            logger.info(f"Triggering LIVE WIND SPIKE alert for {spot_id} ({avg_s:.1f} m/s)!")
            broadcast_alert(msg, spot_id=spot_id, current_speed=avg_s)

def check_all_live_spikes():
    spots = load_spots()
    for s in spots:
        if s.get("station_id") and s.get("station_id") != "ULWC":
            check_live_wind_spike(s["id"])

def check_evening_tomorrow_forecast(spot_id: str = "polyana"):
    """
    Checks tomorrow's forecast at 20:00 MSK.
    If good wind >= 6.0 m/s is predicted, sends an alert with chart.
    """
    global LAST_EVENING_ALERTS
    spot = get_spot_by_id(spot_id)
    if not spot:
        return

    today_date = get_msk_now().date()
    today_str = today_date.strftime("%Y-%m-%d")
    last_date = LAST_EVENING_ALERTS.get(spot_id)
    if last_date == today_str or has_alert(spot_id, "evening", today_str):
        return

    f_data = update_spot_forecast(spot_id)
    if not f_data:
        return

    tomorrow_str = (today_date + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    tomorrow_hours = [
        r for r in f_data 
        if r["target_time"].startswith(tomorrow_str) and 9 <= int(r["target_time"][11:13]) <= 19
    ]

    if not tomorrow_hours:
        return

    max_day_speed = max(r["consensus"]["wind_speed"] for r in tomorrow_hours)
    if max_day_speed >= 6.0:
        now_ts = int(time.time())
        if not record_alert(spot_id, "evening", today_str, now_ts):
            return
        LAST_EVENING_ALERTS[spot_id] = today_str
        best_hour = max(tomorrow_hours, key=lambda r: r["consensus"]["wind_speed"])
        c = best_hour["consensus"]
        shore = c.get("shore_safety", {})
        chart_png = generate_forecast_chart(spot["name"], f_data, hours=48)
        msg = (
            f"🤙 АНОНС НА ЗАВТРА ({tomorrow_str}) · {spot['name'].upper()}!\n\n"
            f"Прогноз обещает отличный катальный день:\n"
            f"💨 Пик ветра: {c['wind_speed']} м/с (порывы до {c['wind_gust']} м/с) около {best_hour['target_time'][11:16]}\n"
            f"🧭 Направление: {c['wind_dir_compass']} ({shore.get('label', '')})\n"
            f"🎯 Согласие моделей: {c['agreement_label']}\n\n"
            f"Планируйте выезд!"
        )
        logger.info(f"Triggering EVENING FORECAST alert for {spot_id} ({max_day_speed:.1f} m/s)!")
        broadcast_alert(msg, chart_png, spot_id=spot_id, current_speed=max_day_speed)

def check_all_evening_forecasts():
    spots = load_spots()
    for s in spots:
        check_evening_tomorrow_forecast(s["id"])


def _ice_season_key() -> str:
    now_dt = get_msk_now()
    y = now_dt.year
    return f"{y}-{y + 1}" if now_dt.month >= 8 else f"{y - 1}-{y}"


def check_spot_ice_events(spot_id: str, summary: dict):
    """Dispatches deduplicated VK event notifications for <4 C water and expected freeze-up."""
    if not summary:
        return
    cur = summary.get("current") or {}
    f7 = summary.get("forecast_7d") or {}
    spot_name = summary.get("spot_name", spot_id)
    season_key = _ice_season_key()
    now_ts = int(time.time())

    # 1. Water cooled below 4 C
    if cur.get("phase") == "A" and float(cur.get("t_w", 99.0)) <= 4.0:
        peers = get_ice_subscribers_for_event(spot_id, "below4")
        if peers and record_alert(spot_id, "ice_below4", season_key, now_ts):
            f_hint = f" Ледостав по прогнозу ~{f7['freeze_date_range']}." if f7.get("freeze_date_range") else ""
            msg = (
                f"🥶 ОСТЫВАНИЕ ВОДЫ · {spot_name}\n\n"
                f"Температура воды опустилась ниже 4 °C (сейчас ~{cur['t_w']:.1f} °C).{f_hint}\n\n"
                f"⚠️ {DISCLAIMER_TEXT}"
            )
            send_direct_messages(peers, msg)

    # 2. Freeze-up expected in 7-day forecast (or freeze-up just reached)
    freeze_rng = f7.get("freeze_date_range")
    if freeze_rng and cur.get("phase") in ("A", "shuga"):
        peers = get_ice_subscribers_for_event(spot_id, "freeze")
        if peers and record_alert(spot_id, "ice_freeze", season_key, now_ts):
            msg = (
                f"❄️ ОЖИДАЕТСЯ ЛЕДОСТАВ · {spot_name}\n\n"
                f"По моделям переход в ледостав прогнозируется около {freeze_rng}.\n\n"
                f"⚠️ {DISCLAIMER_TEXT}"
            )
            send_direct_messages(peers, msg)


def check_all_ice_events(summaries: dict):
    for spot_id, summary in (summaries or {}).items():
        try:
            check_spot_ice_events(spot_id, summary)
        except Exception:
            logger.exception(f"Error checking ice events for {spot_id}")


def notify_ice_report_15cm(spot_id: str, spot_name: str, eff_cm: float, author_name: str, author_peer_id: int, report_key: Any):
    peers = get_ice_subscribers_for_event(spot_id, "report15")
    if not peers:
        return
    if not record_alert(spot_id, "ice_report15", str(report_key), int(time.time())):
        return
    msg = (
        f"🟢 НОВЫЙ ЗАМЕР ≥ 15 СМ · {spot_name}\n\n"
        f"Участник [id{author_peer_id}|{author_name}] сообщил об эффективной толщине льда {eff_cm:.1f} см.\n"
        f"Детали: /лед {spot_name}\n\n"
        f"⚠️ {DISCLAIMER_TEXT}"
    )
    send_direct_messages(peers, msg)


def notify_admins_divergent_ice_report(
    spot_id: str,
    spot_name: str,
    report_id: Any,
    rep_eff_cm: float,
    model_eff_cm: float,
    author_name: str,
    author_peer_id: int,
):
    admins = get_admin_peer_ids()
    if not admins:
        return
    msg = (
        f"⚠️ РАСХОЖДЕНИЕ ЗАМЕРА С МОДЕЛЬЮ · {spot_name}\n\n"
        f"• Замер #{report_id}: {rep_eff_cm:.1f} см эфф.\n"
        f"• Модель сейчас: {model_eff_cm:.1f} см\n"
        f"• Автор: [id{author_peer_id}|{author_name}]\n\n"
        f"Замер НЕ применён к модели. Проверить / удалить: /лед удалить {report_id}\n\n"
        f"⚠️ {DISCLAIMER_TEXT}"
    )
    send_direct_messages(admins, msg)

