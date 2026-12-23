# PRANA 1 (Precision Resource & Nutrient Automation) REST API Reference

## Solution Tanks

### `GET /get_tank_levels`
Returns real-time remaining volumes and capacities for all 4 solution bottles (falls back to `db_cache` on SQLite lock errors).

### `POST /refill_tank`
Resets volume counter to maximum capacity and clears empty-tank lockout.

## Pumps & Hardware Faults

### `GET /pump/status`
Returns live pump states (`pump1`–`pump4`) and real-time `fault_status` for Pumps 3, 4, and EC (`Pump 1+2`).

### `POST /api/dosing/reset_faults`
Clears hardware fault failure counters and un-suspends affected pumps immediately.

## Proactive Insights & EC Hit-and-Trial

### `GET /api/insights/active`
Returns unread active `ProactiveInsight` records including parsed `action_type` and `action_payload` (`reasoning` + `evidence`).

### `POST /api/insights/<int:insight_id>/dismiss`
Marks a proactive insight as read (`is_read = True`).

### `POST /api/insights/<int:insight_id>/apply_action`
Executes a validated 1-click insight action:
- `RESET_FAULT`: Validates `pump_id` (`1`–`4` or `"ec"`) and clears its fault suspension.
- `SUGGEST_EC_TRIAL` / `EVALUATE_EC_TRIAL`: Manual mode only (`409` in autonomous mode or if already read/at boundary). Accepts `{"decision": "apply" | "keep" | "increase" | "decrease"}`, computes deltas against live `SensorLimits`, captures finite baseline EC/pH snapshots, creates/updates `EcTrial`, and logs structured `EventLog` proof.

### `GET /api/ec_trials`
Returns the currently `active_trial` (if any) and the 10 most recent `EcTrial` records with parsed `evidence`.
