"""Необработанные карточки приглашений между запусками Telegram-сценария."""

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Iterable

from tinydb import Query

from core.console import log
from core.db import db, db_lock, decrypt, encrypt, get_site
from HR.invitations.cards import Member, profile_url
from HR.invitations.history import history
from HR.invitations.linkedin import network_id
from HR.outreach_models import Contact


CACHE_TTL = 7 * 24 * 3600
cache_table = db.table("hr_invitation_cache")


@dataclass(frozen=True)
class Candidate:
    member: Member
    page_url: str
    scope: str
    found_at: float = field(default_factory=time.time, compare=False, repr=False)


@dataclass
class SavedSearch:
    candidates: list[Candidate] = field(default_factory=list)
    networks: dict[str, Contact] = field(default_factory=dict)
    next_after: tuple[str, str] | None = None


def _login(tg_id):
    site = get_site(tg_id, "linkedin")
    return site.get("login") if site and site.get("is_linked") else None


class CandidateCache:
    """В базе хранится только зашифрованный список, без cookies и элементов Chrome."""

    def __init__(self, tg_id: int):
        self._tg_id = tg_id
        self._login = _login(tg_id)
        self._key = Query().tg_id == tg_id

    def load(self) -> SavedSearch:
        if not self._login:
            return SavedSearch()
        with db_lock:
            row = cache_table.get(self._key)
        if not row:
            return SavedSearch()
        try:
            data = json.loads(decrypt(row["payload"]))
            if data["login"] != self._login:
                return SavedSearch()
            saved = SavedSearch()
            now = time.time()
            for item in data["candidates"]:
                if not 0 <= now - item["found_at"] < CACHE_TTL:
                    continue
                scope = item["scope"]
                if not scope or network_id(item["page_url"]) != scope:
                    continue
                source = Contact(**data["networks"][scope])
                if not profile_url(source.profile_url):
                    continue
                raw = item["member"]
                member = Member(raw["member_id"], Contact(**raw["contact"]), raw["result_id"])
                if not member.member_id or (member.contact.profile_url and not profile_url(member.contact.profile_url)):
                    continue
                saved.networks[scope] = source
                saved.candidates.append(Candidate(member, item["page_url"], scope, item["found_at"]))
            if data["next_after"]:
                scope, url = data["next_after"]
                if scope in saved.networks and network_id(url) == scope:
                    saved.next_after = (scope, url)
            return saved
        except (KeyError, TypeError, ValueError, AttributeError):
            log("Не удалось прочитать кэш приглашений. Запускаю новый поиск.")
            return SavedSearch()

    def save(self, candidates: Iterable[Candidate], networks: dict[str, Contact], next_after) -> int:
        if not self._login:
            return 0
        with db_lock:
            if _login(self._tg_id) != self._login:
                return 0
            # При потере связи после клика в очереди ещё может быть текущий HR.
            attempted, _ = history(self._tg_id)
            pending = [
                c for c in candidates
                if c.member.member_id not in attempted and c.member.result_id not in attempted
            ]
            if not pending:
                if cache_table.contains(self._key):
                    cache_table.remove(self._key)
                return 0
            scopes = {c.scope for c in pending}
            payload = encrypt({
                "login": self._login,
                "candidates": [asdict(c) for c in pending],
                "networks": {scope: asdict(networks[scope]) for scope in scopes},
                "next_after": next_after,
            })
            cache_table.upsert({"tg_id": self._tg_id, "payload": payload}, self._key)
            return len(pending)
