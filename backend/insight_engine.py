import json
import math
import os
import time
import threading
import traceback
from datetime import datetime, timedelta

from config import db, app
from models import (
    PHData,
    TDSData,
    TemperatureHumidityData,
    ProactiveInsight,
    PlantStageStatus,
    PumpLog,
    SolutionTanks,
    EventLog,
    SensorLimits,
    EcTrial,
)

# Conservative hit-and-trial constants
EC_TRIAL_STEP = 0.1
MAX_AUTO_EC_OFFSET = 0.2
HARD_MAX_TRIAL_EC = 3.5
HARD_MIN_TRIAL_EC = 0.2
DEFAULT_TRIAL_HOURS = 24
AUTO_CONFIRM_CYCLES_REQUIRED = 3  # 3 consecutive 15-min evaluations (~45 min sustained feeding)
STEP_DROP_TOP_OFF_THRESHOLD = 0.35
TANK_DEPLETION_WARN_DAYS = 2.0
ABNORMAL_PH_USAGE_ML = 50.0


def _is_valid_finite(val, min_val=None, max_val=None):
    """Return True if val is a real finite number within optional bounds (excluding bool)."""
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    f = float(val)
    if math.isnan(f) or math.isinf(f):
        return False
    if min_val is not None and f < min_val:
        return False
    if max_val is not None and f > max_val:
        return False
    return True


def _load_pump_flow_rates():
    """Load configured pump flow rates (mL/s) from system_config.json safely."""
    default_rate = 37.0 / 60.0
    rates = {1: default_rate, 2: default_rate, 3: default_rate, 4: default_rate}
    try:
        if os.path.exists("system_config.json"):
            with open("system_config.json", "r", encoding="utf-8") as f:
                cfg = json.load(f)
            base = float(cfg.get("pump_flow_rate_ml_per_sec", default_rate))
            if not _is_valid_finite(base, 0.001, 100.0):
                base = default_rate
            pumps = cfg.get("pumps", {}) if isinstance(cfg.get("pumps"), dict) else {}
            for pid in (1, 2, 3, 4):
                p_cfg = pumps.get(str(pid), {}) if isinstance(pumps.get(str(pid)), dict) else {}
                val = float(p_cfg.get("flow_rate_ml_per_sec", base))
                if _is_valid_finite(val, 0.001, 100.0):
                    rates[pid] = val
    except Exception:
        pass
    return rates


