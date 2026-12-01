import os
import tempfile

if "DB_PATH" not in os.environ or not os.environ["DB_PATH"].endswith("test.sqlite3"):
    _t_db = os.path.join(tempfile.mkdtemp(), "test.sqlite3")
    os.environ["DB_PATH"] = _t_db
os.environ["VK_GROUP_TOKEN"] = ""
os.environ["INTERNAL_PUSH_TOKEN"] = "test_internal_token"

import sys
import unittest
from unittest.mock import patch, MagicMock
from pathlib import Path
import datetime

# Ensure project root is in sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from fastapi.testclient import TestClient
from app import app
from config import get_spot_by_id
from db import (
    init_db,
    save_water_level,
    get_latest_water_level,
    get_water_level_history,
    get_connection,
    save_station_readings_batch
)
from services.water_level_service import (
    fetch_water_level_online,
    parse_water_level_html,
    get_water_level_summary,
    format_water_level_bot_message,
    NPU_RYBINSK_M
)
from services.vk_bot import (
    format_clothing_advice,
    format_current_reading_text,
    format_core_spots_summary,
    handle_message
)

class TestWaterLevelService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def test_mock_online_parser(self):
        sample_html = """
        <html>
        <body>
            <div class="date">Данные за 08 октября 2026 года</div>
            <div class="param">
                <span class="label">Уровень воды</span>
                <span class="value">10040 см (-5)</span>
            </div>
        </body>
        </html>
        """
        mock_resp = MagicMock()
        mock_resp.read.return_value = sample_html.encode('utf-8')
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp):
            res = fetch_water_level_online()
            self.assertIsNotNone(res)
            self.assertEqual(res["date"], "2026-10-08")
            self.assertEqual(res["level_cm"], 10040)
            self.assertEqual(res["level_m"], 100.40)
            self.assertEqual(res["delta_24h_cm"], -5)

    def test_water_level_sanity_bounds_and_future_date(self):
        """Verifies P1.8: rejects water levels outside 9600-10450 cm and rejects future dates."""
        # 1. Level too low (< 9600) -> rejected
        html_low = '<div class="param"><span>Уровень</span> 9500 см</div>'
        self.assertIsNone(parse_water_level_html(html_low))

        # 2. Level too high (> 10450) -> rejected
        html_high = '<div class="param"><span>Уровень</span> 10500 см</div>'
        self.assertIsNone(parse_water_level_html(html_high))

        # 3. Valid level (10150 cm) -> accepted
        html_valid = '<div class="param"><span>Уровень</span> 10150 см (+3)</div>'
        res_valid = parse_water_level_html(html_valid)
        self.assertIsNotNone(res_valid)
        self.assertEqual(res_valid["level_cm"], 10150)
        self.assertEqual(res_valid["delta_24h_cm"], 3)

        # 4. Future date -> rejected, falls back to today
        html_future = '<div class="date">01 января 2099</div><div class="param"><span>Уровень</span> 10040 см</div>'
        res_future = parse_water_level_html(html_future)
        self.assertIsNotNone(res_future)
        self.assertNotEqual(res_future["date"], "2099-01-01")

    def test_modern_allrivers_gauge_metrics_parser(self):
        """Verifies parser handles new AllRivers HTML (gauge-metrics, 3-letter month, time tag)."""
        today = datetime.date.today()
        y_str = today.strftime("%Y-%m-%d")
        sample_modern_html = f"""
        <header>
            <time datetime="{y_str}T08:00:00+03:00"><i class="fa-regular fa-clock"></i>17 ноя 2026</time>
        </header>
        <div class="gauge-metrics">
            <a class="gauge-metric gauge-metric--primary" href="/gauge/sheksna_cherepovec/waterlevel">
                <span class="gauge-metric__label">Уровень воды</span>
                <strong>10046 <small>см</small></strong>
                <span class="gauge-metric__change is-up"><i class="fa-solid fa-arrow-trend-up"></i>+7 см за сутки</span>
            </a>
        </div>
        """
        parsed = parse_water_level_html(sample_modern_html)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["level_cm"], 10046)
        self.assertEqual(parsed["level_m"], 100.46)
        self.assertEqual(parsed["delta_24h_cm"], 7)
        self.assertEqual(parsed["date"], y_str)

        # Also test text-only 3-letter Russian month when <time> tag is omitted
        html_abbr = """
        <header>17 ноя 2025</header>
        <div class="gauge-metrics">
            <strong>10035 <small>см</small></strong>
            <span class="gauge-metric__change">-3 см за сутки</span>
        </div>
        """
        parsed_abbr = parse_water_level_html(html_abbr)
        self.assertIsNotNone(parsed_abbr)
        self.assertEqual(parsed_abbr["level_cm"], 10035)
        self.assertEqual(parsed_abbr["delta_24h_cm"], -3)
        self.assertEqual(parsed_abbr["date"], "2025-11-17")

    def test_get_water_level_summary_calculations(self):
        today = datetime.date.today()
        d_today = today.isoformat()
        d_7d = (today - datetime.timedelta(days=7)).isoformat()
        d_30d = (today - datetime.timedelta(days=30)).isoformat()

        save_water_level(d_30d, 10100, 101.00, +2, "Test")
        save_water_level(d_7d, 10060, 100.60, -3, "Test")
        save_water_level(d_today, 10040, 100.40, -5, "Test")

        summary = get_water_level_summary()
        self.assertEqual(summary["level_m"], 100.40)
        self.assertEqual(summary["level_cm"], 10040)
        self.assertEqual(summary["delta_24h_cm"], -5)
        self.assertEqual(summary["npu_m"], 101.81)
        self.assertAlmostEqual(summary["npu_diff_m"], -1.41, places=2)
        self.assertEqual(summary["trend"], "falling")
        self.assertEqual(summary["trend_icon"], "🔻")
        # Check delta calculations: 10040 - 10060 = -20
        self.assertEqual(summary["delta_7d_cm"], -20)
        # 10040 - 10100 = -60
        self.assertEqual(summary["delta_30d_cm"], -60)
        # Advice for level < 101.0 should mention shallow water / hydrofoil caution
        self.assertIn("гидрофойл", summary["advice"].lower())

    def test_format_water_level_bot_message(self):
        msg = format_water_level_bot_message()
        self.assertIn("Уровень Рыбинского водохранилища", msg)
        self.assertIn("м БС", msg)
        self.assertIn("За сутки", msg)
        self.assertIn("За 7 дней", msg)
        self.assertIn("За 30 дней", msg)
        self.assertIn("Обстановка на спотах", msg)


