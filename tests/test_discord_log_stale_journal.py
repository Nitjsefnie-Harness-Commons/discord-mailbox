"""A rotation or migration journal a crash left never blocks a later start."""
import contextlib
import ctypes
import hashlib
import json
import os
import struct
import sys
import types
from pathlib import Path
from unittest import mock

import _util
from test_discord_log_rotation import LIMIT, _hidden, _mod, _patched, _rebind, _refuses, _restart, _run_child, _window, pytestmark  # pylint: disable=unused-import

LONGS, REQUESTS = {"x86_64": 8, "aarch64": 8, "riscv64": 8, "s390x": 8, "loongarch64": 8, "i686": 4, "armv7l": 4}, {8: 0x80087601, 4: 0x80047601}
REUSES = ("the filesystem", "another program", "no generation", "only a handle")  # how a crashed inode number returns
# Exits 178 once the slot ending in argv[3] is replaced, the swap record is written ("record"), the active is emptied ("torn") or its rewrite is 8 bytes in ("overwrite"),
# the journal says swapped, or a digit argv[3] of bytes is copied into the active.
CRASH_ROTATION = r'''
W, real_replace = mod._ConnectorLogWriter, os.replace
if sys.argv[5:]:  # no generation; "bare": no handle either, and a birth of 1
    bare, real_birth, real_handle = sys.argv[5] == "bare", mod._StaleJournals._file_birth, mod._StaleJournals._file_handle
    mod._StaleJournals._file_birth, mod._StaleJournals._file_handle = staticmethod(lambda fd, stat_result: [1 if bare else real_birth(fd, stat_result)[0], None]), staticmethod(lambda fd: None if bare else real_handle(fd))
if sys.argv[4] == "bg":
    W._BACKGROUND_ROTATION_MIN_BYTES, W._BACKGROUND_ROTATION_HEADROOM, real_record, real_publish = 0, 16, W._write_rotation_record, W._publish_in_place
    W._write_rotation_record = lambda self, context: (real_record(self, context), sys.argv[3] == "record" and os._exit(178))
    W._drop_rotation_journal = lambda self, journal, real=W._drop_rotation_journal: os._exit(178) if sys.argv[3] == "swapped" else real(self, journal)
    W._publish_in_place = staticmethod(lambda path, temporary, *args, **kwargs: real_publish(path, temporary, *args, **kwargs) if temporary or sys.argv[3] != "torn" else (open(path, "r+b").truncate(0), os._exit(178)))
    if sys.argv[3] == "overwrite":
        W._publish_in_place = staticmethod(lambda *args, real_write=os.write, **kwargs: (setattr(os, "write", lambda fd, data: (real_write(fd, data[:8]), os._exit(178))), real_publish(*args, **kwargs)))
if sys.argv[3].isdigit():  # a migration's in-place copy, truncating the active inode
    W._publish_in_place = staticmethod(lambda path, temporary, *args, **kwargs: (f := open(path, "wb"), f.write(W._staged_payload(temporary.read_bytes())[0][:int(sys.argv[3])]), f.close(), os._exit(178)))
os.replace = lambda source, destination, **kwargs: (real_replace(source, destination, **kwargs), os.fspath(destination).endswith(sys.argv[3]) and os._exit(178))
if sys.argv[4] == "start":  # only a start, reading the log as born later in its generation and printing each fd read's length
    mod._StaleJournals._file_birth, W._read_rotation_bytes = staticmethod(lambda fd, stat_result: print("born") or [2, 7]), staticmethod(lambda src, start, end, real=W._read_rotation_bytes: print(end - start) or real(src, start, end))
    _ = W(sys.argv[2], max_bytes=32, backup_count=2).close(), sys.exit(0)
writer = W(sys.argv[2], max_bytes=32, backup_count=2)
with writer._thread_lock:  # a swap takes this lock and "crash 1" keeps the active within max_bytes (24 + 8 = 32), so the swap comes after it: a torn tail is both lines
    _ = [writer.write(f"crash {i}") for i in range(2)]
_ = [writer.write(f"crash {i}") for i in range(2, 9)]
'''


def _crashed(case, at, mode, *unreported):
    """case/connector.log after its rotation, or its migration, crashed at `at`."""
    case.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i:02d}\n".encode() for i in range(10)]  # two active lines let a background rotation start
    seed = (("connector.log", lines),) if mode == "migrate" else (("connector.log", lines[8:]), ("connector.log.1", lines[4:8]), ("connector.log.2", lines[:4]))
    _ = [(case / name).write_bytes(b"".join(data)) for name, data in seed], _run_child(CRASH_ROTATION, case / "connector.log", at, mode, *unreported, code=178)
    return case / "connector.log"


def _rotate(path, lines=9):
    with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)) as writer:
        _ = [writer.write(f"other {i}") for i in range(lines)]


def _journals(lock_root, digest=""):
    return [p.name for p in lock_root.glob(f"{digest}*") if p.suffix in (".json", ".swap", ".superseded")]


