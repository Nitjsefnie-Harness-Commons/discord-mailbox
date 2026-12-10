"""`_util.runner`'s rules as pytest fixtures."""
import os
import sys
from pathlib import Path

import pytest

import _util

sys._discord_mb_utf8 = True  # else core.py wraps pytest's capture and closes it once freed


@pytest.fixture(name="tmp")
def private_dir(tmp_path):
    return os.path.realpath(tmp_path)


@pytest.fixture(name="_tmp")
def unused_dir(tmp):
    return tmp


@pytest.fixture(name="runner_process", autouse=True)
def runner_state(monkeypatch):
    monkeypatch.chdir(_util.SCRIPTS)
    for name in _util.AMBIENT:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def private_lock_root(runner_process, tmp, monkeypatch):
    monkeypatch.setenv("DISCORD_MAILBOX_LOCK_ROOT", str(Path(tmp) / ".connector-lock-root"))
    yield
    if storage := sys.modules.get("discord_mb_lib.storage"):  # a discord_mb load left it that root
        storage._ConnectorOwnership._IDENTITY_LOCK_ROOT = Path(storage._DEFAULT_CONNECTOR_LOCK_ROOT)


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem):
    try:
        return (yield)
    except _util.Skipped as exc:
        raise pytest.skip.Exception(str(exc), _use_item_location=True) from exc
