"""Connector log journals no start can finish."""
# pylint: disable=no-member
import json
import os
import stat
from pathlib import Path
from typing import Any


class _StaleJournals:

    def _settle_stale_journals(self: Any) -> None:
        """Drop this file's journals if the start made it; mark other files' superseded."""
        own = (self._rotation_manifest_path(), self._migration_manifest_path())
        created, self._owner.created = self._owner.created, False
        for journal in own:
            if created and journal.exists():
                self._drop_journal(journal)
        with os.scandir(own[0].parent) as entries:
            for entry in entries:
                other = Path(entry.path)
                if entry.name.endswith(('.rotate.json', '.migrate.json')) and other not in own and self._names_this_log(other):
                    other.with_suffix('.superseded').touch(0o600)
                    self._fsync_directory(other.parent)

    def _names_this_log(self: Any, journal: Path) -> bool:
        try:
            fd = os.open(journal, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0) |
                         getattr(os, 'O_BINARY', 0))
            try:
                head = os.read(fd, 1 << 16) if stat.S_ISREG(os.fstat(fd).st_mode) else b''
            finally:
                os.close(fd)
            first = json.loads(head.split(b'\n', 1)[0])
            return Path(first['root'], first['log_name']) == self._path
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _drop_journal(self: Any, journal: Path) -> None:
        """Drop a journal, writing nothing outside the lock root."""
        journal.unlink()
        self._rotation_sidecar(journal).unlink(missing_ok=True)
        journal.with_suffix('.superseded').unlink(missing_ok=True)
        self._fsync_directory(journal.parent)
