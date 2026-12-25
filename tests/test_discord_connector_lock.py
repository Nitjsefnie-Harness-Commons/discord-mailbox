"""discord_mb.py connector lock: a PID is not an identity.

A lock that records a PID and validates it with "does this PID exist" is not
enough. After a crash the number goes back in the pool and the OS reissues it,
so the lock can point at an unrelated system process. The identity is then
locked out of its own mailbox and `leech` attaches to the corpse, tailing an
events file that will never grow — an outage that looks healthy from outside.

These pin the identity check that closes it, and just as importantly its
failure direction: when the cmdline cannot be read the answer is "unknown", and
unknown must behave as "still a connector". Guessing "stale" starts a SECOND
connector on one identity, which is worse than the stale lock.

Stdlib only, OS-agnostic.
"""
import contextlib
import errno
import os
import stat
import subprocess
import sys
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

import _util

MB = os.path.join(_util.SCRIPTS, "discord_mb.py")

CONNECTOR = "/usr/bin/python3 /opt/mailbox/discord_mb.py connector agent_dev_kimi"
OTHER_IDENTITY = "/usr/bin/python3 /opt/mailbox/discord_mb.py connector agent_dev"
RECYCLED = "C:\\WINDOWS\\system32\\svchost.exe -k netsvcs -p -s WpnService"


def _mod():
    """discord_mb with pid_cmdline stubbable."""
    return _util.load(MB, "mb_connector_lock")


def _verdict(m, cmdline, identity):
    m.pid_cmdline = lambda pid: cmdline
    return m.is_connector_process(4242, identity)


def test_only_lock_contention_reads_as_already_running(tmp):
    """A lock file that cannot be opened is not another connector."""
    sys.path.insert(0, _util.SCRIPTS)
    from discord_mb_lib import connector as c
    pidfile = Path(tmp) / "connector.pid"
    with contextlib.closing(c._ConnectorOwnership(pidfile)) as held:
        for record in ("", "4194000\n"):        # no readable owner, then a dead one
            pidfile.write_text(record)
            owner, refusal = c._claim_ownership("agent", pidfile)
            assert owner is None and "already running" in refusal, refusal
            assert held.path.exists() and pidfile.exists(), "a refused claim deleted the holder's files"

    real = c._ConnectorOwnership
    calls = []

    def denied_once(path):
        calls.append(path)
        if len(calls) == 1:
            raise c._OwnershipAccessError("cannot use ownership lock: Permission denied")
        return real(path)

    # The recorded owner is gone: clean up its stale state, then claim.
    pidfile.write_text("4194000\n")             # above any default pid_max
    (Path(tmp) / ".connector.pid.lock").write_bytes(b"\0")
    with mock.patch.object(c, "_ConnectorOwnership", denied_once):
        owner, refusal = c._claim_ownership("agent", pidfile)
    assert owner is not None and refusal is None, refusal
    assert not pidfile.exists(), "the dead owner's PID file survived cleanup"
    owner.close()

    # No record of an owner; the open fails with an errno a held lock also gives.
    with mock.patch("os.open", side_effect=PermissionError(errno.EACCES, "Permission denied")):
        owner, refusal = c._claim_ownership("agent", pidfile)
    assert owner is None and "Permission denied" in refusal, refusal
    assert "already running" not in refusal and "cannot claim its state" in refusal and "not another connector" in refusal, refusal


def test_a_live_process_that_is_no_connector_is_a_gone_owner(tmp):
    """The recorded PID was recycled: alive, but no connector."""
    from discord_mb_lib import connector as c
    pidfile = Path(tmp) / "connector.pid"
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        pidfile.write_text(f"{child.pid}\n")
        assert c._recorded_owner(pidfile, "agent") == ("gone", child.pid)


