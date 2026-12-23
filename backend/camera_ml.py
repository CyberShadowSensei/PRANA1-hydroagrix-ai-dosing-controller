"""Computer Vision & Crop Stage Classifier
Integrates V4L2 USB camera captures, HSV canopy segmentation, and YOLO stage analysis.
"""
import os
import json
import cv2
import time
import base64
import threading
import glob
import numpy as np
from datetime import datetime
from config import app, db, socketio
from models import PhotoRecord, PlantStageStatus

PHOTO_DIRECTORY = "captured_photos"
os.makedirs(PHOTO_DIRECTORY, exist_ok=True)
MODEL_PATH = 'stage_detect.pt'
VISION_STATE_PATH = "vision_state.json"
SYSTEM_CONFIG_PATH = "system_config.json"
DARK_FRAME_THRESHOLD = 15.0

UNIVERSAL_VISION_CLASSES = ["flower", "fruit", "chlorosis", "tip_burn", "wilting"]
_GENERIC_YOLO_LABELS = {"plant", "plants", "crop", "crops", "leaf", "leaves", "healthy_foliage", "healthy_leaf", "weed", "object", "0"}
_FLOWER_LABELS = {"flower", "flowers", "bud", "bloom", "flowering"}
_FRUIT_LABELS = {"fruit", "fruits", "pod", "chilli", "pepper", "tomato", "berry", "harvesting"}
_STRESS_LABELS = {"chlorosis", "tip_burn", "tipburn", "wilting", "wilt", "necrosis", "yellow_leaf", "disease", "stressed_leaf"}

plant_monitor_running = False
plant_monitor_lock = threading.Lock()
daily_photo_running = False
daily_photo_lock = threading.Lock()

try:
    from ultralytics import YOLO
except ImportError:
    print("WARNING: ultralytics is not installed. Run 'pip install ultralytics' for ML inference.")
    YOLO = None

global_camera = None
stream_running = False
latest_frame = None
camera_lock = threading.Lock()
ml_model = None

_vision_state_lock = threading.Lock()
_latest_vision_summary = None
_dataset_manifest_lock = threading.Lock()


def _format_stress_label(label):
    clean = str(label or "").strip().lower()
    if clean in {"tip_burn", "tipburn"}:
        return "Tip Burn"
    if clean in {"wilting", "wilt"}:
        return "Wilting"
    if clean in {"chlorosis", "yellow_leaf"}:
        return "Chlorosis"
    if clean == "necrosis":
        return "Necrosis"
    return clean.replace("_", " ").title()


def _append_dataset_manifest(entry, manifest_path=None):
    """Append a single clean daylight frame record to dataset_manifest.jsonl."""
    target_path = manifest_path or os.path.join(PHOTO_DIRECTORY, "dataset_manifest.jsonl")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
        with _dataset_manifest_lock:
            with open(target_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"DEBUG: Failed to append dataset manifest entry: {e}")


def _collect_dataset_context():
    """Safely collect current crop schedule and cached EC/pH readings for manifest metadata."""
    ctx = {
        "plant_name": None,
        "scheduled_phase": None,
        "cycle_day": None,
        "ec_ms_cm": None,
        "ph_level": None,
    }
    try:
        with app.app_context():
            from grow_cycle_helper import get_active_grow_cycle_details
            cycle = get_active_grow_cycle_details(force_refresh=True)
            if isinstance(cycle, dict) and cycle.get("is_active"):
                ctx["plant_name"] = cycle.get("plant_name")
                ctx["scheduled_phase"] = cycle.get("phase")
                ctx["cycle_day"] = cycle.get("cycle_day")
            if not ctx["plant_name"]:
                status = PlantStageStatus.query.first()
                if status and getattr(status, "plant_name", None):
                    ctx["plant_name"] = status.plant_name
                    ctx["scheduled_phase"] = getattr(status, "plant_stage", None)
    except Exception:
        pass
    try:
        with app.app_context():
            from grow_cycle_helper import get_active_grow_cycle_details
            cycle = get_active_grow_cycle_details(force_refresh=True)
            if isinstance(cycle, dict) and cycle.get("is_active"):
                ctx["plant_name"] = cycle.get("plant_name")
                ctx["scheduled_phase"] = cycle.get("phase")
                ctx["cycle_day"] = cycle.get("cycle_day")
            if not ctx["plant_name"]:
                status = PlantStageStatus.query.first()
                if status and getattr(status, "plant_name", None):
                    ctx["plant_name"] = status.plant_name
                    ctx["scheduled_phase"] = getattr(status, "plant_stage", None)
    except Exception:
        pass
        cycle = get_active_grow_cycle_details()
        if isinstance(cycle, dict) and cycle.get("is_active"):
            ctx["plant_name"] = cycle.get("plant_name")
            ctx["scheduled_phase"] = cycle.get("phase")
            ctx["cycle_day"] = cycle.get("cycle_day")
    except Exception:
        pass
    try:
        import db_cache
        latest_ec = db_cache.get_latest_tds()
        latest_ph = db_cache.get_latest_ph()
        if isinstance(latest_ec, dict):
            ctx["ec_ms_cm"] = latest_ec.get("effective_ec", latest_ec.get("value"))
        if isinstance(latest_ph, dict):
            ctx["ph_level"] = latest_ph.get("value")
    except Exception:
        pass
    return ctx


