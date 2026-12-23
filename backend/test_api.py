import os
import sys
import time
import threading
import pytest
from unittest.mock import patch, MagicMock
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

# Mock hardware dependencies before importing app
sys.modules['smbus2'] = MagicMock()
sys.modules['grove'] = MagicMock()
sys.modules['grove.grove_moisture_sensor'] = MagicMock()
sys.modules['RPi'] = MagicMock()
sys.modules['RPi.GPIO'] = MagicMock()

import hal
from config import app, db
from models import SensorLimits, EventLog
from sensors import sensor_monitor
from routes import *

@pytest.fixture
def client():
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'poolclass': StaticPool,
        'connect_args': {'check_same_thread': False}
    }
    
    with app.test_client() as client:
        with app.app_context():
            db.engine.dispose()
            engine = create_engine(
                'sqlite:///:memory:',
                poolclass=StaticPool,
                connect_args={'check_same_thread': False}
            )
            if hasattr(db, '_app_engines') and app in db._app_engines:
                db._app_engines[app][None] = engine
            elif hasattr(db, 'engines'):
                db.engines[None] = engine
            db.create_all()
            yield client
            db.session.remove()
            try:
                db.drop_all()
            except Exception:
                pass
            db.engine.dispose()

def test_get_sensor_limits_empty(client):
    response = client.get('/sensor/limits')
    assert response.status_code == 200
    assert "auto_mode" in response.json

def test_post_sensor_limits(client):
    payload = {
        "ph": {"min": 5.5, "max": 6.5, "active": True},
        "tds": {"min": 1.0, "max": 2.0, "active": False}
    }
    response = client.post('/sensor/limits', json=payload)
    assert response.status_code == 200
    assert response.json.get("message") == "Saved"

    response = client.get('/sensor/limits')
    data = response.json
    assert "ph" in data
    assert data["ph"]["min"] == 5.5
    assert data["ph"]["max"] == 6.5
    assert data["ph"]["active"] is True
    assert "tds" in data
    assert data["tds"]["min"] == 1.0
    assert data["tds"]["max"] == 2.0
    assert data["tds"]["active"] is False

@patch('hal.pump_start')
@patch('threading.Thread')
def test_pump_start(mock_thread, mock_start, client):
    response = client.post('/pump/1/start', json={"duration": 10})
    assert response.status_code == 200
    assert response.json == {"message": "OK"}
    mock_start.assert_called_once_with(1)
    mock_thread.assert_called_once()

@patch('hal.pump_stop')
@patch('hal.pump_status', {1: 'running'})
def test_pump_stop(mock_stop, client):
    response = client.post('/pump/1/stop')
    assert response.status_code == 200
    assert response.json == {"message": "Stopped"}
    mock_stop.assert_called_once_with(1)

@patch('hal.pump_start')
@patch('threading.Thread')
def test_pump_all_start(mock_thread, mock_start, client):
    response = client.post('/pump/all/start', json={"duration": 5})
    assert response.status_code == 200
    assert response.json["message"] == "All pumps started"
    assert mock_start.call_count == len(hal.PUMP_PINS)
    assert mock_thread.call_count == len(hal.PUMP_PINS)

@patch('hal.pump_stop')
@patch('hal.pump_status', {1: 'running', 2: 'running', 3: 'running', 4: 'running'})
def test_pump_all_stop(mock_stop, client):
    response = client.post('/pump/all/stop')
    assert response.status_code == 200
    assert response.json == {"message": "All pumps stopped", "status": "stopped"}
    assert mock_stop.call_count == len(hal.PUMP_PINS)

def test_api_live_gauges(client):
    response = client.get('/api/live_gauges')
    assert response.status_code == 200
    assert "ph" in response.json
    assert "tds" in response.json
    assert "temperature" in response.json
    assert "humidity" in response.json

def test_get_event_logs(client):
    # Setup some test data
    log = EventLog(event_id="TEST_EVENT", category="SYSTEM", message="Test message")
    db.session.add(log)
    db.session.commit()

    response = client.get('/get_event_logs')
    assert response.status_code == 200
    data = response.json
    assert "event_logs" in data
    assert len(data["event_logs"]) == 1
    assert data["event_logs"][0]["event_id"] == "TEST_EVENT"


def test_camera_task_lifecycle_decoupled():
    from config import socketio
    from main import handle_connect
    with patch.object(socketio, 'start_background_task') as mock_start_task:
        handle_connect()
        mock_start_task.assert_not_called()


def test_send_report_email_fast_response(client):
    spawned_threads = []
    real_thread = threading.Thread

    def custom_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        spawned_threads.append(t)
        return t

    with patch('threading.Thread', side_effect=custom_thread):
        with patch.object(sensor_monitor, 'send_report', return_value=(True, "Success")):
            start = time.perf_counter()
            response = client.post('/send_report_email')
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            assert response.status_code == 200
            assert response.json == {"message": "Report email generation and sending started in background."}
            assert elapsed_ms < 50.0

            for t in spawned_threads:
                t.join(timeout=3.0)


def test_send_report_email_background_success(client):
    spawned_threads = []
    real_thread = threading.Thread

    def custom_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        spawned_threads.append(t)
        return t

    with patch('threading.Thread', side_effect=custom_thread):
        with patch.object(sensor_monitor, 'send_report', return_value=(True, "Success")) as mock_send:
            response = client.post('/send_report_email')
            assert response.status_code == 200
            assert response.json == {"message": "Report email generation and sending started in background."}

            for t in spawned_threads:
                t.join(timeout=3.0)

            mock_send.assert_called_once()