class InsightEngine:
    def __init__(self):
        self.running = False
        self.thread = None
        self._hungry_confirm_count = 0

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._engine_loop, daemon=True)
            self.thread.start()
            print("INFO: InsightEngine started.")

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)

    def _engine_loop(self):
        time.sleep(60)
        while self.running:
            try:
                with app.app_context():
                    self._evaluate_rules()
            except Exception as e:
                print(f"ERROR: InsightEngine encountered an exception: {e}")
                traceback.print_exc()

            for _ in range(15 * 60):
                if not self.running:
                    break
                time.sleep(1)

    def _get_window_stats(self, model, column, start_time, end_time, min_valid=None, max_valid=None):
        """Fetch filtered finite non-archived samples and compute avg/min/max/count for audit proof."""
        time_col = model.timestamp if model == PHData else model.date
        rows = db.session.query(column).filter(
            time_col >= start_time,
            time_col <= end_time,
            model.archived == False,
        ).all()
        vals = [float(r[0]) for r in rows if _is_valid_finite(r[0], min_valid, max_valid)]
        if not vals:
            return {"avg": None, "count": 0, "min": None, "max": None}
        return {
            "avg": sum(vals) / len(vals),
            "count": len(vals),
            "min": round(min(vals), 3),
            "max": round(max(vals), 3),
        }

    def _is_ec_drop_explained_by_activity(self, now):
        """Return (is_explained, reason, proof_dict) if drain cycle, pump runs, invalid EC, or step drops explain an EC fall."""
        proof = {
            "drain_cycle_active": False,
            "recent_pump_runs_90m": 0,
            "recent_pump_names": [],
            "max_step_drop_2h": 0.0,
            "invalid_ec_samples_2h": 0,
        }
        try:
            import sensors
            if getattr(sensors, "circulation_tracker", None) is not None and sensors.circulation_tracker.is_drain_cycle:
                proof["drain_cycle_active"] = True
                return True, "drain_cycle", proof
        except Exception:
            pass

        cutoff_90m = now - timedelta(minutes=90)
        try:
            recent_pumps = PumpLog.query.filter(
                PumpLog.timestamp >= cutoff_90m,
                PumpLog.archived == False,
                PumpLog.duration > 0,
            ).all()
            if recent_pumps:
                proof["recent_pump_runs_90m"] = len(recent_pumps)
                proof["recent_pump_names"] = sorted({str(p.pump_name) for p in recent_pumps})
                return True, f"recent_pump:{proof['recent_pump_names'][0]}", proof
        except Exception:
            pass

        cutoff_2h = now - timedelta(hours=2)
        try:
            recent_ec = TDSData.query.filter(
                TDSData.date >= cutoff_2h,
                TDSData.archived == False,
            ).order_by(TDSData.date.asc()).all()
            valid_series = []
            for row in recent_ec:
                v = row.tds_value
                if not _is_valid_finite(v, 0.001, 10.0):
                    proof["invalid_ec_samples_2h"] += 1
                    continue
                valid_series.append(float(v))
            max_drop = 0.0
            for i in range(1, len(valid_series)):
                drop = valid_series[i - 1] - valid_series[i]
                if drop > max_drop:
                    max_drop = drop
            proof["max_step_drop_2h"] = round(max_drop, 3)
            if max_drop >= STEP_DROP_TOP_OFF_THRESHOLD:
                return True, f"step_drop:{max_drop:.2f}", proof
        except Exception:
            pass

        return False, None, proof

    def _get_active_ec_range(self, is_auto_mode):
        """Resolve the current effective base EC (min, max) range cleanly."""
        if is_auto_mode:
            try:
                from grow_cycle_helper import get_active_grow_cycle_details
                details = get_active_grow_cycle_details()
                ec_lim = (details or {}).get("limits", {}).get("ec", {}) if isinstance(details, dict) else {}
                if _is_valid_finite(ec_lim.get("min"), 0.0, 10.0) and _is_valid_finite(ec_lim.get("max"), 0.0, 10.0):
                    return float(ec_lim["min"]), float(ec_lim["max"])
            except Exception:
                pass
        tds_row = SensorLimits.query.filter_by(sensor_type="tds").first()
        if tds_row and _is_valid_finite(tds_row.min_value, 0.0, 10.0) and _is_valid_finite(tds_row.max_value, 0.0, 10.0):
            return float(tds_row.min_value), float(tds_row.max_value)
        return None, None

    def _check_tank_consumption(self, now):
        """Forecast tank depletion and detect abnormal 24h acid/base consumption without pH movement."""
        depletion_active = {}
        abnormal_ph_active = {}
        flow_rates = _load_pump_flow_rates()
        cutoff_24h = now - timedelta(hours=24)

        try:
            tanks = SolutionTanks.query.all()
        except Exception:
            return depletion_active, abnormal_ph_active

        ph_start = self._get_window_stats(PHData, PHData.ph_value, cutoff_24h, cutoff_24h + timedelta(hours=2), 0.01, 14.0)
        ph_end = self._get_window_stats(PHData, PHData.ph_value, now - timedelta(hours=2), now, 0.01, 14.0)
        ph_net_24h = (ph_end["avg"] - ph_start["avg"]) if (ph_start["avg"] is not None and ph_end["avg"] is not None) else None

        for tank in tanks:
            tid = int(tank.tank_id)
            try:
                logs_24h = PumpLog.query.filter(
                    (PumpLog.pump_name.like(f"Pump {tid} (%") | (PumpLog.pump_name == f"Pump {tid}")),
                    PumpLog.timestamp >= cutoff_24h,
                    PumpLog.archived == False,
                    PumpLog.duration > 0,
                ).all()
            except Exception:
                logs_24h = []

            total_sec = sum(float(l.duration) for l in logs_24h if _is_valid_finite(l.duration, 0.0))
            run_count = len(logs_24h)
            rate = flow_rates.get(tid, 37.0 / 60.0)
            daily_ml = total_sec * rate
            cur_vol = float(tank.current_volume_ml or 0.0)
            cap_vol = float(tank.capacity_ml or 0.0)

            dep_key = f"TANK_DEPLETION_{tid}"
            if cur_vol <= 0.0:
                depletion_active[dep_key] = True
                evidence = {
                    "tank_id": tid,
                    "current_volume_ml": round(cur_vol, 1),
                    "capacity_ml": round(cap_vol, 1),
                    "daily_ml_used": round(daily_ml, 1),
                    "pump_runs_24h": run_count,
                }
                self._generate_insight(
                    dep_key,
                    "DANGER",
                    f"Tank Empty: {tank.name}",
                    f"{tank.name} is empty (0 / {cap_vol:.0f} mL). Dosing is blocked until refilled.",
                    action_type="GO_TO_TANKS",
                    action_payload={
                        "tank_id": tid,
                        "tank_name": tank.name,
                        "days_left": 0.0,
                        "daily_ml": round(daily_ml, 1),
                        "reasoning": f"Tank volume reached 0 mL with {run_count} pump activation(s) logged over the past 24h.",
                        "evidence": evidence,
                    },
                )
            elif daily_ml > 0:
                days_left = cur_vol / daily_ml
                if days_left <= TANK_DEPLETION_WARN_DAYS:
                    depletion_active[dep_key] = True
                    hours_left = days_left * 24.0
                    eta_str = f"~{hours_left:.0f} hour(s)" if days_left < 1.0 else f"~{days_left:.1f} day(s)"
                    evidence = {
                        "tank_id": tid,
                        "current_volume_ml": round(cur_vol, 1),
                        "capacity_ml": round(cap_vol, 1),
                        "daily_ml_used": round(daily_ml, 1),
                        "flow_rate_ml_per_s": round(rate, 3),
                        "pump_runs_24h": run_count,
                        "days_left": round(days_left, 2),
                    }
                    self._generate_insight(
                        dep_key,
                        "WARNING",
                        f"Low Tank Forecast: {tank.name}",
                        (
                            f"{tank.name} ({cur_vol:.0f} / {cap_vol:.0f} mL) will run empty in {eta_str} "
                            f"at the past 24h dosing rate ({daily_ml:.1f} mL/day). Refill soon."
                        ),
                        action_type="GO_TO_TANKS",
                        action_payload={
                            "tank_id": tid,
                            "tank_name": tank.name,
                            "days_left": round(days_left, 2),
                            "daily_ml": round(daily_ml, 1),
                            "reasoning": f"Projected empty in {eta_str} based on {run_count} run(s) ({total_sec:.1f}s × {rate:.3f} mL/s = {daily_ml:.1f} mL/24h).",
                            "evidence": evidence,
                        },
                    )
                elif cap_vol > 0 and (days_left > 3.0 or cur_vol >= cap_vol * 0.8):
                    depletion_active[dep_key] = False
            elif cap_vol > 0 and cur_vol >= cap_vol * 0.8:
                depletion_active[dep_key] = False

            if tid in (3, 4):
                abn_key = f"ABNORMAL_ACID_BASE_USAGE_{tid}"
                cutoff_6h = now - timedelta(hours=6)
                recent_hw_event = EventLog.query.filter(
                    EventLog.event_id.in_(["HARDWARE_FAULT_SUSPECTED", "CALIBRATION_SKIP_NO_MOVEMENT"]),
                    EventLog.message.ilike(f"%{tank.name}%"),
                    EventLog.timestamp >= cutoff_6h,
                    EventLog.archived == False,
                ).first()

                no_ph_response = (
                    (tid == 3 and (ph_net_24h is None or ph_net_24h < 0.15))
                    or (tid == 4 and (ph_net_24h is None or ph_net_24h > -0.15))
                )
                if daily_ml >= ABNORMAL_PH_USAGE_ML and (no_ph_response or recent_hw_event is not None):
                    abnormal_ph_active[abn_key] = True
                    delta_desc = f"{ph_net_24h:+.2f}" if ph_net_24h is not None else "N/A"
                    evidence = {
                        "pump_id": tid,
                        "daily_ml_used": round(daily_ml, 1),
                        "total_runtime_s_24h": round(total_sec, 1),
                        "pump_runs_24h": run_count,
                        "ph_net_24h": round(ph_net_24h, 3) if ph_net_24h is not None else None,
                        "ph_samples_start": ph_start["count"],
                        "ph_samples_end": ph_end["count"],
                        "recent_hw_fault": recent_hw_event.event_id if recent_hw_event else None,
                    }
                    self._generate_insight(
                        abn_key,
                        "DANGER",
                        f"Abnormal {tank.name} Usage",
                        (
                            f"Pump {tid} ({tank.name}) used {daily_ml:.1f} mL over the past 24h "
                            f"with minimal pH shift (net 24h pH delta: {delta_desc}). "
                            f"Inspect tubing for airlocks, leaks, or weak/empty solution."
                        ),
                        action_type="RESET_FAULT",
                        action_payload={
                            "pump_id": tid,
                            "tank_name": tank.name,
                            "daily_ml": round(daily_ml, 1),
                            "reasoning": (
                                f"Consumed {daily_ml:.1f} mL (>= {ABNORMAL_PH_USAGE_ML:.0f} mL threshold) "
                                f"with net pH delta {delta_desc}"
                                + (f" and fault event {recent_hw_event.event_id}." if recent_hw_event else ".")
                            ),
                            "evidence": evidence,
                        },
                    )
                elif daily_ml < ABNORMAL_PH_USAGE_ML and recent_hw_event is None:
                    abnormal_ph_active[abn_key] = False

        return depletion_active, abnormal_ph_active

    def _auto_resolve_insights(self, now, resolve_map, resolve_reasons=None):
        """Automatically mark active insights read once their triggering condition clears and log why."""
        if not resolve_map:
            return
        resolve_reasons = resolve_reasons or {}
        active = ProactiveInsight.query.filter_by(is_read=False).all()
        changed = False
        for insight in active:
            rk = insight.rule_key
            if not rk:
                title_lower = (insight.title or "").lower()
                if "heavy feeding" in title_lower:
                    rk = "HUNGRY_PLANTS"
                elif "evaporation" in title_lower:
                    rk = "HOT_DRY_ENV"
                elif "lockout" in title_lower:
                    rk = "NUTRIENT_LOCKOUT"
                elif "rapid ph drop" in title_lower:
                    rk = "ROOT_BACTERIA"
            if rk in resolve_map and resolve_map[rk] is True:
                insight.is_read = True
                insight.resolved_at = now
                changed = True
                reason = resolve_reasons.get(rk, "Condition returned to normal bounds.")
                self._log_event(
                    "INSIGHT_AUTO_RESOLVED",
                    "INFO",
                    f"Auto-resolved '{insight.title}': {reason}",
                    {"insight_id": insight.id, "rule_key": rk, "reason": reason},
                )
        if changed:
            db.session.commit()

    def _log_event(self, event_id, category, message, details=None):
        try:
            details_json = json.dumps(details) if details is not None else None
            db.session.add(EventLog(event_id=event_id, category=category, message=message, details_json=details_json))
            db.session.commit()
        except Exception:
            db.session.rollback()

    def _evaluate_active_trial(self, now, trial, ec_now_stats, ph_now_stats, ec_delta_1h, ph_delta_4h, is_auto_mode):
        """Evaluate an active autonomous or manual EC trial for mode mismatch, early abort, or completion."""
        # Cancel stale trial cleanly if grower switched operating mode mid-trial
        if (trial.mode == "autonomous" and not is_auto_mode) or (trial.mode == "manual" and is_auto_mode):
            reason = f"System switched from {trial.mode} to {'autonomous' if is_auto_mode else 'manual'} mode."
            trial.status = "cancelled"
            trial.outcome_note = reason
            db.session.commit()
            self._log_event(
                "EC_TRIAL_CANCELLED", "INFO",
                f"Cancelled active {trial.mode} EC trial #{trial.id}: {reason}",
                {"trial_id": trial.id, "mode": trial.mode, "reason": reason},
            )
            return

        ec_now_avg = ec_now_stats["avg"]
        ph_now_avg = ph_now_stats["avg"]
        elapsed_h = (now - trial.started_at).total_seconds() / 3600.0 if trial.started_at else 0.0

        ec_2h_stats = self._get_window_stats(TDSData, TDSData.tds_value, now - timedelta(hours=2), now, 0.001, 10.0)
        stuck_high = ec_2h_stats["avg"] is not None and ec_2h_stats["avg"] >= trial.trial_max_ec and elapsed_h >= 2.0

        # Compare pH drift against trial baseline once settled >= 0.5h (avoids aborting on pre-trial drift)
        ph_drift_from_baseline = (
            abs(ph_now_avg - float(trial.baseline_ph))
            if (trial.baseline_ph is not None and ph_now_avg is not None)
            else abs(ph_delta_4h)
        )
        severe_ph_drift = elapsed_h >= 0.5 and ph_drift_from_baseline > 0.5

        eval_evidence = {
            "trial_id": trial.id,
            "mode": trial.mode,
            "elapsed_hours": round(elapsed_h, 2),
            "trial_hours": trial.trial_hours,
            "baseline_ec": trial.baseline_ec,
            "baseline_ph": trial.baseline_ph,
            "ec_now_avg": round(ec_now_avg, 3),
            "ec_now_samples": ec_now_stats["count"],
            "ec_2h_avg": round(ec_2h_stats["avg"], 3) if ec_2h_stats["avg"] is not None else None,
            "ec_delta_1h": round(ec_delta_1h, 3),
            "ph_now_avg": round(ph_now_avg, 3),
            "ph_delta_4h": round(ph_delta_4h, 3),
            "ph_drift_from_baseline": round(ph_drift_from_baseline, 3),
        }

        if stuck_high or severe_ph_drift:
            reason = (
                f"EC stayed high ({ec_2h_stats['avg']:.2f} >= {trial.trial_max_ec:.2f} over {ec_2h_stats['count']} samples)"
                if stuck_high
                else f"pH drifted {ph_drift_from_baseline:.2f} from baseline (4h delta {ph_delta_4h:+.2f})"
            )
            trial.evidence_json = json.dumps(eval_evidence)
            if trial.mode == "autonomous" and is_auto_mode:
                trial.status = "reverted"
                trial.outcome = "revert"
                trial.outcome_note = f"Auto-reverted early after {elapsed_h:.1f}h: {reason}."
                db.session.commit()
                self._log_event(
                    "EC_TRIAL_REVERTED", "WARNING",
                    f"Autonomous EC trial #{trial.id} reverted to {trial.base_min_ec:.2f}-{trial.base_max_ec:.2f}: {reason}.",
                    eval_evidence,
                )
                self._generate_insight(
                    "EC_TRIAL_REVERTED",
                    "WARNING",
                    "Autonomous EC Trial Reverted",
                    f"Reverted EC target back to {trial.base_min_ec:.2f}–{trial.base_max_ec:.2f} mS/cm because {reason}.",
                    action_payload={"reasoning": f"Early safety abort triggered: {reason}.", "evidence": eval_evidence},
                )
            else:
                trial.status = "completed"
                trial.outcome = "decrease"
                trial.outcome_note = f"Early warning after {elapsed_h:.1f}h: {reason}. Recommend stepping EC back down."
                db.session.commit()
                sug_min = round(max(HARD_MIN_TRIAL_EC, trial.trial_min_ec - EC_TRIAL_STEP), 2)
                sug_max = round(max(sug_min + 0.1, trial.trial_max_ec - EC_TRIAL_STEP), 2)
                self._log_event(
                    "EC_TRIAL_WARNING", "WARNING",
                    f"Manual EC trial #{trial.id} flagged stress: {reason}.",
                    eval_evidence,
                )
                self._generate_insight(
                    "EC_TRIAL_COMPLETE",
                    "WARNING",
                    "EC Trial Review: Decrease Suggested",
                    (
                        f"Your {trial.trial_hours}h EC trial ({trial.trial_min_ec:.2f}–{trial.trial_max_ec:.2f} mS/cm) "
                        f"flagged stress: {reason}. Recommend decreasing EC by {EC_TRIAL_STEP:.1f} mS/cm."
                    ),
                    action_type="EVALUATE_EC_TRIAL",
                    action_payload={
                        "trial_id": trial.id,
                        "recommendation": "decrease",
                        "delta_ec": -EC_TRIAL_STEP,
                        "suggested_min": sug_min,
                        "suggested_max": sug_max,
                        "trial_hours": DEFAULT_TRIAL_HOURS,
                        "reasoning": f"Early safety check flagged: {reason}.",
                        "evidence": eval_evidence,
                    },
                )
            return

        if not trial.ends_at or now < trial.ends_at:
            return

        # Scheduled completion evaluation across trial window
        if ec_delta_1h < -0.05 and abs(ph_delta_4h) < 0.25:
            recommendation = "increase"
            delta_next = EC_TRIAL_STEP
            note = f"Plants kept absorbing EC heavily (1h delta {ec_delta_1h:+.2f}, pH delta {ph_delta_4h:+.2f})."
        elif ec_now_avg <= trial.trial_max_ec and abs(ph_delta_4h) < 0.35:
            recommendation = "keep"
            delta_next = 0.0
            note = f"EC balanced at {ec_now_avg:.2f} mS/cm (<= max {trial.trial_max_ec:.2f}) with stable pH ({ph_delta_4h:+.2f})."
        else:
            recommendation = "decrease"
            delta_next = -EC_TRIAL_STEP
            note = f"EC ran elevated ({ec_now_avg:.2f} vs max {trial.trial_max_ec:.2f}) or pH drifted ({ph_delta_4h:+.2f})."

        trial.evidence_json = json.dumps(eval_evidence)
        if trial.mode == "autonomous" and is_auto_mode:
            if recommendation == "decrease":
                trial.status = "reverted"
                trial.outcome = "revert"
                trial.outcome_note = note
                db.session.commit()
                self._log_event(
                    "EC_TRIAL_REVERTED", "WARNING",
                    f"Autonomous EC trial #{trial.id} reverted after {trial.trial_hours}h: {note}",
                    eval_evidence,
                )
                self._generate_insight(
                    "EC_TRIAL_COMPLETE",
                    "WARNING",
                    "Autonomous EC Trial Reverted",
                    f"After {trial.trial_hours}h, reverted EC to {trial.base_min_ec:.2f}–{trial.base_max_ec:.2f} mS/cm. {note}",
                    action_payload={"reasoning": note, "evidence": eval_evidence},
                )
            elif (
                recommendation == "increase"
                and (trial.trial_max_ec - trial.base_max_ec) + EC_TRIAL_STEP <= MAX_AUTO_EC_OFFSET + 1e-6
                and trial.trial_max_ec + EC_TRIAL_STEP <= HARD_MAX_TRIAL_EC + 1e-6
            ):
                trial.status = "completed"
                trial.outcome = "increase"
                trial.outcome_note = note
                next_min = round(trial.trial_min_ec + EC_TRIAL_STEP, 2)
                next_max = round(min(HARD_MAX_TRIAL_EC, trial.trial_max_ec + EC_TRIAL_STEP), 2)
                if next_min < next_max:
                    next_trial = EcTrial(
                        mode="autonomous",
                        status="active",
                        base_min_ec=trial.base_min_ec,
                        base_max_ec=trial.base_max_ec,
                        trial_min_ec=next_min,
                        trial_max_ec=next_max,
                        delta_ec=EC_TRIAL_STEP,
                        trial_hours=DEFAULT_TRIAL_HOURS,
                        baseline_ec=round(ec_now_avg, 2),
                        baseline_ph=round(ph_now_avg, 2),
                        evidence_json=json.dumps(eval_evidence),
                        started_at=now,
                        ends_at=now + timedelta(hours=DEFAULT_TRIAL_HOURS),
                    )
                    db.session.add(next_trial)
                    db.session.commit()
                    self._log_event(
                        "EC_TRIAL_EXTENDED", "INFO",
                        f"Autonomous EC trial stepped up to {next_min:.2f}-{next_max:.2f} for {DEFAULT_TRIAL_HOURS}h.",
                        {**eval_evidence, "next_min": next_min, "next_max": next_max},
                    )
                    self._generate_insight(
                        "EC_TRIAL_ACTIVE",
                        "INFO",
                        "Autonomous EC Trial Stepped Up",
                        f"{note} Running next conservative +{EC_TRIAL_STEP:.1f} mS/cm trial ({next_min:.2f}–{next_max:.2f}) for {DEFAULT_TRIAL_HOURS}h.",
                        action_payload={"reasoning": note, "evidence": eval_evidence},
                    )
                    return
                db.session.commit()
            else:
                trial.status = "completed"
                trial.outcome = "keep"
                trial.outcome_note = note
                db.session.commit()
                self._log_event(
                    "EC_TRIAL_COMPLETED", "INFO",
                    f"Autonomous EC trial #{trial.id} succeeded; holding {trial.trial_min_ec:.2f}-{trial.trial_max_ec:.2f}. {note}",
                    eval_evidence,
                )
                self._generate_insight(
                    "EC_TRIAL_COMPLETE",
                    "INFO",
                    "Autonomous EC Trial Succeeded",
                    f"Trial target {trial.trial_min_ec:.2f}–{trial.trial_max_ec:.2f} mS/cm performed well over {trial.trial_hours}h. {note}",
                    action_payload={"reasoning": note, "evidence": eval_evidence},
                )
        else:
            trial.status = "completed"
            trial.outcome = recommendation
            trial.outcome_note = note
            db.session.commit()
            label = {"keep": "Keep EC", "increase": "Increase Suggested", "decrease": "Decrease Suggested"}[recommendation]
            sug_min = round(max(HARD_MIN_TRIAL_EC, trial.trial_min_ec + delta_next), 2)
            sug_max = round(min(HARD_MAX_TRIAL_EC, max(sug_min + 0.1, trial.trial_max_ec + delta_next)), 2)
            self._log_event(
                "EC_TRIAL_COMPLETED", "INFO",
                f"Manual EC trial #{trial.id} completed -> recommend {recommendation}. {note}",
                {**eval_evidence, "recommendation": recommendation, "suggested_min": sug_min, "suggested_max": sug_max},
            )
            self._generate_insight(
                "EC_TRIAL_COMPLETE",
                "INFO" if recommendation != "decrease" else "WARNING",
                f"EC Trial Complete: {label}",
                (
                    f"Your {trial.trial_hours}h trial ({trial.trial_min_ec:.2f}–{trial.trial_max_ec:.2f} mS/cm) finished. "
                    f"{note} Suggested next range: {sug_min:.2f}–{sug_max:.2f} mS/cm."
                ),
                action_type="EVALUATE_EC_TRIAL",
                action_payload={
                    "trial_id": trial.id,
                    "recommendation": recommendation,
                    "delta_ec": delta_next,
                    "suggested_min": sug_min,
                    "suggested_max": sug_max,
                    "trial_hours": DEFAULT_TRIAL_HOURS,
                    "reasoning": note,
                    "evidence": eval_evidence,
                },
            )

    def _evaluate_rules(self):
        now = datetime.utcnow()
        one_hour_ago = now - timedelta(hours=1)
        four_hours_ago = now - timedelta(hours=4)

        depletion_map, abnormal_ph_map = self._check_tank_consumption(now)

        ec_now = self._get_window_stats(TDSData, TDSData.tds_value, now - timedelta(minutes=15), now, 0.001, 10.0)
        ec_1h = self._get_window_stats(TDSData, TDSData.tds_value, one_hour_ago - timedelta(minutes=15), one_hour_ago, 0.001, 10.0)
        ph_now = self._get_window_stats(PHData, PHData.ph_value, now - timedelta(minutes=15), now, 0.01, 14.0)
        ph_4h = self._get_window_stats(PHData, PHData.ph_value, four_hours_ago - timedelta(minutes=15), four_hours_ago, 0.01, 14.0)
        air_temp = self._get_window_stats(TemperatureHumidityData, TemperatureHumidityData.temperature, one_hour_ago, now, -20.0, 80.0)
        humidity = self._get_window_stats(TemperatureHumidityData, TemperatureHumidityData.humidity, one_hour_ago, now, 0.0, 100.0)

        resolve_map = {}
        resolve_reasons = {}
        for k, is_active in depletion_map.items():
            if not is_active:
                resolve_map[k] = True
                resolve_reasons[k] = "Tank volume refilled or projected days remaining exceeded 3 days."
        for k, is_active in abnormal_ph_map.items():
            if not is_active:
                resolve_map[k] = True
                resolve_reasons[k] = "24h acid/base consumption and hardware fault checks returned to normal."

        if None in (ec_now["avg"], ec_1h["avg"], ph_now["avg"], ph_4h["avg"]):
            self._auto_resolve_insights(now, resolve_map, resolve_reasons)
            return

        ec_delta_1h = ec_now["avg"] - ec_1h["avg"]
        ph_delta_4h = ph_now["avg"] - ph_4h["avg"]
        air_temp_avg = air_temp["avg"]
        humidity_avg = humidity["avg"]

        status_row = PlantStageStatus.query.first()
        is_auto_mode = bool(status_row and status_row.state)

        active_trial = EcTrial.query.filter_by(status="active").order_by(EcTrial.id.desc()).first()
        if active_trial is not None:
            self._evaluate_active_trial(now, active_trial, ec_now, ph_now, ec_delta_1h, ph_delta_4h, is_auto_mode)
            active_trial = EcTrial.query.filter_by(status="active").order_by(EcTrial.id.desc()).first()

        # Rule 1: Hot/Dry Environment
        hot_dry = (
            ec_delta_1h > 0.15
            and (air_temp_avg is not None and air_temp_avg > 28.0)
            and (humidity_avg is not None and humidity_avg < 45.0)
        )
        if hot_dry:
            ev1 = {
                "ec_delta_1h": round(ec_delta_1h, 3),
                "ec_now_avg": round(ec_now["avg"], 3),
                "ec_1h_avg": round(ec_1h["avg"], 3),
                "air_temp_1h_avg": round(air_temp_avg, 2),
                "humidity_1h_avg": round(humidity_avg, 2),
                "samples_ec": ec_now["count"],
            }
            self._generate_insight(
                "HOT_DRY_ENV",
                "WARNING",
                "High Evaporation Detected",
                "Plants are drinking water faster than nutrients due to high heat/low humidity. This concentrates the reservoir EC. Consider adding plain water or shading the plants.",
                action_payload={"reasoning": "EC rose > 0.15 mS/cm in 1h during hot (>28°C) and dry (<45% RH) conditions.", "evidence": ev1},
            )
        elif ec_delta_1h <= 0.05 or (air_temp_avg is not None and air_temp_avg <= 26.0) or (humidity_avg is not None and humidity_avg >= 55.0):
            resolve_map["HOT_DRY_ENV"] = True
            resolve_reasons["HOT_DRY_ENV"] = f"Conditions eased (EC delta {ec_delta_1h:+.2f}, air temp {air_temp_avg}, RH {humidity_avg})."

        # Rule 2: Hungry Plants (filtered against drain cycles, recent pump activity, and sudden top-off drops)
        hungry_raw = ec_delta_1h < -0.15 and abs(ph_delta_4h) < 0.2
        explained, explain_reason, activity_proof = self._is_ec_drop_explained_by_activity(now) if hungry_raw else (False, None, {})
        hungry_confirmed = hungry_raw and not explained

        if hungry_raw and explained:
            self._hungry_confirm_count = 0
            self._log_event(
                "INSIGHT_SUPPRESSED", "INFO",
                f"HUNGRY_PLANTS suppressed due to {explain_reason}.",
                {
                    "rule_key": "HUNGRY_PLANTS",
                    "reason": explain_reason,
                    "ec_delta_1h": round(ec_delta_1h, 3),
                    "ph_delta_4h": round(ph_delta_4h, 3),
                    **activity_proof,
                },
            )

        if hungry_confirmed:
            self._hungry_confirm_count += 1
            base_min, base_max = self._get_active_ec_range(is_auto_mode)
            feeding_evidence = {
                "ec_1h_avg": round(ec_1h["avg"], 3),
                "ec_now_avg": round(ec_now["avg"], 3),
                "ec_delta_1h": round(ec_delta_1h, 3),
                "ec_samples_now": ec_now["count"],
                "ec_samples_1h": ec_1h["count"],
                "ph_4h_avg": round(ph_4h["avg"], 3),
                "ph_now_avg": round(ph_now["avg"], 3),
                "ph_delta_4h": round(ph_delta_4h, 3),
                "recent_pump_runs_90m": activity_proof.get("recent_pump_runs_90m", 0),
                "max_step_drop_2h": activity_proof.get("max_step_drop_2h", 0.0),
                "confirmations": f"{self._hungry_confirm_count}/{AUTO_CONFIRM_CYCLES_REQUIRED}",
            }

            if is_auto_mode and active_trial is None and base_min is not None and base_max is not None:
                if self._hungry_confirm_count < AUTO_CONFIRM_CYCLES_REQUIRED:
                    self._log_event(
                        "EC_TRIAL_VERIFYING", "INFO",
                        f"Heavy feeding verification {self._hungry_confirm_count}/{AUTO_CONFIRM_CYCLES_REQUIRED} (EC 1h delta {ec_delta_1h:+.2f}, pH 4h delta {ph_delta_4h:+.2f}).",
                        feeding_evidence,
                    )
                else:
                    trial_min = round(min(HARD_MAX_TRIAL_EC - 0.1, base_min + EC_TRIAL_STEP), 2)
                    trial_max = round(min(HARD_MAX_TRIAL_EC, max(trial_min + 0.1, base_max + EC_TRIAL_STEP)), 2)
                    if trial_min <= base_min + 1e-6 and trial_max <= base_max + 1e-6:
                        self._hungry_confirm_count = 0
                        self._log_event(
                            "INSIGHT_SUPPRESSED", "INFO",
                            f"Autonomous EC trial skipped — already at HARD_MAX_TRIAL_EC ({HARD_MAX_TRIAL_EC:.2f}).",
                            {**feeding_evidence, "rule_key": "HUNGRY_PLANTS", "reason": "max_trial_ec_reached", "base_min": base_min, "base_max": base_max},
                        )
                    else:
                        new_trial = EcTrial(
                            mode="autonomous",
                            status="active",
                            base_min_ec=base_min,
                            base_max_ec=base_max,
                            trial_min_ec=trial_min,
                            trial_max_ec=trial_max,
                            delta_ec=round(trial_min - base_min, 2),
                            trial_hours=DEFAULT_TRIAL_HOURS,
                            baseline_ec=round(ec_now["avg"], 2),
                            baseline_ph=round(ph_now["avg"], 2),
                            evidence_json=json.dumps(feeding_evidence),
                            started_at=now,
                            ends_at=now + timedelta(hours=DEFAULT_TRIAL_HOURS),
                        )
                        db.session.add(new_trial)
                        db.session.commit()
                        self._hungry_confirm_count = 0
                        reasoning = (
                            f"Sustained EC drop ({ec_delta_1h:+.2f} mS/cm in 1h) with stable pH ({ph_delta_4h:+.2f} in 4h), "
                            f"zero pump runs in 90m, and no sudden top-off drop across {AUTO_CONFIRM_CYCLES_REQUIRED} checks."
                        )
                        self._log_event(
                            "EC_TRIAL_STARTED", "INFO",
                            f"Autonomous EC trial #{new_trial.id} started ({trial_min:.2f}-{trial_max:.2f}) for {DEFAULT_TRIAL_HOURS}h.",
                            {**feeding_evidence, "trial_id": new_trial.id, "base_min": base_min, "base_max": base_max, "trial_min": trial_min, "trial_max": trial_max},
                        )
                        self._generate_insight(
                            "EC_TRIAL_ACTIVE",
                            "INFO",
                            "Autonomous EC Trial Started",
                            (
                                f"Verified sustained heavy feeding across {AUTO_CONFIRM_CYCLES_REQUIRED} checks. "
                                f"Temporarily raising EC target by +{EC_TRIAL_STEP:.1f} mS/cm "
                                f"({trial_min:.2f}–{trial_max:.2f}) for a {DEFAULT_TRIAL_HOURS}h trial."
                            ),
                            action_payload={"reasoning": reasoning, "evidence": feeding_evidence},
                        )
            elif not is_auto_mode and active_trial is None:
                eff_base_min = base_min if base_min is not None else ec_now["avg"]
                eff_base_max = base_max if base_max is not None else (ec_now["avg"] + 0.4)
                sug_min = round(min(HARD_MAX_TRIAL_EC - 0.1, eff_base_min + EC_TRIAL_STEP), 2)
                sug_max = round(min(HARD_MAX_TRIAL_EC, max(sug_min + 0.1, eff_base_max + EC_TRIAL_STEP)), 2)
                if sug_min <= eff_base_min + 1e-6 and sug_max <= eff_base_max + 1e-6:
                    self._log_event(
                        "INSIGHT_SUPPRESSED", "INFO",
                        f"Manual EC trial suggestion skipped — already at HARD_MAX_TRIAL_EC ({HARD_MAX_TRIAL_EC:.2f}).",
                        {**feeding_evidence, "rule_key": "HUNGRY_PLANTS", "reason": "max_trial_ec_reached", "base_min": base_min, "base_max": base_max},
                    )
                else:
                    reasoning = (
                        f"EC declined steadily by {abs(ec_delta_1h):.2f} mS/cm over 1h while pH held within "
                        f"{ph_delta_4h:+.2f}, with no recent pump activity (90m) or sudden top-off step drop (>= {STEP_DROP_TOP_OFF_THRESHOLD})."
                    )
                    self._generate_insight(
                        "HUNGRY_PLANTS",
                        "INFO",
                        "Heavy Feeding Activity",
                        (
                            f"EC dropped {abs(ec_delta_1h):.2f} mS/cm in 1h while pH stayed stable. "
                            f"Suggest trying +{EC_TRIAL_STEP:.1f} mS/cm ({sug_min:.2f}–{sug_max:.2f}) "
                            f"for a {DEFAULT_TRIAL_HOURS}h trial."
                        ),
                        action_type="SUGGEST_EC_TRIAL",
                        action_payload={
                            "delta_ec": EC_TRIAL_STEP,
                            "direction": "increase",
                            "suggested_min": sug_min,
                            "suggested_max": sug_max,
                            "base_min": base_min,
                            "base_max": base_max,
                            "trial_hours": DEFAULT_TRIAL_HOURS,
                            "reasoning": reasoning,
                            "evidence": feeding_evidence,
                        },
                    )
        else:
            self._hungry_confirm_count = 0
            if ec_delta_1h >= -0.05 or explained:
                resolve_map["HUNGRY_PLANTS"] = True
                resolve_reasons["HUNGRY_PLANTS"] = (
                    f"Suppressed by {explain_reason}." if explained else f"EC drop eased (1h delta {ec_delta_1h:+.2f})."
                )

        # Rule 3: Nutrient Lockout
        if ec_delta_1h > 0.05 and abs(ph_delta_4h) > 0.5:
            ev3 = {
                "ec_delta_1h": round(ec_delta_1h, 3),
                "ec_now_avg": round(ec_now["avg"], 3),
                "ph_delta_4h": round(ph_delta_4h, 3),
                "ph_now_avg": round(ph_now["avg"], 3),
                "samples_ec": ec_now["count"],
                "samples_ph": ph_now["count"],
            }
            self._generate_insight(
                "NUTRIENT_LOCKOUT",
                "DANGER",
                "Potential Nutrient Lockout",
                "EC isn't dropping while pH is drifting significantly. This indicates the plants aren't feeding. Severe pH drift might be causing nutrient lockout. Check roots for rot.",
                action_payload={"reasoning": "EC climbed > 0.05 mS/cm in 1h while pH shifted > 0.5 over 4h.", "evidence": ev3},
            )
        elif ec_delta_1h <= 0.02 and abs(ph_delta_4h) <= 0.25:
            resolve_map["NUTRIENT_LOCKOUT"] = True
            resolve_reasons["NUTRIENT_LOCKOUT"] = f"EC ({ec_delta_1h:+.2f}) and pH ({ph_delta_4h:+.2f}) stabilized."

        # Rule 4: Root Zone Bacteria
        if ph_delta_4h < -0.6 and abs(ec_delta_1h) < 0.1:
            ev4 = {
                "ph_delta_4h": round(ph_delta_4h, 3),
                "ph_now_avg": round(ph_now["avg"], 3),
                "ec_delta_1h": round(ec_delta_1h, 3),
                "samples_ph": ph_now["count"],
            }
            self._generate_insight(
                "ROOT_BACTERIA",
                "DANGER",
                "Rapid pH Drop",
                "Rapid unexplained pH drops often indicate bacterial activity or root rot in the reservoir. Inspect roots immediately and consider a reservoir flush.",
                action_payload={"reasoning": "pH fell > 0.6 in 4h while EC barely moved (< ±0.1).", "evidence": ev4},
            )
        elif ph_delta_4h >= -0.2:
            resolve_map["ROOT_BACTERIA"] = True
            resolve_reasons["ROOT_BACTERIA"] = f"pH stabilized (4h delta {ph_delta_4h:+.2f})."

        self._auto_resolve_insights(now, resolve_map, resolve_reasons)

    def _generate_insight(self, rule_key, severity, title, message, action_type=None, action_payload=None):
        cutoff = datetime.utcnow() - timedelta(hours=24)
        recent_insight = ProactiveInsight.query.filter(
            ProactiveInsight.rule_key == rule_key,
            ProactiveInsight.created_at >= cutoff,
        ).first()
        if recent_insight:
            return

        new_insight = ProactiveInsight(
            rule_key=rule_key,
            severity=severity,
            title=title,
            message=message,
            action_type=action_type,
            action_payload=json.dumps(action_payload) if action_payload is not None else None,
            is_read=False,
            created_at=datetime.utcnow(),
        )
        db.session.add(new_insight)
        db.session.commit()
        self._log_event(
            "INSIGHT_GENERATED",
            severity if severity in ("INFO", "WARNING", "DANGER") else "INFO",
            f"Insight generated: {title}",
            {
                "insight_id": new_insight.id,
                "rule_key": rule_key,
                "severity": severity,
                "action_type": action_type,
                "evidence": (action_payload or {}).get("evidence") if isinstance(action_payload, dict) else None,
            },
        )


insight_engine = InsightEngine()
