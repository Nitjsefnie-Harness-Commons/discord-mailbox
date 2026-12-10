import os
import sys
from pathlib import Path

import pytest

import _util

sys._discord_mb_utf8 = True  # else core.py wraps pytest's capture and closes it once freed


@pytest.fixture(name="tmp")
def private_dir(tmp_path):
    return os.path.realpath(tmp_path)  # macOS /var is a symlink the connector resolves


@pytest.fixture(name="_tmp")
def unused_dir(tmp):
    return tmp


@pytest.fixture(name="clean_process", autouse=True)
def repo_root_without_ambient_settings(monkeypatch):
    monkeypatch.chdir(_util.SCRIPTS)
    for name in _util.AMBIENT:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def private_lock_root(clean_process, tmp, monkeypatch):
    monkeypatch.setenv("DISCORD_MAILBOX_LOCK_ROOT", str(Path(tmp) / ".connector-lock-root"))
    yield
    if storage := sys.modules.get("discord_mb_lib.storage"):  # a discord_mb load left it that root
        storage._ConnectorOwnership._IDENTITY_LOCK_ROOT = Path(storage._DEFAULT_CONNECTOR_LOCK_ROOT)
