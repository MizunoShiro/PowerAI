"""SQLite-backed history and feedback storage for Power Analyzer."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path(__file__).parent.parent / "data" / "power_ai_history.sqlite3"
DB_PATH = Path(os.environ.get("POWER_ANALYZER_HISTORY_DB", str(DEFAULT_DB_PATH))).expanduser()
_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(DB_PATH), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    return connection


def initialize() -> None:
    with _LOCK, _connect() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS analyses (
                history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                status TEXT NOT NULL,
                analysis_mode TEXT NOT NULL DEFAULT '',
                scenario TEXT NOT NULL DEFAULT '',
                normal_filename TEXT NOT NULL DEFAULT '',
                abnormal_filename TEXT NOT NULL DEFAULT '',
                normal_source_type TEXT NOT NULL DEFAULT '',
                abnormal_source_type TEXT NOT NULL DEFAULT '',
                summary_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT,
                quality_json TEXT NOT NULL DEFAULT '{}',
                learning_json TEXT NOT NULL DEFAULT '{}',
                anomaly_count INTEGER NOT NULL DEFAULT 0,
                quality_level TEXT NOT NULL DEFAULT '',
                error TEXT,
                feedback_rating INTEGER,
                feedback_tags_json TEXT NOT NULL DEFAULT '[]',
                feedback_comment TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_analyses_created_at
                ON analyses(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_analyses_scenario
                ON analyses(scenario);

            CREATE TABLE IF NOT EXISTS analysis_feedback (
                feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                history_id INTEGER,
                job_id TEXT,
                created_at TEXT NOT NULL,
                rating INTEGER NOT NULL,
                tags_json TEXT NOT NULL DEFAULT '[]',
                comment TEXT NOT NULL DEFAULT '',
                analysis_mode TEXT NOT NULL DEFAULT '',
                anomaly_ids_json TEXT NOT NULL DEFAULT '[]',
                legacy_key TEXT UNIQUE,
                FOREIGN KEY(history_id) REFERENCES analyses(history_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_feedback_created_at
                ON analysis_feedback(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_feedback_history_id
                ON analysis_feedback(history_id);

            CREATE TABLE IF NOT EXISTS feedback_analysis_feedback (
                feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                history_id INTEGER,
                job_id TEXT,
                created_at TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                comment TEXT NOT NULL DEFAULT '',
                accepted_evidence_json TEXT NOT NULL DEFAULT '[]',
                rejected_evidence_json TEXT NOT NULL DEFAULT '[]',
                strategy_version INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(history_id) REFERENCES analyses(history_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_feedback_analysis_created_at
                ON feedback_analysis_feedback(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_feedback_analysis_category
                ON feedback_analysis_feedback(category);
            """
        )


def _metadata(result: dict | None) -> dict:
    return (result or {}).get("metadata") or {}


def save_analysis(
    job_id: str,
    status: str,
    result: dict | None = None,
    error: str | None = None,
) -> int:
    """Insert or update one analysis and return its stable history id."""
    result = result or {}
    metadata = _metadata(result)
    normal = metadata.get("normal") or {}
    abnormal = metadata.get("abnormal") or {}
    summary = result.get("summary") or {}
    quality = result.get("quality") or {}
    learning = result.get("learning") or {}
    anomalies = result.get("anomalies") or []
    timestamp = _now()

    with _LOCK, _connect() as connection:
        connection.execute(
            """
            INSERT INTO analyses (
                job_id, created_at, updated_at, status, analysis_mode, scenario,
                normal_filename, abnormal_filename, normal_source_type,
                abnormal_source_type, summary_json, result_json, quality_json,
                learning_json, anomaly_count, quality_level, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                updated_at=excluded.updated_at,
                status=excluded.status,
                analysis_mode=excluded.analysis_mode,
                scenario=excluded.scenario,
                normal_filename=excluded.normal_filename,
                abnormal_filename=excluded.abnormal_filename,
                normal_source_type=excluded.normal_source_type,
                abnormal_source_type=excluded.abnormal_source_type,
                summary_json=excluded.summary_json,
                result_json=excluded.result_json,
                quality_json=excluded.quality_json,
                learning_json=excluded.learning_json,
                anomaly_count=excluded.anomaly_count,
                quality_level=excluded.quality_level,
                error=excluded.error
            """,
            (
                job_id,
                timestamp,
                timestamp,
                status,
                metadata.get("analysis_mode", ""),
                metadata.get("scenario", ""),
                normal.get("filename", ""),
                abnormal.get("filename", ""),
                normal.get("source_type", ""),
                abnormal.get("source_type", ""),
                _json_dumps(summary),
                _json_dumps(result) if result else None,
                _json_dumps(quality),
                _json_dumps(learning),
                len(anomalies),
                quality.get("level", ""),
                error,
            ),
        )
        row = connection.execute(
            "SELECT history_id FROM analyses WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Failed to save analysis history for job {job_id}")
        return int(row["history_id"])