def _should_rotate_180():
    """Return True when camera_rotate_180 is enabled in system_config.json."""
    try:
        if os.path.exists(SYSTEM_CONFIG_PATH):
            with open(SYSTEM_CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                return bool(cfg.get("camera_rotate_180", False))
    except Exception:
        pass
    return False


def _apply_camera_orientation(frame):
    """Apply optional 180-degree rotation configured for upside-down camera mounts."""
    if frame is None or not _should_rotate_180():
        return frame
    try:
        if hasattr(cv2, "rotate") and hasattr(cv2, "ROTATE_180"):
            return cv2.rotate(frame, cv2.ROTATE_180)
    except Exception:
        pass
    try:
        if isinstance(frame, np.ndarray) and frame.ndim >= 2:
            return frame[::-1, ::-1].copy()
    except Exception:
        pass
    return frame


def get_ml_model():
    global ml_model
    if ml_model is None and YOLO is not None and os.path.exists(MODEL_PATH):
        try:
            print(f"DEBUG: Loading YOLO model from {MODEL_PATH}...")
            ml_model = YOLO(MODEL_PATH)
        except Exception as e:
            print(f"DEBUG: Failed to load YOLO model: {e}")
    return ml_model


def is_frame_dark(frame, threshold=DARK_FRAME_THRESHOLD):
    """Return True if an in-memory BGR/grayscale frame has mean brightness below threshold."""
    try:
        if frame is None:
            return True
        if isinstance(frame, np.ndarray) and frame.ndim == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        else:
            gray = frame
        avg_brightness = float(np.mean(gray))
        return avg_brightness < float(threshold)
    except Exception as e:
        print(f"DEBUG BRIGHTNESS: Failed to evaluate frame brightness: {e}")
        return True


def is_image_dark(image_path, threshold=DARK_FRAME_THRESHOLD):
    """Return True if an image file (or ndarray) has mean grayscale brightness below threshold."""
    if isinstance(image_path, np.ndarray):
        return is_frame_dark(image_path, threshold=threshold)
    try:
        if not image_path or not os.path.exists(image_path):
            return True
        img = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)
        if img is None:
            return True
        avg_brightness = float(np.mean(img))
        print(f"DEBUG BRIGHTNESS: Image {os.path.basename(image_path)} average brightness = {avg_brightness:.2f} (Threshold = {threshold})")
        return avg_brightness < float(threshold)
    except Exception as e:
        print(f"DEBUG BRIGHTNESS: Failed to evaluate image brightness: {e}")
        return True


def capture_single_frame():
    """
    Temporarily opens the camera under camera_lock, grabs a single stable frame, and releases it.
    Reuses latest_frame if the live camera stream is already running.
    """
    print("DEBUG: Capturing single frame on demand")
    with camera_lock:
        if stream_running and latest_frame is not None:
            return latest_frame.copy()

        cap = cv2.VideoCapture(0)
        if not cap.isOpened():
            try:
                cap.release()
            except Exception:
                pass
            return None
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            # Flush initial frames to allow USB camera auto-exposure stabilization
            for _ in range(20):
                cap.read()
                time.sleep(0.01)

            # Read stable frame with brightness validation
            best_frame = None
            for _ in range(5):
                ret, frame = cap.read()
                if ret and frame is not None:
                    best_frame = frame
                    if not is_frame_dark(frame, threshold=10.0):
                        return _apply_camera_orientation(frame)
            return _apply_camera_orientation(best_frame)
        except Exception as e:
            print(f"Error in capture_single_frame: {e}")
        finally:
            cap.release()
    return None


