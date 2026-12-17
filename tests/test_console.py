import runpy
import sys
from unittest.mock import Mock

from core.console import log


def test_direct_script_uses_filename_at_startup(tmp_path, capsys):
    script = tmp_path / "bot.py"
    script.write_text('from core.console import log\nlog("start")', encoding="utf-8")
    runpy.run_path(str(script), run_name="__main__")
    assert capsys.readouterr().out == "[bot][запуск] start\n"


def test_method_and_nested_function_include_their_owner(capsys):
    class Worker:
        def scan(self):
            def report():
                log("done")

            log("started")
            report()

    Worker().scan()
    owner = f"[{__name__}][test_method_and_nested_function_include_their_owner.Worker.scan"
    assert capsys.readouterr().out.splitlines() == [f"{owner}] started", f"{owner}.report] done"]


def test_multiline_errors_keep_their_source_and_stream(capsys):
    log("Ошибка:", ValueError("сбой\n\nподробности"), file=sys.stderr)
    captured = capsys.readouterr()
    prefix = f"[{__name__}][test_multiline_errors_keep_their_source_and_stream]"
    assert captured.out == ""
    assert captured.err == f"{prefix} Ошибка: сбой\n\n{prefix} подробности\n"


def test_flush_is_forwarded():
    stream = Mock()
    log("starting", flush=True, file=stream)
    stream.flush.assert_called_once_with()
