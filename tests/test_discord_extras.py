"""discord_mb.py message ingest: embeds, Components V2, polls, forwards.

`Message.content` is only one of the ways Discord carries text, and for
bot/webhook/app posts it is usually the EMPTY one. These pin the flattening
that makes those messages legible to an agent, so a message whose text lives
outside `content` never reaches it as an empty body with nothing to indicate
any content existed.

The Components-V2 fixture below is a verbatim payload of a forwarded status
post. Objects are built with discord.py's own factories, so this exercises the
real parsing path rather than a hand-made stand-in, and needs no network.

Stdlib only apart from discord.py itself, OS-agnostic.
"""
import json
import os
import shutil
import sys
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _gateway
import _util

MB = os.path.join(_util.SCRIPTS, "discord_mb.py")

# A forwarded status.claude.com post: a type-17 container of type-10 text
# displays. Note content == "" and embeds == [] — everything is in components.
FORWARDED_V2 = {
    "content": "", "embeds": [], "flags": 16384,
    "message_snapshots": [{"message": {
        "content": "", "embeds": [], "attachments": [], "flags": 32768,
        "components": [{
            "type": 17, "id": 1, "accent_color": 3066993, "spoiler": False,
            "components": [
                {"type": 10, "id": 2,
                 "content": "# 🟢  All Systems Operational\n\nFor more "
                            "information, visit\n[**status.claude.com**]"
                            "(https://status.claude.com)"},
                {"type": 14, "id": 3, "spacing": 2, "divider": True},
                {"type": 10, "id": 4,
                 "content": "## Components\n\n🟢 **claude.ai** — operational\n\n"
                            "🟢 **Claude Code** — operational"},
                {"type": 10, "id": 6,
                 "content": "-# Last updated · auto-updated from status.claude.com"},
            ]}]}}]}


_CACHE = {}


def _mod():
    """(discord_mb, discord); skips the test when discord.py is absent here.

    Loaded once and cached — not for speed, but because each load re-runs the
    module's stdout UTF-8 wrap. That is idempotent (a marker on `sys`), and
    test_repeated_import_keeps_stdout_alive below is what keeps it that way."""
    if not _CACHE:
        try:
            import discord
            _CACHE['mb'] = _util.load(MB, "discord_mb_extras")
            _CACHE['discord'] = discord
        except ImportError:
            _util.skip("discord.py is not installed")
    return _CACHE['mb'], _CACHE['discord']


class _Snapshot:
    """Stands in for discord.MessageSnapshot, whose __init__ wants a live state.

    The COMPONENTS and EMBEDS are real discord.py objects either way — only the
    container is synthetic, so the code under test sees what it sees in
    production."""

    def __init__(self, data, discord, factory):
        self.content = data.get("content") or ""
        self.attachments = []
        self.embeds = [discord.Embed.from_dict(e) for e in data.get("embeds") or []]
        self.components = [factory(c) for c in data.get("components") or []]


class _Message(_Snapshot):
    def __init__(self, data, discord, factory):
        super().__init__(data, discord, factory)
        self.poll = None
        # Declared here, not grown per test: discord.Message always has it,
        # and a fixture that only sometimes does hides the empty case.
        self.reactions = []
        self.message_snapshots = [
            _Snapshot(s["message"], discord, factory)
            for s in data.get("message_snapshots") or []]


def _msg(data):
    mb, discord = _mod()
    from discord.components import _component_factory
    return mb, _Message(data, discord, _component_factory)


def test_components_v2_inside_a_forward(_tmp):
    """Content empty, payload in a snapshot's V2 components."""
    mb, msg = _msg(FORWARDED_V2)
    x = mb.message_extras(msg)
    for needle in ("All Systems Operational", "claude.ai", "Claude Code",
                   "status.claude.com", "auto-updated"):
        assert needle in x["rendered"], f"{needle!r} missing from rendered text"
    assert x["forwarded"], "the forward snapshot itself was dropped"
    assert x["forwarded"][0]["components"], \
        "snapshot components dropped — this is the original bug"


def test_body_rendered_marks_a_body_that_is_not_the_message(_tmp):
    """`body_rendered` present IS the signal that `body` alone is not enough."""
    mb, msg = _msg(FORWARDED_V2)
    rec = mb.attach_extras({"body": msg.content}, msg)
    assert "body_rendered" in rec
    assert "All Systems Operational" in rec["body_rendered"]


