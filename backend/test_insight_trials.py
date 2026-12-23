import json
import math
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault('smbus2', MagicMock())
sys.modules.setdefault('grove', MagicMock())
sys.modules.setdefault('grove.grove_moisture_sensor', MagicMock())
sys.modules.setdefault('RPi', MagicMock())
sys.modules.setdefault('RPi.GPIO', MagicMock())

import dosing
from config import app, db
from insight_engine import InsightEngine, AUTO_CONFIRM_CYCLES_REQUIRED
from models import (
    EcTrial,
    EventLog,
    PHData,
    PlantPreset,
    PlantStageStatus,
    ProactiveInsight,
    PumpLog,
    SensorLimits,
    SolutionTanks,
    TDSData,
    TemperatureHumidityData,
)
from routes import _async_send_report_email_worker


@pytest.fixture
def env():
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    with app.test_client() as client:
        with app.app_context():
            db.create_all()
            db.session.add(SensorLimits(sensor_type="ph", min_value=5.5, max_value=6.2, is_active=True))
            db.session.add(SensorLimits(sensor_type="tds", min_value=1.0, max_value=1.6, is_active=True))
            db.session.add(PlantStageStatus(plant_name="Green Chilli", plant_stage="Seedling", state=False))
            for tid, name, cap, cur in [
                (1, "Nutrient A", 5000.0, 4000.0),
                (2, "Nutrient B", 5000.0, 4000.0),
                (3, "pH UP", 1000.0, 900.0),
                (4, "pH DOWN", 1000.0, 800.0),
            ]:
                db.session.add(SolutionTanks(tank_id=tid, name=name, capacity_ml=cap, current_volume_ml=cur))
            db.session.commit()
            dosing._reset_dosing_state()
            yield client
            db.session.remove()
            db.drop_all()


def _seed_feeding_trend(now, ec_before=1.6, ec_now=1.35, ph_before=6.0, ph_now=6.02):
    db.session.add(TDSData(tds_value=ec_before, date=now - timedelta(hours=1, minutes=5), archived=False))
    db.session.add(TDSData(tds_value=ec_now, date=now - timedelta(minutes=5), archived=False))
    db.session.add(PHData(ph_value=ph_before, timestamp=now - timedelta(hours=4, minutes=5), archived=False))
    db.session.add(PHData(ph_value=ph_now, timestamp=now - timedelta(minutes=5), archived=False))
    db.session.commit()


