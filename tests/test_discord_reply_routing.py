"""Replies to the bot with their ping switched off, and role mentions, reach the connector; `send` queues the body it is given."""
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
    if not _gateway.have_discord():
        _util.skip("discord.py is not installed")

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
    if not _gateway.have_discord():
        _util.skip("discord.py is not installed")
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


def test_send_takes_its_body_from_the_command_line_a_file_or_stdin(tmp):
    text, source = "řádek 1\n\n„řádek“ $(2)", Path(tmp) / "body.md"
    source.write_text(text, encoding="utf-8")
    for i, argv in enumerate((["--dm", text], ["--body-file", str(source)], ["--dm", "--body-file", "-"])):
        subprocess.run([sys.executable, _util.script("discord_mb.py"), "send", f"me{i}", "you", "subject", *argv],
                       input=text.encode(), env={**os.environ, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp, "LC_ALL": "C"}, check=True)
        queued, = (Path(tmp) / "discord-mailbox" / f"me{i}" / "outbox").glob("*.json")
        assert json.loads(queued.read_text(encoding="utf-8"))["body"] == text, argv
