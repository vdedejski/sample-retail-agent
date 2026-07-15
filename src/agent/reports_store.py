"""Saved Reports library with per-user ownership.

Two interchangeable backends behind one interface, selected by
`config.REPORTS_BACKEND`:
  - "json"     (default): local file, in-process lock + atomic temp-replace.
  - "dynamodb": DynamoDB (dynamodb-local locally, DynamoDB in prod) — see reports_dynamo.py.
The graph never knows which is active; only the storage seam changes.

JSON backend concurrency: an in-process lock covers server threadpool races,
and writes go through a temp file + atomic replace so readers never see a
partial file. Cross-process writes are last-writer-wins — acceptable for the
local prototype; the DynamoDB backend is the production answer.
"""
import json
import threading
import uuid
from datetime import date, datetime

from src.agent import config

_STORE_FILE = config.DATA_DIR / "saved_reports.json"
_LOCK = threading.Lock()


def _backend():
    if config.REPORTS_BACKEND == "dynamodb":
        from src.agent import reports_dynamo
        return reports_dynamo
    return None


def save_report(user: str, question: str, report: str) -> dict:
    backend = _backend()
    return backend.save_report(user, question, report) if backend \
        else _json_save_report(user, question, report)


def find_reports(user: str, mention: str | None = None, today_only: bool = False) -> list[dict]:
    backend = _backend()
    return backend.find_reports(user, mention, today_only) if backend \
        else _json_find_reports(user, mention, today_only)


def delete_reports(user: str, ids: list[str]) -> int:
    backend = _backend()
    return backend.delete_reports(user, ids) if backend \
        else _json_delete_reports(user, ids)


def _load() -> list[dict]:
    if _STORE_FILE.exists():
        return json.loads(_STORE_FILE.read_text())["reports"]
    return []


def _dump(reports: list[dict]) -> None:
    _STORE_FILE.parent.mkdir(exist_ok=True)
    tmp = _STORE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"reports": reports}, indent=2))
    tmp.replace(_STORE_FILE)


def _json_save_report(user: str, question: str, report: str) -> dict:
    entry = {
        "id": f"r-{uuid.uuid4().hex[:8]}",
        "user": user,
        "title": question[:80],
        "question": question,
        "report": report,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    with _LOCK:
        reports = _load()
        reports.append(entry)
        _dump(reports)
    return entry


def _json_find_reports(user: str, mention: str | None = None, today_only: bool = False) -> list[dict]:
    """Match the user's OWN reports by keyword mention and/or creation date."""
    matches = [r for r in _load() if r["user"] == user]
    if mention:
        needle = mention.lower()
        matches = [
            r for r in matches
            if needle in r["title"].lower()
            or needle in r["question"].lower()
            or needle in r["report"].lower()
        ]
    if today_only:
        today = date.today().isoformat()
        matches = [r for r in matches if r["created_at"].startswith(today)]
    return matches


def _json_delete_reports(user: str, ids: list[str]) -> int:
    """Delete by id, restricted to the user's own reports. Returns count deleted."""
    with _LOCK:
        reports = _load()
        keep = [r for r in reports if not (r["id"] in ids and r["user"] == user)]
        _dump(keep)
        return len(reports) - len(keep)
