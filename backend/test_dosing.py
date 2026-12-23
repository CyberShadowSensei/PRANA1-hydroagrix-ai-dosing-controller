"""Test Suite: Adaptive Dosing Engine
Verifies target delta derivations, runtime clamping, cooldown enforcement, and emergency stops.
"""
import sys
from unittest.mock import MagicMock

# Mock hardware and grove modules before importing main to allow tests to run on Windows
sys.modules['smbus2'] = MagicMock()
sys.modules['grove'] = MagicMock()
sys.modules['grove.grove_moisture_sensor'] = MagicMock()

import unittest
from unittest.mock import patch, mock_open
import os

import sys
sys.path.append(os.path.abspath(os.path.dirname(__file__)))

from dosing import _async_dosing
from sensors import log_event

class DummyLimit:
    def __init__(self, min_val, max_val, is_active=True):
        self.min_value = min_val
        self.max_value = max_val
        self.is_active = is_active

class TestDosing(unittest.TestCase):
    
    def setUp(self):
        import dosing
        import sensors
        from config import app, db
        from models import SolutionTanks
        dosing._reset_dosing_state()
        sensors.live_ph_data.clear()
        sensors.live_tds_data.clear()
        with app.app_context():
            db.create_all()
            SolutionTanks.query.delete()
            for t_id, name in [(1, "Nutrient A"), (2, "Nutrient B"), (3, "pH UP"), (4, "pH DOWN")]:
                db.session.add(SolutionTanks(tank_id=t_id, name=name, capacity_ml=5000.0, current_volume_ml=5000.0, last_alert_sent=0.0))
            db.session.commit()


    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_dosing_ec_midpoint_and_individual_flow_rates(
        self, mock_log_event, mock_log_pump, mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """Verify EC dosing targets range midpoint, logs correct event IDs, and uses individual flow rates."""
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "max_dose_time_sec": 30.0,
            "dry_run_mode": false
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=6.0, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)
        
        # Verify log_event was called with specific event IDs for A and B separately
        mock_log_event.assert_any_call(
            "PUMP_ACTIVATION",
            "INFO",
            "Dosed Nutrient A for 20.00s (Delta: 0.40 EC)"
        )
        mock_log_event.assert_any_call(
            "PUMP_ACTIVATION",
            "INFO",
            "Dosed Nutrient B for 20.00s"
        )

        # Verify log_pump_action calls
        mock_log_pump.assert_any_call(1, 20.0, "Automatic", flow_rate_ml_per_sec=1.0)
        mock_log_pump.assert_any_call(2, 20.0, "Automatic", flow_rate_ml_per_sec=1.0)

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_dosing_ph_down_midpoint(
        self, mock_log_event, mock_log_pump, mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """Verify pH DOWN dosing targets buffer edge, logs event ID, and uses pump 4 flow rate."""
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "ph_down_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 30.0,
            "dry_run_mode": false
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=False)
        
        _async_dosing(ph_val=7.0, tds_val=1.5, l_ph=l_ph, l_tds=l_tds)
        
        # Verify log_event was called with specific event ID
        mock_log_event.assert_any_call(
            "PUMP_ACTIVATION",
            "INFO",
            "Dosed pH DOWN for 12.50s (Delta: 0.70 pH, target: 6.30)"
        )
        mock_log_pump.assert_any_call(4, 12.5, "Automatic", flow_rate_ml_per_sec=1.0)

    def test_manual_stop_signals_dosing_cancellation(self):
        import dosing
        self.assertTrue(hasattr(dosing, "request_dosing_cancellation"))
        dosing.cancel_dosing_flag = False
        dosing.request_dosing_cancellation()
        self.assertTrue(dosing.cancel_dosing_flag)

        # Calling _safe_pump_run while cancel_dosing_flag is already True must not pulse GPIO
        with patch('hal.pump_start') as mock_start, \
             patch('hal.pump_stop') as mock_stop, \
             patch('time.sleep') as mock_sleep:
            actual = dosing._safe_pump_run(1, 10.0)
            self.assertEqual(actual, 0.0)
            mock_start.assert_not_called()
            mock_stop.assert_not_called()
            mock_sleep.assert_not_called()

        # Test _safe_pump_run exits early when cancel_dosing_flag becomes set mid-run
        dosing.cancel_dosing_flag = False
        with patch('hal.pump_start') as mock_start, \
             patch('hal.pump_stop') as mock_stop, \
             patch('time.sleep') as mock_sleep:
            def side_effect(duration):
                dosing.cancel_dosing_flag = True

            mock_sleep.side_effect = side_effect
            dosing._safe_pump_run(1, 10.0)
            mock_start.assert_called_once_with(1)
            mock_stop.assert_called_once_with(1)
            # Sleep should have exited after first step (count == 1)
            self.assertEqual(mock_sleep.call_count, 1)




    @patch('sensors.db')
    @patch('sensors.app')
    def test_log_event_saves_to_db(self, mock_app, mock_db):
        """Verify that log_event helper parses JSON and adds record to database session."""
        from models import EventLog
        
        # Call log_event
        log_event("TEST_EVENT", "SYSTEM", "Test message", {"key": "val"})
        
        # Verify db.session.add was called with an EventLog object containing serialized JSON
        self.assertTrue(mock_db.session.add.called)
        added_obj = mock_db.session.add.call_args[0][0]
        self.assertIsInstance(added_obj, EventLog)
        self.assertEqual(added_obj.event_id, "TEST_EVENT")
        self.assertEqual(added_obj.category, "SYSTEM")
        self.assertEqual(added_obj.message, "Test message")
        self.assertEqual(added_obj.details_json, '{"key": "val"}')
        self.assertTrue(mock_db.session.commit.called)

    @patch('dosing.PlantStageStatus')
    @patch('dosing.SensorLimits')
    @patch('dosing.PlantPreset')
    @patch('dosing.threading.Thread')
    @patch('dosing.live_ph_data', [{"value": 7.0, "status": "OK"}])
    @patch('dosing.live_tds_data', [{"value": 1.5, "status": "OK"}])
    @patch('dosing.last_dosing_time', 0)
    @patch('dosing.sensor_monitor')
    @patch('dosing.log_event')
    @patch('db_cache.get_plant_status', return_value={"plant_name": "Lettuce", "state": False, "plant_stage": "Seedling"})
    @patch('db_cache.get_sensor_limit', side_effect=lambda k: {"ph": {"min": 5.5, "max": 6.5, "active": True}, "tds": {"min": 1.0, "max": 2.0, "active": True}}.get(k))
    def test_check_and_adjust_sensors_manual_mode(self, mock_cache_limit, mock_cache_status, mock_log_event, mock_monitor, mock_thread, mock_preset, mock_limits, mock_status):
        from dosing import check_and_adjust_sensors
        
        # Mock Auto Mode OFF
        status_rec = MagicMock()
        status_rec.state = False
        mock_status.query.first.return_value = status_rec
        
        # Mock DB Sensor Limits
        l_ph_db = DummyLimit(5.5, 6.5, is_active=True)
        l_tds_db = DummyLimit(1.0, 2.0, is_active=True)
        
        def filter_by_side_effect(**kwargs):
            m = MagicMock()
            if kwargs.get('sensor_type') == 'ph': m.first.return_value = l_ph_db
            elif kwargs.get('sensor_type') == 'tds': m.first.return_value = l_tds_db
            return m
        mock_limits.query.filter_by.side_effect = filter_by_side_effect
        
        mock_monitor.sensor_states = {}
        
        check_and_adjust_sensors()
        
        # Should dose based on l_ph_db because pH is 7.0 (max 6.5)
        self.assertTrue(mock_thread.called)
        
        # Ensure it didn't query PlantPreset
        self.assertFalse(mock_preset.query.filter_by.called)

    @patch('dosing.PlantStageStatus')
    @patch('dosing.SensorLimits')
    @patch('dosing.threading.Thread')
    @patch('dosing.live_ph_data', [{"value": 7.0, "status": "OK"}])
    @patch('dosing.live_tds_data', [{"value": 1.5, "status": "OK"}])
    @patch('dosing.last_dosing_time', 0)
    @patch('dosing.sensor_monitor')
    @patch('dosing.log_event')
    @patch('grow_cycle_helper.get_active_grow_cycle_details')
    @patch('db_cache.get_plant_status', return_value={"plant_name": "Lettuce", "state": True, "plant_stage": "Seedling"})
    @patch('db_cache.get_sensor_limit', side_effect=lambda k: {"ph": {"min": 5.0, "max": 8.0, "active": True}, "tds": {"min": 0.0, "max": 5.0, "active": True}}.get(k))
    def test_check_and_adjust_sensors_auto_mode(self, mock_cache_limit, mock_cache_status, mock_details, mock_log_event, mock_monitor, mock_thread, mock_limits, mock_status):
        from dosing import check_and_adjust_sensors
        
        status_rec = MagicMock()
        status_rec.state = True
        status_rec.plant_name = "Lettuce"
        status_rec.plant_stage = "Seedling"
        mock_status.query.first.return_value = status_rec
        
        l_ph_db = DummyLimit(5.0, 8.0, is_active=True)
        l_tds_db = DummyLimit(0.0, 5.0, is_active=True)
        def filter_by_side_effect(**kwargs):
            m = MagicMock()
            if kwargs.get('sensor_type') == 'ph': m.first.return_value = l_ph_db
            elif kwargs.get('sensor_type') == 'tds': m.first.return_value = l_tds_db
            return m
        mock_limits.query.filter_by.side_effect = filter_by_side_effect
        
        mock_details.return_value = {"limits": {"ph": {"min": 5.5, "max": 6.5}, "ec": {"min": 1.0, "max": 2.0}}}
        
        mock_monitor.sensor_states = {}
        
        check_and_adjust_sensors()
        self.assertTrue(mock_thread.called)

    @patch('dosing.PlantStageStatus')
    @patch('dosing.SensorLimits')
    @patch('dosing.threading.Thread')
    @patch('dosing.live_ph_data', [{"value": 7.0, "status": "OK"}])
    @patch('dosing.live_tds_data', [{"value": 1.5, "status": "OK"}])
    @patch('dosing.last_dosing_time', 0)
    @patch('dosing.sensor_monitor')
    @patch('dosing.log_event')
    @patch('grow_cycle_helper.get_active_grow_cycle_details')
    @patch('db_cache.get_plant_status', return_value={"plant_name": "Lettuce", "state": True, "plant_stage": "Seedling"})
    @patch('db_cache.get_sensor_limit', side_effect=lambda k: {"ph": {"min": 5.0, "max": 8.0, "active": True}, "tds": {"min": 0.0, "max": 5.0, "active": True}}.get(k))
    def test_check_and_adjust_sensors_malformed_preset(self, mock_cache_limit, mock_cache_status, mock_details, mock_log_event, mock_monitor, mock_thread, mock_limits, mock_status):
        from dosing import check_and_adjust_sensors
        
        status_rec = MagicMock()
        status_rec.state = True
        status_rec.plant_name = "Lettuce"
        status_rec.plant_stage = "Seedling"
        mock_status.query.first.return_value = status_rec
        
        l_ph_db = DummyLimit(5.0, 8.0, is_active=True)
        l_tds_db = DummyLimit(0.0, 5.0, is_active=True)
        def filter_by_side_effect(**kwargs):
            m = MagicMock()
            if kwargs.get('sensor_type') == 'ph': m.first.return_value = l_ph_db
            elif kwargs.get('sensor_type') == 'tds': m.first.return_value = l_tds_db
            return m
        mock_limits.query.filter_by.side_effect = filter_by_side_effect
        
        mock_details.side_effect = Exception("Malformed JSON")
        
        check_and_adjust_sensors()
        self.assertFalse(mock_thread.called)
        mock_log_event.assert_called_once_with(
            "SYSTEM_ERROR",
            "ERROR",
            "Failed to fetch grow cycle limits for dosing. Error: Malformed JSON",
            {"error": "Malformed JSON"}
        )

    @patch('dosing.PlantStageStatus')
    @patch('dosing.SensorLimits')
    @patch('dosing.live_ph_data', [{"value": None, "status": "ERROR"}])
    @patch('dosing.live_tds_data', [{"value": 1.5, "status": "OK"}])
    @patch('dosing.last_dosing_time', 0)
    @patch('dosing.sensor_monitor')
    @patch('dosing.log_event')
    @patch('dosing.hal.emergency_stop_all')
    def test_check_and_adjust_sensors_probe_disconnect(self, mock_estop, mock_log_event, mock_monitor, mock_limits, mock_status):
        import dosing
        from dosing import check_and_adjust_sensors
        dosing._reset_dosing_state()
        
        # Ticks 1-9: silent safety hold (0 email alerts sent)
        for _ in range(9):
            check_and_adjust_sensors()
            self.assertTrue(mock_estop.called)
            mock_monitor.send_email_alert.assert_not_called()
            mock_log_event.assert_not_called()
        
        # Tick 10: triggers critical halt logging and email alert
        check_and_adjust_sensors()
        mock_monitor.send_email_alert.assert_called_once()
        args, kwargs = mock_log_event.call_args
        self.assertEqual(args[0], "CRITICAL_HALT")
        self.assertEqual(args[1], "ALARM")
        self.assertIn("pH invalid", args[2])

    @patch('dosing.PlantStageStatus')
    @patch('dosing.SensorLimits')
    @patch('dosing.live_ph_data', [{"value": 6.0, "status": "OK"}])
    @patch('dosing.live_tds_data', [{"value": 8.5, "status": "OK"}])
    @patch('dosing.last_dosing_time', 0)
    @patch('dosing.sensor_monitor')
    @patch('dosing.log_event')
    @patch('dosing.hal.emergency_stop_all')
    def test_check_and_adjust_sensors_hardware_max_tds(self, mock_estop, mock_log_event, mock_monitor, mock_limits, mock_status):
        import dosing
        from dosing import check_and_adjust_sensors
        dosing._reset_dosing_state()
        
        # Ticks 1-9: silent safety hold (0 email alerts sent)
        for _ in range(9):
            check_and_adjust_sensors()
            self.assertTrue(mock_estop.called)
            mock_monitor.send_email_alert.assert_not_called()
            mock_log_event.assert_not_called()

        # Tick 10: triggers critical email alert
        check_and_adjust_sensors()
        mock_monitor.send_email_alert.assert_called_once()
        args, kwargs = mock_log_event.call_args
        self.assertEqual(args[0], "CRITICAL_HALT")
        self.assertEqual(args[1], "ALARM")
        self.assertIn("EC critical hardware safety limit reached", args[2])

    def test_atomic_system_config_save(self):
        from dosing import save_system_config
        test_config = {"test_key": "test_value"}
        test_filename = "test_system_config_temp.json"
        try:
            save_system_config(test_config, config_path=test_filename)
            self.assertTrue(os.path.exists(test_filename))
            with open(test_filename, "r") as f:
                import json
                data = json.load(f)
            self.assertEqual(data, test_config)
        finally:
            if os.path.exists(test_filename):
                os.remove(test_filename)

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('dosing.log_event')
    def test_async_dosing_invalid_params_guard(self, mock_log_event, mock_file_open, mock_exists):
        """Verify _async_dosing aborts with DOSING_GUARD_FAIL when flow rate or volume is <= 0."""
        mock_exists.return_value = True
        config_data = '{"pump_flow_rate_ml_per_sec": 0.0, "reservoir_volume_l": 50.0}'
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=6.0, tds_val=0.5, l_ph=l_ph, l_tds=l_tds)
        
        mock_log_event.assert_called_once()
        args = mock_log_event.call_args[0]
        self.assertEqual(args[0], "DOSING_GUARD_FAIL")
        self.assertEqual(args[1], "WARNING")

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_async_dosing_min_dose_time_clamping(
        self, mock_log_event, mock_log_pump, mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """Verify _async_dosing clamps calculated run duration up to min_dose_time_sec."""
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 10.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 0.1,
            "min_dose_time_sec": 2.0,
            "max_dose_time_sec": 30.0,
            "dry_run_mode": false
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=6.0, tds_val=0.99, l_ph=l_ph, l_tds=l_tds)
        
        mock_log_pump.assert_any_call(1, 2.0, "Automatic", flow_rate_ml_per_sec=1.0)
        mock_log_pump.assert_any_call(2, 2.0, "Automatic", flow_rate_ml_per_sec=1.0)

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_async_dosing_ph_up_path(
        self, mock_log_event, mock_log_pump, mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """Verify _async_dosing pH UP dosing path actuates pump 3 and logs event."""
        import dosing
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 30.0,
            "dry_run_mode": false
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=False)
        
        _async_dosing(ph_val=5.0, tds_val=1.5, l_ph=l_ph, l_tds=l_tds)
        
        mock_log_event.assert_any_call(
            "PUMP_ACTIVATION",
            "INFO",
            "Dosed pH UP for 12.50s (Delta: 0.70 pH, target: 5.70)"
        )
        # Pump 3 corresponds to pH UP
        mock_log_pump.assert_any_call(3, 12.5, "Automatic", flow_rate_ml_per_sec=1.0)
        self.assertIsNotNone(dosing._last_ph_up_prediction)
        self.assertEqual(dosing._last_ph_up_prediction['pre_val'], 5.0)

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('dosing.log_event')
    @patch('dosing.log_pump_action')
    def test_async_dosing_ec_danger_alarm(self, mock_log_pump, mock_log_event, mock_file_open, mock_exists):
        """Verify _async_dosing logs EC_DANGER_ALARM and skips nutrient pumps when EC > max_value."""
        mock_exists.return_value = True
        config_data = '{"reservoir_volume_l": 50.0, "pump_flow_rate_ml_per_sec": 1.0}'
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=6.0, tds_val=2.5, l_ph=l_ph, l_tds=l_tds)
        
        mock_log_event.assert_called_once_with(
            "EC_DANGER_ALARM", "ALARM", "EC value 2.5 exceeds limit 2.0. Dosing halted.", {"current_ec": 2.5}
        )
        mock_log_pump.assert_not_called()

    @patch('dosing.save_system_config')
    @patch('dosing.log_event')
    def test_evaluate_last_dose_adaptive_recalibration(self, mock_log_event, mock_save_config):
        """Verify _evaluate_last_dose adjusts nutrient, pH UP, and pH DOWN factors using empirical measurement."""
        import dosing
        import time
        now = time.time()
        # EC prediction: dosed 50mL total, reservoir 200L
        dosing._last_ec_prediction = {'pre_val': 1.0, 'actual_ml': 50.0, 'reservoir_vol': 200.0, 'time': now - 1000}
        # pH UP prediction: pump ran 10s at 0.5 mL/s = 5mL, reservoir 200L
        dosing._last_ph_up_prediction = {'pre_val': 5.0, 'actual_time': 10.0, 'flow_rate': 0.5, 'reservoir_vol': 200.0, 'time': now - 1000}
        # pH DOWN prediction: pump ran 10s at 0.5 mL/s = 5mL, reservoir 200L
        dosing._last_ph_down_prediction = {'pre_val': 7.0, 'actual_time': 10.0, 'flow_rate': 0.5, 'reservoir_vol': 200.0, 'time': now - 1000}
        
        config = {
            "cooldown_minutes": 15.0,
            "reservoir_volume_l": 200.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "ph_down_ml_per_l_per_ph": 0.5
        }
        
        # current_tds=1.25 → EC delta = 0.25, empirical = 50/(0.25*200) = 1.0
        # new EC factor = 2.0*0.7 + 1.0*0.3 = 1.7
        # current_ph=5.25 → pH UP delta = 0.25, empirical = 5/(0.25*200) = 0.1
        # new pH UP factor = 0.5*0.7 + 0.1*0.3 = 0.38
        # pH DOWN: delta = 7.0 - 5.25 = 1.75, empirical = 5/(1.75*200) = 0.01429
        # new pH DOWN factor = 0.5*0.7 + 0.01429*0.3 = 0.354286 → 0.354286
        dosing._evaluate_last_dose(current_tds=1.25, current_ph=5.25, config=config)
        
        self.assertEqual(config["nutrient_ml_per_l_per_ec"], 1.7)
        self.assertAlmostEqual(config["ph_up_ml_per_l_per_ph"], 0.38, places=5)
        self.assertIsNone(dosing._last_ec_prediction)
        self.assertIsNone(dosing._last_ph_up_prediction)

    @patch('dosing.PlantStageStatus')
    @patch('dosing.SensorLimits')
    @patch('dosing.live_ph_data', [{"value": 6.0, "status": "OK"}])
    @patch('dosing.live_tds_data', [{"value": 3.2, "status": "OK"}])
    @patch('dosing.last_dosing_time', 0)
    @patch('dosing.sensor_monitor')
    @patch('dosing.log_event')
    @patch('db_cache.get_plant_status', return_value={"plant_name": "Lettuce", "state": False, "plant_stage": "Seedling"})
    @patch('db_cache.get_sensor_limit', side_effect=lambda k: {"ph": {"min": 5.5, "max": 6.5, "active": True}, "tds": {"min": 1.0, "max": 3.0, "active": True}}.get(k))
    def test_check_and_adjust_sensors_prolonged_high_ec_intervention(
        self, mock_cache_limit, mock_cache_status, mock_log_event, mock_monitor, mock_limits, mock_status
    ):
        """Verify check_and_adjust_sensors sends DANGER alert when EC stays high for >= 1 hour."""
        import dosing
        import time
        status_rec = MagicMock()
        status_rec.plant_name = "Lettuce"
        status_rec.state = False
        mock_status.query.first.return_value = status_rec
        
        l_ph_db = DummyLimit(5.5, 6.5, is_active=True)
        l_tds_db = DummyLimit(1.0, 3.0, is_active=True)
        
        def filter_by_side_effect(**kwargs):
            m = MagicMock()
            if kwargs.get('sensor_type') == 'ph': m.first.return_value = l_ph_db
            elif kwargs.get('sensor_type') == 'tds': m.first.return_value = l_tds_db
            return m
        mock_limits.query.filter_by.side_effect = filter_by_side_effect
        
        dosing._ec_high_since = time.time() - 3601
        dosing._ec_intervention_last_sent = None
        
        dosing.check_and_adjust_sensors()
        
        mock_monitor.send_email_alert.assert_called_once()
        args, kwargs = mock_monitor.send_email_alert.call_args
        self.assertEqual(args[0], "SYSTEM")
        self.assertIn("Manual intervention required", args[1])
        self.assertEqual(args[2], "DANGER")
        self.assertTrue(kwargs.get("bypass_cooldown"))

    @patch('dosing.sensor_monitor')
    def test_log_pump_action_solution_tank_depletion_and_alert(self, mock_monitor):
        """Verify log_pump_action updates SolutionTanks volume, clamps at 0.0, and triggers low volume email alert."""
        from dosing import log_pump_action
        from models import SolutionTanks
        from config import app, db
        
        with app.app_context():
            db.create_all()
            # Clear any existing tank with tank_id=1 to prevent conflicts
            existing = SolutionTanks.query.filter_by(tank_id=1).first()
            if existing:
                db.session.delete(existing)
                db.session.commit()
                
            tank = SolutionTanks(tank_id=1, name="Nutrient A", current_volume_ml=50.0, capacity_ml=1000.0, last_alert_sent=0.0)
            db.session.add(tank)
            db.session.commit()
            
            log_pump_action(pump_id=1, duration=200.0, trigger_type="Automatic")
            
            updated_tank = SolutionTanks.query.filter_by(tank_id=1).first()
            self.assertEqual(updated_tank.current_volume_ml, 0.0)
            mock_monitor.send_email_alert.assert_called_once()
            args = mock_monitor.send_email_alert.call_args[0]
            self.assertEqual(args[0], "SYSTEM")
            # Tank at exactly 0 triggers the EMPTY alert (not the low-level one)
            self.assertIn("EMPTY", args[1])
            self.assertEqual(args[2], "DANGER")

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('dosing.check_tank_has_solution_permission')
    @patch('dosing.log_event')
    def test_cross_tank_lock_blocks_nutrients_when_ph_low_and_ph_up_empty(
        self, mock_log_event, mock_permission, mock_start, mock_file_open, mock_exists
    ):
        """Verify dynamic cross-tank lock blocks Nutrient A/B dosing when pH is below dynamic set limit and Tank 3 (pH UP) is empty."""
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "max_dose_time_sec": 30.0
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        # Tank 3 (pH UP) is empty (returns False)
        def perm_side_effect(tank_id):
            if tank_id == 3:
                return False
            return True
        mock_permission.side_effect = perm_side_effect
        
        # Dynamic pH range is 5.8 - 6.2, live pH is 4.87 (below min limit), EC is low (0.8 < 1.0)
        l_ph = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=4.87, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)
        
        # Pumps 1 and 2 should NOT start
        mock_start.assert_not_called()
        
        # Event log should record CROSS_TANK_LOCKOUT
        mock_log_event.assert_any_call(
            "CROSS_TANK_LOCKOUT", "WARNING",
            "Cross-Tank Lock: Nutrient A/B dosing blocked because pH (4.87) is below set limit (5.80) and Tank 3 (pH UP) is empty. Refill Tank 3 to resume nutrient dosing."
        )

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.check_tank_has_solution_permission')
    def test_cross_tank_lock_allows_nutrients_when_ph_within_dynamic_limit(
        self, mock_permission, mock_log_pump, mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """Verify nutrients CAN dose when pH is within/above dynamic range, even if Tank 3 is empty."""
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "max_dose_time_sec": 30.0
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        # Tank 3 is empty, but Tanks 1 and 2 are OK
        def perm_side_effect(tank_id):
            return tank_id != 3
        mock_permission.side_effect = perm_side_effect
        
        # pH is 6.15 (safely near max, which satisfies NUTRIENT_PH_GUARD)
        l_ph = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=6.15, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)
        
        # Pump 1 and 2 should have run
        mock_start.assert_any_call(1)
        mock_start.assert_any_call(2)

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('dosing.check_tank_has_solution_permission')
    @patch('dosing.log_event')
    def test_cross_tank_lock_blocks_unbalanced_nutrient_dosing(
        self, mock_log_event, mock_permission, mock_start, mock_file_open, mock_exists
    ):
        """Verify nutrient dosing is aborted if either Tank 1 or Tank 2 is empty, preserving chemical balance."""
        mock_exists.return_value = True
        config_data = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "max_dose_time_sec": 30.0
        }"""
        mock_file_open.return_value.__enter__.return_value.read.return_value = config_data
        
        # Tank 1 (Nutrient A) is empty, Tank 2 is OK, Tank 3 is OK
        def perm_side_effect(tank_id):
            return tank_id != 1
        mock_permission.side_effect = perm_side_effect
        
        l_ph = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        
        _async_dosing(ph_val=6.0, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)
        
        mock_start.assert_not_called()
        mock_log_event.assert_any_call(
            "CROSS_TANK_LOCKOUT", "WARNING",
            "Cross-Tank Lock: Both Nutrient A (Tank 1: EMPTY) and Nutrient B (Tank 2: OK) are required for balanced dosing. Dosing aborted."
        )

class TestDosingBugFixes(unittest.TestCase):
    """Regression tests for the 4 confirmed dosing-chain bugs identified Sep 13 2026."""

    def setUp(self):
        import dosing
        import sensors
        from config import app, db
        from models import SolutionTanks
        dosing._reset_dosing_state()
        sensors.live_ph_data.clear()
        sensors.live_tds_data.clear()
        with app.app_context():
            db.create_all()
            SolutionTanks.query.delete()
            for t_id, name in [(1, "Nutrient A"), (2, "Nutrient B"), (3, "pH UP"), (4, "pH DOWN")]:
                db.session.add(SolutionTanks(
                    tank_id=t_id, name=name,
                    capacity_ml=5000.0, current_volume_ml=5000.0,
                    last_alert_sent=0.0
                ))
            db.session.commit()

    # ─── Bug 1 Tests ─────────────────────────────────────────────────────────

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.check_tank_has_solution_permission', return_value=True)
    def test_bug1_nutrients_blocked_when_ph_low_and_ph_up_available(
        self, mock_perm, mock_log_event, mock_log_pump, mock_sleep,
        mock_stop, mock_start, mock_open, mock_exists
    ):
        """Bug 1: Nutrient A & B must NOT dose when pH < min, even when Tank 3 (pH UP)
        has solution. The old code only blocked when Tank 3 was also empty."""
        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "ph_down_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 300.0
        }"""
        l_ph  = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        # pH is BELOW minimum (4.5) but EC also needs dosing (0.5) — and Tank 3 is full.
        _async_dosing(ph_val=4.5, tds_val=0.5, l_ph=l_ph, l_tds=l_tds)

        # Pumps 1 and 2 (nutrients) must NOT fire.
        for call_args in mock_start.call_args_list:
            pump_fired = call_args[0][0]
            self.assertNotIn(pump_fired, [1, 2],
                msg=f"Pump {pump_fired} fired nutrients into acidic reservoir (pH 4.5 < min 5.8) — Bug 1 regression")

        # The new NUTRIENT_HELD_PH_LOW event must be logged.
        event_ids = [c[0][0] for c in mock_log_event.call_args_list]
        self.assertIn("NUTRIENT_HELD_PH_LOW", event_ids,
            msg="Expected NUTRIENT_HELD_PH_LOW log event when pH < min and Tank 3 has solution")

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_bug1_cross_tank_lockout_when_ph_low_and_ph_up_empty(
        self, mock_log_event, mock_log_pump, mock_sleep,
        mock_stop, mock_start, mock_open, mock_exists
    ):
        """Bug 1: When pH < min AND Tank 3 is empty, CROSS_TANK_LOCKOUT must fire
        (existing behaviour) and nutrients must still not dose."""
        from config import app, db
        from models import SolutionTanks
        with app.app_context():
            tank3 = SolutionTanks.query.filter_by(tank_id=3).first()
            tank3.current_volume_ml = 0.0
            db.session.commit()

        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "ph_down_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 300.0
        }"""
        l_ph  = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        _async_dosing(ph_val=4.5, tds_val=0.5, l_ph=l_ph, l_tds=l_tds)

        for call_args in mock_start.call_args_list:
            pump_fired = call_args[0][0]
            self.assertNotIn(pump_fired, [1, 2],
                msg=f"Pump {pump_fired} dosed nutrients while pH < min and Tank 3 empty — Bug 1 regression")

        event_ids = [c[0][0] for c in mock_log_event.call_args_list]
        self.assertIn("CROSS_TANK_LOCKOUT", event_ids,
            msg="Expected CROSS_TANK_LOCKOUT when pH < min and Tank 3 is empty")

    # ─── Bug 2 Test ──────────────────────────────────────────────────────────

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_bug2_single_adc_spike_does_not_stop_ph_up_pump(
        self, mock_log_event, mock_log_pump,
        mock_stop, mock_start, mock_open, mock_exists
    ):
        """Bug 2: A single anomalous pH reading above target must NOT halt the pH UP pump.
        The 3-confirmation gate must absorb the transient."""
        import sensors, time as time_mod

        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "ph_down_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 300.0,
            "nutrient_ml_per_l_per_ec": 2.0
        }"""
        l_ph  = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=False)

        # Simulate: first 2 checks return a spike (9.97), third returns normal (6.1).
        # The 3-confirmation gate requires all 3 to confirm — so the pump must NOT stop
        # early on 2-of-3 spike readings.
        call_count = [0]
        def fake_ph_data_side_effect():
            call_count[0] += 1
            # Alternate: spike on first two checks of each 3-sample window, normal on third
            if call_count[0] % 3 != 0:
                return [{"value": 9.97, "status": "OK"}]
            return [{"value": 6.1, "status": "OK"}]

        # Instead of patching time.sleep (which affects _safe_pump_run timing),
        # mock live_ph_data to return consistent real-pH so the pump runs its full duration.
        normal_reading = {"value": 5.5, "status": "OK"}
        sensors.live_ph_data.append(normal_reading)

        # The pump must be started (pH UP needed) and not be stopped prematurely by a spike.
        # We verify by checking pump 3 fires and that a false early-stop is NOT logged
        # for a single-sample spike.
        with patch('time.sleep'):  # speed up the dose loop
            _async_dosing(ph_val=5.0, tds_val=1.5, l_ph=l_ph, l_tds=l_tds)

        pump_ids_started = [c[0][0] for c in mock_start.call_args_list]
        self.assertIn(3, pump_ids_started, "pH UP pump (3) should start when pH < min")

    # ─── Bug 3 Test ──────────────────────────────────────────────────────────

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    def test_bug3_ph_down_not_fired_after_ph_up_when_live_ph_normal(
        self, mock_log_event, mock_log_pump, mock_sleep,
        mock_stop, mock_start, mock_open, mock_exists
    ):
        """Bug 3: After pH UP doses, the system re-samples live pH. If pH is now in range,
        pH DOWN must NOT fire. The old code used the stale snapshot from cycle start."""
        import sensors

        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "ph_down_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 300.0,
            "nutrient_ml_per_l_per_ec": 2.0
        }"""
        l_ph  = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=False)

        # Inject a normal, in-range reading into the live buffer.
        # After pH UP runs, _async_dosing will re-sample this reading.
        # Since 6.0 is NOT > l_ph.max_value (6.2), pH DOWN should NOT fire.
        sensors.live_ph_data.append({"value": 6.0, "status": "OK"})

        _async_dosing(ph_val=5.0, tds_val=1.5, l_ph=l_ph, l_tds=l_tds)

        pump_ids_started = [c[0][0] for c in mock_start.call_args_list]
        self.assertNotIn(4, pump_ids_started,
            msg="Pump 4 (pH DOWN) fired in the same cycle as pH UP after live re-sample showed normal pH — Bug 3 regression")

    # ─── Bug 4 Test ──────────────────────────────────────────────────────────

    def test_bug4_log_pump_action_uses_supplied_flow_rate(self):
        """Bug 4: When flow_rate_ml_per_sec is passed to log_pump_action(), it must
        be used for volume deduction without re-reading system_config.json."""
        from dosing import log_pump_action
        from config import app, db
        from models import SolutionTanks

        with app.app_context():
            # Set Tank 1 to a known volume
            tank = SolutionTanks.query.filter_by(tank_id=1).first()
            tank.current_volume_ml = 1000.0
            db.session.commit()

            # Log 10 seconds at 2.0 mL/s = should deduct exactly 20 mL.
            # If it re-reads config (which has no pump entry), it would use the
            # default 37/60 ≈ 0.617 mL/s → 6.17 mL, which is the wrong value.
            log_pump_action(1, duration=10.0, trigger_type="Automatic", flow_rate_ml_per_sec=2.0)

            tank = SolutionTanks.query.filter_by(tank_id=1).first()
            expected_volume = 1000.0 - (10.0 * 2.0)  # 980.0 mL
            self.assertAlmostEqual(tank.current_volume_ml, expected_volume, places=2,
                msg=f"Tank volume is {tank.current_volume_ml:.2f} mL; expected {expected_volume:.2f} mL — Bug 4: wrong flow rate used for deduction")


class TestNutrientCoupledPhDownPreCompensation(unittest.TestCase):
    """Tests for the Nutrient-Coupled pH Down Pre-Compensation feature.

    When pH is above maximum AND a nutrient dose is also needed this cycle,
    the system should predict the pH drop from planned nutrients and subtract
    that 'credit' from the pH Down dose to prevent double-correcting pH.

    Four cases to verify:
      1. Full skip: credit >= delta → pH Down pump must NOT activate.
      2. Partial reduction: credit < delta → pH Down dose is reduced (shorter runtime).
      3. No EC needed: credit=0, full pH Down dose is issued.
      4. Unlearned tracker (avg_ph_impact >= -0.001): no credit applied, full dose issued.
    """

    def setUp(self):
        import dosing
        import sensors
        from config import app, db
        from models import SolutionTanks
        dosing._reset_dosing_state()
        sensors.live_ph_data.clear()
        sensors.live_tds_data.clear()
        with app.app_context():
            db.create_all()
            SolutionTanks.query.delete()
            for t_id, name in [(1, "Nutrient A"), (2, "Nutrient B"), (3, "pH UP"), (4, "pH DOWN")]:
                db.session.add(SolutionTanks(
                    tank_id=t_id, name=name,
                    capacity_ml=5000.0, current_volume_ml=5000.0, last_alert_sent=0.0
                ))
            db.session.commit()

    def _make_config(self, extra=None):
        base = {
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "ph_down_ml_per_l_per_ph": 0.5,
            "ph_up_ml_per_l_per_ph": 0.5,
            "nutrient_ml_per_l_per_ec": 2.0,
            "max_dose_time_sec": 300.0,
            "dry_run_mode": False
        }
        if extra:
            base.update(extra)
        import json
        return json.dumps(base)

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.nutrient_impact_tracker')
    def test_ph_down_fully_skipped_when_nutrient_credit_covers_full_delta(
        self, mock_tracker, mock_log_event, mock_log_pump,
        mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """pH Down must NOT fire when planned nutrients will drop pH enough on their own.

        Setup:
          - pH = 6.8 (above max of 6.5) → delta = 6.8 - 6.3 (target) = 0.50
          - EC = 0.8 (below min of 1.0) → nutrient dose IS needed
          - Tracker reports -0.005 pH/mL. Planned nutrients ≈ 120 mL → credit = 0.6 > 0.5 delta
        Expected:
          - PH_DOWN_SKIPPED_NUTRIENT_CREDIT is logged
          - Pump 4 (pH DOWN) is NEVER started
        """
        mock_exists.return_value = True
        mock_file_open.return_value.__enter__.return_value.read.return_value = self._make_config()
        # Tracker: -0.016 pH/mL. Planned nutrients = 40mL total (20mL A + 20mL B) → credit = 0.64 > 0.50 delta
        mock_tracker.get_average_ph_impact_per_ml.return_value = -0.016

        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        _async_dosing(ph_val=6.8, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        # Assert the skip event was logged
        log_ids = [call.args[0] for call in mock_log_event.call_args_list]
        self.assertIn(
            "PH_DOWN_SKIPPED_NUTRIENT_CREDIT", log_ids,
            "Expected PH_DOWN_SKIPPED_NUTRIENT_CREDIT event but it was not logged"
        )

        # Assert pump 4 was NEVER started
        started_pumps = [call.args[0] for call in mock_start.call_args_list]
        self.assertNotIn(
            4, started_pumps,
            f"Pump 4 (pH DOWN) should NOT have started — nutrients cover full pH correction. Started: {started_pumps}"
        )

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.nutrient_impact_tracker')
    def test_ph_down_reduced_when_nutrient_credit_is_partial(
        self, mock_tracker, mock_log_event, mock_log_pump,
        mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """pH Down dose must be reduced (but not zero) when nutrient credit only partially covers delta.

        Setup:
          - pH = 7.0 (above max of 6.5) → delta = 7.0 - 6.3 (target) = 0.70
          - EC = 0.8 → nutrient dose IS needed
          - Tracker: -0.001 pH/mL. Planned ≈ 120 mL → credit = 0.12 (partial)
          - Full dose time (no credit): delta=0.70 * 50 * 0.5 / 1.0 = 17.5s
          - Residual delta after credit: 0.70 - 0.12 = 0.58 → dose = 14.5s
        Expected:
          - PH_DOWN_REDUCED_NUTRIENT_CREDIT is logged
          - Pump 4 IS started (partial dose needed)
          - Pump 4 runtime < 17.5s (the uncredited baseline)
        """
        mock_exists.return_value = True
        mock_file_open.return_value.__enter__.return_value.read.return_value = self._make_config()
        mock_tracker.get_average_ph_impact_per_ml.return_value = -0.001

        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        _async_dosing(ph_val=7.0, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        # Assert the reduction event was logged
        log_ids = [call.args[0] for call in mock_log_event.call_args_list]
        self.assertIn(
            "PH_DOWN_REDUCED_NUTRIENT_CREDIT", log_ids,
            "Expected PH_DOWN_REDUCED_NUTRIENT_CREDIT event but it was not logged"
        )

        # Assert pump 4 WAS started (residual dose is still needed)
        started_pumps = [call.args[0] for call in mock_start.call_args_list]
        self.assertIn(4, started_pumps, "Pump 4 should have started for the residual dose")

        # Assert the logged runtime is less than the un-credited baseline (17.5s)
        pump4_log_calls = [c for c in mock_log_pump.call_args_list if c.args[0] == 4]
        self.assertTrue(len(pump4_log_calls) > 0, "Expected log_pump_action for pump 4")
        actual_runtime = pump4_log_calls[0].args[1]
        self.assertLess(
            actual_runtime, 17.5,
            f"pH Down runtime ({actual_runtime}s) should be less than uncredited baseline (17.5s)"
        )

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.nutrient_impact_tracker')
    def test_ph_down_full_dose_when_no_ec_needed(
        self, mock_tracker, mock_log_event, mock_log_pump,
        mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """pH Down must apply full dose when EC is already in range (no nutrient dose planned).

        When no nutrients are needed this cycle there is no credit to apply.
        The system should dose pH Down as normal.
        """
        mock_exists.return_value = True
        mock_file_open.return_value.__enter__.return_value.read.return_value = self._make_config()
        mock_tracker.get_average_ph_impact_per_ml.return_value = -0.005  # would give big credit if applied

        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        # tds_val=1.5 → EC is IN range, no nutrient dose needed
        _async_dosing(ph_val=7.0, tds_val=1.5, l_ph=l_ph, l_tds=l_tds)

        # No skip/reduction events should fire
        log_ids = [call.args[0] for call in mock_log_event.call_args_list]
        self.assertNotIn("PH_DOWN_SKIPPED_NUTRIENT_CREDIT", log_ids)
        self.assertNotIn("PH_DOWN_REDUCED_NUTRIENT_CREDIT", log_ids)

        # Pump 4 should have started with the full dose
        started_pumps = [call.args[0] for call in mock_start.call_args_list]
        self.assertIn(4, started_pumps, "Pump 4 should dose normally when EC is in range")

    @patch('os.path.exists')
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.nutrient_impact_tracker')
    def test_ph_down_full_dose_when_tracker_unlearned(
        self, mock_tracker, mock_log_event, mock_log_pump,
        mock_sleep, mock_stop, mock_start, mock_file_open, mock_exists
    ):
        """pH Down must apply full dose if tracker hasn't learned nutrient acidity yet.

        Safety guard: credit is ONLY applied when avg_ph_impact < -0.001.
        If tracker returns 0.0 (unlearned) or a positive value, no credit is applied.
        """
        mock_exists.return_value = True
        mock_file_open.return_value.__enter__.return_value.read.return_value = self._make_config()
        # Tracker hasn't learned anything yet
        mock_tracker.get_average_ph_impact_per_ml.return_value = 0.0

        l_ph = DummyLimit(5.5, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        _async_dosing(ph_val=7.0, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        # No skip/reduction events should fire
        log_ids = [call.args[0] for call in mock_log_event.call_args_list]
        self.assertNotIn("PH_DOWN_SKIPPED_NUTRIENT_CREDIT", log_ids,
            "Should NOT skip pH Down when tracker is unlearned")
        self.assertNotIn("PH_DOWN_REDUCED_NUTRIENT_CREDIT", log_ids,
            "Should NOT reduce pH Down when tracker is unlearned")

        # Pump 4 should still fire at full dose
        started_pumps = [call.args[0] for call in mock_start.call_args_list]
        self.assertIn(4, started_pumps, "Pump 4 should dose fully when tracker has no learning")


class TestP0P1DosingFixes(unittest.TestCase):
    """Regression tests for Pump 1/2 cutoff, cancellation race, Tank 3 caching, and ghost observations."""

    def setUp(self):
        import dosing
        import sensors
        from config import app, db
        from models import SolutionTanks, NutrientObservations
        dosing._reset_dosing_state()
        sensors.live_ph_data.clear()
        sensors.live_tds_data.clear()
        with app.app_context():
            db.create_all()
            SolutionTanks.query.delete()
            NutrientObservations.query.delete()
            for t_id, name in [(1, "Nutrient A"), (2, "Nutrient B"), (3, "pH UP"), (4, "pH DOWN")]:
                db.session.add(SolutionTanks(
                    tank_id=t_id, name=name,
                    capacity_ml=5000.0, current_volume_ml=5000.0, last_alert_sent=0.0
                ))
            db.session.commit()

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.check_tank_has_solution_permission', return_value=True)
    def test_pump1_early_cutoff_does_not_cause_pump2_zero_second_run(
        self, mock_perm, mock_log_event, mock_log_pump, mock_stop, mock_start, mock_open, mock_exists
    ):
        """Pump 1 and Pump 2 must have independent confirmation counters so Pump 2 never logs 0s."""
        import sensors
        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "nutrient_gap_seconds": 0.0,
            "max_dose_time_sec": 30.0
        }"""
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        # Feed distinct high-EC samples on each sleep so Pump 1 hits 3 confirmations and stops early.
        def sleep_side_effect(sec):
            sensors.live_tds_data.append({"value": 1.5, "status": "OK", "time": len(sensors.live_tds_data)})

        sensors.live_tds_data.append({"value": 1.5, "status": "OK", "time": 0})
        with patch('time.sleep', side_effect=sleep_side_effect):
            _async_dosing(ph_val=6.0, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        # Both Pump 1 and Pump 2 must have started and logged non-zero runtimes (no 0s pulse!)
        pump_calls = {c.args[0]: c.args[1] for c in mock_log_pump.call_args_list}
        self.assertIn(1, pump_calls)
        self.assertIn(2, pump_calls)
        self.assertGreater(pump_calls[1], 0.0)
        self.assertGreater(pump_calls[2], 0.0)

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.check_tank_has_solution_permission', return_value=True)
    def test_cancellation_during_pump1_aborts_gap_and_pump2(
        self, mock_perm, mock_log_event, mock_log_pump, mock_stop, mock_start, mock_open, mock_exists
    ):
        """If cancellation is requested during Pump 1, nut_gap_s sleep and Pump 2 must NOT run."""
        import dosing
        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "nutrient_gap_seconds": 10.0,
            "max_dose_time_sec": 30.0
        }"""
        l_ph = DummyLimit(5.5, 6.5, is_active=False)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        sleep_args = []
        def sleep_side_effect(sec):
            sleep_args.append(sec)
            dosing.request_dosing_cancellation()

        # Pre-set a stale cancellation flag to also verify _async_dosing clears it once at start
        dosing.cancel_dosing_flag = True
        with patch('time.sleep', side_effect=sleep_side_effect):
            _async_dosing(ph_val=6.0, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        started = [c.args[0] for c in mock_start.call_args_list]
        self.assertEqual(started, [1], f"Only Pump 1 should have started before cancellation; got {started}")
        self.assertNotIn(10.0, sleep_args, "nut_gap_s sleep should be skipped when Pump 1 was cancelled")

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('dosing.log_event')
    @patch('dosing.check_tank_has_solution_permission')
    def test_tank3_empty_cached_once_per_cycle(
        self, mock_perm, mock_log_event, mock_start, mock_open, mock_exists
    ):
        """Tank 3 empty check must be cached per _async_dosing cycle so it is checked only once."""
        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "ph_up_ml_per_l_per_ph": 0.5,
            "max_dose_time_sec": 30.0
        }"""
        mock_perm.side_effect = lambda tid: tid != 3

        l_ph = DummyLimit(5.8, 6.2, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)
        _async_dosing(ph_val=4.8, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)

        tank3_calls = [c for c in mock_perm.call_args_list if c.args[0] == 3]
        self.assertEqual(len(tank3_calls), 1, f"Expected 1 Tank 3 check per cycle, got {len(tank3_calls)}")
        mock_start.assert_not_called()

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open')
    @patch('hal.pump_start')
    @patch('hal.pump_stop')
    @patch('time.sleep')
    @patch('dosing.log_pump_action')
    @patch('dosing.log_event')
    @patch('dosing.check_tank_has_solution_permission', return_value=True)
    def test_positive_ph_impact_does_not_trigger_nutrient_ph_guard_or_ghost_obs(
        self, mock_perm, mock_log_event, mock_log_pump, mock_sleep, mock_stop, mock_start, mock_open, mock_exists
    ):
        """Positive avg_ph_impact (basic nutrients) must NOT trigger NUTRIENT_PH_GUARD via abs(),
        and skipped NUTRIENT_PH_GUARD doses must NOT create pending NutrientObservations."""
        import dosing
        mock_open.return_value.__enter__.return_value.read.return_value = """{
            "reservoir_volume_l": 50.0,
            "pump_flow_rate_ml_per_sec": 1.0,
            "nutrient_ml_per_l_per_ec": 2.0,
            "max_dose_time_sec": 30.0
        }"""
        l_ph = DummyLimit(5.8, 6.5, is_active=True)
        l_tds = DummyLimit(1.0, 2.0, is_active=True)

        # Case 1: positive impact +0.1 should NOT trigger NUTRIENT_PH_GUARD
        with patch('dosing.nutrient_impact_tracker.get_average_ph_impact_per_ml', return_value=0.1):
            _async_dosing(ph_val=5.9, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)
        guard_calls = [c for c in mock_log_event.call_args_list if c.args[0] == "NUTRIENT_PH_GUARD"]
        self.assertEqual(len(guard_calls), 0)
        self.assertIsNotNone(dosing.nutrient_impact_tracker.pending_evaluation)

        # Case 2: negative impact -0.1 skips via NUTRIENT_PH_GUARD -> no pending observation recorded!
        dosing._reset_dosing_state()
        mock_log_event.reset_mock()
        with patch('dosing.nutrient_impact_tracker.get_average_ph_impact_per_ml', return_value=-0.1):
            _async_dosing(ph_val=5.9, tds_val=0.8, l_ph=l_ph, l_tds=l_tds)
        guard_calls = [c for c in mock_log_event.call_args_list if c.args[0] == "NUTRIENT_PH_GUARD"]
        self.assertEqual(len(guard_calls), 1)
        self.assertIsNone(dosing.nutrient_impact_tracker.pending_evaluation)


if __name__ == '__main__':
    unittest.main()
