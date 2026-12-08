"""
cpu_usage.py — 解析 'CPU usage from ...' 块
"""
import re

# "  88% 2102/surfaceflinger: 39% user + 48% kernel / faults: 1824 minor 46 major"
RE_CPU_PROC = re.compile(
    r'^\s+([\d.]+)%\s+(\d+)/([^:]+):\s+([\d.]+)%\s+user\s+\+\s+([\d.]+)%\s+kernel'
)
# "  44% TOTAL: 19% user + 21% kernel + 0% iowait + 3.2% irq"
RE_CPU_TOTAL = re.compile(
    r'^\s+([\d.]+)%\s+TOTAL:\s+([\d.]+)%\s+user\s+\+\s+([\d.]+)%\s+kernel'
    r'(?:\s+\+\s+([\d.]+)%\s+iowait)?(?:\s+\+\s+([\d.]+)%\s+irq)?'
)
# "CPU usage from NNNms to NNNms ago (timestamp1 to timestamp2):"
RE_CPU_HEADER = re.compile(
    r'CPU usage from\s+(\d+)ms to\s+(\d+)ms ago\s+\(([^)]+)\)'
)


def parse_cpu_usage(lines: list[str]) -> dict:
    """
    返回:
      window: 采样时间窗口描述
      total_pct: CPU 总占用%
      user_pct / kernel_pct / iowait_pct / irq_pct
      processes: top-20 进程列表
    """
    result = {
        "window": "",
        "total_pct": 0.0,
        "user_pct": 0.0,
        "kernel_pct": 0.0,
        "iowait_pct": 0.0,
        "irq_pct": 0.0,
        "processes": [],
    }
    procs = []

    for line in lines:
        if not result["window"]:
            m = RE_CPU_HEADER.search(line)
            if m:
                result["window"] = m.group(3)

        mt = RE_CPU_TOTAL.search(line)
        if mt:
            result["total_pct"] = float(mt.group(1))
            result["user_pct"] = float(mt.group(2))
            result["kernel_pct"] = float(mt.group(3))
            if mt.group(4):
                result["iowait_pct"] = float(mt.group(4))
            if mt.group(5):
                result["irq_pct"] = float(mt.group(5))
            continue

        mp = RE_CPU_PROC.search(line)
        if mp:
            procs.append({
                "total_pct": float(mp.group(1)),
                "pid": int(mp.group(2)),
                "process": mp.group(3).strip(),
                "user_pct": float(mp.group(4)),
                "kernel_pct": float(mp.group(5)),
            })

    result["processes"] = sorted(procs, key=lambda x: -x["total_pct"])[:20]
    return result