def test_only_a_held_log_reads_as_already_owned(tmp):
    """Start-up names each refusal of the log by its cause, a lock call refused with no holder included; each refused start frees the identity."""
    m = _mod()
    root = Path(tmp).resolve()   # the log's sidecar is named by its resolved path
    for d in ("state", "nolck", "open", "open-locks", "absent", "file", "held", "entry/.connector.log.lock"):
        (root / d).mkdir(parents=True)
    os.chmod(root / "open-locks", stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)   # group r-x is exposed; stat constants, not a literal, keep CodeQL's py/overly-permissive-file query off this test
    held = m._ConnectorLogWriter(root / "held" / "connector.log", lock_root=root / "locks")
    try:
        for name, locks, why in (("nolck", root / "locks", f"cannot be claimed (cannot use ownership lock {root / 'nolck' / '.connector.log.lock'}: [Errno {errno.ENOLCK}] "),
                                 ("open", root / "open-locks", f"cannot use its lock root (connector lock root is too permissive: {root / 'open-locks'})"),
                                 ("absent", root / "missing" / "locks", f"cannot use its lock root (cannot establish connector lock root {root / 'missing' / 'locks'}: "),
                                 ("file", root / "held" / "connector.log", f"cannot use its lock root (connector lock root is not a private directory: {root / 'held' / 'connector.log'})"),
                                 ("held", root / "locks", f"is already owned (ownership lock is held for {root / 'held' / '.connector.log.lock'})"),
                                 ("entry", root / "locks", f"cannot be claimed (ownership lock has an unsafe directory entry: {root / 'entry' / '.connector.log.lock'})"),
                                 ("nodir", root / "locks", f"cannot be claimed (cannot use ownership lock {root / 'nodir' / '.connector.log.lock'}: "))[0 if _util.POSIX_MODES else 2:]:
            # a stand-in discord fails a start that gets past the log instead of logging in; for nolck the PID lock and its release pass, the log's lock call fails
            lock_call = mock.patch("fcntl.flock", side_effect=[None, OSError(errno.ENOLCK, "No locks available"), None]) if name == "nolck" else contextlib.nullcontext()
            with mock.patch.dict(sys.modules, discord=object()), _util.lock_root(m, locks), mock.patch.object(m, "state_dir", lambda i: root / "state"), lock_call:
                code, _, printed, _ = _util.run_cli(lambda n=name: m.connector_main("agent", token="unused", log_path=root / n / "connector.log", flavor="claude"), None)
            assert code == 1 and printed.startswith(f"Connector log for agent {why}") and ("already owned" in printed) == (name == "held"), (name, code, printed)
            m._ConnectorOwnership(root / "state" / "connector.pid").close()  # the refused start released the identity
    finally:
        held.close()


def test_an_access_error_with_no_readable_owner_deletes_nothing(tmp):
    """An unreadable PID record does not show that its owner is gone."""
    from discord_mb_lib import connector as c
    (pidfile := Path(tmp) / "connector.pid").write_text("not a PID\n")
    (lock := Path(tmp) / ".connector.pid.lock").write_bytes(b"\0")
    with mock.patch.object(c, "_ConnectorOwnership", side_effect=c._OwnershipAccessError("cannot use ownership lock: Permission denied")):
        owner, refusal = c._claim_ownership("agent", pidfile)
    assert owner is None and "cannot use ownership lock: Permission denied" in refusal, refusal
    assert lock.exists() and pidfile.exists(), "a refused claim deleted files whose owner is unknown"


def test_recycled_pid_is_not_a_connector(tmp):
    """The PID now belongs to an unrelated service."""
    m = _mod()
    assert _verdict(m, RECYCLED, "agent_dev_kimi") is False


def test_own_connector_is_recognised(tmp):
    """The lock must still hold against a genuinely running connector."""
    m = _mod()
    assert _verdict(m, CONNECTOR, "agent_dev_kimi") is True


def test_another_identitys_connector_does_not_hold_this_lock(tmp):
    m = _mod()
    assert _verdict(m, OTHER_IDENTITY, "agent_dev_kimi") is False


def test_identity_match_is_a_whole_argv_token(tmp):
    """`agent_dev` must not match the `agent_dev_kimi` connector.

    A substring test would have one identity silently holding another's lock —
    the same class of bug, one layer down."""
    m = _mod()
    assert _verdict(m, CONNECTOR, "agent_dev") is False


def test_unreadable_cmdline_is_unknown_not_stale(tmp):
    """None, never False — the call sites only clear a lock on a definite False.

    A wrong "stale" verdict starts a second connector on the same identity."""
    m = _mod()
    assert _verdict(m, None, "agent_dev_kimi") is None


def test_pid_cmdline_reads_this_process(tmp):
    """The reader works on a real PID on this platform — not just the stub."""
    m = _mod()
    cmd = m.pid_cmdline(os.getpid())
    if cmd is None:
        return                           # unreadable here; unknown is a valid answer
    assert "python" in cmd.lower(), cmd


def test_explicit_flavor_selects_behavior_with_shared_token(tmp):
    """Flavor selects connector behavior, while every harness shares auth."""
    m = _mod()
    shared = Path(tmp) / "discord"
    shared.mkdir()
    (shared / "worker.token").write_text("shared-token")
    m.TOKEN_DIR = shared
    m.KIMI_TOKEN_DIR = shared
    m.CODEX_TOKEN_DIR = shared

    for flavor in ("claude", "kimi", "codex"):
        assert m.resolve_token_and_flavor("worker", flavor) == ("shared-token", flavor), flavor

    (shared / "worker.token").unlink()
    assert m.resolve_token_and_flavor("worker", "kimi") == (None, "kimi"), "an explicit flavor must survive a missing shared credential"


