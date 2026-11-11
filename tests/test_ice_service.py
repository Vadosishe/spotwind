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

    def test_ice_growth_5cm_no_snow_and_snow_insulation(self):
        """Sanity check: -10 C, 3 m/s, cloudy, 5 cm without snow -> 3-4 cm/day; 10 cm snow -> much slower."""
        st_no_snow = _build_state("2026-11-20T00:00", "B", 0.0, 0.05, 0.0, 0.0)
        hour = {"time": "2026-11-20T01:00", "t_air": -10.0, "wind": 3.0, "cloud": 100.0, "sw": 0.0, "snowfall_cm": 0.0, "rain_mm": 0.0}

        cur = st_no_snow
        for h in range(24):
            cur = step_phase_b(cur, {**hour, "time": f"2026-11-20T{h:02d}:00"}, self.closed_params)
        growth_no_snow_cm = (cur["h_black"] - 0.05) * 100.0
        self.assertGreaterEqual(growth_no_snow_cm, 3.0)
        self.assertLessEqual(growth_no_snow_cm, 4.2)

        # On 1h step at 5 cm with 10 cm snow (insulation effect before hydrostatic flooding), dh_black is >5x slower
        s1_clean = step_phase_b(st_no_snow, hour, self.closed_params)
        s1_snow = step_phase_b(_build_state("2026-11-20T00:00", "B", 0.0, 0.05, 0.0, 0.10), hour, self.closed_params)
        self.assertGreater((s1_clean["h_black"] - 0.05), (s1_snow["h_black"] - 0.05) * 5.0)
        self.assertTrue(s1_snow["slush_flooding"])  # 10 cm snow floods on 5 cm ice

        # Over 24h on non-flooding ice (40 cm with 0 vs 10 cm snow): effective growth is >2.5x slower (and >5x slower on 5 cm)
        thick_clean = _build_state("2026-12-20T00:00", "B", 0.0, 0.40, 0.0, 0.0)
        thick_snow = _build_state("2026-12-20T00:00", "B", 0.0, 0.40, 0.0, 0.10)
        for h in range(24):
            thick_clean = step_phase_b(thick_clean, {**hour, "time": f"2026-12-20T{h:02d}:00"}, self.closed_params)
            thick_snow = step_phase_b(thick_snow, {**hour, "time": f"2026-12-20T{h:02d}:00"}, self.closed_params)
        d_clean = thick_clean["h_eff_cm"] - 40.0
        d_snow = thick_snow["h_eff_cm"] - 40.0
        self.assertGreater(d_clean, d_snow * 2.5)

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
            "value": 16.0,   # total 16 cm
            "value2": 4.0,   # white 4 cm -> black 12 cm -> eff = 14 cm
            "value3": 0.0,   # snow 0 cm
        }]
        # Without reports starting from warm water T_w=5
        init_warm = _build_state("2026-11-25T00:00", "A", 5.0, 0.0, 0.0, 0.0)
        hist_no_rep = run_season(inputs, self.closed_params, reports=[], initial_state=init_warm)
        self.assertEqual(hist_no_rep[-1]["phase"], "A")

        # With report at 04:00 -> jumps directly to Phase B (12 cm black + 4 cm white) and keeps growing until 09:00
        hist_with_rep = run_season(inputs, self.closed_params, reports=reports, initial_state=init_warm)
        self.assertEqual(hist_with_rep[4]["phase"], "B")
        self.assertAlmostEqual(hist_with_rep[4]["h_black_cm"], 12.0, places=1)
        self.assertAlmostEqual(hist_with_rep[4]["h_white_cm"], 4.0, places=1)
        self.assertAlmostEqual(hist_with_rep[4]["h_eff_cm"], 14.0, places=1)
        self.assertGreater(hist_with_rep[-1]["h_eff_cm"], 14.0)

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

        # 4. Fresh report >= 15 cm with current_risk=True -> stays yellow
        risk_params = {**self.closed_params, "current_risk": True}
        st_risk = classify(thick_state, reports=fresh_rep, params=risk_params, now_ts=now_ts)
        self.assertEqual(st_risk["color"], "yellow")
        self.assertNotEqual(st_risk["emoji"], "🟢")

        # 5. Fresh report >= 15 cm, no thaw, current_risk=False -> GREEN!
        st_green = classify(thick_state, reports=fresh_rep, params=self.closed_params, now_ts=now_ts)
        self.assertEqual(st_green["code"], "snowkite_ready")
        self.assertEqual(st_green["color"], "green")
        self.assertEqual(st_green["emoji"], "🟢")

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
