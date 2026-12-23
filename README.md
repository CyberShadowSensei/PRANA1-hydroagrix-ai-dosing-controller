<!-- Hydroagrix Automated Smart Dosing & Nutrient Controller (Production Grade) -->
# PRANA 1 — Precision Resource & Nutrient Automation

> **An autonomous, self-learning hydroponic nutrient dosing unit engineered to eliminate human error in precision agriculture.**
> Prana 1 transforms volatile hydroponic reservoirs into stable, mathematically predictable environments using closed-loop adaptive dosing, circulation-aware telemetry, proactive EC trial intelligence, and decoupled edge computer vision.

> [!NOTE]
> Detailed developer onboarding, architectural specs, and API endpoints are available in [`DOCUMENTATION.md`](DOCUMENTATION.md).

---

## The Engineering Challenge & Our Solution

In precision hydroponics, environmental volatility is the enemy. A sudden 0.5 drift in pH can lock out nutrient absorption, analog sensors drift with temperature, peristaltic tubing wears over time, flood-and-drain cycles create false EC dips, and crops demand different chemical ranges across each physiological stage.

**Prana 1** handles these realities directly on the edge:
1. **It follows crop schedules with advisory vision:** Scheduled grow cycle progression owns active dosing bounds and phase transitions, while a decoupled V4L2 USB camera pipeline captures daily photos and runs advisory HSV/YOLO canopy and stress diagnostics without silently overriding dosing limits.
2. **It calibrates reality:** It reads raw I2C analog signals at 500ms intervals, reconstructing accurate pH and EC values with Nernst temperature compensation, multi-point piecewise linear interpolation, and circulation plateau tracking.
3. **It learns its own hardware and crop uptake:** After each dose and mixing cooldown, it compares actual vs. predicted deltas to self-tune pump factors safely, while `InsightEngine` filters false drops, tracks tank depletion, runs conservative EC hit-and-trial experiments, and logs structured data proof for every decision.

---

## System Architecture & Data Flow

### 1. High-Level System & Edge Hardware Topology

