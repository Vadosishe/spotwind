"""Text formatters for SpotChecker VK bot responses."""

import sys
from typing import Optional, Dict, Any

from config import load_spots, get_spot_by_id, msk_from_timestamp, PUBLIC_BASE_URL
from db import get_latest_station_reading, get_user_subscriptions, get_ice_reports
from services.forecast_service import update_spot_forecast, evaluate_shore_safety, calculate_wind_chill
from services.water_level_service import get_water_level_summary
from services.gear_calculator import calculate_gear_sizes
from services.ice_service import DISCLAIMER_TEXT


def _vk_bot_override(name: str, default_obj):
    """Allows tests patching attributes on `services.vk_bot` to intercept formatter calls."""
    vk_mod = sys.modules.get("services.vk_bot")
    return getattr(vk_mod, name, default_obj) if vk_mod is not None else default_obj


def format_clothing_advice(temp_c: Optional[float], wind_speed: float = 0.0) -> Optional[str]:
    """Returns practical clothing and comfort advice for everyday street walks (family/kids) and riders."""
    if temp_c is None:
        return None
    felt = calculate_wind_chill(temp_c, wind_speed)
    ref_t = felt if felt is not None else temp_c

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
    return f"🧥 Одежда: {walk_tip}"


def format_current_reading_text(spot: dict, reading: Optional[dict]) -> str:
    name = spot["name"]
    water = spot.get("water_body", "")
    lines = [f"🏄 {name} ({water})\n"]

    avg_s = None
    has_sensor_temp = False
    is_land = not bool(spot.get("ice", {}).get("enabled"))
    is_metar = bool(spot.get("station_id") and str(spot.get("station_id")).isalpha() and len(str(spot.get("station_id"))) == 4)

    if reading and not reading.get("is_stale", False):
        t_dt = msk_from_timestamp(reading["timestamp"])
        t_str = t_dt.strftime("%H:%M")
        avg_s = reading["wind_avg"]
        max_g = reading["wind_max"]
        min_s = reading.get("wind_min", 0.0)
        direction = int(reading["wind_dir"]) if reading.get("wind_dir") is not None else None
        dir_imp = reading.get("dir_imputed", 0)
        temp = reading.get("temperature")

        sensor_label = f"✈️ METAR {spot.get('station_id')}" if is_metar else "📡 1chip"
        lines.append(f"{sensor_label} · {t_str} МСК:")
        lines.append(f"• Ветер: {avg_s:.1f} м/с (порывы {max_g:.1f}, мин {min_s:.1f})")

        if direction is not None:
            val = int((direction / 22.5) + 0.5)
            compass = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"][val % 16]
        else:
            compass = ""

        if dir_imp == 1 and direction is not None:
            lines.append(f"• Направление: {compass} {direction}° · направление по аэропорту (вердикт берега скрыт)")
        elif dir_imp == 2 or direction is None:
            lines.append("• Направление: неизвестно (вердикт берега скрыт)")
        elif is_land:
            lines.append(f"• Направление: {compass} {direction}°")
        else:
            shore = evaluate_shore_safety(direction, spot.get("shore_facing_deg"))
            lines.append(f"• Направление: {compass} {direction}° · {shore['label']}")
            if shore.get("safety") in ["caution", "danger"]:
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
            stale_time = msk_from_timestamp(reading["timestamp"]).strftime("%H:%M")
            lines.append(f"📡 Датчик: офлайн (замер {stale_time} МСК: {reading['wind_avg']:.1f} м/с)")
        else:
            near_sid = spot.get("nearby_station_id")
            if near_sid:
                near_spot = get_spot_by_id(near_sid) or get_spot_by_id("polyana")
                get_reading = _vk_bot_override("get_latest_station_reading", get_latest_station_reading)
                near_reading = get_reading(near_spot["id"]) if near_spot else None
                if near_reading and not near_reading.get("is_stale", False):
                    near_t = msk_from_timestamp(near_reading["timestamp"]).strftime("%H:%M")
                    lines.append("📡 1chip: физ. датчик на споте не установлен")
                    lines.append(f"• Опорный датчик ({near_spot['name']}, {near_t} МСК): {near_reading['wind_avg']:.1f} м/с (порывы {near_reading['wind_max']:.1f})")
                else:
                    lines.append(f"📡 1chip: физ. датчик на споте не установлен (опорная станция: {near_spot['name']})")
            else:
                lines.append("📡 1chip: нет датчика на споте")

    fc_fn = _vk_bot_override("update_spot_forecast", update_spot_forecast)
    fc = fc_fn(spot["id"])
    if fc:
        cur_fc = fc[0]["consensus"]
        fc_spd = cur_fc["wind_speed"]
        fc_gst = cur_fc["wind_gust"]
        fc_dir = int(cur_fc["wind_dir"])
        fc_val = int((fc_dir / 22.5) + 0.5)
        fc_compass = ["С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ", "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"][fc_val % 16]
        fc_temp = cur_fc.get("temperature")
        fc_chill = cur_fc.get("wind_chill")

        lines.append("\n🔮 Консенсус 4 моделей (ближайшие часы):")
        lines.append(f"• Ветер: {fc_spd:.1f} м/с (порывы {fc_gst:.1f}) · {fc_compass} {fc_dir}°")
        if fc_temp is not None:
            chill_str = f" (ощущается как {fc_chill:+.1f}°C)" if fc_chill is not None and abs(fc_chill - fc_temp) >= 0.5 else ""
            lines.append(f"• Температура: {fc_temp:+.1f}°C{chill_str}")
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
    fc_fn = _vk_bot_override("update_spot_forecast", update_spot_forecast)
    get_reading = _vk_bot_override("get_latest_station_reading", get_latest_station_reading)
    get_water = _vk_bot_override("get_water_level_summary", get_water_level_summary)

    for sid in core_ids:
        s = get_spot_by_id(sid)
        if not s:
            continue
        reading = get_reading(sid)
        if reading and not reading.get("is_stale", False):
            spd = reading["wind_avg"]
            gst = reading["wind_max"]
            wdir = reading["wind_dir"]
            src = "📡 1chip"
        else:
            fc = fc_fn(sid)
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
        w_info = get_water()
        if w_info:
            lvl_m = w_info["level_m"]
            d24 = w_info["delta_24h_cm"]
            d24_s = f" ({'+' if d24 > 0 else ''}{d24} см/сут)" if d24 is not None else ""
            lines.append(f"\n🌊 Уровень Рыбинского вдхр: {lvl_m:.2f} м БС{d24_s}")
    except Exception:
        pass

    lines.append("\n💡 Подробно: /ветер <спот> | График: /прогноз <спот>")
    lines.append(f"🌐 Карта и радар: {PUBLIC_BASE_URL}")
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
        f"🏄 КАТАЛОГ СПОТОВ SPOTCHECKER ({len(spots)} ТОЧЕК)\n",
        "🌊 Рыбинское вдхр. (Череповец / Север):",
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
    lines.append(f"🌐 Спутниковая карта спотов: {PUBLIC_BASE_URL}/#radar")
    return "\n".join(lines)


