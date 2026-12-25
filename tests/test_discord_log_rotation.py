"""Source-only tests for bounded Discord connector human logs (issue #157).

These tests exercise the writer without importing Discord's network client or
starting a connector.  The connector's stdout event stream and the leech log
are intentionally separate concerns and are covered by their existing code.
"""
# pylint: disable=subprocess-run-check
# Every subprocess.run below is a probe whose exit status is the
# assertion; check=True would raise before the test could read it.
import base64
import os
import re
import stat
import sys
import contextlib
import errno
import functools
import hashlib
import hmac
import inspect
import io
import itertools
import json
import signal
import subprocess
import threading
import types
import warnings
from pathlib import Path
from unittest import mock

import pytest

import _util

pytestmark = pytest.mark.usefixtures("private_lock_root")  # a private connector lock root for each test and its children
MB = os.path.join(_util.SCRIPTS, "discord_mb.py")
LOCK_ROOT_ENV = "DISCORD_MAILBOX_LOCK_ROOT"


def _mod():
    return _util.load(MB, "mb_connector_log_rotation")


@contextlib.contextmanager
def _patched_keys(owner, attrs):
    """Put back only the named keys, so a module first imported inside the block stays."""
    saved = {key: owner[key] for key in attrs if key in owner}
    owner.update(attrs)
    try:
        yield
    finally:
        for key in attrs:
            owner.pop(key, None)
        owner.update(saved)


def _patched(owner, **attrs):
    """Set `attrs` on `owner` (a module, class, instance or `sys.modules`) until the block exits."""
    if isinstance(owner, dict):
        return _patched_keys(owner, attrs)
    return mock.patch.multiple(owner, create=True, **attrs)


@contextlib.contextmanager
def _fake_windows(m, probe=None):
    """Make `m` take its Windows path over an inode-keyed CRT byte lock; `probe(fd)` sees each call."""
    locked = set()

    def locking(fd, mode, count):
        del count
        if probe is not None:
            probe(fd)
        key = os.fstat(fd).st_ino
        if mode == fake_msvcrt.LK_NBLCK:
            if key in locked:
                raise OSError(errno.EACCES, "already locked")   # the CRT's errno for a held region
            locked.add(key)
        else:
            locked.discard(key)

    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
    with _patched(m.sys, platform="win32"), _patched(sys.modules, msvcrt=fake_msvcrt):
        yield


@contextlib.contextmanager
def _refuses(message, error=RuntimeError):
    """Pass only when the block raises `error`, else fail with `message`; yields the caught errors."""
    caught = []
    try:
        yield caught
    except error as exc:
        caught.append(exc)
        return
    raise AssertionError(message)


# Opens every probe child: `mod` is the connector module loaded from argv[1].
CHILD_HEAD = '''
import importlib.util
import os
import sys
spec = importlib.util.spec_from_file_location("mb_child", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
'''


def _rebind(path, data=None, link=None):
    """Put `data` (or a hard link to `link`) at `path` atomically, as a concurrent process would."""
    foreign = path.with_name(path.name + ".foreign")
    if link is None:
        foreign.write_bytes(data)
    else:
        os.link(link, foreign)
    os.replace(foreign, path)


@contextlib.contextmanager
def _after_staging(m, name, destination, act):
    """Once, after the real `_ConnectorLogWriter.<name>` read a temp staged for `destination`, or for no named one, run `act(temporary)`.

    Yields a list that holds one item after the swap ran.
    """
    real = getattr(m._ConnectorLogWriter, name)
    swapped = []

    def wrapper(self, temporary, *args, **kwargs):
        result = real(self, temporary, *args, **kwargs)
        if not swapped and Path(kwargs.get("expected_destination", destination)) == destination:
            swapped.append(True)
            act(Path(temporary))
        return result

    with _patched(m._ConnectorLogWriter, **{name: wrapper}):
        yield swapped


@contextlib.contextmanager
def _swap_on_open(m, path):
    """Rebind `path` to foreign bytes just before `m` first opens it for writing; yields the hits."""
    real_open, swapped = open, []

    # Mirrors open(file, mode='r', ...), which is the signature it stands in for.
    # pylint: disable-next=keyword-arg-before-vararg
    def open_then_swap(file, mode="r", *args, **kwargs):
        if not swapped and Path(file) == path and mode in ("r+b", "w+b"):
            swapped.append(True)
            _rebind(path, b"LIVE-CONCURRENT\n")
        return real_open(file, mode, *args, **kwargs)

    with _patched(m, open=open_then_swap):
        yield swapped


def _child_argv(child, *args):
    return [sys.executable, "-c", CHILD_HEAD + child, MB, *map(str, args)]


def _run_child(child, *args, code=None, **kwargs):
    """Run `child` after CHILD_HEAD with the connector path and `args`; `code` is its exit status."""
    run = subprocess.run(_child_argv(child, *args), capture_output=True, **kwargs)
    assert code is None or run.returncode == code, (code, run.returncode, run.stderr)
    return run


@contextlib.contextmanager
def _held_in_child(path, backup_count, *lock_root, **kwargs):
    """Hold a writer on `path` in a child process for the block; afterwards the child must close it cleanly."""
    child = r'''
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=int(sys.argv[3]), lock_root=(sys.argv[4:] or [None])[0])
writer.write("child-held")
print("READY", flush=True)
input()
writer.close()
'''
    proc = subprocess.Popen(_child_argv(child, path, backup_count, *lock_root), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)
    try:
        assert proc.stdout.readline().strip() == "READY"
        yield
    finally:
        proc.stdin.write("\n")
        proc.stdin.flush()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0, proc.stderr.read()


def _restart(path, max_bytes, backup_count, **kwargs):
    """Open and close a writer from a fresh module load: a restart that recovers an interrupted run."""
    _mod()._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=backup_count, **kwargs).close()


def _hidden(case):
    """The hidden temps and journals left in `case`, lock files aside."""
    return [p.name for p in case.iterdir() if p.name.startswith(".") and not p.name.endswith(".lock")]


def _journal_records(journal):
    """Each record in `journal` that parses whole, in order: a torn or blank line holds none."""
    records = []
    for line in journal.read_text(encoding="utf-8").splitlines():
        with contextlib.suppress(ValueError):
            records.append(json.loads(line))
    return records


LIMIT = 32


def _filled(m, path):
    """A writer whose startup migration filled the active log and both retained backups."""
    # write_bytes, not write_text: \r\n on Windows would leave a 9-byte active file the next write does not rotate.
    path.write_bytes("".join(f"line {i:02d}\n" for i in range(12)).encode("utf-8"))
    writer = m._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)
    assert [p.name for p in _window(path)] == [path.name, f"{path.name}.1", f"{path.name}.2"]
    return writer


def _window(path):
    return sorted(path.parent.glob(f"{path.name}*"))


def test_patching_sys_modules_restores_only_the_named_keys(tmp):
    del tmp
    real = sys.modules["json"]
    with _patched(sys.modules, json=None, _absent_probe=real):
        sys.modules["_late_import"] = real      # a module imported inside the block
    assert sys.modules["json"] is real and "_absent_probe" not in sys.modules
    assert sys.modules.pop("_late_import", None) is real, "a module imported in the block was evicted"


def test_connector_log_rotates_with_bounded_backups(tmp):
    """Continuous writes keep the active and exactly the backups no directory's name takes, on either path; a rotation that empties the active syncs none of its data."""
    m, lines = _mod(), [f"scheduled status update {i:03d}" for i in range(80)]
    for background, held in ((background, held) for background in (False, True) for held in ((), (1,), (2,), (3,), (1, 2, 3))):
        path, synced = Path(tmp) / f"{background}-{held}" / "custom-connector.log", []
        names, directories = [path.name, *(f"{path.name}.{index}" for index in (1, 2, 3) if index not in held)], [path.with_name(f"{path.name}.{index}") for index in held]
        for directory in directories:
            directory.mkdir(parents=True)
            (directory / "kept").write_bytes(b"KEPT\n")
        path.parent.mkdir(exist_ok=True)
        before = [directory.stat() for directory in directories]
        with _patched(m._ConnectorLogWriter, _BACKGROUND_ROTATION_MIN_BYTES=0 if background else 1 << 62, _BACKGROUND_ROTATION_HEADROOM=40), \
                contextlib.closing(m._ConnectorLogWriter(path, max_bytes=96, backup_count=3)) as writer:
            with contextlib.nullcontext() if background else _patched(m.os, fdatasync=synced.append):
                for line in lines:
                    writer.write(line)
        assert synced == [], synced

        files = [p for p in _window(path) if p not in directories]
        assert [p.name for p in files] == names, files
        assert all(0 < p.stat().st_size <= 96 for p in files), [(p.name, p.stat().st_size) for p in files]
        window = "".join(p.read_text(encoding="utf-8") for p in reversed(files)).splitlines()
        assert window == lines[-len(window):], (background, held, window)
        assert [(now.st_ino, now.st_mtime_ns) for now in map(Path.stat, directories)] == [(then.st_ino, then.st_mtime_ns) for then in before], (background, held)
        assert all((directory / "kept").read_bytes() == b"KEPT\n" for directory in directories), (background, held)
        assert _hidden(path.parent) == [] and not list(m._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.rotate.*")), (background, held)


def test_connector_log_rotation_keeps_a_line_spelling_the_staging_header(tmp):
    """A log that begins like a staging envelope rotates as plain bytes, live and through recovery."""
    m = _mod()
    line = m._ConnectorLogWriter._TEMP_MAGIC + b":0:0\n"
    child = r'''
real_replace = os.replace
def crash_before_backup(source, destination, **kwargs):
    if str(destination).endswith(".1"):
        os._exit(178)
    real_replace(source, destination, **kwargs)
os.replace = crash_before_backup
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1).write("x" * 20)
'''
    for crash in (False, True):
        path = Path(tmp) / f"header-line-{crash}.log"
        path.write_bytes(line)
        if crash:
            _run_child(child, path, code=178)
        with contextlib.closing(m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)) as writer:
            writer.write("x" * 20)
        assert path.with_name(path.name + ".1").read_bytes() == line, crash


def test_connector_log_is_line_buffered_and_reopens_after_rollover(tmp):
    """A write is visible immediately, including after a close/reopen cycle."""
    m, path = _mod(), Path(tmp) / "connector.log"
    writer = m._ConnectorLogWriter(path, max_bytes=48, backup_count=2)
    writer.write("first human log line")
    assert path.read_text(encoding="utf-8") == "first human log line\n"
    writer.write("second human log line forces rollover")
    writer.write("third human log line after rollover")
    writer.close()

    contents = "\n".join(p.read_text(encoding="utf-8") for p in sorted(path.parent.glob("connector.log*")))
    assert "third human log line after rollover" in contents
    assert "first human log line" in contents


def test_connector_log_byte_ceiling_is_utf8_bytes_and_chunks_long_lines(tmp):
    """UTF-8 records and oversized logical lines never exceed the byte cap."""
    m, path = _mod(), Path(tmp) / "utf8.log"
    limit = 17
    writer = m._ConnectorLogWriter(path, max_bytes=limit, backup_count=3)
    try:
        writer.write("é" * 40)
        writer.write("🙂" * 20)
    finally:
        writer.close()

    files = sorted(path.parent.glob("utf8.log*"))
    assert [p.name for p in files] == ["utf8.log", "utf8.log.1", "utf8.log.2", "utf8.log.3"], files
    for file in files:
        raw = file.read_bytes()
        assert len(raw) <= limit, (file.name, len(raw))
        assert raw.decode("utf-8")
        assert all(len(line.encode("utf-8")) <= limit for line in file.read_text(encoding="utf-8").splitlines())


def test_connector_log_migrates_preexisting_oversized_active_file(tmp):
    """Opening a historical oversized active log bounds it before any write."""
    m, path = _mod(), Path(tmp) / "historical.log"
    historical = ("pré-existing status update\n" * 20).encode("utf-8")
    path.write_bytes(historical)

    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)
    try:
        writer.write("new status")
    finally:
        writer.close()

    files = sorted(path.parent.glob("historical.log*"))
    assert [p.name for p in files] == ["historical.log", "historical.log.1", "historical.log.2"], files
    assert all(p.stat().st_size <= 32 for p in files), [(p.name, p.stat().st_size) for p in files]
    assert "new status" in path.read_text(encoding="utf-8")
    assert any("pré-existing" in p.read_text(encoding="utf-8") for p in files)


def test_connector_log_start_reads_neither_a_history_nor_a_bounded_window_whole(tmp):
    """A migration keeps chronology reading bounded chunks; so does the check every start makes of a window within bounds (10 MiB a file in production), which it leaves as it is."""
    m, original_read_bytes = _mod(), Path.read_bytes
    for name, limit, old, new, window in (("streaming-history", 16, b"OLD0000\nOLD0001\n", b"NEW0000\nNEW0001\nNEW0002\n", [b"NEW0001\nNEW0002\n", b"OLD0001\nNEW0000\n"]),
                                          ("bounded-window", 32, "héritage\n".encode("utf-8"), b"courant\n", [b"courant\n", "héritage\n".encode("utf-8")])):
        path, backup = Path(tmp) / f"{name}.log", Path(tmp) / f"{name}.log.1"
        _ = backup.write_bytes(old), path.write_bytes(new)

        def reject_whole_file(candidate, guarded=(path.resolve(), backup.resolve()), name=name):
            if Path(candidate).resolve() in guarded:
                raise AssertionError(f"{name}: a log was read as one byte string")
            return original_read_bytes(candidate)
        with _patched(Path, read_bytes=reject_whole_file):
            m._ConnectorLogWriter(path, max_bytes=limit, backup_count=1).close()
        assert [path.read_bytes(), backup.read_bytes()] == window and all(item.stat().st_size <= limit for item in (backup, path)), name


def test_connector_log_bounded_window_check_rejects_malformed_utf8(tmp):
    """A bounded but malformed file, or one ending mid-sequence though each block decodes, is migrated UTF-8-safe."""
    m = _mod()
    for name, data in (("malformed", b"good\n\xff\xfe bad\n"), ("truncated", "ok\n".encode("utf-8") + "é".encode("utf-8")[:1])):
        path = Path(tmp) / f"{name}-window.log"
        path.write_bytes(data)
        m._ConnectorLogWriter(path, max_bytes=32, backup_count=1).close()
        assert b"\xff\xfe" not in path.read_bytes(), name
        path.read_bytes().decode("utf-8")


def test_connector_log_in_place_publish_requires_a_verified_staged_payload(tmp):
    """The primitive that mutates the live inode never takes unverified bytes.

    Every current caller validates the staged envelope immediately beforehand,
    so this is the fail-open default that a future caller would inherit.  It
    has to fail closed like every other path in this design.
    """
    m, case = _mod(), Path(tmp) / "in-place-unverified"
    case.mkdir()
    destination = case / "active.log"
    destination.write_bytes(b"LIVE")
    temporary = case / ".active.log.staged.tmp"
    temporary.write_bytes(b"UNVERIFIED")
    with _refuses("an unverified staged payload was published") as failure:
        m._ConnectorLogWriter._publish_in_place(destination, temporary)
    assert "verified staged payload" in str(failure[0]), failure
    assert destination.read_bytes() == b"LIVE"
    assert temporary.read_bytes() == b"UNVERIFIED"


def test_connector_log_append_completes_short_writes_and_rejects_one_without_progress(tmp):
    """A short write is completed before the record is counted; a zero-byte one fails, with nothing flushed or counted."""
    m = _mod()
    for step in (2, 0):
        writer, written, flushed = m._ConnectorLogWriter(Path(tmp) / f"{step}.log", max_bytes=32, backup_count=1), bytearray(), []
        handle = types.SimpleNamespace(write=lambda data, step=step, written=written: written.extend(bytes(data[:step])) or min(step, len(data)),
                                       flush=lambda flushed=flushed: flushed.append(True), close=lambda: None)
        with contextlib.closing(writer), _patched(writer, _fh=handle):
            with contextlib.nullcontext() if step else _refuses("zero-progress write was accepted", OSError) as failure:
                writer._append_record("abc")
            assert step or "short write" in str(failure[0])
            assert (bytes(written), writer._active_bytes, bool(flushed)) == ((b"abc", 3, True) if step else (b"", 0, False)), step


def test_connector_log_numeric_backups_require_canonical_positive_suffixes(tmp):
    """Only canonical positive backup suffixes participate in rotation."""
    m, path = _mod(), Path(tmp) / "canonical-suffix.log"
    path.write_bytes(b"active\n")
    suffix_zero = path.with_name("canonical-suffix.log.0")
    suffix_padded = path.with_name("canonical-suffix.log.01")
    retained = path.with_name("canonical-suffix.log.1")
    oversized = path.with_name("canonical-suffix.log.3")
    suffix_zero.write_bytes(b"ZERO\n")
    suffix_padded.write_bytes(b"PADDED\n")
    retained.write_bytes(b"RETAINED\n")
    oversized.write_bytes(b"REMOVE\n")
    path.with_name("canonical-suffix.log.\N{SUPERSCRIPT TWO}").write_bytes(b"NOT A NUMBER TO int()\n")

    m._ConnectorLogWriter(path, max_bytes=32, backup_count=1).close()

    assert suffix_zero.read_bytes() == b"ZERO\n"
    assert suffix_padded.read_bytes() == b"PADDED\n"
    assert retained.read_bytes() == b"RETAINED\n"
    assert not oversized.exists()


def test_connector_log_backup_slot_without_a_regular_file_is_absent_at_startup(tmp):
    """A FIFO, link or directory at .1 is never read or written through: the writer starts twice, and a migration it needs, crashed or not, finishes."""
    lines = [b"record %04d\n" % index for index in range(10)]
    child = r'''
import json
W = mod._ConnectorLogWriter
def crash(*args, real=W._publish_migration_slot):  # once, at the first publish: the journal stays
    W._publish_migration_slot = real
    raise OSError("injected")
for path in sys.argv[2:]:
    if "crashed" in path:
        W._publish_migration_slot = crash
        try:
            W(path, max_bytes=32, backup_count=2)
            sys.exit("no migration ran")
        except OSError:
            [journal] = mod._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.migrate.json")
            slots = json.loads(journal.read_bytes().splitlines()[-1])["destinations"]
            assert not any(slot["before_present"] for slot in slots if slot["destination"].endswith(".1")), slots
    writer = W(path, max_bytes=32, backup_count=2)
    writer.write("one")
    writer.close()
    W(path, max_bytes=32, backup_count=2).close()
'''
    planted = {}
    for active in ("bounded", "oversized", "crashed"):
        for shape in ("fifo", "dangling link", "link to a directory", "link to a file", "link to an unrelated file", "directory"):
            path = Path(tmp) / f"{active} {shape}" / "connector.log"
            slot, target = path.with_name("connector.log.1"), path.with_name("target")
            path.parent.mkdir()
            path.write_bytes(b"active\n" if active == "bounded" else b"".join(lines))
            if "file" in shape:  # malformed, so reading it would migrate; else the very bytes .1 is to get, or others
                target.write_bytes(b"".join(lines[6:8]) if shape == "link to a file" and active != "bounded" else b"\xff\n")
            elif shape == "link to a directory":
                target.mkdir()
            try:
                if "link" in shape:
                    slot.symlink_to(target, target_is_directory="directory" in shape)
                else:
                    (os.mkdir if shape == "directory" else os.mkfifo)(slot)
            except (AttributeError, OSError, NotImplementedError):
                continue  # this platform has no such shape; the directory rows always run
            planted[path] = active, shape, os.lstat(slot), target.read_bytes() if target.is_file() else None
    _run_child(child, *planted, code=0, timeout=60)  # a FIFO must not hang the start
    for path, (active, shape, before, written) in planted.items():
        slot, target = path.with_name("connector.log.1"), path.with_name("target")
        kept = active == "bounded" or shape == "directory" or os.name == "nt" and shape == "link to a directory"  # the migration replaces any other name
        assert os.path.samestat(before, os.lstat(slot)) == kept, (active, shape)
        window = b"".join(p.read_bytes() for p in (path.with_name("connector.log.2"), slot, path) if p.is_file(follow_symlinks=False))
        assert window == (b"active\n" if active == "bounded" else b"".join(lines[7 if kept else 4:])) + b"one\n", (active, shape, window)
        assert target.read_bytes() == written if written is not None else not target.exists() or not any(target.iterdir()), (active, shape)
        assert _hidden(path.parent) == [], (active, shape, _hidden(path.parent))
    assert not list(_mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.json"))


def _envelope(writer, kind, slot, destination, data):
    """`data` staged as 0.45.0 and older did: a header that authenticates it, then the bytes."""
    token, nonce, size, digest = writer._identity_digest, writer._transaction_nonce, len(data), hashlib.sha256(data).hexdigest()
    mac = hmac.new(writer._current_staging_key(), writer._staging_auth_message(token, nonce, kind, slot, destination, size, digest, data), "sha256").hexdigest()
    encoded = base64.urlsafe_b64encode(os.fsencode(destination)).decode()
    return f"{writer._TEMP_MAGIC.decode()}:{token}:{nonce}:{kind}:{slot}:{encoded}:{size}:{digest}:{mac}\n".encode() + data


# Opens a child that puts back the rules of 0.45.0 and older, which emptied a temp to strip its header; removing a FIFO, that release blocked until it was killed.
OLDER = f"import base64, hashlib, hmac, pathlib\n{inspect.getsource(_envelope)}" + r'''
W = mod._ConnectorLogWriter
def older(real_unlink=W._unlink_if_identity, real_journal=W._write_migration_manifest, real_stage=W._stage_payload, real_publish=W._publish_migration_slot):
    W._numeric_backups = lambda self: {int(slot.suffix[1:]): slot for slot in self._path.parent.glob("connector.log.[1-9]")}
    W._held_by_directory, W._take_hold = staticmethod(lambda slot: False), lambda self: False
    W._unlink_if_identity = staticmethod(lambda path, *args: os._exit(7) if str(path).endswith(".2") else real_unlink(path, *args))
    W._write_migration_manifest = lambda self, manifest, *args, **kwargs: (manifest.pop("staging", None), real_journal(self, manifest, *args, **kwargs))[1]
    W._stage_payload = lambda self, manifest, index, data, *args: real_stage(
        self, manifest, index, _envelope(self, "migrate", index, manifest["destinations"][index]["destination"], data), *args)
    W._publish_migration_slot = lambda self, manifest, index: real_publish(self, manifest, index) if (item := manifest["destinations"][index])["in_place"] else os.replace(
        self._prepare_staged_for_replace(pathlib.Path(item["temporary"]), item["size"], item["sha256"]), item["destination"])
'''


def test_connector_log_journal_an_older_connector_left_beside_such_a_slot_is_settled(tmp):
    """That release took any name at a slot for a backup and stopped at it: a start finishes its migration, or migrates afresh if no slot was published."""
    lines, lock_root = [b"record %04d\n" % index for index in range(6)], _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT
    child = OLDER + r'''
if sys.argv[3] == "older":
    older()
try:
    _ = [W(sys.argv[2], max_bytes=32, backup_count=2).close() for _ in range(2)]
except (OSError, RuntimeError):
    os._exit(7)
'''
    # Two lines fit the active; of four, two were to go to .1; of six, .2 got its two before .1 failed, and the smaller window keeps the last three.
    # A directory "removed" by hand frees its slot, and the lines staged for it go there.
    for shape, index, count, first in (("directory", 1, 2, 0), ("link", 1, 2, 0), ("fifo", 2, 4, 0), ("directory", 1, 4, 0), ("directory", 1, 6, 3), ("removed", 1, 4, 0), ("removed", 1, 6, 0)):
        path = Path(tmp) / f"{shape}-{count}" / "connector.log"
        slot, target = path.with_name(f"connector.log.{index}"), path.with_name("target")
        target.mkdir(parents=True)
        path.write_bytes(b"".join(lines[:count]))
        try:
            _ = os.mkfifo(slot) if shape == "fifo" else slot.symlink_to(target, target_is_directory=True) if shape == "link" else slot.mkdir()
        except (AttributeError, OSError, NotImplementedError):
            continue  # this platform has no such shape; the directory rows always run
        _ = shape != "fifo" and (slot / "kept").write_bytes(b"KEPT\n")
        _run_child(child, path, "older", code=7, timeout=60)
        [journal] = lock_root.glob("*.migrate.json")
        state = next(state for state in _journal_records(journal)[-1]["path_states"] if state["path"] == str(slot))
        assert state["present"] is False and bool(_hidden(path.parent)) == (index == 1 and count > 2), (shape, count, state)
        held, _ = os.lstat(slot), shape == "removed" and os.replace(slot, target / "aside")
        _run_child(child, path, "now", code=0, timeout=60)
        assert shape == "removed" or os.path.samestat(held, os.lstat(slot)) and (shape == "fifo" or (slot / "kept").read_bytes() == b"KEPT\n"), (shape, count)
        window = [p.read_bytes() for p in reversed(_window(path)) if p.is_file()]
        assert b"".join(window) == b"".join(lines[first:count]) and all(len(data) <= 32 for data in window), (shape, count, window)
        assert _hidden(path.parent) == [] and not list(lock_root.glob("*.json")), (shape, count, _hidden(path.parent))


def test_connector_log_migration_survives_a_crash_at_every_step(tmp):
    """Killed before any disk operation or inside any write, a migration, or a start finishing an older connector's, loses no line and the next start keeps each once, in order.

    The older one stopped at a directory, or was killed after a publish or with a temp emptied: with both, a start refuses and changes nothing."""
    if not hasattr(os, "fork"):
        _util.skip("this platform cannot fork")
    child = OLDER + r'''
import itertools
def forked(act, *args):
    if pid := os.fork():
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    try:
        os._exit(act(*args) or 0)
    except (OSError, RuntimeError):
        os._exit(7)
def start(case):
    W(case / "connector.log", max_bytes=32, backup_count=3, lock_root=case / "locks").close()
def killed(case, name, at):  # the older connector, just after its `at`th "ftruncate", which empties a temp, or "replace"; with 0 it stops at a directory
    older()
    setattr(os, name, lambda *args, real=getattr(os, name), calls=itertools.count(1): (real(*args), next(calls) == at and os._exit(7)))
    start(case)
def dying(case, at, fresh):  # at its `at`th step: of a fresh migration, once its journal is named; else ending with 0 once the old journal is gone, as the migration after it is any other's
    steps, begun, finish, write = itertools.count(1), [] if fresh else [1], W._finish_migration_journal, W._write_migration_manifest
    def step(real, torn=False):
        return lambda *args, **kwargs: (begun and next(steps) == at and (torn and real(args[0], args[1][:len(args[1]) // 2]), os._exit(9)), real(*args, **kwargs))[1]
    for name in ("replace", "rename", "unlink", "write", "ftruncate"):
        setattr(os, name, step(getattr(os, name), name == "write"))
    W._link_anonymous_fd = staticmethod(step(W._link_anonymous_fd))
    W._write_migration_manifest = lambda *args, **kwargs: (write(*args, **kwargs), begun.append(1))
    W._finish_migration_journal = lambda *args: (finish(*args), os._exit(0))
    start(case)
def files(case):
    return {path.name: path.read_bytes() for path in case.iterdir() if path.is_file()}
oversized = {".2": (0, 4), ".1": (4, 5), "": (5, 6)}  # its .2 is replaced before the lines it holds for .1 are published
for name, directories, seed, kept, before, least in (("fresh", (), oversized, 0, None, 15), ("active only", (1, 2, 3), {"": (0, 4)}, 2, None, 10), ("emptied", (), oversized, 0, ("ftruncate", 1), 5), ("published", (), oversized, 0, ("replace", 1), 15),
                                                     ("1", (1,), {".3": (0, 2), ".2": (2, 4), "": (4, 6)}, 0, ("replace", 0), 15), ("1, 2", (1, 2), {".3": (0, 2), "": (2, 8)}, 5, ("replace", 0), 15), ("refused", (), oversized, 0, ("ftruncate", 2), 0)):
    for at in itertools.count(1):
        case, lines = pathlib.Path(sys.argv[2], f"{name}-{at}"), [b"record %04d\n" % index if index not in (0, 2) else W._TEMP_MAGIC + b":\n" for index in range(max(seed[""]))]  # these start a staged temp, old or new, and spell an envelope
        case.mkdir()
        for index in directories:
            (case / f"connector.log.{index}" / "kept").mkdir(parents=True)
        for suffix, span in seed.items():
            (case / f"connector.log{suffix}").write_bytes(b"".join(lines[slice(*span)]))
        assert before is None or forked(killed, case, *before) == 7, (name, at)
        if name == "refused":
            assert (then := files(case)) and [forked(start, case), forked(start, case)] == [7, 7] and files(case) == then, then
            break
        died = forked(dying, case, at, before is None)
        assert not [line for line in lines[kept:] if line not in b"".join(files(case).values())], (name, at, files(case))
        assert died in (0, 9) and [forked(start, case), forked(start, case)] == [0, 0], (name, at, died)
        window = [slot.read_bytes() for slot in sorted(case.glob("connector.log*"), reverse=True) if slot.is_file()]
        assert b"".join(window) == b"".join(lines[kept:]) and max(map(len, window)) <= 32, (name, at, window)
        assert all((case / f"connector.log.{index}" / "kept").is_dir() for index in directories), (name, at)
        left = [file for file in files(case) if file[0] == "." and not file.endswith(".lock")]
        assert not left and not list((case / "locks").glob("*.json")), (name, at, left)
        if not died:
            break
    assert at > least, (name, at)
'''
    _run_child(child, tmp, code=0, timeout=120)


def test_connector_log_migration_keeps_backup_chronology(tmp):
    """Historical .N -> .1 ordering is retained, newest content stays active."""
    m, path = _mod(), Path(tmp) / "chronological.log"
    path.write_text("active-newest\n", encoding="utf-8")
    path.with_name("chronological.log.1").write_text("backup-newer\n", encoding="utf-8")
    path.with_name("chronological.log.2").write_text("backup-oldest\n", encoding="utf-8")

    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)
    writer.write("next-status-line-forces")
    writer.close()

    assert path.read_text(encoding="utf-8") == "next-status-line-forces\n"
    assert path.with_name("chronological.log.1").read_text(encoding="utf-8") == "active-newest\n"
    assert path.with_name("chronological.log.2").read_text(encoding="utf-8") == "backup-newer\n"


