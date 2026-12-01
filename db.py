import sqlite3
import time
import datetime
import json
import logging
from contextlib import closing
from typing import List, Dict, Any, Optional
from config import DB_PATH, get_spot_by_id, load_spots, BASE_DIR, msk_from_timestamp, get_ice_media_dir

logger = logging.getLogger("db")

def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn

def init_db():
    with closing(get_connection()) as conn:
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
                wind_dir REAL,
                temperature REAL,
                humidity REAL,
                source TEXT DEFAULT 'direct',
                dir_imputed INTEGER DEFAULT 0,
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
        if "dir_imputed" not in existing_cols:
            try:
                cursor.execute("ALTER TABLE station_readings ADD COLUMN dir_imputed INTEGER DEFAULT 0;")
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
                precipitation REAL DEFAULT 0.0,
                weather_code INTEGER DEFAULT 0,
                UNIQUE(spot_id, fetch_time, target_time, model)
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_forecast ON forecast_snapshots(spot_id, target_time);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_lookup ON forecast_snapshots(spot_id, fetch_time DESC);")
        cursor.execute("DROP INDEX IF EXISTS idx_snapshots_target;")

        # Safe column migration for forecast_snapshots
        cursor.execute("PRAGMA table_info(forecast_snapshots);")
        existing_snap_cols = [row[1] for row in cursor.fetchall()]
        if "precipitation" not in existing_snap_cols:
            try:
                cursor.execute("ALTER TABLE forecast_snapshots ADD COLUMN precipitation REAL DEFAULT 0.0;")
            except Exception:
                pass
        if "weather_code" not in existing_snap_cols:
            try:
                cursor.execute("ALTER TABLE forecast_snapshots ADD COLUMN weather_code INTEGER DEFAULT 0;")
            except Exception:
                pass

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

        # Subscriptions table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                peer_id INTEGER NOT NULL,
                spot_id TEXT NOT NULL,
                threshold REAL NOT NULL DEFAULT 6.8,
                created_at INTEGER DEFAULT (strftime('%s', 'now')),
                UNIQUE(peer_id, spot_id)
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_peer ON subscriptions(peer_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_spot ON subscriptions(spot_id);")

        # Forecast verification tracking table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS forecast_verif (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spot_id TEXT NOT NULL,
                model TEXT NOT NULL,
                issued_at INTEGER NOT NULL,
                target_time TEXT NOT NULL,
                lead_h INTEGER NOT NULL,
                wind_speed REAL NOT NULL,
                wind_gust REAL,
                wind_dir REAL NOT NULL,
                created_at INTEGER DEFAULT (strftime('%s', 'now')),
                UNIQUE(spot_id, model, issued_at, target_time)
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_verif_lookup ON forecast_verif(spot_id, target_time);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_verif_issued ON forecast_verif(issued_at);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_verif_spot_issued_target ON forecast_verif(spot_id, issued_at, target_time);")

        # Ice & water temperature inputs, human reports, and cached states
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ice_inputs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spot_id TEXT NOT NULL,
                model TEXT NOT NULL,
                time TEXT NOT NULL,
                t_air REAL,
                wind REAL,
                cloud REAL,
                sw REAL,
                snowfall_cm REAL,
                rain_mm REAL,
                UNIQUE(spot_id, model, time)
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ice_inputs_lookup ON ice_inputs(spot_id, model, time);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ice_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spot_id TEXT NOT NULL,
                peer_id INTEGER NOT NULL,
                author_name TEXT,
                reported_at INTEGER NOT NULL,
                kind TEXT NOT NULL,
                value REAL,
                value2 REAL,
                value3 REAL,
                photo_url TEXT
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ice_reports_spot ON ice_reports(spot_id, reported_at DESC);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ice_state (
                spot_id TEXT NOT NULL,
                model TEXT NOT NULL,
                computed_at INTEGER NOT NULL,
                json TEXT NOT NULL,
                PRIMARY KEY(spot_id, model)
            );
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ice_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                peer_id INTEGER NOT NULL,
                spot_id TEXT NOT NULL,
                event_type TEXT NOT NULL DEFAULT 'all',
                created_at INTEGER DEFAULT (strftime('%s', 'now')),
                UNIQUE(peer_id, spot_id, event_type)
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ice_sub_spot ON ice_subscriptions(spot_id, event_type);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                peer_id INTEGER PRIMARY KEY,
                default_spot_id TEXT,
                default_weight_kg REAL,
                updated_at INTEGER DEFAULT (strftime('%s', 'now'))
            );
        """)

        # One-time migration from subscribed_chats.json if table is empty
        cursor.execute("SELECT COUNT(*) as cnt FROM subscriptions;")
        row = cursor.fetchone()
        if row and row[0] == 0:
            json_file = BASE_DIR / "subscribed_chats.json"
            if json_file.exists():
                try:
                    with open(json_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, list):
                        for pid in data:
                            cursor.execute("INSERT OR IGNORE INTO subscriptions (peer_id, spot_id, threshold) VALUES (?, ?, ?)", (int(pid), "polyana", 6.8))
                    elif isinstance(data, dict):
                        for pid_str, uentry in data.items():
                            try:
                                pid = int(pid_str)
                            except ValueError:
                                continue
                            user_subs = uentry.get("subscriptions", []) if isinstance(uentry, dict) else []
                            if not user_subs:
                                cursor.execute("INSERT OR IGNORE INTO subscriptions (peer_id, spot_id, threshold) VALUES (?, ?, ?)", (pid, "polyana", 6.8))
                            for us in user_subs:
                                s_id = us.get("spot_id", "polyana")
                                th = float(us.get("threshold", 6.8))
                                cursor.execute("INSERT OR IGNORE INTO subscriptions (peer_id, spot_id, threshold) VALUES (?, ?, ?)", (pid, s_id, th))
                except Exception as e:
                    logger.error(f"Error migrating subscribed_chats.json to DB: {e}")

        conn.commit()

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

    with closing(get_connection()) as conn:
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
                dir_imp = int(r.get("dir_imputed", 0))
                if r.get("wind_dir") is None and dir_imp == 0:
                    dir_imp = 2
                w_dir_val = float(r["wind_dir"]) if r.get("wind_dir") is not None else 0.0

                cursor.execute("""
                    INSERT OR IGNORE INTO station_readings 
                    (spot_id, station_id, timestamp, wind_min, wind_avg, wind_max, wind_dir, temperature, humidity, source, dir_imputed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    spot_id,
                    station_id,
                    int(r["timestamp"]),
                    w_min,
                    w_avg,
                    w_max,
                    w_dir_val,
                    float(r["temperature"]) if r.get("temperature") is not None else None,
                    float(r["humidity"]) if r.get("humidity") is not None else None,
                    rec_source,
                    dir_imp
                ))
                if cursor.rowcount > 0:
                    inserted += 1
            except Exception as e:
                logger.error(f"Error inserting station reading: {e}")
                continue
        conn.commit()
        return inserted

