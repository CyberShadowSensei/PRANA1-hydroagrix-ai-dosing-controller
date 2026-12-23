"""Test Suite: Alert Notification Daemon & Anti-Flapping
Verifies email throttling, backoff progression, drain cycle suppression, and recovery cooldowns.
"""
import sys
import pytest
from unittest.mock import patch, MagicMock
from datetime import datetime, timedelta

sys.modules['smbus2'] = MagicMock()
sys.modules['grove'] = MagicMock()
sys.modules['grove.grove_moisture_sensor'] = MagicMock()
sys.modules['RPi'] = MagicMock()
sys.modules['RPi.GPIO'] = MagicMock()
try:
    import cv2
except ImportError:
    sys.modules['cv2'] = MagicMock()

from config import app, db
from models import EmailBacklog, SensorLimits, EventLog, EmailAuditLog
from checkSensorMail import SensorMonitor
import smtplib

@pytest.fixture
def client():
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    
    with app.test_client() as client:
        with app.app_context():
            db.create_all()
            yield client
            db.session.remove()
            db.drop_all()

@pytest.fixture
def monitor():
    m = SensorMonitor()
    m.email_config = {
        'smtp_server': 'smtp.gmail.com',
        'smtp_port': 587,
        'sender_email': 'test@gmail.com',
        'sender_password': 'pass',
        'receiver_email': 'test2@gmail.com'
    }
    return m

def test_muted_humidity(client, monitor):
    with patch.object(monitor, '_add_to_backlog') as mock_backlog:
        with patch('smtplib.SMTP') as mock_smtp:
            monitor.check_sensor_reading('humidity', 99.0)
            mock_smtp.assert_not_called()
            mock_backlog.assert_not_called()

def test_warning_vs_danger_severity(client, monitor):
    user_limits = {'min': 1.0, 'max': 2.0}
    with patch.object(monitor, 'send_email_alert') as mock_send_email:
        monitor.check_sensor_reading('tds', 2.5, user_limits)
        mock_send_email.assert_not_called()
        log = EventLog.query.filter_by(category="WARNING").first()
        assert log is not None
        assert "slightly outside limits" in log.message
        
        monitor.check_sensor_reading('tds', 8.5, user_limits)
        mock_send_email.assert_called_once()
        log2 = EventLog.query.filter_by(category="DANGER").first()
        assert log2 is not None

def test_offline_backlog_50_cap(client, monitor):
    with patch('smtplib.SMTP', side_effect=smtplib.SMTPException("Mocked exception")):
        for i in range(55):
            monitor.send_email_alert('tds', f'error {i}', 'DANGER', bypass_cooldown=True)
            
    count = EmailBacklog.query.count()
    assert count == 50
    oldest = EmailBacklog.query.order_by(EmailBacklog.created_at.asc()).first()
    assert "error 0" not in oldest.body_text
    assert "error 1" not in oldest.body_text

def test_offline_backlog_expiration(client, monitor):
    with app.app_context():
        old_email = EmailBacklog(subject="Old", body_text="text", recipients="test@test.com", created_at=datetime.utcnow() - timedelta(hours=25))
        db.session.add(old_email)
        db.session.commit()
        
    from main import email_backlog_loop
    with patch('time.sleep', side_effect=StopIteration("StopLoop")):
        try:
            email_backlog_loop()
        except StopIteration:
            pass
            
    with app.app_context():
        count = EmailBacklog.query.count()
        assert count == 0

def test_email_backlog_resilience_to_bad_recipient(client, monitor):
    with app.app_context():
        bad_item = EmailBacklog(subject="Bad", body_text="text1", recipients="bad@invalid.com", created_at=datetime.utcnow() - timedelta(minutes=10))
        good_item = EmailBacklog(subject="Good", body_text="text2", recipients="good@valid.com", created_at=datetime.utcnow() - timedelta(minutes=5))
        db.session.add(bad_item)
        db.session.add(good_item)
        db.session.commit()

        bad_id = bad_item.id
        good_id = good_item.id

    from main import process_email_backlog_items
    
    mock_smtp_inst = MagicMock()
    # First send_message fails with SMTPRecipientsRefused, second succeeds
    mock_smtp_inst.send_message.side_effect = [smtplib.SMTPRecipientsRefused({'bad@invalid.com': (550, b'User unknown')}), None]

    with patch('checkSensorMail.SensorMonitor', return_value=monitor), \
         patch('sensors.sensor_monitor', monitor), \
         patch('smtplib.SMTP', return_value=mock_smtp_inst):
        process_email_backlog_items()


    with app.app_context():
        # Bad item should be deleted, good item should also be sent and deleted
        remaining = EmailBacklog.query.all()
        remaining_ids = [r.id for r in remaining]
        assert bad_id not in remaining_ids
        assert good_id not in remaining_ids