def _reaction(emoji, count, me):
    """Stands in for discord.Reaction: the three fields a record reads."""
    return SimpleNamespace(emoji=emoji, count=count, me=me)


def test_reactions_are_readable_off_the_record(_tmp):
    """Reactions have a read path, not only a write path."""
    mb, msg = _msg({"content": "hi"})
    msg.reactions = [_reaction("\u2705", 2, True), _reaction("\U0001f44d", 1, False)]
    rec = mb.attach_extras({"body": msg.content}, msg)
    assert rec["reactions"] == [
        {"emoji": "\u2705", "count": 2, "me": True},
        {"emoji": "\U0001f44d", "count": 1, "me": False},
    ], rec


def test_me_distinguishes_my_receipt_from_anyone_reacting(_tmp):
    """"Did my ✅ land" and "did anyone react" are different questions."""
    mb, msg = _msg({"content": "hi"})
    msg.reactions = [_reaction("\u2705", 3, False)]
    rec = mb.attach_extras({"body": msg.content}, msg)
    assert rec["reactions"][0]["count"] == 3
    assert rec["reactions"][0]["me"] is False, (
        "a busy reaction someone else added must not read as our own receipt")


def test_custom_emoji_reads_back_in_the_form_the_write_verb_takes(_tmp):
    """A reaction read here can be handed straight to `message react`."""
    mb, msg = _msg({"content": "hi"})
    _mb, discord = _mod()
    custom = discord.PartialEmoji(name="clawd", id=1234567890)
    msg.reactions = [_reaction(custom, 1, True)]
    rec = mb.attach_extras({"body": msg.content}, msg)
    assert rec["reactions"][0]["emoji"] == str(custom)
    assert ":" in rec["reactions"][0]["emoji"], rec


def test_a_message_without_reactions_gains_no_key(_tmp):
    """Additive, like every other extra: an unreacted message is unchanged."""
    mb, msg = _msg({"content": "plain"})
    msg.reactions = []
    assert sorted(mb.attach_extras({"body": msg.content}, msg)) == ["body"]


def test_message_reactions_verb_is_reachable_from_the_parser(_tmp):
    """The read verb the issue asks for, wired to its own op."""
    del _tmp
    import subprocess
    out = subprocess.run(
        [sys.executable, MB, "message", "--help"],
        capture_output=True, text=True, timeout=30, check=False)
    assert out.returncode == 0, out.stderr
    assert "reactions" in out.stdout, out.stdout


def test_plain_message_record_is_unchanged(_tmp):
    """An ordinary text message must keep EXACTLY its old record shape.

    The flattening is additive; if it started decorating every record, every
    consumer of the mailbox would have to learn new keys for nothing."""
    mb, msg = _msg({"content": "just a normal message"})
    rec = mb.attach_extras({"body": msg.content}, msg)
    assert sorted(rec) == ["body"], rec


def test_classic_embed_is_captured_not_counted(_tmp):
    """An embed contributes its text, not only `embed_count`."""
    mb, msg = _msg({"content": "", "embeds": [{
        "title": "Build failed", "description": "3 tests broke",
        "url": "https://ci/1", "author": {"name": "CI"},
        "footer": {"text": "run 412"},
        "fields": [{"name": "branch", "value": "main", "inline": True}]}]})
    rec = mb.attach_extras({"body": ""}, msg)
    body = rec.get("body_rendered", "")
    for needle in ("Build failed", "3 tests broke", "branch: main", "CI",
                   "run 412", "https://ci/1"):
        assert needle in body, f"{needle!r} missing from {body!r}"
    assert rec["embeds"][0]["title"] == "Build failed", "structure kept too"


def test_unknown_component_type_degrades_visibly(_tmp):
    """A component Discord ships and discord.py has not modelled yet must
    leave a trace, not vanish — silence would look like an empty message."""
    mb, _ = _msg({"content": ""})

    class Unknown:
        class type:
            value = 99
    out = mb.flatten_components([Unknown()])
    assert out and "99" in out[0], out


