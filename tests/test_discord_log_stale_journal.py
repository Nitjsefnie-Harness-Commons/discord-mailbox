#!/usr/bin/env python3
"""A rotation journal a crash left never blocks a later start."""
import contextlib
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _util  # noqa: E402
from test_discord_log_rotation import LIMIT, _fixture_lock_root, _hidden, _mod, _patched, _rebind, _refuses, _restart, _run_child, _window  # noqa: E402

# Exits 178 once the slot ending in argv[3] is replaced, or the swap record written ("record"); "bg" rotates on the worker.
CRASH_ROTATION = r'''
W, real_replace = mod._ConnectorLogWriter, os.replace
if sys.argv[4] == "bg":
    W._BACKGROUND_ROTATION_MIN_BYTES, W._BACKGROUND_ROTATION_HEADROOM, real_record = 0, 16, W._write_rotation_record
    W._write_rotation_record = lambda self, context: (real_record(self, context), sys.argv[3] == "record" and os._exit(178))
os.replace = lambda source, destination, **kwargs: (real_replace(source, destination, **kwargs), os.fspath(destination).endswith(sys.argv[3]) and os._exit(178))
writer = W(sys.argv[2], max_bytes=32, backup_count=2)
for i in range(9):
    writer.write(f"crash {i}")
'''


def _crashed(case, at, mode):
    """case/connector.log, its rotation crashed at `at`; two active lines let a background one start."""
    case.mkdir(parents=True)
    lines = [f"line {i:02d}\n".encode() for i in range(10)]
    for name, data in (("connector.log", lines[8:]), ("connector.log.1", lines[4:8]), ("connector.log.2", lines[:4])):
        (case / name).write_bytes(b"".join(data))
    _run_child(CRASH_ROTATION, case / "connector.log", at, mode, code=178)
    return case / "connector.log"


def _rotate(path):
    with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)) as writer:
        for i in range(9):
            writer.write(f"other {i}")


def test_a_journal_whose_file_returns_after_another_file_rotated_the_log_is_discarded(tmp):
    """Moved aside, another file logged to, then put back: it starts, writing no slot."""
    lock_root = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT
    for mode, at, edited in (("sync", ".2", False), ("sync", ".2", True), ("sync", ".1", False), ("bg", "record", False), ("bg", ".1", False)):
        path = _crashed(Path(tmp) / f"{mode}{at}-{edited}", at, mode)
        aside, temps = path.with_name("aside"), _hidden(path.parent)
        os.replace(path, aside)
        _rotate(path)
        if edited:  # the staged copy is then the only one
            aside.write_bytes(b"EDITED\n")
        before = [aside.read_bytes(), *(p.read_bytes() for p in _window(path)[1:])]
        os.replace(path, path.with_name("other.log"))
        os.replace(aside, path)
        with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)) as writer:
            assert [p.read_bytes() for p in _window(path)] == before and not list(lock_root.glob("*.rotate.*")), (mode, at, edited)
            writer.write("back")
            writer._rotation_manifest_path().with_suffix(".superseded").touch()  # with no journal
        _restart(path, LIMIT, 2)
        assert path.read_bytes().endswith(b"back\n") and not list(lock_root.glob("*.rotate.*")), (mode, at, edited)
        assert _hidden(path.parent) == (temps if edited else []), (mode, at, edited, temps, _hidden(path.parent))
    for index, other in enumerate(("other.log", "elsewhere/connector.log")):  # another log's writer
        path = _crashed(Path(tmp) / str(index), ".2", "sync")
        (path.parent / other).parent.mkdir(exist_ok=True)
        _rotate(path.parent / other)
        _rebind(path.with_name("connector.log.1"), b"FOREIGN\n")
        with _refuses(f"{other}: a writer on another log superseded this log's journal") as caught:
            _restart(path, LIMIT, 2)
        assert "destination was rebound" in str(caught[0]) and path.with_name("connector.log.1").read_bytes() == b"FOREIGN\n", caught


def _freed_inode_comes_next(directory, inode):
    """Hold each lower free inode number until `inode` comes back, then free it for the next create."""
    for n in range(64):
        (probe := directory / f"probe-{n}").touch()
        if probe.stat().st_ino == inode:
            probe.unlink()
            return True
    return False


def test_a_journal_whose_inode_number_the_restarts_new_log_takes_is_never_written_into_it(tmp):
    """The README's erasure: delete connector.log*, start again; the new log can get the crashed inode number."""
    m = _mod()
    for at, kept in (("record", [b"line 08\nline 09\n"]), (".1", [])):
        for reuse in ("the filesystem", "a model"):  # where no new file got the number back
            path = _crashed(Path(tmp) / f"{at}-{reuse}", at, "bg")
            inode, keep = path.stat().st_ino, path.with_name("keep")
            if reuse == "a model":
                os.link(path, keep)
            for slot in path.parent.glob("connector.log*"):
                slot.unlink()
            if reuse == "a model":  # the start's create gets the crashed inode, empty
                keep.write_bytes(b"")
            elif not _freed_inode_comes_next(path.parent, inode):
                continue

            def create(file, *args, keep=keep, real_open=open, **kwargs):
                if args[:1] == ("a+b",) and keep.exists() and not os.path.lexists(file):
                    os.replace(keep, file)
                return real_open(file, *args, **kwargs)
            with _patched(m, open=create):
                writer = m._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)
            with contextlib.closing(writer):
                journal = writer._rotation_manifest_path()
                writer.write("fresh")
            if path.stat().st_ino == inode:
                break
        print(f"  {at}: inode reuse by {reuse}")
        assert path.stat().st_ino == inode, "the restart's new log did not take the crashed inode number"
        assert path.read_bytes() == b"fresh\n" and not list(journal.parent.glob(journal.stem + ".*")) and _hidden(path.parent) == [], at
        assert [p.read_bytes() for p in _window(path)[1:]] == kept, at  # the only copy left, published


def test_a_failed_rotation_in_an_active_the_start_created_is_recovered(tmp):
    """Only the start's first recovery leaves an active it created alone."""
    path = Path(tmp) / "connector.log"
    with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)) as writer:
        writer.write("x" * 20)
        with _patched(writer, _publish_in_place=mock.Mock(side_effect=OSError("injected"))), _refuses("the rotation ran past its fault", OSError):
            writer.write("y" * 20)  # faults at the truncate, after the stage published .1
        writer.write("z")
    assert [p.read_bytes() for p in _window(path)] == [b"z\n", b"x" * 20 + b"\n"], _window(path)


def main():
    tests = [_fixture_lock_root(test) for test in _util.collect(globals())]
    return _util.runner(tests, "discordstalejournal_")


if __name__ == "__main__":
    raise SystemExit(main())
