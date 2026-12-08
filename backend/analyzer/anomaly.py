"""
anomaly.py — 基于规则的异常检测与评分
支持 bugreport / trace / 混合数据源
"""
from __future__ import annotations


def _get_new_cpu_hogs(n_procs: list[dict], a_procs: list[dict], threshold: float = 10.0) -> list[dict]:
    """返回出现在异常 top-20 中、但不在正常 top-20 的高 CPU 进程。"""
    n_names = {p["process"] for p in n_procs}
    return [p for p in a_procs if p["process"] not in n_names and p["total_pct"] >= threshold]


def _get_cpu_surge_procs(n_procs: list[dict], a_procs: list[dict],
                          ratio_thresh: float = 3.0, abs_thresh: float = 10.0,
                          delta_thresh: float = 15.0) -> list[dict]:
    """
    返回两侧都存在、但异常侧负载显著升高的进程。
    条件：异常侧 total_pct >= abs_thresh AND (ratio >= ratio_thresh OR delta >= delta_thresh)
    """
    n_map = {p["process"]: p for p in n_procs}
    result = []
    for ap in a_procs:
        name = ap["process"]
        if name not in n_map:
            continue
        np = n_map[name]
        a_pct = ap.get("total_pct", 0)
        n_pct = np.get("total_pct", 0)
        if a_pct < abs_thresh:
            continue
        delta = a_pct - n_pct
        ratio = a_pct / n_pct if n_pct > 0 else 999
        if ratio >= ratio_thresh or delta >= delta_thresh:
            result.append({**ap, "_n_pct": n_pct, "_delta": delta, "_ratio": ratio})
    return sorted(result, key=lambda x: -x["_delta"])


def _src(result: dict) -> str:
    """获取数据源类型：bugreport | trace | unknown"""
    return result.get("metadata", {}).get("source_type", "unknown")


def _scenario_kind(scenario: str) -> str:
    """Return the shared feedback/power scene classification."""
    if not (scenario or "").strip():
        return "general"
    from .feedback import classify_description
    return classify_description(scenario)["category"]


def _valid_drain_row(side: dict, modes: tuple[str, ...], kind: str, minimum_minutes: int) -> dict | None:
    rows = (side.get("battery") or {}).get("drain_stats_raw") or []
    candidates = [
        row for row in rows
        if row.get("mode") in modes
        and row.get("kind") == kind
        and float(row.get("rate_mah_h") or 0) > 0
        and float(row.get("minutes") or 0) >= minimum_minutes
    ]
    return max(candidates, key=lambda row: float(row.get("minutes") or 0), default=None)


def _paired_drain_rows(
    normal: dict,
    abnormal: dict,
    modes: tuple[str, ...],
    kind: str,
    minimum_minutes: int,
) -> tuple[dict | None, dict | None]:
    for mode in modes:
        normal_row = _valid_drain_row(normal, (mode,), kind, minimum_minutes)
        abnormal_row = _valid_drain_row(abnormal, (mode,), kind, minimum_minutes)
        if normal_row and abnormal_row:
            return normal_row, abnormal_row
    return None, _valid_drain_row(abnormal, modes, kind, minimum_minutes)


def _drain_row_snippet(row: dict | None) -> str:
    if not row:
        return ""
    return (
        f"  {row.get('mode')} {row.get('kind')}: {row.get('minutes')}m "
        f"{row.get('mah')}mAh  {row.get('rate_mah_h')}mAh/h"
    )


