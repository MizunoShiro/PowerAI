# Power AI Skills

Power AI runs as one local Agent and exposes three user-facing skills through the shared gateway. The runtime registry is defined in `backend/skill_registry.py` and is available from `GET /api/skills`.

- `Battery Historian`: native bugreport timeline, battery history, power statistics, tables, and report comparison.
- `Power Analyzer`: structured power comparison across bugreports, traces, and Power Monitor files.
- `Feedback Analyzer`: bugreport plus a user's description, with time-window quantification, root-cause evidence, counter-evidence, data gaps, next steps, and iterative strategy correction.

The Agent owns process lifecycle, the gateway owns routing, and the FastAPI service owns asynchronous analysis jobs and shared history. Skills share parsers and SQLite storage but keep their result schemas and UI workflows separate.

## Routing

- `/`: unified Power AI workspace, defaulting to Power Analyzer.
- `/historian/`: native Battery Historian workspace.
- `/problem/`: Power Analyzer workspace alias.
- `/feedback/?mode=feedback`: Feedback Analyzer workspace alias.
- `/api/*`: shared analysis and history APIs.

The registry reports each skill's route, implementation kind, readiness, and capabilities. The three skills are intentionally separate: Battery Historian keeps the native timeline workflow, Power Analyzer owns structured power comparison, and Feedback Analyzer owns complaint-driven diagnosis and strategy correction. The Power Analyzer upload page does not expose a Battery Historian mode; Historian is reached from the main sidebar only.

Feedback correction is stored in `feedback_analysis_feedback`. A rule's weight changes only after at least three accepted or rejected evidence samples, and the original parsed evidence is never overwritten.