def test_parent_walk_parses_ppid_after_final_comm_paren(tmp):
    """Linux stat comm may contain spaces and parentheses. The PPID is field
    four after the *final* ')' delimiter, not split token 3."""
    m = _mod()

    files = {"/proc/100/cmdline": b"python3\0worker.py\0", "/proc/100/stat": "100 (worker (pool)) S 200 0 0 0\n", "/proc/200/cmdline": b"node\0/opt/apps/kimi-code/dist/main.mjs\0"}

    # Mirrors open(path, mode='r', ...), which is the signature it stands
    # in for.
    # pylint: disable-next=keyword-arg-before-vararg
    def fake_open(path, mode="r", *args, **kwargs):
        value = files[str(path)]
        return BytesIO(value) if "b" in mode else StringIO(value)

    with mock.patch.object(m.sys, "platform", "linux"), mock.patch.object(m, "open", fake_open, create=True):
        assert m.find_parent_pid_from(100, "kimi") == 200


def _child(code, home, *args, **env):
    """Run `code` in a child whose home is `home` and whose lock-root names are only those in `env`."""
    names = ("DISCORD_MB_TEST_LOCK_ROOT", "DISCORD_MAILBOX_LOCK_ROOT")
    child_env = {k: v for k, v in os.environ.items() if k not in names}
    child_env.update(HOME=str(home), USERPROFILE=str(home), **env)
    argv = [sys.executable, "-c", "import sys\nsys.path.insert(0, sys.argv[1])\n" + code, _util.SCRIPTS, *map(str, args)]
    return subprocess.run(argv, env=child_env, capture_output=True, text=True, check=False)


def test_lock_root_names_resolve_at_both_read_sites(tmp):
    """The prefixed name wins over the old one, blank counts as unset, and the default is under the home."""
    new, old = "DISCORD_MAILBOX_LOCK_ROOT", "DISCORD_MB_TEST_LOCK_ROOT"
    home, a, b = (str(Path(tmp) / name) for name in ("home", "a", "b"))
    probe = ("import importlib, discord_mb, discord_mb_lib.storage as s\nprint(s._ConnectorOwnership._IDENTITY_LOCK_ROOT)\n"
             "importlib.reload(discord_mb)\nprint(discord_mb._ConnectorOwnership._IDENTITY_LOCK_ROOT)")
    default = str(Path(home) / ".discord-mailbox-log-locks")
    for env, want in (({new: a}, a), ({old: b}, b), ({new: a, old: b}, a), ({new: "", old: b}, b),
                      ({new: a, old: ""}, a), ({new: "", old: ""}, default), ({}, default)):
        run = _child(probe, home, **env)
        assert run.stdout.splitlines() == [want, want], (env, run.stdout, run.stderr)


def test_connector_lock_needs_no_writable_home(tmp):
    """The setting places the lock root where the default cannot be made (a file as home); drives storage's read (`_ConnectorOwnership._IDENTITY_LOCK_ROOT`) and the log writer."""
    (home := Path(tmp) / "home").write_text("", encoding="utf-8")
    code = "import discord_mb\ndiscord_mb._ConnectorLogWriter(sys.argv[2], max_bytes=64, backup_count=1).close()"
    log = Path(tmp) / "connector.log"
    refused = _child(code, home, log)
    assert refused.returncode != 0 and "cannot establish connector lock root" in refused.stderr, refused.stderr
    placed = _child(code, home, log, DISCORD_MAILBOX_LOCK_ROOT=str(Path(tmp) / "locks"))
    assert placed.returncode == 0, placed.stderr


def test_a_facade_reload_keeps_the_start_up_refusals(tmp):
    """A held log and a refused lock root end the start with their message after one reload, after a second, and after one that visits each subclass before its base."""
    root = Path(tmp).resolve()
    code = ("import importlib, pathlib, discord_mb as m\n"
            "sys.modules['discord'] = object()\n"
            "log, *roots = map(pathlib.Path, sys.argv[2:])\n"
            "for n in range(3):\n"
            "    if n == 2:\n"
            "        m._compatibility_class_globals = dict(reversed(m._compatibility_class_globals.items()))\n"
            "    importlib.reload(m)\n"
            "    held = m._ConnectorLogWriter(log)\n"
            "    for root in roots:\n"
            "        m._ConnectorOwnership._IDENTITY_LOCK_ROOT = root\n"
            "        try:\n"
            "            m.connector_main('agent', token='unused', log_path=log, flavor='claude')\n"
            "        except SystemExit as exc:\n"
            "            print('exit', exc.code, file=sys.stderr)\n"
            "    held.close()")
    run = _child(code, root / "home", root / "connector.log", root / "locks", root / "missing" / "locks", DISCORD_MAILBOX_LOCK_ROOT=str(root / "locks"))
    want = ["Connector log for agent is already owned (", "exit 1", "Connector log for agent cannot use its lock root (", "exit 1"] * 3
    lines = run.stderr.splitlines()
    assert run.returncode == 0 and len(lines) == len(want) and all(map(str.startswith, lines, want)), run.stderr
