import logging
import urllib.request
import json
import time
import sys
import re
import datetime
import subprocess
import io
from pathlib import Path
from typing import List, Dict, Any, Optional
from PIL import Image

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import save_station_readings_batch, get_max_station_timestamp, get_connection
from config import load_spots, ONECHIP_PROXY, ONECHIP_USE_DYNAMIC_PROXY

logger = logging.getLogger("station_collector")

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
    'Referer': 'https://1chip.ru/wind0.html',
    'Accept': 'application/json, text/javascript, */*; q=0.01'
}

# Dynamic proxy cache for 1chip JSON endpoint
CACHED_WORKING_PROXY = None
LAST_PROXY_TEST_TIME = 0

def get_working_proxy() -> Optional[str]:
    """Find or return a cached working proxy for 1chip data scraping."""
    global CACHED_WORKING_PROXY, LAST_PROXY_TEST_TIME

    if ONECHIP_PROXY:
        return ONECHIP_PROXY

    if not ONECHIP_USE_DYNAMIC_PROXY:
        return None

    now = time.time()
    if CACHED_WORKING_PROXY and (now - LAST_PROXY_TEST_TIME) < 1800:
        return CACHED_WORKING_PROXY

    test_url = "https://1chip.ru/get_data_1chip_v002.php?id=0340&last_timestamp=0"
    try:
        req = urllib.request.Request(
            "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=3000&country=all&ssl=yes&anonymity=all",
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        with urllib.request.urlopen(req, timeout=4) as r:
            proxies = [p.strip() for p in r.read().decode('utf-8').splitlines() if p.strip()]
    except Exception as e:
        logger.debug(f"Could not load dynamic proxy list: {e}")
        return None

    for px in proxies[:20]:
        try:
            px_url = px if px.startswith(('http://', 'https://', 'socks5://')) else f'http://{px}'
            handler = urllib.request.ProxyHandler({'http': px_url, 'https': px_url})
            opener = urllib.request.build_opener(handler)
            req = urllib.request.Request(test_url, headers=HEADERS)
            with opener.open(req, timeout=3.5) as resp:
                data = resp.read()
                if len(data) > 500 and b"data" in data:
                    CACHED_WORKING_PROXY = px
                    LAST_PROXY_TEST_TIME = now
                    logger.info(f"Selected working 1chip proxy: {px}")
                    return px
        except Exception:
            continue

    return None

# Local cache dir for 1chip live graphs
CACHE_DIR = Path("/tmp") if Path("/tmp").exists() else BASE_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

def fill_missing_direction(station_id: str, readings: List[Dict[str, Any]]):
    """Fill missing wind_dir from airport METAR (ULWC) or previous station reading."""
    if not readings or all(r.get("wind_dir") is not None for r in readings):
        return

    wdir = None
    try:
        conn = get_connection()
        c = conn.cursor()
        # 1. Try calibrated airport METAR (ULWC)
        c.execute("""
            SELECT wind_dir FROM station_readings 
            WHERE station_id = 'ULWC' AND wind_dir IS NOT NULL 
            ORDER BY timestamp DESC LIMIT 1
        """)
        row = c.fetchone()
        if row and row[0] is not None:
            wdir = float(row[0])
        else:
            # 2. Try previous reading from this station
            c.execute("""
                SELECT wind_dir FROM station_readings 
                WHERE station_id = ? AND wind_dir IS NOT NULL 
                ORDER BY timestamp DESC LIMIT 1
            """, (station_id,))
            row2 = c.fetchone()
            if row2 and row2[0] is not None:
                wdir = float(row2[0])
            else:
                wdir = 210.0  # Default SW typical direction
        conn.close()
    except Exception as e:
        logger.warning(f"Error querying wind_dir for fallback: {e}")
        wdir = 210.0

    for r in readings:
        if r.get("wind_dir") is None:
            r["wind_dir"] = wdir

def fetch_1chip_from_graph(station_id: str, last_timestamp: int = 0) -> List[Dict[str, Any]]:
    """
    Fallback extractor: fetches 1chip's live generated 2-hour chart
    (https://1chip.ru/tmp_wind/{station_id}wind_2_hours.png) and parses
    the latest readings via OCR when 1chip's PHP JSON endpoint is broken.
    """
    url = f"https://1chip.ru/tmp_wind/{station_id}wind_2_hours.png"
    
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=4) as resp:
            if resp.status != 200:
                return []
            img_bytes = resp.read()
    except Exception as e:
        logger.warning(f"Failed to fetch 1chip live graph for {station_id}: {e}")
        return []

    # Cache image for bot
    try:
        cache_file = CACHE_DIR / f"1chip_{station_id}_live.png"
        cache_file.write_bytes(img_bytes)
    except Exception:
        pass

    try:
        img = Image.open(io.BytesIO(img_bytes))

        # 1. Line 1 (Date & Time): y from 0 to 32
        top_crop = img.crop((0, 0, img.width, 32))
        top_io = io.BytesIO()
        top_crop.save(top_io, format='PNG')
        proc_top = subprocess.run(
            ['tesseract', 'stdin', 'stdout', '--psm', '7'],
            input=top_io.getvalue(),
            capture_output=True,
            check=False
        )
        text_top = proc_top.stdout.decode('utf-8', errors='ignore')

        # 2. Line 2 (Wind metrics): y from 24 to 74 with strict character whitelist
        wind_crop = img.crop((0, 24, img.width, 74))
        wind_io = io.BytesIO()
        wind_crop.save(wind_io, format='PNG')
        proc_wind = subprocess.run(
            ['tesseract', 'stdin', 'stdout', '--psm', '7', '-c', 'tessedit_char_whitelist=0123456789.:minaveragegust(m/c) '],
            input=wind_io.getvalue(),
            capture_output=True,
            check=False
        )
        text_wind = proc_wind.stdout.decode('utf-8', errors='ignore')
        cleaned_wind = text_wind.replace(',', '.')

        m_update = re.search(r'([0-9]{2}[-/.][0-9]{2}[-/.][0-9]{2,4})\s*\[([0-9]{2}:[0-9]{2})\]', text_top)
        m_wind = re.search(r'min[^\d]*([0-9.]+)\s*average[^\d]*([0-9.]+)\s*(?:gust|eust|qust)[^\d]*([0-9.]+)', cleaned_wind, re.IGNORECASE)

        if not m_update or not m_wind:
            logger.warning(f"OCR regex did not match for {station_id}. Top: {text_top.strip()[:40]} | Wind: {cleaned_wind.strip()[:50]}")
            return []

        d_str = m_update.group(1).replace('.', '-').replace('/', '-')
        t_str = m_update.group(2)
        d_parts = d_str.split('-')
        if len(d_parts) == 3:
            day, month, yr = d_parts
            if len(yr) != 4:
                yr = str(datetime.datetime.now().year)
            d_str = f"{day.zfill(2)}-{month.zfill(2)}-{yr}"
        dt = datetime.datetime.strptime(f"{d_str} {t_str}", "%d-%m-%Y %H:%M")
        tz_msk = datetime.timezone(datetime.timedelta(hours=3))
        dt_msk = dt.replace(tzinfo=tz_msk)
        ts = int(dt_msk.timestamp())
        now_ts = int(time.time())

        if ts <= last_timestamp or (now_ts - ts) > 86400 * 3:
            return []

        w_min = float(m_wind.group(1))
        w_avg = float(m_wind.group(2))
        w_gust = float(m_wind.group(3))

        # Physical sanity check before returning:
        if w_avg < 0.0 or w_avg > 25.0 or w_gust < 0.0 or w_gust > 35.0 or w_avg > (w_gust + 0.1) or (w_min is not None and w_avg < w_min - 0.2):
            logger.warning(f"Discarding failed OCR extraction: min={w_min}, avg={w_avg}, gust={w_gust}")
            return []

        readings = [{
            "timestamp": ts,
            "wind_min": w_min,
            "wind_avg": w_avg,
            "wind_max": w_gust,
            "wind_dir": None,
            "temperature": None
        }]
        fill_missing_direction(station_id, readings)
        logger.info(f"Station {station_id}: successfully parsed live reading from 1chip graph: min={w_min}, avg={w_avg}, gust={w_gust} @ {t_str}")
        return readings
    except Exception as e:
        logger.error(f"Error extracting data from 1chip graph for {station_id}: {e}")
        return []

