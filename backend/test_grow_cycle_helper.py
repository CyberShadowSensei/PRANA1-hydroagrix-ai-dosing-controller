import json
import sys
import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
import pytest

# Mock hardware dependencies before importing app
sys.modules.setdefault('smbus2', MagicMock())
sys.modules.setdefault('grove', MagicMock())
sys.modules.setdefault('grove.grove_moisture_sensor', MagicMock())
sys.modules.setdefault('RPi', MagicMock())
sys.modules.setdefault('RPi.GPIO', MagicMock())

from config import app, db
from models import PlantPreset, PlantStageStatus
import grow_cycle_helper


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
def db_ctx():
    orig_uri = app.config.get('SQLALCHEMY_DATABASE_URI')
    orig_testing = app.config.get('TESTING')
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    orig_engine, temp_engine = _swap_sqlalchemy_engine('sqlite:///:memory:', use_static_pool=True)
    try:
        with app.app_context():
            db.create_all()
            grow_cycle_helper.invalidate_cache()
            yield
            grow_cycle_helper.invalidate_cache()
            db.session.remove()
            db.drop_all()
    finally:
        _restore_sqlalchemy_engine(orig_engine, temp_engine)
        app.config['SQLALCHEMY_DATABASE_URI'] = orig_uri
        app.config['TESTING'] = orig_testing


def test_normalize_stages_legacy_tomato_missing_start_and_duration():
    """Legacy presets missing start_day and duration_days must advance start_day sensibly instead of all 0."""
    legacy_tomato = {
        "Vegetative": {"ec": {"min": 1.2, "max": 2.0}, "ph": {"min": 5.8, "max": 6.8}},
        "Flowering": {"ec": {"min": 1.8, "max": 2.5}, "ph": {"min": 6.0, "max": 6.5}},
        "Maturity": {"ec": {"min": 1.5, "max": 2.0}, "ph": {"min": 5.5, "max": 6.0}},
    }
    normalized = grow_cycle_helper.normalize_stages(legacy_tomato)
    assert len(normalized) == 3
    names = [n for n, _ in normalized]
    assert names == ["Vegetative", "Flowering", "Maturity"]

    starts = [d["start_day"] for _, d in normalized]
    durations = [d["duration_days"] for _, d in normalized]
    assert starts[0] == 0
    assert starts[1] > starts[0]
    assert starts[2] > starts[1]
    assert all(isinstance(dur, int) and dur > 0 for dur in durations)

    # Verify progression across days actually transitions through all 3 phases
    day_0 = grow_cycle_helper.calculate_current_growth_stage(legacy_tomato, 0)
    day_mid = grow_cycle_helper.calculate_current_growth_stage(legacy_tomato, starts[1])
    day_late = grow_cycle_helper.calculate_current_growth_stage(legacy_tomato, starts[2])
    assert day_0["active_phase"] == "Vegetative"
    assert day_mid["active_phase"] == "Flowering"
    assert day_late["active_phase"] == "Maturity"


def test_normalize_stages_handles_start_day_none_and_none_ec_ph():
    """start_day: None and None ec/ph dicts must not raise TypeError."""
    stages = {
        "Seedling": {"start_day": None, "duration_days": 10, "ec": None, "ph": None},
        "Vegetative": {"start_day": 10, "duration_days": 20, "ec": {"min": 1.4, "max": 2.0}, "ph": None},
    }
    normalized = grow_cycle_helper.normalize_stages(stages)
    assert len(normalized) == 2
    assert normalized[0][0] == "Seedling"
    assert normalized[0][1]["start_day"] == 0
    assert normalized[0][1]["ec"] == {}
    assert normalized[0][1]["ph"] == {}

    res = grow_cycle_helper.calculate_current_growth_stage(stages, 5)
    assert res["active_phase"] == "Seedling"
    assert res["limits"] == {"ec": {}, "ph": {}}


