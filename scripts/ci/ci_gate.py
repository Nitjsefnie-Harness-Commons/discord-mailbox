#!/usr/bin/env python3
"""Fold every job of the covered gate workflows on a pull request head into one verdict.

It reads the head's pull_request runs, never push runs, the ci gate workflows
or pr-gate. Green once the newest run of every COVERED workflow has completed
and each of its jobs succeeded or is a skipped `guard / ` job. Red on any other
job or a run with no jobs.

Alone it polls, and is also red past the deadline or on an API read failing
past its retries. --publish reads once, takes the triggering workflow_run's run
when the listing lags it, and posts the `ci-gate` commit status: pending while
a covered run is missing or unfinished, error on a read failing past retries.
"""
import json
import os
import subprocess
import sys
import time

# Literal paths: the freshness action follows a workflow a script names by its path.
COVERED = ('.github/workflows/tests.yml', '.github/workflows/lint.yml', '.github/workflows/types.yml',
           '.github/workflows/audit.yml', '.github/workflows/codeql.yml', '.github/workflows/actionlint.yml',
           '.github/workflows/secrets.yml', '.github/workflows/perf.yml')
GUARD_PREFIX = 'guard / '
POLL_SECONDS = 45
DEADLINE_MINUTES = 55
RETRIES = 3
RETRY_SECONDS = 10
CALL_SECONDS = 30
DESCRIPTION_MAX = 140
TRIGGER_KEYS = ('id', 'path', 'status', 'conclusion', 'run_attempt', 'event')


class GateError(Exception):
    """A `gh` call failed past its retries."""


def gh(arguments, what):
    reason = ''
    for attempt in range(RETRIES + 1):
        if attempt:
            time.sleep(RETRY_SECONDS)
        try:
            done = subprocess.run(['gh', *arguments], capture_output=True, text=True, check=False, timeout=CALL_SECONDS)
            if done.returncode == 0:
                return json.loads(done.stdout)
            reason = done.stderr.strip() or f'exit {done.returncode}'
        except subprocess.TimeoutExpired:
            reason = f'no answer within {CALL_SECONDS} s'
        except ValueError as error:
            reason = f'unreadable output: {error}'
        print(f'ci-gate: {what} failed (attempt {attempt + 1}): {reason}', file=sys.stderr)
    raise GateError(f'{what} failed {RETRIES + 1} times: {reason}')


def api(endpoint):
    return gh(['api', '-H', 'Cache-Control: no-cache', '--paginate', '--slurp', endpoint], endpoint)


def newest_runs(repo, sha):
    """{covered path: its newest pull_request run on sha}."""
    runs = {}
    for page in api(f'repos/{repo}/actions/runs?head_sha={sha}&event=pull_request&per_page=100'):
        for run in page['workflow_runs']:
            path = run['path']
            if path in COVERED and run['event'] == 'pull_request' and run['id'] > runs.get(path, {'id': -1})['id']:
                runs[path] = run
    return runs


def run_jobs(repo, run_id):
    return [job for page in api(f'repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100')
            for job in page['jobs']]


def verdict(runs, jobs):
    """(final, failures): final once every covered workflow has a completed run."""
    final, failures = True, []
    for path in COVERED:
        run = runs.get(path)
        if not run or run['status'] != 'completed':
            final = False
            failures.append(f"{path}: run {run['status']}" if run else f'{path}: no run')
            continue
        listed = jobs.get(run['id'], [])
        if not listed:
            failures.append(f'{path}: no jobs')
        failures += [f"{path}: {job['name']} {job['conclusion']}" for job in listed
                     if job['conclusion'] != 'success'
                     and not (job['conclusion'] == 'skipped' and job['name'].startswith(GUARD_PREFIX))]
    return final, failures


