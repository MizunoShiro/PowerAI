---
name: power-analyzer
description: Compare and diagnose Android power behavior from bugreports, Perfetto traces, and Power Monitor files.
---

# Power Analyzer

## Runtime

- The user-facing route is `/problem/`.
- The UI is served by `frontend/index.html` through the shared FastAPI service on internal port `8000`.
- The unified gateway exposes the same workspace under the Power AI root sidebar.

## Inputs and modes

- Bugreport: battery, UID, wakelock, CPU, memory, and device-state signals.
- Perfetto/ftrace trace: scheduling, CPU frequency, suspend, and wakelock timing.
- `.pt4`/`.pt5`: Power Monitor current and rail measurements.
- Single-side analysis for absolute indicators.
- Dual-side comparison for normal vs abnormal differences.
- Bugreport + trace can be combined on either side.

## Analysis and storage

The service uses `backend/parser/bugreport.py`, `backend/parser/trace.py`, and `backend/parser/pt5.py`, then combines them with `backend/analyzer/comparator.py`, `backend/analyzer/anomaly.py`, and `backend/analyzer/learning.py`. Completed structured results, quality gates, history, and feedback are stored in the shared SQLite history database.

## Boundaries

- Battery Historian is a separate native skill and is not a Power Analyzer analysis mode.
- Feedback Analyzer is a separate complaint-driven workflow. Its evidence and correction records use their own schema, while sharing the same job and history infrastructure.

## Scene Routing

- Standby/idle analysis uses matched `Deep` or `NonDoze NonIntr` windows, with a 30-minute minimum, and is the only path that evaluates suspend and subsystem sleep.
- Screen-on and active-background analysis uses matched `NonDoze Intr` windows, with a 5-minute minimum, and evaluates workload efficiency: display refresh, video/audio pipeline, CPU/GPU frequency, network signal, and thermal headroom.
- "息屏/灭屏后台播放" is an active-background workload, not a standby test. Do not label a non-zero RPMH sleep counter as a sleep-ratio failure in an active scene.
- Any unpaired or shorter window is a clue only. Keep the anomaly report explicit about the missing direct power evidence.
