from __future__ import annotations

import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from aedificatoria import _action
from aedificatoria.model import ChangedFile, Finding
from aedificatoria.report import render_annotations, render_summary


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    return _git(path, "symbolic-ref", "--short", "HEAD")


def test_event_base_prefers_merge_group_and_pr():
    assert (
        _action.event_base(
            {"merge_group": {"base_sha": "merge"}, "before": "push"}
        )
        == "merge"
    )
    assert (
        _action.event_base(
            {"pull_request": {"base": {"sha": "pr"}}, "before": "push"}
        )
        == "pr"
    )
    assert _action.event_base({"before": "push"}) == "push"
    assert _action.event_base({}) == ""


def test_resolve_base_explicit_commit(repo: Path, commit, write):
    write(repo, "a.txt", "x\n")
    commit(repo)
    head = _git(repo, "rev-parse", "HEAD")
    assert _action.resolve_base(repo, {}, default_branch="main", explicit="HEAD") == head


def test_resolve_base_fetches_event_commit(tmp_path: Path):
    source = tmp_path / "source"
    _init_repo(source)
    (source / "a.txt").write_text("one\n", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-qm", "one")
    first = _git(source, "rev-parse", "HEAD")
    (source / "a.txt").write_text("two\n", encoding="utf-8")
    _git(source, "commit", "-qam", "two")

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth=1", f"file://{source}", str(clone)],
        check=True,
    )
    unresolved = subprocess.run(
        ["git", "-C", str(clone), "cat-file", "-e", f"{first}^{{commit}}"],
        capture_output=True,
    )
    assert unresolved.returncode != 0

    assert _action.resolve_base(clone, {"before": first}, default_branch="main") == first
    subprocess.run(
        ["git", "-C", str(clone), "cat-file", "-e", f"{first}^{{commit}}"],
        check=True,
    )


def test_resolve_base_explicit_branch_fetches(tmp_path: Path):
    source = tmp_path / "source"
    branch = _init_repo(source)
    (source / "a.txt").write_text("one\n", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-qm", "one")
    head = _git(source, "rev-parse", "HEAD")

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth=1", f"file://{source}", str(clone)],
        check=True,
    )
    _git(clone, "checkout", "--detach")
    _git(clone, "branch", "-D", branch)

    assert (
        _action.resolve_base(clone, {}, default_branch=branch, explicit=branch) == head
    )
    assert (
        _action.resolve_base(
            clone, {}, default_branch=branch, explicit=f"origin/{branch}"
        )
        == head
    )


