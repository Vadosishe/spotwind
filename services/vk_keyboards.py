"""VK Bot keyboard builders (compact PM menu + dynamic inline spot keyboards)."""

from typing import List, Dict, Any
from vk_api.keyboard import VkKeyboard, VkKeyboardColor

from config import load_spots


def _short_btn_label(text: str, max_len: int = 36) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _spot_button_label(spot: Dict[str, Any]) -> str:
    name = spot.get("name", spot.get("id", ""))
    # Strip trailing parenthetical qualifiers when long so the name fits cleanly on VK buttons
    short_name = name.split("(")[0].strip() if len(name) > 22 and "(" in name else name
    prefix = "📡 " if spot.get("station_id") and spot.get("station_id") != "ULWC" else ""
    return _short_btn_label(f"{prefix}{short_name}", max_len=36)


def get_main_keyboard() -> str:
    """Compact 4-row PM main keyboard grouped by rider scenarios."""
    keyboard = VkKeyboard(one_time=False)
    keyboard.add_button("🚦 Сводка дня", color=VkKeyboardColor.PRIMARY)
    keyboard.add_button("📊 Прогноз", color=VkKeyboardColor.PRIMARY)
    keyboard.add_line()
    keyboard.add_button("📡 Датчик", color=VkKeyboardColor.PRIMARY)
    keyboard.add_button("🧊 Лёд и вода", color=VkKeyboardColor.PRIMARY)
    keyboard.add_line()
    keyboard.add_button("📍 Споты", color=VkKeyboardColor.SECONDARY)
    keyboard.add_button("🏆 Топ-5", color=VkKeyboardColor.POSITIVE)
    keyboard.add_button("🪂 Снаряга", color=VkKeyboardColor.SECONDARY)
    keyboard.add_line()
    keyboard.add_button("🔔 Подписки", color=VkKeyboardColor.POSITIVE)
    keyboard.add_button("⚙️ Мой спот", color=VkKeyboardColor.SECONDARY)
    keyboard.add_button("❓ Помощь", color=VkKeyboardColor.SECONDARY)
    return keyboard.get_keyboard()


def _build_paginated_spots_keyboard(
    spots: List[Dict[str, Any]],
    page: int,
    action: str,
    page_action: str,
    per_page: int = 6,
    show_sub_footer: bool = False,
) -> str:
    total = len(spots)
    total_pages = max(1, (total + per_page - 1) // per_page)
    safe_page = max(0, min(int(page), total_pages - 1))
    chunk = spots[safe_page * per_page : (safe_page + 1) * per_page]

    kb = VkKeyboard(inline=True)
    for idx, spot in enumerate(chunk):
        if idx > 0 and idx % 2 == 0:
            kb.add_line()
        is_sensor = bool(spot.get("station_id") and spot.get("station_id") != "ULWC")
        color = VkKeyboardColor.PRIMARY if is_sensor else VkKeyboardColor.SECONDARY
        kb.add_button(
            _spot_button_label(spot),
            color=color,
            payload={"action": action, "spot_id": spot["id"]},
        )

    if total_pages > 1:
        kb.add_line()
        if safe_page > 0:
            kb.add_button("◀ Назад", color=VkKeyboardColor.SECONDARY, payload={"action": page_action, "page": safe_page - 1})
        if safe_page < total_pages - 1:
            kb.add_button("Вперёд ▶", color=VkKeyboardColor.POSITIVE, payload={"action": page_action, "page": safe_page + 1})

    if show_sub_footer:
        kb.add_line()
        kb.add_button("📋 Мои подписки", color=VkKeyboardColor.SECONDARY, payload={"action": "show_my_subs"})
        kb.add_button("❌ Отмена", color=VkKeyboardColor.NEGATIVE, payload={"action": "cancel_sub"})
    return kb.get_keyboard()


def get_spot_select_inline_keyboard(page: int = 0) -> str:
    spots = load_spots()
    return _build_paginated_spots_keyboard(
        spots=spots,
        page=page,
        action="sub_spot",
        page_action="sub_page",
        per_page=6,
        show_sub_footer=True,
    )


def get_catalog_inline_keyboard(page: int = 0) -> str:
    spots = load_spots()
    return _build_paginated_spots_keyboard(
        spots=spots,
        page=page,
        action="spot_weather",
        page_action="catalog_page",
        per_page=6,
        show_sub_footer=False,
    )


def get_default_spot_inline_keyboard(page: int = 0) -> str:
    spots = load_spots()
    return _build_paginated_spots_keyboard(
        spots=spots,
        page=page,
        action="set_default_spot",
        page_action="default_spot_page",
        per_page=6,
        show_sub_footer=False,
    )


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
    kb.add_button("📊 Прогноз", color=VkKeyboardColor.PRIMARY, payload={"action": "show_chart", "spot_id": spot["id"]})

    has_ice = bool(spot.get("ice", {}).get("enabled"))
    has_sensor = bool(spot.get("station_id"))
    if has_ice or has_sensor:
        kb.add_line()
        if has_ice:
            kb.add_button("🧊 Лёд и вода", color=VkKeyboardColor.PRIMARY, payload={"action": "show_ice", "spot_id": spot["id"]})
        if has_sensor:
            kb.add_button("📡 Датчик", color=VkKeyboardColor.SECONDARY, payload={"action": "show_sensor", "spot_id": spot["id"]})

    kb.add_line()
    kb.add_button("🔔 Подписка", color=VkKeyboardColor.POSITIVE, payload={"action": "sub_spot", "spot_id": spot["id"]})
    kb.add_button("⭐ Мой спот", color=VkKeyboardColor.SECONDARY, payload={"action": "set_default_spot", "spot_id": spot["id"]})
    return kb.get_keyboard()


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


def get_ice_overview_inline_keyboard() -> str:
    kb = VkKeyboard(inline=True)
    kb.add_button("🧊 Поляна", color=VkKeyboardColor.PRIMARY, payload={"action": "show_ice", "spot_id": "polyana"})
    kb.add_button("🧊 Мякса", color=VkKeyboardColor.PRIMARY, payload={"action": "show_ice", "spot_id": "myaksa"})
    kb.add_button("🧊 Городище", color=VkKeyboardColor.PRIMARY, payload={"action": "show_ice", "spot_id": "gorodishhe"})
    kb.add_line()
    kb.add_button("🧊 Рыбинск", color=VkKeyboardColor.SECONDARY, payload={"action": "show_ice", "spot_id": "rybinsk"})
    kb.add_button("🌊 Уровень вдхр", color=VkKeyboardColor.SECONDARY, payload={"action": "show_water_level"})
    kb.add_line()
    kb.add_button("📏 Как сдать замер", color=VkKeyboardColor.POSITIVE, payload={"action": "ice_report_help"})
    return kb.get_keyboard()
