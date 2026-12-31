"""When a message is delivered: once the directory is read, and a DM after those Discord did not replay."""
import asyncio
import json
from pathlib import Path
from typing import Any, Callable, Coroutine

from ._control_files import write_private
from ._delivery import REFUSED_EMOJI
from .core import RECEIPT_EMOJI

Handler = Callable[[Any], Coroutine[Any, Any, None]]


def _saved(positions: Path) -> dict[int, int]:
    try:
        return {int(channel): int(msg) for channel, msg in json.loads(positions.read_text(encoding='utf-8')).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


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


def watch(client: Any, inbox: Path, positions: Path, deliver: Handler, log: Callable[[str], None],
          directory_read: asyncio.Event) -> Callable[[], Coroutine[Any, Any, None]]:
    """`positions` outlives the inbox, which lies in the temp directory: a reboot can empty that."""
    last: dict[int, int] = {}       # by DM channel, the message its next read starts after
    unread: set[int] = set()        # a failed read starts again there, so nothing newer moves it
    caught_up = asyncio.Event()

    def save() -> None:
        try:
            write_private(positions, json.dumps(last))
        except OSError as e:
            log(f'DM positions not saved: {type(e).__name__}: {e}')

    def advance(channel_id: int, msg_id: int) -> None:
        if msg_id > last.get(channel_id, 0):
            last[channel_id] = msg_id
            save()

    def stored(msg: Any) -> bool:
        return (inbox / f'{msg.id}.json').exists()

    @client.event
    async def on_connect() -> None:
        caught_up.clear()

    @client.event
    async def on_message(msg: Any) -> None:
        await (caught_up if msg.guild is None else directory_read).wait()
        await deliver(msg)
        if msg.guild is None and msg.channel.id not in unread and stored(msg):
            advance(msg.channel.id, msg.id)

    async def read_missed() -> None:
        import discord
        if not last:
            last.update(_saved(positions))
        if not last:
            ids = sorted(int(p.stem) for p in inbox.iterdir() if p.suffix == '.json' and p.stem.isdecimal())
            if ids:
                last.update(await asyncio.to_thread(_last_delivered, inbox, ids))
                save()
        unread.update(last)
        for channel_id, after in list(last.items()):
            newest = after
            try:
                channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
                async for msg in channel.history(limit=None, after=discord.Object(after)):
                    settled = _settled(msg)
                    if not settled:
                        await deliver(msg)
                    if settled or stored(msg):
                        newest = msg.id
                unread.discard(channel_id)
                advance(channel_id, newest)
            except Exception as e:
                log(f'missed DMs in channel {channel_id} not read: {type(e).__name__}: {e}')

    async def catch_up() -> None:
        try:
            await read_missed()
        finally:
            caught_up.set()
    return catch_up
