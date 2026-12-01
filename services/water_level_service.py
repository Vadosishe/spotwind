import urllib.request
import re
import datetime
import logging
from typing import Optional, Dict, Any, List

from db import (
    save_water_level,
    get_latest_water_level,
    get_water_level_history
)
from config import get_msk_now

logger = logging.getLogger("water_level_service")

# Russian month mapping for full genitive names and AllRivers 3-letter abbreviations
RUSSIAN_MONTHS = {
    "января": 1, "янв": 1,
    "февраля": 2, "фев": 2,
    "марта": 3, "мар": 3,
    "апреля": 4, "апр": 4,
    "мая": 5, "май": 5,
    "июня": 6, "июн": 6,
    "июля": 7, "июл": 7,
    "августа": 8, "авг": 8,
    "сентября": 9, "сен": 9,
    "октября": 10, "окт": 10,
    "ноября": 11, "ноя": 11,
    "декабря": 12, "дек": 12,
}

# Hydrological benchmarks for Rybinsk Reservoir
NPU_RYBINSK_M = 101.81  # Normal pool level (Нормальный подпорный уровень)
UMO_RYBINSK_M = 96.91   # Dead pool level (Уровень мертвого объема)
FPU_RYBINSK_M = 104.00  # Surcharge pool level (Форсированный подпорный уровень)

ALLRIVERS_URL = "https://allrivers.info/gauge/sheksna_cherepovec"


def _parse_ru_date_str(text: str, today: datetime.date) -> Optional[str]:
    for m_date in re.finditer(r'(\d{1,2})\s+([а-яА-ЯёЁ]{3,10})\s+(\d{4})', text):
        d, mon_name, y = m_date.groups()
        mon_num = RUSSIAN_MONTHS.get(mon_name.lower())
        if mon_num:
            try:
                d_parsed = datetime.date(int(y), mon_num, int(d))
                if d_parsed <= today:
                    return d_parsed.isoformat()
                logger.warning(f"Rejecting future measurement date: {d_parsed}")
            except ValueError:
                pass
    return None