def test_check_sensor_reading_deadband_recovery(client, monitor):
    """Verify deadband sensor recovery alerting and threshold hysteresis."""
    monitor.sensor_states['ph']['is_faulted'] = True
    
    with patch.object(monitor, 'send_email_alert') as mock_send_email, \
         patch.object(monitor, '_log_to_db') as mock_log_db:
        
        # Reading 2.6 is within absolute range [2.5, 11.5], but outside deadband bounds [2.7, 11.3]
        monitor.check_sensor_reading('ph', 2.6, user_limits={'is_active': True, 'min': 5.5, 'max': 6.5})
        mock_send_email.assert_not_called()
        assert monitor.sensor_states['ph']['is_faulted'] is True
        
        # Reading 6.0 is inside deadband bounds [2.7, 11.3] -> recovery triggered
        monitor.check_sensor_reading('ph', 6.0, user_limits={'is_active': True, 'min': 5.5, 'max': 6.5})
        mock_send_email.assert_called_once_with('ph', 'Sensor recovered! Current value: 6.0', 'RECOVERY', bypass_cooldown=False)
        mock_log_db.assert_any_call('PH_RECOVERY', 'RECOVERY', 'Sensor recovered! Current value: 6.0', {'value': 6.0})
        assert monitor.sensor_states['ph']['is_faulted'] is False

def test_send_email_alert_cooldown_enforcement_and_bypass(client, monitor):
    """Verify notification cooldown enforcement suppresses duplicate alerts unless bypass_cooldown is True."""
    with patch('smtplib.SMTP') as mock_smtp:
        monitor.send_email_alert('ph', 'pH out of range', 'DANGER')
        assert mock_smtp.called
        mock_smtp.reset_mock()
        
        # Second alert within cooldown window (4h) without bypass is suppressed
        monitor.send_email_alert('ph', 'pH out of range 2', 'DANGER', bypass_cooldown=False)
        mock_smtp.assert_not_called()
        
        # Third alert with bypass_cooldown=True is sent immediately
        monitor.send_email_alert('ph', 'pH out of range 3', 'DANGER', bypass_cooldown=True)
        assert mock_smtp.called

def test_multi_recipient_address_parsing(client, monitor):
    """Verify multi-recipient email address parsing for comma and semicolon separated strings."""
    monitor.email_config['receiver_email'] = 'grower@farm.com; manager@farm.com, tech@farm.com'
    
    with patch('smtplib.SMTP') as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server
        
        monitor.send_email_alert('ph', 'Emergency', 'DANGER', bypass_cooldown=True)
        
        assert mock_server.send_message.called
        call_kwargs = mock_server.send_message.call_args[1]
        assert call_kwargs['to_addrs'] == ['grower@farm.com', 'manager@farm.com', 'tech@farm.com']

def test_send_report_html_and_attachments(client, monitor):
    """Verify send_report includes HTML body and MIMEApplication attachments."""
    attachments = {
        'digest.pdf': b'%PDF-1.4 sample content',
        'metrics.csv': b'timestamp,ph,ec\n1000,6.0,1.5'
    }
    html_custom = "<h1>Daily Farm Report</h1>"
    
    with patch('smtplib.SMTP') as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server
        
        success, msg = monitor.send_report(
            subject="Daily Summary",
            body="Plain text fallback",
            attachments=attachments,
            html_body=html_custom
        )
        
        assert success is True
        assert mock_server.send_message.called
        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg['Subject'] == "Daily Summary"
        payloads = sent_msg.get_payload()
        attachment_names = [p.get_filename() for p in payloads if p.get_filename()]
        assert 'digest.pdf' in attachment_names
        assert 'metrics.csv' in attachment_names