```mermaid
flowchart TB
    subgraph SENSORS ["Analog & Digital Sensing"]
        direction TB
        EC_PROBE["EC / TDS Analog Probe"] -->|Analog 0-3.3V| ADC["ManualADC (I2C 0x04)"]
        PH_PROBE["pH Analog Probe"] -->|Analog 0-3.3V| ADC
        TEMP_PROBE["DS18B20 Temp Probe"] -->|1-Wire /sys/bus/w1| HAL_DRV["HAL Driver Module"]
        DHT_PROBE["DHT22 Climate Sensor"] -->|GPIO BCM 5| HAL_DRV
        ADC -->|I2C SMBus 1| HAL_DRV
    end

    subgraph ACTUATORS ["Dosing Actuation"]
        direction TB
        L298N["L298N Dual H-Bridge Drivers"] -->|Channel 1-4| PUMPS["4x 12V Peristaltic Pumps\n(Nutrient A, B, pH UP, pH DOWN)"]
        HAL_DRV -->|GPIO BCM 18-27| L298N
    end

    subgraph VISION ["Decoupled Camera & Vision Pipeline"]
        CAM["USB Camera (/dev/video0)"] -->|V4L2 Capture| PHOTO_LOOP["Daily Photo Monitor\n(camera_ml.py)"]
        CAM -->|V4L2 Capture| CV_ENGINE["Advisory HSV / YOLO Worker\n(ml_stage & stress)"]
        CV_ENGINE -->|Dataset Manifest| TRAIN["Offline Trainer\n(train_vision.py)"]
    end

    subgraph CORE_BACKEND ["Embedded Controller (Python 3.10 / Flask / Socket.IO)"]
        direction TB
        HAL_DRV --> SENSORS_ENGINE["Telemetry & Calibration Engine\n(sensors.py)"]
        SENSORS_ENGINE -->|Piecewise Linear & Temp Comp| TRACKER["CirculationPlateauTracker\n(Drain Detection & RO Settle)"]
        TRACKER --> FETCH_DAEMON["500ms Realtime Fetch Loop\n(main.py)"]
        FETCH_DAEMON --> DOSING_ENGINE["Adaptive Dosing Controller\n(dosing.py)"]
        DOSING_ENGINE -->|Safe Pulse & Mid-Dose Cutoff| HAL_DRV

        CV_ENGINE -->|Advisory ml_info / Health| REST_API["Flask REST API Layer\n(routes.py)"]
        GROW_MGR["Grow Cycle Progression Helper\n(grow_cycle_helper.py)"] -->|Schedule-Owned Target Bounds| DOSING_ENGINE

        FETCH_DAEMON -->|500ms Telemetry Stream| WS_SERVER["Flask-SocketIO Server"]
        CV_ENGINE -->|Live Camera Frames| WS_SERVER

        DOSING_ENGINE --> DB[("SQLite DB (WAL Mode)\n(mydatabase.db)")]
        REST_API --> DB

        INSIGHT_ENGINE["InsightEngine Daemon\n(insight_engine.py)"] -->|Trend Proof, Forecasts & EcTrial| DB
        INSIGHT_ENGINE -->|Active Trial Overlay| DOSING_ENGINE
    end

    subgraph FRONTEND ["Operator Interface (React 18 / Vite / Tailwind)"]
        direction TB
        WS_SERVER <-->|WebSocket Stream| WS_CLIENT["Socket.IO Client Singleton\n(socket.js)"]
        WS_CLIENT --> DASHBOARD["Live HUD & Gauges\n(Dashboard.jsx)"]
        WS_CLIENT --> CAMERA_VIEW["Live Stream Widget\n(QuickCameraWidget.jsx)"]

        REST_API <-->|HTTP REST Requests| DASHBOARD
        REST_API <-->|HTTP REST Requests| PRESETS_MGR["Plant Presets Manager\n(PlantPresets.jsx)"]
        REST_API <-->|HTTP REST Requests| PUMP_CTRL["Manual Controls & Priming\n(Pump.jsx)"]
        REST_API <-->|HTTP REST Requests| SETTINGS["Configuration & Calibration\n(Settings.jsx)"]
        REST_API <-->|HTTP REST Requests| DATALOG["History & System Data Log\n(History.jsx / DataLog.jsx)"]
        REST_API <-->|HTTP REST Requests| INSIGHT_WIDGET["Actionable Insights & Proof\n(InsightWidget.jsx)"]
        INSIGHT_WIDGET --> DASHBOARD
    end
```

### 2. Closed-Loop Adaptive Dosing State Machine

```mermaid
stateDiagram-v2
    [*] --> IdleMonitoring: 500ms Telemetry Fetch

    state IdleMonitoring {
        [*] --> CheckDrainCycle
        CheckDrainCycle --> DosingPaused: is_drain_cycle == True
        CheckDrainCycle --> CheckBounds: is_drain_cycle == False
        CheckBounds --> EmergencyHalt: 10-tick confirmed pH < 3.0 or > 10.0 OR EC >= 8.0 mS/cm
        CheckBounds --> CheckCooldown: Within Safe Limits
    }

    CheckCooldown --> InCooldown: Time < 15 Minutes (Persisted Across Restarts)
    CheckCooldown --> ReadyToDose: Cooldown Elapsed & Out of Range

    state DosingExecution {
        ReadyToDose --> DosePHFirst: pH Out of Bounds (Boundary + 20% Buffer)
        DosePHFirst --> PHDownCredit: Check Nutrient-Coupled pH Down Credit
        PHDownCredit --> ResampleEC: Re-sample Live EC if pH Pump Ran
        ResampleEC --> CalcNutrientSplit: 50/50 Split A+B with eff_max_ec_shift Cap
        CalcNutrientSplit --> RunPump: Pulse Pump with 0.1s Mid-Dose Target Cutoff
        RunPump --> RecordPrediction: Store Actual mL & Pre-Dose Baseline
    }

    DosingExecution --> MixingCooldown: Pump Pulse Complete

    state MixingCooldown {
        [*] --> AwaitCirculation: Wait 15-Minute Mixing Period
        AwaitCirculation --> DeferredCheck: Drain Cycle Active (Defer Eval)
        AwaitCirculation --> SelfTuningEval: Reservoir Stable Submerged
        SelfTuningEval --> FaultTrack: Zero/Negative Move (2x -> 4h Auto-Suspend)
        SelfTuningEval --> UpdateFactor: Noise-Filtered & ±25% Dampened EMA Update
    }

    MixingCooldown --> IdleMonitoring: Recalibration Complete
    EmergencyHalt --> [*]: Locked Out (Requires Operator Intervention)
```

