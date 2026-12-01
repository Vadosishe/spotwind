"""VK Bot message dispatcher, LongPoll runner, photo downloader, and alert broadcaster."""

import io
import os
import re
import sys
import time
import json
import logging
import datetime
import tempfile
import threading
import urllib.request
from pathlib import Path
from typing import Optional, List

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.upload import VkUpload
from vk_api.keyboard import VkKeyboard
from vk_api.utils import get_random_id

from config import (
    VK_GROUP_TOKEN,
    PUBLIC_BASE_URL,
    load_spots,
    get_spot_by_id,
    get_default_spot,
    get_msk_now,
    msk_from_timestamp,
    get_admin_peer_ids,
    get_ice_media_dir,
)
from db import (
    get_latest_station_reading,
    get_station_history,
    load_all_subscriptions,
    add_user_subscription,
    remove_user_subscription,
    delete_ice_report,
    save_ice_report,
    update_ice_report_photo_url,
    get_last_user_ice_report_time,
    add_ice_subscription,
    remove_ice_subscription,
    get_user_settings,
    upsert_user_settings,
)
from services.forecast_service import update_spot_forecast, dir_to_compass
from services.water_level_service import format_water_level_bot_message
from services.chart_generator import generate_forecast_chart, generate_1chip_station_chart, generate_ice_chart
from services.model_evaluator import evaluate_models_for_spot
from services.gear_calculator import calculate_gear_sizes
from services.ice_data import get_all_ice_summaries, get_spot_ice_detail, recompute_spot_ice
from services.ice_service import DISCLAIMER_TEXT

# Re-export keyboard & formatter symbols for backward compatibility
from services.vk_keyboards import (  # noqa: F401
    get_main_keyboard,
    get_spot_select_inline_keyboard,
    get_threshold_select_inline_keyboard,
    get_after_sub_inline_keyboard,
    get_spot_action_inline_keyboard,
    get_catalog_inline_keyboard,
    get_default_spot_inline_keyboard,
    get_ice_spot_inline_keyboard,
    get_ice_overview_inline_keyboard,
)
from services.vk_formatters import (  # noqa: F401
    format_clothing_advice,  # noqa: F401
    format_current_reading_text,
    format_core_spots_summary,
    format_spots_catalog_text,
    format_spots_chat_catalog_text,
    format_chat_help_text,
    format_pm_help_text,
    format_my_subscriptions_text,
    format_all_ice_summary_text,
    format_spot_ice_detail_text,
    format_ice_report_guide_text,
)

__all__ = [
    "VK_GROUP_TOKEN",
    "handle_message",
    "run_vk_bot",
    "start_vk_bot_thread",
    "is_vk_bot_alive",
    "broadcast_alert",
    "send_direct_messages",
    "extract_event_photo_url",
    "extract_event_data",
    "find_spot_from_text",
    "get_main_keyboard",
    "get_spot_select_inline_keyboard",
    "get_threshold_select_inline_keyboard",
    "get_after_sub_inline_keyboard",
    "get_spot_action_inline_keyboard",
    "get_catalog_inline_keyboard",
    "get_default_spot_inline_keyboard",
    "get_ice_spot_inline_keyboard",
    "get_ice_overview_inline_keyboard",
    "format_clothing_advice",
    "format_current_reading_text",
    "format_core_spots_summary",
    "format_spots_catalog_text",
    "format_spots_chat_catalog_text",
    "format_chat_help_text",
    "format_pm_help_text",
    "format_my_subscriptions_text",
    "format_all_ice_summary_text",
    "format_spot_ice_detail_text",
    "format_ice_report_guide_text",
]

logger = logging.getLogger("vk_bot")

_VK_PHOTO_TYPE_RANK = {"w": 10, "z": 9, "y": 8, "r": 7, "q": 6, "p": 5, "o": 4, "x": 3, "m": 2, "s": 1}

_SPOT_ALIASES = [
    (["прусов", "прусово"], "prusovo"),
    (["коприн", "коприно", "взмор"], "koprino"),
    (["плещеев", "переславл", "синий камень", "серфпоинт"], "pleshcheevo"),
    (["велик", "яхробол", "некрасовск"], "velikoe_yakhrobol"),
    (["рыбинск", "аквилон", "свингин"], "rybinsk"),
    (["шлюз", "вдхр", "водохранилищ"], "sheksna_reservoir"),
    (["шексн", "пляж", "горпляж", "зашексн", "архангельск"], "sheksna_city"),
    (["мякс"], "myaksa"),
    (["костяев"], "kostyaevka"),
    (["полян"], "polyana"),
    (["городищ"], "gorodishhe"),
    (["вичел"], "vichelovo"),
    (["костин", "рощин"], "kostinskoe"),
    (["аэропорт", "ulwc", "ботово"], "airport_cherepovets"),
    (["федорков"], "fedorkovo"),
    (["новое", "кубен", "пески"], "kubenskoe"),
    (["белозер", "белое"], "beloe"),
    (["вытегр", "онег", "андом"], "vytegra"),
    (["суда"], "suda_mouth"),
]

_PM_TEXT_ALIASES = {
    "🏄 ветер на спотах": "/ветер", "ветер на спотах": "/ветер", "ветер": "/ветер",
    "📊 график прогноза": "/прогноз", "график прогноза": "/прогноз", "📊 прогноз": "/прогноз", "график": "/прогноз", "прогноз": "/прогноз",
    "📡 датчик": "/датчик", "датчик": "/датчик", "1чип": "/датчик",
    "🪂 снаряга": "/снаряга", "снаряга": "/снаряга", "снаряжение": "/снаряга",
    "🏆 сравнить (топ-5)": "/сравнить", "сравнить (топ-5)": "/сравнить", "🏆 топ-5": "/сравнить", "сравнить": "/сравнить", "топ-5": "/сравнить", "топ 5": "/сравнить",
    "📍 споты и карты": "/споты", "споты и карты": "/споты", "📍 споты": "/споты", "споты": "/споты", "каталог": "/споты",
    "🔔 подписка": "/подписка", "подписка": "/подписка", "🔔 подписки": "/подписка", "подписки": "/подписка",
    "📋 мои подписки": "/моя_подписка", "мои подписки": "/моя_подписка",
    "🚦 сводка дня": "/сводка", "сводка дня": "/сводка", "сводка": "/сводка",
    "🌊 уровень воды": "/уровень", "уровень воды": "/уровень", "уровень": "/уровень", "гэс": "/уровень", "уровень гэс": "/уровень", "/уровень": "/уровень",
    "вода": "/вода",
    "❄️ лёд": "/лед", "❄️ лед": "/лед", "лёд": "/лед", "лед": "/лед",
    "❄️ лед и вода": "/лед", "❄️ лёд и вода": "/лед", "🧊 лёд и вода": "/лед", "🧊 лед и вода": "/лед",
    "⚙️ мой спот": "/мой_спот", "⭐ мой спот": "/мой_спот", "мой спот": "/мой_спот",
    "📖 помощь": "/помощь", "❓ помощь": "/помощь", "помощь": "/помощь", "help": "/помощь", "справка": "/помощь",
    "радар": "/радар",
    "все": "/все", "всё": "/все",
    "отписка": "/отписка", "❌ отписаться": "/отписка", "отписаться": "/отписка",
}


def save_subscribed_chat(peer_id: int):
    add_user_subscription(peer_id, "polyana", 6.8)


def remove_subscribed_chat(peer_id: int):
    remove_user_subscription(peer_id)


