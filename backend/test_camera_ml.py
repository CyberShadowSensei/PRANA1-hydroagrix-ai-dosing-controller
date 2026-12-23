import json
import os
import sys
import threading
import pytest
import numpy as np
import cv2
from unittest.mock import MagicMock, patch

# Mock Pi hardware modules before importing config/models
sys.modules.setdefault('smbus2', MagicMock())
sys.modules.setdefault('grove', MagicMock())
sys.modules.setdefault('grove.grove_moisture_sensor', MagicMock())
sys.modules.setdefault('RPi', MagicMock())
sys.modules.setdefault('RPi.GPIO', MagicMock())

import camera_ml
from config import app, db
from models import PhotoRecord, PlantPreset, PlantStageStatus


@pytest.fixture
def isolated_vision_env(tmp_path, monkeypatch):
    """Isolate filesystem artifacts and in-memory camera_ml state for each test."""
    photo_dir = tmp_path / "captured_photos"
    photo_dir.mkdir(parents=True, exist_ok=True)
    vision_path = tmp_path / "vision_state.json"
    sys_cfg_path = tmp_path / "system_config.json"

    monkeypatch.setattr(camera_ml, "PHOTO_DIRECTORY", str(photo_dir))
    monkeypatch.setattr(camera_ml, "VISION_STATE_PATH", str(vision_path))
    monkeypatch.setattr(camera_ml, "SYSTEM_CONFIG_PATH", str(sys_cfg_path))
    monkeypatch.setattr(camera_ml, "ml_model", None)
    monkeypatch.setattr(camera_ml, "stream_running", False)
    monkeypatch.setattr(camera_ml, "latest_frame", None)
    monkeypatch.setattr(camera_ml, "plant_monitor_running", False)
    camera_ml.invalidate_vision_cache()
    yield tmp_path
    camera_ml.invalidate_vision_cache()


from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool


def _swap_sqlalchemy_engine(uri, use_static_pool=False):
    with app.app_context():
        _ = db.engine
    engines = getattr(db, "_app_engines", None)
    orig_engine = engines[app].get(None) if (engines is not None and app in engines) else None
    kwargs = {"connect_args": {"check_same_thread": False}}
    if use_static_pool:
        kwargs["poolclass"] = StaticPool
    new_engine = create_engine(uri, **kwargs)
    if engines is not None and app in engines:
        engines[app][None] = new_engine
    return orig_engine, new_engine


def _restore_sqlalchemy_engine(orig_engine, temp_engine):
    try:
        db.session.remove()
    except Exception:
        pass
    try:
        temp_engine.dispose()
    except Exception:
        pass
    engines = getattr(db, "_app_engines", None)
    if engines is not None and app in engines and orig_engine is not None:
        engines[app][None] = orig_engine


@pytest.fixture
def db_env(isolated_vision_env):
    orig_uri = app.config.get('SQLALCHEMY_DATABASE_URI')
    orig_testing = app.config.get('TESTING')
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    orig_engine, temp_engine = _swap_sqlalchemy_engine('sqlite:///:memory:', use_static_pool=True)
    try:
        with app.app_context():
            db.create_all()
            yield isolated_vision_env
            db.session.remove()
            db.drop_all()
    finally:
        _restore_sqlalchemy_engine(orig_engine, temp_engine)
        app.config['SQLALCHEMY_DATABASE_URI'] = orig_uri
        app.config['TESTING'] = orig_testing


def test_set_stream_running():
    camera_ml.set_stream_running(True)
    assert camera_ml.stream_running is True
    camera_ml.set_stream_running(False)
    assert camera_ml.stream_running is False


