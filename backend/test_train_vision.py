import json
import os
import sys
from unittest.mock import MagicMock, patch

import cv2
import numpy as np
import pytest
import yaml

sys.modules.setdefault('smbus2', MagicMock())
sys.modules.setdefault('grove', MagicMock())
sys.modules.setdefault('grove.grove_moisture_sensor', MagicMock())
sys.modules.setdefault('RPi', MagicMock())
sys.modules.setdefault('RPi.GPIO', MagicMock())

import camera_ml
import train_vision
from config import app, db
from models import PlantStageStatus
from test_camera_ml import _make_green_bgr_frame, _swap_sqlalchemy_engine, _restore_sqlalchemy_engine


@pytest.fixture
def isolated_vision_env(tmp_path, monkeypatch):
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


def test_universal_stress_labels_do_not_override_stage_and_surface_health():
    # Stress detections must trigger stress health status without masquerading as growth stage
    stresses = ["tip_burn", "chlorosis"]
    assert camera_ml._infer_stage_from_vision([("tip_burn", 0.92), ("chlorosis", 0.85)], canopy_pct=22.0, bbox_coverage_pct=10.0) == "Vegetative"
    health = camera_ml._classify_health_status(plant_count=2, canopy_pct=22.0, yellowing_pct=5.0, detected_stresses=stresses)
    assert health == "Stress: Chlorosis, Tip Burn"

    # Organ detections map to universal reproductive phases
    assert camera_ml._infer_stage_from_vision([("flower", 0.88), ("tip_burn", 0.40)], canopy_pct=22.0, bbox_coverage_pct=10.0) == "Flowering"
    assert camera_ml._infer_stage_from_vision([("fruit", 0.81)], canopy_pct=22.0, bbox_coverage_pct=10.0) == "Maturity"


def test_detect_plant_stage_records_dataset_manifest_for_bright_frames_only(db_env):
    status = PlantStageStatus(plant_name="Green Chilli", plant_stage="Seedling", state=True)
    db.session.add(status)
    db.session.commit()

    frame = _make_green_bgr_frame(green_frac=0.28)
    mock_boxes = MagicMock()
    mock_boxes.__len__.return_value = 2
    mock_boxes.xyxy = np.array([[10.0, 10.0, 100.0, 100.0], [110.0, 10.0, 200.0, 100.0]])
    mock_boxes.cls = np.array([0.0, 3.0])
    mock_boxes.conf = np.array([0.85, 0.78])

    mock_result = MagicMock()
    mock_result.boxes = mock_boxes
    mock_result.names = {0: "flower", 3: "tip_burn"}
    mock_model = MagicMock(return_value=[mock_result])

    with patch('camera_ml.get_latest_frame', return_value=frame), \
         patch('camera_ml.get_ml_model', return_value=mock_model), \
         patch('camera_ml.socketio.emit'):
        res = camera_ml.detect_plant_stage()

    assert res["status"] == "ok"
    assert res["stage"] == "Flowering"
    assert res["detected_stresses"] == ["tip_burn"]
    assert "Tip Burn" in res["health_status"]
    db.session.expire_all()
    assert PlantStageStatus.query.first().plant_stage == "Seedling"

    manifest_path = os.path.join(camera_ml.PHOTO_DIRECTORY, "dataset_manifest.jsonl")
    assert os.path.exists(manifest_path)
    with open(manifest_path, "r", encoding="utf-8") as f:
        lines = [json.loads(line) for line in f if line.strip()]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["plant_name"] == "Green Chilli"
    assert rec["scheduled_phase"] == "Seedling"
    assert rec["detected_stresses"] == ["tip_burn"]
    assert os.path.exists(rec["raw_filepath"])

    # Dark frame must not append to manifest
    dark = np.zeros((120, 160, 3), dtype=np.uint8)
    with patch('camera_ml.get_latest_frame', return_value=dark):
        dark_res = camera_ml.detect_plant_stage()
    assert dark_res["status"] == "skipped_dark"
    with open(manifest_path, "r", encoding="utf-8") as f:
        assert len([l for l in f if l.strip()]) == 1


