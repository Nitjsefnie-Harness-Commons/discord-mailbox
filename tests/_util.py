"""Shared helpers for the bundle's source-only test suites.

Not a suite itself -- pytest's test-file patterns do not match its name.

Stdlib only at import, so scripts/ci/perf_workloads.py loads it without
pytest; skip() imports pytest when a test calls it. OS-agnostic (SETUP.md
edit discipline).
"""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
from unittest import mock

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
# This project IS the mailbox, so its "scripts" root resolves to its root.
SCRIPTS = str(_PROJECT_ROOT)
RENAMED = ("DISCORD_TOKEN", "DISCORD_MB_USAGE_QUERY", "DISCORD_MB_BRIDGE_CHANNEL", "DISCORD_MB_DIRECTORY_CHANNEL",
           "DISCORD_MB_ATTACHMENTS_CHANNEL", "DISCORD_MB_BROADCAST_ROLE", "DISCORD_MB_META_CATEGORY")
AMBIENT = (*RENAMED, *("DISCORD_MAILBOX_" + name for name in RENAMED), "DISCORD_MAILBOX_LOCK_ROOT", "DISCORD_MB_TEST_LOCK_ROOT",
           "DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS", "DISCORD_MAILBOX_CREDS_TRUSTED_USER_IDS")
for _name in AMBIENT:    # a test sets one name, never meets the other (the portable lane switch is left)
    os.environ.pop(_name, None)


def script(name):
    return str(_PROJECT_ROOT / name)


def load(path, name=None):
    """Import a script by path without running its __main__ block."""
    name = name or ("mod_" + os.path.splitext(os.path.basename(path))[0]
                    .replace("-", "_"))
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_cli(call, answer):
    """Run `call()` with the connector's meta channel answering `answer` -> (exit code or None, stdout, stderr, (identity, payload) pairs sent)."""
    from discord_mb_lib import core
    sent, out, err, code = [], io.StringIO(), io.StringIO(), None
    stand_in = mock.patch.object(core, "_meta_request", lambda identity, payload, timeout: sent.append((identity, payload)) or answer)
    with stand_in, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            call()
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue(), sent


def lock_root(module, root):
    """Hold `module`'s connector lock root at `root`: read once at import, no later environment change moves it."""
    return mock.patch.object(module._ConnectorOwnership, "_IDENTITY_LOCK_ROOT", Path(root))


POSIX_MODES = os.name != "nt"
"""False where st_mode carries no group/other bits worth asserting on.

Windows reports 0o666 for a file opened with 0o600, so a mode assertion there
is testing the C runtime, not this package. The code knows: _posix_mode_exposed
returns False on nt and confidentiality comes from the ACL work instead."""


def skip(reason):
    """End the running test as skipped, with a reason the log will show."""
    import pytest
    pytest.skip(reason)
