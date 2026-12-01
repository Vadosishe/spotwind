import os
import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

if "DB_PATH" not in os.environ or not os.environ["DB_PATH"].endswith("test.sqlite3"):
    _t_db = os.path.join(tempfile.mkdtemp(), "test.sqlite3")
    os.environ["DB_PATH"] = _t_db
os.environ.setdefault("VK_GROUP_TOKEN", "")

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import init_db, get_user_subscriptions, remove_user_subscription, get_connection
from services.vk_bot import handle_message, get_main_keyboard, _parse_sub_deeplink


class TestVkBotImprovements(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        conn = get_connection()
        conn.execute("DELETE FROM subscriptions WHERE peer_id >= 900000")
        conn.execute("DELETE FROM user_settings WHERE peer_id >= 900000")
        conn.commit()
        conn.close()

    def test_compact_4_row_main_keyboard(self):
        kb = json.loads(get_main_keyboard())
        self.assertEqual(len(kb["buttons"]), 4)
        flat_labels = [btn["action"]["label"] for row in kb["buttons"] for btn in row]
        self.assertIn("🧊 Лёд и вода", flat_labels)
        self.assertIn("⚙️ Мой спот", flat_labels)
        self.assertIn("🔔 Подписки", flat_labels)

    def test_deeplink_handles_spot_ids_with_underscores(self):
        vk = MagicMock()
        up = MagicMock()

        sp, spd = _parse_sub_deeplink("sub_sheksna_city_7.5")
        self.assertEqual(sp["id"], "sheksna_city")
        self.assertEqual(spd, 7.5)

        sp2, spd2 = _parse_sub_deeplink("sub_velikoe_yakhrobol")
        self.assertEqual(sp2["id"], "velikoe_yakhrobol")
        self.assertEqual(spd2, 6.8)

        handle_message(vk, up, {"object": {"message": {"peer_id": 900001, "from_id": 900001, "text": "", "ref": "sub_sheksna_city_7.5"}}})
        subs = get_user_subscriptions(900001)
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["spot_id"], "sheksna_city")
        self.assertEqual(subs[0]["threshold"], 7.5)

    def test_subscribe_polyana_and_unsubscribe_single_spot(self):
        vk = MagicMock()
        up = MagicMock()

        handle_message(vk, up, {"object": {"message": {"peer_id": 900002, "from_id": 900002, "text": "/подписка поляна"}}})
        handle_message(vk, up, {"object": {"message": {"peer_id": 900002, "from_id": 900002, "text": "/подписка мякса 8.0"}}})
        subs = {s["spot_id"]: s["threshold"] for s in get_user_subscriptions(900002)}
        self.assertEqual(subs, {"polyana": 6.8, "myaksa": 8.0})

        # Per-spot unsubscribe removes only myaksa
        handle_message(vk, up, {"object": {"message": {"peer_id": 900002, "from_id": 900002, "text": "/отписка мякса"}}})
        subs_after = get_user_subscriptions(900002)
        self.assertEqual([s["spot_id"] for s in subs_after], ["polyana"])

        # Full unsubscribe without spot clears all
        handle_message(vk, up, {"object": {"message": {"peer_id": 900002, "from_id": 900002, "text": "/отписка"}}})
        self.assertEqual(get_user_subscriptions(900002), [])

    def test_user_default_spot_and_weight_affect_commands(self):
        vk = MagicMock()
        up = MagicMock()

        handle_message(vk, up, {"object": {"message": {"peer_id": 900003, "from_id": 900003, "text": "/мой_спот мякса"}}})
        self.assertIn("Мякса", vk.messages.send.call_args.kwargs["message"])

        handle_message(vk, up, {"object": {"message": {"peer_id": 900003, "from_id": 900003, "text": "/вес 92"}}})
        self.assertIn("92 кг", vk.messages.send.call_args.kwargs["message"])

        with patch("services.vk_bot.get_latest_station_reading", return_value=None), \
             patch("services.vk_formatters.get_latest_station_reading", return_value=None), \
             patch("services.vk_formatters.update_spot_forecast", return_value=[{"consensus": {"wind_speed": 7.5, "wind_gust": 9.5, "wind_dir": 200, "temperature": 5.0}}]):
            handle_message(vk, up, {"object": {"message": {"peer_id": 900003, "from_id": 900003, "text": "/ветер"}}})
            msg_w = vk.messages.send.call_args.kwargs["message"]
            self.assertIn("Мякса", msg_w)

        with patch("services.vk_bot.get_latest_station_reading", return_value=None), \
             patch("services.vk_bot.update_spot_forecast", return_value=[{"consensus": {"wind_speed": 8.0, "wind_gust": 10.0, "wind_dir": 200}}]):
            handle_message(vk, up, {"object": {"message": {"peer_id": 900003, "from_id": 900003, "text": "/снаряга"}}})
            msg_g = vk.messages.send.call_args.kwargs["message"]
            self.assertIn("Мякса", msg_g)
            self.assertIn("92 кг", msg_g)

    def test_no_old_ip_or_markdown_links_in_bot_messages(self):
        vk = MagicMock()
        up = MagicMock()

        handle_message(vk, up, {"object": {"message": {"peer_id": 900004, "from_id": 900004, "text": "/радар"}}})
        msg_radar = vk.messages.send.call_args.kwargs["message"]
        self.assertIn("https://wind.cross-roads.pro/#radar", msg_radar)
        self.assertNotIn("203.0.113.20", msg_radar)

        with patch("services.cherepovets_summary.get_cherepovets_summary", return_value={
            "status": {"title": "ТЕСТ"},
            "best_window": {"window_str": "12:00 - 15:00", "peak_speed": 8.0, "peak_gust": 10.0, "dominant_direction": "ЮЗ"},
            "spot_recommendations": {"top": [{"name": "Поляна"}], "danger": [], "caution": []},
            "gear": {"kite_twintip": "12 м²", "wingfoil": "5.0 м²"},
            "confidence": {"label": "Высокая"},
            "human_verdict": "Ок",
        }):
            handle_message(vk, up, {"object": {"message": {"peer_id": 900004, "from_id": 900004, "text": "/сводка"}}})
            msg_sum = vk.messages.send.call_args.kwargs["message"]
            self.assertIn("https://wind.cross-roads.pro", msg_sum)
            self.assertNotIn("203.0.113.20", msg_sum)

        # Group chat redirect uses plain VK URL without raw Markdown syntax
        handle_message(vk, up, {"object": {"message": {"peer_id": 2000000099, "from_id": 900004, "text": "/подписка"}}})
        msg_chat = vk.messages.send.call_args.kwargs["message"]
        self.assertIn("https://vk.me/club241288987", msg_chat)
        self.assertNotIn("](https://", msg_chat)

        remove_user_subscription(900001)

    def test_inline_payloads_show_ice_water_level_and_default_spot(self):
        vk = MagicMock()
        up = MagicMock()

        handle_message(vk, up, {"object": {"message": {"peer_id": 900005, "from_id": 900005, "text": "", "payload": json.dumps({"action": "show_water_level"})}}})
        self.assertIn("Рыбинск", vk.messages.send.call_args.kwargs["message"])

        with patch("services.vk_bot.get_spot_ice_detail", return_value={"enabled": False, "spot_name": "Аэропорт", "message": "отключён"}):
            handle_message(vk, up, {"object": {"message": {"peer_id": 900005, "from_id": 900005, "text": "", "payload": json.dumps({"action": "show_ice", "spot_id": "airport_cherepovets"})}}})
            self.assertIn("отключён", vk.messages.send.call_args.kwargs["message"])

        handle_message(vk, up, {"object": {"message": {"peer_id": 900005, "from_id": 900005, "text": "", "payload": json.dumps({"action": "set_default_spot", "spot_id": "koprino"})}}})
        self.assertIn("Бухта Коприно", vk.messages.send.call_args.kwargs["message"])


if __name__ == "__main__":
    unittest.main()
