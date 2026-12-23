# PRANA 1 (Precision Resource & Nutrient Automation) Changelog

## December 2026 — Insights Hardening, EC Trials, Overshoot Fixes & Vision Pipeline
- **Proactive Insights & EC Hit-and-Trial Engine**: Added top-off/pump-run/drain/step-drop false-positive filtering for `HUNGRY_PLANTS`, tank depletion forecasts & abnormal 24h acid/base usage alerts, auto-resolution of stale insights, autonomous 3-check `+0.1 mS/cm` 24h `EcTrial` overlays (capped at `+0.2` offset / `3.5` hard max with early revert and mode-switch cancellation), manual 1-click actions with `Keep` / `Increase` / `Decrease` evaluation, and collapsible **Show Data Proof** evidence panels in `InsightWidget`.
- **Reasoning & Audit Proof Everywhere**: Added `EcTrial.evidence_json`, structured `EventLog` `details_json` across `INSIGHT_*`, `EC_TRIAL_*`, and `DOSING_CALIBRATION`, plus Daily Digest `[Data: ...]` snippets and active EC trial summaries.
- **Dosing Overshoot & Hardening Fixes**: Fixed 2× nutrient double-dosing via 50/50 Pump 1/2 split, added band-aware `eff_max_ec_shift`, Nutrient-Coupled pH Down Pre-Compensation, `ph_dosed_this_cycle`-gated live EC resampling, `0.03` calibration noise floor with `±25%` dampening, and expired auto-trial exclusion.
- **Decoupled Daily Photo & Vision Pipeline**: Separated daily photo capture (`start_daily_photo_monitor`) from advisory HSV/YOLO analysis, added universal stress labels and dataset manifest logging, and added `backend/train_vision.py`.
- **Presets, Data Log & Adaptive Circulation**: Added built-in Green Chilli preset support, unified **System Data Log** (`DataLog.jsx`), and adaptive `CyclePatternDetector` tolerances (`min_drain_sec=15.0`, `variance_tolerance=0.50`, `max_drain_timeout_sec=2100`).
- **390 Automated Tests Passing**: 331 Backend Pytest (0 failed, 0 skipped, 0 warnings) + 59 Frontend Vitest across 16 test files.

## Release v2.4.0 (2026-09-08)
- **Dynamic Cross-Tank Dependency Lock**: Full acidification prevention and 1:1 nutrient pair balance.
- **Universal Motor Flow Rate Sync**: Direct `mL/min` and `mL/s` bidirectional specification.
- **242 Automated Tests Passing**: 100% green test suite across 211 Pytest and 31 Vitest suites.
- **Comprehensive Mermaid Diagrams & Internal Documentation**: 60 systematic commits with full architectural diagrams and operational runbooks.
