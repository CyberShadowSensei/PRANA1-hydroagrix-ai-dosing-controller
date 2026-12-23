"""Flask REST API & WebSocket Event Handlers
Exposes REST routes for live gauges, telemetry, pump controls, and presets.
"""
import os
import time
import json
import threading
import io
from io import BytesIO
import pytz
from datetime import datetime, timedelta
import requests
import csv
import glob
import html

from flask import request, jsonify, send_file, send_from_directory, abort, current_app, Response
from config import app, db, socketio
import hal
from models import MoistureSensorData, TemperatureHumidityData, PhotoRecord, TDSData, PHData, SensorLimits, PlantStageStatus, PumpLog, PlantPreset, PresetAuditLog, EventLog, SolutionTanks, EmailAuditLog
from reporting import generate_cycle_reports
import grow_cycle_helper

from sensors import live_ph_data, live_tds_data, live_th_data, fetch_ph, fetch_tds, fetch_th, sensor_monitor, log_event, circulation_tracker, IST
import dosing
from dosing import log_pump_action, check_and_adjust_sensors
from camera_ml import PHOTO_DIRECTORY, set_stream_running, start_plant_monitor, generate_timelapse

# --- FLASK ROUTES ---

@app.route("/get_location")
@app.route("/get-location")
def get_loc():
    try:
        ip = requests.get("https://api64.ipify.org?format=json", timeout=3).json()["ip"]
        return jsonify(requests.get(f"http://ip-api.com/json/{ip}", timeout=3).json()), 200
    except Exception: return jsonify({"city": "Local", "lat": 0, "lon": 0, "isp": "Offline"}), 200

@app.route("/get_plant_status")
def g_plant_status():
    s = PlantStageStatus.query.first()
    if not s:
        s = PlantStageStatus(plant_name="", plant_stage="Idle", state=False)
        db.session.add(s)
        db.session.commit()
    return jsonify(s.to_json()), 200

@app.route("/update_plant_status", methods=["POST"])
def u_plant_status():
    s = PlantStageStatus.query.first()
    if not s:
        s = PlantStageStatus(plant_name="", plant_stage="Idle", state=False)
        db.session.add(s)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload."}), 400
    if 'state' in data:
        if not s.plant_name:
            return jsonify({"error": "A growth cycle must be active to configure system mode."}), 400
        s.state = bool(data['state'])
        mode_str = "AUTONOMOUS" if s.state else "MANUAL"
        log_event("CONTROL_MODE_CHANGED", "INFO", f"System control mode set to: {mode_str}")
        print(f"INFO SYSTEM_MODE: Control mode set to {mode_str}")
        if s.state: start_plant_monitor()
    db.session.commit()
    socketio.emit('grow_cycle_update', grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True))
    return jsonify(s.to_json()), 200

@app.route("/set_active_plant", methods=["POST"])
def s_active_plant():
    from reporting import generate_cycle_report
    from datetime import datetime
    s = PlantStageStatus.query.first()
    if not s:
        s = PlantStageStatus(plant_name="", plant_stage="Idle", state=False)
        db.session.add(s)
        
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload."}), 400
    if 'plant_name' in data:
        new_plant = data['plant_name']
        if s.plant_name and s.plant_name != new_plant:
            if s.cycle_start_date:
                threading.Thread(target=generate_cycle_report, args=("Interrupted",), daemon=True).start()
        s.plant_name = new_plant
        s.cycle_start_date = datetime.utcnow()
        preset = PlantPreset.query.filter_by(name=new_plant, is_hidden=False).first()
        if preset:
            try:
                stages = json.loads(preset.stages_json)
                sorted_stages = sorted(stages.items(), key=lambda x: x[1].get('start_day', 0))
                if sorted_stages:
                    s.plant_stage = sorted_stages[0][0]
            except Exception:
                pass
    db.session.commit()
    socketio.emit('grow_cycle_update', grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True))
    try:
        app_obj = current_app._get_current_object()
        def _run_ml_bg():
            try:
                with app_obj.app_context():
                    from camera_ml import detect_plant_stage
                    detect_plant_stage()
            except Exception as ml_err:
                print(f"Error in background ML analysis: {ml_err}")
        threading.Thread(target=_run_ml_bg, daemon=True).start()
    except Exception as e:
        print(f"Error triggering ML analysis: {e}")
    return jsonify(s.to_json()), 200

@app.route("/complete_cycle", methods=["POST"])
def complete_cycle():
    from reporting import generate_cycle_report
    s = PlantStageStatus.query.first()
    if s and s.plant_name:
        threading.Thread(target=generate_cycle_report, args=("Completed",), daemon=True).start()
        log_event("CYCLE_COMPLETED", "SYSTEM", f"Grow cycle for {s.plant_name} completed.")
        s.plant_name = ""
        s.plant_stage = "Idle"
        s.state = False
        s.cycle_start_date = None
        db.session.commit()
        socketio.emit('grow_cycle_update', grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True))
        return jsonify({"message": "Cycle completed successfully."}), 200
    return jsonify({"error": "No active cycle to complete."}), 400

@app.route("/get_ph")
def get_ph():
    if live_ph_data:
        last = live_ph_data[-1]
        return jsonify({"ph_value": last["value"], "status": last["status"]})
    return jsonify(fetch_ph())

@app.route("/get_tds")
def get_tds():
    if live_tds_data:
        last = live_tds_data[-1]
        return jsonify({"tds_value": last["value"], "status": last["status"]})
    return jsonify(fetch_tds())

@app.route("/get_temperature_humidity")
def get_th():
    if live_th_data:
        last = live_th_data[-1]
        return jsonify({"temperature": last["t"], "humidity": last["h"], "status": last["status"]})
    return jsonify(fetch_th())

@app.route("/api/live_gauges")
def live_gauges():
    ph = live_ph_data[-1] if live_ph_data else {"value": None, "status": "No Data"}
    tds = live_tds_data[-1] if live_tds_data else {"value": None, "status": "No Data"}
    th = live_th_data[-1] if live_th_data else {"t": None, "h": None, "status": "No Data"}
    return jsonify({
        "ph": {"value": ph.get("value"), "status": ph.get("status")},
        "tds": {"value": tds.get("value"), "status": tds.get("status")},
        "temperature": {"value": th.get("t"), "status": th.get("status")},
        "humidity": {"value": th.get("h"), "status": th.get("status")}
    })

@app.route("/sensor_status")
def sensor_status():
    # Deprecated for UI, but kept for backwards compatibility
    return live_gauges()

manual_pump_starts = {}

def auto_stop_pump_monitored(pump_id, duration):
    print(f"DEBUG ROUTES: auto_stop thread started for pump={pump_id}, duration={duration}")
    time.sleep(duration)
    print(f"DEBUG ROUTES: auto_stop thread woke up for pump={pump_id}")
    with hal.pump_lock:
        if hal.pump_status.get(pump_id) == "running":
            hal.pump_stop(pump_id)
            print(f"DEBUG ROUTES: auto_stop thread stopped pump={pump_id}, hal.pump_status = {hal.pump_status}")
            record = manual_pump_starts.get(pump_id)
            if record and not record.get("logged"):
                record["logged"] = True
                actual_duration = round(time.time() - record["start_time"], 1)
                actual_duration = min(actual_duration, duration)
                log_pump_action(pump_id, actual_duration, record["trigger_type"])

@app.route("/pump/status")
def p_status():
    status_dict = {f"pump{k}": v for k, v in hal.pump_status.items()}
    status_dict["fault_status"] = dosing.get_hw_fault_status()
    print(f"DEBUG ROUTES: /pump/status response = {status_dict}")
    return jsonify(status_dict)

@app.route("/pump/<int:pump_id>/start", methods=["POST"])
def start_p(pump_id):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400
    try:
        d = float(data.get("duration", 5))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid duration"}), 400
    if d <= 0:
        return jsonify({"error": "Duration must be greater than 0"}), 400
    print(f"DEBUG ROUTES: /pump/{pump_id}/start hit with duration={d}")
    if pump_id in hal.PUMP_PINS:
        dosing.reset_hw_fault(pump_id)
        with hal.pump_lock:
            started = hal.pump_start(pump_id)
            if not started:
                return jsonify({"error": f"Pump {pump_id} start blocked (tank empty or safety check failed)"}), 409
            print(f"DEBUG ROUTES: After pump_start, hal.pump_status = {hal.pump_status}")
            manual_pump_starts[pump_id] = {
                "start_time": time.time(),
                "duration": d,
                "trigger_type": "Manual",
                "logged": False
            }
            threading.Thread(target=auto_stop_pump_monitored, args=(pump_id, d), daemon=True).start()
    return jsonify({"message": "OK"}), 200

@app.route("/pump/<int:pump_id>/stop", methods=["POST"])
def stop_p(pump_id):
    print(f"DEBUG ROUTES: /pump/{pump_id}/stop hit")
    dosing.request_dosing_cancellation()
    if pump_id in hal.PUMP_PINS:
        with hal.pump_lock:
            if hal.pump_status.get(pump_id) == "running":
                hal.pump_stop(pump_id)
                print(f"DEBUG ROUTES: After pump_stop, hal.pump_status = {hal.pump_status}")
                record = manual_pump_starts.get(pump_id)
                if record and not record.get("logged"):
                    record["logged"] = True
                    actual_duration = round(time.time() - record["start_time"], 1)
                    log_pump_action(pump_id, actual_duration, "Manual (Stopped Early)")
    return jsonify({"message": "Stopped"}), 200

@app.route("/pump/all/start", methods=["POST"])
def start_all_pumps_route():
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400
        try:
            duration = float(data.get("duration", 5))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid duration"}), 400
        if duration <= 0:
            return jsonify({"error": "Duration must be greater than 0"}), 400
        dosing.reset_hw_fault()
        started_any = False
        with hal.pump_lock:
            for pump_id in hal.PUMP_PINS:
                if hal.pump_start(pump_id):
                    started_any = True
                    manual_pump_starts[pump_id] = {
                        "start_time": time.time(),
                        "duration": duration,
                        "trigger_type": "Manual (All)",
                        "logged": False
                    }
                    threading.Thread(target=auto_stop_pump_monitored, args=(pump_id, duration), daemon=True).start()
        if not started_any:
            return jsonify({"error": "All pumps blocked (tanks empty or safety check failed)"}), 409
        return jsonify({"message": "All pumps started", "status": "running", "auto_stop": duration}), 200
    except Exception as e: return jsonify({"message": str(e)}), 400