def test_reconcile_ml_stage_maturity_harvesting_normalization():
    """Maturity and Harvesting normalize as equivalent final stages in reconciliation."""
    stages_maturity = {
        "Seedling": {"start_day": 0},
        "Vegetative": {"start_day": 14},
        "Maturity": {"start_day": 35},
    }
    assert grow_cycle_helper.reconcile_ml_stage("Maturity", "Harvesting", 40, stages_maturity) == "Aligned"
    assert grow_cycle_helper.reconcile_ml_stage("Vegetative", "Harvesting", 20, stages_maturity) == "Pending"

    stages_harvesting = {
        "Seedling": {"start_day": 0},
        "Vegetative": {"start_day": 14},
        "Harvesting": {"start_day": 35},
    }
    assert grow_cycle_helper.reconcile_ml_stage("Harvesting", "Maturity", 40, stages_harvesting) == "Aligned"

    calc = grow_cycle_helper.calculate_current_growth_stage(stages_harvesting, 40, ml_stage="Maturity")
    assert calc["ml_verification"] == "Aligned"
    assert "confirms" in calc["ml_info"]


def test_early_return_paths_have_consistent_keys(db_ctx):
    """Inactive cycle, missing preset, and invalid JSON paths all include consistent required keys."""
    required_keys = {
        "active", "day", "phase", "scheduled_phase", "ml_stage", "ml_info",
        "ml_verification", "phase_source", "next_phase_name",
        "expected_transition_day", "days_until_next_phase", "next_milestone",
        "advice", "limits", "target_ph", "target_ec", "is_automatic",
    }

    with patch("camera_ml.get_latest_vision_summary", return_value=None):
        # 1. No active cycle
        inactive = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)
        assert inactive["active"] is False
        assert required_keys.issubset(inactive.keys())

        # 2. Preset not found
        status = PlantStageStatus(
            plant_name="MissingPlant",
            plant_stage="Seedling",
            state=True,
            cycle_start_date=datetime.utcnow() - timedelta(days=3),
        )
        db.session.add(status)
        db.session.commit()

        missing_preset = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)
        assert missing_preset["active"] is True
        assert missing_preset["day"] == 3
        assert missing_preset["phase"] == "Unknown"
        assert required_keys.issubset(missing_preset.keys())

        # 3. Invalid preset JSON
        db.session.add(PlantPreset(name="MissingPlant", image_url="", stages_json="{bad json"))
        db.session.commit()

        bad_json = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)
        assert bad_json["active"] is True
        assert bad_json["phase"] == "Error"
        assert required_keys.issubset(bad_json.keys())


def test_cache_tm_yday_year_and_start_hour_rollover_fix(db_ctx):
    """Cache must not collide across years (same tm_yday) or lag within same UTC date after 24h anniversary."""
    stages = {
        "Seedling": {"start_day": 0, "duration_days": 1},
        "Vegetative": {"start_day": 1, "duration_days": 20},
    }
    db.session.add(PlantPreset(name="Lettuce", image_url="", stages_json=json.dumps(stages)))
    start_dt = datetime(2025, 5, 1, 10, 0, 0)
    db.session.add(PlantStageStatus(plant_name="Lettuce", plant_stage="Seedling", state=True, cycle_start_date=start_dt))
    db.session.commit()

    class _FakeDateTime(datetime):
        current_now = datetime(2025, 5, 1, 18, 0, 0)

        @classmethod
        def utcnow(cls):
            return cls.current_now

    with patch("grow_cycle_helper.datetime", _FakeDateTime), \
         patch("camera_ml.get_latest_vision_summary", return_value=None):
        # Day 0 on 2025-05-01 18:00
        d0 = grow_cycle_helper.get_active_grow_cycle_details()
        assert d0["day"] == 0
        assert d0["phase"] == "Seedling"

        # Same tm_yday? First test same UTC date crossing start hour (2025-05-02 08:00 is still <24h -> Day 0;
        # 2025-05-02 11:00 on SAME UTC date is >=24h -> Day 1!)
        _FakeDateTime.current_now = datetime(2025, 5, 2, 8, 0, 0)
        d_same_day_early = grow_cycle_helper.get_active_grow_cycle_details()
        assert d_same_day_early["day"] == 0

        _FakeDateTime.current_now = datetime(2025, 5, 2, 11, 0, 0)
        d_same_day_later = grow_cycle_helper.get_active_grow_cycle_details()
        assert d_same_day_later["day"] == 1
        assert d_same_day_later["phase"] == "Vegetative"

        # Next year exact same tm_yday (2026-05-01 vs 2025-05-01 -> Day 365, NOT cached Day 0!)
        _FakeDateTime.current_now = datetime(2026, 5, 1, 18, 0, 0)
        d_next_year = grow_cycle_helper.get_active_grow_cycle_details()
        assert d_next_year["day"] == 365


