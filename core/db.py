# ======================== db.py (PATCHED FULL + THREAD SAFE) ========================

import json
import time
import os
import threading

from tinydb import TinyDB, Query
from cryptography.fernet import Fernet
from core.config import PASSWORD_KEY

DB_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "database.json")

# ======================== THREAD LOCK ========================

db_lock = threading.RLock()


# ======================== FAIL-SAFE ДО ЗАГРУЗКИ TinyDB ========================

def ensure_db_integrity():
    """
    TinyDB ожидает объект вида:
    {
        "_default": {},
        "users": {},
        "vacancies": {}
    }

    Если файл пустой, отсутствует или повреждён — пересоздаём.
    """

    if not os.path.exists(DB_FILE):
        print("⚠️ БД отсутствует — создаю новую.")

        with open(DB_FILE, "w", encoding="utf-8") as f:
            f.write(
                '{"_default": {}, "users": {}, "vacancies": {}}'
            )

        return

    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            raw = f.read().strip()

        if not raw:
            raise ValueError("empty file")

        data = json.loads(raw)

        if not isinstance(data, dict):
            raise ValueError("not dict")

        for key in ("_default", "users", "vacancies"):
            if key not in data or not isinstance(data[key], dict):
                raise ValueError("invalid structure")

    except Exception:
        print("⚠️ Поврежденная БД — пересоздаю database.json")

        with open(DB_FILE, "w", encoding="utf-8") as f:
            f.write(
                '{"_default": {}, "users": {}, "vacancies": {}}'
            )


ensure_db_integrity()

# ======================== TinyDB ========================

db = TinyDB(DB_FILE)

users_table = db.table("users")
fresh_vacancies_table = db.table("fresh_vacancies")
archive_vacancies_table = db.table("archive_vacancies")

UserQuery = Query()

# ======================== Шифровка ========================

fernet = Fernet(PASSWORD_KEY)


def encrypt(data: str) -> str:
    if data is None:
        data = "null"

    if not isinstance(data, str):
        data = json.dumps(data)

    return fernet.encrypt(
        data.encode("utf-8")
    ).decode("utf-8")


def decrypt(token: str):
    if not token:
        return None

    try:
        return fernet.decrypt(
            token.encode("utf-8")
        ).decode("utf-8")

    except Exception:
        return None


# ======================== Пользователи ========================


def get_user(tg_id: int):
    with db_lock:
        return users_table.get(
            UserQuery.tg_id == tg_id
        )


def create_user(tg_id: int):
    with db_lock:
        if not get_user(tg_id):
            users_table.insert({
                "tg_id": tg_id,
                "sites": [],
                "sent_links": []
            })


def init_user(tg_id: int):
    """
    НЕ ТРОГАЕМ cookies если они уже валидны!
    НЕ ПЕРЕЗАТИРАЕМ данные авторизации!
    Только добавляем недостающие поля.
    """

    with db_lock:

        user = get_user(tg_id)

        if not user:
            create_user(tg_id)
            return

        updated = False

        if "sent_links" not in user:
            user["sent_links"] = []
            updated = True

        if "sites" not in user or not isinstance(user["sites"], list):
            user["sites"] = []
            updated = True

        for site in user["sites"]:

            if "settings" not in site:
                site["settings"] = {
                    "experience": None,
                    "salary_min": None,
                    "posted_since": None
                }
                updated = True

            if "cookies" not in site:

                site["cookies"] = encrypt("[]")
                updated = True

            else:

                dec = decrypt(site["cookies"])

                try:
                    parsed = json.loads(dec)

                    if not isinstance(parsed, list):
                        site["cookies"] = encrypt("[]")
                        updated = True

                except Exception:

                    site["cookies"] = encrypt("[]")
                    updated = True

            if "auto_search" not in site:
                site["auto_search"] = False
                updated = True

            if "last_search_ts" not in site:
                site["last_search_ts"] = 0
                updated = True

            if "is_linked" not in site:
                site["is_linked"] = False
                updated = True

        if updated:
            users_table.update(
                user,
                UserQuery.tg_id == tg_id
            )


# ======================== SENT LINKS (TTL) ========================


