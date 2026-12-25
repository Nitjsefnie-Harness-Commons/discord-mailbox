"""A connector log failure never disables logging for good or lifecycle control."""
import asyncio
import contextlib
import io
import itertools
import json
import os
import threading
from pathlib import Path
from unittest import mock

import _gateway
import _util
from test_discord_log_rotation import LIMIT, _envelope, _filled, _hidden, _killed, _mod, _patched, _rebind, _refuses, _restart, _window, pytestmark  # pylint: disable=unused-import
from test_discord_log_stale_journal import _crashed, _edit_swap


def test_a_deleted_backup_is_absent_and_later_writes_succeed(tmp):
    """A temp cleaner removing connector.log.1 must not refuse every later write."""
    m = _mod()
    path = Path(tmp) / "connector.log"
    writer = _filled(m, path)
    try:
        path.with_name("connector.log.1").unlink()
        for i in range(12):  # appends into the active file, then rotates through the gap
            writer.write(f"after {i:02d}")
    finally:
        writer.close()
    with _refuses("a closed writer reopened its log without ownership", OSError) as caught:
        writer.write("after close")
    assert "not open" in str(caught[0]), caught
    assert [p.name for p in _window(path)] == ["connector.log", "connector.log.1", "connector.log.2"]
    assert all(p.stat().st_size <= LIMIT for p in _window(path))
    assert "after 11" in path.read_text(encoding="utf-8")


def test_a_replaced_backup_or_a_vanished_owned_file_is_still_refused(tmp):
    """Only a backup with no directory entry left is absent; any other change refuses."""
    m = _mod()
    owned = Path(tmp) / "connector.pid"
    owned.write_text("1", encoding="utf-8")
    owner = m._ConnectorOwnership(owned)
    try:
        owned.unlink()
        with _refuses("the owned file vanishing was read as an absent backup", m._ConnectorOwnershipError) as caught:
            owner.revalidate()
        assert "namespace path was replaced" in str(caught[0]), caught
    finally:
        owner.close()

    def foreign_file(backup):
        backup.with_name("foreign").write_bytes(b"FOREIGN\n")
        os.replace(backup.with_name("foreign"), backup)

    def dangling_link(backup):
        backup.unlink()
        try:
            os.symlink(backup.with_name("missing-target"), backup)
        except (OSError, NotImplementedError):
            _util.skip("this platform cannot create a symlink")
    real = {name: m._ConnectorLogWriter.__dict__[name] for name in
            ("_journal_file_state", "_write_migration_manifest", "_write_migration_temp", "_cleanup_journal_temp", "_fsync_directory")}

    def hardlink(backup):
        backup.with_name("external").write_bytes(b"EXTERNAL\n")
        backup.unlink()
        os.link(backup.with_name("external"), backup)

    def hardlink_at(name, method, fault=True, when=lambda *args: True):  # swap .1 when the rotation reaches `method`
        def row(backup):
            def swap_then_fault(self, *args, **kwargs):
                if not when(*args):
                    return real[method](self, *args, **kwargs)
                setattr(m._ConnectorLogWriter, method, real[method])
                hardlink(backup)
                if fault:
                    raise OSError("injected fault")
                return real[method](self, *args, **kwargs)
            setattr(m._ConnectorLogWriter, method, swap_then_fault)
        row.__name__ = name
        return row
    staging_fault = hardlink_at("hardlink_then_staging_fault", "_write_migration_temp")

    def rotation_then_hardlink_staging_fault(backup):  # a completed rotation clears its own mark
        writer.write("x" * 25)
        staging_fault(backup)
    for replace in (foreign_file, hardlink_at("hardlink_mid_rotation", "_journal_file_state", fault=False),
                    hardlink_at("hardlink_then_journal_fault", "_write_migration_manifest"),
                    hardlink_at("hardlink_then_journal_create_fsync_fault", "_fsync_directory"),
                    staging_fault, rotation_then_hardlink_staging_fault,
                    hardlink_at("hardlink_then_publish_mark_fault", "_write_migration_manifest",
                                when=lambda manifest, *_: any("publish_state" in d for d in manifest["destinations"])),
                    hardlink_at("hardlink_then_fault_after_journal_unlink", "_cleanup_journal_temp"), dangling_link):
        path = Path(tmp) / replace.__name__ / "connector.log"
        path.parent.mkdir()
        writer = _filled(m, path)
        try:
            replace(path.with_name("connector.log.1"))
            for attempt in range(2):  # the refusal holds on every later write
                with _refuses(f"{replace.__name__}: a changed backup was accepted", (m._ConnectorOwnershipError, OSError)) as caught:
                    writer.write("refused")
                assert "namespace path was replaced" in str(caught[0]) or (attempt == 0 and str(caught[0]) == "injected fault"), caught
        finally:
            for name, attribute in real.items():
                setattr(m._ConnectorLogWriter, name, attribute)
            writer.close()
        assert "refused" not in path.read_text(encoding="utf-8")


