# PRANA 1 (Precision Resource & Nutrient Automation) - Complete System Documentation

> **Complete Onboarding & Reference Guide for Incoming Developers**  
> **Last Updated:** December 2026  
> **Repository:** `CyberShadowSensei/PRANA1-hydroagrix-ai-dosing-controller`  
> **System Status:** Production Ready & Verified (390 Automated Tests Passing: 331 Backend Pytest + 59 Frontend Vitest)


---

## Table of Contents

1. [System Overview & High-Level Architecture](#1-system-overview--high-level-architecture)
2. [Hardware & Firmware Abstraction Layer (HAL)](#2-hardware--firmware-abstraction-layer-hal)
3. [Backend Architecture (Python / Flask / Socket.IO)](#3-backend-architecture-python--flask--socketio)
4. [Frontend Architecture (React / Vite / Tailwind)](#4-frontend-architecture-react--vite--tailwind)
5. [Database Schema, Persistence & Diagnostics](#5-database-schema-persistence--diagnostics)
6. [Dosing Algorithm & Crop Stage Machine Learning](#6-dosing-algorithm--crop-stage-machine-learning)
7. [APIs, WebSockets & Event Reference](#7-apis-websockets--event-reference)
8. [Developer Setup, Testing & Deployment](#8-developer-setup-testing--deployment)
9. [License & Legal Terms](#9-license--legal-terms)

---

## 1. System Overview & High-Level Architecture

**PRANA 1 (Precision Resource & Nutrient Automation)** is an automated, closed-loop hydroponic nutrient and pH management platform engineered for Raspberry Pi / Seeed reTerminal embedded hardware. 

The system operates in two primary modes:
- **Autonomous Mode**: The system monitors pH and Electrical Conductivity (EC / TDS) and automatically drives 4 peristaltic pumps to maintain target chemical ranges defined by crop growth presets. The scheduled grow cycle progression dictates active dosing limits and phase transitions, while an edge vision model periodically analyzes leaf coverage to classify growth stages for informational monitoring.
- **Manual Mode**: Dosing is governed by user-configured static sensor limits set via the web dashboard, while tracking growth timelines in the background.

### Architecture Map

```mermaid
graph TD
    subgraph Hardware_Layer ["Hardware Layer"]
        ADC["ManualADC (I2C 0x04)"] -->|Ch 0| EC["EC / TDS Sensor"]
        ADC -->|Ch 2| PH["pH Sensor"]
        DS18B20["DS18B20 (1-Wire /sys/bus/w1)"] --> Temp["Water Temp Probe"]
        DHT22["DHT22 (GPIO BCM 5)"] --> Climate["Air Temp & Humidity"]
        CAM["USB Camera (/dev/video0)"] --> Vision["V4L2 OpenCV Capture"]
        L298N["L298N H-Bridge Drivers"] -->|GPIO 18-27 BCM| Pumps["4x Peristaltic Pumps"]
    end

    subgraph Backend_Subsystem ["Backend Subsystem (Python 3.10 / Flask / Socket.IO)"]
        HAL["hal.py (Hardware Abstraction Layer)"] --> ADC
        HAL --> DS18B20
        HAL --> DHT22
        HAL --> Pumps

        SensorsEngine["sensors.py (Piecewise Calibration & CirculationPlateauTracker)"] --> HAL
        
        FetchLoop["main.py (500ms Daemon Fetch Loop)"] --> SensorsEngine
        FetchLoop --> DosingEngine["dosing.py (Adaptive Control & Cooldown)"]
        
        DosingEngine -->|Pump Trigger / Emergency Halt| HAL
        DosingEngine --> DB[("SQLite DB (mydatabase.db)")]

        CameraML["camera_ml.py (Daily Photo Monitor & Advisory HSV/YOLO)"] --> CAM
        GrowHelper["grow_cycle_helper.py (Cycle Day & Phase Progression)"] --> DosingEngine
        InsightEngine["insight_engine.py (Trend Proof, Forecasts & EcTrial)"] --> DB
        InsightEngine -->|Active Auto Trial Overlay| DosingEngine

        RestAPI["routes.py (Flask REST API Endpoints)"] --> DB
        RestAPI --> HAL
        RestAPI --> GrowHelper

        FetchLoop -->|Live Telemetry / Video Frames| SocketIO["Flask-SocketIO Server"]
        CameraML -->|Frame Streaming| SocketIO
    end

    subgraph Frontend_Subsystem ["Frontend Subsystem (React / Vite / Tailwind)"]
        SocketClient["socket.js Singleton (Socket.IO-Client)"] --> SocketIO
        
        Dashboard["Dashboard UI (Live Gauges & HUD)"] --> SocketClient
        Dashboard --> RestAPI
        InsightWidget["InsightWidget (1-Click Actions & Data Proof)"] --> RestAPI
        InsightWidget --> Dashboard

        PresetsManager["Plant Presets Manager"] --> RestAPI
        PumpControls["Manual Pump Controls & Priming"] --> RestAPI
        SettingsUI["System Config & Calibrations"] --> RestAPI
        HistoryUI["Historical Charts & DataLog"] --> RestAPI
    end
```

---

## 2. Hardware & Firmware Abstraction Layer (HAL)

All physical hardware interactions are encapsulated within [`backend/hal.py`](backend/hal.py). On non-Raspberry Pi environments, HAL falls back to stub mode gracefully.

### 2.1 Analog Sensing (I2C SMBus)
- **ADC Address**: `0x04` on I2C Bus 1 via custom `ManualADC` class.
- **Channel 0**: EC (TDS) Sensor.
- **Channel 2**: pH Sensor.
- **Outlier Rejection**: `get_stable_reading(channel)` collects 50 rapid ADC samples, discards top 10 and bottom 10 outliers, and returns the arithmetic mean.

### 2.2 Peristaltic Pump Drivers (L298N H-Bridge via RPi.GPIO BCM)
- **Pump 1 (Nutrient A)**: IN1 = `GPIO 18`, IN2 = `GPIO 19`
- **Pump 2 (Nutrient B)**: IN1 = `GPIO 22`, IN2 = `GPIO 23`
- **Pump 3 (pH UP)**: IN1 = `GPIO 24`, IN2 = `GPIO 25`
- **Pump 4 (pH DOWN)**: IN1 = `GPIO 26`, IN2 = `GPIO 27`
- **Safety Lock**: All pump state mutations are thread-protected by `hal.pump_lock` (Reentrant Lock).
- **Failsafe**: `initialize_hardware()` forces all pump pins LOW on boot to prevent runaway dosing during system restarts.

### 2.3 Environmental Sensors
- **Water Temperature**: DS18B20 1-Wire thermal probe at `/sys/bus/w1/devices/28*/w1_slave`.
- **Air Temperature & Humidity**: DHT22 sensor connected to `GPIO BCM 5`.
- **Non-Blocking Cache**: `_poll_slow_sensors()` runs in a dedicated background daemon thread updating cached readings every 2.0 seconds.

---

## 3. Backend Architecture (Python / Flask / Socket.IO)

The backend is built using Flask, Flask-SocketIO, and SQLAlchemy running on Python 3.10.

### 3.1 Core Daemons & Threads (`backend/main.py`)
1. **`fetch_loop`** (500ms): Reads sensors, applies temperature compensation and calibration formulas, emits live `telemetry_update` Socket.IO events, and triggers `check_and_adjust_sensors()`.
2. **`aggregation_loop`** (10 minutes): Averages in-memory telemetry buffers (`live_ph_data`, `live_tds_data`, `live_th_data`) while excluding `is_drain_cycle=True` samples, and commits 10-minute historical records to SQLite.
3. **`daily_digest_loop`** (30s check, triggered at 02:00 AM / 08:00 AM IST):
   - **02:00 AM**: Generates daily timelapse video, prunes database logs older than 30 days, and deletes photo JPEGs older than 30 days (`prune_old_photos`).
   - **08:00 AM**: Generates and emails the daily agricultural digest report including past-24h proactive insights with `[Data: ...]` proof snippets and active EC trial status.
4. **`process_email_backlog_items`** (60s loop): Processes pending emails in `EmailBacklog`. Connection errors break the loop to retry later, while un-deliverable recipient errors skip/delete the item to prevent queue stalls.
5. **`camera_worker`**: Single-instance background task capturing USB camera frames (`/dev/video0`) at ~20 fps, encoding JPEGs, and streaming base64 frames over Socket.IO when web clients request live video.
6. **`InsightEngine`** (15-minute loop): Evaluates finite non-archived sensor windows, tank depletion forecasts, abnormal 24h acid/base usage, auto-resolution, and autonomous/manual `EcTrial` lifecycles.
7. **`start_daily_photo_monitor`** (`camera_ml.py`): Captures daily photos independently from ML analysis so daily images are unaffected by inference errors or scheduling.

### 3.2 Key Backend Modules
- **`routes.py`**: Declares all REST API endpoints (`/sensor/limits`, `/pump/<id>/start`, `/api/insights/<id>/apply_action`, `/api/ec_trials`, `/set_active_plant`, etc.).
- **`sensors.py`**: Manages piecewise linear calibration for pH (`ph_calibration.json`) and EC (`ec_calibration.json`) with Nernst temperature compensation and `CirculationPlateauTracker` / `CyclePatternDetector`.
- **`dosing.py`**: Closed-loop adaptive dosing engine with 50/50 Nutrient A+B splitting, Nutrient-Coupled pH Down Pre-Compensation, `ph_dosed_this_cycle` EC resampling, active auto `EcTrial` overlays, and **Dynamic Cross-Tank Dependency Lock**.
- **`insight_engine.py`**: Proactive trend alerting with false-positive filtering, tank depletion forecasts, auto-resolution, structured `reasoning`/`evidence` logging, and EC hit-and-trial management.
- **`train_vision.py`**: Offline YOLO dataset builder (`prepare_yolo_dataset`) and universal model trainer (`train_universal_model`) fed by the bright-frame dataset manifest.
- **`grow_cycle_helper.py`**: Single source of truth for calculating crop cycle progression day, active phase, next phase transition, and schedule-owned active target limits.

---

## 4. Frontend Architecture (React / Vite / Tailwind)

The frontend is a modern Single Page Application (SPA) built with React, Vite, and TailwindCSS located in `frontend/`.

### 4.1 Main Structure & State
- **`main.jsx` & `App.jsx`**: Main application shell with dynamic tab navigation.
- **`socket.js`**: Exports a single, singleton Socket.IO connection instance (`io(socketUrl)`) to prevent socket flooding.
- **`Dashboard.jsx`**: Main monitoring view containing live parameter gauges, grow cycle banners, manual pump widgets, actionable `InsightWidget`, and live video stream.
- **`InsightWidget.jsx`**: Glassmorphism banner supporting 1-click actions (apply EC trial, reset pump fault, post-trial **Keep / Increase / Decrease** buttons, `/pump?focus=ec` deep-link) and a collapsible **Show Data Proof / Hide Data Proof** panel showing reasoning and evidence badges.
- **`PlantPresets.jsx`**: Plant crop manager allowing users to select preset crops (including Green Chilli, Tomatoes, Lettuce, Basil, etc.), modify phase schedules, or create custom presets.
- **`Pump.jsx`**: Manual pump control, fault reset, and target limit editor (supports `?focus=ec` deep-link highlighting `#ec-limits-section`).
- **`Settings.jsx`**: System configuration panel for reservoir volumes, bidirectional `mL/min` ↔ `mL/s` pump flow rates, email alert targets, and sensor calibrations.
- **`History.jsx` & `DataLog.jsx`**: Interactive historical charting for pH, EC, water/air temperature, CSV exports, and the unified System Data Log table.

---

## 5. Database Schema & Data Persistence

SQLite database located at `backend/instance/mydatabase.db` managed via Flask-SQLAlchemy. SQLite WAL (Write-Ahead Logging) mode is initialized on startup.

```mermaid
erDiagram
    PlantStageStatus {
        int id PK
        string plant_name
        string plant_stage
        boolean state
        datetime cycle_start_date
    }
    PlantPreset {
        int id PK
        string name
        string image_url
        text stages_json
    }
    SensorLimits {
        int id PK
        string sensor_type
        float min_value
        float max_value
        boolean is_active
    }
    PHData {
        int id PK
        float ph_value
        float water_temp
        float air_temp
        datetime timestamp
        boolean archived
    }
    TDSData {
        int id PK
        float tds_value
        float water_temp
        float air_temp
        datetime date
        boolean archived
    }
    PumpLog {
        int id PK
        string pump_name
        float duration
        string trigger_type
        datetime timestamp
    }
    ProactiveInsight {
        int id PK
        string rule_key
        string severity
        string title
        text message
        string action_type
        text action_payload
        boolean is_read
        datetime created_at
        datetime resolved_at
    }
    EcTrial {
        int id PK
        string mode
        string status
        float base_min_ec
        float base_max_ec
        float trial_min_ec
        float trial_max_ec
        float delta_ec
        int trial_hours
        float baseline_ec
        float baseline_ph
        text evidence_json
        string outcome
        text outcome_note
        datetime started_at
        datetime ends_at
    }
    SolutionTanks {
        int id PK
        int tank_id
        string name
        float capacity_ml
        float current_volume_ml
        float last_alert_sent
    }
    EmailBacklog {
        int id PK
        string subject
        text body_text
        text body_html
        string recipients
        datetime created_at
    }
```

### 5.1 Atomic Persistence Helper
To prevent zero-byte file corruption during unexpected power outages, configuration updates to `system_config.json` use `dosing.save_system_config()`:
1. Data is written to `system_config.json.tmp`.
2. `os.replace("system_config.json.tmp", "system_config.json")` performs an atomic filesystem swap.

### 5.2 Database Diagnostic & Verification Utility (`~/hydro-db-check.sh`)
The system includes a target database diagnostic script located at `~/hydro-db-check.sh` on the reTerminal / Raspberry Pi hardware.

- **Purpose**: Quick command-line verification of SQLite database integrity, journal mode, row counts across all models, active grow cycle state, configured sensor limits, and recent warning/danger event logs.
- **Execution**:
  ```bash
  chmod +x ~/hydro-db-check.sh
  ~/hydro-db-check.sh
  ```
- **Output Provided**:
  1. **SQLite Quick Check & Journal Mode**: Verifies SQLite database file health (`PRAGMA quick_check;`) and WAL mode.
  2. **Model Table Counts**: Row counts for `PlantStageStatus`, `PlantPreset`, `SensorLimits`, `PHData`, `TDSData`, `PumpLog`, `EventLog`, and `EmailAuditLog`.
  3. **Active Grow Cycle Summary**: Active plant name, stage, mode (`state`), and start date.
  4. **Active Sensor Limits**: Range bounds and active state (`is_active`) per sensor type.
  5. **Recent Danger & Warning Logs**: Displays the 5 most recent `WARNING` and `DANGER` entries from `event_log`.
  6. **Recent Pump Execution Logs**: Displays the 5 most recent dosing pump operations from `pump_log`.

### 5.3 Solution Tanks Inventory Tracking & Volume Calculation
The system calculates fluid inventory for all 4 dosing bottles (`SolutionTanks`) using an open-loop volumetric integration model:
- **Volume Depleted Calculation**: $\text{Volume Used (mL)} = \text{Actual Runtime (s)} \times \text{Calibrated Flow Rate (mL/s)}$
- **Runtime Execution**: Actual elapsed pump run time is measured and returned by `_safe_pump_run()`, ensuring precise volume deductions even when mid-dose target attainment cuts dosing short early.
- **Priming Tracking**: Manual priming cycles via `/api/pumps/prime` log action and deduct consumed fluid from inventory.
- **Cache Synchronization**: Live inventory updates sync directly between the SQLite `SolutionTanks` table, in-memory `db_cache`, and Socket.IO `tank_levels_updated` / `pump_activity` events for real-time frontend gauge updates.

---

## 6. Dosing Algorithm & Crop Stage Machine Learning

### 6.1 Dosing Execution Flow (`backend/dosing.py`)
```
1. check_and_adjust_sensors() triggered every 500ms
2. Cooldown Gate: Default 15 minutes between dosing cycles.
   - Cooldown state is PERSISTED across backend restarts by reading the most recent
     Automatic PumpLog entry from the database on startup (init_dosing_state).
     This prevents immediate re-dosing after a service restart.
3. Drain Cycle Gate: Dosing is BLOCKED while is_drain_cycle == True to prevent
   dosing into a reservoir with a dry/unsubmerged probe.
4. Safety Bounds Check:
   - pH < 3.0 or > 10.0:  Plant safety EMERGENCY HALT (pH critical limits).
   - EC >= 8.0 mS/cm:     Hardware safety EMERGENCY HALT.
   - Stops all pumps, logs CRITICAL_HALT, sends DANGER email.
   - 10 consecutive halt ticks required before alert to filter transient spikes.
5. pH Dosing FIRST (before nutrients):
   - pH is corrected before nutrients because nutrients are acidic and drop pH.
   - Dosing nutrients first into a low-pH reservoir wastes chemicals and
     triggers a correction fight-loop.
   - Overshoot Fix: Targets the BOUNDARY with a 20% buffer, not the midpoint.
     (e.g., pH too low → target = min + 20% of range, not the midpoint)
     Aiming for the midpoint causes large deltas that overshoot past the opposite
     limit and create oscillation.
   - Mid-Dose Target Cutoff: _safe_pump_run() polls a stop_condition_fn every 0.1s.
     If pH reaches the target DURING the dose (5 consecutive confirmed readings),
     the pump stops early to prevent overshoot.
   - Nutrient-Coupled pH Down Pre-Compensation: Checks nutrient_impact_tracker's
     learned acidity coefficient; skips or reduces pH Down when planned nutrients
     will already lower pH (PH_DOWN_SKIPPED_NUTRIENT_CREDIT / PH_DOWN_REDUCED_NUTRIENT_CREDIT).
6. Nutrient (EC) Dosing AFTER pH is corrected:
   - Live EC is re-sampled from live_tds_data ONLY when a pH pump actually ran
     (ph_dosed_this_cycle == True), avoiding cancellation from single-sample noise.
   - Active autonomous EcTrial rows are overlaid dynamically (ignoring expired rows).
   - Blocked if current pH is below the dynamic minimum (l_ph.min_value + 0.1 buffer
     when nutrient pH impact is known to be negative).
   - Cross-Tank Dependency Lock: If Tank 3 (pH UP) is empty AND pH is below minimum,
     nutrient dosing (Pumps 1+2) is BLOCKED to protect the reservoir from acidification.
   - Nutrient Pair Balance Lock: Both Tank 1 (A) and Tank 2 (B) must be available.
     Neither nutrient doses alone.
   - Nutrient pH Guard: Predicts the pH drop from the planned dose. If the predicted
     post-dose pH would fall below the minimum, the nutrient dose is skipped this cycle.
   - Overshoot Fix: EC targets min + 20% of range, splits total A+B volume 50/50
     across Pump 1 and Pump 2 (no 2x double-dose), guards ec_range >= 0, and caps
     per-cycle shift with eff_max_ec_shift = min(MAX_EC_SHIFT, max(0.1, ec_range * 0.5)).
   - Mid-Dose Target Cutoff: Same mechanism as pH — pump stops early if EC target reached.
7. Calculate Required Dose Volume & Motor Runtime:
   - Total Volume (mL) = Delta * Reservoir_Volume_L * Chemical_Factor (mL/L/unit)
   - EC per-pump volume = Total Volume (mL) / 2.0 (split evenly between Pump 1 and Pump 2)
   - Runtime (sec) = Volume (mL) / Pump_Flow_Rate_mL_per_sec
   - Enforce Min Runtime (min_dose_time_sec = 2.0s) & Max Ceiling (max_dose_time_sec = 300.0s)
   - Growers configure motor ratings in mL/min or mL/s via the Settings tab.
8. Auto-Self-Calibration (_evaluate_last_dose):
   - After cooldown, compares actual sensor delta vs predicted delta.
   - EC calibration requires actual_delta > 0.03 mS/cm, blends 70/30 with empirical factor,
     dampens single-cycle swings to ±25%, and writes structured EventLog details_json
     (including dampened_from_raw).
   - Calibration is DEFERRED during drain cycles to prevent corrupt factors from
     dry probe readings.
   - Factor caps: EC [0.5, 20.0], pH UP/DOWN [0.001, 5.0].
```

### 6.2 Decoupled Daily Photo & Advisory Computer Vision (`backend/camera_ml.py` & `train_vision.py`)
- `start_daily_photo_monitor()` / `capture_daily_photo()` runs separately from ML analysis so daily photos are captured reliably.
- Advisory HSV / YOLO analysis evaluates canopy coverage, yellowing, and universal stress labels, logging bright frames to `dataset_manifest.jsonl` for offline training via `backend/train_vision.py`.
- The detected stage and health status are broadcasted as informational metadata (`ml_info` / `ml_stage`) over Socket.IO; scheduled grow cycle timelines retain strict precedence for active dosing limits.

### 6.3 Hardware Fault Detection & 1-Touch Farmer UX (`backend/dosing.py` & `routes.py`)
- **Zero-Movement Detection**: If a pump runs but the sensor shows zero or negative response over 2 consecutive cycles (`HW_FAULT_THRESHOLD = 2`), the system autonomously concludes a physical hardware issue exists (empty tank, kinked hose, airlock, or worn pump head).
- **Auto-Suspension**: Dosing for that pump is suspended for 4 hours (`HW_FAULT_SUSPEND_HOURS = 4`) to prevent solution waste or motor dry-running.
- **Farmer UX & 1-Touch Reset**:
  - **No CLI Needed**: End users (farmers) never interact with terminal commands or backend scripts.
  - **Touchscreen & UI Integration**: Real-time `fault_status` structure is broadcasted via Socket.IO telemetry and `/pump/status`.
  - **One-Tap Reset**: Triggering any manual pump run, tapping **[ Prime Pumps ]** on the dashboard, or calling `POST /api/dosing/reset_faults` calls `reset_hw_fault()`, which immediately resets `failures=0` and un-suspends automated dosing.
  - **Automatic Self-Healing**: Once a pump runs and the sensor detects expected movement ($\Delta \text{pH} > 0$ or $\Delta \text{EC} > 0$), `_record_hw_success()` automatically clears the fault counter and logs `HARDWARE_FAULT_RESOLVED`.

### 6.4 Periodic Interval Circulation Auto-Detection & Smart Context Alerts (`backend/sensors.py`)
In circulating / flood-and-drain hydroponic setups, water periodically rotates into crop channels, leaving the reservoir EC probe temporarily exposed to air (reading 0.3–0.5 mS/cm).

- **Interval Verification Policy ("Never Keep the User in Darkness")**: To prevent masking real reservoir drops or broken probes, the system enforces a strict pattern detection policy (`CyclePatternDetector` inside `CirculationPlateauTracker`).
  - **States**: `STATIC` (default single tank/DWC), `DETECTING_PATTERN` (first cycle observed), `CONFIRMED_PERIODIC` (validated recurring circulation), and `RETURN_TIMEOUT_FAULT` (probe dry $>35$ mins / `max_drain_timeout_sec=2100`).
  - **Adaptive Confirmation Math**: Requires $\ge 2$ recurring cycles with timing variance $\le 50\%$ (`variance_tolerance=0.50`), adaptive minimum drain duration (`min_drain_sec=15.0` up to 2700s), and return EC matching prior plateau ($\pm 0.40\text{ mS/cm}$).
  - In unconfirmed `STATIC` mode, sensor drops are exposed directly as `LOW_EC_ALERT` without faking a held plateau.

### 6.5 Proactive Insights & EC Hit-and-Trial Engine (`backend/insight_engine.py`)
- **False-Positive Filtering**: Filters `HUNGRY_PLANTS` against active drain cycles, recent pump logs (90m, `duration > 0`), and sudden top-off step drops (`>= 0.35 mS/cm` in 2h), ignoring `NaN`, `inf`, `0.0`, out-of-range, and archived rows.
- **Tank Depletion & Abnormal Usage**: Matches exact `Pump {id} (` names (never collides `Pump 10` with `Pump 1`), warns at `<= 2` days remaining, flags empty tanks as `DANGER`, and detects `>= 50 mL` 24h acid/base usage with minimal pH movement.
- **Autonomous & Manual EC Trials**: Autonomous mode requires 3 consecutive 15-min checks (~45 min) before overlaying a `+0.1 mS/cm` 24h `EcTrial` (max `+0.2` offset, `3.5` hard max; cancels on mode switch; reverts early on stuck-high EC or sustained post-settle pH drift). Manual mode provides 1-click apply and post-trial `Keep` / `Increase +0.1` / `Decrease -0.1` evaluation against live `SensorLimits`.
- **Reasoning & Audit Proof**: Every insight, trial, and `EventLog` entry records structured `reasoning` and `evidence`/`details_json`, surfaced via `InsightWidget`'s collapsible **Show Data Proof** panel and `[Data: ...]` snippets in the 8:00 AM Daily Digest.
- **Settle Delay**: When water returns to the reservoir, requires 20 consecutive readings (10 seconds) within 0.3 mS/cm of the plateau before marking the reading as stable (`is_stable_plateau = True`).
- **Dosing Lock & Adaptive Calibration Safety**:
  - `check_and_adjust_sensors()` locks out dosing during drain cycles (`is_drain_cycle == True`).
  - `_evaluate_last_dose()` defers self-tuning evaluation until the next stable plateau, preventing corrupted exponential moving average factors from dry probe readings.
- **Fresh RO Water Adaptation**: If a reservoir is emptied and refilled with pure RO water (~0.0–0.4 mS/cm), the tracker observes steady flat readings ($\Delta < 0.05$) for $\ge 600$ ticks ($>15$ mins), automatically adapting the plateau down to the fresh RO baseline and enabling normal automated nutrient dosing from scratch.
- **Context-Aware Smart Alerts (`Dashboard.jsx`)**:
  - Evaluates live supply tank inventory (Tanks 1–4) and circulation status before alerting.
  - When EC reads low during an active drain cycle, suppresses false "Add nutrient solution" alarms.
  - When pH or EC is out of bounds and corresponding dosing tanks are depleted ($< 50\text{mL}$), alerts grower with specific root cause (e.g. *"Tank 3 (pH UP) is empty: Auto-dosing is blocked until refilled"*).
  - If water fails to return within 35 minutes, raises a high-priority alert: *"Water Return Timeout: Drainage probe has remained dry for over 35 minutes. Inspect siphon/circulation pump."*

---

## 7. APIs, WebSockets & Event Reference

### 7.1 Key REST Endpoints

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/live_gauges` | `GET` | Returns latest pH, EC, temperature, and humidity gauge readings. |
| `/api/system_health` | `GET` | Returns full system health, database WAL mode, hardware state, and telemetry status. |
| `/api/circulation_status` | `GET` | Returns flood-and-drain circulation metrics, plateau EC, and RO baseline status. |
| `/api/dosing_config` | `GET` / `POST` | Fetches or updates reservoir capacity, universal motor flow rate (`mL/min` and `mL/s`), safety ceilings, and solution tank inventories. |
| `/sensor/limits` | `GET` | Returns static sensor limits merged with active autonomous crop stage limits. |
| `/pump/<id>/start` | `POST` | Starts specified pump (`1`-`4`) for duration. Payload: `{"duration": 5}`. |
| `/pump/<id>/stop` | `POST` | Halts specified pump instantly and cancels active auto-dosing loops. |
| `/pump/all/stop` | `POST` | Emergency manual halt for all 4 peristaltic pumps. |
| `/update_plant_status` | `POST` | Toggles system mode (`state: true` for Autonomous, `state: false` for Manual). |
| `/set_active_plant` | `POST` | Starts a new growth cycle for named preset. Payload: `{"plant_name": "Tomatoes"}`. |
| `/complete_cycle` | `POST` | Completes active growth cycle and triggers background report generation. |
| `/api/pumps/prime` | `POST` | Primes nutrient pumps 1 & 2 for 5 seconds in a background thread. |
| `/pump/status` | `GET` | Returns live pump states and real-time `fault_status`. |
| `/api/dosing/reset_faults` | `POST` | Resets hardware fault counters and un-suspends pumps immediately. |
| `/get_tank_levels` | `GET` | Returns solution tank volumes/capacities (with `db_cache` lock fallback). |
| `/refill_tank` | `POST` | Resets a solution tank to full capacity and clears empty-tank lockout. |
| `/api/insights/active` | `GET` | Returns unread proactive insights with parsed `action_payload` (`reasoning` + `evidence`). |
| `/api/insights/<id>/dismiss` | `POST` | Marks an active proactive insight as read. |
| `/api/insights/<id>/apply_action` | `POST` | Executes validated 1-click insight action (`RESET_FAULT`, `SUGGEST_EC_TRIAL`, `EVALUATE_EC_TRIAL`) with audit logging. |
| `/api/ec_trials` | `GET` | Returns active and recent EC hit-and-trial experiments with parsed `evidence`. |

### 7.2 Socket.IO Events

| Event Name | Direction | Payload Description |
| :--- | :--- | :--- |
| `telemetry_update` | Server $\rightarrow$ Client | Live sensor readings (`ph`, `ec`, `temperature`, `humidity`, `is_drain_cycle`, `effective_ec`). |
| `camera_frame` | Server $\rightarrow$ Client | Base64-encoded JPEG image string from USB camera feed. |
| `grow_cycle_update` | Server $\rightarrow$ Client | Full growth cycle progression details, day count, phase, and target limits. |

---

## 8. Developer Setup, Testing & Deployment

### 8.1 Local Environment Setup
```bash
# 1. Clone repository
git clone https://github.com/CyberShadowSensei/PRANA1-hydroagrix-ai-dosing-controller.git
cd PRANA1-hydroagrix-ai-dosing-controller

# 2. Setup Backend
cd backend
python -m venv venv
# On Windows: venv\Scripts\activate  | On Linux: source venv/bin/activate
pip install -r requirements.txt

# 3. Setup Frontend
cd ../frontend
npm install
```

### 8.2 Running the Full Automated Test Suite
```bash
# Run backend pytest suite (331 unit, edge-case, integration & stress tests)
cd backend
python -m pytest -v --tb=short -p no:cacheprovider

# Run frontend vitest suite (59 tests across 16 test files)
cd ../frontend
npx vitest run
```

### 8.3 Hardware Deployment (reTerminal / Raspberry Pi)
Automated target deployment is managed via [`deploy_full.ps1`](deploy_full.ps1) (full application release) and [`deploy_quick.ps1`](deploy_quick.ps1) (fast backend hot-patch).

Services are managed on the Linux target using `systemd`:
```bash
# Restart services on reTerminal
sudo systemctl restart hydro-backend.service hydro-frontend.service

# View live backend logs
sudo journalctl -u hydro-backend.service -f

# Run SQLite Database Diagnostics
~/hydro-db-check.sh
```

---

## 9. License & Legal Terms

Copyright (c) 2026 Hydroagrix AI / CyberShadowSensei. All Rights Reserved.

PROPRIETARY AND CONFIDENTIAL.

Unauthorized copying, reproduction, distribution, modification, sublicensing, or use of this software and associated documentation, via any medium or in any form, is strictly prohibited. See `LICENSE` for full terms.