def test_connector_log_migration_packs_the_full_bounded_window(tmp):
    """Migration packs multiple historical records into every bounded slot."""
    m, path = _mod(), Path(tmp) / "packed.log"
    lines = [f"{i:02d}\n" for i in range(12)]
    # write_bytes, not write_text: Windows would write \r\n, and the assertions below compare exact bytes.
    path.write_bytes("".join(lines).encode("utf-8"))

    m._ConnectorLogWriter(path, max_bytes=16, backup_count=2).close()

    files = [path.with_name(f"packed.log.{i}") for i in (2, 1)] + [path]
    assert "".join(p.read_text(encoding="utf-8") for p in files) == "".join(lines)
    assert all(p.stat().st_size <= 16 for p in files)


def test_connector_log_migration_crash_keeps_recoverable_sources(tmp):
    """A crash at the first atomic publish leaves a recoverable history set."""
    path = Path(tmp) / "crash.log"
    # write_bytes, not write_text: Windows would write \r\n, and the assertions below compare exact bytes.
    path.write_bytes("".join(f"{i:02d}\n" for i in range(12)).encode("utf-8"))
    child = r'''
real_replace = os.replace
def crash_once(*args):
    os.replace = real_replace
    os._exit(73)
os.replace = crash_once
mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2)
'''
    _run_child(child, path, code=73)
    visible = []
    for candidate in path.parent.iterdir():
        if (candidate.name == path.name or candidate.name.startswith(path.name + ".")) and candidate.is_file():
            visible.append(candidate.read_bytes())
    assert visible, "the crash removed every source and replacement"
    assert b"00\n" in b"".join(visible)
    assert b"11\n" in b"".join(visible)


