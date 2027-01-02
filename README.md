# discord-mailbox

File-backed Discord mailbox and connector used by autonomous agents.

## Install

Needs Python 3.14 or newer: `python3 --version` prints yours. Where `python3`
is older, install a newer one and write its name, such as `python3.14`, in the
`venv` line below.

Not on PyPI. Every release publishes the wheel with a `SHA256SUMS` file beside
it. These commands download the latest release, which needs no GitHub account,
and install it into a virtual environment, `~/discord-mailbox`:

```sh
latest=https://github.com/Nitjsefnie-Harness-Commons/discord-mailbox/releases/latest/download
curl -fLO "$latest/SHA256SUMS"
wheel=$(awk '{print $2}' SHA256SUMS)
curl -fLO "$latest/$wheel"
sha256sum -c SHA256SUMS
python3 -m venv ~/discord-mailbox
~/discord-mailbox/bin/pip install "./$wheel"
. ~/discord-mailbox/bin/activate
discord-mb --help
```

The check proves that the wheel downloaded intact. It does not prove who or
what built it: the same job publishes both files, and there is no build
attestation.

The `activate` line puts `discord-mb` on the current shell's path: repeat it in
each new shell, or run `~/discord-mailbox/bin/discord-mb`.

To update, run the block again and restart each connector. To remove the
package, run `rm -r ~/discord-mailbox`;
[Removing an installation](#removing-an-installation) lists what else to
delete.

## Running a connector

### Bot

1. In the [Discord Developer Portal](https://discord.com/developers/applications),
   create an application. On its **Bot** page, under **Token**, **Reset Token**
   shows a new bot token. Discord shows it only once.
2. On the same page, under **Privileged Gateway Intents**, turn on the
   `GUILD_MEMBERS` and `MESSAGE_CONTENT` intents. The connector asks for both
   (discord.py's `members` and `message_content`); without them Discord closes
   the connection and the connector exits 1 with a line that names both.
   `setup` needs neither.
3. On the **Installation** page, add the `bot` scope under **Guild Install**,
   select the permissions below, open the **Install Link** and add the bot to
   your server.

Each permission, by its discord.py name, with every operation that needs it:

| Permission | Needed for |
| --- | --- |
| `view_channel` | every channel the bot reads or writes |
| `read_message_history` | every read of messages already in a channel: the directory and attachments channel reads, `conversation`, `move`, `forum list --archived`, `pins list` and `context`; every command that names a message by id (`pins pin` and `unpin`, `message edit`, `delete`, `reactions`, `react` and `unreact`, `attachments download`, `send --reply-to`); the ✅ receipt; and, for each delivered message, its channel's pins, its forum's pinned posts and the messages it links to or replies to |
| `send_messages` | `send`, `register` and the directory entry the connector posts at startup, `attachments upload`, `forum create`, `move`, and `thread unarchive` of a thread that is not locked |
| `send_messages_in_threads` | `send`, `attachments upload` and `move` into a thread or forum post, including the post a `move` into a forum creates |
| `attach_files` | `send --attach`, `attachments upload`, and `move` of a message with attachments |
| `add_reactions` | the ✅ receipt and `message react`, when nobody has reacted to the message with that emoji yet |
| `pin_messages` | `pins pin`, `pins unpin` and `send --pin` |
| `manage_messages` | `message delete` and `move` of a message another account wrote |
| `manage_channels` | `setup`, `channels create`, `channels delete` and `edit` of a channel or category, `topic set`, `forum tag-create` of a tag the forum does not have yet, and renaming the usage-board and lease voice channels |
| `manage_threads` | `forum delete` and `channels delete` of a thread, and every edit of a thread (`thread`, or `channels edit` given a thread) except renaming or archiving a thread the bot started and unarchiving a thread that is not locked |
| `create_expressions` | `emoji upload`, and `emoji delete` or `rename` of an emoji the bot uploaded |
| `manage_expressions` | `emoji delete` or `rename` of any other emoji |

`forum tag-create` reads the forum's tags from Discord just before it adds
one, and Discord's edit replaces the forum's whole tag list, so a tag someone
else adds between that read and the edit is lost.

### Server

When it connects, the connector looks up these channels and its broadcast
role by name. Its main server is the one with the bridge channel; when no
server has it, the connector takes the first server discord.py lists and logs
a `WARN` line. It logs a `WARN` line naming each channel or role it does not
find, and what needs one does not work until the connector looks again: at
each new gateway session (a restart, or a reconnect that cannot resume).
Make the broadcast role mentionable, so that a `send` to `all` notifies its
members. A `send` pings its recipients and nobody else its text mentions.
`send --mention-everyone` lets `@everyone` and `@here` ping too; it is the
only command that needs the `mention_everyone` permission, so give the bot
that permission only if you use it.

| What | Default name | Setting | `setup` creates it |
| --- | --- | --- | --- |
| Bridge text channel, the default for `send`, `conversation`, `topic` and `pins` | `agents` | `DISCORD_MAILBOX_DISCORD_MB_BRIDGE_CHANNEL` | no |
| Directory text channel ([Directory](#directory)) | `agent-directory` | `DISCORD_MAILBOX_DISCORD_MB_DIRECTORY_CHANNEL` | no |
| Attachments text channel | `attachments` | `DISCORD_MAILBOX_DISCORD_MB_ATTACHMENTS_CHANNEL` | yes |
| Broadcast role, mentioned by a `send` to `all` | `Claude Agents` | `DISCORD_MAILBOX_DISCORD_MB_BROADCAST_ROLE` | no |
| Category `setup` puts the attachments channel in | `Meta` | `DISCORD_MAILBOX_DISCORD_MB_META_CATEGORY` | no |

`discord-mb setup --token-file <path>` connects, works in the server the
connector uses (the one with a text channel named like the bridge channel; the
bot's only server when none has one), creates the attachments channel there
unless a text channel of that name exists, and exits: 0 once the channel
exists, 1 when it neither finds nor creates it. When the bot is in
several servers and none has the bridge channel, it creates nothing and says so:
create the bridge channel in the intended server and run it again. It puts the
channel in the category of that name (matched in any case), or at the top level
when there is none. Create the other channels and the role in Discord.

### Token

[Secrets off the command line](#secrets-off-the-command-line) lists where the
connector looks for its token, the token file
`~/.agent-bundle/discord/<identity>.token` last. `DISCORD_MAILBOX_DISCORD_TOKEN` is read from
the environment only, never from the settings files. Keep a token file
readable only by the user that runs the connector (mode 0600 on POSIX). The
token directory also decides whose directory entries for other users count
([Directory](#directory)).

### Settings

The channel and role names above, the delivery settings ([Delivery](#delivery))
and `DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS` (whose directory entries for
other users count: [Directory](#directory)) are read from the environment,
then from the settings files the Delivery section lists. A
connector reads them once, at startup, so a change takes effect at its next
start.

`DISCORD_MAILBOX_DISCORD_MB_USAGE_QUERY`, read from the environment only, is the path of the
`usage_query.py` script whose figures the connector writes into the names of a
server's usage-board voice channels, those whose names contain `claude`,
`kimi` or `codex`. In a server with at least one of them, the connector that
claims the current 5-minute update period for that server on its host also
keeps a lease in the name of a voice channel containing `claim`, when the
server has one: `claim · <identity>@<host> · <HH:MM>Z`, the identity and short
host name of the connector that publishes that server's board and the UTC time
it last renewed the lease. It renews its own lease once that is 10 minutes old
and takes over one that is 15 minutes old; while another connector's lease is
younger, it leaves the board alone. When the variable is unset or names no
file, the connector looks for that script in and beside the `discord_mb_lib`
package directory; without one it has no usage figures to show.

`DISCORD_MAILBOX_LOCK_ROOT`, read from the environment only, is the
connector's [lock root](#stores-and-retention) itself (default
`~/.discord-mailbox-log-locks/`). Set it where the home directory is read-only,
for example under a systemd unit with `ProtectHome=tmpfs`, to an absolute path
that does not exist yet inside an existing directory the connector's user can
write, such as `/var/lib/discord-mailbox/locks`. The connector creates it with
mode `0700` (on Windows, which has no POSIX permission bits, every supported
Python turns it into an access list for only the user, SYSTEM and
administrators); it does not create missing
parent directories. A path that already exists must be a real directory (not a
symlink or reparse point). On POSIX it must also be owned by the connector's
user with no group or other permissions, so a shared directory such as `/tmp`
is refused; Windows makes no owner or mode check. A relative path is taken from
the working directory. When the connector cannot create or accept the path, it
exits at startup and names it.

`DISCORD_MAILBOX_DISCORD_MB_PORTABLE_PUBLICATION` exists for the test suite and
CI; leave it unset.

### Starting and stopping

```sh
discord-mb connector example-agent
```

The connector runs in the foreground, one per identity: a second one for the
same identity exits 1. It writes its JSON event stream to stdout and its log to
stderr and to `<temp>/discord-mailbox/<identity>/connector.log` (`--log`
changes the file). A `connected as` log line, or `connected` in
`connector.state` ([Local records](#local-records)), shows it is up.

With `--claude-pid <pid>` it exits once that process has ended, checking every
5 seconds after it first connects. Without it, the connector looks among its
parent processes for the harness CLI that `--flavor` names (`claude` by
default) and watches the first it finds; when it finds none it logs
`connector will run until killed`. Outside a harness, stop it with Ctrl-C, or
end the process whose PID is in `<temp>/discord-mailbox/<identity>/connector.pid`;
the next start for that identity replaces a `connector.pid` a killed
connector left.

### A message from one agent to another

`alice` and `bob` each have a bot and a running connector. `alice` sends:

```console
$ discord-mb send alice bob "Build is green" "Every test passes on main."
[12:00:00] Queued for bob: Build is green
```

`alice`'s connector posts it in the bridge channel, and `bob`'s connector
prints one line, wrapped here:

```json
{"event": "message", "source": "live", "created": "2026-01-01T12:00:01+00:00",
 "from": "alice", "from_user_id": "940000000000000002", "from_registered": true,
 "to": "bob", "subject": "Build is green", "msg_id": "1455000000000000001",
 "path": "/tmp/discord-mailbox/bob/inbox/1455000000000000001.json"}
```

The file at `path` is the inbox record, with the text in `body` and the
channel, author and reply context beside it. The `subject` of a message not
sent with `send` is its first line that holds more than mentions.

`send` only queues: the message waits until the sender's connector runs, and
while none does, the `Queued for` line ends in `(not sent yet: it waits until a
connector for 'alice' runs)`. `send --wait` returns once the message is posted
and prints its id, or exits 1 with the error.

### Rotating the token

1. On the application's **Bot** page, **Reset Token** shows a new token.
2. Replace the old token in every `--token` value, token file, `--token-file`
   file and `DISCORD_MAILBOX_DISCORD_TOKEN` that holds it: each identity has its own token file.
3. Restart every connector that runs as this bot. A connector reads its token
   once, at startup, and keeps the one it started with. `setup` reads the
   token each time it runs, and no other command uses it.

## Delivery

A connector delivers a DM to the bot, a message that mentions the bot, a role
the bot has or the broadcast role, a reply to one of the bot's messages (with its reply ping on or
off), and a continuation frame (`**[sender→recipients]** subject
(k/n)`, k ≥ 2) addressed to its identity, to the bot's user id or to `all`. Delivering means an inbox
file, a `message` event and a ✅ reaction. A message a gate below refuses gets
none of the three and is logged in the connector log (a capped sender at most
once per window); one the member gate refuses gets a ❎ reaction instead. When more than one gate refuses it, the log line names the
first.

A channel's messages are delivered one at a time, in the order they arrive.
After a start they wait until the directory is read, so that a known sender is
recognized. When the inbox file cannot be written, on a full disk for example,
the connector emits one `message_not_stored` event with the message's `msg_id`,
`from` and the `error`, tries again every 5 seconds and delivers the message
once it is stored; the channel's later messages wait for it.

Discord replays nothing sent while the connector had no session: while it was
stopped, or before a reconnect that started a new session. Once connected
again, the connector reads each DM channel it has delivered a message from or
the bot wrote to first, from the last delivered message or the bot's first one
on, and delivers every message without its own ✅ or
❎; the gates judge each as it is read. It keeps that position outside the temp
directory, in the [lock root](#stores-and-retention), so a reboot that empties
the temp directory loses no DM. An identity's first start that keeps positions
also opens the DM channel of every registered user who is not a bot, which
sends nothing, and reads one with no position from its newest ✅ or ❎ on, or
else from the bot's first message on. DMs that arrive meanwhile are delivered
after them. It reads no other channel: a mention or
a reply in a server, or a first DM from a user, sent meanwhile is found only
with `conversation`.

When nobody reads the connector's output any more, because its session died,
the connector stops at the next message it cannot announce. A DM keeps no
inbox record then, and the identity's next connector delivers it; a server
message keeps its record, without a ✅, and is not announced again.

A continuation frame is delivered only when its author is registered (it
holds a directory name, below) or is the author of chunk 1 of the same train as
this connector delivered it. A train is the channel plus chunk 1's
`**[sender→recipients]**` header and subject. The connector remembers the
chunk 1 authors of the last 256 trains. When chunk 1 was not seen, or two
different authors posted a chunk 1 for the train, only the registered test
applies.

Four optional settings, read from the environment, then the `env` block of
`~/.agent-bundle/settings.local.json`, `~/.agent-bundle/settings.json`, and
the legacy `~/.claude` settings files (an empty value counts as unset). With
none set, delivery is unchanged. An invalid value stops the connector at
startup with a log line naming the setting.

| Setting | Value | Effect |
| --- | --- | --- |
| `DISCORD_MAILBOX_ALLOWED_USER_IDS` | comma-separated Discord user ids | With either allow-list set, a message is delivered only when its author is in this list **or** its guild is in the guild list. A DM has no guild, so it passes only by this list. |
| `DISCORD_MAILBOX_ALLOWED_GUILD_IDS` | comma-separated Discord guild ids | See above. |
| `DISCORD_MAILBOX_SENDER_RATE_LIMIT` | `<count>/<seconds>`, both positive integers | At most `count` deliveries per author in any trailing `seconds` window; every chunk of a long send is one delivery. A message over the cap is refused and logged at most once per sender per window. |
| `DISCORD_MAILBOX_GATED_GUILDS` | `<guild id>:<user id>,<user id>` entries separated by `;`; a guild with nothing after its `:` allows none of its members | A message whose author is a member of a listed guild and is not in that guild's user ids is refused wherever it was written: in that guild, in a DM or in another guild. It gets a ❎ reaction instead of ✅, and the connector logs its author's id and the first 60 characters of its body, each run of whitespace read as one space. The guild a message was written in is judged first, with no lookup: its author is taken to be a member. Then each other listed guild whose ids lack the author is asked in turn with a member fetch, until one refuses; an answer is reused for less than 5 minutes. A lookup that fails with anything other than "not a member", takes over 10 seconds, or asks a guild the bot is not in judges nothing: it is logged, and that guild does not refuse the message. One author's messages are judged one at a time, in arrival order, so a message waits for the lookups of that author's earlier ones. |

The allow-lists, the member gate and the cap also apply to an extension's
`ctx.deliver`, which returns `None` for a refused message. The continuation
rule does not: an extension relay is not routed by its frame. A message is
delivered only when every gate passes it. The allow-lists and the
continuation rule judge first, then the member gate, then the cap, so a
message an earlier gate refuses gets no reaction and no lookup, and a
refused message does not count against the cap.

The connector fetches at most 5 distinct Discord message links per delivered
message. The inbox record's `linked_messages` still lists every distinct link; each one
past the fifth carries `msg_id`, `channel_id`, `url` and `not_fetched` (`over the
5-link cap`), and no fetch is made for it.

## Local records

A connector keeps a copy of each message it delivers in its identity's inbox,
`<temp>/discord-mailbox/<identity>/inbox/<msg_id>.json`. Shared by every
identity on the host, it also keeps copies of the messages it fetches, sends
or lists in `messages/<channel_id>/<msg_id>.json`, and of pinned messages in
`pins/<channel_id>/<msg_id>.json`. Nothing is pruned by age.

When a connector receives Discord's event for a deleted message, alone or in a
bulk delete, it removes that message's record from every identity's inbox on
the host and from `messages/` and `pins/`. When its own identity's inbox held
the message, it emits `{"event": "message_deleted", "msg_id": "…"}`, so the
session knows that there is nothing left to read. For a deleted thread or channel it
removes the records in `messages/<channel_id>/` and `pins/<channel_id>/`, then
those directories, and every inbox record whose `channel_id` is that id. A
deleted channel's threads are found through the inbox records'
`channel.parent_id`: each such record goes, and so do those threads'
`messages/` and `pins/` directories. A thread no inbox record names cannot be
traced to its channel, so its `messages/` and `pins/` records stay unless the
connector also receives that thread's deletion (discord.py reports one for
each of the channel's threads it still caches; an archived thread is not
cached). A deletion made while no connector runs is not followed.

`erase --user-id <id>` removes every inbox, `messages/` and
`pins/` record whose `from_user_id` is that Discord user id, for every
identity under this process's `<temp>/discord-mailbox`, and prints
`{"user_id": "<id>", "removed": <n>}` with the number of files removed. It
needs no identity and no running connector. An id
that is not all ASCII digits exits 2. With no `discord-mailbox` directory it
prints `"removed": 0`. A `discord-mailbox` directory this user's mailbox did
not create (a symlink, another user's, open to other users, or without its
ownership marker) exits 1 with nothing removed. Inside the directory it never
follows a symlink: a linked identity, channel directory or record is left alone.

A control request the CLI writes to `<temp>/discord-mailbox/<identity>/inbox-metadata/`
and the connector's answer in `outbox-metadata/` are created readable and
writable only by the user that wrote them (mode 0600 on POSIX). The connector
removes its answers, and the temp files an interrupted write left there, once
they are 15 minutes old, at startup and on every pass of its request watcher,
so an answer no CLI collected outlives 15 minutes only while no connector for
that identity runs.

The connector keeps its gateway state in `<temp>/discord-mailbox/<identity>/connector.state`,
also mode 0600 on POSIX, as `{"pid": <connector pid>, "state": "<state>"}`:
`starting` from before it logs in until discord.py first runs `on_ready`,
`on_resumed` or `on_disconnect`, `connected` each time `on_ready` or
`on_resumed` runs, `disconnected` from each `on_disconnect` while it has no
gateway session (including while discord.py waits to retry), and `reconnecting`
from `on_connect` (a READY has arrived) after any earlier `on_ready` or
`on_disconnect`, until that session's `on_ready` runs. A state whose PID is
not a live connector for that identity means the connector is not running. A
control request that times out unclaimed names the state.

## Stores and retention

Every place the product keeps data, with what to treat as personal data or a
secret. `<temp>` is Python's temp directory: the first of `TMPDIR`, `TEMP` and
`TMP` that names a directory the user can create files in, otherwise the first
such platform default (`/tmp` first on POSIX). Whatever
cleans that directory on a host also removes what the product keeps there.

| Store | Location | Contents | Sensitivity | Kept until |
| --- | --- | --- | --- | --- |
| Inbox records ([Local records](#local-records)) | `<temp>/discord-mailbox/<identity>/inbox/` | each delivered message: body, attachment names and URLs, author id, username, display name, roles and label, channel and server names, and the pinned, replied-to, linked and forwarded messages around it | personal data | the message, its channel or its thread is deleted on Discord while a connector runs, with the exceptions [Local records](#local-records) lists, or `erase` removes it; never pruned by age |
| Message and pin caches ([Local records](#local-records)) | `<temp>/discord-mailbox/messages/` and `pins/`, shared by every identity | each message fetched, sent, listed or pinned: body, author id and label, attachments | personal data | as inbox records |
| Outbox | `<temp>/discord-mailbox/<identity>/outbox/` | each queued `send`: recipient, subject, body | personal data | the connector sends it or gives up on it; while no connector runs, it waits |
| Control requests and answers ([Local records](#local-records)) | `inbox-metadata/` and `outbox-metadata/` beside the inbox | each request's arguments and the connector's answer (`conversation` messages, for example) | personal data | a request until a connector takes it or its CLI withdraws it at its timeout; a CLI that is interrupted leaves it for the next connector to take; an answer until its CLI reads it or, while a connector runs, 15 minutes |
| Event stream | `<temp>/discord-mailbox/<identity>/events.<generation>.jsonl` | the connector's stdout events, which `leech` follows: each delivered message's sender label, user id, subject and record path | personal data | the active 2 MiB segment and the two before it; each connector start deletes its predecessor's |
| Connector log | `<temp>/discord-mailbox/<identity>/connector.log`, or the `--log` path, and its backups `.1` to `.3`; a missing log file the connector creates readable and writable only by the user that runs it (mode 0600 on POSIX) | the connector's log lines and discord.py's, including the user and message ids of refused deliveries, the first 60 characters of each message the member gate refuses, and the user ids and names of directory entries it ignores | personal data (user ids, message text) | 10 MiB per file, the active file and three backups; while a migration or rotation journal exists, on macOS, and on Linux where a start has neither an inode generation nor a file handle it can rely on (FUSE and XFS give none), also a hidden hard link to the active file (`.connector.log.<digest>.held.tmp`), which after a crash keeps the content of a log deleted or replaced since until its journal is finished or [step 4](#deleting-one-users-data) removes both |
| Leech log | `<temp>/discord-mailbox/<identity>/leech.log` and `leech.log.1` | each leech's status lines | none | 2 MiB per file, the active file and one backup |
| Process files | in `<temp>/discord-mailbox/<identity>/`: `connector.pid`, `connector.state`, `leeches/`, `status-plugin/` (a copy of the installed status plugin), and the `.lock` files beside `connector.pid` and each log | process ids, gateway state, the status plugin | none | `connector.pid` and `connector.state` are rewritten at each start, a leech's file is removed once it has exited, `status-plugin/` at each start and shutdown and when the plugin is removed or fails; the `.lock` files stay, except that a start removes a `.connector.pid.lock` it cannot open once its connector is gone |
| Root files | `<temp>/discord-mailbox/.agent-bundle-owner` and `.usage-status-gate-<server id>.json` | the directory's ownership marker; the last usage-board period claimed on this host | none | never pruned |
| Lock root | `~/.discord-mailbox-log-locks/`, or the directory `DISCORD_MAILBOX_LOCK_ROOT` names ([Settings](#settings)) | lock files, the connector log's random staging key and its SQLite authority file, and, while a log migration or rotation runs, its journal (log paths, sizes and hashes); from a background rotation's swap until its cleanup, also up to about 1 MiB of the connector log's newest lines, which a crash leaves there until a start of that log file finishes or drops the journal, or a start of a new file with the crashed file's inode number drops it, and for good if neither comes (a start tells such a file from the crashed one when it created the file itself, and by its inode generation on Linux x86-64, Arm64, i686, armv7l, riscv64, s390x and loongarch64 where the file system reports one, as ext4 does; where it has neither that nor a file handle it can rely on (macOS, FUSE and XFS give none), the hidden hard link in the connector log's row keeps the number from any other file; and another such handle on Linux (overlayfs gives one from Linux 6.6) or a later birth time (not later by whole quarter hours, as a time zone change makes FAT's local times) on macOS, on Linux where the file system records it (ext4, XFS, Btrfs, and overlayfs over them) and on Windows on a FAT or exFAT volume (for a name free for over 15 seconds) tells them apart unless the file is non-empty and holds a state the journal recorded for the crashed file; the start of the bytes an interrupted in-place publish was writing; while a log migration's in-place publish first writes a spare copy of those bytes at the larger of the file's old and new sizes, the old bytes with any zeros up to the copy and the copy's start after them, or the whole copy at the file's end; or, after an interrupted in-place rewrite that writes the newest lines over the file's start and cuts the file last, the file's size from before that rewrite and, at its end, the newest lines the rewrite had not yet reached); beside a crashed journal, an empty marker once a writer for another file at that log path started | as the connector log while it holds those lines (personal data: user ids), otherwise no personal data | never pruned |
| DM positions ([Delivery](#delivery)) | `<identity>.dm-positions.json` in the lock root | for each DM channel the connector delivered a message from, the bot wrote to first or the first start found, the channel id and the id of the message its next catch-up starts after; an entry `0` once that first search is done | Discord ids | never pruned; one entry per DM channel, rewritten as messages are delivered |
| Extension registry ([Extensions](#extensions)) | `~/.agent-bundle/discord/extensions/<identity>.json` | the registered extension's path, the date of the last daily heartbeat, and whatever the extension saves with `ctx.save()` | whatever the extension saves | never pruned |
| Token files ([Token](#token)) | `~/.agent-bundle/discord/<identity>.token` | the bot token | secret | the operator writes and deletes them; the product only reads them |
| Settings files ([Settings](#settings)) | the `env` blocks of the settings files [Delivery](#delivery) lists | channel and role names, allowed user and server ids, trusted user ids | Discord ids | the operator writes and deletes them; the product only reads them |
| Downloaded attachments ([Attachments](#attachments)) | the `attachments download` destination | the files | as their content | never pruned |

On Discord, the product writes:

| What | Where | Contents | Sensitivity | Written | Kept until |
| --- | --- | --- | --- | --- | --- |
| Directory entry ([Directory](#directory)) | directory channel | `**<identity>** · <@bot user id>`, then the host's `sys.platform`, the Python version and the local start time; `register` replaces all of it after the first line | host details | at connector startup when the bot has no entry about itself there; by `register` | deleted |
| Receipts ([Delivery](#delivery)) | each delivered message | a ✅ reaction | none | at each delivery | the message is deleted or `message unreact` removes it |
| Usage board and lease ([Settings](#settings)) | voice channel names in a server with a usage board | usage figures; `claim · <identity>@<host> · <HH:MM>Z` | host name | when a figure or the lease changes, at most once per 5-minute period | the next rename, or the channel is deleted |
| Presence | the bot's status | the text the installed status plugin sets | what the plugin shows | while the plugin runs | the plugin is removed or fails; after its `run()` returns, the last text stays until the connector stops |
| What a command creates | the channel or server the command names | messages and files (`send`, `attachments upload`, `move`), forum posts, forum tags (`forum tag-create`), pins, reactions, topics, channels and categories (`setup`, `channels create`), emoji | personal data when the content is | by that command | deleted |
| Audit-log reasons | the server's audit log | the reason on each logged change: `… by <identity>` for a command's change (`pinned via discord_mb by <identity>`, `pinned on send by <identity>`), `discord_mb.py setup`, `usage status lease`, `usage status refresh` | the identity name | by that change | 45 days, by Discord; no command removes an entry |

The product deletes on Discord only through `message delete`, `move`,
`forum delete`, `channels delete` and `emoji delete`, and undoes a pin or a
reaction only through `pins unpin`, `thread unpin` (a forum post) and
`message unreact`.

### Deleting one user's data

`erase --user-id` ([Local records](#local-records)) removes only the records
that user wrote, under the `<temp>` of the process that runs it. For the rest:

1. While a connector runs, delete on Discord what that user posted that the
   product reads, and any message, theirs or a bot's, you are asked to remove.
   - Directory entries: the `list-agents <identity> --json` entries whose
     `author_id` is their id, and those other accounts wrote whose `user_id`
     is their id.
   - Their DMs with the bot: `conversation <identity> 100 --dm <user id> --json`,
     100 messages a page (`--before` pages back).

   Each carries its `msg_id`: delete it with
   `discord-mb message <identity> delete <msg_id> --channel <channel>`
   (`directory` or a channel id; for a DM, the `channel_id` in
   that message's `conversation --dm` record, since the user's id is not a
   channel id). Deleting another account's message in a server channel needs
   `manage_messages` ([Bot](#bot)); Discord grants that permission in server
   channels only, so in a DM the bot deletes its own messages and only the
   user can delete theirs. Every running connector that receives a deletion
   removes that message's local records on its host. The server's audit log
   keeps its entries for 45 days whatever you delete.
2. Run `discord-mb erase --user-id <id>` on every host that runs a connector,
   as each connector's user and with that connector's `TMPDIR`, `TEMP` and
   `TMP`, so it works on that connector's `<temp>`. Run with another `<temp>`,
   it never sees that connector's records, and with no `discord-mailbox`
   directory there it prints `"removed": 0`.
3. `erase` leaves the user in records other authors wrote: their label in the
   `reply_to`, `linked_messages` and `pinned_messages` summaries, a forwarded
   copy of their message (which names no author), and their words in another
   message's body. It also leaves the outbox and control files, where a queued
   `send` or a request an interrupted CLI left behind can name them. Search the
   `inbox/`, `messages/`, `pins/`, `outbox/`, `inbox-metadata/` and
   `outbox-metadata/` files for their user id, username, directory names and
   the text in question, and delete the files you need to, together with any
   of their attachments `attachments download` saved.
4. Their user id stays in the event stream and the connector log, and the
   start of each message of theirs the member gate refused stays in the
   connector log, until the limits above drop them. To remove them now, stop the connector, delete its
   `events.*.jsonl` files, its `connector.log*` files and the hidden
   `.connector.log.*.tmp` and `..connector.log.*.tmp` files beside them (or its
   `--log` file, that file's `.1` to `.3` backups and its hidden `.<name>.*.tmp`
   and `..<name>.*.tmp` files), and what a crash leaves in the
   [lock root](#stores-and-retention): each `<digest>.rotate.json`
   or `<digest>.migrate.json` journal whose first line names that log in `root`
   and `log_name`, with every file beside it named `<digest>.rotate.*` or
   `<digest>.migrate.*`, such as the `.swap` record of the log's newest lines
   and the empty `.superseded` marker. Take the entry of their DM channel (the
   `channel_id` of step 1) out of `<identity>.dm-positions.json` there. Then
   start the connector again: a start creates its event stream and log afresh.
5. Remove their id from `DISCORD_MAILBOX_ALLOWED_USER_IDS`,
   `DISCORD_MAILBOX_GATED_GUILDS`,
   `DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS` (or its old name
   `DISCORD_MAILBOX_CREDS_TRUSTED_USER_IDS`) and what an extension saved in
   its registry file, then restart the connector so it reads the change.

### Removing an installation

1. While the connectors still run, delete on Discord what the product created:
   each bot's directory entry (`list-agents <identity> --json` entries whose
   `author_id` is the bot), and the messages, forum
   posts, channels and emoji the agents made, with `message delete`,
   `forum delete`, `channels delete` and `emoji delete`. When nothing else uses
   them, delete the channels `setup` created and those you created for the bot,
   usage-board and lease channels included, with
   `channels <identity> delete --channel <name or id>`. On messages and
   channels you keep, the ✅ receipts, reactions, pins and topics the bot left
   stay until you undo them with `message unreact`, `pins unpin`,
   `thread unpin` and `topic set`. Delete the broadcast
   role in Discord: no command removes a role. Delete, in each forum's
   settings in Discord, the tags `forum tag-create` made, for the same
   reason, unless their forum is deleted anyway. The audit-log entries naming
   each identity stay for Discord's 45 days.
2. Stop every connector ([Starting and stopping](#starting-and-stopping)); a
   leech exits when its connector stops.
3. On every host, for each user that ran a connector and each `<temp>` its
   connectors used, delete `<temp>/discord-mailbox/`, each `--log` file with
   its `.1` to `.3` backups, its hidden `.<name>.*.tmp` and `..<name>.*.tmp`
   files and the `.lock` files beside them, `~/.discord-mailbox-log-locks/`
   (or the directory `DISCORD_MAILBOX_LOCK_ROOT` names),
   each `~/.agent-bundle/discord/<identity>.token`,
   `~/.agent-bundle/discord/extensions/<identity>.json`, the product's keys in
   the settings files, and the files `attachments download` saved.
4. Remove the package: `rm -r ~/discord-mailbox` for the environment
   [Install](#install) makes, `pip uninstall discord-mailbox` in any other.
5. Remove the bot from each server and reset its token
   ([Rotating the token](#rotating-the-token), step 1).

## Directory

Each unpinned message in the directory channel that mentions a user and names
an identity (`**name** · <@id>`, as the connector posts it) is an entry. An
entry counts when the mentioned user wrote it, or when a trusted account did:
this connector's own account, every bot whose token file is in the token
directory (`~/.agent-bundle/discord/*.token`, read once at connector startup),
and the accounts listed in `DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS`
(comma-separated Discord user ids, read like the delivery settings; an empty
value counts as unset, and while it is unset the old name
`DISCORD_MAILBOX_CREDS_TRUSTED_USER_IDS` is read instead; an invalid value,
whichever name it is read from, stops the connector at startup with a log line
naming `DISCORD_MAILBOX_DIRECTORY_TRUSTED_USER_IDS`). That is how an operator
names a person who posts no entry. Trust goes by the author's Discord user id,
never a name. A token's first dot-separated segment encodes its bot's user id;
a token file it cannot be decoded from is skipped, with a connector log line
naming the file. An entry any other account wrote for another user names no
one, with a connector log line naming the identity, both user ids and that its
author is not trusted. When several entries that count name one identity, the
oldest keeps the name, whoever wrote it; each later one for another account is
ignored, with a connector log line naming the identity and both user ids. So
no account can take a name another account holds, and an untrusted member
names only themselves. Those names are what `send`, `send --dm`, a `move` to a
DM and `conversation --dm` resolve, and what the `from` and
`author_identities` fields show. `list-agents` still lists every entry, with
its `user_id` and `author_id`. Any message a trusted account posts there that
mentions a user and names an identity binds like an entry, a
`send --channel directory` frame (`<@id> **[a→b]** subject`) or a listed
member's `<@id> **heads up**` included, so keep other messages out of the
directory channel.

An account that holds several names is labelled with its oldest bound name.
A name beginning with `user:` (any case) is never bound, and neither is a name
made only of ASCII digits, which reads as a user id. An all-digit `send --dm`,
`conversation --dm` or DM `move` argument, and each all-digit `send`
recipient, is always taken as that Discord user id, whatever the directory
holds.

A sender's label is a directory name or, when its account holds none,
`user:<username>`. The `message` event and the inbox record both carry
`from` (that label) and `from_user_id` (the Discord id as a string). The
event also carries `from_registered`, `true` when the account holds at least
one name, which is exactly when the record's `author_identities` is not
empty: `from`, `from_registered` and `author_identities` all come from one
read of the directory, taken before the message's context is resolved.
"Registered" means "holds a directory name", not "verified": the directory
accepts any account's own entry, and a trusted account's entry for any user,
so check `from_user_id` where who is asking matters. The `conversation`,
`attachments list`, `pins list` and `move`
answers, cached messages and the pins in an inbox record use the same label.

Every read sees the whole channel, however old the entry. `register` edits
the newest unpinned entry the connector wrote there that mentions its own
account, and posts a new one when there is none; an entry the connector wrote
for another user, or a message that is no entry, is left as it is. Startup
posts an entry only when the connector has no entry about itself. The
connector reads the channel at startup; a name it cannot resolve rereads it
only when the last completed read is at least 15 seconds old. A `send` or
`send --dm` to a name registered within that window is kept in the outbox and
retried every second until the window passes, then dropped as unknown if the
reread still misses; `send --wait`, `conversation --dm` and a `move` to a DM
answer an unknown-identity error, so a name registered in the last 15 seconds
may need a retry for those.

## Conversation

`conversation --grep PATTERN` is applied by the CLI to the messages the
connector returns, against `content` and `content_rendered`, so a slow pattern
stalls only the CLI that passed it. An invalid pattern exits 2 before any
request is sent. A connector refuses a request that still carries `grep` (an
older CLI) with an error, never an unfiltered list.

## Attachments

`attachments download` saves each attachment directly inside the destination
directory, under the last component of its file name, with `/` and `\` both
taken as separators. An attachment is not written when that name is empty,
`.` or `..`, when its path cannot be resolved (a symlink loop already there,
for example) or does not resolve to a path inside the
destination directory (through a symlink already there, for example), when a
directory already has that name, or when an earlier attachment on the
same message took the same name or was saved to the same file (`A.txt` and
`a.txt` on a case-insensitive filesystem). The answer lists each such
attachment under `skipped` with its original `filename` and a `reason`, the
CLI prints a `skipped:` line for it on stderr, and the message's other
attachments are still saved; with nothing saved the CLI exits 2. A file
already at the target is overwritten. A `--rename` name applies only to a
message with one attachment and is used as given, without this reduction.

## Extensions

On POSIX, `extension <identity> set` and the connector's startup reload of the
registered extension refuse a module when other users can write to it, to its
directory (as named or with symlinks resolved), to its `__pycache__` directory
or to its cached `.pyc`, or when any of these is owned by a user other than
this one or root. A refused `set` leaves any running extension loaded and
registers nothing, and the CLI prints the reason as an error. Either refusal's
reason is the `last_error` that `extension <identity> list` shows. A module
only group-writable in one of those places still loads: the `set` answer
carries a `warning` naming it, and so does the connector's load log line.

## Secrets off the command line

Another local user can read a running process's command line (on Linux,
from `/proc/<pid>/cmdline` unless `/proc` is mounted with `hidepid`), so every
secret has a source that keeps it off the command line:

- `setup --token-file PATH` and `connector --token-file PATH` read the bot
  token from a file, without its surrounding whitespace or a UTF-8 byte-order
  mark. A file that cannot be read or holds only whitespace exits 1 with an
  error naming the path, never its content.
- A token Discord refuses, such as a mistyped or reset one, exits 1 with an
  error naming the option, file or variable it came from, never the token.
- `connector` takes the first token it finds in `--token`, `--token-file`,
  `DISCORD_MAILBOX_DISCORD_TOKEN`, then `~/.agent-bundle/discord/<identity>.token`; `setup`
  takes the first of `--token`, `--token-file`, `DISCORD_MAILBOX_DISCORD_TOKEN`.

`--token` still works, and prints a one-line `warning:` on stderr. The
warning never goes to stdout, which carries the connector's event stream.

## Development

```sh
python3 -m pytest -n auto tests/                                 # the suite
git ls-files -co --exclude-standard '*.py' | xargs pylint        # lint
git ls-files -co --exclude-standard '*.py' | xargs pycodestyle   # lint
pyright                                                          # types
for m in .github/workflows/requirements-*.txt; do
  pip-audit --disable-pip -r "$m"                                # audit
done
actionlint .github/workflows/*.yml && zizmor .github/workflows/  # workflows
```

The workflow lint needs the actionlint build the `actionlint` workflow
installs, Nitjsefnie-OSC/actionlint v1.7.12-queue.3, for `queue: max` in
`claim.yml` and the `$/` calls to the pull request guard.

`pip install --require-hashes -r .github/workflows/requirements-dev.txt`
gets pytest, pylint, pycodestyle, pyright, coverage, pip-audit and zizmor at
their pinned versions, but not actionlint. The suite and pyright also need
the runtime lock, installed by a second command:
`pip install --require-hashes -r .github/workflows/requirements-runtime.txt`.

Name a new module in `.gitignore` first: that file is deny-by-default and
hides the module from `git ls-files -co --exclude-standard` until then. Once
named, the module is untracked until you stage it, so keep the `-co`: with a
bare `git ls-files`, pylint would report a clean run over every file except
the one you just wrote.

Coverage:

```sh
python3 -m coverage run --parallel-mode --source=discord_mb_lib \
  -m pytest -n auto tests/
python3 -m coverage combine && python3 -m coverage report --precision=1
```

pytest as CI runs it, `-n auto` included — measuring a different
execution shape than CI runs would report coverage for a program nobody
executes. The pytest-xdist workers and the Python child processes the
tests start are measured too, one that ends in `os._exit` included
(`patch = ["subprocess", "_exit"]` in `pyproject.toml`, the patches CI
turns on). `--precision=1` prints the total to one decimal, as `report`
shows the figure it gates.

CI measures coverage through `Nitjsefnie-Actions/test-ratchet` in
`tests.yml`. `plan` splits `tests/**/test_*.py` into shards balanced by
the per-file times recorded in `.github/test-times.json`, or by file
size where none is recorded; each `suites` job runs one shard with
coverage of `discord_mb_lib` on one OS and Python; and `report`, which
runs after a failed shard too, merges the coverage of the passing shards
of the `ubuntu-latest-py3.15` cell and gates that figure against the
floor in `.github/ci-thresholds.json`. A pull request is gated by the
floor at its base or, where its own `.github/ci-thresholds.json` raises
the floor above the one at its merge base, by the higher of its floor
and the base's (`gate-raised-floors`). With
`records-only-rise` on, `report` also fails a pull request whose
`.github/ci-thresholds.json`, against the one at its merge base, lowers
or removes the coverage record, gives a new or changed `measured` a
floor below the one a raise would give it, raises or removes the `gap`
key, or adds a `hysteresis` key above 0; it checks a push to `main` the
same way against the previous tip. `report` comments on the pull request
with the figure, the floor and the coverage of the lines the pull
request adds. A fork's pull request runs with a token that cannot
comment, so `.github/workflows/test-ratchet-comment.yml` comments for it
once `tests` completes, and does the same for Dependabot's pull
requests. On a push to `main` whose coverage gate and records check
passed and whose every shard of every cell passed, `report` raises the
record when the figure is above the recorded `measured` (hysteresis 0):
`measured` becomes the figure and the floor the figure minus the `gap`
of 1.5, rounded down to one decimal, unless the old floor is higher. It
also records each file's run time in every cell in the times file: a
file new to the cell starts a list with it, a later time is appended
only when it lies more than 25% and more than 1 s outside the range of
the file's list, which keeps its 10 newest times, and a file the cell no
longer runs is dropped. It commits the changed files itself with the
deploy key of the `main-push` environment; when `main` has moved past
the measured commit it pushes nothing, and the next push to `main`
records again. Nothing in CI lowers the floor.

### CI

| Workflow | What it does |
| --- | --- |
| `tests` | `pytest -n auto` with coverage across 3 OSes × Python 3.14 and 3.15 through `Nitjsefnie-Actions/test-ratchet`: `plan` shards the suites, each `suites` job runs one shard on one OS and Python, and `report` gates one cell's coverage (see Coverage above); again on Linux on the portable publication path (`portable`) and on Python 3.14 with the lowest discord.py and psutil `pyproject.toml` admits (`floors`); the built wheel installed and started (`wheel`). |
| `lint` / `types` | pylint + pycodestyle, and pyright. |
| `codeql` | Security analysis of the Python package and the workflow files. Findings go to the Security tab, never the build. Weekly cron on top of push, because a query published today would otherwise only ever run against files touched after it shipped. |
| `audit` | `Nitjsefnie-Actions/dependency-audit`: `pip-audit` over every hash-pinned manifest in `.github/workflows/`, each of which pins the full transitive tree, and over the floors lock in `.github/floors/`, which pins old releases on purpose and feeds only the `floors` job. **Daily** cron: this answers "is a version we froze months ago still safe", and that answer changes with no commit here to hang it on. |
| `actionlint` | `actionlint` + `zizmor` over the workflow YAML. A broken workflow does not go red, it silently stops running. |
| `perf` | `scripts/ci/perf_gate.py`: callgrind instruction counts of named workloads against `.github/perf-budget.json`. |
| `open pull request` | Called by each workflow above but `audit`. On a push to the head of an open pull request that GitHub reports mergeable, their jobs skip: that pull request's run gates the same commit. A conflicted pull request gets no run of its own, so its pushes run the gates. |
| `pr gate` | `Nitjsefnie-Actions/pr-gate`: the pull-request description against `.github/PULL_REQUEST_TEMPLATE.md`, every issue it closes assigned to its author, Conventional Commits subjects, and every commit's author and committer attributable to the pull-request author. |
| `claim` | `Nitjsefnie-Actions/claim`: `/claim`, `/unclaim` and `/release` on an issue assign and unassign the commenter. |
| `pin test screen` | `Nitjsefnie-Actions/pin-guard`: comments on test lines that assert a pinned dependency version, tag, SHA or digest. |
| `comment share` | `Nitjsefnie-Actions/comment-ratchet`: a pull request may not raise a tracked file's comment share above 15%, or above its record in `.github/comment-share.json`. |
| `size baseline` | `Nitjsefnie-Actions/size-ratchet`: per-file line ceilings and the `tests/` line total, recorded in `.github/size-baseline.json`. |
| `tag` | Watches `discord_mb_lib/core.py`. When a push to `main` or a dispatch names a commit on `main` whose version is a plain `X.Y.Z` with no tag yet, a read-only job reads that version from the built package; a write-scoped job that runs no repository code then waits for the commit's other push and pull-request checks, creates the annotated tag `v<version>` through the API and dispatches `release`. When the tag already exists, a push that left `__version__` alone skips the write job and anything else fails. |
| `release` | Fires on that tag. Read-only jobs run every suite and build the wheel with the tagged commit's timestamp, so a rebuild gives the same bytes, and refuse a tag that is not `v` plus the wheel's version. A write-scoped job that runs no repository code then waits for the commit's other push and pull-request checks, checks the wheel against the build's `SHA256SUMS` and publishes both. A published asset never changes: on an existing release it uploads only missing assets, and fails without uploading if one already there differs. |

**`perf` counts work, not time.** It runs each named workload in
`scripts/ci/perf_workloads.py` under callgrind and counts its
instructions minus those of a run that only starts up and imports what
the workload needs. Wall-clock speed is not gated. Budgets live in
`.github/perf-budget.json`. A pull request fails when its counts were
measured on another Python than the budget records, when a workload
measures above budget × (1 + tolerance), when a budgeted workload is
missing or fails to measure, and when a measured workload has no budget
(unless the pull request removes a workload gone from the tree, as
below). Each push to `main` lowers a budget whose workload got cheaper
by more than the
tolerance, seeds an entry at its count for each measured workload that
has none, and commits the budget through `ratchet-push.yml`. In a pull
request, every commit that changes the budget file changes nothing else
(a merge commit changes only the files that differ from every parent),
and every raise of the head budget over the base is admitted by a
`Perf-Budget-Raise:` trailer of one of those commits. A value names a
raise: each raised or added workload by its name and a raised tolerance
as `tolerance`; a named raise is admitted only when the pull request
holds a `feat` commit. A raise not admitted fails, and its workload is
judged at the lower of the base and head budgets. Dropping an entry is
no raise and needs no trailer: it is a removal, which passes for one of
two reasons. Either the workload is gone from the tree (the counts list
it nowhere), and its row reads `removed: gone from the tree`; a pull
request with such a removal also passes each measured workload that has
an entry in neither budget (a rename, split or merge successor) as
`pending seed`, for the push to `main` to seed. Or its old number is no
longer comparable: the workload is still measured and the pull request
changes the measurement (its net diff changes
`scripts/ci/perf_workloads.py`, `scripts/ci/perf_gate.py` or
`.github/workflows/perf.yml`, which a file changed and changed back does
not; the head budget records another Python than the base; or it records
the environment the counts were measured on where the base records
another or none), and its row reads `removed: measurement changed`; the
pull request's report carries its before and after numbers measured on
the same tree. A drop of a workload still measured with no such change
fails as `removed: breach`, since a breach is never a reason to remove
an entry, and a dropped workload that fails to measure fails as
`failed to measure`. A changed Python is admitted only when the head
budget keeps no entry of the base, and is refused while any entry is
left, whatever the trailers say. The gate prints each removal with its
reason and the base budget, for the pull request's report to name and
its reviewer to check. A pull request that seeds the budget file,
against a base without one, is exempt from every rule that compares the
head budget with the base.

**Releasing = bumping `__version__`.** `tag` creates the tag, `release`
publishes from it. Nothing bumps the version automatically: deciding
patch-vs-minor is a judgement about what changed.

**Actions are hash-pinned**, with the version in a trailing comment. Do
not "tidy" one back to `@v4`: a tag is a moving pointer, and these jobs
run with a repository token. Dependabot keeps the hashes current.

**`.gitignore` is deny-by-default**: `*` first, then each shipped path
named back. `build/`, `dist/` and `*.egg-info/` need no rules at all —
they are simply never named back. A new file of an unlisted type is
invisible to git and will NOT appear in `git status`;
`git check-ignore -v <path>` names the rule hiding it. Never "fix" it by
loosening the leading `*`.

**The comment-share and size records** are kept by their actions.
Per-file records are never raised; the `tests/` tree budget rises only in a
pull request carrying a `feat` commit. With the deploy key of the `main-push`
environment, each push to `main` tightens `.github/comment-share.json` and
`.github/size-baseline.json` and commits any change itself. The adoption pull
request seeded `.github/comment-share.json` by running the action's tighten
over its own head
(`COMMENT_RATCHET_MODE=tighten GITHUB_WORKSPACE="$PWD" python3 -I
<comment-ratchet checkout>/run.py`); the first push to `main` seeded the size
records.