def get_latest_station_reading(spot_id: str) -> Optional[Dict[str, Any]]:
    spot = get_spot_by_id(spot_id)
    if not spot:
        return None
    station_id = spot.get("station_id")
    if not station_id:
        return None

    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM station_readings 
            WHERE station_id = ? 
            ORDER BY timestamp DESC LIMIT 1
        """, (station_id,))
        row = cursor.fetchone()
    if row:
        res = dict(row)
        now_ts = int(time.time())
        age_seconds = max(0, now_ts - res["timestamp"])
        res["age_seconds"] = age_seconds
        res["stale_minutes"] = age_seconds // 60
        res["is_stale"] = age_seconds > 1800  # Stale if older than 30 minutes
        if res.get("dir_imputed") == 2:
            res["wind_dir"] = None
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
    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM station_readings 
            WHERE station_id = ? AND timestamp >= ?
            ORDER BY timestamp ASC
        """, (station_id, cutoff_ts))
        rows = []
        for r in cursor.fetchall():
            item = dict(r)
            if item.get("dir_imputed") == 2:
                item["wind_dir"] = None
            rows.append(item)
        return rows

def get_max_station_timestamp(station_id: str) -> int:
    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(timestamp) FROM station_readings WHERE station_id = ?", (station_id,))
        res = cursor.fetchone()
        if res and res[0]:
            return int(res[0])
    return 0

def get_latest_forecast_fetch_time() -> int:
    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(fetch_time) FROM forecast_snapshots")
        res = cursor.fetchone()
        if res and res[0]:
            return int(res[0])
    return 0

