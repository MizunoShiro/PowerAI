"""Explainable quality checks and conservative feedback learning."""
from __future__ import annotations

from typing import Any


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


def _side_quality(side: dict | None) -> dict:
    side = side or {}
    metadata = side.get("metadata") or {}
    trace = side.get("trace_extra") or {}
    current = trace.get("battery_current") or {}
    duration = _number(trace.get("duration_s") or metadata.get("duration_secs"))
    parser = trace.get("parsed_by", "")
    current_samples = int(_number(current.get("sample_count")))
    current_span = _number(current.get("span_ma"))
    fixed_current = bool(current.get("fixed"))
    if not fixed_current and current_samples >= 3 and current_span <= 1.0:
        fixed_current = True
    charge_counter_samples = int(_number(current.get("charge_counter_samples")))
    charge_counter_delta = _number(current.get("charge_counter_delta_uah"))
    charge_counter_fixed_zero = bool(current.get("charge_counter_fixed_zero"))
    return {
        "source_type": metadata.get("source_type", ""),
        "filename": metadata.get("filename", ""),
        "duration_secs": round(duration, 3),
        "trace_parser": parser,
        "current_samples": current_samples,
        "current_avg_ma": _number(current.get("avg_ma")),
        "current_min_ma": _number(current.get("min_ma")),
        "current_max_ma": _number(current.get("max_ma")),
        "current_span_ma": round(current_span, 3),
        "fixed_current": fixed_current,
        "charge_counter_samples": charge_counter_samples,
        "charge_counter_delta_uah": round(charge_counter_delta, 3),
        "charge_counter_fixed_zero": charge_counter_fixed_zero,
        "trace_quality_signals": trace.get("quality_signals") or {},
    }


def build_quality(normal: dict, abnormal: dict, scenario: str = "") -> dict:
    sides = {"normal": _side_quality(normal), "abnormal": _side_quality(abnormal)}
    score = 100
    reasons: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {
        "scenario": scenario,
        "same_duration_window": True,
        "current_measurement_comparable": True,
    }

    active_sides = [side for side in sides.values() if side["source_type"]]
    for label, side in sides.items():
        duration = side["duration_secs"]
        if duration and duration < 60:
            score -= 10
            warnings.append(f"{label} 数据窗口仅 {duration:.1f}s，适合找线索，不适合稳定平均功耗结论")
        if side["fixed_current"]:
            score -= 40
            checks["current_measurement_comparable"] = False
            reasons.append(
                f"{label} trace 的电流样本近似固定（跨度 {side['current_span_ma']:.2f}mA），电流计数器可信度低"
            )
        if side["charge_counter_fixed_zero"]:
            score -= 15
            checks["current_measurement_comparable"] = False
            reasons.append(f"{label} trace 的 charge counter 样本固定为零，不能用电量积分验证电流")
        quality_signals = side["trace_quality_signals"]
        for key, value in quality_signals.items():
            if _number(value) > 0:
                score -= min(10, int(_number(value)))
                warnings.append(f"{label} trace 质量信号 {key}={value}")

    normal_duration = sides["normal"]["duration_secs"]
    abnormal_duration = sides["abnormal"]["duration_secs"]
    if normal_duration > 60 and abnormal_duration > 60:
        ratio = max(normal_duration, abnormal_duration) / min(normal_duration, abnormal_duration)
        if ratio > 1.25:
            score -= 15
            checks["same_duration_window"] = False
            warnings.append(
                f"两侧 trace 时长不一致（{normal_duration:.1f}s vs {abnormal_duration:.1f}s），CPU 原始秒数需归一化"
            )

    if not active_sides:
        score -= 20
        warnings.append("未识别到可用于质量评估的输入侧")

    score = max(0, min(100, score))
    level = "high" if score >= 80 else "medium" if score >= 55 else "low"
    if not reasons and not warnings:
        reasons.append("当前输入未触发明显的采集质量门禁")
    return {
        "score": score,
        "level": level,
        "reasons": reasons,
        "warnings": warnings,
        "checks": checks,
        "sides": sides,
    }


def apply_feedback_guidance(anomalies: list[dict], context: dict) -> list[dict]:
    """Annotate repeated feedback patterns without hiding or rewriting anomalies."""
    if not anomalies:
        return anomalies
    false_counts = context.get("anomaly_false_counts") or {}
    miss_counts = context.get("anomaly_miss_counts") or {}
    for anomaly in anomalies:
        anomaly_id = anomaly.get("id", "")
        false_count = int(false_counts.get(anomaly_id, 0))
        miss_count = int(miss_counts.get(anomaly_id, 0))
        if false_count >= 2:
            anomaly["historical_feedback"] = (
                f"同场景历史反馈中有 {false_count} 次将此项标记为误报或严重度偏高，建议人工复核原始证据"
            )
            anomaly["review_priority"] = "manual_review"
        elif miss_count >= 2:
            anomaly["historical_feedback"] = (
                f"同场景历史反馈中有 {miss_count} 次提示该类异常可能漏检，建议补充相关数据"
            )
            anomaly["review_priority"] = "supplement_data"
    return anomalies


def build_learning(quality: dict, context: dict, anomalies: list[dict]) -> dict:
    notes: list[str] = []
    rules_applied: list[str] = []
    if quality.get("level") == "low":
        notes.append("本次报告已降低结论置信度：先修复采集质量，再确认功耗回归")
    if any("固定" in reason for reason in quality.get("reasons", [])):
        rules_applied.append("fixed_current_counter_gate")
        notes.append("固定电流计数器不能直接证明功耗高低，需补抓真实 fuel-gauge/charge_logger")
    tag_counts = context.get("tag_counts") or {}
    feedback_count = int(context.get("feedback_count", 0))
    analysis_count = int(context.get("analysis_count", 0))
    low_quality_count = int(context.get("low_quality_count", 0))
    if low_quality_count >= 2:
        rules_applied.append("repeat_low_quality_analysis_prompt")
        notes.append(
            f"同场景历史已有 {low_quality_count}/{analysis_count} 次低质量分析，优先改善采集条件后再比较功耗"
        )
    if feedback_count >= 3:
        if tag_counts.get("false_anomaly", 0) >= 2:
            rules_applied.append("repeat_false_positive_review")
            notes.append("历史反馈显示同场景误报偏多，优先复核异常证据链，不自动删除异常")
        if tag_counts.get("missing_metric", 0) >= 2:
            rules_applied.append("repeat_missing_metric_prompt")
            notes.append("历史反馈多次指出指标不足，下一轮应补充场景专属信号")
        if tag_counts.get("parse_error", 0) >= 2:
            rules_applied.append("repeat_parse_quality_gate")
            notes.append("历史反馈多次指出解析/数据异常，先检查 trace 质量和字段有效性")
    if not notes:
        notes.append("当前历史样本不足以改变核心阈值，仅保留可解释提示")
    return {
        "analysis_count": analysis_count,
        "low_quality_count": low_quality_count,
        "sample_count": int(context.get("sample_count", 0)),
        "feedback_count": feedback_count,
        "average_rating": context.get("average_rating"),
        "rules_applied": rules_applied,
        "notes": notes,
        "recent_comments": context.get("recent_comments") or [],
        "anomaly_guidance_count": sum(1 for item in anomalies if item.get("historical_feedback")),
    }
