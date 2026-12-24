"""Отдельный журнал приглашений. Он не влияет на последующую переписку."""

import time

from tinydb import Query

from core.db import db, db_lock
from HR.outreach_config import ROLLING_WINDOW_SECONDS


DAILY_INVITATION_LIMIT = 350
invitation_log = db.table("hr_invitations")


def history(tg_id: int) -> tuple[set[str], int]:
    with db_lock:
        records = invitation_log.search(Query().tg_id == tg_id)
    now = time.time()
    recent = sum(now - ROLLING_WINDOW_SECONDS < row["timestamp"] <= now for row in records)
    return {row["member_id"] for row in records}, max(0, DAILY_INVITATION_LIMIT - recent)


def reserve(tg_id: int, member_id: str) -> int | None:
    # Нажатие «Установить контакт» может сразу отправить запрос. При обрыве
    # связи после клика оставляем запись, чтобы не пригласить человека повторно.
    with db_lock:
        excluded, remaining = history(tg_id)
        if member_id in excluded or not remaining:
            return None
        return invitation_log.insert({
            "tg_id": tg_id,
            "member_id": member_id,
            "timestamp": time.time(),
            "status": "unconfirmed",
        })


def confirm(record_id: int) -> None:
    with db_lock:
        invitation_log.update({"status": "sent"}, doc_ids=[record_id])
