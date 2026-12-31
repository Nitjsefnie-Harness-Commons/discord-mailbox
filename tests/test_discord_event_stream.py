"""The bounded leech streams: the event stream leeches follow and `leech.log`, with both platforms' lock paths."""
# pylint: disable=subprocess-run-check
# Every subprocess.run below is a probe whose exit status is the
# assertion; check=True would raise before the test could read it.
import contextlib
import functools
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from unittest import TestCase, mock

import _gateway
import _util

MB = os.path.join(_util.SCRIPTS, "discord_mb.py")


def _mod():
    return _util.load(MB, "mb_event_stream")


def _segments(directory):
    return sorted(Path(directory).glob("events.*.jsonl"))


def _record(index):
    return json.dumps({"event": "message", "n": index}, ensure_ascii=False)


def test_event_stream_keeps_total_storage_within_the_documented_bound(tmp):
    """Continuous events keep one active segment plus `retain` retired ones."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=256, retain=2)) as writer:
        for index in range(400):
            writer.write(_record(index))
        segments = _segments(tmp)
        assert len(segments) == 3, [p.name for p in segments]
        total = sum(p.stat().st_size for p in segments)
        # The bound is (retain + 1) segments of max_bytes, plus at most one
        # record of overshoot per segment (records are never split).
        assert total <= 3 * (256 + 128), total
        assert writer.generation > 3, writer.generation


def test_event_stream_never_splits_a_record(tmp):
    """Every surviving line is one complete JSON object, multi-byte included."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=200, retain=2)) as writer:
        for index in range(200):
            writer.write(json.dumps({"n": index, "body": "žluťoučký kůň " * 3},
                                    ensure_ascii=False))
    seen = 0
    for segment in _segments(tmp):
        raw = segment.read_bytes()
        assert raw.endswith(b"\n"), segment.name
        for line in raw.splitlines():
            payload = json.loads(line.decode("utf-8"))   # raises on a split record
            assert payload["body"].startswith("žluťoučký")
            seen += 1
    assert seen > 0


def test_event_stream_writes_an_oversized_record_whole(tmp):
    """A record larger than a segment is never truncated to fit the bound."""
    m = _mod()
    big = json.dumps({"event": "message", "body": "x" * 500})
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=64, retain=2)) as writer:
        writer.write(_record(0))
        writer.write(big)
        writer.write(_record(1))
    lines = []
    for segment in _segments(tmp):
        lines.extend(segment.read_bytes().splitlines())
    assert big.encode("utf-8") in lines


def test_event_stream_new_master_starts_a_fresh_generation(tmp):
    """A replacement master retires its predecessor's segments and legacy log."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=256, retain=2)) as first:
        for index in range(40):
            first.write(_record(index))
        first_generation = first.generation
    (Path(tmp) / "events.jsonl").write_text("legacy\n", encoding="utf-8")

    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=256, retain=2)) as second:
        assert second.generation > first_generation
        assert _segments(tmp) == [second.path]
        assert not (Path(tmp) / "events.jsonl").exists()


def test_event_stream_prune_tolerates_an_undeletable_segment(tmp):
    """Windows refuses to delete a segment a reader holds open; bound recovers."""
    m = _mod()
    writer = m._EventStreamWriter(tmp, max_bytes=128, retain=1)
    real_unlink = Path.unlink
    refused = {"n": 0}

    def unlink(self, *args, **kwargs):
        if refused["n"] == 0 and self.name.startswith("events."):
            refused["n"] = 1
            raise PermissionError("held open by another process")
        return real_unlink(self, *args, **kwargs)

    try:
        Path.unlink = unlink
        for index in range(200):
            writer.write(_record(index))
    finally:
        Path.unlink = real_unlink
        writer.close()
    assert refused["n"] == 1, "the refusal never fired"
    assert len(_segments(tmp)) == 2, [p.name for p in _segments(tmp)]


def test_reader_attaches_at_the_live_end_without_replaying_history(tmp):
    """A leech joining mid-stream sees new events only."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=4096, retain=2)) as writer:
        writer.write(_record(0))
        reader = m._EventStreamReader.attach(tmp)
        assert reader.read() == []
        writer.write(_record(1))
        assert [json.loads(line)["n"] for line in reader.read()] == [1]