def update_result(history_id: int, result: dict) -> None:
    with _LOCK, _connect() as connection:
        connection.execute(
            "UPDATE analyses SET result_json = ?, updated_at = ? WHERE history_id = ?",
            (_json_dumps(result), _now(), history_id),
        )


def _row_to_analysis(row: sqlite3.Row) -> dict:
    result = _json_loads(row["result_json"], None)
    return {
        "history_id": int(row["history_id"]),
        "job_id": row["job_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "status": row["status"],
        "analysis_mode": row["analysis_mode"],
        "scenario": row["scenario"],
        "normal_filename": row["normal_filename"],
        "abnormal_filename": row["abnormal_filename"],
        "normal_source_type": row["normal_source_type"],
        "abnormal_source_type": row["abnormal_source_type"],
        "summary": _json_loads(row["summary_json"], {}),
        "result": result,
        "quality": _json_loads(row["quality_json"], {}),
        "learning": _json_loads(row["learning_json"], {}),
        "anomaly_count": int(row["anomaly_count"] or 0),
        "quality_level": row["quality_level"] or "",
        "error": row["error"],
        "feedback_rating": row["feedback_rating"],
        "feedback_tags": _json_loads(row["feedback_tags_json"], []),
        "feedback_comment": row["feedback_comment"] or "",
    }


def get_analysis(history_id: int) -> dict | None:
    with _LOCK, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM analyses WHERE history_id = ?", (history_id,)
        ).fetchone()
    return _row_to_analysis(row) if row else None


def get_analysis_by_job(job_id: str) -> dict | None:
    with _LOCK, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM analyses WHERE job_id = ?", (job_id,)
        ).fetchone()
    return _row_to_analysis(row) if row else None


def get_job_payload(job_id: str) -> dict | None:
    record = get_analysis_by_job(job_id)
    if record is None:
        return None
    return {
        "status": record["status"],
        "progress": 1.0 if record["status"] == "done" else 0.0,
        "phase": "完成" if record["status"] == "done" else "历史任务",
        "result": record["result"],
        "error": record["error"],
        "history_id": record["history_id"],
        "created_at": record["created_at"],
    }