def test_a_journal_whose_file_returns_after_another_file_rotated_the_log_is_discarded(tmp):
    """Moved aside, another file logged to, then put back: it starts, writing no slot."""
    lock_root = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT
    rows = (("sync", ".2", None), ("sync", ".2", b"EDITED\n"), ("sync", ".1", None), ("bg", "record", None), ("bg", ".1", None), ("bg", "torn", None), ("bg", "overwrite", None), ("bg", "swapped", b""), ("migrate", ".2", None), ("migrate", ".2", None, "idle"))
    for mode, at, edited, *idle in rows:
        path = _crashed(Path(tmp) / f"{mode}{at}-{edited is None}{idle}", at, mode)
        aside, temps = path.with_name("aside"), [name for name in _hidden(path.parent) if not name.endswith(".held.tmp")]
        _ = os.replace(path, aside), _rotate(path, 0 if idle else 9)  # idle: moves no slot
        _ = edited is not None and aside.write_bytes(edited)  # the staged copy is then the only one; swapped: cut short after its tail was synced, not torn
        before = [b"crash 0\ncrash 1\n" if at in ("torn", "overwrite") else aside.read_bytes(), *(p.read_bytes() for p in _window(path)[1:])]  # the tail written back
        _ = os.replace(path, path.with_name("other.log")), os.replace(aside, path)
        with contextlib.closing(_mod()._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)) as writer:
            # A crashed migration leaves the active oversized: any start repacks it.
            assert (mode == "migrate" or [p.read_bytes() for p in _window(path)] == before) and not _journals(lock_root), (mode, at, edited, idle, _journals(lock_root))
            writer.write("back")
            _ = [journal.with_suffix(".superseded").touch() for journal in (writer._rotation_manifest_path(), writer._migration_manifest_path())]  # with no journal
        _restart(path, LIMIT, 2)
        assert path.read_bytes().endswith(b"back\n") and not _journals(lock_root), (mode, at, edited)
        assert _hidden(path.parent) == (temps if (edited or mode == "migrate") and not idle else []), (mode, at, edited, temps, _hidden(path.parent))
    for index, other in enumerate(("other.log", "elsewhere/connector.log")):  # another log's writer
        path = _crashed(Path(tmp) / str(index), ".2", "sync")
        _ = (path.parent / other).parent.mkdir(exist_ok=True), _rotate(path.parent / other)
        _rebind(path.with_name("connector.log.1"), b"FOREIGN\n")
        with _refuses(f"{other}: a writer on another log superseded this log's journal") as caught:
            _restart(path, LIMIT, 2)
        assert "destination was rebound" in str(caught[0]) and path.with_name("connector.log.1").read_bytes() == b"FOREIGN\n", caught
    # Two crashed files take turns at one path: each start marks the other's journal, whatever its own holds.
    path = _crashed(Path(tmp) / "turns", ".2", "sync")
    _ = os.replace(path, aside := path.with_name("aside")), os.replace(_crashed(Path(tmp) / "turns", ".2", "sync"), path.with_name("second")), os.replace(aside, path), _rotate(path)
    _ = os.replace(path, aside), os.replace(path.with_name("second"), path)
    _restart(path, LIMIT, 2)  # refuses unless the first file's start marked this journal


def _freed_inode_comes_next(directory, inode, name=None):
    """Hold each lower free inode number until `inode` comes back: as `name` if given, else freed for the next create."""
    for n in range(1024):
        if (number := ((probe := directory / (name or f"probe-{n}")).touch(), probe.stat().st_ino)[1]) == inode:
            return bool(name) or not probe.unlink()
        _ = name and os.replace(probe, directory / f"probe-{n}")
        if number > inode:  # past it: ext4 gives the lowest free number first
            return False
    return False


def _other(handle):  # another file's, of the same type and length
    return handle and [handle[0], f"{handle[1][:-1]}{int(handle[1][-1], 16) ^ 1:x}"]


def _recorded_birth(lock_root, case, edit=None):
    """`case`'s journal's birth; `edit` rewrites that ("birth") to an earlier one, of another generation, or its "handle" to another file's."""
    for journal in lock_root.glob("*.json"):
        first, rest = journal.read_bytes().split(b"\n", 1)
        if (record := json.loads(first))["root"] == str(case):
            born, generation = record["birth"]
            edits = {"birth": [born and born - 1, None if generation is None else generation ^ 1], "handle": _other(record.get("handle"))}
            _ = edit and journal.write_bytes(json.dumps({**record, edit: edits[edit]}).encode() + b"\n" + rest)
            return [born, generation]
    return None


def _generation(path):
    """The generation by the test's own FS_IOC_GETVERSION on a Linux machine of LONGS, else None."""
    if sys.platform.startswith("linux") and os.uname().machine in LONGS:  # the request's size field is the Python's long, as in the code
        with open(path, "rb") as file, contextlib.suppress(OSError):
            return int.from_bytes(__import__("fcntl").ioctl(file, REQUESTS[struct.calcsize("l")], bytes(8))[:4], sys.byteorder, signed=True)
    return None


