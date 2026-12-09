"""Count each perf workload's instructions under callgrind and gate them.

measure: write {python, environment, workloads, failed}, where a workload's
count is Ir(--repeat K) - Ir(--repeat 0), its own start-up subtracted.
check: exit 1 on counts measured on another python than the budget's, or
when a workload is over budget * (1 + tolerance), missing, failed or
unbudgeted (the main run's --seed-missing passes it as pending seed).
Against a base budget (a seed, whose base has none, is exempt) it also exits
1 when a commit in the range changes the budget file beside another file (a
merge changes only the files that differ from every parent), when a raised
or added workload or a raised tolerance is not named by a Perf-Budget-Raise
trailer of a budget-only commit in a range with a feat commit, or when the
python changed while the head keeps a base entry. A dropped entry is a
removal row, no raise: it passes gone from the counts (each measured
workload in neither budget then is pending seed) or with the measurement
changed (a MEASUREMENT file the range's net diff changes, the python, or
the measured environment newly recorded), else fails. It prints the table
and the budget re-recorded from the counts.
tighten: write the budget lowered to every count below budget *
(1 - tolerance) and seeded where missing, and exit 0, or write nothing and
exit 3.
Exit 2 on a malformed document or argument.
"""
import argparse
import copy
import json
import os
import platform
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

BUDGET_FILE = '.github/perf-budget.json'
TRAILER = 'Perf-Budget-Raise'
PASSING = ('ok', 'pending seed', 'removed: gone from the tree', 'removed: measurement changed')
MEASUREMENT = {'scripts/ci/perf_workloads.py', 'scripts/ci/perf_gate.py', '.github/workflows/perf.yml'}
REPEAT = 3
WORKLOADS = Path(__file__).with_name('perf_workloads.py')
ENV = {'PYTHONHASHSEED': '0', 'PYTHONDONTWRITEBYTECODE': '1', 'LC_ALL': 'C.UTF-8'}


def _count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f'{value!r} is not a positive instruction count')
    return value


def budget(document):
    """The validated (workloads, tolerance, python) of a budget document."""
    try:
        if document['schema_version'] != 1 or document['counter'] != 'callgrind Ir':
            raise ValueError('expected schema_version 1 and counter "callgrind Ir"')
        tolerance = document['tolerance']
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or not 0 <= tolerance < 1:
            raise ValueError(f'tolerance {tolerance!r} is not in [0, 1)')
        if not re.fullmatch(r'\d+\.\d+\.\d+', document['python']):
            raise ValueError(f"python {document['python']!r} is not an exact X.Y.Z")
        return {k: _count(v) for k, v in document['workloads'].items()}, Decimal(str(tolerance)), document['python']
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f'malformed budget document: {error!r}') from error


def counts(document):
    """The validated (workloads, failed, python, environment) of a counts document."""
    try:
        return ({k: _count(v) for k, v in document['workloads'].items()}, set(document['failed']),
                document['python'], document['environment'])
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f'malformed counts document: {error!r}') from error


def compare(measured, failed, budgets, tolerance, pending=(), removed=None):
    """[(name, measured, budget, verdict)]; a verdict not in PASSING fails."""
    rows, removed = [], removed or {}
    for name in sorted(set(measured) | set(budgets) | set(failed)):
        count, limit = measured.get(name), budgets.get(name)
        if name in failed:
            verdict = 'failed to measure'
        elif name in removed:
            verdict = removed[name]
        elif limit is None:
            verdict = 'pending seed' if name in pending else 'unbudgeted'
        elif count is None:
            verdict = 'missing'
        else:
            verdict = 'over budget' if count > limit * (1 + tolerance) else 'ok'
        rows.append((name, count, limit, verdict))
    return rows


def raises(head, base):
    """The head budget's raises over the base: raised or added workloads, 'tolerance'."""
    (workloads, tolerance, _), (base_workloads, base_tolerance, _) = head, base
    raised = {name for name, value in workloads.items() if value > base_workloads.get(name, 0)}
    return raised | ({'tolerance'} if tolerance > base_tolerance else set())


def spent(base, total):
    """Ir(--repeat K) - Ir(--repeat 0), or None when a run failed or the workload cost nothing."""
    return None if base is None or total is None or total <= base else total - base


def mixed_budget_commits(commits):
    """The commits that change the budget file beside any other file."""
    return [commit['sha'] for commit in commits if BUDGET_FILE in commit['files'] and commit['files'] != [BUDGET_FILE]]