def test_reader_receives_every_event_exactly_once_across_rotations(tmp):
    """A leech attached before retention keeps receiving each new event once."""
    m = _mod()
    seen = []
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=200, retain=3)) as writer:
        reader = m._EventStreamReader.attach(tmp)
        for index in range(120):
            writer.write(_record(index))
            if index % 3 == 0:
                seen.extend(json.loads(line)["n"] for line in reader.read())
        seen.extend(json.loads(line)["n"] for line in reader.read())
    assert seen == list(range(120)), seen[:20]


def test_reader_drains_a_retired_segment_before_the_next_generation(tmp):
    """Events written just before a rotation are not lost to the new segment."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=4096, retain=3)) as writer:
        reader = m._EventStreamReader.attach(tmp)
        writer.write(_record(0))
        writer._rotate()
        writer.write(_record(1))
        writer._rotate()
        writer.write(_record(2))
        assert [json.loads(line)["n"] for line in reader.read()] == [0, 1, 2]
        assert reader.generation == writer.generation


def test_reader_reports_a_pruned_generation_as_an_explicit_gap(tmp):
    """Retention that outruns a leech is a named gap, not a silent replay."""
    m = _mod()
    gaps = []
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=4096, retain=1)) as writer:
        reader = m._EventStreamReader.attach(tmp, on_gap=gaps.append)
        writer.write(_record(0))
        for _ in range(3):
            writer._rotate()
        writer.write(_record(1))
        assert [json.loads(line)["n"] for line in reader.read()] == [1]
    assert len(gaps) == 1, gaps
    assert "pruned" in gaps[0]
    assert reader.generation == writer.generation


def test_reader_does_not_replay_when_a_generation_shrinks(tmp):
    """A size decrease inside one generation resyncs forward, never to zero."""
    m = _mod()
    gaps = []
    writer = m._EventStreamWriter(tmp, max_bytes=4096, retain=2)
    try:
        writer.write(_record(0))
        writer.write(_record(1))
        reader = m._EventStreamReader.attach(tmp, on_gap=gaps.append)
        writer.close()
        with open(writer.path, "wb") as fh:
            fh.write(b"")
        assert reader.read() == []
        assert reader.offset == 0
        assert len(gaps) == 1 and "shrank" in gaps[0], gaps
    finally:
        writer.close()


def test_reader_never_publishes_a_partial_record(tmp):
    """A half-written line waits for its newline instead of being emitted."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=4096, retain=2)) as writer:
        reader = m._EventStreamReader.attach(tmp)
        complete = _record(0).encode("utf-8")
        with open(writer.path, "ab") as fh:
            fh.write(complete + b"\n")
            fh.write(b'{"event": "message", "n": 1')      # still being written
        assert [json.loads(line)["n"] for line in reader.read()] == [0]
        with open(writer.path, "ab") as fh:
            fh.write(b"}\n")
        assert [json.loads(line)["n"] for line in reader.read()] == [1]


def test_reader_discards_a_partial_tail_left_in_a_retired_segment(tmp):
    """A record cut short by a crash cannot stall the cursor on a dead segment."""
    m = _mod()
    gaps = []
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=4096, retain=3)) as writer:
        reader = m._EventStreamReader.attach(tmp, on_gap=gaps.append)
        with open(writer.path, "ab") as fh:
            fh.write(b'{"event": "message", "n": 0')
        writer._rotate()
        writer.write(_record(1))
        assert [json.loads(line)["n"] for line in reader.read()] == [1]
    assert len(gaps) == 1 and "partial" in gaps[0], gaps


def test_reader_follows_a_legacy_single_file_stream(tmp):
    """A current leech still sees an older master's unsegmented events.jsonl."""
    m = _mod()
    legacy = Path(tmp) / "events.jsonl"
    legacy.write_text(_record(0) + "\n", encoding="utf-8")
    reader = m._EventStreamReader.attach(tmp)
    assert reader.generation == 0
    assert reader.read() == []
    with open(legacy, "a", encoding="utf-8") as fh:
        fh.write(_record(1) + "\n")
    assert [json.loads(line)["n"] for line in reader.read()] == [1]


