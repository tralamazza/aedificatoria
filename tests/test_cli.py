from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from aedificatoria.adr import create_adr
from aedificatoria.cli import main
from aedificatoria.config import Config


def test_cli_adr_cannot_self_accept(repo: Path):
    with pytest.raises(SystemExit):
        main(["adr", "new", "unsafe", "--status", "accepted", "--path", str(repo)])


def test_report_escapes_terminal_controls():
    from aedificatoria.report import safe_text

    assert safe_text("bad\x1b]52;c;payload") == "bad\\x1b]52;c;payload"


def test_adr_rejects_escaping_paths(tmp_path: Path):
    with pytest.raises(ValueError):
        create_adr(tmp_path, "escape", config=Config(adr_dir="../../outside"))

    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "decisions").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        create_adr(tmp_path, "symlink", config=Config())


def test_cli_init_and_adr(repo: Path):
    assert main(["init", "--path", str(repo)]) == 0
    assert (repo / "aed.toml").exists()
    first = list((repo / "docs" / "decisions").glob("0001-*.md"))
    assert len(first) == 1

    assert main(["adr", "new", "Use a queue", "--path", str(repo)]) == 0
    second = list((repo / "docs" / "decisions").glob("0002-*.md"))
    assert len(second) == 1
    assert "## Decision" in second[0].read_text(encoding="utf-8")

    assert main(["rules", "--path", str(repo)]) == 0