def _declared(commits):
    return {value for commit in commits if commit['files'] == [BUDGET_FILE] for value in commit['declares']}


def undeclared_raises(raised, commits):
    """The raises the trailers do not admit."""
    named = _declared(commits) if any(commit['type'] == 'feat' for commit in commits) else set()
    return sorted(set(raised) - named)


def tighten(document, measured):
    """The budget lowered as above and seeded where missing, or None."""
    workloads, tolerance, _ = budget(document)
    moved = {name: count for name, count in measured.items()
             if _count(count) and (name not in workloads or count < workloads[name] * (1 - tolerance))}
    if not moved:
        return None
    document = copy.deepcopy(document)
    document['workloads'].update(moved)
    return document


def commits_in(revision_range, repo='.'):
    """Each commit's sha, trailer values, subject type and changed files."""
    def git(*args):
        return subprocess.run(['git', '-C', repo, *args], check=True, capture_output=True, text=True).stdout
    for sha in git('rev-list', revision_range).split():
        files = git('diff-tree', '-c', '-r', '--root', '--no-commit-id', '--name-only', '-z', sha).split('\0')
        subject, values = git('log', '-1', f'--format=%s%x00%(trailers:key={TRAILER},valueonly,separator=%x2C)', sha).split('\0')
        kind = re.match(r'(\w+)(?:\([^()]*\))?!?: ', subject)
        yield {'sha': sha, 'files': [f for f in files if f], 'declares': [v.strip() for v in values.split(',') if v.strip()],
               'type': kind and kind.group(1)}


def changed_in(revision_range, repo='.'):
    """The files the range's net diff changes."""
    out = subprocess.run(['git', '-C', repo, 'diff', '--no-renames', '--name-only', '-z', revision_range], check=True, capture_output=True, text=True).stdout
    return {path for path in out.split('\0') if path}


def _instructions(name, repeat, work, env):
    out = work / f'callgrind.{name}.{repeat}.out'
    run = subprocess.run(['valgrind', '--tool=callgrind', '--trace-children=no', f'--callgrind-out-file={out}',
                          sys.executable, str(WORKLOADS), name, '--repeat', str(repeat)],
                         env=env, capture_output=True, text=True, timeout=900, check=False)
    found = re.search(r'^summary: (\d+)$', out.read_text(encoding='utf-8'), re.M) if out.exists() else None
    if run.returncode or not found:
        print(f'{name} --repeat {repeat}: exit {run.returncode}' + ('' if found else ', no summary'),
              run.stderr[-3000:], sep='\n', file=sys.stderr)
        return None
    return int(found.group(1))


def measure(work):
    work.mkdir(parents=True, exist_ok=True)
    (work / 'tmp').mkdir(exist_ok=True)
    env = {**os.environ, **ENV, 'TMPDIR': str(work / 'tmp')}
    names = subprocess.run([sys.executable, str(WORKLOADS), '--list'], env=env, check=True,
                           capture_output=True, text=True).stdout.split()
    if not names:
        raise ValueError('perf_workloads.py lists no workload')
    result = {'python': platform.python_version(), 'workloads': {}, 'failed': [],
              'environment': {'valgrind': _valgrind_version(), 'runner': _runner()}}
    for name in names:
        count = spent(_instructions(name, 0, work, env), _instructions(name, REPEAT, work, env))
        if count is None:
            result['failed'].append(name)
        else:
            result['workloads'][name] = count
        print(f'{name}: {result["workloads"].get(name, "failed")}', file=sys.stderr)
    return result


def _valgrind_version():
    return subprocess.run(['valgrind', '--version'], check=True, capture_output=True,
                          text=True).stdout.strip().removeprefix('valgrind-')


def _runner():
    try:
        release = platform.freedesktop_os_release()
        return f"{release['ID']}-{release['VERSION_ID']}"
    except (OSError, KeyError):
        return platform.platform()


