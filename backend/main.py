"""
main.py — FastAPI 功耗对比分析服务
支持分析模式:
  - bugreport vs bugreport  (双 bugreport 对比)
  - trace vs trace          (双 trace 对比)
  - bugreport + trace       (混合对比)
  - single                  (单文件分析，与内置基线对比)
"""
import os
import sys
import asyncio
import traceback
import json
import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Form, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .jobs import create_job, update_job, get_job
from .history_store import (
    delete_analysis,
    feedback_analysis_context,
    feedback_context,
    get_analysis,
    get_analysis_by_job,
    get_job_payload,
    import_legacy_feedback,
    list_feedback as list_feedback_records,
    list_history as list_history_records,
    record_feedback,
    record_feedback_analysis_feedback,
    save_analysis,
    list_feedback_analysis_feedback,
    update_result,
)
from .parser.bugreport import parse_bugreport, parse_historian_signals
from .parser.trace import parse_trace
from .parser.pt5 import parse_pt5
from .analyzer.comparator import build_diff_table
from .analyzer.anomaly import score_anomalies
from .analyzer.learning import apply_feedback_guidance, build_learning, build_quality
from .analyzer.feedback import analyze_feedback_report, classify_description
from .skill_registry import get_skill, get_skill_registry

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "2048")) * 1024 * 1024
FEEDBACK_FILE = Path(__file__).parent.parent / "feedback.jsonl"
import_legacy_feedback(FEEDBACK_FILE)

