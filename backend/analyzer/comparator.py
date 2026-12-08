"""
comparator.py — 对比正常/异常指标，生成 diff_table
支持 bugreport vs bugreport / trace vs trace / 混合模式
"""
from __future__ import annotations


def _fmt_mah_h(v: float) -> str:
    return f"{v:.1f} mAh/h" if v else "N/A"

def _fmt_mah(v: float) -> str:
    return f"{v:.2f} mAh" if v else "N/A"

def _fmt_pct(v: float) -> str:
    return f"{v:.1f}%"

def _fmt_mb(kb: int) -> str:
    return f"{kb // 1024} MB" if kb else "N/A"

def _fmt_mhz(mhz: float) -> str:
    return f"{mhz:.0f} MHz" if mhz else "N/A"

def _delta_pct(normal: float, abnormal: float) -> tuple[str, float]:
    if normal == 0:
        if abnormal == 0:
            return "N/A", 0.0
        return f"+∞", 999.0
    delta = (abnormal - normal) / normal * 100
    sign = "+" if delta >= 0 else ""
    return f"{sign}{delta:.0f}%", delta

def _severity(delta_pct: float, warn_thresh: float, crit_thresh: float) -> str:
    if abs(delta_pct) >= crit_thresh:
        return "critical"
    if abs(delta_pct) >= warn_thresh:
        return "warn"
    return "ok"

def _is_trace(result: dict) -> bool:
    return result.get("metadata", {}).get("source_type") == "trace"