def test_connector_log_migration_recovers_after_every_real_publish(tmp):
    """Every post-replace crash recovers one generation without duplicates."""
    original = "".join(f"{i:02d}\n" for i in range(12)).encode("utf-8")
    child = r'''
real_replace = os.replace
calls = [0]
mode = sys.argv[3]
threshold = int(sys.argv[4])
def publish_then_maybe_crash(*args):
    real_replace(*args)
    calls[0] += 1
    if mode == "crash" and calls[0] == threshold:
        os._exit(100 + calls[0])
os.replace = publish_then_maybe_crash
if mode == "remove":  # all is published, and the backup above the count is next
    mod._ConnectorLogWriter._unlink_if_identity = staticmethod(lambda path, *args, real=mod._ConnectorLogWriter._unlink_if_identity: os._exit(100) if str(path).endswith(".5") else real(path, *args))
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2)
writer.close()
if mode == "count":
    print(calls[0], flush=True)
'''

    probe = Path(tmp) / "publish-count"
    probe.write_bytes(original)
    publish_count = int(_run_child(child, probe, "count", "999", code=0, text=True).stdout.strip())
    assert publish_count >= 2, publish_count

    for crash_number in range(publish_count + 1):  # 0: before the removal of a backup above the count, which holds the oldest lines
        case = Path(tmp) / f"publish-crash-{crash_number}"
        path = case / "generation.log"
        case.mkdir()
        _ = crash_number or path.with_name("generation.log.5").write_bytes(original[:6])
        path.write_bytes(original[0 if crash_number else 6:])
        _run_child(child, path, "crash" if crash_number else "remove", crash_number, code=100 + crash_number)
        if not crash_number:  # no slot of this log's: not canonical, or another log's
            saved = (journal := next(_mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.migrate.json"))).read_bytes()
            for name in ("generation.log.05", "generation.log.0", "other.log.5"):
                journal.write_bytes(saved.replace(b"generation.log.5", name.encode()))
                with _refuses(f"a journal naming {name} as a source was accepted") as caught:
                    _restart(path, 16, 2)
                assert "unsafe source" in str(caught[0]), (name, caught)
            journal.write_bytes(saved)
        _restart(path, 16, 2)
        assert not path.with_name("generation.log.5").exists(), crash_number
        slots = [path.with_name("generation.log.2"), path.with_name("generation.log.1"), path]
        recovered = b"".join(slot.read_bytes() for slot in slots if slot.exists())
        assert recovered == original, (crash_number, recovered)
        assert all(len(record) == 3 for record in recovered.splitlines(True))
        assert not (left := _hidden(case)), (crash_number, left)


def test_connector_log_migration_recovers_partial_in_place_publish(tmp):
    """A crashed in-place copy of the active, by the migration or by the recovery resuming it, as written or as an older release tore it, resumes from its staged temp; a start reading the log as born later drops the journal only of an active found empty or holding another file's bytes."""
    original, lock_root = b"".join(f"{i:02d}\n".encode() for i in range(12)), Path(os.environ[LOCK_ROOT_ENV])
    # Exits 177 once .1 is replaced ("replace"), 178 halfway through the record marking the active ("torn"), 176 inside an older release's copy, which empties the active,
    # after its first argv[3] bytes ("publish"), else 176 at step argv[4] of the real copy, and 179 once it writes into or cuts the active unsynced since its last write.
    child = r'''
W, real_replace, real_write, real_mark = mod._ConnectorLogWriter, os.replace, os.write, mod._ConnectorLogWriter._mark_destination_publishing
def partial_publish(destination, temporary, *args, **kwargs):
    with open(destination, "r+b", buffering=0) as active:
        active.truncate(0)
        os.write(active.fileno(), W._staged_payload(temporary.read_bytes())[0][:int(sys.argv[3])])
        os.fsync(active.fileno())
    os._exit(176)
step, active, synced, writes, real_ftruncate = sys.argv[4], os.stat(sys.argv[2]).st_ino, [], [], os.ftruncate
def sync(fd, real):  # a crash before the first sync or after the first two, of the old bytes and of the copy
    _ = os.fstat(fd).st_ino == active and step == "before-sync" and os._exit(176)
    real(fd)
    _ = os.fstat(fd).st_ino == active and (synced.append(len(writes)), (step, len(synced)) in (("after-sync", 1), ("after-spare", 2)) and os._exit(176))
def write(fd, data):  # into the copy past the old bytes (offset > 0) or over the start, crashing 0 or 2 bytes in
    if os.fstat(fd).st_ino == active:
        _ = synced[-1:] == [len(writes)] or os._exit(179), writes.append(os.lseek(fd, 0, os.SEEK_CUR))
        _ = (part := ({"spare-0": 0, "mid-spare": 2} if writes[-1] else {"mid-overwrite": 2}).get(step)) is not None and (real_write(fd, data[:part]), os._exit(176))
    return real_write(fd, data)
def ftruncate(fd, length):
    _ = os.fstat(fd).st_ino == active and (synced[-1:] == [len(writes)] or os._exit(179), step == "before-truncate" and os._exit(176))
    return real_ftruncate(fd, length), os.fstat(fd).st_ino == active and step == "after-truncate" and os._exit(176)
if step in ("publish", "replace", "torn"):
    W._publish_in_place = staticmethod(partial_publish)
else:
    os.fsync, os.fdatasync, os.write, os.ftruncate = lambda fd, real=os.fsync: sync(fd, real), lambda fd, real=getattr(os, "fdatasync", os.fsync): sync(fd, real), write, ftruncate
if step == "replace":
    os.replace = lambda source, destination, **kwargs: (real_replace(source, destination, **kwargs), os.fspath(destination).endswith(".1") and os._exit(177))
if step == "torn":
    W._mark_destination_publishing = lambda self, manifest, index, kind: (manifest["destinations"][index]["in_place"] and setattr(os, "write", lambda fd, data: (real_write(fd, data[:len(data) // 2]), os._exit(178))), real_mark(self, manifest, index, kind))
W(sys.argv[2], max_bytes=16, backup_count=2)
'''
    # "replace" and "torn" first: the migration stopped before it marked the active, "torn" with its last record torn; a second step is a recovery's. The old bytes are the last `split` of the 36
    # (more, as many as, fewer than the 6 new, or none: for 6, an emoji torn after 3 bytes, which the migration replaces), .1 the rest. An active already a start of the new bytes (none, or an older
    # release's torn copy) gets no copy and no cut: "after-spare" is then its second sync. Each crash is put to the predicate, then to an unchanged-birth start; a "later" start drops an empty or crafted active's journal.
    m, windows, skipped = _mod(), ("before-sync", "after-sync", "spare-0", "mid-spare", "after-spare", "mid-overwrite", "before-truncate", "after-truncate"), ("before-sync", "after-sync", "mid-overwrite", "after-spare")
    for steps, written, split, later in ((("publish",), 5, 36, False), (("publish",), 0, 36, False), (("replace", "publish"), 5, 36, False), (("replace", "publish"), 0, 36, False), (("publish", "publish"), 5, 36, False),
                                         (("torn", "publish"), 5, 36, False), *(((step,), 0, split, False) for split in (36, 6, 3, 0) for step in (skipped if split == 0 else windows)), *((("mid-spare", step), 0, split, False) for split in (36, 6, 3) for step in windows),
                                         *((("publish", step), written, 36, False) for written in (5, 0) for step in skipped), *(((*first, step), 0, split, True) for first, split in (((), 0), (("publish",), 36)) for step in skipped[:2]),
                                         *((("mid-spare",), 0, 3, craft) for craft in ("copy", "longer", "gap", "gap-end", "head", "zeros", "emptied"))):
        (case := Path(tmp) / f"{'-'.join(steps)}-{written}-{split}-{later}").mkdir()
        _ = (path := case / "partial.log").write_bytes(old := original[30:33] + b"\xf0\x9f\x98" if split == 6 else original[36 - split:]), split < 36 and path.with_name("partial.log.1").write_bytes(original[:36 - split])
        _ = [_run_child(child, path, written, step, code={"replace": 177, "torn": 178}.get(step, 176)) for step in steps]
        journals = list(lock_root.glob("*.migrate.json"))
        assert len(journals) == 1, [item.name for item in journals]
        records = [[entry for entry in record["destinations"] if entry["destination"] == str(path)][0] for record in _journal_records(journals[0])]
        assert (staged := Path((active := records[-1])["temporary"])).is_file()
        staged_payload, _ = _mod()._ConnectorLogWriter._staged_payload(staged.read_bytes())
        base, new = old.ljust(max(split, 6), b"\0"), staged_payload  # the old bytes, then zeros up to the copy's offset
        layout = {"publish": new[:written], "mid-spare": base + new[:2], "after-spare": base + new, "mid-overwrite": new[:2] + base[2:] + new, "before-truncate": new + base[6:] + new, "after-truncate": new}
        _ = new.startswith(ahead := new[:written] if steps[0] == "publish" else old) and steps[-1] != "publish" and layout.update({"mid-overwrite": new[:max(2, len(ahead))], "after-spare": new})
        assert (crashed := layout.get(steps[-1], layout.get(steps[0], base[:split]))) == path.read_bytes() and (crashed != new or steps[-1] != "publish"), ("the crash left another state", steps, split)
        # Another file, not the crashed log: a changed byte of the copy, a byte more, a non-zero byte at either end of the gap or in the old bytes, or no byte of the copy.
        crafts = {"copy": layout["mid-overwrite"][:-1] + b"x", "longer": layout["after-spare"] + b"\n", "gap": base[:split] + b"x" + base[split + 1:] + new[:2], "gap-end": base[:-1] + b"x" + new[:2], "head": b"x" + base[1:] + new[:2], "zeros": base}
        _ = later in crafts and path.write_bytes(crashed := crafts[later])
        armed, seen = [later] * (later == "emptied"), []  # the start records the later-birth predicate in place of settling its journals, then recovers; "emptied": once sized
        if keep := later in (False, "emptied"):
            with _patched(m._ConnectorLogWriter, _settle_stale_journals=lambda self, own, seen=seen: seen.append(self._holds_journaled(own[1])), _file_matches_state=classmethod(
                    lambda cls, p, *args, real=m._ConnectorLogWriter._file_matches_state, armed=armed, name=path.name: (armed and Path(p).name == name and (os.truncate(p, 0), armed.clear()), real(p, *args))[1])):
                m._ConnectorLogWriter(path, max_bytes=16, backup_count=2).close()
            assert seen == [bool(crashed) and not later], (steps, split, later, seen)  # an empty active is any file's
        else:  # read as born later in its generation: dropped, nothing written into the active, the copy left only in the temp
            journals[0].write_bytes(json.dumps({**json.loads((first := journals[0].read_bytes().split(b"\n", 1))[0]), "birth": [1, 7], "held": False}).encode() + b"\n" + first[1])
            with _patched(m._StaleJournals, _file_birth=staticmethod(lambda fd, stat_result: [2, 7])), _patched(m._ConnectorLogWriter, _holds_journaled=lambda self, path, real=m._ConnectorLogWriter._holds_journaled, kept=(kept := []): kept.append(real(self, path)) or kept[-1]):
                m._ConnectorLogWriter(path, max_bytes=16, backup_count=2).close()
            assert kept == [False], (steps, split, later, kept)
        # Marked once, by whichever start first copied into it.
        assert active.get("publish_state") == "publishing" and sum("publish_state" in entry for entry in records) == 1, (steps, written)
        slots = [path.with_name("partial.log.2"), path.with_name("partial.log.1"), path]
        assert [slot.read_bytes() for slot in slots] == [original[:15], original[15:30], (original[30:33] + "\N{REPLACEMENT CHARACTER}".encode() if split == 6 else original[30:]) if keep else crashed], (steps, written, split, later)
        assert (_hidden(case) == []) == keep and not list(lock_root.glob("*.migrate.json")), (steps, written, _hidden(case))


def test_connector_log_rotation_recovers_after_every_publish_and_truncate(tmp):
    """Every durable rotation boundary can restart to one exact history."""
    child = r'''
mode, threshold, real_replace, calls = sys.argv[3], int(sys.argv[4]), os.replace, [0]
def publish_then_maybe_crash(*args):
    real_replace(*args)
    calls[0] += 1
    if mode == "replace" and calls[0] == threshold:
        os._exit(130 + calls[0])
os.replace = publish_then_maybe_crash
if mode == "truncate":
    real_publish = mod._ConnectorLogWriter._publish_in_place
    def publish_then_crash(destination, temporary, *args):
        real_publish(destination, temporary, *args)
        os._exit(180)
    mod._ConnectorLogWriter._publish_in_place = staticmethod(publish_then_crash)
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=8, backup_count=2)
writer.write("ccccccc")
writer.close()
print(calls[0], flush=True) if mode == "count" else None
'''

    def seed(case):
        case.mkdir()
        (path := case / "rotation.log").write_bytes(b"aaaaaaa\n")
        path.with_name("rotation.log.1").write_bytes(b"bbbbbbb\n")
        return path

    path = seed(Path(tmp) / "rotation-publish-count")
    publish_count = int(_run_child(child, path, "count", "999", code=0, text=True).stdout.strip())
    assert publish_count == 2, publish_count

    old_active, old_backup = b"aaaaaaa\n", b"bbbbbbb\n"
    for crash_number in range(1, publish_count + 1):
        path = seed(case := Path(tmp) / f"rotation-publish-crash-{crash_number}")
        _run_child(child, path, "replace", crash_number, code=130 + crash_number)
        _restart(path, 8, 2)
        expected = {path.with_name("rotation.log.2"): old_backup, path.with_name("rotation.log.1"): old_active, path: b""}
        assert {slot: slot.read_bytes() for slot in expected} == expected and _hidden(case) == [], _hidden(case)

    path = seed(case := Path(tmp) / "rotation-truncate-crash")
    _run_child(child, path, "truncate", "0", code=180)
    kept = (journal := next(_mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.rotate.json"))).read_bytes()  # version 4: never "swapped"
    journal.write_bytes(kept + json.dumps({**json.loads(kept.splitlines()[-1]), "state": "swapped"}).encode() + b"\n")
    with _refuses("a version 4 journal was recovered as swapped") as caught:
        _restart(path, 8, 2)
    journal.write_bytes(kept)
    assert "invalid state" in str(caught[0]), caught
    _restart(path, 8, 2)
    assert [path.read_bytes(), path.with_name("rotation.log.1").read_bytes(), path.with_name("rotation.log.2").read_bytes(), _hidden(case)] == [b"", old_active, old_backup, []]


def test_connector_log_background_rotation_recovers_at_every_step(tmp):
    """A background rotation killed at each step restarts to one ordered window holding every completed write."""
    child = r'''
import threading
step, on_worker, W, real_replace, real_write, real_fsync, active, synced = sys.argv[3], sys.argv[4].endswith(("worker", "repeat")), mod._ConnectorLogWriter, os.replace, os.write, os.fsync, None, []
W._BACKGROUND_ROTATION_MIN_BYTES, W._BACKGROUND_ROTATION_HEADROOM = 0, 1024
real_manifest, real_stage, real_adopt, real_finish = W._write_migration_manifest, W._stage_rotation_copy, W._adopt_rotated_identities, W._finish_rotation
real_sidecar, real_record, real_drop, released, appended = W._prepare_rotation_sidecar, W._write_rotation_record, W._drop_rotation_journal, threading.Event(), threading.Event()
real_ftruncate, wrote = os.ftruncate, []  # wrote: the active's in-place rewrite has begun writing
def at(name, result=None):  # 191: a step meant for the worker thread ran on the caller
    return os._exit(191 if on_worker and threading.current_thread() is threading.main_thread() else 190) if step == name else result
def durable(self, fd):  # 192 otherwise: the record overwrote a sidecar not synced (bytes; off Windows, name) or not mode 0600
    return os.fstat(fd).st_ino in synced and (os.name == "nt" or os.stat(self._owner.lock_root).st_ino in synced and os.fstat(fd).st_mode & 0o777 == 0o600) or os._exit(192)
def settled():  # 193 otherwise: "swapped" was journaled before the active and (off Windows) the log directory were synced after the record
    return active in synced and (os.name == "nt" or os.stat(os.path.dirname(sys.argv[2])).st_ino in synced) or os._exit(193)
W._write_migration_manifest = lambda self, m, kind="migrate", create=False: (m.get("state") != "swapped" or settled()) and at(
    "after-create" if kind == "rotate" and create else "after-swapped" if m.get("state") == "swapped" else "", real_manifest(self, m, kind, create=create))
W._prepare_rotation_sidecar = lambda self, cut: synced.clear() or at("after-prealloc", real_sidecar(self, cut))
W._write_rotation_record = lambda self, context: durable(self, context["sidecar"]) and not synced.clear() and at("after-prepared", real_record(self, context))
W._finish_rotation = lambda self, context: (released.set(), on_worker and appended.wait(60), at("after-release"), real_finish(self, context))[-1]
W._drop_rotation_journal = lambda self, journal: at("after-journal-unlink", real_drop(self, journal))
os.fsync = lambda fd: synced.append(os.fstat(fd).st_ino) or real_fsync(fd)
os.fdatasync = lambda fd, real=getattr(os, "fdatasync", real_fsync): (wrote and os.fstat(fd).st_ino == active and at("after-overwrite"), synced.append(os.fstat(fd).st_ino), real(fd))[-1]
W._stage_rotation_copy = lambda self, *args: at("after-stage", real_stage(self, *args))
W._adopt_rotated_identities = lambda self, *args: at("after-rewrite") or real_adopt(self, *args)
os.replace = lambda source, destination, **kwargs: at({"c.log.3": "after-rename-1", "c.log.2": "after-rename-2", "c.log.1": "after-stage-publish"}.get(
    os.path.basename(destination)), real_replace(source, destination, **kwargs))
def write(fd, data):  # 194: the active's start was overwritten while it was longer and its own bytes were unsynced since the record
    if os.fstat(fd).st_ino == active:
        _ = wrote or os.fstat(fd).st_size <= len(data) or active in synced or os._exit(194)
        _ = step.startswith("emptied") and (real_ftruncate(fd, 0), step == "emptied-torn" and real_write(fd, data[:24]), os._exit(190))  # an older release's crash
        _ = at("before-overwrite"), step == "mid-overwrite" and (real_write(fd, data[:24]), at("mid-overwrite")), wrote.append(fd)
        synced[:] = [inode for inode in synced if inode != active]
    return real_write(fd, data)
def ftruncate(fd, length):  # 195: the active was cut while the bytes written over it were unsynced
    _ = os.fstat(fd).st_ino == active and wrote and (active in synced or os._exit(195), at("before-truncate"), wrote.clear())
    return real_ftruncate(fd, length)
os.write, os.ftruncate, active = write, ftruncate, os.stat(sys.argv[2]).st_ino
writer = W(sys.argv[2], max_bytes=4096, backup_count=0 if sys.argv[4].endswith("alone") else 3)
for n in range(240, 440):
    after = released.is_set()  # the caller stays below the ceiling, so a "worker" row's worker swaps on its own thread
    _ = on_worker and writer._rotation_worker is not None and writer._active_bytes + 50 > 4096 and released.wait(60)
    writer.write(f"{n:05d}".ljust(49, "."))
    _ = print(n, flush=True), after and appended.set()  # its finish goes on once a line was written after its swap
'''
    lock_root = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT
    lines = [f"{n:05d}".ljust(49, ".").encode() + b"\n" for n in range(450)]
    # A forged tail refuses before recovery goes on; a torn or stale sidecar is absent, so the journal rolls back, unless swapped; "worker" rows
    # swap on the worker thread, which goes on to finish after lines are appended; "repeat" seeds an active beginning with its tail. The swap
    # rewrites the active in place: synced, overwritten from its start (24 bytes in: "mid"), synced, then cut. "later" starts read the log as
    # born later; "v5" rows recover an older release's journal, "emptied" its crash after it emptied the active; "again-" crashes recovery's rewrite.
    in_lock = ("after-prepared", "after-rename-1", "after-rename-2", "after-stage-publish", "before-overwrite", "mid-overwrite", "after-overwrite", "before-truncate", "after-rewrite")
    for step, extra in (("after-create", ""), ("after-stage", ""), ("after-prealloc", ""), ("after-prepared", "torn"), ("after-swapped", "torn"), ("after-rename-2", "unmarked"),
                        *(("after-prepared", f"stale-{key}") for key in ("generation", "transaction_nonce", "token", "kind", "list")), *((step, "") for step in in_lock),
                        ("after-journal-unlink", ""), ("after-prepared", "digest"), ("after-prepared", "length"), ("after-prepared", "version"), ("after-prepared", "v7"),
                        *((step, "later") for step in in_lock), *((step, "v5") for step in ("before-overwrite", "emptied", "emptied-torn", "after-rewrite", "after-swapped")),
                        *(("mid-overwrite", f"again-{again}") for again in in_lock[4:]), *(("emptied", f"v5-again-{again}") for again in ("before-overwrite", "mid-overwrite", "after-rewrite")),
                        *((step, "worker") for step in in_lock), ("after-prepared", "repeat"), ("after-release", "worker"), ("after-release", "v5-worker"),
                        ("after-swapped", ""), ("after-swapped", "torn-alone"), ("mid-overwrite", "alone"), ("after-swapped", "torn-short"), ("after-swapped", "reused"),
                        ("after-stage-publish", "reused-absent"), ("after-stage-publish", "torn-absent"), ("after-stage-publish", "torn-tail-absent"),
                        ("mid-overwrite", "torn-prefix"), ("after-overwrite", "torn-prefix"), ("after-overwrite", "absent"), ("mid-overwrite", "torn-longer"),
                        ("after-rename-2", "directory"), ("mid-overwrite", "directory"), ("after-rename-2", "reused-directory-absent"),
                        *((step, extra) for step in (*in_lock, "after-release", "after-swapped") for extra in ("torn-active", "foreign-c.log", "foreign-c.log.1"))):
        case, rolled_back, backups = Path(tmp) / f"{step}-{extra}", step == "after-prealloc" or extra == "torn" and step != "after-swapped" or extra.startswith("stale"), 3 - 3 * extra.endswith("alone")
        case.mkdir()
        slots = [case / name for name in ("c.log.3", "c.log.2", "c.log.1", "c.log")]
        if "directory" in extra:  # a directory at .1: .2 gets the stage
            slots.pop(2).mkdir()
            (case / "c.log.1" / "kept").write_bytes(b"KEPT\n")
        for index, slot in [*enumerate(slots, 4 - len(slots))][3 - backups:]:
            slot.write_bytes(b"".join(lines[60 * index:60 * index + 60] if index < 3 or extra != "repeat" else lines[241:261] + lines[200:240]))
        done = int(_run_child(child, slots[-1], step, extra, code=190, text=True).stdout.split()[-1])
        # Publishing the stage appends no record of its own: the swap's one in-lock record goes to the sidecar.
        assert step not in in_lock[3:] or "prepared" not in [r["state"] for r in _journal_records(next(lock_root.glob("*.rotate.json")))], step
        if "v5" in extra:  # every record and the sidecar as version 5, from a journal this release wrote as version 6
            journal, sidecar = next(lock_root.glob("*.rotate.json")), next(lock_root.glob("*.rotate.swap"))
            assert {record["version"] for record in _journal_records(journal)} == {6}, step
            journal.write_bytes(b"".join(json.dumps({**record, "version": 5}).encode() + b"\n" for record in _journal_records(journal)))
            payload = json.dumps({**json.loads((saved := sidecar.read_bytes())[40:40 + int.from_bytes(saved[:8], "big")]), "version": 5}).encode()
            sidecar.write_bytes(len(payload).to_bytes(8, "big") + hashlib.sha256(payload).digest() + payload)
        assert "again-" not in extra or _run_child(child, slots[-1], extra.split("again-")[1], "again", code=190, text=True).stdout == "", ("again crashed outside recovery", step, extra)
        if extra in ("digest", "length", "version", "v7", "unmarked", "torn") or extra.startswith("stale"):
            sidecar, journal = next(lock_root.glob("*.rotate.swap")), next(lock_root.glob("*.rotate.json"))
            saved, kept, tail = sidecar.read_bytes(), journal.read_bytes(), slots[-1].read_bytes().ljust(4097, b"x")
            record = json.loads(saved[40:40 + int.from_bytes(saved[:8], "big")])
            # Each forgery fails one check alone: the real tail in a version 4 record or under a wrong digest,
            # or a tail the active begins with that is longer than max_bytes.
            if extra in ("version", "v7"):  # appended to the journal, which the version 6 sidecar then no longer matches
                record["version"] = 4 if extra == "version" else 7
            elif extra == "digest":
                record["destinations"][-1]["tail_sha256"] = "0" * 64
            elif extra == "unmarked":  # its temp deleted, a stage still unmarked refuses, as one marked separately at publish was
                record["destinations"][-2] = {k: v for k, v in record["destinations"][-2].items() if not k.startswith("publish_")}
                Path(record["destinations"][-2]["temporary"]).unlink()
            elif extra.startswith("stale"):  # a whole record of another generation, kind or shape
                record = [record] if extra == "stale-list" else {**record, extra[6:]: "0" * 32}
            elif extra != "torn":  # a torn record keeps its length and fails its digest
                record["destinations"][-1].update(tail=base64.b64encode(tail).decode(), tail_sha256=hashlib.sha256(tail).hexdigest())
            payload = json.dumps(record).encode()
            if extra in ("version", "v7"):
                journal.write_bytes(kept + payload + b"\n")
            else:
                sidecar.write_bytes(len(payload).to_bytes(8, "big") + (bytes(32) if extra == "torn" else hashlib.sha256(payload).digest()) + payload)
            if not rolled_back:
                with _refuses(f"recovery accepted a rotation journal failing its {extra} check") as caught:
                    _restart(slots[-1], 4096, 3)
                assert str(caught[0]).endswith({"unmarked": "has no staged replacement", "torn": "its swapped marker has no usable sidecar record", "v7": "unsupported connector log journal version"}.get(extra, "")), caught
                _ = sidecar.write_bytes(saved), journal.write_bytes(kept)
        elif extra.startswith(("torn-", "foreign-", "reused")):  # power loss tears the active, or a file is put at a slot, after the crash
            foreign, victim, aside = extra.startswith("foreign"), case / (extra[8:] if extra.startswith("foreign") else "c.log"), case / "aside"
            saved, _ = (victim.read_bytes(), foreign and os.replace(victim, aside)) if victim.exists() else (b"", None)
            _ = extra.endswith("-absent") and slots[-2].unlink()  # the newest backup deleted: the active holds the only copy of its bytes
            victim.write_bytes(crafted := b"FOREIGN\n" if foreign or extra.startswith("reused") else saved[:16] if extra == "torn-short" else saved[:-2] + b"x\n" if extra == "torn-tail-absent" else saved[:(cut := slots[2].stat().st_size) - 16] + b"x" * 16 + saved[cut:] if extra == "torn-prefix" else saved + b"x" if extra == "torn-longer" else b"x" * 16 + saved[16:])
            # A torn active refuses; "reused" writes foreign bytes into the owned inode, as a new file reusing its number holds them;
            # a foreign active at another inode is opened as a fresh log, its journal its own.
            with contextlib.nullcontext() if extra == "foreign-c.log" else _refuses(f"recovery accepted a {extra} slot after {step}"):
                _restart(slots[-1], 4096, backups)
            assert victim.read_bytes() == crafted and (extra != "foreign-c.log" or any(lock_root.glob("*.rotate.json"))), (step, extra)  # never written through
            _ = (victim.unlink(), aside.exists() and os.replace(aside, victim)) if foreign else victim.write_bytes(saved)
        elif extra == "later":  # read as born later in its generation: the start keeps the journal by the active's bytes alone, then recovers
            first, rest = (journal := next(lock_root.glob("*.rotate.json"))).read_bytes().split(b"\n", 1)
            journal.write_bytes(json.dumps({**json.loads(first), "birth": [1, 7], "held": False}).encode() + b"\n" + rest)
            m, kept = _mod(), []
            with _patched(m._StaleJournals, _file_birth=staticmethod(lambda fd, stat_result: [2, 7])), _patched(m._ConnectorLogWriter, _holds_journaled=lambda self, path, real=m._ConnectorLogWriter._holds_journaled, kept=kept: kept.append(real(self, path)) or kept[-1]):
                m._ConnectorLogWriter(slots[-1], max_bytes=4096, backup_count=backups).close()
            assert kept == [True], (step, kept)
        elif extra == "absent":  # .1 moved away mid-rewrite: no whole copy of the prefix is left, so the start refuses, writing nothing, until it returns
            saved, _ = slots[-1].read_bytes(), os.replace(slots[2], aside := case / "aside")
            with _refuses(f"recovery took a {step} active for complete with its .1 gone") as caught:
                _restart(slots[-1], 4096, backups)
            assert "destination content changed" in str(caught[0]) and slots[-1].read_bytes() == saved, caught
            os.replace(aside, slots[2])
        _restart(slots[-1], 4096, backups)
        assert not rolled_back or slots[2].read_bytes() == b"".join(lines[120:180]), step  # no slot moved
        if extra == "repeat":  # the prefix moved to .1 and the active holds only the tail, a run of lines 241 on
            tail = slots[-1].read_bytes()
            assert slots[2].read_bytes() == b"".join(lines[241:261] + lines[200:241]) and tail and b"".join(lines[241:]).startswith(tail), step
            assert _hidden(case) == [] and not list(lock_root.glob("*.rotate.*")), step
            continue
        window = [int(line[:5]) for slot in slots if slot.exists() for line in slot.read_bytes().splitlines()]
        assert window == list(range(window[0], window[0] + len(window))) and window[-1] >= done, (step, window, done)
        with contextlib.closing(_mod()._ConnectorLogWriter(slots[-1], max_bytes=4096, backup_count=3)) as writer:
            writer.write(lines[window[-1] + 1].decode()[:-1])
        assert slots[-1].read_bytes().endswith(lines[window[-1] + 1]) and all(slot.stat().st_size <= 4096 for slot in slots if slot.exists()), step
        assert _hidden(case) == [] and not list(lock_root.glob("*.rotate.*")), (step, _hidden(case))
        assert "directory" not in extra or (case / "c.log.1" / "kept").read_bytes() == b"KEPT\n", step


def test_connector_log_rotation_recovery_rehashes_the_prefix_it_checks_an_overwritten_head_against(tmp):
    """The .1 bytes recovery reads to check an overwritten head still hash to the journaled prefix."""
    (backup := Path(tmp) / "c.log.1").write_bytes(b"line\n")
    writer, holder = _mod()._ConnectorLogWriter, ({"destination": backup, "sha256": hashlib.sha256(b"line\n").hexdigest()}, "complete")
    assert writer._held_prefix(writer, holder) == b"line\n" and backup.write_bytes(b"LINE\n") == 5
    with _refuses("a changed .1 was taken for the journaled prefix"):
        writer._held_prefix(writer, holder)


def test_connector_log_background_rotation_keeps_order_and_the_ceiling(tmp):
    """Lines appended while the worker copies the prefix keep their order under the ceiling; close() joins the worker."""
    m, errors, waits = _mod(), [], []
    W, path = m._ConnectorLogWriter, Path(tmp) / "bg" / "bg.log"
    path.parent.mkdir()
    slots = [path.with_name("bg.log.2"), path.with_name("bg.log.1"), path]
    lines = [f"{n:04d}".ljust(31, "-").encode() + b"\n" for n in range(73)]
    cut = next(32 * n for n in range(40) if 32 * n + 32 > 1024 - 256)
    appended, held = threading.Event(), threading.Event()
    real_read, real_stage, real_await = W._read_rotation_prefix, W._stage_rotation_copy, W._await_rotation_worker
    # A worker reads the prefix once lines past the cut are in the file, and stages it at the caller's backpressure.

    def worker_waits(event):  # the caller never waits, so a mutant rotating synchronously fails instead of hanging
        return threading.current_thread() is threading.main_thread() or event.wait()
    with _patched(W, _BACKGROUND_ROTATION_MIN_BYTES=1024, _BACKGROUND_ROTATION_HEADROOM=256,
                  _read_rotation_prefix=lambda self, *args: worker_waits(appended) and real_read(self, *args),
                  _stage_rotation_copy=lambda self, *args: worker_waits(held) and real_stage(self, *args),
                  _await_rotation_worker=lambda self: waits.append(self._active_bytes) or held.set() or real_await(self)), \
            _patched(threading, excepthook=lambda args: errors.append(args.exc_value)):
        writer = W(path, max_bytes=1024, backup_count=2)
        try:
            for index, line in enumerate(lines):
                if index == 49:  # the second rotation swaps on the worker thread while the caller stays out
                    worker, _ = writer._rotation_worker, held.set()
                    worker.join()
                if index in (40, 49):  # a caller swap, then a worker swap, each leaving no worker registered
                    assert b"".join(slot.read_bytes() for slot in slots if slot.exists()) == b"".join(lines[:index])
                    first = 0 if index == 40 else cut // 32  # both cuts fall 768 bytes into their active
                    assert slots[1].read_bytes() == b"".join(lines[first:first + cut // 32]), index
                    assert writer._rotation_worker is None and len(waits) == 1, waits
                    held.clear()
                writer.write(line.decode()[:-1])
                if path.stat().st_size > cut:
                    appended.set()
                assert all(slot.stat().st_size <= 1024 for slot in slots if slot.exists()), index
            worker = writer._rotation_worker
            real_join, worker.join = worker.join, lambda *args: held.set() or real_join(*args)
            writer.close()
            assert errors == [] and not worker.is_alive(), errors
            assert slots[1].read_bytes() == b"".join(lines[24:48]) and path.read_bytes() == b"".join(lines[48:])
            assert _hidden(path.parent) == [] and not list(m._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.rotate.*"))
            for name, evicts in (("nt", False), (os.name, hasattr(os, "posix_fadvise"))):  # Windows refuses os.replace over an open file
                with _patched(os, name=name):
                    assert ((fd := writer._hold_oldest_backup()) is not None) == evicts and (fd is None or os.close(fd) is None), name
            if os.name != "nt":  # a symlink at the slot fails the open (ELOOP), which must not escape the worker before it signals the stage
                assert (slots[0].unlink(), slots[0].symlink_to(slots[1]), writer._hold_oldest_backup())[2] is None
            if hasattr(os, "posix_fadvise"):  # a directory at the slot is not in the window: the next slot is the oldest
                _ = slots[0].unlink(), slots[0].mkdir()
                assert os.path.samestat(os.fstat(fd := writer._hold_oldest_backup()), slots[1].stat()) and os.close(fd) is None
            writer._rotation_worker = threading.Thread(target=print)
            for call in (lambda: writer._write_migration_temp(b"x", None), lambda: writer._adopt_rotated_identities({})):
                with _refuses("the caller staged or adopted beside a running worker", AssertionError):
                    call()
            # No worker starts below the minimum limit, nor once close() has set the stop flag.
            for minimum, stopped in ((1025, False), (1024, True)):
                with _patched(W, _BACKGROUND_ROTATION_MIN_BYTES=minimum), contextlib.closing(W(path.with_name(f"{minimum}.log"), max_bytes=1024)) as small:
                    small._rotation_stop = stopped
                    for line in lines[:30]:
                        small.write(line.decode()[:-1])
                        assert small._rotation_worker is None, minimum
            # The next rotation, or close(), joins a worker still finishing after its swap: here the finish goes on only once joined.
            go, entered, done = threading.Event(), threading.Event(), []
            with _patched(W, _finish_rotation=lambda self, context, real=W._finish_rotation: (entered.set(), go.wait(60), real(self, context), done.append(1))):
                for joins in ("write", "close"):
                    late, _ = W(path.with_name(f"{joins}.log"), max_bytes=1024), (go.clear(), entered.clear(), done.clear())
                    while late._rotation_worker is None:
                        late.write(lines[0].decode()[:-1])
                    assert entered.wait(60) and (finishing := late._rotation_finishing) is not None, "the worker never swapped on its own"
                    finishing.join = lambda *args, real=finishing.join: go.set() or real(*args)
                    _ = joins == "write" and [late.write(line.decode()[:-1]) for line in lines if not done]
                    late.close()
                    assert done and not list(m._ConnectorOwnership._IDENTITY_LOCK_ROOT.glob("*.rotate.*")), f"{joins}: no wait for the finish"
        finally:
            appended.set()
            held.set()


def test_a_background_rotation_failure_is_reported_on_the_next_write(tmp):
    """A worker's failure raises once, from the next write or, when it escapes before the stage, from the first write at the ceiling;
    that write appends nothing, and logging then recovers, after a swapped slot once the swap is undone."""
    m, log, case, locked, release, staged, held, opens = _mod(), [], {}, threading.Event(), threading.Event(), threading.Event(), set(), []
    W, own = m._ConnectorLogWriter, m._ConnectorOwnershipError
    real = {name: getattr(W, name) for name in ("_stage_rotation_copy", "_publish_rotation_slot", "_adopt_rotated_identities", "_prepare_rotation_sidecar",
                                                "_write_rotation_record", "_drop_rotation_journal", "_hold_oldest_backup", "_start_rotation_worker", "_rotate", "_recover_and_open")}
    real = {"_publish_in_place": lambda self, *args, publish=W._publish_in_place, **kwargs: publish(*args, **kwargs), **real}  # a static method

    def seam(name):  # the row's fault fires once: on the worker, or on the caller swapping at the ceiling
        def wrapped(self, *args, **kwargs):
            error, worker = case["error"], threading.current_thread() is not threading.main_thread()
            if name == "_stage_rotation_copy" and worker and len(case["refused"]) > 7:  # the caller swaps at the ceiling
                assert case["ceiling"].wait(60), "the caller never reached the ceiling"
            if name == case["seam"] and not case["fired"] and (worker or case["ceiling"].is_set()):
                case["fired"] = True
                if isinstance(error, BaseException):
                    raise error
                if error == "fork":
                    assert staged.wait(60), "the fork row never released the stage"
                elif error.startswith("plant"):  # a foreign name at the sidecar's, linked to a file the rotation must not write
                    case["target"].write_bytes(b"FOREIGN\n")
                    _ = (os.symlink if error == "plant-symlink" and os.name != "nt" else os.link)(case["target"], self._rotation_sidecar(self._rotation_manifest_path()))
                else:  # a foreign file takes the victim's name
                    os.replace(case["path"].with_name(error), case["path"].with_name("aside"))
                    case["path"].with_name(error).write_bytes(b"FOREIGN\n")
            return real[name](self, *args, **kwargs)
        return wrapped

    def rotate(self):  # the SystemExit row's first synchronous rotation after the report then raises once
        real["_rotate"](self)
        log.append("rotate")
        if case.pop("sync fault", False):
            raise OSError("injected fault after a synchronous rotation")
    with _patched(W, _BACKGROUND_ROTATION_MIN_BYTES=0, _BACKGROUND_ROTATION_HEADROOM=16, _rotate=rotate, **{name: seam(name) for name in list(real)[:8]},
                  _recover_and_open=lambda self: real["_recover_and_open"](self) or log.append("recover"),
                  _await_rotation_worker=lambda self, wait=W._await_rotation_worker: case["ceiling"].set() or self._rotation_staged.wait(60) and wait(self),  # unsignalled: no swap
                  _start_rotation_worker=lambda self, cut: real["_start_rotation_worker"](self, cut) or log.append(self._rotation_worker)), \
            _patched(os, close=lambda fd, real=os.close: held.discard(fd) or real(fd),  # an fd on the oldest backup stays in `held` until closed; the worker's open is the eviction
                     open=lambda path, *args, real=os.open, **kw: (fd := real(path, *args, **kw), os.fspath(path).endswith("connector.log.2") and (held.add(fd), opens.append(threading.current_thread().name)))[0]):
        for row, (name, error, refused) in enumerate((("_stage_rotation_copy", OSError("injected stage fault"), "refused".ljust(15, "+")), ("_stage_rotation_copy", SystemExit("injected stage exit"), "refused"),
                                                      *(("_prepare_rotation_sidecar", plant, "refused") for plant in ("plant-symlink", "plant-hardlink")),
                                                      ("_hold_oldest_backup", ValueError("injected hold fault"), "refused".ljust(15, "+")),
                                                      ("_write_rotation_record", OSError("injected record fault"), "refused"), ("_drop_rotation_journal", OSError("injected fault after the swap"), "refused"),
                                                      ("_publish_rotation_slot", OSError("injected fault after the in-lock record"), "refused"), ("_adopt_rotated_identities", "connector.log.1", "refused"),
                                                      ("_start_rotation_worker", "start", ""),
                                                      *((seam_name, "connector.log", "refused".ljust(width, "+")) for seam_name in ("_adopt_rotated_identities", "_publish_in_place") for width in (15, 7)),
                                                      ("_stage_rotation_copy", "fork", ""))):
            if error == "fork" and not hasattr(os, "fork") or error == "connector.log" and os.name == "nt":  # these rows run last
                _util.skip("this platform cannot fork" if error == "fork" else "Windows refuses to rename the active while the worker reads it")
            case.update(seam=name, error=error, refused=refused, fired=False, ceiling=threading.Event(), path=Path(tmp) / f"row-{row}" / "connector.log", target=Path(tmp) / f"row-{row}" / "target")
            case["path"].parent.mkdir()
            writer, path, planted, _ = _filled(m, case["path"]), case["path"], str(error).startswith("plant"), log.clear()
            with contextlib.closing(writer), _patched(threading.Thread, start=mock.Mock(side_effect=RuntimeError("can't start new thread"))) if error == "start" else contextlib.nullcontext():
                writer.write("y" * 15)  # a synchronous rotation leaves 16 bytes, so the next record starts the worker
                writer.write("b" * 7)
                if error == "start":  # no thread starts: every write goes on, and the writer rotates synchronously at the ceiling
                    _ = [writer.write(f"{n:07d}") for n in range(9)]
                    assert log[:4] == ["rotate", None, "rotate", None] and b"".join(p.read_bytes() for p in reversed(_window(path))).endswith(b"".join(f"{n:07d}\n".encode() for n in range(9))) and all(p.stat().st_size <= LIMIT for p in _window(path)), log
                    continue
                if error == "fork":  # the worker stages, then waits on the lock another thread holds across the fork
                    holder = threading.Thread(target=lambda w=writer: w._thread_lock.acquire() and (locked.set(), release.wait(), w._thread_lock.release()))
                    worker, _ = log[1], holder.start()
                    try:
                        assert locked.wait(60) and not staged.set() and writer._rotation_staged.wait(60), "the worker never staged beside the held lock"
                        before, writer._rotation_error = [p.read_bytes() for p in _window(path)], OSError("the parent's unreported failure")
                        with warnings.catch_warnings(action="ignore"):
                            pid = os.fork()
                        if pid == 0:  # the child writes on a free lock with no worker or parent's error; a deadlock ends it at the alarm
                            signal.alarm(60)
                            try:
                                os._exit(3 if writer.write("child") or writer._rotation_worker or writer._rotation_context else 0)
                            finally:
                                os._exit(4)
                        assert (code := os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])) == 0 and [p.read_bytes() for p in _window(path)] == [before[0] + b"child\n", *before[1:]], code
                    finally:
                        _ = staged.set(), release.set()
                    worker.join(60)
                    assert not worker.is_alive() and path.read_bytes() == b"b" * 7 + b"\nchild\n", path.read_bytes()  # the parent's swap kept the child's line
                    continue
                stored = len(refused) > 7 or log[1].join(60) or writer._rotation_error or writer._rotation_finish_error  # the worker stores its failure, unless the caller reaps it at the ceiling
                assert len(refused) > 7 or not log[1].is_alive(), "the failed worker never finished"
                with _refuses(f"{name}: the write after a failed rotation was accepted", BaseException) as caught:  # SystemExit too
                    writer.write(refused)
                assert case["fired"] and (caught[0] is error if isinstance(error, BaseException) else isinstance(caught[0], FileExistsError if planted else own) or name == "_publish_in_place" and "changed before in-place publish" in str(caught[0])), (name, caught)
                assert len(refused) > 7 or caught[0] is stored, (name, caught, stored)  # the stored error itself, raised before any refusal
                assert b"refused" not in b"".join(p.read_bytes() for p in _window(path)), name
                assert name != "_write_rotation_record" or not writer._published_since_snapshot, name  # a failed record published nothing
                if isinstance(error, str) and not planted:  # after a failure on either thread, writes refuse while the swap lasts and are accepted once it is undone
                    with _refuses(f"{error}: a write was accepted into a swapped window", own) as caught:
                        writer.write("refused")
                    assert "was replaced while owned" in str(caught[0]) and "recover" not in log and writer._rotation_manifest_path().exists(), (caught, log)
                    assert path.with_name(error).read_bytes() == b"FOREIGN\n", name
                    os.replace(path.with_name("aside"), path.with_name(error))
                case["sync fault"], lost = isinstance(error, SystemExit), 1 if isinstance(error, SystemExit) else None
                for n in range(9):
                    with _refuses("the injected synchronous rotation fault was not raised", OSError) if n == lost else contextlib.nullcontext():
                        writer.write(f"{n:07d}")
                for thread in (entry for entry in log if not isinstance(entry, str)):
                    thread.join(60)
                window = b"".join(p.read_bytes() for p in reversed(_window(path)))
                stream = "".join([*(f"line {i:02d}\n" for i in range(12)), "y" * 15 + "\n", "b" * 7 + "\n", *(f"{n:07d}\n" for n in range(9) if n != lost)]).encode()
                assert not any(t.is_alive() for t in log if not isinstance(t, str)) and stream.endswith(window) and window.endswith(stream[-24:]), (name, window)
                # The write after the report recovers; no worker starts again until a synchronous rotation succeeds.
                assert [e if isinstance(e, str) else "start" for e in log][:5 + (lost or 0)] == ["rotate", "start", "recover", "rotate", *["rotate"] * (lost or 0), "start"], log
                assert not any(map(Path.exists, (j := writer._rotation_manifest_path(), writer._rotation_sidecar(j)))) and _hidden(path.parent) == [], _hidden(path.parent)
                assert not planted or case["target"].read_bytes() == b"FOREIGN\n", name  # refused, never written through, then swept
                assert not held and ("connector-log-rotation" in opens) == hasattr(os, "posix_fadvise"), (name, held, opens)  # closed after a stage failure and a rotation


def _migration_crashing_after_replace(count):
    """Return a child whose startup migration exits 119 just after its `count`th replace."""
    return rf'''
real_replace = os.replace
calls = [0]
def publish_then_crash(*args):
    real_replace(*args)
    calls[0] += 1
    if calls[0] == {count}:
        os._exit(119)
os.replace = publish_then_crash
mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2)
'''


def test_connector_log_migration_crash_loop_has_bounded_hidden_artifacts(tmp):
    """Repeated hard crashes do not accumulate migration temps unboundedly."""
    case = Path(tmp) / "crash-loop"
    case.mkdir()
    path = case / "loop.log"
    original = b"".join(f"{i:02d}\n".encode() for i in range(12))
    path.write_bytes(original)
    outcomes = []
    for _ in range(8):
        crashed = _run_child(_migration_crashing_after_replace(1), path)
        assert crashed.returncode in (0, 119), crashed.stderr
        outcomes.append(crashed.returncode)
        if crashed.returncode == 0:
            break
    assert outcomes.count(119) >= 2, outcomes

    # Three staged slot temps plus one durable journal are the fixed on-disk
    # budget; a crash loop must not grow this list.
    assert len(_hidden(case)) <= (2 + 1) + 1, _hidden(case)

    _restart(path, 16, 2)
    slots = [path.with_name("loop.log.2"), path.with_name("loop.log.1"), path]
    assert b"".join(slot.read_bytes() for slot in slots if slot.exists()) == original
    assert _hidden(case) == []


def test_connector_log_migration_uses_validated_payload_after_temp_rebound(tmp):
    """A staged pathname swap cannot publish foreign bytes into the active inode."""
    m, path = _mod(), Path(tmp) / "publish-rebound.log"
    original = b"".join(f"{i:02d}\n".encode() for i in range(12))
    path.write_bytes(original)

    rebound = []

    def replace_temp(temporary):
        _rebind(temporary, b"FOREIGN-PUBLISH")
        rebound.append(temporary)
        assert temporary.read_bytes() == b"FOREIGN-PUBLISH"

    with _after_staging(m, "_read_staged_payload", path, replace_temp) as swapped:
        m._ConnectorLogWriter(path, max_bytes=16, backup_count=2).close()

    assert swapped
    slots = [path.with_name("publish-rebound.log.2"), path.with_name("publish-rebound.log.1"), path]
    retained = b"".join(slot.read_bytes() for slot in slots if slot.exists())
    assert retained == original
    assert b"FOREIGN-PUBLISH" not in retained
    assert rebound[0].read_bytes() == b"FOREIGN-PUBLISH"


def test_connector_log_refuses_a_slot_swapped_between_its_check_and_its_publish(tmp):
    """A backup or staged temp rebound after validation, or an active rebound at its in-place open, refuses unwritten and keeps the journal."""
    m = _mod()
    for kind, seam, victim, backups in (("migrate", "_claim_staged_for_replace", "backup", 1), ("migrate", "_claim_staged_for_replace", "stage", 1),
                                        ("migrate", "_claim_staged_for_replace", "twin", 1), ("migrate", "_claim_staged_for_replace", "edited", 1),  # twin: another file of the staged bytes; edited: the staged file itself
                                        ("migrate", "open", "active", 1), ("migrate", "_read_staged_payload", "backup", 2),  # the last: at a start that finishes an older connector's
                                        ("rotate", "_claim_staged_for_replace", "backup", 2), ("rotate", "_claim_staged_for_replace", "stage", 1),
                                        ("rotate", "open", "active", 1)):
        path = Path(tmp) / f"{kind}-{seam}-{victim}" / "live.log"
        path.parent.mkdir()
        path.write_bytes(b"AAAAAAA\nBBBBBBB\nCCCCCCC\n" if kind == "migrate" else b"A" * 31)
        backup, external, lock_root = path.with_name("live.log.1"), path.with_name("external"), path.with_name("locks")
        external.write_bytes(foreign := b"BBBBBBB\n" if victim == "twin" else b"EXTERNAL-KEEP\n")

        def rebind(temporary, backup=backup, external=external, victim=victim):
            _ = temporary.write_bytes(b"EDITED!\n") if victim == "edited" else _rebind(*((backup, b"LIVE-CONCURRENT\n") if victim == "backup" else (temporary, None, external)))
        if seam == "_read_staged_payload":
            _run_child(OLDER + "older()\nos.replace = lambda *args, real=os.replace: (real(*args), os._exit(174))\nW(sys.argv[2], max_bytes=8, backup_count=2, lock_root=sys.argv[3])\n", path, lock_root, code=174)
        with _swap_on_open(m, path) if victim == "active" else _after_staging(m, seam, backup, rebind) as swapped:
            with _refuses(f"{kind} published over or from a rebound {victim} after {seam}"):
                with contextlib.closing(m._ConnectorLogWriter(path, max_bytes=8 if kind == "migrate" else 32, backup_count=backups, lock_root=lock_root)) as writer:
                    writer.write("x")
        assert swapped, (kind, seam, victim)
        assert external.read_bytes() == foreign, (kind, seam)
        if victim in ("stage", "twin", "edited"):
            assert not backup.exists(), (kind, seam)
        else:
            assert (path if victim == "active" else backup).read_bytes() == b"LIVE-CONCURRENT\n", (kind, victim)
        assert list(lock_root.glob(f"*.{kind}.json")), f"{kind} journal was discarded: {victim}"


def test_connector_log_an_unremovable_old_backup_fails_the_start_or_the_rotation(tmp):
    """Neither a backup beyond the configured count nor one a rotation drops is hidden when its removal fails."""
    m = _mod()
    W = m._ConnectorLogWriter
    for index, active, limit, backups, lines in ((3, b"active\n", 32, 1, ()), (2, b"", 8, 2, ("1234567", "next"))):
        path = Path(tmp) / f"{index}.log"
        path.write_bytes(active)
        (stale := path.with_name(f"{path.name}.{index}")).write_bytes(b"old\n")

        def deny(candidate, *args, real=W._unlink_if_identity, stale=stale, **kwargs):
            if candidate == stale:
                raise PermissionError("injected backup deletion failure")
            return real(candidate, *args, **kwargs)
        writer = W(path, max_bytes=limit, backup_count=backups) if lines else None  # only the start itself fails in the first row
        with _patched(W, _unlink_if_identity=staticmethod(deny)), _refuses(f".{index}: the deletion failure was swallowed", PermissionError) as failure:
            with contextlib.closing(writer or W(path, max_bytes=limit, backup_count=backups)) as writer:
                _ = [writer.write(line) for line in lines]
        assert "injected backup deletion failure" in str(failure[0]), index


def test_connector_log_preserves_symlink_target_and_bounded_metadata(tmp):
    """A bounded symlink target is not replaced or rewritten on open."""
    m, target = _mod(), Path(tmp) / "target.log"
    alias = Path(tmp) / "custom-alias.log"
    target.write_text("already bounded\n", encoding="utf-8")
    target.chmod(0o600)
    before = target.stat()
    alias.symlink_to(target)

    m._ConnectorLogWriter(alias, max_bytes=128, backup_count=2).close()

    after = target.stat()
    assert alias.is_symlink()
    assert alias.resolve() == target.resolve()
    assert after.st_ino == before.st_ino
    if _util.POSIX_MODES:
        assert after.st_mode & 0o777 == 0o600
    assert after.st_mtime_ns == before.st_mtime_ns


def test_connector_log_rotation_preserves_target_mode(tmp):
    """Rotating a custom target keeps its restrictive mode on the new active."""
    m, target = _mod(), Path(tmp) / "rotate-target.log"
    alias = Path(tmp) / "rotate-alias.log"
    target.write_text("", encoding="utf-8")
    target.chmod(0o600)
    alias.symlink_to(target)
    writer = m._ConnectorLogWriter(alias, max_bytes=8, backup_count=1)
    writer.write("1234567")
    writer.write("next")
    writer.close()
    if _util.POSIX_MODES:
        assert target.stat().st_mode & 0o777 == 0o600
        assert target.with_name("rotate-target.log.1").stat().st_mode & 0o777 == 0o600
    assert target.with_name("rotate-target.log.1").exists()


def test_connector_log_symlink_aliases_share_canonical_lock(tmp):
    """Aliases of one target cannot acquire independent ownership locks."""
    m, target = _mod(), Path(tmp) / "canonical.log"
    alias = Path(tmp) / "alias.log"
    alias.symlink_to(target)
    with contextlib.closing(m._ConnectorLogWriter(alias, max_bytes=32, backup_count=1)):
        with _refuses("symlink aliases acquired separate ownership locks"):
            m._ConnectorLogWriter(target, max_bytes=32, backup_count=1)


def test_connector_log_hardlink_aliases_share_ownership_across_processes(tmp):
    """Two writers using hard-link names contend on one inode ownership key."""
    m, target = _mod(), Path(tmp) / "inode-target.log"
    alias = Path(tmp) / "inode-alias.log"
    target.write_bytes(b"")
    os.link(target, alias)
    assert target.stat().st_ino == alias.stat().st_ino
    with _held_in_child(target, 1), _refuses("hard-link aliases acquired independent ownership"):
        m._ConnectorLogWriter(alias, max_bytes=32, backup_count=1)

    writer = m._ConnectorLogWriter(alias, max_bytes=32, backup_count=1)
    writer.write("after-release")
    writer.close()
    assert target.stat().st_ino == alias.stat().st_ino
    assert target.read_bytes() == alias.read_bytes()
    assert target.stat().st_size <= 32
    assert target.with_name("inode-target.log.1").exists() is False


def test_connector_log_hardlink_alias_stays_bounded_after_a_migration_or_a_rotation(tmp):
    """Either updates a shared active inode within its byte ceiling instead of orphaning its alias."""
    m = _mod()
    for name, seed, limit, lines in (("migration", b"historical status\n" * 20, 32, ()), ("rotation", b"", 8, ("1234567", "next"))):
        target, alias = Path(tmp) / f"{name}-target.log", Path(tmp) / f"{name}-alias.log"
        target.write_bytes(seed)
        os.link(target, alias)
        with contextlib.closing(m._ConnectorLogWriter(target, max_bytes=limit, backup_count=1)) as writer:
            _ = [writer.write(line) for line in lines]
        assert target.stat().st_ino == alias.stat().st_ino, name
        assert target.read_bytes() == alias.read_bytes(), name
        assert all(p.stat().st_size <= limit for p in (target, alias, target.with_name(f"{name}-target.log.1"))), name


def test_connector_log_fork_child_closes_inherited_descriptor(tmp):
    """A forked child must not keep the parent's lock alive after parent close."""
    if not hasattr(os, "fork"):
        return
    path = Path(tmp) / "fork.log"
    holder = r'''
import time
owner = mod._ConnectorOwnership(sys.argv[2])
ready_r, ready_w = os.pipe()
child = os.fork()
if child == 0:
    os.close(ready_r)
    time.sleep(3)
    os._exit(0)
os.close(ready_w)
os.write(ready_w, b"ready") if False else None
# The parent exits without unlocking; only the child can keep the inherited fd.
print("ready", flush=True)
os._exit(0)
'''
    proc = subprocess.Popen(_child_argv(holder, path), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        assert proc.wait(timeout=2) == 0
        _run_child("mod._ConnectorOwnership(sys.argv[2]).close()", path, code=0)
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_connector_log_close_releases_owner_when_handle_close_fails(tmp):
    """An active stream error cannot strand the connector log ownership lock."""
    m, path = _mod(), Path(tmp) / "close-error.log"
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
    real_handle = writer._fh

    class BrokenHandle:
        def close(self):
            raise RuntimeError("injected active close failure")

    with contextlib.closing(real_handle), _patched(writer, _fh=BrokenHandle()):
        with _refuses("active handle close failure was swallowed") as failure:
            writer.close()
        assert "injected active close failure" in str(failure[0])
        m._ConnectorOwnership(path).close()


def test_connector_log_constructor_preserves_migration_error_if_owner_close_fails(tmp):
    """A startup migration error remains the primary exception."""
    m, path = _mod(), Path(tmp) / "constructor-error.log"

    def fail_migration(self):
        raise ValueError("primary migration failure")

    def fail_close(self):
        raise RuntimeError("secondary ownership cleanup failure")

    with _patched(m._ConnectorLogWriter, _migrate_existing=fail_migration), \
            _patched(m._ConnectorOwnership, close=fail_close):
        with _refuses("migration failure was not raised", ValueError) as failure:
            m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
    assert "primary migration failure" in str(failure[0])


def test_connector_main_preserves_writer_failure_when_process_owner_close_fails(tmp):
    """Writer startup is primary; process-owner cleanup is secondary and attached."""
    m = _mod()

    class FailingOwner:
        def close(self):
            raise RuntimeError("secondary process-owner cleanup failure")

    class FailingWriter:
        def __init__(self, *args, **kwargs):
            raise ValueError("primary writer startup failure")

    class FakeDiscord:
        pass

    with _patched(m, _ConnectorOwnership=lambda *args, **kwargs: FailingOwner(), state_dir=lambda identity: Path(tmp), _ConnectorLogWriter=FailingWriter), _patched(sys.modules, discord=FakeDiscord()):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with _refuses("writer startup failure was not raised", ValueError) as failure:
                m.connector_main("identity", token="token", log_path=Path(tmp) / "writer.log", flavor="claude")
            exc = failure[0]
            assert "primary writer startup failure" in str(exc)
            context = repr(exc.__context__)
            notes = " ".join(getattr(exc, "__notes__", ()))
            assert "secondary process-owner cleanup failure" in context + notes
        assert "secondary process-owner cleanup failure" in stderr.getvalue()


def test_connector_startup_cleanup_preserves_original_and_releases_process_owner(tmp):
    """Startup cleanup attempts all releases and preserves the primary error."""
    m, state = _mod(), Path(tmp) / "state"
    state.mkdir()
    pidfile, path, writers = state / "connector.pid", Path(tmp) / "cleanup-startup.log", []

    class FailingWriter:
        def __init__(self, *args, **kwargs):
            self.inner = m._real_writer_for_test(*args, **kwargs)
            writers.append(self.inner)

        def write(self, line):
            return self.inner.write(line)

        def close(self):
            self.inner._owner.close()
            raise RuntimeError("injected writer cleanup failure")

    class ExplodingClient:
        def __init__(self, *args, **kwargs):
            raise ValueError("primary startup failure")

    fake_discord = types.SimpleNamespace(Intents=types.SimpleNamespace(default=types.SimpleNamespace), Client=ExplodingClient)
    with _patched(m, _real_writer_for_test=m._ConnectorLogWriter, state_dir=lambda identity: state,
                  sweep_status_plugin=lambda identity: None, _ConnectorLogWriter=FailingWriter), \
            _patched(sys.modules, discord=fake_discord):
        with _refuses("primary startup exception was not preserved", ValueError) as failure:
            m.connector_main("identity", claude_pid=os.getpid(), token="token", log_path=path, flavor="claude")
    assert "primary startup failure" in str(failure[0])
    writers[0].close()    # the injected close released only the owner; a traceback cycle holds the file
    m._ConnectorOwnership(pidfile).close()


def test_connector_shutdown_sweep_baseexception_does_not_skip_cleanup(tmp):
    """Shutdown sweep SystemExit/KeyboardInterrupt still releases all locks."""
    m, state = _mod(), Path(tmp) / "state"
    state.mkdir()
    pidfile = state / "connector.pid"
    path = Path(tmp) / "shutdown-sweep.log"

    class FakeClient:
        guilds = []
        user = None

        def __init__(self, *args, **kwargs):
            self.loop = types.SimpleNamespace(create_task=lambda task: task)

        def event(self, function):
            return function

        def is_closed(self):
            return True

        def run(self, *args, **kwargs):
            raise ValueError("primary connector failure")

    fake_discord = types.SimpleNamespace(Intents=types.SimpleNamespace(default=types.SimpleNamespace), Client=FakeClient)
    sweep_calls = []

    def sweep(identity):
        sweep_calls.append(identity)
        if len(sweep_calls) > 1:
            raise KeyboardInterrupt("injected shutdown sweep failure")

    with _patched(m, state_dir=lambda identity: state, sweep_status_plugin=sweep), \
            _patched(sys.modules, discord=fake_discord):
        with _refuses("shutdown sweep replaced the primary exception", ValueError) as failure:
            m.connector_main("identity", claude_pid=os.getpid(), token="token", log_path=path, flavor="claude")
    assert "primary connector failure" in str(failure[0])
    assert not pidfile.exists()
    assert len(sweep_calls) == 2
    m._ConnectorOwnership(pidfile).close()


def test_connector_stale_pid_startup_log_failure_closes_every_acquired_resource(tmp):
    """A stale-PID warning write failure still closes writer, lock, and pidfile."""
    m, state = _mod(), Path(tmp) / "stale-state"
    state.mkdir()
    pidfile = state / "connector.pid"
    path = Path(tmp) / "stale-startup.log"
    marker = Path(tmp) / "stale-startup.marker"
    old_process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    pidfile.write_text(str(old_process.pid), encoding="utf-8")
    child = r'''
import pathlib
import types
state = pathlib.Path(sys.argv[3])
marker = pathlib.Path(sys.argv[4])
class FailingWriter:
    def __init__(self, *args, **kwargs):
        self.closed = False
    def write(self, line):
        raise RuntimeError("first startup log write failure")
    def close(self):
        self.closed = True
        marker.write_text("closed", encoding="utf-8")
class FakeDiscord:
    pass
mod.state_dir = lambda identity: state
mod.sweep_status_plugin = lambda identity: None
mod._ConnectorLogWriter = FailingWriter
sys.modules["discord"] = FakeDiscord()
try:
    mod.connector_main("identity", token="token", log_path=sys.argv[2], flavor="claude")
except RuntimeError as exc:
    previous = marker.read_text(encoding="utf-8") if marker.exists() else ""
    marker.write_text(previous + "|" + str(exc), encoding="utf-8")
'''
    try:
        _run_child(child, path, state, marker, code=0, text=True)
    finally:
        old_process.terminate()
        try:
            old_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            old_process.kill()
            old_process.wait(timeout=5)
    assert marker.read_text(encoding="utf-8") == "closed|first startup log write failure"
    assert not pidfile.exists()
    m._ConnectorOwnership(pidfile).close()


def test_connector_live_legacy_pid_exit_closes_process_owner(tmp):
    """The live legacy-PID early exit releases its process-owner lease."""
    m, state = _mod(), Path(tmp) / "live-legacy-state"
    state.mkdir()
    pidfile = state / "connector.pid"
    pidfile.write_text(str(os.getpid() + 1), encoding="utf-8")
    path = Path(tmp) / "live-legacy.log"
    closes = []

    class TrackingOwner:
        def __init__(self, *args, **kwargs):
            return None

        def close(self):
            closes.append("closed")

    with _patched(m, _ConnectorOwnership=TrackingOwner, state_dir=lambda identity: state,
                  pid_alive=lambda pid: True, is_connector_process=lambda pid, identity: True), \
            _patched(sys.modules, discord=types.SimpleNamespace()):
        with _refuses("live legacy PID did not exit", SystemExit) as failure:
            m.connector_main("identity", token="token", log_path=path, flavor="claude")
    assert failure[0].code == 1
    assert closes == ["closed"]


def test_connector_log_malformed_history_is_bounded_with_replacement(tmp):
    """Malformed historical bytes become valid UTF-8 replacement records."""
    m, path = _mod(), Path(tmp) / "malformed.log"
    original = b"good\n\xff\xfe\xfd\n" * 5
    path.write_bytes(original)
    m._ConnectorLogWriter(path, max_bytes=8, backup_count=2).close()
    files = [path.with_name("malformed.log.2"), path.with_name("malformed.log.1"), path]
    assert all(p.stat().st_size <= 8 for p in files if p.exists())
    raw = b"".join(p.read_bytes() for p in files if p.exists())
    assert raw.decode("utf-8")
    assert "\ufffd" in raw.decode("utf-8")


def test_bounded_byte_chunks_fail_instead_of_emitting_invalid_utf8(tmp):
    """A byte cap smaller than one code point fails cleanly, never corrupts UTF-8."""
    m = _mod()
    raw = "🙂".encode("utf-8")
    try:
        chunks = list(m._ConnectorLogWriter._bounded_byte_chunks(raw, 2))
    except ValueError:
        return
    assert b"".join(chunks) == raw
    assert all(chunk.decode("utf-8") for chunk in chunks)


def test_connector_log_count_decrease_removes_old_backups(tmp):
    """A count decrease removes numeric history beyond the new count."""
    m, path = _mod(), Path(tmp) / "decrease.log"
    path.write_text("active\n", encoding="utf-8")
    before = path.stat()
    path.with_name("decrease.log.1").write_text("one\n", encoding="utf-8")
    path.with_name("decrease.log.2").write_text("two\n", encoding="utf-8")
    path.with_name("decrease.log.3").write_text("three\n", encoding="utf-8")
    m._ConnectorLogWriter(path, max_bytes=10, backup_count=1).close()
    assert not path.with_name("decrease.log.2").exists()
    assert not path.with_name("decrease.log.3").exists()
    assert path.with_name("decrease.log.1").read_text(encoding="utf-8") == "one\n"
    assert path.read_text(encoding="utf-8") == "active\n"
    assert path.stat().st_ino == before.st_ino


def test_connector_log_an_old_backup_swapped_before_its_removal_is_kept(tmp):
    """A start with fewer backups, a migration and a rotation each keep a file put at a slot after they observed it, and the journal of their transaction."""
    m = _mod()
    W, lock_root = m._ConnectorLogWriter, m._ConnectorOwnership._IDENTITY_LOCK_ROOT
    for owner, seam, active, index, limit, backups, kind in ((W, "_window_is_bounded", b"active\n", 3, 32, 1, None), (m.os, "replace", b"active\n" * 8, 3, 10, 1, "migrate"),
                                                             (W, "_write_migration_manifest", b"A" * 31, 2, 32, 2, "rotate")):
        path, swapped = Path(tmp) / f"{seam}.log", threading.Event()
        path.write_bytes(active)
        slot = path.with_name(f"{path.name}.{index}")
        _ = kind != "rotate" and slot.write_bytes(b"old\n")  # a rotation's is empty

        def then_swap(*args, real=getattr(owner, seam), rotates=kind == "rotate", slot=slot, swapped=swapped, **kwargs):  # once; a rotation's, after its journal names the slots
            result = real(*args, **kwargs)
            if not swapped.is_set() and (not rotates or kwargs.get("kind") == "rotate" and args[1].get("state") == "prepared"):
                swapped.set()
                _rebind(slot, b"FOREIGN\n")
            return result
        with _patched(owner, **{seam: then_swap}), _refuses(f"{seam}: a rebound slot was silently removed"):
            with contextlib.closing(W(path, max_bytes=limit, backup_count=backups)) as writer:
                writer.write("x")
        assert swapped.is_set(), seam
        assert slot.read_bytes() == b"FOREIGN\n", seam
        assert kind is None or list(lock_root.glob(f"*.{kind}.json")), f"{kind} journal was discarded"


def test_connector_log_journal_hardlink_swap_never_writes_external_inode(tmp):
    """A journal replacement cannot redirect manifest appends externally."""
    m, path = _mod(), Path(tmp) / "journal-hardlink-swap.log"
    path.write_bytes(b"history\n" * 8)
    external = Path(tmp) / "external-journal-owner.log"
    external.write_bytes(b"EXTERNAL-JOURNAL-KEEP\n")
    real_write = m._ConnectorLogWriter._write_migration_manifest
    swapped = []

    def write_then_swap(self, manifest, kind="migrate", **kwargs):
        result = real_write(self, manifest, kind=kind, **kwargs)
        if kind == "migrate" and not kwargs.get("create") and not swapped:
            swapped.append(True)
            _rebind(self._migration_manifest_path(), link=external)
        return result

    with _patched(m._ConnectorLogWriter, _write_migration_manifest=write_then_swap):
        with _refuses("journal hard-link replacement was accepted"):
            m._ConnectorLogWriter(path, max_bytes=8, backup_count=1)

    assert swapped
    assert external.read_bytes() == b"EXTERNAL-JOURNAL-KEEP\n"


def test_connector_log_failed_staging_key_cleanup_preserves_rebound_path(tmp):
    """A failed key write cannot remove a replacement at the key pathname."""
    m, path = _mod(), Path(tmp) / "failed-staging.key"
    original_write = m.os.write
    swapped = []

    def write_then_replace(fd, data):
        if not swapped:
            swapped.append(True)
            _rebind(path, b"FOREIGN-STAGING-KEY")
            raise OSError("injected staging key write failure")
        return original_write(fd, data)

    with _patched(m.os, write=write_then_replace):
        with _refuses("staging key write failure was swallowed", OSError) as failure:
            m._ConnectorLogWriter._create_staging_key(path)
    assert "injected staging key write failure" in str(failure[0])
    assert swapped
    assert path.exists(), "failed key cleanup removed the rebound pathname"
    assert path.read_bytes() == b"FOREIGN-STAGING-KEY"


def test_connector_log_failed_staging_temp_cleanup_preserves_rebound_path(tmp):
    """A failed temp write cannot remove a replacement at the temp pathname."""
    if os.name == "nt":
        _util.skip("the rebinding this checks is a rename over a file the "
                   "writer holds open, which Windows refuses")
    m = _mod()
    real_write, staged, failed = os.write, [], []

    def claim_then_replace(name, *args):
        staged.append(os.stat(name).st_ino)
        _rebind(Path(name), b"FOREIGN-STAGING-TEMP")

    def fail_staged_write(fd, data):
        if staged and os.fstat(fd).st_ino == staged[0]:
            failed.append(fd)
            raise OSError("injected staging temp write failure")
        return real_write(fd, data)

    writer = m._ConnectorLogWriter(Path(tmp) / "failed-staging-temp.log", max_bytes=32, backup_count=1)
    temporary = writer._owned_temp_path("migrate", 0)
    with contextlib.closing(writer), _patched(writer, _staging_claim_callback=claim_then_replace):
        with _patched(m.os, write=fail_staged_write), _refuses("temp failure was swallowed", OSError) as failure:
            writer._write_migration_temp(b"payload", None, name=temporary)
    assert "injected staging temp write failure" in str(failure[0]) and failed
    assert temporary.read_bytes() == b"FOREIGN-STAGING-TEMP", "temp cleanup removed the rebound path"


def test_connector_log_record_boundaries_add_no_rollover_and_no_blank_line(tmp):
    """A record exactly equal to the byte limit stays in the active; embedded newlines are emitted once, one terminator per physical line."""
    for name, line, slots in (("boundary", "abc", [b"abc\n"]), ("embedded", "ab\nc", [b"ab\n", b"c\n"])):
        path = Path(tmp) / f"{name}.log"
        with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=4, backup_count=2)) as writer:
            writer.write(line)
        assert [slot.read_bytes() for slot in reversed(_window(path))] == slots, name


def test_connector_log_ownership_uses_windows_byte_lock_api(tmp):
    """The Windows source path uses a CRT byte lock and releases it cleanly."""
    m, path = _mod(), Path(tmp) / "windows-owned.log"
    with _fake_windows(m):
        with contextlib.closing(m._ConnectorOwnership(path)):
            with _refuses("Windows byte lock admitted a second owner", m._OwnershipContendedError):
                m._ConnectorOwnership(path)
        m._ConnectorOwnership(path).close()


def test_connector_log_windows_does_not_lock_active_inode_or_prefix_nul(tmp):
    """Windows ownership uses interlocks, never a byte lock on the active log."""
    m, path = _mod(), Path(tmp) / "windows-active.log"
    seen = []

    def probe(fd):
        try:
            name = Path(os.readlink(f"/proc/self/fd/{fd}")).resolve()
        except (FileNotFoundError, OSError):
            name = None
        seen.append(name)
        if name == path.resolve():
            raise AssertionError("active log must not use a CRT byte lock")

    with _fake_windows(m, probe):
        writer = m._ConnectorLogWriter(path, max_bytes=8, backup_count=1)
        assert path.read_bytes() == b""
        writer.close()
    assert path.resolve() not in seen


def test_connector_log_sidecar_rejects_windows_link_and_replacement_targets(tmp):
    """Sidecar locks never follow links/reparses or replacement identities."""
    m = _mod()
    old_linklike = m._linklike
    owner = object.__new__(m._ConnectorOwnership)
    owner._windows = True
    with _fake_windows(m), _patched(m, _linklike=old_linklike):
        external = Path(tmp) / "sidecar-external.bin"
        external.write_bytes(b"EXTERNAL-SIDECAR\n")

        symlink = Path(tmp) / "symlink.lock"
        symlink.symlink_to(external)
        with _refuses("Windows sidecar symlink was followed"):
            owner._lock_sidecar(symlink)
        assert external.read_bytes() == b"EXTERNAL-SIDECAR\n"

        reparse = Path(tmp) / "reparse.lock"
        reparse.write_bytes(b"REPARSE-KEEP")
        m._linklike = lambda candidate: (Path(candidate) == reparse or old_linklike(candidate))
        with _refuses("Windows reparse sidecar was adopted"):
            owner._lock_sidecar(reparse)
        assert reparse.read_bytes() == b"REPARSE-KEEP"
        m._linklike = old_linklike

        hardlink = Path(tmp) / "hardlink.lock"
        os.link(external, hardlink)
        with _refuses("Windows hard-linked sidecar was adopted"):
            owner._lock_sidecar(hardlink)
        assert external.read_bytes() == b"EXTERNAL-SIDECAR\n"

        if os.name == "nt":
            # The arms above all hold on Windows. This one does not: it swaps
            # the entry while the code has it open, and Windows refuses that
            # rename outright, so the swap the assertion checks for never
            # happens. Everything after it here models the same open-file
            # rebinding.
            return
        replacement = Path(tmp) / "replacement.lock"
        replacement.write_bytes(b"")
        foreign = Path(tmp) / "replacement-foreign.bin"
        foreign.write_bytes(b"FOREIGN-REPLACEMENT\n")
        real_open = m.os.open
        swapped = []

        def open_then_replace(name, flags, *args):
            fd = real_open(name, flags, *args)
            if Path(name) == replacement and not swapped:
                swapped.append(True)
                os.replace(foreign, replacement)
            return fd

        with _patched(m.os, open=open_then_replace):
            with _refuses("Windows sidecar replacement was accepted"):
                owner._lock_sidecar(replacement)
        assert swapped
        assert replacement.read_bytes() == b"FOREIGN-REPLACEMENT\n"

        posix = Path(tmp) / "posix-existing.lock"
        posix.write_bytes(b"PRESERVE-ME")
        owner._windows = False
        handle = owner._lock_sidecar(posix)
        owner._release_handle(handle)
        assert posix.read_bytes() == b"PRESERVE-ME"


def test_connector_log_windows_hardlink_aliases_share_identity_lock(tmp):
    """Windows identity probing makes hard-link aliases contend safely."""
    m, target = _mod(), Path(tmp) / "windows-inode-target.log"
    alias = Path(tmp) / "windows-inode-alias.log"
    target.write_bytes(b"")
    os.link(target, alias)
    assert target.stat().st_ino == alias.stat().st_ino
    with _fake_windows(m), contextlib.closing(m._ConnectorOwnership(target, lock_inode=True)):
        with _refuses("Windows hard-link aliases bypassed the identity interlock"):
            m._ConnectorOwnership(alias, lock_inode=True)


def test_connector_log_hardlink_recovery_is_filename_order_independent(tmp):
    """Journal recovery through a hard-link alias resumes the original generation, locking aliases in either filename order."""
    original = b"".join(f"{i:02d}\n".encode() for i in range(12))
    scenarios = (("target-to-alias", "a-target.log", "z-alias.log"), ("alias-to-target", "z-alias.log", "a-target.log"), ("same-name-control", "a-target.log", "a-target.log"))
    for name, crash_name, restart_name in scenarios:
        (case := Path(tmp) / name).mkdir()
        crash_path, restart_path = case / crash_name, case / restart_name
        crash_path.write_bytes(original)
        if restart_path != crash_path:
            os.link(crash_path, restart_path)
        _run_child(_migration_crashing_after_replace(2), crash_path, code=119)
        _restart(restart_path, 16, 2)
        slots = [crash_path.with_name(f"{crash_name}.2"), crash_path.with_name(f"{crash_name}.1"), crash_path]
        assert b"".join(slot.read_bytes() for slot in slots if slot.exists()) == original and restart_path.read_bytes() == crash_path.read_bytes(), name


def test_connector_log_exact_temp_collision_is_never_adopted_or_deleted(tmp):
    """An O_EXCL collision is not proof that a staged temp belongs to us."""
    m = _mod()

    for kind in ("migrate", "rotate"):
        case = Path(tmp) / f"collision-{kind}"
        case.mkdir()
        path = case / "collision.log"
        probe = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
        digest = probe._identity_digest
        probe.close()

        if kind == "migrate":
            path.write_bytes(b"historical line\n" * 8)
        else:
            path.write_bytes(b"A" * 31)
        collision = path.with_name(f".{path.name}.{kind}-{digest}-0.tmp")
        collision.write_bytes(b"KEEP-ME-COLLISION")

        original_owned_temp_path = m._ConnectorLogWriter._owned_temp_path

        def collide(owner, requested_kind, index, directory=None, kind=kind, collision=collision, original=original_owned_temp_path):
            if requested_kind == kind:
                return collision
            return original(owner, requested_kind, index, directory)
        m._ConnectorLogWriter._owned_temp_path = collide
        writer = None
        try:
            writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
            if kind == "rotate":
                writer.write("x")
        except FileExistsError:
            pass
        else:
            raise AssertionError(f"{kind} collision was silently adopted")
        finally:
            m._ConnectorLogWriter._owned_temp_path = original_owned_temp_path
            if writer is not None:
                try:
                    writer.close()
                except (FileExistsError, RuntimeError):
                    pass

        m._ConnectorLogWriter(path, max_bytes=32, backup_count=1).close()
        assert collision.read_bytes() == b"KEEP-ME-COLLISION"


def test_connector_named_fallback_collision_is_never_adopted_or_deleted(tmp):
    """A fixed fallback temp collision survives failed publication intact."""
    m, path = _mod(), Path(tmp) / "named-collision.log"
    payload = b"new-payload"
    temporary, claim, private = m._ConnectorLogWriter._named_publish_paths(path)
    collision = b"KEEP-NAMED-FALLBACK-COLLISION"
    temporary.write_bytes(collision)
    with _refuses("named fallback collision was silently adopted", FileExistsError):
        m._ConnectorLogWriter._publish_named_bytes(path, payload, auth_key=b"A" * 32)
    assert temporary.read_bytes() == collision
    assert not claim.exists()
    assert not private.exists()


def test_connector_named_fixed_claim_stage_collision_is_preserved(tmp):
    """A foreign fixed claim stage is never adopted or removed.

    The portable first-publication path uses one deterministic
    ``.create.claim.tmp`` entry.  Merely being same-user, private, and
    fd/path-stable is not ownership proof: each of the key, migration, and
    rotation transactions must fail closed when that exact entry is already
    occupied by unrelated bytes.
    """
    m = _mod()
    with _patched(m.os, O_TMPFILE=None):
        scenarios = (("key", 32), ("migrate", 16), ("rotate", 32))
        for kind, max_bytes in scenarios:
            case = Path(tmp) / f"fixed-stage-foreign-{kind}"
            case.mkdir()
            path = case / f"{kind}.log"
            lock_root = case / "lock-root"
            seed = m._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=1, lock_root=lock_root)
            if kind == "migrate":
                path.write_bytes(b"history\n" * 8)
                destination = seed._migration_manifest_path()
            elif kind == "rotate":
                path.write_bytes(b"A" * 31)
                destination = seed._rotation_manifest_path()
            else:
                destination = seed._staging_key_path()
            seed.close()

            stage = m._ConnectorLogWriter._named_claim_staging_path(destination)
            foreign = b"FOREIGN-EXACT-FIXED-STAGE"
            stage.write_bytes(foreign)
            os.chmod(stage, 0o600)
            writer = None
            try:
                if kind == "key":
                    m._ConnectorLogWriter._publish_named_bytes(destination, b"K" * 32)
                else:
                    writer = m._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=1, lock_root=lock_root)
                    if kind == "rotate":
                        writer.write("x")
            except (FileExistsError, RuntimeError):
                pass
            else:
                raise AssertionError(f"foreign {kind} claim stage was adopted")
            finally:
                if writer is not None:
                    try:
                        writer.close()
                    except (FileExistsError, RuntimeError):
                        pass
            assert stage.read_bytes() == foreign, kind


def test_connector_named_fallback_preserves_foreign_canonical_claim(tmp):
    """A canonical claim without its matching stage is never adopted."""
    m, path = _mod(), Path(tmp) / "foreign-claim.log"
    payload = b"FOREIGN-PAYLOAD"
    _temporary, claim, _payload = m._ConnectorLogWriter._named_publish_paths(path)
    record = (json.dumps({
        "magic": "DISCORD-MB-NAMED-CREATE-1",
        "path": str(path.absolute()),
        "publication": "fixed-stage-v1",
        "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "mode": 0o600,
    }, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n")
    claim.write_bytes(record)
    original = claim.read_bytes()
    with _refuses("foreign canonical claim was adopted", FileExistsError):
        m._ConnectorLogWriter._publish_named_bytes(path, b"LOCAL-PAYLOAD", auth_key=b"A" * 32)
    assert claim.read_bytes() == original
    assert not path.exists()


def test_connector_named_fallback_partial_payload_is_recoverable(tmp):
    """A hard exit during fallback payload bytes is reclaimed on restart."""
    path = Path(tmp) / "named-partial.log"
    child = r'''
real_write = os.write
def partial_write(fd, data):
    if bytes(data) == b"PAYLOAD":
        real_write(fd, b"P")
        os._exit(189)
    return real_write(fd, data)
os.write = partial_write
mod._ConnectorLogWriter._publish_named_bytes(
    sys.argv[2], b"PAYLOAD", auth_key=b"P" * 32)
'''
    _run_child(child, path, code=189)
    m = _mod()
    temporary, claim, private = m._ConnectorLogWriter._named_publish_paths(path)
    assert not temporary.exists()
    assert claim.exists() and private.read_bytes() == b"P"
    m._ConnectorLogWriter._publish_named_bytes(path, b"NEW-PAYLOAD", auth_key=b"P" * 32)
    assert path.read_bytes() == b"NEW-PAYLOAD"
    assert not list(path.parent.glob(f".{path.name}.create.*"))


def test_connector_named_fallback_reconciles_interrupted_fixed_claim_cleanup(tmp):
    """One-link proof/stage cleanup residues do not wedge the next publish.

    The fixed proof/stage pair is used for the staging key and both durable
    log journals.  A process can die after either hard-link pathname is
    removed, leaving one name behind.  Those states are writer-created and
    must be reconciled before the next ordinary open; an extra hard link or
    unrelated exact-name bytes remain a collision.
    """
    m = _mod()
    W = m._ConnectorLogWriter
    with _patched(m.os, O_TMPFILE=None):
        for kind, max_bytes in (("key", 32), ("migrate", 16), ("rotate", 32)):
            (case := Path(tmp) / f"interrupted-fixed-claim-{kind}").mkdir()
            with contextlib.closing(W(case / f"{kind}.log", max_bytes=max_bytes, backup_count=1, lock_root=case / "lock-root")) as seed:
                auth_key = seed._staging_key_bytes
                destination, payload = {
                    "key": (seed._staging_key_path(), b"K" * 32),
                    "migrate": (seed._migration_manifest_path(), b"migration-journal"),
                    "rotate": (seed._rotation_manifest_path(), b"rotation-journal")}[kind]
            stage, proof = W._named_claim_staging_path(destination), W._named_claim_proof_path(destination)
            for removed, kept in ((stage, proof), (proof, stage), (None, proof)):
                # A complete pair is what the writer has immediately before its cleanup sequence.
                destination.unlink(missing_ok=True)
                claim_bytes = W._named_claim_record(destination, payload, 0o600, auth_key=auth_key)
                W._create_named_claim_proof(proof, claim_bytes)
                os.link(proof, stage)
                if removed is not None:  # an exit between the two unlink operations
                    removed.unlink()
                    assert kept.exists()
                    W._publish_named_bytes(destination, payload, auth_key=auth_key)
                    assert destination.read_bytes() == payload
                    assert not proof.exists() and not stage.exists()
                    continue
                # A third hard link invalidates the proof; recovery must leave all
                # exact names untouched instead of deleting an unrelated alias.
                os.link(proof, extra := proof.with_name(proof.name + ".extra"))
                with _refuses(f"unexpected {kind} proof link count accepted", FileExistsError):
                    W._publish_named_bytes(destination, payload, auth_key=auth_key)
                assert stage.read_bytes() == proof.read_bytes() == claim_bytes and extra.exists()


def _foreign_named_claim_residue(mod, case, kind, with_stage, canonical_present):
    """Create a same-user, mode-0600 but unauthenticated fixed claim."""
    case = Path(case)
    path = case / f"foreign-{kind}.log"
    lock_root = case / "lock-root"
    if kind == "key":
        lock_root.mkdir(mode=0o700)
        lock_root.chmod(0o700)
        destination = lock_root / "connector-staging.key"
        payload = b"F" * mod._ConnectorLogWriter._STAGING_KEY_BYTES
    else:
        seed = mod._ConnectorLogWriter(path, max_bytes=16 if kind == "migrate" else 32, backup_count=1, lock_root=lock_root)
        destination = (seed._migration_manifest_path() if kind == "migrate" else seed._rotation_manifest_path())
        seed.close()
        payload = (b"foreign-migration-journal" if kind == "migrate" else b"foreign-rotation-journal")

    proof = mod._ConnectorLogWriter._named_claim_proof_path(destination)
    stage = mod._ConnectorLogWriter._named_claim_staging_path(destination)
    record = (json.dumps({
        "magic": "DISCORD-MB-NAMED-CREATE-1",
        "path": str(destination.absolute()),
        "publication": "fixed-stage-v1",
        "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "mode": 0o600,
    }, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n")
    # This is intentionally the exact shape accepted by the previous
    # implementation.  It has no durable authenticator and is therefore not
    # ownership evidence, even though its bytes are syntactically valid.
    proof.write_bytes(record)
    proof.chmod(0o600)
    if with_stage:
        os.link(proof, stage)
        assert stage.read_bytes() == record
    if canonical_present:
        destination.write_bytes(payload)
        destination.chmod(0o600)
    return path, lock_root, destination, proof, stage, payload


def test_connector_named_claim_direct_helper_rejects_forged_proof_shapes(tmp):
    """A self-described exact proof is never cleanup authority.

    Same-user mode-0600 files can reproduce the old JSON record and either
    the proof-only or proof/stage hard-link shape.  Recovery must fail closed
    and preserve every pathname, whether the canonical destination is absent
    or already occupied.
    """
    m = _mod()
    for kind in ("key", "migrate", "rotate"):
        for with_stage in (False, True):
            for canonical_present in (False, True):
                case = Path(tmp) / (
                    f"forged-proof-{kind}-{int(with_stage)}-"
                    f"{int(canonical_present)}")
                case.mkdir()
                _path, _root, destination, proof, stage, _payload = \
                    _foreign_named_claim_residue(m, case, kind, with_stage, canonical_present)
                proof_before = proof.read_bytes()
                stage_before = stage.read_bytes() if stage.exists() else None
                destination_before = (destination.read_bytes() if destination.exists() else None)
                try:
                    m._ConnectorLogWriter._recover_named_claim(destination)
                except FileExistsError:
                    pass
                else:
                    raise AssertionError(
                        f"forged {kind} claim was accepted: "
                        f"stage={with_stage} canonical={canonical_present}")
                assert proof.exists()
                assert proof.read_bytes() == proof_before
                if with_stage:
                    assert stage.exists()
                    assert stage.read_bytes() == stage_before
                else:
                    assert not stage.exists()
                if canonical_present:
                    assert destination.read_bytes() == destination_before
                else:
                    assert not destination.exists()


def test_connector_named_claim_operations_preserve_forged_proof_shapes(tmp):
    """Key, migration, and rotation callers cannot consume forged claims."""
    m = _mod()
    with _patched(m.os, O_TMPFILE=None):
        for kind in ("key", "migrate", "rotate"):
            for with_stage in (False, True):
                for canonical_present in (False, True):
                    case = Path(tmp) / (
                        f"forged-operation-{kind}-{int(with_stage)}-"
                        f"{int(canonical_present)}")
                    case.mkdir()
                    path, lock_root, destination, proof, stage, payload = \
                        _foreign_named_claim_residue(m, case, kind, with_stage, canonical_present)
                    proof_before = proof.read_bytes()
                    stage_before = stage.read_bytes() if stage.exists() else None
                    destination_before = (destination.read_bytes() if destination.exists() else None)
                    writer = None
                    try:
                        if kind == "key":
                            m._ConnectorLogWriter._publish_named_bytes(destination, payload)
                        else:
                            writer = m._ConnectorLogWriter(path, max_bytes=16 if kind == "migrate" else 32, backup_count=1, lock_root=lock_root)
                            if kind == "rotate":
                                writer.write("x")
                    except (FileExistsError, RuntimeError):
                        pass
                    finally:
                        if writer is not None:
                            try:
                                writer.close()
                            except (FileExistsError, RuntimeError):
                                pass
                    assert proof.exists(), (kind, with_stage, canonical_present)
                    assert proof.read_bytes() == proof_before
                    if with_stage:
                        assert stage.exists()
                        assert stage.read_bytes() == stage_before
                    else:
                        assert not stage.exists()
                    if canonical_present:
                        assert destination.read_bytes() == destination_before
                    else:
                        assert not destination.exists()


# Ends a named-claim child: `open_by_kind()` starts the log argv[2] names, as kind argv[3], under lock root argv[5].
_OPEN_BY_KIND = r'''
def open_by_kind():
    writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=16 if sys.argv[3] == "migrate" else 32, backup_count=1, lock_root=sys.argv[5])
    if sys.argv[3] == "rotate":
        writer.write("x")
'''


def _partial_first_named_claim_child():
    """Return a child which exits with status argv[4] during the first portable claim record."""
    return r'''
mod.os.O_TMPFILE = None
real_write = os.write
armed = {"value": True}
def partial_claim(fd, data):
    if armed["value"] and b"DISCORD-MB-NAMED-CREATE-1" in bytes(data):
        armed["value"] = False
        real_write(fd, bytes(data)[:max(1, len(data) // 2)])
        os._exit(int(sys.argv[4]))
    return real_write(fd, data)
os.write = partial_claim
''' + _OPEN_BY_KIND + "open_by_kind()\n"


def test_portable_publication_env_forces_the_named_path(tmp):
    """The CI seam that runs the macOS/Windows protocol on a Linux runner."""
    available = _mod()._anonymous_publication_available
    name, prefixed = "DISCORD_MB_PORTABLE_PUBLICATION", "DISCORD_MAILBOX_DISCORD_MB_PORTABLE_PUBLICATION"
    for env, forced in (({name: "1"}, True), ({name: "0"}, False), ({}, False), ({prefixed: "1"}, True), ({prefixed: "0", name: "1"}, False), ({prefixed: "", name: "1"}, True)):
        # A platform that publishes anonymously, so only the variable decides.
        with mock.patch.dict(os.environ, {name: "", prefixed: "", **env}), mock.patch.object(os, "O_TMPFILE", 1, create=True), mock.patch.object(os, "name", "posix"):
            assert available() is not forced, env


def test_connector_named_fallback_partial_first_claim_is_bounded_and_reclaimed(tmp):
    """A torn bootstrap claim is bounded and does not wedge the next start.

    The torn record is never adopted -- its bytes cannot even be parsed, let
    alone authenticated -- but it must not survive as a permanent barrier
    either.  On Linux this residue cannot exist at all: publication happens
    from an anonymous inode, so a crash leaves no name behind.  The portable
    path names the proof from the moment it is created, and a proof that no
    start can get past would brick that log on macOS and Windows for good.

    The complete-but-unauthenticated case, which IS preserved and fails
    closed, is covered by the forged-proof tests below.
    """
    scenarios = (("key", 190), ("migrate", 191), ("rotate", 192))
    for kind, code in scenarios:
        _case, path, lock_root, proof, _stage = _named_claim_scenario(tmp, kind)
        if kind == "key":  # the first claim of a lock root not made yet
            lock_root.rmdir()
        _run_child(_partial_first_named_claim_child(), path, kind, code, lock_root, code=code)

        # The first claim is a fixed-name transaction, never a UUID family.
        claim_residue = sorted(item.name for item in lock_root.glob("*.create.*"))
        assert len(claim_residue) <= 2, claim_residue
        assert proof.exists()
        assert len(list(lock_root.glob("*.create-proof"))) == 1

        m = _mod()
        with _patched(m.os, O_TMPFILE=None):
            for attempt in range(2):
                m._ConnectorLogWriter(path, max_bytes=32 if kind == "rotate" else 16, backup_count=1, lock_root=lock_root).close()
                assert not proof.exists(), f"{kind} torn claim survived start {attempt}"

        assert not list(lock_root.glob("*.create-proof"))
        assert not list(lock_root.glob("*.create.*"))


def _claim_swap_restore(mod, claim):
    """Replace a claim entry while its creator still owns the open fd."""
    real_entry_identity = mod._ConnectorOwnership._entry_identity
    foreign = claim.with_name(claim.name + ".foreign")
    saved = claim.with_name(claim.name + ".saved")
    foreign.write_bytes(b"FOREIGN-CLAIM")
    armed = {"value": True}

    def swap(candidate):
        candidate = Path(candidate)
        if armed["value"] and candidate == claim:
            armed["value"] = False
            claim.rename(saved)
            foreign.rename(claim)
            try:
                return real_entry_identity(candidate)
            finally:
                claim.rename(foreign)
                saved.rename(claim)
        return real_entry_identity(candidate)

    mod._ConnectorOwnership._entry_identity = staticmethod(swap)
    return real_entry_identity, foreign


def test_connector_named_claim_fd_entry_swap_restore_is_rejected_for_key(tmp):
    """Key publication binds the claim fd identity to its directory entry."""
    m, path = _mod(), Path(tmp) / "swap-key"
    with _patched(m.os, O_TMPFILE=None):
        _old_entry, foreign = _claim_swap_restore(m, m._ConnectorLogWriter._named_publish_paths(path)[1])
        try:
            with _refuses("claim fd/path identity swap was accepted", FileExistsError):
                m._ConnectorLogWriter._publish_named_bytes(path, b"K" * 32, auth_key=b"K" * 32)
        finally:
            m._ConnectorOwnership._entry_identity = staticmethod(_old_entry)
    assert foreign.read_bytes() == b"FOREIGN-CLAIM"
    assert not m._ConnectorLogWriter._named_publish_paths(path)[1].exists()


def test_connector_named_claim_fd_entry_swap_restore_is_rejected_for_journals(tmp):
    """Migration and rotation publication reject a transient claim pathname rebound."""
    m = _mod()
    for kind, max_bytes, history in (("migrate", 16, b"history\n" * 8), ("rotate", 32, b"A" * 31)):
        path, lock_root = Path(tmp) / f"swap-{kind}.log", Path(tmp) / f"{kind}-lock-root"
        seed = m._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=1, lock_root=lock_root)
        seed.close()
        path.write_bytes(history)
        writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root) if kind == "rotate" else None
        with _patched(m.os, O_TMPFILE=None):
            journal = writer._rotation_manifest_path() if writer else lock_root / f"{seed._identity_digest}.migrate.json"
            _old_entry, foreign = _claim_swap_restore(m, m._ConnectorLogWriter._named_publish_paths(journal)[1])
            try:
                with _refuses(f"{kind} claim fd/path swap was accepted", FileExistsError):
                    if writer:
                        writer.write("x")
                    else:
                        m._ConnectorLogWriter(path, max_bytes=16, backup_count=1, lock_root=lock_root)
            finally:
                m._ConnectorOwnership._entry_identity = staticmethod(_old_entry)
                if writer:
                    writer.close()
        assert foreign.read_bytes() == b"FOREIGN-CLAIM", kind


def test_connector_log_preserves_forged_journal_staging_file(tmp):
    """A JSON-shaped journal temp is not proof of ownership."""
    m, path = _mod(), Path(tmp) / "forged-journal.log"
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
    journal = writer._migration_manifest_path()
    token = writer._identity_digest
    writer.close()

    staging = journal.with_name(journal.name + ".tmp")
    staging.write_text(json.dumps({"version": 2, "kind": "migrate", "token": token, "root": str(path.parent), "log_name": path.name}), encoding="utf-8")

    m._ConnectorLogWriter(path, max_bytes=32, backup_count=1).close()
    assert staging.read_text(encoding="utf-8")


def test_connector_log_cleanup_preserves_rebound_temp_after_validation(tmp):
    """Cleanup must not unlink a foreign inode replacing a validated temp of an older connector."""
    m, path = _mod(), Path(tmp) / "rebound.log"
    path.write_bytes(b"history\n" * 8)
    lock_root = m._ConnectorOwnership._IDENTITY_LOCK_ROOT
    _run_child(OLDER + "older()\n" + _crash_after_first_stage_script("migrate"), path, lock_root, code=177)
    [journal] = lock_root.glob("*.migrate.json")
    staged = Path(_journal_records(journal)[-1]["created_temporaries"][0])
    assert staged.is_file()

    with _after_staging(m, "_read_staged_payload", path.with_name("rebound.log.1"), lambda temporary: _rebind(temporary, b"FOREIGN-CLEANUP")) as swapped:
        m._ConnectorLogWriter(path, max_bytes=32, backup_count=1).close()
    assert swapped
    assert staged.read_bytes() == b"FOREIGN-CLEANUP"


def test_connector_log_first_stage_crash_loop_has_bounded_temps(tmp):
    """Hard exits after the first data temp of a migration or a rotation do not accumulate nonce files."""
    for kind, seed, max_bytes, backup_count, bound in (("migrate", b"historic line\n" * 12, 16, 2, 4), ("rotate", b"a" * 31, 32, 1, 3)):
        case = Path(tmp) / f"{kind}-first-stage-crash-loop"
        case.mkdir()
        path = case / "loop.log"
        path.write_bytes(seed)
        child = rf'''
real_write = mod._ConnectorLogWriter._write_migration_temp
def write_then_crash(self, data, mode, name=None, directory=None):
    result = real_write(self, data, mode, name=name, directory=directory)
    if name is not None and ".{kind}-" in str(name) and not str(name).endswith(".json.tmp"):
        os._exit(171)
    return result
mod._ConnectorLogWriter._write_migration_temp = write_then_crash
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes={max_bytes}, backup_count={backup_count})
if "{kind}" == "rotate":
    writer.write("x")
'''
        for _ in range(8):
            _run_child(child, path, code=171)
        assert len(_hidden(case)) <= bound, (kind, _hidden(case))
        if kind == "rotate":  # rotation establishes ownership before its first staged temp, so a restart clears them
            _restart(path, 32, 1)
            assert path.read_bytes() == b"a" * 31
            assert _hidden(case) == []


def test_connector_log_partial_first_stage_crash_loop_has_bounded_temps(tmp):
    """A hard exit during an older connector's first temp write, header included, cannot grow nonce artifacts."""
    case = Path(tmp) / "partial-first-stage-crash-loop"
    case.mkdir()
    path = case / "loop.log"
    path.write_bytes(b"historic line\n" * 12)
    child = OLDER + r'''
older()
# Exercise the named-file fallback's partial-write recovery explicitly; the
# normal Linux path now keeps its anonymous inode invisible until complete.
mod._ConnectorLogWriter._link_rotation_temp = lambda *args, **kwargs: None
real_write = os.write
real_manifest = mod._ConnectorLogWriter._write_migration_manifest
active = {"armed": False}
def record_claim(self, manifest, kind="migrate", create=False):
    result = real_manifest(self, manifest, kind=kind, create=create)
    if not create and manifest.get("created_temporaries"):
        active["armed"] = True
    return result
mod._ConnectorLogWriter._write_migration_manifest = record_claim
def partial_write(fd, data):
    if active["armed"]:
        # A short write leaves an invalid envelope at a claimed name.
        active["armed"] = False
        real_write(fd, data[:max(1, len(data) // 2)])
        os._exit(170)
    return real_write(fd, data)
os.write = partial_write
mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2)
'''
    for _ in range(8):
        _run_child(child, path, code=170)

    partials = sorted(case.glob(".loop.log.migrate-*.tmp"))
    assert partials, "the crash did not leave a non-vacuous partial temp"
    assert any(not item.read_bytes().endswith(b"\n") for item in partials)
    assert len(partials) <= 1, [item.name for item in partials]

    _restart(path, 16, 2)
    assert not list(case.glob(".loop.log.migrate-*.tmp"))


def test_connector_log_claim_crash_loop_reclaims_created_temp(tmp):
    """A crash after the staged directory's fsync, or before the identity callback, cannot strand a staged temp, in a migration or a rotation."""
    child = r'''
from pathlib import Path
crash_kind, seam = sys.argv[4], sys.argv[7]
real_manifest = mod._ConnectorLogWriter._write_migration_manifest
real_identity = mod._ConnectorOwnership._identity_for
real_fsync = mod._ConnectorLogWriter._fsync_directory
armed = {"value": False}
def record_intent(self, manifest, kind="migrate", create=False):
    result = real_manifest(self, manifest, kind=kind, create=create)
    if create and kind == crash_kind:
        armed["value"] = True
    return result
def crash_before_claim(pathname):
    if seam == "callback" and armed["value"] and f".{crash_kind}-" in Path(pathname).name:
        os._exit(180)
    return real_identity(pathname)
def crash_after_staged_directory_fsync(directory):
    result = real_fsync(directory)
    if seam == "fsync" and armed["value"] and Path(directory) == Path(sys.argv[2]).parent:
        os._exit(179)
    return result
mod._ConnectorLogWriter._write_migration_manifest = record_intent
mod._ConnectorOwnership._identity_for = staticmethod(crash_before_claim)
mod._ConnectorLogWriter._fsync_directory = staticmethod(crash_after_staged_directory_fsync)
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=int(sys.argv[5]), backup_count=int(sys.argv[6]),
                                 lock_root=sys.argv[3])
if crash_kind == "rotate":
    writer.write("x")
'''
    for seam, code, kind, seed, max_bytes, backups in (("fsync", 179, "migrate", b"historic line\n" * 12, 16, 2), ("callback", 180, "migrate", b"historic line\n" * 12, 16, 2), ("callback", 180, "rotate", b"A" * 31, 32, 1)):
        case = Path(tmp) / f"{kind}-{seam}-crash-loop"
        case.mkdir()
        path, lock_root = case / "loop.log", case / "lock-root"
        for _ in range(5):
            path.write_bytes(seed)
            _run_child(child, path, lock_root, kind, max_bytes, backups, seam, code=code)
            _restart(path, max_bytes, backups, lock_root=lock_root)
        leftovers = sorted(case.glob(f".loop.log.{kind}-*.tmp"))
        assert len(leftovers) <= 1, (seam, kind, [item.name for item in leftovers])


def test_connector_log_partial_rotation_stage_crash_loop_has_bounded_temps(tmp):
    """A staged payload torn after its claim is reclaimed, so crashes never accumulate temps."""
    lock_root = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT
    case = Path(tmp) / "partial-rotation-stage-crash-loop"
    case.mkdir()
    path = case / "loop.log"
    payload = b"a" * 31
    path.write_bytes(payload)
    # The portable path names the temp before writing it, so only its claim makes a torn one ours.
    child = r'''
os.environ["DISCORD_MAILBOX_DISCORD_MB_PORTABLE_PUBLICATION"] = "1"
real_write = os.write
def partial_write(fd, data):
    if bytes(data) == b"a" * 31:
        real_write(fd, bytes(data)[:15])
        os._exit(178)
    return real_write(fd, data)
os.write = partial_write
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1).write("x")
'''
    for _ in range(8):
        _run_child(child, path, code=178)

    journal = next(lock_root.glob("*.rotate.json"))
    partial = Path(json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])["planned_temporaries"][0])
    assert len(partial.read_bytes()) < len(payload), "the crash did not tear the staged payload"
    temps = sorted(case.glob(".loop.log.rotate-*.tmp"))
    assert temps == [partial], [item.name for item in temps]
    _restart(path, 32, 1)
    assert path.read_bytes() == payload
    assert _hidden(case) == []


def test_connector_log_anonymous_rotation_stage_crashes_leave_no_temp_of_ours(tmp):
    """A crash or a failed fsync after the link, or a crash around a refused link's retry, leaves no temp; a rebound name stays."""
    if not _mod()._anonymous_publication_available():
        _util.skip("these crash points are on the anonymous staging path")
    # The refused link keeps a dup of its inode open, so the retry's create cannot reuse its number.
    child = r'''
import errno, pathlib
mode, real_link, real_open, real_stage, kept = sys.argv[3], mod._ConnectorLogWriter._link_anonymous_fd, os.open, mod._ConnectorLogWriter._write_migration_temp, []
def link(fd, name):
    if ".rotate-" in str(name) and mode in ("create", "staged"):
        kept.append(os.dup(fd))
        raise OSError(errno.EPERM, "no flink")
    real_link(fd, name)
    if ".rotate-" in str(name) and mode == "rebind":
        pathlib.Path(str(name) + ".f").write_bytes(b"FOREIGN\n")
        os.replace(str(name) + ".f", name)
    elif ".rotate-" in str(name) and mode == "fsync":
        mod._ConnectorLogWriter._fsync_directory = staticmethod(lambda directory: os.fsync(-1))
    elif ".rotate-" in str(name):
        os._exit(178)
def open_then_crash(name, flags, *args):
    fd = real_open(name, flags, *args)
    if mode == "create" and flags & os.O_EXCL and ".rotate-" in str(name):
        os._exit(178)
    return fd
def stage_then_crash(self, *args, **kwargs):
    staged = real_stage(self, *args, **kwargs)
    if mode == "staged":
        os._exit(178)
    return staged
mod._ConnectorLogWriter._link_anonymous_fd = staticmethod(link)
mod._ConnectorLogWriter._write_migration_temp = stage_then_crash
os.open = open_then_crash
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1).write("x")
'''
    for mode, code, left in (("link", 178, []), ("staged", 178, []), ("create", 178, []), ("rebind", 1, [b"FOREIGN\n"]), ("fsync", 1, [])):
        case = Path(tmp) / mode
        case.mkdir()
        path = case / "a.log"
        path.write_bytes(b"A" * 31)
        _run_child(child, path, mode, code=code)
        _restart(path, 32, 1)
        assert path.read_bytes() == b"A" * 31, mode
        assert [(case / name).read_bytes() for name in _hidden(case)] == left, (mode, _hidden(case))


def test_connector_log_rotation_recovers_completed_sparse_backup_deletion(tmp):
    """A journaled deletion that already completed is safe to resume, and one cut short is finished."""
    m = _mod()
    lock_root = m._ConnectorOwnership._IDENTITY_LOCK_ROOT
    del m
    case = Path(tmp) / "sparse-backup-delete-recovery"
    case.mkdir()
    path = case / "sparse.log"
    path.write_bytes(b"A" * 31)
    stale = path.with_name("sparse.log.2")
    stale.write_bytes(b"STALE-BACKUP")
    child = r'''
real_unlink = mod._ConnectorLogWriter._unlink_if_identity
def unlink_then_crash(path, *args, **kwargs):
    result = real_unlink(path, *args, **kwargs)
    if result and os.path.basename(os.fspath(path)) == "sparse.log.2":
        os._exit(179)
    return result
mod._ConnectorLogWriter._unlink_if_identity = staticmethod(unlink_then_crash)
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=2)
writer.write("x")
'''
    _run_child(child, path, code=179)
    journals = list(lock_root.glob("*.rotate.json"))
    assert len(journals) == 1, [item.name for item in journals]
    manifest = json.loads(journals[0].read_text(encoding="utf-8").splitlines()[-1])
    deleted = next(entry for entry in manifest["destinations"] if entry["destination"].endswith("sparse.log.2"))
    assert deleted["present"] is False
    assert deleted["publish_state"] == "publishing"
    assert deleted["publish_identity"] is not None

    _restart(path, 32, 2)
    assert not stale.exists()
    assert path.with_name("sparse.log.1").read_bytes() == b"A" * 31
    assert path.read_bytes() == b""

    child = r'''
real_unlink = os.unlink
os.unlink = lambda name, **kwargs: os._exit(180) if ".3.unlink-" in os.fspath(name) else real_unlink(name, **kwargs)
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=3)
writer.write("E" * 20)
writer.write("F" * 20)
'''
    for victim, kept in ((".1", "HGED"), (".2", "HGDC")):  # `.3` loses its source at the second write, or at the first
        path = Path(tmp) / victim / "sparse.log"
        path.parent.mkdir()
        path.write_bytes(b"".join(letter * 20 + b"\n" for letter in (b"A", b"B", b"C", b"D")))
        _restart(path, 32, 3)  # its migration puts one line in each slot
        path.with_name(f"sparse.log{victim}").unlink()
        _run_child(child, path, code=180)
        assert [name for name in _hidden(path.parent) if name.startswith(".sparse.log.3.unlink-")], victim
        with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=3)) as writer:
            assert _hidden(path.parent) == [] == list(lock_root.glob("*.json")), (victim, _hidden(path.parent))
            for letter in "GH":
                writer.write(letter * 20)
        assert [slot.read_text(encoding="utf-8") for slot in _window(path)] == [letter * 20 + "\n" for letter in kept], victim
        assert _hidden(path.parent) == [], victim


