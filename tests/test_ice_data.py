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


if __name__ == "__main__":
    unittest.main()
