import os
import sys
import time
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if "DB_PATH" not in os.environ or not os.environ["DB_PATH"].endswith("test.sqlite3"):
    _t_db = os.path.join(tempfile.mkdtemp(), "test.sqlite3")
    os.environ["DB_PATH"] = _t_db
os.environ.setdefault("VK_GROUP_TOKEN", "")

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import init_db, get_connection, save_ice_report, get_ice_inputs, get_ice_state
from services import ice_data
from config import get_spot_by_id


class TestIceDataPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def test_ice_tables_exist_after_init_db(self):
        conn = get_connection()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        self.assertIn("ice_inputs", tables)
        self.assertIn("ice_reports", tables)
        self.assertIn("ice_state", tables)

    def test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo(self):
        """Verifies Step 3: Open-Meteo 4-model fetch parsing, DB upsert, recompute and ice_state cache."""
        from config import get_msk_now
        now_msk = get_msk_now().replace(minute=0, second=0, microsecond=0)
        start_msk = now_msk - datetime.timedelta(days=87)
        total_hours = int((now_msk + datetime.timedelta(days=7) - start_msk).total_seconds() // 3600)

        times = [(start_msk + datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(total_hours)]
        # Cool smoothly from +16 C in Aug to -8 C in Nov
        temps = [round(16.0 - 24.0 * (i / max(1, total_hours - 1)), 1) for i in range(total_hours)]
        winds = [2.5] * total_hours
        clouds = [80.0] * total_hours
        sws = [20.0] * total_hours
        snow = [0.0] * total_hours
        rain = [0.0] * total_hours

        # Deliberately omit shortwave & early history on AIFS to verify fallback filling
        hourly = {"time": times}
        for mk in ice_data.ICE_MODELS:
            offset = 0.0 if mk != "gfs_seamless" else -0.8
            t_arr = [t + offset for t in temps]
            if mk == "ecmwf_aifs025_single":
                t_arr[:50] = [None] * 50
            hourly[f"temperature_2m_{mk}"] = t_arr
            hourly[f"wind_speed_10m_{mk}"] = winds
            hourly[f"cloud_cover_{mk}"] = clouds if mk != "ecmwf_aifs025_single" else [None] * total_hours
            hourly[f"shortwave_radiation_{mk}"] = sws if mk != "ecmwf_aifs025_single" else [None] * total_hours
            hourly[f"snowfall_{mk}"] = snow
            hourly[f"rain_{mk}"] = rain
            hourly[f"precipitation_{mk}"] = rain

        mock_resp = {"hourly": hourly}
        spot = get_spot_by_id("polyana")

        # Clean prior state for polyana
        conn = get_connection()
        conn.execute("DELETE FROM ice_inputs WHERE spot_id='polyana'")
        conn.execute("DELETE FROM ice_reports WHERE spot_id='polyana'")
        conn.execute("DELETE FROM ice_state WHERE spot_id='polyana'")
        conn.commit()
        conn.close()

        with patch("services.ice_data.fetch_ice_weather", return_value=mock_resp) as mock_fetch:
            ok = ice_data.refresh_spot_ice_inputs(spot)
            self.assertTrue(ok)
            mock_fetch.assert_called_once()

        # Verify overwritten upsert behavior and fallback fill for AIFS
        aifs_rows = get_ice_inputs("polyana", "ecmwf_aifs025_single")
        self.assertEqual(len(aifs_rows), total_hours)
        self.assertIsNotNone(aifs_rows[0]["t_air"])

        now_ts = int(now_msk.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=3))).timestamp())
        # Add a user thickness report
        save_ice_report("polyana", 999, "Тестер", now_ts - 3600, "thickness", value=10.0, value2=2.0, value3=1.0)

        summary = ice_data.recompute_spot_ice(spot, now_ts=now_ts)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["spot_id"], "polyana")
        self.assertEqual(len(summary["models"]), 4)
        self.assertGreaterEqual(summary["current"]["h_eff_cm"], 8.5)
        self.assertGreater(len(summary["series"]), 100)
        self.assertEqual(summary["status"]["source"], "замер")

        cached = get_ice_state("polyana")
        self.assertEqual(len(cached), 4)

    def test_ice_api_endpoints_and_water_probe_and_isolation(self):
        """Verifies Step 4: GET /api/ice, GET /api/spots/{id}/ice, water_probe push, and error isolation."""
        from fastapi.testclient import TestClient
        from app import app, scheduler, poll_ice_and_water

        client = TestClient(app)

        # Ensure polyana has data (re-seed quickly in case test order varies)
        conn = get_connection()
        has_rows = conn.execute("SELECT COUNT(*) FROM ice_inputs WHERE spot_id='polyana'").fetchone()[0]
        conn.close()
        if has_rows == 0:
            self.test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo()

        # 1. GET /api/ice
        r_all = client.get("/api/ice")
        self.assertEqual(r_all.status_code, 200)
        d_all = r_all.json()
        self.assertIn("spots", d_all)
        self.assertEqual(len(d_all["spots"]), 18)
        self.assertIn("disclaimer", d_all)

        # 2. GET /api/spots/polyana/ice
        r_poly = client.get("/api/spots/polyana/ice")
        self.assertEqual(r_poly.status_code, 200)
        d_poly = r_poly.json()
        self.assertTrue(d_poly["enabled"])
        self.assertIn("status", d_poly)
        self.assertIn("current", d_poly)
        self.assertIn("models", d_poly)
        self.assertIn("series", d_poly)
        self.assertIn("disclaimer", d_poly)

        # 3. Land spot airport_cherepovets -> enabled=False
        r_air = client.get("/api/spots/airport_cherepovets/ice")
        self.assertEqual(r_air.status_code, 200)
        self.assertFalse(r_air.json()["enabled"])

        # 4. Unknown spot -> 404
        r_404 = client.get("/api/spots/nonexistent_spot/ice")
        self.assertEqual(r_404.status_code, 404)

        # 5. water_probe push via protected internal endpoint
        now_ts = int(time.time())
        r_probe = client.post(
            "/api/internal/station-readings",
            json={
                "source": "water_probe",
                "spot_id": "polyana",
                "readings": [{"timestamp": now_ts, "water_temp": 3.4}]
            },
            headers={"X-Internal-Token": os.environ.get("INTERNAL_PUSH_TOKEN", "test_internal_token")}
        )
        self.assertEqual(r_probe.status_code, 200)
        self.assertEqual(r_probe.json()["inserted"], 1)

        # 6. Error on one spot in update_all_ice_spots must not crash batch
        def fail_once(spot):
            if spot["id"] == "polyana":
                raise RuntimeError("simulated Open-Meteo glitch")
            return False

        with patch("services.ice_data.refresh_spot_ice_inputs", side_effect=fail_once), \
             patch("services.ice_data.time.sleep"):
            res = ice_data.update_all_ice_spots(fetch_remote=True)
            self.assertEqual(res["failed"], 1)

        # Poll job wrapper itself never raises
        with patch("app.update_all_ice_spots", side_effect=RuntimeError("boom")):
            poll_ice_and_water()

        # Verify lifespan registers ice_monitor job with 3h interval
        with patch("app.run_initial_sync"):
            with TestClient(app):
                ice_job = scheduler.get_job("ice_monitor")
                self.assertIsNotNone(ice_job)
                self.assertEqual(ice_job.trigger.interval, datetime.timedelta(hours=3))