def test_connector_log_unlink_identity_rejects_swap_after_final_validation(tmp):
    """A rebound pathname is not deleted after identity validation completes."""
    m, path = _mod(), Path(tmp) / "unlink-race.log"
    path.write_bytes(b"OWNED-TEMP")
    expected_identity = m._ConnectorOwnership._identity_for(path)
    expected_entry_identity = m._ConnectorOwnership._entry_identity(path)
    real_entry_identity = m._ConnectorOwnership._entry_identity
    entry_checks = {"count": 0, "swapped": False}

    def entry_identity_then_swap(candidate):
        result = real_entry_identity(candidate)
        if (candidate == path and entry_checks["count"] == 1 and not entry_checks["swapped"]):
            entry_checks["swapped"] = True
            replacement = path.with_name("unlink-race-foreign.log")
            replacement.write_bytes(b"FOREIGN-KEEP")
            os.replace(replacement, path)
        if candidate == path:
            entry_checks["count"] += 1
        return result

    m._ConnectorOwnership._entry_identity = staticmethod(entry_identity_then_swap)
    try:
        removed = m._ConnectorLogWriter._unlink_if_identity(path, expected_identity, expected_entry_identity)
    finally:
        m._ConnectorOwnership._entry_identity = staticmethod(real_entry_identity)

    assert entry_checks["swapped"]
    assert not removed
    assert path.read_bytes() == b"FOREIGN-KEEP"


