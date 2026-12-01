import io
import os
import time
import logging
import threading
import datetime
import json
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Optional, Dict, Any, List

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import vk_api
import re
from vk_api.longpoll import VkLongPoll, VkEventType
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.upload import VkUpload
from vk_api.keyboard import VkKeyboard, VkKeyboardColor
from vk_api.utils import get_random_id

from config import VK_GROUP_TOKEN, load_spots, get_spot_by_id, get_default_spot, get_msk_now, msk_from_timestamp, get_admin_peer_ids, get_ice_media_dir
from db import (
    get_latest_station_reading,
    get_station_history,
    load_all_subscriptions,
    save_all_subscriptions,
    get_user_subscriptions,
    add_user_subscription,
    remove_user_subscription,
    get_subscribed_chats,
    get_ice_reports,
    save_ice_report,
    update_ice_report_photo_url,
    delete_ice_report,
    get_last_user_ice_report_time,
    add_ice_subscription,
    remove_ice_subscription,
    get_user_ice_subscriptions,
)
from services.forecast_service import update_spot_forecast, evaluate_shore_safety, calculate_wind_quality, calculate_felt_wind, calculate_wind_chill
from services.water_level_service import format_water_level_bot_message, get_water_level_summary
from services.chart_generator import generate_forecast_chart, generate_1chip_station_chart, generate_ice_chart
from services.model_evaluator import evaluate_models_for_spot
from services.gear_calculator import calculate_gear_sizes
from services.ice_data import get_all_ice_summaries, get_spot_ice_detail, recompute_spot_ice
from services.ice_service import DISCLAIMER_TEXT

logger = logging.getLogger("vk_bot")

def save_subscribed_chat(peer_id: int):
    add_user_subscription(peer_id, "polyana", 6.8)

def remove_subscribed_chat(peer_id: int):
    remove_user_subscription(peer_id)

def get_main_keyboard() -> str:
    keyboard = VkKeyboard(one_time=False)
    keyboard.add_button("/ветер", color=VkKeyboardColor.PRIMARY)
    keyboard.add_button("/прогноз", color=VkKeyboardColor.PRIMARY)
    keyboard.add_line()
    keyboard.add_button("/датчик", color=VkKeyboardColor.PRIMARY)
    keyboard.add_button("/снаряга", color=VkKeyboardColor.SECONDARY)
    keyboard.add_line()
    keyboard.add_button("/споты", color=VkKeyboardColor.SECONDARY)
    keyboard.add_button("/сравнить", color=VkKeyboardColor.POSITIVE)
    keyboard.add_line()
    keyboard.add_button("/подписка", color=VkKeyboardColor.POSITIVE)
    keyboard.add_button("/моя_подписка", color=VkKeyboardColor.SECONDARY)
    keyboard.add_line()
    keyboard.add_button("/сводка", color=VkKeyboardColor.SECONDARY)
    keyboard.add_button("/уровень", color=VkKeyboardColor.PRIMARY)
    keyboard.add_button("/лед", color=VkKeyboardColor.PRIMARY)
    keyboard.add_line()
    keyboard.add_button("/помощь", color=VkKeyboardColor.SECONDARY)
    return keyboard.get_keyboard()

def get_spot_select_inline_keyboard(page: int = 0) -> str:
    kb = VkKeyboard(inline=True)
    if page == 0:
        # Page 1: Cherepovets core spots (6)
        kb.add_button("📡 Поляна", color=VkKeyboardColor.PRIMARY, payload={"action": "sub_spot", "spot_id": "polyana"})
        kb.add_button("Вичелово", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "vichelovo"})
        kb.add_line()
        kb.add_button("📡 Городище", color=VkKeyboardColor.PRIMARY, payload={"action": "sub_spot", "spot_id": "gorodishhe"})
        kb.add_button("Костяевка", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "kostyaevka"})
        kb.add_line()
        kb.add_button("Мякса", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "myaksa"})
        kb.add_button("Костинское", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "kostinskoe"})
        kb.add_line()
        kb.add_button("Вперёд ▶", color=VkKeyboardColor.POSITIVE, payload={"action": "sub_page", "page": 1})
        kb.add_line()
        kb.add_button("📋 Мои подписки", color=VkKeyboardColor.SECONDARY, payload={"action": "show_my_subs"})
        kb.add_button("❌ Отмена", color=VkKeyboardColor.NEGATIVE, payload={"action": "cancel_sub"})
    elif page == 1:
        # Page 2: Yaroslavl & Sheksna spots (6)
        kb.add_button("Шексна пляж", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "sheksna_city"})
        kb.add_button("Суда", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "suda_mouth"})
        kb.add_line()
        kb.add_button("📡 Рыбинск (Аквилон)", color=VkKeyboardColor.PRIMARY, payload={"action": "sub_spot", "spot_id": "rybinsk"})
        kb.add_button("Бухта Коприно", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "koprino"})
        kb.add_line()
        kb.add_button("Прусово (Волга)", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "prusovo"})
        kb.add_button("Федорково", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "fedorkovo"})
        kb.add_line()
        kb.add_button("◀ Назад", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_page", "page": 0})
        kb.add_button("Вперёд ▶", color=VkKeyboardColor.POSITIVE, payload={"action": "sub_page", "page": 2})
        kb.add_line()
        kb.add_button("📋 Мои подписки", color=VkKeyboardColor.SECONDARY, payload={"action": "show_my_subs"})
        kb.add_button("❌ Отмена", color=VkKeyboardColor.NEGATIVE, payload={"action": "cancel_sub"})
    else:
        # Page 3: Lakes (7)
        kb.add_button("Плещеево озеро", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "pleshcheevo"})
        kb.add_button("оз. Великое", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "velikoe_yakhrobol"})
        kb.add_line()
        kb.add_button("Кубенское озеро", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "kubenskoe"})
        kb.add_button("Белое озеро", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "beloe"})
        kb.add_line()
        kb.add_button("Онежское (Андома)", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "vytegra"})
        kb.add_button("Шексна (вдхр)", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_spot", "spot_id": "sheksna_reservoir"})
        kb.add_line()
        kb.add_button("◀ Назад", color=VkKeyboardColor.SECONDARY, payload={"action": "sub_page", "page": 1})
        kb.add_line()
        kb.add_button("📋 Мои подписки", color=VkKeyboardColor.SECONDARY, payload={"action": "show_my_subs"})
        kb.add_button("❌ Отмена", color=VkKeyboardColor.NEGATIVE, payload={"action": "cancel_sub"})
    return kb.get_keyboard()

def get_threshold_select_inline_keyboard(spot_id: str) -> str:
    kb = VkKeyboard(inline=True)
    kb.add_button("5.0 м/с · Фойл", color=VkKeyboardColor.SECONDARY, payload={"action": "set_thresh", "spot_id": spot_id, "speed": 5.0})
    kb.add_button("6.8 м/с · Кайт", color=VkKeyboardColor.POSITIVE, payload={"action": "set_thresh", "spot_id": spot_id, "speed": 6.8})
    kb.add_line()
    kb.add_button("8.5 м/с · Ветродуй", color=VkKeyboardColor.PRIMARY, payload={"action": "set_thresh", "spot_id": spot_id, "speed": 8.5})
    kb.add_button("10.5 м/с · Хардкор", color=VkKeyboardColor.NEGATIVE, payload={"action": "set_thresh", "spot_id": spot_id, "speed": 10.5})
    kb.add_line()
    kb.add_button("🔙 Назад к спотам", color=VkKeyboardColor.SECONDARY, payload={"action": "back_to_spots"})
    return kb.get_keyboard()

def get_after_sub_inline_keyboard() -> str:
    kb = VkKeyboard(inline=True)
    kb.add_button("➕ Добавить ещё спот", color=VkKeyboardColor.PRIMARY, payload={"action": "add_another_spot"})
    kb.add_button("📋 Мои подписки", color=VkKeyboardColor.SECONDARY, payload={"action": "show_my_subs"})
    kb.add_line()
    kb.add_button("❌ Отписаться", color=VkKeyboardColor.NEGATIVE, payload={"action": "unsub_all"})
    return kb.get_keyboard()

def get_spot_action_inline_keyboard(spot: dict) -> str:
    kb = VkKeyboard(inline=True)
    lat = spot.get("latitude", 59.054555)
    lon = spot.get("longitude", 37.831272)
    yandex_url = f"https://yandex.ru/maps/?pt={lon:.5f},{lat:.5f}&z=14&l=sat"
    kb.add_openlink_button("🗺 Яндекс.Карты", yandex_url)
    kb.add_button("/прогноз", color=VkKeyboardColor.PRIMARY, payload={"action": "show_chart", "spot_id": spot["id"]})
    kb.add_line()
    kb.add_button("/подписка", color=VkKeyboardColor.POSITIVE, payload={"action": "sub_spot", "spot_id": spot["id"]})
    return kb.get_keyboard()

def get_catalog_inline_keyboard(page: int = 0) -> str:
    kb = VkKeyboard(inline=True)
    if page == 0:
        kb.add_button("📡 Поляна", color=VkKeyboardColor.PRIMARY, payload={"action": "spot_weather", "spot_id": "polyana"})
        kb.add_button("Вичелово", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "vichelovo"})
        kb.add_line()
        kb.add_button("📡 Городище", color=VkKeyboardColor.PRIMARY, payload={"action": "spot_weather", "spot_id": "gorodishhe"})
        kb.add_button("Костяевка", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "kostyaevka"})
        kb.add_line()
        kb.add_button("Мякса", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "myaksa"})
        kb.add_button("Костинское", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "kostinskoe"})
        kb.add_line()
        kb.add_button("Ярославль & Юг ▶", color=VkKeyboardColor.POSITIVE, payload={"action": "catalog_page", "page": 1})
    elif page == 1:
        kb.add_button("📡 Рыбинск (Аквилон)", color=VkKeyboardColor.PRIMARY, payload={"action": "spot_weather", "spot_id": "rybinsk"})
        kb.add_button("Прусово (Волга)", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "prusovo"})
        kb.add_line()
        kb.add_button("Бухта Коприно", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "koprino"})
        kb.add_button("Федорково", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "fedorkovo"})
        kb.add_line()
        kb.add_button("Шексна пляж", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "sheksna_city"})
        kb.add_button("Суда", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "suda_mouth"})
        kb.add_line()
        kb.add_button("◀ Север", color=VkKeyboardColor.SECONDARY, payload={"action": "catalog_page", "page": 0})
        kb.add_button("Озёра ▶", color=VkKeyboardColor.POSITIVE, payload={"action": "catalog_page", "page": 2})
    else:
        kb.add_button("Плещеево озеро", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "pleshcheevo"})
        kb.add_button("оз. Великое", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "velikoe_yakhrobol"})
        kb.add_line()
        kb.add_button("Кубенское озеро", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "kubenskoe"})
        kb.add_button("Белое озеро", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "beloe"})
        kb.add_line()
        kb.add_button("Онежское (Андома)", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "vytegra"})
        kb.add_button("Шексна (вдхр)", color=VkKeyboardColor.SECONDARY, payload={"action": "spot_weather", "spot_id": "sheksna_reservoir"})
        kb.add_line()
        kb.add_button("◀ Назад", color=VkKeyboardColor.SECONDARY, payload={"action": "catalog_page", "page": 1})
    return kb.get_keyboard()