def test_placeholder_email_stubbing_behavior(client):
    """Verify placeholder email config prints stubs and returns without attempting SMTP connections."""
    m = SensorMonitor()
    m.email_config = {
        'sender_email': 'placeholder@gmail.com',
        'receiver_email': 'placeholder_recipient@gmail.com'
    }
    
    with patch('smtplib.SMTP') as mock_smtp:
        m.send_email_alert('ph', 'Stub Test', 'DANGER')
        mock_smtp.assert_not_called()
        
        success, res = m.send_report('Stub Report', 'Body')
        assert success is True
        assert "Stubbed" in res
        mock_smtp.assert_not_called()

def test_email_audit_logging(client, monitor):
    """Verify that email delivery attempts log correctly to EmailAuditLog."""
    # 1. Test STUBBED audit logging
    stub_monitor = SensorMonitor()
    stub_monitor.email_config = {
        'sender_email': 'placeholder@gmail.com',
        'receiver_email': 'recipient@gmail.com'
    }
    stub_monitor.send_email_alert('ph', 'Stubbed testing alert', 'DANGER')
    audit1 = EmailAuditLog.query.filter_by(status='STUBBED').first()
    assert audit1 is not None
    assert audit1.sensor_name == 'ph'
    assert 'DANGER' in audit1.alert_type

    # 2. Test SENT audit logging
    with patch('smtplib.SMTP') as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server
        monitor.send_email_alert('tds', 'Value out of bounds', 'DANGER', bypass_cooldown=True)
        
        audit2 = EmailAuditLog.query.filter_by(status='SENT').first()
        assert audit2 is not None
        assert audit2.sensor_name == 'tds'
        assert audit2.recipients == 'test2@gmail.com'

    # 3. Test SKIPPED_COOLDOWN audit logging
    with patch('smtplib.SMTP') as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server
        # Trigger another TDS alert immediately without bypass_cooldown
        monitor.send_email_alert('tds', 'Another bounds alert', 'DANGER', bypass_cooldown=False)
        
        audit3 = EmailAuditLog.query.filter_by(status='SKIPPED_COOLDOWN').first()
        assert audit3 is not None
        assert audit3.sensor_name == 'tds'

    # 4. Test FAILED audit logging
    with patch('smtplib.SMTP', side_effect=Exception("SMTP Connection Error")):
        monitor.send_email_alert('ph', 'Connection fail alert', 'DANGER', bypass_cooldown=True)
        
        audit4 = EmailAuditLog.query.filter_by(status='FAILED').first()
        assert audit4 is not None
        assert audit4.sensor_name == 'ph'
        assert 'SMTP Connection Error' in audit4.error_message

    # 5. Test capacity bounding (keeps at most 500 records)
    EmailAuditLog.query.delete()
    db.session.commit()
    for i in range(550):
        monitor._log_audit(f"Subject {i}", "test@test.com", "REPORT", "SENT")
    
    count = EmailAuditLog.query.count()
    assert count <= 500

def test_check_sensor_reading_null_debouncing(client, monitor):
    """Verify check_sensor_reading debounces None/NULL readings up to min_consecutive."""
    user_limits = {'min': 5.5, 'max': 6.5, 'is_active': True}
    with patch.object(monitor, 'send_email_alert') as mock_send_email:
        # Ticks 1-9 with value=None and min_consecutive=10 -> silent hold (0 alerts)
        for i in range(1, 10):
            monitor.check_sensor_reading('ph', None, user_limits, min_consecutive=10)
            mock_send_email.assert_not_called()
            assert monitor.sensor_states['ph']['consecutive_null'] == i

        # Tick 10 with value=None -> triggers email alert
        monitor.check_sensor_reading('ph', None, user_limits, min_consecutive=10)
        assert monitor.sensor_states['ph']['consecutive_null'] == 10
        mock_send_email.assert_called_once()
        assert "no reading" in mock_send_email.call_args[0][1]

        # Valid reading resets consecutive_null to 0
        monitor.check_sensor_reading('ph', 6.0, user_limits, min_consecutive=10)
        assert monitor.sensor_states['ph']['consecutive_null'] == 0


