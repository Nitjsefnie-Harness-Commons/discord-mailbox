"""The agent directory: what an entry names, who holds a name, and how much of
the channel each read sees.
"""
import asyncio
import base64
import json
import secrets
from pathlib import Path

import _gateway
from _gateway import BOT, T0
from discord_mb_lib import _directory
from discord_mb_lib._directory import _Directory as D

M, L = D.MAP_SEPARATORS, D.LIST_SEPARATORS
PROBE, MALLORY, PLAIN, RAW, ANN = 980000000000000002, 980000000000000003, 980000000000000004, 980000000000000005, 980000000000000006
CONFLICT = f"directory: 'probe' is held by user {PROBE}; ignoring the later entry from user {MALLORY}"


def test_an_entry_names_its_first_mention_and_bold_token_or_separated_word(tmp):
    rows = [  # content, map result, list-agents result
        ("**alpha** · <@11>", ("alpha", 11), ("alpha", 11)),
        ("<@!11> then **alpha** and **beta**", ("alpha", 11), ("alpha", 11)),
        ("**alpha** <@11> <@22>", ("alpha", 11), ("alpha", 11)),
        ("**alpha**", None, None), (None, None, None), ("** ** <@11>", None, None),
        ("alpha: <@11>", ("alpha", 11), ("alpha", 11)),
        ("\n  - alpha = x\n<@11>", ("alpha", 11), ("alpha", 11)),
        ("no separator here\nalpha: <@11>", ("alpha", 11), ("alpha", 11)), (": empty\nalpha: <@11>", ("alpha", 11), ("alpha", 11)),
        # The one difference: only the map splits on the header's ' · '.
        ("alpha · <@11>", ("alpha", 11), None),
    ]
    for content, mapped, listed in rows:
        assert D.parse_entry(content, M) == mapped, (content, D.parse_entry(content, M))
        assert D.parse_entry(content, L) == listed, (content, D.parse_entry(content, L))


def test_a_name_is_held_once_and_never_as_a_user_prefix(tmp):
    del tmp
    logs, held = [], "directory: {!r} is held by user {}; ignoring the later entry from user {}".format
    user, digits = ("directory: ignoring the entry {!r} for user {}: " + why
                    for why in ("'user:' marks a username, not a name", "an all-digit name reads as a user id"))
    # Oldest first; an entry counts when its own user or a trusted author (RAW, PROBE) wrote it, and a holder repeating it is no conflict.
    entries = [("probe", PROBE, PROBE), ("probe", MALLORY, MALLORY), ("probe", PROBE, PROBE), ("user:eve", PROBE, MALLORY),
               ("USER:eve", MALLORY, MALLORY), ("user", PROBE, PROBE), ("12", MALLORY, MALLORY), ("alice", PLAIN, RAW),
               ("alice", MALLORY, MALLORY), ("probe", PLAIN, RAW), ("user:x", PLAIN, RAW), ("7", PLAIN, RAW), ("alice", PLAIN, PROBE)]
    assert D(logs.append).bind_names(entries, {RAW, PROBE}) == {"probe": PROBE, "user": PROBE, "alice": PLAIN}, "a name went to the wrong user"
    assert logs == [CONFLICT, f"directory: ignoring the entry 'user:eve' for user {PROBE} from user {MALLORY}: its author is not trusted",
                    user.format("USER:eve", MALLORY), digits.format("12", MALLORY), held("alice", PLAIN, MALLORY), held("probe", PROBE, PLAIN),
                    user.format("user:x", PLAIN), digits.format("7", PLAIN)], logs


def _b64(raw):
    return base64.b64encode(raw).decode().rstrip("=")


def _token(head):
    """Token-shaped text built at runtime from `head` and random segments."""
    return ".".join((head, secrets.token_urlsafe(4), secrets.token_urlsafe(20)))