def test_hungry_plants_suppressed_by_recent_pump_or_step_drop(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    _seed_feeding_trend(now, ec_before=1.6, ec_now=1.3)

    # Recent manual pump activity must suppress HUNGRY_PLANTS
    db.session.add(PumpLog(pump_name="Pump 1 (Nutrients A)", duration=10.0, trigger_type="Manual", timestamp=now - timedelta(minutes=20)))
    db.session.commit()
    engine._evaluate_rules()
    assert ProactiveInsight.query.filter_by(rule_key="HUNGRY_PLANTS").count() == 0

    # Clear pump log, introduce sudden step drop (>= 0.35 mS/cm) simulating plain water top-off
    PumpLog.query.delete()
    TDSData.query.delete()
    db.session.add(TDSData(tds_value=1.8, date=now - timedelta(hours=1, minutes=5), archived=False))
    db.session.add(TDSData(tds_value=1.4, date=now - timedelta(minutes=5), archived=False))
    db.session.commit()
    engine._evaluate_rules()
    assert ProactiveInsight.query.filter_by(rule_key="HUNGRY_PLANTS").count() == 0


def test_tank_depletion_forecast_and_abnormal_ph_usage(env):
    engine = InsightEngine()
    now = datetime.utcnow()

    tank4 = SolutionTanks.query.filter_by(tank_id=4).first()
    tank4.current_volume_ml = 120.0
    # 240s @ ~0.6167 mL/s ~= 148 mL/day -> < 1 day left & >= 50 mL with flat pH
    db.session.add(PumpLog(pump_name="Pump 4 (pH DOWN)", duration=240.0, trigger_type="Automatic", timestamp=now - timedelta(hours=2)))
    db.session.add(PHData(ph_value=6.25, timestamp=now - timedelta(hours=23), archived=False))
    db.session.add(PHData(ph_value=6.26, timestamp=now - timedelta(minutes=10), archived=False))
    db.session.commit()

    with patch('insight_engine._load_pump_flow_rates', return_value={1: 0.5, 2: 0.5, 3: 0.5, 4: 0.5}):
        engine._evaluate_rules()

    dep = ProactiveInsight.query.filter_by(rule_key="TANK_DEPLETION_4").first()
    abn = ProactiveInsight.query.filter_by(rule_key="ABNORMAL_ACID_BASE_USAGE_4").first()
    assert dep is not None and dep.action_type == "GO_TO_TANKS"
    assert "pH DOWN" in dep.message
    assert abn is not None and abn.action_type == "RESET_FAULT"
    assert "Abnormal" in abn.title


def test_auto_resolve_marks_stale_insights_read(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    stale = ProactiveInsight(
        rule_key="HUNGRY_PLANTS",
        severity="INFO",
        title="Heavy Feeding Activity",
        message="old",
        is_read=False,
        created_at=now - timedelta(hours=2),
    )
    db.session.add(stale)
    # EC stabilized (delta = 0.0)
    _seed_feeding_trend(now, ec_before=1.4, ec_now=1.4, ph_before=6.0, ph_now=6.0)
    engine._evaluate_rules()

    refreshed = db.session.get(ProactiveInsight, stale.id)
    assert refreshed.is_read is True
    assert refreshed.resolved_at is not None


def test_manual_ec_trial_suggest_apply_and_evaluate(env):
    client = env
    engine = InsightEngine()
    now = datetime.utcnow()
    _seed_feeding_trend(now, ec_before=1.5, ec_now=1.28)
    engine._evaluate_rules()

    ins = ProactiveInsight.query.filter_by(rule_key="HUNGRY_PLANTS").first()
    assert ins is not None
    assert ins.action_type == "SUGGEST_EC_TRIAL"
    payload = json.loads(ins.action_payload)
    assert payload["delta_ec"] == 0.1
    assert payload["trial_hours"] == 24
    assert payload["suggested_min"] == 1.1
    assert payload["suggested_max"] == 1.7

    # Apply 1-click trial in manual mode
    res = client.post(f"/api/insights/{ins.id}/apply_action", json={"decision": "apply"})
    assert res.status_code == 200
    tds_lim = SensorLimits.query.filter_by(sensor_type="tds").first()
    assert tds_lim.min_value == pytest.approx(1.1)
    assert tds_lim.max_value == pytest.approx(1.7)
    trial = EcTrial.query.filter_by(mode="manual", status="active").first()
    assert trial is not None

    # Fast-forward trial completion with balanced EC -> recommends 'keep'
    trial.started_at = now - timedelta(hours=25)
    trial.ends_at = now - timedelta(minutes=10)
    TDSData.query.delete()
    db.session.add(TDSData(tds_value=1.45, date=now - timedelta(hours=1, minutes=5), archived=False))
    db.session.add(TDSData(tds_value=1.42, date=now - timedelta(minutes=5), archived=False))
    db.session.commit()
    engine._evaluate_rules()

    eval_ins = ProactiveInsight.query.filter_by(rule_key="EC_TRIAL_COMPLETE").first()
    assert eval_ins is not None
    assert eval_ins.action_type == "EVALUATE_EC_TRIAL"
    eval_payload = json.loads(eval_ins.action_payload)
    assert eval_payload["recommendation"] == "keep"

    # Clicking Keep marks resolved without changing limits
    res_keep = client.post(f"/api/insights/{eval_ins.id}/apply_action", json={"decision": "keep"})
    assert res_keep.status_code == 200
    assert SensorLimits.query.filter_by(sensor_type="tds").first().min_value == pytest.approx(1.1)


def test_autonomous_ec_trial_verifies_3_cycles_and_reverts_on_stuck_high(env):
    engine = InsightEngine()
    status = PlantStageStatus.query.first()
    status.state = True
    status.cycle_start_date = datetime.utcnow() - timedelta(days=5)
    db.session.commit()

    now = datetime.utcnow()
    _seed_feeding_trend(now, ec_before=1.5, ec_now=1.28)

    with patch.object(engine, "_get_active_ec_range", return_value=(0.8, 1.2)):
        for i in range(AUTO_CONFIRM_CYCLES_REQUIRED - 1):
            engine._evaluate_rules()
            assert EcTrial.query.count() == 0, f"Should not start trial on check {i+1}"

        engine._evaluate_rules()
        trial = EcTrial.query.filter_by(mode="autonomous", status="active").first()
        assert trial is not None
        assert trial.trial_min_ec == pytest.approx(0.9)
        assert trial.trial_max_ec == pytest.approx(1.3)

    # Simulate stuck-high EC for >= 2h -> early safety revert
    trial.started_at = now - timedelta(hours=3)
    TDSData.query.delete()
    db.session.add(TDSData(tds_value=1.45, date=now - timedelta(hours=1, minutes=5), archived=False))
    db.session.add(TDSData(tds_value=1.48, date=now - timedelta(minutes=5), archived=False))
    db.session.commit()
    engine._evaluate_rules()

    db.session.refresh(trial)
    assert trial.status == "reverted"
    assert trial.outcome == "revert"
    assert EventLog.query.filter_by(event_id="EC_TRIAL_REVERTED").count() == 1


def test_apply_action_blocks_manual_ec_change_in_auto_mode(env):
    client = env
    status = PlantStageStatus.query.first()
    status.state = True
    ins = ProactiveInsight(
        rule_key="HUNGRY_PLANTS",
        severity="INFO",
        title="Heavy Feeding Activity",
        message="msg",
        action_type="SUGGEST_EC_TRIAL",
        action_payload=json.dumps({"delta_ec": 0.1, "suggested_min": 1.1, "suggested_max": 1.7, "trial_hours": 24}),
    )
    db.session.add(ins)
    db.session.commit()

    res = client.post(f"/api/insights/{ins.id}/apply_action", json={"decision": "apply"})
    assert res.status_code == 409


def test_daily_digest_includes_past_24h_insights_and_active_trial(env):
    now = datetime.utcnow()
    db.session.add(ProactiveInsight(
        rule_key="HUNGRY_PLANTS",
        severity="INFO",
        title="Heavy Feeding Activity",
        message="Plants absorbing EC fast",
        is_read=False,
        created_at=now - timedelta(hours=2),
    ))
    db.session.add(EcTrial(
        mode="autonomous",
        status="active",
        base_min_ec=0.8,
        base_max_ec=1.2,
        trial_min_ec=0.9,
        trial_max_ec=1.3,
        delta_ec=0.1,
        trial_hours=24,
        started_at=now - timedelta(hours=1),
        ends_at=now + timedelta(hours=23),
    ))
    db.session.commit()

    with patch('routes.sensor_monitor.send_report', return_value=(True, "OK")) as mock_send, \
         patch('routes.generate_pdf_report_bytes', return_value=b"pdf"):
        _async_send_report_email_worker(app, include_ml_analysis=False)

    mock_send.assert_called_once()
    body_text = mock_send.call_args[0][1]
    html_body = mock_send.call_args[1]["html_body"]
    assert "Proactive Insights (Past 24h)" in body_text
    assert "Heavy Feeding Activity" in body_text
    assert "Active Autonomous EC Trial" in body_text
    assert "Proactive Insights (Past 24h)" in html_body


def test_dosing_splits_nutrient_volume_50_50_and_dampens_calibration(env):
    class Lim:
        def __init__(self, lo, hi, act=True):
            self.min_value, self.max_value, self.is_active = lo, hi, act

    cfg = {
        "reservoir_volume_l": 50.0,
        "pump_flow_rate_ml_per_sec": 1.0,
        "nutrient_ml_per_l_per_ec": 2.0,
        "max_dose_time_sec": 100.0,
        "MAX_EC_SHIFT": 0.5,
        "nutrient_gap_seconds": 0.0,
    }
    logged = []
    with patch('os.path.exists', return_value=True), \
         patch('builtins.open', MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock(read=MagicMock(return_value=json.dumps(cfg))))))), \
         patch('hal.pump_start'), \
         patch('hal.pump_stop'), \
         patch('time.sleep'), \
         patch('dosing.log_event'), \
         patch('dosing.check_tank_has_solution_permission', return_value=True), \
         patch('dosing.log_pump_action', side_effect=lambda pid, dur, *a, **kw: logged.append((pid, dur))):
        # Seedling band 0.8-1.2 (range 0.4), target = 0.88, tds=0.60 -> delta=0.28 -> capped at eff_max_ec_shift=0.20!
        # max_total = 0.20 * 50 * 2.0 = 20 mL -> 10 mL (10s) Pump 1 + 10 mL (10s) Pump 2
        dosing._async_dosing(ph_val=6.0, tds_val=0.60, l_ph=Lim(5.5, 6.2, False), l_tds=Lim(0.8, 1.2, True))

    assert len(logged) == 2
    assert logged[0][1] == pytest.approx(10.0, abs=0.2)
    assert logged[1][1] == pytest.approx(10.0, abs=0.2)
    assert dosing._last_ec_prediction["actual_ml"] == pytest.approx(20.0, abs=0.4)

    # Tiny ripple (0.02 EC) must NOT calibrate EC factor
    dosing._last_ec_prediction = {"pre_val": 1.0, "actual_ml": 20.0, "reservoir_vol": 50.0, "time": 0.0}
    cfg_eval = {"nutrient_ml_per_l_per_ec": 2.0, "cooldown_minutes": 15.0}
    with patch('dosing.save_system_config') as mock_save, \
         patch('dosing.log_event'), \
         patch('dosing.live_tds_data', []):
        dosing._evaluate_last_dose(1.02, 6.0, cfg_eval)
    mock_save.assert_not_called()


