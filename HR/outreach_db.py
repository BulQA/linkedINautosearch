"""Журнал рассылки: кому уже писали и сколько отправлено за последние 24 часа."""

import time

from tinydb import Query

from core.db import db, db_lock
from HR.outreach_models import Contact, normalize_profile_url

STATUS_SENT = "sent"
STATUS_FAILED = "failed"

outreach_table = db.table("outreach_log")
LogQuery = Query()


def was_contacted(tg_id: int, profile_url: str) -> bool:
    with db_lock:
        return outreach_table.contains(
            (LogQuery.tg_id == tg_id)
            & (LogQuery.profile_url == normalize_profile_url(profile_url))
            & (LogQuery.status == STATUS_SENT)
        )


def record_outreach(tg_id: int, contact: Contact, status: str) -> None:
    with db_lock:
        outreach_table.insert({
            "tg_id": tg_id,
            "profile_url": normalize_profile_url(contact.profile_url),
            "full_name": contact.full_name,
            "status": status,
            "timestamp": time.time(),
        })


def count_sent_since(tg_id: int, since_timestamp: float) -> int:
    with db_lock:
        return len(outreach_table.search(
            (LogQuery.tg_id == tg_id)
            & (LogQuery.status == STATUS_SENT)
            & (LogQuery.timestamp >= since_timestamp)
        ))