def test_send_report_email_background_failure_logs_event(client):
    spawned_threads = []
    real_thread = threading.Thread

    def custom_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        spawned_threads.append(t)
        return t

    with patch('threading.Thread', side_effect=custom_thread):
        with patch.object(sensor_monitor, 'send_report', return_value=(False, "SMTP connection error")):
            response = client.post('/send_report_email')
            assert response.status_code == 200
            assert response.json == {"message": "Report email generation and sending started in background."}

            for t in spawned_threads:
                t.join(timeout=3.0)

            with app.app_context():
                logs = EventLog.query.filter_by(event_id="EMAIL_ERROR", category="ERROR").all()
                assert len(logs) > 0
                assert "SMTP connection error" in logs[0].message


def test_download_database_csv_streams_non_archived(client):
    """/download_database_csv streams text/csv attachment excluding archived rows."""
    from models import PHData, TDSData, TemperatureHumidityData
    db.session.add(PHData(ph_value=6.2, water_temp=22.0, air_temp=24.0, archived=False))
    db.session.add(PHData(ph_value=9.9, water_temp=22.0, air_temp=24.0, archived=True))
    db.session.add(TDSData(tds_value=1.8, water_temp=22.0, air_temp=24.0, archived=False))
    db.session.add(TemperatureHumidityData(temperature=25.0, humidity=60.0, archived=False))
    db.session.commit()

    res = client.get('/download_database_csv')
    assert res.status_code == 200
    assert res.mimetype == 'text/csv'
    assert 'attachment; filename=hydroponics_data.csv' in res.headers.get('Content-Disposition', '')
    body = res.data.decode('utf-8')
    assert '6.2' in body
    assert '9.9' not in body
    assert '1.8' in body


def test_history_routes_filter_archived_false(client):
    """/get_ph_history, /get_tds_history, /get_temperature_humidity_history exclude archived rows."""
    from models import PHData, TDSData, TemperatureHumidityData
    db.session.add_all([
        PHData(ph_value=6.1, archived=False), PHData(ph_value=4.0, archived=True),
        TDSData(tds_value=1.5, archived=False), TDSData(tds_value=3.9, archived=True),
        TemperatureHumidityData(temperature=24.0, humidity=60.0, archived=False),
        TemperatureHumidityData(temperature=39.0, humidity=15.0, archived=True),
    ])
    db.session.commit()

    ph_res = client.get('/get_ph_history').json["ph_data"]
    tds_res = client.get('/get_tds_history').json["tds_data"]
    th_res = client.get('/get_temperature_humidity_history').json["temperature_humidity_data"]

    assert [x["ph_value"] for x in ph_res] == [6.1]
    assert [x["tds_value"] for x in tds_res] == [1.5]
    assert [x["temperature"] for x in th_res] == [24.0]


def test_get_latest_photo_prefers_bright_plant_stage_by_mtime(client, tmp_path):
    """/get_latest_photo sorts by mtime, prefers plant_stage_*.jpg, and skips dark frames."""
    import numpy as np
    photo_dir = tmp_path / "photos"
    photo_dir.mkdir()
    bright = photo_dir / "plant_stage_bright.jpg"
    dark = photo_dir / "plant_stage_dark.jpg"
    other = photo_dir / "annotated_stage_other.jpg"
    bright.write_bytes(b"bright")
    dark.write_bytes(b"dark")
    other.write_bytes(b"other")

    now = time.time()
    os.utime(bright, (now - 20, now - 20))
    os.utime(dark, (now - 10, now - 10))
    os.utime(other, (now, now))

    def fake_imread(path):
        if "dark" in path:
            return np.zeros((10, 10, 3), dtype=np.uint8)
        return np.full((10, 10, 3), 100, dtype=np.uint8)

    with patch('routes.PHOTO_DIRECTORY', str(photo_dir)), \
         patch('cv2.imread', side_effect=fake_imread):
        res = client.get('/get_latest_photo')
    assert res.status_code == 200
    assert res.data == b"bright"


def test_api_cycle_new_reads_email_config_and_cleans_temp_files(client, tmp_path):
    """/api/cycle/new reads recipient from email_config and deletes temp CSV/JSON files."""
    csv_file = tmp_path / "temp_report.csv"
    json_file = tmp_path / "temp_report.json"
    csv_file.write_text("csv")
    json_file.write_text("{}")

    with patch('routes.generate_cycle_reports', return_value=(str(csv_file), str(json_file))), \
         patch.object(sensor_monitor, 'email_config', {"recipient_email": "grower@farm.com"}), \
         patch.object(sensor_monitor, 'send_report', return_value=(True, "ok")) as mock_send:
        res = client.post('/api/cycle/new')

    assert res.status_code == 200
    mock_send.assert_called_once()
    assert not csv_file.exists()
    assert not json_file.exists()


def test_safe_get_json_empty_body_routes(client):
    """Routes safely handle empty/non-JSON POST bodies without AttributeError."""
    assert client.post('/refill_tank', data="not-json", content_type="text/plain").status_code == 400
    assert client.post('/update_plant_status', data="", content_type="application/json").status_code == 200
    assert client.post('/set_active_plant', data="", content_type="application/json").status_code == 200
    with patch('builtins.open', create=True), patch('os.path.exists', return_value=False), \
         patch.object(sensor_monitor, 'load_config'):
        assert client.post('/update_email_config', data="", content_type="application/json").status_code == 200
    with patch('dosing.save_system_config'), patch('os.path.exists', return_value=False):
        assert client.post('/update_system_config', data="", content_type="application/json").status_code == 200

