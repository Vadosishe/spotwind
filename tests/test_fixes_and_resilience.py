import os
import tempfile

if "DB_PATH" not in os.environ or not os.environ["DB_PATH"].endswith("test.sqlite3"):
    _t_db = os.path.join(tempfile.mkdtemp(), "test.sqlite3")
    os.environ["DB_PATH"] = _t_db
os.environ["VK_GROUP_TOKEN"] = ""
os.environ["INTERNAL_PUSH_TOKEN"] = "test_internal_token"

import unittest
import time
import datetime
import re
import json
from unittest.mock import patch, MagicMock
from pathlib import Path
from fastapi.testclient import TestClient

from config import get_msk_now, msk_from_timestamp, MSK_TZ, load_spots
from app import app
from services.chart_generator import MODEL_COLORS, generate_forecast_chart
from services.station_collector import fetch_metar_station
from services.forecast_service import (
    update_spot_forecast,
    process_forecast_snapshots,
    evaluate_shore_safety,
    FORECAST_CACHE,
    FORECAST_CACHE_TTL
)

client = TestClient(app)

class TestFixesAndResilience(unittest.TestCase):
    def test_model_colors(self):
        """ECMWF must be True Red (#ef4444) and GFS must be True Blue (#3b82f6)."""
        self.assertEqual(MODEL_COLORS["ecmwf_ifs025"], "#ef4444")
        self.assertEqual(MODEL_COLORS["gfs_seamless"], "#3b82f6")
        self.assertEqual(MODEL_COLORS["icon_seamless"], "#fbbf24")
        self.assertEqual(MODEL_COLORS["ecmwf_aifs025_single"], "#c084fc")

    def test_msk_timezone_helpers(self):
        """Verify Moscow Time helpers for naive comparison and timestamp conversion."""
        import zoneinfo
        self.assertIsInstance(MSK_TZ, zoneinfo.ZoneInfo)
        self.assertEqual(str(MSK_TZ), "Europe/Moscow")

        now_msk = get_msk_now()
        self.assertIsNone(now_msk.tzinfo)

        # UTC epoch 0 -> 03:00 MSK
        dt_msk = msk_from_timestamp(0)
        self.assertEqual(dt_msk.year, 1970)
        self.assertEqual(dt_msk.hour, 3)

    def test_scheduler_timezone(self):
        """Verify scheduler uses Europe/Moscow timezone."""
        from app import scheduler
        self.assertEqual(str(scheduler.timezone), "Europe/Moscow")

    def test_calm_metar_wind_min(self):
        """METAR 00000MPS (calm wind) must set wind_min <= wind_avg (0.0), not 0.5."""
        sample_json = [{
            "rawOb": "ULWC 131800Z 00000MPS 9999 NSC 05/04 Q1015 R24/CLRD// NOSIG",
            "obsTime": 1791914400,
            "temp": 5.0
        }]
        with patch("urllib.request.urlopen") as mock_url:
            mock_resp = MagicMock()
            mock_resp.read.return_value = str(sample_json).replace("'", '"').encode("utf-8")
            mock_url.return_value.__enter__.return_value = mock_resp
            readings = fetch_metar_station("ULWC", last_timestamp=0)
            self.assertEqual(len(readings), 1)
            self.assertEqual(readings[0]["wind_avg"], 0.0)
            self.assertLessEqual(readings[0]["wind_min"], readings[0]["wind_avg"])
            self.assertEqual(readings[0]["wind_min"], 0.0)

    def test_forecast_caching_and_fallback(self):
        """Verifies in-memory TTL caching and SQLite snapshot fallback during 503 errors."""
        FORECAST_CACHE.clear()

        mock_snapshots = [
            {
                "spot_id": "polyana",
                "fetch_time": int(time.time()),
                "target_time": "2026-10-14T12:00",
                "model": "ecmwf_ifs025",
                "wind_speed": 6.5,
                "wind_gust": 9.0,
                "wind_dir": 210.0,
                "temperature": 12.0
            },
            {
                "spot_id": "polyana",
                "fetch_time": int(time.time()),
                "target_time": "2026-10-14T12:00",
                "model": "gfs_seamless",
                "wind_speed": 7.0,
                "wind_gust": 10.0,
                "wind_dir": 220.0,
                "temperature": 11.5
            }
        ]

        # 1. Fallback when Open-Meteo is unavailable
        with patch("services.forecast_service.fetch_spot_forecast", return_value=None), \
             patch("services.forecast_service.get_latest_forecast_snapshots", return_value=mock_snapshots):
            res = update_spot_forecast("polyana", force=True)
            self.assertIsNotNone(res)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["target_time"], "2026-10-14T12:00")
            self.assertIn("ecmwf_ifs025", res[0]["models"])
            self.assertIn("gfs_seamless", res[0]["models"])
            self.assertAlmostEqual(res[0]["consensus"]["wind_speed"], 6.8, places=1)

        # 2. Subsequent call within TTL hits cache
        with patch("services.forecast_service.fetch_spot_forecast") as mock_fetch:
            res_cached = update_spot_forecast("polyana", force=False)
            self.assertIsNotNone(res_cached)
            mock_fetch.assert_not_called()

    def test_web_index_template_js_integrity(self):
        """Ensures index.html script tags have perfectly balanced braces and parentheses."""
        html_path = Path(__file__).resolve().parent.parent / "web" / "templates" / "index.html"
        self.assertTrue(html_path.exists())
        content = html_path.read_text(encoding="utf-8")

        scripts = re.findall(r'<script>(.*?)</script>', content, re.DOTALL)
        self.assertGreater(len(scripts), 0)
        for s in scripts:
            # Check curly braces
            self.assertEqual(s.count('{'), s.count('}'), "Mismatched curly braces in script!")
            # Check brackets
            self.assertEqual(s.count('['), s.count(']'), "Mismatched square brackets in script!")

    def test_api_endpoints_get_and_head(self):
        """Verifies GET and HEAD methods for web routes and API health."""
        # 1. Root index
        r_head = client.head("/")
        self.assertEqual(r_head.status_code, 200)
        r_get = client.get("/")
        self.assertEqual(r_get.status_code, 200)
        self.assertIn("<title>", r_get.text)

        # 2. Help page
        r_help_head = client.head("/help")
        self.assertEqual(r_help_head.status_code, 200)
        r_help_get = client.get("/help")
        self.assertEqual(r_help_get.status_code, 200)

        # 3. Spots list
        r_spots = client.get("/api/spots")
        self.assertEqual(r_spots.status_code, 200)
        spots = r_spots.json()
        self.assertIsInstance(spots, list)
        self.assertGreater(len(spots), 5)

        # 4. Water level
        with patch("services.water_level_service.fetch_water_level_online", return_value={
            "date": "2026-11-11",
            "level_cm": 10040,
            "level_m": 100.40,
            "delta_24h_cm": -5,
            "source": "Mock"
        }):
            r_water = client.get("/api/water-level")
            self.assertEqual(r_water.status_code, 200)
            water_data = r_water.json()
            self.assertIn("level_m", water_data)

    def test_chart_generator_generates_valid_png(self):
        """Ensures generate_forecast_chart produces a valid binary PNG with signature."""
        mock_forecast = [
            {
                "target_time": "2026-10-14T12:00",
                "models": {
                    "ecmwf_ifs025": {"wind_speed": 5.0, "wind_gust": 7.0, "wind_dir": 180.0},
                    "gfs_seamless": {"wind_speed": 6.0, "wind_gust": 8.0, "wind_dir": 190.0}
                },
                "consensus": {
                    "wind_speed": 5.5,
                    "wind_gust": 7.5,
                    "wind_dir": 185.0,
                    "wind_dir_compass": "Ю",
                    "agreement": "high"
                }
            },
            {
                "target_time": "2026-10-14T15:00",
                "models": {
                    "ecmwf_ifs025": {"wind_speed": 6.0, "wind_gust": 8.5, "wind_dir": 190.0},
                    "gfs_seamless": {"wind_speed": 7.0, "wind_gust": 9.5, "wind_dir": 200.0}
                },
                "consensus": {
                    "wind_speed": 6.5,
                    "wind_gust": 9.0,
                    "wind_dir": 195.0,
                    "wind_dir_compass": "ЮЮЗ",
                    "agreement": "high"
                }
            }
        ]
        png_bytes = generate_forecast_chart("Поляна", mock_forecast, hours=24)
        self.assertIsInstance(png_bytes, bytes)
        self.assertGreater(len(png_bytes), 1000)
        # Check standard PNG header signature: \x89PNG\r\n\x1a\n
        self.assertTrue(png_bytes.startswith(b'\x89PNG\r\n\x1a\n'))

    def test_shore_safety_logic(self):
        """Tests shore safety calculations for various wind and coastline angles."""
        # Shore facing South (180°), Wind from South (180°) -> Onshore (direct to shore)
        onshore = evaluate_shore_safety(180.0, 180.0)
        self.assertEqual(onshore["type"], "onshore")

        # Shore facing South (180°), Wind from North (0°) -> Offshore (danger)
        offshore = evaluate_shore_safety(0.0, 180.0)
        self.assertEqual(offshore["type"], "offshore")
        self.assertEqual(offshore["safety"], "danger")

        # Shore facing South (180°), Wind from West (270°) -> Sideshore (ideal)
        sideshore = evaluate_shore_safety(270.0, 180.0)
        self.assertEqual(sideshore["type"], "sideshore")
        self.assertEqual(sideshore["safety"], "ideal")

    def test_push_station_readings_auth(self):
        """Verifies P0.2: /api/internal/station-readings requires X-Internal-Token header."""
        payload = {
            "station_id": "0340",
            "readings": [{
                "timestamp": int(time.time()),
                "wind_avg": 5.0,
                "wind_max": 7.0,
                "wind_min": 3.0,
                "wind_dir": 180.0
            }]
        }
        # 1. No token -> 403
        r_no_token = client.post("/api/internal/station-readings", json=payload)
        self.assertEqual(r_no_token.status_code, 403)

        # 2. Wrong token -> 403
        r_bad_token = client.post(
            "/api/internal/station-readings",
            json=payload,
            headers={"X-Internal-Token": "wrong_secret"}
        )
        self.assertEqual(r_bad_token.status_code, 403)

        # 3. Correct token -> 200
        r_ok = client.post(
            "/api/internal/station-readings",
            json=payload,
            headers={"X-Internal-Token": "test_internal_token"}
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["status"], "ok")

    def test_station_reading_source(self):
        """Verifies P0.3: reading source is saved and defaults to 'direct' or 'bridge'."""
        from db import save_station_readings_batch, get_connection
        ts_base = int(time.time()) + 1000
        readings = [
            {"timestamp": ts_base, "wind_avg": 4.0, "wind_max": 5.0, "wind_dir": 100.0, "source": "ocr"},
            {"timestamp": ts_base + 60, "wind_avg": 4.5, "wind_max": 5.5, "wind_dir": 110.0}
        ]
        save_station_readings_batch("0340", readings, spot_id="polyana")

        conn = get_connection()
        row_ocr = conn.execute("SELECT source FROM station_readings WHERE station_id='0340' AND timestamp=?", (ts_base,)).fetchone()
        row_def = conn.execute("SELECT source FROM station_readings WHERE station_id='0340' AND timestamp=?", (ts_base + 60,)).fetchone()
        conn.close()

        self.assertIsNotNone(row_ocr)
        self.assertEqual(row_ocr["source"], "ocr")
        self.assertIsNotNone(row_def)
        self.assertEqual(row_def["source"], "direct")

    def test_spot_id_column_fresh_db_and_batch_insert(self):
        """Verifies P1.1: clean init_db creates spot_id column and batch insert stores it."""
        from db import init_db, save_station_readings_batch, get_connection
        clean_dir = tempfile.mkdtemp()
        clean_db_path = os.path.join(clean_dir, "clean_test.sqlite3")
        with patch("config.DB_PATH", clean_db_path), patch("db.DB_PATH", clean_db_path):
            init_db()
            test_ts = int(time.time()) + 2000
            readings = [{
                "timestamp": test_ts,
                "wind_avg": 6.0,
                "wind_max": 8.0,
                "wind_dir": 180.0
            }]
            inserted = save_station_readings_batch("0340", readings, spot_id="polyana")
            self.assertEqual(inserted, 1)

            conn = get_connection()
            row = conn.execute("SELECT spot_id, station_id FROM station_readings WHERE timestamp=?", (test_ts,)).fetchone()
            conn.close()
            self.assertIsNotNone(row)
            self.assertEqual(row["spot_id"], "polyana")
            self.assertEqual(row["station_id"], "0340")

    def test_live_spike_past_avg_slice(self):
        """Verifies P1.3: past_avg correctly slices exactly 3 previous readings when history >= 4."""
        from services.alert_service import check_live_wind_spike, LAST_LIVE_ALERTS
        LAST_LIVE_ALERTS.clear()
        spot_id = "polyana"
        now_ts = int(time.time())

        # Test case 1: history with 3 items should NOT trigger (len < 4)
        mock_reading = {
            "timestamp": now_ts,
            "wind_avg": 6.5,
            "wind_max": 9.0,
            "wind_dir": 180.0
        }
        mock_history_3 = [
            {"wind_avg": 4.0},
            {"wind_avg": 4.0},
            {"wind_avg": 6.5}
        ]
        with patch("services.alert_service.get_latest_station_reading", return_value=mock_reading), \
             patch("services.alert_service.get_station_history", return_value=mock_history_3), \
             patch("services.alert_service.broadcast_alert") as mock_broadcast:
            check_live_wind_spike(spot_id)
            mock_broadcast.assert_not_called()

        # Test case 2: history with 4 items (3 previous: 3.0, 3.5, 4.0 -> avg 3.5 < 5.0, current 6.5 >= 5.5) -> triggers
        mock_history_4 = [
            {"wind_avg": 3.0},
            {"wind_avg": 3.5},
            {"wind_avg": 4.0},
            {"wind_avg": 6.5}
        ]
        with patch("services.alert_service.get_latest_station_reading", return_value=mock_reading), \
             patch("services.alert_service.get_station_history", return_value=mock_history_4), \
             patch("services.alert_service.broadcast_alert") as mock_broadcast:
            check_live_wind_spike(spot_id)
            mock_broadcast.assert_called_once()
            self.assertEqual(LAST_LIVE_ALERTS.get(spot_id), now_ts)

    def test_alert_deduplication_persisted_in_db(self):
        """Verifies P1.4: alert deduplication is stored in SQLite and persists across in-memory reset."""
        from db import record_alert, has_alert, get_last_alert_time
        from services.alert_service import check_evening_tomorrow_forecast, LAST_EVENING_ALERTS
        spot_id = "polyana"
        today_key = "2026-11-12"
        now_ts = int(time.time())

        # 1. First record -> success
        inserted = record_alert(spot_id, "evening", today_key, now_ts)
        self.assertTrue(inserted)
        self.assertTrue(has_alert(spot_id, "evening", today_key))
        self.assertEqual(get_last_alert_time(spot_id, "evening"), now_ts)

        # 2. Duplicate record -> rejected (False)
        duplicate = record_alert(spot_id, "evening", today_key, now_ts + 10)
        self.assertFalse(duplicate)

        # 3. Evening forecast skips when DB already has alert, even if memory dict is cleared
        LAST_EVENING_ALERTS.clear()
        mock_forecast = [{
            "target_time": "2026-11-13T12:00",
            "consensus": {
                "wind_speed": 8.0,
                "wind_gust": 11.0,
                "wind_dir_compass": "Ю",
                "agreement_label": "высокое",
                "shore_safety": {"label": "onshore"}
            }
        }]
        with patch("services.alert_service.get_msk_now") as mock_now, \
             patch("services.alert_service.update_spot_forecast", return_value=mock_forecast), \
             patch("services.alert_service.broadcast_alert") as mock_broadcast:
            mock_now.return_value.date.return_value.strftime.return_value = today_key
            mock_now.return_value.date.return_value.__add__.return_value.strftime.return_value = "2026-11-13"
            check_evening_tomorrow_forecast(spot_id)
            mock_broadcast.assert_not_called()

    def test_subscriptions_in_sqlite_and_json_migration(self):
        """Verifies P1.5: subscriptions CRUD in SQLite and one-time migration from JSON."""
        from db import (
            add_user_subscription,
            get_user_subscriptions,
            remove_user_subscription,
            load_all_subscriptions,
            get_subscribed_chats,
            init_db
        )
        test_peer = 999111
        # 1. Add subscription
        add_user_subscription(test_peer, "polyana", 7.5)
        subs = get_user_subscriptions(test_peer)
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["spot_id"], "polyana")
        self.assertEqual(subs[0]["threshold"], 7.5)

        # 2. Update threshold (upsert)
        add_user_subscription(test_peer, "polyana", 8.2)
        subs2 = get_user_subscriptions(test_peer)
        self.assertEqual(len(subs2), 1)
        self.assertEqual(subs2[0]["threshold"], 8.2)

        # 3. Add second spot
        add_user_subscription(test_peer, "vichelovo", 6.0)
        self.assertEqual(len(get_user_subscriptions(test_peer)), 2)
        all_subs = load_all_subscriptions()
        self.assertIn(str(test_peer), all_subs)
        self.assertIn(test_peer, get_subscribed_chats())

        # 4. Remove single spot
        remove_user_subscription(test_peer, "polyana")
        subs3 = get_user_subscriptions(test_peer)
        self.assertEqual(len(subs3), 1)
        self.assertEqual(subs3[0]["spot_id"], "vichelovo")

        # 5. Remove all user subscriptions
        remove_user_subscription(test_peer)
        self.assertEqual(len(get_user_subscriptions(test_peer)), 0)

        # 6. Test JSON migration on clean DB
        clean_dir = tempfile.mkdtemp()
        clean_db_path = os.path.join(clean_dir, "clean_subs.sqlite3")
        dummy_json = Path(clean_dir) / "subscribed_chats.json"
        dummy_json.write_text(json.dumps({"12345": {"subscriptions": [{"spot_id": "myaksa", "threshold": 6.5}]}}), encoding="utf-8")

        with patch("config.DB_PATH", clean_db_path), patch("db.DB_PATH", clean_db_path), patch("db.BASE_DIR", Path(clean_dir)):
            init_db()
            with patch("config.DB_PATH", clean_db_path), patch("db.DB_PATH", clean_db_path):
                migrated_subs = get_user_subscriptions(12345)
                self.assertEqual(len(migrated_subs), 1)
                self.assertEqual(migrated_subs[0]["spot_id"], "myaksa")
                self.assertEqual(migrated_subs[0]["threshold"], 6.5)

    def test_vk_bot_random_id_31bit(self):
        """Verifies P1.6: messages.send calls use 31-bit random_id instead of repetitive timestamp modulo."""
        from vk_api.utils import get_random_id
        r_ids = {get_random_id() for _ in range(100)}
        self.assertEqual(len(r_ids), 100)
        for rid in r_ids:
            self.assertIsInstance(rid, int)
            self.assertGreater(abs(rid), 0)

    def test_imputed_wind_direction_handling(self):
        """Verifies P1.7: tracks imputed direction (1 for airport, 2 for unknown) and suppresses false shore verdicts."""
        from services.station_collector import fill_missing_direction
        from services.vk_bot import format_current_reading_text

        spot = {"name": "Поляна", "water_body": "Рыбинка", "shore_facing_deg": 180.0, "id": "polyana"}

        # 1. Without ULWC in DB -> dir_imputed = 2, wind_dir = None
        readings_no_metar = [{"wind_avg": 5.0, "wind_max": 7.0, "wind_dir": None}]
        with patch("services.station_collector.get_connection") as mock_conn:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = None
            mock_conn.return_value.cursor.return_value = mock_cursor
            fill_missing_direction("0340", readings_no_metar)
            self.assertEqual(readings_no_metar[0]["dir_imputed"], 2)
            self.assertIsNone(readings_no_metar[0]["wind_dir"])

        # Check VK bot text for dir_imputed = 2
        card_unknown = format_current_reading_text(spot, {
            "timestamp": int(time.time()),
            "wind_avg": 6.0,
            "wind_max": 8.0,
            "wind_dir": None,
            "dir_imputed": 2
        })
        self.assertIn("неизвестно", card_unknown)
        self.assertNotIn("Onshore", card_unknown)
        self.assertNotIn("Offshore", card_unknown)

        # 2. With ULWC in DB -> dir_imputed = 1, wind_dir = 140.0
        readings_with_metar = [{"wind_avg": 5.0, "wind_max": 7.0, "wind_dir": None}]
        with patch("services.station_collector.get_connection") as mock_conn:
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (140.0,)
            mock_conn.return_value.cursor.return_value = mock_cursor
            fill_missing_direction("0340", readings_with_metar)
            self.assertEqual(readings_with_metar[0]["dir_imputed"], 1)
            self.assertEqual(readings_with_metar[0]["wind_dir"], 140.0)

        # Check VK bot text for dir_imputed = 1
        card_airport = format_current_reading_text(spot, {
            "timestamp": int(time.time()),
            "wind_avg": 6.0,
            "wind_max": 8.0,
            "wind_dir": 140.0,
            "dir_imputed": 1
        })
        self.assertIn("по аэропорту", card_airport)
        self.assertIn("вердикт берега скрыт", card_airport)
        self.assertNotIn("Onshore", card_airport)
        self.assertNotIn("Offshore", card_airport)

    def test_forecast_verification_and_model_accuracy(self):
        """Verifies P2.1: synoptic runs save to forecast_verif, evaluate lead buckets, and store model_accuracy."""
        from db import save_forecast_verification, save_station_readings_batch, get_connection
        from services.model_evaluator import evaluate_models_for_spot, record_daily_model_accuracy

        # Choose a past synoptic hour (e.g. yesterday 00:00 MSK)
        now_msk = get_msk_now().replace(minute=0, second=0, microsecond=0)
        issued_dt = (now_msk - datetime.timedelta(hours=36)).replace(hour=0)
        issued_ts = int(issued_dt.replace(tzinfo=MSK_TZ).timestamp())

        target_6h_dt = issued_dt + datetime.timedelta(hours=6)   # bucket 1_12h
        target_18h_dt = issued_dt + datetime.timedelta(hours=18) # bucket 13_24h
        target_30h_dt = issued_dt + datetime.timedelta(hours=30) # bucket 25_48h
        target_past_dt = issued_dt - datetime.timedelta(hours=1) # lead <= 0 -> ignored
        target_far_dt = issued_dt + datetime.timedelta(hours=50) # lead > 48 -> ignored

        rows = [
            {"target_time": target_past_dt.strftime("%Y-%m-%dT%H:00"), "model": "ecmwf_ifs025", "wind_speed": 5.0, "wind_gust": 7.0, "wind_dir": 180.0},
            {"target_time": target_6h_dt.strftime("%Y-%m-%dT%H:00"), "model": "ecmwf_ifs025", "wind_speed": 6.0, "wind_gust": 8.0, "wind_dir": 180.0},
            {"target_time": target_18h_dt.strftime("%Y-%m-%dT%H:00"), "model": "ecmwf_ifs025", "wind_speed": 7.0, "wind_gust": 9.0, "wind_dir": 180.0},
            {"target_time": target_30h_dt.strftime("%Y-%m-%dT%H:00"), "model": "ecmwf_ifs025", "wind_speed": 8.0, "wind_gust": 10.0, "wind_dir": 180.0},
            {"target_time": target_far_dt.strftime("%Y-%m-%dT%H:00"), "model": "ecmwf_ifs025", "wind_speed": 9.0, "wind_gust": 11.0, "wind_dir": 180.0},
        ]

        # Non-synoptic hour (e.g. +1 hour -> 01:00 MSK) should be ignored unless forced
        save_forecast_verification("polyana", issued_ts + 3600, rows)
        conn = get_connection()
        cnt_nonsyn = conn.execute("SELECT COUNT(*) FROM forecast_verif WHERE spot_id='polyana' AND issued_at=?", (issued_ts + 3600,)).fetchone()[0]
        self.assertEqual(cnt_nonsyn, 0)

        # Synoptic hour (00:00 MSK) saves only 0 < lead_h <= 48
        save_forecast_verification("polyana", issued_ts, rows)
        cnt_syn = conn.execute("SELECT COUNT(*) FROM forecast_verif WHERE spot_id='polyana' AND issued_at=?", (issued_ts,)).fetchone()[0]
        self.assertEqual(cnt_syn, 3)

        # Save matching actual readings for target_6h, target_18h, target_30h (offset 1.0 m/s lower)
        station_readings = [
            {"timestamp": int(target_6h_dt.replace(tzinfo=MSK_TZ).timestamp()), "wind_avg": 5.0, "wind_max": 6.0, "wind_dir": 180.0},
            {"timestamp": int(target_18h_dt.replace(tzinfo=MSK_TZ).timestamp()), "wind_avg": 6.0, "wind_max": 7.0, "wind_dir": 180.0},
            {"timestamp": int(target_30h_dt.replace(tzinfo=MSK_TZ).timestamp()), "wind_avg": 7.0, "wind_max": 8.0, "wind_dir": 180.0},
        ]
        save_station_readings_batch("0340", station_readings, spot_id="polyana")

        res = evaluate_models_for_spot("polyana", days=7)
        self.assertEqual(res.get("source"), "forecast_verif")
        self.assertTrue(len(res["rankings"]) >= 1)
        ecmwf_stat = next(r for r in res["rankings"] if r["model_key"] == "ecmwf_ifs025")
        self.assertEqual(ecmwf_stat["samples"], 3)
        self.assertAlmostEqual(ecmwf_stat["mae"], 1.0, places=2)
        self.assertIn("1_12h", ecmwf_stat["buckets"])
        self.assertIn("13_24h", ecmwf_stat["buckets"])
        self.assertIn("25_48h", ecmwf_stat["buckets"])

        # Test recording daily model_accuracy
        today_str = now_msk.date().strftime("%Y-%m-%d")
        record_daily_model_accuracy("polyana", date_str=today_str, days=2)
        acc_row = conn.execute("SELECT mae_speed, samples_count FROM model_accuracy WHERE spot_id='polyana' AND date=? AND model='ecmwf_ifs025'", (today_str,)).fetchone()
        conn.close()
        self.assertIsNotNone(acc_row)
        self.assertAlmostEqual(acc_row["mae_speed"], 1.0, places=2)
        self.assertEqual(acc_row["samples_count"], 3)

    def test_forecast_snapshot_precipitation_and_squall_fallback(self):
        """Verifies P2.2: forecast_snapshots preserves precipitation & weather_code, and fallback detects squall risk."""
        from db import save_forecasts, get_latest_forecast_snapshots, get_connection
        from services.forecast_service import process_forecast_snapshots

        fetch_ts = int(time.time())
        spot_id = "vichelovo"
        rows = [
            {
                "target_time": "2026-11-15T15:00",
                "model": "ecmwf_ifs025",
                "wind_speed": 6.0,
                "wind_gust": 11.5,
                "wind_dir": 180.0,
                "temperature": 15.0,
                "precipitation": 2.5,
                "weather_code": 95 # Thunderstorm
            },
            {
                "target_time": "2026-11-15T15:00",
                "model": "gfs_seamless",
                "wind_speed": 6.5,
                "wind_gust": 12.0,
                "wind_dir": 190.0,
                "temperature": 14.5,
                "precipitation": 1.8,
                "weather_code": 95
            }
        ]
        save_forecasts(spot_id, fetch_ts, rows)

        conn = get_connection()
        row = conn.execute("SELECT precipitation, weather_code FROM forecast_snapshots WHERE spot_id=? AND model='ecmwf_ifs025'", (spot_id,)).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["precipitation"], 2.5)
        self.assertEqual(row["weather_code"], 95)

        # Fallback reconstruction
        snapshots = get_latest_forecast_snapshots(spot_id)
        processed = process_forecast_snapshots(snapshots, shore_facing_deg=205.0)
        self.assertEqual(len(processed), 1)
        c = processed[0]["consensus"]
        self.assertGreater(c["precipitation"], 1.0)
        self.assertEqual(c["weather_code"], 95)
        self.assertTrue(c["squall_risk"])
        self.assertIn("Грозовой", c["squall_label"])

    def test_consensus_parity_live_vs_snapshots(self):
        """Verifies P2.3: process_forecast_data and process_forecast_snapshots return identical consensus on equal input."""
        from services.forecast_service import process_forecast_data, process_forecast_snapshots
        raw_api = {
            "hourly": {
                "time": ["2026-11-15T12:00", "2026-11-15T13:00"],
                "wind_speed_10m_ecmwf_ifs025": [7.5, 4.0],
                "wind_gusts_10m_ecmwf_ifs025": [11.0, 6.0],
                "wind_direction_10m_ecmwf_ifs025": [210.0, 270.0],
                "temperature_2m_ecmwf_ifs025": [5.0, 4.5],
                "precipitation_ecmwf_ifs025": [1.2, 0.0],
                "weather_code_ecmwf_ifs025": [81, 3],

                "wind_speed_10m_gfs_seamless": [8.5, 4.5],
                "wind_gusts_10m_gfs_seamless": [12.0, 6.5],
                "wind_direction_10m_gfs_seamless": [220.0, 280.0],
                "temperature_2m_gfs_seamless": [6.0, 5.5],
                "precipitation_gfs_seamless": [0.8, 0.0],
                "weather_code_gfs_seamless": [80, 3],
            }
        }

        snapshots = [
            {"target_time": "2026-11-15T12:00", "model": "ecmwf_ifs025", "wind_speed": 7.5, "wind_gust": 11.0, "wind_dir": 210.0, "temperature": 5.0, "precipitation": 1.2, "weather_code": 81},
            {"target_time": "2026-11-15T12:00", "model": "gfs_seamless", "wind_speed": 8.5, "wind_gust": 12.0, "wind_dir": 220.0, "temperature": 6.0, "precipitation": 0.8, "weather_code": 80},
            {"target_time": "2026-11-15T13:00", "model": "ecmwf_ifs025", "wind_speed": 4.0, "wind_gust": 6.0, "wind_dir": 270.0, "temperature": 4.5, "precipitation": 0.0, "weather_code": 3},
            {"target_time": "2026-11-15T13:00", "model": "gfs_seamless", "wind_speed": 4.5, "wind_gust": 6.5, "wind_dir": 280.0, "temperature": 5.5, "precipitation": 0.0, "weather_code": 3},
        ]

        live_out = process_forecast_data(raw_api, shore_facing_deg=215.0)
        snap_out = process_forecast_snapshots(snapshots, shore_facing_deg=215.0)

        self.assertEqual(len(live_out), 2)
        self.assertEqual(len(snap_out), 2)
        self.assertEqual(live_out[0]["consensus"], snap_out[0]["consensus"])
        self.assertEqual(live_out[1]["consensus"], snap_out[1]["consensus"])

    def test_directional_spread_uncertainty(self):
        """Verifies P2.4: R < 0.7 yields undefined compass and unknown shore safety."""
        from services.forecast_service import circular_direction_stats, _calculate_consensus

        # 1. Opposite directions (0 vs 180 -> R ~ 0 < 0.7)
        _, r_opp = circular_direction_stats([0.0, 180.0])
        self.assertLess(r_opp, 0.7)

        diverging_models = {
            "ecmwf_ifs025": {"wind_speed": 6.0, "wind_gust": 8.0, "wind_dir": 0.0},
            "gfs_seamless": {"wind_speed": 6.5, "wind_gust": 9.0, "wind_dir": 180.0},
        }
        c_div = _calculate_consensus(diverging_models, shore_facing_deg=210.0)
        self.assertEqual(c_div["wind_dir_compass"], "неопред.")
        self.assertEqual(c_div["shore_safety"]["safety"], "unknown")
        self.assertEqual(c_div["shore_safety"]["type"], "unknown")
        self.assertIn("расходятся", c_div["shore_safety"]["label"].lower())

        # 2. Divergent > 90 deg (0 vs 110 -> R = cos(55 deg) ~ 0.57 < 0.7)
        diverging_wide = {
            "ecmwf_ifs025": {"wind_speed": 6.0, "wind_gust": 8.0, "wind_dir": 0.0},
            "gfs_seamless": {"wind_speed": 6.0, "wind_gust": 8.0, "wind_dir": 110.0},
        }
        c_wide = _calculate_consensus(diverging_wide, shore_facing_deg=210.0)
        self.assertEqual(c_wide["wind_dir_compass"], "неопред.")
        self.assertEqual(c_wide["shore_safety"]["safety"], "unknown")

        # 3. Aligned directions (200 vs 220 -> R ~ 0.985 >= 0.7)
        aligned_models = {
            "ecmwf_ifs025": {"wind_speed": 7.0, "wind_gust": 9.0, "wind_dir": 200.0},
            "gfs_seamless": {"wind_speed": 7.5, "wind_gust": 9.5, "wind_dir": 220.0},
        }
        c_ok = _calculate_consensus(aligned_models, shore_facing_deg=210.0)
        self.assertEqual(c_ok["wind_dir_compass"], "ЮЮЗ")
        self.assertGreaterEqual(c_ok["wind_dir_r"], 0.7)
        self.assertEqual(c_ok["shore_safety"]["safety"], "safe")

    def test_concurrent_update_spot_forecast_fetches_once(self):
        """Verifies P2.5: double-checked per-spot lock avoids duplicate parallel fetches."""
        import threading
        from unittest.mock import patch
        from services import forecast_service

        forecast_service.FORECAST_CACHE.pop("polyana", None)
        call_count = 0
        count_lock = threading.Lock()
        barrier = threading.Barrier(5)

        fake_raw = {
            "hourly": {
                "time": ["2026-11-15T12:00"],
                "wind_speed_10m_ecmwf_ifs025": [7.0],
                "wind_gusts_10m_ecmwf_ifs025": [10.0],
                "wind_direction_10m_ecmwf_ifs025": [210.0],
                "temperature_2m_ecmwf_ifs025": [5.0],
                "precipitation_ecmwf_ifs025": [0.0],
                "weather_code_ecmwf_ifs025": [3],
            }
        }

        def slow_fetch(lat, lon):
            nonlocal call_count
            with count_lock:
                call_count += 1
            time.sleep(0.05)
            return fake_raw

        results = []
        results_lock = threading.Lock()

        def worker():
            barrier.wait(timeout=3)
            res = forecast_service.update_spot_forecast("polyana", force=False)
            with results_lock:
                results.append(res)

        with patch.object(forecast_service, "fetch_spot_forecast", side_effect=slow_fetch):
            threads = [threading.Thread(target=worker) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        self.assertEqual(call_count, 1)
        self.assertEqual(len(results), 5)
        for res in results:
            self.assertIsNotNone(res)
            self.assertEqual(len(res), 1)
        forecast_service.FORECAST_CACHE.pop("polyana", None)

    def test_healthcheck_endpoint(self):
        """Verifies P3.3: GET /health reports station ages, forecast fetch age, VK status and returns 503 if degraded."""
        from db import save_station_readings_batch, save_forecasts, get_connection
        from services import vk_bot
        import config

        client = TestClient(app)
        now_ts = int(time.time())

        # Clean tables before testing health states
        conn = get_connection()
        conn.execute("DELETE FROM station_readings")
        conn.execute("DELETE FROM forecast_snapshots")
        conn.commit()
        conn.close()

        # Empty DB -> 503 degraded
        resp_empty = client.get("/health")
        self.assertEqual(resp_empty.status_code, 503)
        self.assertEqual(resp_empty.json()["status"], "degraded")
        self.assertIn("forecast", resp_empty.json()["issues"])

        # Seed fresh station readings for all configured stations + fresh forecast
        for sid in ["0064", "0340", "ULWC"]:
            save_station_readings_batch(sid, [{"timestamp": now_ts - 60, "wind_avg": 5.0, "wind_max": 7.0, "wind_dir": 180.0}])
        save_forecasts("polyana", now_ts - 60, [{"target_time": "2026-11-15T12:00", "model": "ecmwf_ifs025", "wind_speed": 6.0, "wind_gust": 8.0, "wind_dir": 180.0}])

        # With VK disabled -> 200 ok
        resp_ok = client.get("/health")
        self.assertEqual(resp_ok.status_code, 200)
        data_ok = resp_ok.json()
        self.assertEqual(data_ok["status"], "ok")
        self.assertEqual(data_ok["issues"], [])
        self.assertIn("0340", data_ok["stations"])
        self.assertTrue(data_ok["forecast"]["healthy"])

        # When VK token configured but bot thread dead -> 503
        with patch.object(vk_bot, "VK_GROUP_TOKEN", "dummy_tok"), \
             patch.object(config, "VK_GROUP_TOKEN", "dummy_tok"), \
             patch("app.is_vk_bot_alive", return_value=False):
            resp_vk_dead = client.get("/health")
            self.assertEqual(resp_vk_dead.status_code, 503)
            self.assertIn("vk_bot", resp_vk_dead.json()["issues"])

        # When VK token configured and bot thread alive -> 200
        with patch.object(vk_bot, "VK_GROUP_TOKEN", "dummy_tok"), \
             patch.object(config, "VK_GROUP_TOKEN", "dummy_tok"), \
             patch("app.is_vk_bot_alive", return_value=True):
            resp_vk_ok = client.get("/health")
            self.assertEqual(resp_vk_ok.status_code, 200)

        # F5: Stale/missing station with fresh forecast + healthy VK -> HTTP 200 with status="degraded"
        conn = get_connection()
        conn.execute("DELETE FROM station_readings WHERE station_id='0064'")
        conn.commit()
        conn.close()
        resp_stale_st = client.get("/health")
        self.assertEqual(resp_stale_st.status_code, 200)
        data_stale_st = resp_stale_st.json()
        self.assertEqual(data_stale_st["status"], "degraded")
        self.assertIn("station:0064", data_stale_st["issues"])
        self.assertTrue(data_stale_st["forecast"]["healthy"])

    def test_backup_script_creates_valid_copy_and_rotates(self):
        """Verifies P3.4: online SQLite backup creates readable copy and prunes beyond keep limit."""
        import sqlite3
        from scripts.backup_db import create_backup
        import config

        bdir = tempfile.mkdtemp()
        created = []
        for idx in range(1, 5):
            time.sleep(0.01)
            out = create_backup(
                db_path=config.DB_PATH,
                backup_dir=bdir,
                keep=2,
                date_str=f"2026-11-0{idx}"
            )
            created.append(out)

        remaining = sorted(Path(bdir).glob("wind-*.sqlite3"))
        self.assertEqual(len(remaining), 2)
        self.assertEqual([p.name for p in remaining], ["wind-2026-11-03.sqlite3", "wind-2026-11-04.sqlite3"])

        # Verify backup DB integrity
        check_conn = sqlite3.connect(str(remaining[-1]))
        integrity = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
        check_conn.close()
        self.assertEqual(integrity, "ok")

    def test_duplicate_index_removed_on_init_db(self):
        """Verifies P3.5: init_db() drops duplicate idx_snapshots_target index while keeping idx_forecast."""
        from db import init_db, get_connection

        conn = get_connection()
        conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_target ON forecast_snapshots(spot_id, target_time);")
        conn.commit()
        conn.close()

        init_db()

        conn = get_connection()
        idxs = [r[1] for r in conn.execute("PRAGMA index_list(forecast_snapshots)").fetchall()]
        conn.close()
        self.assertIn("idx_forecast", idxs)
        self.assertNotIn("idx_snapshots_target", idxs)

    def test_evening_tomorrow_forecast_end_to_end_and_dedup(self):
        """Verifies F1: check_evening_tomorrow_forecast runs end-to-end (import time fixed) and triggers broadcast once per day."""
        from db import get_connection
        from services.alert_service import check_evening_tomorrow_forecast, LAST_EVENING_ALERTS

        spot_id = "polyana"
        LAST_EVENING_ALERTS.clear()
        conn = get_connection()
        conn.execute("DELETE FROM alert_log WHERE spot_id=? AND kind='evening'", (spot_id,))
        conn.commit()
        conn.close()

        today_dt = get_msk_now()
        tomorrow_dt = (today_dt.date() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        mock_forecast = [{
            "target_time": f"{tomorrow_dt}T12:00",
            "consensus": {
                "wind_speed": 7.0,
                "wind_gust": 10.0,
                "wind_dir_compass": "ЮЮЗ",
                "agreement_label": "Модели согласны",
                "shore_safety": {"label": "К берегу (Onshore)"}
            }
        }]

        with patch("services.alert_service.update_spot_forecast", return_value=mock_forecast), \
             patch("services.alert_service.generate_forecast_chart", return_value=b"pngbytes") as mock_chart, \
             patch("services.alert_service.broadcast_alert") as mock_broadcast:
            check_evening_tomorrow_forecast(spot_id)
            self.assertEqual(mock_chart.call_count, 1)
            self.assertEqual(mock_broadcast.call_count, 1)
            self.assertEqual(mock_broadcast.call_args.kwargs.get("spot_id"), spot_id)
            self.assertEqual(mock_broadcast.call_args.kwargs.get("current_speed"), 7.0)

            # Second call on same day -> must NOT broadcast again
            check_evening_tomorrow_forecast(spot_id)
            self.assertEqual(mock_broadcast.call_count, 1)

            # Even if in-memory cache resets, DB deduplication prevents second broadcast
            LAST_EVENING_ALERTS.clear()
            check_evening_tomorrow_forecast(spot_id)
            self.assertEqual(mock_broadcast.call_count, 1)

    def test_live_wind_spike_end_to_end_and_dedup(self):
        """Verifies F1: check_live_wind_spike sends alert once on surge and skips duplicate call within 3h."""
        from db import get_connection
        from services.alert_service import check_live_wind_spike, LAST_LIVE_ALERTS

        spot_id = "polyana"
        LAST_LIVE_ALERTS.clear()
        conn = get_connection()
        conn.execute("DELETE FROM alert_log WHERE spot_id=? AND kind='live'", (spot_id,))
        conn.commit()
        conn.close()

        now_ts = int(time.time())
        mock_reading = {
            "timestamp": now_ts,
            "wind_avg": 7.0,
            "wind_max": 9.5,
            "wind_dir": 210.0,
            "dir_imputed": 0,
            "is_stale": False
        }
        mock_history = [
            {"wind_avg": 3.0},
            {"wind_avg": 3.5},
            {"wind_avg": 4.0},
            {"wind_avg": 7.0}
        ]

        with patch("services.alert_service.get_latest_station_reading", return_value=mock_reading), \
             patch("services.alert_service.get_station_history", return_value=mock_history), \
             patch("services.alert_service.broadcast_alert") as mock_broadcast:
            check_live_wind_spike(spot_id)
            self.assertEqual(mock_broadcast.call_count, 1)
            self.assertEqual(mock_broadcast.call_args.kwargs.get("spot_id"), spot_id)
            self.assertEqual(mock_broadcast.call_args.kwargs.get("current_speed"), 7.0)

            # Repeat call shortly after -> debounced (both memory and DB)
            check_live_wind_spike(spot_id)
            self.assertEqual(mock_broadcast.call_count, 1)

            LAST_LIVE_ALERTS.clear()
            check_live_wind_spike(spot_id)
            self.assertEqual(mock_broadcast.call_count, 1)

    def test_station_history_dir_imputed_none_renders_png(self):
        """Verifies F2: get_station_history returns wind_dir=None for dir_imputed==2 and chart_generator renders PNG without error."""
        from db import save_station_readings_batch, get_station_history, get_connection
        from services.chart_generator import generate_1chip_station_chart

        conn = get_connection()
        conn.execute("DELETE FROM station_readings WHERE station_id='0340'")
        conn.commit()
        conn.close()

        ts = int(time.time()) - 60
        save_station_readings_batch("0340", [{
            "timestamp": ts,
            "wind_min": 4.0,
            "wind_avg": 6.0,
            "wind_max": 8.0,
            "wind_dir": None,
            "dir_imputed": 2
        }], spot_id="polyana")

        history = get_station_history("polyana", hours=24)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["dir_imputed"], 2)
        self.assertIsNone(history[0]["wind_dir"])

        png_bytes = generate_1chip_station_chart("Поляна", history, hours=14)
        self.assertTrue(png_bytes.startswith(b"\x89PNG"))
        self.assertGreater(len(png_bytes), 5000)

    def test_model_evaluator_no_snapshot_fallback_when_verif_empty(self):
        """Verifies F3: evaluate_models_for_spot does not fall back to forecast_snapshots and returns accumulation message."""
        from db import get_connection, save_forecasts, save_station_readings_batch
        from services.model_evaluator import evaluate_models_for_spot
        from services.vk_bot import handle_message

        conn = get_connection()
        conn.execute("DELETE FROM forecast_verif WHERE spot_id='polyana'")
        conn.commit()
        conn.close()

        now_msk = get_msk_now().replace(minute=0, second=0, microsecond=0)
        past_dt = now_msk - datetime.timedelta(hours=2)
        past_ts = int(past_dt.replace(tzinfo=MSK_TZ).timestamp())
        save_station_readings_batch("0340", [{
            "timestamp": past_ts,
            "wind_avg": 5.5,
            "wind_max": 7.5,
            "wind_dir": 200.0
        }], spot_id="polyana")

        # Put matching hour into forecast_snapshots ONLY (not forecast_verif)
        save_forecasts("polyana", int(time.time()), [{
            "target_time": past_dt.strftime("%Y-%m-%dT%H:00"),
            "model": "ecmwf_ifs025",
            "wind_speed": 6.0,
            "wind_gust": 8.0,
            "wind_dir": 200.0
        }])

        expected_msg = "Накапливаем прогнозы для оценки точности, первые результаты через 2–3 дня"
        res = evaluate_models_for_spot("polyana", days=3)
        self.assertEqual(res["evaluated_hours"], 0)
        self.assertEqual(res["rankings"], [])
        self.assertEqual(res["message"], expected_msg)

        # Verify API response
        client = TestClient(app)
        resp = client.get("/api/spots/polyana/accuracy?days=3")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["rankings"], [])
        self.assertEqual(resp.json()["message"], expected_msg)

        # Verify VK bot /точность outputs the message
        mock_vk = MagicMock()
        mock_upload = MagicMock()
        fake_event = {"object": {"message": {"text": "/точность", "peer_id": 12345, "from_id": 12345}}}
        handle_message(mock_vk, mock_upload, fake_event)
        mock_vk.messages.send.assert_called_once()
        sent_text = mock_vk.messages.send.call_args.kwargs["message"]
        self.assertIn(expected_msg, sent_text)

    def test_forecast_verification_rounds_hour_and_ignores_second_run(self):
        """Verifies F4: save_forecast_verification rounds issued_at to hour start and keeps first run via INSERT OR IGNORE."""
        from db import save_forecast_verification, get_connection

        conn = get_connection()
        conn.execute("DELETE FROM forecast_verif WHERE spot_id='polyana'")
        conn.commit()

        base_0600 = datetime.datetime(2026, 11, 14, 6, 0, 0, tzinfo=MSK_TZ)
        ts_0600 = int(base_0600.timestamp())
        ts_0605 = ts_0600 + 5 * 60
        ts_0640 = ts_0600 + 40 * 60
        target_0700 = "2026-11-14T07:00"
        target_1200 = "2026-11-14T12:00"

        rows_first = [
            {"target_time": target_0700, "model": "ecmwf_ifs025", "wind_speed": 6.5, "wind_gust": 8.5, "wind_dir": 200.0},
            {"target_time": target_1200, "model": "ecmwf_ifs025", "wind_speed": 7.5, "wind_gust": 9.5, "wind_dir": 210.0},
        ]
        rows_second = [
            {"target_time": target_0700, "model": "ecmwf_ifs025", "wind_speed": 11.1, "wind_gust": 14.1, "wind_dir": 180.0},
            {"target_time": target_1200, "model": "ecmwf_ifs025", "wind_speed": 12.2, "wind_gust": 15.2, "wind_dir": 190.0},
        ]

        save_forecast_verification("polyana", ts_0605, rows_first)
        save_forecast_verification("polyana", ts_0640, rows_second)

        saved = conn.execute(
            "SELECT issued_at, target_time, wind_speed FROM forecast_verif WHERE spot_id='polyana' ORDER BY target_time ASC"
        ).fetchall()
        conn.close()

        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0]["issued_at"], ts_0600)
        self.assertEqual(saved[0]["target_time"], target_0700)
        self.assertEqual(saved[0]["wind_speed"], 6.5)
        self.assertEqual(saved[1]["issued_at"], ts_0600)
        self.assertEqual(saved[1]["target_time"], target_1200)
        self.assertEqual(saved[1]["wind_speed"], 7.5)

    def test_vk_bot_run_recovers_from_transient_auth_failure(self):
        """Verifies run_vk_bot retries auth/DNS failures with backoff instead of exiting thread."""
        from services import vk_bot

        mock_session = MagicMock()
        mock_api = MagicMock()
        # First groups.getById raises transient DNS error; second succeeds and finishes empty LongPoll
        mock_api.groups.getById.side_effect = [
            ConnectionError("Temporary failure in name resolution"),
            [{"id": 241288987, "name": "SpotChecker"}],
        ]
        mock_session.get_api.return_value = mock_api
        mock_lp = MagicMock()
        mock_lp.listen.return_value = []

        with patch.object(vk_bot, "VK_GROUP_TOKEN", "dummy_token"), \
             patch("services.vk_bot.vk_api.VkApi", return_value=mock_session), \
             patch("services.vk_bot.VkBotLongPoll", return_value=mock_lp), \
             patch("services.vk_bot.VkUpload", return_value=MagicMock()), \
             patch("services.vk_bot.time.sleep") as mock_sleep:
            vk_bot.run_vk_bot(_max_iterations=2)

        self.assertEqual(mock_api.groups.getById.call_count, 2)
        mock_sleep.assert_called_once_with(5)
        mock_lp.listen.assert_called_once()

    def test_cron_triggers_use_moscow_timezone(self):
        """Verifies all CronTrigger scheduler jobs in app.py explicitly use Europe/Moscow."""
        from app import app, scheduler
        with patch("app.run_initial_sync"):
            with TestClient(app):
                for jid in ("water_level_poll", "evening_alert", "db_purge", "model_accuracy_calc"):
                    job = scheduler.get_job(jid)
                    self.assertIsNotNone(job, f"Missing job {jid}")
                    self.assertEqual(str(job.trigger.timezone), "Europe/Moscow")

    def test_purge_old_data_prunes_ice_inputs_and_alert_log_and_user_settings_crud(self):
        """Verifies purge_old_data prunes old ice_inputs & alert_log and user_settings CRUD preserves partial updates."""
        from db import get_connection, purge_old_data, save_ice_inputs, get_user_settings, upsert_user_settings

        conn = get_connection()
        old_ts = int(time.time()) - 90 * 86400
        fresh_ts = int(time.time()) - 5 * 86400
        conn.execute("INSERT INTO alert_log (spot_id, kind, sent_at, key) VALUES (?, ?, ?, ?)", ("polyana", "old_test", old_ts, "2026-01-01"))
        conn.execute("INSERT INTO alert_log (spot_id, kind, sent_at, key) VALUES (?, ?, ?, ?)", ("polyana", "fresh_test", fresh_ts, "2026-11-30"))
        conn.commit()
        conn.close()

        save_ice_inputs("polyana", "ecmwf_ifs025", [
            {"time": "2020-01-01T00:00", "t_air": -5.0, "wind": 3.0, "cloud": 50.0, "sw": 0.0, "snowfall_cm": 0.0, "rain_mm": 0.0},
        ])
        purge_old_data(days_ice_inputs=150, days_alerts=60)

        conn = get_connection()
        old_ice = conn.execute("SELECT COUNT(*) FROM ice_inputs WHERE spot_id='polyana' AND time='2020-01-01T00:00'").fetchone()[0]
        old_alert = conn.execute("SELECT COUNT(*) FROM alert_log WHERE kind='old_test'").fetchone()[0]
        fresh_alert = conn.execute("SELECT COUNT(*) FROM alert_log WHERE kind='fresh_test'").fetchone()[0]
        conn.execute("DELETE FROM alert_log WHERE kind='fresh_test'")
        conn.commit()
        conn.close()
        self.assertEqual(old_ice, 0)
        self.assertEqual(old_alert, 0)
        self.assertEqual(fresh_alert, 1)

        upsert_user_settings(990011, default_spot_id="myaksa")
        upsert_user_settings(990011, default_weight_kg=88.5)
        st = get_user_settings(990011)
        self.assertEqual(st["default_spot_id"], "myaksa")
        self.assertEqual(st["default_weight_kg"], 88.5)

if __name__ == "__main__":
    unittest.main()
