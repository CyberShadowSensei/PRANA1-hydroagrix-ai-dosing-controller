import sys
import pytest
import unittest
from unittest.mock import patch, mock_open
import json

# Mock hardware/Pi-only modules
sys.modules['smbus2'] = unittest.mock.MagicMock()
sys.modules['grove'] = unittest.mock.MagicMock()
sys.modules['grove.grove_moisture_sensor'] = unittest.mock.MagicMock()
sys.modules['RPi'] = unittest.mock.MagicMock()
sys.modules['RPi.GPIO'] = unittest.mock.MagicMock()
try:
    import cv2
except ImportError:
    sys.modules['cv2'] = unittest.mock.MagicMock()

from dosing import _async_dosing
import dosing

def _make_config(**kwargs):
    return json.dumps(kwargs)

class DummyLimit:
    def __init__(self, min_val, max_val, is_active=True):
        self.min_value = min_val
        self.max_value = max_val
        self.is_active = is_active


class TestDosingEdgeCases(unittest.TestCase):

    def setUp(self):
        dosing._reset_dosing_state()

    @patch('os.path.exists', return_value=True)
    @patch('dosing.log_event')
    def test_invalid_parameters_aborts_dosing(self, mock_log_event, mock_exists):
        """Verify that invalid flow rates or volumes abort dosing immediately."""
        cfg = _make_config(
            reservoir_volume_l=0.0,  # Invalid volume
            pump_flow_rate_ml_per_sec=1.0
        )
        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        with patch('builtins.open', mock_open(read_data=cfg)):
            _async_dosing(ph_val=6.0, tds_val=0.5, l_ph=l_ph, l_tds=l_tds)

        # Ensure DOSING_GUARD_FAIL is logged
        guard_calls = [c for c in mock_log_event.mock_calls if c.args[0] == "DOSING_GUARD_FAIL"]
        self.assertEqual(len(guard_calls), 1)

    @patch('os.path.exists', return_value=True)
    @patch('dosing.log_event')
    @patch('hal.pump_start')
    @patch('dosing.check_tank_has_solution_permission', return_value=True)
    def test_nutrient_ph_guard_blocks_nutrients_when_ph_drops(
        self, mock_permission, mock_start, mock_log_event, mock_exists
    ):
        """Verify that nutrient dosing is skipped if it would push pH below the safe limit."""
        cfg = _make_config(
            reservoir_volume_l=50.0,
            pump_flow_rate_ml_per_sec=1.0,
            nutrient_ml_per_l_per_ec=2.0
        )
        l_ph = DummyLimit(5.8, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        # Mock average pH impact of nutrients to be highly acidic (-0.1 pH per mL)
        with patch('builtins.open', mock_open(read_data=cfg)), \
             patch('dosing.nutrient_impact_tracker.get_average_ph_impact_per_ml', return_value=-0.1):
            
            # pH is currently 5.9, min limit is 5.8
            # EC target is 1.0 + 0.2 = 1.2
            # Delta EC = 1.2 - 0.8 = 0.4.
            # Volume = 0.4 * 50 * 2 = 40 mL.
            # Predicted pH drop = 40 mL * 0.1 = 4.0 pH.
            # 5.9 - 4.0 = 1.9 < 5.8! So it should abort.
            _async_dosing(ph_val=5.9, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        guard_calls = [c for c in mock_log_event.mock_calls if c.args[0] == "NUTRIENT_PH_GUARD"]
        self.assertEqual(len(guard_calls), 1)
        # Pump 1 (Nutrient A) should NOT have started
        mock_start.assert_not_called()

    @patch('os.path.exists', return_value=True)
    @patch('dosing.log_event')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.check_tank_has_solution_permission', return_value=True)
    @patch('dosing.nutrient_impact_tracker.get_average_ph_impact_per_ml', return_value=0.0)
    def test_max_ec_shift_clamps_dosing_time(
        self, mock_impact, mock_permission, mock_sleep, mock_stop, mock_start, mock_log_event, mock_exists
    ):
        """Verify that MAX_EC_SHIFT restricts the maximum allowable dose."""
        cfg = _make_config(
            reservoir_volume_l=100.0,
            pump_flow_rate_ml_per_sec=1.0,
            nutrient_ml_per_l_per_ec=5.0,  # Huge factor
            MAX_EC_SHIFT=0.2, # Strict limit
            max_dose_time_sec=300.0
        )
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        with patch('builtins.open', mock_open(read_data=cfg)):
            # Target EC = 1.2. Delta = 1.2 - 0.2 = 1.0
            # Required volume = 1.0 * 100 * 5 = 500 mL -> 500 seconds
            # MAX_EC_SHIFT = 0.2
            # max_dose = (0.2 * 100 * 5) / 1.0 = 100 seconds
            _async_dosing(ph_val=6.0, tds_val=0.2, l_ph=l_ph, l_tds=l_tds)

        # Total max_dose = 0.2 * 100 * 5 = 100 mL -> 50 mL (50s) per pump (A and B)
        mock_log_event.assert_any_call(
            "PUMP_ACTIVATION", "INFO", "Dosed Nutrient A for 50.00s (Delta: 1.00 EC)"
        )


class TestHardwareFaultDetection(unittest.TestCase):
    """Tests for the hardware fault detection and pump suspension system."""

    def setUp(self):
        # Reset hw fault state before each test
        import dosing as d
        for key in d._hw_fault_state:
            d._hw_fault_state[key]["failures"] = 0
            d._hw_fault_state[key]["suspended_until"] = 0.0
            d._hw_fault_state[key]["last_alert"] = 0.0

    def test_single_failure_increments_counter(self):
        """A single zero-movement dose increments the fault counter but does not suspend."""
        import dosing as d
        d._record_hw_fault(3)
        self.assertEqual(d._hw_fault_state[3]["failures"], 1)
        # Below threshold (2) — should NOT be suspended yet
        self.assertFalse(d._hw_suspended(3))

    def test_threshold_triggers_suspension(self):
        """Reaching HW_FAULT_THRESHOLD consecutive failures suspends the pump."""
        import dosing as d
        with patch('dosing.sensor_monitor') as mock_monitor, \
             patch('dosing.log_event') as mock_log, \
             patch('threading.Thread') as mock_thread:
            mock_thread.return_value.start = lambda: None
            for _ in range(d.HW_FAULT_THRESHOLD):
                d._record_hw_fault(3)

        # Pump 3 should now be suspended
        self.assertTrue(d._hw_suspended(3))
        self.assertGreater(d._hw_fault_state[3]["suspended_until"], 0.0)

    def test_fault_cleared_on_success(self):
        """A successful dose (sensor moved) clears the fault counter and suspension."""
        import dosing as d
        # Simulate prior failures
        d._hw_fault_state[3]["failures"] = 2
        d._hw_fault_state[3]["suspended_until"] = 0.0  # not suspended yet

        with patch('dosing.log_event'):
            d._record_hw_success(3)

        self.assertEqual(d._hw_fault_state[3]["failures"], 0)
        self.assertFalse(d._hw_suspended(3))

    def test_ec_fault_tracks_separately(self):
        """EC fault state is independent from pH UP/DOWN fault state."""
        import dosing as d
        with patch('dosing.sensor_monitor'), \
             patch('dosing.log_event'), \
             patch('threading.Thread') as mock_thread:
            mock_thread.return_value.start = lambda: None
            for _ in range(d.HW_FAULT_THRESHOLD):
                d._record_hw_fault("ec")

        # EC should be suspended
        self.assertTrue(d._hw_suspended("ec"))
        # But pH UP (pump 3) should NOT be suspended
        self.assertFalse(d._hw_suspended(3))

    def test_suspension_expires_automatically(self):
        """After the suspension window passes, _hw_suspended returns False again."""
        import dosing as d
        import time as t
        # Manually set suspension to 1 second ago (expired)
        d._hw_fault_state[3]["suspended_until"] = t.time() - 1.0
        self.assertFalse(d._hw_suspended(3))

    @patch('dosing.log_event')
    def test_hardware_fault_suspected_event_logged(self, mock_log_event):
        """Reaching fault threshold logs a HARDWARE_FAULT_SUSPECTED DANGER event."""
        import dosing as d
        with patch('threading.Thread') as mock_thread:
            mock_thread.return_value.start = lambda: None
            for _ in range(d.HW_FAULT_THRESHOLD):
                d._record_hw_fault(3)

        danger_calls = [c for c in mock_log_event.mock_calls
                        if c.args[0] == "HARDWARE_FAULT_SUSPECTED"]
        self.assertGreaterEqual(len(danger_calls), 1)

    @patch('dosing.log_event')
    def test_fault_resolved_event_logged_on_success(self, mock_log_event):
        """Clearing a fault with _record_hw_success logs HARDWARE_FAULT_RESOLVED."""
        import dosing as d
        d._hw_fault_state[3]["failures"] = 1  # Simulated prior failure

        d._record_hw_success(3)

        resolved_calls = [c for c in mock_log_event.mock_calls
                          if c.args[0] == "HARDWARE_FAULT_RESOLVED"]
        self.assertEqual(len(resolved_calls), 1)

    @patch('dosing.log_event')
    def test_manual_reset_clears_suspension(self, mock_log_event):
        """reset_hw_fault clears active suspension immediately without waiting for timer."""
        import dosing as d
        import time as t
        d._hw_fault_state[3]["failures"] = 2
        d._hw_fault_state[3]["suspended_until"] = t.time() + 3600
        self.assertTrue(d._hw_suspended(3))

        d.reset_hw_fault(3)

        self.assertFalse(d._hw_suspended(3))
        self.assertEqual(d._hw_fault_state[3]["failures"], 0)


class TestDeadZoneAndNaNSafety(unittest.TestCase):
    """Tests for fault-detection dead zones, NaN/None guards, and NutrientImpactTracker safety."""

    def setUp(self):
        dosing._reset_dosing_state()

    @patch('dosing.log_event')
    def test_ph_up_dead_zone_records_fault_and_clears_prediction(self, mock_log_event):
        """A tiny pH UP rise in (0.0, 0.02] is noise (no meaningful movement) -> must count as fault."""
        dosing._last_ph_up_prediction = {
            'pre_val': 5.0, 'actual_time': 10.0, 'flow_rate': 1.0, 'reservoir_vol': 50.0
        }
        cfg = {"cooldown_minutes": 15.0, "ph_up_ml_per_l_per_ph": 0.5}
        dosing._evaluate_last_dose(current_tds=1.5, current_ph=5.01, config=cfg)

        self.assertEqual(dosing._hw_fault_state[3]["failures"], 1)
        self.assertIsNone(dosing._last_ph_up_prediction)
        self.assertEqual(cfg["ph_up_ml_per_l_per_ph"], 0.5)

    @patch('dosing.log_event')
    def test_ph_down_dead_zone_records_fault_and_clears_prediction(self, mock_log_event):
        """A tiny pH DOWN drop in (0.0, 0.02] must count as fault and clear prediction."""
        dosing._last_ph_down_prediction = {
            'pre_val': 7.0, 'actual_time': 10.0, 'flow_rate': 1.0, 'reservoir_vol': 50.0
        }
        cfg = {"cooldown_minutes": 15.0, "ph_down_ml_per_l_per_ph": 0.5}
        dosing._evaluate_last_dose(current_tds=1.5, current_ph=6.985, config=cfg)

        self.assertEqual(dosing._hw_fault_state[4]["failures"], 1)
        self.assertIsNone(dosing._last_ph_down_prediction)
        self.assertEqual(cfg["ph_down_ml_per_l_per_ph"], 0.5)

    @patch('dosing.log_event')
    def test_ec_dead_zone_records_fault_and_clears_prediction(self, mock_log_event):
        """A tiny EC rise in (0.0, 0.01] must count as fault and clear prediction."""
        dosing._last_ec_prediction = {
            'pre_val': 1.0, 'actual_ml': 20.0, 'reservoir_vol': 50.0
        }
        cfg = {"cooldown_minutes": 15.0, "nutrient_ml_per_l_per_ec": 2.0}
        dosing._evaluate_last_dose(current_tds=1.005, current_ph=6.0, config=cfg)

        self.assertEqual(dosing._hw_fault_state["ec"]["failures"], 1)
        self.assertIsNone(dosing._last_ec_prediction)
        self.assertEqual(cfg["nutrient_ml_per_l_per_ec"], 2.0)

    def test_evaluate_last_dose_handles_none_and_nan_without_crashing_or_faulting(self):
        """None or NaN readings in _evaluate_last_dose must not raise TypeError or record bogus faults."""
        import math
        dosing._last_ec_prediction = {'pre_val': 1.0, 'actual_ml': 20.0, 'reservoir_vol': 50.0}
        dosing._last_ph_up_prediction = {'pre_val': 5.0, 'actual_time': 10.0, 'flow_rate': 1.0, 'reservoir_vol': 50.0}
        cfg = {"cooldown_minutes": 15.0}

        dosing._evaluate_last_dose(current_tds=None, current_ph=float('nan'), config=cfg)
        self.assertEqual(dosing._hw_fault_state["ec"]["failures"], 0)
        self.assertEqual(dosing._hw_fault_state[3]["failures"], 0)
        self.assertTrue(math.isnan(float('nan')))

    @patch('dosing.hal.emergency_stop_all')
    @patch('dosing.live_ph_data', [{"value": None, "status": "ERROR"}])
    @patch('dosing.live_tds_data', [{"value": 0.0, "status": "ERROR"}])
    def test_check_and_adjust_sensors_does_not_evaluate_last_dose_on_error_readings(self, mock_estop):
        """ERROR/None live readings must trigger halt hold BEFORE _evaluate_last_dose (no bogus faults)."""
        dosing._last_ec_prediction = {'pre_val': 1.5, 'actual_ml': 20.0, 'reservoir_vol': 50.0}
        dosing._last_ph_up_prediction = {'pre_val': 5.0, 'actual_time': 10.0, 'flow_rate': 1.0, 'reservoir_vol': 50.0}

        dosing.check_and_adjust_sensors()

        self.assertEqual(dosing._hw_fault_state["ec"]["failures"], 0)
        self.assertEqual(dosing._hw_fault_state[3]["failures"], 0)
        self.assertIsNotNone(dosing._last_ec_prediction)
        self.assertIsNotNone(dosing._last_ph_up_prediction)

    def test_nutrient_impact_tracker_nan_and_none_safety(self):
        """NutrientImpactTracker must guard None, NaN, and <=0 volume safely."""
        from observation_engine import NutrientImpactTracker
        tracker = NutrientImpactTracker()

        tracker.record_nutrient_dose(0.0, 6.0)
        self.assertIsNone(tracker.pending_evaluation)
        tracker.record_nutrient_dose(float('nan'), 6.0)
        self.assertIsNone(tracker.pending_evaluation)
        tracker.record_nutrient_dose(10.0, None)
        self.assertIsNone(tracker.pending_evaluation)

        tracker.record_nutrient_dose(10.0, 6.0)
        self.assertIsNotNone(tracker.pending_evaluation)
        # NaN/None current_ph must not consume pending_evaluation or crash
        tracker.evaluate_impact(float('nan'), 0.0)
        self.assertIsNotNone(tracker.pending_evaluation)
        tracker.evaluate_impact(None, 0.0)
        self.assertIsNotNone(tracker.pending_evaluation)

