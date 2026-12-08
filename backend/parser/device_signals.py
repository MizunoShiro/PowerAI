"""Parse display brightness, audio volume, and related device signals."""

from __future__ import annotations

import re
from collections.abc import Iterable


_RE_TIMESTAMP = re.compile(
    r"(?P<timestamp>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:[.:]\d{3})?)"
)
_RE_BRIGHTNESS_EVENT = re.compile(
    r"BrightnessEvent:\s+"
    r"brt=(?P<brt>[-+]?\d+(?:\.\d+)?)\s*\((?P<percent>[-+]?\d+(?:\.\d+)?)%\),\s*"
    r"nits=\s*(?P<nits>[-+]?\d+(?:\.\d+)?).*?"
    r"reason=(?P<reason>[^,]+).*?"
    r"state=(?P<state>[^,]+).*?"
    r"policy=(?P<policy>[^,]+)"
)
_RE_THERMAL_BRIGHTNESS = re.compile(
    r"(?P<timestamp>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})[^\n]*?"
    r"\[(?:brigntness|brightness)\s+(?P<brightness>-?\d+)\]"
    r"\[(?:dbv_brigntness|dbv_brightness)\s+(?P<dbv>-?\d+)\]",
    re.IGNORECASE,
)
_RE_VOLUME_EVENT = re.compile(
    r"(?:(?:sending\s+)?VOLUME_CHANGED\s+stream:|setStreamVolume\(stream:)"
    r"(?P<stream>STREAM_[A-Z_]+)\s+index:(?P<index>-?\d+)"
    r"(?:\s+\(?(?:was:|oldIndex:)\s*(?P<previous>-?\d+)\)?)?",
    re.IGNORECASE,
)
_RE_VOLUME_CHANGED_EVENT = re.compile(
    r"volume_changed:\s*\[\s*"
    r"(?P<stream>\d+)\s*,\s*(?P<previous>-?\d+)\s*,\s*"
    r"(?P<index>-?\d+)\s*,\s*(?P<maximum>-?\d+)"
    r"(?:\s*,\s*(?P<caller>[^\]]+))?\s*\]",
    re.IGNORECASE,
)
_RE_VOLUME_SNAPSHOT = re.compile(
    r"(?P<stream>STREAM_[A-Z_]+):(?P<index>-?\d+)\s*\["
    r"(?P<minimum>-?\d+)\.\.(?P<maximum>-?\d+)\]"
)
_VOLUME_STREAM_NAMES = {
    0: "STREAM_VOICE_CALL",
    1: "STREAM_SYSTEM",
    2: "STREAM_RING",
    3: "STREAM_MUSIC",
    4: "STREAM_ALARM",
    5: "STREAM_NOTIFICATION",
    6: "STREAM_BLUETOOTH_SCO",
    7: "STREAM_SYSTEM_ENFORCED",
    8: "STREAM_DTMF",
    9: "STREAM_TTS",
    10: "STREAM_ACCESSIBILITY",
    11: "STREAM_ASSISTANT",
}
_RE_SUBSYSTEM_HEADER = re.compile(
    r"\[xiaomi_power\]\s+\[(?P<wall_time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]"
)
_RE_SUBSYSTEM_STATE = re.compile(
    r"soc_rpmh_master_print_one:\s+(?P<name>[a-z0-9_]+):"
    r"\d+:\d+\s+sleep increased:"
    r"(?P<sleep_count>\d+):(?P<sleep_duration_ns>\d+)",
    re.IGNORECASE,
)


def _timestamp(line: str) -> str:
    match = _RE_TIMESTAMP.search(line)
    return match.group("timestamp") if match else ""


def _number(value: str) -> float | int:
    return float(value) if "." in value else int(value)


def _volume_percent(index: int, minimum: int, maximum: int) -> float | None:
    span = maximum - minimum
    if span <= 0:
        return None
    return round((index - minimum) / span * 100, 1)