### 3. Flood-and-Drain Circulation Plateau Tracker Flow

```mermaid
flowchart TD
    RAW_IN["Raw EC Sensor Reading (500ms)"] --> SUB_CHECK{"Is Raw EC < Plateau - 0.6 mS/cm?"}

    SUB_CHECK -->|Yes: Probe Exposed to Air| DRAIN_DETECTED["Flag Drain Cycle Active\n(is_drain_cycle = True)"]
    DRAIN_DETECTED --> TIMEOUT_CHECK{"Dry > max_drain_timeout_sec (2100s)?"}
    TIMEOUT_CHECK -->|Yes| TIMEOUT_FAULT["RETURN_TIMEOUT_FAULT"]
    TIMEOUT_CHECK -->|No| HOLD_PLATEAU["Hold Effective EC = Plateau Value"]
    HOLD_PLATEAU --> PAUSE_DOSING["Pause Dosing & Defer Calibration\n(Suppresses False Alarms & History Dips)"]

    SUB_CHECK -->|No: Probe Submerged| LEVEL_CHECK{"Was System in Drain Cycle?"}

    LEVEL_CHECK -->|Yes: Water Returning| SETTLE_DELAY["Settle Counter Check\n(Require 20 ticks / 10s within 0.3 mS/cm)"]
    SETTLE_DELAY --> S_CHECK{"Settle Complete?"}
    S_CHECK -->|No| HOLD_PLATEAU
    S_CHECK -->|Yes| STABLE_RETURN["Set is_drain_cycle = False\nTrack Cycle Duration & Pattern Status"]

    LEVEL_CHECK -->|No: Continuous Submersion| RO_CHECK{"Is Raw EC < 0.4 mS/cm & Stable?"}
    RO_CHECK -->|Yes: Fresh RO Water Refill| RO_ADAPT["Adapt Plateau to RO Baseline\n(Enable Dosing from Scratch)"]
    RO_CHECK -->|No| NORMAL_READING["Maintain Active Plateau\nNormal Adaptive Dosing Allowed"]
```

---

## Core System Features

### Autonomous Dosing & Overshoot Prevention
- **pH-First Boundary Targeting**: Always corrects pH before dosing nutrients so acidic fertilizers enter a conditioned reservoir. Targets the range boundary plus a 20% buffer (not the midpoint) to prevent cross-band oscillation.
- **50/50 Nutrient A+B Split & Band-Aware Clamping**: Splits total calculated nutrient volume evenly across Pump 1 (Nutrient A) and Pump 2 (Nutrient B) rather than double-dosing, and applies `eff_max_ec_shift` so a single dose never vaults across narrow seedling EC bands.
- **Mid-Dose Target Cutoff & Post-pH Resampling**: `_safe_pump_run()` polls a live stop check every 0.1s to stop early once the sensor reaches target (5 consecutive readings). Re-samples live EC after pH dosing only when a pH pump actually ran (`ph_dosed_this_cycle`), preventing single-sample noise from cancelling nutrient doses.
- **Nutrient pH Guard & pH Down Pre-Compensation**: Uses the learned `nutrient_impact_tracker` acidity coefficient to skip nutrients if predicted post-dose pH would fall below minimum, and reduces or skips pH Down (`PH_DOWN_REDUCED_NUTRIENT_CREDIT` / `PH_DOWN_SKIPPED_NUTRIENT_CREDIT`) when planned nutrients will already lower pH.
- **Dampened Self-Learning Calibration**: Applies an empirical volume-based factor update after the persisted 15-minute mixing cooldown (`init_dosing_state()` survives restarts), enforcing a `0.03` EC noise floor, `±25%` per-cycle swing dampening, and structured `DOSING_CALIBRATION` audit logs (`dampened_from_raw`).