VACANCY_TTL = 14 * 24 * 3600
FRESH_VACANCY_TTL = 12 * 3600  # 12 часов
ARCHIVE_VACANCY_TTL = 24 * 3600  # 24 часа


def get_sent_links(tg_id: int):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return []

        now = time.time()

        fresh = [
            e
            for e in user.get("sent_links", [])
            if now - e.get("time", 0) < VACANCY_TTL
        ]

        if len(fresh) != len(user.get("sent_links", [])):
            users_table.update(
                {
                    "sent_links": fresh
                },
                UserQuery.tg_id == tg_id
            )

        return fresh


def add_sent_links(tg_id: int, links: list):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return

        now = time.time()

        fresh = get_sent_links(tg_id)

        existing = {
            e["link"]: e["time"]
            for e in fresh
        }

        for link in links:

            if link:
                existing[link] = now

        users_table.update(
            {
                "sent_links": [
                    {
                        "link": k,
                        "time": v
                    }
                    for k, v in existing.items()
                ]
            },
            UserQuery.tg_id == tg_id
        )


# ======================== Сайты ========================


def add_site(
        tg_id: int,
        site_name: str,
        login: str,
        password: str
):
    """
    НЕ ПЕРЕТИРАЕМ cookies и is_linked
    при повторном вызове.
    """

    with db_lock:

        user = get_user(tg_id)

        if not user:
            create_user(tg_id)
            user = get_user(tg_id)

        for site in user["sites"]:

            if site["site"] == site_name:
                site["login"] = encrypt(login)
                site["password"] = encrypt(password)

                users_table.update(
                    {
                        "sites": user["sites"]
                    },
                    UserQuery.tg_id == tg_id
                )

                return

        user["sites"].append({

            "site": site_name,

            "login": encrypt(login),

            "password": encrypt(password),

            "is_linked": False,

            "settings": {
                "experience": None,
                "salary_min": None,
                "posted_since": None
            },

            "cookies": encrypt("[]"),

            "auto_search": False,

            "last_search_ts": 0
        })

        users_table.update(
            {
                "sites": user["sites"]
            },
            UserQuery.tg_id == tg_id
        )


# ======================== Настройки сайтов ========================


def update_settings(
        tg_id: int,
        site_name: str,
        settings: dict
):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return

        for site in user["sites"]:

            if site["site"] == site_name:
                site["settings"] = settings

                users_table.update(
                    {
                        "sites": user["sites"]
                    },
                    UserQuery.tg_id == tg_id
                )

                return


def update_cookies(
        tg_id: int,
        site_name: str,
        cookies: list
):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return

        # cookies Selenium -> чистим перед сохранением

        cleaned = []

        for cookie in cookies or []:
            cookie = dict(cookie)

            cookie.pop("sameSite", None)
            cookie.pop("secure", None)
            cookie.pop("httpOnly", None)

            cleaned.append(cookie)

        for site in user["sites"]:

            if site["site"] == site_name:
                site["cookies"] = encrypt(
                    json.dumps(cleaned)
                )

                users_table.update(
                    {
                        "sites": user["sites"]
                    },
                    UserQuery.tg_id == tg_id
                )

                return


def set_linked(
        tg_id: int,
        site_name: str,
        status: bool
):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return

        for site in user["sites"]:

            if site["site"] == site_name:
                site["is_linked"] = bool(status)

                users_table.update(
                    {
                        "sites": user["sites"]
                    },
                    UserQuery.tg_id == tg_id
                )

                return


def get_site(
        tg_id: int,
        site_name: str
):
    """
    Возвращаем реконструированный объект сайта.
    """

    with db_lock:

        user = get_user(tg_id)

        if not user:
            return None

        for site in user["sites"]:

            if site["site"] == site_name:

                cookies = []

                try:

                    dec = decrypt(
                        site["cookies"]
                    )

                    parsed = json.loads(dec)

                    if isinstance(parsed, list):
                        cookies = parsed


                except Exception:

                    cookies = []

                return {

                    "site": site_name,

                    "login": decrypt(
                        site["login"]
                    ),

                    "password": decrypt(
                        site["password"]
                    ),

                    "is_linked": site.get(
                        "is_linked",
                        False
                    ),

                    "settings": site.get(
                        "settings",
                        {}
                    ),

                    "cookies": cookies,

                    "auto_search": site.get(
                        "auto_search",
                        False
                    ),

                    "last_search_ts": site.get(
                        "last_search_ts",
                        0
                    )
                }

        return None