def _find_explicit_spot(text: str) -> Optional[dict]:
    t = text.lower().replace("ё", "е")
    spots = load_spots()

    # 1. Direct keywords and common aliases
    if any(w in t for w in ["прусов", "прусово"]):
        s = get_spot_by_id("prusovo")
        if s: return s
    if any(w in t for w in ["коприн", "коприно", "взмор"]):
        s = get_spot_by_id("koprino")
        if s: return s
    if any(w in t for w in ["плещеев", "переславл", "синий камень", "серфпоинт"]):
        s = get_spot_by_id("pleshcheevo")
        if s: return s
    if any(w in t for w in ["велик", "яхробол", "некрасовск"]):
        s = get_spot_by_id("velikoe_yakhrobol")
        if s: return s
    if any(w in t for w in ["рыбинск", "аквилон", "свингин"]):
        s = get_spot_by_id("rybinsk")
        if s: return s
    if any(w in t for w in ["шлюз", "вдхр", "водохранилищ"]):
        s = get_spot_by_id("sheksna_reservoir")
        if s: return s
    if any(w in t for w in ["шексн", "пляж", "горпляж", "зашексн", "архангельск"]):
        s = get_spot_by_id("sheksna_city")
        if s: return s
    if any(w in t for w in ["мякс"]):
        s = get_spot_by_id("myaksa")
        if s: return s
    if any(w in t for w in ["костяев"]):
        s = get_spot_by_id("kostyaevka")
        if s: return s
    if any(w in t for w in ["полян"]):
        s = get_spot_by_id("polyana")
        if s: return s
    if any(w in t for w in ["городищ"]):
        s = get_spot_by_id("gorodishhe")
        if s: return s
    if any(w in t for w in ["вичел"]):
        s = get_spot_by_id("vichelovo")
        if s: return s
    if any(w in t for w in ["костин", "рощин"]):
        s = get_spot_by_id("kostinskoe")
        if s: return s
    if any(w in t for w in ["аэропорт", "ulwc", "ботово"]):
        s = get_spot_by_id("airport_cherepovets")
        if s: return s
    if any(w in t for w in ["федорков"]):
        s = get_spot_by_id("fedorkovo")
        if s: return s
    if any(w in t for w in ["новое", "кубен", "пески"]):
        s = get_spot_by_id("kubenskoe")
        if s: return s
    if any(w in t for w in ["белозер", "белое"]):
        s = get_spot_by_id("beloe")
        if s: return s
    if any(w in t for w in ["вытегр", "онег", "андом"]):
        s = get_spot_by_id("vytegra")
        if s: return s
    if any(w in t for w in ["суда"]):
        s = get_spot_by_id("suda_mouth")
        if s: return s

    # 2. General matching by ID or significant words
    for s in spots:
        if s["id"] in t or s["name"].lower().replace("ё", "е") in t:
            return s
        words = [w for w in re.split(r'[\s\(\)/]+', s["name"].lower().replace("ё", "е")) if len(w) >= 4]
        if any(w in t for w in words):
            return s
    return None

def find_spot_from_text(text: str) -> dict:
    return _find_explicit_spot(text) or get_default_spot()

def format_clothing_advice(temp_c: Optional[float], wind_speed: float = 0.0) -> Optional[str]:
    """Returns practical clothing and comfort advice for everyday street walks (family/kids) and riders."""
    if temp_c is None:
        return None
    felt = calculate_wind_chill(temp_c, wind_speed)
    ref_t = felt if felt is not None else temp_c

    # Everyday street clothing (kids, family, outdoor walk)
    if ref_t >= 20.0:
        walk_tip = "Футболка / шорты, лёгкая одежда"
    elif ref_t >= 15.0:
        walk_tip = "Лёгкая кофта или толстовка"
    elif ref_t >= 10.0:
        walk_tip = "Ветровка / плотная толстовка от ветра"
    elif ref_t >= 5.0:
        walk_tip = "Демисезонная куртка, лёгкая шапка (продувает)"
    elif ref_t >= 0.0:
        walk_tip = "Тёплая куртка, шапка, шарф, перчатки"
    elif ref_t >= -10.0:
        walk_tip = "Зимний пуховик, тёплая шапка, варежки, термобельё"
    else:
        walk_tip = "Зимний экип, термобельё, защита лица от обморожения"

    # Rider tip if wind is rideable
    if wind_speed >= 3.5:
        if temp_c >= 21.0:
            water_tip = "лайкра / бордшорты"
        elif temp_c >= 16.0:
            water_tip = "гидрик 3/2 или короткий"
        elif temp_c >= 10.0:
            water_tip = "гидрик 4/3 или 5/4"
        elif temp_c >= 5.0:
            water_tip = "зимний 5/4 + неопреновый топ/шапка"
        elif temp_c >= 0.0:
            water_tip = "зимний 5/4 + гидрошлем + перчатки + боты 5мм"
        else:
            water_tip = "сноукайт: ветрозащита, варежки, термобельё"
        return f"🧥 Одежда: {walk_tip} (на воду: {water_tip})"
    else:
        return f"🧥 Одежда: {walk_tip}"

