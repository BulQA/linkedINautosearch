"""Единый формат сообщений проекта без изменения вывода сторонних библиотек."""

import sys
from pathlib import Path
from threading import RLock


_output_lock = RLock()


def log(*values, file=None, flush=False):
    """Помечает каждую непустую строку именами вызывающего модуля и функции."""
    caller = sys._getframe(1)
    code = caller.f_code
    module = caller.f_globals["__name__"]
    if module == "__main__":
        spec = caller.f_globals.get("__spec__")
        module = spec.name if spec else Path(code.co_filename).stem
    function = getattr(code, "co_qualname", code.co_name).replace(".<locals>.", ".")
    if function == "<module>":
        function = "запуск"

    prefix = f"[{module}][{function}]"
    message = " ".join(map(str, values))
    lines = (f"{prefix} {line}" if line else "" for line in message.split("\n"))
    with _output_lock:
        print("\n".join(lines), file=file, flush=flush)
