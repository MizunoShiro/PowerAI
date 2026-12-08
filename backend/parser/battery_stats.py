"""
battery_stats.py — 解析 Drain stats 和 Statistics since last charge 块
"""
import re
from collections import defaultdict

# "  NonDoze NonIntr:      5m      8mAh(  1%)     82.3mAh/h"
# "  NonDoze    Intr:    344m   3652mAh( 40%)    635.9mAh/h"
RE_DRAIN = re.compile(
    r'(NonDoze|Deep|Light)\s+(NonIntr|Intr):\s+'
    r'(\d+)m\s+([\-\d.]+)mAh\(\s*\d+%\)\s+([\-\d.]+)mAh/h'
)

# "  Discharge: 2.00 mAh"  or "Discharge: 2.00mAh"
RE_DISCHARGE_MAH = re.compile(r'Discharge:\s+([\d.]+)\s*mAh')

# "Estimated battery capacity: 9200 mAh"
RE_CAPACITY = re.compile(r'Estimated battery capacity:\s+(\d+)\s*mAh')
RE_LEARNED_CAPACITY = re.compile(r'Last learned battery capacity:\s+(\d+)\s*mAh')
RE_MIN_CAPACITY = re.compile(r'Min learned battery capacity:\s+(\d+)\s*mAh')
RE_MAX_CAPACITY = re.compile(r'Max learned battery capacity:\s+(\d+)\s*mAh')

# "Screen on: 6h 33m 42s 703ms (100.0%) 0x"
RE_SCREEN_ON = re.compile(r'Screen on:\s+([\dh ms]+?)\s*\(')

# "Time on battery: 6h 33m 42s 703ms (100.0%) realtime, 13m 36s 472ms (1.5%) uptime"
RE_TIME_ON_BATT = re.compile(
    r'Time on battery:\s+(?P<realtime>[\dh ms]+?)\s*\([^)]*\)\s*realtime,\s*'
    r'(?P<uptime>[\dh ms]+?)\s*\([^)]*\)\s*uptime'
)
RE_TIME_ON_BATT_SCREEN_OFF = re.compile(
    r'Time on battery screen off:\s+(?P<realtime>[\dh ms]+?)\s*\([^)]*\)\s*realtime,\s*'
    r'(?P<uptime>[\dh ms]+?)\s*\([^)]*\)\s*uptime'
)

# "  UID u0a144: 26.2 fg: 2.98 ... bg: 8.69 ..."
RE_UID_POWER = re.compile(
    r'^\s+UID\s+([\w]+):\s+([\d.]+)'
    r'(?:.*?fg:\s*([\d.]+))?'
    r'(?:.*?bg:\s*([\d.]+))?'
)

# discharge step: "#0: +23m12s638ms to 42 (screen-on, ...)"
RE_STEP = re.compile(
    r'#(\d+):\s+\+(\d+)m(\d+)s\d+ms\s+to\s+(\d+)\s+\(([^)]+)\)'
)

RE_DISCHARGE_COMPONENT = re.compile(
    r'^\s*(?P<label>Screen off|Screen on|Screen doze|Device light doze|Device deep doze)'
    r' discharge:\s+(?P<mah>[\-\d.]+)\s*mAh',
    re.IGNORECASE,
)
RE_SYSTEM_STARTS = re.compile(r'System starts:\s*(?P<count>\d+)')
RE_TOTAL_WAKELOCK = re.compile(
    r'Total (?P<kind>full|partial) wakelock time:\s+(?P<duration>[^\r\n]+)'
)
RE_FULL_IDLE = re.compile(
    r'Device full idling:\s+(?P<duration>[^\r\n]+?)\s*\([^)]*\)'
)
RE_IDLE_MODE = re.compile(
    r'Idle mode full time:\s+(?P<duration>[^\r\n]+?)\s*\([^)]*\)'
)


def _parse_duration_secs(text: str) -> float:
    """把 '6h 33m 42s' 形式转为秒数。"""
    total = 0.0
    for m in re.finditer(r'(\d+)\s*h', text):
        total += int(m.group(1)) * 3600
    for m in re.finditer(r'(\d+)\s*m', text):
        total += int(m.group(1)) * 60
    for m in re.finditer(r'(\d+)\s*s', text):
        total += int(m.group(1))
    return total


def parse_drain_stats(lines: list[str]) -> dict:
    """
    解析 'Drain stats:' 块。
    返回:
      nonDoze_intr_rate_mah_h   — 亮屏互动放电率（核心指标）
      nonDoze_nonintr_rate_mah_h
      deep_nonintr_rate_mah_h
    """
    result = {
        "nonDoze_intr_rate_mah_h": 0.0,
        "nonDoze_nonintr_rate_mah_h": 0.0,
        "deep_nonintr_rate_mah_h": 0.0,
        "drain_stats_raw": [],
    }
    for line in lines:
        m = RE_DRAIN.search(line)
        if not m:
            continue
        mode, kind, minutes, mah, rate = m.groups()
        rate_f = float(rate)
        result["drain_stats_raw"].append({
            "mode": mode, "kind": kind,
            "minutes": int(minutes), "mah": float(mah), "rate_mah_h": rate_f
        })
        if mode == "NonDoze" and kind == "Intr":
            result["nonDoze_intr_rate_mah_h"] = rate_f
        elif mode == "NonDoze" and kind == "NonIntr":
            result["nonDoze_nonintr_rate_mah_h"] = rate_f
        elif mode == "Deep" and kind == "NonIntr":
            result["deep_nonintr_rate_mah_h"] = rate_f
    return result