def format_current_reading_text(spot: dict, reading: Optional[dict]) -> str:
    name = spot["name"]
    water = spot.get("water_body", "")
    lines = [f"🏄 {name} ({water})\n"]

    avg_s = None
    has_sensor_temp = False
    if reading and not reading.get("is_stale", False):
        t_dt = msk_from_timestamp(reading["timestamp"])
        t_str = t_dt.strftime("%H:%M")
        avg_s = reading["wind_avg"]
        max_g = reading["wind_max"]
        min_s = reading.get("wind_min", 0.0)
        direction = int(reading["wind_dir"]) if reading.get("wind_dir") is not None else None
        dir_imp = reading.get("dir_imputed", 0)
        temp = reading.get("temperature")

        lines.append(f"📡 1chip · {t_str} МСК:")
        lines.append(f"• Ветер: {avg_s:.1f} м/с (порывы {max_g:.1f}, мин {min_s:.1f})")

        if dir_imp == 1 and direction is not None:
            val = int((direction / 22.5) + 0.5)
            compass = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"][val % 16]
            lines.append(f"• Направление: {compass} {direction}° · направление по аэропорту (вердикт берега скрыт)")
        elif dir_imp == 2 or direction is None:
            lines.append("• Направление: неизвестно (вердикт берега скрыт)")
        else:
            val = int((direction / 22.5) + 0.5)
            compass = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"][val % 16]
            shore = evaluate_shore_safety(direction, spot.get("shore_facing_deg"))
            lines.append(f"• Направление: {compass} {direction}° · {shore['label']}")
            if shore.get('safety') in ['caution', 'danger']:
                lines.append(f"⚠️ {shore['description']}")

        if temp is not None:
            has_sensor_temp = True
            felt = calculate_wind_chill(temp, avg_s)
            felt_str = f" (ощущается как {felt:+.1f}°C)" if felt is not None and abs(felt - temp) >= 0.5 else ""
            lines.append(f"• Температура: {temp:+.1f}°C{felt_str}")
            cloth = format_clothing_advice(temp, avg_s)
            if cloth:
                lines.append(f"• {cloth}")
    else:
        if reading:
            stale_min = reading.get("stale_minutes", 0)
            stale_time = msk_from_timestamp(reading["timestamp"]).strftime("%H:%M")
            lines.append(f"📡 1chip: офлайн (замер {stale_time} МСК: {reading['wind_avg']:.1f} м/с)")
        else:
            near_sid = spot.get("nearby_station_id")
            if near_sid:
                near_spot = get_spot_by_id(near_sid) or get_spot_by_id("polyana")
                near_reading = get_latest_station_reading(near_spot["id"]) if near_spot else None
                if near_reading and not near_reading.get("is_stale", False):
                    near_t = msk_from_timestamp(near_reading["timestamp"]).strftime("%H:%M")
                    lines.append(f"📡 1chip: физ. датчик на споте не установлен")
                    lines.append(f"• Опорный датчик ({near_spot['name']}, {near_t} МСК): {near_reading['wind_avg']:.1f} м/с (порывы {near_reading['wind_max']:.1f})")
                else:
                    lines.append(f"📡 1chip: физ. датчик на споте не установлен (опорная станция: {near_spot['name']})")
            else:
                lines.append("📡 1chip: нет датчика на споте")

    # Forecast block (4 models consensus)
    fc = update_spot_forecast(spot["id"])
    if fc:
        cur_fc = fc[0]["consensus"]
        fc_spd = cur_fc["wind_speed"]
        fc_gst = cur_fc["wind_gust"]
        fc_dir = int(cur_fc["wind_dir"])
        fc_val = int((fc_dir / 22.5) + 0.5)
        fc_compass = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"][fc_val % 16]
        fc_temp = cur_fc.get("temperature")
        fc_chill = cur_fc.get("wind_chill")

        lines.append(f"\n🔮 Консенсус 4 моделей (ближайшие часы):")
        lines.append(f"• Ветер: {fc_spd:.1f} м/с (порывы {fc_gst:.1f}) · {fc_compass} {fc_dir}°")
        if fc_temp is not None:
            chill_str = f" (ощущается как {fc_chill:+.1f}°C)" if fc_chill is not None and abs(fc_chill - fc_temp) >= 0.5 else ""
            lines.append(f"• Температура: {fc_temp:+.1f}°C{chill_str}")
            # If no sensor temp was outputted, show clothing advice based on forecast
            if not has_sensor_temp:
                cloth = format_clothing_advice(fc_temp, fc_spd)
                if cloth:
                    lines.append(f"• {cloth}")

        calc_wind = avg_s if avg_s is not None else fc_spd
        if calc_wind >= 3.5:
            rec = calculate_gear_sizes(calc_wind, 80.0)
            if rec.get("status") == "ok":
                r_w = rec["recommendations"]["wingfoil"]["size"]
                r_k = rec["recommendations"]["kite_twintip"]["size"]
                lines.append(f"\n📐 Снаряга (80 кг): Винг {r_w} / Кайт {r_k}")

    return "\n".join(lines)

def format_core_spots_summary() -> str:
    core_ids = ["polyana", "kostyaevka", "myaksa", "sheksna_city"]
    lines = ["🏄 СВОДКА ПО 4 СПОТАМ (СЕЙЧАС):\n"]
    for sid in core_ids:
        s = get_spot_by_id(sid)
        if not s:
            continue
        reading = get_latest_station_reading(sid)
        if reading and not reading.get("is_stale", False):
            spd = reading["wind_avg"]
            gst = reading["wind_max"]
            wdir = reading["wind_dir"]
            src = "📡 1chip"
        else:
            fc = update_spot_forecast(sid)
            if fc:
                row = fc[0]["consensus"]
                spd = row["wind_speed"]
                gst = row["wind_gust"]
                wdir = row["wind_dir"]
                src = "🔮 4 модели"
            elif reading:
                spd = reading["wind_avg"]
                gst = reading["wind_max"]
                wdir = reading["wind_dir"]
                src = f"📡 1chip ({reading.get('stale_minutes', 0)}м назад)"
            else:
                spd, gst, wdir, src = 0.0, 0.0, 0.0, "нет данных"

        if wdir is not None:
            val = int((wdir / 22.5) + 0.5)
            compass = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"][val % 16]
        else:
            compass = "неопред."

        if spd >= 6.5:
            icon = "🟢"
        elif spd >= 4.5:
            icon = "🟡"
        else:
            icon = "⚪"

        lines.append(f"{icon} {s['name']}: {spd:.1f} м/с (порывы {gst:.1f}) · {compass} ({src})")

    try:
        w_info = get_water_level_summary()
        if w_info:
            lvl_m = w_info["level_m"]
            d24 = w_info["delta_24h_cm"]
            d24_s = f" ({'+' if d24 > 0 else ''}{d24} см/сут)" if d24 is not None else ""
            lines.append(f"\n🌊 Уровень Рыбинского вдхр: {lvl_m:.2f} м БС{d24_s}")
    except Exception:
        pass

    lines.append("\n💡 Подробно: /ветер <спот> | График: /прогноз <спот>")
    lines.append("🌐 Карта и радар: https://wind.cross-roads.pro")
    return "\n".join(lines)

def format_spots_catalog_text() -> str:
    spots = load_spots()
    cherep = [s for s in spots if s.get("region_group") == "cherepovets"]
    yar = [s for s in spots if s.get("region_group") == "yaroslavl"]
    lakes = [s for s in spots if s.get("region_group") == "lakes"]

    def spot_line(s):
        sensor = " 📡" if s.get("station_id") and s.get("station_id") != "ULWC" else ""
        lat = s.get("latitude")
        lon = s.get("longitude")
        link = f"https://yandex.ru/maps/?pt={lon:.4f},{lat:.4f}&z=13&l=sat" if lat and lon else ""
        return f"• {s['name']}{sensor}\n  └ 🗺 {link}"

    lines = [
        "🏄 КАТАЛОГ СПОТОВ SPOTCHECKER (19 ТОЧЕК)\n",
        "🌊 Рыбинское вдхр. (Череповец / Север):"
    ]
    for s in cherep:
        lines.append(spot_line(s))

    lines.append("\n⛵ Рыбинское вдхр. & Волга (Ярославль / Юг):")
    for s in yar:
        lines.append(spot_line(s))

    lines.append("\n🏞 Озёра:")
    for s in lakes:
        lines.append(spot_line(s))

    lines.append("\n💡 📡 — онлайн-датчик 1chip на воде.")
    lines.append("👉 Нажмите на кнопку спота внизу сообщения для моментального замера ветра!")
    lines.append("🌐 Спутниковая карта спотов: https://wind.cross-roads.pro/#radar")
    return "\n".join(lines)

def format_spots_chat_catalog_text() -> str:
    return (
        "🏄 КАТАЛОГ СПОТОВ SPOTCHECKER (19 ТОЧЕК)\n"
        "══════════════════════════\n"
        "🌊 Череповец & Сев. Рыбинка:\n"
        "• Поляна 📡, Вичелово, Городище 📡, Костяевка, Мякса, Костинское, Шексна пляж, Шексна вдхр, Суда.\n\n"
        "⛵ Ярославль, Волга & Южная Рыбинка:\n"
        "• Рыбинск (Аквилон) 📡, Бухта Коприно, Прусово (Волга), Федорково.\n\n"
        "🏞 Озёра региона:\n"
        "• Плещеево озеро (Переславль), оз. Великое / Яхробол, Кубенское, Белое, Онежское.\n"
        "══════════════════════════\n"
        "💡 📡 — онлайн-датчик 1chip на воде (Поляна / Городище 0340, Рыбинск 0064).\n"
        "💬 В беседе пишите: /ветер поляна, /прогноз пляж, /сравнить, /уровень\n"
        "👤 Полный каталог со ссылками на Яндекс.Карты и кнопками в ЛС: vk.me/club241288987?ref=spots\n"
        "🌐 Спутниковая карта спотов: https://wind.cross-roads.pro/#radar"
    )

