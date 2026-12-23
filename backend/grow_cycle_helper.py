"""Grow Cycle Progression Helper
Tracks active plant presets, timeline days, phase transitions, and target limits.
"""
import json
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple, Union
from models import PlantStageStatus, PlantPreset

_DEFAULT_PHASE_DURATIONS = {
    "seedling": 14,
    "germination": 14,
    "vegetative": 21,
    "flowering": 21,
    "bloom": 21,
    "fruiting": 21,
    "maturity": 21,
    "harvesting": 21,
    "harvest": 21,
}

_STAGE_SYNONYMS = {
    "maturity": "harvesting",
    "harvesting": "maturity",
}

_cache_lock = threading.RLock()
_cached_details = None
_last_evaluation_day = None


def _safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _default_duration_for_phase(phase_name: str) -> int:
    lower = str(phase_name or "").strip().lower()
    for key, dur in _DEFAULT_PHASE_DURATIONS.items():
        if key in lower:
            return dur
    return 21


def _resolve_stage_in_dict(stage_name: Optional[str], stages_dict: Dict[str, Any]) -> Optional[str]:
    """Resolve a stage name against stages_dict, handling case differences and Maturity/Harvesting aliases."""
    if not stage_name or stage_name == "Idle" or not isinstance(stages_dict, dict):
        return None
    if stage_name in stages_dict:
        return stage_name

    lower_target = str(stage_name).strip().lower()
    lower_map = {str(k).strip().lower(): k for k in stages_dict.keys()}
    if lower_target in lower_map:
        return lower_map[lower_target]

    synonym = _STAGE_SYNONYMS.get(lower_target)
    if synonym and synonym in lower_map:
        return lower_map[synonym]
    return None


def _get_advisory_vision_summary() -> Optional[Dict[str, Any]]:
    """Safely fetch latest advisory vision summary from camera_ml without failing cycle logic."""
    try:
        import camera_ml
        if hasattr(camera_ml, "get_latest_vision_summary"):
            summary = camera_ml.get_latest_vision_summary()
            if isinstance(summary, dict) and summary:
                return summary
    except Exception:
        pass
    return None


def _format_vision_ml_info(base_info: str, vision_summary: Optional[Dict[str, Any]]) -> str:
    """Append concise canopy/health/count metrics to ml_info when advisory vision telemetry exists."""
    if not isinstance(vision_summary, dict) or vision_summary.get("canopy_pct") is None:
        return base_info
    plant_count = vision_summary.get("plant_count", 0)
    canopy_pct = float(vision_summary.get("canopy_pct", 0.0))
    health = vision_summary.get("health_status", "Unknown")
    yellow_pct = float(vision_summary.get("yellowing_pct", 0.0))
    delta = float(vision_summary.get("growth_delta_pct", 0.0))
    sign = "+" if delta >= 0 else ""
    return (
        f"{base_info} "
        f"[Plants: {plant_count} | Canopy: {canopy_pct:.1f}% ({sign}{delta:.1f}%) | "
        f"Yellowing: {yellow_pct:.1f}% | Health: {health}]"
    )


