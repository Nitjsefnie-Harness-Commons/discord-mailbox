"""Connector log journals no start can finish."""
# pylint: disable=no-member
import json
import os
import stat
from pathlib import Path
from typing import Any


class _StaleJournals:

    def _settle_stale_journals(self: Any, own: tuple) -> None:
        """Drop this inode's stale journals; mark other files' superseded."""
        created, self._owner.created = self._owner.created, False
        root = own[0].parent
        with os.scandir(root) as entries:  # one listing per start
            found = {entry.name for entry in entries if entry.name.endswith(('.rotate.json', '.migrate.json', '.superseded'))}
        for journal in own:
            if journal.name not in found:
                if f'{journal.stem}.superseded' in found:
                    (root / f'{journal.stem}.superseded').unlink(missing_ok=True)
            elif created or not os.path.lexists(self._recorded_log(journal) or self._path):
                self._drop_journal(journal)  # its log is gone: the number was reissued
        for name in found.difference(journal.name for journal in own):
            if name.endswith('.json') and self._recorded_log(root / name) == self._path:
                (root / name).with_suffix('.superseded').touch(0o600)
                self._fsync_directory(root)

    @staticmethod
    def _recorded_log(journal: Path) -> Path | None:
        try:
            fd = os.open(journal, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0) |
                         getattr(os, 'O_BINARY', 0))
            try:
                head = os.read(fd, 1 << 16) if stat.S_ISREG(os.fstat(fd).st_mode) else b''
            finally:
                os.close(fd)
            first = json.loads(head.split(b'\n', 1)[0])
            return Path(first['root'], first['log_name'])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _drop_journal(self: Any, journal: Path) -> None:
        """Drop a journal, writing nothing outside the lock root."""
        journal.unlink()
        self._rotation_sidecar(journal).unlink(missing_ok=True)
        journal.with_suffix('.superseded').unlink(missing_ok=True)
        self._fsync_directory(journal.parent)