class TestIceVkBotAndEvents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def _clear_reports_and_subs(self):
        conn = get_connection()
        conn.execute("DELETE FROM ice_reports WHERE spot_id IN ('polyana', 'myaksa')")
        conn.execute("DELETE FROM ice_subscriptions")
        conn.execute("DELETE FROM alert_log WHERE kind LIKE 'ice_%'")
        conn.commit()
        conn.close()

    def test_vk_bot_ice_commands_reports_rate_limit_and_disclaimer(self):
        """Verifies Step 5: /лед, /лед <спот> + chart, /лед <см> белый снег + photo, /вода <C>, keywords, disclaimer."""
        from unittest.mock import MagicMock
        from services.vk_bot import handle_message
        from services.ice_service import DISCLAIMER_TEXT

        self._clear_reports_and_subs()

        # Ensure polyana has cached inputs/state so /лед <спот> generates a PNG chart
        conn = get_connection()
        has_rows = conn.execute("SELECT COUNT(*) FROM ice_inputs WHERE spot_id='polyana'").fetchone()[0]
        conn.close()
        if has_rows == 0:
            TestIceDataPipeline().test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo()

        mock_vk = MagicMock()
        mock_vk.users.get.return_value = [{"first_name": "Иван", "last_name": "Кайтер"}]
        mock_upload = MagicMock()
        mock_upload.photo_messages.return_value = [{"owner_id": 1, "id": 99}]

        # 1. /лед (overview of all water spots) -> includes disclaimer
        ev_all = {"object": {"message": {"text": "/лед", "peer_id": 5001, "from_id": 5001}}}
        handle_message(mock_vk, mock_upload, ev_all)
        msg_all = mock_vk.messages.send.call_args.kwargs["message"]
        self.assertIn("Поляна", msg_all)
        self.assertIn(DISCLAIMER_TEXT, msg_all)

        # 2. /лед 10 поляна белый 2 снег 3 + attached photo -> downloads, resizes, saves local path, disclaimer, blocks second report <1h
        import io
        from PIL import Image
        from config import get_ice_media_dir

        buf = io.BytesIO()
        Image.new("RGB", (800, 600), color=(120, 180, 220)).save(buf, format="JPEG")
        tiny_jpeg = buf.getvalue()

        class _FakeResp:
            def __init__(self, data: bytes):
                self._data = data
            def read(self, _n: int = -1) -> bytes:
                return self._data
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        mock_vk.reset_mock()
        ev_rep = {
            "object": {
                "message": {
                    "text": "/лед 6 поляна белый 2 снег 1",
                    "peer_id": 5001,
                    "from_id": 5001,
                    "attachments": [{"type": "photo", "photo": {"sizes": [{"width": 800, "height": 600, "url": "https://vk.com/photo_10.jpg"}]}}],
                }
            }
        }
        with patch("services.vk_bot.urllib.request.urlopen", return_value=_FakeResp(tiny_jpeg)):
            handle_message(mock_vk, mock_upload, ev_rep)
        msg_rep = mock_vk.messages.send.call_args.kwargs["message"]
        self.assertIn("Иван Кайтер", msg_rep)
        self.assertIn("фото", msg_rep.lower())
        self.assertIn(DISCLAIMER_TEXT, msg_rep)

        # Rate limit check: immediate second report for same user & spot must be rejected
        mock_vk.reset_mock()
        handle_message(mock_vk, mock_upload, {"object": {"message": {"text": "/лед 18 поляна", "peer_id": 5001, "from_id": 5001}}})
        msg_rl = mock_vk.messages.send.call_args.kwargs["message"]
        self.assertIn("не чаще 1 замера", msg_rl)

        # Check saved DB row fields (local URL, not VK CDN)
        conn = get_connection()
        row = conn.execute("SELECT id, peer_id, author_name, kind, value, value2, value3, photo_url FROM ice_reports WHERE spot_id='polyana' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        self.assertEqual(row["peer_id"], 5001)
        self.assertEqual(row["author_name"], "Иван Кайтер")
        self.assertEqual(row["kind"], "thickness")
        self.assertEqual(row["value"], 6.0)
        self.assertEqual(row["value2"], 2.0)
        self.assertEqual(row["value3"], 1.0)
        self.assertEqual(row["photo_url"], f"/media/ice/{row['id']}.jpg")
        self.assertTrue((get_ice_media_dir() / f"{row['id']}.jpg").is_file())

        # 3. /лед поляна -> detailed card + uploaded PNG chart + disclaimer + author link + report #id
        mock_vk.reset_mock()
        handle_message(mock_vk, mock_upload, {"object": {"message": {"text": "/лед поляна", "peer_id": 5002, "from_id": 5002}}})
        mock_upload.photo_messages.assert_called_once()
        msg_det = mock_vk.messages.send.call_args.kwargs["message"]
        self.assertIn(f"#{row['id']}", msg_det)
        self.assertIn("[id5001|Иван Кайтер]", msg_det)
        self.assertIn(DISCLAIMER_TEXT, msg_det)

        # 4. /вода 3.2 мякса -> saves water_temp report on myaksa
        mock_vk.reset_mock()
        handle_message(mock_vk, mock_upload, {"object": {"message": {"text": "/вода 3.2 мякса", "peer_id": 5002, "from_id": 5002}}})
        conn = get_connection()
        wrow = conn.execute("SELECT spot_id, kind, value FROM ice_reports WHERE spot_id='myaksa' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        self.assertIsNotNone(wrow)
        self.assertEqual(wrow["kind"], "water_temp")
        self.assertEqual(wrow["value"], 3.2)

        # 5. Keyword "забереги" (standalone in PM) for another user -> saves shore_ice
        mock_vk.reset_mock()
        handle_message(mock_vk, mock_upload, {"object": {"message": {"text": "забереги мякса", "peer_id": 5003, "from_id": 5003}}})
        conn = get_connection()
        zrow = conn.execute("SELECT spot_id, kind FROM ice_reports WHERE spot_id='myaksa' AND peer_id=5003").fetchone()
        conn.close()
        self.assertIsNotNone(zrow)
        self.assertEqual(zrow["kind"], "shore_ice")

        # 6. Out-of-range thickness / water temp rejected cleanly
        mock_vk.reset_mock()
        handle_message(mock_vk, mock_upload, {"object": {"message": {"text": "/лед 150 мякса", "peer_id": 5004, "from_id": 5004}}})
        self.assertIn("0–100", mock_vk.messages.send.call_args.kwargs["message"])

        # 7. Event notifications (below4, freeze, report15)
        from db import add_ice_subscription
        from services.alert_service import check_spot_ice_events, notify_ice_report_15cm

        add_ice_subscription(6001, "polyana", "below4")
        add_ice_subscription(6002, "polyana", "freeze")
        add_ice_subscription(6003, "polyana", "report15")

        fake_summary = {
            "spot_name": "Поляна",
            "current": {"phase": "A", "t_w": 3.5},
            "forecast_7d": {"freeze_date_range": "18.11–20.11"},
        }
        with patch("services.alert_service.send_direct_messages") as mock_dm:
            check_spot_ice_events("polyana", fake_summary)
            self.assertEqual(mock_dm.call_count, 2)
            # Deduplication on second check
            check_spot_ice_events("polyana", fake_summary)
            self.assertEqual(mock_dm.call_count, 2)

            notify_ice_report_15cm("polyana", "Поляна", 15.0, "Иван Кайтер", 5001, 999)
            self.assertEqual(mock_dm.call_count, 3)

    def test_web_dashboard_contains_ice_and_water_block(self):
        """Verifies Step 6: GET / HTML contains the Ice & Water UI card, progress bar, feed, chart and disclaimer."""
        from fastapi.testclient import TestClient
        from app import app
        from services.ice_service import DISCLAIMER_TEXT

        client = TestClient(app)
        resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        for token in [
            'id="iceWaterCard"',
            'id="iceStatusBadge"',
            'id="iceProgressBar"',
            'id="iceReportsFeed"',
            'id="iceWaterChart"',
            '/api/spots/${spotId}/ice',
            DISCLAIMER_TEXT,
            'Chart.Interaction.modes.timeNearest',
            "mode: 'timeNearest'",
        ]:
            self.assertIn(token, html)

        fc_start = html.index("function renderForecastChart")
        fc_end = html.index("async function loadAccuracy")
        fc_body = html[fc_start:fc_end]
        self.assertNotIn("mode: 'index'", fc_body)

    def test_calibrate_ice_script_and_history_template(self):
        """Verifies Step 7: ice_history.json template exists and calibrate_spot recovers optimal depth_mixed_m."""
        import json
        from scripts.calibrate_ice import calibrate_spot, simulate_freeze_date_phase_a, format_calibration_table

        hist_path = BASE_DIR / "ice_history.json"
        self.assertTrue(hist_path.exists())
        with open(hist_path, "r", encoding="utf-8") as f:
            hist_data = json.load(f)
        self.assertIn("polyana", hist_data)

        # Build synthetic ERA5 cooling season (wind=4.2 m/s keeps D_eff=depth_mixed_m on closed spot while allowing freeze < 5)
        start_dt = datetime.datetime(2023, 8, 18, 0, 0)
        rows = []
        for h in range(110 * 24):
            dt = start_dt + datetime.timedelta(hours=h)
            day = h // 24
            if day < 50:
                t_air = 12.0
                wind = 4.2
            else:
                t_air = -6.0
                wind = 4.2
            rows.append({
                "time": dt.strftime("%Y-%m-%dT%H:00"),
                "t_air": round(t_air, 2),
                "wind": wind,
                "cloud": 75.0,
                "sw": 20.0,
                "snowfall_cm": 0.0,
                "rain_mm": 0.0,
            })

        spot = get_spot_by_id("polyana")
        true_params = {**spot["ice"], "depth_mixed_m": 4.0}
        true_freeze = simulate_freeze_date_phase_a(rows, true_params, 2023)
        self.assertIsNotNone(true_freeze)
        # Ensure grid points separate on freeze date
        d1_freeze = simulate_freeze_date_phase_a(rows, {**spot["ice"], "depth_mixed_m": 1.0}, 2023)
        self.assertNotEqual(d1_freeze, true_freeze)

        res = calibrate_spot(
            spot,
            {"2023": true_freeze},
            era5_fetcher=lambda lat, lon, yr: rows,
            depth_grid=[1.0, 2.0, 4.0, 6.0],
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["best_depth_mixed_m"], 4.0)
        self.assertEqual(res["mae_days"], 0.0)
        table_txt = format_calibration_table(res)
        self.assertIn("2023", table_txt)
        self.assertIn(true_freeze, table_txt)

    def test_l2_divergent_alert_and_admin_delete_report(self):
        """Verifies L2 Cases 2 & 3: divergent report notifies ADMIN_PEER_IDS, and admin can delete via /лед удалить <id>."""
        from unittest.mock import MagicMock
        from services.vk_bot import handle_message

        self._clear_reports_and_subs()
        conn = get_connection()
        has_rows = conn.execute("SELECT COUNT(*) FROM ice_inputs WHERE spot_id='polyana'").fetchone()[0]
        conn.close()
        if has_rows == 0:
            TestIceDataPipeline().test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo()

        mock_vk = MagicMock()
        mock_vk.users.get.return_value = [{"first_name": "Фейк", "last_name": "Юзер"}]
        mock_upload = MagicMock()

        # Submit huge outlier 25 cm when model ~4-5 cm -> divergent alert sent to admin
        with patch.dict(os.environ, {"ADMIN_PEER_IDS": "777001, 777002"}), \
             patch("services.alert_service.send_direct_messages") as mock_adm_dm:
            handle_message(mock_vk, mock_upload, {"object": {"message": {"text": "/лед 25 поляна", "peer_id": 8801, "from_id": 8801}}})
            msg_reply = mock_vk.messages.send.call_args.kwargs["message"]
            self.assertIn("расходится с моделью", msg_reply)
            mock_adm_dm.assert_called_once()
            self.assertEqual(mock_adm_dm.call_args.args[0], [777001, 777002])
            self.assertIn("/лед удалить", mock_adm_dm.call_args.args[1])

        conn = get_connection()
        rep_row = conn.execute("SELECT id FROM ice_reports WHERE spot_id='polyana' AND peer_id=8801").fetchone()
        conn.close()
        self.assertIsNotNone(rep_row)
        rep_id = rep_row["id"]

        # Non-admin tries to delete -> rejected
        with patch.dict(os.environ, {"ADMIN_PEER_IDS": "777001"}):
            handle_message(mock_vk, mock_upload, {"object": {"message": {"text": f"/лед удалить {rep_id}", "peer_id": 8801, "from_id": 8801}}})
            self.assertIn("только администраторы", mock_vk.messages.send.call_args.kwargs["message"].lower())

        # Admin deletes report -> removed from DB
        with patch.dict(os.environ, {"ADMIN_PEER_IDS": "777001"}):
            handle_message(mock_vk, mock_upload, {"object": {"message": {"text": f"/лед удалить {rep_id}", "peer_id": 777001, "from_id": 777001}}})
            self.assertIn("удалён", mock_vk.messages.send.call_args.kwargs["message"].lower())

        conn = get_connection()
        gone = conn.execute("SELECT id FROM ice_reports WHERE id=?", (rep_id,)).fetchone()
        conn.close()
        self.assertIsNone(gone)

    def test_l3_photo_download_resize_max_1280_serve_and_cleanup(self):
        """Verifies L3: largest VK size downloaded, resized <=1280px JPEG, served via /media/ice/<id>.jpg, no CDN URL stored."""
        import io
        import tempfile
        from unittest.mock import MagicMock
        from PIL import Image
        from fastapi.testclient import TestClient
        from app import app
        from services.vk_bot import handle_message

        self._clear_reports_and_subs()
        conn = get_connection()
        has_rows = conn.execute("SELECT COUNT(*) FROM ice_inputs WHERE spot_id='polyana'").fetchone()[0]
        conn.close()
        if has_rows == 0:
            TestIceDataPipeline().test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo()

        # Build a large 2400x1600 PNG photo to check RGBA/non-JPEG conversion + resize to 1280x853 JPEG
        buf = io.BytesIO()
        Image.new("RGBA", (2400, 1600), color=(40, 130, 200, 255)).save(buf, format="PNG")
        large_bytes = buf.getvalue()

        requested_urls = []

        class _FakeResp:
            def __init__(self, data: bytes):
                self._data = data
            def read(self, _n: int = -1) -> bytes:
                return self._data
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=15):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            requested_urls.append(url)
            if "fail.jpg" in url:
                raise RuntimeError("network error")
            return _FakeResp(large_bytes)

        mock_vk = MagicMock()
        mock_vk.users.get.return_value = [{"first_name": "Ольга", "last_name": "Сноу"}]
        mock_upload = MagicMock()

        with tempfile.TemporaryDirectory() as tmp_media:
            with patch.dict(os.environ, {"ICE_MEDIA_DIR": tmp_media, "ADMIN_PEER_IDS": "777001"}), \
                 patch("services.vk_bot.urllib.request.urlopen", side_effect=_fake_urlopen):
                ev = {
                    "object": {
                        "message": {
                            "text": "/лед 9 поляна",
                            "peer_id": 9101,
                            "from_id": 9101,
                            "attachments": [{
                                "type": "photo",
                                "photo": {
                                    "sizes": [
                                        {"width": 320, "height": 213, "type": "m", "url": "https://vk.com/small.jpg"},
                                        {"width": 2400, "height": 1600, "type": "w", "url": "https://vk.com/orig.jpg"},
                                    ]
                                },
                            }],
                        }
                    }
                }
                handle_message(mock_vk, mock_upload, ev)

                self.assertEqual(requested_urls, ["https://vk.com/orig.jpg"])

                conn = get_connection()
                row = conn.execute("SELECT id, photo_url FROM ice_reports WHERE spot_id='polyana' AND peer_id=9101").fetchone()
                conn.close()
                self.assertIsNotNone(row)
                rep_id = row["id"]
                self.assertEqual(row["photo_url"], f"/media/ice/{rep_id}.jpg")
                self.assertNotIn("vk.com", row["photo_url"])

                saved_file = os.path.join(tmp_media, f"{rep_id}.jpg")
                self.assertTrue(os.path.isfile(saved_file))
                with Image.open(saved_file) as saved_img:
                    self.assertEqual(saved_img.format, "JPEG")
                    self.assertEqual(max(saved_img.size), 1280)
                    self.assertEqual(saved_img.size, (1280, 853))

                client = TestClient(app)
                r_ok = client.get(f"/media/ice/{rep_id}.jpg")
                self.assertEqual(r_ok.status_code, 200)
                self.assertTrue(r_ok.headers["content-type"].startswith("image/jpeg"))
                self.assertGreater(len(r_ok.content), 100)

                r_404 = client.get("/media/ice/999999.jpg")
                self.assertEqual(r_404.status_code, 404)

                # Download failure leaves photo_url = None (never falls back to VK CDN URL)
                ev_fail = {
                    "object": {
                        "message": {
                            "text": "/лед 8 поляна",
                            "peer_id": 9102,
                            "from_id": 9102,
                            "attachments": [{"type": "photo", "photo": {"sizes": [{"width": 800, "height": 600, "url": "https://vk.com/fail.jpg"}]}}],
                        }
                    }
                }
                handle_message(mock_vk, mock_upload, ev_fail)
                conn = get_connection()
                row_fail = conn.execute("SELECT photo_url FROM ice_reports WHERE spot_id='polyana' AND peer_id=9102").fetchone()
                conn.close()
                self.assertIsNone(row_fail["photo_url"])

                # Admin deletion cleans up local jpg file
                handle_message(mock_vk, mock_upload, {"object": {"message": {"text": f"/лед удалить {rep_id}", "peer_id": 777001, "from_id": 777001}}})
                self.assertFalse(os.path.exists(saved_file))

    def test_l4_privacy_first_name_only_and_no_peer_id_in_public_api_or_html(self):
        """Verifies L4: public API/web shows only first name (or 'Райдер') and never leaks peer_id or surname."""
        import time
        from fastapi.testclient import TestClient
        from app import app
        from db import save_ice_report
        from services.ice_data import get_spot_ice_detail

        self._clear_reports_and_subs()
        conn = get_connection()
        has_rows = conn.execute("SELECT COUNT(*) FROM ice_inputs WHERE spot_id='polyana'").fetchone()[0]
        conn.close()
        if has_rows == 0:
            TestIceDataPipeline().test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo()

        now_ts = int(time.time())
        save_ice_report("polyana", 5101, "Иван Кайтер", now_ts - 120, "thickness", 10.0)
        save_ice_report("polyana", 5102, None, now_ts - 60, "thickness", 10.5)
        save_ice_report("polyana", 5103, "Участник", now_ts, "water_temp", 2.0)

        # Force recompute via HTTP API
        client = TestClient(app)
        resp = client.get("/api/spots/polyana/ice")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("peer_id", resp.text)
        self.assertNotIn("Кайтер", resp.text)
        self.assertNotIn("5101", resp.text)

        payload = resp.json()
        reports = payload["reports"]
        self.assertEqual(len(reports), 3)
        for rep in reports:
            self.assertNotIn("peer_id", rep)
        self.assertEqual([r["author_name"] for r in reports], ["Райдер", "Райдер", "Иван"])
        if payload.get("status") and payload["status"].get("report"):
            self.assertNotIn("peer_id", payload["status"]["report"])
            self.assertEqual(payload["status"]["report"]["author_name"], "Райдер")

        resp_all = client.get("/api/ice")
        self.assertEqual(resp_all.status_code, 200)
        self.assertNotIn("peer_id", resp_all.text)
        self.assertNotIn("Кайтер", resp_all.text)

        # Fallback branch when ice_state is absent must also strip peer_id & surnames
        conn = get_connection()
        conn.execute("DELETE FROM ice_state WHERE spot_id='polyana'")
        conn.commit()
        conn.close()
        detail_fallback = get_spot_ice_detail("polyana", allow_fetch=False)
        for rep in detail_fallback["reports"]:
            self.assertNotIn("peer_id", rep)
        self.assertEqual([r["author_name"] for r in detail_fallback["reports"]], ["Райдер", "Райдер", "Иван"])
        self._clear_reports_and_subs()

        # Web page must not expose vk.com/id links or peer_id references in reports feed
        html = client.get("/").text
        self.assertNotIn("vk.com/id", html)
        self.assertNotIn("rep.peer_id", html)
        self.assertNotIn("-top-[235px]", html)
        self.assertIn("waterLevelModal", html)
        self.assertIn("Метеостанция METAR", html)
        self.assertIn("'Райдер'", html)

        help_html = client.get("/help").text
        self.assertIn("Лёд и температура воды", help_html)
        self.assertIn("Аэропорт Череповец (METAR ULWC)", help_html)
        self.assertIn("/мой_спот", help_html)

    def test_i1_open_meteo_load_reduction_and_429_handling(self):
        """Verifies I1: past_days=92 only without >30d history, past_days=2 incrementally, 1s sleep, stop + warn on 429."""
        import json
        import urllib.error
        from config import get_msk_now
        from db import save_ice_inputs

        spot = get_spot_by_id("myaksa")
        now_dt = get_msk_now().replace(minute=0, second=0, microsecond=0)

        def _make_raw(times_list, t_val=-3.0):
            h = {"time": times_list}
            n = len(times_list)
            for mk in ice_data.ICE_MODELS:
                h[f"temperature_2m_{mk}"] = [t_val] * n
                h[f"wind_speed_10m_{mk}"] = [3.0] * n
                h[f"cloud_cover_{mk}"] = [80.0] * n
                h[f"shortwave_radiation_{mk}"] = [10.0] * n
                h[f"snowfall_{mk}"] = [0.0] * n
                h[f"rain_{mk}"] = [0.0] * n
                h[f"precipitation_{mk}"] = [0.0] * n
            return {"hourly": h}

        # 1. Empty ice_inputs -> past_days=92, forecast_days=7
        conn = get_connection()
        conn.execute("DELETE FROM ice_inputs WHERE spot_id='myaksa'")
        conn.commit()
        conn.close()

        recent_times = [(now_dt - datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(47, -1, -1)]
        with patch("services.ice_data.fetch_ice_weather", return_value=_make_raw(recent_times, t_val=-2.0)) as mock_fetch:
            self.assertTrue(ice_data.refresh_spot_ice_inputs(spot))
            mock_fetch.assert_called_once_with(spot["latitude"], spot["longitude"], past_days=92, forecast_days=7)

        # 2. Only recent data (<30d old) -> still past_days=92
        with patch("services.ice_data.fetch_ice_weather", return_value=_make_raw(recent_times, t_val=-2.5)) as mock_fetch:
            self.assertTrue(ice_data.refresh_spot_ice_inputs(spot))
            mock_fetch.assert_called_once_with(spot["latitude"], spot["longitude"], past_days=92, forecast_days=7)

        # 3. With history older than 30d in ice_inputs -> past_days=2, forecast_days=7 + preserves >30d rows
        old_time = (now_dt - datetime.timedelta(days=45)).strftime("%Y-%m-%dT%H:00")
        old_row = {"time": old_time, "t_air": 8.0, "wind": 3.0, "cloud": 50.0, "sw": 40.0, "snowfall_cm": 0.0, "rain_mm": 0.0}
        for mk in ice_data.ICE_MODELS:
            save_ice_inputs("myaksa", mk, [old_row])

        update_times = [(now_dt - datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(24, -1, -1)]
        with patch("services.ice_data.fetch_ice_weather", return_value=_make_raw(update_times, t_val=-6.5)) as mock_fetch:
            self.assertTrue(ice_data.refresh_spot_ice_inputs(spot))
            mock_fetch.assert_called_once_with(spot["latitude"], spot["longitude"], past_days=2, forecast_days=7)

        rows_after = get_ice_inputs("myaksa", "ecmwf_ifs025")
        self.assertEqual(rows_after[0]["time"], old_time)
        self.assertEqual(rows_after[-1]["t_air"], -6.5)  # recent hour overwritten cleanly

        # Clean myaksa after sub-test
        conn = get_connection()
        conn.execute("DELETE FROM ice_inputs WHERE spot_id='myaksa'")
        conn.execute("DELETE FROM ice_state WHERE spot_id='myaksa'")
        conn.commit()
        conn.close()

        # 4. update_all_ice_spots: 1s sleep between spots, stops on HTTP 429 and logs warning
        class _OkResp:
            status = 200
            def __init__(self, data):
                self._raw = json.dumps(data).encode("utf-8")
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        call_urls = []
        raw_ok = _make_raw(update_times, t_val=-4.0)

        def _urlopen_429_on_second(req, timeout=25):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            call_urls.append(url)
            if len(call_urls) == 1:
                return _OkResp(raw_ok)
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)

        mock_spots = [
            {"id": "tmp_i1_1", "name": "Tmp1", "latitude": 59.1, "longitude": 37.9, "ice": {"enabled": True, "depth_mixed_m": 2.0, "exposure": "closed", "current_risk": False}},
            {"id": "tmp_i1_2", "name": "Tmp2", "latitude": 59.2, "longitude": 38.0, "ice": {"enabled": True, "depth_mixed_m": 2.0, "exposure": "closed", "current_risk": False}},
            {"id": "tmp_i1_3", "name": "Tmp3", "latitude": 59.3, "longitude": 38.1, "ice": {"enabled": True, "depth_mixed_m": 2.0, "exposure": "closed", "current_risk": False}},
        ]
        try:
            with patch("services.ice_data.load_spots", return_value=mock_spots), \
                 patch("services.ice_data.urllib.request.urlopen", side_effect=_urlopen_429_on_second), \
                 patch("services.ice_data.time.sleep") as mock_sleep, \
                 self.assertLogs("ice_data", level="WARNING") as cm:
                res = ice_data.update_all_ice_spots(fetch_remote=True)
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM ice_inputs WHERE spot_id LIKE 'tmp_i1_%'")
            conn.execute("DELETE FROM ice_state WHERE spot_id LIKE 'tmp_i1_%'")
            conn.commit()
            conn.close()

        self.assertTrue(res["rate_limited"])
        self.assertEqual(res["updated"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(len(call_urls), 2)  # stopped immediately after 429 on 2nd spot without calling 3rd
        self.assertIn("past_days=92", call_urls[0])
        self.assertIn("forecast_days=7", call_urls[0])
        mock_sleep.assert_called_once_with(1.0)
        self.assertTrue(any("429" in msg for msg in cm.output))

    def test_get_all_ice_summaries_skips_ice_inputs_without_recent_reports(self):
        """Verifies /api/ice fast path: get_all_ice_summaries skips reading ice_inputs when no fresh reports exist."""
        conn = get_connection()
        has_state = conn.execute("SELECT COUNT(*) FROM ice_state WHERE spot_id='polyana'").fetchone()[0]
        conn.execute("DELETE FROM ice_reports WHERE spot_id='polyana'")
        conn.commit()
        conn.close()
        if has_state == 0:
            TestIceDataPipeline().test_fetch_parse_refresh_and_recompute_with_mocked_open_meteo()
            conn = get_connection()
            conn.execute("DELETE FROM ice_reports WHERE spot_id='polyana'")
            conn.commit()
            conn.close()

        polyana_spot = get_spot_by_id("polyana")
        with patch("services.ice_data.load_spots", return_value=[polyana_spot]), \
             patch("services.ice_data.get_ice_inputs") as mock_get_inputs, \
             patch("services.ice_data.get_station_temp_bias") as mock_bias:
            res = ice_data.get_all_ice_summaries()
            self.assertEqual(len(res["spots"]), 1)
            self.assertIsNotNone(res["spots"][0]["status"])
            mock_get_inputs.assert_not_called()
            mock_bias.assert_not_called()


if __name__ == "__main__":
    unittest.main()