def test_a_slot_swapped_during_a_rotation_is_refused_and_never_written(tmp):
    """A backup or the active swapped before a rotation or its recovery ends refuses every write until the swap is undone; no line is lost."""
    m = _mod()
    cls = m._ConnectorLogWriter
    for seam, victim in (("_publish_in_place", "connector.log"), ("_adopt_rotated_identities", "connector.log.1"), ("_adopt_rotated_identities", "connector.log"),
                         ("_cleanup_journal_temp", "connector.log"), ("_snapshot_published_names", "connector.log")):
        path = Path(tmp) / f"{seam}-{victim}" / "connector.log"
        path.parent.mkdir()
        writer, target, aside = _filled(m, path), path.with_name(victim), path.with_name("aside")
        before = [p.read_bytes() for p in _window(path)]

        def swap(*args, writer=writer, seam=seam, real=getattr(writer, seam), target=target, aside=aside):  # once; the instance attribute shadows the method
            delattr(writer, seam)
            os.replace(target, aside)
            target.write_bytes(b"FOREIGN\n")
            return real(*args)
        with contextlib.closing(writer):
            if seam == "_snapshot_published_names":  # only the recovery after a failed rotation gets there
                with _patched(writer, _publish_in_place=mock.Mock(side_effect=OSError("injected"))), _refuses("the rotation ran past its fault", OSError):
                    writer.write("refused")
            setattr(writer, seam, swap)
            for attempt in range(2):  # the refusal holds on the write after it
                in_place = seam == "_publish_in_place" and attempt == 0
                with _refuses(f"{seam}: write {attempt} accepted a swapped {victim}", RuntimeError if in_place else m._ConnectorOwnershipError) as caught:
                    writer.write("refused")
                assert str(caught[0]) == ("connector log destination changed before in-place publish: " if in_place else
                                          f"connector log {'identity' if target == path else 'namespace path'} was replaced while owned: ") + str(target), caught
                assert target.read_bytes() == b"FOREIGN\n", seam  # swapped, and never written
            os.replace(aside, target)
            writer.write("z" * 25)
        assert [p.read_bytes() for p in _window(path)] == [b"z" * 25 + b"\n", *before[:2]], (seam, victim)
    for background in (False, True)[:2 * (os.name != "nt")]:
        path, swapped = Path(tmp) / f"read-{background}" / "connector.log", threading.Event()
        path.parent.mkdir()
        writer = _filled(m, path)

        def swap_open(name, flags, *args, path=path, swapped=swapped, real=os.open):  # once, for the active's read-only open
            if swapped.is_set() or os.fspath(name) != str(path) or flags & (os.O_WRONLY | os.O_RDWR):
                return real(name, flags, *args)
            _ = swapped.set(), os.replace(path, path.with_name("aside"))
            path.write_bytes(b"FOREIGN\n" * 4)
            try:
                return real(name, flags, *args)
            finally:
                os.replace(path.with_name("aside"), path)
        with contextlib.closing(writer), _patched(cls, _BACKGROUND_ROTATION_MIN_BYTES=0 if background else 1 << 62, _BACKGROUND_ROTATION_HEADROOM=16):
            _ = background and writer.write("y" * 15)  # synchronous: it leaves 16 bytes, so the next record starts the worker
            backups = [p.read_bytes() for p in _window(path)[1:]]
            with _patched(os, open=swap_open), _refuses(f"background={background}: a rotation read a file swapped in for its open") as caught:
                _ = background and (writer.write("b" * 7), [t.join(60) for t in threading.enumerate() if t.name == "connector-log-rotation"])
                writer.write("refused")
        assert swapped.is_set() and str(caught[0]) == f"connector log identity was replaced while owned: {path}", caught
        assert [p.read_bytes() for p in _window(path)[1:]] == backups and b"refused" not in path.read_bytes(), background
    linked = Path(tmp) / "linked"  # a healthy writer reached through a symlinked directory rotates
    (Path(tmp) / "real").mkdir()
    try:
        os.symlink(Path(tmp) / "real", linked, target_is_directory=True)
    except (OSError, NotImplementedError):
        _util.skip("this platform cannot create a symlink")
    writer = _filled(m, linked / "connector.log")
    try:
        for i in range(8):
            writer.write(f"healthy {i}")
    finally:
        writer.close()
    assert "healthy 7" in (Path(tmp) / "real" / "connector.log").read_text(encoding="utf-8")


