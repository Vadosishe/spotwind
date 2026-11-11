"""
Bridge Pusher:
Polls 1chip.ru from inside Russia and pushes new readings to the Sweden server.
Use this if 1chip.ru blocks direct access from foreign servers.
"""

import os
import time
import json
import urllib.request
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("bridge")

REMOTE_SERVER_URL = os.getenv("REMOTE_SERVER_URL", "https://wind.cross-roads.pro/api/internal/station-readings")
INTERNAL_PUSH_TOKEN = os.getenv("INTERNAL_PUSH_TOKEN", "").strip()
STATIONS = ["0340", "0005"]
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Referer': 'https://1chip.ru/wind0.html'
}

def sync_station(station_id: str, last_ts: int = 0):
    url = f"https://1chip.ru/get_data_1chip_v002.php?id={station_id}&last_timestamp={last_ts}"
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            raw_pts = data.get("data", [])
            if not raw_pts:
                return 0, last_ts

            readings = []
            for p in raw_pts:
                try:
                    ts = int(p[0])
                    w_min = float(p[1]) if p[1] is not None else None
                    w_avg = float(p[2])
                    w_max = float(p[3])
                    w_dir = float(p[4])
                    temp = (float(p[5]) - 400.0) / 10.0 if len(p) > 5 and p[5] is not None else None
                    readings.append({
                        "timestamp": ts, "wind_min": w_min, "wind_avg": w_avg,
                        "wind_max": w_max, "wind_dir": w_dir, "temperature": temp
                    })
                except Exception:
                    continue

            # Push to remote server
            payload = json.dumps({"station_id": station_id, "readings": readings}).encode('utf-8')
            p_headers = {
                'Content-Type': 'application/json',
                'X-Internal-Token': INTERNAL_PUSH_TOKEN
            }
            p_req = urllib.request.Request(REMOTE_SERVER_URL, data=payload, headers=p_headers)
            with urllib.request.urlopen(p_req, timeout=10) as p_resp:
                res = json.loads(p_resp.read().decode('utf-8'))
                logger.info(f"Pushed {len(readings)} points for station {station_id} -> Server response: {res}")

            new_max = max(r["timestamp"] for r in readings)
            return len(readings), new_max
    except Exception as e:
        logger.error(f"Error syncing {station_id}: {e}")
        return 0, last_ts

def run_loop():
    logger.info(f"Starting 1chip -> Sweden Bridge for stations {STATIONS}...")
    # Initial sync with last_ts=0 to ensure server has latest
    last_timestamps = {s: 0 for s in STATIONS}
    while True:
        for sid in STATIONS:
            cnt, new_ts = sync_station(sid, last_timestamps[sid])
            if new_ts > last_timestamps[sid]:
                last_timestamps[sid] = new_ts
        time.sleep(300) # Poll every 5 minutes

if __name__ == "__main__":
    run_loop()
