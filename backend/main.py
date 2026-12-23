print("HELLO! THE BACKEND IS STARTING (GOLDEN SYNC FINAL)!")
import sys
import os
import time
import threading
import signal
from collections import deque
from datetime import datetime, timedelta
import pytz

from config import app, db, socketio
from models import PlantStageStatus, PlantPreset, SensorLimits, PHData, TDSData, TemperatureHumidityData, SolutionTanks
import hal

from routes import *
from sensors import fetch_ph, fetch_tds, fetch_th, log_event, live_ph_data, live_tds_data, live_th_data
from dosing import check_and_adjust_sensors
from camera_ml import camera_worker, generate_timelapse, start_plant_monitor, capture_daily_photo, start_daily_photo_monitor
from insight_engine import insight_engine
def signal_handler(sig, frame):
    print("DEBUG: Shutting down backend...")
    log_event("SYSTEM_SHUTDOWN", "SYSTEM", "Controller service shutdown requested.")
    try:
        with app.app_context():
            from sqlalchemy import text
            db.session.execute(text('PRAGMA wal_checkpoint(FULL);'))
    except Exception as e:
        print(f"WAL Checkpoint warning: {e}")
    hal.cleanup()
    sys.exit(0)

# --- BACKGROUND THREADS ---

_last_mail_check = 0.0
_mail_check_thread = None

_last_telemetry_emitted = None
_fetch_tick_count = 0

_agg_lock = threading.Lock()
_agg_ph_buffer = deque(maxlen=2000)
_agg_tds_buffer = deque(maxlen=2000)
_agg_th_buffer = deque(maxlen=2000)


def _run_mail_check_bg():
    try:
        with app.app_context():
            process_status_mail_check()
    except Exception as e:
        print(f"ERROR in background mail check: {e}")


def fetch_loop():
    global _last_mail_check, _mail_check_thread, _last_telemetry_emitted, _fetch_tick_count
    while True:
        try:
            with app.test_request_context():
                from sensors import get_water_temp
                w_t, is_est = get_water_temp()
                ph_res = fetch_ph(w_t)
                tds_res = fetch_tds(w_t)
                
                # DHT22 sensor is cached at 2.0s in HAL, so poll every 4th tick (2.0s)
                if _fetch_tick_count % 4 == 0 or not live_th_data:
                    th_res = fetch_th()
                else:
                    latest_th = live_th_data[-1] if live_th_data else {}
                    th_res = {
                        'temperature': latest_th.get('t', 25.0),
                        'humidity': latest_th.get('h', 0.0),
                        'status': latest_th.get('status', 'ERROR')
                    }
                _fetch_tick_count += 1

                with _agg_lock:
                    if live_ph_data:
                        _agg_ph_buffer.append(dict(live_ph_data[-1]))
                    if live_tds_data:
                        _agg_tds_buffer.append(dict(live_tds_data[-1]))
                    if th_res:
                        _agg_th_buffer.append({
                            't': th_res.get('temperature'),
                            'h': th_res.get('humidity'),
                            'status': th_res.get('status', 'ERROR')
                        })
                
                current_telemetry = {
                    'ph': ph_res.get('ph_value'),
                    'ec': tds_res.get('tds_value'),
                    'effective_ec': tds_res.get('effective_tds', tds_res.get('tds_value')),
                    'is_drain_cycle': tds_res.get('is_drain_cycle', False),
                    'is_stable_plateau': tds_res.get('is_stable_plateau', True),
                    'pattern_status': tds_res.get('pattern_status', 'STATIC'),
                    'temperature': th_res.get('temperature'),
                    'humidity': th_res.get('humidity'),
                    'pumps': {f"pump{k}": v for k, v in hal.pump_status.items()}
                }
                
                # Emit only if telemetry changed or 5 seconds elapsed (heartbeat)
                now_t = time.time()
                should_emit = False
                if _last_telemetry_emitted is None or (now_t - _last_telemetry_emitted.get('_time', 0)) >= 5.0:
                    should_emit = True
                else:
                    # Compare values against last emitted
                    last = _last_telemetry_emitted
                    if (current_telemetry['pumps'] != last['pumps'] or
                        current_telemetry['ph'] != last['ph'] or
                        current_telemetry['ec'] != last['ec'] or
                        current_telemetry['is_drain_cycle'] != last.get('is_drain_cycle') or
                        current_telemetry['temperature'] != last['temperature'] or
                        current_telemetry['humidity'] != last['humidity']):
                        should_emit = True
                
                if should_emit:
                    socketio.emit('telemetry_update', current_telemetry)
                    current_telemetry['_time'] = now_t
                    _last_telemetry_emitted = current_telemetry
                
                check_and_adjust_sensors()

                # Throttle sensor mail check to once per 60 seconds (non-blocking daemon thread).
                if now_t - _last_mail_check >= 60.0:
                    _last_mail_check = now_t
                    if _mail_check_thread is None or not _mail_check_thread.is_alive():
                        _mail_check_thread = threading.Thread(target=_run_mail_check_bg, daemon=True)
                        _mail_check_thread.start()
        except Exception as e:
            import traceback
            print(f"CRITICAL ERROR in fetch_loop: {e}")
            traceback.print_exc()
        time.sleep(0.5)