### Proactive Insights & EC Hit-and-Trial Engine
- **False-Positive Filtering for Heavy Feeding**: Before firing `HUNGRY_PLANTS`, `InsightEngine` checks for active drain cycles, recent pump runs (90m, `duration > 0`), and sudden top-off step drops (`>= 0.35 mS/cm` in 2h), while excluding `NaN`, `inf`, `0.0`, out-of-range, and archived rows.
- **Tank Depletion Forecast & Abnormal Usage Detection**: Computes 24h mL consumption from `PumpLog` × per-pump flow rate (matching exact `Pump {id} (` names so `Pump 10` never collides with `Pump 1`), warns when tanks have `<= 2` days left, flags empty tanks (`DANGER`), and alerts on abnormal 24h acid/base usage (`>= 50 mL`) with minimal pH movement.
- **Auto-Resolution of Stale Alerts**: Automatically marks active insights `is_read = True` with `resolved_at` and logs `INSIGHT_AUTO_RESOLVED` once EC/pH trends, tank volumes, or fault states return to normal.
- **Autonomous Conservative EC Trials**: In Autonomous mode, requires 3 consecutive 15-minute confirmations (~45 min) of sustained heavy feeding before overlaying a conservative `+0.1 mS/cm` 24h `EcTrial` (capped at `+0.2` offset above stage max and `3.5 mS/cm` hard max) without mutating presets. Automatically cancels trials on mode switches, ignores expired rows, and reverts early on 2h stuck-high EC or sustained post-settle pH drift.
- **Manual 1-Click Actions & Trial Evaluation**: In Manual mode, `InsightWidget` converts passive banners into 1-click actions (apply suggested EC trial, reset pump fault, deep-link to `/pump?focus=ec` or `/settings`) plus post-trial **Keep EC**, **Increase +0.1 EC**, and **Decrease -0.1 EC** buttons. All updates compute deltas against live `SensorLimits`, validate bounds/idempotency (`409` on double-click or wrong mode), and record finite baseline EC/pH snapshots.
- **Full Reasoning & Data Proof**: Every insight, `EcTrial`, and `EventLog` entry (`INSIGHT_GENERATED`, `INSIGHT_SUPPRESSED`, `EC_TRIAL_*`) stores structured `reasoning` and `evidence`/`details_json`. `InsightWidget` exposes a collapsible **Show Data Proof / Hide Data Proof** panel, and the 8:00 AM Daily Digest embeds past-24h insights with compact `[Data: ...]` snippets and active EC trial status.

### Circulation Plateau Tracking & RO Water Auto-Detection
- **Adaptive Flood-and-Drain Tracking**: `CirculationPlateauTracker` handles variable drain durations and pump modifications (`min_drain_sec=15.0`, `variance_tolerance=0.50`, `max_drain_timeout_sec=2100`), tracking `STATIC`, `DETECTING_PATTERN`, `CONFIRMED_PERIODIC`, and `RETURN_TIMEOUT_FAULT` states.
- **Fresh RO Water Fill Detection**: Distinguishes temporary drain exposure from pure RO refills and adapts the plateau baseline downward when steady low EC indicates fresh water.
- **Noise-Free History & Deferred Calibration**: `aggregation_loop` excludes `is_drain_cycle=True` samples from 10-minute historical averages, and `_evaluate_last_dose()` defers calibration while probes are dry.

### Hardware Fault Detection, Safety & Cross-Tank Locks
- **Autonomous Hardware Fault Suspension**: Suspends a pump for 4 hours (with auto-expiry failsafe) and emits `HARDWARE_FAULT_SUSPECTED` if 2 consecutive dosing cycles yield zero or negative sensor movement.
- **1-Touch Farmer Reset**: Manual pump activation, priming, or `POST /api/dosing/reset_faults` immediately clears fault suspensions. Real-time `fault_status` is exposed on `/pump/status` and preserved across Socket.IO updates.
- **Dynamic Cross-Tank Dependency Lock**: Blocks Nutrient A & B dosing whenever live pH is below the dynamic set minimum and Tank 3 (pH UP) is empty, and keeps Nutrient A/B paired.
- **Emergency Failsafes & Diagnostics**: 10-tick debounced emergency stops (pH `< 3.0` or `> 10.0`, EC `>= 8.0 mS/cm`), cache-backed `/get_tank_levels` during SQLite locks, and native `hydro-db-check.sh` health diagnostics.

