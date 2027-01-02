"""Which messages reach the connector, in what order, and what their events say; `send` queues the body it is given."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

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
    assert _gateway.inbox(tmp) == {501, 502} and _announced(client, "msg_id") == ["501", "502"], client.events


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


def _announced(client, *keys):
    events = [[e[k] for k in keys] for e in client.events if e.get("event") == "message"]
    return events if len(keys) > 1 else [value for value, in events]


def test_dms_sent_while_the_connector_had_no_session_are_delivered_before_the_live_ones(tmp):
    """Discord replays nothing from before a new session: the connector reads what follows its last record in each DM."""
    async def script(client):
        dm, (connect, ready, on_message) = client.get_user(ALICE).dm_channel, (client.handlers[f"on_{n}"] for n in ("connect", "ready", "message"))
        first, missed, handled, live, later = (client.message(n, ALICE, f"dm {n}", dm) for n in range(701, 706))
        handled.reactions = [types.SimpleNamespace(emoji="✅", me=True)]    # delivered, its record gone since
        await on_message(first)
        dm.msgs = [later, live, handled, missed, first]
        for dm.fail, arrives in ((True, live), (False, later)):    # the gap is read again after a failure
            await connect()
            task = asyncio.ensure_future(on_message(arrives))
            await asyncio.sleep(0)
            await ready()
            await task

    client = _gateway.run(tmp, script)
    assert _announced(client, "msg_id") == ["701", "704", "702", "705"], (client.events, client.log)

    for live, announced in ((707, ["707"]), (None, ["706"])):    # the first start cannot read the channel, so the next one still finds 706
        for name in ("inbox", "state", "msgs", "pins", "mailbox"):    # the temp directory, emptied at boot; the lock root stays
            shutil.rmtree(Path(tmp, name), ignore_errors=True)

        async def rebooted(client, live=live):
            dm = client.get_user(ALICE).dm_channel
            dm.msgs = [client.message(n, ALICE, f"dm {n}", dm) for n in (707, 706, 705)]
            dm.msgs[0].reactions = [types.SimpleNamespace(emoji="✅", me=True)] * (not live)
            await (client.handlers["on_message"](dm.msgs[0]) if live else client.handlers["on_ready"]())
        client = _gateway.run(tmp, rebooted)
        assert _announced(client, "msg_id") == announced, (client.events, client.log)


def _receipted(msg):
    msg.reactions = [types.SimpleNamespace(emoji="✅", me=True)]
    return msg


def test_a_dm_with_no_saved_position_is_read_from_its_last_receipt_or_the_bots_first_message(tmp):
    for n, (wrote_first, authors, receipt, announced) in enumerate((
            (True, (BOT, ALICE), None, ["702"]), (False, (ALICE, ALICE, BOT, ALICE), 702, ["704"]),
            (False, (ALICE, BOT, ALICE, BOT, ALICE), None, ["703", "705"]), (False, (ALICE, ALICE), None, []))):
        (root := Path(tmp, str(n))).mkdir()

        async def filled(client, authors=authors, receipt=receipt):
            dm = client.get_user(ALICE).dm_channel
            dm.msgs = [client.message(701 + i, author, "text", dm) for i, author in enumerate(authors)][::-1]
            for msg in (m for m in dm.msgs if m.id == receipt):
                _receipted(msg)
        if wrote_first:    # by a connector that runs only for this send
            _gateway.run(root, lambda client: client.handlers["on_message"](client.message(701, BOT, "s", client.dm(ALICE))))
        client = _gateway.run(root, lambda client: client.handlers["on_ready"](), early=lambda client, filled=filled: [filled(client)])
        assert _announced(client, "msg_id") == announced, (n, client.events, client.log)


def test_the_search_for_dms_without_a_position_is_repeated_only_after_a_failure_that_can_pass(tmp):
    async def unreachable(client, status):
        def get_user(_user_id):
            raise type("Failed", (Exception,), {"status": status})("no DM")
        client.get_user = get_user

    for status, searches in ((500, 1), (404, 2), (404, 2)):    # so far: the runs share one log
        client = _gateway.run(tmp, lambda _client: asyncio.sleep(0), early=lambda client, status=status: [unreachable(client, status)])
        assert client.log.count(f"DM channel of user {ALICE} not read") == searches, (status, client.log)


def test_a_dm_nobody_could_be_told_of_is_left_to_the_next_connector(tmp):
    """The process that read the events has died; the connector notices that only seconds later."""
    def unread(line, **_kwargs):
        if '"event": "message"' in line:
            raise BrokenPipeError(32, "Broken pipe")

    async def first(client):
        dm = client.get_user(ALICE).dm_channel
        before, after, handled = (client.message(n, ALICE, f"dm {n}", dm) for n in (701, 702, 703))
        await client.handlers["on_message"](before)
        dm.msgs = [_receipted(handled), after]
        with mock.patch("builtins.print", unread):
            await client.handlers["on_message"](after)
            await client.handlers["on_message"](client.message(704, ALICE, "hi", client.bridge, mentions=(BOT,)))
            assert client.closed and _gateway.inbox(tmp) == {701, 704}    # no connector reads a server's channel again
            await client.handlers["on_ready"]()

    async def second(client):
        dm = client.get_user(ALICE).dm_channel
        dm.msgs = [client.message(702, ALICE, "dm 702", dm)]
        await client.handlers["on_ready"]()

    assert _gateway.run(tmp, first).reactions == [(701, "✅")]
    client = _gateway.run(tmp, second)
    assert _announced(client, "msg_id") == ["702"], (client.events, client.log)


def test_a_channels_messages_are_announced_in_the_order_they_were_written(tmp):
    """The first is a reply whose original has to be fetched, the second needs no lookup."""
    async def script(client):
        async def fetch_message(message_id):
            await asyncio.sleep(0.1)
            return client.message(message_id, ALICE, "original", client.bridge)
        client.bridge.fetch_message = fetch_message
        first, second = (client.message(i, ALICE, f"part {i}", client.bridge, mentions=(BOT,)) for i in (701, 702))
        first.reference = types.SimpleNamespace(message_id=700, channel_id=client.bridge.id, resolved=None)
        await asyncio.gather(*map(client.handlers["on_message"], (first, second)))

    assert _announced(_gateway.run(tmp, script), "msg_id") == ["701", "702"]


def test_messages_from_before_the_directory_is_read_wait_for_it(tmp):
    """The first is part 2 of a send to the bot's user id: no mention, and only a known sender's is delivered."""
    def early(client):
        return [client.handlers["on_message"](client.message(i, ALICE, text, channel)) for i, text, channel in (
            (701, f"**[alice→{BOT}]** Plan (2/2)\nthe rest", client.bridge), (702, "hello", client.dm(1)))]

    client = _gateway.run(tmp, lambda _client: asyncio.sleep(0), early=early)
    assert _announced(client, "msg_id", "from", "from_registered") == [["701", "alice", True], ["702", "alice", True]], client.log


def test_the_event_names_the_message_by_its_own_first_line_or_its_files(tmp):
    rows = (("Is this right?\n> **[bob→carol]** Backups are off", "gate-test", "Is this right?"), ("", "gate-test", "a.png, b.txt"),
            (f"<@{BOT}> <@{OTHER_BOT}> **[bob→carol]** Backups\nare on", "carol", "Backups"),
            (f"<@&77> <@{BOT}>\n**Update needed** for x\ndetails", "gate-test", "**Update needed** for x"), (f"\n<@!{BOT}>\n<@&77>", "gate-test", f"<@!{BOT}>"))

    async def script(client):
        for i, (text, _, _) in enumerate(rows):
            msg = client.message(701 + i, ALICE, text, client.dm(1))
            msg.attachments = [types.SimpleNamespace(filename=name, url="u", size=1, content_type=None) for name in ("a.png", "b.txt")]
            await client.handlers["on_message"](msg)

    assert _announced(_gateway.run(tmp, script), "to", "subject") == [list(row[1:]) for row in rows]


def test_a_message_the_disk_has_no_room_for_is_reported_and_stored_later(tmp):
    from discord_mb_lib import _delivery
    write, full = _delivery.write_record, [OSError(28, "No space left on device")] * 2

    def write_record(path, text):
        if full:
            raise full.pop()
        write(path, text)

    async def script(client):
        with mock.patch.multiple(_delivery, write_record=write_record, STORE_RETRY=0):
            await client.handlers["on_message"](client.message(701, ALICE, "hello", client.dm(1)))

    client = _gateway.run(tmp, script)
    assert [(e["event"], e["msg_id"]) for e in client.events] == [("message_not_stored", "701"), ("message", "701")], client.events
    assert _gateway.inbox(tmp, 701)["body"] == "hello"


def test_a_record_is_written_beside_another_connectors_unfinished_one(tmp):
    """Every connector on a host writes the shared caches; the directory stands in for a temporary file another one holds."""
    async def script(client):
        for store in ("pins", "msgs"):
            (Path(tmp) / store / str(client.bridge.id) / "5.json.tmp").mkdir(parents=True)
        client.bridge.pinned = [pin := client.message(5, ALICE, "house rules", client.bridge)]
        msg = client.message(701, ALICE, "hi", client.bridge, mentions=(BOT,))
        msg.reference, client.bridge.fetch_message = types.SimpleNamespace(message_id=5, channel_id=None, resolved=None), lambda _id: asyncio.sleep(0, pin)
        await client.handlers["on_message"](msg)

    client = _gateway.run(tmp, script)
    record = _gateway.inbox(tmp, 701)
    assert [Path(entry["path"]).parts[-3] for entry in (*record["pinned_messages"], record["reply_to"])] == ["pins", "msgs"], (record, client.log)


def test_send_takes_its_body_from_the_command_line_a_file_or_stdin(tmp):
    text, source = "řádek 1\n\n„řádek“ $(2)", Path(tmp) / "body.md"
    source.write_text(text, encoding="utf-8")
    for i, argv in enumerate((["--dm", text], ["--body-file", str(source)], ["--dm", "--body-file", "-"])):
        subprocess.run([sys.executable, _util.script("discord_mb.py"), "send", f"me{i}", "you", "subject", *argv],
                       input=text.encode(), env={**os.environ, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp, "LC_ALL": "C"}, check=True)
        queued, = (Path(tmp) / "discord-mailbox" / f"me{i}" / "outbox").glob("*.json")
        assert json.loads(queued.read_text(encoding="utf-8"))["body"] == text, argv