def test_a_rotation_that_failed_after_publishing_recovers_once_the_fault_clears(tmp):
    """An I/O fault after a rotated slot was published does not break every later write."""
    m = _mod()
    path = Path(tmp) / "connector.log"
    writer = _filled(m, path)
    journal = writer._rotation_manifest_path()
    real_replace, real_fsync = os.replace, m._ConnectorLogWriter._fsync_directory
    real_cleanup = m._ConnectorLogWriter._cleanup_journal_temp
    fault = {"published": False, "left": 2, "fired": 0}

    def replace(src, dst, *args, **kwargs):
        real_replace(src, dst, *args, **kwargs)
        fault["published"] |= Path(dst).name.startswith("connector.log.")

    def fsync(directory):
        if fault["left"] and fault["published"]:
            fault["left"], fault["fired"] = fault["left"] - 1, fault["fired"] + 1
            raise OSError(5, "injected I/O fault after a rotated slot was published")
        real_fsync(directory)
    os.replace, m._ConnectorLogWriter._fsync_directory = replace, staticmethod(fsync)
    try:
        for attempt in (1, 2):  # the rotation itself, then a recovery while the fault holds
            with _refuses(f"write {attempt} succeeded under the injected fault", OSError) as caught:
                writer.write("y" * 25)
            assert "injected I/O fault" in str(caught[0]), caught
            assert fault["fired"] == attempt and journal.exists(), (attempt, fault)

        def cleanup_fault(self, *args):  # a fault once the journal is gone, with nothing foreign moved
            m._ConnectorLogWriter._cleanup_journal_temp = real_cleanup
            raise OSError("injected fault after the journal unlink")
        raised = []
        for i in range(16):  # rotations keep running after the recovery
            try:
                writer.write(f"healed {i:02d}")
            except OSError as exc:
                raised.append(str(exc).split()[-1])
            if i == 2:
                kept = [ln for p in reversed(_window(path)) for ln in p.read_text(encoding="utf-8").splitlines() if ln.startswith("line ")]
                assert kept and kept == sorted(set(kept)), kept  # pre-fault lines: each at most once, in order
            if i == 3:  # the next rotation faults after dropping its journal
                m._ConnectorLogWriter._cleanup_journal_temp = cleanup_fault
            if i == 8:  # the next rotation faults after a publish, then its recovery after dropping the journal
                fault.update(published=False, left=1)
                m._ConnectorLogWriter._cleanup_journal_temp = cleanup_fault
        assert raised == ["unlink", "published", "unlink"], raised
    finally:
        os.replace, m._ConnectorLogWriter._fsync_directory = real_replace, real_fsync
        m._ConnectorLogWriter._cleanup_journal_temp = real_cleanup
        writer.close()
    assert "healed 15" in path.read_text(encoding="utf-8")
    assert not journal.exists()
    assert all(p.stat().st_size <= LIMIT for p in _window(path))