def test_a_token_files_first_segment_names_its_bot_or_the_file_is_skipped(tmp):
    d = Path(tmp)
    cases = {"probe": ("\n" + _token(_b64(str(PROBE).encode())) + "\n", PROBE),
             "padded": (_token(base64.b64encode(b"12").decode()), 12), "unpadded": (_token(_b64(b"12")), 12),
             "words": (_token(_b64(b"bridge-bot")), None), "underscore": (_token(_b64(b"1_2")), None),
             "spaced": (_token(_b64(b" 12")), None), "alphabet": (_token("MT!I="), None),
             "one-char": (_token("a"), None), "empty": ("", None)}
    for name, (text, _) in cases.items():
        (d / f"{name}.token").write_text(text, encoding="utf-8")
    got = {name: _directory.token_user_id(d / f"{name}.token") for name in [*cases, "missing"]}
    assert got == {**{n: uid for n, (_, uid) in cases.items()}, "missing": None}, got


def test_the_trusted_authors_are_the_listed_ids_and_the_token_directorys_bots(tmp):
    d, logs, saved = Path(tmp), [], _directory.setting
    junk = _token("!!!!")
    for name, text in (("probe.token", _token(_b64(str(PROBE).encode()))), ("junk.token", junk),
                       ("other.txt", _token(_b64(str(MALLORY).encode())))):
        (d / name).write_text(text, encoding="utf-8")
    try:   # the new name wins over the old one, which is read when it is the only one set
        for listed, root, want in (({}, d, {PROBE}), ({_directory.TRUSTED: f" {RAW}, 7,", _directory.OLD_TRUSTED: "5"}, d / "none", {RAW, 7}),
                                   ({"DISCORD_MAILBOX_CREDS_TRUSTED_USER_IDS": str(RAW)}, d / "none", {RAW})):
            _directory.setting = listed.get
            assert D.trusted_authors(root, logs.append) == want, (listed, want)
    finally:
        _directory.setting = saved
    assert any("junk.token" in line for line in logs), logs
    assert not any(part in line for line in logs for part in junk.split(".")[1:]), "token text was logged"


# --- the real connector -----------------------------------------------------

_msg, _inbox = _gateway.message, _gateway.inbox


def _run(tmp, entries, script, outbox=False, env=None):
    """-> (client, connector log); skipped without discord.py."""
    client = _gateway.run(tmp, script, entries, env=env, identity="dir-test", outbox=outbox)
    return client, client.log


def _send(to, **fields):
    return {"op": "send", "to": to, "subject": "s", "body": "b", **fields}


