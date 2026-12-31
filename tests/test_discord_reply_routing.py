"""Replies to the bot with their ping switched off, and role mentions, and DMs sent while it was away, reach the connector; `send` queues the body it is given."""
import asyncio
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import _gateway
import _util
from _gateway import ALICE, BOT

OTHER_BOT = 940000000000000077


def _reply(client, msg_id, to_author, mentions=()):
    msg = client.message(msg_id, ALICE, f"reply {msg_id}", client.bridge, mentions=mentions)
    resolved = None if to_author is None else types.SimpleNamespace(author=types.SimpleNamespace(id=to_author))
    msg.reference = types.SimpleNamespace(resolved=resolved)
    return msg


def test_an_unpinged_reply_to_the_bot_is_delivered_and_other_replies_are_not(tmp):
    async def script(client):
        on_message = client.handlers["on_message"]
        await on_message(_reply(client, 501, BOT))                    # reply to us, ping off
        await on_message(_reply(client, 502, BOT, mentions=(BOT,)))   # reply to us, ping on
        await on_message(_reply(client, 503, OTHER_BOT))              # reply to someone else
        await on_message(_reply(client, 504, None))                   # original deleted or not resolved
        await on_message(client.message(505, ALICE, "plain", client.bridge))

    client = _gateway.run(tmp, script)
    events = [int(e["msg_id"]) for e in client.events if e.get("event") == "message"]
    assert _gateway.inbox(tmp) == {501, 502} and events == [501, 502], (_gateway.inbox(tmp), events)


def test_a_mention_of_a_role_the_bot_has_or_the_broadcast_role_is_delivered(tmp):
    held, broadcast, other = 960000000000000001, 960000000000000002, 960000000000000003

    async def script(client):
        client.guild.me = types.SimpleNamespace(get_role=lambda r: r if r == held else None)
        client.guild.roles.append(types.SimpleNamespace(id=broadcast, name="Claude Agents"))
        await client.handlers["on_ready"]()    # looks the broadcast role up again
        for msg_id, role in ((601, held), (602, broadcast), (603, other)):
            msg = client.message(msg_id, ALICE, f"<@&{role}> hi", client.bridge)
            msg.role_mentions = [types.SimpleNamespace(id=role)]
            await client.handlers["on_message"](msg)

    client = _gateway.run(tmp, script)
    assert _gateway.inbox(tmp) == {601, 602}, (_gateway.inbox(tmp), client.log)


def test_dms_sent_while_the_connector_had_no_session_are_delivered_once_it_is_back(tmp):
    """Discord replays nothing from before a new session: the connector reads what follows its last record in each DM."""
    async def script(client):
        dm, (connect, ready, on_message) = client.get_user(ALICE).dm_channel, (client.handlers[f"on_{n}"] for n in ("connect", "ready", "message"))
        first, missed, handled, live = (client.message(n, ALICE, f"dm {n}", dm) for n in (701, 702, 703, 704))
        handled.reactions = [types.SimpleNamespace(emoji="✅", me=True)]    # delivered, its record gone since
        await asyncio.gather(on_message(first), on_message(first))    # the gateway and a history read bring it at once
        dm.msgs, dm.fail = [live, handled, missed, first], True
        await connect()
        await on_message(live)    # before the gap is read
        await ready()
        dm.fail = False
        await connect()
        await ready()

    client = _gateway.run(tmp, script)
    assert [int(e["msg_id"]) for e in client.events if e.get("event") == "message"] == [701, 704, 702], (client.events, client.log)


def test_send_takes_its_body_from_the_command_line_a_file_or_stdin(tmp):
    text, source = "řádek 1\n\n„řádek“ $(2)", Path(tmp) / "body.md"
    source.write_text(text, encoding="utf-8")
    for i, argv in enumerate((["--dm", text], ["--body-file", str(source)], ["--dm", "--body-file", "-"])):
        subprocess.run([sys.executable, _util.script("discord_mb.py"), "send", f"me{i}", "you", "subject", *argv],
                       input=text.encode(), env={**os.environ, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp, "LC_ALL": "C"}, check=True)
        queued, = (Path(tmp) / "discord-mailbox" / f"me{i}" / "outbox").glob("*.json")
        assert json.loads(queued.read_text(encoding="utf-8"))["body"] == text, argv