def test_camera_worker_throttling_idle():
    with patch('camera_ml.global_camera') as mock_camera, \
         patch('camera_ml.socketio.sleep') as mock_sleep:
        mock_camera.isOpened.return_value = True
        dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)
        mock_camera.read.return_value = (True, dummy_frame)

        camera_ml.stream_running = False

        mock_sleep.side_effect = KeyboardInterrupt("Break loop")
        try:
            camera_ml.camera_worker()
        except KeyboardInterrupt:
            pass

        mock_sleep.assert_called_with(1.0)


def test_camera_worker_throttling_active():
    with patch('camera_ml.global_camera') as mock_camera, \
         patch('camera_ml.socketio.sleep') as mock_sleep, \
         patch('camera_ml.socketio.emit') as mock_emit, \
         patch.object(cv2, 'imencode', return_value=(True, np.array([1, 2, 3], dtype=np.uint8))):
        mock_camera.isOpened.return_value = True
        dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)
        mock_camera.read.return_value = (True, dummy_frame)

        camera_ml.stream_running = True

        mock_sleep.side_effect = KeyboardInterrupt("Break loop")
        try:
            camera_ml.camera_worker()
        except KeyboardInterrupt:
            pass

        mock_sleep.assert_called_with(0.05)
        mock_emit.assert_called_once()
    camera_ml.stream_running = False


def test_clahe_value_channel_normalization():
    # Test real OpenCV CLAHE preprocessing behavior on low-brightness green image
    hsv_image = np.zeros((100, 100, 3), dtype=np.uint8)
    hsv_image[:, :, 0] = 50   # Green hue
    hsv_image[:, :, 1] = 150  # High saturation
    hsv_image[:, :, 2] = 36   # Dark Value (below inRange min 40)

    mask_before = cv2.inRange(hsv_image, np.array([35, 40, 40]), np.array([85, 255, 255]))
    assert np.sum(mask_before > 0) == 0

    h, s, v = hsv_image[:, :, 0], hsv_image[:, :, 1], hsv_image[:, :, 2]
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    v_clahe = clahe.apply(v)
    hsv_clahe = np.dstack([h, s, v_clahe])

    mask_after = cv2.inRange(hsv_clahe, np.array([35, 40, 40]), np.array([85, 255, 255]))
    assert np.sum(mask_after > 0) > 0


def _make_green_bgr_frame(width=320, height=240, green_frac=0.30, yellow_frac=0.0):
    """Create a bright BGR frame with controlled green and yellow regions."""
    frame = np.full((height, width, 3), 180, dtype=np.uint8)  # light grey background (S=0)
    green_rows = int(height * green_frac)
    if green_rows > 0:
        frame[:green_rows, :, :] = (30, 180, 30)  # vibrant BGR green
    yellow_rows = int(height * yellow_frac)
    if yellow_rows > 0:
        start_r = min(height, green_rows)
        end_r = min(height, start_r + yellow_rows)
        frame[start_r:end_r, :, :] = (20, 210, 220)  # vibrant BGR yellow
    return frame