def test_process_status_mail_check_suppressed_during_drain_cycle(client, monitor):
    """Verify process_status_mail_check suppresses alert evaluation during active drain cycle."""
    from sensors import circulation_tracker, live_ph_data, live_tds_data
    from routes import process_status_mail_check

    live_ph_data.clear()
    live_tds_data.clear()
    live_ph_data.append({"value": 0.0, "status": "DRAIN_CYCLE", "is_drain_cycle": True, "time": datetime.now()})
    live_tds_data.append({"value": 0.0, "status": "DRAIN_CYCLE", "is_drain_cycle": True, "time": datetime.now()})

    circulation_tracker.is_drain_cycle = True
    try:
        with patch('routes.sensor_monitor', monitor), patch.object(monitor, 'check_sensor_reading') as mock_check:
            process_status_mail_check()
            mock_check.assert_not_called()
    finally:
        circulation_tracker.is_drain_cycle = False


def test_anti_flapping_suppresses_rapid_re_fault_within_2h(client, monitor):
    """Verify that rapid flapping (fault -> recovery -> fault within 2h) does not bypass notification cooldown."""
    user_limits = {'min': 5.5, 'max': 6.5, 'is_active': True}
    sensor = 'ph'

    with patch.object(monitor, '_is_dummy_config', return_value=False), patch('smtplib.SMTP'):
        # 1. Initial fault -> sends email
        monitor.check_sensor_reading(sensor, 1.5, user_limits, min_consecutive=1)
        log1 = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).first()
        assert log1.status == "SENT"
        assert log1.alert_type == "DANGER"

        # 2. Recovery 15 minutes later -> sends recovery email
        monitor.sensor_states[sensor]['last_notification'] = datetime.now() - timedelta(minutes=15)
        monitor.check_sensor_reading(sensor, 6.0, user_limits, min_consecutive=1)
        log2 = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).first()
        assert log2.status == "SENT"
        assert log2.alert_type == "RECOVERY"

        # 3. Flapping fault 20 minutes later (within 2h of previous notification) -> suppressed by cooldown!
        monitor.check_sensor_reading(sensor, 1.5, user_limits, min_consecutive=1)
        log3 = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).first()
        assert log3.status == "SKIPPED_COOLDOWN"


def test_recovery_email_cooldown_1h(client, monitor):
    """Verify that multiple recovery events within 1 hour are rate-limited to avoid recovery email spam."""
    sensor = 'tds'
    with patch.object(monitor, '_is_dummy_config', return_value=False), patch('smtplib.SMTP'):
        # First recovery -> SENT
        monitor.send_email_alert(sensor, "TDS recovered", "RECOVERY")
        log1 = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).first()
        assert log1.status == "SENT"

        # Second recovery 10 mins later -> SKIPPED_COOLDOWN
        monitor.send_email_alert(sensor, "TDS recovered again", "RECOVERY")
        log2 = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).first()
        assert log2.status == "SKIPPED_COOLDOWN"


def test_digest_readings_avoid_drain_cycle_ec_dip(client):
    """Verify _get_digest_sensor_readings never reports a drain-cycle EC dip as reservoir EC."""
    from models import TDSData, PHData
    from sensors import live_ph_data, live_tds_data, live_th_data
    from routes import _get_digest_sensor_readings

    live_ph_data.clear()
    live_tds_data.clear()
    live_th_data.clear()
    live_th_data.append({"t": 22.0, "h": 70.0, "status": "OK", "time": datetime.now()})

    # Case A: live buffer still contains an earlier submerged sample before drain began
    live_ph_data.append({"value": 5.9, "status": "OK", "is_drain_cycle": False})
    live_ph_data.append({"value": 5.8, "status": "DRAIN_CYCLE", "is_drain_cycle": True})
    live_tds_data.append({"value": 1.05, "effective_value": 1.05, "status": "OK", "is_drain_cycle": False})
    live_tds_data.append({"value": 0.43, "effective_value": 1.05, "status": "DRAIN_CYCLE", "is_drain_cycle": True})

    ph, tds, note, t, h = _get_digest_sensor_readings()
    assert ph == 5.9
    assert tds == 1.05
    assert note == ""

    # Case B: all live samples are confirmed periodic drain cycle -> uses effective_value plateau
    live_tds_data.clear()
    live_tds_data.append({"value": 0.43, "effective_value": 1.08, "status": "DRAIN_CYCLE", "is_drain_cycle": True})
    _, tds_b, note_b, _, _ = _get_digest_sensor_readings()
    assert tds_b == 1.08
    assert "water cycle active" in note_b

    # Case C: unconfirmed drain cycle (effective_value == raw 0.43) falls back to clean TDSData DB average
    live_tds_data.clear()
    live_tds_data.append({"value": 0.43, "effective_value": 0.43, "status": "LOW_EC_ALERT", "is_drain_cycle": True})
    db_tds = [TDSData(tds_value=0.98, water_temp=22.0, air_temp=24.0)]
    _, tds_c, note_c, _, _ = _get_digest_sensor_readings(tds_rows=db_tds)
    assert tds_c == 0.98
    assert "water cycle active" in note_c