def test_window_stats_ignores_nan_inf_zero_and_archived(env):
    from insight_engine import _is_valid_finite
    assert _is_valid_finite(float('nan'), 0.001, 10.0) is False
    assert _is_valid_finite(float('inf'), 0.001, 10.0) is False
    assert _is_valid_finite(True, 0.001, 10.0) is False

    engine = InsightEngine()
    now = datetime.utcnow()
    db.session.add_all([
        TDSData(tds_value=float('inf'), date=now - timedelta(minutes=4), archived=False),
        TDSData(tds_value=0.0, date=now - timedelta(minutes=3), archived=False),
        TDSData(tds_value=99.0, date=now - timedelta(minutes=2), archived=False),
        TDSData(tds_value=5.0, date=now - timedelta(minutes=1), archived=True),
        TDSData(tds_value=1.2, date=now - timedelta(minutes=6), archived=False),
        TDSData(tds_value=1.4, date=now - timedelta(minutes=7), archived=False),
    ])
    db.session.commit()
    stats = engine._get_window_stats(TDSData, TDSData.tds_value, now - timedelta(minutes=15), now, 0.001, 10.0)
    assert stats["count"] == 2
    assert stats["avg"] == pytest.approx(1.3)
    assert stats["min"] == pytest.approx(1.2)
    assert stats["max"] == pytest.approx(1.4)


