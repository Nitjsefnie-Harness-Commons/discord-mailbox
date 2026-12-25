"""What another local user can rewrite is refused: an extension module by `extension set` and the
startup reload (a group-writable one loads with a warning), a temp entry by the ownership check. The
registry goes through a private temporary file into a private directory. A status plugin is a .py file."""
import errno
import os
import sys
import types
from importlib.util import cache_from_source
from pathlib import Path
from unittest import TestCase

import _gateway
import _util
from discord_mb_lib import _ext_trust, _temp_provenance, core

ME, OTHER, FD = 1000, 1001, "descriptor"


def _loaded(path):
    return any(getattr(mod, "__file__", None) == str(path) for mod in list(sys.modules.values()))


def _stats(table):
    """os.stat answering each path's (mode, uid) from `table`, a descriptor's from its FD entry; every other path is missing."""
    def stat_of(target):
        key = FD if isinstance(target, int) else Path(target)
        if table.get(key) is None:
            raise FileNotFoundError(target)
        return types.SimpleNamespace(st_mode=table[key][0], st_uid=table[key][1])
    return stat_of


def test_the_check_refuses_what_another_user_can_rewrite_and_warns_on_group_write(tmp):
    module, link, chain, through, loop, safe, hops = (Path(tmp) / name for name in ("ext.py", "links/ext.py", "safe/a.py", "hops/up/ext.py", "safe/loop.py", "safe", "hops"))
    cache = (pyc := Path(cache_from_source(str(module)))).parent     # where the import keeps its bytecode
    module.write_text("", encoding="utf-8")
    owned, world, group, owned_dir = (0o644, ME), (0o646, ME), (0o664, ME), (0o755, ME)
    rows = [  # (path, module stat, its directory's stat, every other path's stat, posix, outcome)
        (module, world, (0o755, ME), {}, True, (PermissionError, f"{module} is writable by other users")),
        (module, owned, (0o757, ME), {}, True, (PermissionError, f"{tmp} is writable by other users")),
        (module, (0o644, OTHER), (0o755, ME), {}, True, (PermissionError, f"{module} is owned by uid {OTHER}, not by this user or root")),
        (module, owned, (0o755, OTHER), {}, True, (PermissionError, f"{tmp} is owned by uid {OTHER}, not by this user or root")),
        (module, (0o644, 0), (0o755, 0), {}, True, None),
        (module, group, (0o755, ME), {}, True, f"{module} is group-writable"),
        (module, owned, (0o775, ME), {}, True, f"{tmp} is group-writable"),
        (module, (0o666, OTHER), (0o777, OTHER), {}, False, None),
        (Path(tmp) / "missing.py", owned, owned, {}, True, (FileNotFoundError, f"no such file: {Path(tmp) / 'missing.py'}")),
        (module, world, (0o755, ME), {module: owned}, True, (PermissionError, f"{module} is writable by other users")),  # the descriptor's stat decides,
        (module, owned, (0o755, ME), {module: world}, True, None),                                                     # not the path's
        (module, owned, (0o755, ME), {cache: (0o777, ME)}, True, (PermissionError, f"{cache} is writable by other users")),
        (module, owned, (0o755, ME), {cache: (0o755, OTHER)}, True, (PermissionError, f"{cache} is owned by uid {OTHER}, not by this user or root")),
        (module, owned, (0o755, ME), {cache: owned_dir, pyc: (0o644, OTHER)}, True, (PermissionError, f"{pyc} is owned by uid {OTHER}, not by this user or root")),
        (module, owned, (0o755, ME), {cache: owned_dir, pyc: world}, True, (PermissionError, f"{pyc} is writable by other users")),
    ]
    if _util.POSIX_MODES:   # the symlink walk is POSIX-only; chain: safe/a.py -> safe/dir/b.py -> hops/b.py -> links/ext.py
        for source, target in ((link, module), (chain, safe / "dir" / "b.py"), (safe / "dir", "../hops"), (hops / "b.py", "../links/ext.py"),
                               (hops / "up", ".."), (loop, "loop.py"), (Path(tmp) / "alias", tmp), (link.parent / "__pycache__", "../hops/up/__pycache__")):
            source.parent.mkdir(exist_ok=True)
            source.symlink_to(target)
        rows += [(link, owned, (0o755, ME), {link.parent: (0o777, ME)}, True, (PermissionError, f"{link.parent} is writable by other users")),
                 (link, owned, (0o757, ME), {link.parent: (0o755, ME)}, True, (PermissionError, f"{tmp} is writable by other users")),
                 (chain, owned, owned_dir, {hops: (0o777, ME)}, True, (PermissionError, f"{hops} is writable by other users")),
                 (through, owned, owned_dir, {hops: (0o757, ME)}, True, (PermissionError, f"{hops} is writable by other users")),
                 (chain, owned, owned_dir, {hops: (0o755, OTHER)}, True, (PermissionError, f"{hops} is owned by uid {OTHER}, not by this user or root")),
                 (chain, owned, owned_dir, {hops: (0o775, ME)}, True, f"{hops} is group-writable"),
                 (loop, owned, owned_dir, {}, True, (OSError, f"{loop}: too many levels of symbolic links")),
                 (safe, owned, owned_dir, {}, True, (FileNotFoundError, f"no such file: {safe}"))]
        if sys.pycache_prefix is None:      # links/__pycache__ is on the cache path only without a prefix
            rows.append((link, owned, owned_dir, {hops: (0o775, ME), cache: owned_dir, pyc: group}, True, f"{hops} is group-writable; {pyc} is group-writable"))
        for owned_path, mode in ((module, 0o644), (Path(tmp), 0o755), (safe, 0o755), (hops, 0o755), (link.parent, 0o755)):
            owned_path.chmod(mode)      # the real stat accepts a trusted chain and a symlinked directory
        assert [_ext_trust.check_extension(p) for p in (Path(tmp) / "alias" / "ext.py", chain, through)] == [(b"", None)] * 3
    for path, file_stat, dir_stat, others, posix, expected in rows:
        try:
            outcome = _ext_trust.check_extension(path, posix=posix, euid=ME, stat_of=_stats({FD: file_stat, module: file_stat, Path(tmp): dir_stat, **others}))[1]
        except OSError as exc:
            outcome = (type(exc), str(exc))
        assert outcome == expected, (path, file_stat, dir_stat, others, posix, outcome)


