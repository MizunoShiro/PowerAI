import uuid
from typing import Any

_jobs: dict[str, dict] = {}


def create_job() -> str:
    jid = str(uuid.uuid4())
    _jobs[jid] = {
        "status": "pending",
        "progress": 0.0,
        "phase": "",
        "result": None,
        "error": None,
    }
    return jid


def update_job(jid: str, **kwargs) -> None:
    if jid in _jobs:
        _jobs[jid].update(kwargs)


def get_job(jid: str) -> dict | None:
    return _jobs.get(jid)