def report(runs, jobs, failures, note, heading=None):
    lines = [f"## ci-gate: {heading or ('red' if failures else 'green')}", '', note, *(f'- {failure}' for failure in failures),
             '', '| workflow | run | job | conclusion |', '| --- | --- | --- | --- |']
    for path in COVERED:
        run = runs.get(path)
        listed = jobs.get(run['id'], []) if run else []
        lines += [f"| {path} | {run['id']} | {job['name']} | {job['conclusion']} |" for job in listed] or [
            f"| {path} | {run['status'] if run else 'no run'} | | |"]
    text = '\n'.join(lines) + '\n'
    print(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            summary.write(text)


def main(argv=None):
    if argv == ['--publish']:
        return publish()
    repo, sha = os.environ['DISCORD_MAILBOX_REPO'], os.environ['DISCORD_MAILBOX_HEAD_SHA']
    minutes = float(os.environ.get('DISCORD_MAILBOX_CI_GATE_DEADLINE_MINUTES', DEADLINE_MINUTES))
    deadline = time.monotonic() + 60 * minutes
    runs, jobs, attempts, failures = {}, {}, {}, []
    try:
        while True:
            runs = newest_runs(repo, sha)
            for run in runs.values():
                if run['status'] == 'completed' and attempts.get(run['id']) != run['run_attempt']:
                    jobs[run['id']], attempts[run['id']] = run_jobs(repo, run['id']), run['run_attempt']
            final, failures = verdict(runs, jobs)
            left = deadline - time.monotonic()
            if final or left <= 0:
                note = 'Every covered workflow finished.' if final else f'Not every covered workflow finished within {minutes:g} minutes.'
                break
            print('ci-gate: waiting; ' + '; '.join(failures), flush=True)
            time.sleep(min(POLL_SECONDS, left))
    except (GateError, KeyError, TypeError) as error:
        note, failures = 'The Actions API read failed.', [*failures, f'Actions API: {error!r}']
    report(runs, jobs, failures, note)
    return 1 if failures else 0


def described(lead, paths):
    """`lead` and the paths' file names, the last cut to a count past DESCRIPTION_MAX."""
    names = [os.path.basename(path) for path in paths]
    text = f"{lead} {', '.join(names)}"
    for shown in range(len(names) - 1, -1, -1):
        if len(text) <= DESCRIPTION_MAX:
            break
        text = f"{lead} {', '.join(names[:shown])} (+{len(names) - shown} more)"
    return text


def publish():
    repo, sha, url = (os.environ[f'DISCORD_MAILBOX_{name}'] for name in ('REPO', 'HEAD_SHA', 'RUN_URL'))
    with open(os.environ['GITHUB_EVENT_PATH'], encoding='utf-8') as event:
        payload = json.load(event)['workflow_run']
    trigger = {key: payload[key] for key in TRIGGER_KEYS}
    runs, jobs, failures = {}, {}, []
    try:
        runs = newest_runs(repo, sha)
        listed = runs.get(trigger['path'])
        # A listing at an older attempt, or this one unfinished, takes the event's run; a re-run ahead stays.
        if listed and listed['id'] == trigger['id'] and (listed['run_attempt'] < trigger['run_attempt'] or listed['run_attempt'] == trigger['run_attempt'] and listed['status'] != 'completed'):
            runs[trigger['path']] = trigger
        for run in runs.values():
            if run['status'] == 'completed':
                jobs[run['id']] = run_jobs(repo, run['id'])
        failures = verdict(runs, jobs)[1]
        waiting = [path for path in COVERED if path not in runs or runs[path]['status'] != 'completed']
        failed = [path for path in COVERED if any(failure.startswith(f'{path}: ') for failure in failures)]
        state, description = (('pending', described('Waiting on', waiting)) if waiting
                              else ('failure', described('Failed:', failed)) if failed
                              else ('success', 'Every covered workflow passed.'))
        note = 'Not every covered workflow has finished.' if waiting else 'Every covered workflow finished.'
    except (GateError, KeyError, TypeError) as error:
        state, description = 'error', 'The Actions API read failed.'
        note, failures = description, [*failures, f'Actions API: {error!r}']
    report(runs, jobs, failures, note, state)
    try:
        gh(['api', '-X', 'POST', f'repos/{repo}/statuses/{sha}', '-f', f'state={state}', '-f', 'context=ci-gate',
            '-f', f'description={description}', '-f', f'target_url={url}'], 'the status write')
    except GateError:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