def fetch_1chip_station(station_id: str, last_timestamp: int = 0) -> List[Dict[str, Any]]:
    """
    Fetch station data from 1chip API safely.
    1. Attempts direct fetch (fast on residential/local IP).
    2. If blocked or empty, routes through proxy (static or dynamic pool).
    3. If proxy fails or is unavailable, falls back to live graph OCR.
    4. Validates all records against physical boundaries.
    """
    global CACHED_WORKING_PROXY
    url = f"https://1chip.ru/get_data_1chip_v002.php?id={station_id}&last_timestamp={last_timestamp}"
    content = ""

    # 1. Direct fetch
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            if resp.status == 200:
                raw_bytes = resp.read()
                if len(raw_bytes) > 100:
                    content = raw_bytes.decode('utf-8', errors='ignore')
    except Exception as e:
        logger.debug(f"Direct JSON fetch of 1chip station {station_id}: {e}")

    # 2. Proxy fetch fallback
    if not content or len(content.strip()) == 0:
        px = get_working_proxy()
        if px:
            try:
                px_url = px if px.startswith(('http://', 'https://', 'socks5://')) else f'http://{px}'
                handler = urllib.request.ProxyHandler({'http': px_url, 'https': px_url})
                opener = urllib.request.build_opener(handler)
                req = urllib.request.Request(url, headers=HEADERS)
                with opener.open(req, timeout=5.0) as resp:
                    if resp.status == 200:
                        raw_bytes = resp.read()
                        if len(raw_bytes) > 100:
                            content = raw_bytes.decode('utf-8', errors='ignore')
            except Exception as pe:
                logger.debug(f"Proxy fetch failed for {station_id} via {px}: {pe}")
                if px == CACHED_WORKING_PROXY:
                    CACHED_WORKING_PROXY = None

    # 3. Live graph OCR fallback if JSON body is empty or blocked
    if not content or len(content.strip()) == 0:
        return fetch_1chip_from_graph(station_id, last_timestamp=last_timestamp)

    try:
        data = json.loads(content)
        raw_pts = data.get("data", [])
        readings = []
        for p in raw_pts:
            try:
                ts = int(p[0])
                w_min = float(p[1]) if p[1] is not None else None
                w_avg = float(p[2])
                w_max = float(p[3])
                w_dir = float(p[4])
                temp = None
                if len(p) > 5 and p[5] is not None:
                    temp = (float(p[5]) - 400.0) / 10.0

                # Strict physical sanity filter on JSON readings
                if w_avg < 0.0 or w_avg > 25.0 or w_max < 0.0 or w_max > 35.0 or w_avg > (w_max + 0.1):
                    continue
                if w_min is not None and w_avg < (w_min - 0.2):
                    continue

                readings.append({
                    "timestamp": ts,
                    "wind_min": w_min,
                    "wind_avg": w_avg,
                    "wind_max": w_max,
                    "wind_dir": w_dir,
                    "temperature": temp
                })
            except (ValueError, TypeError, IndexError):
                continue

        if readings:
            return readings
        # If JSON returned empty data points, fallback to live graph OCR
        return fetch_1chip_from_graph(station_id, last_timestamp=last_timestamp)
    except Exception as e:
        logger.warning(f"Error parsing 1chip JSON for station {station_id}: {e}, trying graph fallback")
        return fetch_1chip_from_graph(station_id, last_timestamp=last_timestamp)