def test_detect_plant_stage_never_clobbers_plant_stage_with_yolo_plant(db_env):
    """YOLO generic 'plant' detections must NEVER overwrite PlantStageStatus.plant_stage."""
    preset = PlantPreset(
        name="Green Chilli",
        image_url="/images/green_chilli.jpg",
        stages_json=json.dumps({
            "Seedling": {"start_day": 0, "duration_days": 21},
            "Vegetative": {"start_day": 21, "duration_days": 25},
            "Maturity": {"start_day": 46, "duration_days": 57},
        }),
    )
    db.session.add(preset)
    status = PlantStageStatus(plant_name="Green Chilli", plant_stage="Seedling", state=True)
    db.session.add(status)
    db.session.commit()

    frame = _make_green_bgr_frame(green_frac=0.30)

    mock_boxes = MagicMock()
    mock_boxes.__len__.return_value = 2
    mock_boxes.xyxy = np.array([[10.0, 10.0, 120.0, 100.0], [140.0, 20.0, 260.0, 120.0]])
    mock_boxes.cls = np.array([0.0, 0.0])
    mock_boxes.conf = np.array([0.34, 0.31])

    mock_result = MagicMock()
    mock_result.boxes = mock_boxes
    mock_result.names = {0: "plant"}

    mock_model = MagicMock(return_value=[mock_result])

    with patch('camera_ml.get_latest_frame', return_value=frame), \
         patch('camera_ml.get_ml_model', return_value=mock_model), \
         patch('camera_ml.socketio.emit') as mock_emit:
        res = camera_ml.detect_plant_stage()

    assert res is not None
    assert res["status"] == "ok"
    assert res["plant_count"] == 2
    assert res["raw_label"] == "plant"
    assert res["stage"] == "Vegetative"
    assert res["avg_confidence"] == pytest.approx(0.325, abs=1e-3)
    assert res["canopy_pct"] > 15.0
    assert res["health_status"] == "Healthy"
    assert os.path.exists(res["annotated_filepath"])
    assert os.path.exists(camera_ml.VISION_STATE_PATH)

    # DB status.plant_stage MUST remain "Seedling" (never 'plant')
    db.session.expire_all()
    status_after = PlantStageStatus.query.first()
    assert status_after.plant_stage == "Seedling"
    assert PhotoRecord.query.count() == 1

    # Advisory summary persisted and readable
    summary = camera_ml.get_latest_vision_summary()
    assert summary["plant_count"] == 2
    assert summary["stage"] == "Vegetative"
    mock_emit.assert_called_once()
    assert mock_emit.call_args[0][0] == "grow_cycle_update"
    assert mock_emit.call_args[0][1]["ml_stage"] == "Vegetative"


def test_detect_plant_stage_multiclass_yolo_stage(db_env):
    """Multi-class stage YOLO models preserve the specific stage label in summary without overwriting DB."""
    status = PlantStageStatus(plant_name="Tomato", plant_stage="Seedling", state=True)
    db.session.add(status)
    db.session.commit()

    frame = _make_green_bgr_frame(green_frac=0.25)

    mock_boxes = MagicMock()
    mock_boxes.__len__.return_value = 1
    mock_boxes.xyxy = np.array([[20.0, 20.0, 180.0, 150.0]])
    mock_boxes.cls = np.array([2.0])
    mock_boxes.conf = np.array([0.88])

    mock_result = MagicMock()
    mock_result.boxes = mock_boxes
    mock_result.names = {0: "Seedling", 1: "Vegetative", 2: "Flowering"}
    mock_model = MagicMock(return_value=[mock_result])

    with patch('camera_ml.get_latest_frame', return_value=frame), \
         patch('camera_ml.get_ml_model', return_value=mock_model), \
         patch('camera_ml.socketio.emit'):
        res = camera_ml.detect_plant_stage()

    assert res["stage"] == "Flowering"
    assert res["raw_label"] == "Flowering"
    db.session.expire_all()
    assert PlantStageStatus.query.first().plant_stage == "Seedling"


def test_detect_plant_stage_skips_dark_frame_before_disk_or_db(db_env):
    """Dark/unlit frames (< 15.0 mean brightness) must not write photos, PhotoRecord, or run YOLO."""
    dark_frame = np.zeros((240, 320, 3), dtype=np.uint8)
    mock_model = MagicMock()

    with patch('camera_ml.get_latest_frame', return_value=dark_frame), \
         patch('camera_ml.get_ml_model', return_value=mock_model):
        res = camera_ml.detect_plant_stage()

    assert res["status"] == "skipped_dark"
    assert res["annotated_filepath"] is None
    mock_model.assert_not_called()
    assert PhotoRecord.query.count() == 0
    assert os.listdir(camera_ml.PHOTO_DIRECTORY) == []
    assert not os.path.exists(camera_ml.VISION_STATE_PATH)