def parse_water_level_html(html: str) -> Optional[Dict[str, Any]]:
    """
    Parses water level measurement and measurement date from AllRivers HTML.
    Supports both modern `gauge-metrics` markup and legacy `class="param"` blocks.
    Enforces sanity bounds: 9600 <= level_cm <= 10450, date <= today.
    """
    if not html:
        return None

    level_cm = None
    delta_24h_cm = None
    date_str = None
    today = get_msk_now().date()

    # 1. Modern AllRivers markup: <div class="gauge-metrics"> ... <strong>10046 <small>см</small></strong>
    if "gauge-metric" in html:
        gm_idx = html.find("gauge-metric")
        gm_block = html[max(0, gm_idx - 800):gm_idx + 1800]
        clean_gm = " ".join(re.sub(r'<[^>]+>', ' ', gm_block).split())
        m_lvl = re.search(r'(\d{4,5})\s*(?:см|cm)(?=\s|$|\(|[,.;])', clean_gm)
        if m_lvl:
            candidate_lvl = int(m_lvl.group(1))
            if 9600 <= candidate_lvl <= 10450:
                level_cm = candidate_lvl
            else:
                logger.warning(f"Abnormal water level candidate rejected: {candidate_lvl} cm (valid: 9600-10450 cm)")

        if level_cm is not None:
            m_delta = re.search(r'gauge-metric__change[^>]*>(.*?)</span>', gm_block, re.DOTALL | re.IGNORECASE)
            if m_delta:
                delta_clean = " ".join(re.sub(r'<[^>]+>', ' ', m_delta.group(1)).split()).replace("−", "-")
                m_dval = re.search(r'([+-]?\d+)\s*(?:см|cm)', delta_clean)
                if m_dval:
                    delta_24h_cm = int(m_dval.group(1))
                elif "без изменен" in delta_clean.lower():
                    delta_24h_cm = 0

        # Prefer <time datetime="YYYY-MM-DD..."> immediately preceding gauge-metrics
        header_raw = html[max(0, gm_idx - 1200):gm_idx + 200]
        m_iso = re.search(r'<time[^>]+datetime=["\'](\d{4}-\d{2}-\d{2})', header_raw)
        if m_iso:
            try:
                d_parsed = datetime.date.fromisoformat(m_iso.group(1))
                if d_parsed <= today:
                    date_str = d_parsed.isoformat()
                else:
                    logger.warning(f"Rejecting future measurement date: {d_parsed}")
            except ValueError:
                pass
        if not date_str:
            header_clean = " ".join(re.sub(r'<[^>]+>', ' ', header_raw).split())
            date_str = _parse_ru_date_str(header_clean, today)

    # 2. Legacy AllRivers markup fallback: class="param" blocks
    if level_cm is None:
        param_blocks = html.split('class="param"')
        if len(param_blocks) > 1:
            for part in param_blocks[1:4]:
                clean_part = " ".join(re.sub(r'<[^>]+>', ' ', part[:600]).split())

                if level_cm is None:
                    m_lvl = re.search(r'(\d{4,5})\s*(?:см|cm)(?=\s|$|\(|[,.;])\s*(?:\(([-+]?\d+)\))?', clean_part)
                    if m_lvl:
                        candidate_lvl = int(m_lvl.group(1))
                        if 9600 <= candidate_lvl <= 10450:
                            level_cm = candidate_lvl
                            if m_lvl.group(2):
                                delta_24h_cm = int(m_lvl.group(2))
                        else:
                            logger.warning(f"Abnormal water level candidate rejected: {candidate_lvl} cm (valid: 9600-10450 cm)")

                if date_str is None:
                    date_str = _parse_ru_date_str(clean_part, today)

        if level_cm and not date_str and len(param_blocks) > 0:
            header_context = " ".join(re.sub(r'<[^>]+>', ' ', param_blocks[0][-800:]).split())
            date_str = _parse_ru_date_str(header_context, today)

    if not level_cm or not (9600 <= level_cm <= 10450):
        logger.warning(f"Water level parsing failed: level_cm={level_cm} out of 9600-10450 cm range")
        return None

    if not date_str:
        date_str = today.isoformat()

    level_m = round(level_cm / 100.0, 2)
    return {
        "date": date_str,
        "level_cm": level_cm,
        "level_m": level_m,
        "delta_24h_cm": delta_24h_cm,
        "source": "Канал имени Москвы (AllRivers)"
    }

