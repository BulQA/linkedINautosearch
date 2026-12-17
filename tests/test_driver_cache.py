import subprocess
from unittest.mock import Mock

import pytest

from core import driver_cache


@pytest.fixture
def binary(monkeypatch, tmp_path):
    path = tmp_path / "driver.exe"
    path.touch()
    patcher = Mock(return_value=Mock(executable_path=path))
    monkeypatch.setattr(driver_cache.uc, "Patcher", patcher)
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value="ChromeDriver 159.0.0.0"))
    monkeypatch.setattr(subprocess, "run", Mock())
    return path


def test_matching_driver_does_not_need_a_download(binary):
    assert driver_cache.resolve_driver_path(159) == str(binary)
    subprocess.run.assert_not_called()


def test_outdated_driver_download_is_bounded(binary):
    subprocess.check_output.return_value = "ChromeDriver 158.0.0.0"
    subprocess.run.side_effect = subprocess.TimeoutExpired("test", driver_cache.DOWNLOAD_TIMEOUT)
    with pytest.raises(RuntimeError, match="Загрузка ChromeDriver"):
        driver_cache.resolve_driver_path(159)
    assert subprocess.run.call_args.kwargs["timeout"] == driver_cache.DOWNLOAD_TIMEOUT


def test_first_download_is_verified_and_reused(binary):
    binary.unlink()
    subprocess.run.side_effect = lambda *args, **kwargs: binary.touch()

    assert driver_cache.resolve_driver_path(159) == str(binary)
    assert driver_cache.resolve_driver_path(159) == str(binary)
    subprocess.run.assert_called_once()
    assert subprocess.run.call_args.args[0][-1] == "159"
    assert subprocess.check_output.call_count == 2


@pytest.mark.parametrize("unusable", [
    "ChromeDriver 1590.0.0.0",
    "unrecognized version",
    PermissionError("locked"),
    subprocess.TimeoutExpired("test", 3),
    subprocess.CalledProcessError(1, "test"),
])
def test_unusable_cached_binary_is_replaced_and_rechecked(binary, unusable):
    subprocess.check_output.side_effect = [unusable, "ChromeDriver 159.0.1.0"]
    assert driver_cache.resolve_driver_path(159) == str(binary)
    subprocess.run.assert_called_once()
    assert subprocess.check_output.call_count == 2


def test_failed_installer_preserves_error_and_releases_lock(binary):
    binary.unlink()
    error = subprocess.CalledProcessError(1, "installer")
    subprocess.run.side_effect = error
    with pytest.raises(RuntimeError, match="Не удалось загрузить") as failure:
        driver_cache.resolve_driver_path(159)
    assert failure.value.__cause__ is error
    assert not driver_cache._lock.locked()
    subprocess.check_output.assert_not_called()


def test_wrong_driver_after_update_is_rejected(binary):
    subprocess.check_output.return_value = "ChromeDriver 158.0.0.0"
    with pytest.raises(RuntimeError, match="не подходит"):
        driver_cache.resolve_driver_path(159)
    subprocess.run.assert_called_once()


def test_successful_installer_without_binary_is_rejected(binary):
    binary.unlink()
    with pytest.raises(RuntimeError, match="не подходит"):
        driver_cache.resolve_driver_path(159)
    subprocess.run.assert_called_once()
    subprocess.check_output.assert_not_called()
