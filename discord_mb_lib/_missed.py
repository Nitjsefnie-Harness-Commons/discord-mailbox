"""When a message is delivered: once the directory is read, and a DM after those Discord did not replay."""
import asyncio
import json
from pathlib import Path
from typing import Any, Callable, Coroutine

from ._delivery import REFUSED_EMOJI
from .core import RECEIPT_EMOJI

Handler = Callable[[Any], Coroutine[Any, Any, None]]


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


def watch(client: Any, inbox: Path, deliver: Handler, log: Callable[[str], None],
          directory_read: asyncio.Event) -> Callable[[], Coroutine[Any, Any, None]]:
    unread: dict[int, int] = {}     # where a failed read starts again
    caught_up = asyncio.Event()

    @client.event
    async def on_connect() -> None:
        caught_up.clear()

    @client.event
    async def on_message(msg: Any) -> None:
        await (caught_up if msg.guild is None else directory_read).wait()
        await deliver(msg)

    async def read_missed() -> None:
        import discord
        ids = sorted(int(p.stem) for p in inbox.iterdir() if p.suffix == '.json' and p.stem.isdecimal())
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

    async def catch_up() -> None:
        try:
            await read_missed()
        finally:
            caught_up.set()
    return catch_up