def _find_explicit_spot(text: str) -> Optional[dict]:
    t = text.lower().replace("ё", "е")
    spots = load_spots()

    for keywords, sid in _SPOT_ALIASES:
        if any(w in t for w in keywords):
            s = get_spot_by_id(sid)
            if s:
                return s

    for s in spots:
        if s["id"] in t or s["name"].lower().replace("ё", "е") in t:
            return s
        words = [w for w in re.split(r"[\s\(\)/]+", s["name"].lower().replace("ё", "е")) if len(w) >= 4]
        if any(w in t for w in words):
            return s
    return None


def find_spot_from_text(text: str) -> dict:
    return _find_explicit_spot(text) or get_default_spot()


def _resolve_user_spot(text: str, peer_id: int, is_group_chat: bool) -> dict:
    """Resolves explicit spot in command, or user's saved default spot in PM, or Polyana."""
    explicit = _find_explicit_spot(text)
    if explicit:
        return explicit
    if not is_group_chat and peer_id:
        saved_sid = get_user_settings(peer_id).get("default_spot_id")
        if saved_sid:
            saved_spot = get_spot_by_id(saved_sid)
            if saved_spot:
                return saved_spot
    return get_default_spot()


def _parse_sub_deeplink(ref: str) -> tuple[dict, float]:
    """Parses `sub_<spot_id>[_<speed>]` safely even when spot_id contains underscores."""
    body = ref[len("sub_"):].strip()
    speed = 6.8
    spot_token = body

    if "_" in body:
        head, tail = body.rsplit("_", 1)
        try:
            parsed_spd = float(tail.replace(",", "."))
            if 1.0 <= parsed_spd <= 40.0 and head:
                speed = parsed_spd
                spot_token = head
        except ValueError:
            pass

    spot_obj = get_spot_by_id(spot_token) or find_spot_from_text(spot_token)
    if not spot_obj:
        spot_obj = get_default_spot()
    return spot_obj, speed


def send_spot_forecast_response(target_spot: dict, send_func):
    f_data = update_spot_forecast(target_spot["id"])
    if not f_data:
        send_func(f"⚠️ Не удалось сформировать прогноз для спота «{target_spot['name']}».")
        return

    now_dt = get_msk_now()
    future_rows = [r for r in f_data if datetime.datetime.fromisoformat(r["target_time"]) >= now_dt - datetime.timedelta(minutes=30)]
    next_h = future_rows[0]["consensus"] if future_rows else f_data[0]["consensus"]

    has_sensor = bool(target_spot.get("station_id"))
    reading = get_latest_station_reading(target_spot["id"]) if has_sensor else None
    fact_str = ""
    if reading and not reading.get("is_stale", False):
        t_dt = msk_from_timestamp(reading["timestamp"])
        fact_str = f"• 📡 Датчик сейчас ({t_dt.strftime('%H:%M')}): {reading['wind_avg']:.1f} м/с (порывы {reading['wind_max']:.1f})\n\n"
    elif not has_sensor and target_spot.get("nearby_station_id"):
        near_s = get_spot_by_id(target_spot["nearby_station_id"]) or get_spot_by_id("polyana")
        near_reading = get_latest_station_reading(near_s["id"]) if near_s else None
        if near_reading and not near_reading.get("is_stale", False):
            near_t = msk_from_timestamp(near_reading["timestamp"]).strftime("%H:%M")
            fact_str = f"• 📡 Опорный датчик ({near_s['name']}, {near_t} МСК): {near_reading['wind_avg']:.1f} м/с (порывы {near_reading['wind_max']:.1f})\n\n"

    first_h = future_rows[0] if future_rows else f_data[0]
    models = first_h.get("models", {})
    ecmwf = models.get("ecmwf_ifs025", {})
    gfs = models.get("gfs_seamless", {})
    icon = models.get("icon_seamless", {})
    aifs = models.get("ecmwf_aifs025_single", {})

    models_lines = []
    if ecmwf.get("wind_speed") is not None:
        models_lines.append(f"• 🔴 Красный Windy (ECMWF): {ecmwf['wind_speed']:.1f} м/с (пор. {ecmwf.get('wind_gust', 0):.1f}) · {ecmwf.get('wind_dir_compass', '')}")
    if gfs.get("wind_speed") is not None:
        models_lines.append(f"• 🔵 Синий Windy (GFS): {gfs['wind_speed']:.1f} м/с (пор. {gfs.get('wind_gust', 0):.1f}) · {gfs.get('wind_dir_compass', '')}")
    if icon.get("wind_speed") is not None:
        models_lines.append(f"• 🇩🇪 ICON: {icon['wind_speed']:.1f} м/с (пор. {icon.get('wind_gust', 0):.1f})")
    if aifs.get("wind_speed") is not None:
        models_lines.append(f"• 🤖 AIFS (ИИ): {aifs['wind_speed']:.1f} м/с")

    models_str = "\n".join(models_lines)

    summary = (
        f"🔮 Прогноз на 48ч · {target_spot['name']}\n"
        f"{fact_str}"
        f"📊 Модели (ближайшие часы):\n"
        f"{models_str}\n"
        f"⚡ Консенсус: {next_h['wind_speed']} м/с (порывы до {next_h['wind_gust']} м/с) · {next_h['wind_dir_compass']}\n"
        f"• Согласие моделей: {next_h['agreement_label']}"
    )

    for h in future_rows[:8]:
        p = h["consensus"].get("precipitation", 0.0)
        if p >= 1.0:
            sq_time = datetime.datetime.fromisoformat(h["target_time"]).strftime("%H:%M")
            summary += f"\n• 🌧 Дождь: около {sq_time} (~{p:.1f} мм)"
            break

    if next_h.get("is_zakison"):
        summary += "\n⚠️ Внимание: прогнозируется затишье ветра!"
    if next_h.get("is_shift"):
        summary += "\n⚠️ Внимание: прогнозируется резкий поворот ветра!"

    lat = target_spot.get("latitude")
    lon = target_spot.get("longitude")
    if lat and lon:
        summary += f"\n\n🗺 Яндекс.Карты: https://yandex.ru/maps/?pt={lon:.4f},{lat:.4f}&z=13&l=sat"

    station_history = get_station_history(target_spot["id"], hours=14) if has_sensor else None
    chart_png = generate_forecast_chart(target_spot["name"], f_data, hours=48, station_readings=station_history)
    send_func(summary, photo_bytes=chart_png, keyboard_override=get_spot_action_inline_keyboard(target_spot))