def _prime_pumps_thread():
    started_pumps = []
    try:
        with hal.pump_lock:
            for pump_id in [1, 2]:
                if hal.pump_start(pump_id):
                    started_pumps.append(pump_id)
        if started_pumps:
            time.sleep(5)
    finally:
        with hal.pump_lock:
            for pump_id in started_pumps:
                hal.pump_stop(pump_id)
                log_pump_action(pump_id, 5.0, "Priming")
        dosing.is_priming_active = False

@app.route("/api/pumps/prime", methods=["POST"])
def prime_pumps():
    if dosing.is_priming_active:
        return jsonify({"error": "Priming is already active"}), 400
    
    dosing.reset_hw_fault()
    dosing.is_priming_active = True
    threading.Thread(target=_prime_pumps_thread, daemon=True).start()
    return jsonify({"message": "Priming started"}), 200

@app.route("/api/dosing/reset_faults", methods=["POST"])
def reset_hardware_faults():
    """Reset hardware fault suspensions for all pumps or a specific pump."""
    data = request.get_json(silent=True) or {}
    pump_key = data.get("pump_key") or data.get("pump_id")
    dosing.reset_hw_fault(pump_key)
    return jsonify({"message": f"Hardware fault suspension reset for {pump_key or 'all pumps'}"}), 200

@app.route("/pump/all/stop", methods=["POST"])
def stop_all_pumps_route():
    try:
        dosing.request_dosing_cancellation()
        with hal.pump_lock:
            for pump_id in hal.PUMP_PINS:
                if hal.pump_status.get(pump_id) == "running":
                    hal.pump_stop(pump_id)
                    record = manual_pump_starts.get(pump_id)
                    if record and not record.get("logged"):
                        record["logged"] = True
                        actual_duration = round(time.time() - record["start_time"], 1)
                        log_pump_action(pump_id, actual_duration, "Manual (All Stopped Early)")
        return jsonify({"message": "All pumps stopped", "status": "stopped"}), 200
    except Exception as e: return jsonify({"message": str(e)}), 400

@app.route("/get_relay_status", methods=["GET"])
def get_relay_status():
    # Return mock status for Grow Light relay until fully integrated
    return jsonify({"status": "OFF"})

@app.route("/get_relay_status_fan", methods=["GET"])
def get_relay_status_fan():
    # Return mock status for Fan relay until fully integrated
    return jsonify({"status": "OFF"})

@app.route("/get_latest_photo", methods=["GET"])
@app.route("/get-latest-photo", methods=["GET"])
def get_latest_photo():
    try:
        candidates = glob.glob(os.path.join(PHOTO_DIRECTORY, "daily_photo_*.jpg")) + glob.glob(os.path.join(PHOTO_DIRECTORY, "plant_stage_*.jpg"))
        if not candidates:
            candidates = glob.glob(os.path.join(PHOTO_DIRECTORY, "*.jpg"))
        if not candidates:
            return jsonify({"error": "No photos found"}), 404
        candidates.sort(key=os.path.getmtime, reverse=True)
        selected = candidates[0]
        try:
            import cv2
            for path in candidates[:20]:
                img = cv2.imread(path)
                if img is not None and img.mean() >= 10.0:
                    selected = path
                    break
        except Exception:
            pass
        return send_file(selected, mimetype='image/jpeg')
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/start_stream", methods=["POST"])
def start_stream_route():
    from camera_ml import set_stream_running
    set_stream_running(True)
    return jsonify({"message": "Stream started"}), 200

@app.route("/stop_stream", methods=["POST"])
def stop_stream_route():
    from camera_ml import set_stream_running
    set_stream_running(False)
    return jsonify({"message": "Stream stopped"}), 200

@app.route("/get_pump_logs", methods=["GET"])
def get_pump_logs():
    try:
        logs = PumpLog.query.order_by(PumpLog.id.desc()).limit(50).all()
        return jsonify({"pump_logs": [log.to_json() for log in logs]}), 200
    except Exception as e:
        return jsonify({"message": str(e)}), 400

@app.route("/get_event_logs", methods=["GET"])
def get_event_logs():
    try:
        limit = int(request.args.get("limit", 100))
        event_id = request.args.get("event_id")
        category = request.args.get("category")
        
        query = EventLog.query
        if event_id:
            query = query.filter_by(event_id=event_id)
        if category:
            query = query.filter_by(category=category)
            
        logs = query.order_by(EventLog.id.desc()).limit(limit).all()
        return jsonify({"event_logs": [log.to_json() for log in logs]}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/email/audit_logs", methods=["GET"])
@app.route("/api/email/audit-logs", methods=["GET"])
def get_email_audit_logs():
    try:
        limit = int(request.args.get("limit", 200))
        logs = EmailAuditLog.query.order_by(EmailAuditLog.id.desc()).limit(limit).all()
        return jsonify([log.to_json() for log in logs]), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/dosing_events", methods=["GET"])
def get_dosing_events():
    try:
        limit = int(request.args.get("limit", 50))
        # Fetch both automated PUMP_ACTIVATION events and manual PumpLogs to construct a unified history
        events = EventLog.query.filter(
            EventLog.event_id.in_(["PUMP_ACTIVATION", "PUMP_ACTION"])
        ).order_by(EventLog.id.desc()).limit(limit).all()
        # Fetch manual pump actions
        manual_pumps = PumpLog.query.filter(PumpLog.trigger_type.like("%Manual%")).order_by(PumpLog.id.desc()).limit(limit).all()
        
        combined = []
        for e in events:
            combined.append({
                "type": "Automatic",
                "action": "Automated Dosing" if e.event_id == "PUMP_ACTIVATION" else e.event_id.replace("PUMP_ACTIVATION_", "").replace("_", " "),
                "reason": e.message,
                "details": e.to_json()["details"],
                "timestamp": e.to_json()["timestamp"],
                "raw_date": e.timestamp
            })
            
        for m in manual_pumps:
            combined.append({
                "type": "Manual",
                "action": f"{m.pump_name} Actuated",
                "reason": "User manually triggered pump via Dashboard",
                "details": {"duration_sec": m.duration},
                "timestamp": m.to_json()["timestamp"],
                "raw_date": m.timestamp
            })
            
        # Sort combined by raw_date descending
        combined.sort(key=lambda x: x["raw_date"], reverse=True)
        # Remove raw_date before sending
        for item in combined:
            del item["raw_date"]
            
        return jsonify(combined[:limit]), 200
    except Exception as e:
        return jsonify({"message": str(e)}), 400

@app.route("/get_moisture_data", methods=["GET"])
def get_moisture_data_route():
    try: all_data = MoistureSensorData.query.all(); return jsonify({"moisture_data": [{"id": d.id, "moisture_level": d.moisture_level, "state": d.state, "date": d.date} for d in all_data]}), 200
    except Exception as e: return jsonify({"message": str(e)}), 400

@app.route("/sensor/limits", methods=["GET", "POST"])
def limits():
    if request.method == "GET":
        l = SensorLimits.query.all()
        result = {x.sensor_type: {"min": x.min_value, "max": x.max_value, "active": x.is_active} for x in l}
        status = PlantStageStatus.query.first()
        if status:
            result["active_plant"] = status.plant_name
            if status.state:
                result["auto_mode"] = True
                preset = PlantPreset.query.filter_by(name=status.plant_name, is_hidden=False).first()
                if preset and status.plant_stage:
                    try:
                        stage_limits = preset.get_stage_limits(status.plant_stage)
                        if stage_limits:
                            if 'ph' in stage_limits:
                                is_active = result.get('ph', {}).get('active', False)
                                result['ph'] = {"min": stage_limits['ph']['min'], "max": stage_limits['ph']['max'], "active": is_active}
                            if 'ec' in stage_limits:
                                is_active = result.get('tds', {}).get('active', False)
                                result['tds'] = {"min": stage_limits['ec']['min'], "max": stage_limits['ec']['max'], "active": is_active}
                    except Exception:
                        pass
            else:
                result["auto_mode"] = False
        else:
            result["auto_mode"] = False
        cycle = grow_cycle_helper.get_active_grow_cycle_details()
        result["autonomous_limits"] = cycle.get("limits", {}) if cycle and cycle.get("active") else {}
        return jsonify(result)
    data = request.get_json(silent=True) or {}
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Invalid request payload. Expected JSON dictionary."}), 400

    for k, v in data.items():
        if not isinstance(v, dict):
            continue
        limit = SensorLimits.query.filter_by(sensor_type=k).first()
        if not limit:
            limit = SensorLimits(sensor_type=k, min_value=0.0, max_value=14.0, is_active=True)
            db.session.add(limit)

        if 'min' in v and v['min'] is not None:
            try:
                limit.min_value = float(v['min'])
            except (ValueError, TypeError):
                pass
        if 'max' in v and v['max'] is not None:
            try:
                limit.max_value = float(v['max'])
            except (ValueError, TypeError):
                pass
        if 'active' in v and v['active'] is not None:
            limit.is_active = bool(v['active'])

    db.session.commit()

    updated = {x.sensor_type: {"min": x.min_value, "max": x.max_value, "active": x.is_active}
               for x in SensorLimits.query.all()}
    socketio.emit('sensor_limits_updated', updated)
    # Also emit 'limits_updated' so the Dashboard can react in real-time
    # without a 5-minute poll cycle.
    socketio.emit('limits_updated', updated)
    return jsonify({"message": "Saved", "limits": updated}), 200

def generate_pdf_report_bytes():
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.pagesizes import letter
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter)
    elements = []
    styles = getSampleStyleSheet()
    elements.append(Paragraph("IoT Hydroponic System Status Report", styles['Title']))
    ph = PHData.query.filter_by(archived=False).order_by(PHData.id.desc()).first()
    tds = TDSData.query.filter_by(archived=False).order_by(TDSData.id.desc()).first()
    th = TemperatureHumidityData.query.filter_by(archived=False).order_by(TemperatureHumidityData.id.desc()).first()
    
    ph_val = f"{round(ph.ph_value, 2) if ph else 'N/A'}"
    ph_w_temp = f"{round(ph.water_temp, 1) if (ph and ph.water_temp is not None) else 'N/A'} C"
    ph_a_temp = f"{round(ph.air_temp, 1) if (ph and ph.air_temp is not None) else 'N/A'} C"
    
    tds_val = f"{round(tds.tds_value, 2) if tds else 'N/A'} mS/cm"
    tds_w_temp = f"{round(tds.water_temp, 1) if (tds and tds.water_temp is not None) else 'N/A'} C"
    tds_a_temp = f"{round(tds.air_temp, 1) if (tds and tds.air_temp is not None) else 'N/A'} C"
    
    summary_data = [
        ["Sensor", "Value", "Water Temp", "Air Temp"],
        ["pH", ph_val, ph_w_temp, ph_a_temp],
        ["EC", tds_val, tds_w_temp, tds_a_temp],
        ["Climate Temp", f"{th.temperature if th else 'N/A'} C", "-", f"{th.temperature if th else 'N/A'} C"],
        ["Climate Hum", f"{th.humidity if th else 'N/A'} %", "-", "-"]
    ]
    
    t_summary = Table(summary_data, colWidths=[120, 100, 100, 100])
    t_summary.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey), ('GRID', (0, 0), (-1, -1), 1, colors.black)]))
    elements.append(t_summary)
    doc.build(elements)
    buffer.seek(0)
    return buffer.getvalue()

