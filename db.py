import sqlite3
import time
from typing import List, Dict, Any, Optional
from config import DB_PATH, get_spot_by_id

def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn

def init_db():
    conn = get_connection()
    cursor = conn.cursor()

    # Station readings table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS station_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spot_id TEXT,
            station_id TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            wind_min REAL,
            wind_avg REAL NOT NULL,
            wind_max REAL NOT NULL,
            wind_dir REAL NOT NULL,
            temperature REAL,
            humidity REAL,
            source TEXT DEFAULT 'direct',
            created_at INTEGER DEFAULT (strftime('%s', 'now')),
            UNIQUE(station_id, timestamp)
        );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_station_readings ON station_readings(station_id, timestamp);")

    # Safe column migration for existing database
    cursor.execute("PRAGMA table_info(station_readings);")
    existing_cols = [row[1] for row in cursor.fetchall()]
    if "humidity" not in existing_cols:
        try:
            cursor.execute("ALTER TABLE station_readings ADD COLUMN humidity REAL;")
        except Exception:
            pass
    if "source" not in existing_cols:
        try:
            cursor.execute("ALTER TABLE station_readings ADD COLUMN source TEXT DEFAULT 'direct';")
        except Exception:
            pass
    if "spot_id" not in existing_cols:
        try:
            cursor.execute("ALTER TABLE station_readings ADD COLUMN spot_id TEXT;")
        except Exception:
            pass

    # Water level history table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS water_level_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL UNIQUE,
            level_cm INTEGER NOT NULL,
            level_m REAL NOT NULL,
            delta_24h_cm INTEGER,
            source TEXT DEFAULT 'Канал имени Москвы (AllRivers)',
            created_at INTEGER DEFAULT (strftime('%s', 'now'))
        );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_water_level_date ON water_level_history(date DESC);")

    # Forecast snapshots
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS forecast_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spot_id TEXT NOT NULL,
            fetch_time INTEGER NOT NULL,
            target_time TEXT NOT NULL,
            model TEXT NOT NULL,
            wind_speed REAL NOT NULL,
            wind_gust REAL,
            wind_dir REAL NOT NULL,
            temperature REAL,
            UNIQUE(spot_id, fetch_time, target_time, model)
        );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_forecast ON forecast_snapshots(spot_id, target_time);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_lookup ON forecast_snapshots(spot_id, fetch_time DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_target ON forecast_snapshots(spot_id, target_time);")

    # Model accuracy tracking
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS model_accuracy (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spot_id TEXT NOT NULL,
            date TEXT NOT NULL,
            model TEXT NOT NULL,
            mae_speed REAL,
            rmse_speed REAL,
            samples_count INTEGER,
            created_at INTEGER DEFAULT (strftime('%s', 'now')),
            UNIQUE(spot_id, date, model)
        );
    """)

    # Alert deduplication log
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS alert_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spot_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            sent_at INTEGER NOT NULL,
            key TEXT NOT NULL,
            UNIQUE(spot_id, kind, key)
        );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_alert_log ON alert_log(spot_id, kind, sent_at DESC);")

    conn.commit()
    conn.close()

from config import DB_PATH, get_spot_by_id, load_spots
import logging

logger = logging.getLogger("db")

def save_station_readings_batch(station_id: str, readings: List[Dict[str, Any]], spot_id: Optional[str] = None, source: Optional[str] = None) -> int:
    """Insert batch of station readings, ignoring duplicates."""
    if not readings:
        return 0
    if not spot_id:
        spots = load_spots()
        for s in spots:
            if s.get("station_id") == station_id:
                spot_id = s["id"]
                break
    if not spot_id:
        spot_id = station_id

    conn = get_connection()
    cursor = conn.cursor()
    inserted = 0
    for r in readings:
        try:
            w_avg = float(r["wind_avg"])
            w_max = float(r["wind_max"])
            w_min = float(r["wind_min"]) if r.get("wind_min") is not None else None

            # Physical sanity checks: inland water cannot have impossible values
            if w_avg < 0.0 or w_avg > 25.0:
                logger.warning(f"Rejecting abnormal reading for {station_id}: wind_avg={w_avg} (out of 0-25 m/s range)")
                continue
            if w_max < 0.0 or w_max > 35.0:
                logger.warning(f"Rejecting abnormal reading for {station_id}: wind_max={w_max} (out of 0-35 m/s range)")
                continue
            if w_avg > (w_max + 0.1):
                logger.warning(f"Rejecting impossible reading for {station_id}: wind_avg={w_avg} > wind_max={w_max}")
                continue
            if w_min is not None and w_avg < (w_min - 0.2):
                logger.warning(f"Rejecting impossible reading for {station_id}: wind_avg={w_avg} < wind_min={w_min}")
                continue

            rec_source = r.get("source") or source or "direct"
            cursor.execute("""
                INSERT OR IGNORE INTO station_readings 
                (spot_id, station_id, timestamp, wind_min, wind_avg, wind_max, wind_dir, temperature, humidity, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                spot_id,
                station_id,
                int(r["timestamp"]),
                w_min,
                w_avg,
                w_max,
                float(r["wind_dir"]),
                float(r["temperature"]) if r.get("temperature") is not None else None,
                float(r["humidity"]) if r.get("humidity") is not None else None,
                rec_source
            ))
            if cursor.rowcount > 0:
                inserted += 1
        except Exception as e:
            logger.error(f"Error inserting station reading: {e}")
            continue
    conn.commit()
    conn.close()
    return inserted