def normalize_stages(stages: Union[str, Dict[str, Any], None]) -> List[Tuple[str, Dict[str, Any]]]:
    """
    Normalizes stages JSON or dictionary into an ordered list of tuples:
    [(phase_name, phase_data), ...] where each phase_data is guaranteed
    to contain computed 'start_day', 'duration_days', and safe 'ec'/'ph' dicts.
    """
    if isinstance(stages, str):
        try:
            stages = json.loads(stages)
        except Exception:
            return []
    if not isinstance(stages, dict):
        return []

    raw_items = []
    for k, v in stages.items():
        if isinstance(v, dict):
            raw_items.append((k, dict(v)))

    if not raw_items:
        return []

    has_explicit_start = any(_safe_int(v.get('start_day')) is not None for _, v in raw_items)

    if has_explicit_start:
        cursor = 0
        indexed = []
        for idx, (name, data) in enumerate(raw_items):
            exp = _safe_int(data.get('start_day'))
            dur = _safe_int(data.get('duration_days'))
            buf = _safe_int(data.get('buffer_days'), 0) or 0
            if exp is not None:
                sort_day = exp
                cursor = exp + max(0, dur if dur is not None else 0) + max(0, buf)
            else:
                sort_day = cursor
                est_dur = dur if dur is not None else _default_duration_for_phase(name)
                cursor += max(0, est_dur) + max(0, buf)
            indexed.append((sort_day, idx, (name, data)))
        indexed.sort(key=lambda item: (item[0], item[1]))
        sorted_items = [item[2] for item in indexed]
    else:
        sorted_items = raw_items

    running_start = 0
    normalized = []
    for idx, (name, data) in enumerate(sorted_items):
        data_copy = dict(data)
        data_copy['ec'] = dict(data_copy['ec']) if isinstance(data_copy.get('ec'), dict) else {}
        data_copy['ph'] = dict(data_copy['ph']) if isinstance(data_copy.get('ph'), dict) else {}

        # 1. Determine start_day
        explicit_start = _safe_int(data_copy.get('start_day'))
        start_day = explicit_start if explicit_start is not None else running_start
        data_copy['start_day'] = start_day

        # 2. Determine duration_days
        duration_days = _safe_int(data_copy.get('duration_days'))
        if duration_days is not None and duration_days < 0:
            duration_days = 0

        if duration_days is None and idx + 1 < len(sorted_items):
            next_start = _safe_int(sorted_items[idx + 1][1].get('start_day'))
            if next_start is not None:
                duration_days = max(0, next_start - start_day)

        if duration_days is None and not has_explicit_start:
            duration_days = _default_duration_for_phase(name)

        buffer_days = _safe_int(data_copy.get('buffer_days'), 0)
        if buffer_days is None or buffer_days < 0:
            buffer_days = 0

        data_copy['duration_days'] = duration_days
        data_copy['buffer_days'] = buffer_days

        running_start = start_day + (duration_days if duration_days is not None else 0) + buffer_days
        normalized.append((name, data_copy))

    normalized.sort(key=lambda x: x[1]['start_day'])
    return normalized


def reconcile_ml_stage(scheduled_phase, ml_stage, current_day, stages_dict):
    """
    Compares the scheduled phase with the ML vision detected stage.
    Normalizes Maturity <-> Harvesting synonyms across presets.
    Returns a reconciliation status string.
    """
    resolved_ml = _resolve_stage_in_dict(ml_stage, stages_dict)
    resolved_sched = _resolve_stage_in_dict(scheduled_phase, stages_dict)
    if not resolved_ml or not resolved_sched:
        return "Unconfirmed"

    if resolved_sched == resolved_ml:
        return "Aligned"

    sched_start = (stages_dict[resolved_sched] or {}).get('start_day', 0)
    ml_start = (stages_dict[resolved_ml] or {}).get('start_day', 0)

    if ml_start < sched_start:
        return "Growth Delay"
    return "Pending"