def test_cli_check_json_blocks_one_way_door(repo: Path, commit, write, capsys):
    write(repo, "README.md", "base\n")
    commit(repo)
    write(repo, "migrations/0001_init.sql", "create table t;\n")

    code = main(["check", "--path", str(repo), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["verdict"] == "block"
    assert any(item["rule"] == "one-way-door" for item in payload["findings"])


def test_cli_staged_checks_index_not_worktree(repo: Path, commit, write, capsys):
    strong = "def test_one():\n    assert 1 == 1\n    assert 2 == 2\n"
    weak = "def test_one():\n    assert 1 == 1\n"
    write(repo, "tests/test_app.py", strong)
    commit(repo)

    write(repo, "tests/test_app.py", weak)
    subprocess.run(["git", "-C", str(repo), "add", "tests/test_app.py"], check=True)
    write(repo, "tests/test_app.py", strong)

    assert main(["check", "--path", str(repo), "--json"]) == 0
    capsys.readouterr()
    assert main(["check", "--path", str(repo), "--staged", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "block"
    assert any(item["rule"] == "test-tampering" for item in payload["findings"])


def test_cli_staged_checks_staged_config(repo: Path, commit, write, capsys):
    strong = "[aed]\nblock_removed_tests = true\n"
    weak = "[aed]\nblock_removed_tests = false\n"
    write(repo, "aed.toml", strong)
    commit(repo)

    write(repo, "aed.toml", weak)
    subprocess.run(["git", "-C", str(repo), "add", "aed.toml"], check=True)
    write(repo, "aed.toml", strong)

    assert main(["check", "--path", str(repo), "--json"]) == 0
    capsys.readouterr()
    assert main(["check", "--path", str(repo), "--staged", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert any(item["rule"] == "guard-config" for item in payload["findings"])


@pytest.mark.parametrize("staged", [False, True])
def test_cli_base_comes_from_committed_policy(repo: Path, commit, write, capsys, staged):
    older_policy = '[aed]\nbase = "older"\n'
    write(repo, "aed.toml", older_policy)
    commit(repo, "older policy")
    subprocess.run(["git", "-C", str(repo), "branch", "older"], check=True)

    write(repo, "aed.toml", '[aed]\nbase = "HEAD"\n')
    commit(repo, "current policy")
    expected_base = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()

    write(repo, "aed.toml", older_policy)
    args = ["check", "--path", str(repo), "--json"]
    if staged:
        subprocess.run(["git", "-C", str(repo), "add", "aed.toml"], check=True)
        args.append("--staged")
    assert main(args) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["base"] == expected_base
    assert any(item["rule"] == "guard-config" for item in payload["findings"])


def test_cli_uses_committed_custom_config_base(repo: Path, commit, write, capsys):
    path = "policy/guard[ci].toml"
    write(repo, path, '[aed]\nbase = "comparison"\n')
    commit(repo, "comparison point")
    subprocess.run(["git", "-C", str(repo), "branch", "comparison"], check=True)
    expected = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "comparison"], text=True
    ).strip()
    write(repo, "README.md", "a later committed change\n")
    commit(repo, "document project")

    assert main(["check", "--path", str(repo), "--config", str(repo / path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["base"] == expected
    assert payload["changed"]["files"] == 1


def test_cli_does_not_follow_symlink_for_committed_base(repo: Path, commit, write, capsys):
    write(repo, "policy.toml", '[aed]\nbase = "HEAD"\n')
    path = repo / "aed.toml"
    path.symlink_to("policy.toml")
    commit(repo)
    path.unlink()
    write(repo, "aed.toml", '[aed]\nbase = "HEAD"\n')

    assert main(["check", "--path", str(repo)]) == 2
    assert "must be a regular file" in capsys.readouterr().err


def test_cli_reports_unavailable_committed_config_blob(repo: Path, commit, write, monkeypatch, capsys):
    from aedificatoria import git

    write(repo, "aed.toml", '[aed]\nbase = "HEAD"\n')
    commit(repo)
    head = git.resolve_commit(repo, "HEAD")
    real_git = git._git

    def run_git(root, *args, **kwargs):
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, stdout=b"100644 blob abc BAD\taed.toml\0")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(git, "_git", run_git)
    assert main(["check", "--path", str(repo)]) == 2
    assert f"aed.toml at {head[:12]}: blob size unavailable" in capsys.readouterr().err


def test_cli_rejects_oversized_committed_config(repo: Path, commit, write, capsys):
    limit = 1024 * 1024
    write(repo, "aed.toml", "#" + " " * limit)
    commit(repo)
    write(repo, "aed.toml", "[aed]\n")

    assert main(["check", "--path", str(repo)]) == 2
    error = capsys.readouterr().err
    assert "aed.toml at " in error and f"exceeds {limit} bytes" in error


def test_cli_staged_honors_hook_index(repo: Path, commit, write, capsys, monkeypatch, tmp_path):
    strong = "def test_one():\n    assert 1 == 1\n    assert 2 == 2\n"
    weak = "def test_one():\n    assert 1 == 1\n"
    write(repo, "tests/test_app.py", strong)
    commit(repo)

    alt = tmp_path / "next-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(alt)}
    subprocess.run(["git", "-C", str(repo), "read-tree", "HEAD"], env=env, check=True)
    write(repo, "tests/test_app.py", weak)
    subprocess.run(
        ["git", "-C", str(repo), "add", "tests/test_app.py"], env=env, check=True
    )
    write(repo, "tests/test_app.py", strong)
    monkeypatch.setenv("GIT_INDEX_FILE", str(alt))

    assert main(["check", "--path", str(repo), "--staged", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert any(item["rule"] == "test-tampering" for item in payload["findings"])


def test_cli_malformed_config_returns_two(repo: Path, commit, write, capsys):
    write(repo, "README.md", "base\n")
    commit(repo)
    write(repo, "aed.toml", "aed = [\n")

    assert main(["check", "--path", str(repo)]) == 2
    captured = capsys.readouterr()
    assert "aed:" in captured.err
    assert "Traceback" not in captured.err


def test_cli_explicit_missing_config_returns_two(repo: Path, commit, write, capsys):
    write(repo, "README.md", "base\n")
    commit(repo)

    assert main(["check", "--path", str(repo), "--config", "missing.toml"]) == 2
    assert "config not found" in capsys.readouterr().err


def test_cli_check_allows_clean_tree(repo: Path, commit, write, capsys):
    write(repo, "README.md", "base\n")
    commit(repo)

    code = main(["check", "--path", str(repo), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["verdict"] == "allow"
    assert payload["changed"]["files"] == 0


def test_cli_doctor_json(capsys):
    from aedificatoria import doctor

    code = main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    names = {item["name"] for item in payload["tools"]}
    assert {"python", "git", "tree-sitter", "cargo", "gh", "glab"} <= names
    assert payload["required_missing"] == []
    assert doctor.ok(doctor.collect())


def test_cli_doctor_reports_missing_required(monkeypatch, capsys):
    from aedificatoria import doctor

    monkeypatch.setattr(
        doctor,
        "collect",
        lambda: [doctor.ToolStatus("git", "binary", True, False, "", "", False)],
    )
    code = main(["doctor"])
    output = capsys.readouterr().out
    assert code == 1
    assert "[missing] git" in output
    assert "required: missing git" in output


def test_doctor_optional_missing_is_not_a_failure():
    from aedificatoria import doctor

    tools = [doctor.ToolStatus("glab", "binary", False, False, "", "GitLab MR audits", True)]
    assert doctor.ok(tools)
    assert "optional: missing glab" in doctor.render_text(tools)


def test_cli_subdir_commands_use_repository_root(repo: Path, write, capsys):
    write(repo, "README.md", "base\n")
    nested = repo / "nested"
    nested.mkdir()

    assert main(["init", "--path", str(nested)]) == 0
    assert (repo / "aed.toml").is_file()
    assert not (nested / "aed.toml").exists()

    assert main(["adr", "new", "Nested", "--path", str(nested)]) == 0
    assert list((repo / "docs" / "decisions").glob("0002-*.md"))

    assert main(["rules", "--path", str(nested)]) == 0
    output = capsys.readouterr().out
    assert "exclude:" in output
    assert "block flags:" in output


def test_cli_strict_warning_exit_codes(repo: Path, commit, write, capsys):
    write(repo, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"-q\"\n")
    commit(repo)
    write(repo, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"\"\n")

    assert main(["check", "--path", str(repo)]) == 0
    capsys.readouterr()
    assert main(["check", "--path", str(repo), "--strict"]) == 1


def test_cli_fail_on_warn_config(repo: Path, commit, write, capsys):
    write(repo, "aed.toml", "[aed]\nfail_on_warn = true\n")
    write(repo, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"-q\"\n")
    commit(repo)
    write(repo, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"\"\n")

    assert main(["check", "--path", str(repo)]) == 1
    assert "test-config" in capsys.readouterr().out


def test_cli_writes_json_and_summary(repo: Path, commit, write, capsys, tmp_path: Path):
    write(repo, "README.md", "base\n")
    commit(repo)
    write(repo, "migrations/0001_init.sql", "create table t;\n")
    report = tmp_path / "aed.json"
    summary = tmp_path / "summary.md"

    code = main(
        [
            "check",
            "--path",
            str(repo),
            "--json-out",
            str(report),
            "--summary",
            str(summary),
        ]
    )

    assert code == 2
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["verdict"] == "block"
    assert any(item["rule"] == "one-way-door" for item in payload["findings"])
    text = summary.read_text(encoding="utf-8")
    assert "## Aedificatoria: BLOCK" in text
    assert "one-way-door" in text
    assert "VERDICT: BLOCK" in capsys.readouterr().out


def test_cli_github_annotations(repo: Path, commit, write, capsys):
    write(repo, "README.md", "base\n")
    commit(repo)
    write(repo, "migrations/0001_init.sql", "create table t;\n")

    assert main(["check", "--path", str(repo), "--github-annotations"]) == 2
    out = capsys.readouterr().out
    start, verdict, end, annotation, *_ = (
        line for line in out.splitlines() if line.startswith(("::", "VERDICT"))
    )
    token = start.removeprefix("::stop-commands::")
    assert token != start and token
    assert end == f"::{token}::"
    assert annotation.startswith("::error title=aed%3A one-way-door,file=migrations/0001_init.sql")
    assert verdict.startswith("VERDICT: BLOCK")


def test_cli_rejects_json_with_annotations(repo: Path, capsys):
    assert main(["check", "--path", str(repo), "--json", "--github-annotations"]) == 2
    assert "--json-out" in capsys.readouterr().err


def test_cli_init_github_and_baseline(repo: Path, write, commit, capsys):
    from aedificatoria import __version__

    write(repo, "src/app.py", "answer = 42\n")
    commit(repo)

    assert main(["init", "--github", "--baseline", "--path", str(repo)]) == 0
    workflow = repo / ".github" / "workflows" / "aed.yml"
    assert workflow.is_file()
    text = workflow.read_text(encoding="utf-8")
    assert f"tralamazza/aedificatoria@v{__version__}" in text
    assert "merge_group:" in text
    baseline = repo / "aed-baseline.json"
    original = baseline.read_bytes()
    output = capsys.readouterr().out
    assert "created  .github/workflows/aed.yml" in output
    assert "created  aed-baseline.json" in output

    write(repo, "src/app.py", "answer = 42\n\ndef extra():\n    return answer\n")
    assert main(["init", "--github", "--baseline", "--path", str(repo)]) == 0
    output = capsys.readouterr().out
    assert "exists   .github/workflows/aed.yml" in output
    assert "exists   aed-baseline.json" in output
    assert baseline.read_bytes() == original