def test_every_read_binds_own_and_trusted_entries_however_old_and_a_newer_entry_takes_no_name(tmp):
    Path(tmp, "tokens").mkdir()                                   # trusted: this connector, a token-directory bot (PROBE), a listed id (RAW)
    Path(tmp, "tokens", "bot.token").write_text(base64.b64encode(str(PROBE).encode()).decode(), encoding="utf-8")
    entries = [_msg(1000 + i, MALLORY, f"chatter {i}") for i in range(300)] + [  # newest first
        _msg(9, PLAIN, f"**{RAW}** · <@{PLAIN}>"),                  # an all-digit name stays RAW's id
        _msg(8, PLAIN, f"plain · <@{PLAIN}>"),                      # the map alone splits on ' · '
        _msg(7, MALLORY, f"**probe** · <@{MALLORY}>"), _msg(6, MALLORY, f"**helper** · <@{PROBE}>"),  # MALLORY is not trusted
        _msg(5, PROBE, f"**tom** · <@{ANN}>"), _msg(4, RAW, f"**ann** · <@{ANN}>"), _msg(3, BOT, f"**alice** · <@{ANN}>"),
        _msg(2, PROBE, f"**probe** · <@{PROBE}>"), _msg(1, BOT, f"**dir-test** · <@{BOT}>\n\nprofile"),
        _msg(0, MALLORY, f"**probe** · <@{MALLORY}>")]
    entries[-1].pinned = True                                     # skipped by every read

    async def script(client):
        for msg_id, user in ((101, MALLORY), (102, PROBE), (103, ANN)):
            await client.handlers["on_message"](_msg(msg_id, user, f"<@{BOT}> hi", client.bridge, mentions=(BOT,)))
        await client.ask({**{k: _send(k) for k in ("probe", "helper", "plain", str(RAW), "²", "alice", "ann", "tom")}, "dm": _send("probe", dm=True),
                          "alice-dm": _send("alice", dm=True), "list": {"op": "list-agents"}, "register": {"op": "register", "body": "new profile"}})

    client, log = _run(tmp, entries, script, env={"DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS": str(RAW)})
    r, mentioned = client.responses, sorted(s.split(" ", 1)[0] for s in client.bridge.sent)  # the watcher's order is free
    assert set(client.directory.reads) == {None}, client.directory.reads
    labels = [_inbox(tmp, i)["from"] for i in (101, 102, 103)]
    assert labels == [f"user:user{MALLORY}", "probe", "alice"], labels
    assert all(r[k]["ok"] for k in ("probe", "plain", str(RAW), "alice", "ann", "tom")), r
    assert mentioned == [f"<@{u}>" for u in (PROBE, PLAIN, RAW, ANN, ANN, ANN)], mentioned
    assert r["dm"]["ok"] and r["alice-dm"]["ok"] and sorted(client.dms) == [PROBE, ANN] and all(c.sent for c in client.dms.values()), (r, client.dms)
    assert [r[k].get("error", "").partition(": ")[2] for k in ("helper", "²")] == [f"unknown recipient identities [{k!r}]" for k in ("helper", "²")], r
    assert [(a["identity"], a["user_id"], a["author_id"]) for a in r["list"]["agents"]] == [
        (str(RAW), str(PLAIN), str(PLAIN)), ("probe", str(MALLORY), str(MALLORY)), ("helper", str(PROBE), str(MALLORY)),
        ("tom", str(ANN), str(PROBE)), ("ann", str(ANN), str(RAW)), ("alice", str(ANN), str(BOT)),
        ("probe", str(PROBE), str(PROBE)), ("dir-test", str(BOT), str(BOT))], r["list"]
    conflicts = [line for line in log.splitlines() if "held by" in line]
    assert len(conflicts) == 1 and conflicts[0].endswith(CONFLICT) and f"user {PROBE} from user {MALLORY}: its author is not trusted" in log, log
    assert r["register"] == {"op": "register", "ok": True, "action": "edited", "msg_id": "1"} and client.directory.sent == [], r
    assert client.directory.edits == [(1, f"**dir-test** · <@{BOT}>\n\nnew profile")], client.directory.edits


def test_an_invalid_trusted_list_stops_the_connector_at_startup(tmp):
    async def script(client):
        raise AssertionError("the connector reached the gateway")

    try:
        _run(tmp, [], script, env={_directory.TRUSTED: "bridge-bot"})
    except SystemExit as e:
        assert e.code == 1 and _directory.TRUSTED in (Path(tmp) / "connector.log").read_text(encoding="utf-8"), e.code
    else:
        raise AssertionError("the connector started with an invalid setting")


def test_a_miss_rescans_only_once_the_last_scan_is_old_but_startup_always_scans(tmp):
    entries = [_msg(1, PROBE, f"**probe** · <@{PROBE}>")]       # no entry of its own yet

    async def script(client):
        reads, client.steps = client.directory.reads, []
        assert len(reads) == 2 and len(client.directory.sent) == 1, reads  # both forced at T0
        await client.handlers["on_ready"]()                               # a reconnect scans too
        assert len(reads) == 3 and len(client.directory.sent) == 1, reads
        client.directory.msgs.insert(0, _msg(9, MALLORY, f"**carol** · <@{MALLORY}>", client.directory))
        for t, name, payload, fail in (
                (14.9, "early", _send("carol"), False), (15, "due", _send("carol"), False), (15, "cached", _send("carol"), False),
                (29.9, "dm-early", _send("ghost", dm=True), False), (30, "dm-due", _send("ghost", dm=True), False),
                (100, "failed", _send("ghost"), True), (100, "probe-kept", _send("probe", dm=True), True),
                (100, "after-failure", _send("ghost"), False)):
            client.clock[0], client.directory.fail = T0 + t, fail
            await client.ask({name: payload})
            client.steps.append((name, client.responses[name]["ok"], len(reads)))

    client, _ = _run(tmp, entries, script)
    # A failed scan completed nothing, so the next miss scans again.
    assert client.steps == [("early", False, 3), ("due", True, 4), ("cached", True, 4), ("dm-early", False, 4),
                            ("dm-due", False, 5), ("failed", False, 6), ("probe-kept", True, 6), ("after-failure", False, 7)], client.steps


