"""User-description driven power issue analysis with conservative learning."""
from __future__ import annotations

from typing import Any


STANDBY_KEYWORDS = (
    "待机", "底电", "灭屏", "息屏", "飞行模式", "工厂待机", "doze", "standby", "idle",
)
SCREEN_OFF_ACTIVITY_KEYWORDS = (
    "后台", "后台播放", "后台听", "听视频", "听歌", "音乐播放", "视频播放",
    "音频播放", "锁屏播放", "息屏播放", "灭屏播放", "抖音", "抖音精选",
    "screen off", "screen-off", "background playback", "audio playback",
)
SCREEN_ON_KEYWORDS = (
    "亮屏", "滑动", "视频", "直播", "游戏", "通话", "拍照", "录像", "导航", "音乐",
    "浏览", "网页", "应用", "screen on", "screen-on",
)
CHARGING_KEYWORDS = ("充电", "充不进", "充电慢", "charger", "charging", "pd", "温控限流")
THERMAL_KEYWORDS = ("发热", "温升", "烫", "热", "thermal", "温度")

CATEGORY_LABELS = {
    "standby": "待机/灭屏",
    "active_background": "息屏后台活动",
    "screen_on": "亮屏使用",
    "charging": "充电",
    "thermal": "发热",
    "general": "通用功耗",
}


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


def _contains(text: str, words: tuple[str, ...]) -> list[str]:
    lowered = text.lower()
    return [word for word in words if word.lower() in lowered]


def classify_description(description: str) -> dict[str, Any]:
    text = (description or "").strip()
    lowered = text.lower()
    standby = _contains(text, STANDBY_KEYWORDS)
    screen_off = _contains(text, ("灭屏", "息屏", "锁屏", "screen off", "screen-off"))
    background_activity = _contains(text, SCREEN_OFF_ACTIVITY_KEYWORDS)
    active_background = (
        background_activity
        if background_activity and (
            screen_off
            or any(word in lowered for word in ("后台", "听视频", "听歌", "后台播放"))
        )
        else []
    )
    screen_on = _contains(text, SCREEN_ON_KEYWORDS)
    charging = _contains(text, CHARGING_KEYWORDS)
    thermal = _contains(text, THERMAL_KEYWORDS)

    if charging:
        category = "charging"
    elif active_background:
        category = "active_background"
    elif standby:
        category = "standby"
    elif screen_on:
        category = "screen_on"
    elif thermal:
        category = "thermal"
    else:
        category = "general"

    checks = {
        "standby": [
            "核对 Deep/NonDoze 非交互放电率，且有效窗口必须超过 30 分钟",
            "检查 RPMH master、ADSP island、APSS 和 qrtr 的时间窗口休眠数据",
            "排除 USB/OTG、无线反充、手写笔或其他外设造成的采集污染",
        ],
        "active_background": [
            "按息屏后台活动场景核对 NonDoze Intr 放电率，不能把累计 sleep 快照当成异常",
            "检查音频播放/视频解码链路、后台进程 CPU 利用率和音频输出路径",
            "补充 charge_logger 或 .pt5，按至少 5 分钟窗口确认实际平均电流与温升",
        ],
        "screen_on": [
            "核对亮屏交互放电率，且有效窗口至少 5 分钟",
            "补充 trace 或 .pt5，确认刷新率、CPU/GPU 频率和电流波形",
            "按场景检查显示、视频解码、网络信号或应用 pipeline 效率",
        ],
        "charging": [
            "补充 charger/PD 状态、输入输出电流和电池温度",
            "确认温控限流、双电池均衡和充电器协商状态",
        ],
        "thermal": [
            "区分持续功耗和短时峰值，补充 .pt5 或 charge_logger",
            "结合温度、频率和子系统工作状态定位热源",
        ],
        "general": [
            "补充可对齐的正常样本或 trace/.pt5，避免只用单份 bugreport 下定论",
            "按用户描述选择亮屏、待机、充电或热问题的专项检查路径",
        ],
    }
    keywords = standby + active_background + screen_on + charging + thermal
    return {
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "matched_keywords": keywords,
        "description": text,
        "screen_off_activity": bool(active_background),
        "checks": checks[category],
    }


def _weight(rule_id: str, strategy: dict[str, Any]) -> float:
    row = (strategy.get("rule_stats") or {}).get(rule_id) or {}
    samples = int(row.get("samples", 0) or 0)
    if samples < 3:
        return 1.0
    confirmed = int(row.get("confirmed", 0) or 0)
    rejected = int(row.get("rejected", 0) or 0)
    precision = confirmed / max(1, confirmed + rejected)
    if precision >= 0.8:
        return 1.2
    if precision <= 0.35:
        return 0.7
    return 1.0