def _handle(path):
    """[type, hex] by the test's own name_to_handle_at on Linux; None where it fails, repeats the inode number beside a zero generation, or is of a type a remount can change."""
    found, mount = ctypes.create_string_buffer(struct.pack("I", 128), 136), ctypes.c_int()
    with open(path, "rb") as file:
        if not sys.platform.startswith("linux") or all(ctypes.CDLL(None).name_to_handle_at(file.fileno(), b"", found, ctypes.byref(mount), flags) for flags in (0x1000, 0x1200)):
            return None
    size, kind = struct.unpack_from("Ii", found)
    return None if kind == 0x81 or (kind, size) == (1, 8) and not any(found.raw[12:16]) else [kind, found.raw[8:8 + size].hex()]


def _reported(path):
    """Whether the host reports a birth or generation, read by the test itself."""
    return bool(hasattr(os, "statx") and os.statx(path, os.STATX_BTIME).stx_btime_ns is not None or _generation(path) is not None or not sys.platform.startswith("linux") and os.name != "nt")


def test_the_inode_generation_is_requested_only_where_the_ioctl_encoding_is_the_generic_one(tmp):
    """_IOR('v', 1, long) of asm-generic/ioctl.h, whose size field is sizeof(long); alpha, mips, powerpc, sparc and parisc encode it otherwise."""
    _ = sys.platform.startswith("linux") or _util.skip("the generation is read on Linux only")
    birth = _mod()._ConnectorLogWriter._file_birth  # loaded before the stand-ins

    def ioctl(fd, number, buffer):  # FS_IOC_GETVERSION, which writes an int; any other call fails, so a non-generic machine fails on any ioctl
        assert (fd, number, buffer) == (file.fileno(), REQUESTS.get(LONGS.get(machine)), bytes(8)), (machine, number)
        return struct.pack("i", 7) + bytes(4)
    with open(__file__, "rb") as file:
        for machine in (*LONGS, "ppc64", "ppc64le", "mips", "mips64", "alpha", "sparc", "sparc64", "parisc", "parisc64"):
            with mock.patch("os.uname", return_value=os.uname_result(("Linux", "host", "6", "#1", machine))), mock.patch("struct.calcsize", lambda fmt, size=LONGS.get(machine, 8): {"l": size}[fmt]), mock.patch("fcntl.ioctl", ioctl):
                generation = birth(file.fileno(), os.fstat(file.fileno()))[1]
            assert generation == (7 if machine in LONGS else None), (machine, generation)


def test_a_creation_time_is_read_on_windows_from_a_fat_volume_only(tmp):
    """NTFS hands a name's creation time to the next file there, and gives a reused record another number."""
    birth, volume = (cls := _mod()._ConnectorLogWriter)._file_birth, cls._volume_format
    with open(__file__, "rb") as file:
        assert bool(volume(file.fileno())) == (os.name == "nt"), volume(file.fileno())  # the real call
    for name, known in (("FAT", True), ("FAT32", True), ("exFAT", True), ("NTFS", False), ("", False)):

        def lookup(handle, label, size, serial, longest, flags, found, count, name=name):
            assert (handle.value, label, size, serial, longest, flags, count) == (70, None, 0, None, None, None, 261), handle
            found.value = name or "FAT"
            return bool(name)  # "": the call fails
        with _patched(sys, platform="win32"), _patched(sys.modules, msvcrt=types.SimpleNamespace(get_osfhandle=lambda fd: fd * 10)), _patched(ctypes, WinDLL=lambda _dll, call=lookup: types.SimpleNamespace(GetVolumeInformationByHandleW=call)):
            assert birth(7, types.SimpleNamespace(st_birthtime=1.0, st_birthtime_ns=1234567890123456700)) == [1234567890123456700 if known else None, None], name


def test_a_file_handle_is_read_as_overlayfs_gives_it_and_only_where_it_tells_files_apart(tmp):
    """The second flag is asked where the first is refused; one that repeats the inode number beside a zero generation, or of the type FUSE numbers anew at a remount, is none."""
    _ = sys.platform.startswith("linux") or _util.skip("file handles are read on Linux only")
    number, none = bytes(range(8)), bytes(4)  # the rows' last but one is tmpfs's: a generation, then a 64-bit number
    for flags, kind, raw, known in ((0x1000, 1, number, True), (0x1200, 0xF8, number, True), (0x1000, 0x81, number + number[:4], False), (0x1000, 1, number[:4] + none, False), (0x1200, 0x81, number + none, False), (0x1000, 1, number + none, True), (None, 0, b"", False)):
        def call(fd, name, found, _mount, asked, flags=flags, kind=kind, raw=raw):
            assert (fd, name, found.raw[:4]) == (7, b"", struct.pack("I", 128)), (fd, name, found.raw)
            return -1 if asked != flags else struct.pack_into(f"Ii{len(raw)}s", found, 0, len(raw), kind, raw) or 0
        for libc in (types.SimpleNamespace(name_to_handle_at=call), types.SimpleNamespace()):  # the second lacks the call
            with mock.patch("ctypes.CDLL", return_value=libc):
                assert _mod()._ConnectorLogWriter._file_handle(7) == ([kind, raw.hex()] if known and vars(libc) else None), (flags, kind, raw)


