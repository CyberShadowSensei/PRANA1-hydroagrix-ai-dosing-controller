"""Test Suite: Hydrodynamic Circulation Plateau Tracker
Verifies pattern detection state transitions, 2-cycle validation, and return timeout alerts.
"""
import os
import sys
import time
import json
import unittest
from unittest.mock import patch, MagicMock

# Mock hardware dependencies
sys.modules['smbus2'] = MagicMock()
sys.modules['grove'] = MagicMock()
sys.modules['grove.grove_moisture_sensor'] = MagicMock()
sys.modules['RPi'] = MagicMock()
sys.modules['RPi.GPIO'] = MagicMock()

import sensors
from sensors import CirculationPlateauTracker
import dosing
from dosing import check_and_adjust_sensors, _evaluate_last_dose


class TestCirculationPlateauTracker(unittest.TestCase):

    def setUp(self):
        # settle_ticks=5, ro_steady_ticks=10, max_drain_timeout_sec=30
        self.tracker = CirculationPlateauTracker(drop_delta=0.6, settle_ticks=5, ro_steady_ticks=10, max_drain_timeout_sec=30)

    def test_initial_reading_establishes_plateau(self):
        res = self.tracker.process_reading(2.2, "OK")
        self.assertEqual(res["value"], 2.2)
        self.assertEqual(res["effective_value"], 2.2)
        self.assertFalse(res["is_drain_cycle"])
        self.assertTrue(res["is_stable_plateau"])
        self.assertEqual(res["pattern_status"], "STATIC")
        self.assertEqual(res["status"], "OK")

    def test_single_drop_without_prior_cycles_does_not_falsely_hold_plateau(self):
        # 1. Establish plateau at 2.2
        self.tracker.process_reading(2.2, "OK")
        
        # 2. In unconfirmed static mode, a drop is flagged as low EC (effective_value = raw_ec)
        res = self.tracker.process_reading(0.4, "OK")
        self.assertEqual(res["value"], 0.4)
        self.assertEqual(res["effective_value"], 0.4)  # Does not fake a 2.2 plateau on unconfirmed drop
        self.assertTrue(res["is_drain_cycle"])
        self.assertFalse(res["is_stable_plateau"])
        self.assertEqual(res["status"], "LOW_EC_ALERT")

    def test_two_consecutive_consistent_cycles_confirm_periodic_circulation(self):
        # Cycle 1: Establish 2.2 -> Drain (fake 1000s duration) -> Return to 2.2
        self.tracker.process_reading(2.2, "OK")
        self.tracker.process_reading(0.4, "OK")
        # Fake drain start time 1200 seconds ago
        self.tracker.drain_start_time = time.time() - 1200
        # Settle return
        for _ in range(5):
            self.tracker.process_reading(2.2, "OK")
        
        self.assertEqual(len(self.tracker.completed_cycles), 1)
        self.assertEqual(self.tracker.pattern_status, "DETECTING_PATTERN")

        # Cycle 2: Drain again -> Return
        self.tracker.process_reading(0.4, "OK")
        self.tracker.drain_start_time = time.time() - 1150  # ~1150s drain (within 35% variance of 1200s)
        for _ in range(5):
            res = self.tracker.process_reading(2.2, "OK")
        
        self.assertEqual(len(self.tracker.completed_cycles), 2)
        self.assertEqual(self.tracker.pattern_status, "CONFIRMED_PERIODIC")

        # Cycle 3 (in confirmed periodic mode): Drain phase now safely holds plateau!
        res_drain = self.tracker.process_reading(0.4, "OK")
        self.assertEqual(res_drain["value"], 0.4)
        self.assertEqual(res_drain["effective_value"], 2.2)  # Holds plateau in confirmed periodic mode
        self.assertEqual(res_drain["status"], "DRAIN_CYCLE")

    def test_water_return_requires_settle_ticks_before_stable(self):
        # 1. Establish plateau at 2.2 and drain
        self.tracker.process_reading(2.2, "OK")
        self.tracker.process_reading(0.4, "OK")
        
        # 2. Water returns to 2.2 -> ticks 1 to 4 should be returning but not yet stable
        for _ in range(4):
            res = self.tracker.process_reading(2.2, "OK")
            self.assertTrue(res["is_drain_cycle"])  # Still in settling phase
            self.assertFalse(res["is_stable_plateau"])

        # 3. 5th tick satisfies settle_ticks=5
        res = self.tracker.process_reading(2.2, "OK")
        self.assertFalse(res["is_drain_cycle"])
        self.assertTrue(res["is_stable_plateau"])
        self.assertEqual(res["status"], "OK")

    def test_fresh_ro_water_fill_adapts_plateau_to_new_baseline(self):
        # 1. System was previously running at 2.2
        self.tracker.process_reading(2.2, "OK")
        
        # 2. Grower flushes and fills tank with pure RO water (0.25 mS/cm)
        for i in range(9):
            res = self.tracker.process_reading(0.25, "OK")
            self.assertTrue(res["is_drain_cycle"])
        
        # On the 10th steady tick, tracker recognizes fresh RO water batch
        res = self.tracker.process_reading(0.25, "OK")
        self.assertFalse(res["is_drain_cycle"])
        self.assertTrue(res["is_stable_plateau"])
        self.assertEqual(res["effective_value"], 0.25)
        self.assertEqual(self.tracker.plateau_ec, 0.25)

    def test_drain_timeout_fault_triggered_when_water_fails_to_return(self):
        self.tracker.process_reading(2.2, "OK")
        self.tracker.process_reading(0.4, "OK")
        
        # Simulate dry probe lasting > max_drain_timeout_sec (30s)
        self.tracker.drain_start_time = time.time() - 35
        res = self.tracker.process_reading(0.4, "OK")
        self.assertEqual(res["pattern_status"], "RETURN_TIMEOUT_FAULT")