def test_detect_plant_stage_runs_in_background_thread_without_app_context(db_env):
    """detect_plant_stage() wraps DB operations in app.app_context() for background threads."""
    db_file = db_env / "bg_test.db"
    uri = f"sqlite:///{db_file}"
    orig_uri = app.config['SQLALCHEMY_DATABASE_URI']
    app.config['SQLALCHEMY_DATABASE_URI'] = uri
    orig_engine, temp_engine = _swap_sqlalchemy_engine(uri)
    try:
        with app.app_context():
            db.create_all()
            db.session.add(PlantStageStatus(plant_name="Basil", plant_stage="Seedling", state=False))
            db.session.commit()

        frame = _make_green_bgr_frame(green_frac=0.20)
        results_holder = {}

        def _worker():
            with patch('camera_ml.get_latest_frame', return_value=frame), \
                 patch('camera_ml.get_ml_model', return_value=None), \
                 patch('camera_ml.socketio.emit'):
                results_holder["res"] = camera_ml.detect_plant_stage()

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert results_holder["res"]["status"] == "ok"
        with app.app_context():
            assert PhotoRecord.query.count() == 1
    finally:
        with app.app_context():
            db.session.remove()
            db.drop_all()
        _restore_sqlalchemy_engine(orig_engine, temp_engine)
        app.config['SQLALCHEMY_DATABASE_URI'] = orig_uri


def test_capture_single_frame_reuses_latest_frame_when_streaming(isolated_vision_env):
    dummy = np.full((60, 80, 3), 99, dtype=np.uint8)
    camera_ml.stream_running = True
    camera_ml.latest_frame = dummy

    with patch('camera_ml.cv2.VideoCapture') as mock_vc:
        frame = camera_ml.capture_single_frame()

    mock_vc.assert_not_called()
    assert frame is not None
    assert np.array_equal(frame, dummy)
    assert frame is not dummy  # returns a copy


def test_capture_single_frame_applies_180_rotation_when_configured(isolated_vision_env):
    with open(camera_ml.SYSTEM_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"camera_rotate_180": True}, f)

    asymmetric = np.zeros((40, 60, 3), dtype=np.uint8)
    asymmetric[:10, :15, :] = 200  # top-left bright marker

    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = True
    mock_cap.read.return_value = (True, asymmetric.copy())

    with patch('camera_ml.cv2.VideoCapture', return_value=mock_cap), \
         patch('camera_ml.time.sleep'):
        frame = camera_ml.capture_single_frame()

    assert frame is not None
    # After 180-degree rotation, marker moves from top-left to bottom-right
    assert np.mean(frame[-10:, -15:, :]) > 150
    assert np.mean(frame[:10, :15, :]) == 0
    mock_cap.release.assert_called_once()