def _send_spot_sensor_response(target_spot: dict, req_hours: int, send_func):
    sid = target_spot.get("station_id")
    if not sid:
        nearby_name = target_spot.get("nearby_station_name", "Поляна")
        send_func(
            f"⚠️ На споте «{target_spot['name']}» физический датчик 1chip не установлен.\n\n"
            f"📡 Ближайший онлайн-датчик акватории — «{nearby_name}» (команда: /датчик поляна).\n"
            f"🔮 Для спота «{target_spot['name']}» доступен точный прогноз 4 моделей:\n"
            f"👉 Напишите: /прогноз {target_spot['name']}",
            keyboard_override=get_spot_action_inline_keyboard(target_spot),
        )
        return

    history = get_station_history(target_spot["id"], hours=req_hours)
    chart_png = None
    if sid.isdigit() and (req_hours <= 2 or len(history) < 5):
        cache_file = Path("/tmp") / f"1chip_{sid}_live.png"
        if cache_file.exists():
            try:
                chart_png = cache_file.read_bytes()
            except Exception:
                pass
        if not chart_png:
            try:
                req = urllib.request.Request(f"https://1chip.ru/tmp_wind/{sid}wind_2_hours.png", headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    if resp.status == 200:
                        chart_png = resp.read()
            except Exception:
                pass

    if not history and not chart_png:
        send_func(f"⚠️ Для станции «{target_spot['name']}» (ID {sid}) датчик сейчас офлайн или временно не передаёт данные.\n💡 Доступен прогноз моделей: /прогноз {target_spot['name']}")
        return

    latest = history[-1] if history else get_latest_station_reading(target_spot["id"])
    t_dt = msk_from_timestamp(latest["timestamp"]) if latest else get_msk_now()
    raw_wdir = latest.get("wind_dir") if latest else None
    dir_imp = latest.get("dir_imputed", 0) if latest else 0
    if raw_wdir is not None:
        dir_str = f"{dir_to_compass(raw_wdir)} {int(raw_wdir)}°"
        if dir_imp == 1:
            dir_str += " (аэропорт)"
    else:
        dir_str = "направление неизвестно"
    w_avg = latest["wind_avg"] if latest else 0.0
    w_max = latest["wind_max"] if latest else w_avg
    st_label = f"Метеостанция METAR {sid}" if (sid.isalpha() and len(sid) == 4) else "Станция 1chip"

    if history and len(history) >= 5 and req_hours > 2:
        peak_gust = max(r["wind_max"] for r in history)
        day_avg = sum(r["wind_avg"] for r in history) / len(history)
        msg = (
            f"📡 {st_label} · {target_spot['name']}\n"
            f"• Текущий замер ({t_dt.strftime('%H:%M')}): {w_avg:.1f} м/с (порывы до {w_max:.1f} м/с), {dir_str}\n"
            f"• Пиковый порыв за {req_hours}ч: {peak_gust:.1f} м/с\n"
            f"• Средний за период: {day_avg:.1f} м/с\n"
            f"• Замеров в графике: {len(history)}\n\n"
            f"🔮 Прогноз на 48ч: /прогноз {target_spot['name']}"
        )
    else:
        msg = (
            f"📡 {st_label} · {target_spot['name']}\n"
            f"• Текущий замер ({t_dt.strftime('%H:%M')}): {w_avg:.1f} м/с (порывы до {w_max:.1f} м/с), {dir_str}\n"
            f"• График: за последние {req_hours}ч\n\n"
            f"🔮 Прогноз на 48ч: /прогноз {target_spot['name']}"
        )

    if not chart_png:
        chart_png = generate_1chip_station_chart(target_spot["name"], history, hours=req_hours)
    send_func(msg, photo_bytes=chart_png, keyboard_override=get_spot_action_inline_keyboard(target_spot))


def _send_spot_ice_response(target_spot: dict, send_func):
    detail = get_spot_ice_detail(target_spot["id"], allow_fetch=False)
    card_text = format_spot_ice_detail_text(detail)
    kb_override = get_ice_spot_inline_keyboard(target_spot["id"]) if target_spot.get("ice", {}).get("enabled") else None
    if detail and detail.get("enabled") and detail.get("series"):
        ice_png = generate_ice_chart(target_spot["name"], detail)
        send_func(card_text, photo_bytes=ice_png, keyboard_override=kb_override)
    else:
        send_func(card_text, keyboard_override=kb_override)


def extract_event_photo_url(event) -> Optional[str]:
    obj = None
    if isinstance(event, dict):
        o = event.get("object", event)
        obj = o.get("message", o) if isinstance(o, dict) else None
    elif hasattr(event, "message") and event.message:
        obj = event.message
    elif hasattr(event, "obj") and isinstance(event.obj, dict):
        obj = event.obj.get("message", event.obj)
    elif hasattr(event, "object") and isinstance(event.object, dict):
        obj = event.object.get("message", event.object)

    if not isinstance(obj, dict):
        return None
    if obj.get("photo_url"):
        return str(obj["photo_url"])
    for att in obj.get("attachments", []) or []:
        if not isinstance(att, dict):
            continue
        if att.get("type") == "photo" and isinstance(att.get("photo"), dict):
            sizes = att["photo"].get("sizes", [])
            if sizes:
                best = max(
                    sizes,
                    key=lambda s: (
                        int(s.get("width", 0) or 0) * int(s.get("height", 0) or 0),
                        _VK_PHOTO_TYPE_RANK.get(str(s.get("type", "")).lower(), 0),
                    ),
                )
                if best.get("url"):
                    return str(best["url"])
    return None


def _download_and_save_ice_photo(
    source_url: str,
    report_id: int,
    max_side: int = 1280,
    quality: int = 80,
) -> Optional[str]:
    """Downloads a VK attachment photo, resizes longest side <=1280px, saves JPEG q80 locally."""
    if not source_url or not source_url.lower().startswith(("http://", "https://")):
        return None
    try:
        req = urllib.request.Request(source_url, headers={"User-Agent": "SpotChecker/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_bytes = resp.read(15 * 1024 * 1024)
        if not raw_bytes:
            return None

        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            if max(img.size) > max_side:
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
                img.thumbnail((max_side, max_side), resample)
            media_dir = get_ice_media_dir()
            media_dir.mkdir(parents=True, exist_ok=True)
            out_path = media_dir / f"{int(report_id)}.jpg"
            img.save(out_path, format="JPEG", quality=quality, optimize=True)
        return f"/media/ice/{int(report_id)}.jpg"
    except Exception as e:
        logger.warning(f"Failed downloading/processing ice photo for report #{report_id}: {e}")
        return None


def _resolve_vk_author_name(vk, user_id: Optional[int]) -> str:
    if not user_id:
        return "Участник"
    try:
        res = vk.users.get(user_ids=user_id)
        if res and isinstance(res, list) and isinstance(res[0], dict):
            first = res[0].get("first_name", "")
            last = res[0].get("last_name", "")
            full = f"{first} {last}".strip()
            if full:
                return full
    except Exception:
        pass
    return f"id{user_id}"


def extract_event_data(event):
    text = ""
    peer_id = None
    from_id = None
    payload = None
    ref = None

    if isinstance(event, dict):
        obj = event.get("object", event)
        if isinstance(obj, dict) and "message" in obj:
            obj = obj["message"]
        text = obj.get("text", "")
        peer_id = obj.get("peer_id")
        from_id = obj.get("from_id")
        payload = obj.get("payload")
        ref = obj.get("ref")
    elif hasattr(event, "message") and event.message:
        text = event.message.get("text", "")
        peer_id = event.message.get("peer_id")
        from_id = event.message.get("from_id")
        payload = event.message.get("payload")
        ref = event.message.get("ref")
    elif hasattr(event, "obj") and isinstance(event.obj, dict):
        obj = event.obj.get("message", event.obj)
        text = obj.get("text", "")
        peer_id = obj.get("peer_id")
        from_id = obj.get("from_id")
        payload = obj.get("payload")
        ref = obj.get("ref")
    elif hasattr(event, "object") and isinstance(event.object, dict):
        obj = event.object.get("message", event.object)
        text = obj.get("text", "")
        peer_id = obj.get("peer_id")
        from_id = obj.get("from_id")
        payload = obj.get("payload")
        ref = obj.get("ref")
    elif hasattr(event, "text"):
        text = event.text
        peer_id = event.peer_id
        from_id = getattr(event, "user_id", None)
        payload = getattr(event, "payload", None)
        ref = getattr(event, "ref", None)

    if isinstance(payload, str) and payload:
        try:
            payload = json.loads(payload)
        except Exception:
            payload = None

    clean_text = text.strip() if text else ""
    if clean_text:
        clean_text = re.sub(r"\[club\d+\|[^\]]+\]", "", clean_text).strip()
        clean_text = re.sub(r"@\w+", "", clean_text).strip()

    return clean_text.lower(), peer_id, from_id, payload, ref


def _handle_payload_action(payload: dict, peer_id: int, from_id: Optional[int], send) -> bool:
    act = payload.get("action")
    if act == "sub_spot":
        sid = payload.get("spot_id", "polyana")
        s_obj = get_spot_by_id(sid) or get_default_spot()
        sensor_icon = "📡 " if s_obj.get("station_id") else ""
        send(
            f"📍 Выбран спот: {sensor_icon}{s_obj['name']}\n\nВыберите минимальный порог ветра для оповещения:",
            keyboard_override=get_threshold_select_inline_keyboard(s_obj["id"]),
        )
        return True
    if act == "sub_page":
        page = int(payload.get("page", 0))
        send(
            f"🔔 Выберите спот для подписки (Стр. {page + 1}):\n(Значок 📡 — реальный онлайн-датчик на воде)",
            keyboard_override=get_spot_select_inline_keyboard(page=page),
        )
        return True
    if act == "set_thresh":
        sid = payload.get("spot_id", "polyana")
        speed = float(payload.get("speed", 6.8))
        add_user_subscription(peer_id, sid, speed)
        s_obj = get_spot_by_id(sid) or get_default_spot()
        sensor_icon = "📡 " if s_obj.get("station_id") else ""
        send(
            f"✅ Подписка сохранена!\n\n"
            f"• Спот: {sensor_icon}«{s_obj['name']}»\n"
            f"• Порог оповещения: от {speed:.1f} м/с\n\n"
            f"Как только онлайн-датчик или вечерний прогноз зафиксирует такой ветер, вы сразу получите сигнал в ЛС.",
            keyboard_override=get_after_sub_inline_keyboard(),
        )
        return True
    if act in ("back_to_spots", "add_another_spot"):
        send(
            "🔔 Выберите спот для подписки (Стр. 1):\n(Значок 📡 — реальный онлайн-датчик на воде)",
            keyboard_override=get_spot_select_inline_keyboard(page=0),
        )
        return True
    if act == "show_my_subs":
        send(format_my_subscriptions_text(peer_id), keyboard_override=get_after_sub_inline_keyboard())
        return True
    if act in ("unsub_all", "cancel_sub"):
        remove_user_subscription(peer_id)
        send("❌ Все оповещения о ветре отключены. Чтобы снова настроить: /подписка")
        return True
    if act == "spot_weather":
        sid = payload.get("spot_id", "polyana")
        target_spot = get_spot_by_id(sid) or get_default_spot()
        reading = get_latest_station_reading(target_spot["id"])
        send(format_current_reading_text(target_spot, reading), keyboard_override=get_spot_action_inline_keyboard(target_spot))
        return True
    if act == "catalog_page":
        page = int(payload.get("page", 0))
        send(
            f"🏄 Споты SpotChecker (Стр. {page + 1}):\n(Нажмите на спот для моментального замера ветра)",
            keyboard_override=get_catalog_inline_keyboard(page=page),
        )
        return True
    if act in ("chart", "show_chart"):
        sid = payload.get("spot_id", "polyana")
        target_spot = get_spot_by_id(sid) or get_default_spot()
        send_spot_forecast_response(target_spot, send)
        return True
    if act == "show_sensor":
        sid = payload.get("spot_id", "polyana")
        target_spot = get_spot_by_id(sid) or get_default_spot()
        _send_spot_sensor_response(target_spot, 14, send)
        return True
    if act == "show_ice":
        sid = payload.get("spot_id", "polyana")
        target_spot = get_spot_by_id(sid) or get_default_spot()
        _send_spot_ice_response(target_spot, send)
        return True
    if act == "show_water_level":
        send(format_water_level_bot_message())
        return True
    if act == "ice_report_help":
        send(format_ice_report_guide_text())
        return True
    if act == "set_default_spot":
        sid = payload.get("spot_id", "polyana")
        s_obj = get_spot_by_id(sid) or get_default_spot()
        sub_target = peer_id if peer_id < 2000000000 else (from_id or peer_id)
        upsert_user_settings(sub_target, default_spot_id=s_obj["id"])
        send(
            f"⭐ Спот по умолчанию обновлён: «{s_obj['name']}».\n"
            f"Теперь команды /ветер, /прогноз, /датчик, /лед и /снаряга в ЛС без указания спота будут открывать его автоматически.",
            keyboard_override=get_spot_action_inline_keyboard(s_obj),
        )
        return True
    if act == "default_spot_page":
        page = int(payload.get("page", 0))
        send(
            f"⭐ Выберите ваш основной спот по умолчанию (Стр. {page + 1}):",
            keyboard_override=get_default_spot_inline_keyboard(page=page),
        )
        return True
    if act == "ice_sub":
        sid = payload.get("spot_id", "polyana")
        ev = payload.get("event", "all")
        sub_target = peer_id if peer_id < 2000000000 else (from_id or peer_id)
        add_ice_subscription(sub_target, sid, ev)
        s_obj = get_spot_by_id(sid) or get_default_spot()
        ev_names = {"all": "все события льда", "below4": "вода ниже 4 °C", "freeze": "ожидается ледостав", "report15": "новый замер ≥ 15 см"}
        send(
            f"🔔 Подписка на события льда сохранена!\n"
            f"• Спот: {s_obj['name']}\n"
            f"• Событие: {ev_names.get(ev, ev)}\n\n"
            f"⚠️ {DISCLAIMER_TEXT}"
        )
        return True
    if act == "ice_unsub":
        sid = payload.get("spot_id")
        sub_target = peer_id if peer_id < 2000000000 else (from_id or peer_id)
        remove_ice_subscription(sub_target, sid)
        send(f"🔕 Подписки на события льда по споту отключены.\n\n⚠️ {DISCLAIMER_TEXT}")
        return True
    return False


def _submit_ice_report(
    vk,
    event,
    peer_id: int,
    from_id: Optional[int],
    send,
    spot: dict,
    kind: str,
    value: Optional[float] = None,
    value2: Optional[float] = None,
    value3: Optional[float] = None,
    desc: str = "",
):
    if not spot.get("ice", {}).get("enabled"):
        send(f"⚠️ Спот «{spot['name']}» сухопутный — расчёт льда и замеры воды для него отключены.\n\n⚠️ {DISCLAIMER_TEXT}")
        return
    uid = from_id or peer_id
    now_ts = int(time.time())
    last_rep_ts = get_last_user_ice_report_time(uid, spot["id"])
    if last_rep_ts > 0 and (now_ts - last_rep_ts) < 3600:
        wait_min = max(1, (3600 - (now_ts - last_rep_ts) + 59) // 60)
        send(f"⏳ Ограничение: не чаще 1 замера на спот в час. Повторите для «{spot['name']}» через ~{wait_min} мин.\n\n⚠️ {DISCLAIMER_TEXT}")
        return

    author_name = _resolve_vk_author_name(vk, uid)
    photo_source_url = extract_event_photo_url(event)
    prev_detail = get_spot_ice_detail(spot["id"], allow_fetch=False)
    prev_model_cm = float((prev_detail or {}).get("current", {}).get("h_eff_cm", 0.0)) if (prev_detail and prev_detail.get("current")) else 0.0

    rep_id = save_ice_report(
        spot_id=spot["id"],
        peer_id=uid,
        author_name=author_name,
        reported_at=now_ts,
        kind=kind,
        value=value,
        value2=value2,
        value3=value3,
        photo_url=None,
    )
    photo_url: Optional[str] = None
    if rep_id and photo_source_url:
        photo_url = _download_and_save_ice_photo(photo_source_url, rep_id)
        if photo_url:
            update_ice_report_photo_url(rep_id, photo_url)

    new_summary = recompute_spot_ice(spot, now_ts=now_ts)
    is_divergent = bool(new_summary and new_summary.get("status", {}).get("code") == "discrepant_report")

    if kind == "thickness" and value is not None:
        wh = min(float(value), float(value2 or 0.0))
        eff_cm = (float(value) - wh) + 0.5 * wh
        if not is_divergent and prev_detail and prev_detail.get("current"):
            is_divergent = (eff_cm > 2.0 * prev_model_cm) and ((eff_cm - prev_model_cm) >= 8.0)

        if is_divergent:
            try:
                from services.alert_service import notify_admins_divergent_ice_report
                notify_admins_divergent_ice_report(spot["id"], spot["name"], rep_id or 0, eff_cm, prev_model_cm, author_name, uid)
            except Exception as e_adm:
                logger.warning(f"Failed notifying admins about divergent report: {e_adm}")
        elif eff_cm >= 15.0:
            try:
                from services.alert_service import notify_ice_report_15cm
                notify_ice_report_15cm(spot["id"], spot["name"], eff_cm, author_name, uid, rep_id or now_ts)
            except Exception as e_not:
                logger.warning(f"Failed notifying 15cm report: {e_not}")

    author_link = f"[id{uid}|{author_name}]"
    photo_note = " (с фото 📷)" if photo_url else ""
    rep_tag = f" #{rep_id}" if rep_id else ""
    if is_divergent:
        send(
            f"⚠️ Замер{rep_tag} для спота «{spot['name']}» ({desc}) зафиксирован, "
            f"но расходится с моделью ({prev_model_cm:.1f} см) — к расчёту не применён, нужен второй замер.\n"
            f"• Автор: {author_link}\n\n"
            f"⚠️ {DISCLAIMER_TEXT}"
        )
        return

    send(
        f"✅ Замер{rep_tag} для спота «{spot['name']}» сохранён{photo_note}!\n"
        f"• Зафиксировано: {desc}\n"
        f"• Автор: {author_link}\n"
        f"Модель пересчитана с учётом вашего замера. Детали: /лед {spot['name']}\n\n"
        f"⚠️ {DISCLAIMER_TEXT}"
    )


def _handle_ice_command(vk, event, text_norm: str, peer_id: int, from_id: Optional[int], is_group_chat: bool, send):
    def _ice_target(rest_str: str) -> dict:
        sp = _find_explicit_spot(rest_str)
        if sp:
            return sp
        return get_default_spot()

    if text_norm.startswith("/открыто"):
        sp = _ice_target(text_norm[len("/открыто"):])
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "open_water", desc="открытая вода")
        return
    if text_norm.startswith("/забереги"):
        sp = _ice_target(text_norm[len("/забереги"):])
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "shore_ice", desc="забереги")
        return
    if text_norm.startswith("/шуга"):
        sp = _ice_target(text_norm[len("/шуга"):])
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "shuga", desc="шуга")
        return

    rest = text_norm[len("/лед"):].strip()
    if not rest:
        all_ice = get_all_ice_summaries()
        kb_ov = get_ice_overview_inline_keyboard() if not is_group_chat else None
        send(format_all_ice_summary_text(all_ice), keyboard_override=kb_ov)
        return

    if rest.startswith("удалит"):
        uid = from_id or peer_id
        if uid not in get_admin_peer_ids():
            send(f"⛔ Удалять замеры могут только администраторы (ADMIN_PEER_IDS).\n\n⚠️ {DISCLAIMER_TEXT}")
            return
        m_del = re.search(r"\b(\d+)\b", rest)
        if not m_del:
            send(f"⚠️ Укажите ID замера: /лед удалить <id>\n\n⚠️ {DISCLAIMER_TEXT}")
            return
        rep_id_del = int(m_del.group(1))
        deleted = delete_ice_report(rep_id_del)
        if not deleted:
            send(f"⚠️ Замер #{rep_id_del} не найден.\n\n⚠️ {DISCLAIMER_TEXT}")
            return
        sp_del = get_spot_by_id(deleted["spot_id"])
        if sp_del:
            recompute_spot_ice(sp_del)
        send(f"🗑 Замер #{rep_id_del} ({deleted['spot_id']}) удалён, расчёт обновлён.\n\n⚠️ {DISCLAIMER_TEXT}")
        return

    if rest.startswith("подписк"):
        if is_group_chat:
            send("⚙️ Настройка подписок доступна в ЛС бота: https://vk.me/club241288987?ref=ice\n\n⚠️ " + DISCLAIMER_TEXT)
            return
        sp = _resolve_user_spot(rest, peer_id, is_group_chat)
        ev = "all"
        if "ниже" in rest or "4" in rest:
            ev = "below4"
        elif "ледостав" in rest:
            ev = "freeze"
        elif "15" in rest or "замер" in rest:
            ev = "report15"
        add_ice_subscription(peer_id, sp["id"], ev)
        send(f"🔔 Вы подписались на события льда по споту «{sp['name']}» ({ev}).\n\n⚠️ {DISCLAIMER_TEXT}")
        return

    if rest.startswith("отписк"):
        sp = _find_explicit_spot(rest)
        remove_ice_subscription(peer_id, sp["id"] if sp else None)
        send(f"🔕 Подписка на события льда отключена.\n\n⚠️ {DISCLAIMER_TEXT}")
        return

    if any(w in rest for w in ("открыта", "открыто")):
        sp = _ice_target(rest)
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "open_water", desc="открытая вода")
        return
    if "заберег" in rest:
        sp = _ice_target(rest)
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "shore_ice", desc="забереги")
        return
    if "шуг" in rest:
        sp = _ice_target(rest)
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "shuga", desc="шуга")
        return

    work = rest
    white_cm = 0.0
    snow_cm = None
    m_white = re.search(r"\bбел(?:ый|ого|ое|ая)?\s+(-?\d+(?:[.,]\d+)?)\b", work)
    if m_white:
        white_cm = float(m_white.group(1).replace(",", "."))
        work = work[:m_white.start()] + " " + work[m_white.end():]
    m_snow = re.search(r"\bснег(?:а|у|ом)?\s+(-?\d+(?:[.,]\d+)?)\b", work)
    if m_snow:
        snow_cm = float(m_snow.group(1).replace(",", "."))
        work = work[:m_snow.start()] + " " + work[m_snow.end():]

    m_thick = re.search(r"(?<!\S)[-+]?\d+(?:[.,]\d+)?(?!\S)", work)
    if m_thick:
        total_cm = float(m_thick.group(0).replace(",", "."))
        if total_cm < 0.0 or total_cm > 100.0 or white_cm < 0.0 or (snow_cm is not None and (snow_cm < 0.0 or snow_cm > 200.0)):
            send(f"⚠️ Недопустимое значение: толщина льда должна быть 0–100 см.\n\n⚠️ {DISCLAIMER_TEXT}")
            return
        sp = _ice_target(work)
        desc = f"лёд {total_cm:.1f} см"
        if white_cm > 0:
            desc += f" (белый {white_cm:.1f} см)"
        if snow_cm is not None:
            desc += f", снег {snow_cm:.1f} см"
        _submit_ice_report(vk, event, peer_id, from_id, send, sp, "thickness", value=total_cm, value2=white_cm, value3=snow_cm, desc=desc)
        return

    target_spot = _resolve_user_spot(rest, peer_id, is_group_chat)
    _send_spot_ice_response(target_spot, send)