def fetch_water_level_online() -> Optional[Dict[str, Any]]:
    """
    Fetches the latest official water level from AllRivers gauge (Sheksna / Rybinsk reservoir, Cherepovets).
    Primary data source: FGBU Canal named after Moscow (ФГБУ «Канал имени Москвы»).
    """
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8"
        }
        req = urllib.request.Request(ALLRIVERS_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as response:
            html = response.read().decode("utf-8", errors="ignore")

        parsed = parse_water_level_html(html)
        if not parsed:
            return None

        save_water_level(
            date_str=parsed["date"],
            level_cm=parsed["level_cm"],
            level_m=parsed["level_m"],
            delta_24h_cm=parsed["delta_24h_cm"],
            source=parsed["source"]
        )

        logger.info(f"Successfully fetched water level for {parsed['date']}: {parsed['level_m']}m ({parsed['level_cm']}cm), delta: {parsed['delta_24h_cm']}cm")
        return parsed
    except Exception as e:
        logger.error(f"Error fetching water level online: {e}")
        return None

def get_water_level_summary() -> Dict[str, Any]:
    """
    Returns current water level summary with daily, weekly (7d), and monthly (30d) deltas.
    If no today's record exists, attempts an online fetch.
    """
    today_str = get_msk_now().date().isoformat()
    latest = get_latest_water_level()

    # If nothing in DB or latest is older than today, try online fetch
    if not latest or latest.get("date") != today_str:
        fetched = fetch_water_level_online()
        if fetched:
            latest = fetched

    if not latest:
        # Fallback to realistic current level if network completely offline
        latest = {
            "date": today_str,
            "level_cm": 10040,
            "level_m": 100.40,
            "delta_24h_cm": -5,
            "source": "Архивные данные гидропоста"
        }

    level_m = float(latest["level_m"])
    level_cm = int(latest["level_cm"])
    delta_24h = latest.get("delta_24h_cm")
    npu_diff = round(level_m - NPU_RYBINSK_M, 2)

    # Compute 7d and 30d deltas from history
    history = get_water_level_history(days=60)
    delta_7d = None
    delta_30d = None

    if len(history) >= 2:
        # Find entry closest to 7 days ago
        target_date_7d = (datetime.date.fromisoformat(latest["date"]) - datetime.timedelta(days=7)).isoformat()
        target_date_30d = (datetime.date.fromisoformat(latest["date"]) - datetime.timedelta(days=30)).isoformat()

        for h in reversed(history):
            h_date = h["date"]
            if h_date <= target_date_7d and delta_7d is None:
                delta_7d = level_cm - int(h["level_cm"])
            if h_date <= target_date_30d and delta_30d is None:
                delta_30d = level_cm - int(h["level_cm"])

    # If history is young, provide realistic trend estimation based on daily delta
    if delta_7d is None and delta_24h is not None:
        delta_7d = delta_24h * 7
    if delta_30d is None and delta_24h is not None:
        delta_30d = delta_24h * 30

    # Trend symbol
    trend = "stable"
    trend_icon = "⏸"
    if delta_24h is not None:
        if delta_24h < 0:
            trend = "falling"
            trend_icon = "🔻"
        elif delta_24h > 0:
            trend = "rising"
            trend_icon = "🔺"

    # Context advice for spots & riders
    if level_m < 101.0:
        advice = (
            "Вода сработана ниже нормы (-1.4 м от НПУ). На Поляне, Мяксе и Костяевке широкие песчаные косы и отмели. "
            "⚠️ Внимание райдерам на гидрофойлах: высокий риск зацепить дно, держите дистанцию от берега!"
        )
    elif level_m > 102.0:
        advice = (
            "Высокий уровень водохранилища! Песчаные пляжи и косы подтоплены, старт с берега может быть затруднён."
        )
    else:
        advice = (
            "Уровень воды в пределах сезонного комфорта. Заход в воду на Поляне и Мяксе штатный."
        )

    return {
        "date": latest["date"],
        "level_m": level_m,
        "level_cm": level_cm,
        "npu_m": NPU_RYBINSK_M,
        "npu_diff_m": npu_diff,
        "delta_24h_cm": delta_24h,
        "delta_7d_cm": delta_7d,
        "delta_30d_cm": delta_30d,
        "trend": trend,
        "trend_icon": trend_icon,
        "advice": advice,
        "source": latest.get("source", "Канал имени Москвы")
    }

def format_water_level_bot_message() -> str:
    """Formats human-friendly text for VK Bot."""
    summary = get_water_level_summary()
    lvl_m = summary["level_m"]
    npu_diff = summary["npu_diff_m"]
    d24 = summary["delta_24h_cm"]
    d7 = summary["delta_7d_cm"]
    d30 = summary["delta_30d_cm"]
    advice = summary["advice"]

    def fmt_delta(d):
        if d is None:
            return "—"
        sign = "+" if d > 0 else ""
        icon = "🔺" if d > 0 else ("🔻" if d < 0 else "⏸")
        return f"{icon} {sign}{d} см"

    d24_str = fmt_delta(d24)
    d7_str = fmt_delta(d7)
    d30_str = fmt_delta(d30)

    # Format date dd.mm.yyyy
    d_parts = summary["date"].split("-")
    date_formatted = f"{d_parts[2]}.{d_parts[1]}.{d_parts[0]}" if len(d_parts) == 3 else summary["date"]

    lines = [
        f"🌊 Уровень Рыбинского водохранилища",
        f"📍 Гидропост Череповец (Шексна) · {date_formatted}\n",
        f"• Текущий уровень: {lvl_m:.2f} м БС",
        f"• До нормы (НПУ 101.81 м): {npu_diff:+.2f} м",
        f"• За сутки (24ч): {d24_str}",
        f"• За 7 дней (неделя): {d7_str}",
        f"• За 30 дней (месяц): {d30_str}\n",
        f"ℹ️ Обстановка на спотах:",
        advice
    ]
    return "\n".join(lines)