def calculate_current_growth_stage(stages, current_day, ml_stage=None, is_automatic=False):
    """
    Derives active growth stage and target limits for a given day since planting.
    """
    normalized = normalize_stages(stages)
    if not normalized:
        return {
            "scheduled_phase": "Unknown",
            "scheduled_idx": 0,
            "active_phase": "Unknown",
            "phase_source": "Schedule",
            "active_phase_data": {},
            "limits": {},
            "normalized_stages": [],
            "ml_stage": ml_stage or "Idle",
            "ml_info": f"ML Vision Model stage: '{ml_stage or 'Idle'}'",
            "ml_verification": "Unconfirmed"
        }

    scheduled_phase = "Unknown"
    scheduled_idx = 0
    for idx, (p_name, p_data) in enumerate(normalized):
        if current_day >= p_data.get('start_day', 0):
            scheduled_phase = p_name
            scheduled_idx = idx
        else:
            break

    if scheduled_phase == "Unknown" and normalized:
        scheduled_phase = normalized[0][0]
        scheduled_idx = 0

    stages_dict = dict(normalized)
    resolved_ml = _resolve_stage_in_dict(ml_stage, stages_dict)
    is_ml_valid = resolved_ml is not None
    ml_verification = reconcile_ml_stage(scheduled_phase, ml_stage, current_day, stages_dict)

    active_phase_name = scheduled_phase
    phase_source = "Schedule"

    active_phase_data = stages_dict.get(active_phase_name, {})
    buffer_days = active_phase_data.get('buffer_days', 0)
    duration_days = active_phase_data.get('duration_days', 0)
    start_day = active_phase_data.get('start_day', 0)

    is_in_buffer = False
    if duration_days is not None and current_day >= start_day + duration_days and current_day < start_day + duration_days + buffer_days:
        is_in_buffer = True

    ec_dict = active_phase_data.get('ec') if isinstance(active_phase_data.get('ec'), dict) else {}
    ph_dict = active_phase_data.get('ph') if isinstance(active_phase_data.get('ph'), dict) else {}

    # When in the buffer window, the phase remains the CURRENT phase,
    # and limits are locked to the current phase's upper bound.
    if is_in_buffer:
        ec_max = ec_dict.get('max', 0)
        ph_max = ph_dict.get('max', 0)
        limits = {
            "ec": {"min": ec_max, "max": ec_max},
            "ph": {"min": ph_max, "max": ph_max}
        }
    else:
        limits = {
            "ec": ec_dict,
            "ph": ph_dict
        }

    if is_ml_valid:
        if ml_verification == "Aligned":
            ml_info = f"ML Vision confirms {ml_stage} phase. Growth is on track."
        elif ml_verification == "Growth Delay":
            ml_info = f"ML Vision detected '{ml_stage}'. Plant may be experiencing stunted growth."
        elif ml_verification == "Pending":
            ml_info = f"ML Vision detected '{ml_stage}'. Awaiting further confirmation."
        else:
            ml_info = f"ML Vision Model detected '{ml_stage}' (informational only; schedule dictates active limits)"
    else:
        ml_verification = "Unconfirmed"
        ml_info = f"ML Vision Model stage: '{ml_stage or 'Idle'}'"

    return {
        "scheduled_phase": scheduled_phase,
        "scheduled_idx": scheduled_idx,
        "active_phase": active_phase_name,
        "phase_source": phase_source,
        "active_phase_data": active_phase_data,
        "limits": limits,
        "normalized_stages": normalized,
        "ml_stage": ml_stage or "Idle",
        "ml_info": ml_info,
        "ml_verification": ml_verification
    }


def calculate_days_until_next_phase(stages, current_day, active_phase_name=None):
    """
    Derives the immediate next phase name and days remaining until transition.
    """
    normalized = normalize_stages(stages)
    if not normalized:
        return {
            "next_phase_name": "Unknown",
            "days_until_next_phase": None,
            "expected_transition_day": "Unknown",
            "next_milestone": "Unknown"
        }

    active_idx = 0
    if active_phase_name:
        for idx, (p_name, _) in enumerate(normalized):
            if p_name == active_phase_name:
                active_idx = idx
                break

    if active_idx + 1 < len(normalized):
        next_phase_name = normalized[active_idx + 1][0]
        next_start = normalized[active_idx + 1][1].get('start_day', 0)
        days_until_next = next_start - current_day
        if days_until_next < 0:
            days_until_next = 0
        expected_transition_day = f"Day {next_start} (in {days_until_next} day(s))"
        next_milestone = f"{next_phase_name} Phase (Day {next_start}) in {days_until_next} day(s)"
    else:
        next_phase_name = "Final Phase (Harvest)"
        expected_transition_day = "Harvest / End of Cycle"
        next_milestone = "Final Phase (All transitions complete)"
        days_until_next = None

    return {
        "next_phase_name": next_phase_name,
        "days_until_next_phase": days_until_next,
        "expected_transition_day": expected_transition_day,
        "next_milestone": next_milestone
    }


