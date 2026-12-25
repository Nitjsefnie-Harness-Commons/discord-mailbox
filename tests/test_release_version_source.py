"""The tag workflow and `__version__` must name the same file.

tag.yml is the only thing that turns a version bump into a release, and it is
invisible when wrong: it watches one path and reads one attribute, and if
either drifts from where `__version__` actually lives the workflow simply never
runs. Nothing goes red, the version looks shipped, and no release is cut.
actionlint checks the workflow's syntax; only this checks that it
is pointed at the right file.

Stdlib only, no YAML parser (the suites' locks carry none), OS-agnostic.
"""
import ast
import itertools
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import _util

ROOT = Path(_util.SCRIPTS)
PACKAGE = ROOT / "discord_mb_lib"
TAG_WORKFLOW = ROOT / ".github" / "workflows" / "tag.yml"


def _modules_defining_version():
    """Every package module with a module-level `__version__`, as repo paths."""
    found = []
    for module in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"), str(module))
        for node in tree.body:
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target] if isinstance(node, ast.AnnAssign)
                       else [])
            if any(isinstance(t, ast.Name) and t.id == "__version__"
                   for t in targets):
                found.append(module.relative_to(ROOT).as_posix())
                break
    return found


def _nested(*keys):
    """tag.yml's lines nested under that path of mapping keys, read by indentation; blank and comment lines dropped."""
    lines = [line for line in TAG_WORKFLOW.read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    for depth, key in enumerate(keys):
        lines = lines[lines.index(f"{'  ' * depth}{key}:") + 1:]
        lines = list(itertools.takewhile(lambda line, inside="  " * (depth + 1): line.startswith(inside), lines))
    return lines


def test_exactly_one_module_declares_the_version(_tmp):
    """Two would make "the file that holds __version__" ambiguous, and the
    workflow can only watch one of them."""
    found = _modules_defining_version()
    assert found == ["discord_mb_lib/core.py"], (
        f"__version__ is declared in {found}, not in core.py alone; "
        "pyproject.toml resolves the distribution version from core")


def test_the_tag_workflow_watches_the_file_that_holds_the_version(_tmp):
    """The bump has to land on a watched path or the workflow never starts."""
    version_file = _modules_defining_version()[0]
    paths = [line.strip().removeprefix("- ").split(" #")[0].strip(" '\"") for line in _nested("on", "push", "paths")]
    assert version_file in paths, (
        f"tag.yml does not watch {version_file}, so bumping __version__ "
        f"schedules no run at all: {paths}")


def test_the_tag_workflow_reads_the_version_off_the_built_distribution(_tmp):
    """Not off `discord_mb_lib`, which defines no `__version__`: the step's own
    command runs here against a stand-in for the installed metadata."""
    steps = "\n".join(_nested("jobs", "version", "steps")).split("\n      - ")
    script = [line.strip() for step in steps if "\n        id: version\n" in step
              for line in step.partition("\n        run: |\n")[2].splitlines()]
    assert any(line.startswith("python3 -m pip install ") and line.endswith(" .") for line in script), f"the step builds no distribution: {script}"
    reads = [line for line in script if line.startswith("version=")]
    command = re.fullmatch(r"""version="\$\(python3 -c '([^']+)'\)\"""", "\n".join(reads))
    assert command, f"the version is not read by one python3 command: {reads}"
    stand_in = "import importlib.metadata as m; m.version = 'built {}'.format\n"
    ran = subprocess.run([sys.executable, "-c", stand_in + command[1]], capture_output=True, text=True, timeout=60, check=False)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert ran.stdout.strip() == f"built {project['project']['name']}", f"{command[1]!r} does not read the built version: {ran}"
    attr = _modules_defining_version()[0].removesuffix(".py").replace("/", ".") + ".__version__"
    assert project["project"]["dynamic"] == ["version"], "pyproject.toml does not leave the version to setuptools"
    source = project["tool"]["setuptools"]["dynamic"]["version"]
    assert source == {"attr": attr}, f"the distribution's version comes from {source}, not from {attr}"
