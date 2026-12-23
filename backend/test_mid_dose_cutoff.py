import unittest
from unittest.mock import patch, MagicMock
import time

class TestMidDoseCutoff(unittest.TestCase):
    def setUp(self):
        import dosing
        dosing.cancel_dosing_flag = False

    @patch('dosing.hal.pump_start')
    @patch('dosing.hal.pump_stop')
    @patch('dosing.log_event')
    def test_safe_pump_run_normal_completion(self, mock_log_event, mock_pump_stop, mock_pump_start):
        from dosing import _safe_pump_run
        # Run a 0.2s pump run without cutoff
        _safe_pump_run(1, 0.2)
        mock_pump_start.assert_called_once_with(1)
        mock_pump_stop.assert_called_once_with(1)
        # Should NOT log MID_DOSE_TARGET_REACHED
        self.assertFalse(any(call[0][0] == "MID_DOSE_TARGET_REACHED" for call in mock_log_event.call_args_list))

    @patch('dosing.hal.pump_start')
    @patch('dosing.hal.pump_stop')
    @patch('dosing.log_event')
    def test_safe_pump_run_early_target_cutoff(self, mock_log_event, mock_pump_stop, mock_pump_start):
        from dosing import _safe_pump_run
        
        counter = {"count": 0}
        def stop_check():
            counter["count"] += 1
            if counter["count"] >= 2:
                return True, "Simulated target reached"
            return False, None

        # Plan for 5.0 seconds, but stop_check triggers on 2nd step (~0.2s)
        start_time = time.time()
        _safe_pump_run(1, 5.0, stop_condition_fn=stop_check)
        elapsed = time.time() - start_time

        # Must have completed in < 1 second due to early cutoff
        self.assertLess(elapsed, 1.0)
        mock_pump_start.assert_called_once_with(1)
        mock_pump_stop.assert_called_once_with(1)
        
        # Must log MID_DOSE_TARGET_REACHED
        logged_events = [call[0][0] for call in mock_log_event.call_args_list]
        self.assertIn("MID_DOSE_TARGET_REACHED", logged_events)

    @patch('dosing.hal.pump_start')
    @patch('dosing.hal.pump_stop')
    @patch('dosing.log_event')
    def test_safe_pump_run_zero_duration_does_not_pulse_gpio(self, mock_log_event, mock_pump_stop, mock_pump_start):
        from dosing import _safe_pump_run
        actual = _safe_pump_run(2, 0.0)
        self.assertEqual(actual, 0.0)
        mock_pump_start.assert_not_called()
        mock_pump_stop.assert_not_called()

    @patch('dosing.hal.pump_start')
    @patch('dosing.hal.pump_stop')
    @patch('dosing.log_event')
    def test_safe_pump_run_checks_stop_condition_before_pump_start(self, mock_log_event, mock_pump_stop, mock_pump_start):
        from dosing import _safe_pump_run
        actual = _safe_pump_run(2, 5.0, stop_condition_fn=lambda: (True, "Target already met"))
        self.assertEqual(actual, 0.0)
        mock_pump_start.assert_not_called()
        mock_pump_stop.assert_not_called()
        logged_events = [call[0][0] for call in mock_log_event.call_args_list]
        self.assertIn("MID_DOSE_TARGET_REACHED", logged_events)

    def test_make_target_stop_check_does_not_triple_count_same_sample(self):
        from collections import deque
        from dosing import _make_target_stop_check

        buf = deque(maxlen=60)
        check_fn = _make_target_stop_check(buf, lambda v, t: v >= t, 1.2, "EC")

        # Poll the exact same reading object 5 times (simulating 0.1s polls of a 0.5s tick)
        buf.append({"value": 1.3, "status": "OK", "time": 100.0})
        for _ in range(5):
            should_stop, _ = check_fn()
            self.assertFalse(should_stop, "Same sample polled multiple times must count only once")

        # Two more distinct samples should reach 3 confirmations and trigger stop
        buf.append({"value": 1.3, "status": "OK", "time": 100.5})
        self.assertFalse(check_fn()[0])
        buf.append({"value": 1.3, "status": "OK", "time": 101.0})
        should_stop, reason = check_fn()
        self.assertTrue(should_stop)
        self.assertIn("EC reached target", reason)

if __name__ == '__main__':
    unittest.main()