def _parse_brightness_event(line: str) -> dict | None:
    match = _RE_BRIGHTNESS_EVENT.search(line)
    if not match:
        return None
    data = match.groupdict()
    return {
        "timestamp": _timestamp(line),
        "brightness": _number(data["brt"]),
        "percent": _number(data["percent"]),
        "nits": _number(data["nits"]),
        "reason": data["reason"].strip(),
        "state": data["state"].strip(),
        "policy": data["policy"].strip(),
        "source": "BrightnessEvent",
    }


def _parse_thermal_brightness(line: str) -> dict | None:
    match = _RE_THERMAL_BRIGHTNESS.search(line)
    if not match:
        return None
    data = match.groupdict()
    return {
        "timestamp": data["timestamp"],
        "brightness": int(data["brightness"]),
        "dbv_brightness": int(data["dbv"]),
        "source": "thermal_dump",
    }


def _parse_volume_event(line: str) -> dict | None:
    match = _RE_VOLUME_EVENT.search(line)
    if match:
        data = match.groupdict()
        previous = data["previous"]
        if previous is None:
            previous_match = re.search(r"(?:was:|oldIndex:)\s*(-?\d+)", line)
            previous = previous_match.group(1) if previous_match else None
        return {
            "timestamp": _timestamp(line),
            "stream": data["stream"].upper(),
            "index": int(data["index"]),
            "previous_index": int(previous) if previous is not None else None,
            "action": "set" if "setStreamVolume" in line else "changed",
            "source": "AudioService",
        }

    changed = _RE_VOLUME_CHANGED_EVENT.search(line)
    if not changed:
        return None
    data = changed.groupdict()
    maximum = int(data["maximum"])
    scale = 10 if maximum > 30 else 1
    stream_id = int(data["stream"])
    return {
        "timestamp": _timestamp(line),
        "stream": _VOLUME_STREAM_NAMES.get(stream_id, f"STREAM_{stream_id}"),
        "index": int(data["index"]) / scale,
        "previous_index": int(data["previous"]) / scale,
        "min_index": 0,
        "max_index": maximum / scale,
        "percent": _volume_percent(int(data["index"]), 0, maximum),
        "caller": (data["caller"] or "").strip(),
        "action": "changed",
        "source": "EventLog",
    }


def _parse_volume_snapshot(line: str) -> tuple[str, dict] | None:
    match = _RE_VOLUME_SNAPSHOT.search(line)
    if not match:
        return None
    data = match.groupdict()
    stream = data["stream"].upper()
    index = int(data["index"])
    minimum = int(data["minimum"])
    maximum = int(data["maximum"])
    scale = 10 if maximum > 30 else 1
    return stream, {
        "stream": stream,
        "index": index / scale,
        "min_index": minimum / scale,
        "max_index": maximum / scale,
        "percent": _volume_percent(index, minimum, maximum),
        "timestamp": _timestamp(line),
        "source": "VolumeDialogControllerImpl",
    }