def test_flattener_survives_a_broken_component(_tmp):
    """One malformed component costs its own line, never the whole ingest."""
    mb, _ = _msg({"content": ""})

    class Exploding:
        @property
        def type(self):
            raise RuntimeError("boom")
    out = mb.flatten_components([Exploding()])
    assert out == ["[component: unreadable]"], out


def test_poll_is_captured(_tmp):
    mb, msg = _msg({"content": ""})
    answers = [SimpleNamespace(media=SimpleNamespace(text=text), vote_count=votes) for text, votes in (("yes", 3), ("no", 1))]
    msg.poll = SimpleNamespace(question=SimpleNamespace(text="ship it?"), answers=answers, multiple=False)
    x = mb.message_extras(msg)
    assert x["poll"]["question"] == "ship it?"
    assert x["poll"]["answers"][0] == {"text": "yes", "votes": 3}
    assert "ship it?" in x["rendered"] and "yes" in x["rendered"]


def test_repeated_import_keeps_stdout_alive(_tmp):
    """Loading discord_mb twice in one process must not kill stdout.

    It wraps sys.stdout in a UTF-8 TextIOWrapper at import (Windows consoles).
    Unguarded, a second import wrapped the wrapper and the discarded one closed
    the shared buffer on collection, so every later print in the PROCESS raised
    "I/O operation on closed file". Found by this suite loading the module once
    per test. A child loads it: its own stdout, no guard flag set."""
    _mod()
    import subprocess
    child = ("import gc, sys\nsys.path.insert(0, sys.argv[1])\nimport _util\nfor i in range(3):  # print raises if stdout was closed\n"
             "    _ = _util.load(sys.argv[2], f'discord_mb_reimport_{i}'), gc.collect(), print('', end='')\nassert not sys.stdout.closed\n")
    run = subprocess.run([sys.executable, "-c", child, os.path.dirname(os.path.abspath(__file__)), MB], capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False)
    assert run.returncode == 0, run.stderr


PRESENCE = {"text": "reviewing issue 162", "kind": "streaming", "url": "https://example.invalid/live", "status": "idle"}


def _drive_plugin(tmp, script):
    """Run `script(client, install)`: `install(offline)` sets `tmp/plugin.py`, which shows PRESENCE, and
    returns its listing; `client.shown` is the presence call PRESENCE makes."""
    _, discord = _mod()
    from discord_mb_lib import connector as c, core
    source = Path(tmp) / "plugin.py"
    source.write_text(f"async def run(ctx):\n    await ctx.set_status(**{PRESENCE!r})\n", encoding="utf-8")

    async def driven(client):
        async def install(offline):
            client.offline = offline
            await client.settle(client.ask({"set": {"op": "status-plugin-set", "path": str(source)}}))
            await client.ask({"list": {"op": "status-plugin-list"}})
            client.offline = False
            return client.responses["list"]
        client.shown = {"activity": discord.Streaming(name=PRESENCE["text"], url=PRESENCE["url"]), "status": discord.Status.idle}
        c.sweep_status_plugin = core.sweep_status_plugin    # run() restores it
        await script(client, install)
    with mock.patch.object(core, "state_dir", lambda identity: Path(tmp) / "state"):
        return _gateway.run(tmp, driven, instant=True)


def test_reconnect_replays_the_complete_last_presence(tmp):
    """A gateway reconnect must restore the plugin's unchanged presence."""
    mb, discord = _mod()

    class Client:
        def __init__(self):
            self.calls = []

        async def change_presence(self, **kwargs):
            self.calls.append(kwargs)

    client = Client()
    state = {"status_last": {**PRESENCE, "set_at": "2026-08-10T12:00:00"}}
    assert asyncio.run(mb.replay_last_presence(client, state)) is True
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["activity"].name == "reviewing issue 162"
    assert call["activity"].url == "https://example.invalid/live"
    assert call["status"] is discord.Status.idle

    client.calls.clear()
    assert asyncio.run(mb.replay_last_presence(
        client, {"status_last": None})) is False
    assert client.calls == []

    async def script(client, install):
        last = (await install(offline=False))["last_status"] or {}
        assert {key: last.get(key) for key in PRESENCE} == PRESENCE, f"a plugin's presence is not kept whole for a replay: {last}"
        client.presences.clear()
        await client.handlers["on_ready"]()
        assert client.presences == [client.shown], f"on_ready does not replay the plugin's presence: {client.presences}"
    _drive_plugin(tmp, script)