def camera_worker():
    global global_camera, latest_frame, stream_running
    print("DEBUG: Starting Robust Camera Worker (SocketIO Task)")
    while True:
        try:
            if not stream_running:
                # If stream is disabled, release camera to save CPU and heat
                if global_camera is not None:
                    print("DEBUG: Releasing USB Camera to save CPU/heat")
                    global_camera.release()
                    global_camera = None
                socketio.sleep(1.0)
                continue

            if global_camera is None or not global_camera.isOpened():
                print("DEBUG: Attempting to Open USB Camera (Hiwonder)")
                global_camera = cv2.VideoCapture(0)
                global_camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                global_camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                if not global_camera.isOpened():
                    print("DEBUG: Camera not found, retrying in 5s...")
                    socketio.sleep(5)
                    continue
                for _ in range(5):
                    global_camera.read()

            ret, frame = global_camera.read()
            if ret:
                frame = _apply_camera_orientation(frame)
                with camera_lock:
                    latest_frame = frame.copy()

                _, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 50])
                b64_frame = base64.b64encode(buffer).decode('utf-8')
                socketio.emit('camera_frame', {'image': b64_frame})
                socketio.sleep(0.05)
            else:
                print("DEBUG: Camera frame read error, releasing camera...")
                if global_camera:
                    global_camera.release()
                global_camera = None
                socketio.sleep(2)
        except Exception as e:
            print(f"Camera Worker Error: {e}")
            socketio.sleep(2)


def get_latest_frame():
    with camera_lock:
        if latest_frame is not None and stream_running:
            return latest_frame.copy()
    return capture_single_frame()


