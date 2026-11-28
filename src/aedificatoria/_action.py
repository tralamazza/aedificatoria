"""GitHub Actions plumbing for isolated installation, base resolution and reporting.

Internal to the repository's composite action. This module is not part of the
stable ``aed`` CLI surface.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import BinaryIO

from .model import Finding
from .report import (
    _render_summary,
    _render_text,
    _suspend_workflow_commands,
    counts,
    render_annotations,
    verdict,
)

ZERO_SHA = "0" * 40
SHALLOW_FETCH_OPTIONS = (("--depth=50",), ("--deepen=200",), ("--deepen=1000",))


class ActionError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=env,
        )
    except OSError as exc:
        raise ActionError(f"could not run git: {exc}") from exc


def _valid_ref(ref: str) -> bool:
    return bool(ref) and not ref.startswith("-") and not any(
        char.isspace() or char == "\0" for char in ref
    )


def _commit(repo: Path, ref: str) -> str:
    if not _valid_ref(ref):
        return ""
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _fetch_commit(repo: Path, remote: str, ref: str) -> bool:
    proc = _git(repo, "fetch", "--no-tags", "--depth=1", remote, ref)
    return proc.returncode == 0


def _fetch_history(repo: Path, remote: str, depth: tuple[str, ...], *refs: str) -> bool:
    return _git(repo, "fetch", "--no-tags", *depth, remote, *refs).returncode == 0


def _merge_base(repo: Path, left: str, right: str) -> str:
    proc = _git(repo, "merge-base", left, right)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def event_base(event: dict) -> str:
    """Return the base commit candidate encoded in a GitHub event payload."""
    merge_group = event.get("merge_group")
    if isinstance(merge_group, dict):
        sha = merge_group.get("base_sha")
        if isinstance(sha, str) and sha:
            return sha
    pull_request = event.get("pull_request")
    if isinstance(pull_request, dict):
        base = pull_request.get("base")
        if isinstance(base, dict):
            sha = base.get("sha")
            if isinstance(sha, str) and sha:
                return sha
    before = event.get("before")
    return before if isinstance(before, str) else ""


def _parent(repo: Path, remote: str, head: str) -> str:
    parent = _commit(repo, "HEAD~1")
    if parent:
        return parent
    _fetch_history(repo, remote, ("--deepen=1",), head)
    return _commit(repo, "HEAD~1")


def _resolve_fallback(repo: Path, default_branch: str, remote: str) -> str:
    if not _valid_ref(default_branch) or not _valid_ref(remote):
        raise ActionError("cannot resolve a base commit; pass the base input")
    head = _commit(repo, "HEAD")
    if not head:
        raise ActionError("HEAD is not a commit; pass the base input")
    refspec = f"+refs/heads/{default_branch}:refs/remotes/{remote}/{default_branch}"
    shallow = _git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    depths = SHALLOW_FETCH_OPTIONS if shallow else ((),)
    for index, depth in enumerate(depths):
        # An exact SHA also works for detached checkouts and single-branch fetches.
        fetched = shallow and _fetch_history(repo, remote, depth, refspec, head)
        if not fetched:
            # A locally created HEAD need not be available from the remote.
            fetched = _fetch_history(repo, remote, depth, refspec)
        if not fetched and index == 0:
            raise ActionError(
                f"could not fetch {remote}/{default_branch}; pass the base input"
            )
        base = _merge_base(repo, head, f"refs/remotes/{remote}/{default_branch}")
        if base and base != head:
            return base
        if base == head:
            parent = _parent(repo, remote, head)
            if parent:
                return parent
            break
    raise ActionError(
        f"could not find a merge base with {remote}/{default_branch}; "
        "pass the base input or check out full history"
    )


def _resolve_commit(repo: Path, remote: str, candidate: str) -> str:
    """Resolve a local ref, or fetch it (branch names, remote refs, SHAs)."""
    sha = _commit(repo, candidate)
    if sha:
        return sha
    fetch_ref = candidate
    prefix = f"{remote}/"
    if fetch_ref.startswith(prefix):
        fetch_ref = fetch_ref[len(prefix) :]
    if not _valid_ref(fetch_ref) or not _fetch_commit(repo, remote, fetch_ref):
        return ""
    for ref in (
        candidate,
        "FETCH_HEAD",
        f"{remote}/{candidate}",
        f"{remote}/{fetch_ref}",
    ):
        sha = _commit(repo, ref)
        if sha:
            return sha
    return ""


def resolve_base(
    repo: Path,
    event: dict,
    *,
    default_branch: str,
    explicit: str = "",
    remote: str = "origin",
) -> str:
    """Resolve and, when needed, fetch the commit the diff is measured against."""
    candidate = explicit.strip()
    if candidate:
        if not _valid_ref(candidate):
            raise ActionError(f"invalid base input: {candidate!r}")
        sha = _resolve_commit(repo, remote, candidate)
        if not sha:
            raise ActionError(f"base {candidate!r} is not reachable from {remote}")
        return sha

    candidate = event_base(event)
    if candidate and candidate != ZERO_SHA:
        sha = _resolve_commit(repo, remote, candidate)
        if sha:
            return sha
    return _resolve_fallback(repo, default_branch, remote)


def _read_event(path: str) -> dict:
    if not path:
        return {}
    event_path = Path(path)
    if not event_path.is_file():
        raise ActionError(f"event payload not found: {path}")
    try:
        payload = json.loads(event_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ActionError(f"could not read event payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise ActionError("event payload is not a JSON object")
    return payload


def _output_value(value: object) -> str:
    return str(value).replace("\r", " ").replace("\n", " ")


def _run_logged(
    command: list[str], directory: Path, *, stdout: BinaryIO | None = None
) -> int:
    # The runner parses both streams. Replay diagnostics while commands are suspended.
    env = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("PYTHON")
    }
    env.update(PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1")
    with subprocess.Popen(
        command,
        cwd=directory,
        env=env,
        stdout=subprocess.PIPE if stdout is None else stdout,
        stderr=subprocess.STDOUT if stdout is None else subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as process:
        diagnostics = process.stdout if stdout is None else process.stderr
        assert diagnostics is not None
        for line in diagnostics:
            print(line.rstrip("\n"), flush=True)
        code = process.wait()
    return code if code >= 0 else 128 - code


def _install(action_path: Path, directory: Path, version: str) -> Path:
    if not version:
        with (action_path / "pyproject.toml").open("rb") as handle:
            version = tomllib.load(handle)["project"]["version"]
    venv = directory / "venv"
    if _run_logged([sys.executable, "-I", "-S", "-m", "venv", str(venv)], directory):
        raise ActionError("could not create aedificatoria's virtual environment")
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirement = str(action_path) if version == "source" else f"aedificatoria=={version}"
    if _run_logged(
        [
            str(python), "-I", "-m", "pip", "--isolated", "install",
            "--disable-pip-version-check", "--quiet", requirement,
        ],
        directory,
    ):
        raise ActionError("could not install aedificatoria")
    print(f"aedificatoria {version} (python: {python})", flush=True)
    return python


def _cmd_resolve_base(args: argparse.Namespace) -> int:
    repo = Path(args.path).resolve()
    event = _read_event(args.event)
    sha = resolve_base(
        repo,
        event,
        default_branch=args.default_branch,
        explicit=args.base,
        remote=args.remote,
    )
    print(sha)
    return 0


def _read_report(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ActionError(f"could not read report: {exc}") from exc
    if not isinstance(payload, dict):
        raise ActionError("report is not a JSON object")
    return payload


def _write_outputs(payload: dict, path: Path | None, code: int, output: str) -> None:
    counts = payload.get("counts")
    if not isinstance(counts, dict):
        counts = {}
    lines = [
        ("verdict", payload.get("verdict", "")),
        ("base", payload.get("base", "")),
        ("errors", counts.get("error", 0)),
        ("warnings", counts.get("warn", 0)),
        ("infos", counts.get("info", 0)),
        ("exit-code", code),
        ("json", path.resolve() if path is not None else ""),
    ]
    text = "".join(f"{name}={_output_value(value)}\n" for name, value in lines)
    if output:
        try:
            with Path(output).open("a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            raise ActionError(f"could not write step outputs: {exc}") from exc
    else:
        sys.stdout.write(text)


def _cmd_outputs(args: argparse.Namespace) -> int:
    path = Path(args.json)
    _write_outputs(_read_report(path), path, args.exit_code, args.output)
    return 0


def _report_findings(payload: dict) -> list[Finding]:
    findings: list[Finding] = []
    items = payload.get("findings")
    if not isinstance(items, list):
        raise ActionError("report findings are not a list")
    for item in items:
        if not isinstance(item, dict):
            raise ActionError("report finding is not a JSON object")
        rule = item.get("rule")
        severity = item.get("severity")
        message = item.get("message")
        path = item.get("path", "")
        line = item.get("line")
        evidence = item.get("evidence", "")
        if (
            not all(isinstance(value, str) for value in (rule, severity, message, path, evidence))
            or severity not in ("error", "warn", "info")
            or ("line" in item and type(line) is not int)
        ):
            raise ActionError("report contains an invalid finding")
        findings.append(Finding(rule, severity, message, path, line, evidence))
    return findings


def _report_change_totals(payload: dict) -> tuple[int, int, int]:
    changed = payload.get("changed")
    if not isinstance(changed, dict) or any(
        type(changed.get(key)) is not int or changed[key] < 0
        for key in ("files", "added", "deleted")
    ):
        raise ActionError("aed report contains invalid change totals")
    return changed["files"], changed["added"], changed["deleted"]


def _check_report(
    raw: bytes, base: str, code: int, *, strict: bool
) -> tuple[dict, list[Finding], tuple[int, int, int]]:
    if not raw:
        raise ActionError("aed stdout contained no report")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ActionError(f"could not decode aed report: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("tool") != "aedificatoria":
        raise ActionError("aed report is not an aedificatoria JSON object")
    if payload.get("base") != base:
        raise ActionError("aed report base does not match the resolved base")

    changed = _report_change_totals(payload)

    findings = _report_findings(payload)
    totals = payload.get("counts")
    if (
        not isinstance(totals, dict)
        or any(type(value) is not int for value in totals.values())
        or totals != counts(findings)
    ):
        raise ActionError("aed report counts do not match its findings")
    result = verdict(findings)
    if payload.get("verdict") != result:
        raise ActionError("aed report verdict does not match its findings")
    # Review may exit 1 without --strict when the guard config enables fail_on_warn.
    expected_codes = {"allow": (0,), "review": (1,) if strict else (0, 1), "block": (2,)}
    if code not in expected_codes[result]:
        raise ActionError(f"aed exit {code} is inconsistent with the report verdict {result}")
    return payload, findings, changed


def _append_summary(path: Path, text: str) -> None:
    try:
        with path.open("a", encoding="utf-8") as handle:
            if handle.tell():
                handle.write("\n")
            handle.write(text)
    except OSError as exc:
        raise ActionError(f"could not write step summary: {exc}") from exc


def _report_error(base: str, code: int, output: str, message: str, detail: Exception) -> str:
    print(f"aed: {detail}", flush=True)
    _write_outputs({"verdict": "error", "base": base}, None, code, output)
    return f"::error title=aedificatoria::{message}; see the log"


def _cmd_run(args: argparse.Namespace) -> tuple[int, str]:
    env = os.environ
    workspace = Path(args.workspace).resolve()
    runner_temp = Path(env["RUNNER_TEMP"]).resolve()
    repo = (workspace / env.get("INPUT_PATH", ".")).resolve()
    json_path = workspace / (env.get("INPUT_JSON_OUT") or runner_temp / "aed.json")
    summary = env.get("GITHUB_STEP_SUMMARY", "")
    strict = env.get("INPUT_STRICT") == "true"
    shadow = env.get("INPUT_ENFORCE", "true") != "true"
    output = env["GITHUB_OUTPUT"]

    with tempfile.TemporaryDirectory(prefix="aed-", dir=runner_temp) as temp:
        directory = Path(temp)
        python = _install(Path(args.action_path), directory, env.get("INPUT_VERSION", ""))
        base = resolve_base(
            repo,
            _read_event(env.get("GITHUB_EVENT_PATH", "")),
            default_branch=env.get("DEFAULT_BRANCH", ""),
            explicit=env.get("INPUT_BASE", ""),
        )
        print(f"base: {base}", flush=True)
        command = [
            str(python), "-I", "-m", "aedificatoria", "check",
            "--path", str(repo), "--base", base, "--json",
        ]
        if config := env.get("INPUT_CONFIG"):
            command.extend(("--config", config))
        if strict:
            command.append("--strict")
        try:
            json_path.unlink(missing_ok=True)
        except OSError as exc:
            return 2, _report_error(base, 2, output, "could not prepare JSON report path", exc)
        # Stdout is the release-neutral completion channel. In --json-only mode
        # the CLI has no additional report sink that can fail after emitting it.
        with tempfile.TemporaryFile(dir=directory) as capture:
            code = _run_logged(command, directory, stdout=capture)
            capture.seek(0)
            raw = capture.read()

    try:
        payload, findings, changes = _check_report(raw, base, code, strict=strict)
    except ActionError as exc:
        if raw:
            print(raw.decode("utf-8", errors="replace").rstrip("\n"))
        return code or 2, _report_error(
            base, code, output, f"aed could not produce a valid report (exit {code})", exc
        )
    print(_render_text(findings, base, *changes), flush=True)
    try:
        json_path.write_bytes(raw)
    except OSError as exc:
        return 2, _report_error(base, code, output, "could not write JSON report", exc)
    _write_outputs(payload, json_path, code, output)
    annotations = (
        render_annotations(findings) if env.get("INPUT_ANNOTATIONS", "true") == "true" else ""
    )
    if summary and env.get("INPUT_SUMMARY", "true") == "true":
        text = _render_summary(findings, base, *changes)
        if shadow:
            text += "\n> Shadow mode: findings are reported but not enforced.\n"
        _append_summary(Path(summary), text)
    if shadow:
        print("aed: shadow mode (enforce=false); not failing")
        return 0, annotations
    return code, annotations


def _run_workflow(args: argparse.Namespace) -> int:
    with _suspend_workflow_commands():
        try:
            code, annotations = _cmd_run(args)
        except Exception as exc:
            print(f"aed: {exc}", flush=True)
            return 2
    if annotations:
        print(annotations, flush=True)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aedificatoria._action")
    sub = parser.add_subparsers(dest="cmd", required=True)

    resolve = sub.add_parser("resolve-base", help="Resolve and fetch the diff base")
    resolve.add_argument("--path", default=".")
    resolve.add_argument("--event", default=os.environ.get("GITHUB_EVENT_PATH", ""))
    resolve.add_argument("--base", default="")
    resolve.add_argument("--default-branch", default="")
    resolve.add_argument("--remote", default="origin")

    outputs = sub.add_parser("outputs", help="Write action outputs from a report")
    outputs.add_argument("--json", required=True)
    outputs.add_argument("--exit-code", type=int, default=0)
    outputs.add_argument("--output", default=os.environ.get("GITHUB_OUTPUT", ""))

    run = sub.add_parser("run", help="Install and run the guard for a composite action")
    run.add_argument("--action-path", required=True)
    run.add_argument("--workspace", required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "resolve-base":
            return _cmd_resolve_base(args)
        if args.cmd == "run":
            return _run_workflow(args)
        return _cmd_outputs(args)
    except ActionError as exc:
        print(f"aed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