def format_chat_help_text() -> str:
    return (
        "🤙 КОМАНДЫ SPOTCHECKER ДЛЯ БЕСЕДЫ:\n"
        "══════════════════════════\n"
        "💨 /ветер <спот> — моментальный замер с датчика 1chip, температура и прогноз (напр: /ветер поляна, /ветер пляж)\n"
        "📊 /прогноз <спот> — Retina Ultra-HD график 4 моделей ветра на 48ч\n"
        "📡 /датчик <спот> — график станции 1chip на воде за 24ч\n"
        "❄️ /лед [спот] — лёд, Т воды и замеры (отправить: /лед <см> <спот> [белый N] [снег N])\n"
        "🌊 /вода <°C> <спот> — отправить температуру воды (без цифр — уровень ГЭС)\n"
        "🌊 /уровень — уровень Рыбинского водохранилища (ГЭС) и динамика (день/неделя/месяц)\n"
        "🏆 /сравнить — где сегодня лучший ветер (ТОП-5 спотов дня по ветру и безопасности берега)\n"
        "🚦 /сводка — аналитический вердикт дня, лучшее окно каталки и снаряга\n"
        "🛰 /радар — ссылка на радар ДМРЛ Гидрометцентра и карту туч\n"
        "📍 /споты — список всех 19 водных локаций\n"
        "══════════════════════════\n"
        "⚙️ Настройка персональных алертов о ветре — в ЛС бота: vk.me/club241288987?ref=sub\n"
        "🌐 Веб-сервис: https://wind.cross-roads.pro"
    )

def format_pm_help_text() -> str:
    return (
        "📖 СПРАВКА И ВСЕ КОМАНДЫ SPOTCHECKER\n"
        "══════════════════════════\n"
        "💬 КОМАНДЫ ДЛЯ ОБЩИХ БЕСЕД (ЧАТОВ):\n"
        "• /ветер [спот] — моментальный замер ветра, температура и подсказка по одежде\n"
        "• /прогноз [спот] — график 4 моделей + Красный/Синий Windy в тексте\n"
        "• /датчик [спот] [часы] — детальный график датчика 1chip на воде за 24ч\n"
        "• /лед [спот] — статус льда, Т воды и график на 7 дней\n"
        "• /лед <см> <спот> [белый N] [снег N] (+фото) — отправить замер толщины\n"
        "• /вода <°C> <спот> — отправить температуру воды (или «открыто» / «забереги» / «шуга»)\n"
        "• /уровень — текущий уровень Рыбинского водохранилища, сработка ГЭС и динамика\n"
        "• /сравнить — утренний ТОП-5 лучших спотов для каталки\n"
        "• /сводка — вердикт дня: статус, пик ветра, лучшее окно\n"
        "• /радар — доплеровский метеорадар ДМРЛ Гидрометцентра\n"
        "• /снаряга [вес] [ветер] — расчет размера кайта/винга/паруса\n\n"
        "👤 ПЕРСОНАЛЬНЫЕ ФУНКЦИИ В ЛС:\n"
        "• /подписка — мастер настройки алертов по спотам и ветру (с листанием спотов)\n"
        "• /моя_подписка — список ваших активных подписок и порогов\n"
        "• /отписка — отключение уведомлений о ветре\n"
        "• /споты — каталог всех 19 спотов с ссылками на Яндекс.Карты и кнопками\n\n"
        "📡 ОНЛАЙН-ДАТЧИКИ 1CHIP:\n"
        "Значок 📡 означает, что на воде установлена метеостанция 1chip с термометром (Поляна / Городище 0340, Рыбинск Аквилон 0064, а также авиационная метеостанция аэропорта ULWC).\n\n"
        "🌐 Веб-дашборд: https://wind.cross-roads.pro\n"
        "📖 Веб-справка с описанием моделей: https://wind.cross-roads.pro/help"
    )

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
        fact_str = f"• 📡 1chip сейчас ({t_dt.strftime('%H:%M')}): {reading['wind_avg']:.1f} м/с (порывы {reading['wind_max']:.1f})\n\n"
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

    rain_info = ""
    for h in future_rows[:8]:
        p = h["consensus"].get("precipitation", 0.0)
        if p >= 1.0:
            sq_time = datetime.datetime.fromisoformat(h["target_time"]).strftime("%H:%M")
            rain_info = f"\n• 🌧 Дождь: около {sq_time} (~{p:.1f} мм)"
            break

    if rain_info:
        summary += rain_info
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

def format_my_subscriptions_text(peer_id: int) -> str:
    subs = get_user_subscriptions(peer_id)
    if not subs:
        return (
            "ℹ️ У вас пока нет активных подписок на оповещения о ветре.\n\n"
            "Чтобы настроить споты и порог ветра, нажмите /подписка"
        )
    lines = ["📋 ВАШИ АКТИВНЫЕ ПОДПИСКИ НА ВЕТЕР:\n"]
    for idx, item in enumerate(subs, 1):
        s_obj = get_spot_by_id(item.get("spot_id"))
        name = s_obj["name"] if s_obj else item.get("spot_id")
        water = f" ({s_obj.get('water_body', '')})" if s_obj and s_obj.get("water_body") else ""
        sensor_icon = "📡 " if s_obj and s_obj.get("station_id") else ""
        lines.append(f"{idx}. {sensor_icon}{name}{water} — от {item.get('threshold', 6.8):.1f} м/с")

    lines.append("\n💡 Добавить ещё спот: /подписка")
    lines.append("❌ Отключить все оповещения: /отписка")
    return "\n".join(lines)

def get_ice_spot_inline_keyboard(spot_id: str) -> str:
    kb = VkKeyboard(inline=True)
    kb.add_button("🔔 Все события льда", color=VkKeyboardColor.POSITIVE, payload={"action": "ice_sub", "spot_id": spot_id, "event": "all"})
    kb.add_button("🥶 Вода <4°C", color=VkKeyboardColor.PRIMARY, payload={"action": "ice_sub", "spot_id": spot_id, "event": "below4"})
    kb.add_line()
    kb.add_button("❄️ Ледостав", color=VkKeyboardColor.PRIMARY, payload={"action": "ice_sub", "spot_id": spot_id, "event": "freeze"})
    kb.add_button("🟢 Замер ≥15см", color=VkKeyboardColor.POSITIVE, payload={"action": "ice_sub", "spot_id": spot_id, "event": "report15"})
    kb.add_line()
    kb.add_button("🔕 Отписаться от льда", color=VkKeyboardColor.SECONDARY, payload={"action": "ice_unsub", "spot_id": spot_id})
    return kb.get_keyboard()


def format_all_ice_summary_text(data: Dict[str, Any]) -> str:
    spots = data.get("spots") or []
    lines = ["❄️ ЛЁД И ТЕМПЕРАТУРА ВОДЫ ПО СПОТАМ:\n"]
    for s in spots:
        st = s.get("status")
        cur = s.get("current")
        f7 = s.get("forecast_7d") or {}
        if not st or not cur:
            lines.append(f"• {s['spot_name']}: данных пока нет")
            continue
        emoji = st.get("emoji", "❄️")
        label = st.get("label", "")
        phase = cur.get("phase")
        if phase == "A" or phase == "shuga":
            tw = cur.get("t_w", 0.0)
            f_str = f" · ледостав ~{f7['freeze_date_range']}" if f7.get("freeze_date_range") else ""
            lines.append(f"• {s['spot_name']}: {label} ({tw:.1f}°C{f_str})")
        else:
            r = cur.get("h_eff_range_cm") or [cur.get("h_eff_cm", 0.0), cur.get("h_eff_cm", 0.0)]
            rng_str = f"{r[0]:.0f}–{r[1]:.0f}" if r[0] != r[1] else f"{r[0]:.1f}"
            src_tag = st.get("source", "модель")
            lines.append(f"• {s['spot_name']}: {label} (~{rng_str} см, {src_tag})")

    lines.append("\n📌 Детали и график: /лед <спот>")
    lines.append("📝 Добавить замер: /лед <см> <спот> [белый N] [снег N] (+фото) или /вода <°C> <спот>")
    lines.append(f"\n⚠️ {data.get('disclaimer', DISCLAIMER_TEXT)}")
    return "\n".join(lines)