def test_prepare_yolo_dataset_creates_splits_data_yaml_and_skips_missing(tmp_path):
    photo_dir = tmp_path / "photos"
    photo_dir.mkdir()
    out_dir = tmp_path / "dataset"

    manifest_path = photo_dir / "dataset_manifest.jsonl"
    entries = []
    for idx, (crop, phase) in enumerate([
        ("Green Chilli", "Seedling"),
        ("Green Chilli", "Vegetative"),
        ("Lettuce", "Vegetative"),
        ("Tomato", "Flowering"),
        ("Basil", "Maturity"),
    ]):
        fname = f"plant_stage_2026121{idx}_100000.jpg"
        img = _make_green_bgr_frame(green_frac=0.2 + 0.05 * idx)
        cv2.imwrite(str(photo_dir / fname), img)
        entries.append({
            "filename": fname,
            "raw_filepath": str(photo_dir / fname),
            "plant_name": crop,
            "scheduled_phase": phase,
            "cycle_day": idx * 5,
            "canopy_pct": 20.0 + idx,
        })

    # Add a pre-labeled txt file on the first image to verify label preservation
    (photo_dir / "plant_stage_20261210_100000.txt").write_text("2 0.5 0.5 0.2 0.2\n", encoding="utf-8")

    with open(manifest_path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
        # Duplicate + missing file + corrupt JSON line
        f.write(json.dumps(entries[0]) + "\n")
        f.write(json.dumps({"filename": "missing.jpg"}) + "\n")
        f.write("{corrupt json\n")

    summary = train_vision.prepare_yolo_dataset(
        manifest_path=str(manifest_path),
        photo_dir=str(photo_dir),
        output_dir=str(out_dir),
        val_split=0.2,
        seed=42,
    )

    assert summary["total_images"] == 5
    assert summary["train_count"] == 4
    assert summary["val_count"] == 1
    assert summary["crops"] == ["Basil", "Green Chilli", "Lettuce", "Tomato"]

    with open(summary["data_yaml"], "r", encoding="utf-8") as f:
        data_cfg = yaml.safe_load(f)
    assert data_cfg["nc"] == 5
    assert data_cfg["names"] == {0: "flower", 1: "fruit", 2: "chlorosis", 3: "tip_burn", 4: "wilting"}

    train_imgs = os.listdir(out_dir / "images" / "train")
    val_imgs = os.listdir(out_dir / "images" / "val")
    assert len(train_imgs) == 4
    assert len(val_imgs) == 1
    # Verify stub/preserved labels match images 1-to-1
    for img_name in train_imgs:
        stem = os.path.splitext(img_name)[0]
        assert os.path.isfile(out_dir / "labels" / "train" / f"{stem}.txt")


def test_prepare_yolo_dataset_raises_when_no_valid_images(tmp_path):
    empty_manifest = tmp_path / "empty.jsonl"
    empty_manifest.write_text('{"filename": "does_not_exist.jpg"}\n', encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        train_vision.prepare_yolo_dataset(str(empty_manifest), str(tmp_path), str(tmp_path / "out"))


def test_train_universal_model_exports_best_weights_atomically(tmp_path):
    data_yaml = tmp_path / "data.yaml"
    data_yaml.write_text("path: .\ntrain: images/train\nval: images/val\nnc: 5\n", encoding="utf-8")

    save_dir = tmp_path / "runs" / "exp1"
    weights_dir = save_dir / "weights"
    weights_dir.mkdir(parents=True)
    best_pt = weights_dir / "best.pt"
    best_pt.write_bytes(b"fake-yolo-weights-v1")

    export_pt = tmp_path / "exported" / "stage_detect.pt"

    mock_result = MagicMock()
    mock_result.save_dir = str(save_dir)
    mock_yolo_instance = MagicMock()
    mock_yolo_instance.train.return_value = mock_result

    with patch.object(train_vision, "YOLO", return_value=mock_yolo_instance) as mock_yolo_cls:
        res = train_vision.train_universal_model(
            data_yaml=str(data_yaml),
            base_model="yolo11n.pt",
            epochs=5,
            imgsz=320,
            batch=4,
            export_path=str(export_pt),
        )

    mock_yolo_cls.assert_called_once_with("yolo11n.pt")
    train_call_kwargs = mock_yolo_instance.train.call_args.kwargs
    assert train_call_kwargs["epochs"] == 5
    assert train_call_kwargs["flipud"] == 0.5
    assert export_pt.exists()
    assert export_pt.read_bytes() == b"fake-yolo-weights-v1"
    assert not (tmp_path / "exported" / "stage_detect.pt.tmp").exists()
    assert res["classes"] == ["flower", "fruit", "chlorosis", "tip_burn", "wilting"]


def test_train_vision_cli_prepare_subcommand(tmp_path, capsys):
    photo_dir = tmp_path / "photos"
    photo_dir.mkdir()
    out_dir = tmp_path / "ds_out"
    img_path = photo_dir / "plant_stage_20261217_120000.jpg"
    cv2.imwrite(str(img_path), _make_green_bgr_frame(green_frac=0.3))
    manifest_path = photo_dir / "dataset_manifest.jsonl"
    manifest_path.write_text(json.dumps({
        "filename": "plant_stage_20261217_120000.jpg",
        "plant_name": "Lettuce",
        "scheduled_phase": "Vegetative",
    }) + "\n", encoding="utf-8")

    rc = train_vision.main([
        "prepare",
        "--manifest", str(manifest_path),
        "--photos", str(photo_dir),
        "--out", str(out_dir),
    ])
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["total_images"] == 1
    assert captured["train_count"] == 1
    assert captured["val_count"] == 0
    with open(captured["data_yaml"], "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    assert cfg["val"] == "images/train"