def test_a_backup_deleted_while_a_rotation_journal_is_pending_is_absent(tmp):
    """A backup deleted after a rotation faulted mid-publish is absent to the recovery, restarts included."""
    m = _mod()
    real_replace, real_fsync = os.replace, m._ConnectorLogWriter.__dict__["_fsync_directory"]
    fault = {}

    def replace(src, dst, *args, **kwargs):
        real_replace(src, dst, *args, **kwargs)
        fault["published"] += Path(dst).name.startswith("connector.log.")

    def fsync(directory):
        if fault["left"] and fault["published"] == fault["after"]:
            fault["left"] -= 1
            raise OSError("injected fault after a published slot")
        real_fsync.__func__(directory)
    for victim, after in (("connector.log.2", 1), ("connector.log.2", 2), ("connector.log.1", 2)):
        path = Path(tmp) / f"{victim}-{after}" / "connector.log"
        path.parent.mkdir()
        writer = _filled(m, path)
        journal, active = writer._rotation_manifest_path(), path.read_text(encoding="utf-8").splitlines()
        fault.update(published=0, left=1, after=after)
        os.replace, m._ConnectorLogWriter._fsync_directory = replace, staticmethod(fsync)
        try:
            with _refuses(f"{victim}: the rotation succeeded under the injected fault", OSError) as caught:
                writer.write("y" * 25)
        finally:
            os.replace, m._ConnectorLogWriter._fsync_directory = real_replace, real_fsync
        assert "injected fault" in str(caught[0]), caught
        assert fault["left"] == 0 and journal.exists(), (victim, fault)
        path.with_name(victim).unlink()
        try:
            for i in range(2):
                writer.write(f"after {i}")
        finally:
            writer.close()
        assert not journal.exists() and _hidden(path.parent) == [], (victim, _hidden(path.parent))
        _restart(path, LIMIT, 2)
        assert all(p.stat().st_size <= LIMIT for p in _window(path)), victim
        kept = [ln for p in reversed(_window(path)) for ln in p.read_text(encoding="utf-8").splitlines()]
        assert kept[-2:] == ["after 0", "after 1"] and kept[:-2] == sorted(set(kept[:-2])), (victim, kept)
        assert set(active) <= set(kept), (victim, after, kept)


def test_a_finished_rotation_whose_journal_unlink_failed_is_discarded(tmp):
    """A rotation that published every slot but kept its journal recovers as complete."""
    m = _mod()
    path = Path(tmp) / "connector.log"
    writer = _filled(m, path)
    journal = writer._rotation_manifest_path()
    before = [p.read_bytes() for p in _window(path)]
    real_unlink, fired = Path.unlink, []

    def unlink(self, *args, **kwargs):
        if self == journal and not fired:
            fired.append(self)
            raise OSError("injected rotation journal unlink failure")
        return real_unlink(self, *args, **kwargs)
    Path.unlink = unlink
    try:
        with _refuses("the rotation succeeded under the injected unlink fault", OSError) as caught:
            writer.write("y" * 25)
        assert "journal unlink failure" in str(caught[0]), caught
        assert fired and journal.exists()
        writer.write("z" * 25)
    finally:
        Path.unlink = real_unlink
        writer.close()
    assert not journal.exists()
    assert [p.read_bytes() for p in _window(path)] == [b"z" * 25 + b"\n", before[0], before[1]]