def _evidence(
    rule_id: str,
    title: str,
    direction: str,
    severity: str,
    impact: float,
    summary: str,
    details: str = "",
    strategy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    weight = _weight(rule_id, strategy or {})
    return {
        "id": rule_id,
        "title": title,
        "direction": direction,
        "severity": severity,
        "impact": round(impact * weight, 2),
        "base_impact": round(impact, 2),
        "strategy_weight": weight,
        "summary": summary,
        "details": details,
    }


def _top_wakelocks(wakelocks: list[dict]) -> tuple[float, int, dict | None]:
    total_ms = sum(_number(item.get("total_hold_ms")) for item in wakelocks)
    unreleased = sum(1 for item in wakelocks if item.get("unreleased"))
    top = max(wakelocks, key=lambda item: _number(item.get("total_hold_ms")), default=None)
    return total_ms, unreleased, top


def _subsystem_sleep_snapshot(states: list[dict]) -> tuple[float | None, int]:
    """Do not convert cumulative RPMH snapshots into a sleep percentage."""
    values: list[dict] = []
    for state in states:
        values.extend((state.get("values") or {}).values())
    return None, len(values)


def _valid_drain_row(
    battery: dict,
    modes: tuple[str, ...],
    kind: str,
    minimum_minutes: int,
) -> dict | None:
    rows = battery.get("drain_stats_raw") or []
    candidates = [
        row for row in rows
        if row.get("mode") in modes
        and row.get("kind") == kind
        and _number(row.get("rate_mah_h")) > 0
        and _number(row.get("minutes")) >= minimum_minutes
    ]
    return max(candidates, key=lambda row: _number(row.get("minutes")), default=None)


def _available_drain_minutes(battery: dict, modes: tuple[str, ...], kind: str) -> float:
    return max(
        (_number(row.get("minutes")) for row in (battery.get("drain_stats_raw") or [])
         if row.get("mode") in modes and row.get("kind") == kind),
        default=0.0,
    )


def _strategy_notes(strategy: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    feedback_count = int(strategy.get("feedback_count", 0) or 0)
    if feedback_count == 0:
        notes.append("当前没有用户校正样本，使用保守默认规则")
    else:
        notes.append(f"已读取 {feedback_count} 条用户校正样本，规则权重仅在达到 3 条样本后调整")
    if strategy.get("outcome_counts"):
        counts = strategy["outcome_counts"]
        notes.append(
            "历史结论分布："
            f"确认有问题 {counts.get('confirmed_issue', 0)}，"
            f"确认无问题 {counts.get('no_issue', 0)}，"
            f"数据不足 {counts.get('insufficient_data', 0)}"
        )
    return notes


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}小时{minutes}分{seconds}秒"
    if minutes:
        return f"{minutes}分{seconds}秒"
    return f"{seconds}秒"


def _diagnostic_evidence(
    report: dict,
    interpretation: dict[str, Any],
    strategy: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build evidence that is specific to the reported time window and scene."""
    battery = report.get("battery") or {}
    feedback = report.get("feedback") or {}
    category = interpretation["category"]
    metadata = report.get("metadata") or {}
    evidence: list[dict[str, Any]] = []
    roots: list[dict[str, Any]] = []
    counter_evidence: list[str] = []
    gaps: list[str] = []
    next_steps: list[str] = []

    window = feedback.get("battery_history_discharge_window") or {}
    screen_off_realtime = _number(battery.get("screen_off_realtime_secs"))
    screen_off_uptime = _number(battery.get("screen_off_uptime_secs"))
    screen_off_discharge = _number(battery.get("screen_off_discharge_mah"))
    history_screen_off = _number(feedback.get("battery_history_screen_off_secs"))
    history_screen_off_running = _number(feedback.get("battery_history_screen_off_running_secs"))
    stats_rate = (
        screen_off_discharge / (screen_off_realtime / 3600)
        if screen_off_discharge > 0 and screen_off_realtime > 0 else 0.0
    )
    window_hours = _number(window.get("duration_secs")) / 3600
    window_drop = _number(window.get("drop_mah"))
    window_current = _number(window.get("average_current_ma"))

    phenomenon_parts: list[str] = []
    if window.get("start") and window.get("end"):
        minimum_window_secs = 1800 if category == "standby" else 300
        valid_window = window_hours * 3600 >= minimum_window_secs
        abnormal_threshold = 50 if category == "standby" else 100
        abnormal_window = valid_window and window_current >= abnormal_threshold
        phenomenon_parts.append(
            f"可完整计量时间窗：{window['start']} → {window['end']}，"
            f"{window_hours:.1f} 小时掉约 {window_drop:.0f} mAh，"
            f"灭屏/电池平均电流约 {window_current:.0f}mA（Battery History charge 读数）"
        )
        evidence.append(_evidence(
            "battery_history_window", "电量计时间窗已量化", "supports_issue" if abnormal_window else "context", "high" if abnormal_window else "medium", 3.2 if abnormal_window else 0.0,
            phenomenon_parts[-1],
            (
                f"窗口达到 {minimum_window_secs // 60} 分钟门槛，均流超过 {abnormal_threshold}mA，支持存在功耗异常；"
                if abnormal_window else
                f"窗口未达到 {minimum_window_secs // 60} 分钟门槛或均流未超过 {abnormal_threshold}mA，只作为量化线索。"
            ) + "charge 不是 UI 百分比，不能与 batterystats 模型放电量混为同一口径。",
            strategy=strategy,
        ))
    elif screen_off_realtime > 0 and screen_off_discharge > 0:
        phenomenon_parts.append(
            f"BatteryStats 可量化灭屏窗口：{_format_duration(screen_off_realtime)}，"
            f"灭屏放电约 {screen_off_discharge:.0f}mAh，均值约 {stats_rate:.0f}mA"
        )
        gaps.append("Battery History 没有形成连续 charge 下降段，无法给出独立库仑计起止读数。")
    else:
        gaps.append("缺少连续 Battery History charge 读数和有效灭屏放电窗口，当前只能给出线索。")

    if screen_off_realtime > 0 and screen_off_uptime >= screen_off_realtime * 0.9:
        ratio = screen_off_uptime / screen_off_realtime
        summary = (
            f"灭屏 realtime={_format_duration(screen_off_realtime)}，"
            f"uptime={_format_duration(screen_off_uptime)}，CPU/系统运行占比约 {ratio * 100:.1f}%"
        )
        evidence.append(_evidence(
            "screen_off_no_suspend", "灭屏期间基本未进入系统挂起", "supports_issue", "critical", 0.0,
            summary,
            "realtime 与 uptime 接近只能证明 AP 在灭屏窗口持续运行；它是异常耗电的关键中间证据，不等于已经证明某个应用是唯一根因。",
            strategy=strategy,
        ))
        roots.append({
            "rank": 1,
            "title": "灭屏期间未正常休眠",
            "status": "已证实（中间机制）",
            "confidence": "高",
            "conclusion": "灭屏 realtime 与 uptime 接近，AP 在灭屏窗口持续运行；这是异常耗电的直接中间原因。",
            "evidence_ids": ["screen_off_no_suspend"],
            "quantified_impact": f"灭屏运行约 {_format_duration(screen_off_uptime)} / {_format_duration(screen_off_realtime)}",
            "limitation": "还需要 suspend blocker、RPMH/APSS/ADSP 休眠 delta 才能区分是 AP wakelock 还是子系统路径阻止挂起。",
        })
    elif history_screen_off > 0 and history_screen_off_running >= history_screen_off * 0.9:
        ratio = history_screen_off_running / history_screen_off
        evidence.append(_evidence(
            "screen_off_no_suspend", "灭屏期间基本未进入系统挂起", "supports_issue", "critical", 0.0,
            f"Battery History 灭屏窗口 {_format_duration(history_screen_off)}，running 约 {ratio * 100:.1f}%",
            "Battery History 的 running 状态支持灭屏窗口持续运行；它是中间证据，仍需 suspend blocker 和子系统 delta 定位具体阻塞者。",
            strategy=strategy,
        ))
        roots.append({
            "rank": 1,
            "title": "灭屏期间未正常休眠",
            "status": "已证实（中间机制）",
            "confidence": "高",
            "conclusion": "Battery History 显示灭屏窗口持续处于 running，AP 未按预期进入挂起；这是异常耗电的直接中间原因。",
            "evidence_ids": ["screen_off_no_suspend"],
            "quantified_impact": f"灭屏运行约 {_format_duration(history_screen_off_running)} / {_format_duration(history_screen_off)}",
            "limitation": "还需要 suspend blocker、RPMH/APSS/ADSP 休眠 delta 才能区分是 AP wakelock 还是子系统路径阻止挂起。",
        })
    elif screen_off_realtime > 0:
        ratio = screen_off_uptime / screen_off_realtime
        evidence.append(_evidence(
            "screen_off_sleep_partial", "灭屏期间存在部分运行时间", "context", "medium", 0.0,
            f"灭屏 uptime/realtime 约 {ratio * 100:.1f}%",
            "该字段支持进一步查看 suspend blocker 和子系统休眠，不单独作为根因。",
            strategy=strategy,
        ))
    else:
        gaps.append("缺少带 realtime/uptime 的灭屏统计，无法确认是否整夜不休眠。")

    wakelocks = report.get("wakelocks") or []
    audio_locks = [
        item for item in wakelocks
        if "audiomix" in str(item.get("lock_name", "")).lower()
    ]
    current_audio = [
        item for item in (feedback.get("current_wakelocks") or [])
        if "audiomix" in str(item.get("lock_name", "")).lower()
    ]
    audio_hold_ms = max(
        [_number(item.get("current_hold_ms")) for item in audio_locks]
        + [_number(item.get("held_secs")) * 1000 for item in current_audio]
        + [0.0]
    )
    if audio_hold_ms >= 10 * 60 * 1000:
        audio_pkg = next(
            (
                item.get("package") for item in audio_locks
                if item.get("package") and item.get("package") not in {"audioserver", "System"}
            ),
            "audioserver",
        )
        audio_timeline = next(
            (item for item in audio_locks if item.get("current_hold_ms") == audio_hold_ms),
            audio_locks[0] if audio_locks else {},
        )
        audio_active_secs = _number(feedback.get("audio_active_secs"))
        summary = (
            f"AudioMix partial wakelock 当前/累计最长约 {_format_duration(audio_hold_ms / 1000)}，"
            f"关联 UID/包名 {audio_pkg}"
        )
        details = (
            f"同一报告解析到音频活跃约 {_format_duration(audio_active_secs)}；"
            "若音频活跃远短于 AudioMix 持锁时长，则更符合锁未释放而非持续播放。"
        )
        evidence.append(_evidence(
            "audio_mix_unreleased", "AudioMix 长时间未释放", "supports_issue", "high", 0.0,
            summary, details, strategy=strategy,
        ))
        roots.append({
            "rank": 2,
            "title": f"{audio_pkg} / audioserver 卡持 AudioMix partial wakelock",
            "status": "高度相关但未证明因果",
            "confidence": "中高",
            "conclusion": "锁的持有时间明显长于实际音频活动时长，能够解释“不休眠”的触发链，但当前没有把该锁单独贡献拆到总平均电流。",
            "evidence_ids": ["audio_mix_unreleased", "screen_off_no_suspend"],
            "quantified_impact": f"AudioMix 持锁约 {_format_duration(audio_hold_ms / 1000)}；音频活动约 {_format_duration(audio_active_secs)}",
            "timeline": (
                f"首次 ACQ {audio_timeline.get('first_acq_ts') or '未知'}，"
                f"末次 ACQ {audio_timeline.get('last_acq_ts') or '未知'}，"
                f"REL {audio_timeline.get('last_rel_ts') or '未见'}"
            ),
            "limitation": "缺少同版本冻结/卸载应用后的 A/B 夜间数据，不能把 AudioMix 锁直接写成 316mA 的全部来源。",
        })
        next_steps.append(f"应用侧排查 {audio_pkg} 获取 AudioMix 后未释放的路径，并抓取一次关闭/卸载该应用后的同场景夜间对照。")
    elif audio_locks or current_audio:
        evidence.append(_evidence(
            "audio_mix_seen", "存在 AudioMix 音频锁线索", "context", "low", 0.0,
            "报告中出现 AudioMix，但未达到长时间未释放门槛",
            "短时音频锁通常是正常行为，需要与实际场景时长和电流时间窗对齐。",
            strategy=strategy,
        ))

    reverse_state = feedback.get("reverse_charge_state")
    reverse_lock_seen = bool(feedback.get("reverse_charge_lock_seen"))
    if reverse_state == 1 or reverse_lock_seen:
        reverse_enabled = reverse_state == 1
        evidence.append(_evidence(
            "reverse_charge_clue", "反向无线充电或其策略锁处于开启线索", "context", "high", 0.0,
            f"reverse_chg_mode={reverse_state if reverse_state is not None else '未知'}，"
            f"策略锁出现={'是' if reverse_lock_seen else '否'}",
            "开启态/策略锁可以确认配置或策略路径被触发，不能单凭此证实夜间一直在 TX 输出，也不能量化其电流占比。",
            strategy=strategy,
        ))
        roots.append({
            "rank": 3,
            "title": "反向无线充电路径并行存在",
            "status": "已证实开启线索，实际输出待验证" if reverse_enabled else "策略锁出现，实际状态待验证",
            "confidence": "中",
            "conclusion": (
                "日志显示反向充电配置已开启，可能是独立的大电流路径；当前无法确认它在整个异常窗口持续输出。"
                if reverse_enabled else
                "日志出现反向充电策略锁，但当前 reverse_chg_mode 不是开启态；不能据此确认夜间实际 TX 输出。"
            ),
            "evidence_ids": ["reverse_charge_clue"],
            "quantified_impact": "未拆分",
            "limitation": "缺少 TX 输出时段/功率和关闭反向充电后的同场景对照。",
        })
        gaps.append("反向无线充电夜间实际 TX 时段与功率未知，无法拆分它对平均电流的贡献。")

    system_starts = int(_number(battery.get("system_starts")))
    if system_starts == 0:
        evidence.append(_evidence(
            "no_restart_contamination", "统计窗口未见系统重启污染", "against_issue", "low", 0.0,
            "Statistics since last charge: System starts=0",
            "这只能排除一次常见的重启/启动期污染，不能排除应用或硬件路径耗电。",
            strategy=strategy,
        ))
    elif system_starts:
        counter_evidence.append(f"统计窗口包含 {system_starts} 次系统启动，电量曲线可能被启动期功耗或计量重置污染。")

    model_discharge = _number(battery.get("discharge_mah"))
    if window_drop > 0 and model_discharge > 0:
        difference = abs(window_drop - model_discharge) / max(window_drop, model_discharge)
        if difference >= 0.2:
            counter_evidence.append(
                f"Battery History 电量计窗口约 {window_drop:.0f}mAh，而 batterystats 模型累计放电 {model_discharge:.0f}mAh，"
                "两者口径/时间范围不完全一致，模型分项不能直接解释实测掉电。"
            )

    if feedback.get("battery_history_reset_count"):
        gaps.append(
            f"Battery History 出现 {feedback['battery_history_reset_count']} 次 RESET；RESET 之前的用户主诉时段可能已被清除。"
        )
    if not window:
        next_steps.insert(0, "先补抓至少 30 分钟连续 Battery History/charge_logger，确认异常窗口和实际平均电流。")
    if category == "standby":
        next_steps.append("补充 RPMH master、APSS、ADSP island、qrtr 和 suspend blocker 的同一时间窗 delta，确认谁阻止系统挂起。")
    elif category == "active_background":
        next_steps.append("按播放前台、息屏后台和停止播放三个阶段对齐 charge_logger，区分音频、视频解码、网络与不休眠基线。")

    if window and window_hours > 0:
        phenomenon_parts.append(
            f"batterystats 灭屏放电约 {screen_off_discharge:.0f}mAh，"
            f"按 {screen_off_realtime / 3600:.1f} 小时约 {stats_rate:.0f}mA"
            if screen_off_discharge > 0 and screen_off_realtime > 0 else ""
        )
    phenomenon = {
        "summary": "；".join(part for part in phenomenon_parts if part),
        "time_window": window or None,
        "battery_history_reset_count": feedback.get("battery_history_reset_count", 0),
        "battery_stats": {
            "screen_off_realtime_secs": screen_off_realtime,
            "screen_off_uptime_secs": screen_off_uptime,
            "screen_off_discharge_mah": screen_off_discharge,
            "average_current_ma": round(stats_rate, 2) if stats_rate else None,
            "battery_history_screen_off_secs": history_screen_off,
            "battery_history_screen_off_running_secs": history_screen_off_running,
        },
    }
    audio_roots = [item for item in roots if "AudioMix" in item.get("title", "")]
    if audio_roots:
        roots = audio_roots + [item for item in roots if item not in audio_roots]
    else:
        roots.sort(key=lambda item: item["rank"])
    for index, item in enumerate(roots, start=1):
        item["rank"] = index
    if not roots and phenomenon["summary"]:
        roots.append({
            "rank": 1,
            "title": "异常耗电已量化，但根因未收敛",
            "status": "待验证",
            "confidence": "中",
            "conclusion": "当前日志证明电量下降，但没有足够的时间对齐证据把责任归到具体应用或子系统。",
            "evidence_ids": ["battery_history_window"],
            "quantified_impact": phenomenon["summary"],
            "limitation": "需要 charge_logger/.pt5、wakelock 时间线或正常对照样本。",
        })
    if not phenomenon["summary"]:
        counter_evidence.append("当前报告没有形成可计量的长时间电量窗口，不能把用户描述的掉电幅度直接当成日志事实。")
    if not next_steps:
        next_steps.append("补充同条件正常样本和 charge_logger，按时间窗复核平均电流。")

    if roots:
        lead = roots[0]
        conclusion = f"主结论：{lead['conclusion']}"
        if len(roots) > 1:
            conclusion += f" 并列线索：{roots[1]['conclusion']}"
    elif phenomenon["summary"]:
        conclusion = "结论：日志确认存在可量化的耗电现象，但目前没有形成可验证的具体根因。"
    else:
        conclusion = "结论：当前日志缺少可量化时间窗，暂不能确认功耗异常或根因。"

    return evidence, {
        "phenomenon": phenomenon,
        "conclusion": conclusion,
        "root_causes": roots,
        "counter_evidence": counter_evidence,
        "data_gaps": gaps,
        "next_steps": next_steps,
        "evidence_policy": "已证实=日志中直接出现或可由同一时间窗计算；高度相关但未证明因果=存在时间/机制关联但无A/B量化；待验证=需要补采数据。",
        "report_end": feedback.get("report_end") or metadata.get("timestamp", ""),
        "direct_power_window_valid": bool(
            window.get("duration_secs")
            and window.get("duration_secs") >= (1800 if category == "standby" else 300)
        ),
    }


def analyze_feedback_report(
    report: dict,
    description: str,
    strategy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    strategy = strategy or {}
    interpretation = classify_description(description)
    category = interpretation["category"]
    battery = report.get("battery") or {}
    cpu = report.get("cpu") or {}
    wakelocks = report.get("wakelocks") or []
    errors = report.get("errors") or {}
    metadata = report.get("metadata") or {}
    evidence: list[dict[str, Any]] = []

    n_rate = _number(battery.get("nonDoze_intr_rate_mah_h"))
    idle_rate = _number(battery.get("nonDoze_nonintr_rate_mah_h"))
    deep_rate = _number(battery.get("deep_nonintr_rate_mah_h"))
    screen_on_secs = _number(battery.get("screen_on_secs"))
    battery_time_secs = _number(battery.get("time_on_battery_secs"))
    total_discharge = _number(battery.get("discharge_mah"))
    cpu_total = _number(cpu.get("total_pct"))
    top_uid = (battery.get("power_by_uid") or [{}])[0]
    total_wl_ms, unreleased_wl, top_wl = _top_wakelocks(wakelocks)
    sleep_ratio, sleep_samples = _subsystem_sleep_snapshot(battery.get("subsystem_states") or [])
    diagnostic_evidence, diagnostic = _diagnostic_evidence(report, interpretation, strategy)

    direct_power_ids: list[str] = []
    rate_row: dict | None = None
    rate = 0.0
    rate_window_minutes = 0.0
    rate_rule_id = ""

    if category == "standby":
        rate_row = _valid_drain_row(battery, ("Deep",), "NonIntr", 30)
        if rate_row is None:
            rate_row = _valid_drain_row(battery, ("NonDoze",), "NonIntr", 30)
        rate_rule_id = "standby_discharge_rate"
    elif category == "screen_on":
        rate_row = _valid_drain_row(battery, ("NonDoze",), "Intr", 5)
        rate_rule_id = "active_discharge_rate"
    elif category == "active_background":
        rate_row = _valid_drain_row(battery, ("NonDoze",), "NonIntr", 5)
        if rate_row is None:
            rate_row = _valid_drain_row(battery, ("NonDoze",), "Intr", 5)
        rate_rule_id = "background_discharge_rate"

    if rate_row:
        rate = _number(rate_row.get("rate_mah_h"))
        rate_window_minutes = _number(rate_row.get("minutes"))
        if category in {"standby", "screen_on"}:
            direct_power_ids.append(rate_rule_id)
        if category == "standby":
            if rate >= 50:
                evidence.append(_evidence(
                    rate_rule_id, "待机放电率严重偏高", "supports_issue", "critical", 3.5,
                    f"待机放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟，超过 50 mAh/h 且超过 30 分钟",
                    "该结论基于有效灭屏非交互窗口；仍需排除外设、充电器和采集污染。", strategy=strategy,
                ))
            elif rate >= 20:
                evidence.append(_evidence(
                    rate_rule_id, "待机放电率需要关注", "supports_issue", "medium", 2.5,
                    f"待机放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟，超过 20 mAh/h 且超过 30 分钟",
                    "待机阈值用于筛选异常，根因仍需结合 suspend_abort 和子系统时间窗口数据。", strategy=strategy,
                ))
            else:
                evidence.append(_evidence(
                    rate_rule_id, "待机放电率未见明显异常", "against_issue", "low", 1.2,
                    f"待机放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟，低于 20 mAh/h",
                    "这是有效窗口内的直接放电率证据。", strategy=strategy,
                ))
        elif category == "screen_on":
            if rate >= 700:
                evidence.append(_evidence(
                    rate_rule_id, "活动场景放电率严重偏高", "supports_issue", "critical", 3.5,
                    f"NonDoze Intr 放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟，超过 700 mAh/h",
                    "场景类问题应继续拆分显示、解码、CPU/GPU、网络或音频 pipeline。", strategy=strategy,
                ))
            elif rate >= 500:
                evidence.append(_evidence(
                    rate_rule_id, "活动场景放电率偏高", "supports_issue", "high", 2.8,
                    f"NonDoze Intr 放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟，达到 500 mAh/h 关注线",
                    "该阈值只说明需要继续定位，不直接等同于应用或子系统根因。", strategy=strategy,
                ))
            else:
                evidence.append(_evidence(
                    rate_rule_id, "活动场景放电率未见明显异常", "against_issue", "low", 1.2,
                    f"NonDoze Intr 放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟，低于 500 mAh/h",
                    "这是有效活动窗口内的直接放电率证据。", strategy=strategy,
                ))
        elif category == "active_background":
            rate_kind = rate_row.get("kind", "NonIntr")
            evidence.append(_evidence(
                rate_rule_id, "息屏后台活动放电率线索", "context", "medium", 0.0,
                f"NonDoze {rate_kind} 放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟",
                "bugreport 的 NonDoze 统计无法确认该窗口与媒体播放完全对齐，且亮屏阈值不适用于该场景；需要按播放时段采集 charge_logger 或 .pt5。",
                strategy=strategy,
            ))
        else:
            evidence.append(_evidence(
                rate_rule_id, "活动场景放电率线索", "context", "medium", 0.0,
                f"{rate_row.get('mode', 'NonDoze')} {rate_row.get('kind', 'Intr')} 放电率为 {rate:.1f} mAh/h，窗口 {rate_window_minutes:.0f} 分钟",
                "该场景暂未配置专属绝对阈值，不能据此确认或排除问题。",
                strategy=strategy,
            ))
    elif category in {"standby", "active_background", "screen_on", "thermal", "general"}:
        available_kind = "NonIntr" if category in {"standby", "active_background"} else "Intr"
        available_modes = ("Deep", "NonDoze") if category == "standby" else ("NonDoze",)
        available_minutes = _available_drain_minutes(battery, available_modes, available_kind)
        if available_minutes:
            evidence.append(_evidence(
                "invalid_power_window", "已有放电率但窗口未达到判定时长", "context", "medium", 0.0,
                f"匹配到 {available_kind} 放电窗口约 {available_minutes:.0f} 分钟，未达到"
                f" {'30' if category == 'standby' else '5'} 分钟最低要求",
                "短窗口只能作为线索，不能确认或排除功耗异常。", strategy=strategy,
            ))

    derived_rate = (
        total_discharge / (battery_time_secs / 3600)
        if total_discharge > 0 and battery_time_secs > 0 else 0.0
    )
    if derived_rate:
        evidence.append(_evidence(
            "overall_discharge_context", "全局电量积分放电率", "context", "low", 0.0,
            f"累计耗电 {total_discharge:.1f} mAh，按 {battery_time_secs / 3600:.1f} 小时估算约 {derived_rate:.1f} mAh/h",
            "全局统计可能混合亮屏、待机、充电或不同活动，不能替代场景匹配的直接功耗窗口。",
            strategy=strategy,
        ))

    if category in {"active_background", "screen_on", "general", "thermal"} and cpu_total:
        evidence.append(_evidence(
            "cpu_load", "CPU 负载线索", "context", "medium", 0.0,
            f"CPU 总占用约 {cpu_total:.1f}%",
            "活动场景中 CPU 活跃可能是预期行为，只能与放电率和场景链路联合判断。", strategy=strategy,
        ))

    if category == "standby" and (total_wl_ms or unreleased_wl):
        details = f"累计持锁约 {total_wl_ms / 60000:.1f} 分钟，未释放锁 {unreleased_wl} 个"
        if top_wl:
            details += f"，Top 锁为 {top_wl.get('lock_name', 'unknown')}"
        evidence.append(_evidence(
            "standby_wakelock", "待机期间存在 wakelock 线索", "context", "medium", 0.0,
            details,
            "wakelock 只能解释直接功耗证据，不能单独确认功耗异常。", strategy=strategy,
        ))

    if category == "standby":
        if sleep_samples:
            evidence.append(_evidence(
                "subsystem_sleep_snapshot", "存在 RPMH/子系统休眠快照", "context", "low", 0.0,
                f"解析到 {sleep_samples} 个子系统快照状态，但当前数据是累计计数点快照",
                "没有两个时间点的 counter delta，不能计算休眠比例，也不能据此判定正常或异常。", strategy=strategy,
            ))
        else:
            evidence.append(_evidence(
                "subsystem_sleep_missing", "缺少待机子系统休眠时间窗口", "context", "medium", 0.0,
                "未解析到 RPMH master、ADSP island、APSS 或 qrtr 的有效时间窗口数据",
                "待机结论需要补充带时间范围的 suspend/子系统休眠数据。", strategy=strategy,
            ))

    top_uid_mah = _number(top_uid.get("mah")) if top_uid else 0.0
    if top_uid_mah >= 100:
        package = top_uid.get("package") or top_uid.get("uid") or "unknown UID"
        evidence.append(_evidence(
            "top_uid_power", "存在高耗电 UID 线索", "context", "medium", 0.0,
            f"Top UID {package} 累计约 {top_uid_mah:.1f} mAh",
            "UID 累计耗电不等于本次时间窗口根因，需要按时间窗与 charge_logger/trace 对齐。", strategy=strategy,
        ))

    crash_count = int(errors.get("proc_died_count", 0) or 0)
    anr_count = int(errors.get("anr_count", 0) or 0)
    if crash_count >= 3 or anr_count:
        evidence.append(_evidence(
            "stability_side_effect", "存在崩溃或 ANR 等间接功耗线索", "context", "medium", 0.0,
            f"进程退出 {crash_count} 次，ANR {anr_count} 次",
            "重启、重试和后台恢复可能增加功耗，但该证据不能单独证明功耗问题。", strategy=strategy,
        ))

    evidence.extend(diagnostic_evidence)
    if diagnostic.get("direct_power_window_valid"):
        direct_power_ids.append("battery_history_window")

    if not direct_power_ids:
        evidence.append(_evidence(
            "missing_power_evidence", "缺少有效直接功耗证据", "context", "medium", 0.0,
            "没有达到最低时长的匹配放电率或有效电量窗口",
            "不能仅凭用户描述、UID、CPU、wakelock 或累计 sleep 快照确认功耗问题。", strategy=strategy,
        ))

    positive = [item for item in evidence if item["direction"] == "supports_issue"]
    negative = [item for item in evidence if item["direction"] == "against_issue"]
    score = sum(item["impact"] for item in positive) - sum(item["impact"] for item in negative)
    meaningful_negative = [item for item in negative if item.get("impact", 0) > 0]
    if not direct_power_ids:
        verdict = "insufficient_data"
    elif score >= 2.5 and positive:
        verdict = "confirmed_issue"
    elif score <= 0.2 and meaningful_negative:
        verdict = "no_issue"
    else:
        verdict = "insufficient_data"

    direct_evidence_count = len(direct_power_ids)
    confidence = round(
        min(
            0.96,
            0.38
            + min(1.0, direct_evidence_count / 2) * 0.28
            + min(1.0, len(evidence) / 6) * 0.22
            + (0.08 if verdict != "insufficient_data" else 0),
        ),
        2,
    )
    labels = {
        "confirmed_issue": "已确认存在功耗异常",
        "no_issue": "当前未发现明确功耗问题",
        "insufficient_data": "证据不足，暂不能确认",
    }

    causes: list[str] = [
        item["conclusion"] for item in diagnostic.get("root_causes", [])
    ]
    cause_map = {
        "active_discharge_rate": "活动场景整体功耗偏高，需拆分音频/视频链路、显示、CPU/GPU 和网络因素",
        "standby_discharge_rate": "待机窗口的基础耗电偏高，优先排查 suspend、子系统唤醒或外设污染",
    }
    for item in positive:
        cause = cause_map.get(item["id"])
        if cause and cause not in causes:
            causes.append(cause)

    next_steps = list(diagnostic.get("next_steps") or interpretation["checks"])
    if verdict == "no_issue":
        next_steps.insert(0, "当前有效功耗窗口未支持明显异常；如仍可复现，提供同条件正常样本做对比")
    elif verdict == "confirmed_issue":
        next_steps.insert(0, "直接放电证据已达到判定门槛；下一步用 charge_logger/.pt5 和场景链路定位根因")
    else:
        next_steps.insert(0, "当前结果只适合作为线索；先补充有效时长窗口和实际平均电流再确认")

    strategy_result = {
        "version": int(strategy.get("version", 1) or 1),
        "feedback_count": int(strategy.get("feedback_count", 0) or 0),
        "outcome_counts": strategy.get("outcome_counts") or {},
        "rules_applied": sorted({item["id"] for item in evidence if item.get("strategy_weight", 1.0) != 1.0}),
        "notes": _strategy_notes(strategy),
    }
    return {
        "verdict": verdict,
        "verdict_label": labels[verdict],
        "confidence": confidence,
        "score": round(score, 2),
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "question_interpretation": interpretation,
        "evidence": evidence,
        "likely_causes": causes,
        "next_steps": next_steps,
        "diagnosis": diagnostic,
        "metrics": {
            "nonDoze_intr_rate_mah_h": n_rate,
            "nonDoze_nonintr_rate_mah_h": idle_rate,
            "deep_nonintr_rate_mah_h": deep_rate,
            "screen_on_secs": screen_on_secs,
            "time_on_battery_secs": battery_time_secs,
            "time_on_battery_realtime_secs": _number(battery.get("time_on_battery_realtime_secs")),
            "time_on_battery_uptime_secs": _number(battery.get("time_on_battery_uptime_secs")),
            "screen_off_realtime_secs": _number(battery.get("screen_off_realtime_secs")),
            "screen_off_uptime_secs": _number(battery.get("screen_off_uptime_secs")),
            "screen_off_discharge_mah": _number(battery.get("screen_off_discharge_mah")),
            "battery_history_screen_off_secs": _number((report.get("feedback") or {}).get("battery_history_screen_off_secs")),
            "battery_history_screen_off_running_secs": _number((report.get("feedback") or {}).get("battery_history_screen_off_running_secs")),
            "screen_off_average_current_ma": (
                round(_number(battery.get("screen_off_discharge_mah")) / (_number(battery.get("screen_off_realtime_secs")) / 3600), 2)
                if _number(battery.get("screen_off_discharge_mah")) > 0 and _number(battery.get("screen_off_realtime_secs")) > 0 else None
            ),
            "discharge_mah": total_discharge,
            "overall_discharge_rate_mah_h": round(derived_rate, 2) if derived_rate else None,
            "power_window_minutes": round(rate_window_minutes or battery_time_secs / 60, 1),
            "direct_power_evidence": bool(direct_power_ids),
            "direct_evidence_ids": direct_power_ids,
            "cpu_total_pct": cpu_total,
            "top_uid": top_uid,
            "wakelock_total_minutes": round(total_wl_ms / 60000, 1),
            "unreleased_wakelock_count": unreleased_wl,
            "subsystem_sleep_ratio": None,
            "subsystem_sleep_window_valid": False,
            "subsystem_sleep_sample_count": sleep_samples,
            "device": metadata.get("device", ""),
            "build": metadata.get("build", ""),
        },
        "strategy": strategy_result,
    }