def parse_device_signals(lines: Iterable[str]) -> dict:
    """Parse display and audio signals from bugreport and board dump lines."""
    brightness_events: list[dict] = []
    thermal_samples: list[dict] = []
    volume_events: list[dict] = []
    volume_streams: dict[str, dict] = {}
    seen_brightness: set[tuple] = set()
    seen_thermal: set[tuple[str, int, int]] = set()
    seen_volume: set[tuple] = set()
    subsystem_states: list[dict] = []
    current_subsystem_state: dict | None = None
    current_wall_time = ""

    for line in lines:
        header = _RE_SUBSYSTEM_HEADER.search(line)
        if header:
            current_wall_time = header.group("wall_time")
            current_subsystem_state = {
                "wallTime": current_wall_time,
                "uptime": None,
                "values": {},
            }
            subsystem_states.append(current_subsystem_state)

        subsystem = _RE_SUBSYSTEM_STATE.search(line)
        if subsystem:
            if current_subsystem_state is None:
                current_subsystem_state = {
                    "wallTime": current_wall_time,
                    "uptime": None,
                    "values": {},
                }
                subsystem_states.append(current_subsystem_state)
            values = subsystem.groupdict()
            sleep_count = int(values["sleep_count"])
            sleep_duration_ns = int(values["sleep_duration_ns"])
            current_subsystem_state["values"][values["name"].lower()] = {
                "sleeping": sleep_count > 0 or sleep_duration_ns > 0,
                "sleepCount": sleep_count,
                "sleepDurationNs": sleep_duration_ns,
            }

        brightness = _parse_brightness_event(line)
        if brightness:
            key = (
                brightness["timestamp"],
                brightness["brightness"],
                brightness["percent"],
                brightness["nits"],
                brightness["reason"],
                brightness["state"],
            )
            if key not in seen_brightness:
                seen_brightness.add(key)
                brightness_events.append(brightness)

        thermal = _parse_thermal_brightness(line)
        if thermal:
            key = (
                thermal["timestamp"],
                thermal["brightness"],
                thermal["dbv_brightness"],
            )
            if key not in seen_thermal:
                seen_thermal.add(key)
                thermal_samples.append(thermal)

        volume = _parse_volume_event(line)
        if volume:
            key = (
                volume["timestamp"],
                volume["stream"],
                volume["index"],
                volume["previous_index"],
                volume["action"],
            )
            if key not in seen_volume:
                seen_volume.add(key)
                volume_events.append(volume)

        snapshot = _parse_volume_snapshot(line)
        if snapshot:
            stream, values = snapshot
            volume_streams[stream] = values

    for event in volume_events:
        stream = volume_streams.get(event["stream"])
        if stream:
            event["min_index"] = stream["min_index"]
            event["max_index"] = stream["max_index"]
            event["percent"] = _volume_percent(
                event["index"], stream["min_index"], stream["max_index"]
            )

    on_events = [
        event for event in brightness_events
        if str(event.get("state", "")).upper() == "ON"
    ]
    nits = [float(event["nits"]) for event in on_events if event["nits"] >= 0]
    percent = [float(event["percent"]) for event in on_events if event["percent"] >= 0]
    nonzero_thermal = [
        sample for sample in thermal_samples
        if sample["brightness"] != 0 or sample["dbv_brightness"] != 0
    ]
    max_thermal = max(
        nonzero_thermal,
        key=lambda sample: (sample["brightness"], sample["dbv_brightness"]),
        default=None,
    )
    thermal_level_counts: dict[tuple[int, int], dict] = {}
    for sample in nonzero_thermal:
        key = (sample["brightness"], sample["dbv_brightness"])
        level = thermal_level_counts.setdefault(
            key,
            {
                "brightness": sample["brightness"],
                "dbv_brightness": sample["dbv_brightness"],
                "sample_count": 0,
                "first_timestamp": sample["timestamp"],
                "last_timestamp": sample["timestamp"],
            },
        )
        level["sample_count"] += 1
        level["last_timestamp"] = sample["timestamp"]

    return {
        "brightness_events": brightness_events[-300:],
        "brightness_event_count": len(brightness_events),
        "brightness_summary": {
            "on_event_count": len(on_events),
            "average_nits": round(sum(nits) / len(nits), 2) if nits else 0.0,
            "max_nits": max(nits) if nits else 0.0,
            "average_percent": round(sum(percent) / len(percent), 2) if percent else 0.0,
            "max_percent": max(percent) if percent else 0.0,
        },
        "thermal_brightness_samples": thermal_samples[-500:],
        "thermal_brightness_sample_count": len(thermal_samples),
        "thermal_brightness_latest_nonzero": max(
            nonzero_thermal,
            key=lambda sample: sample["timestamp"],
            default=None,
        ),
        "thermal_brightness_max": max_thermal,
        "thermal_brightness_levels": sorted(
            thermal_level_counts.values(),
            key=lambda level: (level["brightness"], level["dbv_brightness"]),
        ),
        "volume_events": volume_events[-300:],
        "volume_event_count": len(volume_events),
        "volume_streams": volume_streams,
        "subsystem_states": subsystem_states[-20:],
    }