def save_forecasts(spot_id: str, fetch_time: int, forecasts: List[Dict[str, Any]]):
    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        for f in forecasts:
            cursor.execute("""
                INSERT OR REPLACE INTO forecast_snapshots
                (spot_id, fetch_time, target_time, model, wind_speed, wind_gust, wind_dir, temperature, precipitation, weather_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                spot_id,
                fetch_time,
                f["target_time"],
                f["model"],
                f["wind_speed"],
                f.get("wind_gust"),
                f["wind_dir"],
                f.get("temperature"),
                f.get("precipitation", 0.0),
                f.get("weather_code", 0)
            ))
        # Retain latest successful forecast snapshot fetch per spot for fallback
        cursor.execute("DELETE FROM forecast_snapshots WHERE spot_id = ? AND fetch_time < ?", (spot_id, fetch_time))
        conn.commit()

def save_forecast_verification(spot_id: str, issued_at: int, rows: List[Dict[str, Any]], force: bool = False):
    """
    Saves forecast rows into forecast_verif for verification at synoptic hours (00/06/12/18 MSK)
    with lead times 0 < lead_h <= 48. Rounds issued_at down to the start of the hour.
    """
    issued_at = int(issued_at) - (int(issued_at) % 3600)
    msk_dt = msk_from_timestamp(issued_at)
    if not force and msk_dt.hour not in (0, 6, 12, 18):
        return

    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        for r in rows:
            try:
                t_target = r["target_time"]
                target_dt = datetime.datetime.fromisoformat(t_target)
                lead_h = int(round((target_dt - msk_dt).total_seconds() / 3600.0))
                if not (0 < lead_h <= 48):
                    continue
                cursor.execute("""
                    INSERT OR IGNORE INTO forecast_verif
                    (spot_id, model, issued_at, target_time, lead_h, wind_speed, wind_gust, wind_dir)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    spot_id,
                    r["model"],
                    issued_at,
                    t_target,
                    lead_h,
                    float(r["wind_speed"]),
                    float(r["wind_gust"]) if r.get("wind_gust") is not None else None,
                    float(r["wind_dir"])
                ))
            except Exception:
                continue
        conn.commit()

def purge_old_data(
    days_forecast: int = 1,
    days_readings: int = 60,
    days_verif: int = 30,
    days_ice_inputs: int = 150,
    days_alerts: int = 60,
) -> tuple:
    """Periodic maintenance: removes stale forecast snapshots, old verif runs (>30d), old readings, old ice_inputs & alert_log."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            now_ts = int(time.time())
            f_cutoff = now_ts - (days_forecast * 86400)
            r_cutoff = now_ts - (days_readings * 86400)
            v_cutoff = now_ts - (days_verif * 86400)
            a_cutoff = now_ts - (days_alerts * 86400)
            ice_cutoff_str = msk_from_timestamp(now_ts - (days_ice_inputs * 86400)).strftime("%Y-%m-%dT%H:00")
            cursor.execute("""
                DELETE FROM forecast_snapshots
                WHERE fetch_time < ? AND id NOT IN (
                    SELECT fs1.id FROM forecast_snapshots fs1
                    WHERE fs1.fetch_time = (
                        SELECT MAX(fs2.fetch_time) FROM forecast_snapshots fs2 WHERE fs2.spot_id = fs1.spot_id
                    )
                )
            """, (f_cutoff,))
            del_f = cursor.rowcount
            cursor.execute("DELETE FROM station_readings WHERE timestamp < ?", (r_cutoff,))
            del_r = cursor.rowcount
            cursor.execute("DELETE FROM forecast_verif WHERE issued_at < ?", (v_cutoff,))
            del_v = cursor.rowcount
            cursor.execute("DELETE FROM ice_inputs WHERE time < ?", (ice_cutoff_str,))
            del_i = cursor.rowcount
            cursor.execute("DELETE FROM alert_log WHERE sent_at < ?", (a_cutoff,))
            del_a = cursor.rowcount
            conn.commit()
            logger.info(
                f"Database maintenance: purged {del_f} forecast snapshots, {del_v} verif rows, "
                f"{del_r} old station readings, {del_i} ice_inputs, {del_a} alert_log."
            )
            return del_f, del_r
    except Exception as e:
        logger.error(f"Database purge error: {e}")
        return 0, 0

def get_latest_forecast_snapshots(spot_id: str) -> List[Dict[str, Any]]:
    with closing(get_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(fetch_time) FROM forecast_snapshots WHERE spot_id = ?", (spot_id,))
        row = cursor.fetchone()
        if not row or not row[0]:
            return []
        latest_fetch = row[0]
        cursor.execute("""
            SELECT * FROM forecast_snapshots 
            WHERE spot_id = ? AND fetch_time = ?
            ORDER BY target_time ASC, model ASC
        """, (spot_id, latest_fetch))
        return [dict(r) for r in cursor.fetchall()]

def save_water_level(date_str: str, level_cm: int, level_m: float, delta_24h_cm: Optional[int], source: str = "Канал имени Москвы (AllRivers)") -> bool:
    """Save or update daily water level measurement."""
    try:
        with closing(get_connection()) as conn:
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
            return True
    except Exception as e:
        logger.error(f"Error saving water level: {e}")
        return False

def get_latest_water_level() -> Optional[Dict[str, Any]]:
    """Get the most recent recorded water level."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM water_level_history ORDER BY date DESC LIMIT 1")
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"Error getting latest water level: {e}")
        return None