def test_drain_cycle_and_invalid_step_drop_suppression_log_proof(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    _seed_feeding_trend(now, ec_before=1.6, ec_now=1.35)

    # 1. Active drain cycle suppresses HUNGRY_PLANTS and logs proof
    fake_tracker = MagicMock(is_drain_cycle=True)
    with patch('sensors.circulation_tracker', fake_tracker):
        engine._evaluate_rules()
    assert ProactiveInsight.query.filter_by(rule_key="HUNGRY_PLANTS").count() == 0
    evt = EventLog.query.filter_by(event_id="INSIGHT_SUPPRESSED").order_by(EventLog.id.desc()).first()
    assert evt is not None
    details = json.loads(evt.details_json)
    assert details["drain_cycle_active"] is True
    assert details["reason"] == "drain_cycle"

    # 2. Step drop with invalid/zero/inf samples interspersed still suppresses and counts invalid_ec_samples_2h
    TDSData.query.delete()
    db.session.add_all([
        TDSData(tds_value=1.80, date=now - timedelta(hours=1, minutes=5), archived=False),
        TDSData(tds_value=0.0, date=now - timedelta(minutes=40), archived=False),
        TDSData(tds_value=float('inf'), date=now - timedelta(minutes=30), archived=False),
        TDSData(tds_value=1.35, date=now - timedelta(minutes=5), archived=False),
    ])
    db.session.commit()
    fake_tracker.is_drain_cycle = False
    with patch('sensors.circulation_tracker', fake_tracker):
        engine._evaluate_rules()
    assert ProactiveInsight.query.filter_by(rule_key="HUNGRY_PLANTS").count() == 0
    evt2 = EventLog.query.filter_by(event_id="INSIGHT_SUPPRESSED").order_by(EventLog.id.desc()).first()
    details2 = json.loads(evt2.details_json)
    assert details2["invalid_ec_samples_2h"] == 2
    assert details2["max_step_drop_2h"] == pytest.approx(0.45, abs=0.01)


def test_tank_filter_excludes_pump10_zero_duration_and_flags_empty_tank(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    tank1 = SolutionTanks.query.filter_by(tank_id=1).first()
    tank1.current_volume_ml = 100.0
    tank2 = SolutionTanks.query.filter_by(tank_id=2).first()
    tank2.current_volume_ml = 0.0
    db.session.add_all([
        # Must NOT match Pump 1 filter
        PumpLog(pump_name="Pump 10 (Auxiliary)", duration=5000.0, trigger_type="Manual", timestamp=now - timedelta(hours=1)),
        # Zero/negative duration must be ignored
        PumpLog(pump_name="Pump 1 (Nutrients A)", duration=0.0, trigger_type="Manual", timestamp=now - timedelta(hours=1)),
    ])
    db.session.commit()

    with patch('insight_engine._load_pump_flow_rates', return_value={1: 1.0, 2: 1.0, 3: 1.0, 4: 1.0}):
        engine._evaluate_rules()

    assert ProactiveInsight.query.filter_by(rule_key="TANK_DEPLETION_1").count() == 0
    empty_ins = ProactiveInsight.query.filter_by(rule_key="TANK_DEPLETION_2").first()
    assert empty_ins is not None
    assert empty_ins.severity == "DANGER"
    assert "Tank Empty" in empty_ins.title
    payload = json.loads(empty_ins.action_payload)
    assert payload["evidence"]["current_volume_ml"] == 0.0
    assert payload["reasoning"]


def test_apply_action_validation_idempotency_live_limits_and_finite_baseline(env):
    client = env
    now = datetime.utcnow()

    # Invalid pump_id rejected (400)
    bad_fault = ProactiveInsight(
        rule_key="ABNORMAL_ACID_BASE_USAGE_9",
        severity="DANGER",
        title="Bad fault",
        message="msg",
        action_type="RESET_FAULT",
        action_payload=json.dumps({"pump_id": 99}),
    )
    db.session.add(bad_fault)
    db.session.commit()
    assert client.post(f"/api/insights/{bad_fault.id}/apply_action").status_code == 400

    # Valid EC suggestion applied relative to live SensorLimits even if payload was stale
    ins = ProactiveInsight(
        rule_key="HUNGRY_PLANTS",
        severity="INFO",
        title="Heavy Feeding Activity",
        message="msg",
        action_type="SUGGEST_EC_TRIAL",
        action_payload=json.dumps({
            "delta_ec": 0.1,
            "suggested_min": 0.5,
            "suggested_max": 0.9,
            "trial_hours": 24,
            "evidence": {"ec_delta_1h": -0.22},
        }),
    )
    # Seed bad inf/out-of-range latest row so finite/range check guards baseline
    db.session.add(ins)
    db.session.add(TDSData(tds_value=float('inf'), date=now, archived=False))
    db.session.add(PHData(ph_value=19.5, timestamp=now, archived=False))
    db.session.commit()

    # Invalid decision rejected (400)
    assert client.post(f"/api/insights/{ins.id}/apply_action", json={"decision": "yolo"}).status_code == 400

    # Live limits are 1.0–1.6 -> +0.1 = 1.1–1.7 (ignores stale suggested_min=0.5)
    res = client.post(f"/api/insights/{ins.id}/apply_action", json={"decision": "apply"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["limits"]["min"] == pytest.approx(1.1)
    assert body["limits"]["max"] == pytest.approx(1.7)
    assert body["trial"]["baseline_ec"] is None
    assert body["trial"]["baseline_ph"] is None
    assert body["trial"]["evidence"]["insight_evidence"]["ec_delta_1h"] == -0.22

    # Double-click on already-read insight returns 409
    assert client.post(f"/api/insights/{ins.id}/apply_action", json={"decision": "apply"}).status_code == 409

    # Decrease hint with decision="apply" applies negative delta
    dec_ins = ProactiveInsight(
        rule_key="EC_TRIAL_COMPLETE",
        severity="WARNING",
        title="Decrease Suggested",
        message="msg",
        action_type="EVALUATE_EC_TRIAL",
        action_payload=json.dumps({"delta_ec": -0.1, "recommendation": "decrease", "trial_hours": 24}),
    )
    db.session.add(dec_ins)
    db.session.commit()
    res_dec = client.post(f"/api/insights/{dec_ins.id}/apply_action", json={"decision": "apply"})
    assert res_dec.status_code == 200
    assert res_dec.get_json()["limits"]["min"] == pytest.approx(1.0)
    assert res_dec.get_json()["limits"]["max"] == pytest.approx(1.6)

    # Boundary rejection when already at min=0.2, max=0.3 and trying to decrease
    tds_lim = SensorLimits.query.filter_by(sensor_type="tds").first()
    tds_lim.min_value = 0.2
    tds_lim.max_value = 0.3
    bound_ins = ProactiveInsight(
        rule_key="EC_TRIAL_COMPLETE",
        severity="WARNING",
        title="Lower bound",
        message="msg",
        action_type="EVALUATE_EC_TRIAL",
        action_payload=json.dumps({"delta_ec": -0.1, "recommendation": "decrease", "trial_hours": 24}),
    )
    db.session.add(bound_ins)
    db.session.commit()
    assert client.post(f"/api/insights/{bound_ins.id}/apply_action", json={"decision": "decrease"}).status_code == 409


def test_mode_switch_cancels_active_trial_both_directions(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    _seed_feeding_trend(now, ec_before=1.4, ec_now=1.4)

    # auto -> manual cancels autonomous trial
    t_auto = EcTrial(
        mode="autonomous", status="active",
        base_min_ec=1.0, base_max_ec=1.4, trial_min_ec=1.1, trial_max_ec=1.5,
        delta_ec=0.1, trial_hours=24, started_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=23),
    )
    status = PlantStageStatus.query.first()
    status.state = False
    db.session.add(t_auto)
    db.session.commit()
    engine._evaluate_rules()
    db.session.refresh(t_auto)
    assert t_auto.status == "cancelled"

    # manual -> auto cancels manual trial
    t_man = EcTrial(
        mode="manual", status="active",
        base_min_ec=1.0, base_max_ec=1.4, trial_min_ec=1.1, trial_max_ec=1.5,
        delta_ec=0.1, trial_hours=24, started_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=23),
    )
    status.state = True
    db.session.add(t_man)
    db.session.commit()
    engine._evaluate_rules()
    db.session.refresh(t_man)
    assert t_man.status == "cancelled"
    assert EventLog.query.filter_by(event_id="EC_TRIAL_CANCELLED").count() == 2


def test_autonomous_trial_step_up_caps_at_offset_and_hard_max(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    status = PlantStageStatus.query.first()
    status.state = True
    db.session.commit()

    # Step 1 -> +0.2 offset allowed -> extends trial
    t1 = EcTrial(
        mode="autonomous", status="active",
        base_min_ec=1.0, base_max_ec=1.4, trial_min_ec=1.1, trial_max_ec=1.5,
        delta_ec=0.1, trial_hours=24, baseline_ec=1.3, baseline_ph=6.0,
        started_at=now - timedelta(hours=25), ends_at=now - timedelta(minutes=5),
    )
    db.session.add(t1)
    _seed_feeding_trend(now, ec_before=1.48, ec_now=1.30, ph_before=6.0, ph_now=6.02)
    engine._evaluate_rules()
    db.session.refresh(t1)
    assert t1.status == "completed" and t1.outcome == "increase"
    t2 = EcTrial.query.filter_by(mode="autonomous", status="active").first()
    assert t2 is not None and t2.trial_min_ec == pytest.approx(1.2) and t2.trial_max_ec == pytest.approx(1.6)
    assert EventLog.query.filter_by(event_id="EC_TRIAL_EXTENDED").count() == 1

    # Already at +0.2 offset -> must HOLD instead of stepping to +0.3
    t2.started_at = now - timedelta(hours=25)
    t2.ends_at = now - timedelta(minutes=5)
    db.session.commit()
    engine._evaluate_rules()
    db.session.refresh(t2)
    assert t2.status == "completed" and t2.outcome == "keep"
    assert EcTrial.query.filter_by(mode="autonomous", status="active").count() == 0
    assert EventLog.query.filter_by(event_id="EC_TRIAL_COMPLETED").count() == 1

    # Already at HARD_MAX_TRIAL_EC (3.5) -> zero-delta trial suppressed
    with patch.object(engine, "_get_active_ec_range", return_value=(3.4, 3.5)):
        engine._hungry_confirm_count = AUTO_CONFIRM_CYCLES_REQUIRED - 1
        engine._evaluate_rules()
    assert EcTrial.query.filter_by(mode="autonomous", status="active").count() == 0
    sup = EventLog.query.filter_by(event_id="INSIGHT_SUPPRESSED").order_by(EventLog.id.desc()).first()
    assert json.loads(sup.details_json)["reason"] == "max_trial_ec_reached"

    # Manual mode at HARD_MAX_TRIAL_EC (3.5) also suppresses bogus +0.1 suggestion
    status.state = False
    db.session.commit()
    with patch.object(engine, "_get_active_ec_range", return_value=(3.4, 3.5)):
        engine._evaluate_rules()
    assert ProactiveInsight.query.filter_by(rule_key="HUNGRY_PLANTS").count() == 0


def test_pretrial_ph_drift_does_not_abort_new_manual_trial_and_none_ends_at(env):
    engine = InsightEngine()
    now = datetime.utcnow()
    # Brand-new manual trial (0.1h elapsed) with huge 4h pre-trial pH drift must NOT abort
    trial = EcTrial(
        mode="manual", status="active",
        base_min_ec=1.0, base_max_ec=1.6, trial_min_ec=1.1, trial_max_ec=1.7,
        delta_ec=0.1, trial_hours=24, baseline_ec=1.3, baseline_ph=6.0,
        started_at=now - timedelta(minutes=6), ends_at=now + timedelta(hours=23, minutes=54),
    )
    db.session.add(trial)
    _seed_feeding_trend(now, ec_before=1.4, ec_now=1.38, ph_before=5.2, ph_now=6.0)
    engine._evaluate_rules()
    db.session.refresh(trial)
    assert trial.status == "active"

    # Null ends_at (transient instance) must not raise TypeError
    transient = EcTrial(
        mode="manual", status="active",
        base_min_ec=1.0, base_max_ec=1.6, trial_min_ec=1.1, trial_max_ec=1.7,
        delta_ec=0.1, trial_hours=24, baseline_ec=1.3, baseline_ph=6.0,
        started_at=now - timedelta(minutes=6), ends_at=None,
    )
    engine._evaluate_active_trial(
        now, transient,
        {"avg": 1.38, "count": 1, "min": 1.38, "max": 1.38},
        {"avg": 6.0, "count": 1, "min": 6.0, "max": 6.0},
        -0.02, 0.8, False,
    )
    assert transient.status == "active"

    # After 1h elapsed with > 0.5 pH drift from baseline -> early warning emitted
    trial.started_at = now - timedelta(hours=1)
    trial.ends_at = now + timedelta(hours=23)
    PHData.query.delete()
    db.session.add(PHData(ph_value=6.0, timestamp=now - timedelta(hours=4, minutes=5), archived=False))
    db.session.add(PHData(ph_value=6.65, timestamp=now - timedelta(minutes=5), archived=False))
    db.session.commit()
    engine._evaluate_rules()
    db.session.refresh(trial)
    assert trial.status == "completed" and trial.outcome == "decrease"
    assert EventLog.query.filter_by(event_id="EC_TRIAL_WARNING").count() == 1


def test_expired_autonomous_trial_ignored_by_dosing(env):
    status = PlantStageStatus.query.first()
    status.state = True
    status.plant_name = "Green Chilli"
    status.cycle_start_date = datetime.utcnow() - timedelta(days=2)
    db.session.add(EcTrial(
        mode="autonomous", status="active",
        base_min_ec=1.0, base_max_ec=1.6, trial_min_ec=1.4, trial_max_ec=1.8,
        delta_ec=0.4, trial_hours=24,
        started_at=datetime.utcnow() - timedelta(hours=25),
        ends_at=datetime.utcnow() - timedelta(minutes=5),
    ))
    db.session.commit()

    captured = {}
    def _fake_async(ph, tds, l_ph, l_tds):
        captured["min"] = l_tds.min_value
        captured["max"] = l_tds.max_value

    dosing.live_ph_data.clear()
    dosing.live_tds_data.clear()
    dosing.live_ph_data.extend([{"value": 5.8, "status": "OK", "is_drain_cycle": False}])
    dosing.live_tds_data.extend([{"value": 0.9, "status": "OK", "is_drain_cycle": False}])
    dosing.last_dosing_time = 0.0
    dosing.is_dosing_active = False

    with patch('dosing._async_dosing', side_effect=_fake_async), \
         patch('dosing.threading.Thread') as mock_th:
        mock_th.side_effect = lambda target, args=(), daemon=True: MagicMock(start=lambda: target(*args))
        dosing.check_and_adjust_sensors()

    assert captured["min"] == pytest.approx(1.0)
    assert captured["max"] == pytest.approx(1.6)


def test_dosing_resamples_ec_after_ph_zero_range_and_calibration_proof(env):
    class Lim:
        def __init__(self, lo, hi, act=True):
            self.min_value, self.max_value, self.is_active = lo, hi, act

    cfg = {
        "reservoir_volume_l": 50.0,
        "pump_flow_rate_ml_per_sec": 1.0,
        "nutrient_ml_per_l_per_ec": 2.0,
        "max_dose_time_sec": 100.0,
        "MAX_EC_SHIFT": 0.5,
        "nutrient_gap_seconds": 0.0,
    }
    # After pH UP actually doses this cycle, live EC already recovered above min_value (1.05 >= 1.0) -> skip nutrients
    dosing.live_tds_data.clear()
    dosing.live_tds_data.append({"value": 1.05, "status": "OK", "is_drain_cycle": False})
    logged = []
    with patch('os.path.exists', return_value=True), \
         patch('builtins.open', MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock(read=MagicMock(return_value=json.dumps(cfg))))))), \
         patch('hal.pump_start'), \
         patch('hal.pump_stop'), \
         patch('time.sleep'), \
         patch('dosing.log_event'), \
         patch('dosing.check_tank_has_solution_permission', return_value=True), \
         patch('dosing.log_pump_action', side_effect=lambda pid, dur, *a, **kw: logged.append((pid, dur))):
        dosing._async_dosing(ph_val=5.2, tds_val=0.80, l_ph=Lim(5.5, 6.2, True), l_tds=Lim(1.0, 1.0, True))
    assert [p for p, _ in logged] == [3]

    # Calibration ±25% dampening + structured EventLog details_json
    dosing._last_ec_prediction = {"pre_val": 1.0, "actual_ml": 200.0, "reservoir_vol": 50.0, "time": 0.0}
    cfg_eval = {"nutrient_ml_per_l_per_ec": 2.0, "cooldown_minutes": 15.0}
    # empirical = 200 / (0.1 * 50) = 40.0 -> blended = 1.4 + 12.0 = 13.4 -> dampened to 2.0 * 1.25 = 2.5
    cal_logs = []
    with patch('dosing.save_system_config'), \
         patch('dosing.log_event', side_effect=lambda eid, cat, msg, det=None: cal_logs.append((eid, det))), \
         patch('dosing.live_tds_data', []):
        dosing._evaluate_last_dose(1.10, 6.0, cfg_eval)
    assert cfg_eval["nutrient_ml_per_l_per_ec"] == pytest.approx(2.5)
    assert cal_logs and cal_logs[0][0] == "DOSING_CALIBRATION"
    assert cal_logs[0][1]["dampened_from_raw"] is True
    assert cal_logs[0][1]["new_factor"] == pytest.approx(2.5)


def test_daily_digest_includes_data_proof_snippets(env):
    now = datetime.utcnow()
    db.session.add(ProactiveInsight(
        rule_key="HUNGRY_PLANTS",
        severity="INFO",
        title="Heavy Feeding Activity",
        message="Plants absorbing EC fast",
        action_payload=json.dumps({
            "reasoning": "Zero pump runs in 90m.",
            "evidence": {"ec_delta_1h": -0.22, "ph_delta_4h": 0.03},
        }),
        is_read=False,
        created_at=now - timedelta(hours=1),
    ))
    db.session.commit()

    with patch('routes.sensor_monitor.send_report', return_value=(True, "OK")) as mock_send, \
         patch('routes.generate_pdf_report_bytes', return_value=b"pdf"):
        _async_send_report_email_worker(app, include_ml_analysis=False)

    body_text = mock_send.call_args[0][1]
    html_body = mock_send.call_args[1]["html_body"]
    assert "[Data: ec_delta_1h=-0.22, ph_delta_4h=0.03]" in body_text
    assert "[Data: ec_delta_1h=-0.22, ph_delta_4h=0.03]" in html_body