def _compute_midpoint(bounds: Any, default_min: float, default_max: float) -> float:
    if isinstance(bounds, dict) and 'min' in bounds and 'max' in bounds:
        try:
            return round((float(bounds['min']) + float(bounds['max'])) / 2.0, 2)
        except (ValueError, TypeError):
            pass
    return round((default_min + default_max) / 2.0, 2)


def get_active_grow_cycle_details(force_refresh=False):
    global _cached_details, _last_evaluation_day

    now_utc = datetime.utcnow()
    today_date = now_utc.date()
    vision_summary = _get_advisory_vision_summary()
    vision_ts = vision_summary.get("captured_at") if isinstance(vision_summary, dict) else None

    status = PlantStageStatus.query.first()
    if not status or not status.plant_name or not status.cycle_start_date:
        result = {
            "active": False,
            "day": 0,
            "phase": "None",
            "scheduled_phase": "None",
            "ml_stage": "Idle",
            "ml_info": "No active grow cycle.",
            "ml_verification": "Unconfirmed",
            "phase_source": "Schedule",
            "next_phase_name": "None",
            "expected_transition_day": "None",
            "days_until_next_phase": None,
            "next_milestone": "None",
            "advice": "No active grow cycle.",
            "limits": {},
            "target_ph": None,
            "target_ec": None,
            "vision_summary": vision_summary,
            "is_automatic": False
        }
        with _cache_lock:
            _cached_details = result
            _last_evaluation_day = (today_date, 0, "", "Idle", False, vision_ts)
        return result

    start_date = status.cycle_start_date
    if start_date.tzinfo is not None:
        start_date = start_date.replace(tzinfo=None)

    current_day = max(0, (now_utc - start_date).days)
    cache_key = (
        today_date,
        current_day,
        status.plant_name,
        status.plant_stage or "Idle",
        bool(status.state),
        vision_ts,
    )

    with _cache_lock:
        if _cached_details is not None and not force_refresh and _last_evaluation_day == cache_key:
            return _cached_details

    advisory_ml_stage = (
        (vision_summary.get("stage") if isinstance(vision_summary, dict) and vision_summary.get("stage") else None)
        or status.plant_stage
        or "Idle"
    )

    preset = PlantPreset.query.filter_by(name=status.plant_name).first()
    if not preset:
        return {
            "active": True,
            "day": current_day,
            "phase": "Unknown",
            "scheduled_phase": "Unknown",
            "ml_stage": advisory_ml_stage,
            "ml_info": _format_vision_ml_info(f"ML Vision Model stage: '{advisory_ml_stage}'", vision_summary),
            "ml_verification": "Unconfirmed",
            "phase_source": "Schedule",
            "next_phase_name": "Unknown",
            "expected_transition_day": "Unknown",
            "days_until_next_phase": None,
            "next_milestone": "Unknown",
            "advice": "Preset not found.",
            "limits": {},
            "target_ph": None,
            "target_ec": None,
            "vision_summary": vision_summary,
            "is_automatic": status.state
        }

    try:
        stages = json.loads(preset.stages_json)
        if not isinstance(stages, dict):
            raise TypeError("Stages JSON must be a dictionary.")
    except (json.JSONDecodeError, TypeError, ValueError, KeyError, AttributeError):
        return {
            "active": True,
            "day": current_day,
            "phase": "Error",
            "scheduled_phase": "Error",
            "ml_stage": advisory_ml_stage,
            "ml_info": _format_vision_ml_info(f"ML Vision Model stage: '{advisory_ml_stage}'", vision_summary),
            "ml_verification": "Unconfirmed",
            "phase_source": "Schedule",
            "next_phase_name": "Error",
            "expected_transition_day": "Error",
            "days_until_next_phase": None,
            "next_milestone": "Error",
            "advice": "Invalid preset configuration.",
            "limits": {},
            "target_ph": None,
            "target_ec": None,
            "vision_summary": vision_summary,
            "is_automatic": status.state
        }

    stage_info = calculate_current_growth_stage(
        stages,
        current_day,
        ml_stage=advisory_ml_stage,
        is_automatic=status.state
    )

    next_info = calculate_days_until_next_phase(
        stages,
        current_day,
        active_phase_name=stage_info["active_phase"]
    )

    active_phase_name = stage_info["active_phase"]
    active_phase_data = stage_info["active_phase_data"]

    advice = active_phase_data.get('advice')
    if not advice or advice in ('Maintain optimal conditions.', 'Maintain optimal conditions for this phase.'):
        ec_dict = active_phase_data.get('ec') if isinstance(active_phase_data.get('ec'), dict) else {}
        ph_dict = active_phase_data.get('ph') if isinstance(active_phase_data.get('ph'), dict) else {}
        ec_min = ec_dict.get('min', 1.0)
        ec_max = ec_dict.get('max', 2.0)
        ph_min = ph_dict.get('min', 5.5)
        ph_max = ph_dict.get('max', 6.8)

        lower_phase = active_phase_name.lower()
        if 'germ' in lower_phase or 'seed' in lower_phase:
            lighting = "18-24 hours of low-intensity light."
            watering = "Keep root zone moist; run low-volume automated watering cycles."
            nutrients = "Half-strength (diluted) vegetative nutrients."
        elif 'flower' in lower_phase or 'bloom' in lower_phase or 'fruit' in lower_phase:
            lighting = "12 hours of light / 12 hours of darkness."
            watering = "Normal automated feedback dosing; high water consumption expected."
            nutrients = "High phosphorus & potassium bloom nutrients."
        elif 'mature' in lower_phase or 'harvest' in lower_phase:
            lighting = "12 hours of light / 12 hours of darkness."
            watering = "Normal automated feedback dosing; taper off nutrient levels towards harvest."
            nutrients = "Low-to-moderate nutrient concentration."
        else:
            lighting = "18 hours of light / 6 hours of darkness."
            watering = "Continuous feedback-controlled dosing runs."
            nutrients = "Nitrogen-rich growth nutrients."

        advice = (
            f"Targets: pH {float(ph_min):.1f} - {float(ph_max):.1f} | EC {float(ec_min):.1f} - {float(ec_max):.1f} mS/cm. "
            f"Lighting: {lighting} "
            f"Nutrients: {nutrients} "
            f"Watering: {watering}"
        )

    base_ml_info = stage_info.get("ml_info", f"ML Vision Model stage: '{advisory_ml_stage}'")
    enriched_ml_info = _format_vision_ml_info(base_ml_info, vision_summary)

    result = {
        "active": True,
        "day": current_day,
        "phase": active_phase_name,
        "scheduled_phase": stage_info["scheduled_phase"],
        "ml_stage": advisory_ml_stage,
        "ml_info": enriched_ml_info,
        "ml_verification": stage_info.get("ml_verification", "Unconfirmed"),
        "phase_source": stage_info["phase_source"],
        "next_phase_name": next_info["next_phase_name"],
        "expected_transition_day": next_info["expected_transition_day"],
        "days_until_next_phase": next_info["days_until_next_phase"],
        "next_milestone": next_info["next_milestone"],
        "advice": advice,
        "limits": stage_info["limits"],
        "target_ph": _compute_midpoint(stage_info["limits"].get("ph"), 5.5, 6.5),
        "target_ec": _compute_midpoint(stage_info["limits"].get("ec"), 1.0, 2.0),
        "vision_summary": vision_summary,
        "is_automatic": status.state
    }
    with _cache_lock:
        _cached_details = result
        _last_evaluation_day = cache_key
    return result


def invalidate_cache():
    global _cached_details, _last_evaluation_day
    with _cache_lock:
        _cached_details = None
        _last_evaluation_day = None