def test_resolve_base_merge_base_fallback(tmp_path: Path):
    source = tmp_path / "source"
    branch = _init_repo(source)
    (source / "a.txt").write_text("one\n", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-qm", "one")
    first = _git(source, "rev-parse", "HEAD")

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth=1", f"file://{source}", str(clone)],
        check=True,
    )
    _git(clone, "config", "user.email", "test@example.com")
    _git(clone, "config", "user.name", "Test")
    (clone / "b.txt").write_text("b\n", encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", "local")

    assert _action.resolve_base(clone, {}, default_branch=branch) == first


def test_resolve_base_deepens_detached_feature_tip(tmp_path: Path):
    source = tmp_path / "source"
    default_branch = _init_repo(source)
    _git(source, "commit", "--allow-empty", "-qm", "fork point")
    fork = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-qb", "aed-feature")
    _git(source, "commit", "--allow-empty", "-qm", "feature parent")
    _git(source, "commit", "--allow-empty", "-qm", "feature tip")
    tip = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-q", default_branch)
    _git(source, "commit", "--allow-empty", "-qm", "advance default")

    checkout = tmp_path / "checkout"
    _init_repo(checkout)
    _git(checkout, "remote", "add", "origin", source.as_uri())
    _git(
        checkout, "fetch", "--depth=1", "--no-tags", "origin",
        f"+{tip}:refs/remotes/origin/aed-feature",
    )
    _git(checkout, "checkout", "--detach", "refs/remotes/origin/aed-feature")
    assert _git(checkout, "rev-list", "--count", "HEAD") == "1"

    event = {"before": _action.ZERO_SHA}
    with pytest.raises(_action.ActionError, match="not reachable"):
        _action.resolve_base(
            checkout, event, default_branch=default_branch, explicit="absent-base"
        )
    assert _action.resolve_base(checkout, event, default_branch=default_branch) == fork


def test_resolve_base_without_remote_raises(repo: Path):
    with pytest.raises(_action.ActionError):
        _action.resolve_base(repo, {}, default_branch="main")


def test_resolve_base_rejects_option_like_input(repo: Path):
    with pytest.raises(_action.ActionError):
        _action.resolve_base(repo, {}, default_branch="main", explicit="--upload-pack=x")


def test_outputs_writes_step_outputs(tmp_path: Path):
    report = tmp_path / "aed.json"
    report.write_text(
        json.dumps(
            {
                "verdict": "review",
                "base": "abc123",
                "counts": {"error": 0, "warn": 2, "info": 1},
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "github-output"
    assert (
        _action.main(
            [
                "outputs",
                "--json",
                str(report),
                "--exit-code",
                "1",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    lines = output.read_text(encoding="utf-8").splitlines()
    assert "verdict=review" in lines
    assert "base=abc123" in lines
    assert "warnings=2" in lines
    assert "exit-code=1" in lines
    assert f"json={report.resolve()}" in lines


def test_outputs_missing_report_returns_two(tmp_path: Path):
    code = _action.main(
        [
            "outputs",
            "--json",
            str(tmp_path / "missing.json"),
            "--output",
            str(tmp_path / "out"),
        ]
    )
    assert code == 2


@pytest.mark.parametrize("capture_report", [False, True])
def test_run_logged_keeps_diagnostics(tmp_path: Path, monkeypatch, capsys, capture_report):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "caller"))
    capture = (tmp_path / "report").open("w+b") if capture_report else nullcontext()
    with capture as stdout:
        code = _action._run_logged(
            [
                sys.executable, "-I", "-S", "-c",
                "import os, sys; assert 'PYTHONPATH' not in os.environ; "
                "print('plain stdout', flush=True); sys.stderr.write('plain stderr')",
            ],
            tmp_path,
            stdout=stdout,
        )
        if stdout is not None:
            stdout.seek(0)
            assert stdout.read().splitlines() == [b"plain stdout"]
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert captured.out.splitlines() == (
        ["plain stderr"] if capture_report else ["plain stdout", "plain stderr"]
    )


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("enforced", 2),
        ("shadow", 0),
        ("disabled-sinks", 0),
        ("summary-write-error", 2),
        ("missing", 2),
        ("malformed", 2),
        ("incomplete", 2),
        ("invalid-finding", 2),
        ("inconsistent-counts", 2),
        ("inconsistent-verdict", 2),
        ("inconsistent-base", 2),
        ("inconsistent-exit", 2),
        ("allow-with-error-exit", 2),
    ],
)
def test_workflow_uses_one_isolated_versioned_check(
    repo: Path, commit, write, tmp_path: Path, monkeypatch, capsys,
    case: str, expected_code: int,
):
    write(repo, "example.py", "value = 1\n")
    commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    output = tmp_path / "step-output"
    summary = tmp_path / "step-summary"
    action = tmp_path / "pinned action"
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    report = tmp_path / "custom.json"
    report.write_text("stale", encoding="utf-8")
    valid = case in {"enforced", "shadow", "disabled-sinks", "summary-write-error"}
    summary_enabled = case != "disabled-sinks"
    annotations_enabled = case in {"enforced", "shadow", "summary-write-error"}
    if case == "summary-write-error":
        summary.mkdir()
    else:
        summary.write_text("existing summary\n", encoding="utf-8")
    settings = {
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_EVENT_PATH": "",
        "INPUT_VERSION": "0.1.7",
        "INPUT_BASE": base,
        "INPUT_PATH": repo.name,
        "INPUT_CONFIG": "custom.toml",
        "INPUT_JSON_OUT": report.name,
        "INPUT_STRICT": "true",
        "INPUT_ENFORCE": "true" if case == "enforced" else "false",
        "INPUT_SUMMARY": str(summary_enabled).lower(),
        "INPUT_ANNOTATIONS": str(annotations_enabled).lower(),
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)

    commands = []
    payload = {
        "tool": "aedificatoria",
        "verdict": "block",
        "base": base,
        "changed": {"files": 3, "added": 5, "deleted": 2},
        "counts": {"error": 1, "warn": 0, "info": 0},
        "findings": [{
            "rule": "public-api", "severity": "error",
            "message": "line one\nline two", "path": "example.py", "line": 1,
            "evidence": "evidence with | separator",
        }],
    }
    if case == "incomplete":
        del payload["changed"]
    if case == "invalid-finding":
        payload["findings"][0]["evidence"] = []
    if case == "inconsistent-counts":
        payload["counts"]["warn"] = 1
    if case == "inconsistent-verdict":
        payload["verdict"] = "allow"
    if case == "inconsistent-base":
        payload["base"] = "b" * 40
    if case == "allow-with-error-exit":
        payload.update(verdict="allow", counts={"error": 0, "warn": 0, "info": 0}, findings=[])
    raw = {
        "missing": b"",
        "malformed": b'{"tool": "aedificatoria"',
    }.get(case, (json.dumps(payload, indent=2) + "\n").encode())
    cli_code = 0 if case in {"missing", "inconsistent-exit"} else 2

    def run_logged(command, directory, *, stdout=None):
        assert directory.parent == runner_temp.resolve()
        commands.append(command)
        if command[3:5] != ["aedificatoria", "check"]:
            assert stdout is None
            return 0
        assert not report.exists()
        assert stdout is not None
        print("ordinary check diagnostic", flush=True)
        print("::error title=raw diagnostic::not a finding", flush=True)
        stdout.write(raw)
        return cli_code

    monkeypatch.setattr(_action, "_run_logged", run_logged)
    code = _action.main(
        ["run", "--workspace", str(tmp_path), "--action-path", str(action)]
    )
    assert code == expected_code
    bootstrap, install, check = commands
    assert bootstrap[1:5] == ["-I", "-S", "-m", "venv"]
    assert install[1:] == [
        "-I", "-m", "pip", "--isolated", "install",
        "--disable-pip-version-check", "--quiet", "aedificatoria==0.1.7",
    ]
    assert check == [
        install[0], "-I", "-m", "aedificatoria", "check", "--path",
        str(repo.resolve()), "--base", base, "--json", "--config", "custom.toml", "--strict",
    ]
    stops, *log = capsys.readouterr().out.splitlines()
    token = stops.removeprefix("::stop-commands::")
    assert stops == f"::stop-commands::{token}" and token
    assert all(token not in arg for command in commands for arg in command)
    resume = log.index(f"::{token}::")
    assert "ordinary check diagnostic" in log[:resume]
    raw_command = "::error title=raw diagnostic::not a finding"
    assert log.index(raw_command) < resume and raw_command not in log[resume + 1:]
    lines = output.read_text(encoding="utf-8").splitlines()
    if valid:
        assert any("changed 3 files (+5/-2)" in line for line in log[:resume])
        assert "VERDICT: BLOCK (1 errors, 0 warnings, 0 info)" in log[:resume]
        assert "        evidence: evidence with | separator" in log[:resume]
        assert {"verdict=block", "exit-code=2", "errors=1", f"json={report.resolve()}"} <= set(lines)
        assert report.read_bytes() == raw
        assert ("aed: shadow mode (enforce=false); not failing" in log[:resume]) == (
            case in {"shadow", "disabled-sinks"}
        )
        if case == "summary-write-error":
            assert any(line.startswith("aed: could not write step summary:") for line in log[:resume])
        else:
            text = summary.read_text(encoding="utf-8")
            if summary_enabled:
                assert text.startswith("existing summary\n\n## Aedificatoria: BLOCK\n")
                assert "3 files (+5/-2)" in text
                assert "evidence with \\| separator" in text
                assert ("Shadow mode" in text) == (case == "shadow")
            else:
                assert text == "existing summary\n"
        if annotations_enabled and case != "summary-write-error":
            assert log[resume + 1:] == [
                "::error title=aed%3A public-api,file=example.py,line=1::line one%0Aline two"
            ]
        else:
            assert not log[resume + 1:]
    else:
        assert not report.exists()
        assert summary.read_text(encoding="utf-8") == "existing summary\n"
        assert log[resume + 1].startswith("::error title=aedificatoria::")
        assert {"verdict=error", f"exit-code={cli_code}", "json="} <= set(lines)


@pytest.mark.parametrize(
    ("target", "exit_code", "message"),
    [
        ("directory", 2, "could not prepare JSON report path"),
        ("missing/aed.json", 0, "could not write JSON report"),
    ],
)
def test_workflow_json_artifact_failure_reports_error_in_shadow_mode(
    repo: Path, commit, write, tmp_path: Path, monkeypatch, capsys, target, exit_code, message,
):
    write(repo, "README.md", "base\n")
    commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    (tmp_path / "directory").mkdir()
    output = tmp_path / "step-output"
    for key, value in {
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "INPUT_PATH": str(repo),
        "INPUT_BASE": base,
        "INPUT_JSON_OUT": target,
        "INPUT_ENFORCE": "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(_action, "_install", lambda *args: Path(sys.executable))

    def run_logged(command, directory, *, stdout):
        stdout.write(json.dumps({
            "tool": "aedificatoria",
            "base": base,
            "verdict": "allow",
            "changed": {"files": 0, "added": 0, "deleted": 0},
            "counts": {"error": 0, "warn": 0, "info": 0},
            "findings": [],
        }).encode())
        return 0

    monkeypatch.setattr(_action, "_run_logged", run_logged)
    assert _action.main(["run", "--workspace", str(tmp_path), "--action-path", str(tmp_path)]) == 2
    assert {"verdict=error", f"base={base}", f"exit-code={exit_code}", "json="} <= set(
        output.read_text(encoding="utf-8").splitlines()
    )
    log = capsys.readouterr().out.splitlines()
    token = log[0].removeprefix("::stop-commands::")
    assert log[log.index(f"::{token}::") + 1:] == [
        f"::error title=aedificatoria::{message}; see the log"
    ]


def test_annotations_escape_and_rank():
    findings = [
        Finding("one-way-door", "error", "bad\nline", "migrations/x.sql", 3),
        Finding("complexity", "warn", "a,b: c", "src/x.py", 10),
        Finding("baseline", "info", "note", "aed-baseline.json"),
    ]
    text = render_annotations(findings)
    assert (
        "::error title=aed%3A one-way-door,file=migrations/x.sql,line=3::bad%0Aline"
        in text
    )
    assert "::warning title=aed%3A complexity,file=src/x.py,line=10::a,b: c" in text
    assert "::notice title=aed%3A baseline,file=aed-baseline.json::note" in text


def test_annotations_cap_errors():
    findings = [
        Finding("complexity", "error", f"e{index}", "src/a.py", index)
        for index in range(12)
    ]
    text = render_annotations(findings)
    assert text.count("::error ") == 10
    assert "2 additional finding(s) omitted" in text


def test_summary_has_verdict_remedy_and_escaping():
    findings = [
        Finding("one-way-door", "error", "changed | protected", "migrations/1.sql", 4)
    ]
    changed = [ChangedFile("M", "migrations/1.sql", added=1)]
    text = render_summary(findings, "a" * 40, changed)
    assert text.startswith("## Aedificatoria: BLOCK")
    assert "| ERROR | `one-way-door` | migrations/1.sql:4 | changed \\| protected |" in text
    assert "accepted ADR" in text


def test_summary_clean():
    text = render_summary([], "b" * 40, [])
    assert text.startswith("## Aedificatoria: ALLOW")
    assert "No findings." in text