def aggregation_loop():
    while True:
        time.sleep(600)
        try:
            with _agg_lock:
                ph_samples = list(_agg_ph_buffer)
                _agg_ph_buffer.clear()
                tds_samples = list(_agg_tds_buffer)
                _agg_tds_buffer.clear()
                th_samples = list(_agg_th_buffer)
                _agg_th_buffer.clear()

            if not ph_samples and live_ph_data:
                ph_samples = list(live_ph_data)
            if not tds_samples and live_tds_data:
                tds_samples = list(live_tds_data)
            if not th_samples and live_th_data:
                th_samples = list(live_th_data)

            with app.app_context():
                if ph_samples:
                    # Filter out drain cycle dips so 10-minute DB average represents true submerged pH
                    submerged_ph = [
                        d for d in ph_samples
                        if d.get("status") in ("OK", "DRAIN_CYCLE")
                        and not d.get("is_drain_cycle")
                        and d.get("value") is not None
                    ]
                    if submerged_ph:
                        n = len(submerged_ph)
                        tot_ph, tot_w, tot_a = 0.0, 0.0, 0.0
                        for d in submerged_ph:
                            tot_ph += d["value"]
                            w = d.get("water_temp")
                            a = d.get("air_temp")
                            tot_w += w if w is not None else 25.0
                            tot_a += a if a is not None else 25.0
                        db.session.add(PHData(
                            ph_value=round(tot_ph / n, 2),
                            water_temp=round(tot_w / n, 2),
                            air_temp=round(tot_a / n, 2)
                        ))
                if tds_samples:
                    # Filter out drain cycle dips so 10-minute DB average represents true submerged nutrient concentration
                    submerged_tds = [
                        d for d in tds_samples
                        if d.get("status") == "OK"
                        and not d.get("is_drain_cycle")
                        and d.get("effective_value", d.get("value")) is not None
                    ]
                    if submerged_tds:
                        n = len(submerged_tds)
                        tot_tds, tot_w, tot_a = 0.0, 0.0, 0.0
                        for d in submerged_tds:
                            tot_tds += d.get("effective_value", d["value"])
                            w = d.get("water_temp")
                            a = d.get("air_temp")
                            tot_w += w if w is not None else 25.0
                            tot_a += a if a is not None else 25.0
                        db.session.add(TDSData(
                            tds_value=round(tot_tds / n, 2),
                            water_temp=round(tot_w / n, 2),
                            air_temp=round(tot_a / n, 2)
                        ))
                if th_samples:
                    valid_th = [
                        d for d in th_samples
                        if d.get("status") == "OK"
                        and d.get("t") is not None
                        and d.get("h") is not None
                    ]
                    if valid_th:
                        n = len(valid_th)
                        tot_t, tot_h = 0.0, 0.0
                        for d in valid_th:
                            tot_t += d["t"]
                            tot_h += d["h"]
                        db.session.add(TemperatureHumidityData(
                            temperature=round(tot_t / n, 2),
                            humidity=round(tot_h / n, 2)
                        ))
                db.session.commit()
                print("DEBUG: 10-Minute Data Aggregation Committed to DB.")
        except Exception as e:
            try:
                db.session.rollback()
            except Exception:
                pass
            print(f"DEBUG: aggregation_loop failed: {e}")