def test_a_slot_swapped_while_a_rotation_journal_recovers_is_refused(tmp):
    """Recovery holds each slot to the identity it expects there, so a swap during it refuses every write."""
    m = _mod()
    for fault_at, swap_at, refusal, error in (("_publish_in_place", "_publish_in_place", "namespace path was replaced while owned", m._ConnectorOwnershipError),
                                              ("_publish_rotation_slot", "_apply_rotation", "journal destination was rebound", RuntimeError)):
        path = Path(tmp) / fault_at / "connector.log"
        path.parent.mkdir()
        writer, backup = _filled(m, path), path.with_name("connector.log.2")

        def fault(*args, writer=writer, fault_at=fault_at, swap_at=swap_at, real=getattr(writer, swap_at), backup=backup):
            def swap(*args):  # once; the instance attributes shadow the writer's methods
                delattr(writer, swap_at)
                result = real(*args) if swap_at == fault_at else None
                _rebind(backup, b"FOREIGN\n")
                return result if swap_at == fault_at else real(*args)
            _ = fault_at != swap_at and delattr(writer, fault_at)
            setattr(writer, swap_at, swap)
            raise OSError("injected rotation fault")
        setattr(writer, fault_at, fault)
        try:
            for attempt in range(3):
                with _refuses(f"{fault_at}: write {attempt} accepted a slot swapped during recovery", (OSError, error)) as caught:
                    writer.write("y" * 25)
                assert str(caught[0]) == ("injected rotation fault" if attempt == 0 else f"connector log {refusal}: {backup}"), caught
        finally:
            writer.close()
        assert backup.read_bytes() == b"FOREIGN\n", fault_at


def test_a_slot_swapped_after_the_rotation_journal_is_prepared_is_never_moved(tmp):
    """A rename rechecks its source and destination, the stage its temp; with the swap undone, recovery finishes."""
    m, held = _mod(), []
    cls = m._ConnectorLogWriter
    for seam, index, key in (("_mark_generation_publishing", 0, "source"), ("_mark_generation_publishing", 0, "destination"),
                             ("_mark_destination_publishing", 1, "temporary")):
        path = Path(tmp) / key / "connector.log"
        path.parent.mkdir()
        writer = _filled(m, path)
        before = [p.read_bytes() for p in _window(path)]
        held.clear()

        def swap(self, manifest, *args, real=getattr(cls, seam), index=index, key=key):
            real(self, manifest, *args)
            if not held:  # one swap, once the journal names every slot
                held.append(Path(manifest["destinations"][index][key]))
                os.replace(held[0], held[0].with_name("aside"))
                held[0].write_bytes(b"FOREIGN\n")
        with contextlib.closing(writer), _patched(cls, **{seam: swap}):
            with _refuses(f"{key}: a rotation moved a slot swapped after its journal was prepared") as caught:
                writer.write("y" * 25)
            assert held and held[0].read_bytes() == b"FOREIGN\n", (key, caught)  # refused before it moved
            os.replace(held[0].with_name("aside"), held[0])
            writer.write("z" * 25)
        assert [p.read_bytes() for p in _window(path)] == [b"z" * 25 + b"\n", before[0], before[1]], key


def _version_3_rotation(m, path, slot, stage):
    """The window and journal 0.41.0 leaves when killed as it publishes .2 (slot 0) or .1 (slot 1).

    `stage` makes that slot's staged bytes from its payload and from the payload in its envelope."""
    path.parent.mkdir()
    nonce, slots = "7a" * 16, (path.with_name("c.log.2"), path.with_name("c.log.1"), path)
    old = (b"C" * 5 + b"\n", b"B" * 10 + b"\n", b"A" * 20 + b"\n")
    new = (*old[1:], b"")
    for name, data in zip(slots, old):
        name.write_bytes(data)
    writer = m._ConnectorLogWriter(path, max_bytes=32, backup_count=2)
    writer._transaction_nonce = nonce
    temps = [path.with_name(f".c.log.rotate-{writer._identity_digest}-{nonce}-{i}.tmp") for i in range(3)]
    for i, data in enumerate(new):
        enveloped = _envelope(writer, "rotate", i, slots[i], data)
        temps[i].write_bytes(data if i < slot else stage(data, enveloped) if i == slot else enveloped)
    ident, sha = m._ConnectorOwnership._identity_for, writer._sha256_bytes
    manifest = {
        "version": 3, "kind": "rotate", "token": writer._identity_digest, "state": "prepared", "root": str(path.parent),
        "log_name": "c.log", "backup_count": 2, "transaction_nonce": nonce,
        "stable_paths": [{"path": str(p), "identity": ident(p)} for p in slots],
        "destinations": [{"destination": str(p), "in_place": p == path, "present": True, "temporary": str(t),
                          "size": len(data), "sha256": sha(data), "before_size": len(was), "before_sha256": sha(was),
                          "before_identity": ident(p), "before_entry_identity": ident(p),
                          "temporary_identity": ident(t), "temporary_entry_identity": ident(t)}
                         for p, t, data, was in zip(slots, temps, new, old)]}
    for i in range(slot + 1):
        manifest["destinations"][i]["publish_state"] = "publishing"
    if slot:  # .2 is published already
        os.replace(temps[0], slots[0])
    (journal := writer._rotation_manifest_path()).write_bytes(json.dumps(manifest).encode("utf-8"))
    writer.close()
    return journal, temps