def test_chlorosis_health_and_growth_delta(db_env):
    """Yellowing leaves trigger Mild Stress / Chlorosis and growth_delta_pct tracks previous day canopy."""
    with open(camera_ml.VISION_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({
            "canopy_pct": 12.0,
            "captured_at": "2020-01-01T10:00:00",
        }, f)
    camera_ml.invalidate_vision_cache()

    stressed_frame = _make_green_bgr_frame(green_frac=0.30, yellow_frac=0.10)
    with patch('camera_ml.get_latest_frame', return_value=stressed_frame), \
         patch('camera_ml.get_ml_model', return_value=None):
        res = camera_ml.detect_plant_stage()

    assert res["status"] == "ok"
    assert res["yellowing_pct"] >= 12.0
    assert "Chlorosis" in res["health_status"]
    assert res["growth_delta_pct"] == pytest.approx(res["canopy_pct"] - 12.0, abs=0.05)


def test_generate_timelapse_excludes_annotated_dark_corrupt_and_resizes(isolated_vision_env):
    photo_dir = camera_ml.PHOTO_DIRECTORY
    bright_a = _make_green_bgr_frame(width=160, height=120, green_frac=0.25)
    bright_b = _make_green_bgr_frame(width=80, height=60, green_frac=0.35)  # different size -> must resize
    dark_img = np.zeros((120, 160, 3), dtype=np.uint8)

    cv2.imwrite(os.path.join(photo_dir, "plant_stage_20261210_100000.jpg"), bright_a)
    cv2.imwrite(os.path.join(photo_dir, "plant_stage_20261210_120000.jpg"), bright_b)
    cv2.imwrite(os.path.join(photo_dir, "plant_stage_20261210_230000.jpg"), dark_img)
    with open(os.path.join(photo_dir, "plant_stage_20261211_000000.jpg"), "wb") as f:
        f.write(b"not-a-valid-jpeg")
    cv2.imwrite(os.path.join(photo_dir, "annotated_stage_20261210_100000.jpg"), bright_a)
    cv2.imwrite(os.path.join(photo_dir, "hsv_annotated_20261210_100000.jpg"), bright_a)

    written_shapes = []
    mock_writer = MagicMock()
    mock_writer.isOpened.return_value = True
    mock_writer.write.side_effect = lambda img: written_shapes.append(img.shape)

    def _fake_writer(path, fourcc, fps, size):
        with open(path, "wb") as f:
            f.write(b"mp4bytes")
        return mock_writer

    with patch('camera_ml.cv2.VideoWriter', side_effect=_fake_writer), \
         patch('camera_ml.cv2.destroyAllWindows') as mock_destroy:
        out_path = camera_ml.generate_timelapse()

    assert out_path == os.path.join(photo_dir, "timelapse.mp4")
    assert os.path.exists(out_path)
    assert not os.path.exists(os.path.join(photo_dir, "timelapse.tmp.mp4"))
    assert len(written_shapes) == 2
    assert all(shape == (120, 160, 3) for shape in written_shapes)
    mock_writer.release.assert_called_once()
    mock_destroy.assert_not_called()


def test_plant_monitor_loop_exits_promptly_when_stopped(isolated_vision_env):
    camera_ml.plant_monitor_running = True
    sleep_calls = []

    def _stop_after_first_sleep(duration):
        sleep_calls.append(duration)
        camera_ml.plant_monitor_running = False

    with patch('camera_ml.detect_plant_stage') as mock_detect, \
         patch('camera_ml.time.sleep', side_effect=_stop_after_first_sleep):
        camera_ml._plant_monitor_loop()

    mock_detect.assert_called_once()
    assert len(sleep_calls) == 1
    assert sleep_calls[0] <= 60.0


def test_audit_sample_images_if_present():
    """Verify dark gating and canopy/health metrics on real audit_6d photos when available."""
    day_img = os.path.join("..", "audit_6d", "captured_photos", "plant_stage_20261216_113756.jpg")
    night_img = os.path.join("..", "audit_6d", "captured_photos", "plant_stage_20261215_231620.jpg")
    if not (os.path.exists(day_img) and os.path.exists(night_img)):
        pytest.skip("audit_6d sample images not available")

    assert camera_ml.is_image_dark(night_img) is True
    assert camera_ml.is_image_dark(day_img) is False
    frame = cv2.imread(day_img)
    canopy_pct, yellowing_pct = camera_ml._analyze_hsv_canopy_and_health(frame)
    assert 5.0 < canopy_pct < 60.0
    assert 0.0 <= yellowing_pct < 15.0


def test_capture_daily_photo_decoupled_from_ml_and_skips_dark(db_env):
    """capture_daily_photo saves bright daily_photo_*.jpg without invoking YOLO/vision_state and skips dark frames."""
    bright = _make_green_bgr_frame(green_frac=0.25)
    dark = np.zeros((120, 160, 3), dtype=np.uint8)

    with patch('camera_ml.get_latest_frame', return_value=bright), \
         patch('camera_ml.get_ml_model') as mock_ml:
        res = camera_ml.capture_daily_photo()

    mock_ml.assert_not_called()
    assert res["status"] == "ok"
    assert res["filename"].startswith("daily_photo_")
    assert os.path.exists(res["filepath"])
    assert not os.path.exists(camera_ml.VISION_STATE_PATH)
    assert PhotoRecord.query.count() == 1

    with patch('camera_ml.get_latest_frame', return_value=dark):
        dark_res = camera_ml.capture_daily_photo()
    assert dark_res["status"] == "skipped_dark"
    assert PhotoRecord.query.count() == 1


def test_plant_monitor_loop_retries_30m_on_dark_frame(isolated_vision_env):
    """ML monitor retries after 30 min (1800s) instead of 24h when booted at night and frame is dark."""
    camera_ml.plant_monitor_running = True
    sleeps = []

    def _collect_sleeps_then_stop(dur):
        sleeps.append(dur)
        if len(sleeps) >= 30:  # 30 * 60s = 1800s
            camera_ml.plant_monitor_running = False

    with patch('camera_ml.detect_plant_stage', return_value={"status": "skipped_dark"}), \
         patch('camera_ml.time.sleep', side_effect=_collect_sleeps_then_stop):
        camera_ml._plant_monitor_loop()

    assert sum(sleeps) == pytest.approx(1800.0)


def test_daily_digest_loop_captures_photo_before_8am_email(db_env):
    """8 AM IST digest captures a fresh daily photo independently of Sunday-only ML flag."""
    import main
    from sensors import IST
    from datetime import datetime as real_dt

    tuesday_8am = IST.localize(real_dt(2026, 12, 15, 8, 1, 0))  # Tuesday -> include_ml_analysis=False
    post_calls = []

    class FakeClient:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, path, json=None):
            post_calls.append((path, json))

    with patch('main.capture_daily_photo', return_value={"status": "ok"}) as mock_cap, \
         patch.object(main.app, 'test_client', return_value=FakeClient()), \
         patch('main.datetime') as mock_dt, \
         patch('time.sleep', side_effect=StopIteration):
        mock_dt.now.return_value = tuesday_8am
        try:
            main.daily_digest_loop()
        except StopIteration:
            pass

    mock_cap.assert_called_once()
    assert post_calls == [('/send_report_email', {"include_ml_analysis": False})]


