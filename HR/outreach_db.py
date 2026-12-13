"""Журнал рассылки: кому уже писали и сколько отправлено за последние 24 часа."""

import time

from tinydb import Query

from core.db import db, db_lock
from HR.outreach_models import Contact, normalize_profile_url

STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_EXISTING_CONVERSATION = "existing_conversation"
STATUS_CANDIDATE = "candidate"

outreach_table = db.table("outreach_log")
LogQuery = Query()


def was_contacted(tg_id: int, profile_url: str) -> bool:
    with db_lock:
        return outreach_table.contains(
            (LogQuery.tg_id == tg_id)
            & (LogQuery.profile_url == normalize_profile_url(profile_url))
            & (
                (LogQuery.status == STATUS_EXISTING_CONVERSATION)
                | ((LogQuery.status == STATUS_SENT) & (LogQuery.verified == True))
            )
        )


def get_cached_candidates(tg_id: int) -> list[Contact]:
    """Последнее состояние каждого контакта: вернёт только ожидающих отправки кандидатов."""
    with db_lock:
        records = outreach_table.search(LogQuery.tg_id == tg_id)

    latest_by_url = {}
    for record in records:
        latest_by_url[record["profile_url"]] = record

    return [
        Contact(
            full_name=record.get("full_name", ""),
            profile_url=record["profile_url"],
            headline=record.get("headline", ""),
            location=record.get("location", ""),
        )
        for record in latest_by_url.values()
        if record.get("status") == STATUS_CANDIDATE
    ]


def record_outreach(
    tg_id: int, contact: Contact, status: str, *, verified: bool = False
) -> None:
    with db_lock:
        record = {
            "tg_id": tg_id,
            "profile_url": normalize_profile_url(contact.profile_url),
            "full_name": contact.full_name,
            "headline": contact.headline,
            "location": contact.location,
            "status": status,
            "timestamp": time.time(),
        }
        if verified:
            record["verified"] = True
        outreach_table.insert(record)


def count_sent_since(tg_id: int, since_timestamp: float) -> int:
    with db_lock:
        return len(outreach_table.search(
            (LogQuery.tg_id == tg_id)
            & (LogQuery.status == STATUS_SENT)
            & (LogQuery.verified == True)
            & (LogQuery.timestamp >= since_timestamp)
        ))
