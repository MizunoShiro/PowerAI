---
name: feedback-analyzer
description: Analyze whether a user-reported power issue is supported by a bugreport and a natural-language description. Return a conservative verdict, evidence chain, likely causes, next steps, and a correction loop for future analyses.
---

# Feedback Analyzer

## Inputs

- One Android bugreport (`.zip` or `.txt`).
- A user description containing the symptom, scenario, timing, reproduction rate, and comparison context when available.

## Decision policy

1. Classify the description as standby, active-background, screen-on, charging, thermal, or general. "息屏/灭屏 + 后台播放/听视频/听歌" is active-background, not standby.
2. Use the matching evidence path. Standby reports must check sleep-related signals; screen-on reports must prioritize workload efficiency and not treat inactive sleep counters as a defect.
3. Separate direct evidence from supporting context. UID totals, wakelocks, crashes, ANRs, CPU load, and cumulative RPMH snapshots are clues; they do not replace a scene-matched discharge-rate or measured-current window.
4. Apply duration gates from the shared power thresholds: standby discharge needs a matched non-interactive window of at least 30 minutes; active/screen-on discharge needs at least 5 minutes. A cumulative sleep counter snapshot cannot be converted into a sleep percentage.
5. Return one of `confirmed_issue`, `no_issue`, or `insufficient_data` with a confidence value and explicit limitations. Without valid direct power evidence, return `insufficient_data` even when supporting clues look suspicious.
6. Never claim a root cause when the bugreport only supports a correlation. State what additional trace, `.pt5`, charge logger, or normal sample is needed.

## Log-first diagnosis contract

The report must lead with facts extracted from the log, not a generic cause list. The analyzer should try to produce these sections in order:

1. **Phenomenon quantification** — find the longest valid Battery History `charge=` discharge segment, report start/end timestamps, charge delta, duration, and average current. Cross-check it against `Statistics since last charge` screen-off realtime/uptime and screen-off discharge; label the two as different counters when they disagree.
2. **Sleep state** — for standby or screen-off complaints, compare screen-off realtime and uptime. A near-1.0 uptime/realtime ratio is evidence that the AP did not suspend during that window. Do not turn a cumulative RPMH snapshot into a sleep percentage.
3. **Wakelock timeline** — pair `ACQ/REL`, calculate an unreleased ACQ through the last report timestamp, map UID to package, and show the lock's first/last ACQ. `AudioMix` held much longer than audio activity is a strong leak candidate, but it is not proof that the lock explains all measured current.
4. **Parallel hardware paths** — check `reverse_chg_mode`, reverse-charge/TX events, and `soc:mca_strategy_wireless_revchg_class`. An enabled state or strategy lock proves a path was triggered, not that TX output was continuous or how much current it consumed.
5. **Counter-evidence and gaps** — show resets, restarts, mismatched Battery History versus batterystats totals, missing charge logger/normal A-B data, and any unquantified contributors.
6. **Actionable next step** — every root-cause candidate should have a targeted validation, such as freezing the named app, disabling reverse charging, or capturing a same-scene charge logger window.

Use these evidence labels consistently:

- `已证实`: directly present in the log or calculated from the same time window.
- `高度相关但未证明因果`: mechanism and timing are aligned, but no A/B or component current split exists.
- `待验证`: a plausible path that requires another capture or controlled comparison.

## Iteration

The result exposes evidence IDs. Users can confirm or reject each evidence item and choose the final outcome. The service stores those corrections by problem category and strategy version. Rule weights are adjusted only after three samples, and only within a bounded range. Parsed bugreport data and historical conclusions remain immutable.

## Output

- User-description interpretation and category.
- Verdict, confidence, score, and quality gates.
- Evidence chain with direction and strength.
- Likely causes and next-step collection plan.
- `diagnosis.phenomenon`, `diagnosis.conclusion`, `diagnosis.root_causes`, `diagnosis.counter_evidence`, and `diagnosis.data_gaps` for the report view.
- Strategy version, sample count, applied rules, and learning notes.