def _report(rows, tolerance, notes, document):
    lines = ['### Perf workloads (callgrind instructions)', '',
             f'Tolerance {tolerance}; a workload fails above budget x (1 + tolerance).', '',
             '| workload | measured | budget | verdict |', '| --- | ---: | ---: | --- |']
    lines += [f'| {n} | {c if c is not None else "-"} | {b if b is not None else "-"} | {v} |' for n, c, b, v in rows]
    lines += ['', *notes, '', f'{BUDGET_FILE} re-recorded from these counts:', '', '```json',
              json.dumps(document, indent=2), '```']
    text = '\n'.join(lines) + '\n'
    print(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            summary.write(text)


def check(counts_doc, head_doc, base_doc=None, commits=(), seed_missing=False, changed=()):
    measured, failed, python, environment = counts(counts_doc)
    head = budget(head_doc)
    notes, judged, tolerance, pending, removed = [], dict(head[0]), head[1], set(measured) if seed_missing else set(), {}
    if python != head[2]:
        notes.append(f'FAIL: measured on Python {python}, the budget records {head[2]}.')
    if environment != head_doc.get('environment'):
        notes.append(f"Notice: measured on {environment}, the budget records {head_doc.get('environment')}.")
        print(f"::notice::perf environment {environment} differs from the budget's")
    if base_doc is not None:
        base = budget(base_doc)
        mixed, undeclared = mixed_budget_commits(commits), undeclared_raises(raises(head, base), commits)
        if mixed:
            notes.append(f'FAIL: these commits change {BUDGET_FILE} beside other files: {", ".join(mixed)}.')
        if undeclared:
            notes.append(f'FAIL: raised or added and not admitted by a {TRAILER} trailer of a budget-only commit (a named raise also needs a feat commit in the range): {", ".join(undeclared)}.')
        for name in set(undeclared) - {'tolerance'}:
            judged[name] = min(v for v in (judged.get(name), base[0].get(name)) if v is not None)
        if 'tolerance' in undeclared:
            tolerance = min(tolerance, base[1])
        dropped, kept = set(base[0]) - set(head[0]), sorted(set(base[0]) & set(head[0]))
        recorded = head_doc.get('environment')
        touched = (head[2] != base[2] or recorded is not None and recorded == environment and recorded != base_doc.get('environment')
                   or MEASUREMENT & set(changed))
        for name in dropped - failed:
            removed[name] = ('removed: gone from the tree' if name not in measured else
                             'removed: measurement changed' if touched else 'removed: breach')
        judged.update({name: base[0][name] for name in dropped})
        if 'removed: gone from the tree' in removed.values():
            pending |= set(measured)
        if breaches := sorted(name for name, verdict in removed.items() if verdict == 'removed: breach'):
            notes.append(f'FAIL: dropped while still measured, with no change in the range to the measurement, the python or the environment: {", ".join(breaches)}.')
        if head[2] != base[2] and kept:
            notes.append(f'FAIL: the python changed while the head budget keeps base entries: {", ".join(kept)}.')
    rows = compare(measured, failed, judged, tolerance, pending, removed)
    document = {**copy.deepcopy(head_doc), 'python': python, 'environment': environment, 'workloads': measured}
    _report(rows, tolerance, notes, document)
    return 1 if any(v not in PASSING for *_, v in rows) or any(n.startswith('FAIL') for n in notes) else 0


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    gauge = commands.add_parser('measure')
    gauge.add_argument('--out', type=Path, required=True)
    gauge.add_argument('--work', type=Path, default=Path(os.environ.get('RUNNER_TEMP') or '.') / 'perf-work')
    gate = commands.add_parser('check')
    gate.add_argument('--counts', required=True)
    gate.add_argument('--budget', required=True)
    gate.add_argument('--base-budget')
    gate.add_argument('--range', help='an A..B revision range: the commits in it and its net diff')
    gate.add_argument('--seed-missing', action='store_true')
    ratchet = commands.add_parser('tighten')
    ratchet.add_argument('--counts', required=True)
    ratchet.add_argument('--budget', required=True)
    ratchet.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'measure':
            result = measure(args.work)
            args.out.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
            return 0
        if args.command == 'check':
            commits, changed = (list(commits_in(args.range)), changed_in(args.range)) if args.range else ([], set())
            return check(_read(args.counts), _read(args.budget), args.base_budget and _read(args.base_budget), commits, args.seed_missing, changed)
        measured, _, python, _ = counts(_read(args.counts))
        document = _read(args.budget)
        if python != budget(document)[2]:
            raise ValueError(f'counts measured on Python {python}, not the budget\'s')
        document = tighten(document, measured)
        if document is None:
            print('no workload got cheaper by more than the tolerance or lacks a budget')
            return 3
        args.output.write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
        print(f"perf budgets lowered or seeded: {document['workloads']}")
    except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as error:
        print(f'perf gate: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
