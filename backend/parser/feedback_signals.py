"""Extract time-aligned evidence used by the user-feedback diagnosis."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable


_RE_HISTORY_LINE = re.compile(
    r"^\s*(?P<stamp>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+"
    r"(?P<body>.*)$"
)
_RE_RESET = re.compile(
    r"RESET:TIME:\s*(?P<stamp>\d{4}-\d{2}-\d{2}(?:[ T-])\d{2}(?:[:\-])\d{2}(?:[:\-])\d{2})"
)
_RE_CHARGE = re.compile(r"\bcharge=(?P<charge>[-\d]+)")
_RE_DUMP_TIME = re.compile(
    r"Dump time:\s*(?P<stamp>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)",
    re.IGNORECASE,
)
_RE_CURRENT_WL = re.compile(
    r"PARTIAL_WAKE_LOCK\s+['\"](?P<name>[^'\"]+)['\"]\s+"
    r"ACQ=(?P<held>[-\d]+[a-z]+(?:\d+[a-z]+)*)\s+.*?uid=(?P<uid>\d+)"
    r".*?pkg=(?P<package>[^\s\)]+)",
    re.IGNORECASE,
)
_RE_CURRENT_WL_NO_PKG = re.compile(
    r"PARTIAL_WAKE_LOCK\s+['\"](?P<name>[^'\"]+)['\"]\s+"
    r"ACQ=(?P<held>[-\d]+[a-z]+(?:\d+[a-z]+)*)\s+.*?uid=(?P<uid>\d+)",
    re.IGNORECASE,
)
_RE_REVERSE_MODE = re.compile(
    r"reverse_chg_mode\s+(?:value\s*[=:]\s*)?(?P<state>[01])|"
    r"reverse_chg_mode\s*[=:]\s*(?P<state_alt>[01])",
    re.IGNORECASE,
)
_RE_REVERSE_SET = re.compile(r"set reverse charge:\s*(?P<state>[01])", re.IGNORECASE)
_RE_MCA_LOCK = re.compile(r"soc:mca_strategy_wireless_revchg_class", re.IGNORECASE)
_RE_EVENT_TS = re.compile(r"(?P<stamp>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)")


def _parse_duration(text: str) -> float:
    total = 0.0
    for value, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text):
        number = float(value)
        total += number / 1000 if unit == "ms" else number * {"s": 1, "m": 60, "h": 3600}.get(unit, 1)
    return total


def _parse_stamp(value: str, year: int) -> datetime | None:
    normalized = value.replace("T", " ")
    if re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$", normalized):
        normalized = normalized[:10] + " " + normalized[11:13] + ":" + normalized[14:16] + ":" + normalized[17:]
    for pattern in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%m-%d %H:%M:%S.%f", "%m-%d %H:%M:%S"):
        try:
            if pattern.startswith("%m"):
                return datetime.strptime(f"{year}-{value}", f"%Y-{pattern}")
            return datetime.strptime(normalized, pattern)
        except ValueError:
            continue
    return None


def _fmt_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _extract_timestamp(line: str, year: int) -> datetime | None:
    match = _RE_EVENT_TS.search(line)
    return _parse_stamp(match.group("stamp"), year) if match else None


def _close_audio_window(windows: list[dict], start: datetime | None, end: datetime | None) -> None:
    if not start or not end or end <= start:
        return
    windows.append({
        "start": _fmt_dt(start),
        "end": _fmt_dt(end),
        "duration_secs": round((end - start).total_seconds(), 3),
    })


def _select_discharge_window(samples: list[dict]) -> dict | None:
    if len(samples) < 2:
        return None
    best: dict | None = None
    start = samples[0]
    previous = samples[0]
    for sample in samples[1:]:
        if sample["timestamp"] <= previous["timestamp"]:
            continue
        if sample["charge"] > previous["charge"]:
            start = sample
        elif sample["charge"] < start["charge"]:
            duration = (sample["timestamp"] - start["timestamp"]).total_seconds()
            drop = start["charge"] - sample["charge"]
            candidate = {
                "start": _fmt_dt(start["timestamp"]),
                "end": _fmt_dt(sample["timestamp"]),
                "duration_secs": round(duration, 3),
                "start_charge": start["charge"],
                "end_charge": sample["charge"],
                "drop_mah": round(drop, 3),
                "average_current_ma": round(drop / (duration / 3600), 2) if duration > 0 else None,
                "screen_off": bool(start.get("screen_off")),
            }
            if not best or candidate["drop_mah"] > best["drop_mah"]:
                best = candidate
        previous = sample
    return best


def _screen_off_intervals(events: list[dict]) -> list[tuple[datetime, datetime]]:
    intervals: list[tuple[datetime, datetime]] = []
    start: datetime | None = None
    for event in events:
        if event["screen_off"]:
            if start is None:
                start = event["timestamp"]
            continue
        if start is not None and event["timestamp"] > start:
            intervals.append((start, event["timestamp"]))
            start = None
    if start is not None and events[-1]["timestamp"] > start:
        intervals.append((start, events[-1]["timestamp"]))
    return intervals


def _screen_off_discharge_window(samples: list[dict], events: list[dict]) -> dict | None:
    best = None
    for interval_start, interval_end in _screen_off_intervals(events):
        interval_samples = [
            sample for sample in samples
            if interval_start <= sample["timestamp"] <= interval_end
        ]
        previous = [sample for sample in samples if sample["timestamp"] < interval_start]
        if previous and (interval_start - previous[-1]["timestamp"]).total_seconds() <= 300:
            interval_samples.insert(0, previous[-1])
        candidate = _select_discharge_window(interval_samples)
        if candidate and (not best or candidate["drop_mah"] > best["drop_mah"]):
            best = candidate
    if best:
        best["screen_off"] = True
    return best


def parse_feedback_signals(lines: Iterable[str], report_year: int | None = None) -> dict:
    """Parse Battery History, current PowerManager locks, and reverse-charge clues."""
    material = list(lines)
    year = report_year or datetime.now().year
    for line in material:
        reset = _RE_RESET.search(line)
        if reset:
            year = int(reset.group("stamp")[:4])
            break
    history_samples: list[dict] = []
    audio_windows: list[dict] = []
    resets: list[str] = []
    current_wakelocks: list[dict] = []
    reverse_events: list[dict] = []
    mca_lock_lines: list[str] = []
    history_events: list[dict] = []
    last_timestamp: datetime | None = None
    history_last_timestamp: datetime | None = None
    screen_on = False
    audio_on = False
    running = False
    audio_start: datetime | None = None

    for line in material:
        reset = _RE_RESET.search(line)
        if reset:
            resets.append(reset.group("stamp").replace("T", " "))
            parsed = _parse_stamp(reset.group("stamp"), year)
            if parsed:
                last_timestamp = max(last_timestamp or parsed, parsed)

        dump_time = _RE_DUMP_TIME.search(line)
        if dump_time:
            parsed = _parse_stamp(dump_time.group("stamp"), year)
            if parsed:
                last_timestamp = max(last_timestamp or parsed, parsed)

        stamp = _extract_timestamp(line, year)
        if stamp:
            last_timestamp = max(last_timestamp or stamp, stamp)

        history = _RE_HISTORY_LINE.match(line)
        if history and any(token in history.group("body") for token in (
            "charge=", "+running", "-running", "+screen", "-screen", "+audio", "-audio",
        )):
            body = history.group("body")
            stamp = _parse_stamp(history.group("stamp"), year)
            if not stamp:
                continue
            history_last_timestamp = max(history_last_timestamp or stamp, stamp)
            last_timestamp = max(last_timestamp or stamp, stamp)
            if "+running" in body:
                running = True
            if "-running" in body:
                running = False
            charge = _RE_CHARGE.search(body)
            if "+screen" in body:
                screen_on = True
            if "-screen" in body:
                screen_on = False
            if "+audio" in body and not audio_on:
                audio_on = True
                audio_start = stamp
            if "-audio" in body and audio_on:
                _close_audio_window(audio_windows, audio_start, stamp)
                audio_on = False
                audio_start = None
            history_events.append({
                "timestamp": stamp,
                "screen_off": not screen_on,
                "running": running,
                "audio_on": audio_on,
            })
            if charge and stamp:
                history_samples.append({
                    "timestamp": stamp,
                    "charge": int(charge.group("charge")),
                    "screen_off": not screen_on,
                    "audio_on": audio_on,
                })

        current = _RE_CURRENT_WL.search(line) or _RE_CURRENT_WL_NO_PKG.search(line)
        if current:
            values = current.groupdict()
            current_wakelocks.append({
                "lock_name": values["name"],
                "held_secs": round(_parse_duration(values["held"]), 3),
                "uid": values["uid"],
                "package": values.get("package") or "",
            })

        reverse = _RE_REVERSE_MODE.search(line) or _RE_REVERSE_SET.search(line)
        if reverse and stamp:
            state = reverse.groupdict().get("state") or reverse.groupdict().get("state_alt")
            if state is not None:
                reverse_events.append({"timestamp": _fmt_dt(stamp), "state": int(state)})
        if _RE_MCA_LOCK.search(line):
            mca_lock_lines.append(line.strip())

    if audio_on:
        _close_audio_window(audio_windows, audio_start, history_last_timestamp)

    samples = sorted(history_samples, key=lambda item: item["timestamp"])
    events = sorted(history_events, key=lambda item: item["timestamp"])
    running_screen_off_secs = 0.0
    screen_off_secs = 0.0
    for current, following in zip(events, events[1:]):
        duration = max(0.0, (following["timestamp"] - current["timestamp"]).total_seconds())
        if current["screen_off"]:
            screen_off_secs += duration
            if current["running"]:
                running_screen_off_secs += duration
    if events and last_timestamp and last_timestamp > events[-1]["timestamp"]:
        duration = (last_timestamp - events[-1]["timestamp"]).total_seconds()
        if events[-1]["screen_off"]:
            screen_off_secs += duration
            if events[-1]["running"]:
                running_screen_off_secs += duration
    window = _screen_off_discharge_window(samples, events)
    latest_reverse = reverse_events[-1] if reverse_events else None
    return {
        "battery_history_samples": [
            {**item, "timestamp": _fmt_dt(item["timestamp"])} for item in samples[-20000:]
        ],
        "battery_history_discharge_window": window,
        "battery_history_state_events": [
            {**item, "timestamp": _fmt_dt(item["timestamp"])} for item in events[-20000:]
        ],
        "battery_history_screen_off_secs": round(screen_off_secs, 3),
        "battery_history_screen_off_running_secs": round(running_screen_off_secs, 3),
        "battery_history_reset_count": len(resets),
        "battery_history_resets": resets[-20:],
        "audio_windows": audio_windows[-100:],
        "audio_active_secs": round(sum(item["duration_secs"] for item in audio_windows), 3),
        "current_wakelocks": current_wakelocks[-100:],
        "reverse_charge_events": reverse_events[-100:],
        "reverse_charge_state": latest_reverse["state"] if latest_reverse else None,
        "reverse_charge_lock_seen": bool(mca_lock_lines),
        "reverse_charge_lock_lines": mca_lock_lines[-20:],
        "report_end": _fmt_dt(last_timestamp),
    }
