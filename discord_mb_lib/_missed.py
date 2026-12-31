"""Direct messages sent while the connector had no gateway session: Discord replays none of them."""
import asyncio
import functools
import json
from pathlib import Path
from typing import Any, Callable, Coroutine

from ._delivery import REFUSED_EMOJI
from .core import RECEIPT_EMOJI

Handler = Callable[[Any], Coroutine[Any, Any, None]]


def once(handler: Handler) -> Handler:
    # The gateway and a history read can bring one message at once.
    busy: set[int] = set()

    @functools.wraps(handler)
    async def guarded(msg: Any) -> None:
        if msg.id in busy:
            return
        busy.add(msg.id)
        try:
            await handler(msg)
        finally:
            busy.discard(msg.id)
    return guarded


def _record_ids(inbox: Path) -> list[int]:
    return sorted(int(p.stem) for p in inbox.iterdir() if p.suffix == '.json' and p.stem.isdecimal())


def _last_delivered(inbox: Path, ids: list[int]) -> dict[int, int]:
    last: dict[int, int] = {}
    for msg_id in ids:
        try:
            record = json.loads((inbox / f'{msg_id}.json').read_text(encoding='utf-8'))
            if record['is_dm']:
                last[int(record['channel_id'])] = msg_id
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return last


def _settled(msg: Any) -> bool:
    return any(r.me and str(r.emoji) in (RECEIPT_EMOJI, REFUSED_EMOJI) for r in msg.reactions)


def watch(client: Any, inbox: Path, deliver: Handler, log: Callable[[str], None]) -> Callable[[], Coroutine[Any, Any, None]]:
    newest: int | None = None
    unread: dict[int, int] = {}     # where a failed read starts again

    @client.event
    async def on_connect() -> None:
        # Before the session's first message is recorded, which would hide the gap.
        nonlocal newest
        newest = max(_record_ids(inbox), default=0)

    async def catch_up() -> None:
        import discord
        ids = [i for i in _record_ids(inbox) if newest is None or i <= newest]
        last = await asyncio.to_thread(_last_delivered, inbox, ids) if ids else {}
        for channel_id, after in (last | unread).items():
            unread[channel_id] = after
            try:
                channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
                async for msg in channel.history(limit=None, after=discord.Object(after)):
                    if not _settled(msg):
                        await deliver(msg)
                unread.pop(channel_id, None)
            except Exception as e:
                log(f'missed DMs in channel {channel_id} not read: {type(e).__name__}: {e}')
    return catch_up