def format_spots_chat_catalog_text() -> str:
    spots = load_spots()
    return (
        f"🏄 КАТАЛОГ СПОТОВ SPOTCHECKER ({len(spots)} ТОЧЕК)\n"
        "══════════════════════════\n"
        "🌊 Череповец & Сев. Рыбинка:\n"
        "• Поляна 📡, Вичелово, Городище 📡, Костяевка, Мякса, Костинское, Шексна пляж, Шексна вдхр, Суда, Аэропорт (METAR).\n\n"
        "⛵ Ярославль, Волга & Южная Рыбинка:\n"
        "• Рыбинск (Аквилон) 📡, Бухта Коприно, Прусово (Волга), Федорково, оз. Великое.\n\n"
        "🏞 Озёра региона:\n"
        "• Плещеево озеро (Переславль), Кубенское, Белое, Онежское (Андома).\n"
        "══════════════════════════\n"
        "💡 📡 — онлайн-датчик 1chip на воде (Поляна / Городище 0340, Рыбинск 0064).\n"
        "💬 В беседе пишите: /ветер поляна, /прогноз мякса, /сравнить, /лед поляна\n"
        "👤 Полный каталог со ссылками и кнопками в ЛС: https://vk.me/club241288987?ref=spots\n"
        f"🌐 Спутниковая карта спотов: {PUBLIC_BASE_URL}/#radar"
    )