def list_history(limit: int = 50, offset: int = 0, query: str = "") -> dict:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    query = (query or "").strip()
    where = ""
    params: list[Any] = []
    if query:
        where = (
            "WHERE scenario LIKE ? OR normal_filename LIKE ? "
            "OR abnormal_filename LIKE ? OR analysis_mode LIKE ?"
        )
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern, pattern])

    with _LOCK, _connect() as connection:
        total = connection.execute(
            f"SELECT COUNT(*) AS count FROM analyses {where}", params
        ).fetchone()["count"]
        rows = connection.execute(
            f"""
            SELECT history_id, job_id, created_at, updated_at, status,
                   analysis_mode, scenario, normal_filename, abnormal_filename,
                   normal_source_type, abnormal_source_type, anomaly_count,
                   quality_level, feedback_rating, feedback_tags_json, error
            FROM analyses {where}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    items = []
    for row in rows:
        items.append(
            {
                "history_id": int(row["history_id"]),
                "job_id": row["job_id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "status": row["status"],
                "analysis_mode": row["analysis_mode"],
                "scenario": row["scenario"],
                "normal_filename": row["normal_filename"],
                "abnormal_filename": row["abnormal_filename"],
                "normal_source_type": row["normal_source_type"],
                "abnormal_source_type": row["abnormal_source_type"],
                "anomaly_count": int(row["anomaly_count"] or 0),
                "quality_level": row["quality_level"] or "",
                "feedback_rating": row["feedback_rating"],
                "feedback_tags": _json_loads(row["feedback_tags_json"], []),
                "error": row["error"],
            }
        )
    return {"items": items, "total": int(total)}


def delete_analysis(history_id: int) -> bool:
    with _LOCK, _connect() as connection:
        cursor = connection.execute(
            "DELETE FROM analyses WHERE history_id = ?", (history_id,)
        )
        return cursor.rowcount > 0


def record_feedback(
    *,
    job_id: str | None,
    history_id: int | None,
    rating: int,
    tags: list[str],
    comment: str,
    analysis_mode: str,
    anomaly_ids: list[str],
) -> int:
    rating = max(1, min(int(rating), 5))
    with _LOCK, _connect() as connection:
        if history_id is None and job_id:
            row = connection.execute(
                "SELECT history_id FROM analyses WHERE job_id = ?", (job_id,)
            ).fetchone()
            history_id = int(row["history_id"]) if row else None
        cursor = connection.execute(
            """
            INSERT INTO analysis_feedback (
                history_id, job_id, created_at, rating, tags_json, comment,
                analysis_mode, anomaly_ids_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                history_id,
                job_id,
                _now(),
                rating,
                _json_dumps(tags),
                comment.strip(),
                analysis_mode,
                _json_dumps(anomaly_ids),
            ),
        )
        if history_id is not None:
            connection.execute(
                """
                UPDATE analyses
                SET feedback_rating = ?, feedback_tags_json = ?, feedback_comment = ?,
                    updated_at = ?
                WHERE history_id = ?
                """,
                (rating, _json_dumps(tags), comment.strip(), _now(), history_id),
            )
        return int(cursor.lastrowid)


def list_feedback(limit: int = 50) -> dict:
    limit = max(1, min(int(limit), 500))
    with _LOCK, _connect() as connection:
        total = connection.execute(
            "SELECT COUNT(*) AS count FROM analysis_feedback"
        ).fetchone()["count"]
        rows = connection.execute(
            "SELECT * FROM analysis_feedback ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    items = []
    for row in rows:
        items.append(
            {
                "feedback_id": int(row["feedback_id"]),
                "history_id": row["history_id"],
                "job_id": row["job_id"],
                "ts": row["created_at"],
                "rating": int(row["rating"]),
                "tags": _json_loads(row["tags_json"], []),
                "comment": row["comment"] or "",
                "analysis_mode": row["analysis_mode"] or "",
                "anomaly_ids": _json_loads(row["anomaly_ids_json"], []),
            }
        )
    return {"items": items, "total": int(total)}


def import_legacy_feedback(path: Path) -> int:
    """Import old JSONL feedback once, preserving compatibility with v2."""
    if not path.exists():
        return 0
    imported = 0
    with _LOCK, _connect() as connection:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            key = hashlib.sha256(line.encode("utf-8")).hexdigest()
            try:
                item = json.loads(line)
                rating = int(item.get("rating", 0))
                if not 1 <= rating <= 5:
                    continue
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO analysis_feedback (
                    history_id, job_id, created_at, rating, tags_json, comment,
                    analysis_mode, anomaly_ids_json, legacy_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    None,
                    item.get("job_id"),
                    item.get("ts") or _now(),
                    rating,
                    _json_dumps(item.get("tags") or []),
                    item.get("comment") or "",
                    item.get("analysis_mode") or "",
                    _json_dumps(item.get("anomaly_ids") or []),
                    key,
                ),
            )
            imported += int(cursor.rowcount > 0)
    return imported