def format_spot_ice_detail_text(detail: Dict[str, Any]) -> str:
    if not detail.get("enabled"):
        return f"ℹ️ {detail.get('spot_name', 'Спот')}: {detail.get('message', 'мониторинг льда отключён')}\n\n⚠️ {DISCLAIMER_TEXT}"

    st = detail.get("status")
    cur = detail.get("current")
    if not st or not cur:
        return f"❄️ {detail.get('spot_name', 'Спот')}: {detail.get('message', 'данные пока обновляются.')}\n\n⚠️ {detail.get('disclaimer', DISCLAIMER_TEXT)}"

    lines = [
        f"❄️ ЛЁД И ВОДА · {detail['spot_name']} ({detail.get('water_body', '')})",
        f"Статус: {st['label']} [{st.get('source', 'модель')}]",
        f"💡 {st['advice']}",
    ]

    if cur["phase"] in ("A", "shuga"):
        tw_r = cur.get("t_w_range", [cur["t_w"], cur["t_w"]])
        lines.append(f"🌡 Вода: {cur['t_w']:.1f} °C (модели: {tw_r[0]:.1f}..{tw_r[1]:.1f} °C)")
    else:
        he_r = cur.get("h_eff_range_cm", [cur["h_eff_cm"], cur["h_eff_cm"]])
        lines.append(
            f"📏 Эфф. толщина: {cur['h_eff_cm']:.1f} см (модели: {he_r[0]:.1f}..{he_r[1]:.1f} см)\n"
            f"   Чёрный: {cur['h_black_cm']:.1f} см · Белый: {cur['h_white_cm']:.1f} см · Снег: {cur['h_s_cm']:.1f} см"
        )
        lines.append(f"⚖️ Несущая способность (Голд): ~{cur.get('bear_kg', 0):.0f} кг (справочно)")
        if cur.get("slush_note"):
            lines.append(f"⚠️ {cur['slush_note']}")

    f7 = detail.get("forecast_7d") or {}
    milestones = []
    if f7.get("freeze_date_range"):
        milestones.append(f"ледостав ~{f7['freeze_date_range']}")
    if f7.get("date_7cm_range"):
        milestones.append(f"≥7 см ~{f7['date_7cm_range']}")
    if f7.get("date_15cm_range"):
        milestones.append(f"≥15 см ~{f7['date_15cm_range']}")
    if milestones:
        lines.append("🔮 Прогноз: " + " · ".join(milestones))

    bias = detail.get("station_temp_bias")
    if bias:
        lines.append(f"🌡 Смещение моделей Т_возд к датчику: {bias['mean_bias_c']:+.1f} °C")

    spot_id_str = detail.get("spot_id")
    reports = get_ice_reports(spot_id_str, limit=3) if spot_id_str else (detail.get("reports") or [])
    if reports:
        lines.append("\n📋 Последние замеры:")
        for rep in reports[:3]:
            pid = rep.get("peer_id", 0)
            aname = rep.get("author_name") or f"id{pid}"
            author_link = f"[id{pid}|{aname}]" if pid else aname
            time_msk = rep.get("time_msk") or msk_from_timestamp(int(rep["reported_at"])).strftime("%d.%m %H:%M")
            kind = rep.get("kind")
            if kind == "thickness":
                v_str = f"{rep['value']:.1f} см"
                if rep.get("value2"):
                    v_str += f" (бел. {rep['value2']:.1f})"
                if rep.get("value3"):
                    v_str += f", снег {rep['value3']:.1f}"
            elif kind == "water_temp":
                v_str = f"вода {rep['value']:.1f} °C"
            elif kind == "open_water":
                v_str = "открытая вода"
            elif kind == "shore_ice":
                v_str = "забереги"
            else:
                v_str = "шуга"
            photo_suffix = " 📷" if rep.get("photo_url") else ""
            id_prefix = f"#{rep['id']} " if rep.get("id") else ""
            lines.append(f"• {id_prefix}{time_msk}: {v_str} — {author_link}{photo_suffix}")

    lines.append(f"\n⚠️ {detail.get('disclaimer', DISCLAIMER_TEXT)}")
    return "\n".join(lines)