def get_water_level_history(days: int = 60) -> List[Dict[str, Any]]:
    """Get water level history ordered chronologically."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM water_level_history ORDER BY date DESC LIMIT ?", (days,))
            rows = cursor.fetchall()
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
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT MAX(sent_at) as max_sent FROM alert_log WHERE spot_id = ? AND kind = ?", (spot_id, kind))
            row = cursor.fetchone()
            if row and row["max_sent"] is not None:
                return int(row["max_sent"])
    except Exception as e:
        logger.error(f"Error querying last alert time: {e}")
    return 0

def has_alert(spot_id: str, kind: str, key: str) -> bool:
    """Checks whether an alert with given key was already recorded."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM alert_log WHERE spot_id = ? AND kind = ? AND key = ? LIMIT 1", (spot_id, kind, key))
            row = cursor.fetchone()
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
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR IGNORE INTO alert_log (spot_id, kind, sent_at, key)
                VALUES (?, ?, ?, ?)
            """, (spot_id, kind, int(sent_at), str(key)))
            conn.commit()
            return cursor.rowcount > 0
    except Exception as e:
        logger.error(f"Error recording alert: {e}")
        return False

# --- Subscriptions management ---

def get_user_subscriptions(peer_id: int) -> List[Dict[str, Any]]:
    """Returns list of active subscriptions for peer_id."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT spot_id, threshold FROM subscriptions WHERE peer_id = ? ORDER BY id ASC", (peer_id,))
            rows = cursor.fetchall()
            return [{"spot_id": r["spot_id"], "threshold": float(r["threshold"])} for r in rows]
    except Exception as e:
        logger.error(f"Error querying user subscriptions: {e}")
        return []

def add_user_subscription(peer_id: int, spot_id: str, threshold: float = 6.8):
    """Adds or updates a subscription for a given peer_id and spot_id."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO subscriptions (peer_id, spot_id, threshold)
                VALUES (?, ?, ?)
                ON CONFLICT(peer_id, spot_id) DO UPDATE SET threshold=excluded.threshold
            """, (peer_id, spot_id, round(float(threshold), 1)))
            conn.commit()
    except Exception as e:
        logger.error(f"Error adding user subscription: {e}")

def remove_user_subscription(peer_id: int, spot_id: Optional[str] = None):
    """Removes subscription(s) for a peer_id."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            if spot_id is None:
                cursor.execute("DELETE FROM subscriptions WHERE peer_id = ?", (peer_id,))
            else:
                cursor.execute("DELETE FROM subscriptions WHERE peer_id = ? AND spot_id = ?", (peer_id, spot_id))
            conn.commit()
    except Exception as e:
        logger.error(f"Error removing user subscription: {e}")

def load_all_subscriptions() -> Dict[str, Any]:
    """Loads all subscriptions formatted as a nested dict matching legacy JSON shape."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT peer_id, spot_id, threshold FROM subscriptions ORDER BY id ASC")
            rows = cursor.fetchall()
            data = {}
            for r in rows:
                pid = str(r["peer_id"])
                if pid not in data:
                    data[pid] = {"subscriptions": []}
                data[pid]["subscriptions"].append({
                    "spot_id": r["spot_id"],
                    "threshold": float(r["threshold"])
                })
            return data
    except Exception as e:
        logger.error(f"Error loading all subscriptions: {e}")
        return {}