def test_the_check_returns_the_bytes_it_judged_and_refuses_a_symlink_found_at_open(tmp):
    if not _util.POSIX_MODES:
        _util.skip("the module is judged by its descriptor only on POSIX")
    module, decoy, owned, resolve = Path(tmp) / "ext.py", Path(tmp) / "decoy.py", _stats({FD: (0o644, ME)}), _ext_trust._resolve
    module.write_text("checked = True\n", encoding="utf-8")
    decoy.write_text("swapped = True\n", encoding="utf-8")

    def swap_then_stat(target):     # the module is replaced while it is judged
        if decoy.exists():
            os.replace(decoy, module)
        return owned(target)

    def resolve_then_link(path):    # the resolved module becomes a symlink before it is opened
        resolved = resolve(path)
        if resolved[0].name == module.name:     # not the bytecode-cache path, resolved second
            module.unlink()
            module.symlink_to(decoy)
        return resolved
    assert _ext_trust.check_extension(module, euid=ME, stat_of=swap_then_stat) == (b"checked = True\n", None)
    assert module.read_text(encoding="utf-8") == "swapped = True\n"     # the swap ran
    decoy.write_text("swapped = True\n", encoding="utf-8")
    _ext_trust._resolve = resolve_then_link
    try:
        outcome = _ext_trust.check_extension(module, euid=ME, stat_of=owned)
    except OSError as exc:
        outcome = exc.errno
    finally:
        _ext_trust._resolve = resolve
    assert outcome == errno.ELOOP, outcome


def test_the_registry_goes_through_a_private_temp_into_a_private_directory(tmp):
    seen, real, decoy = [], os.replace, Path(tmp) / "decoy"
    decoy.write_text("legacy", encoding="utf-8")

    def spy(src, dst):
        seen.append(os.stat(src).st_mode & 0o777)
        real(src, dst)
    saved, umask = (core.TOKEN_DIR, os.replace), os.umask(0o022)
    core.TOKEN_DIR, os.replace = Path(tmp) / "tokens", spy
    try:
        core.write_extension_registry("bob", {"path": "/x.py"}, "claude")
        directory = core.extension_dir("claude")
        os.link(decoy, directory / "bob.json.tmp")      # an older writer's temp; a write through it shows in decoy
        core.write_extension_registry("bob", {"path": "/y.py"}, "claude")
    finally:
        (core.TOKEN_DIR, os.replace), _ = saved, os.umask(umask)
    assert (len(seen), os.listdir(directory), decoy.read_text(encoding="utf-8")) == (2, ["bob.json"], "legacy"), seen
    if _util.POSIX_MODES:
        assert seen == [0o600, 0o600] and directory.stat().st_mode & 0o777 == 0o700, (seen, oct(directory.stat().st_mode))