def process_email_backlog_items():
    """Processes pending email backlog items, handling connectivity vs recipient/message errors."""
    with app.app_context():
        from models import EmailBacklog, EmailAuditLog
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        from email.utils import formatdate, make_msgid
        import re
        import smtplib

        # Discard daily digest/reports older than 24 hours, and operational alerts older than 1 hour
        cutoff_reports = datetime.utcnow() - timedelta(hours=24)
        cutoff_alerts = datetime.utcnow() - timedelta(hours=1)
        
        expired_items = EmailBacklog.query.filter(
            db.or_(
                db.and_(EmailBacklog.alert_type == 'REPORT', EmailBacklog.created_at < cutoff_reports),
                db.and_(db.or_(EmailBacklog.alert_type != 'REPORT', EmailBacklog.alert_type.is_(None)), EmailBacklog.created_at < cutoff_alerts)
            )
        ).all()
        if expired_items:
            for exp in expired_items:
                db.session.add(EmailAuditLog(
                    subject=exp.subject,
                    recipients=exp.recipients,
                    alert_type=exp.alert_type or "DANGER",
                    status="EXPIRED",
                    error_message="Backlog item expired before delivery."
                ))
                db.session.delete(exp)
            db.session.commit()

        # Fetch pending emails
        pending_emails = EmailBacklog.query.order_by(EmailBacklog.created_at.asc()).all()
        if pending_emails:
            items_to_process = []
            for item in pending_emails:
                items_to_process.append({
                    'id': item.id,
                    'subject': item.subject,
                    'recipients': item.recipients,
                    'body_text': item.body_text,
                    'body_html': item.body_html,
                    'alert_type': item.alert_type or 'DANGER',
                    'created_at': item.created_at
                })
            db.session.rollback() # Close the read transaction

            from sensors import sensor_monitor as _monitor
            email_config = _monitor.email_config
            
            if not _monitor._is_dummy_config():
                for backlog_item in items_to_process:
                    try:
                        msg = MIMEMultipart('mixed')
                        msg['From'] = email_config.get('sender_email')
                        msg['Date'] = formatdate(localtime=True)
                        msg['Message-ID'] = make_msgid()
                        recipients = [r.strip() for r in backlog_item['recipients'].replace(';', ',').split(',') if r.strip()]
                        msg['To'] = ", ".join(recipients)
                        from email.header import Header
                        msg['Subject'] = Header(backlog_item['subject'], 'utf-8')

                        delay_note = f"\n\n[NOTE: This is a delayed message originally generated at {backlog_item['created_at'].strftime('%Y-%m-%d %H:%M:%S UTC')}]"
                        plain_text = backlog_item['body_text'] + delay_note
                        
                        alt_part = MIMEMultipart('alternative')
                        alt_part.attach(MIMEText(plain_text, 'plain', 'utf-8'))
                        
                        if backlog_item['body_html']:
                            html_delay_note = f"<br><br><div style='color: #fbbf24; font-size: 12px;'>[NOTE: This is a delayed message originally generated at {backlog_item['created_at'].strftime('%Y-%m-%d %H:%M:%S UTC')}]</div>"
                            html_body = backlog_item['body_html']
                            if re.search(r'</body>', html_body, flags=re.IGNORECASE):
                                html_body = re.sub(r'</body>', html_delay_note + '</body>', html_body, count=1, flags=re.IGNORECASE)
                            else:
                                html_body += html_delay_note
                            alt_part.attach(MIMEText(html_body, 'html', 'utf-8'))
                        
                        msg.attach(alt_part)
                        
                        with smtplib.SMTP(email_config.get('smtp_server'), email_config.get('smtp_port'), timeout=15) as server:
                            server.starttls()
                            server.login(email_config.get('sender_email'), email_config.get('sender_password'))
                            server.send_message(msg, to_addrs=recipients)
                        
                        # Send successful, log SENT and delete from backlog
                        EmailBacklog.query.filter_by(id=backlog_item['id']).delete()
                        db.session.add(EmailAuditLog(
                            subject=backlog_item['subject'],
                            recipients=backlog_item['recipients'],
                            alert_type=backlog_item['alert_type'],
                            status="SENT"
                        ))
                        db.session.commit()
                    except smtplib.SMTPResponseException as e:
                        print(f"SMTP response error sending backlogged email {backlog_item['id']}: {e}. Removing item from queue.")
                        # 5xx error (e.g. 550 rate limit) - log, delete item, and continue queue
                        EmailBacklog.query.filter_by(id=backlog_item['id']).delete()
                        db.session.add(EmailAuditLog(
                            subject=backlog_item['subject'],
                            recipients=backlog_item['recipients'],
                            alert_type=backlog_item['alert_type'],
                            status="FAILED",
                            error_message=str(e)
                        ))
                        db.session.commit()
                    except (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, TimeoutError, OSError) as e:
                        print(f"Network/Connection error sending backlogged email {backlog_item['id']}: {e}")
                        # Connection or server connectivity failure - break loop to retry entire queue later
                        break
                    except Exception as e:
                        print(f"Recipient or message error sending backlogged email {backlog_item['id']}: {e}. Removing item from queue.")
                        # Bad recipient / invalid message format / 5xx error - log, delete item, and continue queue
                        EmailBacklog.query.filter_by(id=backlog_item['id']).delete()
                        db.session.add(EmailAuditLog(
                            subject=backlog_item['subject'],
                            recipients=backlog_item['recipients'],
                            alert_type=backlog_item['alert_type'],
                            status="FAILED",
                            error_message=str(e)
                        ))
                        db.session.commit()