def score_anomalies(normal: dict, abnormal: dict, scenario: str = "") -> list[dict]:
    anomalies: list[dict] = []
    scenario_kind = _scenario_kind(scenario)

    if (abnormal.get("metadata") or {}).get("timestamp") == "N/A (baseline)":
        normal, abnormal = abnormal, normal

    nb = normal.get("battery", {})
    ab = abnormal.get("battery", {})
    nc = normal.get("cpu", {})
    ac = abnormal.get("cpu", {})
    nw = normal.get("wakelocks", [])
    aw = abnormal.get("wakelocks", [])
    nm = normal.get("memory", {})
    am = abnormal.get("memory", {})
    ne = normal.get("errors", {})
    ae = abnormal.get("errors", {})
    n_trace = normal.get("trace_extra") or {}
    a_trace = abnormal.get("trace_extra") or {}

    a_src = _src(abnormal)
    n_src = _src(normal)

    # ──────────────────────────────────────────────────────────────────────────
    # Bugreport 专有规则
    # ──────────────────────────────────────────────────────────────────────────

    # ---- 按场景选择放电率，且只使用达到最小时长的窗口 ----
    is_standby = scenario_kind == "standby"
    is_background_activity = scenario_kind == "active_background"
    supports_scene_rate = is_standby or is_background_activity or scenario_kind in {"screen_on", "general"}
    rate_kind = "NonIntr" if is_standby or is_background_activity else "Intr"
    rate_modes = ("Deep", "NonDoze") if is_standby else ("NonDoze",)
    minimum_minutes = 30 if is_standby else 5
    normal_rate_row, abnormal_rate_row = _paired_drain_rows(
        normal, abnormal, rate_modes, rate_kind, minimum_minutes
    ) if supports_scene_rate else (None, None)
    n_rate = float((normal_rate_row or {}).get("rate_mah_h") or 0)
    a_rate = float((abnormal_rate_row or {}).get("rate_mah_h") or 0)
    rate_label = "待机非交互" if is_standby else "息屏后台非交互" if is_background_activity else "活动场景交互"
    duration_comparable = bool(normal_rate_row and abnormal_rate_row) and (
        max(float(normal_rate_row.get("minutes") or 0), float(abnormal_rate_row.get("minutes") or 0))
        / max(1.0, min(float(normal_rate_row.get("minutes") or 0), float(abnormal_rate_row.get("minutes") or 0)))
        <= 1.25
    )
    if duration_comparable and n_rate > 0 and a_rate > n_rate * 1.5:
        ratio = a_rate / n_rate
        anomalies.append({
            "id": "high_discharge_rate",
            "title": f"{rate_label}放电率显著偏高",
            "severity": "critical",
            "source": "bugreport",
            "description": (
                f"异常{rate_label}放电率 {a_rate:.1f} mAh/h，正常 {n_rate:.1f} mAh/h，"
                f"高出 {(ratio-1)*100:.0f}%。该指标是功耗异常的直接量化依据。"
            ),
            "raw_snippet": "\n".join(filter(None, (
                _drain_row_snippet(normal_rate_row), _drain_row_snippet(abnormal_rate_row)
            ))),
        })
    if a_rate > 0 and not (duration_comparable and n_rate > 0 and a_rate > n_rate * 1.5):
        absolute_threshold = 20 if is_standby else 700 if "游戏" in scenario or "game" in scenario.lower() else 500
        if is_background_activity:
            absolute_threshold = float("inf")
        if a_rate > absolute_threshold:
            anomalies.append({
                "id": "high_discharge_rate_abs",
                "title": f"{rate_label}放电率绝对值偏高",
                "severity": "critical" if (a_rate > (50 if is_standby else 700 if absolute_threshold == 700 else 800)) else "high",
                "source": "bugreport",
                "description": f"{rate_label}放电率 {a_rate:.1f} mAh/h，超过场景阈值 {absolute_threshold} mAh/h，窗口至少 {minimum_minutes} 分钟。",
                "raw_snippet": _drain_row_snippet(abnormal_rate_row),
            })

    # ---- Crash Loop 差异对比 ----
    a_crash_loops = ae.get("crash_loops", [])
    n_crash_loops = ne.get("crash_loops", [])
    n_crash_map = {c["process"]: c for c in n_crash_loops}
    new_crash_loops = []   # 正常侧没有、异常侧新增
    surge_crash_loops = [] # 两侧都有、但异常侧明显更多
    for cl in a_crash_loops:
        proc = cl["process"]
        if proc not in n_crash_map:
            new_crash_loops.append(cl)
        else:
            n_cl = n_crash_map[proc]
            if cl["total_deaths"] > n_cl["total_deaths"] * 2 or \
               cl["max_deaths_in_10min"] > n_cl["max_deaths_in_10min"] * 2:
                surge_crash_loops.append({**cl, "_n_deaths": n_cl["total_deaths"]})
    if new_crash_loops:
        anomalies.append({
            "id": "crash_loop_new",
            "title": "新增进程 Crash Loop（正常侧无）",
            "severity": "medium",
            "source": "bugreport",
            "description": (
                f"以下进程仅在异常侧出现 Crash Loop，正常侧无此崩溃：\n"
                + "\n".join(
                    f"  • '{c['process']}' 崩溃 {c['total_deaths']} 次，"
                    f"10min 内峰值 {c['max_deaths_in_10min']} 次"
                    for c in new_crash_loops[:5]
                )
            ),
            "raw_snippet": "\n".join(
                f"  {c['process']}: {c['total_deaths']} deaths, peak {c['max_deaths_in_10min']}/10min"
                for c in new_crash_loops[:5]
            ),
        })
    if surge_crash_loops:
        anomalies.append({
            "id": "crash_loop_surge",
            "title": "进程崩溃频率显著增加",
            "severity": "medium",
            "source": "bugreport",
            "description": (
                f"以下进程在正常侧也有崩溃，但异常侧崩溃次数明显更多：\n"
                + "\n".join(
                    f"  • '{c['process']}' 正常 {c['_n_deaths']} 次 → 异常 {c['total_deaths']} 次"
                    for c in surge_crash_loops[:5]
                )
            ),
            "raw_snippet": "\n".join(
                f"  {c['process']}: normal {c['_n_deaths']} → abnormal {c['total_deaths']} deaths"
                for c in surge_crash_loops[:5]
            ),
        })

    # ---- 内存压力 ----
    a_swap = am.get("swap_used_kb", 0)
    n_swap = nm.get("swap_used_kb", 0)
    a_avail = am.get("mem_available_kb", 999_999)
    if a_swap > n_swap * 2 and a_avail < 500_000:
        anomalies.append({
            "id": "memory_pressure",
            "title": "内存压力过高",
            "severity": "medium",
            "source": "bugreport",
            "description": (
                f"Swap 使用 {a_swap//1024} MB（正常 {n_swap//1024} MB），"
                f"可用内存仅 {a_avail//1024} MB。kswapd0 CPU={am.get('kswapd_ssru_pct',0):.1f}%。"
            ),
            "raw_snippet": (
                f"  MemAvailable: {a_avail//1024} MB\n"
                f"  SwapUsed: {a_swap//1024} MB\n"
                f"  kswapd0: {am.get('kswapd_ssru_pct',0):.1f}%"
            ),
        })

    # ---- 进程崩溃数量激增 ----
    n_died = ne.get("proc_died_count", 0)
    a_died = ae.get("proc_died_count", 0)
    if n_died > 0 and a_died > n_died * 3:
        top = ae.get("top_dying", [])
        anomalies.append({
            "id": "process_storm",
            "title": "进程崩溃数量激增",
            "severity": "medium",
            "source": "bugreport",
            "description": f"异常 am_proc_died 共 {a_died} 次，正常 {n_died} 次。",
            "raw_snippet": "\n".join(
                f"  {p['process']}: {p['count']} deaths"
                for p in top[:5]
            ),
        })

    # ──────────────────────────────────────────────────────────────────────────
    # 通用规则（bugreport + trace 均适用）
    # ──────────────────────────────────────────────────────────────────────────

    # ---- 新增高 CPU 进程 ----
    new_hogs = _get_new_cpu_hogs(nc.get("processes", []), ac.get("processes", []))
    if new_hogs:
        names = ", ".join(f"{p['process']} ({p['total_pct']:.0f}%)" for p in new_hogs[:5])
        anomalies.append({
            "id": "new_high_cpu_process",
            "title": "异常中出现新的高 CPU 进程",
            "severity": "high",
            "source": a_src,
            "description": f"以下进程仅在异常 top-20 出现：{names}",
            "raw_snippet": "\n".join(
                f"  {p['total_pct']:.1f}% {p.get('pid',0)}/{p['process']}: "
                f"{p.get('user_pct',0):.1f}% user + {p.get('kernel_pct',0):.1f}% kernel"
                for p in new_hogs[:5]
            ),
        })

    # ---- 已有进程 CPU 负载激增 ----
    surge_procs = _get_cpu_surge_procs(nc.get("processes", []), ac.get("processes", []))
    if surge_procs:
        lines = []
        for p in surge_procs[:5]:
            lines.append(
                f"  {p['process']}: 正常 {p['_n_pct']:.1f}% → 异常 {p['total_pct']:.1f}%"
                f"  (+{p['_delta']:.1f}%, ×{p['_ratio']:.1f})"
            )
        top = surge_procs[0]
        sev = "critical" if top["_delta"] >= 30 else "high"
        anomalies.append({
            "id": "cpu_proc_surge",
            "title": "已有进程 CPU 负载激增",
            "severity": sev,
            "source": a_src,
            "description": (
                f"以下进程在正异常两侧均存在，但异常侧负载显著升高：\n"
                + "\n".join(f"  • {p['process']} {p['_n_pct']:.1f}%→{p['total_pct']:.1f}% (+{p['_delta']:.1f}%)"
                             for p in surge_procs[:5])
            ),
            "raw_snippet": "\n".join(lines),
        })

    # ---- CPU 总占用率飙升 ----
    n_cpu = nc.get("total_pct", 0)
    a_cpu = ac.get("total_pct", 0)
    if n_cpu > 0 and a_cpu > n_cpu * 2:
        anomalies.append({
            "id": "cpu_spike",
            "title": "CPU 总占用率显著升高",
            "severity": "high",
            "source": a_src,
            "description": f"异常 CPU 总占用 {a_cpu:.1f}%，正常 {n_cpu:.1f}%，升高 {a_cpu-n_cpu:.1f} 个百分点。",
            "raw_snippet": f"  正常: {n_cpu:.1f}% TOTAL\n  异常: {a_cpu:.1f}% TOTAL",
        })
    elif a_cpu > 80 and n_cpu == 0:
        # 单文件或 trace 无基线：绝对值告警
        anomalies.append({
            "id": "cpu_high_abs",
            "title": "CPU 总占用率过高",
            "severity": "high" if a_cpu > 90 else "medium",
            "source": a_src,
            "description": f"CPU 总占用率 {a_cpu:.1f}%，超出经验阈值 80%。",
            "raw_snippet": f"  CPU TOTAL: {a_cpu:.1f}%",
        })

    # ---- 长时间 Wakelock ----
    sleep_scene = scenario_kind == "standby"
    long_locks = [w for w in aw if w.get("total_hold_ms", 0) > 1_800_000]  # >30min
    if long_locks and sleep_scene:
        lock = long_locks[0]
        anomalies.append({
            "id": "excessive_wakelock",
            "title": "Wakelock 长时间持锁",
            "severity": "high",
            "source": a_src,
            "description": (
                f"'{lock['lock_name']}' (uid={lock['uid']}, pkg={lock['package']}) "
                f"累计持锁 {lock['total_hold_ms']//60000} 分钟，"
                f"{'未释放' if lock.get('unreleased') else '已释放'}。"
            ),
            "raw_snippet": "\n".join(
                f"  {w['uid']} ({w['package']}) - {w['lock_name']}: "
                f"{w['total_hold_ms']//1000}s, count={w['count']}, unreleased={w['unreleased']}"
                for w in long_locks[:3]
            ),
        })

    # ---- Wakelock 数量激增 ----
    n_wl_count = len(nw)
    a_wl_count = len(aw)
    if sleep_scene and n_wl_count > 0 and a_wl_count > n_wl_count * 2:
        # 找新增的 wakelock
        n_wl_names = {w.get("lock_name") for w in nw}
        new_wls = [w for w in aw if w.get("lock_name") not in n_wl_names]
        anomalies.append({
            "id": "wakelock_surge",
            "title": "Wakelock 数量激增",
            "severity": "medium",
            "source": a_src,
            "description": (
                f"异常 Wakelock 共 {a_wl_count} 个（正常 {n_wl_count} 个），"
                f"新增 {len(new_wls)} 个。"
            ),
            "raw_snippet": "\n".join(
                f"  {w['lock_name']} ({w['total_hold_ms']//1000}s)"
                for w in new_wls[:5]
            ),
        })

    # ──────────────────────────────────────────────────────────────────────────
    # Trace 专有规则
    # ──────────────────────────────────────────────────────────────────────────

    # ---- CPU 频率显著升高 ----
    if a_trace.get("cpu_freq") and n_trace.get("cpu_freq"):
        from .comparator import _avg_cpu_freq
        n_avg_mhz = _avg_cpu_freq(n_trace["cpu_freq"])
        a_avg_mhz = _avg_cpu_freq(a_trace["cpu_freq"])
        if n_avg_mhz > 0 and a_avg_mhz > n_avg_mhz * 1.3:
            anomalies.append({
                "id": "cpu_freq_elevated",
                "title": "CPU 平均频率显著升高",
                "severity": "high",
                "source": "trace",
                "description": (
                    f"异常平均 CPU 频率 {a_avg_mhz:.0f} MHz，"
                    f"正常 {n_avg_mhz:.0f} MHz，"
                    f"高出 {(a_avg_mhz/n_avg_mhz-1)*100:.0f}%。"
                    f"CPU 长期运行在高频是功耗增大的直接原因。"
                ),
                "raw_snippet": _fmt_freq_dist(a_trace["cpu_freq"]),
            })

    # ---- GPU 频率显著升高 ----
    if a_trace.get("gpu_freq") and n_trace.get("gpu_freq"):
        from .comparator import _avg_gpu_freq
        n_gpu_avg = _avg_gpu_freq(n_trace["gpu_freq"])
        a_gpu_avg = _avg_gpu_freq(a_trace["gpu_freq"])
        if n_gpu_avg > 0 and a_gpu_avg > n_gpu_avg * 1.3:
            anomalies.append({
                "id": "gpu_freq_elevated",
                "title": "GPU 平均频率显著升高",
                "severity": "high",
                "source": "trace",
                "description": (
                    f"异常平均 GPU 频率 {a_gpu_avg:.0f} MHz，"
                    f"正常 {n_gpu_avg:.0f} MHz，"
                    f"高出 {(a_gpu_avg/n_gpu_avg-1)*100:.0f}%。"
                    f"GPU 高频运行直接拉升功耗，常见于持续高帧率渲染或 GPU 负载激增。"
                ),
                "raw_snippet": _fmt_freq_dist_gpu(a_trace["gpu_freq"]),
            })
    elif a_trace.get("gpu_freq") and not n_trace.get("gpu_freq"):
        # 单文件模式：绝对值检测
        from .comparator import _avg_gpu_freq
        a_gpu_avg = _avg_gpu_freq(a_trace["gpu_freq"])
        a_gpu_max = max(
            (info.get("max_mhz", 0) for info in a_trace["gpu_freq"].values()), default=0
        )
        if a_gpu_avg > 500:
            anomalies.append({
                "id": "gpu_freq_high_abs",
                "title": "GPU 频率持续偏高",
                "severity": "medium",
                "source": "trace",
                "description": (
                    f"GPU 平均频率 {a_gpu_avg:.0f} MHz（峰值 {a_gpu_max:.0f} MHz），"
                    f"超出低负载经验阈值 500 MHz。"
                ),
                "raw_snippet": _fmt_freq_dist_gpu(a_trace["gpu_freq"]),
            })

    # ---- Suspend 时长减少（说明不能深睡）----
    n_sus_ms = n_trace.get("total_suspend_ms", 0)
    a_sus_ms = a_trace.get("total_suspend_ms", 0)
    n_dur = n_trace.get("duration_s", 1)
    a_dur = a_trace.get("duration_s", 1)
    if sleep_scene and n_sus_ms > 0 and a_sus_ms < n_sus_ms * 0.5:
        n_pct = n_sus_ms / (n_dur * 1000) * 100
        a_pct = a_sus_ms / (a_dur * 1000) * 100
        anomalies.append({
            "id": "reduced_suspend",
            "title": "Suspend 时长减少，设备无法深睡",
            "severity": "critical",
            "source": "trace",
            "description": (
                f"异常 Suspend 占比 {a_pct:.1f}%（{a_sus_ms/1000:.1f}s），"
                f"正常 {n_pct:.1f}%（{n_sus_ms/1000:.1f}s）。"
                f"Suspend 时间减少通常由 wakelock 持锁或后台进程导致。"
            ),
            "raw_snippet": (
                f"  Normal  : suspend {n_sus_ms/1000:.1f}s / {n_dur:.1f}s = {n_pct:.1f}%\n"
                f"  Abnormal: suspend {a_sus_ms/1000:.1f}s / {a_dur:.1f}s = {a_pct:.1f}%"
            ),
        })
    elif sleep_scene and a_sus_ms == 0 and a_dur > 10 and a_trace:
        # 整个 trace 都没有 suspend
        anomalies.append({
            "id": "no_suspend",
            "title": "Trace 期间未检测到 Suspend",
            "severity": "medium",
            "source": "trace",
            "description": (
                f"在 {a_dur:.1f}s 的 trace 中未捕获到任何 suspend_resume 事件，"
                f"设备可能始终处于唤醒状态。"
            ),
            "raw_snippet": f"  trace 时长 {a_dur:.1f}s，suspend_count=0",
        })

    # ──────────────────────────────────────────────────────────────────────────
    # pt5 Power Monitor 电流规则
    # ──────────────────────────────────────────────────────────────────────────
    np5 = normal.get("pt5") or {}
    ap5 = abnormal.get("pt5") or {}
    if ap5:
        n_avg  = np5.get("avg_ma", 0)
        a_avg  = ap5.get("avg_ma", 0)
        n_base = np5.get("baseline_ma", 0)
        a_base = ap5.get("baseline_ma", 0)

        # ---- 平均电流偏高 ----
        if n_avg > 0 and a_avg > n_avg * 1.3:
            anomalies.append({
                "id": "pm_avg_current_high",
                "title": "实测平均电流偏高",
                "severity": "critical" if a_avg > n_avg * 1.8 else "high",
                "source": "pt5",
                "description": (
                    f"异常平均电流 {a_avg:.1f} mA，正常 {n_avg:.1f} mA，"
                    f"偏高 {(a_avg/n_avg-1)*100:.0f}%。"
                    f"实测电流是功耗异常的直接量化依据。"
                ),
                "raw_snippet": (
                    f"  正常: avg={n_avg:.1f}mA  baseline={n_base:.1f}mA  peak={np5.get('peak_ma',0):.1f}mA\n"
                    f"  异常: avg={a_avg:.1f}mA  baseline={a_base:.1f}mA  peak={ap5.get('peak_ma',0):.1f}mA"
                ),
            })
        elif a_avg > 0 and n_avg == 0 and a_avg > 500:
            anomalies.append({
                "id": "pm_avg_current_high_abs",
                "title": "实测平均电流偏高（绝对值）",
                "severity": "critical" if a_avg > 800 else "high",
                "source": "pt5",
                "description": f"平均电流 {a_avg:.1f} mA，超出经验阈值 500 mA。",
                "raw_snippet": f"  avg={a_avg:.1f}mA  baseline={a_base:.1f}mA  peak={ap5.get('peak_ma',0):.1f}mA",
            })

        # ---- 基底电流偏高（常驻负载大）----
        if n_base > 0 and a_base > n_base * 1.5:
            anomalies.append({
                "id": "pm_baseline_high",
                "title": "基底电流偏高（常驻负载大）",
                "severity": "high",
                "source": "pt5",
                "description": (
                    f"异常基底电流 {a_base:.1f} mA，正常 {n_base:.1f} mA，"
                    f"偏高 {(a_base/n_base-1)*100:.0f}%。"
                    f"基底电流偏高表明常驻功耗（非尖峰部分）异常，可能由后台进程/wakelock 导致。"
                ),
                "raw_snippet": (
                    f"  正常: baseline={n_base:.1f}mA\n"
                    f"  异常: baseline={a_base:.1f}mA"
                ),
            })

        # ---- 尖峰/毛刺激增 ----
        n_spikes = np5.get("spike_count", 0)
        a_spikes = ap5.get("spike_count", 0)
        n_glitch = np5.get("glitch_count", 0)
        a_glitch = ap5.get("glitch_count", 0)
        if n_spikes > 0 and a_spikes > n_spikes * 3:
            anomalies.append({
                "id": "pm_spike_surge",
                "title": "电流尖峰次数激增",
                "severity": "high",
                "source": "pt5",
                "description": (
                    f"异常尖峰 {a_spikes} 次，正常 {n_spikes} 次，"
                    f"尖峰激增表明周期性唤醒或频繁的短时大功耗操作。"
                ),
                "raw_snippet": (
                    f"  正常: spike={n_spikes} glitch={n_glitch}\n"
                    f"  异常: spike={a_spikes} glitch={a_glitch}"
                ),
            })
        elif a_spikes > 0 and n_spikes == 0 and a_spikes > 10:
            anomalies.append({
                "id": "pm_spike_new",
                "title": "异常侧出现大量电流尖峰",
                "severity": "medium",
                "source": "pt5",
                "description": f"异常侧出现 {a_spikes} 个电流尖峰，正常侧无尖峰。",
                "raw_snippet": f"  异常: spike={a_spikes} glitch={a_glitch}",
            })
        if n_glitch > 0 and a_glitch > n_glitch * 5:
            anomalies.append({
                "id": "pm_glitch_surge",
                "title": "电流毛刺激增",
                "severity": "medium",
                "source": "pt5",
                "description": (
                    f"异常毛刺 {a_glitch} 次，正常 {n_glitch} 次。"
                    f"毛刺通常由硬件中断或短时高负载导致。"
                ),
                "raw_snippet": f"  正常: glitch={n_glitch}  异常: glitch={a_glitch}",
            })

    # 按严重度排序
    SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    anomalies.sort(key=lambda x: SEV_ORDER.get(x["severity"], 9))
    return anomalies


def _fmt_freq_dist(cpu_freq: dict) -> str:
    """格式化 CPU 频率分布为可读文本。"""
    lines = []
    for cpu_id in sorted(cpu_freq.keys(), key=int if all(str(k).isdigit() for k in cpu_freq) else str):
        info = cpu_freq[cpu_id]
        lines.append(f"  CPU{cpu_id}: avg={info.get('avg_mhz',0):.0f}MHz max={info.get('max_mhz',0):.0f}MHz")
    return "\n".join(lines[:8])


def _fmt_freq_dist_gpu(gpu_freq: dict) -> str:
    """格式化 GPU 频率分布为可读文本。"""
    lines = []
    for gpu_id in sorted(gpu_freq.keys(), key=lambda k: int(k) if str(k).isdigit() else 0):
        info = gpu_freq[gpu_id]
        dist = info.get("dist", {})
        top = sorted(dist.items(), key=lambda x: -x[1])[:4]
        top_str = "  ".join(f"{f}MHz×{c}" for f, c in top)
        lines.append(f"  GPU{gpu_id}: avg={info.get('avg_mhz',0):.0f}MHz max={info.get('max_mhz',0):.0f}MHz  [{top_str}]")
    return "\n".join(lines[:4])