def save_all_subscriptions(data: Dict[str, Any]):
    """Batch updates all subscriptions in database from a dictionary."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM subscriptions")
            for pid_str, uentry in data.items():
                try:
                    pid = int(pid_str)
                except ValueError:
                    continue
                for us in uentry.get("subscriptions", []):
                    cursor.execute("""
                        INSERT OR IGNORE INTO subscriptions (peer_id, spot_id, threshold)
                        VALUES (?, ?, ?)
                    """, (pid, us.get("spot_id", "polyana"), round(float(us.get("threshold", 6.8)), 1)))
            conn.commit()
    except Exception as e:
        logger.error(f"Error saving all subscriptions to DB: {e}")

def get_subscribed_chats() -> List[int]:
    """Returns unique list of peer IDs with active subscriptions."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT peer_id FROM subscriptions")
            rows = cursor.fetchall()
            return [int(r["peer_id"]) for r in rows]
    except Exception as e:
        logger.error(f"Error querying subscribed chats: {e}")
        return []

def get_user_settings(peer_id: int) -> Dict[str, Any]:
    """Returns personal settings (default_spot_id, default_weight_kg) for a peer_id."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT peer_id, default_spot_id, default_weight_kg FROM user_settings WHERE peer_id = ?",
                (int(peer_id),),
            )
            row = cursor.fetchone()
            return dict(row) if row else {}
    except Exception as e:
        logger.error(f"Error getting user_settings for {peer_id}: {e}")
        return {}

def upsert_user_settings(
    peer_id: int,
    default_spot_id: Optional[str] = None,
    default_weight_kg: Optional[float] = None,
) -> bool:
    """Creates or updates personal user settings, preserving unspecified fields."""
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            now_ts = int(time.time())
            cursor.execute("""
                INSERT INTO user_settings (peer_id, default_spot_id, default_weight_kg, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(peer_id) DO UPDATE SET
                    default_spot_id = COALESCE(excluded.default_spot_id, user_settings.default_spot_id),
                    default_weight_kg = COALESCE(excluded.default_weight_kg, user_settings.default_weight_kg),
                    updated_at = excluded.updated_at
            """, (
                int(peer_id),
                default_spot_id,
                round(float(default_weight_kg), 1) if default_weight_kg is not None else None,
                now_ts,
            ))
            conn.commit()
            return True
    except Exception as e:
        logger.error(f"Error saving user_settings for {peer_id}: {e}")
        return False

# --- Ice & Water Monitoring DB Helpers ---

def save_ice_inputs(spot_id: str, model: str, rows: List[Dict[str, Any]]) -> int:
    """Upserts hourly weather inputs for ice model, overwriting past hours with fresh data."""
    if not rows:
        return 0
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            params = [
                (
                    spot_id,
                    model,
                    str(r["time"]),
                    float(r["t_air"]) if r.get("t_air") is not None else None,
                    float(r["wind"]) if r.get("wind") is not None else None,
                    float(r["cloud"]) if r.get("cloud") is not None else None,
                    float(r["sw"]) if r.get("sw") is not None else None,
                    float(r["snowfall_cm"]) if r.get("snowfall_cm") is not None else 0.0,
                    float(r["rain_mm"]) if r.get("rain_mm") is not None else 0.0,
                )
                for r in rows
            ]
            cursor.executemany("""
                INSERT INTO ice_inputs (spot_id, model, time, t_air, wind, cloud, sw, snowfall_cm, rain_mm)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(spot_id, model, time) DO UPDATE SET
                    t_air = excluded.t_air,
                    wind = excluded.wind,
                    cloud = excluded.cloud,
                    sw = excluded.sw,
                    snowfall_cm = excluded.snowfall_cm,
                    rain_mm = excluded.rain_mm
            """, params)
            conn.commit()
            return len(params)
    except Exception as e:
        logger.error(f"Error saving ice_inputs for {spot_id}/{model}: {e}")
        return 0

def get_ice_inputs(spot_id: str, model: str, start_time: Optional[str] = None) -> List[Dict[str, Any]]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            if start_time:
                cursor.execute("""
                    SELECT time, t_air, wind, cloud, sw, snowfall_cm, rain_mm
                    FROM ice_inputs
                    WHERE spot_id = ? AND model = ? AND time >= ?
                    ORDER BY time ASC
                """, (spot_id, model, start_time))
            else:
                cursor.execute("""
                    SELECT time, t_air, wind, cloud, sw, snowfall_cm, rain_mm
                    FROM ice_inputs
                    WHERE spot_id = ? AND model = ?
                    ORDER BY time ASC
                """, (spot_id, model))
            return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error getting ice_inputs for {spot_id}/{model}: {e}")
        return []

def get_ice_inputs_min_time(spot_id: str) -> Optional[str]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT MIN(time) FROM ice_inputs WHERE spot_id = ?",
                (spot_id,),
            )
            row = cursor.fetchone()
            return str(row[0]) if row and row[0] else None
    except Exception as e:
        logger.error(f"Error getting min ice_inputs time for {spot_id}: {e}")
        return None

def save_ice_report(
    spot_id: str,
    peer_id: int,
    author_name: Optional[str],
    reported_at: int,
    kind: str,
    value: Optional[float] = None,
    value2: Optional[float] = None,
    value3: Optional[float] = None,
    photo_url: Optional[str] = None,
) -> Optional[int]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO ice_reports (spot_id, peer_id, author_name, reported_at, kind, value, value2, value3, photo_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (spot_id, int(peer_id), author_name, int(reported_at), kind, value, value2, value3, photo_url))
            conn.commit()
            return cursor.lastrowid
    except Exception as e:
        logger.error(f"Error saving ice_report for {spot_id}: {e}")
        return None

def update_ice_report_photo_url(report_id: int, photo_url: Optional[str]) -> bool:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE ice_reports SET photo_url = ? WHERE id = ?",
                (photo_url, int(report_id)),
            )
            conn.commit()
            return cursor.rowcount > 0
    except Exception as e:
        logger.error(f"Error updating photo_url for ice_report {report_id}: {e}")
        return False

def get_ice_reports(spot_id: str, limit: int = 20, since_ts: Optional[int] = None) -> List[Dict[str, Any]]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            if since_ts is not None:
                cursor.execute("""
                    SELECT * FROM ice_reports
                    WHERE spot_id = ? AND reported_at >= ?
                    ORDER BY reported_at DESC, id DESC LIMIT ?
                """, (spot_id, int(since_ts), int(limit)))
            else:
                cursor.execute("""
                    SELECT * FROM ice_reports
                    WHERE spot_id = ?
                    ORDER BY reported_at DESC, id DESC LIMIT ?
                """, (spot_id, int(limit)))
            return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error getting ice_reports for {spot_id}: {e}")
        return []

def get_ice_report_by_id(report_id: int) -> Optional[Dict[str, Any]]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM ice_reports WHERE id = ?", (int(report_id),))
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"Error fetching ice_report {report_id}: {e}")
        return None

def delete_ice_report(report_id: int) -> Optional[Dict[str, Any]]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM ice_reports WHERE id = ?", (int(report_id),))
            row = cursor.fetchone()
            if not row:
                return None
            deleted = dict(row)
            cursor.execute("DELETE FROM ice_reports WHERE id = ?", (int(report_id),))
            conn.commit()
            try:
                local_photo = get_ice_media_dir() / f"{int(report_id)}.jpg"
                if local_photo.is_file():
                    local_photo.unlink()
            except OSError:
                pass
            return deleted
    except Exception as e:
        logger.error(f"Error deleting ice_report {report_id}: {e}")
        return None

def get_last_user_ice_report_time(peer_id: int, spot_id: str) -> int:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT MAX(reported_at) FROM ice_reports WHERE peer_id = ? AND spot_id = ?",
                (int(peer_id), spot_id)
            )
            row = cursor.fetchone()
            if row and row[0]:
                return int(row[0])
    except Exception as e:
        logger.error(f"Error checking user ice report rate limit: {e}")
    return 0

def save_ice_state(spot_id: str, model: str, computed_at: int, state_payload: Dict[str, Any]):
    try:
        payload_json = json.dumps(state_payload, ensure_ascii=False)
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO ice_state (spot_id, model, computed_at, json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(spot_id, model) DO UPDATE SET
                    computed_at = excluded.computed_at,
                    json = excluded.json
            """, (spot_id, model, int(computed_at), payload_json))
            conn.commit()
    except Exception as e:
        logger.error(f"Error saving ice_state for {spot_id}/{model}: {e}")