### High-Precision Sensing, Decoupled Edge Vision & Daily Digest
- **Nernst Temperature Compensation**: Combines DS18B20 water temperature probes with multi-point piecewise linear interpolation for accurate EC and pH telemetry streamed over Socket.IO every 500ms.
- **Decoupled Daily Photo & Advisory Vision Pipeline**: `start_daily_photo_monitor()` / `capture_daily_photo()` runs independently from ML inference so daily photos are always captured cleanly. Advisory HSV/YOLO canopy and stress analysis (`ml_stage`, `ml_info`, chlorosis/stress badges) never overrides scheduled dosing targets, logs bright frames to a dataset manifest, and pairs with `backend/train_vision.py` for offline YOLO dataset preparation and training.
- **Grow Cycle Presets & Operator UI**: Supports built-in (including Green Chilli) and custom 3-phase crop presets with cumulative start-day management, bidirectional `mL/min` ↔ `mL/s` flow-rate sync in Settings, live camera controls, Historical Charts (`History.jsx`), and a unified **System Data Log** (`DataLog.jsx`).
- **Debounced Email Alerts & Daily Digest**: Enforces cooldown and anti-flapping windows on alert emails, persists queued retries, and sends the 8:00 AM Daily Digest with drain-filtered sensor readings, past-24h proactive insights with data proof, active EC trial state, and optional on-demand ML analysis.

> [!IMPORTANT]
> **Schedule Precedence Policy**: Scheduled grow cycle progression (`grow_cycle_helper.py`) strictly governs active dosing targets and phase transitions. Computer vision output (`ml_stage` / `ml_info`) is advisory only.

---

## Deployment Scripts & Configuration Files

- **`deploy_full.ps1`**: Full-stack PowerShell deployment runner. Runs backend pytest checks, builds the Vite frontend production bundle, packages the codebase, transfers via SCP, applies database migrations, and restarts systemd services on the edge device.
- **`deploy_quick.ps1`**: Fast hot-patch script for rapid iteration on modified backend modules and frontend assets.
- **`hydro-db-check.sh`**: On-device SQLite WAL integrity, row count, grow cycle, and warning/danger log diagnostic script (`~/hydro-db-check.sh`).
- **`start_reterminal.sh`**: Hardware environment initialization and startup wrapper script.
- **`systemd/hydro-backend.service`**: systemd service unit for the persistent Flask/Socket.IO backend.
- **`systemd/hydro-frontend.service`**: systemd service unit serving the React frontend bundle.

---

## Automated Test Suites

Prana 1 is verified by **390 automated passing tests** across backend and frontend:

### Backend Pytest Suite (331 Passed)
- **Proactive Insights, EC Trials & Data Proof (`test_insight_trials.py`)**: False-positive suppression (drain cycle, pump logs, top-offs, `NaN`/`inf`/zero/archived filtering), tank depletion & `Pump 10` collision checks, `apply_action` validation/idempotency/live-limit handling, mode-switch trial cancellation, `+0.2` offset & `3.5` hard-max caps, pre-trial pH drift & `ends_at=None` guards, expired auto-trial exclusion, `ph_dosed_this_cycle` resampling, `±25%` calibration dampening proof, and Daily Digest `[Data: ...]` snippets.
- **Dosing, Safety & Cutoffs (`test_dosing.py`, `test_dosing_edge_cases.py`, `test_new_dosing.py`, `test_mid_dose_cutoff.py`, `test_edge_cases_redesign.py`)**: 50/50 A+B splitting, pH-first dosing, Nutrient pH Guard, pH Down pre-compensation credit, hardware fault suspension/reset, cross-tank locks, runtime clamping, and mid-dose early cutoffs.
- **Circulation & System Health (`test_circulation_plateau.py`, `test_system_health_and_circulation_api.py`, `test_hal.py`)**: Adaptive plateau tracking, drain-timeout faults, RO water baseline detection, HAL mock fallbacks, ADC bounds, pump lock reentrancy, and DS18B20 parsing.
- **Edge Vision & Training (`test_camera_ml.py`, `test_train_vision.py`)**: Decoupled daily photo capture, dark-frame rejection, universal stress/health labels, manifest recording, dataset splitting, and atomic model export.
- **APIs, Grow Cycles, Models & Alerts (`test_api.py`, `test_api_dosing.py`, `test_api_plants.py`, `test_grow_cycle.py`, `test_grow_cycle_helper.py`, `test_models.py`, `test_new_features.py`, `test_alerts.py`, `test_efficiency_backend.py`, `test_performance_stress.py`, `test_pumps.py`)**: REST validation, preset management, cache safety, alert debouncing/anti-flapping, email backlog recovery, and concurrent load tests.