def test_reader_waits_for_the_first_segment_then_reads_it_whole(tmp):
    """Attaching before the master's first segment replays that segment only."""
    m = _mod()
    reader = m._EventStreamReader.attach(tmp)
    assert reader.generation is None
    assert reader.read() == []
    with contextlib.closing(m._EventStreamWriter(tmp, max_bytes=4096, retain=2)) as writer:
        writer.write(_record(0))
        writer.write(_record(1))
        assert [json.loads(line)["n"] for line in reader.read()] == [0, 1]


def test_reader_honors_facade_open_monkeypatch(tmp):
    """Direct class calls retain the monolith's facade monkeypatch seam."""
    m = _mod()
    writer = m._EventStreamWriter(tmp, max_bytes=4096, retain=2)
    reader = m._EventStreamReader.attach(tmp)
    try:
        writer.write(_record(0))

        def denied_open(*_args, **_kwargs):
            raise OSError("injected event stream read failure")

        m.open = denied_open
        assert reader.read() == []
        m.open = open
        assert [json.loads(line)["n"] for line in reader.read()] == [0]
    finally:
        m.open = open
        writer.close()


def test_class_override_sync_is_independent_across_threads(tmp):
    """One facade call cannot suppress another thread's override sync."""
    m = _mod()
    entered = threading.Event()
    release = threading.Event()

    def hold_gap(_message):
        entered.set()
        assert release.wait(timeout=10)

    reader = m._EventStreamReader(tmp, on_gap=hold_gap)
    thread = threading.Thread(target=reader._gap, args=("hold",))
    thread.start()
    assert entered.wait(timeout=10)

    original_os = m.os
    probe = Path(tmp) / "probe"
    probe.write_bytes(b"identity")
    fake_os = types.SimpleNamespace(
        stat=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("injected stat failure")))
    m.os = fake_os
    try:
        assert m._ConnectorOwnership._identity_for(probe) is None
    finally:
        m.os = original_os
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_leech_log_rotates_within_a_bounded_window(tmp):
    """The shared human log keeps one active file plus the backups no directory holds, the newest lines in order."""
    m, lines = _mod(), [f"[leech 1234] tail error {index:03d}" for index in range(200)]
    for count, held in ((1, None), (1, 1), (3, None), (3, 1), (3, 2), (3, 3)):
        path = Path(tmp) / f"{count}-{held}" / "leech.log"
        path.parent.mkdir()
        _ = held and (path.with_name(f"leech.log.{held}").mkdir(), path.with_name(f"leech.log.{held}").joinpath("kept").write_text("KEPT", encoding="utf-8"))
        with m._LeechLogWriter(path, max_bytes=256, backup_count=count) as writer:
            _ = [writer.write(line) for line in lines]
        files = sorted(p for p in path.parent.glob("leech.log*") if p.suffix != ".lock" and p.is_file())
        assert [p.name for p in files] == ["leech.log", *(f"leech.log.{index}" for index in range(1, count + 1) if index != held)], (count, held, files)
        assert all(p.stat().st_size <= 256 for p in files), (count, held)
        window = "".join(p.read_text(encoding="utf-8") for p in reversed(files)).splitlines()
        assert window == lines[-len(window):], (count, held, window)
        assert held is None or [(p.name, p.read_text(encoding="utf-8")) for p in path.with_name(f"leech.log.{held}").iterdir()] == [("kept", "KEPT")], (count, held)


def test_leech_log_writes_an_oversized_line_whole(tmp):
    """One line larger than the bound is kept intact rather than split."""
    path, long_line = Path(tmp) / "leech.log", "[leech 1234] " + "y" * 300
    with _mod()._LeechLogWriter(path, max_bytes=64, backup_count=1) as writer:
        _ = [writer.write(line) for line in ("first", long_line)]
    assert path.read_text(encoding="utf-8").splitlines() == [long_line]