def email_backlog_loop():
    while True:
        try:
            process_email_backlog_items()
        except Exception as e:
            print(f"Error in email_backlog_loop: {e}")
        
        time.sleep(60)

def prune_old_photos(photo_dir="captured_photos", max_days=30):
    """Deletes photo files in photo_dir with a modification time older than max_days."""
    if not os.path.exists(photo_dir):
        return
    now = time.time()
    cutoff = now - (max_days * 86400)
    for filename in os.listdir(photo_dir):
        filepath = os.path.join(photo_dir, filename)
        if os.path.isfile(filepath):
            try:
                if os.path.getmtime(filepath) < cutoff:
                    os.remove(filepath)
                    print(f"DEBUG: Pruned old photo artifact: {filepath}")
            except Exception as e:
                print(f"DEBUG: Failed to prune photo {filepath}: {e}")

def _seconds_until_ist(target_hour, target_minute=0):
    """Return seconds until the next occurrence of target_hour:target_minute IST."""
    from sensors import IST
    now = datetime.now(IST)
    target = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(60.0, (target - now).total_seconds())


def daily_digest_loop():
    last_maintenance_date = None
    last_digest_date = None
    while True:
        try:
            from sensors import IST
            now = datetime.now(IST)
            today = now.date()

            if now.hour == 2 and last_maintenance_date != today:
                last_maintenance_date = today
                print("DEBUG: Auto-generating time-lapse at 2:00 AM")
                generate_timelapse()
                
                with app.app_context():
                    from models import EventLog, PumpLog, PhotoRecord
                    threshold_date = datetime.utcnow() - timedelta(days=30)
                    try:
                        PHData.query.filter(PHData.timestamp < threshold_date).delete(synchronize_session=False)
                        TDSData.query.filter(TDSData.date < threshold_date).delete(synchronize_session=False)
                        TemperatureHumidityData.query.filter(TemperatureHumidityData.date < threshold_date).delete(synchronize_session=False)
                        EventLog.query.filter(EventLog.timestamp < threshold_date).delete(synchronize_session=False)
                        PumpLog.query.filter(PumpLog.timestamp < threshold_date).delete(synchronize_session=False)
                        PhotoRecord.query.filter(PhotoRecord.captured_at < threshold_date).delete(synchronize_session=False)
                        db.session.commit()
                        print("DEBUG: Pruned telemetry, logs, and old photo records older than 30 days.")
                        
                        from sqlalchemy import text
                        db.session.execute(text("PRAGMA optimize;"))
                        db.session.execute(text("PRAGMA wal_checkpoint(PASSIVE);"))
                        db.session.commit()
                        print("DEBUG: SQLite PRAGMA optimize & WAL checkpoint completed.")
                    except Exception as e:
                        db.session.rollback()
                        print(f"DEBUG: Pruning and optimization failed: {e}")
                
                prune_old_photos(photo_dir="captured_photos", max_days=30)
                # Sleep 65s so we don't re-trigger within the same minute
                time.sleep(65)
                continue

            if now.hour == 8 and last_digest_date != today:
                last_digest_date = today
                print("DEBUG: Capturing fresh daily photo & sending Daily Digest at 8:00 AM")
                try:
                    capture_daily_photo()
                except Exception as cap_e:
                    print(f"DEBUG: Pre-digest daily photo capture skipped: {cap_e}")
                is_weekly = (now.weekday() == 6)  # Sunday
                with app.test_client() as client:
                    client.post('/send_report_email', json={"include_ml_analysis": is_weekly})
                time.sleep(65)
                continue

        except Exception as e:
            print(f"Daily digest error: {e}")

        # Sleep precisely until whichever target comes next.
        # This replaces the 30-second busy-poll (2,880 wake-ups/day -> ~2).
        secs_to_2am = _seconds_until_ist(2, 0)
        secs_to_8am = _seconds_until_ist(8, 0)
        sleep_secs = min(secs_to_2am, secs_to_8am)
        time.sleep(sleep_secs)