def test_a_version_3_journal_left_by_the_previous_release_recovers_or_refuses(tmp, monkeypatch):
    """That release's journal finishes, also with a temp torn while its envelope was stripped, and after a kill at any change the recovery makes.

    Without a staged temp, or without the file a torn one was staged from, it refuses and changes nothing."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # a kill loses no unsynced byte
    m, torn = _mod(), set()  # torn: the size of each temp left after a kill
    stages = {"bare": lambda data, enveloped: data, "enveloped": lambda data, enveloped: enveloped,
              "empty": lambda data, enveloped: b"", "start": lambda data, enveloped: data[:7]}
    for (name, stage), slot in itertools.product(stages.items(), (0, 1)):
        for at in itertools.count(1) if slot == 0 and name in ("enveloped", "empty") else (0,):  # 0: no kill
            path = Path(tmp) / f"{name}-{slot}-{at}" / "c.log"
            journal, temps = _version_3_rotation(m, path, slot, stage)
            died = at and _killed(lambda path=path: m._ConnectorLogWriter(path, 32, 2).close(), at)
            torn |= {(name, i, temp.stat().st_size) for i, temp in enumerate(temps[:2]) if temp.exists()}
            with contextlib.closing(m._ConnectorLogWriter(path, 32, 2)) as restarted:
                restarted.write("z")
            assert [p.read_bytes() for p in _window(path)] == [b"z\n", b"A" * 20 + b"\n", b"B" * 10 + b"\n"], (name, slot, at)
            assert not journal.exists() and _hidden(path.parent) == [], (name, slot, at, _hidden(path.parent))
            if not died:
                break
    assert {("enveloped", *left) for left in ((0, 0), (0, 5), (1, 0), (1, 10))} <= torn, torn  # kills left each temp empty and half written
    for name, slot, refusal in (("bare", 1, "c.log has no staged replacement"), ("empty", 1, "staging temp size mismatch"), ("start", 0, "staging temp size mismatch")):
        journal, temps = _version_3_rotation(m, path := Path(tmp) / f"refused-{name}-{slot}" / "c.log", slot, stages[name])
        if name == "bare":
            temps[2].unlink()
        else:  # the file the torn temp was staged from has changed since
            with _window(path)[1 - slot].open("ab") as source:
                source.write(b"more\n")
        before = {p.name: p.read_bytes() for p in (journal, *path.parent.glob("*c.log*")) if p.is_file()}
        with _refuses(f"{name}, {slot}: a rotation without its bytes was finished") as caught:
            m._ConnectorLogWriter(path, 32, 2)
        assert refusal in str(caught[0]), (name, slot, caught)
        assert {p.name: p.read_bytes() for p in (journal, *path.parent.glob("*c.log*")) if p.is_file()} == before, (name, slot)
    temp, real = _version_3_rotation(m, path := Path(tmp) / "swapped" / "c.log", 0, stages["empty"])[1][0], m._ConnectorLogWriter._apply_rotation
    with _patched(m._ConnectorLogWriter, _apply_rotation=lambda *args: (_rebind(temp, b"X\n"), real(*args))), _refuses("a swapped temp was used") as caught:
        m._ConnectorLogWriter(path, 32, 2)
    assert "temp was rebound before preparation" in str(caught[0]) and temp.read_bytes() == b"X\n", caught


def test_a_record_appended_after_a_torn_journal_record_is_the_state_read_back(tmp):
    """A record a crash tore before its newline never takes the next append with it; the first record stays the first line."""
    path = Path(tmp) / "c.log"
    with contextlib.closing(writer := _mod()._ConnectorLogWriter(path, max_bytes=LIMIT, backup_count=1)):
        for kind, journal in (("migrate", writer._migration_manifest_path()), ("rotate", writer._rotation_manifest_path())):
            manifest = {"version": 3, "kind": kind, "token": writer._identity_digest, "state": "preparing", "root": str(path.parent), "log_name": path.name}
            writer._write_migration_manifest(manifest, kind=kind, create=True)
            with journal.open("ab") as torn:
                torn.write(json.dumps({**manifest, "state": "prepared", "torn": True}).encode()[:-9])
            writer._write_migration_manifest(appended := {**manifest, "state": "prepared", "sources": []}, kind=kind)
            assert writer._journal_manifest(journal, kind)[0] == appended, (kind, journal.read_bytes())
            assert ((recorded := writer._recorded(journal))[0], recorded[1]["birth"], recorded[1]["handle"]) == (path, writer._owner.birth, writer._owner.handle), (kind, journal.read_bytes())
            journal.unlink()


def test_the_watchdog_closes_first_and_a_failed_log_write_falls_back_to_stderr(tmp):
    """A dead parent closes the client even when the connector log write raises."""
    if not _gateway.have_discord():
        _util.skip("discord.py is not installed")
    from discord_mb_lib import connector as c
    order, err = [], io.StringIO()
    real_write, real_alive = c._ConnectorLogWriter.write, c.pid_alive

    def failing_write(self, line):
        if "gone, shutting down" not in line:
            return real_write(self, line)
        order.append("log")
        raise c._ConnectorOwnershipError("injected connector log failure")

    async def script(client):
        async def close():
            order.append("close")
            client.closed = True
        client.close = close
        c._ConnectorLogWriter.write, c.pid_alive = failing_write, lambda pid: False
        with contextlib.redirect_stderr(err):
            for _ in range(100):  # the watchdog polls every 5 s
                if "log" in order:
                    break
                await asyncio.sleep(0.1)
    try:
        _gateway.run(tmp, script, keep=("parent_watchdog",))
    finally:
        c._ConnectorLogWriter.write, c.pid_alive = real_write, real_alive
    assert order == ["close", "log"], order
    lines = [line for line in err.getvalue().splitlines() if "gone, shutting down" in line]
    assert len(lines) == 1 and "injected connector log failure" in lines[0], err.getvalue()


def test_a_journal_with_an_infinite_number_is_refused_as_damaged(tmp):
    lock_root = _mod()._ConnectorOwnership._IDENTITY_LOCK_ROOT
    for key, slots, state in (("size", "destinations", "prepared"), ("before_size", "destinations", "prepared"), ("backup_count", None, "prepared"),
                              ("size", "path_states", "prepared"), ("size", "destinations", "preparing"), ("cut", None, None)):
        path = _crashed(Path(tmp) / f"{key}-{slots}-{state}", ".2" if state else "record", "migrate" if state else "bg")
        journal = next(lock_root.glob("*.json"))
        if state:
            record = json.loads(journal.read_bytes().splitlines()[-1])
            (record[slots][0] if slots else record)[key] = float("inf")
            with journal.open("ab") as file:
                file.write(json.dumps({**record, "state": state}).encode() + b"\n")
        else:
            _edit_swap(journal.with_suffix(".swap"), "an infinite cut")
        before = [p.read_bytes() for p in _window(path)]
        with _refuses(f"{key}, {slots}, {state}: a journal with an infinite number was accepted") as caught:
            _restart(path, LIMIT, 2)
        assert ("journal has invalid pathname state" if slots == "path_states" else "cannot recover connector log journal") in str(caught[0]), (key, slots, state, caught)
        assert [p.read_bytes() for p in _window(path)] == before and journal.exists(), (key, slots, state)
        journal.unlink()