def get_ice_state(spot_id: str) -> Dict[str, Dict[str, Any]]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT model, computed_at, json FROM ice_state WHERE spot_id = ?", (spot_id,))
            rows = cursor.fetchall()
        res = {}
        for r in rows:
            try:
                res[r["model"]] = {
                    "computed_at": int(r["computed_at"]),
                    "data": json.loads(r["json"])
                }
            except Exception:
                continue
        return res
    except Exception as e:
        logger.error(f"Error loading ice_state for {spot_id}: {e}")
        return {}

def get_station_temp_bias(spot_id: str, days: int = 7) -> Optional[Dict[str, Any]]:
    """
    Compares model t_air (from ice_inputs) against physical station air temperature
    for informational bias display (without mixing into physics model).
    """
    spot = get_spot_by_id(spot_id)
    if not spot or not spot.get("station_id"):
        return None
    station_id = spot["station_id"]
    cutoff_ts = int(time.time()) - (days * 86400)
    now_str = msk_from_timestamp(int(time.time())).strftime("%Y-%m-%dT%H:00")
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    strftime('%Y-%m-%dT%H:00', datetime(timestamp, 'unixepoch', '+3 hours')) as hour_str,
                    AVG(temperature) as actual_temp
                FROM station_readings
                WHERE station_id = ? AND timestamp >= ? AND temperature IS NOT NULL
                GROUP BY hour_str
            """, (station_id, cutoff_ts))
            actual = {r["hour_str"]: float(r["actual_temp"]) for r in cursor.fetchall() if r["actual_temp"] is not None}
            if len(actual) < 6:
                return None

            cursor.execute("""
                SELECT model, time, t_air
                FROM ice_inputs
                WHERE spot_id = ? AND time <= ? AND t_air IS NOT NULL
            """, (spot_id, now_str))
            by_model: Dict[str, List[float]] = {}
            for r in cursor.fetchall():
                t_val = r["time"]
                if t_val in actual:
                    by_model.setdefault(r["model"], []).append(float(r["t_air"]) - actual[t_val])
            if not by_model:
                return None
            model_biases = {m: round(sum(vals) / len(vals), 2) for m, vals in by_model.items() if vals}
            if not model_biases:
                return None
            mean_bias = round(sum(model_biases.values()) / len(model_biases), 2)
            return {
                "station_id": station_id,
                "days": days,
                "hours_matched": len(actual),
                "mean_bias_c": mean_bias,
                "by_model": model_biases,
            }
    except Exception as e:
        logger.error(f"Error computing station temperature bias for {spot_id}: {e}")
        return None


def add_ice_subscription(peer_id: int, spot_id: str, event_type: str = "all"):
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR IGNORE INTO ice_subscriptions (peer_id, spot_id, event_type)
                VALUES (?, ?, ?)
            """, (int(peer_id), spot_id, event_type))
            conn.commit()
    except Exception as e:
        logger.error(f"Error adding ice subscription: {e}")