def fetch_metar_station(icao_id: str, last_timestamp: int = 0) -> List[Dict[str, Any]]:
    """
    Fetch official aviation METAR observation for airport station.
    Dual provider: primary from AviationWeather.gov, fallback from VATSIM METAR.
    """
    # 1. Primary provider: AviationWeather.gov
    url_noaa = f"https://aviationweather.gov/api/data/metar?ids={icao_id}&format=json"
    try:
        req = urllib.request.Request(url_noaa, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.loads(r.read().decode('utf-8'))
            if data:
                ob = data[0]
                raw = ob.get('rawOb', '')
                ts = int(ob.get('obsTime', 0))
                if ts <= last_timestamp:
                    return []
                temp = float(ob.get('temp')) if ob.get('temp') is not None else None
                m = re.search(r'\b(\d{3}|VRB)(\d{2})(?:G(\d{2}))?(MPS|KT)\b', raw)
                if m:
                    direction = float(m.group(1)) if m.group(1) != 'VRB' else 0.0
                    spd = float(m.group(2))
                    gust = float(m.group(3)) if m.group(3) else spd
                    unit = m.group(4)
                    if unit == 'KT':
                        spd = round(spd * 0.514444, 1)
                        gust = round(gust * 0.514444, 1)
                    return [{
                        "timestamp": ts,
                        "wind_min": round(min(spd, max(0.0, spd * 0.7)), 1),
                        "wind_avg": spd,
                        "wind_max": gust,
                        "wind_dir": direction,
                        "temperature": temp
                    }]
    except Exception as e:
        logger.debug(f"AviationWeather failed for {icao_id}: {e}, trying VATSIM backup...")

    # 2. Fallback provider: VATSIM METAR
    try:
        url_vatsim = f"https://metar.vatsim.net/{icao_id}"
        req_v = urllib.request.Request(url_vatsim, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req_v, timeout=5) as r:
            raw = r.read().decode('utf-8').strip()
            if raw and icao_id in raw:
                m_wind = re.search(r'\b(\d{3}|VRB)(\d{2})(?:G(\d{2}))?(MPS|KT)\b', raw)
                m_time = re.search(r'\b\d{2}(\d{2})(\d{2})Z\b', raw)
                m_temp = re.search(r'\b(M?\d{2})/(?:M?\d{2})\b', raw)
                if m_wind:
                    direction = float(m_wind.group(1)) if m_wind.group(1) != 'VRB' else 0.0
                    spd = float(m_wind.group(2))
                    gust = float(m_wind.group(3)) if m_wind.group(3) else spd
                    if m_wind.group(4) == 'KT':
                        spd = round(spd * 0.514444, 1)
                        gust = round(gust * 0.514444, 1)
                    temp = None
                    if m_temp:
                        temp = float(m_temp.group(1).replace('M', '-'))
                    now = datetime.datetime.now(datetime.timezone.utc)
                    if m_time:
                        dt = now.replace(hour=int(m_time.group(1)), minute=int(m_time.group(2)), second=0, microsecond=0)
                        ts = int(dt.timestamp())
                    else:
                        ts = int(now.timestamp())
                    if ts <= last_timestamp:
                        return []
                    return [{
                        "timestamp": ts,
                        "wind_min": round(min(spd, max(0.0, spd * 0.7)), 1),
                        "wind_avg": spd,
                        "wind_max": gust,
                        "wind_dir": direction,
                        "temperature": temp
                    }]
    except Exception as ve:
        logger.error(f"Error fetching VATSIM METAR backup for {icao_id}: {ve}")

    return []

def collect_all_stations():
    """Poll all configured stations once and store into DB."""
    spots = load_spots()
    # Unique station IDs
    station_ids = set(s.get("station_id") for s in spots if s.get("station_id"))
            
    for sid in sorted(station_ids):
        max_ts = get_max_station_timestamp(sid)
        if sid.isalpha() and len(sid) == 4:
            logger.info(f"Polling METAR station {sid} (since ts: {max_ts})")
            readings = fetch_metar_station(sid, last_timestamp=max_ts)
        else:
            logger.info(f"Polling 1chip station {sid} (since ts: {max_ts})")
            readings = fetch_1chip_station(sid, last_timestamp=max_ts)
            
        if readings:
            inserted = save_station_readings_batch(sid, readings)
            logger.info(f"Station {sid}: saved {inserted} new readings (total fetched: {len(readings)})")
        else:
            logger.info(f"Station {sid}: no new readings")
        time.sleep(1)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from db import init_db
    init_db()
    collect_all_stations()