def test_connector_log_count_decrease_sweeps_an_interrupted_removal(tmp):
    """A kill between the rename and the unlink of a backup above a lowered count leaves a hidden copy; the next start removes it."""
    case = Path(tmp) / "log"
    case.mkdir()
    path = case / "connector.log"
    path.write_bytes(b"ACTIVE\n")
    path.with_name("connector.log.1").write_bytes(b"ONE\n")
    path.with_name("connector.log.2").write_bytes(b"TWO\n")
    path.with_name("connector.log.3").write_bytes(b"THREE\n")
    child = r'''
real_rename = os.rename
def rename_then_die(src, dst, *args, **kwargs):
    real_rename(src, dst, *args, **kwargs)
    if os.path.basename(str(dst)).startswith(".connector.log.2.unlink-"):
        os._exit(7)  # killed after backup 2 was moved aside, before its unlink
os.rename = rename_then_die
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1).close()
'''
    _run_child(child, path, code=7)

    assert not path.with_name("connector.log.2").exists()
    assert len([name for name in _hidden(case) if ".connector.log.2.unlink-" in name]) == 1, _hidden(case)

    _restart(path, 32, 1)
    _restart(path, 32, 1)

    assert _hidden(case) == [], _hidden(case)
    assert not path.with_name("connector.log.2").exists() and not path.with_name("connector.log.3").exists()
    assert path.with_name("connector.log.1").read_bytes() == b"ONE\n"