def parse_statistics_block(lines: list[str]) -> dict:
    """
    解析 'Statistics since last charge:' 块。
    返回: discharge_mah, capacity_mah, screen_on_secs, time_on_battery_secs, power_by_uid
    """
    result = {
        "discharge_mah": 0.0,
        "capacity_mah": 0,
        "estimated_capacity_mah": 0,
        "last_learned_capacity_mah": 0,
        "min_learned_capacity_mah": 0,
        "max_learned_capacity_mah": 0,
        "screen_on_secs": 0.0,
        "time_on_battery_secs": 0.0,
        "time_on_battery_realtime_secs": 0.0,
        "time_on_battery_uptime_secs": 0.0,
        "screen_off_realtime_secs": 0.0,
        "screen_off_uptime_secs": 0.0,
        "screen_off_discharge_mah": 0.0,
        "screen_on_discharge_mah": 0.0,
        "screen_doze_discharge_mah": 0.0,
        "device_deep_doze_discharge_mah": 0.0,
        "system_starts": 0,
        "full_wakelock_secs": 0.0,
        "partial_wakelock_secs": 0.0,
        "full_idle_secs": 0.0,
        "idle_mode_full_secs": 0.0,
        "power_by_uid": [],
    }
    uid_power: dict[str, dict] = {}

    for line in lines:
        if not result["discharge_mah"]:
            m = RE_DISCHARGE_MAH.search(line)
            if m:
                result["discharge_mah"] = float(m.group(1))

        m = RE_CAPACITY.search(line)
        if m and not result["estimated_capacity_mah"]:
            result["estimated_capacity_mah"] = int(m.group(1))
            result["capacity_mah"] = result["estimated_capacity_mah"]

        m = RE_LEARNED_CAPACITY.search(line)
        if m and not result["last_learned_capacity_mah"]:
            result["last_learned_capacity_mah"] = int(m.group(1))

        m = RE_MIN_CAPACITY.search(line)
        if m and not result["min_learned_capacity_mah"]:
            result["min_learned_capacity_mah"] = int(m.group(1))

        m = RE_MAX_CAPACITY.search(line)
        if m and not result["max_learned_capacity_mah"]:
            result["max_learned_capacity_mah"] = int(m.group(1))

        if not result["screen_on_secs"]:
            m = RE_SCREEN_ON.search(line)
            if m:
                result["screen_on_secs"] = _parse_duration_secs(m.group(1))

        m = RE_TIME_ON_BATT.search(line)
        if m:
            result["time_on_battery_realtime_secs"] = _parse_duration_secs(m.group("realtime"))
            result["time_on_battery_uptime_secs"] = _parse_duration_secs(m.group("uptime"))
            result["time_on_battery_secs"] = result["time_on_battery_realtime_secs"]

        m = RE_TIME_ON_BATT_SCREEN_OFF.search(line)
        if m:
            result["screen_off_realtime_secs"] = _parse_duration_secs(m.group("realtime"))
            result["screen_off_uptime_secs"] = _parse_duration_secs(m.group("uptime"))

        m = RE_DISCHARGE_COMPONENT.search(line)
        if m:
            label = m.group("label").lower()
            value = float(m.group("mah"))
            if label == "screen off":
                result["screen_off_discharge_mah"] = value
            elif label == "screen on":
                result["screen_on_discharge_mah"] = value
            elif label == "screen doze":
                result["screen_doze_discharge_mah"] = value
            elif label == "device deep doze":
                result["device_deep_doze_discharge_mah"] = value

        m = RE_SYSTEM_STARTS.search(line)
        if m:
            result["system_starts"] = int(m.group("count"))

        m = RE_TOTAL_WAKELOCK.search(line)
        if m:
            seconds = _parse_duration_secs(m.group("duration"))
            if m.group("kind") == "full":
                result["full_wakelock_secs"] = seconds
            else:
                result["partial_wakelock_secs"] = seconds

        m = RE_FULL_IDLE.search(line)
        if m:
            result["full_idle_secs"] = _parse_duration_secs(m.group("duration"))

        m = RE_IDLE_MODE.search(line)
        if m:
            result["idle_mode_full_secs"] = _parse_duration_secs(m.group("duration"))

        # UID power
        m = RE_UID_POWER.match(line)
        if m:
            uid, total, fg, bg = m.groups()
            uid_power[uid] = {
                "uid": uid,
                "mah": float(total),
                "fg_mah": float(fg) if fg else 0.0,
                "bg_mah": float(bg) if bg else 0.0,
            }

    result["power_by_uid"] = sorted(uid_power.values(), key=lambda x: -x["mah"])[:30]
    if not result["capacity_mah"]:
        result["capacity_mah"] = (
            result["last_learned_capacity_mah"]
            or result["max_learned_capacity_mah"]
            or result["min_learned_capacity_mah"]
        )
    return result