def clear_site_data(
        tg_id: int,
        site_name: str
):
    with db_lock:
        user = get_user(tg_id)

        if not user:
            return

        new_sites = [
            s
            for s in user["sites"]
            if s["site"] != site_name
        ]

        users_table.update(
            {
                "sites": new_sites
            },
            UserQuery.tg_id == tg_id
        )


# ======================== Автопоиск ========================


def set_auto_search(
        tg_id: int,
        site_name: str,
        enabled: bool
):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return

        for site in user["sites"]:

            if site["site"] == site_name:

                site["auto_search"] = bool(enabled)

                if enabled and "last_search_ts" not in site:
                    site["last_search_ts"] = 0

                users_table.update(
                    {
                        "sites": user["sites"]
                    },
                    UserQuery.tg_id == tg_id
                )

                return


def update_last_search_ts(
        tg_id: int,
        site_name: str,
        ts: float
):
    with db_lock:

        user = get_user(tg_id)

        if not user:
            return

        for site in user["sites"]:

            if site["site"] == site_name:
                site["last_search_ts"] = float(ts)

                users_table.update(
                    {
                        "sites": user["sites"]
                    },
                    UserQuery.tg_id == tg_id
                )

                return


def get_users_with_auto_search(
        site_name: str
):
    with db_lock:

        result = []

        for user in users_table.all():

            for site in user.get("sites", []):

                if (
                        site.get("site") == site_name
                        and site.get("auto_search")
                ):
                    result.append(
                        user["tg_id"]
                    )

                    break

        return result


# ======================== Вакансии ========================


def reset_user_session(
        tg_id: int
):
    with db_lock:
        users_table.update(
            {
                "sent_links": []
            },
            UserQuery.tg_id == tg_id
        )

        move_fresh_to_archive()
        cleanup_archive()


def _vacancy_key(job: dict):
    """
    Ключ дедупликации по позиции: (title, company) СТРОГО в том виде,
    в каком они пришли из первоисточника (LinkedIn) — без изменения
    регистра, пробелов и т.п. Совпадение засчитывается только при
    буквальном (posymbol) равенстве обеих строк.

    Если title или company отсутствуют — ключ не строим: сравнивать
    по неполным данным нельзя (иначе всё будет считаться "дубликатом").
    """
    title = job.get("title")
    company = job.get("company")

    if not title or not company:
        return None

    return (title, company)


def _build_dedup_index(*tables) -> dict:
    """
    Строит индекс уже сохранённых вакансий ОДИН РАЗ за вызов
    save_fresh_vacancies, вместо того чтобы гонять table.all()
    заново на каждую входящую вакансию (было O(n * m), стало O(n + m)).
    """
    job_ids = set()
    links = set()
    title_company_pairs = set()

    for table in tables:
        for record in table.all():

            job_id = record.get("job_id")
            if job_id:
                job_ids.add(job_id)

            link = record.get("link")
            if link:
                links.add(link)

            key = _vacancy_key(record)
            if key:
                title_company_pairs.add(key)

    return {
        "job_ids": job_ids,
        "links": links,
        "title_company_pairs": title_company_pairs,
    }


def _is_duplicate(job: dict, index: dict) -> bool:
    """
    Вакансия считается дубликатом, если:
      - совпал job_id, ИЛИ
      - совпал link, ИЛИ
      - ОДНОВРЕМЕННО совпали title И company буквально,
        как они пришли из первоисточника (без изменений с нашей стороны).

    Третье правило нужно потому, что LinkedIn может перевыпустить
    ту же вакансию с новым job_id/трекинг-ссылкой — по старым
    правилам она проходила бы как "новая".
    """
    job_id = job.get("job_id")
    if job_id and job_id in index["job_ids"]:
        return True

    link = job.get("link")
    if link and link in index["links"]:
        return True

    key = _vacancy_key(job)
    if key and key in index["title_company_pairs"]:
        return True

    return False