def test_a_journal_whose_inode_number_a_new_log_takes_is_dropped_writing_nothing(tmp):
    """After the README's erasure a new log, there or elsewhere, made by the start or not, can get the crashed inode number."""
    ran, exempt, lock_root = set(), set(), (m := _mod())._ConnectorOwnership._IDENTITY_LOCK_ROOT
    rows = (("bg", "record", "."), ("bg", ".1", "."), ("bg", "torn", "."), ("sync", ".2", "."), ("migrate", ".2", "."), ("bg", "record", "away"), ("bg", "record", "back"), ("bg", "torn", "back"), ("migrate", ".2", "back"))
    for (mode, at, where), reuse, model in ((row, reuse, model) for row in rows for reuse in REUSES for model in (False, True)):
        if model and (mode, at, where, reuse, False) in ran:  # a model only where no freed number came back
            continue
        path = _crashed(Path(tmp) / f"{mode}{at}{where}-{reuse}-{model}", at, mode, *["generation"] * (reuse == "only a handle"))
        handle, _ = _handle(path), [hold.unlink() for hold in path.parent.glob(".*.held.tmp")]  # as the erasure does
        if (handle is None if reuse == "only a handle" else reuse != "the filesystem" and _recorded_birth(lock_root, path.parent) == [None, None] and not _reported(path)):  # nothing tells them apart (Windows)
            exempt.add((mode, at, where, reuse))
            continue
        target, keep, inode = path.with_name("connector.log" if where == "." else f"{where}.log"), path.with_name("keep"), path.stat().st_ino
        _ = at == "torn" and (os.replace(path, aside := path.with_name("aside")), _rotate(path), os.replace(aside, path)), model and os.link(path, keep)  # torn: superseded, so its tail is written back
        _ = where == "back" and _rebind(path, b"" if at == "torn" else b"BACK\n")  # any file at the crashed path, renamed in: its number stays free
        _ = [slot.unlink() for slot in path.parent.glob("connector.log*" if where == "." else "*connector.log*") if slot != path or where != "back"]
        left = sorted((p.name, p.read_bytes()) for p in path.parent.glob("*connector.log*") if p.is_file() and p != target)
        if model:  # the kept crashed inode, emptied, for the start's create or another program's file
            _ = keep.write_bytes(b""), reuse != "the filesystem" and (os.replace(keep, target), _recorded_birth(lock_root, path.parent, "handle" if reuse == "only a handle" else "birth"))
        elif not _freed_inode_comes_next(target.parent, inode, reuse != "the filesystem" and target.name):  # another program's empty file takes it
            continue
        elif target.exists() and handle is not None:
            assert (now := _handle(target)) != handle and (now[0], len(now[1])) == (handle[0], len(handle[1])), (now, handle)

        def create(file, flags, *args, keep=keep, target=target, real_open=os.open, **kwargs):
            if flags & os.O_EXCL and keep.exists() and Path(file) == target:
                os.replace(keep, file)
                flags &= ~os.O_EXCL
            return real_open(file, flags, *args, **kwargs)
        with _patched(m.os, open=create), mock.patch("fcntl.ioctl", side_effect=OSError(25, "ENOTTY")) if reuse == "no generation" else _patched(m._StaleJournals, _file_birth=staticmethod(lambda fd, stat_result: [None, None])) if reuse == "only a handle" else contextlib.nullcontext():  # overlayfs, then NFSv3
            writer = m._ConnectorLogWriter(target, max_bytes=LIMIT, backup_count=2)
        with contextlib.closing(writer):
            digest, _ = writer._identity_digest, writer.write("fresh")
        if target.stat().st_ino == inode:
            ran.add((mode, at, where, reuse, model))
            _restart(target, LIMIT, 2)
            now = sorted((p.name, p.read_bytes()) for p in path.parent.glob("*connector.log*") if p.is_file() and p != target)
            assert target.read_bytes() == b"fresh\n" and not _journals(lock_root, digest) and now == left, (mode, at, where, reuse, model)
    assert all({row + (reuse, False), row + (reuse, True)} & ran or row + (reuse,) in exempt for row in rows for reuse in REUSES), sorted(ran)


def _bare(m, born=None, handle=None):
    """The start reads a birth of `born`, no generation and `handle`."""
    return _patched(m._StaleJournals, _file_birth=staticmethod(lambda fd, stat_result: [born, None]), _file_handle=staticmethod(lambda fd: handle))