def _sweep_case(tmp):
    """A connector log in its own directory: the active file and backups 1 to 3."""
    case = Path(tmp) / "log"
    case.mkdir()
    path = case / "connector.log"
    path.write_bytes(b"ACTIVE\n")
    for n in (1, 2, 3):
        path.with_name(f"connector.log.{n}").write_bytes(b"BACKUP\n")
    return case, path


def test_connector_log_sweep_keeps_a_file_whose_inode_differs(tmp):
    """The sweep removes a hidden copy only while its entry is the inode its name records."""
    case, path = _sweep_case(tmp)
    wrong = path.with_name(".connector.log.2.unlink-0-0.tmp")
    wrong.write_bytes(b"FOREIGN\n")
    _restart(path, 32, 1)
    assert wrong.read_bytes() == b"FOREIGN\n"


def test_connector_log_sweep_keeps_a_symlink_named_as_a_copy(tmp):
    """A symlink is not a regular file: the sweep leaves it and its target alone."""
    case, path = _sweep_case(tmp)
    target = case / "target"
    target.write_bytes(b"TARGET\n")
    link = path.with_name(".connector.log.2.unlink-0-0.tmp")
    link.symlink_to(target)
    st = os.lstat(link)
    renamed = path.with_name(f".connector.log.2.unlink-{st.st_dev}-{st.st_ino}.tmp")
    link.rename(renamed)
    _restart(path, 32, 1)
    assert renamed.is_symlink() and target.read_bytes() == b"TARGET\n"


def test_connector_log_sweep_keeps_names_it_does_not_own(tmp):
    """Only the deterministic unlink name is swept: a random-suffixed copy or another hidden temp is kept."""
    case, path = _sweep_case(tmp)
    random_name = path.with_name(f".connector.log.2.unlink-{'a' * 32}.tmp")
    random_name.write_bytes(b"R\n")
    other_file = path.with_name("other")
    other_file.write_bytes(b"O\n")
    st = os.stat(other_file)
    other = path.with_name(f".connector.log.2.copy-{st.st_dev}-{st.st_ino}.tmp")
    other_file.rename(other)
    _restart(path, 32, 1)
    assert random_name.read_bytes() == b"R\n" and other.read_bytes() == b"O\n"


def test_connector_log_sweep_unlink_failure_does_not_block_start(tmp, monkeypatch):
    """A leftover copy that cannot be unlinked is not a start-up failure."""
    case, path = _sweep_case(tmp)
    st = os.stat(path.with_name("connector.log.3"))
    leftover = path.with_name(f".connector.log.2.unlink-{st.st_dev}-{st.st_ino}.tmp")
    leftover.write_bytes(b"STUCK\n")
    real_unlink = Path.unlink

    def refuse(self, *args, **kwargs):
        if self == leftover:
            raise PermissionError(13, "refused", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    _restart(path, 32, 1)
    assert leftover.read_bytes() == b"STUCK\n"


def test_connector_log_alias_recovery_refuses_rebound_live_stable_path(tmp):
    """Alias recovery cannot overwrite a path rebound to another live inode."""
    m, case = _mod(), Path(tmp)
    private_lock_root = m._ConnectorOwnership._IDENTITY_LOCK_ROOT
    private_lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_sentinel = (private_lock_root /
                        f"unrelated-connector-{os.getpid()}.rotate.json")
    private_sentinel.write_text("do not delete", encoding="utf-8")
    ambient_sentinel = (Path.home() / ".discord-mailbox-log-locks" /
                        f"unrelated-connector-{os.getpid()}.rotate.json")
    ambient_before = (ambient_sentinel.exists(), ambient_sentinel.read_bytes() if ambient_sentinel.is_file() else None)
    target = case / "rebound-target.log"
    alias = case / "rebound-alias.log"
    original = b"".join(f"{i:02d}\n".encode() for i in range(12))
    target.write_bytes(original)
    os.link(target, alias)

    child = r'''
real_replace = os.replace
calls = [0]
def publish_then_crash(*args):
    real_replace(*args)
    calls[0] += 1
    if calls[0] == 2:
        os._exit(118)
os.replace = publish_then_crash
mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2)
'''
    _run_child(child, target, code=118)

    replacement = case / "rebound-replacement.log"
    replacement.write_bytes(b"LIVE-WRITER\n")
    os.replace(replacement, target)
    live = m._ConnectorLogWriter(target, max_bytes=16, backup_count=2)
    try:
        before = target.read_bytes()
        try:
            m._ConnectorLogWriter(alias, max_bytes=16, backup_count=2)
        except RuntimeError:
            pass
        else:
            raise AssertionError("alias recovery acquired a rebound live path")
        assert target.read_bytes() == before == b"LIVE-WRITER\n"
    finally:
        live.close()

    try:
        # The recovery attempt above must stay within this fixture-owned root;
        # in particular it must not sweep the ambient production namespace.
        assert private_sentinel.exists(), "cleanup deleted the fixture sentinel"
        ambient_after = (ambient_sentinel.exists(), ambient_sentinel.read_bytes() if ambient_sentinel.is_file() else None)
        assert ambient_after == ambient_before, "recovery touched ambient lock state"
    finally:
        private_sentinel.unlink(missing_ok=True)


def test_connector_log_hardlinked_backup_replacement_preserves_external_inode(tmp):
    """A hard-linked backup slot is replaced, never published in place."""
    m, path = _mod(), Path(tmp) / "backup-chronology.log"
    path.write_bytes(b"A" * 31)
    path.with_name("backup-chronology.log.1").write_bytes(b"BACKUP-ONE\n")
    external = Path(tmp) / "external-owner.log"
    external.write_bytes(b"EXTERNAL-KEEP\n")
    os.link(external, path.with_name("backup-chronology.log.2"))

    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)
    try:
        writer.write("x")
    finally:
        writer.close()

    assert external.read_bytes() == b"EXTERNAL-KEEP\n"
    assert path.with_name("backup-chronology.log.2").read_bytes() == b"BACKUP-ONE\n"


def test_connector_log_rotation_renames_backups_and_writes_the_active_copy_once(tmp):
    """Each retained backup moves down by rename, and the active's bytes are written once, into the new .1."""
    m, path = _mod(), Path(tmp) / "rename.log"
    slots = [path, *(path.with_name(f"rename.log.{index}") for index in (1, 2, 3))]
    for index, slot in enumerate(slots):
        slot.write_bytes(str(index).encode() * 4000 + b"\n")
    real_open, real_write, written = os.open, os.write, {}

    def inode(fd):
        info = os.fstat(fd)
        return info.st_dev, info.st_ino

    def fresh_open(name, flags, *args, **kwargs):  # a freed inode number comes back: a new file counts afresh
        fd = real_open(name, flags, *args, **kwargs)
        if flags & os.O_CREAT or os.fstat(fd).st_nlink == 0:
            written.pop(inode(fd), None)
        return fd

    def counting_write(fd, data):
        key, count = inode(fd), real_write(fd, data)
        written[key] = written.get(key, 0) + count
        return count
    with contextlib.closing(m._ConnectorLogWriter(path, max_bytes=4096, backup_count=3)) as writer:
        before = [(slot.stat().st_dev, slot.stat().st_ino) for slot in slots]
        with _patched(m.os, open=fresh_open, write=counting_write):
            writer.write("x" * 200)
    after = [(slot.stat().st_dev, slot.stat().st_ino) for slot in slots]
    assert after[0] == before[0] and after[2:] == before[1:3], (before, after)  # .2 and .3 are the old .1 and .2
    assert written.get(after[1]) == 4001 and slots[1].read_bytes() == b"0" * 4000 + b"\n", written
    assert written.get(before[0], 0) == 0, written  # the active inode is truncated, never rewritten


def test_connector_log_rotation_drops_a_linked_backup_name_and_never_writes_its_inode(tmp):
    """A hard link to the active, or a symlink, at a backup slot loses only its name; a slot with no inode number refuses."""
    m = _mod()
    # The stage replaces the hard link's name at .1; the symlink at .2, with .1 absent, is unlinked by name,
    # by the rotation or, after a crash once the generation is marked, by recovery.
    crash = r'''
real = mod._ConnectorLogWriter._mark_generation_publishing
mod._ConnectorLogWriter._mark_generation_publishing = lambda self, manifest: (real(self, manifest), os._exit(178))
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=2).write("x")
'''
    for link, name, crashed in ((os.link, "shared.log.1", False), (os.symlink, "shared.log.2", False), (os.symlink, "shared.log.2", True), (os.symlink, "shared.log.2", "swap"), (os.symlink, "shared.log.2", "rename"), (os.symlink, "shared.log.2", "regular")):
        path = Path(tmp) / f"{link.__name__}-{crashed}" / "shared.log"
        path.parent.mkdir()
        external, backup = path.with_name("external"), path.with_name("shared.log.1")
        path.write_bytes(b"A" * 31)
        external.write_bytes(b"EXTERNAL\n")
        try:
            link(path if link is os.link else external, path.with_name(name))
        except (OSError, NotImplementedError):
            assert link is os.symlink, "this platform cannot create a hard link"
            continue  # no symlinks here; the hard-link row still ran
        if crashed:
            _run_child(crash, path, code=178)
        if crashed in ("swap", "rename", "regular"):  # a foreign entry put at .2 after recovery decided to drop it is kept
            slot, moved = path.with_name("shared.log.2"), types.SimpleNamespace(entry=None)

            def foreign(regular, path=path, slot=slot):  # swap: before the first identity check; rename, regular: at the quarantine rename
                if regular:
                    os.unlink(slot)
                    slot.write_bytes(b"FOREIGN\n")
                else:
                    os.symlink(path.with_name("other"), path.with_name("foreign"))
                    os.replace(path.with_name("foreign"), slot)

            def classify(self, entries, real=m._ConnectorLogWriter._classify_rotation, crashed=crashed, foreign=foreign):
                plan = real(self, entries)
                if crashed == "swap":
                    foreign(False)
                return plan

            def rename(src, dst, *args, real=os.rename, real_lstat=os.lstat, crashed=crashed, foreign=foreign, moved=moved, **kwargs):
                if ".drop-" in str(dst) and moved.entry is None:
                    moved.entry = real_lstat(src)
                    if crashed != "swap":
                        foreign(crashed == "regular")
                return real(src, dst, *args, **kwargs)

            def lstat(name, *args, real=os.lstat, crashed=crashed, moved=moved, **kwargs):  # the regular file reports the recorded identity
                info, entry = real(name, *args, **kwargs), moved.entry
                drop = crashed == "regular" and entry is not None and ".drop-" in str(name)
                return os.stat_result((info.st_mode, entry.st_ino, entry.st_dev, *tuple(info)[3:])) if drop else info
            with _patched(m._ConnectorLogWriter, _classify_rotation=classify), _patched(m.os, rename=rename, lstat=lstat), _refuses(f"recovery dropped a foreign entry: {crashed}"):
                m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)
            assert (moved.entry is None) == (crashed == "swap"), (crashed, moved.entry)  # the swap row's foreign name is never moved
            assert not slot.is_symlink() and slot.read_bytes() == b"FOREIGN\n" if crashed == "regular" else Path(os.readlink(slot)).name == "other"  # Windows may add a \\?\ prefix
            assert not list(path.parent.glob(".*drop-*")), crashed
            continue
        with contextlib.closing(m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)) as writer:
            writer.write("x")
            writer.write("y")
        assert (path.read_bytes(), backup.read_bytes(), external.read_bytes()) == (b"x\ny\n", b"A" * 31, b"EXTERNAL\n"), link
        assert not backup.is_symlink() and not path.with_name("shared.log.2").exists() and not path.samefile(backup), link
    path, real_lstat = Path(tmp) / "no-inode.log", os.lstat
    path.write_bytes(b"A" * 31)
    path.with_name("no-inode.log.1").write_bytes(b"B\n")

    def no_inode(name, *args, **kwargs):  # a filesystem that reports no inode number for .1
        info = real_lstat(name, *args, **kwargs)
        return os.stat_result((info.st_mode, 0, *tuple(info)[2:])) if str(name).endswith(".log.1") else info
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)
    with contextlib.closing(writer), _patched(m.os, lstat=no_inode), _refuses("a backup with no inode number was rotated"):
        writer.write("x")
    assert not writer._rotation_manifest_path().exists() and path.read_bytes() == b"A" * 31


def test_connector_log_preserves_user_notes_and_temps_with_embedded_tokens(tmp):
    """Startup cleanup deletes no user-owned notes file, even a temp whose name merely contains our token."""
    m, path = _mod(), Path(tmp) / "custom.log"
    path.write_bytes(b"bounded\n")
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
    digest = writer._identity_digest
    writer.close()
    notes = [path.with_name(f".{path.name}.{name}") for name in ("migrate-notes", f"user-notes.migrate-{digest}-42.tmp", f"user-notes.rotate-{digest}-42.tmp")]
    for note in notes:
        note.write_bytes(b"KEEP-ME")
    m._ConnectorLogWriter(path, max_bytes=32, backup_count=1).close()
    assert [note.read_bytes() for note in notes] == [b"KEEP-ME"] * 3


def test_connector_log_ownership_excludes_a_second_process(tmp):
    """A second process cannot open or rotate a path owned by the first."""
    m, path = _mod(), Path(tmp) / "owned.log"
    with _held_in_child(path, 2), _refuses("a second process acquired the connector log"):
        m._ConnectorLogWriter(path, max_bytes=32, backup_count=2).close()


def test_connector_log_ownership_locks_complete_rotation_namespace(tmp):
    """A live active connector excludes another connector on its backup slot."""
    m, path = _mod(), Path(tmp) / "shared.log"
    with _held_in_child(path, 2), _refuses("a live connector acquired a pathname in another rotation namespace"):
        m._ConnectorLogWriter(path.with_name("shared.log.1"), max_bytes=32, backup_count=2).close()