def build_diff_table(normal: dict, abnormal: dict) -> list[dict]:
    rows = []

    def row(metric: str, n_val: str, a_val: str, n_raw: float, a_raw: float,
            warn=50.0, crit=100.0, skip_if_zero=True) -> dict | None:
        if skip_if_zero and n_raw == 0 and a_raw == 0:
            return None
        delta_str, dp = _delta_pct(n_raw, a_raw)
        return {
            "metric": metric,
            "normal_value": n_val,
            "abnormal_value": a_val,
            "delta": delta_str,
            "delta_pct": round(dp, 1),
            "severity": _severity(dp, warn, crit),
        }

    def add(r):
        if r is not None:
            rows.append(r)

    nb = normal.get("battery", {})
    ab = abnormal.get("battery", {})

    # ---- 放电率（仅 bugreport 有数据）----
    add(row(
        "屏亮互动放电率 (NonDoze Intr)",
        _fmt_mah_h(nb.get("nonDoze_intr_rate_mah_h", 0)),
        _fmt_mah_h(ab.get("nonDoze_intr_rate_mah_h", 0)),
        nb.get("nonDoze_intr_rate_mah_h", 0),
        ab.get("nonDoze_intr_rate_mah_h", 0),
        warn=40, crit=80,
    ))
    add(row(
        "深睡放电率 (Deep NonIntr)",
        _fmt_mah_h(nb.get("deep_nonintr_rate_mah_h", 0)),
        _fmt_mah_h(ab.get("deep_nonintr_rate_mah_h", 0)),
        nb.get("deep_nonintr_rate_mah_h", 0),
        ab.get("deep_nonintr_rate_mah_h", 0),
        warn=50, crit=150,
    ))
    add(row(
        "总放电量",
        _fmt_mah(nb.get("discharge_mah", 0)),
        _fmt_mah(ab.get("discharge_mah", 0)),
        nb.get("discharge_mah", 0),
        ab.get("discharge_mah", 0),
        warn=50, crit=150,
    ))
    add(row(
        "亮屏时长",
        f"{nb.get('screen_on_secs',0)/60:.1f} min" if nb.get('screen_on_secs') else "N/A",
        f"{ab.get('screen_on_secs',0)/60:.1f} min" if ab.get('screen_on_secs') else "N/A",
        nb.get("screen_on_secs", 0),
        ab.get("screen_on_secs", 0),
        warn=200, crit=500, skip_if_zero=True,
    ))

    # ---- CPU ----
    nc = normal.get("cpu", {})
    ac = abnormal.get("cpu", {})
    n_cpu_total = nc.get("total_pct", 0)
    a_cpu_total = ac.get("total_pct", 0)
    if n_cpu_total or a_cpu_total:
        add(row(
            "CPU 总占用率",
            _fmt_pct(n_cpu_total),
            _fmt_pct(a_cpu_total),
            n_cpu_total,
            a_cpu_total,
            warn=30, crit=80, skip_if_zero=False,
        ))

    # Top CPU 进程（取 #1）
    n_top = nc.get("processes", [{}])[0] if nc.get("processes") else {}
    a_top = ac.get("processes", [{}])[0] if ac.get("processes") else {}
    if n_top or a_top:
        rows.append({
            "metric": "Top CPU 进程",
            "normal_value": f"{n_top.get('process','N/A')} ({_fmt_pct(n_top.get('total_pct',0))})" if n_top else "N/A",
            "abnormal_value": f"{a_top.get('process','N/A')} ({_fmt_pct(a_top.get('total_pct',0))})" if a_top else "N/A",
            "delta": "—",
            "delta_pct": 0.0,
            "severity": "critical" if a_top.get("total_pct", 0) > 50 else "warn" if a_top.get("total_pct", 0) > 20 else "ok",
        })

    # ---- Trace 专有：CPU 频率 ----
    n_trace = normal.get("trace_extra") or {}
    a_trace = abnormal.get("trace_extra") or {}
    n_freq = n_trace.get("cpu_freq", {})
    a_freq = a_trace.get("cpu_freq", {})
    if n_freq or a_freq:
        n_avg_mhz = _avg_cpu_freq(n_freq)
        a_avg_mhz = _avg_cpu_freq(a_freq)
        add(row(
            "CPU 平均频率（所有核）",
            _fmt_mhz(n_avg_mhz),
            _fmt_mhz(a_avg_mhz),
            n_avg_mhz,
            a_avg_mhz,
            warn=20, crit=50, skip_if_zero=True,
        ))
        # 各核频率详情
        all_cpu_ids = sorted(set(list(n_freq.keys()) + list(a_freq.keys())),
                             key=lambda k: int(k) if str(k).isdigit() else 0)
        for cpu_id in all_cpu_ids:
            n_info = n_freq.get(cpu_id, {})
            a_info = a_freq.get(cpu_id, {})
            n_mhz = n_info.get("avg_mhz", 0)
            a_mhz = a_info.get("avg_mhz", 0)
            if not n_mhz and not a_mhz:
                continue
            add(row(
                f"  CPU{cpu_id} 平均频率",
                f"{_fmt_mhz(n_mhz)} (max {_fmt_mhz(n_info.get('max_mhz', 0))})" if n_mhz else "N/A",
                f"{_fmt_mhz(a_mhz)} (max {_fmt_mhz(a_info.get('max_mhz', 0))})" if a_mhz else "N/A",
                n_mhz, a_mhz,
                warn=20, crit=50, skip_if_zero=True,
            ))

    # ---- Trace 专有：GPU 频率 ----
    n_gpu_freq = n_trace.get("gpu_freq", {})
    a_gpu_freq = a_trace.get("gpu_freq", {})
    if n_gpu_freq or a_gpu_freq:
        n_gpu_avg = _avg_gpu_freq(n_gpu_freq)
        a_gpu_avg = _avg_gpu_freq(a_gpu_freq)
        add(row(
            "GPU 平均频率（所有核）",
            _fmt_mhz(n_gpu_avg),
            _fmt_mhz(a_gpu_avg),
            n_gpu_avg,
            a_gpu_avg,
            warn=20, crit=50, skip_if_zero=True,
        ))
        # 各 GPU 核详情
        all_gpu_ids = sorted(set(list(n_gpu_freq.keys()) + list(a_gpu_freq.keys())),
                             key=lambda k: int(k) if str(k).isdigit() else 0)
        for gpu_id in all_gpu_ids:
            n_info = n_gpu_freq.get(gpu_id, {})
            a_info = a_gpu_freq.get(gpu_id, {})
            n_mhz = n_info.get("avg_mhz", 0)
            a_mhz = a_info.get("avg_mhz", 0)
            if not n_mhz and not a_mhz:
                continue
            add(row(
                f"  GPU{gpu_id} 平均频率",
                f"{_fmt_mhz(n_mhz)} (max {_fmt_mhz(n_info.get('max_mhz', 0))})" if n_mhz else "N/A",
                f"{_fmt_mhz(a_mhz)} (max {_fmt_mhz(a_info.get('max_mhz', 0))})" if a_mhz else "N/A",
                n_mhz, a_mhz,
                warn=20, crit=50, skip_if_zero=True,
            ))

    # ---- Trace 专有：Suspend 时长 ----
    n_suspend_ms = n_trace.get("total_suspend_ms", 0)
    a_suspend_ms = a_trace.get("total_suspend_ms", 0)
    n_dur = n_trace.get("duration_s", 1)
    a_dur = a_trace.get("duration_s", 1)
    if n_suspend_ms or a_suspend_ms:
        n_suspend_pct = n_suspend_ms / (n_dur * 1000) * 100 if n_dur else 0
        a_suspend_pct = a_suspend_ms / (a_dur * 1000) * 100 if a_dur else 0
        add(row(
            "Suspend 占比",
            f"{n_suspend_pct:.1f}% ({n_suspend_ms/1000:.1f}s)",
            f"{a_suspend_pct:.1f}% ({a_suspend_ms/1000:.1f}s)",
            n_suspend_pct,
            a_suspend_pct,
            warn=-30, crit=-60, skip_if_zero=True,
        ))

    # ---- Wakelock ----
    nw = normal.get("wakelocks", [])
    aw = abnormal.get("wakelocks", [])
    n_wl_total_ms = sum(w.get("total_hold_ms", 0) for w in nw)
    a_wl_total_ms = sum(w.get("total_hold_ms", 0) for w in aw)
    if nw or aw:
        add(row(
            "Wakelock 总持锁时长",
            f"{n_wl_total_ms // 1000} s ({len(nw)} locks)",
            f"{a_wl_total_ms // 1000} s ({len(aw)} locks)",
            n_wl_total_ms,
            a_wl_total_ms,
            warn=50, crit=150, skip_if_zero=False,
        ))
    # 最长单一 wakelock
    n_max_wl = max(nw, key=lambda w: w.get("total_hold_ms", 0)) if nw else {}
    a_max_wl = max(aw, key=lambda w: w.get("total_hold_ms", 0)) if aw else {}
    if n_max_wl or a_max_wl:
        rows.append({
            "metric": "最长单一 Wakelock",
            "normal_value": f"{n_max_wl.get('lock_name','N/A')} ({n_max_wl.get('total_hold_ms',0)//1000}s)" if n_max_wl else "N/A",
            "abnormal_value": f"{a_max_wl.get('lock_name','N/A')} ({a_max_wl.get('total_hold_ms',0)//1000}s)" if a_max_wl else "N/A",
            "delta": "—",
            "delta_pct": 0.0,
            "severity": "critical" if a_max_wl.get("total_hold_ms", 0) > 1800_000
                        else "warn" if a_max_wl.get("total_hold_ms", 0) > 300_000
                        else "ok",
        })

    # ---- Memory（仅 bugreport 有数据）----
    nm = normal.get("memory", {})
    am = abnormal.get("memory", {})
    n_mem_avail = nm.get("mem_available_kb", 0)
    a_mem_avail = am.get("mem_available_kb", 0)
    if n_mem_avail or a_mem_avail:
        add(row(
            "可用内存 (MemAvailable)",
            _fmt_mb(n_mem_avail),
            _fmt_mb(a_mem_avail),
            n_mem_avail or 1,
            a_mem_avail or 1,
            warn=-30, crit=-60,
        ))
    n_swap = nm.get("swap_used_kb", 0)
    a_swap = am.get("swap_used_kb", 0)
    if n_swap or a_swap:
        add(row(
            "Swap 使用量",
            _fmt_mb(n_swap),
            _fmt_mb(a_swap),
            n_swap or 1,
            a_swap or 1,
            warn=80, crit=200,
        ))
    n_kswapd = nm.get("kswapd_ssru_pct", 0)
    a_kswapd = am.get("kswapd_ssru_pct", 0)
    if n_kswapd or a_kswapd:
        add(row(
            "kswapd0 平均 CPU%",
            _fmt_pct(n_kswapd),
            _fmt_pct(a_kswapd),
            n_kswapd,
            a_kswapd,
            warn=100, crit=500,
        ))

    # ---- Errors（仅 bugreport 有数据）----
    ne = normal.get("errors", {})
    ae = abnormal.get("errors", {})
    n_died = ne.get("proc_died_count", 0)
    a_died = ae.get("proc_died_count", 0)
    if n_died or a_died:
        add(row(
            "进程崩溃次数 (am_proc_died)",
            str(n_died),
            str(a_died),
            n_died,
            a_died,
            warn=50, crit=200,
        ))
    n_anr = ne.get("anr_count", 0)
    a_anr = ae.get("anr_count", 0)
    if n_anr or a_anr:
        add(row(
            "ANR 次数",
            str(n_anr),
            str(a_anr),
            n_anr,
            a_anr,
            warn=100, crit=300,
        ))
    n_cl = len(ne.get("crash_loops", []))
    a_cl = len(ae.get("crash_loops", []))
    if n_cl or a_cl:
        add(row(
            "Crash Loop 数量",
            str(n_cl),
            str(a_cl),
            n_cl,
            a_cl,
            warn=50, crit=200,
        ))

    # ---- pt5 Power Monitor 电流对比 ----
    np5 = normal.get("pt5") or {}
    ap5 = abnormal.get("pt5") or {}
    if np5 or ap5:
        def _fmt_ma(v): return f"{v:.1f} mA" if v else "N/A"
        add(row(
            "⚡ PM 平均电流",
            _fmt_ma(np5.get("avg_ma", 0)),
            _fmt_ma(ap5.get("avg_ma", 0)),
            np5.get("avg_ma", 0), ap5.get("avg_ma", 0),
            warn=20, crit=50, skip_if_zero=True,
        ))
        add(row(
            "⚡ PM 基底电流 (P10)",
            _fmt_ma(np5.get("baseline_ma", 0)),
            _fmt_ma(ap5.get("baseline_ma", 0)),
            np5.get("baseline_ma", 0), ap5.get("baseline_ma", 0),
            warn=20, crit=50, skip_if_zero=True,
        ))
        add(row(
            "⚡ PM P90 电流",
            _fmt_ma(np5.get("p90_ma", 0)),
            _fmt_ma(ap5.get("p90_ma", 0)),
            np5.get("p90_ma", 0), ap5.get("p90_ma", 0),
            warn=20, crit=50, skip_if_zero=True,
        ))
        add(row(
            "⚡ PM 峰值电流",
            _fmt_ma(np5.get("peak_ma", 0)),
            _fmt_ma(ap5.get("peak_ma", 0)),
            np5.get("peak_ma", 0), ap5.get("peak_ma", 0),
            warn=30, crit=80, skip_if_zero=True,
        ))
        n_spikes = np5.get("spike_count", 0)
        a_spikes = ap5.get("spike_count", 0)
        if n_spikes or a_spikes:
            add(row(
                "⚡ PM 尖峰次数",
                str(n_spikes), str(a_spikes),
                n_spikes, a_spikes,
                warn=50, crit=200, skip_if_zero=False,
            ))
        n_glitch = np5.get("glitch_count", 0)
        a_glitch = ap5.get("glitch_count", 0)
        if n_glitch or a_glitch:
            add(row(
                "⚡ PM 毛刺次数",
                str(n_glitch), str(a_glitch),
                n_glitch, a_glitch,
                warn=50, crit=200, skip_if_zero=False,
            ))

    return rows


def _avg_cpu_freq(freq_dict: dict) -> float:
    """计算所有 CPU 核的平均频率（MHz）。"""
    if not freq_dict:
        return 0.0
    total = 0.0
    count = 0
    for cpu_id, info in freq_dict.items():
        avg = info.get("avg_mhz", 0)
        if avg:
            total += avg
            count += 1
    return total / count if count else 0.0


def _avg_gpu_freq(freq_dict: dict) -> float:
    """计算所有 GPU 的加权平均频率（MHz）。"""
    if not freq_dict:
        return 0.0
    total = 0.0
    count = 0
    for gpu_id, info in freq_dict.items():
        avg = info.get("avg_mhz", 0)
        if avg:
            total += avg
            count += 1
    return total / count if count else 0.0