def handle_message(vk, upload: VkUpload, event):
    text, peer_id, from_id, payload, ref = extract_event_data(event)
    if not peer_id or (not text and not payload and not ref):
        return
    kb = get_main_keyboard()

    def send(msg: str, photo_bytes: Optional[bytes] = None, keyboard_override: Optional[str] = None, attachment: Optional[bytes] = None, **kwargs):
        if photo_bytes is None and attachment is not None:
            photo_bytes = attachment
        vk_attachment = None
        if photo_bytes:
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tf.write(photo_bytes)
                    temp_path = tf.name
                for attempt in range(3):
                    try:
                        photos = upload.photo_messages(photos=temp_path, peer_id=peer_id)
                        if photos:
                            photo = photos[0]
                            vk_attachment = f"photo{photo['owner_id']}_{photo['id']}"
                            break
                    except Exception as e_up:
                        if attempt == 2:
                            logger.error(f"Failed to upload photo to VK after 3 attempts: {e_up}")
                        else:
                            time.sleep(0.6)
            except Exception as e:
                logger.error(f"Failed to prepare photo: {e}")
            finally:
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except Exception:
                        pass

        if peer_id >= 2000000000:
            reply_kb = VkKeyboard.get_empty_keyboard()
        elif keyboard_override:
            reply_kb = keyboard_override
        else:
            reply_kb = kb

        vk.messages.send(
            peer_id=peer_id,
            random_id=get_random_id(),
            message=msg,
            attachment=vk_attachment,
            keyboard=reply_kb,
        )

    # A. Deep link (ref=sub_<spot_id>[_<speed>])
    if ref and isinstance(ref, str) and ref.startswith("sub_"):
        spot_obj, r_speed = _parse_sub_deeplink(ref)
        add_user_subscription(peer_id, spot_obj["id"], r_speed)
        sensor_icon = "📡 " if spot_obj.get("station_id") else ""
        send(
            f"🤙 Привет! Вы перешли по ссылке с сайта SpotChecker.\n\n"
            f"✅ Оформлена подписка на спот {sensor_icon}«{spot_obj['name']}» от {r_speed:.1f} м/с!\n\n"
            f"Бот пришлёт оповещение лично вам в ЛС при включении ветра.\n"
            f"Управлять подписками: /моя_подписка\n"
            f"Отписаться: /отписка",
            keyboard_override=get_after_sub_inline_keyboard(),
        )
        return

    # B. Inline button payloads
    if payload and isinstance(payload, dict) and _handle_payload_action(payload, peer_id, from_id, send):
        return

    is_group_chat = peer_id >= 2000000000
    if is_group_chat:
        t_lower = text.lower()
        if t_lower.startswith("бот,") or t_lower.startswith("бот "):
            text = text[4:].strip()
            if not text.startswith("/"):
                text = "/" + text
        elif not text.startswith("/"):
            return

        if text.startswith(("/подписк", "/моя_подписк", "/отписк", "/мой_спот")):
            send("⚙️ Личные настройки и оповещения доступны в ЛС бота: https://vk.me/club241288987?ref=sub")
            return
    else:
        t_clean = text.lower().strip()
        if t_clean in _PM_TEXT_ALIASES:
            text = _PM_TEXT_ALIASES[t_clean]
        elif re.match(r"^(открыто|открытая вода|забереги|шуга)\b", t_clean.replace("ё", "е")):
            text = "/" + t_clean
        elif t_clean in ("вперёд ▶", "вперед ▶", "вперёд", "вперед"):
            send(
                "🔔 Выберите спот для подписки (Стр. 2):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=1),
            )
            return
        elif t_clean in ("◀ назад", "назад", "➕ добавить ещё спот", "добавить ещё спот", "добавить спот", "🔙 назад к спотам", "назад к спотам"):
            send(
                "🔔 Выберите спот для подписки (Стр. 1):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=0),
            )
            return
        elif t_clean in ("❌ отмена", "отмена", "cancel"):
            send("Действие отменено. Напишите /помощь для списка команд.")
            return
        elif not text.startswith("/"):
            matched_spot = _find_explicit_spot(text)
            if matched_spot:
                reading = get_latest_station_reading(matched_spot["id"])
                send(format_current_reading_text(matched_spot, reading), keyboard_override=get_spot_action_inline_keyboard(matched_spot))
                return
            send("Я не совсем понял запрос 🤔 Нажмите на кнопки в меню или напишите /помощь для списка команд.")
            return

    text_norm = text.replace("ё", "е")

    # Ice & Water commands
    if text_norm.startswith(("/лед", "/открыто", "/забереги", "/шуга")):
        _handle_ice_command(vk, event, text_norm, peer_id, from_id, is_group_chat, send)
        return

    if text.startswith("/ветер"):
        target_spot = _resolve_user_spot(text[len("/ветер"):], peer_id, is_group_chat)
        reading = get_latest_station_reading(target_spot["id"])
        send(format_current_reading_text(target_spot, reading), keyboard_override=get_spot_action_inline_keyboard(target_spot))
        return

    if text.startswith(("/датчик", "/1чип")):
        rest_s = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        target_spot = _resolve_user_spot(rest_s, peer_id, is_group_chat)
        req_hours = 14
        for tok in text.split()[1:]:
            if tok.isdigit() and 1 <= int(tok) <= 72:
                req_hours = int(tok)
                break
        _send_spot_sensor_response(target_spot, req_hours, send)
        return

    if text.startswith("/сводка"):
        from services.cherepovets_summary import get_cherepovets_summary
        sum_data = get_cherepovets_summary()
        if not sum_data or "error" in sum_data:
            send("⚠️ Не удалось сформировать сводку по Череповцу.")
            return
        st = sum_data["status"]
        bw = sum_data["best_window"]
        top_s = ", ".join(s["name"] for s in sum_data["spot_recommendations"]["top"][:3]) or "нет явных фаворитов"
        avoid_s = ", ".join(s["name"] for s in (sum_data["spot_recommendations"]["danger"] + sum_data["spot_recommendations"]["caution"])[:2]) or "опасных нет"
        g = sum_data["gear"]
        send(
            f"🚦 СВОДНЫЙ ВЕРДИКТ · ЧЕРЕПОВЕЦ & РЫБИНКА\n"
            f"• Статус: {st['title']}\n"
            f"• Лучшее окно: {bw['window_str']} (пик {bw['peak_speed']} м/с, порывы до {bw['peak_gust']} м/с, {bw['dominant_direction']})\n"
            f"• 🏆 Куда ехать: {top_s}\n"
            f"• ⛔ Осторожно: {avoid_s}\n"
            f"• 🪁 Снаряга (80 кг): Кайт {g['kite_twintip']} / Винг {g['wingfoil']}\n"
            f"• Уверенность моделей: {sum_data['confidence']['label']}\n\n"
            f"👉 {sum_data['human_verdict']}\n"
            f"🌐 Интерактивный дашборд: {PUBLIC_BASE_URL}"
        )
        return

    if text.startswith("/споты"):
        if is_group_chat:
            send(format_spots_chat_catalog_text())
        else:
            send(format_spots_catalog_text(), keyboard_override=get_catalog_inline_keyboard(page=0))
        return

    if text.startswith("/сравнить"):
        from services.spot_comparator import compare_spots_today, format_spot_comparison_text
        send(format_spot_comparison_text(compare_spots_today()))
        return

    if text.startswith("/прогноз"):
        target_spot = _resolve_user_spot(text[len("/прогноз"):], peer_id, is_group_chat)
        send_spot_forecast_response(target_spot, send)
        return

    if text.startswith(("/все", "/всё")):
        send(format_core_spots_summary())
        return

    if text.startswith("/радар"):
        send(
            "🌧 РАДАР ТУЧ И ДОПЛЕР-НАУКАСТИНГ\n\n"
            "Интерактивная спутниковая карта спотов и грозовых фронтов:\n"
            f"🔗 {PUBLIC_BASE_URL}/#radar\n\n"
            "📡 Радар ДМРЛ Гидрометцентра (Вологда, Кострома, Тверь):\n"
            "🔗 https://meteoinfo.ru/nowcasting\n\n"
            "⚠️ Памятка райдера:\n"
            "• Зелёные зоны — моросящий дождь, ветер обычно сохраняется.\n"
            "• Жёлтые/оранжевые — плотная туча, возможен резкий скачок ветра.\n"
            "• Красные/фиолетовые — грозовой очаг и шквал (18–25 м/с). Немедленно выходите на берег!"
        )
        return

    if text.startswith("/снаряга"):
        parts = text.split()
        if is_group_chat and len(parts) == 1:
            send("📐 Чтобы рассчитать размер снаряги в беседе, укажите вес (кг):\nПример: /снаряга 85 или /снаряга 80 7.5 мякса")
            return

        u_settings = get_user_settings(peer_id) if not is_group_chat else {}
        saved_weight = u_settings.get("default_weight_kg")
        weight = float(saved_weight) if saved_weight else 80.0
        custom_weight_set = False
        custom_wind = None

        for p in parts[1:]:
            try:
                val = float(p.replace(",", "."))
                if 40 <= val <= 140 and not custom_weight_set:
                    weight = val
                    custom_weight_set = True
                elif 3.0 <= val <= 30.0 and custom_wind is None:
                    custom_wind = val
            except ValueError:
                pass

        target_spot = _resolve_user_spot(text[len("/снаряга"):], peer_id, is_group_chat)
        if custom_wind is not None:
            current_wind = custom_wind
        else:
            reading = get_latest_station_reading(target_spot["id"])
            if reading and not reading.get("is_stale", False):
                current_wind = reading["wind_avg"]
            else:
                fc = update_spot_forecast(target_spot["id"])
                current_wind = fc[0]["consensus"]["wind_speed"] if fc else 8.0

        calc = calculate_gear_sizes(current_wind, weight)
        if calc["status"] != "ok":
            send(f"⚠️ {calc['message']} (ветер на «{target_spot['name']}»: {current_wind:.1f} м/с)")
            return

        recs = calc["recommendations"]
        send(
            f"📐 Подбор снаряги · {target_spot['name']} · ветер {current_wind:.1f} м/с ({calc['wind_knots']} kts) · вес {weight:.0f} кг:\n\n"
            f"🏄‍♂️ {recs['wingfoil']['name']}: {recs['wingfoil']['size']} (фойл {recs['wingfoil']['ideal_foil']})\n"
            f"🪁 {recs['kite_twintip']['name']}: {recs['kite_twintip']['size']}\n"
            f"🛸 {recs['kite_foil']['name']}: {recs['kite_foil']['size']}\n"
            f"⛵ {recs['windsurf']['name']}: {recs['windsurf']['size']}\n\n"
            f"💡 Пересчитать: /снаряга <вес> [ветер] [спот] · Запомнить вес: /вес {weight:.0f}"
        )
        return

    if text.startswith("/точность"):
        target_spot = _resolve_user_spot(text[len("/точность"):], peer_id, is_group_chat)
        eval_res = evaluate_models_for_spot(target_spot["id"], days=3)
        if "error" in eval_res or not eval_res.get("rankings"):
            fallback_msg = eval_res.get("message") or eval_res.get("error") or "Недостаточно накопленных данных датчика для расчёта точности моделей."
            send(f"⚠️ {fallback_msg}")
            return

        lines = [f"🎯 Рейтинг моделей против датчика · {target_spot['name']}:"]
        for idx, r in enumerate(eval_res["rankings"], 1):
            icon = "🥇" if idx == 1 else ("🥈" if idx == 2 else "🥉")
            lines.append(
                f"{icon} {r['model_name']}\n"
                f"   • Средняя погрешность: {r['mae']} м/с\n"
                f"   • Тенденция: {r['bias_description']}"
            )
        lines.append("\n(Проверено по реальным почасовым замерам за 3 дня)")
        send("\n".join(lines))
        return

    if text_norm.startswith("/мой_спот"):
        rest_ms = text_norm[len("/мой_спот"):].strip()
        sp = _find_explicit_spot(rest_ms) if rest_ms else None
        if sp:
            upsert_user_settings(peer_id, default_spot_id=sp["id"])
            send(
                f"⭐ Основной спот сохранён: «{sp['name']}».\n"
                f"Команды /ветер, /прогноз, /датчик, /лед и /снаряга без аргументов теперь используют этот спот.",
                keyboard_override=get_spot_action_inline_keyboard(sp),
            )
            return
        cur_sid = get_user_settings(peer_id).get("default_spot_id") or get_default_spot().get("id")
        cur_spot = get_spot_by_id(cur_sid) or get_default_spot()
        send(
            f"⭐ Ваш текущий спот по умолчанию: «{cur_spot['name']}».\n\n"
            f"Выберите спот кнопкой ниже или напишите: /мой_спот мякса",
            keyboard_override=get_default_spot_inline_keyboard(page=0),
        )
        return

    if text_norm.startswith("/вес"):
        m_w = re.search(r"(-?\d+(?:[.,]\d+)?)", text_norm[len("/вес"):])
        if not m_w:
            cur_w = get_user_settings(peer_id).get("default_weight_kg") or 80.0
            send(f"⚖️ Ваш сохранённый вес: {float(cur_w):.0f} кг.\nЧтобы изменить, напишите: /вес 85")
            return
        w_val = float(m_w.group(1).replace(",", "."))
        if w_val < 30.0 or w_val > 160.0:
            send("⚠️ Допустимый вес для расчёта снаряжения: от 30 до 160 кг.")
            return
        upsert_user_settings(peer_id, default_weight_kg=w_val)
        send(f"✅ Вес {w_val:.0f} кг сохранён и будет использоваться в /снаряга по умолчанию.")
        return

    if text.startswith(("/моя_подписка", "/подписки")):
        send(format_my_subscriptions_text(peer_id), keyboard_override=get_after_sub_inline_keyboard())
        return

    if text.startswith("/подписка"):
        tokens = text.split()
        target_spot = None
        speed = None
        for tok in tokens[1:]:
            try:
                val = float(tok.replace(",", "."))
                if 3.0 <= val <= 25.0:
                    speed = val
                    continue
            except ValueError:
                pass
            s = _find_explicit_spot(tok)
            if s:
                target_spot = s

        if target_spot or speed:
            target_spot = target_spot or get_default_spot()
            speed = speed or 6.8
            add_user_subscription(peer_id, target_spot["id"], speed)
            sensor_icon = "📡 " if target_spot.get("station_id") else ""
            send(
                f"✅ Оформлена подписка!\n\n"
                f"• Спот: {sensor_icon}{target_spot['name']}\n"
                f"• Порог ветра: от {speed:.1f} м/с\n\n"
                f"Бот пришлёт сигнал лично вам в ЛС при включении ветра или хорошем вечернем прогнозе.\n"
                f"Посмотреть все подписки: /моя_подписка",
                keyboard_override=get_after_sub_inline_keyboard(),
            )
            return

        send(
            "🔔 НАСТРОЙКА ОПОВЕЩЕНИЙ О ВЕТРЕ (Стр. 1)\n\n"
            "Выберите спот, за которым хотите следить:\n"
            "(Значок 📡 — реальный датчик 1chip на воде)",
            keyboard_override=get_spot_select_inline_keyboard(page=0),
        )
        return

    if text.startswith("/отписка"):
        rest_unsub = text[len("/отписка"):].strip()
        sp_unsub = _find_explicit_spot(rest_unsub) if rest_unsub else None
        if sp_unsub:
            remove_user_subscription(peer_id, sp_unsub["id"])
            send(
                f"❌ Подписка на спот «{sp_unsub['name']}» отключена.\n"
                f"Остальные подписки: /моя_подписка",
                keyboard_override=get_after_sub_inline_keyboard(),
            )
            return
        remove_user_subscription(peer_id)
        send("❌ Все оповещения о ветре отключены. Чтобы снова настроить: /подписка")
        return

    if text_norm.startswith("/вода"):
        rest_w = text_norm[len("/вода"):].strip()
        m_wtemp = re.search(r"(?<!\S)[-+]?\d+(?:[.,]\d+)?(?!\S)", rest_w)
        if m_wtemp:
            w_val = float(m_wtemp.group(0).replace(",", "."))
            if w_val < -0.5 or w_val > 25.0:
                send(f"⚠️ Недопустимая температура воды ({w_val:.1f} °C): допускается от -0.5 до +25.0 °C.\n\n⚠️ {DISCLAIMER_TEXT}")
                return
            sp = _find_explicit_spot(rest_w) or get_default_spot()
            _submit_ice_report(vk, event, peer_id, from_id, send, sp, "water_temp", value=w_val, desc=f"температура воды {w_val:+.1f} °C")
            return
        send(format_water_level_bot_message())
        return

    if text.startswith(("/уровень", "/гэс")):
        send(format_water_level_bot_message())
        return

    if text.startswith(("/помощь", "/help")):
        send(format_chat_help_text() if is_group_chat else format_pm_help_text())
        return

    if peer_id < 2000000000:
        send("⚠️ Неизвестная команда. Напишите /помощь, чтобы посмотреть все команды бота.")


