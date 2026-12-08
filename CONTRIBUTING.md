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

- The coverage floor record keeps `gap` and has no `cell`, and
  `.github/perf-budget.json` keeps `counter: "callgrind Ir"`, a fractional
  `tolerance` and its `python` and `environment` objects:
  `scripts/ci/coverage_floor.py` and `scripts/ci/perf_gate.py` read exactly
  those keys and the README documents them. The shared key names arrive with
  adopting test-ratchet (issue #176).
- `perf.yml` runs the Python that `perf-budget.json` records (3.15.2), since a
  callgrind count moves with the interpreter and the record changes only
  through the ratchet. Outside the suite matrix in `tests.yml` (3.14 and 3.15),
  every other job that sets up a Python, with `setup-python` or
  `dependency-audit`'s `python-version`, sets up 3.15. A job whose steps or
  actions call `python3`, such as `tag.yml`, `ci-gate.yml`,
  `ci-gate-publish.yml`, `size-baseline.yml`, `secrets.yml` and the CodeQL
  analysis, sets one up rather than use the one the runner image ships, which
  changes with the image.
- `release.yml` attaches no provenance attestation. Only its `publish` job
  holds a write token and it runs no third-party code; attesting needs
  `id-token: write`, `attestations: write` and a third-party action in
  `publish` or in `build`, which installs packages. `SHA256SUMS` is the
  integrity record.
- `tag.yml` waits on every other check run of the commit rather than on one
  aggregate, because `ci-gate` is published for pull request heads only:
  `ci-gate-publish.yml` posts it as a commit status after a covered
  workflow's `pull_request` run completes, and `ci-gate.yml` runs only on a
  pull request that changes the gate. A commit on main has no `ci-gate` check
  run or status, and the publisher's own runs are `workflow_run` runs, whose
  checks `tag.yml` does not count.
- `ci-gate-publish.yml`'s job is `publish`, never `ci-gate`: a `workflow_run`
  job skipped by its `if:` still publishes a check named after it, on main's
  head. Its concurrency group is the pull request head's SHA, without
  `cancel-in-progress`: a newer pending run replaces an older one and reads
  fresher state, and no run is cancelled between its read and its write.
  Each run reads the head's runs once, so a head left on `pending` after its
  last covered run finished is settled by re-running the latest
  `ci gate publish` run for that head.
- Main's `ci-gate-publish.yml` and `COVERED` judge every pull request,
  including one that changes the gate, whose own `ci-gate.yml` check must also
  pass. A change that drops, renames or moves a covered workflow therefore
  lands in two pull requests: the first removes it from `COVERED` in
  `scripts/ci/ci_gate.py` and from the publisher's `workflows:`, and the second
  changes the workflow file.
- `size-baseline.yml` holds both the merge-conflict marker check and the
  gate-freshness check, in one required job.

## Licence

A contribution is made under the repository's MIT licence (`LICENSE`), as
section D.6 of GitHub's Terms of Service provides for content added to a
repository that carries a licence. The project asks for no DCO sign-off and no
contributor licence agreement.