def vacancy_exists(table, job: dict) -> bool:
    """
    Проверка существования вакансии в конкретной таблице:
    по job_id, по link, либо по совпадению (title, company).
    Используется точечно (не в горячем пути парсинга,
    где применяется пакетный индекс _build_dedup_index).
    """
    index = _build_dedup_index(table)
    return _is_duplicate(job, index)


def fresh_vacancy_exists(job: dict):
    with db_lock:
        return vacancy_exists(
            fresh_vacancies_table,
            job
        )


def archive_vacancy_exists(job: dict):
    with db_lock:
        return vacancy_exists(
            archive_vacancies_table,
            job
        )


def save_fresh_vacancies(jobs: list):
    with db_lock:

        if not jobs:
            return []

        now = time.time()

        saved = []

        # Индекс уже сохранённых вакансий строится ТОЛЬКО по Fresh.
        # Archive больше не участвует в проверке дублей: вакансия,
        # которая когда-то "протухла" и ушла в архив, должна снова
        # считаться новой, если появилась повторно (LinkedIn мог
        # переопубликовать её через много дней/недель — сверяться
        # с архивом в этом случае только мешает). Строим индекс один
        # раз на весь батч, а не на каждую вакансию.
        index = _build_dedup_index(
            fresh_vacancies_table,
        )

        for job in jobs:

            print(
                f"[CHECK] "
                f"{job.get('title')} | "
                f"{job.get('company')} | "
                f"{job.get('link')}"
            )

            job_id = job.get("job_id")
            link = job.get("link")

            # Дубликат — либо уже есть в БД (Fresh/Archive), либо уже
            # встретился раньше в этом же батче парсинга (индекс общий
            # и пополняется ниже по ходу обработки batch'а).
            if _is_duplicate(job, index):
                print(
                    f"[DUPLICATE] "
                    f"{job.get('title')} | "
                    f"{job.get('company')}"
                )
                continue

            record = {
                "job_id": job_id,
                "title": job.get("title"),
                "company": job.get("company"),
                "location": job.get("location"),
                "posted": job.get("posted"),
                "link": link,
                "created_at": now,
            }

            fresh_vacancies_table.insert(record)

            print(
                f"[INSERT] "
                f"{record.get('title')} | "
                f"{record.get('company')}"
            )

            saved.append(record)

            # Дополняем индекс новой записью, чтобы следующие вакансии
            # из этого же батча тоже сверялись с уже сохранённой.
            if job_id:
                index["job_ids"].add(job_id)

            if link:
                index["links"].add(link)

            key = _vacancy_key(record)
            if key:
                index["title_company_pairs"].add(key)

        return saved

def get_fresh_vacancies():
    with db_lock:
        return fresh_vacancies_table.all()

def get_archive_vacancies():
    with db_lock:
        return archive_vacancies_table.all()

def move_fresh_to_archive():
    with db_lock:

        now = time.time()

        moved = []

        for job in fresh_vacancies_table.all():

            created_at = job.get("created_at", now)

            if now - created_at < FRESH_VACANCY_TTL:
                continue

            if not archive_vacancy_exists(job):

                archived = dict(job)
                archived["archived_at"] = now

                archive_vacancies_table.insert(
                    archived
                )

            fresh_vacancies_table.remove(
                doc_ids=[job.doc_id]
            )

            moved.append(job)

        return moved

def cleanup_archive():
    with db_lock:

        now = time.time()

        for job in archive_vacancies_table.all():

            archived_at = job.get("archived_at", now)

            if now - archived_at >= ARCHIVE_VACANCY_TTL:

                archive_vacancies_table.remove(
                    doc_ids=[job.doc_id]
                )

def get_fresh_vacancies_count():
    """
    Возвращает актуальное кол-во "свежих" вакансий.

    Перед подсчётом переносим просроченные записи в Archive,
    чтобы число всегда совпадало с тем, что вернёт get_fresh_vacancies()
    (и, соответственно, с тем, что увидит пользователь по клику на кнопку).
    """
    with db_lock:
        move_fresh_to_archive()
        return len(fresh_vacancies_table)