def test_a_hidden_link_keeps_a_crashed_logs_inode_number_until_its_journal_goes(tmp):
    """Without a generation or a handle: the journal is no other file's, and the crashed file keeps it whatever its birth says while the link is there."""
    _ = os.name == "nt" and _util.skip("no link is made on Windows")
    m, lock_root, window = _mod(), _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT, [b"".join(f"line {i:02d}\n".encode() for i in range(*span)) for span in ((8, 10), (4, 8), (0, 4))]
    crashes = ((("sync", ".2"), [b"", window[0] + b"crash 0\ncrash 1\n", window[1]]), (("bg", "record"), [b"crash 0\ncrash 1\n", *window[:2]]), (("migrate", ".2"), window))
    rows = (("replaced", True, b"OTHER\n", 2, "superseded"), ("deleted", True, b"OTHER\n", 2, "superseded"), ("same", True, None, 2, "recovered"), ("alias", True, None, 2, "recovered"), ("same", False, None, None, "recovered"),
            ("same", True, b"OTHER\n", 2, "kept"), ("same", False, b"OTHER\n", None, "kept"), ("equal handle", False, b"OTHER\n", None, "kept"), ("same", False, b"OTHER\n", 1, "kept"), ("same", False, b"OTHER\n", 2, "dropped"), ("same", True, b"", 2, "emptied"), ("same", False, b"", None, "emptied"),
            *(("same", False, b"OTHER\n", 1 + shift, expected) for shift, expected in ((3600 * 10 ** 9, "kept"), (900 * 10 ** 9 - 200, "kept"), (3600 * 10 ** 9 + 10 ** 7, "dropped"))), ("same", False, b"", 1 + 3600 * 10 ** 9, "emptied"))  # FAT's local time after a zone change; a float reads it 200 ns off
    for ((mode, at), recovered), (since, held, content, born, expected) in ((crash, row) for crash in crashes for row in rows):
        path = _crashed(Path(tmp) / f"{mode}-{since}-{held}-{content}-{born}", at, mode, "bare")
        [hold], [journal], aside, inode = path.parent.glob(".connector.log.*.held.tmp"), lock_root.glob("*.json"), path.with_name("aside"), path.stat().st_ino
        assert hold.stat().st_ino == inode and json.loads(journal.read_bytes().split(b"\n", 1)[0])["held"] is True, (mode, hold)
        _ = held or hold.unlink(), since == "alias" and os.link(path, aside), since == "replaced" and os.replace(path, aside), since == "deleted" and [slot.unlink() for slot in _window(path)]
        assert since != "equal handle" or journal.write_bytes(data := journal.read_bytes().replace(b'"handle":null', b'"handle":[1,"00"]', 1)) and b'"handle":[1,"00"]' in data, data
        assert (since != "deleted" or not _freed_inode_comes_next(path.parent, inode)) and (content is None or path.write_bytes(content) == len(content)), mode
        expected = ("kept" if mode == "migrate" else "recovered") if expected == "emptied" else expected  # a migration's emptied active is no state of it

        def files(path=path):
            return {p.name: p.read_bytes() for p in (*path.parent.iterdir(), *lock_root.iterdir()) if p.is_file() and not p.name.endswith((".lock", ".superseded"))}
        before = files()
        with _bare(m, born, [1, "00"] if since == "equal handle" else None), _refuses(f"{mode}, {since}: started") if expected == "kept" else contextlib.nullcontext():
            m._ConnectorLogWriter(aside if since == "alias" else path, max_bytes=LIMIT, backup_count=2).close()
        assert journal.with_suffix(".superseded").exists() == (expected == "superseded"), (mode, since, held, content, born)
        if expected in ("kept", "superseded"):
            assert files() == before, (mode, since, held, content, born, before, files())
        if since == "replaced":  # the crashed log is put back
            with _bare(m, born):
                _ = os.replace(path, path.with_name("other.log")), os.replace(aside, path), m._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2).close()
        if expected == "recovered" or since == "replaced":
            assert [p.read_bytes() for p in _window(path)] == recovered and _hidden(path.parent) == [] == _journals(lock_root), (mode, since, held, content, born, files())
        if expected == "dropped":
            assert [p.read_bytes() for p in _window(path)] == [before[p.name] for p in _window(path)] and not _journals(lock_root), (mode, files())
        _ = [(lock_root / name).unlink() for name in _journals(lock_root)]