class TestDosingDrainCycleGate(unittest.TestCase):

    def setUp(self):
        dosing._reset_dosing_state()
        sensors.live_ph_data.clear()
        sensors.live_tds_data.clear()
        if hasattr(sensors, 'circulation_tracker'):
            sensors.circulation_tracker.reset()

    @patch('dosing._async_dosing')
    def test_dosing_strictly_paused_during_drain_cycle(self, mock_async_dosing):
        # Feed a drain-cycle reading into live_tds_data
        sensors.live_ph_data.append({"value": 6.0, "status": "OK"})
        sensors.live_tds_data.append({
            "value": 0.4,
            "effective_value": 2.2,
            "is_drain_cycle": True,
            "is_stable_plateau": False,
            "status": "DRAIN_CYCLE"
        })

        with patch('db_cache.get_plant_status', return_value={"plant_name": "Tomato", "state": True}), \
             patch('db_cache.get_sensor_limit', side_effect=lambda s: {"min": 1.5, "max": 2.5, "active": True}):
            check_and_adjust_sensors()

        # Dosing thread MUST NOT be spawned while in drain cycle
        mock_async_dosing.assert_not_called()
        self.assertFalse(dosing.is_dosing_active)

    def test_adaptive_evaluation_deferred_during_drain_cycle(self):
        # Setup an active prediction
        dosing._last_ec_prediction = {
            'pre_val': 1.8,
            'predicted_delta': 0.4,
            'time': time.time() - 1000  # Elapsed
        }
        
        sensors.live_tds_data.append({
            "value": 0.4,
            "effective_value": 2.2,
            "is_drain_cycle": True,
            "is_stable_plateau": False,
            "status": "DRAIN_CYCLE"
        })

        config = {"cooldown_minutes": 15.0, "nutrient_ml_per_l_per_ec": 2.0}
        
        # When evaluating during drain cycle, prediction must NOT be consumed or evaluated against 0.4
        _evaluate_last_dose(current_tds=0.4, current_ph=6.0, config=config)
        self.assertIsNotNone(dosing._last_ec_prediction)
        self.assertEqual(config["nutrient_ml_per_l_per_ec"], 2.0)  # Unchanged

    def test_seedling_low_ec_drain_cycle_detected(self):
        tracker = CirculationPlateauTracker()
        # Seedling reservoir at 0.95 mS/cm; normal dip to 0.80 should NOT trigger drain
        tracker.process_reading(0.95, "OK")
        res_normal = tracker.process_reading(0.80, "OK")
        self.assertFalse(res_normal["is_drain_cycle"])

        # Drain drop to 0.43 (0.52 delta < 0.6) MUST still detect drain cycle in low-EC Seedling range
        res_drain = tracker.process_reading(0.43, "OK")
        self.assertTrue(res_drain["is_drain_cycle"])
        self.assertFalse(res_drain["is_stable_plateau"])

    def test_default_ro_steady_ticks_survives_5_min_drain_cycle(self):
        default_tracker = CirculationPlateauTracker()
        self.assertGreaterEqual(default_tracker.ro_steady_ticks, 5400)
        default_tracker.process_reading(1.0, "OK")
        # 600 ticks (5 minutes at 0.5s polling) during drain must NOT reset plateau to 0.31
        for _ in range(600):
            res = default_tracker.process_reading(0.31, "OK")
        self.assertTrue(res["is_drain_cycle"])
        self.assertEqual(default_tracker.plateau_ec, 1.0)

    def test_nan_and_inf_safety_in_tracker_and_calibrations(self):
        import math
        tracker = CirculationPlateauTracker()
        tracker.process_reading(2.0, "OK")

        res_nan = tracker.process_reading(float('nan'), "OK")
        self.assertEqual(res_nan["value"], 0.0)
        self.assertEqual(res_nan["status"], "ERROR")
        self.assertTrue(res_nan["is_drain_cycle"])
        self.assertEqual(tracker.plateau_ec, 2.0)

        self.assertFalse(math.isnan(sensors.apply_ph_calibration(float('nan'), 25.0)))
        self.assertEqual(sensors.apply_ph_calibration(float('nan'), 25.0), 0.0)
        self.assertFalse(math.isnan(sensors.apply_ec_calibration(float('nan'), 25.0)))
        self.assertEqual(sensors.apply_ec_calibration(float('nan'), 25.0), 0.0)

    def test_multi_tick_drain_transition_does_not_drift_plateau_down(self):
        tracker = CirculationPlateauTracker(drop_delta=0.6, settle_ticks=3)
        tracker.process_reading(2.2, "OK")
        # Multi-tick drain transition (>0.15 below plateau, before full drop threshold)
        for transitional in [2.0, 1.85, 1.70, 1.65]:
            tracker.process_reading(transitional, "OK")
        self.assertEqual(tracker.plateau_ec, 2.2)

    def test_zero_or_error_after_plateau_sets_is_drain_cycle(self):
        tracker = CirculationPlateauTracker()
        tracker.process_reading(2.2, "OK")
        res = tracker.process_reading(0.0, "ERROR")
        self.assertTrue(res["is_drain_cycle"])
        self.assertFalse(res["is_stable_plateau"])

    def test_drain_return_outside_band_does_not_pull_plateau_down(self):
        tracker = CirculationPlateauTracker(drop_delta=0.6, settle_ticks=3)
        tracker.process_reading(2.2, "OK")
        tracker.process_reading(0.4, "OK")
        # Return at 1.65 (outside reasonable band of 2.2 - max(0.25, 0.33) = 1.87)
        for _ in range(3):
            res = tracker.process_reading(1.65, "OK")
        self.assertFalse(res["is_drain_cycle"])
        self.assertEqual(tracker.plateau_ec, 2.2)

    @patch('sensors.db')
    @patch('sensors.app')
    def test_log_event_always_calls_session_remove_in_finally(self, mock_app, mock_db):
        sensors.log_event("TEST_OK", "INFO", "msg")
        mock_db.session.remove.assert_called_once()

        mock_db.reset_mock()
        mock_db.session.commit.side_effect = RuntimeError("DB locked")
        sensors.log_event("TEST_FAIL", "ERROR", "msg")
        mock_db.session.rollback.assert_called_once()
        mock_db.session.remove.assert_called_once()

    def test_short_variable_drain_cycles_confirm_and_adapt_on_pump_change(self):
        tracker = CirculationPlateauTracker(drop_delta=0.6, settle_ticks=5, ro_steady_ticks=10, max_drain_timeout_sec=30)
        # 1. Fast setup (~75s and ~92s drain dips, matching real greenhouse cycles)
        tracker.process_reading(1.4, "OK")
        tracker.process_reading(0.5, "OK")
        tracker.drain_start_time = time.time() - 92
        for _ in range(5):
            tracker.process_reading(1.4, "OK")
        self.assertEqual(tracker.pattern_status, "DETECTING_PATTERN")

        tracker.process_reading(0.5, "OK")
        tracker.drain_start_time = time.time() - 75
        for _ in range(5):
            tracker.process_reading(1.4, "OK")
        self.assertEqual(tracker.pattern_status, "CONFIRMED_PERIODIC")
        self.assertAlmostEqual(tracker.learned_drain_sec, 83.5, delta=1.5)

        # 2. Modification: swap pump/timer -> drains jump from ~83s to ~1200s
        tracker.process_reading(0.5, "OK")
        tracker.drain_start_time = time.time() - 1200
        for _ in range(5):
            tracker.process_reading(1.4, "OK")
        # Drops to DETECTING_PATTERN for the 1 transition cycle
        self.assertEqual(tracker.pattern_status, "DETECTING_PATTERN")

        tracker.process_reading(0.5, "OK")
        tracker.drain_start_time = time.time() - 1140
        for _ in range(5):
            tracker.process_reading(1.4, "OK")
        self.assertEqual(tracker.pattern_status, "CONFIRMED_PERIODIC")
        self.assertAlmostEqual(tracker.learned_drain_sec, 1170.0, delta=2.0)

    def test_glitch_below_min_drain_sec_does_not_confirm_and_slow_setup_scales_timeout(self):
        # Noise pulses (< 15s) must not confirm CONFIRMED_PERIODIC
        tracker = CirculationPlateauTracker(drop_delta=0.6, settle_ticks=5, ro_steady_ticks=10, max_drain_timeout_sec=30)
        tracker.process_reading(2.0, "OK")
        for _ in range(2):
            tracker.process_reading(0.4, "OK")
            tracker.drain_start_time = time.time() - 5
            for _ in range(5):
                tracker.process_reading(2.0, "OK")
        self.assertNotEqual(tracker.pattern_status, "CONFIRMED_PERIODIC")

        # Slow flood-and-drain setup (e.g. 2400s cycles) scales effective_drain_timeout_sec safely
        slow = CirculationPlateauTracker(drop_delta=0.6, settle_ticks=3, max_drain_timeout_sec=2100)
        slow.process_reading(2.0, "OK")
        for dur in (2400, 2460):
            slow.process_reading(0.4, "OK")
            slow.drain_start_time = time.time() - dur
            for _ in range(3):
                slow.process_reading(2.0, "OK")
        self.assertEqual(slow.pattern_status, "CONFIRMED_PERIODIC")
        self.assertGreaterEqual(slow.effective_drain_timeout_sec, 7200.0)
        metrics = slow.get_metrics()
        self.assertIn("learned_drain_sec", metrics)
        self.assertIn("effective_drain_timeout_sec", metrics)

