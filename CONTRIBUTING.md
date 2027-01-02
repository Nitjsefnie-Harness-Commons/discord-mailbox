# Contributing

## Taking an issue

Comment `/claim` on an issue to take it. `/unclaim` or `/release` gives it
back.

## Commit messages

Every commit message follows Conventional Commits: `type(scope)!: subject`.
The scope and the `!` are optional. The type is one of `build`, `chore`, `ci`,
`docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style` or `test`. A
breaking change carries the `!`. A message an automation writes follows the
same format.

pr-gate checks the format of the subject of every commit in a pull request,
merge commits excepted. Review checks that each type and `!` fit the change. A
wrong message is reworded before the merge.

A workflow's `name:` under `.github/workflows/` is a scope only with the `ci`
type: `ci(tests)` changes that workflow, while `fix(tests)` would claim to fix
some other file. The commit-scopes step in `size-baseline.yml` refuses any
other type on such a scope.

## CI choices that differ from the other repositories

- `tests.yml` runs test-ratchet's `report` with `hysteresis: "0"`, not the
  action's default of 1.5: any rise above the recorded `measured` raises the
  coverage floor, to the new figure minus the gap of 1.5. The floor only
  rises, and is lower than in the other repositories because the suites cover
  less of the package. The gap is the `gap` key of
  `.github/ci-thresholds.json`, not a `report` input, written out so that
  `records-only-rise` fails a change that raises or removes it.
- The perf gate is a workflow of its own, `perf.yml`, with its script in
  `scripts/ci/` beside `ci_gate.py`: `ci-gate` covers the workflow by its
  path, and `scripts/ci/perf_gate.py` reads a change to `perf.yml`,
  `perf_gate.py` or `perf_workloads.py` as a change of the measurement.
  `.github/perf-budget.json` keeps `counter: "callgrind Ir"`, a fractional
  `tolerance` and its `python` and `environment` objects: `perf_gate.py`
  reads exactly those keys and the README documents them.
- `perf.yml` runs on the `ubuntu-24.04` image and the Python (3.15.2) that
  `perf-budget.json` records, since a callgrind count moves with both. The
  suite matrix in `tests.yml` sets up 3.14 and 3.15, and its `floors` job
  sets up 3.14, the lowest `requires-python` admits, since it runs on the
  lowest dependency releases `pyproject.toml` admits. Every other job that
  sets up a Python, with `setup-python` or `dependency-audit`'s
  `python-version`, sets up 3.15. A job
  whose steps or actions call `python3`, such as `tag.yml`, `ci-gate.yml`,
  `ci-gate-publish.yml`, `size-baseline.yml`, `secrets.yml`, the CodeQL
  analysis, and the `plan` and `report` jobs of `tests.yml` and the job of
  `test-ratchet-comment.yml`, whose test-ratchet actions call it, sets one up
  rather than use the one the runner image ships, which changes with the
  image.
- `tests.yml`, `lint.yml`, `types.yml`, `codeql.yml`, `actionlint.yml` and
  `perf.yml` run on every pull request and on a push to any branch; their
  `guard` job skips a push that an open, mergeable pull request already
  gates. A branch with no pull request, or with a conflicted one, which gets
  no `pull_request` run, is still gated. `codeql.yml` needs `pull_request`
  too: a fork's push runs nothing here, and `analyze (python)` is a required
  check. The push trigger ignores Markdown, `LICENSE` and `.gitignore`, which
  hold no code or workflow; the wheel builds package `README.md` and
  `LICENSE`, and a pull request's run builds a change to either. It also
  ignores the four records the ratchets commit to main (`ci-thresholds.json`,
  `comment-share.json`, `size-baseline.json` and `test-times.json`), since
  their numbers come from the run that just tested the same code.
  `pull_request` has no filter, since the required checks, `ci-gate` over
  these workflows among them, must report on every pull request. A newer
  push to a branch other than main cancels the older run; each push to main
  runs in a group of its own.
- `lint.yml` keeps the jobs `pycodestyle` and `pylint`, and `types.yml` the
  job `pyright`: main's required checks go by these names, and one job per
  tool names the tool that failed.
- `types.yml` runs pyright itself, not `Nitjsefnie-Actions/type-ratchet`: the
  package has no type error, so any error fails the job and there is no count
  to lower. The action also installs `requirements-lint.txt` and
  `requirements-test.txt` from the repository's root, where Dependabot would
  compile the locks on the lowest Python `requires-python` admits.