def test_leech_log_survives_concurrent_leech_processes(tmp):
    """Real concurrent writers keep every line intact and the file bounded."""
    _mod()                    # fail early if the module cannot load at all
    path = Path(tmp) / "leech.log"
    # The template's own body uses %-placeholders for the child to fill in,
    # so the outer substitution stays %-formatted too rather than mixing two
    # conventions in one string.
    # pylint: disable=consider-using-f-string
    program = (
        "import os, sys\n"
        "sys.path.insert(0, %r)\n"
        "import _util\n"
        "m = _util.load(%r, 'mb_event_stream_child')\n"
        "w = m._LeechLogWriter(%r, max_bytes=4096, backup_count=1)\n"
        "for i in range(120):\n"
        "    w.write('[leech %%d] line %%03d %%s' %% (os.getpid(), i, 'z' * 40))\n"
        % (os.path.dirname(os.path.abspath(__file__)), MB, str(path)))
    # pylint: enable=consider-using-f-string
    children = [subprocess.Popen([sys.executable, "-c", program])
                for _ in range(4)]
    for child in children:
        assert child.wait(timeout=120) == 0, child.returncode

    files = sorted(p for p in Path(tmp).glob("leech.log*")
                   if not p.name.endswith(".lock"))
    assert [p.name for p in files] == ["leech.log", "leech.log.1"], files
    assert sum(p.stat().st_size for p in files) <= 2 * (4096 + 128)
    lines = []
    for candidate in files:
        lines.extend(candidate.read_text(encoding="utf-8").splitlines())
    assert lines, "no surviving lines"
    for line in lines:
        # An interleaved append would break this shape; a raced rotation would
        # leave a half line behind.
        assert line.startswith("[leech "), line
        assert line.endswith("z" * 40), line


def test_shared_lock_uses_flock_on_posix(tmp):
    """The POSIX branch takes a real exclusive flock and releases it."""
    if importlib.util.find_spec("fcntl") is None:
        return                                   # not applicable on this host
    m = _mod()
    lock = m._SharedFileLock(Path(tmp) / "leech.log.lock", timeout=0.2)
    other = m._SharedFileLock(Path(tmp) / "leech.log.lock", timeout=0.2)
    lock.acquire()
    try:
        try:
            other.acquire()
        except m._SharedLockError:
            pass
        else:
            other.release()
            raise AssertionError("a second holder acquired the same lock")
    finally:
        lock.release()
    other.acquire()                              # freed by the release above
    other.release()


def test_shared_lock_uses_msvcrt_on_windows(tmp):
    """The Windows branch locks/unlocks one byte through msvcrt.locking."""
    m = _mod()
    calls = []
    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK = 3
    fake.LK_UNLCK = 0
    fake.locking = lambda fd, mode, size: calls.append((mode, size))
    previous = sys.modules.get("msvcrt")
    sys.modules["msvcrt"] = fake
    try:
        path = Path(tmp) / "leech.log"
        writer = m._LeechLogWriter(path, max_bytes=4096, backup_count=1)
        writer._lock._windows = True
        writer.write("[leech 1234] windows path")
        writer.close()
    finally:
        if previous is None:
            sys.modules.pop("msvcrt", None)
        else:
            sys.modules["msvcrt"] = previous
    assert calls == [(3, 1), (0, 1)], calls
    assert (Path(tmp) / "leech.log.lock").stat().st_size == 1
    assert path.read_text(encoding="utf-8") == "[leech 1234] windows path\n"


def test_leech_log_write_survives_a_platform_without_either_primitive(tmp):
    """A diagnostic is never dropped because the lock could not be taken."""
    m = _mod()
    path = Path(tmp) / "leech.log"
    writer = m._LeechLogWriter(path, max_bytes=4096, backup_count=1,
                               timeout=0.05)

    def refuse(self, fh):
        raise m._SharedLockError("no locking primitive")

    original = m._SharedFileLock._lock_handle
    try:
        m._SharedFileLock._lock_handle = refuse
        writer.write("[leech 1234] unlockable platform")
    finally:
        m._SharedFileLock._lock_handle = original
    assert path.read_text(encoding="utf-8") == "[leech 1234] unlockable platform\n"