def test_the_connector_refuses_an_exposed_module_at_start_and_on_set(tmp):
    if not _util.POSIX_MODES:
        _util.skip("Windows reports 0o666 for every file, so the check is skipped there")
    relay, shared, exposed = Path(tmp) / "relay.py", Path(tmp) / "shared.py", Path(tmp) / "exposed.py"
    for path, mode in ((relay, 0o666), (shared, 0o664), (exposed, 0o666)):
        path.write_text("async def setup(ctx):\n    pass\n", encoding="utf-8")
        path.chmod(mode)

    async def script(client):
        await client.ask({"start": {"op": "extension-list"}})
        await client.ask({"refused": {"op": "extension-set", "path": str(exposed)}})
        await client.ask({"set": {"op": "extension-set", "path": str(shared)}})

    def swap_after_check(path):     # the module is rewritten between the check and the load
        checked = check(path)
        Path(path).write_text("raise RuntimeError('swapped after the check')\n", encoding="utf-8")
        return checked
    check, _ext_trust.check_extension = _ext_trust.check_extension, swap_after_check
    try:
        client = _gateway.run(tmp, script, extension=True)
    finally:
        _ext_trust.check_extension = check
    assert shared.read_text(encoding="utf-8").startswith("raise RuntimeError"), "the swap never ran"
    start, refused, warned = (client.responses[k] for k in ("start", "refused", "set"))
    reason, warning = f"PermissionError: {relay} is writable by other users", f"{shared} is group-writable"
    assert (start["loaded"], start["last_error"]) == (False, reason), start
    assert f"extension load failed: {reason}" in client.log, client.log
    assert refused["error"] == f"PermissionError: {exposed} is writable by other users", refused
    assert (warned["ok"], warned.get("path"), warned.get("warning")) == (True, str(shared), warning), warned
    assert f"extension loaded: {shared} (warning: {warning})" in client.log, client.log
    assert (_loaded(relay), _loaded(exposed), _loaded(shared)) == (False, False, True)


def test_a_temp_entry_another_user_could_control_is_not_ours(tmp, monkeypatch):
    entry = Path(tmp) / "entry"
    marker = entry / _temp_provenance.OWNER_MARKER
    link = Path(tmp) / "link"
    monkeypatch.setattr(_temp_provenance.tempfile, "tempdir", tmp)
    _temp_provenance.ensure_owned_temp_dir(entry, "shared")
    assert _temp_provenance.owned_temp_scope(entry) == "shared", "our own private directory is refused"
    if _util.POSIX_MODES:   # Windows reports neither a uid nor these modes
        link.symlink_to(entry, target_is_directory=True)
        os.link(marker, f"{link}{_temp_provenance.OWNER_MARKER}")   # a link's marker lies beside the link
        assert _temp_provenance.owned_temp_scope(link) is None, "a symlink is taken as ours"
        me = os.geteuid()
        for entry_stat, marker_stat, scope, wrong in (((0o40700, me), (0o100600, me), "shared", "the stand-in stat has our own directory refused"),
                                                      ((0o40777, me), (0o100600, me), None, "a directory others can write to is taken as ours"),
                                                      ((0o40700, me + 1), (0o100600, me), None, "another user's directory is taken as ours"),
                                                      ((0o40700, me), (0o100600, me + 1), None, "a directory another user marked is taken as ours")):
            with monkeypatch.context() as patch:
                patch.setattr(Path, "lstat", _stats({entry: entry_stat, marker: marker_stat}))
                assert _temp_provenance.owned_temp_scope(entry) == scope, wrong
    monkeypatch.setattr(_temp_provenance.tempfile, "tempdir", _util.SCRIPTS)
    assert _temp_provenance.owned_temp_scope(entry) is None, "an entry outside the temp root is taken as ours"


def test_a_status_plugin_not_named_py_is_refused_and_the_installed_one_kept(tmp, monkeypatch):
    monkeypatch.setattr(core, "state_dir", lambda identity: Path(tmp))
    core.install_status_plugin("bob", __file__)
    with TestCase().assertRaisesRegex(ValueError, "must be a .py file", msg="a plugin not named .py is installed"):
        core.install_status_plugin("bob", _util.script("README.md"))
    slot = [path.read_bytes() for path in Path(tmp).glob("status-plugin/*")]
    assert slot == [Path(__file__).read_bytes()], "a refused install changed the installed plugin"