@app.route("/download_database_pdf")
def dl_pdf():
    try:
        pdf_bytes = generate_pdf_report_bytes()
        return send_file(BytesIO(pdf_bytes), as_attachment=True, download_name="Hydroponics_Report.pdf", mimetype="application/pdf")
    except Exception as e: return str(e), 500

@app.route("/download_database_csv")
def dl_csv():
    try:
        csv_buffer = io.StringIO()
        writer = csv.writer(csv_buffer)
        writer.writerow(["Type", "Timestamp", "Value 1", "Value 2", "Value 3"])
        for d in PHData.query.filter_by(archived=False).order_by(PHData.timestamp.asc()).all():
            ts = d.timestamp.strftime('%Y-%m-%d %H:%M:%S') if d.timestamp else ""
            writer.writerow(["pH", ts, d.ph_value, d.water_temp, d.air_temp])
        for d in TDSData.query.filter_by(archived=False).order_by(TDSData.date.asc()).all():
            ts = d.date.strftime('%Y-%m-%d %H:%M:%S') if d.date else ""
            writer.writerow(["EC", ts, d.tds_value, d.water_temp, d.air_temp])
        for d in TemperatureHumidityData.query.filter_by(archived=False).order_by(TemperatureHumidityData.date.asc()).all():
            ts = d.date.strftime('%Y-%m-%d %H:%M:%S') if d.date else ""
            writer.writerow(["Temp/Hum", ts, d.temperature, d.humidity, ""])
        return Response(
            csv_buffer.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=hydroponics_data.csv"}
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/check_and_adjust_sensors", methods=["GET", "POST"])
def ch_a(): check_and_adjust_sensors(); return jsonify({"message": "OK"}), 200

@app.route("/get_tank_levels", methods=["GET"])
def get_tank_levels():
    try:
        db_tanks = SolutionTanks.query.order_by(SolutionTanks.tank_id).all()
        if db_tanks:
            return jsonify([
                {
                    "tank_id": t.tank_id,
                    "name": t.name,
                    "capacity_ml": t.capacity_ml,
                    "current_volume_ml": t.current_volume_ml,
                    "last_alert_sent": t.last_alert_sent or 0.0
                }
                for t in db_tanks
            ]), 200
    except Exception as e:
        print(f"DEBUG: get_tank_levels DB fetch failed (falling back to cache): {e}")

    import db_cache
    tanks = db_cache.get_solution_tanks()
    return jsonify([
        {
            "tank_id": tid,
            "name": t["name"],
            "capacity_ml": t["capacity_ml"],
            "current_volume_ml": t["current_volume_ml"],
            "last_alert_sent": t["last_alert_sent"]
        }
        for tid, t in tanks.items()
    ]), 200

@app.route("/refill_tank", methods=["POST"])
def refill_tank():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400
    tank_id = data.get("tank_id")
    if not tank_id:
        return jsonify({"error": "tank_id required"}), 400
    tank = SolutionTanks.query.filter_by(tank_id=tank_id).first()
    if tank:
        tank.current_volume_ml = tank.capacity_ml
        tank.last_alert_sent = 0.0
        tank.consecutive_blocked_attempts = 0
        tank.next_allowed_alert_time = 0.0
        db.session.commit()
        try:
            import db_cache
            db_cache.update_solution_tank(
                tank_id=tank.tank_id,
                name=tank.name,
                capacity_ml=tank.capacity_ml,
                current_volume_ml=tank.current_volume_ml,
                last_alert_sent=tank.last_alert_sent,
                consecutive_blocked_attempts=tank.consecutive_blocked_attempts,
                next_allowed_alert_time=tank.next_allowed_alert_time
            )
        except Exception:
            pass
        try:
            socketio.emit('tank_levels_updated', {'tank_id': tank.tank_id, 'current_volume_ml': tank.current_volume_ml})
        except Exception:
            pass
        return jsonify(tank.to_json()), 200
    return jsonify({"error": "tank not found"}), 404

def _format_event_time_ist(ts):
    """Convert naive UTC EventLog timestamps to local IST HH:MM string."""
    if ts is None:
        return "--:--"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=pytz.UTC)
    return ts.astimezone(IST).strftime('%H:%M')


def _get_digest_sensor_readings(ph_rows=None, tds_rows=None):
    """Return submerged pH/EC/Temp/Humidity readings, avoiding drain-cycle dry-probe dips."""
    ph_rows = ph_rows or []
    tds_rows = tds_rows or []

    raw_ph = None
    for d in reversed(live_ph_data):
        if d.get("value") is not None and not d.get("is_drain_cycle") and d.get("status", "OK") == "OK":
            raw_ph = d["value"]
            break
    if raw_ph is None:
        if live_ph_data and live_ph_data[-1].get("is_drain_cycle") and ph_rows:
            raw_ph = ph_rows[0].ph_value
        elif live_ph_data:
            raw_ph = live_ph_data[-1].get("value")
        elif ph_rows:
            raw_ph = ph_rows[0].ph_value

    raw_tds = None
    tds_note = ""
    for d in reversed(live_tds_data):
        if d.get("value") is not None and not d.get("is_drain_cycle") and d.get("status", "OK") == "OK":
            raw_tds = d["value"]
            break
    if raw_tds is None:
        if live_tds_data:
            last_tds = live_tds_data[-1]
            if last_tds.get("is_drain_cycle"):
                eff = last_tds.get("effective_value")
                raw_val = last_tds.get("value")
                if eff is not None and eff != raw_val:
                    raw_tds = eff
                    tds_note = " (last submerged plateau; water cycle active)"
                elif tds_rows:
                    raw_tds = tds_rows[0].tds_value
                    tds_note = " (last submerged avg; water cycle active)"
                else:
                    raw_tds = eff if eff is not None else raw_val
                    tds_note = " (water cycle active)"
            else:
                raw_tds = last_tds.get("effective_value", last_tds.get("value"))
        elif tds_rows:
            raw_tds = tds_rows[0].tds_value

    raw_t = live_th_data[-1]["t"] if live_th_data else None
    raw_h = live_th_data[-1]["h"] if live_th_data else None
    return raw_ph, raw_tds, tds_note, raw_t, raw_h