def test_connector_startup_exception_releases_ownership_and_pidfile(tmp):
    """An embedded startup failure must not strand the identity lock or PID."""
    m, state = _mod(), Path(tmp) / "state"
    state.mkdir()
    pidfile = state / "connector.pid"
    path = Path(tmp) / "startup.log"
    real_writer = m._ConnectorLogWriter
    created = []

    class TrackingWriter:
        def __init__(self, *args, **kwargs):
            self.inner = real_writer(*args, **kwargs)
            self.closed = False
            created.append(self)

        def write(self, line):
            return self.inner.write(line)

        def close(self):
            self.closed = True
            return self.inner.close()

    class ExplodingClient:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("injected connector startup failure")

    fake_discord = types.SimpleNamespace(Intents=types.SimpleNamespace(default=types.SimpleNamespace), Client=ExplodingClient)
    old_discord = sys.modules.get("discord")
    old_state_dir = m.state_dir
    old_sweep = m.sweep_status_plugin
    old_writer = m._ConnectorLogWriter
    m.state_dir = lambda identity: state
    m.sweep_status_plugin = lambda identity: None
    m._ConnectorLogWriter = TrackingWriter
    sys.modules["discord"] = fake_discord
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                m.connector_main("identity", claude_pid=os.getpid(), token="token", log_path=path, flavor="claude")
            except RuntimeError as exc:
                assert "injected connector startup failure" in str(exc)
            else:
                raise AssertionError("injected startup failure was swallowed")
    finally:
        m.state_dir = old_state_dir
        m.sweep_status_plugin = old_sweep
        m._ConnectorLogWriter = old_writer
        if old_discord is None:
            sys.modules.pop("discord", None)
        else:
            sys.modules["discord"] = old_discord

    assert created and created[0].closed, "log writer was not closed on startup failure"
    assert not pidfile.exists(), "startup failure left connector.pid behind"
    owner = m._ConnectorOwnership(pidfile)
    owner.close()


def test_connector_log_lock_namespace_is_tmpdir_independent_with_injection(tmp):
    """TMPDIR changes do not split hard-link locks or recovery journals."""
    m = _mod()
    roots = []
    for name in ("tmp-a", "tmp-b"):
        env = {key: value for key, value in os.environ.items() if key != LOCK_ROOT_ENV}
        env["TMPDIR"] = str(Path(tmp) / name)
        Path(env["TMPDIR"]).mkdir()
        result = _run_child("print(mod._ConnectorOwnership._IDENTITY_LOCK_ROOT, flush=True)", env=env, text=True, code=0)
        roots.append(Path(result.stdout.strip()))
    assert roots[0] == roots[1]

    lock_root = Path(tmp) / "explicit-lock-root"
    path = Path(tmp) / "tmpdir-contention.log"
    alias = Path(tmp) / "tmpdir-contention-alias.log"
    path.write_bytes(b"")
    os.link(path, alias)
    env = {key: value for key, value in os.environ.items() if key != LOCK_ROOT_ENV}
    env["TMPDIR"] = str(Path(tmp) / "tmp-a")
    with _held_in_child(path, 1, lock_root, env=env), mock.patch.dict(os.environ, TMPDIR=str(Path(tmp) / "tmp-b")):
        with _refuses("TMPDIR split an explicit identity lock root"):
            m._ConnectorLogWriter(alias, max_bytes=32, backup_count=1, lock_root=lock_root)

    recovery_target = Path(tmp) / "tmpdir-recovery.log"
    recovery_alias = Path(tmp) / "tmpdir-recovery-alias.log"
    original = b"".join(f"{i:02d}\n".encode() for i in range(12))
    recovery_target.write_bytes(original)
    os.link(recovery_target, recovery_alias)
    crash = r'''
real_replace = os.replace
calls = [0]
def replace_then_crash(*args):
    real_replace(*args)
    calls[0] += 1
    if calls[0] == 2:
        os._exit(175)
os.replace = replace_then_crash
mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2, lock_root=sys.argv[3])
'''
    _run_child(crash, recovery_target, lock_root, env=env, code=175)
    with mock.patch.dict(os.environ, TMPDIR=str(Path(tmp) / "tmp-b")):
        m._ConnectorLogWriter(recovery_alias, max_bytes=16, backup_count=2, lock_root=lock_root).close()
    slots = [recovery_target.with_name("tmpdir-recovery.log.2"), recovery_target.with_name("tmpdir-recovery.log.1"), recovery_target]
    assert b"".join(slot.read_bytes() for slot in slots if slot.exists()) == original
    assert recovery_alias.read_bytes() == recovery_target.read_bytes()


def test_connector_lock_root_rejects_untrusted_shapes(tmp):
    """Predictable connector roots reject links, foreign owners, and modes."""
    m, path = _mod(), Path(tmp) / "trusted-shape.log"
    real_root = Path(tmp) / "real-root"
    real_root.mkdir(mode=0o700)
    link_root = Path(tmp) / "link-root"
    link_root.symlink_to(real_root, target_is_directory=True)
    with _refuses("symlink lock root was adopted"):
        m._ConnectorOwnership(path, lock_inode=True, lock_root=link_root)

    if _util.POSIX_MODES:
        # Windows reports 0o666 for anything this package creates, so there is
        # no permissive-mode signal to reject there; _posix_mode_exposed()
        # returns False on nt for exactly that reason.
        # 0o750 from stat constants, not a literal, keeps CodeQL's py/overly-permissive-file query off this test.
        permissive, mode = Path(tmp) / "permissive-root", stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP
        permissive.mkdir(mode=mode)
        os.chmod(permissive, mode)
        with _refuses("group-accessible lock root was adopted"):
            m._ConnectorOwnership(path, lock_inode=True, lock_root=permissive)

    regular_file = Path(tmp) / "regular-file-root"
    regular_file.write_text("not a directory", encoding="utf-8")
    with _refuses("regular-file lock root was adopted"):
        m._ConnectorOwnership(path, lock_inode=True, lock_root=regular_file)

    foreign = Path(tmp) / "foreign-root"
    foreign.mkdir(mode=0o700)
    if hasattr(os, "chown") and hasattr(os, "geteuid"):
        foreign_uid = os.geteuid() + 1
        try:
            os.chown(foreign, foreign_uid, -1)
        except OSError:
            pass
        else:
            with _refuses("foreign-owned lock root was adopted"):
                m._ConnectorOwnership(path, lock_inode=True, lock_root=foreign)


def test_connector_staging_key_lifecycle_rejects_tampering(tmp):
    """The persistent HMAC key is private, complete, and never adopted."""
    m = _mod()
    kinds = ("symlink", "permissive", "partial")
    if not _util.POSIX_MODES:
        # Windows reports 0o666 for everything this package creates, so a
        # chmod to 0o644 changes nothing observable and the key is correctly
        # still accepted. The symlink and partial arms still run.
        kinds = ("symlink", "partial")
    for kind in kinds:
        case = Path(tmp) / f"staging-key-{kind}"
        case.mkdir()
        root = case / "lock-root"
        path = case / "key.log"
        writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=root)
        key_path = writer._staging_key_path()
        key_bytes = key_path.read_bytes()
        writer.close()
        if kind == "symlink":
            key_path.unlink()
            target = case / "foreign-key"
            target.write_bytes(key_bytes)
            key_path.symlink_to(target)
        elif kind == "permissive":
            # 0o644 from stat constants, not a literal, keeps CodeQL's py/overly-permissive-file query off this test.
            os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
        else:
            key_path.write_bytes(key_bytes[:1])
            os.chmod(key_path, 0o600)
        with _refuses(f"tampered {kind} staging key was adopted"):
            m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=root)


def test_connector_staging_key_rejects_transient_swap_restore_during_open(tmp):
    """A path restored after open cannot disguise a different opened inode."""
    if os.name == "nt":
        _util.skip("Windows refuses to rename a file that is open, so the "
                   "swap this models cannot be staged there")
    m, path = _mod(), Path(tmp) / "connector-staging.key"
    original = b"A" * m._ConnectorLogWriter._STAGING_KEY_BYTES
    rebound = b"B" * m._ConnectorLogWriter._STAGING_KEY_BYTES
    path.write_bytes(original)
    path.chmod(0o600)
    replacement = path.with_name("foreign-key")
    replacement.write_bytes(rebound)
    replacement.chmod(0o600)
    saved = path.with_name("saved-key")
    real_open = m.os.open
    armed = {"value": True}

    def swap_restore_open(candidate, flags, *args):
        if armed["value"] and Path(candidate) == path:
            armed["value"] = False
            path.rename(saved)
            replacement.rename(path)
            try:
                fd = real_open(candidate, flags, *args)
            finally:
                path.rename(replacement)
                saved.rename(path)
            return fd
        return real_open(candidate, flags, *args)

    m.os.open = swap_restore_open
    try:
        try:
            m._ConnectorLogWriter._read_secure_staging_key(path)
        except RuntimeError as exc:
            assert "changed while reading" in str(exc)
        else:
            raise AssertionError("transient swap/restore was accepted")
    finally:
        m.os.open = real_open
    assert path.read_bytes() == original
    assert replacement.read_bytes() == rebound


def test_connector_staging_key_first_create_partial_restart_is_recoverable(tmp):
    """A crash during virgin key publication cannot wedge later writers."""
    case = Path(tmp) / "first-staging-key-crash"
    case.mkdir()
    path = case / "connector.log"
    lock_root = case / "lock-root"
    child = r'''
real_write = os.write
real_create = mod._ConnectorLogWriter._create_staging_key
armed = {"value": False}
def create(path):
    armed["value"] = True
    return real_create(path)
def partial_key_write(fd, data):
    if armed["value"] and len(data) == mod._ConnectorLogWriter._STAGING_KEY_BYTES:
        armed["value"] = False
        real_write(fd, data[:max(1, len(data) // 2)])
        os._exit(182)
    return real_write(fd, data)
mod._ConnectorLogWriter._create_staging_key = staticmethod(create)
os.write = partial_key_write
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1,
                        lock_root=sys.argv[3])
'''
    _run_child(child, path, lock_root, code=182)

    key_path = lock_root / "connector-staging.key"
    residue = key_path.read_bytes() if key_path.exists() else b""
    assert residue != b"" and len(residue) < 32 or not residue

    expected_key = None
    for _ in range(4):
        restarted = _mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
        current_key = key_path.read_bytes()
        assert len(current_key) == 32
        if expected_key is None:
            expected_key = current_key
        else:
            assert current_key == expected_key
        restarted.close()

    assert not list(lock_root.glob(".connector-staging.key-*.tmp"))
    assert not list(lock_root.glob(".connector-staging.key.create-*.tmp"))


def test_connector_staging_key_partial_restart_preserves_foreign_replacement(tmp):
    """Recovery of a torn first create never adopts a replacement key."""
    case = Path(tmp) / "first-staging-key-foreign"
    case.mkdir()
    path = case / "connector.log"
    lock_root = case / "lock-root"
    child = r'''
real_write = os.write
real_create = mod._ConnectorLogWriter._create_staging_key
armed = {"value": False}
def create(path):
    armed["value"] = True
    return real_create(path)
def partial_key_write(fd, data):
    if armed["value"] and len(data) == mod._ConnectorLogWriter._STAGING_KEY_BYTES:
        armed["value"] = False
        real_write(fd, data[:1])
        os._exit(183)
    return real_write(fd, data)
mod._ConnectorLogWriter._create_staging_key = staticmethod(create)
os.write = partial_key_write
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1,
                        lock_root=sys.argv[3])
'''
    _run_child(child, path, lock_root, code=183)

    key_path = lock_root / "connector-staging.key"
    foreign = b"foreign-partial-key"
    key_path.write_bytes(foreign)
    with _refuses("foreign key residue was adopted"):
        _mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
    assert key_path.read_bytes() == foreign