def test_the_connector_emits_into_the_bounded_event_stream(tmp):
    """With one record to a segment, only the last two events are still on disk."""
    from discord_mb_lib import connector as c

    async def script(client):
        for msg_id in (101, 102, 103):
            await client.handlers["on_message"](client.message(msg_id, _gateway.ALICE, "hello", client.dm(1)))
    with mock.patch.object(c, "_EventStreamWriter", functools.partial(c._EventStreamWriter, max_bytes=1, retain=1)):
        client = _gateway.run(tmp, script)
    kept = [json.loads(line) for p in _segments(Path(tmp) / "state") for line in p.read_text(encoding="utf-8").splitlines()]
    assert [e["msg_id"] for e in kept] == ["102", "103"], f"the connector's events are not in the bounded stream: {kept}"
    assert kept == client.events[-2:], f"the stream differs from the events on stdout: {kept}, {client.events}"
    assert not (Path(tmp) / "state" / "events.jsonl").exists(), "the unbounded event log is back"


def test_the_leech_follows_the_stream_and_logs_a_gap_through_the_bounded_log(tmp, capsys):
    """No connector to follow; then one that prunes the segment the leech stands in and goes away."""
    m = _mod()
    pidfile = Path(tmp) / "connector.pid"
    log_path = Path(tmp) / "leech.log"

    def prune():
        for _ in range(3):
            writer._rotate()
        writer.write(_record(1))
    naps = iter((prune, lambda: (writer.write(_record(2)), pidfile.unlink())))
    with contextlib.closing(m._EventStreamWriter(tmp, retain=1)) as writer, mock.patch.multiple(
            m, state_dir=lambda identity: Path(tmp), is_connector_process=lambda pid, identity: True,
            time=types.SimpleNamespace(**{**vars(time), "sleep": lambda _seconds: next(naps)()}),
            _LeechLogWriter=functools.partial(m._LeechLogWriter, max_bytes=1, backup_count=1)):
        with TestCase().assertRaises(SystemExit) as refused:
            m.leech_main("me")
        assert refused.exception.code == 1, f"a leech with no connector must exit 1, not {refused.exception.code}"
        refusal = log_path.read_text(encoding="utf-8")
        assert refusal.count("\n") == 1, f"the refusal is not one terminated log line: {refusal!r}"
        pidfile.write_text(str(os.getpid()), encoding="utf-8")
        m.leech_main("me", claude_pid=os.getpid(), flavor="claude")
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e.get("n") for e in events] == [None, 1, 2], f"the leech lost the event after the gap or the one written just before its connector stopped: {events}"
    gap, last = (p.read_text(encoding="utf-8") for p in (log_path.with_name("leech.log.1"), log_path))
    assert "was pruned before it drained" in gap, f"the gap never reached the leech's bounded log: {gap}"
    assert "leech exiting: master connector" in last, f"the leech did not log that its connector went away: {last}"
    assert all(log.endswith("\n") and log.count("\n") == 1 for log in (gap, last)), f"one line, one terminator: {gap, last}"


def test_a_record_the_disk_has_no_room_for_leaves_no_part_behind(tmp):
    """A raw write to a nearly full disk stores what fits and says how much; the next one fails."""
    m = _mod()
    with contextlib.closing(m._EventStreamWriter(tmp)) as writer:
        reader, handle, room = m._EventStreamReader.attach(tmp), writer._fh, [10, 5]

        def write(data):
            if not room:
                raise OSError(28, "No space left on device")
            return handle.write(data[:room.pop()])
        writer._fh = types.SimpleNamespace(write=write, seek=handle.seek, truncate=handle.truncate)
        with TestCase().assertRaises(OSError):
            writer.write(_record(1))
        writer._fh = handle
        writer.write(_record(2))
        assert [line.decode() for line in reader.read()] == [_record(2)]