def feedback_context(scenario: str = "", analysis_mode: str = "", limit: int = 200) -> dict:
    """Return explainable aggregate feedback for the next analysis."""
    scenario = (scenario or "").strip()
    analysis_mode = (analysis_mode or "").strip()
    conditions = []
    params: list[Any] = []
    if scenario:
        conditions.append("a.scenario = ?")
        params.append(scenario)
    if analysis_mode:
        conditions.append("(a.analysis_mode = ? OR f.analysis_mode = ?)")
        params.extend([analysis_mode, analysis_mode])
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    analysis_conditions = []
    analysis_params: list[Any] = []
    if scenario:
        analysis_conditions.append("scenario = ?")
        analysis_params.append(scenario)
    if analysis_mode:
        analysis_conditions.append("analysis_mode = ?")
        analysis_params.append(analysis_mode)
    analysis_where = f"WHERE {' AND '.join(analysis_conditions)}" if analysis_conditions else ""

    with _LOCK, _connect() as connection:
        analysis_row = connection.execute(
            f"""
            SELECT COUNT(*) AS count,
                   SUM(CASE WHEN quality_level = 'low' THEN 1 ELSE 0 END) AS low_count
            FROM analyses {analysis_where}
            """,
            analysis_params,
        ).fetchone()
        rows = connection.execute(
            f"""
            SELECT f.rating, f.tags_json, f.comment, f.anomaly_ids_json,
                   f.created_at, a.scenario, a.analysis_mode
            FROM analysis_feedback f
            LEFT JOIN analyses a ON a.history_id = f.history_id
            {where}
            ORDER BY f.created_at DESC
            LIMIT ?
            """,
            [*params, max(1, min(int(limit), 1000))],
        ).fetchall()

    tag_counts: dict[str, int] = {}
    anomaly_false_counts: dict[str, int] = {}
    anomaly_miss_counts: dict[str, int] = {}
    ratings: list[int] = []
    comments: list[str] = []
    for row in rows:
        rating = int(row["rating"])
        ratings.append(rating)
        tags = _json_loads(row["tags_json"], [])
        anomaly_ids = _json_loads(row["anomaly_ids_json"], [])
        for tag in tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        if "false_anomaly" in tags or "wrong_severity" in tags:
            for anomaly_id in anomaly_ids:
                anomaly_false_counts[anomaly_id] = anomaly_false_counts.get(anomaly_id, 0) + 1
        if "miss_anomaly" in tags:
            for anomaly_id in anomaly_ids:
                anomaly_miss_counts[anomaly_id] = anomaly_miss_counts.get(anomaly_id, 0) + 1
        comment = (row["comment"] or "").strip()
        if comment and len(comments) < 8:
            comments.append(comment)

    return {
        "analysis_count": int((analysis_row["count"] if analysis_row else 0) or 0),
        "low_quality_count": int((analysis_row["low_count"] if analysis_row else 0) or 0),
        "sample_count": len(rows),
        "feedback_count": len(rows),
        "average_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "tag_counts": dict(sorted(tag_counts.items(), key=lambda item: (-item[1], item[0]))),
        "anomaly_false_counts": anomaly_false_counts,
        "anomaly_miss_counts": anomaly_miss_counts,
        "recent_comments": comments,
    }