_VK_PHOTO_TYPE_RANK = {"w": 10, "z": 9, "y": 8, "r": 7, "q": 6, "p": 5, "o": 4, "x": 3, "m": 2, "s": 1}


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
    """Downloads a VK attachment photo, resizes its longest side to <=1280px, saves JPEG q80 locally."""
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
        obj = event.get('object', event)
        if isinstance(obj, dict) and 'message' in obj:
            obj = obj['message']
        text = obj.get('text', '')
        peer_id = obj.get('peer_id')
        from_id = obj.get('from_id')
        payload = obj.get('payload')
        ref = obj.get('ref')
    elif hasattr(event, 'message') and event.message:
        text = event.message.get('text', '')
        peer_id = event.message.get('peer_id')
        from_id = event.message.get('from_id')
        payload = event.message.get('payload')
        ref = event.message.get('ref')
    elif hasattr(event, 'obj') and isinstance(event.obj, dict):
        obj = event.obj.get('message', event.obj)
        text = obj.get('text', '')
        peer_id = obj.get('peer_id')
        from_id = obj.get('from_id')
        payload = obj.get('payload')
        ref = obj.get('ref')
    elif hasattr(event, 'object') and isinstance(event.object, dict):
        obj = event.object.get('message', event.object)
        text = obj.get('text', '')
        peer_id = obj.get('peer_id')
        from_id = obj.get('from_id')
        payload = obj.get('payload')
        ref = obj.get('ref')
    elif hasattr(event, 'text'):
        text = event.text
        peer_id = event.peer_id
        from_id = getattr(event, 'user_id', None)
        payload = getattr(event, 'payload', None)
        ref = getattr(event, 'ref', None)

    if isinstance(payload, str) and payload:
        try:
            payload = json.loads(payload)
        except Exception:
            payload = None

    clean_text = text.strip() if text else ""
    if clean_text:
        clean_text = re.sub(r'\[club\d+\|[^\]]+\]', '', clean_text).strip()
        clean_text = re.sub(r'@\w+', '', clean_text).strip()

    return clean_text.lower(), peer_id, from_id, payload, ref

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
            keyboard=reply_kb
        )

    # A. Handle Deep Link (ref=sub_<spot>_<speed>)
    if ref and isinstance(ref, str) and ref.startswith("sub_"):
        parts = ref.split("_")
        if len(parts) >= 2:
            r_spot = parts[1]
            r_speed = 6.8
            if len(parts) >= 3:
                try:
                    r_speed = float(parts[2].replace(",", "."))
                except ValueError:
                    r_speed = 6.8
            spot_obj = get_spot_by_id(r_spot) or find_spot_from_text(r_spot)
            s_id = spot_obj["id"] if spot_obj else "polyana"
            s_name = spot_obj["name"] if spot_obj else "Поляна"
            add_user_subscription(peer_id, s_id, r_speed)
            sensor_icon = "📡 " if spot_obj and spot_obj.get("station_id") else ""
            send(
                f"🤙 Привет! Вы перешли по ссылке с сайта SpotChecker.\n\n"
                f"✅ Оформлена подписка на спот {sensor_icon}«{s_name}» от {r_speed:.1f} м/с!\n\n"
                f"Бот пришлет оповещение лично вам в ЛС при включении ветра.\n"
                f"Управлять подписками: /моя_подписка\n"
                f"Отписаться: /отписка",
                keyboard_override=get_after_sub_inline_keyboard()
            )
            return

    # B. Handle Button Payloads
    if payload and isinstance(payload, dict):
        act = payload.get("action")
        if act == "sub_spot":
            sid = payload.get("spot_id", "polyana")
            s_obj = get_spot_by_id(sid) or get_default_spot()
            sensor_icon = "📡 " if s_obj.get("station_id") else ""
            send(
                f"📍 Выбран спот: {sensor_icon}{s_obj['name']}\n\n"
                f"Выберите минимальный порог ветра для оповещения:",
                keyboard_override=get_threshold_select_inline_keyboard(s_obj["id"])
            )
            return
        elif act == "sub_page":
            page = int(payload.get("page", 0))
            send(
                f"🔔 Выберите спот для подписки (Стр. {page + 1}/3):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=page)
            )
            return
        elif act == "set_thresh":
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
                keyboard_override=get_after_sub_inline_keyboard()
            )
            return
        elif act in ["back_to_spots", "add_another_spot"]:
            send(
                "🔔 Выберите спот для подписки (Стр. 1/3):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=0)
            )
            return
        elif act == "show_my_subs":
            msg = format_my_subscriptions_text(peer_id)
            send(msg, keyboard_override=get_after_sub_inline_keyboard())
            return
        elif act in ["unsub_all", "cancel_sub"]:
            remove_user_subscription(peer_id)
            send("❌ Все оповещения о ветре отключены. Чтобы снова настроить: /подписка")
            return
        elif act == "spot_weather":
            sid = payload.get("spot_id", "polyana")
            target_spot = get_spot_by_id(sid) or get_default_spot()
            reading = get_latest_station_reading(target_spot["id"])
            card_text = format_current_reading_text(target_spot, reading)
            send(card_text, keyboard_override=get_spot_action_inline_keyboard(target_spot))
            return
        elif act == "catalog_page":
            page = int(payload.get("page", 0))
            page_titles = ["🌊 Череповец и Сев. Рыбинка", "⛵ Ярославль, Волга и Юг", "🏞 Озёра региона"]
            send(
                f"🏄 Споты SpotChecker ({page_titles[page]}):\n(Нажмите на кнопку спота для моментального замера ветра)",
                keyboard_override=get_catalog_inline_keyboard(page=page)
            )
            return
        elif act in ["chart", "show_chart"]:
            sid = payload.get("spot_id", "polyana")
            target_spot = get_spot_by_id(sid) or get_default_spot()
            send_spot_forecast_response(target_spot, send)
            return
        elif act == "ice_sub":
            sid = payload.get("spot_id", "polyana")
            ev = payload.get("event", "all")
            sub_target = peer_id if not (peer_id >= 2000000000) else (from_id or peer_id)
            add_ice_subscription(sub_target, sid, ev)
            s_obj = get_spot_by_id(sid) or get_default_spot()
            ev_names = {"all": "все события льда", "below4": "вода ниже 4 °C", "freeze": "ожидается ледостав", "report15": "новый замер ≥ 15 см"}
            send(
                f"🔔 Подписка на события льда сохранена!\n"
                f"• Спот: {s_obj['name']}\n"
                f"• Событие: {ev_names.get(ev, ev)}\n\n"
                f"⚠️ {DISCLAIMER_TEXT}"
            )
            return
        elif act == "ice_unsub":
            sid = payload.get("spot_id")
            sub_target = peer_id if not (peer_id >= 2000000000) else (from_id or peer_id)
            remove_ice_subscription(sub_target, sid)
            send(f"🔕 Подписки на события льда по споту отключены.\n\n⚠️ {DISCLAIMER_TEXT}")
            return

    is_group_chat = peer_id >= 2000000000

    # 0. Check group chat vs PM logic:
    if is_group_chat:
        t_lower = text.lower()
        if t_lower.startswith("бот,") or t_lower.startswith("бот "):
            text = text[4:].strip()
            if not text.startswith("/"):
                text = "/" + text
        elif not text.startswith('/'):
            # In group chats, ignore regular conversation text
            return

        # Redirect personal commands in group chat to private dialogue
        if text.startswith("/подписк") or text.startswith("/моя_подписк") or text.startswith("/отписк"):
            send("⚙️ Настройка персональных оповещений о ветре доступна в [личных сообщениях с ботом](https://vk.me/club241288987?ref=sub) 👈")
            return

    else:
        # In direct PM (peer_id < 2000000000), normalize menu buttons and plain text
        t_clean = text.lower().strip()
        if t_clean in ["🏄 ветер на спотах", "ветер на спотах", "ветер"]:
            text = "/ветер"
        elif t_clean in ["📊 график прогноза", "график прогноза", "график", "прогноз"]:
            text = "/прогноз"
        elif t_clean in ["📡 датчик", "датчик", "1чип"]:
            text = "/датчик"
        elif t_clean in ["🪂 снаряга", "снаряга", "снаряжение"]:
            text = "/снаряга"
        elif t_clean in ["🏆 сравнить (топ-5)", "сравнить (топ-5)", "сравнить", "топ-5", "топ 5"]:
            text = "/сравнить"
        elif t_clean in ["📍 споты и карты", "споты и карты", "споты", "каталог"]:
            text = "/споты"
        elif t_clean in ["🔔 подписка", "подписка"]:
            text = "/подписка"
        elif t_clean in ["📋 мои подписки", "мои подписки"]:
            text = "/моя_подписка"
        elif t_clean in ["🚦 сводка дня", "сводка дня", "сводка"]:
            text = "/сводка"
        elif t_clean in ["🌊 уровень воды", "уровень воды", "уровень", "гэс", "уровень гэс", "/уровень"]:
            text = "/уровень"
        elif t_clean in ["вода"]:
            text = "/вода"
        elif t_clean in ["❄️ лёд", "❄️ лед", "лёд", "лед", "❄️ лед и вода", "❄️ лёд и вода"]:
            text = "/лед"
        elif re.match(r'^(открыто|открытая вода|забереги|шуга)\b', t_clean.replace("ё", "е")):
            text = "/" + t_clean
        elif t_clean in ["📖 помощь", "помощь", "help", "справка"]:
            text = "/помощь"
        elif t_clean in ["радар"]:
            text = "/радар"
        elif t_clean in ["все", "всё"]:
            text = "/все"
        elif t_clean in ["отписка", "❌ отписаться", "отписаться"]:
            text = "/отписка"
        elif t_clean in ["вперёд ▶", "вперед ▶", "вперёд", "вперед"]:
            send(
                "🔔 Выберите спот для подписки (Стр. 2/3):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=1)
            )
            return
        elif t_clean in ["◀ назад", "назад"]:
            send(
                "🔔 Выберите спот для подписки (Стр. 1/3):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=0)
            )
            return
        elif t_clean in ["➕ добавить ещё спот", "добавить ещё спот", "добавить спот", "🔙 назад к спотам", "назад к спотам"]:
            send(
                "🔔 Выберите спот для подписки (Стр. 1/3):\n(Значок 📡 — реальный онлайн-датчик на воде)",
                keyboard_override=get_spot_select_inline_keyboard(page=0)
            )
            return
        elif t_clean in ["❌ отмена", "отмена", "cancel"]:
            send("Действие отменено. Напишите /помощь для списка команд.")
            return
        elif not text.startswith('/'):
            # Check if user entered a spot name directly
            matched_spot = find_spot_from_text(text)
            if matched_spot and (matched_spot["id"] != "polyana" or any(w in t_clean for w in ["полян", "поляна"])):
                reading = get_latest_station_reading(matched_spot["id"])
                card_text = format_current_reading_text(matched_spot, reading)
                send(card_text, keyboard_override=get_spot_action_inline_keyboard(matched_spot))
                return
            else:
                send(format_pm_help_text())
                return

    def _submit_ice_report(spot: dict, kind: str, value: Optional[float] = None, value2: Optional[float] = None, value3: Optional[float] = None, desc: str = ""):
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

    text_norm = text.replace("ё", "е")

    # Ice & Water commands (/лед, /лёд, /открыто, /забереги, /шуга)
    if text_norm.startswith("/лед") or text_norm.startswith("/открыто") or text_norm.startswith("/забереги") or text_norm.startswith("/шуга"):
        if text_norm.startswith("/открыто"):
            sp = _find_explicit_spot(text_norm[len("/открыто"):]) or get_default_spot()
            _submit_ice_report(sp, "open_water", desc="открытая вода")
            return
        if text_norm.startswith("/забереги"):
            sp = _find_explicit_spot(text_norm[len("/забереги"):]) or get_default_spot()
            _submit_ice_report(sp, "shore_ice", desc="забереги")
            return
        if text_norm.startswith("/шуга"):
            sp = _find_explicit_spot(text_norm[len("/шуга"):]) or get_default_spot()
            _submit_ice_report(sp, "shuga", desc="шуга")
            return

        rest = text_norm[len("/лед"):].strip()
        if not rest:
            all_ice = get_all_ice_summaries()
            send(format_all_ice_summary_text(all_ice))
            return

        if rest.startswith("удалит"):
            uid = from_id or peer_id
            if uid not in get_admin_peer_ids():
                send(f"⛔ Удалять замеры могут только администраторы (ADMIN_PEER_IDS).\n\n⚠️ {DISCLAIMER_TEXT}")
                return
            m_del = re.search(r'\b(\d+)\b', rest)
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
                send("⚙️ Настройка подписок доступна в ЛС бота.\n\n⚠️ " + DISCLAIMER_TEXT)
                return
            sp = _find_explicit_spot(rest) or get_default_spot()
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
            sp = _find_explicit_spot(rest) or get_default_spot()
            _submit_ice_report(sp, "open_water", desc="открытая вода")
            return
        if "заберег" in rest:
            sp = _find_explicit_spot(rest) or get_default_spot()
            _submit_ice_report(sp, "shore_ice", desc="забереги")
            return
        if "шуг" in rest:
            sp = _find_explicit_spot(rest) or get_default_spot()
            _submit_ice_report(sp, "shuga", desc="шуга")
            return

        # Check measurement format: /лед <см> <спот> [белый N] [снег N]
        work = rest
        white_cm = 0.0
        snow_cm = None
        m_white = re.search(r'\bбел(?:ый|ого|ое|ая)?\s+(-?\d+(?:[.,]\d+)?)\b', work)
        if m_white:
            white_cm = float(m_white.group(1).replace(",", "."))
            work = work[:m_white.start()] + " " + work[m_white.end():]
        m_snow = re.search(r'\bснег(?:а|у|ом)?\s+(-?\d+(?:[.,]\d+)?)\b', work)
        if m_snow:
            snow_cm = float(m_snow.group(1).replace(",", "."))
            work = work[:m_snow.start()] + " " + work[m_snow.end():]

        m_thick = re.search(r'(?<!\S)[-+]?\d+(?:[.,]\d+)?(?!\S)', work)
        if m_thick:
            total_cm = float(m_thick.group(0).replace(",", "."))
            if total_cm < 0.0 or total_cm > 100.0 or white_cm < 0.0 or (snow_cm is not None and (snow_cm < 0.0 or snow_cm > 200.0)):
                send(f"⚠️ Недопустимое значение: толщина льда должна быть 0–100 см.\n\n⚠️ {DISCLAIMER_TEXT}")
                return
            sp = _find_explicit_spot(work) or get_default_spot()
            desc = f"лёд {total_cm:.1f} см"
            if white_cm > 0:
                desc += f" (белый {white_cm:.1f} см)"
            if snow_cm is not None:
                desc += f", снег {snow_cm:.1f} см"
            _submit_ice_report(sp, "thickness", value=total_cm, value2=white_cm, value3=snow_cm, desc=desc)
            return

        # Otherwise detailed spot ice card + chart
        target_spot = _find_explicit_spot(rest) or get_default_spot()
        detail = get_spot_ice_detail(target_spot["id"], allow_fetch=False)
        card_text = format_spot_ice_detail_text(detail)
        if detail and detail.get("enabled") and detail.get("series"):
            ice_png = generate_ice_chart(target_spot["name"], detail)
            send(card_text, photo_bytes=ice_png, keyboard_override=get_ice_spot_inline_keyboard(target_spot["id"]))
        else:
            send(card_text, keyboard_override=get_ice_spot_inline_keyboard(target_spot["id"]) if target_spot.get("ice", {}).get("enabled") else None)
        return

    # 1. Spot weather right now
    elif text.startswith("/ветер"):
        target_spot = find_spot_from_text(text)
        reading = get_latest_station_reading(target_spot["id"])
        card_text = format_current_reading_text(target_spot, reading)
        send(card_text, keyboard_override=get_spot_action_inline_keyboard(target_spot))
        return

    # 1.5. Dedicated 1chip Station Chart
    elif text.startswith("/датчик") or text.startswith("/1чип"):
        target_spot = find_spot_from_text(text)
        req_hours = 14
        tokens = text.split()
        for tok in tokens[1:]:
            if tok.isdigit() and 1 <= int(tok) <= 72:
                req_hours = int(tok)
                break

        history = get_station_history(target_spot["id"], hours=req_hours)
        chart_png = None
        sid = target_spot.get("station_id")

        # Use authentic 1chip live graph when user asks for recent window (<= 2h) or when local DB history is short
        if sid and sid.isdigit():
            cache_file = Path("/tmp") / f"1chip_{sid}_live.png"
            if cache_file.exists() and (req_hours <= 2 or len(history) < 5):
                try:
                    chart_png = cache_file.read_bytes()
                except Exception:
                    pass
            if not chart_png and (req_hours <= 2 or len(history) < 5):
                try:
                    import urllib.request
                    req = urllib.request.Request(f"https://1chip.ru/tmp_wind/{sid}wind_2_hours.png", headers={'User-Agent': 'Mozilla/5.0'})
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        if resp.status == 200:
                            chart_png = resp.read()
                except Exception:
                    pass

        if not sid:
            nearby_name = target_spot.get("nearby_station_name", "Поляна")
            send(
                f"⚠️ На споте «{target_spot['name']}» физический датчик 1chip не установлен.\n\n"
                f"📡 Ближайший онлайн-датчик акватории — «{nearby_name}» (команда: /датчик поляна).\n"
                f"🔮 Для спота «{target_spot['name']}» доступен точный прогноз 4 моделей:\n"
                f"👉 Напишите: /прогноз {target_spot['name']}",
                keyboard_override=get_spot_action_inline_keyboard(target_spot)
            )
            return

        if not history and not chart_png:
            send(f"⚠️ Для станции «{target_spot['name']}» (ID {sid}) датчик 1chip сейчас офлайн или временно не передает данные.\n💡 Доступен прогноз моделей: /прогноз {target_spot['name']}")
            return

        latest = history[-1] if history else get_latest_station_reading(target_spot["id"])
        if not latest:
            latest = get_latest_station_reading(target_spot["id"])

        from services.forecast_service import dir_to_compass
        t_dt = msk_from_timestamp(latest["timestamp"]) if latest else get_msk_now()
        raw_wdir = latest.get("wind_dir") if latest else None
        dir_imp = latest.get("dir_imputed", 0) if latest else 0
        if raw_wdir is not None:
            compass = dir_to_compass(raw_wdir)
            dir_str = f"{compass} {int(raw_wdir)}°"
            if dir_imp == 1:
                dir_str += " (аэропорт)"
        else:
            dir_str = "направление неизвестно"
        w_avg = latest["wind_avg"] if latest else 0.0
        w_max = latest["wind_max"] if latest else w_avg

        if history and len(history) >= 5 and req_hours > 2:
            peak_gust = max([r["wind_max"] for r in history])
            day_avg = sum([r["wind_avg"] for r in history]) / len(history)
            msg = (
                f"📡 Станция 1chip · {target_spot['name']}\n"
                f"• Текущий замер ({t_dt.strftime('%H:%M')}): {w_avg:.1f} м/с (порывы до {w_max:.1f} м/с), {dir_str}\n"
                f"• Пиковый порыв за {req_hours}ч: {peak_gust:.1f} м/с\n"
                f"• Средний за период: {day_avg:.1f} м/с\n"
                f"• Замеров в графике: {len(history)} (каждые 5 минут)\n\n"
                f"🔮 Прогноз на 48ч: /прогноз {target_spot['name']}"
            )
            if not chart_png:
                chart_png = generate_1chip_station_chart(target_spot["name"], history, hours=req_hours)
        else:
            msg = (
                f"📡 Станция 1chip · {target_spot['name']}\n"
                f"• Текущий замер ({t_dt.strftime('%H:%M')}): {w_avg:.1f} м/с (порывы до {w_max:.1f} м/с), {dir_str}\n"
                f"• График: онлайн со станции 1chip.ru (за 2 часа)\n\n"
                f"🔮 Прогноз на 48ч: /прогноз {target_spot['name']}"
            )
            if not chart_png:
                chart_png = generate_1chip_station_chart(target_spot["name"], history, hours=req_hours)

        send(msg, photo_bytes=chart_png, keyboard_override=get_spot_action_inline_keyboard(target_spot))
        return

    # 2. Executive Summary for Cherepovets
    elif text.startswith("/сводка"):
        from services.cherepovets_summary import get_cherepovets_summary
        sum_data = get_cherepovets_summary()
        if not sum_data or "error" in sum_data:
            send("⚠️ Не удалось сформировать сводку по Череповцу.")
            return

        st = sum_data["status"]
        bw = sum_data["best_window"]
        top_s = ", ".join([s["name"] for s in sum_data["spot_recommendations"]["top"][:3]]) or "нет явных фаворитов"
        avoid_s = ", ".join([s["name"] for s in (sum_data["spot_recommendations"]["danger"] + sum_data["spot_recommendations"]["caution"])[:2]]) or "опасных нет"
        g = sum_data["gear"]

        msg = (
            f"🚦 СВОДНЫЙ ВЕРДИКТ · ЧЕРЕПОВЕЦ & РЫБИНКА\n"
            f"• Статус: {st['title']}\n"
            f"• Лучшее окно: {bw['window_str']} (пик {bw['peak_speed']} м/с, порывы до {bw['peak_gust']} м/с, {bw['dominant_direction']})\n"
            f"• 🏆 Куда ехать: {top_s}\n"
            f"• ⛔ Осторожно: {avoid_s}\n"
            f"• 🪁 Снаряга (80 кг): Кайт {g['kite_twintip']} / Винг {g['wingfoil']}\n"
            f"• Уверенность моделей: {sum_data['confidence']['label']}\n\n"
            f"👉 {sum_data['human_verdict']}\n"
            f"🌐 Интерактивный дашборд: http://203.0.113.20:8088"
        )
        send(msg)
        return

    # 2.5. Spot Catalog command
    elif text.startswith("/споты"):
        if is_group_chat:
            catalog_msg = format_spots_chat_catalog_text()
            send(catalog_msg)
        else:
            catalog_msg = format_spots_catalog_text()
            send(catalog_msg, keyboard_override=get_catalog_inline_keyboard(page=0))
        return

    # 2.6. Spot Comparison (Polyana vs Fedorkovo vs Myaksa vs Rybinsk)
    elif text.startswith("/сравнить"):
        from services.spot_comparator import compare_spots_today, format_spot_comparison_text
        comp_data = compare_spots_today()
        msg = format_spot_comparison_text(comp_data)
        send(msg)
        return

    # 3. Forecast command (with hybrid 1chip overlay chart & squall alerts)
    elif text.startswith("/прогноз"):
        target_spot = find_spot_from_text(text)
        send_spot_forecast_response(target_spot, send)
        return

    # 4. Core spots live summary
    elif text.startswith("/все") or text.startswith("/всё"):
        summary = format_core_spots_summary()
        send(summary)
        return

    # 5. Radar & Nowcasting
    elif text.startswith("/радар"):
        reply = (
            "🌧 РАДАР ТУЧ И ДОПЛЕР-НАУКАСТИНГ\n\n"
            "Интерактивная спутниковая карта спотов и грозовых фронтов:\n"
            "🔗 http://203.0.113.20:8088/#radar\n\n"
            "📡 Радар ДМРЛ Гидрометцентра (Вологда, Кострома, Тверь):\n"
            "🔗 https://meteoinfo.ru/nowcasting\n\n"
            "⚠️ Памятка райдера:\n"
            "• Зеленые зоны — моросящий дождь, ветер обычно сохраняется.\n"
            "• Желтые/оранжевые — плотная туча, возможен резкий скачок ветра.\n"
            "• Красные/фиолетовые — грозовой очаг и шквал (18–25 м/с). Немедленно выходите на берег!"
        )
        send(reply)
        return

    # 6. Gear size calculator
    elif text.startswith("/снаряга"):
        parts = text.split()
        if is_group_chat and len(parts) == 1:
            send("📐 Чтобы рассчитать размер снаряги в беседе, укажите вес (кг):\nПример: /снаряга 85 или /снаряга 80 7.5")
            return

        weight = 80.0
        custom_wind = None
        for p in parts[1:]:
            try:
                val = float(p.replace(",", "."))
                if 40 <= val <= 140 and weight == 80.0:
                    weight = val
                elif 3.0 <= val <= 30.0 and custom_wind is None:
                    custom_wind = val
            except ValueError:
                pass

        reading = get_latest_station_reading("polyana")
        current_wind = custom_wind if custom_wind is not None else (reading["wind_avg"] if reading else 8.0)

        calc = calculate_gear_sizes(current_wind, weight)
        if calc["status"] != "ok":
            send(f"⚠️ {calc['message']} (ветер: {current_wind:.1f} м/с)")
            return

        recs = calc["recommendations"]
        msg = (
            f"📐 Подбор снаряги под ветер {current_wind:.1f} м/с ({calc['wind_knots']} kts) для веса {weight:.0f} кг:\n\n"
            f"🏄‍♂️ {recs['wingfoil']['name']}: {recs['wingfoil']['size']} (фойл {recs['wingfoil']['ideal_foil']})\n"
            f"🪁 {recs['kite_twintip']['name']}: {recs['kite_twintip']['size']}\n"
            f"🛸 {recs['kite_foil']['name']}: {recs['kite_foil']['size']}\n"
            f"⛵ {recs['windsurf']['name']}: {recs['windsurf']['size']}\n\n"
            f"💡 Чтобы пересчитать: /снаряга <вес> [ветер]"
        )
        send(msg)
        return

    # 7. Model accuracy
    elif text.startswith("/точность"):
        target_spot = get_default_spot()
        eval_res = evaluate_models_for_spot(target_spot["id"], days=3)
        if "error" in eval_res or not eval_res.get("rankings"):
            fallback_msg = eval_res.get("message") or eval_res.get("error") or "Недостаточно накопленных данных датчика для расчета точности моделей."
            send(f"⚠️ {fallback_msg}")
            return
            
        lines = [f"🎯 Рейтинг моделей против датчика 1chip · {target_spot['name']}:"]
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

    # 8. View Subscriptions (/моя_подписка, /подписки)
    elif text.startswith("/моя_подписка") or text.startswith("/подписки"):
        if is_group_chat:
            send("⚙️ Управление подписками доступно в [личных сообщениях с ботом](https://vk.me/club241288987?ref=my_sub) 👈")
            return
        msg = format_my_subscriptions_text(peer_id)
        send(msg, keyboard_override=get_after_sub_inline_keyboard())
        return

    # 9. Subscribe to alerts (/подписка)
    elif text.startswith("/подписка"):
        if is_group_chat:
            send("⚙️ Настройка персональных оповещений о ветре доступна в [личных сообщениях с ботом](https://vk.me/club241288987?ref=sub) 👈")
            return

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
            s = find_spot_from_text(tok)
            if s and s["id"] != "polyana":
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
                f"Бот пришлет сигнал лично вам в ЛС при включении ветра или хорошем вечернем прогнозе.\n"
                f"Посмотреть все подписки: /моя_подписка",
                keyboard_override=get_after_sub_inline_keyboard()
            )
            return

        send(
            "🔔 НАСТРОЙКА ОПОВЕЩЕНИЙ О ВЕТРЕ (Стр. 1/3)\n\n"
            "Выберите спот, за которым хотите следить:\n"
            "(Значок 📡 — реальный датчик 1chip на воде)",
            keyboard_override=get_spot_select_inline_keyboard(page=0)
        )
        return

    # 10. Unsubscribe (/отписка)
    elif text.startswith("/отписка"):
        if is_group_chat:
            send("⚙️ Управление подписками доступно в [личных сообщениях с ботом](https://vk.me/club241288987?ref=unsub) 👈")
            return
        remove_user_subscription(peer_id)
        send("❌ Все оповещения о ветре отключены. Чтобы снова настроить: /подписка")
        return

    # 10.5. Water level (/уровень, /гэс) vs Water temp report (/вода <°C> <спот>)
    elif text_norm.startswith("/вода"):
        rest_w = text_norm[len("/вода"):].strip()
        m_wtemp = re.search(r'(?<!\S)[-+]?\d+(?:[.,]\d+)?(?!\S)', rest_w)
        if m_wtemp:
            w_val = float(m_wtemp.group(0).replace(",", "."))
            if w_val < -0.5 or w_val > 25.0:
                send(f"⚠️ Недопустимая температура воды ({w_val:.1f} °C): допускается от -0.5 до +25.0 °C.\n\n⚠️ {DISCLAIMER_TEXT}")
                return
            sp = _find_explicit_spot(rest_w) or get_default_spot()
            _submit_ice_report(sp, "water_temp", value=w_val, desc=f"температура воды {w_val:+.1f} °C")
            return
        msg = format_water_level_bot_message()
        send(msg)
        return

    elif text.startswith("/уровень") or text.startswith("/гэс"):
        msg = format_water_level_bot_message()
        send(msg)
        return

    # 11. Help / Command list
    elif text.startswith("/помощь") or text.startswith("/help"):
        if is_group_chat:
            send(format_chat_help_text())
        else:
            send(format_pm_help_text())
        return

    elif peer_id < 2000000000:
        send("⚠️ Неизвестная команда. Напишите /помощь, чтобы посмотреть все команды бота.")