def test_status_plugin_transport_failure_is_retried_after_reconnect(tmp):
    """A gateway write failure is transport failure, not a broken plugin: a reconnect restarts it."""
    mb, _ = _mod()

    ClientConnectionResetError = type(
        "ClientConnectionResetError", (Exception,),
        {"__module__": "aiohttp.client_exceptions"})

    async def gateway_failure(exc):
        async def call():
            raise exc
        try:
            await mb.status_plugin_gateway_call(call())
        except mb.StatusPluginGatewayTransportError as wrapped:
            return wrapped
        raise AssertionError("gateway transport error was not wrapped")

    wrapped = asyncio.run(gateway_failure(
        ClientConnectionResetError("closing transport")))
    assert isinstance(wrapped.__cause__, ClientConnectionResetError)

    async def task_outcome(run_fn):
        events = []

        async def finished():
            events.append("finished")

        async def transport_failed(_exc):
            events.append("transport")

        async def plugin_failed(_exc):
            events.append("plugin")

        outcome = await mb.run_status_plugin_task(
            run_fn, object(), finished=finished,
            transport_failed=transport_failed, plugin_failed=plugin_failed)
        return outcome, events

    async def plugin_owned_connection_error(_ctx):
        raise ConnectionResetError("plugin-owned socket")

    async def discord_gateway_connection_error(_ctx):
        async def call():
            raise ClientConnectionResetError("Discord transport")
        await mb.status_plugin_gateway_call(call())

    assert asyncio.run(task_outcome(plugin_owned_connection_error)) == (
        "crashed", ["plugin"])
    assert asyncio.run(task_outcome(discord_gateway_connection_error)) == (
        "retrying", ["transport"])

    async def exercise_recovery(restart_result, initial_state="retrying",
                                clear_results=(True,)):
        events = []
        state = {"status_state": initial_state, "status_last": {"text": "old"}}
        clear_results = iter(clear_results)

        async def restart():
            events.append("restart")
            if restart_result is False:
                state["status_state"] = "empty"
            return restart_result

        async def replay():
            events.append("replay")
            return True

        async def clear():
            events.append("clear")
            return next(clear_results)

        outcome = await mb.recover_status_plugin_after_gateway(
            state, restart=restart, replay=replay, clear=clear)
        return outcome, events, state

    outcome, events, _ = asyncio.run(exercise_recovery(True))
    assert (outcome, events) == ("restarted", ["restart"])
    outcome, events, _ = asyncio.run(exercise_recovery(None))
    assert (outcome, events) == ("pending", ["restart"])
    outcome, events, state = asyncio.run(exercise_recovery(False))
    assert (outcome, events) == ("cleared", ["restart", "clear"])
    assert state["status_last"] is None
    outcome, events, state = asyncio.run(exercise_recovery(
        False, clear_results=(False,)))
    assert (outcome, events) == ("clear-pending", ["restart", "clear"])
    assert state["status_state"] == "clearing"
    assert state["status_last"] == {"text": "old"}

    async def finish_pending_clear():
        events = []

        async def forbidden_restart():
            events.append("restart")
            raise AssertionError("clearing state must not restart again")

        async def forbidden_replay():
            events.append("replay")
            raise AssertionError("stale presence must not be replayed")

        async def clear():
            events.append("clear")
            return True

        outcome = await mb.recover_status_plugin_after_gateway(
            state, restart=forbidden_restart, replay=forbidden_replay,
            clear=clear)
        return outcome, events

    assert asyncio.run(finish_pending_clear()) == ("cleared", ["clear"])
    assert state["status_state"] == "empty"
    assert state["status_last"] is None

    async def failed_clear_restores_crashed_terminal():
        crashed = {"status_state": "retrying", "status_last": {"text": "old"}}

        async def restart():
            crashed["status_state"] = "crashed"
            return False

        async def replay():
            raise AssertionError("retry recovery must not replay stale presence")

        clear_results = iter((False, True))

        async def clear():
            return next(clear_results)

        first = await mb.recover_status_plugin_after_gateway(
            crashed, restart=restart, replay=replay, clear=clear)
        assert first == "clear-pending"
        assert crashed["status_state"] == "clearing"
        assert crashed["status_last"] == {"text": "old"}
        second = await mb.recover_status_plugin_after_gateway(
            crashed, restart=restart, replay=replay, clear=clear)
        return second, crashed

    outcome, crashed = asyncio.run(failed_clear_restores_crashed_terminal())
    assert outcome == "cleared"
    assert crashed["status_state"] == "crashed"
    assert crashed["status_last"] is None
    outcome, events, _ = asyncio.run(exercise_recovery(False, "running"))
    assert (outcome, events) == ("replayed", ["replay"])

    async def script(client, install):
        for event in ("on_ready", "on_resumed"):
            plugin = await install(offline=True)
            assert plugin["state"] == "retrying", f"a plugin the gateway cut off is not kept for a retry: {plugin}"
            await client.settle(client.handlers[event]())
            assert client.presences == [client.shown], f"{event} does not restart a plugin the gateway cut off: {client.presences}"
            client.presences.clear()
    client = _drive_plugin(tmp, script)
    assert client.log.count("status plugin restarted after gateway reconnect") == 2, f"a restart is not logged: {client.log}"