### Frontend Vitest Suite (59 Passed across 16 Test Files)
- **Insights & Widgets (`InsightWidget.test.jsx`, `CirculationBadge.test.jsx`, `GrowCycleBanner.test.jsx`, `GlobalHUD.test.jsx`, `Dashboard.test.jsx`, `Temperature.test.jsx`, `NavBar.test.jsx`)**: 1-click EC trial actions, `Keep`/`Increase`/`Decrease` evaluation buttons, collapsible **Show Data Proof** toggle/reset, polling index clamping, and navigation highlighting.
- **Pumps, Camera & Presets (`Pump.test.jsx`, `QuickPumpWidget.test.jsx`, `PlantCamera.test.jsx`, `QuickCameraWidget.test.jsx`, `PlantPresets.test.jsx`, `PresetManagerModal.test.jsx`)**: Fault status preservation, 409 error surfacing, socket cleanup, flow-rate calculations, Green Chilli avatar selection, and cumulative phase day math.
- **Pages (`DataLog.test.jsx`, `History.test.jsx`, `Settings.test.jsx`)**: System Data Log field mapping, IST timestamp parsing, safe CSV blob downloads, and decimal-safe Settings edits.

### Test Execution Commands
- **Backend Tests**: `cd backend && python -m pytest -v --tb=short -p no:cacheprovider`
- **Frontend Tests**: `cd frontend && npx vitest run`
- **Frontend Production Build**: `cd frontend && npm run build`

---

## Technical Stack

- **Backend Logic & AI**: Python 3.10+ (Flask, Flask-SocketIO, SQLAlchemy, OpenCV, smbus2, ultralytics/YOLO optional)
- **Frontend Dashboard**: Node.js v18+ (React 18, Vite 6, TailwindCSS, Chart.js, Socket.IO Client)
- **Database**: SQLite (WAL mode with write-through `db_cache`)
- **Hardware Target**: Raspberry Pi / Seeed reTerminal (Linux SBC with I2C, 1-Wire, GPIO, and V4L2 USB camera)
- **Process Management**: systemd

---

## Quick Start & Operations

### Installation
- **Clone Repository**: `git clone https://github.com/CyberShadowSensei/PRANA1-hydroagrix-ai-dosing-controller.git`
- **Backend Setup**: `cd backend && pip install -r requirements.txt`
- **Frontend Setup**: `cd frontend && npm install`

### Runtime Commands (Target Device)
- **Restart Services**: `sudo systemctl restart hydro-backend.service hydro-frontend.service`
- **View Live Logs**: `sudo journalctl -u hydro-backend.service -f`
- **Run DB Diagnostics**: `~/hydro-db-check.sh`

---

## License & Copyright

Copyright (c) 2026 Hydroagrix AI / CyberShadowSensei. All Rights Reserved.

**PROPRIETARY AND CONFIDENTIAL.**

Unauthorized copying, reproduction, distribution, modification, sublicensing, or use of this software and associated documentation, via any medium or in any form, is strictly prohibited. See [`LICENSE`](LICENSE) for full legal terms.
