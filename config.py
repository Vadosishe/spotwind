import os
import json
from pathlib import Path
from typing import List, Dict, Any, Optional

BASE_DIR = Path(__file__).resolve().parent
env_file = BASE_DIR / ".env"
if env_file.exists():
    try:
        from dotenv import load_dotenv
        load_dotenv(env_file)
    except ImportError:
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())

DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "wind_data.sqlite3"))
SPOTS_FILE = os.getenv("SPOTS_FILE", str(BASE_DIR / "spots.json"))

VK_GROUP_TOKEN = os.getenv("VK_GROUP_TOKEN", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://wind.cross-roads.pro").strip().rstrip("/")
PORT = int(os.getenv("PORT", "8000"))
HOST = os.getenv("HOST", "0.0.0.0")


def get_admin_peer_ids() -> List[int]:
    raw = os.getenv("ADMIN_PEER_IDS", "")
    ids: List[int] = []
    for part in raw.split(","):
        p = part.strip()
        if p and p.lstrip("-").isdigit():
            ids.append(int(p))
    return ids

# Polling intervals in minutes
STATION_POLL_INTERVAL_MINUTES = int(os.getenv("STATION_POLL_INTERVAL", "5"))
FORECAST_POLL_INTERVAL_MINUTES = int(os.getenv("FORECAST_POLL_INTERVAL", "60"))

# Proxy configuration
ONECHIP_PROXY = os.getenv("ONECHIP_PROXY") or os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY")
ONECHIP_USE_DYNAMIC_PROXY = os.getenv("ONECHIP_USE_DYNAMIC_PROXY", "false").lower() in ("true", "1", "yes")

def load_spots() -> List[Dict[str, Any]]:
    if not os.path.exists(SPOTS_FILE):
        return []
    with open(SPOTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def get_spot_by_id(spot_id: str) -> Optional[Dict[str, Any]]:
    spots = load_spots()
    for s in spots:
        if s["id"] == spot_id:
            return s
    return None

def get_default_spot() -> Dict[str, Any]:
    spots = load_spots()
    for s in spots:
        if s.get("is_default"):
            return s
    return spots[0] if spots else {}

# Moscow Timezone (Europe/Moscow)
import datetime
import zoneinfo
MSK_TZ = zoneinfo.ZoneInfo("Europe/Moscow")

def get_msk_now() -> datetime.datetime:
    """Returns current Moscow time as naive datetime for seamless comparison with forecast target_time."""
    return datetime.datetime.now(MSK_TZ).replace(tzinfo=None)

def msk_from_timestamp(ts: int) -> datetime.datetime:
    """Converts a UTC epoch timestamp (e.g. from 1chip or database) into Moscow naive datetime."""
    return datetime.datetime.fromtimestamp(ts, tz=MSK_TZ).replace(tzinfo=None)

def get_ice_media_dir() -> Path:
    """Returns directory for locally stored ice report photos (overridable via ICE_MEDIA_DIR)."""
    raw = os.getenv("ICE_MEDIA_DIR", "").strip()
    return Path(raw) if raw else (BASE_DIR / "media" / "ice")