def send_direct_messages(peer_ids: List[int], message: str, photo_bytes: Optional[bytes] = None):
    """Sends a notification directly to an explicit list of VK peer_ids."""
    if not VK_GROUP_TOKEN or not peer_ids:
        return
    try:
        vk_session = vk_api.VkApi(token=VK_GROUP_TOKEN)
        vk = vk_session.get_api()
        upload = VkUpload(vk_session)
        for pid in sorted({int(x) for x in peer_ids if x}):
            attachment = None
            if photo_bytes:
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                        tf.write(photo_bytes)
                        temp_path = tf.name
                    photos = upload.photo_messages(photos=temp_path, peer_id=pid)
                    if photos:
                        attachment = f"photo{photos[0]['owner_id']}_{photos[0]['id']}"
                except Exception as e_up:
                    logger.warning(f"Direct photo upload failed for {pid}: {e_up}")
                finally:
                    if temp_path and os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
            try:
                vk.messages.send(
                    peer_id=pid,
                    random_id=get_random_id(),
                    message=message,
                    attachment=attachment,
                )
            except Exception as e_send:
                logger.warning(f"Direct message send failed for {pid}: {e_send}")
    except Exception as err:
        logger.error(f"Direct messages session error: {err}")


def broadcast_alert(message: str, photo_bytes: Optional[bytes] = None, spot_id: Optional[str] = None, current_speed: Optional[float] = None):
    if not VK_GROUP_TOKEN:
        return

    all_subs = load_all_subscriptions()
    if not all_subs:
        return

    target_peers = set()
    for pid_str, entry in all_subs.items():
        try:
            peer_id = int(pid_str)
        except ValueError:
            continue

        user_subs = entry.get("subscriptions", [])
        if not spot_id:
            if user_subs:
                target_peers.add(peer_id)
        else:
            for s in user_subs:
                if s.get("spot_id") == spot_id:
                    thresh = float(s.get("threshold", 6.8))
                    if current_speed is None or current_speed >= thresh:
                        target_peers.add(peer_id)
                        break

    if not target_peers:
        logger.info(f"Broadcast: no subscribers matched spot={spot_id}, speed={current_speed}")
        return

    try:
        vk_session = vk_api.VkApi(token=VK_GROUP_TOKEN)
        vk = vk_session.get_api()
        upload = VkUpload(vk_session)

        for peer_id in target_peers:
            attachment = None
            if photo_bytes:
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                        tf.write(photo_bytes)
                        temp_path = tf.name
                    for attempt in range(3):
                        try:
                            photos = upload.photo_messages(photos=temp_path, peer_id=peer_id)
                            if photos:
                                photo = photos[0]
                                attachment = f"photo{photo['owner_id']}_{photo['id']}"
                                break
                        except Exception as e_up:
                            if attempt == 2:
                                logger.error(f"Failed to upload broadcast photo for peer {peer_id}: {e_up}")
                            else:
                                time.sleep(0.6)
                finally:
                    if temp_path and os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
            try:
                vk.messages.send(
                    peer_id=peer_id,
                    random_id=get_random_id(),
                    message=message,
                    attachment=attachment,
                )
            except Exception as e:
                logger.error(f"Error sending alert to {peer_id}: {e}")
    except Exception as err:
        logger.error(f"Broadcast error: {err}")


