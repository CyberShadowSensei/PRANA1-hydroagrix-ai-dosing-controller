"""Crop-Agnostic Vision Dataset Preparation & YOLO Fine-Tuning Pipeline.

Prepares labeled/reviewable multi-crop YOLO datasets from `dataset_manifest.jsonl`
captured by `camera_ml.py` and fine-tunes a lightweight YOLO detector over 5 universal
hydroponic plant classes that work across all crops (leafy greens and fruiting plants):
    0: flower
    1: fruit
    2: chlorosis
    3: tip_burn
    4: wilting
"""
import argparse
import json
import os
import random
import shutil
import yaml

UNIVERSAL_CLASSES = [
    "flower",
    "fruit",
    "chlorosis",
    "tip_burn",
    "wilting",
]

DEFAULT_BASE_MODEL = "yolo11n.pt"
DEFAULT_EXPORT_PATH = "stage_detect.pt"

try:
    from ultralytics import YOLO
except ImportError:
    YOLO = None


def _load_manifest_records(manifest_path):
    """Read valid JSONL records from manifest_path, deduplicating by image filename."""
    if not manifest_path or not os.path.exists(manifest_path):
        return []

    seen = {}
    with open(manifest_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            key = rec.get("filename") or rec.get("raw_filepath")
            if key:
                seen[str(key)] = rec
    return list(seen.values())


def _resolve_source_image(record, photo_dir):
    """Resolve existing source image path from a manifest record."""
    candidates = []
    filename = record.get("filename")
    raw_filepath = record.get("raw_filepath")
    if filename and photo_dir:
        candidates.append(os.path.join(photo_dir, os.path.basename(str(filename))))
    if raw_filepath:
        candidates.append(str(raw_filepath))
        if photo_dir:
            candidates.append(os.path.join(photo_dir, os.path.basename(str(raw_filepath))))

    for path in candidates:
        if path and os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None


def prepare_yolo_dataset(
    manifest_path,
    photo_dir,
    output_dir,
    val_split=0.2,
    seed=42,
):
    """
    Build a YOLO training workspace (`images/{train,val}`, `labels/{train,val}`,
    `data.yaml`, and `metadata_index.json`) from collected daylight manifest entries.
    """
    records = _load_manifest_records(manifest_path)
    usable = []
    for rec in records:
        src_img = _resolve_source_image(rec, photo_dir)
        if src_img:
            usable.append((src_img, rec))

    if not usable:
        raise FileNotFoundError(
            f"No valid images found from manifest '{manifest_path}' in '{photo_dir}'."
        )

    out_abs = os.path.abspath(output_dir)
    for sub in ("images/train", "images/val", "labels/train", "labels/val"):
        os.makedirs(os.path.join(out_abs, sub), exist_ok=True)

    rng = random.Random(seed)
    shuffled = list(usable)
    rng.shuffle(shuffled)

    val_split_clamped = max(0.0, min(0.5, float(val_split)))
    if len(shuffled) >= 2 and val_split_clamped > 0.0:
        val_count = max(1, int(round(len(shuffled) * val_split_clamped)))
        if val_count >= len(shuffled):
            val_count = len(shuffled) - 1
    else:
        val_count = 0

    val_items = shuffled[:val_count]
    train_items = shuffled[val_count:]

    crops = set()
    phases = set()
    metadata_index = []

    def _copy_split(items, split_name):
        for src_img, rec in items:
            basename = os.path.basename(src_img)
            stem, _ = os.path.splitext(basename)
            dst_img = os.path.join(out_abs, "images", split_name, basename)
            shutil.copy2(src_img, dst_img)

            # Copy existing YOLO label file if present next to source, else create empty stub
            src_lbl = os.path.splitext(src_img)[0] + ".txt"
            dst_lbl = os.path.join(out_abs, "labels", split_name, f"{stem}.txt")
            if os.path.isfile(src_lbl):
                shutil.copy2(src_lbl, dst_lbl)
            else:
                with open(dst_lbl, "w", encoding="utf-8"):
                    pass

            if rec.get("plant_name"):
                crops.add(str(rec["plant_name"]))
            if rec.get("scheduled_phase"):
                phases.add(str(rec["scheduled_phase"]))

            metadata_index.append({
                "split": split_name,
                "filename": basename,
                "plant_name": rec.get("plant_name"),
                "scheduled_phase": rec.get("scheduled_phase"),
                "cycle_day": rec.get("cycle_day"),
                "canopy_pct": rec.get("canopy_pct"),
                "yellowing_pct": rec.get("yellowing_pct"),
                "health_status": rec.get("health_status"),
                "ec_ms_cm": rec.get("ec_ms_cm"),
                "ph_level": rec.get("ph_level"),
                "captured_at": rec.get("captured_at"),
            })

    _copy_split(train_items, "train")
    _copy_split(val_items, "val")

    # If tiny dataset (n==1), share val with train path in data.yaml so Ultralytics validates cleanly
    val_rel = "images/val" if val_items else "images/train"
    data_cfg = {
        "path": out_abs.replace("\\", "/"),
        "train": "images/train",
        "val": val_rel,
        "nc": len(UNIVERSAL_CLASSES),
        "names": {idx: name for idx, name in enumerate(UNIVERSAL_CLASSES)},
    }
    data_yaml_path = os.path.join(out_abs, "data.yaml")
    with open(data_yaml_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data_cfg, f, sort_keys=False)

    meta_path = os.path.join(out_abs, "metadata_index.json")
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(metadata_index, f, indent=2)

    return {
        "total_images": len(usable),
        "train_count": len(train_items),
        "val_count": len(val_items),
        "crops": sorted(crops),
        "phases": sorted(phases),
        "data_yaml": data_yaml_path,
        "metadata_index": meta_path,
        "classes": list(UNIVERSAL_CLASSES),
    }


def train_universal_model(
    data_yaml,
    base_model=DEFAULT_BASE_MODEL,
    epochs=50,
    imgsz=640,
    batch=16,
    project_dir="runs/vision",
    name="hydroagrix_universal",
    export_path=DEFAULT_EXPORT_PATH,
    device=None,
):
    """
    Fine-tune a YOLO detector over the 5 universal plant classes with greenhouse lighting
    and camera-orientation augmentations, then atomically copy best.pt to export_path.
    """
    if YOLO is None:
        raise RuntimeError("ultralytics is not installed. Run 'pip install ultralytics' first.")
    if not data_yaml or not os.path.exists(data_yaml):
        raise FileNotFoundError(f"Dataset YAML not found: {data_yaml}")

    model = YOLO(base_model)
    train_kwargs = {
        "data": data_yaml,
        "epochs": int(epochs),
        "imgsz": int(imgsz),
        "batch": int(batch),
        "project": project_dir,
        "name": name,
        "exist_ok": True,
        "hsv_h": 0.02,
        "hsv_s": 0.5,
        "hsv_v": 0.4,
        "flipud": 0.5,
        "fliplr": 0.5,
        "degrees": 15.0,
        "mosaic": 0.8,
    }
    if device is not None:
        train_kwargs["device"] = device

    results = model.train(**train_kwargs)

    save_dir = getattr(results, "save_dir", None)
    if not save_dir and hasattr(model, "trainer") and getattr(model, "trainer", None) is not None:
        save_dir = getattr(model.trainer, "save_dir", None)
    if not save_dir:
        save_dir = os.path.join(project_dir, name)

    best_weights = os.path.join(str(save_dir), "weights", "best.pt")
    if not os.path.exists(best_weights):
        raise FileNotFoundError(f"Expected trained weights missing at '{best_weights}'.")

    if export_path:
        export_dir = os.path.dirname(os.path.abspath(export_path))
        os.makedirs(export_dir, exist_ok=True)
        tmp_export = f"{export_path}.tmp"
        shutil.copy2(best_weights, tmp_export)
        os.replace(tmp_export, export_path)

    return {
        "best_weights": str(best_weights),
        "export_path": str(export_path) if export_path else None,
        "classes": list(UNIVERSAL_CLASSES),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Hydroagrix Crop-Agnostic Vision Training CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    prep = sub.add_parser("prepare", help="Prepare YOLO dataset folder from dataset_manifest.jsonl")
    prep.add_argument("--manifest", default=os.path.join("captured_photos", "dataset_manifest.jsonl"))
    prep.add_argument("--photos", default="captured_photos")
    prep.add_argument("--out", default="vision_dataset")
    prep.add_argument("--val-split", type=float, default=0.2)
    prep.add_argument("--seed", type=int, default=42)

    trn = sub.add_parser("train", help="Fine-tune YOLO detector on prepared universal dataset")
    trn.add_argument("--data", required=True, help="Path to data.yaml")
    trn.add_argument("--base", default=DEFAULT_BASE_MODEL)
    trn.add_argument("--epochs", type=int, default=50)
    trn.add_argument("--imgsz", type=int, default=640)
    trn.add_argument("--batch", type=int, default=16)
    trn.add_argument("--out", default=DEFAULT_EXPORT_PATH)
    trn.add_argument("--device", default=None)

    args = parser.parse_args(argv)
    if args.command == "prepare":
        summary = prepare_yolo_dataset(
            manifest_path=args.manifest,
            photo_dir=args.photos,
            output_dir=args.out,
            val_split=args.val_split,
            seed=args.seed,
        )
        print(json.dumps(summary, indent=2))
        return 0
    if args.command == "train":
        summary = train_universal_model(
            data_yaml=args.data,
            base_model=args.base,
            epochs=args.epochs,
            imgsz=args.imgsz,
            batch=args.batch,
            export_path=args.out,
            device=args.device,
        )
        print(json.dumps(summary, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