app = FastAPI(title="Power AI", version="3.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── 静态文件（前端）─────────────────────────────────────────────────────────
@app.get("/")
async def index():
    return FileResponse(
        FRONTEND_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/skills")
async def list_skills(skill_id: str | None = None):
    """Return the skills registered by the unified Power AI agent."""
    if skill_id:
        skill = get_skill(skill_id)
        if skill is None:
            raise HTTPException(status_code=404, detail="Skill not found")
        return skill
    return {"skills": get_skill_registry()}


def _detect_file_type(filename: str, data: bytes) -> str:
    """根据文件名和内容魔数判断文件类型: 'bugreport' | 'trace'"""
    name_lower = (filename or "").lower()
    if name_lower.endswith(".perfetto-trace"):
        return "trace"
    # ZIP 且内部含 bugreport-*.txt → bugreport
    if data[:4] == b'PK\x03\x04':
        import zipfile, io
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            names = zf.namelist()
            if any("bugreport" in n.lower() and n.lower().endswith(".txt") for n in names):
                return "bugreport"
            if any(n.lower().endswith(".perfetto-trace") or n.lower().endswith(".trace") for n in names):
                return "trace"
        except Exception:
            pass
    # 文本内容特征：bugreport 头
    head = data[:4096]
    if b"Build fingerprint:" in head or b"Drain stats:" in head or b"dumpsys" in head.lower():
        return "bugreport"
    # ftrace / systrace 特征
    if b"sched_switch" in head or b"cpu_frequency" in head or b"<!-- BEGIN TRACE -->" in head:
        return "trace"
    # 文件名兜底
    if "bugreport" in name_lower:
        return "bugreport"
    if any(x in name_lower for x in ("trace", "systrace", "perfetto")):
        return "trace"
    # 默认当 bugreport
    return "bugreport"


def _parse_by_type(file_bytes: bytes, file_type: str) -> dict:
    """根据类型调用对应解析器。"""
    if file_type == "trace":
        return parse_trace(file_bytes)
    return parse_bugreport(file_bytes)


# ── 上传接口 ─────────────────────────────────────────────────────────────────
# 每侧最多两个文件：bugreport + trace，后端自动合并
@app.post("/api/upload")
async def upload_files(
    background_tasks: BackgroundTasks,
    normal_br:       UploadFile = File(None, description="正常侧 bugreport (.zip/.txt)"),
    normal_trace:    UploadFile = File(None, description="正常侧 trace (.perfetto-trace/.txt)"),
    normal_pt5:      UploadFile = File(None, description="正常侧 Power Monitor (.pt5/.pt4)"),
    abnormal_br:     UploadFile = File(None, description="异常侧 bugreport"),
    abnormal_trace:  UploadFile = File(None, description="异常侧 trace"),
    abnormal_pt5:    UploadFile = File(None, description="异常侧 Power Monitor (.pt5/.pt4)"),
    scenario:        str        = Form("", description="测试场景（可选）"),
    analysis_type:   str        = Form("power", description="power 或 historian"),
):
    async def _read(f): return (await f.read(), f.filename or "") if f else (None, "")

    n_br_bytes,  n_br_name  = await _read(normal_br)
    n_tr_bytes,  n_tr_name  = await _read(normal_trace)
    n_pt5_bytes, n_pt5_name = await _read(normal_pt5)
    a_br_bytes,  a_br_name  = await _read(abnormal_br)
    a_tr_bytes,  a_tr_name  = await _read(abnormal_trace)
    a_pt5_bytes, a_pt5_name = await _read(abnormal_pt5)

    # 兼容旧的单字段上传：若 normal_br 实际是 trace 文件，自动归位
    def _auto_slot(br_bytes, br_name, tr_bytes, tr_name):
        """如果 br 槽传来的其实是 trace，自动交换到 trace 槽。"""
        if br_bytes and _detect_file_type(br_name, br_bytes) == "trace" and not tr_bytes:
            return None, "", br_bytes, br_name
        if tr_bytes and _detect_file_type(tr_name, tr_bytes) == "bugreport" and not br_bytes:
            return tr_bytes, tr_name, None, ""
        return br_bytes, br_name, tr_bytes, tr_name

    n_br_bytes, n_br_name, n_tr_bytes, n_tr_name = _auto_slot(n_br_bytes, n_br_name, n_tr_bytes, n_tr_name)
    a_br_bytes, a_br_name, a_tr_bytes, a_tr_name = _auto_slot(a_br_bytes, a_br_name, a_tr_bytes, a_tr_name)

    analysis_type = analysis_type.strip().lower()
    if analysis_type not in {"power", "historian"}:
        raise HTTPException(status_code=422, detail="Unsupported analysis type")
    if analysis_type == "historian" and not n_br_bytes:
        raise HTTPException(status_code=422, detail="Battery Historian requires a bugreport (.zip/.txt)")

    # 至少 normal 侧要有一个文件
    if not n_br_bytes and not n_tr_bytes and not n_pt5_bytes:
        raise HTTPException(status_code=422, detail="至少需要上传一个 Normal 文件")

    job_id = create_job()
    background_tasks.add_task(
        _run_analysis,
        job_id,
        n_br_bytes, n_br_name,
        n_tr_bytes, n_tr_name,
        n_pt5_bytes, n_pt5_name,
        a_br_bytes, a_br_name,
        a_tr_bytes, a_tr_name,
        a_pt5_bytes, a_pt5_name,
        scenario.strip(),
        analysis_type,
    )
    return {"job_id": job_id}


@app.post("/api/feedback-analysis/upload")
async def upload_feedback_analysis(
    background_tasks: BackgroundTasks,
    bugreport: UploadFile = File(..., description="Bugreport (.zip/.txt)"),
    description: str = Form("", description="用户对功耗问题的描述"),
):
    description = description.strip()
    if not description:
        raise HTTPException(status_code=422, detail="请填写用户对功耗问题的描述")
    if len(description) > 4000:
        raise HTTPException(status_code=422, detail="问题描述不能超过 4000 个字符")

    data = await bugreport.read()
    if not data:
        raise HTTPException(status_code=422, detail="Bugreport 文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Bugreport 超过 {MAX_UPLOAD_BYTES // 1024 // 1024} MB 限制")
    filename = bugreport.filename or "bugreport.txt"
    if _detect_file_type(filename, data) != "bugreport":
        raise HTTPException(status_code=422, detail="Feedback Analyzer 仅支持 Bugreport (.zip/.txt)")

    job_id = create_job()
    background_tasks.add_task(_run_feedback_analysis, job_id, data, filename, description)
    return {"job_id": job_id}


# ── 调试接口 ─────────────────────────────────────────────────────────────────
@app.post("/api/debug/trace")
async def debug_trace(file: UploadFile = File(...)):
    data = await file.read()
    result = parse_trace(data)
    te = result.get("trace_extra", {}) or {}
    return {
        "file_size": len(data),
        "is_binary": data[:2] == b'\n\x0c' or (data[0] < 32 and data[0] not in (9, 10, 13)),
        "first_100_bytes_hex": data[:100].hex(),
        "first_line": data[:200].decode('utf-8', errors='replace').split('\n')[0],
        "cpu_freq_keys": list(te.get("cpu_freq", {}).keys()),
        "cpu_freq_sample": {k: v for k, v in list(te.get("cpu_freq", {}).items())[:2]},
        "gpu_freq_keys": list(te.get("gpu_freq", {}).keys()),
        "duration_s": te.get("duration_s"),
        "cpu_processes_count": len(result.get("cpu", {}).get("processes", [])),
        "trace_extra": te,
    }

# ── 查询接口 ─────────────────────────────────────────────────────────────────
@app.get("/api/result/{job_id}")
async def get_result(job_id: str):
    job = get_job(job_id)
    if job is None:
        job = get_job_payload(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


# ── 反馈接口 ─────────────────────────────────────────────────────────────────
class FeedbackPayload(BaseModel):
    job_id: str | None = None
    history_id: int | None = None
    rating: int                      # 1~5
    tags: list[str] = []             # 预设问题标签
    comment: str = ""                # 自由文字
    analysis_mode: str = ""
    anomaly_ids: list[str] = []      # 用户认为误判的 anomaly id


class FeedbackAnalysisFeedbackPayload(BaseModel):
    job_id: str | None = None
    history_id: int | None = None
    category: str = "general"
    outcome: str
    comment: str = ""
    accepted_evidence_ids: list[str] = []
    rejected_evidence_ids: list[str] = []
    strategy_version: int = 1

@app.post("/api/feedback")
async def submit_feedback(payload: FeedbackPayload):
    if not 1 <= payload.rating <= 5:
        raise HTTPException(status_code=422, detail="rating must be between 1 and 5")
    record = {
        "ts": datetime.datetime.now().isoformat(),
        "job_id": payload.job_id,
        "history_id": payload.history_id,
        "rating": payload.rating,
        "tags": payload.tags,
        "comment": payload.comment.strip(),
        "analysis_mode": payload.analysis_mode,
        "anomaly_ids": payload.anomaly_ids,
    }
    history_record = get_analysis(payload.history_id) if payload.history_id else None
    if history_record is None and payload.job_id:
        history_record = get_analysis_by_job(payload.job_id)
    if payload.history_id and history_record is None:
        raise HTTPException(status_code=404, detail="History record not found")
    history_id = (history_record or {}).get("history_id")
    try:
        feedback_id = record_feedback(
            job_id=payload.job_id,
            history_id=history_id,
            rating=payload.rating,
            tags=payload.tags,
            comment=payload.comment,
            analysis_mode=payload.analysis_mode,
            anomaly_ids=payload.anomaly_ids,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save feedback: {exc}") from exc

    # Keep the legacy JSONL export for compatibility with existing local tooling.
    try:
        with open(FEEDBACK_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return {"ok": True, "feedback_id": feedback_id, "history_id": history_id}

@app.get("/api/feedback")
async def list_feedback(limit: int = 50):
    return list_feedback_records(limit)


@app.post("/api/feedback-analysis/feedback")
async def submit_feedback_analysis_feedback(payload: FeedbackAnalysisFeedbackPayload):
    if payload.outcome not in {"confirmed_issue", "no_issue", "insufficient_data"}:
        raise HTTPException(status_code=422, detail="Unsupported feedback analysis outcome")
    history_record = get_analysis(payload.history_id) if payload.history_id else None
    if history_record is None and payload.job_id:
        history_record = get_analysis_by_job(payload.job_id)
    if payload.history_id and history_record is None:
        raise HTTPException(status_code=404, detail="History record not found")
    if history_record and history_record.get("analysis_mode") != "feedback_analyzer":
        raise HTTPException(status_code=422, detail="该历史记录不是 Feedback Analyzer 结果")
    history_id = (history_record or {}).get("history_id")
    try:
        feedback_id = record_feedback_analysis_feedback(
            job_id=payload.job_id,
            history_id=history_id,
            category=payload.category,
            outcome=payload.outcome,
            comment=payload.comment,
            accepted_evidence_ids=payload.accepted_evidence_ids,
            rejected_evidence_ids=payload.rejected_evidence_ids,
            strategy_version=payload.strategy_version,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save Feedback Analyzer feedback: {exc}") from exc
    return {"ok": True, "feedback_id": feedback_id, "history_id": history_id}


@app.get("/api/feedback-analysis/feedback")
async def list_feedback_analysis_feedback_endpoint(limit: int = 50):
    return list_feedback_analysis_feedback(limit)


@app.get("/api/history")
async def list_history(limit: int = 50, offset: int = 0, query: str = ""):
    return list_history_records(limit=limit, offset=offset, query=query)


@app.get("/api/history/{history_id}")
async def history_detail(history_id: int):
    record = get_analysis(history_id)
    if record is None:
        raise HTTPException(status_code=404, detail="History record not found")
    return record


@app.delete("/api/history/{history_id}")
async def history_delete(history_id: int):
    if not delete_analysis(history_id):
        raise HTTPException(status_code=404, detail="History record not found")
    return {"ok": True}


# ── 后台分析任务 ─────────────────────────────────────────────────────────────
def _persist_completed_analysis(job_id: str, result: dict) -> tuple[int | None, str | None]:
    """Persist a compact structured result without making storage failure fatal."""
    try:
        history_id = save_analysis(job_id, "done", result=result)
        result["history_id"] = history_id
        update_result(history_id, result)
        return history_id, None
    except Exception as exc:
        return None, str(exc)


async def _run_analysis(
    job_id: str,
    n_br_bytes:  bytes | None, n_br_name:  str,
    n_tr_bytes:  bytes | None, n_tr_name:  str,
    n_pt5_bytes: bytes | None, n_pt5_name: str,
    a_br_bytes:  bytes | None, a_br_name:  str,
    a_tr_bytes:  bytes | None, a_tr_name:  str,
    a_pt5_bytes: bytes | None, a_pt5_name: str,
    scenario:    str = "",
    analysis_type: str = "power",
):
    loop = asyncio.get_event_loop()
    try:
        is_historian = analysis_type == "historian"
        if is_historian:
            n_tr_bytes = None
            n_pt5_bytes = None
            a_br_bytes = None
            a_tr_bytes = None
            a_pt5_bytes = None

        has_abnormal = bool(a_br_bytes or a_tr_bytes or a_pt5_bytes)

        update_job(job_id, status="running", progress=0.05, phase="正在解析文件…")

        async def _parse_async(data, name):
            if not data:
                return None
            ftype = _detect_file_type(name, data)
            parser = parse_historian_signals if is_historian and ftype == "bugreport" else _parse_by_type
            if parser is parse_historian_signals:
                r = await loop.run_in_executor(None, parser, data)
            else:
                r = await loop.run_in_executor(None, parser, data, ftype)
            r["metadata"]["filename"] = name
            r["metadata"]["source_type"] = ftype
            return r

        async def _parse_pt5_async(data, name):
            if not data:
                return None
            r = await loop.run_in_executor(None, parse_pt5, data)
            r["metadata"]["filename"] = name
            return r

        n_br  = await _parse_async(n_br_bytes, n_br_name)
        update_job(job_id, progress=0.20, phase="正在解析 Normal 文件…")
        n_tr  = await _parse_async(n_tr_bytes, n_tr_name)
        n_pt5 = await _parse_pt5_async(n_pt5_bytes, n_pt5_name)
        update_job(job_id, progress=0.50, phase="正在解析 Abnormal 文件…")
        a_br  = await _parse_async(a_br_bytes, a_br_name)
        a_tr  = await _parse_async(a_tr_bytes, a_tr_name)
        a_pt5 = await _parse_pt5_async(a_pt5_bytes, a_pt5_name)
        update_job(job_id, progress=0.75, phase="正在合并并生成对比报告…")

        normal_result   = _merge_side(n_br, n_tr, "normal")
        abnormal_result = _merge_side(a_br, a_tr, "abnormal") if has_abnormal \
                          else _make_empty_baseline(n_br_name or n_tr_name or n_pt5_name,
                                                    normal_result["metadata"]["source_type"])

        # 将 pt5 解析结果挂载到对应侧
        if n_pt5:
            normal_result["pt5"] = {**n_pt5["current"], "metadata": n_pt5["metadata"]}
        if a_pt5:
            abnormal_result["pt5"] = {**a_pt5["current"], "metadata": a_pt5["metadata"]}

        if is_historian:
            quality = build_quality(normal_result, {}, "")
            learning_context = feedback_context("", "battery_historian")
            learning = build_learning(quality, learning_context, [])
            result = {
                "metadata": {
                    "normal": {**normal_result["metadata"]},
                    "abnormal": {},
                    "analysis_mode": "battery_historian",
                    "scenario": "",
                },
                "device_signals": {
                    "normal": _build_device_signals(normal_result),
                    "abnormal": {},
                },
                "quality": quality,
                "learning": learning,
            }
            history_id, history_warning = _persist_completed_analysis(job_id, result)
            fields = {"status": "done", "progress": 1.0, "phase": "完成", "result": result}
            if history_id is not None:
                fields["history_id"] = history_id
            if history_warning:
                fields["history_warning"] = history_warning
            update_job(job_id, **fields)
            return

        diff_table = build_diff_table(normal_result, abnormal_result)
        analysis_mode = _get_analysis_mode(n_br, n_tr, a_br, a_tr, has_abnormal)
        learning_context = feedback_context(scenario, analysis_mode)
        anomalies = score_anomalies(normal_result, abnormal_result, scenario)
        anomalies = apply_feedback_guidance(anomalies, learning_context)
        quality = build_quality(normal_result, abnormal_result, scenario)
        learning = build_learning(quality, learning_context, anomalies)

        result = {
            "metadata": {
                "normal":   {**normal_result["metadata"]},
                "abnormal": {**abnormal_result["metadata"]},
                "analysis_mode": analysis_mode,
                "scenario": scenario,
            },
            "summary":      _build_summary(normal_result, abnormal_result, scenario),
            "device_signals": {
                "normal": _build_device_signals(normal_result),
                "abnormal": _build_device_signals(abnormal_result),
            },
            "cpu":          {"normal": normal_result["cpu"],    "abnormal": abnormal_result["cpu"]},
            "wakelocks":    {"normal": normal_result["wakelocks"][:20], "abnormal": abnormal_result["wakelocks"][:20]},
            "power_by_uid": {
                "normal":   normal_result["battery"].get("power_by_uid", [])[:15],
                "abnormal": abnormal_result["battery"].get("power_by_uid", [])[:15],
            },
            "memory":       {"normal": normal_result["memory"], "abnormal": abnormal_result["memory"]},
            "errors":       {"normal": normal_result["errors"], "abnormal": abnormal_result["errors"]},
            "diff_table":   diff_table,
            "anomalies":    anomalies,
            "trace_extra":  {"normal": normal_result.get("trace_extra"), "abnormal": abnormal_result.get("trace_extra")},
            "pt5":          {"normal": normal_result.get("pt5"), "abnormal": abnormal_result.get("pt5")},
            "quality":      quality,
            "learning":     learning,
        }

        history_id, history_warning = _persist_completed_analysis(job_id, result)
        fields = {"status": "done", "progress": 1.0, "phase": "完成", "result": result}
        if history_id is not None:
            fields["history_id"] = history_id
        if history_warning:
            fields["history_warning"] = history_warning
        update_job(job_id, **fields)

    except Exception as e:
        tb = traceback.format_exc()
        error = f"{e}\n\n{tb}"
        history_id = None
        history_warning = None
        try:
            history_id = save_analysis(job_id, "error", error=error)
        except Exception as persist_error:
            history_warning = str(persist_error)
        fields = {"status": "error", "error": error}
        if history_id is not None:
            fields["history_id"] = history_id
        if history_warning:
            fields["history_warning"] = history_warning
        update_job(job_id, **fields)


async def _run_feedback_analysis(
    job_id: str,
    bugreport_bytes: bytes,
    filename: str,
    description: str,
):
    loop = asyncio.get_event_loop()
    try:
        update_job(job_id, status="running", progress=0.08, phase="正在解析 Bugreport…")
        report = await loop.run_in_executor(None, parse_bugreport, bugreport_bytes)
        report["metadata"]["filename"] = filename
        report["metadata"]["source_type"] = "bugreport"
        update_job(job_id, progress=0.65, phase="正在结合问题描述生成诊断…")
        category = classify_description(description)["category"]
        strategy = feedback_analysis_context(category)
        feedback_result = analyze_feedback_report(report, description, strategy)
        quality = build_quality(report, {}, description)
        result = {
            "metadata": {
                "normal": {**report.get("metadata", {})},
                "abnormal": {},
                "analysis_mode": "feedback_analyzer",
                "scenario": description,
            },
            "summary": {
                "verdict": feedback_result["verdict"],
                "verdict_label": feedback_result["verdict_label"],
                "confidence": feedback_result["confidence"],
                "category": feedback_result["category"],
                "metrics": feedback_result["metrics"],
            },
            "feedback_analysis": feedback_result,
            "anomalies": feedback_result["evidence"],
            "quality": quality,
            "learning": feedback_result["strategy"],
        }
        history_id, history_warning = _persist_completed_analysis(job_id, result)
        fields = {"status": "done", "progress": 1.0, "phase": "完成", "result": result}
        if history_id is not None:
            fields["history_id"] = history_id
        if history_warning:
            fields["history_warning"] = history_warning
        update_job(job_id, **fields)
    except Exception as exc:
        tb = traceback.format_exc()
        error = f"{exc}\n\n{tb}"
        history_id = None
        history_warning = None
        try:
            history_id = save_analysis(job_id, "error", error=error)
        except Exception as persist_error:
            history_warning = str(persist_error)
        fields = {"status": "error", "error": error}
        if history_id is not None:
            fields["history_id"] = history_id
        if history_warning:
            fields["history_warning"] = history_warning
        update_job(job_id, **fields)


def _merge_side(br: dict | None, tr: dict | None, side: str) -> dict:
    """
    将同侧的 bugreport 解析结果和 trace 解析结果合并为一个统一 dict。
    - bugreport 提供：battery/memory/errors/power_by_uid
    - trace 提供：cpu 调度统计/cpu_freq/suspend/wakelock（细粒度）
    - 若两者都有 cpu，以 trace 为主（调度更准确），bugreport 的 total_pct 作补充
    - 若两者都有 wakelock，合并去重（以 bugreport 为主，trace 补充缺失的）
    """
    if br is None and tr is None:
        raise ValueError(f"{side} 侧没有任何文件")
    if br is None:
        return tr
    if tr is None:
        return br

    merged = {
        "metadata": {
            **br["metadata"],
            "filename": f"{br['metadata'].get('filename','')} + {tr['metadata'].get('filename','')}",
            "source_type": "mixed",
        },
        # bugreport 为主：放电率、内存、崩溃数据 bugreport 更权威
        # Keep bugreport statistics primary, but merge signals from a separately
        # uploaded dumpstate_board.txt when present.
        "battery": _merge_battery(br.get("battery", {}), tr.get("battery", {})),
        "memory":  br.get("memory",  {}),
        "errors":  br.get("errors",  {}),
        # CPU：trace 调度数据为主，bugreport 的 total_pct 作为备选
        "cpu": _merge_cpu(br.get("cpu", {}), tr.get("cpu", {})),
        # Wakelock：合并两侧（bugreport 优先，trace 补充）
        "wakelocks": _merge_wakelocks(br.get("wakelocks", []), tr.get("wakelocks", [])),
        # trace 专有
        "trace_extra": tr.get("trace_extra"),
    }
    return merged


def _merge_battery(primary: dict, secondary: dict) -> dict:
    """Merge bugreport battery data while retaining signals from both files."""
    result = dict(primary)
    scalar_keys = (
        "capacity_mah",
        "estimated_capacity_mah",
        "last_learned_capacity_mah",
        "min_learned_capacity_mah",
        "max_learned_capacity_mah",
    )
    for key in scalar_keys:
        if not result.get(key):
            result[key] = secondary.get(key, 0)

    for key, limit in (
        ("brightness_events", 300),
        ("thermal_brightness_samples", 500),
        ("volume_events", 300),
    ):
        values = list(primary.get(key, [])) + list(secondary.get(key, []))
        result[key] = values[-limit:]

    result["volume_streams"] = {
        **primary.get("volume_streams", {}),
        **secondary.get("volume_streams", {}),
    }
    result["subsystem_states"] = (
        list(primary.get("subsystem_states", []))
        + list(secondary.get("subsystem_states", []))
    )[-20:]
    thermal_levels = {
        (level.get("brightness"), level.get("dbv_brightness")): dict(level)
        for level in primary.get("thermal_brightness_levels", [])
    }
    for level in secondary.get("thermal_brightness_levels", []):
        key = (level.get("brightness"), level.get("dbv_brightness"))
        if key not in thermal_levels:
            thermal_levels[key] = dict(level)
        else:
            thermal_levels[key]["sample_count"] += level.get("sample_count", 0)
            thermal_levels[key]["last_timestamp"] = max(
                thermal_levels[key].get("last_timestamp", ""),
                level.get("last_timestamp", ""),
            )
    result["thermal_brightness_levels"] = sorted(
        thermal_levels.values(),
        key=lambda level: (level.get("brightness", 0), level.get("dbv_brightness", 0)),
    )
    result["brightness_event_count"] = (
        primary.get("brightness_event_count", 0)
        + secondary.get("brightness_event_count", 0)
    )
    result["thermal_brightness_sample_count"] = (
        primary.get("thermal_brightness_sample_count", 0)
        + secondary.get("thermal_brightness_sample_count", 0)
    )
    result["volume_event_count"] = (
        primary.get("volume_event_count", 0)
        + secondary.get("volume_event_count", 0)
    )

    if not result.get("brightness_summary"):
        result["brightness_summary"] = secondary.get("brightness_summary", {})
    if not result.get("thermal_brightness_latest_nonzero"):
        result["thermal_brightness_latest_nonzero"] = secondary.get("thermal_brightness_latest_nonzero")
    if not result.get("thermal_brightness_max"):
        result["thermal_brightness_max"] = secondary.get("thermal_brightness_max")
    return result


def _merge_cpu(br_cpu: dict, tr_cpu: dict) -> dict:
    """trace 的进程列表为主（调度级精度），total_pct 取两者非零值中较大的。"""
    if not tr_cpu.get("processes") and br_cpu.get("processes"):
        return br_cpu
    if not br_cpu.get("processes"):
        return tr_cpu
    # 两者都有进程列表时，以 trace 为主，br 的 total_pct 作补充（trace 算法可能低估）
    result = dict(tr_cpu)
    result["total_pct"] = max(tr_cpu.get("total_pct", 0), br_cpu.get("total_pct", 0))
    return result


def _merge_wakelocks(br_wl: list, tr_wl: list) -> list:
    """bugreport wakelock 为主，trace 补充 bugreport 中没有的条目。"""
    seen = {w.get("lock_name") for w in br_wl}
    extra = [w for w in tr_wl if w.get("lock_name") not in seen]
    return (br_wl + extra)[:50]


def _get_analysis_mode(n_br, n_tr, a_br, a_tr, has_abnormal: bool) -> str:
    if not has_abnormal:
        return "single"
    n_has_br = n_br is not None
    n_has_tr = n_tr is not None
    a_has_br = a_br is not None
    a_has_tr = a_tr is not None
    if (n_has_br and n_has_tr) or (a_has_br and a_has_tr):
        return "mixed"
    if n_has_tr and a_has_tr and not n_has_br and not a_has_br:
        return "trace_vs_trace"
    if n_has_br and a_has_br and not n_has_tr and not a_has_tr:
        return "bugreport_vs_bugreport"
    if (n_has_br and a_has_tr) or (n_has_tr and a_has_br):
        return "mixed"
    return "mixed"


def _make_empty_baseline(filename: str, source_type: str) -> dict:
    """单文件分析时生成一个全零基线，让用户看到绝对值。"""
    return {
        "metadata": {
            "device": "", "build": "", "fingerprint": "",
            "timestamp": "N/A (baseline)", "duration_secs": 0,
            "filename": filename, "source_type": source_type,
        },
        "battery": {
            "nonDoze_intr_rate_mah_h": 0.0, "nonDoze_nonintr_rate_mah_h": 0.0,
            "deep_nonintr_rate_mah_h": 0.0, "discharge_mah": 0.0,
            "capacity_mah": 0, "screen_on_secs": 0.0,
            "time_on_battery_secs": 0.0, "power_by_uid": [], "drain_stats_raw": [],
            "estimated_capacity_mah": 0, "last_learned_capacity_mah": 0,
            "min_learned_capacity_mah": 0, "max_learned_capacity_mah": 0,
            "brightness_events": [], "brightness_event_count": 0,
            "brightness_summary": {}, "thermal_brightness_samples": [],
            "thermal_brightness_sample_count": 0, "volume_events": [],
            "volume_event_count": 0, "volume_streams": {},
            "thermal_brightness_latest_nonzero": None, "thermal_brightness_max": None,
            "thermal_brightness_levels": [],
        },
        "cpu": {
            "window": "", "total_pct": 0.0, "user_pct": 0.0,
            "kernel_pct": 0.0, "iowait_pct": 0.0, "irq_pct": 0.0,
            "processes": [],
        },
        "wakelocks": [],
        "memory": {
            "mem_available_kb": 0, "swap_used_kb": 0,
            "swap_total_kb": 0, "kswapd_ssru_pct": 0.0,
        },
        "errors": {
            "proc_died_count": 0, "anr_count": 0,
            "top_dying": [], "crash_loops": [], "anrs": [],
        },
        "trace_extra": None,
    }


def _summary_drain_row(side: dict, category: str) -> dict | None:
    battery = side.get("battery", {})
    rows = battery.get("drain_stats_raw", [])
    if category == "standby":
        modes, kind, minimum = ("Deep", "NonDoze"), "NonIntr", 30
    elif category == "active_background":
        modes, kind, minimum = ("NonDoze",), "NonIntr", 5
    elif category in {"screen_on", "general"}:
        modes, kind, minimum = ("NonDoze",), "Intr", 5
    else:
        return None
    kinds = (kind, "Intr") if category == "active_background" else (kind,)
    for mode in modes:
        for candidate_kind in kinds:
            candidates = [
                row for row in rows
                if row.get("mode") == mode
                and row.get("kind") == candidate_kind
                and float(row.get("minutes") or 0) >= minimum
                and float(row.get("rate_mah_h") or 0) > 0
            ]
            if candidates:
                return max(candidates, key=lambda row: float(row.get("minutes") or 0))
    return None


def _build_summary(n: dict, a: dict, scenario: str = "") -> dict:
    nb, ab = n.get("battery", {}), a.get("battery", {})
    category = classify_description(scenario)["category"]
    normal_rate_row = _summary_drain_row(n, category)
    abnormal_rate_row = _summary_drain_row(a, category)
    if category == "standby":
        rate_label, rate_threshold = "待机放电率", 20
    elif category == "active_background":
        rate_label, rate_threshold = "息屏后台非交互放电率（仅线索）", None
    elif category == "screen_on":
        rate_label, rate_threshold = "亮屏放电率", 500
    elif category == "general":
        rate_label, rate_threshold = "活动场景放电率", 500
    else:
        rate_label, rate_threshold = "场景放电率（无匹配指标）", None
    return {
        "discharge_rate_normal_mah_h": float((normal_rate_row or {}).get("rate_mah_h") or 0),
        "discharge_rate_abnormal_mah_h": float((abnormal_rate_row or {}).get("rate_mah_h") or 0),
        "discharge_rate_label": rate_label,
        "discharge_rate_threshold_mah_h": rate_threshold,
        "discharge_rate_window_normal_minutes": float((normal_rate_row or {}).get("minutes") or 0),
        "discharge_rate_window_abnormal_minutes": float((abnormal_rate_row or {}).get("minutes") or 0),
        "discharge_rate_minimum_window_minutes": 30 if category == "standby" else 5,
        "discharge_rate_window_missing": (
            category in {"standby", "active_background", "screen_on", "general"}
            and not normal_rate_row
            and not abnormal_rate_row
        ),
        "total_discharge_normal_mah": nb.get("discharge_mah", 0),
        "total_discharge_abnormal_mah": ab.get("discharge_mah", 0),
        "battery_capacity_mah": nb.get("capacity_mah", 0) or ab.get("capacity_mah", 0),
        "screen_on_time_normal_secs": nb.get("screen_on_secs", 0),
        "screen_on_time_abnormal_secs": ab.get("screen_on_secs", 0),
        "cpu_total_normal_pct": n.get("cpu", {}).get("total_pct", 0),
        "cpu_total_abnormal_pct": a.get("cpu", {}).get("total_pct", 0),
        "wakelock_count_normal": len(n.get("wakelocks", [])),
        "wakelock_count_abnormal": len(a.get("wakelocks", [])),
        "mem_available_normal_mb": n.get("memory", {}).get("mem_available_kb", 0) // 1024,
        "mem_available_abnormal_mb": a.get("memory", {}).get("mem_available_kb", 0) // 1024,
    }


def _build_device_signals(result: dict) -> dict:
    battery = result.get("battery", {})
    metadata = result.get("metadata", {})
    return {
        "report_timestamp": metadata.get("report_timestamp", ""),
        "timezone_offset": metadata.get("timezone_offset", ""),
        "capacity_mah": battery.get("capacity_mah", 0),
        "estimated_capacity_mah": battery.get("estimated_capacity_mah", 0),
        "last_learned_capacity_mah": battery.get("last_learned_capacity_mah", 0),
        "min_learned_capacity_mah": battery.get("min_learned_capacity_mah", 0),
        "max_learned_capacity_mah": battery.get("max_learned_capacity_mah", 0),
        "brightness_events": battery.get("brightness_events", []),
        "brightness_event_count": battery.get("brightness_event_count", 0),
        "brightness_summary": battery.get("brightness_summary", {}),
        "thermal_brightness_samples": battery.get("thermal_brightness_samples", []),
        "thermal_brightness_sample_count": battery.get("thermal_brightness_sample_count", 0),
        "thermal_brightness_latest_nonzero": battery.get("thermal_brightness_latest_nonzero"),
        "thermal_brightness_max": battery.get("thermal_brightness_max"),
        "thermal_brightness_levels": battery.get("thermal_brightness_levels", []),
        "volume_events": battery.get("volume_events", []),
        "volume_event_count": battery.get("volume_event_count", 0),
        "volume_streams": battery.get("volume_streams", {}),
        "subsystem_states": battery.get("subsystem_states", []),
    }
