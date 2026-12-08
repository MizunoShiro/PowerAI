"""
errors.py — 解析 am_proc_died、ANR、crash loop 检测
"""
import re
from collections import defaultdict
from datetime import datetime

# "I am_proc_died: [0,4993,WebViewLoader-arm64-v8a,-700,0]"
RE_PROC_DIED = re.compile(
    r'(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+).*?I am_proc_died\s*:\s*\[(\d+),(\d+),([^,]+),(-?\d+),(\d+)\]'
)

# "I am_anr: [user, pid, process, flags, reason]"
RE_ANR = re.compile(
    r'I am_anr\s*:\s*\[(\d+),(\d+),([^,]+),([^,]+),([^\]]+)\]'
)

CRASH_LOOP_WINDOW_SECS = 600   # 10 分钟内
CRASH_LOOP_MIN_COUNT = 3


def _parse_ts(ts_str: str) -> float:
    try:
        dt = datetime.strptime("2000-" + ts_str.strip(), "%Y-%m-%d %H:%M:%S.%f")
        return dt.timestamp()
    except Exception:
        return 0.0


def parse_errors_from_lines(lines: list[str]) -> dict:
    """
    返回:
      proc_died_count, anr_count
      top_dying: [{process, count, exit_codes}]
      crash_loops: [{process, count, window_secs, deaths_per_hour}]
      anrs: [{process, reason}]
    """
    # proc deaths: process -> list of (ts, exit_code)
    deaths: dict[str, list[tuple[float, int]]] = defaultdict(list)
    anrs: list[dict] = []

    for line in lines:
        m = RE_PROC_DIED.search(line)
        if m:
            ts_str, user, pid, proc, exit_code, importance = m.groups()
            ts = _parse_ts(ts_str)
            deaths[proc.strip()].append((ts, int(exit_code)))

        m2 = RE_ANR.search(line)
        if m2:
            user, pid, proc, flags, reason = m2.groups()
            anrs.append({"process": proc.strip(), "reason": reason.strip()})

    # top dying processes
    top_dying = sorted(
        [
            {
                "process": proc,
                "count": len(events),
                "exit_codes": list({e for _, e in events}),
            }
            for proc, events in deaths.items()
        ],
        key=lambda x: -x["count"],
    )[:15]

    # crash loop detection
    crash_loops = []
    for proc, events in deaths.items():
        if len(events) < CRASH_LOOP_MIN_COUNT:
            continue
        timestamps = sorted(t for t, _ in events if t > 0)
        # sliding window
        max_in_window = 0
        for i, t_start in enumerate(timestamps):
            count = sum(1 for t in timestamps if t_start <= t <= t_start + CRASH_LOOP_WINDOW_SECS)
            max_in_window = max(max_in_window, count)
        if max_in_window >= CRASH_LOOP_MIN_COUNT:
            hours = (max(t for t, _ in events) - min(t for t, _ in events)) / 3600 if events else 1
            crash_loops.append({
                "process": proc,
                "total_deaths": len(events),
                "max_deaths_in_10min": max_in_window,
                "deaths_per_hour": round(len(events) / max(hours, 0.017), 1),
            })
    crash_loops.sort(key=lambda x: -x["total_deaths"])

    return {
        "proc_died_count": sum(len(v) for v in deaths.values()),
        "anr_count": len(anrs),
        "top_dying": top_dying,
        "crash_loops": crash_loops[:10],
        "anrs": anrs[:10],
    }
