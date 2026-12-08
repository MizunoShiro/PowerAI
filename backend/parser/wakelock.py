"""
wakelock.py — 解析 Partial/Full Wakelock Log，配对 ACQ/REL 计算持锁时长
"""
import re
from collections import defaultdict
from datetime import datetime

# "  04-18 11:15:34.154 - 6100 (com.miui.huanji,...) - ACQ *launch* (partial)"
RE_WL_LINE = re.compile(
    r'(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+-\s+(\S+)\s+\(([^)]+)\)\s+-\s+'
    r'(ACQ|REL)\s+(.+?)(?:\s+\(([^)]+)\))?\s*$'
)

# PMS 当前持锁行（非 ACQ/REL 对，是状态快照）
# "  PARTIAL_WAKE_LOCK  'lockname' ACQ=-2s893ms (uid=1000 ...)"
RE_PMS_WL = re.compile(
    r"PARTIAL_WAKE_LOCK\s+['\"]([^'\"]+)['\"]\s+ACQ=([\-\d]+[ms]+).*?uid=(\d+)"
)


def _parse_ts(ts_str: str) -> float:
    """把 'MM-DD HH:MM:SS.mmm' 转为浮点秒（用年 2000 兜底）。"""
    try:
        dt = datetime.strptime("2000-" + ts_str.strip(), "%Y-%m-%d %H:%M:%S.%f")
        return dt.timestamp()
    except Exception:
        return 0.0


def parse_wakelock_log(lines: list[str], log_type: str = "partial") -> list[dict]:
    """
    ACQ/REL 配对，聚合同 (uid, package, lock_name) 的持锁信息。
    返回按 total_hold_ms 降序的列表，最多 50 条。
    """
    # pending_acq[key] = list of acq timestamps
    pending_acq: dict[str, list[float]] = defaultdict(list)
    aggregated: dict[str, dict] = {}
    last_ts = 0.0

    for line in lines:
        m = RE_WL_LINE.search(line)
        if not m:
            continue
        ts_str, uid, pkg_raw, action, lock_raw, wl_type = m.groups()
        pkg = pkg_raw.split(",")[0].strip()
        lock = lock_raw.strip()
        key = f"{uid}|{pkg}|{lock}"

        ts = _parse_ts(ts_str)
        last_ts = max(last_ts, ts)

        if key not in aggregated:
            aggregated[key] = {
                "uid": uid,
                "package": pkg,
                "lock_name": lock,
                "lock_type": wl_type or log_type,
                "count": 0,
                "total_hold_ms": 0,
                "max_hold_ms": 0,
                "unreleased": False,
                "current_hold_ms": 0,
                "first_acq_ts": "",
                "last_acq_ts": "",
                "last_rel_ts": "",
            }

        if action == "ACQ":
            pending_acq[key].append(ts)
            if not aggregated[key]["first_acq_ts"]:
                aggregated[key]["first_acq_ts"] = ts_str
            aggregated[key]["last_acq_ts"] = ts_str
        elif action == "REL":
            if pending_acq[key]:
                acq_ts = pending_acq[key].pop(0)
                hold_ms = int((ts - acq_ts) * 1000)
                if hold_ms > 0:
                    agg = aggregated[key]
                    agg["count"] += 1
                    agg["total_hold_ms"] += hold_ms
                    agg["max_hold_ms"] = max(agg["max_hold_ms"], hold_ms)
                    agg["last_rel_ts"] = ts_str

    # 未释放的锁
    for key, acq_list in pending_acq.items():
        if acq_list and key in aggregated:
            aggregated[key]["unreleased"] = True
            aggregated[key]["count"] += len(acq_list)
            current_hold = max(0, int((last_ts - acq_list[-1]) * 1000))
            aggregated[key]["current_hold_ms"] = current_hold
            aggregated[key]["total_hold_ms"] += current_hold
            aggregated[key]["max_hold_ms"] = max(aggregated[key]["max_hold_ms"], current_hold)

    result = sorted(aggregated.values(), key=lambda x: -x["total_hold_ms"])
    return result[:50]
