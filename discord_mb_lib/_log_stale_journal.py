"""Connector log journals no start can finish."""
# pylint: disable=no-member
import contextlib
import hashlib
import json
import os
import stat
import struct
import sys
from pathlib import Path
from typing import Any


class _StaleJournals:

    def _settle_stale_journals(self: Any, own: tuple) -> None:
        """Drop this file's journals if it is not theirs; mark others' superseded."""
        created, self._owner.created = self._owner.created, False
        root = own[0].parent
        with os.scandir(root) as entries:
            found = {entry.name for entry in entries if entry.name.endswith(('.rotate.json', '.migrate.json', '.superseded'))}
        self._hold_logs.update(self._recorded(journal)[0] or self._path for journal in own if journal.name in found)  # or another hard link
        for journal in own:
            if journal.name not in found:
                if f'{journal.stem}.superseded' in found:
                    (root / f'{journal.stem}.superseded').unlink(missing_ok=True)
            elif created or self._reissued(journal):
                self._drop_journal(journal)
        for name in found.difference(journal.name for journal in own):
            if name.endswith('.json') and self._recorded(root / name)[0] == self._path:
                (root / name).with_suffix('.superseded').touch(0o600)
                self._fsync_directory(root)

    def _discard_orphaned_payload(self: Any, path: Path, kind: str | None) -> None:
        """Drop the payload and temp 0.45.0 left, once the caller recovered claim, stage and proof.

        Both are our record's inode or the key's.
        """
        try:
            info = os.lstat(f'{path.parent}/.{path.name}.create.payload')
        except OSError:
            return
        temporary, _claim, payload = self._named_publish_paths(path)
        pair = (str(info.st_dev), str(info.st_ino))
        left = [name for name in (temporary, payload) if os.path.lexists(name)]
        names = left if kind else [*left, path]
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != len(names) or
                any(self._owner._entry_identity(name) != pair for name in names)):
            return
        try:
            if kind:
                self._journal_manifest(payload, kind)
        except (AttributeError, RuntimeError):
            return
        for name in left:
            if not self._unlink_if_identity(name, pair, pair):
                break
        self._fsync_directory(path.parent)

    @staticmethod
    def _file_birth(fd: int, stat_result: os.stat_result) -> list:
        """[birth ns, inode generation], None if unknown."""
        born = generation = None
        if sys.platform.startswith('linux'):
            # shortcut: ctypes statx until requires-python reaches 3.15, then os.statx(...).stx_btime_ns
            with contextlib.suppress(OSError, AttributeError, ImportError):
                import ctypes
                found = ctypes.create_string_buffer(256)
                if ctypes.CDLL(None).statx(fd, b'', 0x1000, 0x800, found) == 0 and struct.unpack_from('I', found)[0] & 0x800:
                    seconds, nanoseconds = struct.unpack_from('qI', found, 80)
                    born = seconds * 10 ** 9 + nanoseconds
            if os.uname().machine in ('x86_64', 'aarch64', 'riscv64', 's390x', 'loongarch64', 'i686', 'armv7l'):  # where it is FS_IOC_GETVERSION
                import fcntl
                with contextlib.suppress(OSError):
                    request = 0x80007601 | struct.calcsize('l') << 16
                    generation = struct.unpack('i', fcntl.ioctl(fd, request, bytes(8))[:4])[0]
        elif sys.platform != 'win32':
            if hasattr(stat_result, 'st_birthtime'):
                born = round(stat_result.st_birthtime * 10 ** 9)
        elif _StaleJournals._volume_format(fd) in ('FAT', 'FAT32', 'exFAT'):  # NTFS needs none: Windows tunnels it
            born = stat_result.st_birthtime_ns
        return [born, generation]

    @staticmethod
    def _volume_format(fd: int) -> str:
        """The file system an open file is on, '' if unknown."""
        if sys.platform == 'win32':
            with contextlib.suppress(OSError, AttributeError, ImportError):
                import ctypes
                import msvcrt
                name, handle = ctypes.create_unicode_buffer(261), ctypes.c_void_p(msvcrt.get_osfhandle(fd))
                if ctypes.WinDLL('kernel32').GetVolumeInformationByHandleW(handle, None, 0, None, None, None, name, 261):
                    return name.value
        return ''

    @staticmethod
    def _born_later(born: int, now_born: int) -> bool:
        """Not by whole quarter hours: FAT keeps local time, and a zone change shifts it."""
        shift, quarter, float_error = now_born - born, 900 * 10 ** 9, 1000
        return shift > 0 and (shift < float_error or min(shift % quarter, -shift % quarter) >= float_error)

    @staticmethod
    def _file_handle(fd: int) -> list | None:
        """Linux's [handle type, hex], new with each file; None if unknown."""
        if sys.platform.startswith('linux'):
            with contextlib.suppress(OSError, AttributeError, ImportError):
                import ctypes
                read, mount = ctypes.CDLL(None).name_to_handle_at, ctypes.c_int()
                for flags in (0x1000, 0x1200):  # AT_EMPTY_PATH, then AT_HANDLE_FID too, for overlayfs
                    found = ctypes.create_string_buffer(struct.pack('I', 128), 136)
                    if read(fd, b'', found, ctypes.byref(mount), flags) == 0:
                        size, kind = struct.unpack_from('Ii', found)
                        if kind == 0x81 or (kind, size) == (1, 8) and not any(found.raw[12:16]):
                            return None  # FUSE renumbers at a remount; or generation 0
                        return [kind, found.raw[8:8 + size].hex()]
        return None

    def _hold_path(self: Any, log: Path) -> Path:
        return log.with_name(f'.{log.name}.{self._identity_digest}.held.tmp')

    def _is_held(self: Any, log: Path) -> bool:
        return self._owner.identity is not None and self._owner._entry_identity(self._hold_path(log)) == self._owner.identity

    def _take_hold(self: Any) -> bool:
        """Where nothing reported tells files apart, a hard link keeps the inode number taken."""
        owner, hold = self._owner, self._hold_path(self._path)
        if owner._windows or owner.identity is None or owner.handle is not None or owner.birth[1] is not None:
            return False
        with contextlib.suppress(OSError):
            os.link(self._path, hold)
            if not self._is_held(self._path):  # the active was swapped
                hold.unlink()
        return self._is_held(self._path)

    def _release_hold(self: Any, *logs: Path) -> None:
        """Once their journal is gone."""
        for log in logs or (self._path,):
            if self._is_held(log):
                with contextlib.suppress(OSError):
                    self._hold_path(log).unlink()

    def _reissued(self: Any, journal: Path) -> bool:
        """Not held, and of another generation, or of another handle or a later birth without its bytes."""
        log, first = self._recorded(journal)
        if first.get('held') is True and self._is_held(log):
            return False
        try:
            (born, generation), (now_born, now_generation) = first.get('birth'), self._owner.birth
            if None not in (generation, now_generation) and now_generation != generation:
                return True
            kind, handle = first.get('handle') or (None, '')
            now_kind, now_handle = self._owner.handle or (None, '')
            differs = (None not in (born, now_born) and self._born_later(born, now_born) or
                       kind == now_kind and len(handle) == len(now_handle) and handle != now_handle)
        except (TypeError, ValueError):
            return False
        return differs and not self._holds_journaled(journal)  # setattrlist can move a birth time

    def _holds_journaled(self: Any, journal: Path) -> bool:
        """Whether the active is non-empty and holds a state its journal recorded, its pre-rewrite size ending in the tail, or an in-place publish's."""
        try:
            if not (size := self._path.stat().st_size):  # every empty file matches an empty state
                return False
            kind = 'rotate' if journal.name.endswith('.rotate.json') else 'migrate'
            manifest, root, log_name = self._journal_manifest(journal, kind)
            if kind == 'migrate':
                active = [(index, item) for index, item in enumerate(manifest['destinations']) if item['destination'] == str(root / log_name)]
                states = [(item['size'], item['sha256']) for _, item in active] + [
                    (item['before_size'], item['before_sha256']) for _, item in active if item.get('before_present')]
                return any(self._file_matches_state(self._path, size, digest) for size, digest in states) or any(
                    self._torn_publish(manifest, root / log_name, index, item) for index, item in active)
            record = self._rotation_record(manifest, self._rotation_sidecar(journal))
            active = self._rotation_entries(record, root, log_name)[-1]
            with self._path.open('rb') as file:
                exact, torn, appended, overwriting = self._rewrite_matches(active, file.read(min(max(active['cut'], 0), size) + len(active['tail']) + 1))
            return exact or torn or overwriting or (appended and active['tail'] != b'')  # b'' starts every file
        except (OSError, RuntimeError, LookupError, TypeError, ValueError, ArithmeticError):  # int(Infinity)
            return False

    def _torn_publish(self: Any, manifest: dict, destination: Path, index: int, item: dict) -> bool:
        """An interrupted in-place publish into this inode, as recovery accepts it; the active a start of its bytes, or of its copy at spare after old bytes and zeros, or ends in the copy."""
        current, temporary = self._owner._identity_for(self._path), self._manifest_path(item['temporary'], destination.parent)
        (published, published_entry), (before, before_entry), staged = (self._journal_pair(item, field) for field in ('publish', 'before', 'temporary'))
        contract = manifest.get('identity_contract') == 'entry-v1'
        self._validate_journal_temp(temporary, 'migrate', destination.name)
        if not (item.get('in_place') and item.get('publish_state') == 'publishing' and current is not None and
                published == current == before and (not contract or published_entry == before_entry)):
            return False
        fd = os.open(temporary, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
        try:  # reads only the temp the journal recorded: O_NONBLOCK keeps a FIFO from blocking, O_NOFOLLOW a link from opening
            opened = os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode) or (str(opened.st_dev), str(opened.st_ino)) != staged[0] or
                    contract and self._owner._entry_identity(temporary) != staged[1]):
                return False
            payload = self._read_staged_payload(
                temporary, expected_size=item['size'], expected_digest=item['sha256'], expected_kind='migrate', expected_slot=index,
                expected_destination=destination, expected_nonce=manifest.get('transaction_nonce'), raw=self._read_rotation_bytes(fd, 0, opened.st_size))
        finally:
            os.close(fd)
        old, new = int(item['before_size']), len(payload)
        spare, digest = max(old, new), hashlib.sha256()
        with self._path.open('rb') as file:
            fd, block = file.fileno(), 1 << 16
            size = min(os.fstat(fd).st_size, spare + new + 1)
            if payload.startswith(head := self._read_rotation_bytes(fd, 0, min(size, new + 1))):
                return bool(head)  # emptied meanwhile
            if not (spare < size and payload.startswith((rest := self._read_rotation_bytes(fd, old, size))[spare - old:])):
                return False
            if size == spare + new:
                return True
            for start in range(0, old, block):  # never read whole
                digest.update(self._read_rotation_bytes(fd, start, min(start + block, old)))
        return rest[:spare - old] == bytes(spare - old) and digest.hexdigest() == item['before_sha256']

    @staticmethod
    def _recorded(journal: Path) -> tuple[Any, dict[str, Any]]:
        try:
            fd = os.open(journal, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0) |
                         getattr(os, 'O_BINARY', 0))
            try:
                head = os.read(fd, 1 << 16) if stat.S_ISREG(os.fstat(fd).st_mode) else b''
            finally:
                os.close(fd)
            first = json.loads(head.split(b'\n', 1)[0])
            return Path(first['root'], first['log_name']), first
        except (OSError, ValueError, KeyError, TypeError):
            return None, {}

    def _drop_journal(self: Any, journal: Path) -> None:
        """Remove a journal and its marker from the lock root."""
        journal.unlink()
        journal.with_suffix('.superseded').unlink(missing_ok=True)
        self._fsync_directory(journal.parent)