class TestClothingAdvice(unittest.TestCase):
    def test_sub_zero_weather(self):
        res = format_clothing_advice(temp_c=-4.0, wind_speed=12.0)
        self.assertIn("Одежда", res)
        self.assertIn("Зимний экип", res)
        self.assertIn("сноукайт", res.lower())

    def test_near_freezing_weather(self):
        res = format_clothing_advice(temp_c=2.0, wind_speed=8.0)
        self.assertIn("Одежда", res)
        self.assertIn("пуховик", res.lower())
        self.assertIn("5/4", res)

    def test_cool_weather(self):
        # 8C with calm wind (2 m/s) -> ref_t ~ 8C -> Demiseason jacket
        res = format_clothing_advice(temp_c=8.0, wind_speed=2.0)
        self.assertIn("Демисезонная куртка", res)

    def test_mild_weather(self):
        # 12C with light wind -> windbreaker / hoodie
        res = format_clothing_advice(temp_c=12.0, wind_speed=2.0)
        self.assertIn("Ветровка", res)

    def test_warm_summer_weather(self):
        res = format_clothing_advice(temp_c=24.0, wind_speed=6.0)
        self.assertIn("Футболка", res)
        self.assertIn("лайкра", res.lower())


class TestDatabaseAndHumidity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def test_humidity_column_exists_and_stores_data(self):
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(station_readings)")
            cols = [row[1] for row in cursor.fetchall()]
            self.assertIn("humidity", cols, "humidity column must exist on station_readings table")
        finally:
            conn.close()

        # Test batch insert with humidity
        now_ts = int(datetime.datetime.now().timestamp())
        test_readings = [{
            "timestamp": now_ts,
            "wind_avg": 7.5,
            "wind_max": 10.2,
            "wind_min": 5.1,
            "wind_dir": 180,
            "temperature": 15.5,
            "humidity": 78.0,
            "pressure": 1013.2
        }]
        save_station_readings_batch("0340", test_readings)

        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT temperature, humidity FROM station_readings WHERE station_id = '0340' AND timestamp = ?", (now_ts,))
            row = cursor.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 15.5)
            self.assertEqual(row[1], 78.0)
        finally:
            conn.close()