def test_a_hidden_link_goes_with_its_journal_and_is_made_only_where_nothing_else_tells_files_apart(tmp):
    """No migration or rotation leaves one, a failed one included, and none depends on it."""
    _ = os.name == "nt" and _util.skip("no link is made on Windows")
    m, tried, stuck = _mod(), [], []
    cls, lock_root, fault = m._ConnectorLogWriter, m._ConnectorOwnership._IDENTITY_LOCK_ROOT, mock.Mock(side_effect=OSError("injected"))
    for background, (name, generation, handle) in ((bg, row) for bg in (False, True) for row in (("made", None, None), ("refused", None, None), ("swapped", None, None), ("generation", 7, None), ("handle", None, [1, "00"]))):
        path, foreign = Path(tmp) / f"{name}-{background}" / "connector.log", Path(tmp) / f"{name}-{background}" / "foreign"
        _ = path.parent.mkdir(), path.write_bytes(b"line\n" * 20), foreign.write_bytes(b"FOREIGN\n"), tried.clear()

        def link(source, target, *args, real=os.link, name=name, foreign=foreign, **kwargs):
            if (held := os.fspath(target).endswith(".held.tmp")) and (tried.append(target) or name == "refused"):
                raise OSError(1, "injected")
            return real(foreign if held and name == "swapped" else source, target, *args, **kwargs)

        def unlink(path, *args, real=Path.unlink, **kwargs):
            if path.name.endswith(".held.tmp") and stuck:
                raise OSError(13, stuck.pop())
            return real(path, *args, **kwargs)
        with mock.patch("os.link", link), mock.patch.object(Path, "unlink", unlink), _patched(m._StaleJournals, _file_birth=staticmethod(lambda fd, stat_result, generation=generation: [None, generation]), _file_handle=staticmethod(lambda fd, handle=handle: handle)), \
                _patched(cls, _BACKGROUND_ROTATION_MIN_BYTES=0 if background else 1 << 62, _BACKGROUND_ROTATION_HEADROOM=16):
            with _patched(cls, _write_migration_temp=fault), _refuses(name, OSError):
                cls(path, max_bytes=LIMIT, backup_count=2)
            assert _hidden(path.parent) == [] == _journals(lock_root) and bool(tried) == (handle is generation is None), (name, tried)
            with contextlib.closing(cls(path, max_bytes=LIMIT, backup_count=2)) as writer:
                hold, seams = writer._hold_path(path), ("_write_migration_temp", "_publish_in_place")
                for seam in seams:
                    with _patched(cls, **{seam: fault}), _refuses(name, OSError):
                        _ = [writer.write(f"refused {i}") for i in range(9)]
                    assert seam != seams[0] or _hidden(path.parent) == [] == _journals(lock_root), (name, background, _hidden(path.parent))
                    _ = name == "made" and stuck.append("write"), [writer.write(f"other {i}") for i in range(9)]  # its next removal fails, and the one after that works
            assert _hidden(path.parent) == [] == _journals(lock_root) == stuck and path.read_bytes().endswith(b"other 8\n"), (name, background, _hidden(path.parent))
            _rebind(hold, link=foreign if name == "refused" else path)  # left by a kill once its journal was gone, or another file's
            _ = name == "made" and stuck.append("start"), cls(path, max_bytes=LIMIT, backup_count=2).close()
            assert _hidden(path.parent) == [hold.name] * (name in ("made", "refused")) and not stuck, (name, background, _hidden(path.parent))
            _ = cls(path, max_bytes=LIMIT, backup_count=2).close(), name == "refused" and _rotate(path)
            assert _hidden(path.parent) == [hold.name] * (name == "refused") and foreign.read_bytes() == b"FOREIGN\n", (name, background, _hidden(path.parent))


def _edit_swap(sidecar, content):
    """Rewrite a .swap record's active: an empty tail, which every file starts with, or a cut (-14 reads "cra" of the 16-byte tail)."""
    raw, empty = sidecar.read_bytes(), hashlib.sha256(b"").hexdigest()
    (record := json.loads(raw[40:40 + int.from_bytes(raw[:8], "big")]))["destinations"][-1].update({"empty tail": {"tail": "", "tail_sha256": empty, "size": 0, "sha256": empty}, "a negative cut": {"cut": -14}, "a huge cut": {"cut": 2 ** 63}, "an infinite cut": {"cut": float("inf")}}[content])
    sidecar.write_bytes(len(payload := json.dumps(record).encode()).to_bytes(8, "big") + hashlib.sha256(payload).digest() + payload)