def run_migrations():
    from sqlalchemy import text, inspect
    try:
        inspector = inspect(db.engine)
        table_names = set(inspector.get_table_names())
        
        index_targets = [
            ('ph_data', 'timestamp'),
            ('tds_data', 'date'),
            ('temperature_humidity_data', 'date'),
            ('pump_log', 'timestamp'),
            ('event_log', 'timestamp'),
            ('light_bulb', 'date'),
            ('moisture_sensor_data', 'date'),
            ('preset_audit_log', 'timestamp'),
        ]
        for table, col_name in index_targets:
            if table in table_names:
                try:
                    db.session.execute(text(f"CREATE INDEX IF NOT EXISTS idx_{table}_date ON {table}({col_name})"))
                    db.session.commit()
                except Exception as e:
                    db.session.rollback()
                    print(f"DEBUG MIGRATION: Index creation failed for {table}: {e}")
    except Exception as e:
        print(f"DEBUG MIGRATION: Could not inspect DB: {e}")
        return

    def _ensure_column(table_name, col_name, col_def):
        if table_name not in table_names:
            return
        columns = [c['name'] for c in inspector.get_columns(table_name)]
        if col_name not in columns:
            print(f"DEBUG MIGRATION: Adding {col_name} to {table_name}...")
            try:
                db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"))
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                print(f"DEBUG MIGRATION: {table_name}.{col_name} migration failed: {e}")

    _ensure_column('tds_data', 'water_temp', 'FLOAT')
    _ensure_column('tds_data', 'air_temp', 'FLOAT')

    _ensure_column('ph_data', 'water_temp', 'FLOAT')
    _ensure_column('ph_data', 'air_temp', 'FLOAT')

    _ensure_column('plant_stage_status', 'cycle_start_date', 'DATETIME')

    for table in ['ph_data', 'tds_data', 'temperature_humidity_data', 'pump_log', 'event_log']:
        _ensure_column(table, 'archived', 'BOOLEAN DEFAULT 0')

    _ensure_column('plant_preset', 'is_continuous_harvest', 'BOOLEAN DEFAULT 0')
    _ensure_column('plant_preset', 'is_builtin', 'BOOLEAN DEFAULT 0')
    _ensure_column('plant_preset', 'is_hidden', 'BOOLEAN DEFAULT 0')

    _ensure_column('solution_tanks', 'last_alert_sent', 'FLOAT DEFAULT 0.0')
    _ensure_column('solution_tanks', 'consecutive_blocked_attempts', 'INTEGER DEFAULT 0')
    _ensure_column('solution_tanks', 'next_allowed_alert_time', 'FLOAT DEFAULT 0.0')

    _ensure_column('proactive_insights', 'rule_key', 'VARCHAR(64)')
    _ensure_column('proactive_insights', 'action_type', 'VARCHAR(50)')
    _ensure_column('proactive_insights', 'action_payload', 'TEXT')
    _ensure_column('proactive_insights', 'resolved_at', 'DATETIME')
    _ensure_column('ec_trials', 'evidence_json', 'TEXT')

@socketio.on('connect')
def handle_connect():
    print("DEBUG: Client Connected to SocketIO")

@socketio.on('disconnect')
def handle_disconnect():
    print("DEBUG: Client Disconnected from SocketIO")