class TestVkBotMessages(unittest.TestCase):
    def test_format_current_reading_text_with_sensor_temp(self):
        spot = get_spot_by_id("polyana")
        reading = {
            "wind_avg": 8.0,
            "wind_max": 11.5,
            "wind_min": 6.0,
            "wind_dir": 190,
            "temperature": 14.0,
            "timestamp": int(datetime.datetime.now().timestamp()),
            "is_stale": False
        }
        text = format_current_reading_text(spot, reading)
        self.assertIn("Поляна", text)
        self.assertIn("8.0 м/с", text)
        self.assertIn("14.0°C", text)
        self.assertIn("Одежда", text)

    @patch("services.vk_bot.update_spot_forecast")
    def test_format_core_spots_summary_includes_water(self, mock_fc):
        mock_fc.return_value = [{
            "consensus": {
                "wind_speed": 5.0,
                "wind_gust": 7.0,
                "wind_dir": 180,
                "temperature": 12.0
            }
        }]
        summary_text = format_core_spots_summary()
        self.assertIn("СВОДКА", summary_text)
        self.assertIn("Уровень Рыбинского вдхр", summary_text)
        self.assertIn("100.", summary_text)

    def test_bot_handle_message_commands(self):
        vk_mock = MagicMock()
        upload_mock = MagicMock()

        # /уровень command
        handle_message(vk_mock, upload_mock, {"peer_id": 12345, "text": "/уровень"})
        self.assertTrue(vk_mock.messages.send.called)
        sent_msg = vk_mock.messages.send.call_args[1].get("message", "")
        self.assertIn("Уровень Рыбинского водохранилища", sent_msg)

        # alias 'вода'
        vk_mock.reset_mock()
        handle_message(vk_mock, upload_mock, {"peer_id": 12345, "text": "вода"})
        self.assertTrue(vk_mock.messages.send.called)
        sent_msg = vk_mock.messages.send.call_args[1].get("message", "")
        self.assertIn("Уровень Рыбинского водохранилища", sent_msg)

        # /помощь
        vk_mock.reset_mock()
        handle_message(vk_mock, upload_mock, {"peer_id": 12345, "text": "/помощь"})
        self.assertTrue(vk_mock.messages.send.called)
        sent_msg = vk_mock.messages.send.call_args[1].get("message", "")
        self.assertIn("/уровень", sent_msg)


class TestFastApiEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_water_level_endpoints(self):
        for path in ["/api/water-level", "/api/water_level"]:
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertIn("level_m", data)
            self.assertIn("delta_24h_cm", data)
            self.assertIn("npu_m", data)
            self.assertIn("advice", data)

    @patch("services.cherepovets_summary.get_cherepovets_summary")
    def test_cherepovets_summary_endpoint(self, mock_summary):
        mock_summary.return_value = {
            "status": {"level": "green", "title": "Отличный катальный день"},
            "best_window": {"window_str": "12:00 - 18:00"},
            "human_verdict": "Каталка огонь"
        }
        r = self.client.get("/api/cherepovets/summary")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("status", data)
        self.assertIn("best_window", data)

    def test_main_page_badge(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.text
        self.assertIn("waterLevelBadge", html)
        self.assertIn("execWaterLevel", html)
        self.assertIn("execWaterDelta", html)
        self.assertIn("loadWaterLevel", html)


if __name__ == "__main__":
    unittest.main()