def get_latest_station_reading(spot_id: str) -> Optional[Dict[str, Any]]:
    spot = get_spot_by_id(spot_id)
    if not spot:
        return None
    station_id = spot.get("station_id")
    if not station_id:
        return None
        
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM station_readings 
        WHERE station_id = ? 
        ORDER BY timestamp DESC LIMIT 1
    """, (station_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        res = dict(row)
        now_ts = int(time.time())
        age_seconds = max(0, now_ts - res["timestamp"])
        res["age_seconds"] = age_seconds
        res["stale_minutes"] = age_seconds // 60
        res["is_stale"] = age_seconds > 1800  # Stale if older than 30 minutes
        return res
    return None

def get_station_history(spot_id: str, hours: int = 24) -> List[Dict[str, Any]]:
    spot = get_spot_by_id(spot_id)
    if not spot:
        return []
    station_id = spot.get("station_id")
    if not station_id:
        return []

    cutoff_ts = int(time.time()) - (hours * 3600)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM station_readings 
        WHERE station_id = ? AND timestamp >= ?
        ORDER BY timestamp ASC
    """, (station_id, cutoff_ts))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def get_max_station_timestamp(station_id: str) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(timestamp) FROM station_readings WHERE station_id = ?", (station_id,))
    res = cursor.fetchone()
    conn.close()
    if res and res[0]:
        return int(res[0])
    return 0