def run_vk_bot(_max_iterations: Optional[int] = None):
    if not VK_GROUP_TOKEN:
        logger.warning("=" * 60)
        logger.warning("[VK BOT] Токен группы ВКонтакте (VK_GROUP_TOKEN) не задан в .env!")
        logger.warning("[VK BOT] Веб-интерфейс и сбор данных работают. Как только получите токен группы VK, укажите его в .env и перезапустите.")
        logger.warning("=" * 60)
        return

    logger.info("Запуск VK Bots LongPoll...")
    backoff = 5
    iterations = 0
    while _max_iterations is None or iterations < _max_iterations:
        iterations += 1
        try:
            vk_session = vk_api.VkApi(token=VK_GROUP_TOKEN)
            vk = vk_session.get_api()
            upload = VkUpload(vk_session)

            group_info = vk.groups.getById()
            group_id = group_info[0]["id"]
            group_name = group_info[0].get("name", "Community")
            logger.info(f"VK Bot успешно авторизован в сообществе «{group_name}» (ID: {group_id})!")

            bot_lp = VkBotLongPoll(vk_session, group_id)
            logger.info("VK Bot LongPoll запущен! Слушаем входящие сообщения из ЛС и бесед...")
            backoff = 5

            while _max_iterations is None or iterations <= _max_iterations:
                try:
                    for event in bot_lp.listen():
                        backoff = 5
                        if event.type == VkBotEventType.MESSAGE_NEW:
                            try:
                                handle_message(vk, upload, event)
                            except Exception as err:
                                logger.error(f"Error handling VK message: {err}", exc_info=True)
                    if _max_iterations is not None:
                        break
                except Exception as loop_err:
                    logger.error(f"VK LongPoll reconnecting due to error: {loop_err}")
                    time.sleep(3)
                    break
        except Exception as e:
            logger.error(f"VK Bot connection/auth error (retry in {backoff}s): {e}", exc_info=True)
            time.sleep(backoff)
            backoff = min(60, backoff * 2)


_VK_BOT_THREAD: Optional[threading.Thread] = None


def is_vk_bot_alive() -> bool:
    return _VK_BOT_THREAD is not None and _VK_BOT_THREAD.is_alive()


def start_vk_bot_thread() -> threading.Thread:
    global _VK_BOT_THREAD
    thread = threading.Thread(target=run_vk_bot, daemon=True, name="VKBotThread")
    thread.start()
    _VK_BOT_THREAD = thread
    return thread
