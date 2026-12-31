"""Tokens off the command line, and a login Discord refuses."""
import contextlib
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

from ._settings import PREFIX, renamed


def _warn_argv(what: str, instead: str) -> None:
    # stdout is the event stream
    print(f'warning: {what} is on the command line, where other local users can read it; use {instead}',
          file=sys.stderr, flush=True)


def read_token_file(path: str) -> str:
    try:
        token = Path(path).read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeError) as e:
        raise SystemExit(f'error: cannot read token file {path}: '
                         f'{getattr(e, "strerror", None) or type(e).__name__}') from None
    if not token:
        raise SystemExit(f'error: token file {path} is empty')
    return token


def cli_token(token: str | None, token_file: str | None) -> str | None:
    """None leaves the environment and the token directory to the command."""
    if token:
        _warn_argv('--token', '--token-file or DISCORD_MAILBOX_DISCORD_TOKEN')
        return token
    return read_token_file(token_file) if token_file else None


def connector_token(token: str | None, identity: str, flavor: str | None,
                    find_in_directory: Callable[[str, str | None], tuple[str | None, str]]
                    ) -> tuple[str | None, str]:
    """Takes the caller's lookup so a facade TOKEN_DIR patch reaches it."""
    token = token or renamed(os.environ.get, 'DISCORD_TOKEN')
    if not token:
        return find_in_directory(identity, flavor)
    return token, flavor or 'claude'


@contextlib.contextmanager
def login_refusals(token: str | None, token_file: str | None, stored: Path | None = None) -> Iterator[None]:
    """One line for a refused login; the source is found in the order the token was, `stored` last."""
    import discord
    try:
        yield
    except discord.LoginFailure as e:
        source = ('--token' if token else f'token file {token_file}' if token_file
                  else next((name for name in (PREFIX + 'DISCORD_TOKEN', 'DISCORD_TOKEN') if os.environ.get(name)),
                            f'token file {stored}'))
        raise SystemExit(f'error: Discord refused the bot token from {source}: {e}') from None
    except discord.PrivilegedIntentsRequired:
        raise SystemExit('error: Discord refused the connection: turn on the GUILD_MEMBERS and MESSAGE_CONTENT intents '
                         'on the Bot page of its application in the Discord Developer Portal') from None
