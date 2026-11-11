import io
import datetime
from typing import List, Dict, Any, Optional
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.collections import LineCollection
import numpy as np

from config import get_msk_now, msk_from_timestamp

# Clean, minimalist dark palette
BG_COLOR = "#0f172a"       # Slate 900
PANEL_COLOR = "#1e293b"    # Slate 800
GRID_COLOR = "#334155"     # Slate 700
TEXT_COLOR = "#f8fafc"     # Slate 50
MUTED_COLOR = "#94a3b8"    # Slate 400

# Distinct model colors: ECMWF is Red (Windy), GFS is Blue (Windy), 1chip is Cyan
MODEL_COLORS = {
    "ecmwf_ifs025": "#ef4444",         # Red: 🔴 Красный Windy (ECMWF IFS)
    "gfs_seamless": "#3b82f6",         # Blue: 🔵 Синий Windy (GFS)
    "icon_seamless": "#fbbf24",        # Amber: 🇩🇪 ICON
    "ecmwf_aifs025_single": "#c084fc"  # Violet: 🤖 AIFS (ИИ)
}

AGREEMENT_COLORS = {
    "high": "#22c55e",    # Green
    "medium": "#eab308",  # Yellow
    "low": "#ef4444"      # Red
}

def generate_forecast_chart(spot_name: str, forecast_rows: List[Dict[str, Any]], hours: int = 48, station_readings: Optional[List[Dict[str, Any]]] = None) -> bytes:
    """
    Ultra-high-resolution, clean professional forecast chart comparing ECMWF, AIFS, ICON, GFS.
    If station_readings are provided, overlays past 1chip measurements (1chip ветер / порывы)
    together with the model predictions for those past hours (retrospective comparison).
    Features:
    - 2560x1472 px high-DPI output (anti-aliased, zero VK blur)
    - 3-hour aligned wind direction arrows with Russian compass bearings & degrees
    - Midnight (00:00) vertical day separators with date banners
    - 5 m/s and 8 m/s reference guidelines for windsurfers/kiters
    - Thick solid consensus curve + soft gust corridor
    - Calm, semi-transparent model spread lines (no chaotic tangle)
    """
    now_dt = get_msk_now()
    future_hours = min(hours, 38) if station_readings else hours
    past_hours = 14 if station_readings else 0

    past_cutoff = now_dt - datetime.timedelta(hours=past_hours)
    future_cutoff = now_dt + datetime.timedelta(hours=future_hours)

    # 1. Filter forecast rows (both past archive and future forecast)
    f_rows = []
    for r in forecast_rows:
        dt = datetime.datetime.fromisoformat(r["target_time"])
        if dt >= past_cutoff and dt <= future_cutoff:
            f_rows.append(r)

    if not f_rows:
        f_rows = forecast_rows[:future_hours]

    f_dates = [datetime.datetime.fromisoformat(r["target_time"]) for r in f_rows]
    f_cons_speeds = [r["consensus"]["wind_speed"] for r in f_rows]
    f_cons_gusts = [r["consensus"]["wind_gust"] for r in f_rows]
    f_dirs = [r["consensus"]["wind_dir"] for r in f_rows]

    # 2. Filter past station readings
    past_dates, past_avgs, past_gusts, past_dirs = [], [], [], []
    if station_readings:
        cutoff_dt = now_dt - datetime.timedelta(hours=past_hours)
        for r in station_readings:
            rdt = msk_from_timestamp(r["timestamp"])
            if rdt >= cutoff_dt and rdt <= now_dt + datetime.timedelta(minutes=10):
                past_dates.append(rdt)
                past_avgs.append(r["wind_avg"])
                past_gusts.append(r["wind_max"])
                past_dirs.append(r.get("wind_dir"))

    has_fact = len(past_dates) >= 3
    x_min = min(past_dates[0], f_dates[0]) if has_fact else f_dates[0]
    x_max = f_dates[-1]

    from services.forecast_service import dir_to_compass

    fig, (ax_dir, ax_wind) = plt.subplots(
        2, 1, 
        figsize=(16, 9.2), 
        dpi=160, 
        facecolor=BG_COLOR, 
        gridspec_kw={'height_ratios': [1.2, 5.0], 'hspace': 0.10}
    )

    # --- 1. Top Subplot: Dedicated Wind Direction Strip ---
    ax_dir.set_facecolor(PANEL_COLOR)
    ax_dir.set_xlim(x_min, x_max)
    ax_dir.set_ylim(-1.2, 1.2)
    ax_dir.set_yticks([])
    ax_dir.grid(True, axis="x", color=GRID_COLOR, linestyle=":", alpha=0.5)

    step_f = max(1, round(len(f_dates) / 16))
    for i in range(0, len(f_dates), step_f):
        d_dt = f_dates[i]
        d_deg = f_dirs[i]
        comp = dir_to_compass(d_deg)
        rad = np.radians(d_deg + 180)
        u = -np.sin(rad) * 0.55
        v = -np.cos(rad) * 0.55
        arrow_color = "#38bdf8" if d_dt >= now_dt else "#94a3b8"
        ax_dir.annotate(
            "",
            xy=(d_dt, 0.35),
            xytext=(d_dt - datetime.timedelta(minutes=int(u * 50)), 0.35 - v),
            arrowprops=dict(arrowstyle="->", color=arrow_color, lw=1.6, mutation_scale=11)
        )
        ax_dir.text(d_dt, -0.65, f"{comp}\n{int(d_deg)}°", color="#e2e8f0", fontsize=8.5, fontweight="bold", ha="center", va="center")

    # Day divider lines on ax_dir
    for d in f_dates:
        if d.hour == 0 and d.minute == 0:
            ax_dir.axvline(d, color="#374151", linewidth=1.2, linestyle="--")

    if has_fact:
        ax_dir.axvline(now_dt, color="#f59e0b", linestyle="--", linewidth=1.5, alpha=0.9)

    # --- 2. Bottom Subplot: Wind Speed Curves ---
    ax_wind.set_facecolor(PANEL_COLOR)
    ax_wind.set_xlim(x_min, x_max)

    max_spd = max(
        max(f_cons_gusts),
        max(past_gusts) if past_gusts else 0,
        max(f_cons_speeds),
        10
    ) + 2.5
    ax_wind.set_ylim(0, max_spd)

    # Threshold horizontal reference lines (subtle, thin)
    ax_wind.axhline(5.0, color="#10b981", linestyle=":", linewidth=0.9, alpha=0.35, zorder=2)
    ax_wind.text(
        x_min + datetime.timedelta(minutes=20), 5.15, 
        "5 м/с · глиссирование / старт", 
        color="#10b981", fontsize=8.0, fontweight="bold", alpha=0.75,
        bbox=dict(boxstyle="round,pad=0.2", facecolor=PANEL_COLOR, edgecolor="none", alpha=0.7)
    )
    ax_wind.axhline(8.0, color="#38bdf8", linestyle=":", linewidth=0.9, alpha=0.35, zorder=2)
    ax_wind.text(
        x_min + datetime.timedelta(minutes=20), 8.15, 
        "8 м/с · уверенный ветер", 
        color="#38bdf8", fontsize=8.0, fontweight="bold", alpha=0.75,
        bbox=dict(boxstyle="round,pad=0.2", facecolor=PANEL_COLOR, edgecolor="none", alpha=0.7)
    )

    # Day dividers and date headers
    days_ru = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"]
    for d in f_dates:
        if d.hour == 0 and d.minute == 0:
            ax_wind.axvline(d, color="#374151", linewidth=1.2, linestyle="--", zorder=2)
            day_str = f"{d.strftime('%d.%m')} {days_ru[d.weekday()]}"
            ax_wind.text(
                d + datetime.timedelta(hours=12), max_spd - 0.9, 
                day_str, color="#9ca3af", fontsize=10.5, fontweight="bold", ha="center", zorder=3,
                bbox=dict(boxstyle="round,pad=0.25", facecolor="#1e293b", edgecolor=GRID_COLOR, alpha=0.85)
            )

    # Models corridor (calm, slim, elegant)
    m_ecmwf = [r["models"].get("ecmwf_ifs025", {}).get("wind_speed", f_cons_speeds[i]) for i, r in enumerate(f_rows)]
    m_aifs = [r["models"].get("ecmwf_aifs025_single", {}).get("wind_speed", f_cons_speeds[i]) for i, r in enumerate(f_rows)]
    m_icon = [r["models"].get("icon_seamless", {}).get("wind_speed", f_cons_speeds[i]) for i, r in enumerate(f_rows)]
    m_gfs = [r["models"].get("gfs_seamless", {}).get("wind_speed", f_cons_speeds[i]) for i, r in enumerate(f_rows)]

    l_ecmwf, = ax_wind.plot(f_dates, m_ecmwf, color=MODEL_COLORS["ecmwf_ifs025"], label="🔴 Красный Windy (ECMWF)", linewidth=1.4, alpha=0.85)
    l_aifs, = ax_wind.plot(f_dates, m_aifs, color=MODEL_COLORS["ecmwf_aifs025_single"], label="🤖 AIFS (ИИ)", linewidth=1.2, linestyle="--", alpha=0.80)
    l_icon, = ax_wind.plot(f_dates, m_icon, color=MODEL_COLORS["icon_seamless"], label="ICON", linewidth=1.2, alpha=0.80)
    l_gfs, = ax_wind.plot(f_dates, m_gfs, color=MODEL_COLORS["gfs_seamless"], label="🔵 Синий Windy (GFS)", linewidth=1.4, alpha=0.85)

    # Gusts corridor & line
    ax_wind.fill_between(f_dates, f_cons_speeds, f_cons_gusts, color="#f97316", alpha=0.08, label="Порывы (диапазон)")
    l_gust, = ax_wind.plot(f_dates, f_cons_gusts, color="#f97316", linestyle="--", linewidth=1.5, alpha=0.8, label="Порывы")

    # Main refined consensus line (slimmer lw=2.4)
    l_cons, = ax_wind.plot(f_dates, f_cons_speeds, color="#10b981", linewidth=2.4, zorder=6, label="⚡ Консенсус")

    # Fact overlay (1chip sensor, slim refined lw=2.2)
    l_fact = None
    l_fact_gust = None
    if has_fact:
        ax_wind.axvspan(x_min, now_dt, color="#0f172a", alpha=0.35, zorder=1)
        ax_wind.axvline(now_dt, color="#f59e0b", linestyle="--", linewidth=1.6, alpha=0.9, zorder=8)
        ax_wind.text(
            now_dt + datetime.timedelta(minutes=15), max_spd * 0.94,
            f"СЕЙЧАС ({now_dt.strftime('%H:%M')})",
            color="#fbbf24", fontsize=9.5, fontweight="bold", ha="left", va="top", zorder=9
        )
        ax_wind.text(
            x_min + (now_dt - x_min) * 0.15, max_spd * 0.94,
            "◀ 1CHIP ДАТЧИК (ФАКТ)", color="#06b6d4", fontsize=9.0, fontweight="bold", ha="left", va="top", zorder=9
        )
        ax_wind.text(
            now_dt + (x_max - now_dt) * 0.40, max_spd * 0.94,
            "ПРОГНОЗ МОДЕЛЕЙ ▶", color="#38bdf8", fontsize=9.0, fontweight="bold", ha="left", va="top", zorder=9
        )

        ax_wind.fill_between(past_dates, past_avgs, past_gusts, color="#06b6d4", alpha=0.12, zorder=3)
        l_fact_gust, = ax_wind.plot(past_dates, past_gusts, color="#fb923c", linestyle=":", linewidth=1.0, alpha=0.6, zorder=7, label="1chip порывы")
        l_fact, = ax_wind.plot(past_dates, past_avgs, color="#06b6d4", linewidth=2.4, zorder=8, label="📡 Датчик 1chip")
        ax_wind.scatter([past_dates[-1]], [past_avgs[-1]], color="#22c55e", s=45, edgecolors="#ffffff", linewidths=1.2, zorder=10)

    # Grid and Ticks
    ax_wind.grid(True, color=GRID_COLOR, linestyle=":", alpha=0.55)
    ax_wind.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax_wind.xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 3, 6, 9, 12, 15, 18, 21]))
    plt.setp(ax_wind.xaxis.get_majorticklabels(), color="#d1d5db", fontsize=9.5, fontweight="bold")
    plt.setp(ax_wind.yaxis.get_majorticklabels(), color="#d1d5db", fontsize=9.5, fontweight="bold")
    ax_wind.set_ylabel("Скорость (м/с)", color=TEXT_COLOR, fontsize=10.5, fontweight="bold", labelpad=8)

    ax_dir.tick_params(axis="x", which="both", bottom=False, labelbottom=False)
    for spine in ax_dir.spines.values(): spine.set_color(GRID_COLOR)
    for spine in ax_wind.spines.values(): spine.set_color(GRID_COLOR)

    # Header Title - concise: "ГРАФИК ВЕТРА"
    fig.suptitle(f"{spot_name.upper()} · ГРАФИК ВЕТРА", color=TEXT_COLOR, fontsize=13.5, fontweight="bold", y=0.98)

    # Legend
    legend_handles = []
    legend_labels = []
    if l_fact:
        legend_handles.extend([l_fact, l_fact_gust])
        legend_labels.extend(["1chip датчик", "1chip порывы"])
    legend_handles.extend([l_cons, l_gust, l_ecmwf, l_gfs, l_icon, l_aifs])
    legend_labels.extend(["Консенсус", "Порывы", "🔴 Красный Windy (ECMWF)", "🔵 Синий Windy (GFS)", "ICON", "🤖 AIFS (ИИ)"])

    fig.legend(
        legend_handles,
        legend_labels,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.94),
        ncol=len(legend_labels),
        fontsize=8.5,
        facecolor=PANEL_COLOR,
        edgecolor=GRID_COLOR,
        labelcolor=TEXT_COLOR,
        framealpha=0.95
    )

    plt.subplots_adjust(top=0.88, bottom=0.08, left=0.06, right=0.96)

    buf = io.BytesIO()
    plt.savefig(buf, format="png", facecolor=BG_COLOR)
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()