def record_feedback_analysis_feedback(
    *,
    job_id: str | None,
    history_id: int | None,
    category: str,
    outcome: str,
    comment: str,
    accepted_evidence_ids: list[str],
    rejected_evidence_ids: list[str],
    strategy_version: int,
) -> int:
    allowed = {"confirmed_issue", "no_issue", "insufficient_data"}
    if outcome not in allowed:
        raise ValueError(f"Unsupported feedback analysis outcome: {outcome}")
    with _LOCK, _connect() as connection:
        if history_id is None and job_id:
            row = connection.execute(
                "SELECT history_id FROM analyses WHERE job_id = ?", (job_id,)
            ).fetchone()
            history_id = int(row["history_id"]) if row else None
        cursor = connection.execute(
            """
            INSERT INTO feedback_analysis_feedback (
                history_id, job_id, created_at, category, outcome, comment,
                accepted_evidence_json, rejected_evidence_json, strategy_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                history_id,
                job_id,
                _now(),
                (category or "").strip(),
                outcome,
                (comment or "").strip(),
                _json_dumps(accepted_evidence_ids or []),
                _json_dumps(rejected_evidence_ids or []),
                max(1, int(strategy_version or 1)),
            ),
        )
        return int(cursor.lastrowid)


def feedback_analysis_context(category: str = "", limit: int = 500) -> dict:
    category = (category or "").strip()
    limit = max(1, min(int(limit), 2000))
    where = "WHERE category = ?" if category else ""
    params: list[Any] = [category] if category else []
    with _LOCK, _connect() as connection:
        rows = connection.execute(
            f"""
            SELECT category, outcome, comment, accepted_evidence_json,
                   rejected_evidence_json, strategy_version, created_at
            FROM feedback_analysis_feedback
            {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()

    outcome_counts: dict[str, int] = {
        "confirmed_issue": 0,
        "no_issue": 0,
        "insufficient_data": 0,
    }
    rule_stats: dict[str, dict[str, int]] = {}
    comments: list[str] = []
    versions: list[int] = []
    for row in rows:
        outcome = row["outcome"]
        if outcome in outcome_counts:
            outcome_counts[outcome] += 1
        versions.append(int(row["strategy_version"] or 1))
        for rule_id in _json_loads(row["accepted_evidence_json"], []):
            stats = rule_stats.setdefault(rule_id, {"samples": 0, "confirmed": 0, "rejected": 0})
            stats["samples"] += 1
            stats["confirmed"] += 1
        for rule_id in _json_loads(row["rejected_evidence_json"], []):
            stats = rule_stats.setdefault(rule_id, {"samples": 0, "confirmed": 0, "rejected": 0})
            stats["samples"] += 1
            stats["rejected"] += 1
        comment = (row["comment"] or "").strip()
        if comment and len(comments) < 8:
            comments.append(comment)

    feedback_count = len(rows)
    return {
        "version": max(versions or [0]) + 1,
        "feedback_count": feedback_count,
        "outcome_counts": outcome_counts,
        "rule_stats": rule_stats,
        "recent_comments": comments,
        "category": category,
    }


def list_feedback_analysis_feedback(limit: int = 50) -> dict:
    limit = max(1, min(int(limit), 500))
    with _LOCK, _connect() as connection:
        total = connection.execute(
            "SELECT COUNT(*) AS count FROM feedback_analysis_feedback"
        ).fetchone()["count"]
        rows = connection.execute(
            """
            SELECT feedback_id, history_id, job_id, created_at, category, outcome,
                   comment, accepted_evidence_json, rejected_evidence_json,
                   strategy_version
            FROM feedback_analysis_feedback
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return {
        "total": int(total),
        "items": [
            {
                "feedback_id": int(row["feedback_id"]),
                "history_id": row["history_id"],
                "job_id": row["job_id"],
                "created_at": row["created_at"],
                "category": row["category"],
                "outcome": row["outcome"],
                "comment": row["comment"] or "",
                "accepted_evidence_ids": _json_loads(row["accepted_evidence_json"], []),
                "rejected_evidence_ids": _json_loads(row["rejected_evidence_json"], []),
                "strategy_version": int(row["strategy_version"] or 1),
            }
            for row in rows
        ],
    }


initialize()