def send_direct_messages(peer_ids: List[int], message: str, photo_bytes: Optional[bytes] = None):
    """Sends a notification directly to an explicit list of VK peer_ids."""
    if not VK_GROUP_TOKEN or not peer_ids:
        return
    try:
        vk_session = vk_api.VkApi(token=VK_GROUP_TOKEN)
        vk = vk_session.get_api()
        upload = VkUpload(vk_session)
        for pid in set(int(p) for p in peer_ids):
            attachment = None
            if photo_bytes:
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                        tf.write(photo_bytes)
                        temp_path = tf.name
                    photos = upload.photo_messages(photos=temp_path, peer_id=pid)
                    if photos:
                        ph = photos[0]
                        attachment = f"photo{ph['owner_id']}_{ph['id']}"
                except Exception as e_up:
                    logger.error(f"Failed direct photo upload for peer {pid}: {e_up}")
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
                    attachment=attachment
                )
            except Exception as e_msg:
                logger.error(f"Error sending direct VK message to {pid}: {e_msg}")
    except Exception as err:
        logger.error(f"Direct VK send error: {err}")


def broadcast_alert(message: str, photo_bytes: Optional[bytes] = None, spot_id: Optional[str] = None, current_speed: Optional[float] = None):
    """Sends message to subscribed chats matching spot_id and speed threshold."""
    if not VK_GROUP_TOKEN:
        return
    subs = load_all_subscriptions()
    if not subs:
        return

    target_peers = set()
    for pid_str, udata in subs.items():
        try:
            peer_id = int(pid_str)
        except ValueError:
            continue

        user_subs = udata.get("subscriptions", []) if isinstance(udata, dict) else []
        if not user_subs:
            if spot_id is None or spot_id == "polyana":
                target_peers.add(peer_id)
            continue

        if spot_id is None:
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
                    attachment=attachment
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

            # Get community ID dynamically
            group_info = vk.groups.getById()
            group_id = group_info[0]['id']
            group_name = group_info[0].get('name', 'Community')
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

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_vk_bot()