def _load_vision_state_unlocked():
    """Load persisted vision_state.json without acquiring lock (caller holds _vision_state_lock)."""
    if not os.path.exists(VISION_STATE_PATH):
        return None
    try:
        with open(VISION_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception as e:
        print(f"DEBUG: Failed to read {VISION_STATE_PATH}: {e}")
    return None


def _save_vision_state(summary):
    """Persist advisory vision state atomically and update in-memory cache."""
    global _latest_vision_summary
    with _vision_state_lock:
        _latest_vision_summary = dict(summary)
        tmp_path = f"{VISION_STATE_PATH}.tmp"
        try:
            parent_dir = os.path.dirname(os.path.abspath(VISION_STATE_PATH))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, indent=2)
            os.replace(tmp_path, VISION_STATE_PATH)
        except Exception as e:
            print(f"DEBUG: Failed to persist {VISION_STATE_PATH}: {e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass


def get_latest_vision_summary():
    """Return the latest advisory crop vision summary dict, or None if unavailable."""
    global _latest_vision_summary
    with _vision_state_lock:
        if _latest_vision_summary is not None:
            return dict(_latest_vision_summary)
        loaded = _load_vision_state_unlocked()
        if loaded is not None:
            _latest_vision_summary = loaded
            return dict(loaded)
        return None


def invalidate_vision_cache():
    """Clear the in-memory vision summary cache (primarily for tests)."""
    global _latest_vision_summary
    with _vision_state_lock:
        _latest_vision_summary = None

def _analyze_hsv_canopy_and_health(frame, boxes_xyxy=None):
    """Compute green canopy percentage and leaf yellowing/chlorosis ratio using CLAHE-normalized HSV."""
    canopy_pct = 0.0
    yellowing_pct = 0.0
    try:
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        if isinstance(hsv, np.ndarray) and hsv.ndim == 3:
            h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            v_clahe = clahe.apply(v)
            if isinstance(v_clahe, np.ndarray):
                hsv_clahe = np.dstack([h, s, v_clahe])
            else:
                hsv_clahe = hsv
        else:
            hsv_clahe = frame

        green_mask = cv2.inRange(hsv_clahe, np.array([35, 65, 40]), np.array([85, 255, 255]))
        yellow_mask = cv2.inRange(hsv_clahe, np.array([15, 60, 40]), np.array([34, 255, 255]))

        frame_h, frame_w = (frame.shape[0], frame.shape[1]) if hasattr(frame, 'shape') and len(frame.shape) >= 2 else (1, 1)
        total_pixels = max(1, frame_h * frame_w)

        if isinstance(green_mask, np.ndarray):
            green_pixels = int(np.sum(green_mask > 0))
            canopy_pct = min(100.0, max(0.0, (green_pixels / total_pixels) * 100.0))

            if isinstance(yellow_mask, np.ndarray):
                # Prefer checking yellowing inside detected YOLO plant ROIs when available
                roi_applied = False
                if boxes_xyxy and frame_h > 1 and frame_w > 1:
                    roi_mask = np.zeros((frame_h, frame_w), dtype=bool)
                    for box in boxes_xyxy:
                        x1, y1, x2, y2 = [int(round(v)) for v in box[:4]]
                        x1 = max(0, min(frame_w, x1))
                        x2 = max(0, min(frame_w, x2))
                        y1 = max(0, min(frame_h, y1))
                        y2 = max(0, min(frame_h, y2))
                        if x2 > x1 and y2 > y1:
                            roi_mask[y1:y2, x1:x2] = True
                    if np.sum(roi_mask) >= 100:
                        roi_applied = True
                        g_roi = int(np.sum((green_mask > 0) & roi_mask))
                        y_roi = int(np.sum((yellow_mask > 0) & roi_mask))
                        foliage_total = g_roi + y_roi
                        if foliage_total > 0:
                            yellowing_pct = (y_roi / foliage_total) * 100.0

                if not roi_applied:
                    yellow_pixels = int(np.sum(yellow_mask > 0))
                    foliage_total = green_pixels + yellow_pixels
                    if foliage_total > 0:
                        yellowing_pct = (yellow_pixels / foliage_total) * 100.0
    except Exception as hsv_e:
        print(f"DEBUG: HSV canopy/health analysis error: {hsv_e}")

    return round(canopy_pct, 2), round(min(100.0, max(0.0, yellowing_pct)), 2)


def _classify_health_status(plant_count, canopy_pct, yellowing_pct, detected_stresses=None):
    """Map detected stress classes, canopy density, and chlorosis ratio to an actionable plant health status."""
    stresses = [_format_stress_label(s) for s in (detected_stresses or []) if str(s).strip()]
    unique_stresses = sorted(set(stresses))
    if unique_stresses:
        if yellowing_pct >= 25.0 and "Chlorosis" not in unique_stresses:
            unique_stresses.append("Chlorosis")
        return f"Stress: {', '.join(sorted(unique_stresses))}"
    if plant_count == 0 and canopy_pct < 2.0:
        return "No Foliage Detected"
    if yellowing_pct >= 25.0:
        return "Stress / Chlorosis"
    if yellowing_pct >= 12.0:
        return "Mild Stress / Chlorosis"
    if canopy_pct < 8.0:
        return "Sparse / Early"
    return "Healthy"


def _infer_stage_from_vision(raw_labels_confs, canopy_pct, bbox_coverage_pct):
    """
    Map YOLO detections + canopy metrics to a growth stage.
    Uses actual YOLO stage class when model is multi-class; otherwise maps canopy/coverage
    to Seedling / Vegetative / Maturity when YOLO outputs generic 'plant' or no model is loaded.
    """
    non_stress_labels = [
        (lbl, conf)
        for lbl, conf in (raw_labels_confs or [])
        if str(lbl).strip().lower() not in _STRESS_LABELS
    ]
    if non_stress_labels:
        best_label, _ = max(non_stress_labels, key=lambda item: item[1])
        clean_label = str(best_label).strip()
        lower_label = clean_label.lower()
        if lower_label in _FLOWER_LABELS:
            return "Flowering"
        if lower_label in _FRUIT_LABELS:
            return "Maturity"
        if clean_label and lower_label not in _GENERIC_YOLO_LABELS:
            return clean_label

    effective_canopy = max(canopy_pct, bbox_coverage_pct * 0.5)
    if effective_canopy >= 45.0:
        return "Maturity"
    if effective_canopy >= 15.0:
        return "Vegetative"
    return "Seedling"


def _compute_growth_delta(canopy_pct, now_dt):
    """Compare current canopy_pct against previous day's baseline (or last reading) in vision_state.json."""
    with _vision_state_lock:
        prev = _latest_vision_summary if _latest_vision_summary is not None else _load_vision_state_unlocked()

    if not isinstance(prev, dict) or prev.get("canopy_pct") is None:
        return 0.0, canopy_pct, now_dt.strftime("%Y-%m-%d")

    today_str = now_dt.strftime("%Y-%m-%d")
    prev_captured = str(prev.get("captured_at") or "")
    prev_date_str = prev_captured[:10] if len(prev_captured) >= 10 else ""
    baseline_canopy = prev.get("baseline_canopy_pct")
    baseline_date = prev.get("baseline_date") or prev_date_str

    if prev_date_str and prev_date_str != today_str:
        baseline_canopy = float(prev["canopy_pct"])
        baseline_date = prev_date_str
    elif baseline_canopy is None:
        baseline_canopy = float(prev["canopy_pct"])
        baseline_date = today_str

    delta = round(canopy_pct - float(baseline_canopy), 2)
    return delta, float(baseline_canopy), baseline_date


def _draw_vision_annotations(frame, boxes_info, summary):
    """Render clean YOLO bounding boxes and a compact telemetry HUD overlay onto a copy of frame."""
    annotated = frame.copy()
    frame_h, frame_w = annotated.shape[:2]

    for x1, y1, x2, y2, label, conf in boxes_info:
        ix1, iy1 = max(0, int(round(x1))), max(0, int(round(y1)))
        ix2, iy2 = min(frame_w - 1, int(round(x2))), min(frame_h - 1, int(round(y2)))
        cv2.rectangle(annotated, (ix1, iy1), (ix2, iy2), (34, 197, 94), 2)
        tag = f"{label} {conf:.2f}"
        ty = max(18, iy1 - 6)
        cv2.putText(annotated, tag, (ix1, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (34, 197, 94), 1, cv2.LINE_AA)

    # Translucent HUD banner at top-left
    banner_w = min(frame_w - 16, 460)
    banner_h = min(frame_h - 16, 86)
    if banner_w > 40 and banner_h > 40:
        overlay = annotated.copy()
        cv2.rectangle(overlay, (8, 8), (8 + banner_w, 8 + banner_h), (15, 23, 42), -1)
        cv2.addWeighted(overlay, 0.65, annotated, 0.35, 0, annotated)

    delta_val = summary.get("growth_delta_pct", 0.0)
    delta_sign = "+" if delta_val >= 0 else ""
    line1 = f"Stage: {summary['stage']} | Plants: {summary['plant_count']} (conf {summary['avg_confidence']:.2f})"
    line2 = f"Canopy: {summary['canopy_pct']:.1f}% ({delta_sign}{delta_val:.1f}%) | Yellow: {summary['yellowing_pct']:.1f}%"
    line3 = f"Health: {summary['health_status']}"

    cv2.putText(annotated, line1, (16, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (248, 250, 252), 1, cv2.LINE_AA)
    cv2.putText(annotated, line2, (16, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (134, 239, 172), 1, cv2.LINE_AA)
    health_color = (74, 222, 128) if summary['health_status'] == "Healthy" else (56, 189, 248)
    cv2.putText(annotated, line3, (16, 78), cv2.FONT_HERSHEY_SIMPLEX, 0.52, health_color, 1, cv2.LINE_AA)
    return annotated


def detect_plant_stage():
    """
    Capture a frame, gate dark/unlit frames before disk/DB writes, run YOLO + HSV canopy/health
    analysis, persist advisory metrics to vision_state.json, and emit grow_cycle_update.
    Strictly NEVER modifies PlantStageStatus.plant_stage.
    """
    try:
        frame = get_latest_frame()
        if frame is None:
            return None

        if is_frame_dark(frame, threshold=DARK_FRAME_THRESHOLD):
            print("DEBUG: Skipping dark/unlit camera frame before saving or inference.")
            return {
                "status": "skipped_dark",
                "stage": None,
                "annotated_filepath": None,
                "reason": "Frame brightness below threshold"
            }

        now_dt = datetime.utcnow()
        ts_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        os.makedirs(PHOTO_DIRECTORY, exist_ok=True)
        filename = f"plant_stage_{ts_str}.jpg"
        filepath = os.path.join(PHOTO_DIRECTORY, filename)
        cv2.imwrite(filepath, frame)

        with app.app_context():
            db.session.add(PhotoRecord(filename=filename, google_drive_link=filepath))
            db.session.commit()

        plant_count = 0
        avg_confidence = 0.0
        bbox_coverage_pct = 0.0
        raw_labels_confs = []
        boxes_info = []
        boxes_xyxy = []
        source = "hsv"

        model = get_ml_model()
        if model is not None:
            source = "yolo+hsv"
            results = model(frame, verbose=False)
            if results and len(results[0].boxes) > 0:
                boxes = results[0].boxes
                names = getattr(results[0], "names", None) or getattr(model, "names", {}) or {}
                frame_h, frame_w = frame.shape[:2]
                union_mask = np.zeros((frame_h, frame_w), dtype=bool)
                confs = []

                xyxy_list = boxes.xyxy.tolist() if hasattr(boxes.xyxy, "tolist") else list(boxes.xyxy)
                cls_list = boxes.cls.tolist() if hasattr(boxes.cls, "tolist") else list(boxes.cls)
                conf_list = boxes.conf.tolist() if hasattr(boxes.conf, "tolist") else list(boxes.conf)

                for xyxy, cls_val, conf_val in zip(xyxy_list, cls_list, conf_list):
                    cid = int(cls_val)
                    lbl = names.get(cid, str(cid)) if isinstance(names, dict) else (names[cid] if cid < len(names) else str(cid))
                    c_float = float(conf_val)
                    confs.append(c_float)
                    raw_labels_confs.append((lbl, c_float))
                    x1, y1, x2, y2 = [float(v) for v in xyxy[:4]]
                    boxes_info.append((x1, y1, x2, y2, lbl, c_float))
                    boxes_xyxy.append((x1, y1, x2, y2))

                    ix1 = max(0, min(frame_w, int(round(x1))))
                    ix2 = max(0, min(frame_w, int(round(x2))))
                    iy1 = max(0, min(frame_h, int(round(y1))))
                    iy2 = max(0, min(frame_h, int(round(y2))))
                    if ix2 > ix1 and iy2 > iy1:
                        union_mask[iy1:iy2, ix1:ix2] = True

                plant_count = len(boxes_info)
                avg_confidence = round(sum(confs) / len(confs), 3) if confs else 0.0
                total_px = max(1, frame_h * frame_w)
                bbox_coverage_pct = round((float(np.sum(union_mask)) / total_px) * 100.0, 2)
                print(f"DEBUG: ML Engine detected {plant_count} plant(s), top={raw_labels_confs[0][0]} (avg_conf={avg_confidence:.2f})")
            else:
                print("DEBUG: ML Engine detected 0 objects (falling back to HSV canopy metrics).")

        canopy_pct, yellowing_pct = _analyze_hsv_canopy_and_health(frame, boxes_xyxy=boxes_xyxy)
        detected_stresses = [
            str(lbl).strip().lower()
            for lbl, _ in raw_labels_confs
            if str(lbl).strip().lower() in _STRESS_LABELS
        ]
        detected_stage = _infer_stage_from_vision(raw_labels_confs, canopy_pct, bbox_coverage_pct)
        health_status = _classify_health_status(
            plant_count, canopy_pct, yellowing_pct, detected_stresses=detected_stresses
        )
        growth_delta_pct, baseline_canopy, baseline_date = _compute_growth_delta(canopy_pct, now_dt)

        raw_label = max(raw_labels_confs, key=lambda item: item[1])[0] if raw_labels_confs else "hsv"
        delta_sign = "+" if growth_delta_pct >= 0 else ""
        ml_info = (
            f"Vision: {plant_count} plant(s), {canopy_pct:.1f}% canopy ({delta_sign}{growth_delta_pct:.1f}%), "
            f"Health: {health_status}, Est. stage: {detected_stage}"
        )

        summary = {
            "status": "ok",
            "stage": detected_stage,
            "ml_stage": detected_stage,
            "raw_label": str(raw_label),
            "source": source,
            "plant_count": plant_count,
            "avg_confidence": avg_confidence,
            "bbox_coverage_pct": bbox_coverage_pct,
            "canopy_pct": canopy_pct,
            "yellowing_pct": yellowing_pct,
            "detected_stresses": sorted(set(detected_stresses)),
            "health_status": health_status,
            "growth_delta_pct": growth_delta_pct,
            "baseline_canopy_pct": baseline_canopy,
            "baseline_date": baseline_date,
            "raw_filepath": filepath,
            "annotated_filepath": None,
            "captured_at": now_dt.isoformat(),
            "ml_info": ml_info,
        }

        annotated_filepath = None
        try:
            annotated_frame = _draw_vision_annotations(frame, boxes_info, summary)
            annotated_filename = f"annotated_stage_{ts_str}.jpg"
            annotated_filepath = os.path.join(PHOTO_DIRECTORY, annotated_filename)
            cv2.imwrite(annotated_filepath, annotated_frame)
            summary["annotated_filepath"] = annotated_filepath
        except Exception as draw_e:
            print(f"DEBUG: Failed to draw vision annotations: {draw_e}")

        _save_vision_state(summary)

        manifest_ctx = _collect_dataset_context()
        _append_dataset_manifest({
            "captured_at": now_dt.isoformat(),
            "filename": filename,
            "raw_filepath": filepath,
            "plant_name": manifest_ctx["plant_name"],
            "scheduled_phase": manifest_ctx["scheduled_phase"],
            "cycle_day": manifest_ctx["cycle_day"],
            "ec_ms_cm": manifest_ctx["ec_ms_cm"],
            "ph_level": manifest_ctx["ph_level"],
            "canopy_pct": canopy_pct,
            "yellowing_pct": yellowing_pct,
            "health_status": health_status,
            "ml_stage": detected_stage,
            "detected_stresses": summary["detected_stresses"],
            "detections": [
                {"label": str(lbl), "conf": round(float(c), 4)}
                for lbl, c in raw_labels_confs
            ],
        })

        with app.app_context():
            status = PlantStageStatus.query.first()
            if status:
                from grow_cycle_helper import get_active_grow_cycle_details, invalidate_cache
                invalidate_cache()
                socketio.emit('grow_cycle_update', get_active_grow_cycle_details(force_refresh=True))

        return summary
    except Exception as e:
        print(f"Detect Plant Stage Error: {e}")
        return None


def capture_daily_photo():
    """
    Lightweight Daily Photo Process (decoupled from ML vision inference).
    Captures a single bright daylight frame, skips dark night frames, saves to disk,
    and records a PhotoRecord without loading or invoking YOLO/HSV analysis.
    """
    try:
        frame = get_latest_frame()
        if frame is None:
            return {"status": "no_frame", "filepath": None, "filename": None}
        if is_frame_dark(frame, threshold=DARK_FRAME_THRESHOLD):
            print("DEBUG: Daily photo skipped — frame is dark/unlit.")
            return {"status": "skipped_dark", "filepath": None, "filename": None}

        ts_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        os.makedirs(PHOTO_DIRECTORY, exist_ok=True)
        filename = f"daily_photo_{ts_str}.jpg"
        filepath = os.path.join(PHOTO_DIRECTORY, filename)
        cv2.imwrite(filepath, frame)

        with app.app_context():
            db.session.add(PhotoRecord(filename=filename, google_drive_link=filepath))
            db.session.commit()

        return {
            "status": "ok",
            "filename": filename,
            "filepath": filepath,
            "captured_at": datetime.utcnow().isoformat(),
        }
    except Exception as e:
        print(f"Daily Photo Capture Error: {e}")
        return None


def generate_timelapse():
    """Compile chronological raw plant_stage_*.jpg and daily_photo_*.jpg frames atomically into timelapse.mp4."""
    try:
        print("DEBUG: Starting Time-Lapse Generation...")
        raw_files = (
            glob.glob(os.path.join(PHOTO_DIRECTORY, "plant_stage_*.jpg"))
            + glob.glob(os.path.join(PHOTO_DIRECTORY, "daily_photo_*.jpg"))
        )
        candidates = sorted(set(raw_files), key=lambda path: (os.path.getmtime(path), os.path.basename(path)))
        valid_frames = []
        for path in candidates:
            if is_image_dark(path, threshold=DARK_FRAME_THRESHOLD):
                continue
            img = cv2.imread(path)
            if img is not None and hasattr(img, "shape") and len(img.shape) >= 2:
                valid_frames.append(img)

        if not valid_frames:
            print("DEBUG: No valid non-dark raw frames found for time-lapse.")
            return None

        height, width = valid_frames[0].shape[:2]
        video_name = os.path.join(PHOTO_DIRECTORY, "timelapse.mp4")
        tmp_video_name = os.path.join(PHOTO_DIRECTORY, "timelapse.tmp.mp4")

        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        video = cv2.VideoWriter(tmp_video_name, fourcc, 10.0, (width, height))
        if not video.isOpened():
            print("DEBUG: VideoWriter failed to open for time-lapse.")
            try:
                video.release()
            except Exception:
                pass
            return None

        try:
            for img in valid_frames:
                if img.shape[0] != height or img.shape[1] != width:
                    img = cv2.resize(img, (width, height))
                video.write(img)
        finally:
            video.release()

        os.replace(tmp_video_name, video_name)
        print(f"DEBUG: Time-Lapse successfully generated at {video_name} ({len(valid_frames)} frames)")
        return video_name
    except Exception as e:
        print(f"DEBUG: Failed to generate time-lapse: {e}")
        return None


def _plant_monitor_loop():
    """Independent ML Vision process: runs detect_plant_stage daily during daylight, retrying every 30m if dark."""
    global plant_monitor_running
    while plant_monitor_running:
        res = None
        try:
            with app.app_context():
                res = detect_plant_stage()
        except Exception as e:
            print(f"DEBUG: Plant monitor error: {e}")

        if isinstance(res, dict) and res.get("status") == "ok":
            remaining = 86400.0
            print("DEBUG: Plant stage ML detection completed. Next run in 24 hours.")
        else:
            remaining = 1800.0  # Retry in 30m when night/dark or unavailable
            print("DEBUG: ML vision skipped (dark or unavailable). Retrying in 30 minutes.")

        while plant_monitor_running and remaining > 0:
            step = min(60.0, remaining)
            time.sleep(step)
            remaining -= step


plant_monitor_thread = _plant_monitor_loop


def start_plant_monitor():
    global plant_monitor_running
    with plant_monitor_lock:
        if not plant_monitor_running:
            plant_monitor_running = True
            threading.Thread(target=_plant_monitor_loop, daemon=True).start()


def _daily_photo_loop():
    """Independent Daily Photo process: ensures one bright daily_photo_*.jpg each IST day."""
    global daily_photo_running
    from datetime import timedelta
    try:
        from sensors import IST
    except Exception:
        IST = None
    last_captured_date = None
    while daily_photo_running:
        try:
            now_local = datetime.now(IST) if IST else datetime.now()
            today = now_local.date()
            today_prefix = f"daily_photo_{today.strftime('%Y%m%d')}_"
            already_captured_today = (
                last_captured_date == today
                or bool(glob.glob(os.path.join(PHOTO_DIRECTORY, f"{today_prefix}*.jpg")))
            )
            if already_captured_today:
                next_morning = (now_local + timedelta(days=1)).replace(hour=7, minute=55, second=0, microsecond=0)
                remaining = max(60.0, (next_morning - now_local).total_seconds())
            elif now_local.hour >= 7:
                res = capture_daily_photo()
                if isinstance(res, dict) and res.get("status") == "ok":
                    last_captured_date = today
                    next_morning = (now_local + timedelta(days=1)).replace(hour=7, minute=55, second=0, microsecond=0)
                    remaining = max(60.0, (next_morning - now_local).total_seconds())
                else:
                    remaining = 1800.0
            else:
                today_morning = now_local.replace(hour=7, minute=55, second=0, microsecond=0)
                remaining = max(60.0, (today_morning - now_local).total_seconds())
        except Exception as e:
            print(f"DEBUG: Daily photo monitor error: {e}")
            remaining = 1800.0

        while daily_photo_running and remaining > 0:
            step = min(60.0, remaining)
            time.sleep(step)
            remaining -= step


def start_daily_photo_monitor():
    global daily_photo_running
    with daily_photo_lock:
        if not daily_photo_running:
            daily_photo_running = True
            threading.Thread(target=_daily_photo_loop, daemon=True).start()


def set_stream_running(state):
    global stream_running
    stream_running = state