def seed_default_presets():
    """Seed and upsert built-in plant presets while preserving user hide state."""
    import json

    tomato_stages = json.dumps({
        "Seedling": {"duration_days": 21, "buffer_days": 3, "start_day": 0, "ec": {"min": 1.0, "max": 1.5}, "ph": {"min": 5.5, "max": 6.5}},
        "Vegetative": {"duration_days": 25, "buffer_days": 4, "start_day": 24, "ec": {"min": 1.5, "max": 2.5}, "ph": {"min": 5.5, "max": 6.5}},
        "Maturity": {"duration_days": 56, "buffer_days": 0, "start_day": 53, "ec": {"min": 2.5, "max": 3.5}, "ph": {"min": 5.5, "max": 6.5}}
    })
    lettuce_stages = json.dumps({
        "Seedling": {"duration_days": 14, "buffer_days": 2, "start_day": 0, "ec": {"min": 0.6, "max": 1.0}, "ph": {"min": 5.5, "max": 6.0}},
        "Vegetative": {"duration_days": 19, "buffer_days": 3, "start_day": 16, "ec": {"min": 1.0, "max": 1.4}, "ph": {"min": 5.5, "max": 6.0}},
        "Maturity": {"duration_days": 7, "buffer_days": 0, "start_day": 38, "ec": {"min": 1.2, "max": 1.6}, "ph": {"min": 5.5, "max": 6.0}}
    })
    basil_stages = json.dumps({
        "Seedling": {"duration_days": 14, "buffer_days": 2, "start_day": 0, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 5.5, "max": 6.5}},
        "Vegetative": {"duration_days": 19, "buffer_days": 3, "start_day": 16, "ec": {"min": 1.2, "max": 1.6}, "ph": {"min": 5.5, "max": 6.5}},
        "Maturity": {"duration_days": 27, "buffer_days": 0, "start_day": 38, "ec": {"min": 1.6, "max": 2.0}, "ph": {"min": 5.5, "max": 6.5}}
    })
    spinach_stages = json.dumps({
        "Seedling": {"duration_days": 14, "buffer_days": 2, "start_day": 0, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 6.0, "max": 7.0}},
        "Vegetative": {"duration_days": 19, "buffer_days": 3, "start_day": 16, "ec": {"min": 1.2, "max": 1.6}, "ph": {"min": 6.0, "max": 7.0}},
        "Maturity": {"duration_days": 12, "buffer_days": 0, "start_day": 38, "ec": {"min": 1.6, "max": 2.0}, "ph": {"min": 6.0, "max": 7.0}}
    })
    strawberry_stages = json.dumps({
        "Seedling": {"duration_days": 21, "buffer_days": 3, "start_day": 0, "ec": {"min": 0.8, "max": 1.0}, "ph": {"min": 5.5, "max": 6.2}},
        "Vegetative": {"duration_days": 25, "buffer_days": 4, "start_day": 24, "ec": {"min": 1.0, "max": 1.2}, "ph": {"min": 5.5, "max": 6.2}},
        "Maturity": {"duration_days": 38, "buffer_days": 0, "start_day": 53, "ec": {"min": 1.2, "max": 1.5}, "ph": {"min": 5.5, "max": 6.2}}
    })
    tulsi_basil_stages = json.dumps({
        "Seedling": {"duration_days": 14, "buffer_days": 2, "start_day": 0, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 5.8, "max": 6.5}},
        "Vegetative": {"duration_days": 19, "buffer_days": 3, "start_day": 16, "ec": {"min": 1.2, "max": 1.5}, "ph": {"min": 5.8, "max": 6.5}},
        "Maturity": {"duration_days": 22, "buffer_days": 0, "start_day": 38, "ec": {"min": 1.4, "max": 1.8}, "ph": {"min": 5.8, "max": 6.5}}
    })
    green_chilli_stages = json.dumps({
        "Seedling": {"duration_days": 21, "buffer_days": 3, "start_day": 0, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 5.5, "max": 6.2}},
        "Vegetative": {"duration_days": 25, "buffer_days": 4, "start_day": 24, "ec": {"min": 1.5, "max": 2.2}, "ph": {"min": 5.8, "max": 6.5}},
        "Maturity": {"duration_days": 57, "buffer_days": 0, "start_day": 53, "ec": {"min": 2.0, "max": 2.8}, "ph": {"min": 5.8, "max": 6.5}}
    })

    default_data = {
        "Tomatoes": {"image_url": "/images/tomato.jpg", "stages": tomato_stages, "continuous": True},
        "Lettuce": {"image_url": "/images/lettuce.jpg", "stages": lettuce_stages, "continuous": False},
        "Basil": {"image_url": "/images/basil.jpg", "stages": basil_stages, "continuous": True},
        "Spinach": {"image_url": "/images/spinach.jpg", "stages": spinach_stages, "continuous": False},
        "Strawberry": {"image_url": "/images/strawberry.PNG", "stages": strawberry_stages, "continuous": True},
        "Tulsi/Basil": {"image_url": "/images/tulsi_basil.jpg", "stages": tulsi_basil_stages, "continuous": True},
        "Green Chilli": {"image_url": "/images/green_chilli.jpg", "stages": green_chilli_stages, "continuous": True}
    }

    existing_presets = {p.name: p for p in PlantPreset.query.all()}

    for name, data in default_data.items():
        if name not in existing_presets:
            db.session.add(PlantPreset(
                name=name,
                image_url=data["image_url"],
                stages_json=data["stages"],
                is_continuous_harvest=data["continuous"],
                is_builtin=True,
                is_hidden=False
            ))
        else:
            preset = existing_presets[name]
            preset.stages_json = data["stages"]
            preset.is_continuous_harvest = data["continuous"]
            preset.is_builtin = True
            # Preserve is_hidden status so user-deleted presets remain hidden/deleted
            db.session.add(preset)

    for preset in existing_presets.values():
        if preset.name not in default_data and preset.stages_json:
            try:
                stages = json.loads(preset.stages_json)
                if "Harvesting" in stages:
                    stages["Maturity"] = stages.pop("Harvesting")
                    preset.stages_json = json.dumps(stages)
                    db.session.add(preset)
            except Exception:
                pass

    db.session.commit()


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
        run_migrations()
        if not PlantStageStatus.query.first(): db.session.add(PlantStageStatus(plant_name="", plant_stage="Vegetative", state=False))
        
        hal.initialize_hardware()
        from dosing import check_tank_has_solution_permission
        hal.pump_permission_check = check_tank_has_solution_permission

        if SolutionTanks.query.count() == 0:
            db.session.add(SolutionTanks(tank_id=1, name="Nutrient A", capacity_ml=5000.0, current_volume_ml=5000.0))
            db.session.add(SolutionTanks(tank_id=2, name="Nutrient B", capacity_ml=5000.0, current_volume_ml=5000.0))
            db.session.add(SolutionTanks(tank_id=3, name="pH UP", capacity_ml=5000.0, current_volume_ml=5000.0))
            db.session.add(SolutionTanks(tank_id=4, name="pH DOWN", capacity_ml=5000.0, current_volume_ml=5000.0))
            db.session.commit()
        
        seed_default_presets()
        
        # Seed default sensor limits if empty
        if SensorLimits.query.count() == 0:
            db.session.add(SensorLimits(sensor_type='ph', min_value=5.5, max_value=7.0, is_active=False))
            db.session.add(SensorLimits(sensor_type='tds', min_value=1.0, max_value=3.0, is_active=False))
            db.session.add(SensorLimits(sensor_type='temperature', min_value=18, max_value=30, is_active=False))
            db.session.add(SensorLimits(sensor_type='humidity', min_value=40, max_value=80, is_active=False))
            
        if PlantStageStatus.query.count() == 0:
            db.session.add(PlantStageStatus(plant_name="", plant_stage="Idle", state=False))
        db.session.commit()
        import db_cache
        db_cache.init_cache(app, db)
        
        from dosing import init_dosing_state
        init_dosing_state()
        
        log_event("SYSTEM_STARTUP", "SYSTEM", "Controller service initialized successfully.")
        
        # Start independent daily photo process regardless of ML/auto state
        start_daily_photo_monitor()

        # Start ML loop if active
        status_rec = PlantStageStatus.query.first()
        if status_rec and status_rec.state:
            start_plant_monitor()
            
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    socketio.start_background_task(camera_worker)
    socketio.start_background_task(email_backlog_loop)
    socketio.start_background_task(fetch_loop)
    socketio.start_background_task(aggregation_loop)
    socketio.start_background_task(daily_digest_loop)
    
    # Start Proactive Insight Engine
    insight_engine.start()
    
    debug_mode = os.environ.get("FLASK_DEBUG") == "1"
    socketio.run(app, host='0.0.0.0', port=5000, debug=debug_mode, use_reloader=False, allow_unsafe_werkzeug=True)