def generate_1chip_station_chart(spot_name: str, readings: List[Dict[str, Any]], hours: int = 14) -> bytes:
    """
    Dedicated high-resolution 1chip station chart matching the official 1chip.ru layout.
    Features:
    - Clean white background with crisp grid
    - Horizontal grid lines at every 1 m/s
    - Vertical grid lines at every 30 minutes
    - Lavender gust area + cyan average wind area + thin blue gust edge
    - Wind direction arrows along the baseline pointing where wind blows
    - Header: min / average / gust in large bold monospace font
    - High DPI for crystal-clear smartphone readability
    """
    if not readings:
        fig, ax = plt.subplots(figsize=(11, 4.5), facecolor="#ffffff")
        ax.set_facecolor("#ffffff")
        ax.text(0.5, 0.5, f"Нет данных датчика 1chip для спота {spot_name}", color="#4b5563", ha="center", va="center", fontsize=11)
        buf = io.BytesIO()
        plt.savefig(buf, format="png", bbox_inches="tight", facecolor="#ffffff")
        plt.close(fig)
        buf.seek(0)
        return buf.getvalue()

    # Filter readings to requested hours window (default 12-14 hours for optimal spacing)
    now_dt = get_msk_now()
    cutoff_dt = now_dt - datetime.timedelta(hours=hours)

    filtered = []
    for r in readings:
        rdt = msk_from_timestamp(r["timestamp"])
        if rdt >= cutoff_dt:
            filtered.append(r)

    # If filtered is too small, take the last N readings
    if len(filtered) < 10:
        filtered = readings[-min(len(readings), hours * 12):]

    dates = [msk_from_timestamp(r["timestamp"]) for r in filtered]
    avgs = [r["wind_avg"] for r in filtered]
    gusts = [r["wind_max"] for r in filtered]
    mins = [r["wind_min"] if r.get("wind_min") is not None else max(0.5, r["wind_avg"] * 0.65) for r in filtered]
    dirs = [r.get("wind_dir") for r in filtered]

    latest_ts = dates[-1]
    latest_avg = avgs[-1]
    latest_gust = gusts[-1]
    latest_dir = dirs[-1]

    # Calculate recent min/avg/gust over the last ~1 hour (or 12 readings)
    recent_span = min(len(filtered), 12)
    recent_min = round(min(mins[-recent_span:]), 1)
    recent_avg = round(latest_avg, 1)
    recent_gust = round(max(gusts[-recent_span:]), 1)

    from services.forecast_service import dir_to_compass
    compass = dir_to_compass(latest_dir) if latest_dir is not None else ""

    fig, ax = plt.subplots(figsize=(13, 6.2), dpi=140, facecolor="#ffffff")
    ax.set_facecolor("#ffffff")

    # 1. Lavender fill for gusts
    ax.fill_between(dates, 0, gusts, color="#e4e6f9", alpha=1.0, zorder=2)
    # 2. Cyan fill for average wind
    ax.fill_between(dates, 0, avgs, color="#6ec5d8", alpha=1.0, zorder=3)
    # 3. Thin top outline for gusts
    ax.plot(dates, gusts, color="#5a80b8", linewidth=1.0, zorder=4)

    # Grid setup: horizontal lines at every 1 m/s
    max_val = max(max(gusts), 8)
    y_max = int(np.ceil(max_val)) + 1
    ax.set_ylim(0, y_max)
    ax.set_yticks(range(0, y_max + 1, 1))

    # Horizontal grid
    ax.grid(True, which="major", axis="y", color="#e5e7eb", linestyle="-", linewidth=0.9, zorder=1)
    # Vertical grid every 30 minutes
    ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 30]))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.grid(True, which="major", axis="x", color="#eeeeee", linestyle="-", linewidth=0.8, zorder=1)

    # Watermark
    ax.text(0.5, 0.65, "http://1chip.ru", transform=ax.transAxes,
            fontsize=52, color="#000000", alpha=0.06,
            fontweight="bold", ha="center", va="center", zorder=2)

    # Wind direction arrows at bottom
    # Arrow points in the direction wind blows towards (matching original 1chip layout)
    step = max(2, len(dates) // 28)
    for i in range(0, len(dates), step):
        d_deg = dirs[i]
        if d_deg is None:
            continue
        blow_rad = np.radians(d_deg + 180)
        dx = np.sin(blow_rad) * 0.4
        dy = np.cos(blow_rad) * 0.4

        ax.annotate(
            "",
            xy=(dates[i] + datetime.timedelta(minutes=int(dx * 12)), 0.35 + dy * 0.35),
            xytext=(dates[i], 0.35),
            arrowprops=dict(arrowstyle="->", color="#1f2937", lw=1.2, mutation_scale=9),
            zorder=5
        )

    # Spines styling
    for spine in ax.spines.values():
        spine.set_color("#d1d5db")
        spine.set_linewidth(1.0)

    ax.tick_params(axis="x", labelrotation=90, labelsize=8.5, colors="#4b5563", length=4, color="#9ca3af")
    ax.tick_params(axis="y", labelsize=8.5, colors="#4b5563", length=4, color="#9ca3af")
    if dates[0] != dates[-1]:
        ax.set_xlim(dates[0], dates[-1])
    else:
        ax.set_xlim(dates[0] - datetime.timedelta(minutes=30), dates[0] + datetime.timedelta(minutes=30))

    update_str = latest_ts.strftime("%d-%m-%Y [%H:%M МСК]")
    dir_footer = f"Direction, {int(latest_dir)}° ({compass})" if latest_dir is not None else "Direction, неизвестно"
    plt.figtext(0.5, 0.965, f"http://1chip.ru · {spot_name}   Last update :{update_str}", ha="center", va="top", fontsize=9.5, color="#4b5563")
    plt.figtext(0.5, 0.925, f"min: {recent_min}   average: {recent_avg}   gust: {recent_gust} (m/c)", ha="center", va="top", fontsize=18, fontweight="bold", family="monospace", color="#1f2937")
    plt.figtext(0.5, 0.015, f"http://1chip.ru · {spot_name}   Last update :{update_str}   {dir_footer}", ha="center", va="bottom", fontsize=8.5, color="#4b5563")

    plt.subplots_adjust(top=0.86, bottom=0.12, left=0.04, right=0.98)

    buf = io.BytesIO()
    plt.savefig(buf, format="png", facecolor="#ffffff")
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()

def generate_history_analysis_chart(spot_name: str, readings: List[Dict[str, Any]], hours: int = 14) -> bytes:
    """Backward compatibility wrapper for generate_1chip_station_chart."""
    return generate_1chip_station_chart(spot_name, readings, hours)


def generate_ice_chart(spot_name: str, summary: Dict[str, Any]) -> bytes:
    """
    Renders 2-panel dark-theme chart for water cooling (T_w, T_air) and
    effective ice thickness (h_eff_cm with min-max ensemble range) over -7d..+7d.
    """
    series = summary.get("series") or []
    if not series:
        fig, ax = plt.subplots(figsize=(12, 5.5), facecolor=BG_COLOR)
        ax.set_facecolor(PANEL_COLOR)
        ax.text(0.5, 0.5, f"Нет расчётных данных по льду для «{spot_name}»", color=TEXT_COLOR, ha="center", va="center", fontsize=12)
        buf = io.BytesIO()
        plt.savefig(buf, format="png", facecolor=BG_COLOR)
        plt.close(fig)
        buf.seek(0)
        return buf.getvalue()

    dates = [datetime.datetime.fromisoformat(p["time"]) for p in series]
    tw_mid = [p["t_w_mid"] for p in series]
    tw_min = [p["t_w_min"] for p in series]
    tw_max = [p["t_w_max"] for p in series]
    he_mid = [p["h_eff_mid_cm"] for p in series]
    he_min = [p["h_eff_min_cm"] for p in series]
    he_max = [p["h_eff_max_cm"] for p in series]
    t_air = [p["t_air_mid"] if p.get("t_air_mid") is not None else np.nan for p in series]

    now_dt = get_msk_now()

    fig, (ax_temp, ax_ice) = plt.subplots(
        2, 1,
        figsize=(14, 8.2),
        dpi=150,
        facecolor=BG_COLOR,
        sharex=True,
        gridspec_kw={"height_ratios": [1.0, 1.3], "hspace": 0.14},
    )

    # 1. Top: T_w and T_air
    ax_temp.set_facecolor(PANEL_COLOR)
    ax_temp.fill_between(dates, tw_min, tw_max, color="#38bdf8", alpha=0.18, label="Разброс T воды")
    ax_temp.plot(dates, tw_mid, color="#38bdf8", linewidth=2.2, label="Темп. воды T_w (°C)")
    ax_temp.plot(dates, t_air, color="#cbd5e1", linewidth=1.2, linestyle="--", alpha=0.75, label="Темп. воздуха T_air (°C)")
    ax_temp.axhline(0.0, color="#64748b", linestyle=":", linewidth=1.0)
    ax_temp.axhline(4.0, color="#0ea5e9", linestyle=":", linewidth=0.9, alpha=0.5)
    ax_temp.axvline(now_dt, color="#f59e0b", linestyle="--", linewidth=1.4, alpha=0.9)
    ax_temp.set_ylabel("°C", color=TEXT_COLOR, fontsize=10, fontweight="bold")
    ax_temp.grid(True, color=GRID_COLOR, linestyle=":", alpha=0.55)
    ax_temp.tick_params(colors="#cbd5e1", labelsize=9)
    ax_temp.legend(loc="upper right", fontsize=8.5, facecolor=BG_COLOR, edgecolor=GRID_COLOR, labelcolor=TEXT_COLOR)

    # 2. Bottom: h_eff_cm range + thresholds
    ax_ice.set_facecolor(PANEL_COLOR)
    ax_ice.fill_between(dates, he_min, he_max, color="#10b981", alpha=0.22, label="Диапазон моделей (мин–макс)")
    ax_ice.plot(dates, he_mid, color="#10b981", linewidth=2.4, label="Эфф. толщина льда (см)")
    ax_ice.axhline(7.0, color="#f59e0b", linestyle="--", linewidth=1.1, alpha=0.8)
    ax_ice.text(dates[0], 7.3, "7 см · первый лёд", color="#f59e0b", fontsize=8.5, fontweight="bold")
    ax_ice.axhline(15.0, color="#22c55e", linestyle="--", linewidth=1.2, alpha=0.85)
    ax_ice.text(dates[0], 15.3, "15 см · сноукайт (при замере)", color="#22c55e", fontsize=8.5, fontweight="bold")
    ax_ice.axvline(now_dt, color="#f59e0b", linestyle="--", linewidth=1.4, alpha=0.9)
    y_top = max(20.0, (max(he_max) if he_max else 0.0) + 3.0)
    ax_ice.set_ylim(0, y_top)
    ax_ice.set_ylabel("Толщина (см)", color=TEXT_COLOR, fontsize=10, fontweight="bold")
    ax_ice.grid(True, color=GRID_COLOR, linestyle=":", alpha=0.55)
    ax_ice.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m\n%H:%M"))
    ax_ice.tick_params(colors="#cbd5e1", labelsize=9)
    ax_ice.legend(loc="upper left", fontsize=8.5, facecolor=BG_COLOR, edgecolor=GRID_COLOR, labelcolor=TEXT_COLOR)

    for ax in (ax_temp, ax_ice):
        for spine in ax.spines.values():
            spine.set_color(GRID_COLOR)

    status_label = summary.get("status", {}).get("label", "")
    fig.suptitle(f"{spot_name.upper()} · ЛЁД И ВОДА ({status_label})", color=TEXT_COLOR, fontsize=13, fontweight="bold", y=0.97)
    disc = summary.get("disclaimer", "")
    if disc:
        plt.figtext(0.5, 0.015, disc, ha="center", va="bottom", fontsize=8, color=MUTED_COLOR)

    plt.subplots_adjust(top=0.90, bottom=0.11, left=0.07, right=0.97)
    buf = io.BytesIO()
    plt.savefig(buf, format="png", facecolor=BG_COLOR)
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()