def remove_ice_subscription(peer_id: int, spot_id: Optional[str] = None, event_type: Optional[str] = None):
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            if spot_id is None:
                cursor.execute("DELETE FROM ice_subscriptions WHERE peer_id = ?", (int(peer_id),))
            elif event_type is None:
                cursor.execute("DELETE FROM ice_subscriptions WHERE peer_id = ? AND spot_id = ?", (int(peer_id), spot_id))
            else:
                cursor.execute(
                    "DELETE FROM ice_subscriptions WHERE peer_id = ? AND spot_id = ? AND event_type = ?",
                    (int(peer_id), spot_id, event_type)
                )
            conn.commit()
    except Exception as e:
        logger.error(f"Error removing ice subscription: {e}")


def get_user_ice_subscriptions(peer_id: int) -> List[Dict[str, Any]]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT spot_id, event_type FROM ice_subscriptions WHERE peer_id = ? ORDER BY id ASC",
                (int(peer_id),)
            )
            return [{"spot_id": r["spot_id"], "event_type": r["event_type"]} for r in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error getting user ice subscriptions: {e}")
        return []


def get_ice_subscribers_for_event(spot_id: str, event_type: str) -> List[int]:
    try:
        with closing(get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT DISTINCT peer_id FROM ice_subscriptions
                WHERE spot_id = ? AND event_type IN ('all', ?)
            """, (spot_id, event_type))
            return [int(r["peer_id"]) for r in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error getting ice subscribers: {e}")
        return []