def test_a_failed_recovery_is_retried_and_then_reported(tmp):
    """One failed attempt after a reconnect must not end the plugin for good."""
    mb, _ = _mod()

    down = mb.status_plugin_down_event(
        "gpu_box", "the installed slot is gone", 4,
        {"source": "/plugins/discord_status_default.py"})
    assert down["event"] == "status_plugin_down"
    assert down["identity"] == "gpu_box"
    assert down["reason"] == "the installed slot is gone"
    assert down["attempts"] == 4
    assert down["reinstall_required"] is True
    assert down["source"] == "/plugins/discord_status_default.py"
    # No manifest to name: the event still has to fire, just without a source.
    assert "source" not in mb.status_plugin_down_event("i", "why", 4)
    assert len(mb.STATUS_RECOVERY_BACKOFF) >= 2, (
        "a single retry is the behaviour this issue is about")

    async def script(client, install):
        slot = Path(tmp) / "state" / "status-plugin"
        await install(offline=True)
        shutil.rmtree(slot)
        await client.settle(client.handlers["on_ready"]())
        assert client.presences == [client.shown], f"a vanished slot is not rebuilt from the recorded source: {client.presences}"
        client.presences.clear()
        await install(offline=True)
        (slot / "plugin.py").write_text("raise RuntimeError('half-written')\n", encoding="utf-8")
        await client.settle(client.handlers["on_ready"]())
    client = _drive_plugin(tmp, script)
    why = "RuntimeError: half-written"
    assert client.log.count("rebuilt it from") == 1, "a failed restart deletes the slot its retries need"
    assert client.presences == [{"activity": None}], f"a plugin that cannot restart leaves its presence up: {client.presences}"
    assert f"cleared stale status presence after plugin recovery failed: {why}" in client.log, "the clear line names no reason"
    delays = client.sleeps.get("_retry_status_recovery")
    assert delays == list(mb.STATUS_RECOVERY_BACKOFF), f"recovery is not retried on its backoff: {delays}"
    attempts = len(delays) + 1
    assert client.log.count("reconnect restart failed:\nTraceback") == attempts, "a failed restart, or one of its retries, logs no traceback"
    assert f"recovery abandoned after {len(delays)} retries: {why}" in client.log, "the abandonment is not logged with its reason"
    down = [event for event in client.events if event["event"] == "status_plugin_down"]
    expected = mb.status_plugin_down_event("gate-test", why, attempts, {"source": str(Path(tmp) / "plugin.py")})
    assert down == [expected], f"the abandonment is not reported: {down}"


def test_fixture_matches_the_shipped_parser(_tmp):
    """The fixture must stay loadable by whatever discord.py is installed.

    If a future discord.py stops parsing a type-17 container, this fails here
    rather than silently in production."""
    mb, msg = _msg(FORWARDED_V2)
    snap = msg.message_snapshots[0]
    assert snap.components, "discord.py no longer parses the V2 container"
    assert getattr(snap.components[0].type, "value", None) == 17
    assert json.loads(json.dumps(mb.message_extras(msg))), "must stay JSON-safe"
