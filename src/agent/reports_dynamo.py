"""DynamoDB-backed saved-reports store (same interface as the JSON store).

Table layout: partition key `user` (owner), sort key `id`. Ownership is
enforced by the key schema itself — a query for a user can only ever return
that user's items, and deletes are keyed on (user, id), so no cross-user
access is possible even if foreign ids are passed in.
"""
import uuid
from datetime import date, datetime

from boto3.dynamodb.conditions import Key

from src.agent import aws, config


def _table():
    return aws.resource("dynamodb").Table(config.DDB_REPORTS_TABLE)


def save_report(user: str, question: str, report: str) -> dict:
    entry = {
        "id": f"r-{uuid.uuid4().hex[:8]}",
        "user": user,
        "title": question[:80],
        "question": question,
        "report": report,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    _table().put_item(Item=entry)
    return entry


def find_reports(user: str, mention: str | None = None, today_only: bool = False) -> list[dict]:
    resp = _table().query(KeyConditionExpression=Key("user").eq(user))
    matches = sorted(resp.get("Items", []), key=lambda r: r["created_at"])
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


def delete_reports(user: str, ids: list[str]) -> int:
    table = _table()
    deleted = 0
    with table.batch_writer() as batch:
        for report_id in ids:
            # Key includes the owner, so a foreign id simply matches nothing.
            existing = table.get_item(Key={"user": user, "id": report_id}).get("Item")
            if existing:
                batch.delete_item(Key={"user": user, "id": report_id})
                deleted += 1
    return deleted