def test_digest_event_summary_formats_ist_timestamps(client, monitor):
    """Verify digest event summary converts UTC timestamps to IST and omits drain-cycle EC dips."""
    from models import EventLog, TDSData
    from sensors import live_ph_data, live_tds_data, live_th_data
    from routes import _async_send_report_email_worker

    live_ph_data.clear()
    live_tds_data.clear()
    live_th_data.clear()
    live_ph_data.append({"value": 5.8, "status": "OK", "is_drain_cycle": False})
    live_tds_data.append({"value": 0.43, "effective_value": 1.12, "status": "DRAIN_CYCLE", "is_drain_cycle": True})
    live_th_data.append({"t": 22.0, "h": 75.0, "status": "OK", "time": datetime.now()})

    with app.app_context():
        ev = EventLog(
            event_id="EC_DANGER_ALARM",
            category="ALARM",
            message="EC value 1.22 exceeds limit 1.2. Dosing halted.",
            timestamp=datetime.utcnow().replace(hour=2, minute=31, second=0, microsecond=0)
        )
        db.session.add(ev)
        db.session.commit()

    with patch('routes.sensor_monitor', monitor), \
         patch.object(monitor, 'send_report', return_value=(True, "ok")) as mock_report, \
         patch('routes.generate_pdf_report_bytes', return_value=b"pdf"):
        _async_send_report_email_worker(app, include_ml_analysis=False)

    mock_report.assert_called_once()
    body_text = mock_report.call_args[0][1]
    html_body = mock_report.call_args[1]["html_body"]
    assert "1.12" in body_text
    assert "0.43" not in body_text
    assert "08:01" in body_text
    assert "#fee2e2" in html_body
    assert "# fee2e2" not in html_body


def test_process_status_mail_check_suppressed_when_live_entry_is_drain_cycle(client, monitor):
    """Verify process_status_mail_check suppresses alerts when latest live TDS entry is marked is_drain_cycle."""
    from sensors import circulation_tracker, live_ph_data, live_tds_data
    from routes import process_status_mail_check

    live_ph_data.clear()
    live_tds_data.clear()
    live_ph_data.append({"value": 5.8, "status": "OK", "is_drain_cycle": False, "time": datetime.now()})
    live_tds_data.append({"value": 0.31, "effective_value": 0.31, "status": "LOW_EC_ALERT", "is_drain_cycle": True, "time": datetime.now()})
    circulation_tracker.is_drain_cycle = False

    with patch('routes.sensor_monitor', monitor), patch.object(monitor, 'check_sensor_reading') as mock_check:
        process_status_mail_check()
        mock_check.assert_not_called()


def test_send_email_alert_info_severity_is_informational(client, monitor):
    """severity='INFO' sends [INFO] System Notification, not [RECOVERY] / SYSTEM RESOLVED."""
    with patch('smtplib.SMTP') as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server
        res = monitor.send_email_alert('SYSTEM', 'Phase updated cleanly.', 'INFO', bypass_cooldown=True)
    assert res is True
    mock_smtp.assert_called_once_with('smtp.gmail.com', 587, timeout=15)
    sent_msg = mock_server.send_message.call_args[0][0]
    assert "[INFO]" in str(sent_msg['Subject'])
    assert "[RECOVERY]" not in str(sent_msg['Subject'])
    audit = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).first()
    assert audit.alert_type == "INFO"
    assert audit.status == "SENT"


