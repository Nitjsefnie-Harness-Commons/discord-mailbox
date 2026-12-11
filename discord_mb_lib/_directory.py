"""Who holds which agent-directory name, who may name another user, and when to rescan the channel."""
import base64
import re
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Container, Iterable

from ._settings import renamed, setting

MISS_REFRESH_INTERVAL = 15.0  # seconds a lookup miss reuses the last scan's map
FALLBACK_PREFIX = 'user:'
TRUSTED = 'DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS'
OLD_TRUSTED = 'DISCORD_MAILBOX_CREDS_TRUSTED_USER_IDS'


def is_user_id(name: Any) -> bool:
    text = str(name)
    return text.isascii() and text.isdigit()


def parse_ids(name: str, raw: str | None) -> frozenset[int]:
    if raw is None:
        return frozenset()
    ids = [item.strip() for item in raw.split(',') if item.strip()]
    if not ids or not all(re.fullmatch('[0-9]+', item) for item in ids):
        raise ValueError(f'{name}={raw!r}: expected comma-separated Discord ids')
    return frozenset(int(item) for item in ids)


def token_user_id(path: Path) -> int | None:
    """A token's first dot-separated segment is its bot's user id in base64."""
    try:
        head = path.read_text(encoding='utf-8').strip().split('.', 1)[0]
        raw = base64.b64decode(head + '=' * (-len(head) % 4), validate=True)
        return int(raw) if re.fullmatch(rb'[0-9]+', raw) else None
    except (OSError, ValueError):
        return None


class _Directory:
    MAP_SEPARATORS = (':', '=', ' · ')  # only the map splits on the header's ' · '
    LIST_SEPARATORS = (':', '=')

    def __init__(self, log: Callable[[str], None]):
        self._log = log
        self._scanned: float | None = None

    def scan_due(self, force: bool) -> bool:
        return force or self._scanned is None or monotonic() - self._scanned >= MISS_REFRESH_INTERVAL

    def scan_completed(self) -> None:
        self._scanned = monotonic()

    @staticmethod
    def names_held(identity_map: dict[str, int], user_id: int) -> list[str]:
        return [name for name, uid in identity_map.items() if uid == user_id]

    @staticmethod
    def label_for(names: list[str], user: Any) -> str:
        """The oldest of `names`, else `user:<username>`."""
        return names[0] if names else f'{FALLBACK_PREFIX}{getattr(user, "name", "?")}'

    @classmethod
    def label_of(cls, identity_map: dict[str, int], user: Any) -> str:
        return cls.label_for(cls.names_held(identity_map, user.id), user)

    @staticmethod
    def trusted_authors(token_dir: Path, log: Callable[[str], None]) -> frozenset[int]:
        """The bots whose token is in `token_dir`, and the ids TRUSTED (else OLD_TRUSTED) lists."""
        try:
            listed = parse_ids(TRUSTED, renamed(setting, OLD_TRUSTED, new=TRUSTED))
        except ValueError as e:
            log(str(e))
            raise SystemExit(1) from e
        bots = set()
        for path in sorted(token_dir.glob('*.token')):
            uid = token_user_id(path)
            if uid is None:
                log(f'directory: {path.name} names no bot user id; its entries for other users are not trusted')
            else:
                bots.add(uid)
        return listed | frozenset(bots)

    def bind_names(self, entries: Iterable[tuple[str, int, int]], trusted: Container[int]) -> dict[str, int]:
        """(name, mentioned id, author id), oldest first -> {name: id}.

        An entry counts when the mentioned user or a `trusted` account wrote it;
        the oldest counting entry for a name holds it, whoever wrote the later ones.
        """
        held: dict[str, int] = {}
        for name, uid, author in entries:
            if uid != author and author not in trusted:
                self._log(f'directory: ignoring the entry {name!r} for user {uid} '
                          f'from user {author}: its author is not trusted')
                continue
            if name.casefold().startswith(FALLBACK_PREFIX):
                self._log(f'directory: ignoring the entry {name!r} for user {uid}: '
                          f'{FALLBACK_PREFIX!r} marks a username, not a name')
                continue
            if is_user_id(name):
                self._log(f'directory: ignoring the entry {name!r} for user {uid}: an all-digit name reads as a user id')
                continue
            holder = held.setdefault(name, uid)
            if holder != uid:
                self._log(f'directory: {name!r} is held by user {holder}; '
                          f'ignoring the later entry from user {uid}')
        return held

    @classmethod
    def is_entry_about(cls, content: str | None, user_id: int) -> bool:
        entry = cls.parse_entry(content, cls.MAP_SEPARATORS)
        return entry is not None and entry[1] == user_id

    @staticmethod
    def parse_entry(content: str | None, separators: tuple[str, ...]) -> tuple[str, int] | None:
        content = content or ''
        uid_match = re.search(r'<@!?(\d+)>', content)
        if not uid_match:
            return None
        name = None
        bold = re.search(r'\*\*([^*\n]+)\*\*', content)
        if bold:
            name = bold.group(1).strip()
        else:
            for line in content.splitlines():
                line = line.strip().lstrip('-').strip()
                if not line:
                    continue
                for sep in separators:
                    if sep in line:
                        name = line.split(sep, 1)[0].strip()
                        break
                if name:
                    break
        return (name, int(uid_match.group(1))) if name else None
