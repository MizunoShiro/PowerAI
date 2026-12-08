"""
memory.py — 解析 /proc/meminfo 及 kswapd 相关事件
"""
import re

RE_MEM_LINE = re.compile(r'^(MemFree|MemAvailable|SwapTotal|SwapFree|MemTotal):\s+(\d+)\s+kB')
RE_KSWAPD_SSRU = re.compile(r'kswapd0=([\d.]+)')
RE_AM_CPU_KSWAPD = re.compile(r'am_cpu\s*:\s*\[91,0,kswapd0,(\d+),0,(\d+)\]')


def parse_meminfo(lines: list[str]) -> dict:
    """
    返回内存快照 + kswapd 活跃度。
    """
    result = {
        "mem_total_kb": 0,
        "mem_free_kb": 0,
        "mem_available_kb": 0,
        "swap_total_kb": 0,
        "swap_free_kb": 0,
        "swap_used_kb": 0,
        "kswapd_ssru_pct": 0.0,    # SSRU 采样中 kswapd0 CPU%
        "kswapd_cpu_events": 0,
        "kswapd_total_cpu_ms": 0,
    }
    kswapd_pcts = []

    for line in lines:
        m = RE_MEM_LINE.match(line)
        if m:
            key_map = {
                "MemTotal": "mem_total_kb",
                "MemFree": "mem_free_kb",
                "MemAvailable": "mem_available_kb",
                "SwapTotal": "swap_total_kb",
                "SwapFree": "swap_free_kb",
            }
            field = key_map.get(m.group(1))
            if field:
                result[field] = int(m.group(2))
            continue

        ms = RE_KSWAPD_SSRU.search(line)
        if ms:
            kswapd_pcts.append(float(ms.group(1)))

        mc = RE_AM_CPU_KSWAPD.search(line)
        if mc:
            result["kswapd_cpu_events"] += 1
            result["kswapd_total_cpu_ms"] += int(mc.group(1))

    result["swap_used_kb"] = result["swap_total_kb"] - result["swap_free_kb"]
    if kswapd_pcts:
        result["kswapd_ssru_pct"] = round(sum(kswapd_pcts) / len(kswapd_pcts), 2)

    return result