def test_a_journal_is_dropped_for_another_generation_or_a_later_birth_without_its_bytes(tmp):
    """The crashed file recovers unless its generation differs, or it reads as born later or by another handle of the type and length and holds no non-empty state its journal recorded."""
    seen, lock_root, window = [], _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT, [b"".join(f"line {i:02d}\n".encode() for i in range(*span)) for span in ((8, 10), (4, 8), (0, 4))]
    overwritten = b"crash 0\nline 09\ncrash 0\ncrash 1\n"  # the tail's first line written over the prefix's, the tail itself not yet reached
    writes = {"other": b"OTHER\n", "empty tail": b"OTHER\n", "a start of the tail": b"crash 0\n", "the tail then more": b"crash 0\ncrash 1\nnext\n", "published": window[0], "a backup's": window[2], "a long foreign file": b"OTHER\n" * 2000, "its prefix, the tail and more": window[0] + b"crash 0\ncrash 1\nmore\n", "a negative cut": b"craZZZ", "a huge cut": b"craZZZ", "an infinite cut": b"craZZZ",
              "overwritten": overwritten, "overwritten, a tail byte changed": overwritten[:-2] + b"2\n", "overwritten, a byte shorter": overwritten[1:]}
    rows = [("torn", "bg", edit, None) for edit in ("same", "old", "unknown", "earlier", "later", "handle", "handle type", "handle length", "handle damaged")] + [("overwrite", "bg", edit, None) for edit in ("later", "handle")] + [("record", "bg", edit, content) for edit, content in (("later", None), ("later?", None), ("generation", None), ("handle", None), ("handle", "other"))] + [("record", "bg", "later", content) for content in (
        "other", "empty tail", "a start of the tail", "the tail then more", "unreadable", "no slots", "a long foreign file", "its prefix, the tail and more", "a negative cut", "a huge cut", "an infinite cut", *(key for key in writes if key.startswith("overwritten")))]
    for index, (at, mode, edit, content) in enumerate(rows + [(".2", "migrate", "later", content) for content in (None, "other", "published", "a backup's")] + [(".2", "migrate", "later?", None)]):  # later?: the generation unknown; torn: empty
        path = _crashed(Path(tmp) / str(index), at, mode, *["generation"] * (asked := edit.startswith("handle")))  # a handle is read only without a generation
        first, rest = (journal := next(lock_root.glob("*.json"))).read_bytes().split(b"\n", 1)
        (born, generation), handle = (record := json.loads(first)).pop("birth"), record.pop("handle")
        assert handle == (_handle(path) if generation is None else None) and record.pop("held") is (handle is generation is None and os.name != "nt"), (handle, record)
        if hasattr(os, "statx") or not sys.platform.startswith("linux"):  # an independent read; none on Windows
            assert born == (os.statx(path, os.STATX_BTIME).stx_btime_ns if hasattr(os, "statx") else None if os.name == "nt" else round(os.stat(path).st_birthtime * 10 ** 9)), born
        assert generation == (None if asked else _generation(path)), generation
        if edit.startswith(("earlier", "later")) and born is None or edit == "generation" and generation is None or edit.startswith("handle") and handle is None:
            edit, content = "same", None  # what this platform or file system does not record
        birth = {"old": None, "unknown": [None, None], "earlier": [born and born + 1, generation], "later": [born and born - 1, generation], "later?": [born and born - 1, None]}.get(edit, [born, generation if edit != "generation" else generation ^ 1])
        shown = _other(handle) if edit == "handle" else [handle[0] + 1, _other(handle)[1]] if edit == "handle type" else [handle[0], _other(handle)[1] + "00"] if edit == "handle length" else 7 if edit == "handle damaged" else handle
        _ = journal.write_bytes(json.dumps(record if birth is None else {**record, "birth": birth, "handle": shown}).encode() + b"\n" + rest + {"unreadable": b"{}\n", "no slots": json.dumps({**record, "destinations": [], "sidecar": None}).encode() + b"\n"}.get(content, b"")), content in writes and path.write_bytes(writes[content]), content in ("empty tail", "a negative cut", "a huge cut", "an infinite cut") and _edit_swap(journal.with_suffix(".swap"), content)
        before, dropped = [p.read_bytes() for p in _window(path)], edit == "generation" or (edit == "handle" or edit.startswith("later")) and (at == "torn" or content in ("other", "empty tail", "a backup's", "unreadable", "no slots", "a long foreign file", "its prefix, the tail and more", "a negative cut", "a huge cut", "an infinite cut", "overwritten, a tail byte changed", "overwritten, a byte shorter"))
        with mock.patch("fcntl.ioctl", side_effect=OSError(25, "ENOTTY")) if edit.startswith("handle") else contextlib.nullcontext():
            _ = setattr(writer := _mod()._ConnectorLogWriter, "_rewrite_matches", lambda self, entry, data, real=writer._rewrite_matches: seen.append(len(data)) or real(self, entry, data)), writer(path, max_bytes=LIMIT, backup_count=2).close()  # a read past the tail and one byte fails the long row; kept: the tail is written back over a start of it or an overwrite, the tail then more stays
        assert max(seen, default=0) < len(writes["a long foreign file"]) and (len(writes.get(content, b"")) > LIMIT or [p.read_bytes() for p in _window(path)] == (before if dropped else window if mode == "migrate" else [writes[content] if content == "the tail then more" else b"crash 0\ncrash 1\n", *window[:2]])) and not _journals(lock_root), (at, mode, edit, content, [p.read_bytes() for p in _window(path)])