def test_generate_timelapse_and_latest_photo_include_daily_photo(isolated_vision_env):
    """Both generate_timelapse and /get_latest_photo recognize daily_photo_*.jpg alongside plant_stage_*.jpg."""
    import routes
    photo_dir = camera_ml.PHOTO_DIRECTORY
    img_a = _make_green_bgr_frame(width=160, height=120, green_frac=0.20)
    img_b = _make_green_bgr_frame(width=160, height=120, green_frac=0.30)
    p1 = os.path.join(photo_dir, "plant_stage_20261217_090000.jpg")
    p2 = os.path.join(photo_dir, "daily_photo_20261218_080000.jpg")
    cv2.imwrite(p1, img_a)
    cv2.imwrite(p2, img_b)
    now = os.path.getmtime(p2)
    os.utime(p1, (now - 3600, now - 3600))
    os.utime(p2, (now, now))

    with patch('routes.PHOTO_DIRECTORY', photo_dir), app.test_client() as client:
        res = client.get('/get_latest_photo')
    assert res.status_code == 200
    with open(p2, "rb") as f:
        assert res.data == f.read()

    written = []
    mock_writer = MagicMock()
    mock_writer.isOpened.return_value = True
    mock_writer.write.side_effect = lambda img: written.append(img.shape)

    def _fake_writer(path, fourcc, fps, size):
        with open(path, "wb") as f:
            f.write(b"mp4")
        return mock_writer

    with patch('camera_ml.cv2.VideoWriter', side_effect=_fake_writer):
        tl = camera_ml.generate_timelapse()
    assert tl == os.path.join(photo_dir, "timelapse.mp4")
    assert len(written) == 2