- `ratchet-push.yml` declares its `concurrency` on the job, not the workflow,
  so that only the runs the job admits wait in the group.
- `audit.yml` passes `require-hashes: 'true'` because pip-audit is installed
  from a hash-pinned lock, and `--disable-pip` because every manifest it
  audits is a lock of the full transitive tree with hashes, so pip-audit
  reads the pins and neither resolves nor builds anything. `manifests` and
  `pip-audit-requirements` name the locks where they are. `node-version` and
  `pnpm-version` have no effect while `ecosystems` is `python`; the workflow
  spells out every input of the action.
- `actionlint.yml` installs zizmor from `requirements-dev.txt`, the lock of
  the CI toolchain, not from a lock of its own. It has no PyYAML step: that
  step serves to lint an `action.yml`, and this repository has none.
- `release.yml` attaches no provenance attestation. Only its `publish` job
  holds a write token and it runs no third-party code; attesting needs
  `id-token: write`, `attestations: write` and a third-party action in
  `publish` or in `build`, which installs packages. `SHA256SUMS` is the
  integrity record.
- `release.yml` runs the suites in a job apart from `build`, so nothing they
  install is in the environment that builds the wheel. `publish` waits for
  the commit's other gates, because a `v*` tag pushed by hand never went
  through `tag.yml`. The workflow has no `replace` input: a published asset
  never changes, a rerun uploads only what is missing and fails if an asset
  differs, and rebuilding a tag gives the same wheel bytes.
- `tag.yml` watches only `discord_mb_lib/core.py`, which holds `__version__`,
  so a push that cannot change the version starts no run. Its `version` job
  builds the package with a read-only token; its `tag` job holds the write
  token, runs no repository code, and both waits and creates the tag, so
  nothing stands between the last read of the checks and the tag.
  `release.yml` leaves both jobs out of its own wait by name. No job bumps
  the version after a release: main keeps the released version until the
  next bump.
- `tag.yml` waits on every other check run of the commit rather than on one
  aggregate, because `ci-gate` is published for pull request heads only:
  `ci-gate-publish.yml` posts it as a commit status after a covered
  workflow's `pull_request` run completes, and `ci-gate.yml` runs only on a
  pull request that changes the gate. A commit on main has no `ci-gate` check
  run or status, and the publisher's own runs are `workflow_run` runs, whose
  checks `tag.yml` does not count. Where the commit changes only files the
  push trigger ignores, no suite ran on it, so `tag.yml` and `release.yml`
  also wait on the checks of its ancestors, back to the first commit that
  changes anything else.
- `ci-gate-publish.yml`'s job is `publish`, never `ci-gate`: every `publish`
  run's check run, skipped or not, lands on main's head commit, since a
  `workflow_run` run belongs to the default branch. `tag.yml` and
  `release.yml` count only `push` and `pull_request` runs, so they ignore
  them. Its concurrency group is the pull request head's SHA, without
  `cancel-in-progress`: a newer pending run replaces an older one and reads
  fresher state, and no run is cancelled between its read and its write.
  Each run reads the head's runs once, so a status left `pending` after the
  last covered run finished, an `error`, or a `failure` read while a covered
  run's re-run was starting is settled by re-running the `ci gate publish`
  run that the status's Details link names.
- Main's `ci-gate-publish.yml` and `COVERED` judge every pull request,
  including one that changes the gate, whose own `ci-gate.yml` check must also
  pass. Dropping a covered workflow from the gate is one pull request that
  removes it from `COVERED` in `scripts/ci/ci_gate.py` and from the
  publisher's `workflows:`; deleting its file waits for a later one, once
  main no longer waits on it. Renaming or moving one, including a change to
  its `name:` alone (the publisher matches workflows by name), takes two: the
  first removes it from `COVERED` and `workflows:`, and the second changes the
  workflow file and adds it back to both under its new path and `name:`.
- `size-baseline.yml` holds the merge-conflict marker check, the
  gate-freshness check and the commit-scopes check in one required job: it
  runs on every pull request and every push to main with no path filter,
  while the lint workflows skip a push that changes only documentation.

## Licence

A contribution is made under the repository's licence (`LICENSE`), as
section D.6 of GitHub's Terms of Service provides for content added to a
repository that carries a licence. The project asks for no DCO sign-off and no
contributor licence agreement.
