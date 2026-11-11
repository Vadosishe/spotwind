import os
import sys
import datetime
import tempfile
import unittest
from pathlib import Path

if "DB_PATH" not in os.environ or not os.environ["DB_PATH"].endswith("test.sqlite3"):
    _t_db = os.path.join(tempfile.mkdtemp(), "test.sqlite3")
    os.environ["DB_PATH"] = _t_db
os.environ.setdefault("VK_GROUP_TOKEN", "")

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from services.ice_service import (
    step_phase_a,
    step_phase_b,
    run_season,
    classify,
    _build_state,
    DISCLAIMER_TEXT,
)


class TestIcePhysicsAndClassify(unittest.TestCase):
    def setUp(self):
        self.closed_params = {
            "enabled": True,
            "depth_mixed_m": 2.0,
            "depth_surface_m": 0.5,
            "exposure": "closed",
            "current_risk": False,
            "k_s": 0.2,
        }
        self.open_params = {
            "enabled": True,
            "depth_mixed_m": 5.0,
            "depth_surface_m": 0.5,
            "exposure": "open",
            "current_risk": False,
            "k_s": 0.2,
        }

    def _run_const_weather(self, days: int, t_air: float = -10.0, wind: float = 3.0, cloud: float = 100.0, snowfall_per_day_cm: float = 0.0):
        cur = _build_state("2026-11-20T00:00", "B", 0.0, 0.0, 0.0, 0.0)
        sf_hour = snowfall_per_day_cm / 24.0
        for d in range(days):
            for h in range(24):
                hour = {
                    "time": f"2026-11-{20 + d:02d}T{h:02d}:00",
                    "t_air": t_air,
                    "wind": wind,
                    "cloud": cloud,
                    "sw": 0.0,
                    "snowfall_cm": sf_hour,
                    "rain_mm": 0.0,
                }
                cur = step_phase_b(cur, hour, self.closed_params)
        return cur

    def test_zubov_ice_growth_sanity_checks(self):
        """L1 Zubov differential growth checks: 1d, 10d, 30d at -10 C, snow insulation, clear vs cloudy cap."""
        # 1 day at -10 C, no snow -> 1.0..2.5 cm
        st_1d = self._run_const_weather(days=1, t_air=-10.0, wind=3.0, cloud=100.0)
        self.assertGreaterEqual(st_1d["h_eff_cm"], 1.0)
        self.assertLessEqual(st_1d["h_eff_cm"], 2.5)

        # 10 days at -10 C, no snow, cloudy -> 11..14 cm
        st_10d = self._run_const_weather(days=10, t_air=-10.0, wind=3.0, cloud=100.0)
        self.assertGreaterEqual(st_10d["h_eff_cm"], 11.0)
        self.assertLessEqual(st_10d["h_eff_cm"], 14.0)

        # 30 days at -10 C, no snow, cloudy -> 27..32 cm
        st_30d = self._run_const_weather(days=30, t_air=-10.0, wind=3.0, cloud=100.0)
        self.assertGreaterEqual(st_30d["h_eff_cm"], 27.0)
        self.assertLessEqual(st_30d["h_eff_cm"], 32.0)

        # 30 days with 1 cm/day snow -> significantly thinner than bare ice
        st_snow_30d = self._run_const_weather(days=30, t_air=-10.0, wind=3.0, cloud=100.0, snowfall_per_day_cm=1.0)
        self.assertLess(st_snow_30d["h_eff_cm"], st_30d["h_eff_cm"] * 0.75)

        # Clear sky (cloud=0) vs cloudy (cloud=100) over 10 days -> more, but by <= 30%
        st_clear_10d = self._run_const_weather(days=10, t_air=-10.0, wind=3.0, cloud=0.0)
        self.assertGreater(st_clear_10d["h_eff_cm"], st_10d["h_eff_cm"])
        self.assertLessEqual(st_clear_10d["h_eff_cm"], st_10d["h_eff_cm"] * 1.30)

    def test_thaw_reduces_thickness_and_melts_back_to_phase_a(self):
        """Warm weather + rain melts snow -> white ice -> black ice, and eventually resets to Phase A (T_w=0.5)."""
        st = _build_state("2026-04-01T00:00", "B", 0.0, 0.04, 0.02, 0.03)
        warm_hour = {"time": "2026-04-01T12:00", "t_air": 8.0, "wind": 5.0, "cloud": 20.0, "sw": 300.0, "snowfall_cm": 0.0, "rain_mm": 2.0}

        after_1h = step_phase_b(st, warm_hour, self.closed_params)
        self.assertLess(after_1h["h_s"], st["h_s"])  # Snow melts first

        # Run multiple warm hours until complete meltout
        cur = st
        for h in range(72):
            cur = step_phase_b(cur, {**warm_hour, "time": f"2026-04-02T{h % 24:02d}:00"}, self.closed_params)
            if cur["phase"] == "A":
                break
        self.assertEqual(cur["phase"], "A")
        self.assertEqual(cur["t_w"], 0.5)
        self.assertEqual(cur["h_eff_cm"], 0.0)

    def test_hydrostatic_flooding_converts_excess_snow_to_white_ice(self):
        """Heavy snow on thin ice creates white ice and triggers slush flooding note."""
        st = _build_state("2026-12-01T00:00", "B", 0.0, 0.04, 0.0, 0.08)
        hour = {"time": "2026-12-01T01:00", "t_air": -5.0, "wind": 2.0, "cloud": 100.0, "sw": 0.0, "snowfall_cm": 1.0, "rain_mm": 0.0}
        after = step_phase_b(st, hour, self.closed_params)
        self.assertGreater(after["h_white"], 0.0)
        self.assertTrue(after["slush_flooding"])

        status = classify(after, reports=[], params=self.closed_params)
        self.assertIsNotNone(status["slush_note"])
        self.assertIn("наледь", status["slush_note"].lower())

    def test_water_cooling_stratification_above_vs_below_4c(self):
        """Water > 4 C in strong wind cools noticeably slower than water < 4 C in calm (D_eff = 0.5m vs 5.0m)."""
        hour_windy = {"time": "2026-10-15T12:00", "t_air": -2.0, "wind": 6.0, "cloud": 50.0, "sw": 0.0}
        hour_calm = {"time": "2026-11-10T12:00", "t_air": -2.0, "wind": 1.0, "cloud": 50.0, "sw": 0.0}

        st_warm = _build_state("2026-10-15T11:00", "A", 6.0, 0.0, 0.0, 0.0)
        st_cold = _build_state("2026-11-10T11:00", "A", 2.0, 0.0, 0.0, 0.0)

        st_warm_next = step_phase_a(st_warm, hour_windy, self.open_params)
        st_cold_next = step_phase_a(st_cold, hour_calm, self.open_params)

        drop_warm = st_warm["t_w"] - st_warm_next["t_w"]
        drop_cold = st_cold["t_w"] - st_cold_next["t_w"]
        self.assertGreater(drop_warm, 0.0)
        self.assertGreater(drop_cold, drop_warm * 2.0)

    def test_freeze_up_waits_for_6h_calm_and_shuga_on_wind(self):
        """T_w <= 0.05 waits in 'shuga' during wind and transitions to 'B' only after 6 consecutive calm cold hours."""
        st = _build_state("2026-11-15T00:00", "A", 0.04, 0.0, 0.0, 0.0, calm_cold_streak=0)
        windy_cold = {"time": "2026-11-15T01:00", "t_air": -5.0, "wind": 6.0, "cloud": 80.0, "sw": 0.0}
        s1 = step_phase_a(st, windy_cold, self.closed_params)
        self.assertEqual(s1["phase"], "shuga")
        self.assertEqual(s1["h_eff_cm"], 0.0)

        cur = s1
        for h in range(5):
            calm_cold = {"time": f"2026-11-15T{h + 2:02d}:00", "t_air": -5.0, "wind": 2.0, "cloud": 80.0, "sw": 0.0}
            cur = step_phase_a(cur, calm_cold, self.closed_params)
            self.assertEqual(cur["phase"], "shuga")

        # 6th consecutive calm hour with T_a < -1 triggers freeze-up (Phase B)
        cur = step_phase_a(cur, {"time": "2026-11-15T07:00", "t_air": -5.0, "wind": 2.0, "cloud": 80.0, "sw": 0.0}, self.closed_params)
        self.assertEqual(cur["phase"], "B")
        self.assertGreater(cur["h_eff_cm"], 0.0)

    def test_report_assimilation_overwrites_state_and_continues(self):
        """Human thickness report overwrites phase and thicknesses and model advances from there."""
        inputs = [
            {"time": f"2026-11-25T{h:02d}:00", "t_air": -8.0, "wind": 2.5, "cloud": 90.0, "sw": 0.0, "snowfall_cm": 0.0, "rain_mm": 0.0}
            for h in range(10)
        ]
        rep_dt = datetime.datetime(2026, 11, 25, 4, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
        reports = [{
            "reported_at": int(rep_dt.timestamp()),
            "kind": "thickness",
            "value": 7.0,    # total 7 cm (< model + 8 cm threshold)
            "value2": 2.0,   # white 2 cm -> black 5 cm -> eff = 6 cm
            "value3": 0.0,   # snow 0 cm
        }]
        # Without reports starting from warm water T_w=5
        init_warm = _build_state("2026-11-25T00:00", "A", 5.0, 0.0, 0.0, 0.0)
        hist_no_rep = run_season(inputs, self.closed_params, reports=[], initial_state=init_warm)
        self.assertEqual(hist_no_rep[-1]["phase"], "A")

        # With report at 04:00 -> jumps directly to Phase B (5 cm black + 2 cm white) and keeps growing until 09:00
        hist_with_rep = run_season(inputs, self.closed_params, reports=reports, initial_state=init_warm)
        self.assertEqual(hist_with_rep[4]["phase"], "B")
        self.assertAlmostEqual(hist_with_rep[4]["h_black_cm"], 5.0, places=1)
        self.assertAlmostEqual(hist_with_rep[4]["h_white_cm"], 2.0, places=1)
        self.assertAlmostEqual(hist_with_rep[4]["h_eff_cm"], 6.0, places=1)
        self.assertGreater(hist_with_rep[-1]["h_eff_cm"], 6.0)

    def test_classify_never_green_without_fresh_valid_report(self):
        """Status is NEVER green without fresh report, expires on >3d or >6h thaw, and blocked by current_risk."""
        now_dt = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
        now_ts = int(now_dt.timestamp())
        thick_state = _build_state("2026-12-10T12:00", "B", 0.0, 0.20, 0.0, 0.0)

        # 1. No report -> yellow ("Модель: лёд держит")
        st_no_rep = classify(thick_state, reports=[], params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_no_rep["code"], "model_ready")
        self.assertEqual(st_no_rep["color"], "yellow")
        self.assertNotEqual(st_no_rep["emoji"], "🟢")
        self.assertEqual(st_no_rep["disclaimer"], DISCLAIMER_TEXT)

        # 2. Report older than 3 days -> yellow
        old_rep = [{"reported_at": now_ts - 4 * 86400, "kind": "thickness", "value": 18.0}]
        st_old = classify(thick_state, reports=old_rep, params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_old["color"], "yellow")
        self.assertNotEqual(st_old["emoji"], "🟢")

        # 3. Fresh report invalidated by > 6h of T_a > 0 -> yellow
        rep_ts = now_ts - 12 * 3600
        fresh_rep = [{"reported_at": rep_ts, "kind": "thickness", "value": 18.0}]
        thaw_inputs = [
            {"time": (now_dt - datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00"), "t_air": 2.0}
            for h in range(7)
        ]
        st_thaw = classify(thick_state, reports=fresh_rep, params=self.closed_params, now_ts=now_ts, inputs=thaw_inputs)
        self.assertEqual(st_thaw["color"], "yellow")
        self.assertNotEqual(st_thaw["emoji"], "🟢")

        # 4. Fresh report >= 15 cm (with photo) with current_risk=True -> stays yellow
        photo_rep = [{"reported_at": rep_ts, "peer_id": 101, "kind": "thickness", "value": 18.0, "photo_url": "/media/ice/1.jpg"}]
        risk_params = {**self.closed_params, "current_risk": True}
        st_risk = classify(thick_state, reports=photo_rep, params=risk_params, now_ts=now_ts)
        self.assertEqual(st_risk["color"], "yellow")
        self.assertNotEqual(st_risk["emoji"], "🟢")

        # 5. L2 Case (1a/1b): 1 unphotographed report >= 15 -> stays yellow; photo OR 2 authors <48h -> GREEN
        unphoto_rep = [{"reported_at": rep_ts, "peer_id": 101, "kind": "thickness", "value": 18.0}]
        self.assertEqual(classify(thick_state, reports=unphoto_rep, params=self.closed_params, now_ts=now_ts)["color"], "yellow")

        same_author_2 = [
            {"reported_at": rep_ts - 3600, "peer_id": 101, "kind": "thickness", "value": 16.0},
            {"reported_at": rep_ts, "peer_id": 101, "kind": "thickness", "value": 18.0},
        ]
        self.assertEqual(classify(thick_state, reports=same_author_2, params=self.closed_params, now_ts=now_ts)["color"], "yellow")

        too_far_2 = [
            {"reported_at": rep_ts - 50 * 3600, "peer_id": 101, "kind": "thickness", "value": 16.0},
            {"reported_at": rep_ts, "peer_id": 202, "kind": "thickness", "value": 18.0},
        ]
        self.assertEqual(classify(thick_state, reports=too_far_2, params=self.closed_params, now_ts=now_ts)["color"], "yellow")

        two_authors_48h = [
            {"reported_at": rep_ts - 10 * 3600, "peer_id": 101, "kind": "thickness", "value": 16.0},
            {"reported_at": rep_ts, "peer_id": 202, "kind": "thickness", "value": 18.0},
        ]
        st_two = classify(thick_state, reports=two_authors_48h, params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_two["code"], "snowkite_ready")
        self.assertEqual(st_two["emoji"], "🟢")

        st_green = classify(thick_state, reports=photo_rep, params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_green["code"], "snowkite_ready")
        self.assertEqual(st_green["color"], "green")
        self.assertEqual(st_green["emoji"], "🟢")

    def test_divergent_report_not_assimilated_until_corroborated(self):
        """L2 Case 2: outlier > 2x model and +8 cm is NOT applied automatically, returns divergent status."""
        init_thin = _build_state("2026-11-25T00:00", "B", 0.0, 0.05, 0.0, 0.0)
        inputs = [
            {"time": f"2026-11-25T{h:02d}:00", "t_air": -2.0, "wind": 2.0, "cloud": 100.0, "sw": 0.0, "snowfall_cm": 0.0, "rain_mm": 0.0}
            for h in range(12)
        ]
        rep_dt = datetime.datetime(2026, 11, 25, 6, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
        rep_ts = int(rep_dt.timestamp())
        now_ts = int((rep_dt + datetime.timedelta(hours=5)).timestamp())

        outlier = [{"id": 77, "reported_at": rep_ts, "peer_id": 111, "kind": "thickness", "value": 20.0}]
        hist = run_season(inputs, self.closed_params, reports=outlier, initial_state=init_thin)
        # Model should NOT jump to 20 cm — remains near ~5 cm
        self.assertLess(hist[-1]["h_eff_cm"], 7.0)
        self.assertIn("divergent_report", hist[-1])

        st_div = classify(hist[-1], reports=outlier, params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_div["code"], "discrepant_report")
        self.assertIn("расходится с моделью", st_div["label"].lower())

        # Second independent author confirms 19 cm within 48h -> assimilated and verified
        two_reps = [
            {"id": 77, "reported_at": rep_ts, "peer_id": 111, "kind": "thickness", "value": 20.0},
            {"id": 78, "reported_at": rep_ts + 3600, "peer_id": 222, "kind": "thickness", "value": 19.0},
        ]
        hist_corr = run_season(inputs, self.closed_params, reports=two_reps, initial_state=init_thin)
        self.assertGreaterEqual(hist_corr[-1]["h_eff_cm"], 19.0)
        st_ok = classify(hist_corr[-1], reports=two_reps, params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_ok["code"], "snowkite_ready")
        self.assertEqual(st_ok["emoji"], "🟢")

    def test_spots_json_ice_config(self):
        """Verifies Step 2: water spots have valid 'ice' blocks and land spot airport_cherepovets does not."""
        from config import load_spots
        spots = load_spots()
        self.assertEqual(len(spots), 19)
        by_id = {s["id"]: s for s in spots}
        self.assertNotIn("ice", by_id["airport_cherepovets"])
        for sid, s in by_id.items():
            if sid == "airport_cherepovets":
                continue
            self.assertIn("ice", s)
            ic = s["ice"]
            self.assertTrue(ic["enabled"])
            self.assertIn(ic["exposure"], ("closed", "open"))
            expected_depth = 2.0 if ic["exposure"] == "closed" else 5.0
            self.assertEqual(ic["depth_mixed_m"], expected_depth)
            self.assertEqual(ic["depth_surface_m"], 0.5)
            self.assertIsInstance(ic["current_risk"], bool)

if __name__ == "__main__":
    unittest.main()
