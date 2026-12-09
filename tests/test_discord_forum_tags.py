#!/usr/bin/env python3
"""Forum tags: `forum tag-create` against discord.py's own ForumChannel, only its HTTP boundary (the channel edit) a stand-in."""
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _gateway  # noqa: E402
import _util  # noqa: E402
from _gateway import BRIDGE  # noqa: E402

sys.path.insert(0, _util.SCRIPTS)
FORUM = 950000000000000009
# A moderated tag with a Unicode emoji and one with a custom emoji: what a resend must carry.
TAGS = [{"id": "111", "name": "Bug", "moderated": True, "emoji_id": None, "emoji_name": "🐛"},
        {"id": "222", "name": "Idea", "moderated": False, "emoji_id": "333", "emoji_name": None}]


def _ask(tmp, requests):
    """Answer `requests` against a forum holding TAGS -> (responses, edits, posts, forum builds); only a fetch, never the cache, sees an edit."""
    edits, posts, builds, ids, server = [], [], [], iter(range(444, 500)), {"available_tags": TAGS}

    async def edit_channel(channel_id, *, reason=None, **fields):     # Discord answers with every tag's id
        edits.append((channel_id, reason, fields))
        server["available_tags"] = [{**t, "id": str(t["id"] if "id" in t else next(ids))} for t in fields["available_tags"]]
        return server

    async def start_thread_in_forum(channel_id, *, params, reason=None):     # the post's payload; no reply modelled
        posts.append((channel_id, params.payload["applied_tags"]))
        raise RuntimeError("posted")

    async def script(client):
        import discord
        state = types.SimpleNamespace(http=types.SimpleNamespace(edit_channel=edit_channel, start_thread_in_forum=start_thread_in_forum), allowed_mentions=None)

        def forum():
            builds.append(FORUM)
            return discord.ForumChannel(state=state, guild=client.guild, data={"id": FORUM, "type": 15, "name": "board", "position": 0, **server})
        client.fresh[FORUM] = forum
        client.guild.text_channels.append(forum())
        await client.ask(requests)

    return _gateway.run(tmp, script).responses, edits, posts, builds


def _create(name):
    return {"op": "forum-tag-create", "channel": str(FORUM), "name": name}


def _cli(*argv, answer):
    """`discord_mb.py forum gate-test tag-create --channel FORUM <argv>`, the connector answering `answer`."""
    from discord_mb_lib import cli
    with mock.patch.object(sys, "argv", ["discord_mb.py", "forum", "gate-test", "tag-create", "--channel", str(FORUM), *argv]):
        return _util.run_cli(cli._cli, answer)


def test_a_new_tag_resends_every_existing_tag_and_reports_its_id(tmp):
    r, edits, _, _ = _ask(tmp, {"new": _create(" Release ")})
    kept = [{"id": 111, "name": "Bug", "moderated": True, "emoji_id": None, "emoji_name": "🐛"},
            {"id": 222, "name": "Idea", "moderated": False, "emoji_id": 333, "emoji_name": None}]
    new = {"name": "Release", "moderated": False, "emoji_id": None, "emoji_name": None}
    assert edits == [(FORUM, "forum tag created via discord_mb by gate-test", {"available_tags": [*kept, new]})], edits
    assert r["new"] == {"op": "forum-tag-create", "ok": True, "forum_id": str(FORUM), "tag_id": "444", "name": "Release", "created": True}, r
    code, out, _, sent = _cli(" Release ", answer=r["new"])
    assert (code, out, sent) == (None, "created forum tag Release tag_id=444\n", [("gate-test", _create(" Release "))]), (code, out, sent)


def test_a_name_the_forum_has_is_reported_and_no_request_edits_the_forum(tmp):
    r, edits, posts, _ = _ask(tmp, {"same": _create(" bUG "), "blank": _create(" \t"), "text": {**_create("Bug"), "channel": str(BRIDGE)},
                                    "apply": {"op": "forum-create", "channel": str(FORUM), "name": "n", "content": "c", "tags": [" BUG", "Nope"]}})
    assert (edits, posts) == ([], []), (edits, posts)
    assert r["apply"]["error"] == "RuntimeError: unknown forum tag(s) ['Nope']; available: ['Bug', 'Idea']", r
    assert r["same"] == {"op": "forum-tag-create", "ok": True, "forum_id": str(FORUM), "tag_id": "111", "name": "Bug", "created": False}, r
    assert r["blank"]["error"].startswith("ValueError: ") and r["text"]["error"].endswith("is not a forum (or a post in one)"), r
    code, out, _, _ = _cli("bug", answer=r["same"])
    assert (code, out) == (None, "forum tag Bug already exists tag_id=111\n"), (code, out)
    code, _, err, _ = _cli(" ", answer=r["blank"])
    assert (code, err) == (1, f"error: {r['blank']['error']}\n"), (code, err)


def test_queued_requests_read_the_forum_fresh_so_no_new_tag_is_lost_doubled_or_refused(tmp):
    post = {"op": "forum-create", "channel": str(FORUM), "name": "n", "content": "c"}
    r, edits, posts, builds = _ask(tmp, {"a": _create("Alpha"), "b": _create("Beta"), "again": _create("alpha"), "post": {**post, "tags": ["bug", "Beta"]}, "stale": {**post, "tags": ["bug"]}})
    assert [[t["name"] for t in e[2]["available_tags"]] for e in edits] == [["Bug", "Idea", "Alpha"], ["Bug", "Idea", "Alpha", "Beta"]], edits
    assert (r["again"]["created"], r["again"]["tag_id"], r["b"]["tag_id"]) == (False, "444", "445"), r
    assert posts == [(FORUM, ["111", "445"]), (FORUM, ["111"])] and r["post"]["error"] == r["stale"]["error"] == "RuntimeError: posted", (posts, r)
    assert len(builds) == 5, builds     # the cache, a fetch per tag-create, one for the post's miss; none for a cached name


def test_forum_create_rejects_overlong_body_before_api(_tmp):
    """`forum create` refuses a >2000-char body before any request, naming the limit and the length, not a raw API 400."""
    from discord_mb_lib import core
    args = types.SimpleNamespace(identity="test", forum_action="create", channel="c", name="n", content="x" * 2001, tags=None, timeout=60.0)
    code, _, err, sent = _util.run_cli(lambda: core.forum_cli(args), {"ok": True})
    assert (code, sent) == (2, []), f"exit {code}, want 2, and no request: {sent}"
    assert "2000" in err and "2001" in err, f"error must name the limit and the actual length: {err!r}"


def main():
    return _util.runner(_util.collect(globals()), tmp_prefix="forumtags_")


if __name__ == "__main__":
    raise SystemExit(main())