def _async_send_report_email_worker(app_obj, include_ml_analysis=True):
    with app_obj.app_context():
        try:
            # Generate PDF natively without test_client
            pdf_bytes = generate_pdf_report_bytes()
            attachments = {"Hydroponics_Report.pdf": pdf_bytes}

            # Generate CSV inline for the digest attachment
            csv_buffer = io.StringIO()
            csv_writer = csv.writer(csv_buffer)
            csv_writer.writerow(["Type", "Timestamp", "Value 1", "Value 2", "Value 3"])
            ph_rows = PHData.query.filter_by(archived=False).order_by(PHData.id.desc()).limit(200).all()
            for d in ph_rows:
                csv_writer.writerow(["pH", d.timestamp.strftime('%Y-%m-%d %H:%M:%S'), d.ph_value, d.water_temp, d.air_temp])
            tds_rows = TDSData.query.filter_by(archived=False).order_by(TDSData.id.desc()).limit(200).all()
            for d in tds_rows:
                csv_writer.writerow(["EC", d.date.strftime('%Y-%m-%d %H:%M:%S'), d.tds_value, d.water_temp, d.air_temp])
            for d in TemperatureHumidityData.query.filter_by(archived=False).order_by(TemperatureHumidityData.id.desc()).limit(200).all():
                csv_writer.writerow(["Temp/Hum", d.date.strftime('%Y-%m-%d %H:%M:%S'), d.temperature, d.humidity, ""])
            attachments["Hydroponics_Data.csv"] = csv_buffer.getvalue().encode('utf-8')
            
            selected_photo_path = None
            selected_photo_name = None
            status_note = ""

            historical_photos = PhotoRecord.query.order_by(PhotoRecord.id.desc()).limit(50).all()
            for photo in historical_photos:
                if photo.google_drive_link and os.path.exists(photo.google_drive_link):
                    import cv2
                    img = cv2.imread(photo.google_drive_link)
                    if img is not None and img.mean() >= 10.0:  # Skip pitch-black images
                        selected_photo_path = photo.google_drive_link
                        selected_photo_name = photo.filename
                        status_note = "Daytime snapshot (Standard)."
                        break
            # Fallback to latest photo if all stored photos are dark
            if not selected_photo_path and historical_photos:
                latest = historical_photos[0]
                if latest.google_drive_link and os.path.exists(latest.google_drive_link):
                    selected_photo_path = latest.google_drive_link
                    selected_photo_name = latest.filename


            # Attach the selected image
            if selected_photo_path and os.path.exists(selected_photo_path):
                with open(selected_photo_path, "rb") as f:
                    attachments[selected_photo_name] = f.read()

            yesterday = datetime.utcnow() - timedelta(hours=24)
            abnormalities = EventLog.query.filter(
                EventLog.timestamp >= yesterday, 
                EventLog.category.in_(['WARNING', 'DANGER', 'ALARM'])
            ).order_by(EventLog.timestamp.asc()).all()
            
            if not abnormalities:
                events_html = "<div style='font-family: inherit; background-color: #f0fdf4; border: 1px solid #86efac; border-radius: 8px; padding: 16px; margin-bottom: 24px; color: #166534; font-size: 14px; line-height: 1.5;'>No abnormalities detected in the past 24 hours. The system is operating normally.</div>"
                events_text = "No abnormalities detected in the past 24 hours."
            else:
                # Group repeated warnings by category & event_id while preserving unique message summaries
                grouped_events = {}
                for ev in abnormalities:
                    key = f"{ev.category}:{ev.event_id}"
                    if key not in grouped_events:
                        grouped_events[key] = {
                            'category': ev.category,
                            'event_id': ev.event_id,
                            'messages': [ev.message],
                            'count': 1,
                            'first_seen': ev.timestamp,
                            'last_seen': ev.timestamp
                        }
                    else:
                        grouped_events[key]['count'] += 1
                        grouped_events[key]['last_seen'] = ev.timestamp
                        if ev.message not in grouped_events[key]['messages']:
                            grouped_events[key]['messages'].append(ev.message)

                events_html = """
                <h3 style="margin-top: 0; margin-bottom: 12px; font-size: 16px; color: #0f172a; border-bottom: 2px solid #e2e8f0; padding-bottom: 6px; font-weight: 700;">24-Hour Event Summary</h3>
                <div style="background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-bottom: 24px;">
                    <ul style="margin: 0; padding-left: 20px; font-size: 14px; color: #334155; line-height: 1.6;">
                """
                events_text = ""
                for g in grouped_events.values():
                    time_span = _format_event_time_ist(g['first_seen'])
                    if g['count'] > 1:
                        time_span = f"{_format_event_time_ist(g['first_seen'])} – {_format_event_time_ist(g['last_seen'])} ({g['count']} occurrences)"
                    unique_msgs = g['messages']
                    if len(unique_msgs) == 1:
                        summary_msg = unique_msgs[0]
                    else:
                        summary_msg = "; ".join(unique_msgs[:3])
                        if len(unique_msgs) > 3:
                            summary_msg += f" (+{len(unique_msgs) - 3} more)"
                    safe_msg = html.escape(summary_msg)
                    badge_color = "#fee2e2" if g['category'] in ('DANGER', 'ALARM') else "#fef3c7"
                    text_color = "#b91c1c" if g['category'] in ('DANGER', 'ALARM') else "#b45309"
                    events_html += f"<li style='margin-bottom: 6px;'><strong style='color: #475569;'>{time_span}</strong> <span style='font-size: 11px; font-weight: 700; padding: 2px 6px; border-radius: 4px; background-color: {badge_color}; color: {text_color}; margin-right: 6px;'>{html.escape(str(g['category']))}</span> {safe_msg}</li>"
                    events_text += f"- {time_span} [{g['category']}] {summary_msg}\n"
                events_html += "</ul></div>"
                
            raw_ph, raw_tds, tds_note, raw_t, raw_h = _get_digest_sensor_readings(ph_rows, tds_rows)
            from sensors import get_water_temp
            w_t, is_water_temp_estimated = get_water_temp()
            water_temp_label = "Estimated Water Temp (from Air)" if is_water_temp_estimated else "Water Temperature"
            w_t_val = f"{float(w_t):.1f}" if w_t is not None else "N/A"

            ph_val = f"{float(raw_ph):.2f}" if raw_ph is not None else "N/A"
            tds_val = f"{float(raw_tds):.2f}" if raw_tds is not None else "N/A"
            t_val = f"{float(raw_t):.1f}" if raw_t is not None else "N/A"
            h_val = f"{float(raw_h):.1f}" if raw_h is not None else "N/A"

            cycle_details = grow_cycle_helper.get_active_grow_cycle_details()
            cycle_text = ""
            cycle_html = ""
            if cycle_details and cycle_details.get("active"):
                ml_verif = cycle_details.get("ml_verification", "Pending")
                phase_str = str(cycle_details.get('phase') or '')
                advice_str = str(cycle_details.get('advice') or '')
                safe_phase = html.escape(phase_str)
                safe_ml_verif = html.escape(str(ml_verif))
                safe_advice = html.escape(advice_str)
                cycle_text = f"Grow Cycle: Day {cycle_details.get('day')} ({phase_str} Phase)\nML Verification: {ml_verif}\nAdvice: {advice_str}\n\n"
                cycle_html = f"""
                <h3 style="margin-top: 0; margin-bottom: 12px; font-size: 16px; color: #0f172a; border-bottom: 2px solid #e2e8f0; padding-bottom: 6px; font-weight: 700;">Grow Cycle Status</h3>
                <div style="background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-bottom: 24px;">
                    <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
                        <tr>
                            <td style="padding: 6px 0; color: #64748b; font-weight: 600; width: 30%;">Current Day:</td>
                            <td style="padding: 6px 0; color: #0f172a; font-weight: 700;">Day {cycle_details.get('day')}</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; color: #64748b; font-weight: 600;">Active Phase:</td>
                            <td style="padding: 6px 0; color: #0f172a; font-weight: 700;">{safe_phase}</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; color: #64748b; font-weight: 600;">Vision Status:</td>
                            <td style="padding: 6px 0; color: #2563eb; font-weight: 700;">{safe_ml_verif}</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; color: #64748b; font-weight: 600; vertical-align: top;">Advice:</td>
                            <td style="padding: 6px 0; color: #334155; line-height: 1.5;">{safe_advice}</td>
                        </tr>
                    </table>
                </div>
                """

            # Solution tank checks for Daily Digest
            tanks = SolutionTanks.query.all()
            empty_tanks = [t.name for t in tanks if t.current_volume_ml <= 0]
            low_tanks = [t.name for t in tanks if 0 < t.current_volume_ml < t.capacity_ml * 0.1]
            
            tank_text = ""
            tank_html = ""
            if empty_tanks:
                names_str = ", ".join(empty_tanks)
                safe_names = html.escape(names_str)
                tank_text += f"CRITICAL WARNING: The following solution tanks are EMPTY: {names_str}. Refill immediately!\n\n"
                tank_html += f'<div style="font-family: inherit; background-color: #fef2f2; border: 1px solid #f87171; border-radius: 8px; padding: 16px; margin-bottom: 24px; color: #991b1b; font-size: 14px; line-height: 1.5;"><strong>Critical Warning:</strong> The following solution tanks are EMPTY: <span style="font-weight: 700;">{safe_names}</span>. Dosing pumps are blocked; refill immediately to resume normal operation.</div>'
            if low_tanks:
                names_str = ", ".join(low_tanks)
                safe_names = html.escape(names_str)
                tank_text += f"Refill Advisory: The following solution tanks are critically low (< 10%): {names_str}.\n\n"
                tank_html += f'<div style="font-family: inherit; background-color: #eef2ff; border: 1px solid #818cf8; border-radius: 8px; padding: 16px; margin-bottom: 24px; color: #3730a3; font-size: 14px; line-height: 1.5;"><strong>Refill Advisory:</strong> The following solution tanks are critically low (&lt; 10%): <span style="font-weight: 700;">{safe_names}</span>. Please refill them soon.</div>'

            ml_text = ""
            ml_html = ""
            if include_ml_analysis:
                try:
                    from camera_ml import detect_plant_stage
                    ml_res = detect_plant_stage()
                    if ml_res:
                        detected_stage_str = str(ml_res.get("stage", "Unknown"))
                        ml_text = f"Machine Learning Vision Analysis:\nDetected Stage: {detected_stage_str}\n(Annotated analysis frame attached as 'ml_analysis.jpg')\n\n"
                        ml_html = f'<div style="font-family: inherit; background-color: #eff6ff; border: 1px solid #60a5fa; border-radius: 8px; padding: 16px; margin-bottom: 24px; color: #1e40af; font-size: 14px; line-height: 1.5;"><strong>Machine Learning Vision Analysis:</strong><br>Detected Stage: <span style="font-weight: 700;">{html.escape(detected_stage_str)}</span><br>Annotated frame (YOLO bounding boxes or HSV leaf segmenter overlay) is attached as <code>ml_analysis.jpg</code>.</div>'
                        
                        annotated_path = ml_res.get("annotated_filepath")
                        if annotated_path and os.path.exists(annotated_path):
                            try:
                                  with open(annotated_path, "rb") as f:
                                      attachments["ml_analysis.jpg"] = f.read()
                            except Exception as read_img_e:
                                  print(f"DEBUG: Failed to read annotated ML frame for attachment: {read_img_e}")
                except Exception as ml_e:
                    print(f"DEBUG: ML Analysis skipped due to error: {ml_e}")

            # Proactive Insights & EC Trial summary (Past 24h)
            insights_text = ""
            insights_html = ""
            try:
                from models import ProactiveInsight, EcTrial
                recent_insights = ProactiveInsight.query.filter(
                    ProactiveInsight.created_at >= yesterday
                ).order_by(ProactiveInsight.created_at.desc()).all()
                active_trial = EcTrial.query.filter_by(status='active').order_by(EcTrial.id.desc()).first()
                if recent_insights or active_trial:
                    insights_text = "Proactive Insights (Past 24h):\n"
                    insights_html = "<h3 style=\"margin-top: 0; margin-bottom: 12px; font-size: 16px; color: #0f172a; border-bottom: 2px solid #e2e8f0; padding-bottom: 6px; font-weight: 700;\">Proactive Insights (Past 24h)</h3><div style=\"background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-bottom: 24px;\"><ul style=\"margin: 0; padding-left: 20px; font-size: 14px; color: #334155; line-height: 1.6;\">"
                    if active_trial:
                        t_msg = f"Active {active_trial.mode.title()} EC Trial: {active_trial.trial_min_ec:.2f}-{active_trial.trial_max_ec:.2f} mS/cm ({active_trial.delta_ec:+.2f} EC, {active_trial.trial_hours}h window)"
                        insights_text += f"- [TRIAL] {t_msg}\n"
                        insights_html += f"<li style='margin-bottom: 6px;'><strong style='color: #2563eb;'>[TRIAL]</strong> {html.escape(t_msg)}</li>"
                    for ins in recent_insights:
                        status_tag = "Resolved" if ins.resolved_at else ("Dismissed" if ins.is_read else "Active")
                        proof_note = ""
                        if ins.action_payload:
                            try:
                                _pl = json.loads(ins.action_payload) or {}
                                _ev = _pl.get("evidence") if isinstance(_pl, dict) else None
                                if isinstance(_ev, dict) and _ev:
                                    _pairs = [f"{k}={v}" for k, v in list(_ev.items())[:5]]
                                    proof_note = f" [Data: {', '.join(_pairs)}]"
                            except Exception:
                                pass
                        insights_text += f"- [{ins.severity}] {ins.title} ({status_tag}): {ins.message}{proof_note}\n"
                        sev_color = "#b91c1c" if ins.severity == 'DANGER' else ("#b45309" if ins.severity == 'WARNING' else "#1d4ed8")
                        proof_html = f"<div style='color: #475569; font-size: 12px; margin-top: 2px;'>{html.escape(proof_note.strip())}</div>" if proof_note else ""
                        insights_html += f"<li style='margin-bottom: 6px;'><strong style='color: {sev_color};'>[{html.escape(str(ins.severity))}] {html.escape(str(ins.title))}</strong> <span style='color: #64748b; font-size: 12px;'>({status_tag})</span>: {html.escape(str(ins.message))}{proof_html}</li>"
                    insights_text += "\n"
                    insights_html += "</ul></div>"
            except Exception as ins_e:
                print(f"DEBUG: Digest insights summary skipped: {ins_e}")

            body_text = f"Daily System Digest\n\n{tank_text}{ml_text}{cycle_text}{insights_text}Abnormalities (Past 24h):\n{events_text}\n\nCurrent Sensor Readings:\npH: {ph_val}\nEC: {tds_val} mS/cm{tds_note}\n{water_temp_label}: {w_t_val}C\nAir Temp: {t_val}C\nHumidity: {h_val}%\n\nCamera Status: {status_note}"
            body_html = f"""
            {tank_html}
            {ml_html}
            {cycle_html}
            {insights_html}
            {events_html}
            <h3 style="margin-top: 0; margin-bottom: 12px; font-size: 16px; color: #0f172a; border-bottom: 2px solid #e2e8f0; padding-bottom: 6px; font-weight: 700;">Current Sensor Readings</h3>
            <div style="background-color: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden; margin-bottom: 24px;">
                <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
                    <thead>
                        <tr style="background-color: #f1f5f9; border-bottom: 1px solid #e2e8f0;">
                            <th style="padding: 10px 16px; text-align: left; font-size: 13px; color: #64748b; font-weight: 600;">Sensor</th>
                            <th style="padding: 10px 16px; text-align: right; font-size: 13px; color: #64748b; font-weight: 600;">Value</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr style="border-bottom: 1px solid #e2e8f0;">
                            <td style="padding: 10px 16px; color: #334155; font-weight: 500;">pH Level</td>
                            <td style="padding: 10px 16px; text-align: right; color: #0f172a; font-weight: 700;">{ph_val}</td>
                        </tr>
                        <tr style="border-bottom: 1px solid #e2e8f0;">
                            <td style="padding: 10px 16px; color: #334155; font-weight: 500;">Electrical Conductivity (EC)</td>
                            <td style="padding: 10px 16px; text-align: right; color: #0f172a; font-weight: 700;">{tds_val} mS/cm{html.escape(tds_note)}</td>
                        </tr>
                        <tr style="border-bottom: 1px solid #e2e8f0;">
                            <td style="padding: 10px 16px; color: #334155; font-weight: 500;">{html.escape(water_temp_label)}</td>
                            <td style="padding: 10px 16px; text-align: right; color: #0f172a; font-weight: 700;">{w_t_val}&deg;C</td>
                        </tr>
                        <tr style="border-bottom: 1px solid #e2e8f0;">
                            <td style="padding: 10px 16px; color: #334155; font-weight: 500;">Air Temperature</td>
                            <td style="padding: 10px 16px; text-align: right; color: #0f172a; font-weight: 700;">{t_val}&deg;C</td>
                        </tr>
                        <tr>
                            <td style="padding: 10px 16px; color: #334155; font-weight: 500;">Air Humidity</td>
                            <td style="padding: 10px 16px; text-align: right; color: #0f172a; font-weight: 700;">{h_val}%</td>
                        </tr>
                    </tbody>
                </table>
            </div>
            <p style="font-size: 13px; color: #64748b; margin-top: 16px;"><strong>Camera Status:</strong> {html.escape(status_note)}</p>
            """
            
            success, msg = sensor_monitor.send_report("Daily System Digest", body_text, attachments, html_body=body_html)
            if not success:
                try:
                    db.session.rollback()
                except Exception:
                    pass
                log_event("EMAIL_ERROR", "ERROR", f"Report email dispatch failed: {msg}")
                return False, msg
            return True, "Email sent successfully"
        except Exception as e:
            try:
                db.session.rollback()
            except Exception:
                pass
            log_event("EMAIL_ERROR", "ERROR", f"Report email dispatch failed: {str(e)}")
            return False, str(e)
        finally:
            db.session.remove()

