"""Runtime metadata for the skills exposed by the unified Power AI agent."""
from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _skill_status(*paths: Path) -> str:
    return "ready" if all(path.exists() for path in paths) else "unavailable"


def get_skill_registry() -> list[dict]:
    return [
        {
            "id": "battery_historian",
            "name": "Battery Historian",
            "description": "原生 Battery History、Power Statistics、时间线、表格和报告对比。",
            "route": "/historian/",
            "backend": "historian",
            "kind": "native",
            "status": _skill_status(ROOT / "historian" / "battery-historian-win.exe"),
            "capabilities": [
                "bugreport .txt/.zip",
                "Battery History",
                "Power Statistics",
                "报告对比",
                "亮度、音量、容量和 RPMH 扩展信号",
            ],
        },
        {
            "id": "power_analyzer",
            "name": "Power Analyzer",
            "description": "对 Bugreport、Trace 和 Power Monitor 文件进行单侧分析或双侧功耗对比。",
            "route": "/",
            "backend": "fastapi",
            "kind": "analysis",
            "status": _skill_status(
                ROOT / "frontend" / "index.html",
                ROOT / "backend" / "analyzer" / "comparator.py",
                ROOT / "backend" / "analyzer" / "anomaly.py",
            ),
            "capabilities": [
                "Bugreport",
                "Perfetto Trace",
                ".pt4/.pt5 Power Monitor",
                "单侧分析",
                "双侧对比",
                "共享历史和反馈闭环",
            ],
        },
        {
            "id": "feedback_analyzer",
            "name": "用户反馈分析",
            "description": "结合 Bugreport 和用户描述判断是否存在功耗问题，并通过反馈迭代分析策略。",
            "route": "/?mode=feedback",
            "backend": "fastapi",
            "kind": "analysis",
            "status": _skill_status(
                ROOT / "frontend" / "index.html",
                ROOT / "backend" / "analyzer" / "feedback.py",
                ROOT / "backend" / "history_store.py",
            ),
            "capabilities": [
                "用户描述分类",
                "Bugreport 证据链",
                "待机、息屏后台活动、亮屏、充电和发热场景",
                "保守结论和数据质量门禁",
                "证据确认/拒绝反馈",
                "按场景迭代规则权重",
            ],
        },
    ]


def get_skill(skill_id: str) -> dict | None:
    return next((skill for skill in get_skill_registry() if skill["id"] == skill_id), None)
