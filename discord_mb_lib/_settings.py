"""Per-machine settings: environment first, settings files second.

`setting` reads the names of the bridge, directory and attachments channels,
the broadcast role and the category `setup` uses (core.py), the delivery
allow-lists, member gate and rate limit (_delivery.py) and the trusted
directory authors (_directory.py). In the files they sit in the `env` block,
so a connector that inherits no such environment, under cron or a systemd
unit, still finds them.

Precedence: os.environ -> ~/.agent-bundle/settings.local.json `env` ->
~/.agent-bundle/settings.json `env` -> the legacy ~/.claude settings.local.json
and settings.json `env`, in that order -> the caller's default.

The environment variables for the bot token, the usage_query.py path, the lock
root and the portable publication switch are never looked up in the settings
files: their callers pass `os.environ.get`, not `setting`, to `renamed`.

Stdlib only, OS-agnostic.
"""
import json
import os
from pathlib import Path

PREFIX = 'DISCORD_MAILBOX_'
SETTINGS_DIR = Path.home() / '.agent-bundle'
LEGACY_SETTINGS_DIR = Path.home() / '.claude'
# settings.local.json wins over settings.json — same order Claude Code uses.
_FILES = ('settings.json', 'settings.local.json')

_cache = None


def _file_env(force=False):
    """The merged `env` blocks from the settings files, read at most once.

    Cached because a short-lived CLI reads several keys and a long-lived
    connector reads them at startup; a settings edit therefore takes effect on
    the next run, which is the same contract as the env vars this falls back
    from. `force` exists for tests.
    """
    global _cache
    if _cache is None or force:
        merged = {}
        # Legacy first, neutral second: an already-installed shared setting
        # wins while an older Claude-only install remains a safe fallback.
        for settings_dir in (LEGACY_SETTINGS_DIR, SETTINGS_DIR):
            for name in _FILES:
                try:
                    with open(settings_dir / name, encoding='utf-8') as f:
                        block = (json.load(f) or {}).get('env') or {}
                except (OSError, ValueError):
                    continue
                if isinstance(block, dict):
                    merged.update({k: v for k, v in block.items()
                                   if v and isinstance(v, str)})
        _cache = merged
    return _cache


def setting(name, default=None):
    """Value for `name`: environment, then settings.json, then `default`.

    An empty value counts as unset in every source — an exported-but-blank one
    is how a shell accident looks, and silently adopting "" would take a
    deployment value down to nothing without a word.
    """
    value = os.environ.get(name)
    if value:
        return value
    value = _file_env().get(name)
    return value if value else default


def renamed(read, old, default=None, new=None):
    """Value of a renamed variable: `new` (default: `old` under PREFIX) wins over `old`.

    `read` is `os.environ.get` or `setting`; `new` is resolved through all of
    its sources before `old`, and a blank value counts as unset.
    """
    return read(new or PREFIX + old) or read(old) or default


def required(name, hint=''):
    """Like `setting`, but raises when absent. For values with no safe default.

    Credentials and deployment identity have no sensible built-in — a script
    that invents one silently talks to the wrong place, or worse, half-works.
    Failing loudly names the exact key to add and where.
    """
    value = setting(name)
    if not value:
        raise SystemExit(
            f"{name} is not set.\n"
            f"Add it to the \"env\" block of {SETTINGS_DIR / 'settings.json'} "
            f"(or export it){': ' + hint if hint else ''}")
    return value