def format_chat_help_text() -> str:
    return (
        "🤙 КОМАНДЫ SPOTCHECKER ДЛЯ БЕСЕДЫ:\n"
        "══════════════════════════\n"
        "💨 /ветер [спот] — замер с датчика 1chip, температура и прогноз (напр: /ветер поляна)\n"
        "📊 /прогноз [спот] — Retina-график 4 моделей ветра на 48ч\n"
        "📡 /датчик [спот] — график станции 1chip на воде за 14–24ч\n"
        "❄️ /лед [спот] — лёд, Т воды и замеры (отправить: /лед <см> <спот> [белый N] [снег N])\n"
        "🌊 /вода <°C> <спот> — отправить температуру воды (без цифр — уровень ГЭС)\n"
        "🌊 /уровень — уровень Рыбинского водохранилища (ГЭС) и динамика\n"
        "🏆 /сравнить — ТОП-5 водных спотов сейчас по ветру и берегу\n"
        "🚦 /сводка — вердикт дня, лучшее окно каталки и снаряга\n"
        "🎯 /точность [спот] — рейтинг точности моделей по датчику\n"
        "🪂 /снаряга [вес] [ветер] [спот] — расчёт размера кайта/винга/паруса\n"
        "🛰 /радар — доплеровский радар ДМРЛ и карта туч\n"
        "📍 /споты — список всех локаций\n"
        "══════════════════════════\n"
        "⚙️ Настройка персональных алертов и любимого спота — в ЛС: https://vk.me/club241288987?ref=sub\n"
        f"🌐 Веб-сервис: {PUBLIC_BASE_URL}"
    )


def format_pm_help_text() -> str:
    return (
        "📖 СПРАВКА И ВСЕ КОМАНДЫ SPOTCHECKER\n"
        "══════════════════════════\n"
        "💨 ПРОГНОЗ И ПОГОДА:\n"
        "• /ветер [спот] — моментальный замер ветра, температура и одежда\n"
        "• /прогноз [спот] — график 4 моделей + Красный/Синий Windy в тексте\n"
        "• /датчик [спот] [часы] — график датчика 1chip на воде\n"
        "• /сравнить — ТОП-5 лучших спотов для каталки\n"
        "• /сводка — вердикт дня: статус, пик ветра, лучшее окно\n"
        "• /точность [спот] — точность моделей относительно датчика\n"
        "• /радар — доплеровский метеорадар ДМРЛ Гидрометцентра\n"
        "• /снаряга [вес] [ветер] [спот] — расчёт размера кайта/винга/паруса\n\n"
        "🧊 ЛЁД И ВОДА:\n"
        "• /лед [спот] — статус льда, Т воды и график на 7 дней\n"
        "• /лед <см> <спот> [белый N] [снег N] (+фото) — отправить замер толщины\n"
        "• /вода <°C> <спот> — отправить температуру воды (или «открыто» / «забереги» / «шуга»)\n"
        "• /уровень — текущий уровень Рыбинского водохранилища и сработка ГЭС\n\n"
        "👤 НАСТРОЙКИ И ПОДПИСКИ В ЛС:\n"
        "• /мой_спот [спот] — задать свой спот по умолчанию\n"
        "• /вес <кг> — запомнить вес райдера для /снаряга\n"
        "• /подписка [спот] [порог] — мастер или быстрая настройка алертов\n"
        "• /моя_подписка — ваши активные подписки и пороги\n"
        "• /отписка [спот] — отключить один спот или все оповещения\n"
        "• /споты — каталог всех 19 спотов с картами и кнопками\n\n"
        f"🌐 Веб-дашборд: {PUBLIC_BASE_URL}\n"
        f"📖 Веб-справка: {PUBLIC_BASE_URL}/help"
    )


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
    lines.append("❌ Отключить один: /отписка <спот> | Все: /отписка")
    return "\n".join(lines)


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


def format_ice_report_guide_text() -> str:
    return (
        "📏 КАК ОТПРАВИТЬ ЗАМЕР ЛЬДА ИЛИ ВОДЫ:\n\n"
        "• Толщина льда: /лед 15 поляна\n"
        "• С белым льдом и снегом: /лед 18 мякса белый 3 снег 4\n"
        "• Статус 🟢 («Сноукайт»): нужен замер ≥ 15 см С ФОТО или подтверждение от 2 разных райдеров за 48ч.\n"
        "• Температура воды: /вода 2.5 поляна\n"
        "• Быстрые состояния: /открыто <спот>, /забереги <спот>, /шуга <спот>\n\n"
        f"⚠️ {DISCLAIMER_TEXT}"
    )
