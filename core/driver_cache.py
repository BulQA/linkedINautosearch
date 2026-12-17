"""Подготовка ChromeDriver до запуска браузера, с ограничением времени загрузки."""

import subprocess
import sys
import threading
from pathlib import Path

import undetected_chromedriver as uc


DOWNLOAD_TIMEOUT = 45
_lock = threading.Lock()


def _matches(path, major):
    if not path.is_file():
        return False
    try:
        version = subprocess.check_output(
            [str(path), "--version"], text=True, stderr=subprocess.DEVNULL, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return version.startswith(f"ChromeDriver {major}." if major else "ChromeDriver ")


def resolve_driver_path(major):
    # При прямом запуске загрузчика пакет core может быть вне пути импорта.
    from core.console import log

    # UC 3.5.5 при обычном старте удаляет бинарник и загружает его без таймаута.
    # Передаём явный путь, чтобы перезапуск не зависел от доступности сервера.
    with _lock:
        cache = uc.Patcher(version_main=major or 0, user_multi_procs=True)
        path = Path(cache.executable_path)
        if major and _matches(path, major):
            return str(path)

        log("Подбор и загрузка ChromeDriver...", flush=True)
        try:
            subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), str(major or 0)],
                check=True, timeout=DOWNLOAD_TIMEOUT,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                f"Загрузка ChromeDriver заняла больше {DOWNLOAD_TIMEOUT} с. Проверьте подключение к сети."
            ) from error
        except subprocess.CalledProcessError as error:
            raise RuntimeError("Не удалось загрузить ChromeDriver для установленного Chrome.") from error
        if not _matches(path, major):
            raise RuntimeError("Версия загруженного ChromeDriver не подходит для Chrome.")
        return str(path)


if __name__ == "__main__":
    # В дочернем процессе выполняется только загрузка. Окна Chrome он не создаёт.
    installer = uc.Patcher(version_main=int(sys.argv[1]))
    installer.auto()
    # Сохранить файл после завершения процесса для использования в uc.Chrome.
    installer.user_multi_procs = True