@app.route("/send_report_email", methods=["POST"])
def send_report_email_route():
    app_obj = current_app._get_current_object()
    default_include_ml = not app_obj.config.get('TESTING', False)
    include_ml = default_include_ml
    try:
        data = request.get_json(silent=True) or {}
        if isinstance(data, dict):
            include_ml = data.get("include_ml_analysis", default_include_ml)
    except Exception:
        pass
    
    threading.Thread(target=_async_send_report_email_worker, args=(app_obj, include_ml), daemon=True).start()
    return jsonify({"message": "Report email generation and sending started in background."}), 200

@app.route("/get_grow_cycle_status", methods=["GET"])
def get_grow_cycle_status_route():
    try:
        details = grow_cycle_helper.get_active_grow_cycle_details()
        return jsonify(details), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/generate_timelapse", methods=["POST"])
def generate_timelapse_route():
    try:
        threading.Thread(target=generate_timelapse, daemon=True).start()
        return jsonify({"message": "Time-lapse generation started in background"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/get_timelapse", methods=["GET"])
def get_timelapse_route():
    try:
        video_path = os.path.join(PHOTO_DIRECTORY, "timelapse.mp4")
        if os.path.exists(video_path):
            return send_file(video_path, mimetype='video/mp4')
        return jsonify({"error": "Time-lapse not found. Please generate one first."}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500

def process_status_mail_check():
    from sensors import circulation_tracker
    if circulation_tracker.is_drain_cycle or (live_tds_data and live_tds_data[-1].get("is_drain_cycle")):
        # Reservoir water is temporarily out rotating in crop channels.
        # Suppress emergency disconnection alarms during normal drain circulation.
        return

    ph_val = round(live_ph_data[-1]['value'], 2) if live_ph_data and live_ph_data[-1]['status'] in ("OK", "DRAIN_CYCLE") and live_ph_data[-1]['value'] is not None else None
    tds_val = round(live_tds_data[-1].get('effective_value', live_tds_data[-1]['value']), 2) if live_tds_data and live_tds_data[-1]['status'] in ("OK", "DRAIN_CYCLE") and live_tds_data[-1].get('effective_value', live_tds_data[-1]['value']) is not None else None
    t_val = round(live_th_data[-1]['t'], 1) if live_th_data and live_th_data[-1]['status'] in ("OK", "DRAIN_CYCLE") and live_th_data[-1]['t'] is not None else None
    h_val = round(live_th_data[-1]['h'], 1) if live_th_data and live_th_data[-1]['status'] in ("OK", "DRAIN_CYCLE") and live_th_data[-1]['h'] is not None else None

    if not any(v is not None for v in (ph_val, tds_val, t_val, h_val)):
        return

    cycle_details = grow_cycle_helper.get_active_grow_cycle_details()
    cycle_limits = cycle_details.get("limits", {}) if cycle_details and cycle_details.get("active") else {}

    import db_cache
    limits = db_cache.get_sensor_limits()
    l_ph_db = limits.get("ph")
    l_tds_db = limits.get("tds")
    l_temp = limits.get("temperature")
    l_hum = limits.get("humidity")

    # Respect Control Mode: Use active grow cycle preset limits ONLY when Autonomous mode is ON (status.state == True).
    # When in Manual mode, use custom DB SensorLimits so logs match the UI.
    status = db_cache.get_plant_status()
    is_auto = status.get("state", False)

    if is_auto and ("ph" in cycle_limits and cycle_limits["ph"]):
        ph_range = cycle_limits["ph"]
    else:
        ph_range = {'min': l_ph_db["min"], 'max': l_ph_db["max"]} if l_ph_db and l_ph_db.get("active") else None

    if is_auto and ("ec" in cycle_limits and cycle_limits["ec"]):
        tds_range = cycle_limits["ec"]
    else:
        tds_range = {'min': l_tds_db["min"], 'max': l_tds_db["max"]} if l_tds_db and l_tds_db.get("active") else None
    temp_range = {'min': l_temp["min"], 'max': l_temp["max"]} if l_temp and l_temp.get("active") else None
    hum_range = {'min': l_hum["min"], 'max': l_hum["max"]} if l_hum and l_hum.get("active") else None

    sensor_monitor.check_sensor_reading('ph', ph_val, ph_range, min_consecutive=10)
    sensor_monitor.check_sensor_reading('tds', tds_val, tds_range, min_consecutive=10)
    sensor_monitor.check_sensor_reading('temperature', t_val, temp_range, min_consecutive=10)
    sensor_monitor.check_sensor_reading('humidity', h_val, hum_range, min_consecutive=10)




@app.route("/status_mail", methods=["POST"])
def check_status_mail_route():
    try:
        process_status_mail_check()
        return jsonify({"message": "Mail Check Complete"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/get_ph_history")
def g_ph_h():
    d = PHData.query.filter_by(archived=False).order_by(PHData.id.desc()).limit(2000).all()
    return jsonify({"ph_data": [x.to_json() for x in reversed(d)]})

@app.route("/get_tds_history")
def g_tds_h():
    d = TDSData.query.filter_by(archived=False).order_by(TDSData.id.desc()).limit(2000).all()
    return jsonify({"tds_data": [x.to_json() for x in reversed(d)]})

@app.route("/get_temperature_humidity_history")
def g_th_h():
    d = TemperatureHumidityData.query.filter_by(archived=False).order_by(TemperatureHumidityData.id.desc()).limit(2000).all()
    return jsonify({"temperature_humidity_data": [x.to_json() for x in reversed(d)]})

@app.route("/delete_temperature_humidity_data", methods=["POST"])
def del_th_data():
    try:
        TemperatureHumidityData.query.delete()
        db.session.commit()
        return jsonify({"message": "Data cleared"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/delete_moisture_data", methods=["POST"])
def del_m_data():
    try:
        MoistureSensorData.query.delete()
        db.session.commit()
        return jsonify({"message": "Data cleared"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/delete_tds_data", methods=["POST"])
def del_tds_data():
    try:
        TDSData.query.delete()
        db.session.commit()
        return jsonify({"message": "Data cleared"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/delete_ph_data", methods=["POST"])
def del_ph_data():
    try:
        PHData.query.delete()
        db.session.commit()
        return jsonify({"message": "Data cleared"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/get_email_config", methods=["GET"])
def get_email_config():
    try:
        if not os.path.exists("email_config.json"):
            return jsonify({"sender_email": "", "receiver_email": "", "recipient_email": "", "has_password": False}), 200
        with open("email_config.json", "r") as f: config = json.load(f)
        return jsonify({"sender_email": config.get("sender_email", ""), "receiver_email": config.get("receiver_email", ""), "recipient_email": config.get("recipient_email", config.get("receiver_email", "")), "has_password": bool(config.get("sender_password", ""))}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/update_email_config", methods=["POST"])
def update_email_config():
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400
        rec = data.get("recipient_email") or data.get("receiver_email") or ""
        new_config = {"smtp_server": "smtp.gmail.com", "smtp_port": 587, "sender_email": data.get("sender_email", ""), "receiver_email": rec, "recipient_email": rec, "sender_password": data.get("sender_password", "")}
        if os.path.exists("email_config.json"):
            with open("email_config.json", "r") as f: old_config = json.load(f)
            new_config["smtp_server"] = old_config.get("smtp_server", "smtp.gmail.com")
            new_config["smtp_port"] = old_config.get("smtp_port", 587)
            if not new_config["sender_password"]:
                new_config["sender_password"] = old_config.get("sender_password", "")
        with open("email_config.json", "w") as f: json.dump(new_config, f, indent=4)
        sensor_monitor.load_config()
        return jsonify({"message": "Configuration saved successfully"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/get_system_config", methods=["GET"])
def get_system_config():
    try:
        config_path = "system_config.json"
        if not os.path.exists(config_path):
            return jsonify({"manual_location": None}), 200
        with open(config_path, "r") as f: config = json.load(f)
        return jsonify(config), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/update_system_config", methods=["POST"])
def update_system_config():
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400
        config_path = "system_config.json"
        config = {}
        if os.path.exists(config_path):
            with open(config_path, "r") as f: config = json.load(f)
        
        config.update(data)
        dosing.save_system_config(config)
        return jsonify({"message": "System configuration updated"}), 200
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/api/dosing_config", methods=["GET", "POST"])
def dosing_config():
    try:
        config_path = "system_config.json"
        config = {}
        if os.path.exists(config_path):
            with open(config_path, "r") as f:
                config = json.load(f)
                
        keys = [
            "reservoir_volume_l", "pump_flow_rate_ml_per_sec", "pump_flow_rate_ml_per_min", "max_dose_time_sec",
            "cooldown_minutes", "nutrient_gap_seconds", "dry_run_mode", "min_dose_time_sec",
            "nutrient_ml_per_l_per_ec", "ph_up_ml_per_l_per_ph", "ph_down_ml_per_l_per_ph",
            "nutrient_a_volume_ml", "nutrient_b_volume_ml", "ph_up_volume_ml", "ph_down_volume_ml",
            "nutrient_a_capacity_ml", "nutrient_b_capacity_ml", "ph_up_capacity_ml", "ph_down_capacity_ml"
        ]
        
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            if not isinstance(data, dict):
                return jsonify({"error": "Invalid JSON payload"}), 400
            for k in keys:
                if k in data:
                    if k in ("nutrient_ml_per_l_per_ec", "ph_up_ml_per_l_per_ph", "ph_down_ml_per_l_per_ph"):
                        if data[k] not in (None, ""):
                            try:
                                val_f = float(data[k])
                                if val_f > 0:
                                    config[k] = val_f
                            except (ValueError, TypeError):
                                pass
                    else:
                        config[k] = data[k]
            
            f_val = None
            if "pump_flow_rate_ml_per_sec" in data and data["pump_flow_rate_ml_per_sec"] not in (None, ""):
                try:
                    f_val = float(data["pump_flow_rate_ml_per_sec"])
                except (ValueError, TypeError):
                    pass
            elif "pump_flow_rate_ml_per_min" in data and data["pump_flow_rate_ml_per_min"] not in (None, ""):
                try:
                    f_val = float(data["pump_flow_rate_ml_per_min"]) / 60.0
                except (ValueError, TypeError):
                    pass
                    
            if f_val is not None and f_val > 0:
                config["pump_flow_rate_ml_per_sec"] = f_val
                config["pump_flow_rate_ml_per_min"] = round(f_val * 60.0, 2)
                if "pumps" in config and isinstance(config["pumps"], dict):
                    for pid in config["pumps"]:
                        if isinstance(config["pumps"][pid], dict):
                            config["pumps"][pid]["flow_rate_ml_per_sec"] = f_val
                            
            dosing.save_system_config(config)

                
            tank_map = {
                1: {"volume": "nutrient_a_volume_ml", "capacity": "nutrient_a_capacity_ml"},
                2: {"volume": "nutrient_b_volume_ml", "capacity": "nutrient_b_capacity_ml"},
                3: {"volume": "ph_up_volume_ml", "capacity": "ph_up_capacity_ml"},
                4: {"volume": "ph_down_volume_ml", "capacity": "ph_down_capacity_ml"}
            }
            for t_id, fields in tank_map.items():
                tank = SolutionTanks.query.filter_by(tank_id=t_id).first()
                if not tank:
                    tank = SolutionTanks(tank_id=t_id, name=f"Tank {t_id}", capacity_ml=5000.0, current_volume_ml=5000.0)
                    db.session.add(tank)
                    
                v_key = fields["volume"]
                c_key = fields["capacity"]
                if c_key in data and data[c_key] not in (None, ""):
                    tank.capacity_ml = float(data[c_key])
                if v_key in data and data[v_key] not in (None, ""):
                    vol_val = float(data[v_key])
                    tank.current_volume_ml = vol_val
                    if tank.current_volume_ml > 0:
                        tank.last_alert_sent = 0.0
                        tank.consecutive_blocked_attempts = 0
                        tank.next_allowed_alert_time = 0.0
                    if c_key not in data and (not tank.capacity_ml or tank.capacity_ml < vol_val):
                        tank.capacity_ml = vol_val
            db.session.commit()
            
            try:
                import db_cache
                for t in SolutionTanks.query.all():
                    db_cache.update_solution_tank(
                        tank_id=t.tank_id,
                        name=t.name,
                        capacity_ml=t.capacity_ml,
                        current_volume_ml=t.current_volume_ml,
                        last_alert_sent=t.last_alert_sent,
                        consecutive_blocked_attempts=t.consecutive_blocked_attempts,
                        next_allowed_alert_time=t.next_allowed_alert_time
                    )
            except Exception:
                pass
            
            return jsonify({"message": "Dosing configuration updated"}), 200
            
        tanks = {t.tank_id: t for t in SolutionTanks.query.all()}
        def get_tank_info(t_id):
            t = tanks.get(t_id)
            return (t.capacity_ml if t else 5000.0, t.current_volume_ml if t else 5000.0)
            
        nut_a_cap, nut_a_vol = get_tank_info(1)
        nut_b_cap, nut_b_vol = get_tank_info(2)
        ph_u_cap, ph_u_vol = get_tank_info(3)
        ph_d_cap, ph_d_vol = get_tank_info(4)

        flow_rate_val = config.get("pump_flow_rate_ml_per_sec")
        if flow_rate_val is None and "pumps" in config and isinstance(config["pumps"], dict) and "1" in config["pumps"]:
            flow_rate_val = config["pumps"]["1"].get("flow_rate_ml_per_sec", 1.0)
        elif flow_rate_val is None:
            flow_rate_val = 1.0
            
        return jsonify({
            "reservoir_volume_l": config.get("reservoir_volume_l", 50.0),
            "pump_flow_rate_ml_per_sec": flow_rate_val,
            "pump_flow_rate_ml_per_min": round(flow_rate_val * 60.0, 2),
            "max_dose_time_sec": config.get("max_dose_time_sec", 30.0),
            "cooldown_minutes": config.get("cooldown_minutes", 15),
            "nutrient_gap_seconds": config.get("nutrient_gap_seconds", 10),
            "dry_run_mode": config.get("dry_run_mode", False),
            "min_dose_time_sec": config.get("min_dose_time_sec", 2.0),
            "nutrient_ml_per_l_per_ec": config.get("nutrient_ml_per_l_per_ec", 2.0),
            "ph_up_ml_per_l_per_ph": config.get("ph_up_ml_per_l_per_ph", 0.5),
            "ph_down_ml_per_l_per_ph": config.get("ph_down_ml_per_l_per_ph", 0.5),
            "nutrient_a_capacity_ml": nut_a_cap,
            "nutrient_a_volume_ml": nut_a_vol,
            "nutrient_b_capacity_ml": nut_b_cap,
            "nutrient_b_volume_ml": nut_b_vol,
            "ph_up_capacity_ml": ph_u_cap,
            "ph_up_volume_ml": ph_u_vol,
            "ph_down_capacity_ml": ph_d_cap,
            "ph_down_volume_ml": ph_d_vol
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- PRESET MANAGEMENT ENDPOINTS ---

def parse_and_build_stages_json(data):
    """
    Parses incoming request payload for preset CRUD operations,
    normalizes stage dictionaries, calculates cumulative start_day,
    and returns a serialized JSON string.
    """
    if not isinstance(data, dict):
        data = {}

    # Extract stages dictionary (support data["stages"] or root payload keys)
    stages_input = data.get("stages") if isinstance(data.get("stages"), dict) else data

    # Determine phase keys (Canonical 3-Phase vs Legacy Fallback vs Maturity)
    has_flowering = "Flowering" in stages_input
    has_maturity = "Maturity" in stages_input
    has_seedling = "Seedling" in stages_input
    has_harvesting = "Harvesting" in stages_input

    if has_flowering and not has_seedling:
        phase_keys = ["Vegetative", "Flowering", "Maturity"]
    elif has_maturity and not has_harvesting:
        phase_keys = ["Seedling", "Vegetative", "Maturity"]
    else:
        phase_keys = ["Seedling", "Vegetative", "Harvesting"]

    default_durations = {
        "Seedling": 10,
        "Vegetative": 25,
        "Harvesting": 20,
        "Germination": 7,
        "Flowering": 30,
        "Maturity": 20
    }

    parsed_stages = {}
    current_start_day = 0

    for key in phase_keys:
        stage_data = stages_input.get(key, {})
        if not isinstance(stage_data, dict):
            stage_data = {}

        formatted_stage = dict(stage_data)

        # Retrieve or compute duration_days
        duration_days = formatted_stage.get("duration_days")
        if duration_days is None:
            parsed_dur = default_durations.get(key, 14)
        else:
            try:
                parsed_dur = int(duration_days)
            except (ValueError, TypeError):
                parsed_dur = default_durations.get(key, 14)
        if parsed_dur <= 0:
            raise ValueError(f"duration_days for '{key}' must be a positive integer.")

        formatted_stage["duration_days"] = parsed_dur
        formatted_stage["start_day"] = current_start_day

        current_start_day += parsed_dur
        parsed_stages[key] = formatted_stage

    # Include any custom/extra stage keys provided in payload
    reserved_keys = {"name", "image_url", "image", "id", "stages"}
    for key, stage_data in stages_input.items():
        if key not in parsed_stages and isinstance(stage_data, dict) and key not in reserved_keys:
            formatted_stage = dict(stage_data)
            raw_dur = formatted_stage.get("duration_days", 14)
            if raw_dur is None:
                duration = 14
            else:
                try:
                    duration = int(raw_dur)
                except (ValueError, TypeError):
                    duration = 14
            if duration <= 0:
                raise ValueError(f"duration_days for '{key}' must be a positive integer.")
            formatted_stage["duration_days"] = duration
            formatted_stage["start_day"] = current_start_day
            current_start_day += duration
            parsed_stages[key] = formatted_stage

    return json.dumps(parsed_stages)

@app.route('/api/presets', methods=['GET', 'POST'])
def manage_presets():
    if request.method == 'GET':
        presets = PlantPreset.query.filter_by(is_hidden=False).all()
        return jsonify([p.to_json() for p in presets])
        
    elif request.method == 'POST':
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload."}), 400
        name = str(data.get('name') or '').strip()
        if not name:
            return jsonify({"error": "Preset name is required and cannot be empty."}), 400

        raw_image = data.get('image_url') if data.get('image_url') is not None else data.get('image')
        image_url = str(raw_image).strip() if raw_image is not None else ''
        if not image_url:
            image_url = '/images/logo.jpg'
            
        try:
            stages_json = parse_and_build_stages_json(data)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
            
        new_preset = PlantPreset(
            name=name,
            image_url=image_url,
            stages_json=stages_json,
            is_continuous_harvest=bool(data.get('is_continuous_harvest', False))
        )
        db.session.add(new_preset)
        db.session.commit()
        db.session.add(PresetAuditLog(preset_name=new_preset.name, action="Created"))
        db.session.commit()
        return jsonify({"message": "Preset added successfully"}), 201

@app.route('/api/presets/<preset_id>', methods=['PUT', 'DELETE'])
def manage_preset(preset_id):
    try:
        preset_id = int(preset_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid preset ID format."}), 404
    preset = db.session.get(PlantPreset, preset_id)
    if not preset:
        abort(404)
    
    if request.method == 'PUT':
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload."}), 400
        if 'name' in data:
            new_name = str(data.get('name') or '').strip()
            if not new_name:
                return jsonify({"error": "Preset name cannot be empty."}), 400
            preset.name = new_name
        raw_image = data.get('image_url') if 'image_url' in data else data.get('image')
        if raw_image is not None and str(raw_image).strip():
            preset.image_url = str(raw_image).strip()
        try:
            preset.stages_json = parse_and_build_stages_json(data)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        if 'is_continuous_harvest' in data:
            preset.is_continuous_harvest = bool(data.get('is_continuous_harvest'))
        db.session.commit()
        db.session.add(PresetAuditLog(preset_name=preset.name, action="Updated"))
        db.session.commit()
        return jsonify({"message": "Preset updated"}), 200
        
    elif request.method == 'DELETE':
        # Check if preset is active
        status = PlantStageStatus.query.first()
        if status and status.plant_name == preset.name:
            return jsonify({"error": "Cannot delete a preset that is currently active"}), 400

        name = preset.name
        action_log = "Deleted"
        if preset.is_builtin:
            preset.is_hidden = True
            action_log = "Hidden"
        else:
            db.session.delete(preset)
            
        db.session.commit()
        db.session.add(PresetAuditLog(preset_name=name, action=action_log))
        db.session.commit()
        return jsonify({"message": f"Preset {action_log.lower()}"}), 200

@app.route('/api/preset_logs', methods=['GET'])
def get_preset_logs():
    logs = PresetAuditLog.query.order_by(PresetAuditLog.timestamp.desc()).limit(50).all()
    return jsonify([log.to_json() for log in logs])

@app.route('/update_grow_cycle_progress', methods=['POST'])
@app.route('/update-grow-cycle-progress', methods=['POST'])
def update_grow_cycle_progress():
    s = PlantStageStatus.query.first()
    if not s or not s.plant_name:
        return jsonify({"error": "No active growth cycle found."}), 400

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload."}), 400

    day_val = data.get("day")
    if day_val is None:
        day_val = data.get("current_day")
    if day_val is None:
        day_val = data.get("days_since_planting")

    if day_val is None:
        return jsonify({"error": "Day parameter is required."}), 400

    try:
        target_day = int(day_val)
        if target_day < 0:
            return jsonify({"error": "Day must be a non-negative integer."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Day must be a valid non-negative integer."}), 400

    target_stage = data.get("plant_stage") or data.get("phase") or data.get("stage")

    s.cycle_start_date = datetime.utcnow() - timedelta(days=target_day)
    db.session.commit()

    if target_stage and str(target_stage).strip():
        s.plant_stage = str(target_stage).strip()
        db.session.commit()
    else:
        cycle_info = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)
        if cycle_info and cycle_info.get("scheduled_phase") and cycle_info.get("scheduled_phase") not in ["None", "Unknown", "Error"]:
            s.plant_stage = cycle_info["scheduled_phase"]
            db.session.commit()

    cycle_details = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)
    socketio.emit('grow_cycle_update', cycle_details)
    
    try:
        app_obj = current_app._get_current_object()
        def _run_ml_bg():
            try:
                with app_obj.app_context():
                    from camera_ml import detect_plant_stage
                    detect_plant_stage()
            except Exception as ml_err:
                print(f"Error in background ML analysis: {ml_err}")
        threading.Thread(target=_run_ml_bg, daemon=True).start()
    except Exception as e:
        print(f"Error triggering ML analysis: {e}")

    return jsonify({
        "status": "success",
        "message": "Grow cycle progress updated successfully",
        "current_day": target_day,
        "plant_stage": s.plant_stage,
        "cycle_start_date": s.cycle_start_date.isoformat() if s.cycle_start_date else None,
        "cycle": cycle_details
    }), 200

@app.route('/api/cycle/new', methods=['POST'])
def start_new_cycle():
    csv_path = None
    json_path = None
    try:
        email_cfg = sensor_monitor.email_config or sensor_monitor.load_email_config()
        recipient_email = (email_cfg.get("recipient_email") or email_cfg.get("receiver_email") or "").strip()
        if not recipient_email:
            return jsonify({"error": "No recipient_email configured in email_config.json"}), 400

        csv_path, json_path = generate_cycle_reports()
            
        try:
            attachments_dict = {}
            for path in [csv_path, json_path]:
                if path and os.path.exists(path):
                    with open(path, "rb") as f:
                        attachments_dict[os.path.basename(path)] = f.read()

            success, msg = sensor_monitor.send_report(
                "Cycle Reports",
                "Please find the attached cycle reports.",
                attachments=attachments_dict
            )
            if not success:
                raise Exception(msg)
        except Exception as e:
            print(f"Failed to send email: {e}")
            return jsonify({"error": f"Email sending failed: {str(e)}"}), 500
            
        # Email succeeded, archive data
        PHData.query.filter_by(archived=False).update({"archived": True})
        TDSData.query.filter_by(archived=False).update({"archived": True})
        TemperatureHumidityData.query.filter_by(archived=False).update({"archived": True})
        
        status = PlantStageStatus.query.first()
        if status:
            status.cycle_start_date = datetime.utcnow()
            preset = PlantPreset.query.filter_by(name=status.plant_name, is_hidden=False).first()
            if preset:
                stages = json.loads(preset.stages_json)
                sorted_stages = sorted(stages.items(), key=lambda x: x[1].get('start_day', 0))
                if sorted_stages:
                    status.plant_stage = sorted_stages[0][0]
                    
        db.session.commit()
        return jsonify({"message": "Cycle reports sent and data archived successfully."}), 200
        
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        for temp_path in (csv_path, json_path):
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass


# --- SPA SERVING FALLBACK ROUTE ---
@app.route('/', defaults={'path': ''}, methods=["GET"])
@app.route('/<path:path>', methods=["GET"])
def serve_spa(path):
    if request.method != "GET" or path.startswith("api/") or path.startswith("get_") or path.startswith("pump/") or path.startswith("sensor/") or path.startswith("update_") or path.startswith("set_"):
        abort(404)
    full_path = os.path.join(app.static_folder, path)
    if path != "" and os.path.exists(full_path) and os.path.isfile(full_path):
        return send_from_directory(app.static_folder, path)
    index_path = os.path.join(app.static_folder, 'index.html')
    if os.path.exists(index_path):
        return send_file(index_path)
    return jsonify({"message": "HydroAgrix API Server Operational"}), 200


@app.route('/api/grow_cycle/change_phase', methods=['POST'])
def change_grow_cycle_phase():
    s = PlantStageStatus.query.first()
    if not s or not s.plant_name:
        return jsonify({"error": "No active growth cycle found."}), 400

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload."}), 400
    direction = data.get("direction") # "next" or "prev"
    target_phase = data.get("phase")

    preset = PlantPreset.query.filter_by(name=s.plant_name, is_hidden=False).first()
    if not preset:
        return jsonify({"error": f"Plant preset '{s.plant_name}' not found."}), 404

    try:
        stages = json.loads(preset.stages_json)
    except Exception:
        return jsonify({"error": "Failed to parse preset stages."}), 500

    sorted_stages = sorted(stages.items(), key=lambda x: x[1].get('start_day', 0))
    stage_names = [st[0] for st in sorted_stages]

    if not stage_names:
        return jsonify({"error": "Preset has no defined stages."}), 400

    current_stage = s.plant_stage or stage_names[0]
    try:
        curr_idx = stage_names.index(current_stage)
    except ValueError:
        curr_idx = 0

    if target_phase:
        if target_phase in stage_names:
            new_idx = stage_names.index(target_phase)
        else:
            return jsonify({"error": f"Stage '{target_phase}' not valid for preset."}), 400
    elif direction == "next":
        new_idx = min(curr_idx + 1, len(stage_names) - 1)
    elif direction == "prev":
        new_idx = max(curr_idx - 1, 0)
    else:
        return jsonify({"error": "Invalid direction or target phase specified."}), 400

    new_stage = stage_names[new_idx]
    new_stage_info = stages[new_stage]
    target_start_day = int(new_stage_info.get('start_day', 0))

    s.plant_stage = new_stage
    s.cycle_start_date = datetime.utcnow() - timedelta(days=max(0, target_start_day))
    db.session.commit()

    log_event(
        "GROW_CYCLE_PHASE_CHANGED", "INFO",
        f"Growth cycle phase manually changed from '{current_stage}' to '{new_stage}' for plant '{s.plant_name}'."
    )

    details = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)
    socketio.emit('grow_cycle_update', details)
    
    try:
        app_obj = current_app._get_current_object()
        def _run_ml_bg():
            try:
                with app_obj.app_context():
                    from camera_ml import detect_plant_stage
                    detect_plant_stage()
            except Exception as ml_err:
                print(f"Error in background ML analysis: {ml_err}")
        threading.Thread(target=_run_ml_bg, daemon=True).start()
    except Exception as e:
        print(f"Error triggering ML analysis: {e}")

    return jsonify({
        "message": f"Phase successfully updated to '{new_stage}'",
        "details": details
    }), 200


# --- SYSTEM HEALTH & CIRCULATION TELEMETRY ENDPOINTS ---

@app.route("/api/system_health", methods=["GET"])
def get_system_health():
    """
    Comprehensive health-check endpoint for system status, database WAL state,
    hardware abstraction layer status, and live telemetry metrics.
    """
    try:
        db_healthy = True
        db_journal_mode = "unknown"
        try:
            from sqlalchemy import text
            res = db.session.execute(text("PRAGMA journal_mode;")).fetchone()
            if res:
                db_journal_mode = res[0]
        except Exception as e:
            db_healthy = False
            db_journal_mode = f"error: {e}"

        hal_status = {
            "is_hardware_available": bool(getattr(hal, "HARDWARE_AVAILABLE", getattr(hal, "is_hardware_available", False))),
            "pump_status": getattr(hal, "pump_status", {}),
        }

        circulation_status = circulation_tracker.get_metrics()

        latest_ph = live_ph_data[-1] if live_ph_data else None
        latest_tds = live_tds_data[-1] if live_tds_data else None
        latest_th = live_th_data[-1] if live_th_data else None

        overall_status = "OK" if db_healthy else "DEGRADED"

        return jsonify({
            "status": overall_status,
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "database": {
                "healthy": db_healthy,
                "journal_mode": db_journal_mode
            },
            "hardware": hal_status,
            "circulation_tracker": circulation_status,
            "telemetry": {
                "has_ph_data": latest_ph is not None,
                "has_tds_data": latest_tds is not None,
                "has_th_data": latest_th is not None,
                "last_ph_reading": latest_ph.get("value") if latest_ph else None,
                "last_ec_reading": latest_tds.get("effective_value", latest_tds.get("value")) if latest_tds else None,
            }
        }), 200
    except Exception as e:
        return jsonify({
            "status": "ERROR",
            "error": str(e)
        }), 500


@app.route("/api/circulation_status", methods=["GET"])
def get_circulation_status():
    """
    Returns detailed metrics regarding flood-and-drain circulation, plateau EC,
    settle delay counter, and fresh RO water auto-detection.
    """
    try:
        metrics = circulation_tracker.get_metrics()
        return jsonify({
            "success": True,
            "metrics": metrics
        }), 200
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

@app.route("/api/insights/active", methods=["GET"])
def get_active_insights():
    """Returns all unread proactive insights for the dashboard widget."""
    try:
        from models import ProactiveInsight
        insights = ProactiveInsight.query.filter_by(is_read=False).order_by(ProactiveInsight.id.desc()).all()
        return jsonify([i.to_json() for i in insights]), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/insights/<int:insight_id>/dismiss", methods=["POST"])
def dismiss_insight(insight_id):
    """Marks a specific proactive insight as read so it disappears from the dashboard."""
    try:
        from models import ProactiveInsight
        insight = db.session.get(ProactiveInsight, insight_id)
        if not insight:
            return jsonify({"error": "Insight not found"}), 404
        insight.is_read = True
        db.session.commit()
        return jsonify({"message": "Insight dismissed"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/insights/<int:insight_id>/apply_action", methods=["POST"])
def apply_insight_action(insight_id):
    """Executes a 1-click actionable recommendation from a ProactiveInsight with full validation and audit logging."""
    try:
        from models import ProactiveInsight, EcTrial
        insight = db.session.get(ProactiveInsight, insight_id)
        if not insight:
            return jsonify({"error": "Insight not found"}), 404
        if insight.is_read:
            return jsonify({"error": "Insight action was already applied or dismissed."}), 409

        payload = {}
        if insight.action_payload:
            try:
                payload = json.loads(insight.action_payload) or {}
            except Exception:
                payload = {}
        req_body = request.get_json(silent=True) or {}
        action_type = insight.action_type

        if action_type == "RESET_FAULT":
            raw_pid = payload.get("pump_id")
            if raw_pid not in (1, 2, 3, 4, "1", "2", "3", "4", "ec"):
                return jsonify({"error": f"Invalid pump_id '{raw_pid}' for fault reset."}), 400
            dosing.reset_hw_fault(raw_pid)
            insight.is_read = True
            insight.resolved_at = datetime.utcnow()
            db.session.commit()
            log_event(
                "INSIGHT_ACTION_APPLIED", "INFO",
                f"Reset hardware fault for Pump {raw_pid} via insight #{insight.id}.",
                {"insight_id": insight.id, "action_type": action_type, "pump_id": raw_pid, "evidence": payload.get("evidence")},
            )
            return jsonify({"message": f"Fault reset for Pump {raw_pid}.", "action_type": action_type}), 200

        if action_type in ("SUGGEST_EC_TRIAL", "EVALUATE_EC_TRIAL"):
            status = PlantStageStatus.query.first()
            if status and status.state:
                return jsonify({"error": "Switch to Manual mode to apply manual EC trial adjustments."}), 409
            tds_row = SensorLimits.query.filter_by(sensor_type="tds").first()
            if not tds_row:
                return jsonify({"error": "EC sensor limits not configured."}), 404

            decision = req_body.get("decision") or payload.get("recommendation") or "apply"
            if decision not in ("apply", "keep", "increase", "decrease"):
                return jsonify({"error": f"Unsupported decision '{decision}'."}), 400

            now_utc = datetime.utcnow()
            if decision == "keep":
                linked_trial_id = payload.get("trial_id")
                if linked_trial_id:
                    try:
                        lt = db.session.get(EcTrial, int(linked_trial_id))
                    except (TypeError, ValueError):
                        lt = None
                    if lt:
                        lt.outcome = "keep"
                        lt.outcome_note = f"{lt.outcome_note or ''} (Confirmed kept by user)".strip()
                insight.is_read = True
                insight.resolved_at = now_utc
                db.session.commit()
                log_event(
                    "EC_TRIAL_KEPT", "INFO",
                    f"User kept EC limits at {tds_row.min_value:.2f}-{tds_row.max_value:.2f} mS/cm.",
                    {"insight_id": insight.id, "trial_id": linked_trial_id, "min_ec": tds_row.min_value, "max_ec": tds_row.max_value, "evidence": payload.get("evidence")},
                )
                return jsonify({"message": f"Kept EC limits at {tds_row.min_value:.2f}–{tds_row.max_value:.2f} mS/cm."}), 200

            base_min = float(tds_row.min_value)
            base_max = float(tds_row.max_value)
            # Compute delta relative to live SensorLimits so concurrent manual edits are respected safely
            raw_delta_hint = float(payload.get("delta_ec", 0.1) or 0.1)
            raw_step = abs(raw_delta_hint)
            step = max(0.05, min(raw_step, 0.5))
            if decision == "decrease" or (decision == "apply" and raw_delta_hint < 0):
                delta_ec = -step
            else:
                delta_ec = step

            new_min = round(max(0.2, min(3.4, base_min + delta_ec)), 2)
            new_max = round(max(new_min + 0.1, min(3.5, base_max + delta_ec)), 2)
            applied_delta = round(new_min - base_min, 2)

            if not (0.0 <= new_min < new_max <= 10.0):
                return jsonify({"error": "Suggested EC bounds are out of safe range (0–10 mS/cm)."}), 400
            if abs(applied_delta) < 1e-6:
                return jsonify({"error": f"EC target is already at the safe boundary ({new_min:.2f}–{new_max:.2f} mS/cm)."}), 409

            # Capture live baseline EC/pH snapshot for post-trial evaluation proof
            import math as _math
            recent_ec_row = TDSData.query.filter_by(archived=False).order_by(TDSData.date.desc()).first()
            recent_ph_row = PHData.query.filter_by(archived=False).order_by(PHData.timestamp.desc()).first()
            _raw_ec = float(recent_ec_row.tds_value) if recent_ec_row and recent_ec_row.tds_value is not None else None
            _raw_ph = float(recent_ph_row.ph_value) if recent_ph_row and recent_ph_row.ph_value is not None else None
            baseline_ec = _raw_ec if (_raw_ec is not None and _math.isfinite(_raw_ec) and 0.0 < _raw_ec <= 10.0) else None
            baseline_ph = _raw_ph if (_raw_ph is not None and _math.isfinite(_raw_ph) and 0.01 <= _raw_ph <= 14.0) else None

            trial_hours = max(1, min(168, int(payload.get("trial_hours", 24) or 24)))
            tds_row.min_value = new_min
            tds_row.max_value = new_max
            tds_row.updated_at = now_utc

            for old_t in EcTrial.query.filter_by(mode="manual", status="active").all():
                old_t.status = "cancelled"
                old_t.outcome_note = "Superseded by newer manual EC trial."
            evidence_snapshot = {
                "source_insight_id": insight.id,
                "decision": decision,
                "baseline_ec": baseline_ec,
                "baseline_ph": baseline_ph,
                "insight_evidence": payload.get("evidence"),
            }
            new_trial = EcTrial(
                mode="manual",
                status="active",
                base_min_ec=base_min,
                base_max_ec=base_max,
                trial_min_ec=new_min,
                trial_max_ec=new_max,
                delta_ec=applied_delta,
                trial_hours=trial_hours,
                baseline_ec=baseline_ec,
                baseline_ph=baseline_ph,
                evidence_json=json.dumps(evidence_snapshot),
                started_at=now_utc,
                ends_at=now_utc + timedelta(hours=trial_hours),
            )
            db.session.add(new_trial)
            insight.is_read = True
            insight.resolved_at = now_utc
            db.session.commit()
            try:
                import db_cache
                db_cache.init_cache(app, db, force=True)
            except Exception:
                pass
            log_event(
                "EC_TRIAL_STARTED", "INFO",
                f"Manual EC trial started: {new_min:.2f}-{new_max:.2f} mS/cm ({applied_delta:+.2f} EC) for {trial_hours}h.",
                {"trial_id": new_trial.id, "mode": "manual", "base_min": base_min, "base_max": base_max, "trial_min": new_min, "trial_max": new_max, "delta_ec": applied_delta, "trial_hours": trial_hours, "baseline_ec": baseline_ec, "baseline_ph": baseline_ph, "evidence": payload.get("evidence")},
            )
            return jsonify({
                "message": f"Applied {trial_hours}h EC trial: {new_min:.2f}–{new_max:.2f} mS/cm.",
                "trial": new_trial.to_json(),
                "limits": {"min": new_min, "max": new_max},
            }), 200

        return jsonify({"error": f"No executable action for type '{action_type}'."}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@app.route("/api/ec_trials", methods=["GET"])
def get_ec_trials():
    """Return active and recent EC hit-and-trial experiments."""
    try:
        from models import EcTrial
        trials = EcTrial.query.order_by(EcTrial.id.desc()).limit(10).all()
        active = next((t.to_json() for t in trials if t.status == "active"), None)
        return jsonify({"active_trial": active, "trials": [t.to_json() for t in trials]}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