def test_a_later_birth_keeps_the_journal_of_a_log_its_in_place_publish_left_partial(tmp):
    """Read as born later in its generation, a non-empty active in a state its journaled in-place publish passes through resumes it; any other is dropped."""
    lock_root, window, long = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT, [b"".join(f"line {i:02d}\n".encode() for i in range(*span)) for span in ((8, 10), (4, 8), (0, 4))], b"OTHER\n" * 12000
    edits = {"unmarked": {"publish_state": None}, "replaced": {"in_place": False}, "rebound": {"publish_identity": ["0", "1"], "before_identity": ["0", "1"]}, "moved": {"before_identity": ["0", "1"]}, "entry moved": {"before_entry_identity": ["0", "1"]}, "staged elsewhere": {"temporary_identity": ["0", "1"]}, "staged entry elsewhere": {"temporary_entry_identity": ["0", "1"]}, "renamed": {}, "not a file": {}}  # each alone keeps the journal unproven, or recovery refuses it
    for index, (written, content, edit) in enumerate(((5, None, None), (0, None, None), (5, long, None), (5, window[0] + b"more\n", None), (5, copied := b"".join(window[::-1]) + window[0][:5], None), (5, huge := b"OLD\n" * 20000 + window[0][:5], "huge"), *((5, None, edit) for edit in edits))):  # 0: empty, dropped as before; copied: past the old bytes
        assert (path := _crashed(Path(tmp) / str(index), written, "migrate")).read_bytes() == window[0][:written], path.read_bytes()
        first, *records, last = (journal := next(lock_root.glob("*.migrate.json"))).read_bytes().splitlines(keepends=True)
        (entry := (record := json.loads(last))["destinations"][-1]).update({**edits, "huge": {"before_size": 80000, "before_sha256": hashlib.sha256(huge[:80000]).hexdigest()}}.get(edit, {}))
        _ = (temp := Path(entry["temporary"])) and edit == "renamed" and (os.replace(temp, f"{temp}x"), entry.update(temporary=f"{temp}x")), edit == "not a file" and (temp.unlink(), getattr(os, "mkfifo", os.mkdir)(temp), entry.update(temporary_identity=(node := [str(os.stat(temp).st_dev), str(os.stat(temp).st_ino)]), temporary_entry_identity=node))
        _ = journal.write_bytes(b"".join([json.dumps({**json.loads(first), "birth": [1, 7], "held": False}).encode() + b"\n", *records, json.dumps(record).encode() + b"\n"])), content and path.write_bytes(content)
        before, kept = [p.read_bytes() for p in _window(path)], bool(written and content in (None, copied, huge) and edit in (None, "huge"))
        out = _run_child(CRASH_ROTATION, path, "-", "start", code=0, timeout=120).stdout.split()  # a FIFO must not hang the start; no read over 64 KiB: past the payload and one byte (long), of huge's old bytes in one piece
        assert b"born" in out and max((int(n) for n in out if n != b"born"), default=0) <= 1 << 16 and entry["destination"] == str(path) and not _journals(lock_root) and (content == long or [p.read_bytes() for p in _window(path)] == (window if kept else before)) and (_hidden(path.parent) == []) == kept, (written, content and content[:20], edit, [p.read_bytes() for p in _window(path)], _hidden(path.parent))


def test_a_swapped_rotation_completes_with_appends_that_end_like_its_tail(tmp):
    """Once "swapped" is journaled the rewrite was cut: the tail then a cut's worth of appends ending in it (the same two lines) is the tail and more."""
    lock_root, path = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT, _crashed(Path(tmp), "swapped", "bg")
    assert path.read_bytes() == b"crash 0\ncrash 1\n" and path.write_bytes(b"crash 0\ncrash 1\n" * 2) == 32, path.read_bytes()
    _restart(path, LIMIT, 2)
    assert path.read_bytes() == b"crash 0\ncrash 1\n" * 2 and not _journals(lock_root), (path.read_bytes(), _journals(lock_root))


def test_a_crashed_log_moved_before_its_next_start_keeps_its_journal_until_it_returns(tmp):
    """A torn rotation's tail is only in the .swap record: a start at the moved file's path refuses, writing nothing."""
    lock_root, path, moved = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT, _crashed(Path(tmp), "torn", "bg"), Path(tmp) / "b" / "connector.log"
    _ = moved.parent.mkdir(), os.replace(path, moved)
    journals, slots = sorted(_journals(lock_root)), [p.read_bytes() for p in _window(path)]
    with _refuses("a start at the moved file's path dropped its journal", OSError):
        _restart(moved, LIMIT, 2)
    assert sorted(_journals(lock_root)) == journals and journals[-1].endswith(".swap") and [moved.read_bytes(), *(p.read_bytes() for p in _window(path))] == [b"", *slots], journals
    _rotate(path)  # another file logs at the vacant path, superseding the journal; then the crashed file returns
    _ = os.replace(path, path.with_name("other.log")), os.replace(moved, path)
    journals, real = sorted(_journals(lock_root)), (m := _mod())._ConnectorLogWriter._classify_rotation
    with _patched(m._ConnectorLogWriter, _classify_rotation=lambda self, entries: (os.replace(path, moved), path.write_bytes(b""), real(self, entries))[2]), _refuses("the start wrote the torn tail into an empty file put at the log path meanwhile") as caught:
        m._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=2)
    assert "in-place publish" in str(caught[0]) and sorted(_journals(lock_root)) == journals and path.read_bytes() == moved.read_bytes() == b"", (caught, journals)
    _ = os.replace(moved, path), _restart(path, LIMIT, 2)
    assert path.read_bytes() == b"crash 0\ncrash 1\n" and not _journals(lock_root), path.read_bytes()


def test_a_failed_rotation_in_an_active_the_start_created_is_recovered(tmp):
    """Only the start itself treats an active it created as a new file."""
    with contextlib.closing(_mod()._ConnectorLogWriter(path := Path(tmp) / "connector.log", max_bytes=LIMIT, backup_count=2)) as writer:
        writer.write("x" * 20)
        with _patched(writer, _publish_in_place=mock.Mock(side_effect=OSError("injected"))), _refuses("the rotation ran past its fault", OSError):
            writer.write("y" * 20)  # faults at the truncate, after the stage published .1
        writer.write("z")
    assert [p.read_bytes() for p in _window(path)] == [b"z\n", b"x" * 20 + b"\n"] and (not _util.POSIX_MODES or path.stat().st_mode & 0o777 == 0o600), (_window(path), oct(path.stat().st_mode))
