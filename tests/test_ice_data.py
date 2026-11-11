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
        now_msk = datetime.datetime(2026, 11, 20, 12, 0)
        start_msk = datetime.datetime(2026, 8, 25, 0, 0)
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

        # Verify lifespan registers ice_monitor job
        with patch("app.run_initial_sync"):
            with TestClient(app):
                job_ids = [j.id for j in scheduler.get_jobs()]
                self.assertIn("ice_monitor", job_ids)


if __name__ == "__main__":
    unittest.main()
