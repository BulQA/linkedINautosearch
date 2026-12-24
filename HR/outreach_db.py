"""Журнал рассылки: кому уже писали и сколько отправлено за последние 24 часа."""

import time
from collections import Counter

from tinydb import Query

from core.db import db, db_lock
from HR.outreach_models import Contact, normalize_profile_url

STATUS_SENT = "sent"
# В старом журнале ошибки проверки и отправки записывались одинаково.
STATUS_FAILED = "failed"
STATUS_SEND_FAILED = "send_failed"
STATUS_EXISTING_CONVERSATION = "existing_conversation"
STATUS_CANDIDATE = "candidate"

RETRY_STATUSES = {STATUS_FAILED, STATUS_SEND_FAILED}
QUEUE_STATUSES = {STATUS_CANDIDATE, *RETRY_STATUSES}

outreach_table = db.table("outreach_log")
LogQuery = Query()


def _confirmed_send(record: dict) -> bool:
    return record["status"] == STATUS_SENT and record.get("verified") is True


def _record_priority(record: dict) -> tuple[int, float]:
    """Отправка и переписка исключают повторный контакт даже при более поздней ошибке."""
    timestamp = record.get("timestamp", 0)
    if _confirmed_send(record):
        return 2, timestamp
    if record["status"] == STATUS_EXISTING_CONVERSATION:
        return 1, timestamp
    return 0, timestamp


def _records_by_profile(tg_id: int) -> dict[str, dict]:
    with db_lock:
        records = outreach_table.search(LogQuery.tg_id == tg_id)

    by_url = {}
    for record in records:
        url = normalize_profile_url(record["profile_url"])
        if not url:
            continue
        previous = by_url.get(url)
        if previous is None or _record_priority(record) >= _record_priority(previous):
            by_url[url] = record
    return by_url


def get_profile_counts(tg_id: int) -> Counter[str]:
    """Ошибки сохраняют свой тип и одновременно занимают одно место в очереди."""
    counts = Counter()
    for record in _records_by_profile(tg_id).values():
        status = record["status"]
        if status != STATUS_SENT or _confirmed_send(record):
            counts[status] += 1
        if status in RETRY_STATUSES:
            counts[STATUS_CANDIDATE] += 1
        if status == STATUS_CANDIDATE and record.get("previous_check_failed"):
            counts[STATUS_FAILED] += 1
    return counts


def get_contacted_statuses(tg_id: int) -> dict[str, str]:
    return {
        url: record["status"]
        for url, record in _records_by_profile(tg_id).items()
        if _confirmed_send(record) or record["status"] == STATUS_EXISTING_CONVERSATION
    }


def was_contacted(tg_id: int, profile_url: str) -> bool:
    return normalize_profile_url(profile_url) in get_contacted_statuses(tg_id)


def _contact(url: str, record: dict) -> Contact:
    return Contact(
        full_name=record.get("full_name", ""),
        profile_url=url,
        headline=record.get("headline", ""),
        location=record.get("location", ""),
    )


def get_cached_candidates(tg_id: int) -> list[Contact]:
    """Сначала необработанные HR, затем повторы от самой давней ошибки к последней."""
    queued = [
        (url, record)
        for url, record in _records_by_profile(tg_id).items()
        if record["status"] in QUEUE_STATUSES
    ]
    queued.sort(key=lambda item: (item[1]["status"] in RETRY_STATUSES, item[1].get("timestamp", 0)))
    return [_contact(url, record) for url, record in queued]


def get_network_sources(tg_id: int) -> tuple[list[Contact], list[Contact]]:
    """Для просмотра сети подходят и HR, с которыми уже закончили работу в рассылке."""
    queued, processed = [], []
    for url, record in _records_by_profile(tg_id).items():
        group = queued if record["status"] in QUEUE_STATUSES else processed
        group.append(_contact(url, record))
    return queued, processed


def _outreach_record(tg_id: int, contact: Contact, status: str) -> dict:
    return {
        "tg_id": tg_id,
        "profile_url": normalize_profile_url(contact.profile_url),
        "full_name": contact.full_name,
        "headline": contact.headline,
        "location": contact.location,
        "status": status,
        "timestamp": time.time(),
    }


def save_candidates(tg_id: int, contacts: list[Contact]) -> None:
    """Сохраняем очередь одной операцией. История проверяется при отправке."""
    with db_lock:
        previous = _records_by_profile(tg_id)
        records = []
        for contact in contacts:
            record = _outreach_record(tg_id, contact, STATUS_CANDIDATE)
            last = previous.get(record["profile_url"], {})
            if last.get("status") == STATUS_FAILED:
                record["previous_check_failed"] = True
            records.append(record)
        if records:
            outreach_table.insert_multiple(records)


def record_outreach(
    tg_id: int, contact: Contact, status: str, *, verified: bool = False
) -> None:
    with db_lock:
        record = _outreach_record(tg_id, contact, status)
        if verified:
            record["verified"] = True
        outreach_table.insert(record)


def count_sent_since(tg_id: int, since_timestamp: float, *, until: float | None = None) -> int:
    """Каждое подтверждение занимает место в интервале (начало, конец]."""
    if until is None:
        until = time.time()
    with db_lock:
        records = outreach_table.search(LogQuery.tg_id == tg_id)
    return sum(
        1 for record in records
        if _confirmed_send(record) and since_timestamp < record.get("timestamp", 0) <= until
    )