def test_send_report_uses_15s_smtp_timeout(client, monitor):
    """send_report passes timeout=15 to smtplib.SMTP."""
    with patch('smtplib.SMTP') as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server
        ok, _ = monitor.send_report("Subject", "Body")
    assert ok is True
    mock_smtp.assert_called_once_with('smtp.gmail.com', 587, timeout=15)


def test_recovery_failure_keeps_is_faulted_true(client, monitor):
    """When RECOVERY email fails to send, is_faulted remains True so recovery retries later."""
    monitor.sensor_states['ph']['is_faulted'] = True
    with patch('smtplib.SMTP', side_effect=smtplib.SMTPConnectError(421, b'Busy')):
        monitor.check_sensor_reading('ph', 6.0, user_limits={'is_active': True, 'min': 5.5, 'max': 6.5})
    assert monitor.sensor_states['ph']['is_faulted'] is True


def test_backlog_logs_expired_and_sent_audit_and_preserves_html(client, monitor):
    """process_email_backlog_items logs EXPIRED/SENT in EmailAuditLog and does not double-wrap <body>."""
    from main import process_email_backlog_items
    expired = EmailBacklog(
        subject="Old Alert",
        body_text="old",
        recipients="a@b.com",
        alert_type="DANGER",
        created_at=datetime.utcnow() - timedelta(hours=2)
    )
    valid = EmailBacklog(
        subject="Fresh Alert",
        body_text="fresh",
        body_html="<html><body><p>Hello</p></body></html>",
        recipients="a@b.com",
        alert_type="DANGER",
        created_at=datetime.utcnow() - timedelta(minutes=5)
    )
    db.session.add_all([expired, valid])
    db.session.commit()

    mock_server = MagicMock()
    mock_smtp_ctx = MagicMock()
    mock_smtp_ctx.__enter__.return_value = mock_server

    with patch('sensors.sensor_monitor', monitor), \
         patch('smtplib.SMTP', return_value=mock_smtp_ctx):
        process_email_backlog_items()

    assert EmailBacklog.query.count() == 0
    expired_audit = EmailAuditLog.query.filter_by(subject="Old Alert", status="EXPIRED").first()
    sent_audit = EmailAuditLog.query.filter_by(subject="Fresh Alert", status="SENT").first()
    assert expired_audit is not None
    assert sent_audit is not None
    sent_msg = mock_server.send_message.call_args[0][0]
    html_payload = sent_msg.get_payload()[0].get_payload()[1].get_payload(decode=True).decode('utf-8')
    assert html_payload.lower().count("<body>") == 1
    assert html_payload.lower().count("</body>") == 1


def test_digest_distinct_messages_and_water_temp_label(client, monitor):
    """Digest preserves distinct event messages under same event_id and labels estimated vs real water temp."""
    from models import EventLog
    from sensors import live_ph_data, live_tds_data, live_th_data
    from routes import _async_send_report_email_worker

    live_ph_data.clear()
    live_tds_data.clear()
    live_th_data.clear()
    live_ph_data.append({"value": 6.0, "status": "OK", "is_drain_cycle": False})
    live_tds_data.append({"value": 1.5, "effective_value": 1.5, "status": "OK", "is_drain_cycle": False})
    live_th_data.append({"t": 26.0, "h": 65.0, "status": "OK", "time": datetime.now()})

    db.session.add(EventLog(event_id="SYS_WARN", category="WARNING", message="Tank 1 low"))
    db.session.add(EventLog(event_id="SYS_WARN", category="WARNING", message="Tank 3 empty"))
    db.session.commit()

    with patch('routes.sensor_monitor', monitor), \
         patch.object(monitor, 'send_report', return_value=(True, "ok")) as mock_report, \
         patch('routes.generate_pdf_report_bytes', return_value=b"pdf"), \
         patch('sensors.get_water_temp', return_value=(24.0, True)):
        _async_send_report_email_worker(app, include_ml_analysis=False)

    body_text = mock_report.call_args[0][1]
    html_body = mock_report.call_args[1]["html_body"]
    assert "Tank 1 low" in body_text
    assert "Tank 3 empty" in body_text
    assert "Estimated Water Temp (from Air)" in html_body
    assert "Estimated Water Temp (from Air)" in body_text




