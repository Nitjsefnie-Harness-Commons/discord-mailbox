"""`conversation --grep`: the CLI filters, the connector never runs the pattern."""
import functools
import json
import types

import _util
from test_discord_conversation_dm import _ask, _conv

MESSAGES = [
    {"msg_id": "1", "from": "alpha", "created": "2026-01-01T12:00:00+00:00", "content": "plain needle"},
    {"msg_id": "2", "from": "alpha", "created": "2026-01-01T12:00:01+00:00", "content": "",
     "content_rendered": "embed-only needle"},
    {"msg_id": "3", "from": "alpha", "created": "2026-01-01T12:00:02+00:00", "content": "other",
     "content_rendered": "other embed"},
]


def _cli(**kwargs):
    """-> (exit code or None, stdout, stderr, requests sent) of `conversation_cli`."""
    from discord_mb_lib import core
    return _util.run_cli(functools.partial(core.conversation_cli, "me", 5, **kwargs), {"ok": True, "messages": MESSAGES})


def test_the_connector_refuses_a_request_that_still_carries_grep(tmp):
    responses, world = _ask(tmp, {"slow": _conv(dm_user="alice", grep="^(a+)+$"),
                                  "bad": _conv(dm_user="alice", grep="("),
                                  "empty": _conv(dm_user="alice", grep="")})
    if responses is None:
        _util.skip("discord.py is not installed")
    for name in ("slow", "bad", "empty"):
        resp = responses[name]
        assert not resp["ok"] and "moved to the CLI" in resp["error"], resp
        assert "messages" not in resp, "an older CLI must never get an unfiltered list"
    assert world.alice_dm.calls == [] and world.bridge.calls == [], "no history was read"


def test_the_cli_filters_content_and_content_rendered_and_sends_no_grep():
    for grep, expected in (("needle", ["1", "2"]), ("embed$", ["3"]), ("^plain", ["1"]), ("absent", []),
                           ("NEEDLE", [])):     # no flags: the match is case-sensitive
        code, out, _, sent = _cli(grep=grep, as_json=True)
        assert code is None and [m["msg_id"] for m in json.loads(out)] == expected, (grep, out)
        assert sent == [("me", {"op": "conversation", "limit": 5})], sent
    _, text, _, _ = _cli(grep="absent")
    assert text == "(no messages matched)\n", text
    _, text, _, _ = _cli(grep="needle")
    assert text.count("msg_id=") == 2 and "msg_id=3" not in text, text


def test_the_printed_lines_carry_the_rendered_text():
    """An embed, a poll or a forward has empty content: printed alone it reads as a blank message."""
    from discord_mb_lib import core
    args = types.SimpleNamespace(identity="me", timeout=1.0, channel=None, limit=5, json=False, pins_action="list")
    _, pins, _, _ = _util.run_cli(functools.partial(core.pins_cli, args), {"ok": True, "entries": MESSAGES})
    for text in (_cli()[1], pins):
        assert [line.rpartition("] ")[2] for line in text.splitlines()] == ["plain needle", "embed-only needle", "other embed"], text


def test_an_invalid_pattern_fails_in_the_cli_before_any_request():
    code, out, err, sent = _cli(grep="(")
    assert code == 2 and out == "" and sent == [], (code, out, sent)
    assert "invalid --grep pattern '('" in err, err