def save_forecasts(spot_id: str, fetch_time: int, forecasts: List[Dict[str, Any]]):
    conn = get_connection()
    cursor = conn.cursor()
    # Retain at most 12 hours of snapshot history per spot to keep DB compact and fast
    cutoff = fetch_time - 43200
    cursor.execute("DELETE FROM forecast_snapshots WHERE spot_id = ? AND fetch_time < ?", (spot_id, cutoff))

    for f in forecasts:
        cursor.execute("""
            INSERT OR REPLACE INTO forecast_snapshots
            (spot_id, fetch_time, target_time, model, wind_speed, wind_gust, wind_dir, temperature)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            spot_id,
            fetch_time,
            f["target_time"],
            f["model"],
            f["wind_speed"],
            f.get("wind_gust"),
            f["wind_dir"],
            f.get("temperature")
        ))
    conn.commit()
    conn.close()

def purge_old_data(days_forecast: int = 1, days_readings: int = 60) -> tuple:
    """Periodic maintenance: removes stale forecast snapshots and very old readings."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        now_ts = int(time.time())
        f_cutoff = now_ts - (days_forecast * 86400)
        r_cutoff = now_ts - (days_readings * 86400)
        cursor.execute("DELETE FROM forecast_snapshots WHERE fetch_time < ?", (f_cutoff,))
        del_f = cursor.rowcount
        cursor.execute("DELETE FROM station_readings WHERE timestamp < ?", (r_cutoff,))
        del_r = cursor.rowcount
        conn.commit()
        conn.close()
        logger.info(f"Database maintenance: purged {del_f} forecast snapshots and {del_r} old station readings.")
        return del_f, del_r
    except Exception as e:
        logger.error(f"Database purge error: {e}")
        return 0, 0

def get_latest_forecast_snapshots(spot_id: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(fetch_time) FROM forecast_snapshots WHERE spot_id = ?", (spot_id,))
    row = cursor.fetchone()
    if not row or not row[0]:
        conn.close()
        return []
    latest_fetch = row[0]
    cursor.execute("""
        SELECT * FROM forecast_snapshots 
        WHERE spot_id = ? AND fetch_time = ?
        ORDER BY target_time ASC, model ASC
    """, (spot_id, latest_fetch))
    results = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return results

def save_water_level(date_str: str, level_cm: int, level_m: float, delta_24h_cm: Optional[int], source: str = "Канал имени Москвы (AllRivers)") -> bool:
    """Save or update daily water level measurement."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO water_level_history (date, level_cm, level_m, delta_24h_cm, source)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                level_cm=excluded.level_cm,
                level_m=excluded.level_m,
                delta_24h_cm=excluded.delta_24h_cm,
                source=excluded.source
        """, (date_str, level_cm, level_m, delta_24h_cm, source))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Error saving water level: {e}")
        return False

def get_latest_water_level() -> Optional[Dict[str, Any]]:
    """Get the most recent recorded water level."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM water_level_history ORDER BY date DESC LIMIT 1")
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Error getting latest water level: {e}")
        return None

def get_water_level_history(days: int = 60) -> List[Dict[str, Any]]:
    """Get water level history ordered chronologically."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM water_level_history ORDER BY date DESC LIMIT ?", (days,))
        rows = cursor.fetchall()
        conn.close()
        # Return in ascending order for charting/deltas
        results = [dict(r) for r in rows]
        results.reverse()
        return results
    except Exception as e:
        logger.error(f"Error getting water level history: {e}")
        return []

def get_last_alert_time(spot_id: str, kind: str) -> int:
    """Returns timestamp of latest sent alert of given kind for a spot, or 0."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(sent_at) as max_sent FROM alert_log WHERE spot_id = ? AND kind = ?", (spot_id, kind))
        row = cursor.fetchone()
        conn.close()
        if row and row["max_sent"] is not None:
            return int(row["max_sent"])
    except Exception as e:
        logger.error(f"Error querying last alert time: {e}")
    return 0

def has_alert(spot_id: str, kind: str, key: str) -> bool:
    """Checks whether an alert with given key was already recorded."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM alert_log WHERE spot_id = ? AND kind = ? AND key = ? LIMIT 1", (spot_id, kind, key))
        row = cursor.fetchone()
        conn.close()
        return row is not None
    except Exception as e:
        logger.error(f"Error checking alert existence: {e}")
        return False

def record_alert(spot_id: str, kind: str, key: str, sent_at: Optional[int] = None) -> bool:
    """
    Inserts alert record into alert_log.
    Returns True if successfully inserted (unique), or False if already recorded.
    """
    if sent_at is None:
        sent_at = int(time.time())
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO alert_log (spot_id, kind, sent_at, key)
            VALUES (?, ?, ?, ?)
        """, (spot_id, kind, int(sent_at), str(key)))
        conn.commit()
        inserted = cursor.rowcount > 0
        conn.close()
        return inserted
    except Exception as e:
        logger.error(f"Error recording alert: {e}")
        return False

