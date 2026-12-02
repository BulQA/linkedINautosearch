import threading
import time


class LiveSessionManager:
    """
    Управляет жизненным циклом live-сессий поиска вакансий.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.sessions = {}

    def start(self, tg_id):
        """
        Создаёт новую live-сессию поиска вакансий.
        Если старая существует — перезаписывает её.
        """
        with self._lock:
            self.sessions[tg_id] = {
                "jobs": [],
                "finished": False,
                "started_at": time.time(),
                "updated_at": time.time(),
            }

    def append(self, tg_id, jobs):
        """
        Добавляет пачку найденных вакансий.
        """
        if not jobs:
            return

        with self._lock:
            session = self.sessions.get(tg_id)

            if session is None:
                return

            session["jobs"].extend(jobs)
            session["updated_at"] = time.time()

    def get_jobs(self, tg_id):
        """
        Возвращает копию списка вакансий.
        """
        with self._lock:
            session = self.sessions.get(tg_id)

            if session is None:
                return []

            return list(session["jobs"])

    def get_jobs_count(self, tg_id):
        """
        Возвращает количество найденных вакансий.
        """
        with self._lock:
            session = self.sessions.get(tg_id)

            if session is None:
                return 0

            return len(session["jobs"])

    def get_session(self, tg_id):
        """
        Возвращает копию всей live-сессии.
        """
        with self._lock:
            session = self.sessions.get(tg_id)

            if session is None:
                return None

            return {
                "jobs": list(session["jobs"]),
                "finished": session["finished"],
                "started_at": session["started_at"],
                "updated_at": session["updated_at"],
            }

    def finish(self, tg_id):
        """
        Помечает поиск завершённым.
        """
        with self._lock:
            session = self.sessions.get(tg_id)

            if session is None:
                return

            session["finished"] = True
            session["updated_at"] = time.time()

    def is_finished(self, tg_id):
        """
        Проверяет, завершён ли поиск.
        """
        with self._lock:
            session = self.sessions.get(tg_id)

            if session is None:
                return False

            return session["finished"]

    def has_session(self, tg_id):
        """
        Проверяет существование live-сессии.
        """
        with self._lock:
            return tg_id in self.sessions

    def clear(self, tg_id):
        """
        Полностью удаляет live-сессию пользователя.
        """
        with self._lock:
            self.sessions.pop(tg_id, None)


live_session_manager = LiveSessionManager()