def test_vision_summary_integration_keeps_schedule_authoritative(db_ctx):
    """Advisory vision summary updates ml_stage/ml_info while Schedule limits remain authoritative."""
    stages = {
        "Seedling": {"start_day": 0, "duration_days": 14, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 5.5, "max": 6.2}},
        "Vegetative": {"start_day": 14, "duration_days": 21, "ec": {"min": 1.5, "max": 2.2}, "ph": {"min": 5.8, "max": 6.5}},
        "Maturity": {"start_day": 35, "duration_days": 30, "ec": {"min": 2.0, "max": 2.8}, "ph": {"min": 5.8, "max": 6.5}},
    }
    db.session.add(PlantPreset(name="Green Chilli", image_url="", stages_json=json.dumps(stages)))
    db.session.add(PlantStageStatus(
        plant_name="Green Chilli",
        plant_stage="Seedling",
        state=True,
        cycle_start_date=datetime.utcnow() - timedelta(days=5),
    ))
    db.session.commit()

    mock_summary = {
        "stage": "Maturity",
        "plant_count": 4,
        "canopy_pct": 51.2,
        "yellowing_pct": 2.1,
        "health_status": "Healthy",
        "growth_delta_pct": 3.5,
        "captured_at": "2026-12-16T10:00:00",
    }

    with patch("camera_ml.get_latest_vision_summary", return_value=mock_summary):
        details = grow_cycle_helper.get_active_grow_cycle_details(force_refresh=True)

    assert details["phase"] == "Seedling"
    assert details["scheduled_phase"] == "Seedling"
    assert details["limits"]["ec"] == {"min": 0.8, "max": 1.2}
    assert details["ml_stage"] == "Maturity"
    assert details["ml_verification"] == "Pending"
    assert "51.2%" in details["ml_info"]
    assert "Healthy" in details["ml_info"]
    assert details["vision_summary"] == mock_summary


def test_buffer_days_upper_bound_hold_preserved():
    """During buffer_days, phase holds and EC/pH limits clamp to min == max (upper bound)."""
    stages = {
        "Seedling": {"start_day": 0, "duration_days": 10, "buffer_days": 3, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 5.5, "max": 6.2}},
        "Vegetative": {"start_day": 13, "duration_days": 20, "buffer_days": 0, "ec": {"min": 1.5, "max": 2.2}, "ph": {"min": 5.8, "max": 6.5}},
    }
    in_buf = grow_cycle_helper.calculate_current_growth_stage(stages, 11)
    assert in_buf["active_phase"] == "Seedling"
    assert in_buf["limits"]["ec"] == {"min": 1.2, "max": 1.2}
    assert in_buf["limits"]["ph"] == {"min": 6.2, "max": 6.2}

    after_buf = grow_cycle_helper.calculate_current_growth_stage(stages, 13)
    assert after_buf["active_phase"] == "Vegetative"
    assert after_buf["limits"]["ec"] == {"min": 1.5, "max": 2.2}


def test_cache_thread_safety_concurrent_access(db_ctx):
    """Concurrent cache reads and invalidations must not raise exceptions."""
    stages = {"Seedling": {"start_day": 0, "duration_days": 10, "ec": {"min": 0.8, "max": 1.2}, "ph": {"min": 5.5, "max": 6.2}}}
    db.session.add(PlantPreset(name="Basil", image_url="", stages_json=json.dumps(stages)))
    db.session.add(PlantStageStatus(plant_name="Basil", plant_stage="Seedling", state=True, cycle_start_date=datetime.utcnow()))
    db.session.commit()

    errors = []

    def _reader():
        with app.app_context():
            try:
                for _ in range(20):
                    d = grow_cycle_helper.get_active_grow_cycle_details()
                    assert d["active"] is True
            except Exception as exc:
                errors.append(exc)

    def _invalidator():
        try:
            for _ in range(20):
                grow_cycle_helper.invalidate_cache()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_reader) for _ in range(4)] + [threading.Thread(target=_invalidator) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
