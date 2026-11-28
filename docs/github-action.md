# GitHub Action

`aed check` as a composite action: it resolves the event base, fetches the
needed Git history, runs the guard once, and renders GitHub-native output.

## Quickstart

```yaml
name: aed

on:
  pull_request:
  merge_group:

permissions:
  contents: read

jobs:
  guard:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: tralamazza/aedificatoria@v0.1.7
```

No `setup-python`, no `fetch-depth: 0`, no base-resolution shell. `aed init
--github` writes this file for you and pins the installed release.

Pin the release tag or a full commit SHA. There is no moving major tag; tags are
immutable because `v*` is protected.

## Inputs

| Input | Default | Purpose |
|---|---|---|
| `version` | action's package version | PyPI version to install. `source` installs this action's checkout (unreleased refs). |
| `base` | event base | Explicit base revision or SHA. Fails if unreachable. |
| `path` | `.` | Repository or project directory. |
| `config` | `aed.toml` when present | Config path. An explicit path must exist. |
| `strict` | `false` | Exit `1` when the verdict is `review`. |
| `enforce` | `true` | `false` runs in shadow mode: findings are reported without failing the step. Tool and reporting failures still fail the step. |
| `annotations` | `true` | Emit `::error`/`::warning`/`::notice` annotations for findings. |
| `summary` | `true` | Append the Markdown report to `$GITHUB_STEP_SUMMARY`. |
| `json-out` | `$RUNNER_TEMP/aed.json` | JSON report path. |

## Outputs

| Output | Example | Purpose |
|---|---|---|
| `verdict` | `block` | `allow`, `review`, `block`, or `error` when a valid JSON report cannot be produced or saved. |
| `exit-code` | `2` | aed exit code before `enforce` is applied, or `2` if the JSON report path prevented the check from starting. |
| `base` | `9f1c…` | Resolved base commit. |
| `errors` / `warnings` / `infos` | `1` | Finding counts. |
| `json` | `/home/runner/work/…/aed.json` | Absolute report path. |

```yaml
- id: aed
  uses: tralamazza/aedificatoria@v0.1.7
  with:
    strict: true
- if: steps.aed.outputs.verdict == 'review'
  run: echo "warnings require review"
```

## Base resolution

The action reads `$GITHUB_EVENT_PATH` and tries, in order:

| Event | Candidate |
|---|---|
| `merge_group` | `merge_group.base_sha` |
| `pull_request` | `pull_request.base.sha` |
| `push` | `before`, unless the all-zero SHA |

If the commit is absent it runs `git fetch --depth=1 origin <sha>`. A new branch
or an unreachable event commit falls back to `git merge-base` with the default
branch. In a shallow checkout the action fetches history for both the default
branch and the exact checked-out tip, then deepens them in bounded rounds if
needed. If no base resolves, the step fails. Explicit `base:` inputs fail if
unreachable rather than falling back to a different commit.

`pull_request` uses the merge commit that `actions/checkout` checks out by
default. The diff against `base.sha` is still the PR change set.

## Permissions and forks

The check itself needs `contents: read`. Annotations and the job summary need no
extra permission and work on fork PRs with the read-only token. The published
action runs Python from a temporary virtual environment, outside the caller
checkout. The checkout is passed as analysis input, not used for Python
imports. Workflow command processing is paused while the action logs
diagnostics. The action validates the CLI's JSON before rendering plain
logs, writing the report and optional summary, and emitting optional
GitHub annotations.
The action makes no write requests.

Use a trusted action ref for fork PRs. `uses: ./` runs the action code from the
caller checkout, and `version: source` installs code from the action checkout.
Do not use an untrusted action checkout in a privileged workflow such as
`pull_request_target`.

## Shadow mode

Start with `enforce: false`. Findings appear in the log and in annotations
and the summary when enabled, but they do not fail the step. `verdict` and
`exit-code` still report the real result, so a later step can gate on them.
Tool failures, missing or inconsistent reports, and errors writing enabled
reports still fail the step.

A `cargo-manifest` finding can stop analysis early. It still produces a
`block` report and is not enforced in shadow mode.

```yaml
- uses: tralamazza/aedificatoria@v0.1.7
  with:
    enforce: false
```

Flip to the default after the first week. In shadow mode, `strict: true`
can change the reported exit code for warnings, but warnings still do not
fail the step.

## First setup

```sh
aed init --github --baseline
git add aed.toml aed-baseline.json docs/decisions .github/workflows/aed.yml
git commit
```

The first ADR is created as accepted. The guard reports one `guard-config`
warning for adding the baseline; it does not block by default. With
`strict: true` or `fail_on_warn = true`, mark the setup PR as intentional.

## Monorepos

`path:` selects the directory passed to `aed check --path`; because Git resolves
upward, the diff still covers the whole repository and `aed.toml` is read from
the repository root. Per-package diff scoping is not supported yet.

## Exit codes

| Exit | Verdict | Step result |
|---:|---|---|
| `0` | `allow` | success |
| `0` | `review` | success; warnings annotated |
| `1` | `review` + strict | failure |
| `2` | `block` | failure |
| `2` | CLI/config/git or reporting error | failure, even in shadow mode |

## Troubleshooting

- **Version not found on PyPI**: the action defaults to the version in its own
  `pyproject.toml`; pin a released tag, or use `version: source` for an
  unreleased branch. Version overrides, including `0.1.7`, must emit a
  compatible `aed check --json` report.
- **Base not resolved**: pass `base:`; for new branches, ensure the job can
  fetch `origin`.
- **No annotations**: check `annotations: true` and that the token is not
  restricted from reading the repository.
- **Too many findings**: GitHub caps annotations at 10 per step and 50 per job.
  The action emits the worst first; the full set is in the job summary and
  `aed.json`.