def test_connector_staging_key_concurrent_virgin_creation_keeps_one_trusted_key(tmp):
    """Concurrent first users, linked or portable (no O_TMPFILE), all succeed and share one complete key."""
    child = r'''
import time
from pathlib import Path
if sys.argv[5] == "portable":
    mod.os.O_TMPFILE = None
start = Path(sys.argv[4])
while not start.exists():
    time.sleep(0.001)
try:
    writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1, lock_root=sys.argv[3])
except Exception as exc:
    print("ERROR:" + type(exc).__name__ + ":" + str(exc), flush=True)
else:
    print("READY:" + writer._current_staging_key().hex(), flush=True)
    input()
    writer.close()
'''
    for variant, count, trials in (("linked", 2, 8), ("portable", 3, 4)):
        for trial in range(trials):
            case = Path(tmp) / f"{variant}-staging-key-race-{trial}"
            case.mkdir()
            lock_root, start = case / "lock-root", case / "start"
            processes = [subprocess.Popen(_child_argv(child, case / f"connector-{index}.log", lock_root, start, variant), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for index in range(count)]
            try:
                start.touch()
                outputs = [process.stdout.readline().strip() for process in processes]
                assert len(outputs) == count and all(output.startswith("READY:") for output in outputs), outputs
                assert all(len(output.split(":", 1)[1]) == 64 for output in outputs) and len(set(outputs)) == 1, outputs
            finally:
                for process in processes:
                    if process.poll() is None and process.stdin is not None:
                        try:
                            process.stdin.write("\n")
                            process.stdin.flush()
                        except BrokenPipeError:
                            pass
                        finally:
                            process.stdin.close()
                    process.wait(timeout=10)
            key_path = lock_root / "connector-staging.key"
            key = key_path.read_bytes()
            assert len(key) == 32 and key.hex() == outputs[0].split(":", 1)[1] and key_path.stat().st_nlink == 1, variant
            assert not list(lock_root.glob(".connector-staging.key-*.tmp")), variant
            assert not list(lock_root.glob("*.create.*")), sorted(item.name for item in lock_root.glob("*.create.*"))
            assert not list(lock_root.glob("*.create-proof")), variant


def test_connector_staging_key_authority_is_durable_and_matches_published_key(tmp):
    """The bootstrap secret is minted by a durable authority, not by the file.

    Every portable recovery needs a durable authenticator that exists before
    the first filesystem publication.  The authority therefore has to survive
    losing the published file and hand back the very same secret instead of
    minting a competing one.
    """
    case = Path(tmp) / "bootstrap-authority"
    case.mkdir()
    path = case / "connector.log"
    lock_root = case / "lock-root"
    m = _mod()
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
    key = writer._current_staging_key()
    writer.close()

    key_path = lock_root / "connector-staging.key"
    authority = m._ConnectorLogWriter._staging_key_authority_path(key_path)
    assert authority.parent == lock_root, authority
    assert authority.exists(), sorted(item.name for item in lock_root.iterdir())
    if _util.POSIX_MODES:
        assert not (authority.stat().st_mode & 0o077), oct(authority.stat().st_mode)
    assert len(key) == 32
    assert key_path.read_bytes() == key
    assert m._ConnectorLogWriter._authority_staging_key(authority) == key

    key_path.unlink()
    restarted = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
    assert restarted._current_staging_key() == key
    restarted.close()
    assert key_path.read_bytes() == key


def test_connector_staging_key_authority_adopts_a_preexisting_raw_key_file(tmp):
    """An existing raw 32-byte key stays canonical and seeds the authority."""
    case = Path(tmp) / "legacy-raw-key"
    case.mkdir()
    path = case / "connector.log"
    lock_root = case / "lock-root"
    lock_root.mkdir(mode=0o700)
    lock_root.chmod(0o700)
    key_path = lock_root / "connector-staging.key"
    legacy = bytes(range(32))
    key_path.write_bytes(legacy)
    key_path.chmod(0o600)

    m = _mod()
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
    assert writer._current_staging_key() == legacy
    writer.write("legacy key still signs staged payloads\n")
    writer.close()
    assert key_path.read_bytes() == legacy
    authority = m._ConnectorLogWriter._staging_key_authority_path(key_path)
    assert m._ConnectorLogWriter._authority_staging_key(authority) == legacy


def _legacy_key_lock_root(case, legacy):
    """Seed a private lock root holding only a raw 32-byte staging key."""
    case.mkdir()
    lock_root = case / "lock-root"
    lock_root.mkdir(mode=0o700)
    lock_root.chmod(0o700)
    key_path = lock_root / "connector-staging.key"
    key_path.write_bytes(legacy)
    key_path.chmod(0o600)
    return case / "connector.log", lock_root, key_path


def test_connector_staging_key_authority_seeds_from_raw_key_after_torn_creation(tmp):
    """A half-created authority still adopts the raw key it must agree with.

    ``_open_staging_key_authority`` creates the database file before the
    seeding transaction commits, so a crash in that window leaves an authority
    that exists but holds no row.  Existence is therefore not evidence of
    seeding: the next start has to ask the authority itself, adopt the raw key
    into it, and every later writer has to keep using that one key — including
    after the raw file is gone.
    """
    import sqlite3

    m = _mod()
    legacy = bytes(range(31, 63))
    for torn in ("zero-byte", "valid-empty-database"):
        path, lock_root, key_path = _legacy_key_lock_root(Path(tmp) / f"torn-authority-{torn}", legacy)
        authority = m._ConnectorLogWriter._staging_key_authority_path(key_path)
        if torn == "zero-byte":
            os.close(os.open(str(authority), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        else:
            os.close(os.open(str(authority), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
            connection = sqlite3.connect(str(authority))
            try:
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS staging_key ('
                    'id INTEGER PRIMARY KEY CHECK (id = 1), '
                    'key BLOB NOT NULL)')
                connection.commit()
            finally:
                connection.close()
        assert authority.exists(), torn

        writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
        assert writer._current_staging_key() == legacy, torn
        writer.close()
        assert key_path.read_bytes() == legacy, torn
        assert m._ConnectorLogWriter._authority_staging_key(authority) == legacy, torn

        # The raw file disappearing is the event that turns an unseeded
        # authority into a wedged deployment: the republished key must still
        # be the one every existing journal residue was signed with.
        key_path.unlink()
        restarted = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
        assert restarted._current_staging_key() == legacy, torn
        restarted.close()
        assert key_path.read_bytes() == legacy, torn


def test_connector_staging_key_raw_file_wins_over_a_disagreeing_authority(tmp):
    """Adoption never overwrites a seeded authority, and the file still wins."""
    m = _mod()
    legacy = bytes(range(63, 95))
    path, lock_root, key_path = _legacy_key_lock_root(Path(tmp) / "authority-disagrees", legacy)
    authority = m._ConnectorLogWriter._staging_key_authority_path(key_path)
    seeded = m._ConnectorLogWriter._authority_staging_key(authority, adopt=b"S" * 32)
    assert seeded == b"S" * 32

    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
    assert writer._current_staging_key() == legacy
    writer.close()
    assert key_path.read_bytes() == legacy
    assert m._ConnectorLogWriter._authority_staging_key(authority) == b"S" * 32


def test_connector_staging_key_bootstrap_preserves_unauthenticated_residue(tmp):
    """A durable authority never turns a foreign fixed entry into ownership."""
    m = _mod()
    with _patched(m.os, O_TMPFILE=None):
        for case_name in ("foreign-proof", "foreign-pair", "rebound-stage"):
            case = Path(tmp) / f"authority-{case_name}"
            case.mkdir()
            path = case / "connector.log"
            lock_root = case / "lock-root"
            lock_root.mkdir(mode=0o700)
            lock_root.chmod(0o700)
            key_path = lock_root / "connector-staging.key"
            authority = m._ConnectorLogWriter._staging_key_authority_path(key_path)
            key = m._ConnectorLogWriter._authority_staging_key(authority)
            assert len(key) == 32
            proof = m._ConnectorLogWriter._named_claim_proof_path(key_path)
            stage = m._ConnectorLogWriter._named_claim_staging_path(key_path)
            if case_name == "rebound-stage":
                # A genuine record, but the stage names a different inode:
                # this pair is not the one a transaction of ours created.
                record = m._ConnectorLogWriter._named_claim_record(key_path, b"R" * 32, 0o600, auth_key=key)
                proof.write_bytes(record)
                proof.chmod(0o600)
                stage.write_bytes(record)
                stage.chmod(0o600)
            else:
                # The exact bytes an old build accepted, MAC'd with a secret
                # that is not this lock root's durable bootstrap key.
                record = m._ConnectorLogWriter._named_claim_record(key_path, b"F" * 32, 0o600, auth_key=b"F" * 32)
                proof.write_bytes(record)
                proof.chmod(0o600)
                if case_name == "foreign-pair":
                    os.link(proof, stage)
            stage_before = stage.read_bytes() if stage.exists() else None
            # Assert the reason, not merely that construction failed: an
            # unrelated future breakage must not keep this green.
            expected_reason = ('named create claim stage proof mismatch'
                               if case_name == "rebound-stage"
                               else 'named create proof has invalid provenance')
            for _ in range(2):
                try:
                    m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
                except (OSError, RuntimeError) as exc:
                    assert expected_reason in str(exc), (case_name, str(exc))
                else:
                    raise AssertionError(f"{case_name} bootstrap residue was adopted")
                assert proof.read_bytes() == record, case_name
                if stage_before is None:
                    assert not stage.exists(), case_name
                else:
                    assert stage.read_bytes() == stage_before, case_name
                assert not key_path.exists(), case_name


def test_connector_named_fallback_crash_loops_do_not_accumulate_uuid_temps(tmp):
    """Portable first-publication crashes keep a bounded residue per target."""
    scenarios = (("key", 186, ".connector-staging.key.create-*.tmp"), ("migrate", 187, ".*.migrate.json.create-*.tmp"), ("rotate", 188, ".*.rotate.json.create-*.tmp"))
    child = r'''
mod.os.O_TMPFILE = None
real_link = os.link
def crash_payload_link(source, destination, *args, **kwargs):
    if str(destination).endswith(".create.tmp"):
        os._exit(int(sys.argv[4]))
    return real_link(source, destination, *args, **kwargs)
mod.os.link = crash_payload_link
kind = sys.argv[3]
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32 if kind == "rotate" else 16,
                                 backup_count=1, lock_root=sys.argv[5])
if kind == "rotate":
    writer.write("x")
'''
    for kind, code, pattern in scenarios:
        case = Path(tmp) / f"named-fallback-{kind}"
        case.mkdir()
        path = case / f"{kind}.log"
        lock_root = case / "lock-root"
        journal_name = "connector-staging.key"
        if kind == "key":
            pass
        elif kind == "migrate":
            seed = _mod()._ConnectorLogWriter(path, max_bytes=16, backup_count=1, lock_root=lock_root)
            journal_name = seed._migration_manifest_path().name
            seed.close()
            path.write_bytes(b"history\n" * 8)
        else:
            seed = _mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
            journal_name = seed._rotation_manifest_path().name
            seed.close()
            path.write_bytes(b"A" * 31)
        attempts = 5
        for _ in range(attempts):
            _run_child(child, path, kind, code, lock_root, code=code)
        residue = sorted(lock_root.glob(pattern))
        assert not residue, [item.name for item in residue]
        claim_residue = sorted(item.name for item in lock_root.glob(f".{journal_name}.create.*"))
        assert claim_residue == [f".{journal_name}.create.claim", f".{journal_name}.create.claim.tmp", f".{journal_name}.create.payload"], claim_residue
        assert len(list(lock_root.glob("*.create-proof"))) <= 1

        if kind == "key":
            for _ in range(2):
                restarted = _mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
                assert len(restarted._current_staging_key()) == 32
                restarted.close()
            assert len((lock_root / journal_name).read_bytes()) == 32
        elif kind == "migrate":
            _restart(path, 16, 1, lock_root=lock_root)
        else:
            restarted = _mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
            restarted.write("x")
            restarted.close()
        assert not list(lock_root.glob(f".{journal_name}.create.*"))
        assert not list(lock_root.glob("*.create-proof"))


def _named_claim_scenario(tmp, kind):
    """Seed one named-publication scenario and return the claim proof and stage paths of its fixed destination."""
    (case := Path(tmp) / f"named-claim-half-state-{kind}").mkdir()
    path, lock_root = case / f"{kind}.log", case / "lock-root"
    if kind == "key":
        lock_root.mkdir(mode=0o700)
        lock_root.chmod(0o700)
        destination = lock_root / "connector-staging.key"
    elif kind == "migrate":
        seed = _mod()._ConnectorLogWriter(path, max_bytes=16, backup_count=1, lock_root=lock_root)
        destination = seed._migration_manifest_path()
        seed.close()
        path.write_bytes(b"history\n" * 8)
    else:
        seed = _mod()._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
        destination = seed._rotation_manifest_path()
        seed.close()
        path.write_bytes(b"A" * 31)
    writer = _mod()._ConnectorLogWriter
    return case, path, lock_root, writer._named_claim_proof_path(destination), writer._named_claim_staging_path(destination)


def _restarts_clean_twice(case, path, kind, lock_root, proof, stage):
    """Two starts in turn each open the log, a rotate one also writing, and leave no claim residue."""
    for _ in range(2):
        try:
            restarted = _mod()._ConnectorLogWriter(path, max_bytes=16 if kind == "migrate" else 32, backup_count=1, lock_root=lock_root)
        except (OSError, RuntimeError) as exc:
            raise AssertionError(f"{kind} restart was blocked: {exc}") from exc
        if kind == "rotate":
            restarted.write("x")
        restarted.close()
        assert not proof.exists() and not stage.exists(), (kind, proof.exists(), stage.exists())
        assert not list(lock_root.glob("*.create.*")), sorted(item.name for item in lock_root.glob("*.create.*"))
        assert not list(lock_root.glob("*.create-proof")), case


def _stage_validation_exception_child():
    return r'''
from pathlib import Path
mod.os.O_TMPFILE = None
real_link = os.link
linked = {"value": False}
def mark_stage_link(source, destination, *args, **kwargs):
    result = real_link(source, destination, *args, **kwargs)
    if str(destination).endswith(".create.claim.tmp"):
        linked["value"] = True
    return result
os.link = mark_stage_link
real_read = mod._ConnectorLogWriter._read_named_claim_proof
def fail_after_stage_link(cls, proof, *args, **kwargs):
    if linked["value"]:
        raise RuntimeError("injected post-link validation failure")
    return real_read(proof, *args, **kwargs)
mod._ConnectorLogWriter._read_named_claim_proof = classmethod(
    fail_after_stage_link)
''' + _OPEN_BY_KIND + r'''
try:
    open_by_kind()
except RuntimeError as exc:
    Path(sys.argv[6]).write_text(str(exc), encoding="utf-8")
else:
    raise AssertionError("post-link validation exception was not injected")
'''


def test_connector_named_claim_stage_validation_restart_is_authenticated_or_fails_closed(tmp):
    """Writer-created stage-only residue is authenticated and recovered.

    A post-link validation failure unlinks its own proof and leaves the fixed
    stage behind.  For the bootstrap key that residue is signed with the
    durable authority secret, so the next two starts reconcile it exactly as
    they reconcile a journal's.
    """
    scenarios = (("key", 196), ("migrate", 197), ("rotate", 198))
    for kind, code in scenarios:
        case, path, lock_root, proof, stage = _named_claim_scenario(tmp, kind)
        marker = case / "validation-error.txt"
        _run_child(_stage_validation_exception_child(), path, kind, code, lock_root, marker, code=0)
        assert marker.read_text(encoding="utf-8") == "injected post-link validation failure"
        assert not proof.exists(), (kind, proof)
        assert stage.exists(), (kind, "stage-only residue was not created")
        _restarts_clean_twice(case, path, kind, lock_root, proof, stage)


class _Killed(BaseException):
    """Ends a simulated kill."""


def _killed(act, at):
    """Run `act` until its `at`th change to a file, a write being two: before it and halfway.

    No later change is made, so a kill's own files are left; False once `act` ended first."""
    steps, dead = itertools.count(1), []

    def step(name, real):
        def change(*args, **kwargs):
            if name == "open" and not args[1] & os.O_CREAT:
                return real(*args, **kwargs)
            for torn in (False, True)[:1 + (name == "write")]:
                if dead or next(steps) == at:
                    if torn and not dead:
                        real(args[0], args[1][:len(args[1]) // 2])
                    dead.append(name)
                    raise _Killed
            return real(*args, **kwargs)
        return change
    names = ("open", "link", "rename", "replace", "unlink", "write", "ftruncate")
    with _patched(os, **{name: step(name, getattr(os, name)) for name in names}), contextlib.suppress(_Killed):
        act()
    return bool(dead)


def test_connector_log_named_path_survives_a_kill_at_every_change_to_a_file(tmp, monkeypatch):
    """No kill loses a line or stops a start, and a later rotation leaves no hidden name.

    Killed at each change: a first start that migrates, a rotating write, and a start after one killed with its first temp unrecorded."""
    monkeypatch.setenv("DISCORD_MAILBOX_DISCORD_MB_PORTABLE_PUBLICATION", "1")
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # a kill loses no unsynced byte
    m, lines = _mod(), [f"record {n:04d}" for n in range(8)]
    seen, unrecorded = set(), 0  # the hidden names each kill left in the lock root; the first kill that leaves a temp beside the log

    def opened(case):
        return contextlib.closing(m._ConnectorLogWriter(case / "c.log", max_bytes=32, backup_count=3, lock_root=case / "locks"))

    def start(case):
        with opened(case) as writer:
            key = (case / "locks" / "connector-staging.key").read_bytes()
            return writer._current_staging_key(), key, sorted(os.listdir(case / "locks"))

    def write(case, *records):
        with opened(case) as writer:
            for record in records:
                writer.write(record)

    def generic(name):  # without the log's digest, a file's identity
        return re.sub("[0-9a-f]{32}", "J", re.sub(r"[0-9]+-[0-9]+\.tmp$", "", name))
    for kind in ("start", "rotate", "again"):
        for at in itertools.count(1):
            (case := Path(tmp) / f"{kind}-{at}").mkdir()
            (case / "c.log").write_bytes("".join(f"{line}\n" for line in lines[:4]).encode())
            act = functools.partial(start, case)
            if kind == "rotate":
                start(case)
                act = functools.partial(write, case, lines[4])
            elif kind == "again":
                _killed(act, unrecorded)
            died = _killed(act, at)
            if (case / "locks").exists():
                seen.add(frozenset(map(generic, _hidden(case / "locks"))))
            if not unrecorded and _hidden(case):
                unrecorded = at
            first, second = start(case), start(case)
            assert first == second and first[0] == first[1] and len(first[0]) == 32, (kind, at, first, second)
            write(case, *lines[5:])
            window = [slot.read_bytes() for slot in reversed(_window(case / "c.log"))]
            kept = lines if kind == "rotate" and not died else lines[:4] + lines[5:]
            assert b"".join(window).decode().splitlines() == kept, (kind, at, window)
            assert len(window) == 4 and max(map(len, window)) <= 32, (kind, at, window)
            left = _hidden(case) + _hidden(case / "locks") + list((case / "locks").glob("*.json"))
            assert not left, (kind, at, left)
            if not died:
                break
    # One kill left only the proof, and one came inside the removal of each name.
    for target in ("connector-staging.key", "J.migrate.json", "J.rotate.json"):
        names = [f".{target}.create{suffix}" for suffix in ("-proof", ".claim", ".claim.tmp", ".tmp", ".payload")]
        assert {names[0]} in seen, (target, seen)
        assert {f".{name}.unlink-" for name in names} <= frozenset().union(*seen), (target, seen)


def test_connector_log_start_finishes_only_its_own_cut_short_removals(tmp):
    """Any transaction name is finished under its file's identity or 0.45.0's 32 hex digits; another id, a directory, and a file no transaction names stay."""
    with contextlib.closing(_mod()._ConnectorLogWriter(path := Path(tmp) / "c.log", max_bytes=32, backup_count=1)) as writer:
        names = [name.name for name in writer._named_transaction_paths()]
    root, claim, uuid, left = Path(os.environ[LOCK_ROOT_ENV]), ".connector-staging.key.create.claim", "0a" * 16, {}
    assert len(names) == 15 and claim in names
    for name, make, ending, stays in (
            *((name, Path.touch, uuid, False) for name in names), (claim, Path.touch, "{0.st_dev}-{0.st_ino}", False),
            (claim, Path.touch, "1{0.st_dev}-{0.st_ino}", True), (claim, Path.mkdir, "{0.st_dev}-{0.st_ino}", True), (claim, Path.mkdir, uuid[::-1], True),
            (claim, Path.touch, uuid + "0", True), (claim, Path.touch, uuid[1:] + "g", True), *((".connector-staging.key", Path.touch, ending, True) for ending in ("{0.st_dev}-{0.st_ino}", uuid))):
        make(made := root / "made")
        left[made.rename(root / f".{name}.unlink-{ending.format(os.lstat(made))}.tmp")] = stays
    _restart(path, 32, 1)
    assert {entry: entry.exists() for entry in left} == left


def test_connector_log_start_removes_a_creation_payload_left_without_a_proof(tmp, monkeypatch):
    """0.45.0's recovery removed a claim but neither its payload nor its temp: a start removes them, and the journal is created, unless they may be another's or the temp cannot be removed."""
    monkeypatch.setenv("DISCORD_MAILBOX_DISCORD_MB_PORTABLE_PUBLICATION", "1")
    m, journals = _mod(), ("rotate", "migrate")
    real = m._ConnectorLogWriter._unlink_if_identity
    for kind, shape in (*itertools.product(journals, ("ours", "no temp", "another name", "another log", "torn", "not a record", "two inodes", "temp in use")),
                        *itertools.product(("key",), ("ours", "no temp", "another name", "two inodes", "temp in use"))):
        (case := Path(tmp) / f"{kind}-{shape}").mkdir()

        def opened(case=case):
            return contextlib.closing(m._ConnectorLogWriter(case / "c.log", max_bytes=32, backup_count=1, lock_root=case / "locks"))
        with opened() as writer:
            target = {"key": writer._staging_key_path(), "rotate": writer._rotation_manifest_path(), "migrate": writer._migration_manifest_path()}[kind]
            temporary, _, payload = writer._named_publish_paths(target)
            token = "0" * 32 if shape == "another log" else writer._identity_digest
            record = {"version": 3, "kind": kind, "token": token, "root": str(case), "log_name": "c.log"}
            if kind in journals:
                writer._write_migration_manifest(record, kind=kind, create=True)
        (os.link if kind == "key" else os.rename)(target, payload)
        if shape in ("torn", "not a record"):
            payload.write_bytes(payload.read_bytes()[:-9] if shape == "torn" else b"[]\n")
        if shape == "two inodes":
            temporary.write_bytes(payload.read_bytes())
        elif shape != "no temp":
            os.link(payload, temporary)
        if shape == "another name":
            os.link(payload, payload.with_name("another"))
        ours = shape in ("ours", "no temp")
        in_use = _patched(m._ConnectorLogWriter, _unlink_if_identity=staticmethod(lambda name, *args, held=temporary: name != held and real(name, *args)))
        with in_use if shape == "temp in use" else contextlib.nullcontext(), opened() as writer:
            assert (payload.exists(), temporary.exists()) == (not ours, not ours), (kind, shape)
            if kind in journals:
                with contextlib.nullcontext() if ours else _refuses(f"{kind}: {shape} was adopted", FileExistsError):
                    writer._write_migration_manifest(record, kind=kind, create=True)
            assert target.exists() == (ours or kind == "key"), (kind, shape)


def _torn_first_journal_child(kind, code, max_bytes, backup_count):
    """Return a child which exits with `code` halfway through writing the first record of its `kind` journal."""
    return rf'''
real_write = os.write
real_manifest = mod._ConnectorLogWriter._write_migration_manifest
armed = {{"value": False}}
def publish(self, manifest, kind="migrate", create=False):
    if create and kind == "{kind}":
        armed["value"] = True
    return real_manifest(self, manifest, kind=kind, create=create)
def partial_journal(fd, data):
    if armed["value"]:
        armed["value"] = False
        real_write(fd, data[:max(1, len(data) // 2)])
        os._exit({code})
    return real_write(fd, data)
mod._ConnectorLogWriter._write_migration_manifest = publish
os.write = partial_journal
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes={max_bytes}, backup_count={backup_count}, lock_root=sys.argv[3])
if "{kind}" == "rotate":
    writer.write("x")
'''


def test_connector_log_first_journal_create_partial_restart_is_discarded(tmp):
    """A torn initial record is discarded: the migration retries with its history kept, and rotations go on within bounds."""
    history = b"".join(f"{index:02d}\n".encode() for index in range(12))
    for kind, data, limit, backups, code in (("migrate", history, 16, 2, 184), ("rotate", b"A" * 31, 32, 1, 185)):
        (case := Path(tmp) / f"first-{kind}-journal-crash").mkdir()
        path, lock_root = case / "first.log", case / "lock-root"
        _restart(path, limit, backups, lock_root=lock_root)  # the seed start
        path.write_bytes(data)
        _run_child(_torn_first_journal_child(kind, code, limit, backups), path, lock_root, code=code)
        for _ in range(4):
            with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=limit, backup_count=backups, lock_root=lock_root)) as writer:
                _ = kind == "rotate" and writer.write("x")
            window = [slot.read_bytes() for slot in reversed(_window(path))]
            assert len(window) == backups + 1 and all(len(slot) <= limit for slot in window), (kind, window)
            assert kind == "rotate" or b"".join(window) == history, window
        assert not list(lock_root.glob(f"*.{kind}.json")) and not list(lock_root.glob("*.json.tmp")), kind
        assert not list(case.glob(f".first.log.{kind}-*.tmp")), kind


def test_connector_log_first_journal_create_rejects_and_preserves_tampered_record(tmp):
    """Malformed first-create journal bytes are never repaired in place."""
    for kind in ("migrate", "rotate"):
        case = Path(tmp) / f"tampered-first-{kind}"
        case.mkdir()
        path = case / "tampered.log"
        lock_root = case / "lock-root"
        max_bytes = 16 if kind == "migrate" else 32
        seed = _mod()._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=1, lock_root=lock_root)
        journal = (seed._migration_manifest_path() if kind == "migrate" else seed._rotation_manifest_path())
        seed.close()
        tampered = b"{\"version\":3,\"state\":\n"
        journal.write_bytes(tampered)
        with _refuses(f"tampered {kind} journal was adopted"):
            _mod()._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=1, lock_root=lock_root)
        assert journal.read_bytes() == tampered


def _crash_after_journal_publish_script(kind):
    return rf'''
real_write = mod._ConnectorLogWriter._write_migration_manifest
def publish_then_crash(self, manifest, kind="migrate", create=False):
    result = real_write(self, manifest, kind=kind, create=create)
    if create and kind == "{kind}":
        os._exit(173)
    return result
mod._ConnectorLogWriter._write_migration_manifest = publish_then_crash
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1,
                                 lock_root=sys.argv[3])
if "{kind}" == "rotate":
    writer.write("x")
'''


def test_connector_log_collision_after_migration_journal_publish_is_preserved(tmp):
    """Recovery never deletes a planned migration temp it did not create."""
    m = _mod()
    for kind in ("migrate", "rotate"):
        path = Path(tmp) / f"{kind}-collision.log"
        if kind == "migrate":
            path.write_bytes(b"history\n" * 8)
        else:
            path.write_bytes(b"A" * 31)
        writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
        token = writer._identity_digest
        lock_root = writer._owner.lock_root
        writer.close()
        if kind == "migrate":
            # Probe the stable inode/token first, then make the next startup
            # perform migration so the crash occurs at journal publication.
            path.write_bytes(b"history\n" * 8)
        _run_child(_crash_after_journal_publish_script(kind), path, lock_root, code=173)
        journal = lock_root / f"{token}.{kind}.json"
        manifest = json.loads(journal.read_text(encoding="utf-8"))
        planned = manifest["planned_temporaries"]
        assert planned and not manifest["created_temporaries"]
        collision = Path(planned[0])
        collision.write_bytes(b"KEEP-PLANNED-COLLISION")

        restarted = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
        restarted.close()
        assert collision.read_bytes() == b"KEEP-PLANNED-COLLISION"


def _crash_after_first_stage_script(kind):
    return rf'''
real_write = mod._ConnectorLogWriter._write_migration_temp
def write_then_crash(self, data, mode, name=None, directory=None):
    result = real_write(self, data, mode, name=name, directory=directory)
    if name is not None and ".{kind}-" in str(name):
        os._exit(177)
    return result
mod._ConnectorLogWriter._write_migration_temp = write_then_crash
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=1,
                                 lock_root=sys.argv[3])
if "{kind}" == "rotate":
    writer.write("x")
'''


def test_connector_log_preparing_cleanup_rejects_forged_envelope(tmp):
    """A staged name the writer cannot prove it wrote survives cleanup: a bad MAC in an older connector's temp, or a new inode; an older temp intact but not claimed yet goes."""
    m = _mod()
    for row, (kind, claimed, forged) in enumerate((("migrate", True, None), ("migrate", False, None), ("migrate", False, b""), ("rotate", True, b"FOREIGN-AT-CLAIMED-NAME\n"), ("rotate", True, b""))):
        case = Path(tmp) / f"forged-envelope-{row}"
        case.mkdir()
        path = case / "forged.log"
        if kind == "migrate":
            path.write_bytes(b"history\n" * 8)
        else:
            path.write_bytes(b"A" * 31)
        writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1)
        lock_root = writer._owner.lock_root
        writer.close()
        if kind == "migrate":
            path.write_bytes(b"history\n" * 8)

        _run_child((OLDER + "older()\n") * (kind == "migrate") + _crash_after_first_stage_script(kind), path, lock_root, code=177)
        token = writer._identity_digest
        journal = lock_root / f"{token}.{kind}.json"
        manifest = json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])
        staged = Path(manifest["planned_temporaries"][0])
        if kind == "rotate":
            # The journal claimed the staged inode; a new inode at its name stays, even an empty one.
            assert str(staged) in manifest["created_temporaries"], manifest
            _rebind(staged, forged)
        elif forged is None:
            header, payload = staged.read_bytes().split(b"\n", 1)
            fields = header.split(b":")
            # The data, size and digest remain valid; only the unforgeable field is
            # changed.  A v1/public-only parser would incorrectly delete this.
            assert len(fields) == 9, fields
            fields[-1] = (b"0" if fields[-1] != b"0" else b"1") * len(fields[-1])
            forged = b":".join(fields) + b"\n" + payload
            staged.write_bytes(forged)
        _ = claimed or journal.write_bytes(journal.read_bytes().split(b"\n", 1)[0])  # that release named a temp before it claimed it

        restarted = m._ConnectorLogWriter(path, max_bytes=32, backup_count=1, lock_root=lock_root)
        restarted.close()
        assert (staged.read_bytes() if staged.exists() else None) == (forged if claimed or forged else None), row


def _crash_after_first_replace_script(kind):
    max_bytes = 16 if kind == "migrate" else 32
    backup_count = 2 if kind == "migrate" else 1
    return rf'''
real_replace = os.replace
calls = [0]
def replace_then_crash(*args):
    real_replace(*args)
    calls[0] += 1
    if calls[0] == 1:
        os._exit(174)
os.replace = replace_then_crash
writer = mod._ConnectorLogWriter(sys.argv[2], max_bytes={max_bytes}, backup_count={backup_count},
                                 lock_root=sys.argv[3])
if "{kind}" == "rotate":
    writer.write("x")
'''


def test_connector_log_prepared_migration_recovery_streams_legacy_paths(tmp):
    """Prepared recovery hashes old active/source paths incrementally."""
    m, path = _mod(), Path(tmp) / "prepared-streaming.log"
    source = path.with_name("prepared-streaming.log.2")
    source.write_bytes(b"SRC0000\n")
    path.write_bytes(b"ACT0000\nACT0001\nACT0002\n")
    child = r'''
def mark_then_crash(self, manifest, index, kind):
    if kind == "migrate":
        os._exit(176)
    return original_mark(self, manifest, index, kind)
original_mark = mod._ConnectorLogWriter._mark_destination_publishing
mod._ConnectorLogWriter._mark_destination_publishing = mark_then_crash
mod._ConnectorLogWriter(sys.argv[2], max_bytes=16, backup_count=2)
'''
    _run_child(child, path, code=176)
    lock_root = m._ConnectorOwnership._IDENTITY_LOCK_ROOT
    journals = list(lock_root.glob("*.migrate.json"))
    assert len(journals) == 1, [item.name for item in journals]

    original_read_bytes = Path.read_bytes
    guarded = {path.resolve(), source.resolve()}
    armed = {"value": True}

    def reject_legacy_whole_read(candidate):
        if armed["value"] and Path(candidate).resolve() in guarded:
            raise AssertionError("prepared recovery read a legacy path wholesale")
        return original_read_bytes(candidate)

    original_recover = m._ConnectorLogWriter._recover_migration

    def recover_then_disarm(self):
        try:
            return original_recover(self)
        finally:
            armed["value"] = False

    Path.read_bytes = reject_legacy_whole_read
    m._ConnectorLogWriter._recover_migration = recover_then_disarm
    try:
        m._ConnectorLogWriter(path, max_bytes=16, backup_count=2).close()
    finally:
        Path.read_bytes = original_read_bytes
        m._ConnectorLogWriter._recover_migration = original_recover
    assert not list(lock_root.glob("*.migrate.json"))
    assert not source.exists()
    assert all(item.stat().st_size <= 16 for item in path.parent.glob("prepared-streaming.log*"))


def test_connector_log_recovery_rejects_a_rebound_journal_destination(tmp):
    """Migration and rotation recovery fail closed before replacing a rebound slot."""
    m = _mod()
    for kind, seed, backup, limit, backups in (("migrate", b"".join(f"{i:02d}\n".encode() for i in range(12)), None, 16, 2), ("rotate", b"A" * 31, b"B" * 10, 32, 1)):
        path = Path(tmp) / f"{kind}-rebound.log"
        path.write_bytes(seed)
        rebound = path.with_name(f"{path.name}.1")
        _ = backup and rebound.write_bytes(backup)
        writer = m._ConnectorLogWriter(path, max_bytes=limit, backup_count=backups)
        lock_root = writer._owner.lock_root
        writer.close()
        path.write_bytes(seed)
        _run_child(_crash_after_first_replace_script(kind), path, lock_root, code=174)
        rebound.write_bytes(b"LIVE-WRITER\n")
        with _refuses(f"{kind} recovery overwrote a rebound destination"):
            m._ConnectorLogWriter(path, max_bytes=limit, backup_count=backups, lock_root=lock_root)
        assert rebound.read_bytes() == b"LIVE-WRITER\n", kind


def test_connector_log_recovery_refuses_a_generation_missing_its_staged_replacement(tmp):
    """A crashed generation that cannot finish as journaled is refused before any slot changes."""
    m = _mod()
    # Crashes just before or after replacing the named slot, so a journal publish cannot move it.
    rotate_child = r'''
real_replace = os.replace
def replace_then_crash(source, destination, **kwargs):
    hit = os.path.basename(destination) == os.path.basename(sys.argv[2]) + sys.argv[4]
    if hit and sys.argv[5] == "before":
        os._exit(178)
    real_replace(source, destination, **kwargs)
    if hit:
        os._exit(178)
os.replace = replace_then_crash
if sys.argv[4] == "mark":  # crash once the generation is marked, before any slot acts
    real_mark = mod._ConnectorLogWriter._mark_generation_publishing
    mod._ConnectorLogWriter._mark_generation_publishing = lambda self, manifest: (real_mark(self, manifest), os._exit(178))
mod._ConnectorLogWriter(sys.argv[2], max_bytes=32, backup_count=int(sys.argv[6]), lock_root=sys.argv[3]).write("x")
'''
    history = b"".join(f"{i:02d}\n".encode() for i in range(12))
    rotate, T, D, gone = ("rotate", 2, {"": b"A" * 31, ".1": b"B" * 10}, rotate_child, 178), "temporary", "destination", "has no staged replacement"
    # Damage is (journal slot, its temp or destination, change; None deletes); rotation slots are .2 (renamed
    # from .1), .1 (staged), active.
    rows = (("migrate", 2, {"": history}, _crash_after_first_replace_script("migrate"), 174, "", "", ((1, T, None),), gone),
            (*rotate, ".2", "after", ((1, T, None),), gone),  # .1 unmarked, its temp deleted
            (*rotate, ".2", "before", ((0, D, lambda p: p.write_bytes(b"FOREIGN\n")),), "destination was rebound"),  # a foreign .2
            (*rotate, ".2", "before", ((0, D, lambda p: p.write_bytes(b"FOREIGN\n")), (1, D, None)), "destination was rebound"),  # and no .1
            # .2 still awaits its rename when a later slot refuses
            (*rotate, ".2", "before", ((1, T, lambda p: p.write_bytes(p.read_bytes()[:-4] + b"XXXX")),), "temp digest mismatch"),
            (*rotate, ".2", "before", ((1, D, lambda p: _rebind(p, b"FOREIGN\n")),), "destination was rebound"),
            (*rotate, ".1", "after", ((2, D, lambda p: p.write_bytes(b"FOREIGN\n")),), "destination content changed"),
            # .3 renames .2 and .2 is an unlink: a rebound .2 refuses before .3 is renamed
            ("rotate", 3, {"": b"A" * 31, ".2": b"C" * 10}, rotate_child, 178, ".3", "before",
             ((1, D, lambda p: _rebind(p, b"FOREIGN\n")),), "destination was rebound"),
            # a foreign .2 behind a pending unlink of .3 refuses before .3 is unlinked
            ("rotate", 3, {"": b"A" * 31, ".1": b"B" * 10, ".3": b"C" * 10}, rotate_child, 178, "mark", "",
             ((1, D, lambda p: p.write_bytes(b"FOREIGN\n")),), "destination was rebound"))
    for i, (kind, backups, seed, child, code, slot, when, damage, refusal) in enumerate(rows):
        path, max_bytes = Path(tmp) / f"{kind}-{i}.log", 16 if kind == "migrate" else 32
        for suffix, data in seed.items():
            path.with_name(path.name + suffix).write_bytes(data)
        writer = m._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=backups)
        lock_root = writer._owner.lock_root
        writer.close()
        path.write_bytes(seed[""])
        _run_child(child, path, lock_root, slot, when, backups, code=code)
        journal = lock_root / f"{writer._identity_digest}.{kind}.json"
        destinations = json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])["destinations"]
        for index, key, change in damage:
            (change or Path.unlink)(Path(destinations[index][key]))
        slots = {p.name: p.read_bytes() for p in (journal, *Path(tmp).glob(path.name + "*"))}
        with _refuses(f"row {i}: {kind} recovery accepted a generation it cannot finish") as caught:
            m._ConnectorLogWriter(path, max_bytes=max_bytes, backup_count=backups, lock_root=lock_root)
        assert refusal in str(caught[0]), (i, caught)
        assert {p.name: p.read_bytes() for p in (journal, *Path(tmp).glob(path.name + "*"))} == slots, i
        assert kind == "migrate" or path.read_bytes() in (b"A" * 31, b"FOREIGN\n"), i


def test_connector_cli_preserves_custom_log_path(tmp):
    """`connector --log PATH` reaches the existing log_path API unchanged."""
    m = _mod()
    path = str(Path(tmp) / "explicit.log")
    seen = {}
    original = m.ConnectorApp
    old_argv = sys.argv

    class FakeConnectorApp:
        def __init__(self, *args, **kwargs):
            seen.update(args=args, kwargs=kwargs)

        def run(self):
            return None

    m.ConnectorApp = FakeConnectorApp
    try:
        sys.argv = ["discord_mb.py", "connector", "identity", "--token", "token", "--log", path]
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                m._cli()
            except SystemExit as exc:
                assert exc.code == 0, f"connector parser rejected --log (exit {exc.code})"
    finally:
        sys.argv = old_argv
        m.ConnectorApp = original

    assert seen["args"] == ("identity",)
    assert seen["kwargs"]["log_path"] == path


def test_connector_ownership_never_blocks_on_its_own_sidecar(tmp):
    """One acquisition must not report its own lock as another owner's.

    Two candidate pathnames can reach a single sidecar file -- on Windows the
    8.3 short name of %TEMP% beside the long name realpath returns, and on
    POSIX a symlinked parent directory.  Byte-range locks are per file, so the
    second name contended with the lock the same call had just taken and the
    connector refused to start at all, permanently (issue #217).
    """
    m, real = _mod(), Path(tmp) / "real"
    real.mkdir()
    (Path(tmp) / "link").symlink_to(real, target_is_directory=True)
    aliased = Path(tmp) / "link" / "self-block.log"
    aliased.write_bytes(b"")

    owner = m._ConnectorOwnership(aliased)
    try:
        assert owner._path_handles, "acquisition held no sidecar at all"
        assert len(owner._path_handles) == len(owner._path_lock_paths)
        held = {m.os.path.realpath(str(path)) for path in owner._path_lock_paths}
        assert len(held) == len(owner._path_lock_paths), ("one sidecar file was locked twice through aliased names")

        # The alias collapse must not disable exclusion: a genuine second
        # owner of the same log still has to be refused.
        try:
            second = m._ConnectorOwnership(real / "self-block.log")
        except m._ConnectorOwnershipError:
            second = None
        else:
            second.close()
        assert second is None, "a second owner acquired a held connector log"
    finally:
        owner.close()

    reacquired = m._ConnectorOwnership(real / "self-block.log")
    try:
        assert reacquired._path_handles, "lock was not released on close"
    finally:
        reacquired.close()
