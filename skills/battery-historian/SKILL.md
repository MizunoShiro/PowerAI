---
name: battery-historian
description: Use the native Battery Historian runtime to inspect Android battery history, power statistics, timelines, tables, and report comparisons.
---

# Battery Historian

## Runtime

- The native runtime is `historian/battery-historian-win.exe`.
- The unified Power AI Agent starts it on the internal port `9998`.
- The user-facing route is `/historian/`.

## Inputs and output

- Accepts Android bugreports as `.txt` or `.zip` files.
- The native workflow renders Battery History, Power Statistics, timeline charts, tables, and report comparison.
- ZIP files should include the main bugreport and `dumpstate_board.txt` when those device details are needed.

Power AI may upload the same bugreport to `/api/upload` with `analysis_type=historian` for the optional signal summary page. This extension extracts capacity, brightness, volume, and RPMH/subsystem signals; it is not part of the Power Analyzer upload workflow.

## Boundaries

- Battery Historian owns native battery-history visualization and report comparison.
- It does not provide the Power Analyzer single-side or abnormal-vs-normal workflow.
- It does not classify a user's natural-language complaint; that belongs to Feedback Analyzer.