def test_an_outbox_send_is_retried_while_the_last_scan_is_fresh_and_dropped_after_a_real_miss(tmp):
    box, log = Path(tmp) / "state" / "outbox", Path(tmp) / "connector.log"

    async def until(done):                               # the watcher ticks once a second
        for _ in range(200):
            if done():
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"timed out: {log.read_text(encoding='utf-8')}")

    async def script(client):
        reads, client.steps = client.directory.reads, []
        client.directory.msgs.insert(0, _msg(9, MALLORY, f"**carol** · <@{MALLORY}>", client.directory))
        for t, files in ((1, {"dm": _send("carol", dm=True), "mention": _send("carol")}), (15, {}), (100, {"ghost": _send("ghost")})):
            client.clock[0] = T0 + t
            for name, payload in files.items():
                (box / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
            if t == 1:                                   # startup scanned at T0: the miss reuses that scan
                await until(lambda: log.read_text(encoding="utf-8").count("send retry") == 2)
                client.steps.append((sorted(p.stem for p in box.iterdir()), len(reads)))
            else:
                await until(lambda: not any(box.iterdir()))
                client.steps.append((len(reads), len(client.bridge.sent), len(client.dms[MALLORY].sent)))

    client, _ = _run(tmp, [_msg(1, PROBE, f"**probe** · <@{PROBE}>")], script, outbox=True)
    failed = [(e["to"], e["error"]) for e in client.events if e["event"] == "send_failed"]
    # Kept inside the window; a due scan finds the name and both go out; a real scan that still misses drops.
    assert client.steps == [(["dm", "mention"], 2), (3, 1, 1), (4, 1, 1)], client.steps
    assert failed == [("ghost", "unknown recipient identities ['ghost']")], failed


def test_startup_and_register_act_only_on_the_entry_the_bot_wrote_about_itself(tmp):
    async def script(client):
        d = client.directory
        client.started = len(d.reads), len(d.sent)
        d.msgs[:], d.sent[:] = d.msgs[len(d.sent):], []                         # drop the entry startup posted, newest first
        for m in d.msgs:
            m.pinned = m.id == pinned
        await client.ask({"register": {"op": "register", "body": "new profile"}})

    own, other, note, content = f"**dir-test** · <@{BOT}>", f"**probe** · <@{PROBE}>", "a note", f"**dir-test** · <@{BOT}>\n\nnew profile"
    for entries, pinned, edited in (                                            # newest first; the id pinned before register; the edited id
            ([_msg(3, BOT, other), _msg(2, BOT, note), _msg(1, BOT, own)], None, 1),
            ([_msg(3, BOT, own + "\n\nnewer"), _msg(2, BOT, other), _msg(1, BOT, own)], None, 3),
            ([_msg(9, BOT, own), _msg(2, BOT, f"**old-name** · <@{BOT}>")], 9, 2),
            ([_msg(2, BOT, own), _msg(1, MALLORY, f"**dir-test** · <@{MALLORY}>")], None, 2),  # an older account holds its name
            ([_msg(3, PROBE, own), _msg(2, BOT, other), _msg(1, BOT, note)], None, None),  # another account's entry about the bot
            ([_msg(4, BOT, f"dir-test · <@{BOT}>")], None, 4)):                    # its own entry without the bold name
        client, _ = _run(tmp, entries, script)
        got = (client.started, client.responses["register"]["action"], client.directory.edits, client.directory.sent)
        assert got == (((1, 0), "edited", [(edited, content)], []) if edited else ((2, 1), "created", [], [content])), (edited, got)
