from __future__ import annotations

import json
from pathlib import Path

import pytest

from aedificatoria import baseline
from aedificatoria.checks import run_checks as run_all_checks
from aedificatoria.cli import main
from aedificatoria.config import Config
from aedificatoria.git import base_worktree, changed_files, resolve_commit
from aedificatoria.model import Context
from aedificatoria.report import verdict


def evaluate(repo: Path, config: Config | None = None):
    cfg = config or Config()
    commit = resolve_commit(repo, "HEAD")
    changed = changed_files(repo, commit)
    with base_worktree(repo, commit) as base_dir:
        context = Context(
            repo=repo,
            base_ref="HEAD",
            base_commit=commit,
            base_dir=base_dir,
            changed=changed,
            config=cfg,
        )
        return run_all_checks(context)


def snapshot(repo: Path, config: Config | None = None) -> None:
    cfg = config or Config()
    baseline.write(repo, cfg.baseline_path, baseline.collect(repo, cfg))


def test_baseline_write_rejects_escape_and_symlink(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("keep\n", encoding="utf-8")

    with pytest.raises(baseline.BaselineError):
        baseline.write(root, "../outside.json", {})
    (root / "aed-baseline.json").symlink_to(outside)
    with pytest.raises(baseline.BaselineError):
        baseline.write(root, "aed-baseline.json", {})
    with pytest.raises(baseline.BaselineError):
        baseline.load(root, "aed-baseline.json")
    assert outside.read_text(encoding="utf-8") == "keep\n"


def test_incremental_refreshes_package_initializers(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "_internal.py").write_text(
        "def handle(x):\n    return x\n", encoding="utf-8"
    )
    (root / "src" / "pkg" / "__init__.py").write_text(
        "from ._internal import handle\n", encoding="utf-8"
    )
    config = Config()
    first = baseline.collect(root, config)
    (root / "src" / "pkg" / "_internal.py").write_text(
        "def handle(x, y):\n    return x + y\n", encoding="utf-8"
    )
    updated = baseline.update(
        first,
        root,
        config,
        [("M", "src/pkg/_internal.py", "src/pkg/_internal.py")],
    )
    full = baseline.collect(root, config)
    assert updated["api"] == full["api"]
    assert "x,y" in updated["api"]["src/pkg/__init__.py"]["handle"]


def test_incremental_update_matches_full_collect(tmp_path: Path):
    root = tmp_path / "tree-aed-incremental"
    root.mkdir()
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "a.py").write_text("def a():\n    return 1\n")
    (root / "src" / "old.py").write_text("def old():\n    return 0\n")
    (root / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n")
    config = Config()
    first = baseline.collect(root, config)

    (root / "src" / "a.py").write_text("def a():\n    if True:\n        return 1\n    return 0\n")
    (root / "src" / "old.py").unlink()
    (root / "src" / "b.py").write_text("def b():\n    return 2\n")
    (root / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n    assert 1 == 1\n")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("export const ignored = 1;\n")
    changes = [
        ("M", "src/a.py", "src/a.py"),
        ("D", "src/old.py", None),
        ("A", None, "src/b.py"),
        ("M", "tests/test_a.py", "tests/test_a.py"),
        ("A", None, "node_modules/pkg/index.js"),
    ]
    updated = baseline.update(first, root, config, changes)
    full = baseline.collect(root, config)
    assert updated == full


def test_index_cache_cleared_between_collects(tmp_path: Path):
    root = tmp_path / "tree-aed-cache"
    write = lambda rel, text: (root / rel).parent.mkdir(parents=True, exist_ok=True) or (root / rel).write_text(text)
    write("package.json", '{"name": "app", "private": true}\n')
    write("src/lib.ts", "import 'react';\n")
    config = Config()
    first = baseline.collect(root, config)
    write("src/lib.ts", "import 'vue';\n")
    second = baseline.collect(root, config)
    assert first["dependencies"] == ["javascript:react"]
    assert second["dependencies"] == ["javascript:vue"]


def test_file_fact_cache_is_content_keyed():
    def facts(text: str):
        return baseline._file_facts("python", ".py", text)

    first = facts("def score(x):\n    return x\n")
    second = facts("def score(x):\n    return x\n")
    changed = facts("def score(x):\n    if x:\n        return 1\n    return 0\n")
    assert first is second
    assert changed[1]["score"] > first[1]["score"]


@pytest.mark.parametrize("legacy", [False, True])
def test_baseline_clean_after_snapshot(repo: Path, commit, write, legacy):
    write(repo, "app.py", "import requests\n\ndef add(x: int) -> int:\n    return x + 1\n")
    if legacy:
        cfg = Config()
        data = baseline.collect(repo, cfg)
        data.update(version=3, dependencies=["requests"])
        baseline.write(repo, cfg.baseline_path, data)
    else:
        snapshot(repo)
    commit(repo)

    findings = evaluate(repo, Config())
    assert not any(item.rule == "baseline" for item in findings)
    assert verdict(findings) == "allow"


def test_baseline_detects_signature_change(repo: Path, commit, write):
    write(repo, "service.py", "def handle(x: int) -> int:\n    return x\n")
    snapshot(repo)
    commit(repo)
    write(repo, "service.py", "def handle(x: int, y: int) -> int:\n    return x + y\n")

    findings = evaluate(repo, Config())
    assert any(
        item.rule == "baseline" and "signature changed" in item.message for item in findings
    )


def test_baseline_ignores_private_api_and_examples(repo: Path, commit, write):
    write(repo, "src/pkg/__init__.py", "")
    write(repo, "src/pkg/_internal.py", "def hidden(x: int) -> int:\n    return x\n")
    write(repo, "examples/app.py", "def sample(x: int) -> int:\n    return x\n")
    snapshot(repo)
    commit(repo)
    write(repo, "src/pkg/_internal.py", "def hidden(x: int, y: int) -> int:\n    return x + y\n")
    write(repo, "examples/app.py", "def sample(x: int) -> int:\n" + "".join(
        f"    if x == {index}:\n        return {index}\n" for index in range(8)
    ) + "    return -1\n")

    findings = evaluate(repo, Config(max_complexity=3, complexity_delta=0))
    assert not any(item.rule in {"public-api", "complexity"} for item in findings)
    assert not any(item.rule == "baseline" for item in findings)


def test_baseline_resolves_private_reexport(repo: Path, commit, write):
    write(repo, "src/pkg/_internal.py", "def handle(x: int) -> int:\n    return x\n")
    write(repo, "src/pkg/__init__.py", "from ._internal import handle\n")
    snapshot(repo)
    commit(repo)
    write(
        repo,
        "src/pkg/_internal.py",
        "def handle(x: int, y: int) -> int:\n    return x + y\n",
    )

    findings = evaluate(repo, Config())
    assert any(
        item.rule == "baseline"
        and item.path == "src/pkg/__init__.py"
        and "signature changed" in item.message
        for item in findings
    )


def test_baseline_detects_each_case_shrink(repo: Path, commit, write):
    source = """
test.each([
    [1, 2],
    [2, 3],
])("adds", (a, b) => { expect(a).toBe(b); });
"""
    write(repo, "package.json", '{"name": "app", "private": true}\n')
    write(repo, "src/math.test.ts", source)
    snapshot(repo)
    commit(repo)
    write(repo, "src/math.test.ts", source.replace("    [2, 3],\n", ""))

    findings = evaluate(repo, Config())
    assert any(
        item.rule == "baseline" and "parameterized cases" in item.message
        for item in findings
    )


def test_baseline_blocks_small_complexity_growth(repo: Path, commit, write):
    write(repo, "risk.py", "def score(x: int) -> int:\n    return x\n")
    snapshot(repo)
    commit(repo)
    body = "def score(x: int) -> int:\n" + "".join(
        f"    if x == {index}:\n        return {index}\n" for index in range(4)
    ) + "    return -1\n"
    write(repo, "risk.py", body)

    findings = evaluate(repo, Config(max_complexity=15, complexity_delta=10))
    assert any(item.rule == "baseline" and "complexity grew" in item.message for item in findings)
    assert not any(item.rule == "complexity" for item in findings)


def test_baseline_blocks_api_growth(repo: Path, commit, write):
    write(repo, "service.py", "def handle(x: int) -> int:\n    return x\n")
    snapshot(repo)
    commit(repo)
    write(repo, "service.py", "def handle(x: int) -> int:\n    return x\n\ndef extra() -> None:\n    return None\n")

    findings = evaluate(repo, Config())
    assert any(item.rule == "baseline" and "public API grew" in item.message for item in findings)
    assert not any(item.rule == "public-api" for item in findings)


def test_baseline_blocks_new_dependency(repo: Path, commit, write):
    write(repo, "main.py", "import os\n")
    snapshot(repo)
    commit(repo)
    write(repo, "main.py", "import os\nimport requests\n")

    findings = evaluate(repo, Config(allow_new_dependencies=("requests",)))
    assert not any(item.rule == "new-dependency" for item in findings)
    assert any(item.rule == "baseline" and "new dependencies" in item.message for item in findings)


def test_same_dependency_name_is_distinct_across_languages(repo: Path, commit, write):
    write(repo, "app.py", "import glob\nimport serde\n")
    manifest = '[package]\nname = "app"\nversion = "0.1.0"\n'
    write(repo, "Cargo.toml", manifest)
    snapshot(repo)
    commit(repo)

    write(repo, "Cargo.toml", manifest + '\n[dependencies]\nglob = "0.3"\nserde = "1"\n')
    findings = evaluate(repo, Config(cargo_advisory=False))
    assert {
        item.message for item in findings if item.rule == "new-dependency"
    } == {"new third-party dependency `glob`", "new third-party dependency `serde`"}
    assert any(
        item.rule == "baseline"
        and item.message == "new dependencies since baseline: rust:glob, rust:serde"
        for item in findings
    )


def test_cpp_overload_baseline_allows_addition_but_not_removal(repo: Path, commit, write):
    original = "int compute(int value);\n"
    new_overload = "double compute(double value);\n"
    write(repo, "include/public.hpp", original)
    snapshot(repo)
    commit(repo)

    write(repo, "include/public.hpp", original + new_overload)
    assert verdict(evaluate(repo)) == "allow"

    write(repo, "include/public.hpp", new_overload)
    findings = evaluate(repo)
    assert any(
        item.rule == "baseline" and "signature changed" in item.message for item in findings
    )


def test_rust_baseline_allows_inherent_impl_relocation(repo: Path, commit, write):
    declaration = "pub mod types { pub struct Client; }\n"
    impl_body = "pub fn request(&self) -> u8 { 0 } pub const LIMIT: u8 = 1;"
    write(repo, "src/lib.rs", f"{declaration}impl types::Client {{ {impl_body} }}\n")
    snapshot(repo)
    commit(repo)

    write(repo, "src/lib.rs", declaration + "mod _methods;\n")
    write(
        repo,
        "src/_methods.rs",
        f"use crate::types::Client as Imported;\nimpl Imported {{ {impl_body} }}\n",
    )
    findings = evaluate(repo)
    assert not any(item.rule in {"baseline", "public-api"} for item in findings)
    assert verdict(findings) == "allow"
    assert baseline.collect(repo, Config())["api"] == {
        "src/lib.rs": {
            "crate[@src/lib.rs]::types::Client": "struct:",
            "crate[@src/lib.rs]::types::Client::LIMIT": "const:u8",
            "crate[@src/lib.rs]::types::Client::request": "fn:(&self)->u8",
        },
    }


@pytest.mark.parametrize("add_binary", [True, False])
def test_rust_library_api_ignores_binary_target_churn(repo: Path, commit, write, add_binary):
    write(repo, "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    write(repo, "src/lib.rs", "pub mod types;\n")
    write(repo, "src/types.rs", "pub struct Client;\nimpl Client { pub fn go(&self) {} }\n")
    write(repo, "src/binary_only.rs", "pub struct Internal;\n")
    binary = "mod types;\nmod binary_only;\nfn main() {}\n"
    if not add_binary:
        write(repo, "src/main.rs", binary)
    config = Config(max_baseline_complexity_growth=1, cargo_advisory=False)
    snapshot(repo, config)
    commit(repo)

    if add_binary:
        write(repo, "src/main.rs", binary)
    else:
        (repo / "src/main.rs").unlink()
    assert verdict(evaluate(repo, config)) == "allow"
    assert baseline.collect(repo, config)["api"] == {
        "src/types.rs": {
            "crate[app/app]::types::Client": "struct:",
            "crate[app/app]::types::Client::go": "fn:(&self)",
        },
    }


def test_rust_library_directory_move_preserves_api_identity(repo: Path, commit, write):
    old = repo / "crates/app"
    new = repo / "libs/app"
    write(repo, "crates/app/Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    write(repo, "crates/app/src/lib.rs", "pub mod types;\n")
    module = "pub struct Client;\nimpl Client { pub fn go(&self) {} }\n"
    write(repo, "crates/app/src/types.rs", module)
    config = Config(cargo_advisory=False)
    snapshot(repo, config)
    commit(repo)

    new.parent.mkdir()
    old.rename(new)
    assert verdict(evaluate(repo, config)) == "allow"

    write(repo, "libs/app/src/types.rs", module.replace("pub fn", "fn"))
    findings = evaluate(repo, config)
    assert any(
        item.rule == "public-api" and "types::Client::go" in item.evidence for item in findings
    )
    assert any(
        item.rule == "baseline" and "`crate[app/app]::types::Client::go` removed" in item.message
        for item in findings
    )


def test_rust_module_move_preserves_api_but_module_rename_breaks_it(repo: Path, commit, write):
    module = "pub struct Client;\nimpl Client { pub fn go(&self) {} }\n"
    write(repo, "src/lib.rs", "pub mod types {\n" + module + "}\n")
    snapshot(repo)
    commit(repo)

    write(repo, "src/lib.rs", "pub mod types;\n")
    types = write(repo, "src/types.rs", module)
    assert verdict(evaluate(repo)) == "allow"
    commit(repo)

    write(repo, "src/lib.rs", "pub mod kind;\n")
    types.rename(repo / "src/kind.rs")
    findings = evaluate(repo)
    assert any(
        item.rule == "public-api" and "types::Client::go" in item.evidence for item in findings
    )
    assert any(
        item.rule == "baseline" and "types::Client::go` removed" in item.message
        for item in findings
    )


@pytest.mark.parametrize("source", ["src/core.rs", "src/core.txt", "src/core"])
def test_rust_custom_library_target_protects_cross_file_api(repo: Path, commit, write, source):
    write(
        repo, "Cargo.toml",
        f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\nname = "sdk"\npath = "{source}"\n',
    )
    write(repo, source, "pub struct Client;\nmod methods;\n")
    write(repo, "src/lib.rs", "pub struct Unused;\n")
    write(repo, "src/methods.rs", "use crate::Client;\nimpl Client { pub fn go(&self) {} }\n")
    config = Config(cargo_advisory=False)
    snapshot(repo, config)
    commit(repo)

    assert baseline.collect(repo, config)["api"] == {
        source: {
            "crate[app/sdk]::Client": "struct:",
            "crate[app/sdk]::Client::go": "fn:(&self)",
        },
    }
    write(repo, "src/methods.rs", "use crate::Client;\nimpl Client { fn go(&self) {} }\n")
    findings = evaluate(repo, config)
    assert any(
        item.rule == "public-api" and item.path == source and "Client::go" in item.evidence
        for item in findings
    )
    assert any(
        item.rule == "baseline" and "`crate[app/sdk]::Client::go` removed" in item.message
        for item in findings
    )


def test_nonstandard_rust_root_edit_refreshes_api_without_module_edits(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    write(repo, root, "pub mod api;\npub struct Client;\n")
    write(repo, "src/api.rs", "pub struct Response;\n")
    write(repo, "src/unrelated.txt", "pub struct Unrelated;\n")
    config = Config(cargo_advisory=False)
    before = baseline.collect(repo, config)
    assert before["api"] == {
        root: {"crate[app/app]::Client": "struct:"},
        "src/api.rs": {"crate[app/app]::api::Response": "struct:"},
    }
    commit(repo)

    write(repo, root, "pub struct Client;\n")
    findings = evaluate(repo, config)
    assert any(
        item.rule == "public-api" and item.path == "src/api.rs" and "api::Response" in item.evidence
        for item in findings
    )
    after = baseline.update(before, repo, config, [("M", root, root)])
    assert after == baseline.collect(repo, config)
    assert after["api"] == {root: {"crate[app/app]::Client": "struct:"}}


@pytest.mark.parametrize(("before", "after"), [("txt", "rs"), ("rs", "txt")])
def test_rust_root_extension_change_preserves_baseline_identity(repo: Path, commit, write, before, after):
    manifest = '[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "src/core.{}"\n'
    write(repo, "Cargo.toml", manifest.format(before))
    source = write(repo, f"src/core.{before}", "pub struct Client;\n")
    config = Config(cargo_advisory=False)
    snapshot(repo, config)
    commit(repo)

    write(repo, "Cargo.toml", manifest.format(after))
    source.rename(repo / f"src/core.{after}")
    assert verdict(evaluate(repo, config)) == "allow"


def test_nonstandard_rust_root_tracks_tests_and_complexity(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    source = (
        "#[test]\nfn t() { assert!(true); }\n"
        "pub fn choose(x: i32) -> i32 { if x > 0 { 1 } else { 0 } }\n"
        "pub struct Client;\n"
    )
    write(repo, root, source)
    config = Config(cargo_advisory=False)
    data = baseline.collect(repo, config)
    assert data["tests"][root] == {"t": 1}
    assert data["complexity"][root] == {"choose": 2, "t": 1}
    snapshot(repo, config)
    commit(repo)

    write(repo, root, source.replace(" assert!(true);", ""))
    findings = evaluate(repo, config)
    assert any(item.rule == "test-tampering" and item.path == root for item in findings)


def test_nonstandard_rust_root_syntax_error(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    write(repo, root, "pub fn choose(x: i32) -> i32 { x }\n")
    commit(repo)

    write(repo, root, "pub fn choose( {\n")
    findings = evaluate(repo, Config(cargo_advisory=False))
    assert any(item.rule == "syntax-error" and item.path == root for item in findings)


def test_nonstandard_rust_root_complexity_growth(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    write(repo, root, "pub fn choose(x: i32) -> i32 { if x > 0 { 1 } else { 0 } }\n")
    config = Config(cargo_advisory=False)
    snapshot(repo, config)
    commit(repo)

    write(
        repo,
        root,
        "pub fn choose(x: i32) -> i32 { if x > 0 { if x > 1 { 1 } else { 2 } } else { 0 } }\n",
    )
    findings = evaluate(repo, config)
    assert any(
        item.rule == "baseline" and "choose" in item.message and "complexity grew" in item.message
        for item in findings
    )


def test_nonstandard_rust_root_complexity_check(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    write(repo, root, "pub struct Client;\n")
    commit(repo)

    write(
        repo,
        root,
        "pub struct Client;\npub fn pick(x: i32) -> i32 { if x > 0 { 1 } else { 0 } }\n",
    )
    findings = evaluate(repo, Config(cargo_advisory=False, max_complexity=1))
    assert any(item.rule == "complexity" and item.path == root for item in findings)


def test_dual_language_alternate_root_keeps_other_api(repo: Path, commit, write):
    write(
        repo,
        "Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "src/core.ts"\n',
    )
    write(repo, "src/core.ts", "export const answer = 1;\npub fn f() {}\n")
    config = Config(cargo_advisory=False)
    data = baseline.collect(repo, config)
    assert data["api"]["src/core.ts"] == {"answer": "const", "crate[app/app]::f": "fn:()"}
    snapshot(repo, config)
    commit(repo)

    write(
        repo,
        "Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "src/core.rs"\n',
    )
    write(repo, "src/core.rs", "pub fn f() {}\n")
    write(repo, "src/core.ts", "export const answer = 1;\n")
    assert verdict(evaluate(repo, config)) == "allow"


def test_rust_manifest_change_recollects_all_facts(repo: Path, write):
    source = "pub struct Client;\n#[test]\nfn t() { assert!(true); }\n"
    write(
        repo, "Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "src/core.txt"\n',
    )
    write(repo, "src/core.txt", source)
    config = Config(cargo_advisory=False)
    before = baseline.collect(repo, config)
    assert before["tests"]["src/core.txt"] == {"t": 1}

    write(
        repo, "Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "src/lib.rs"\n',
    )
    write(repo, "src/lib.rs", source)
    after = baseline.update(
        before,
        repo,
        config,
        [("M", "Cargo.toml", "Cargo.toml"), ("A", "src/lib.rs", "src/lib.rs")],
    )
    assert after == baseline.collect(repo, config)
    assert after["tests"]["src/lib.rs"] == {"t": 1}
    assert "src/core.txt" not in after["tests"]


def test_malformed_manifest_blocks_python_only_change(repo: Path, commit, write):
    write(repo, "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    write(repo, "app.py", "value = 1\n")
    commit(repo)

    write(repo, "Cargo.toml", "[package\n")
    write(repo, "app.py", "value = 2\n")
    findings = evaluate(repo)
    assert any(item.rule == "cargo-manifest" and item.path == "Cargo.toml" for item in findings)


def test_malformed_manifest_blocks_clean_run(repo: Path, commit, write):
    write(repo, "Cargo.toml", "[package\n")
    commit(repo)

    findings = evaluate(repo)
    assert any(item.rule == "cargo-manifest" and item.path == "Cargo.toml" for item in findings)


def test_malformed_manifest_blocks_python_only_change_without_manifest_edit(
    repo: Path, commit, write
):
    write(repo, "Cargo.toml", "[package\n")
    write(repo, "app.py", "value = 1\n")
    commit(repo)

    write(repo, "app.py", "value = 2\n")
    findings = evaluate(repo)
    assert any(item.rule == "cargo-manifest" and item.path == "Cargo.toml" for item in findings)


@pytest.mark.parametrize("version", [3, 4])
def test_old_snapshot_ignores_new_alternate_metrics(repo: Path, commit, write, version):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    write(repo, root, "pub fn f() {}\n")
    config = Config(cargo_advisory=False)
    data = baseline.collect(repo, config)
    assert data["rust_source_paths"] == [root]
    assert data["complexity"][root] == {"f": 1}
    data.pop("rust_source_paths", None)
    data["complexity"].pop(root, None)
    data["tests"].pop(root, None)
    data["test_cases"].pop(root, None)
    data["version"] = version
    if version == 3:
        data["api"].pop(root, None)
        data.pop("rust_api_paths", None)
        data["dependencies"] = [dep.partition(":")[2] for dep in data["dependencies"]]
    baseline.write(repo, config.baseline_path, data)
    commit(repo)

    assert verdict(evaluate(repo, config)) == "allow"


def test_manifest_activation_checks_unchanged_invalid_root(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    write(repo, root, "pub fn broken( {\n")
    commit(repo)

    write(
        repo,
        "Cargo.toml",
        f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n',
    )
    findings = evaluate(repo, Config(cargo_advisory=False))
    assert any(item.rule == "syntax-error" and item.path == root for item in findings)


def test_manifest_activation_reports_edited_root_syntax_error(repo: Path, commit, write):
    root = "src/core.py"
    write(repo, "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    write(repo, root, "pub struct Ok;\n")
    commit(repo)

    write(
        repo,
        "Cargo.toml",
        f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n',
    )
    write(repo, root, "pub fn broken(\n")
    findings = evaluate(repo, Config(cargo_advisory=False))
    assert any(item.rule == "syntax-error" and item.path == root for item in findings)


def test_manifest_activation_checks_unchanged_complexity(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    write(repo, root, "pub struct Client;\npub fn pick(x: i32) -> i32 { if x > 0 { 1 } else { 0 } }\n")
    commit(repo)

    write(
        repo,
        "Cargo.toml",
        f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n',
    )
    findings = evaluate(repo, Config(cargo_advisory=False, max_complexity=1))
    assert any(item.rule == "complexity" and item.path == root for item in findings)


def test_gitignored_alternate_root_is_not_analyzed(repo: Path, commit, write):
    root = "src/core.txt"
    write(repo, "Cargo.toml", f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{root}"\n')
    write(repo, ".gitignore", f"{root}\n")
    write(repo, root, "#[test]\nfn t() { assert!(true); }\npub fn f() { if 1 > 0 { } }\n")
    commit(repo)

    data = baseline.collect(repo, Config(cargo_advisory=False))
    assert data["rust_source_paths"] == []
    assert root not in data["api"]
    assert root not in data["tests"]
    assert root not in data["complexity"]


def test_symlinked_cargo_manifest_keeps_conventional_rust_api(repo: Path, commit, write, capsys):
    write(repo, "package-metadata.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
    (repo / "Cargo.toml").symlink_to("package-metadata.toml")
    write(repo, "aed.toml", "[aed]\ncargo_advisory = false\n")
    write(repo, "src/lib.rs", "pub mod types;\n")
    module = "pub struct Client;\nimpl Client { pub fn go(&self) -> u8 { 0 } }\n"
    write(repo, "src/types.rs", module)

    assert main(["baseline", "--path", str(repo)]) == 0
    api = json.loads((repo / "aed-baseline.json").read_text(encoding="utf-8"))["api"]
    assert api["src/types.rs"]["crate[@src/lib.rs]::types::Client::go"] == "fn:(&self)->u8"
    commit(repo)
    capsys.readouterr()

    write(repo, "src/types.rs", module.replace("{ 0 }", "{ 1 }"))
    args = ["check", "--path", str(repo), "--json"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "allow"

    write(repo, "src/types.rs", module.replace("pub fn", "fn"))
    assert main(args) == 2
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert any(
        item["rule"] == "public-api" and "types::Client::go" in item["evidence"]
        for item in findings
    )


@pytest.mark.parametrize(
    ("declaration", "message", "remove_source"),
    [
        ("[lib\n", "could not read Cargo manifest", False),
        ('[lib]\npath = "src/kore.rs"\n', "does not name an existing file", False),
        ('[lib]\npath = "src/lib.rs"\n', "does not name an existing file", True),
        ("[lib]\npath = 42\n", "[lib].path must be a nonempty string", False),
        ("[lib]\nname = false\n", "[lib].name must be a nonempty string", False),
        ("[[lib]]\n", "[lib] must be a table", False),
    ],
)
def test_malformed_cargo_manifest_blocks_without_overwriting_baseline(
    repo: Path, commit, write, capsys, declaration, message, remove_source,
):
    manifest = '[package]\nname = "app"\nversion = "0.1.0"\n'
    good = manifest + '[lib]\npath = "src/lib.rs"\n'
    write(repo, "Cargo.toml", good)
    write(repo, "aed.toml", "[aed]\ncargo_advisory = false\n")
    source = write(repo, "src/lib.rs", "pub struct Client;\n")
    snapshot(repo)
    commit(repo)
    path = repo / "aed-baseline.json"
    original = path.read_bytes()

    write(repo, "Cargo.toml", manifest + declaration)
    if remove_source:
        source.unlink()
    args = ["check", "--path", str(repo), "--json"]
    assert main(args) == 2
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert [(item["rule"], item["path"]) for item in findings if item["severity"] == "error"] == [
        ("cargo-manifest", "Cargo.toml"),
    ]
    assert any(message in item["message"] for item in findings if item["rule"] == "cargo-manifest")
    assert main(["baseline", "--path", str(repo)]) == 2
    assert "Cargo.toml:" in (error := capsys.readouterr().err) and message in error
    assert path.read_bytes() == original

    commit(repo)
    write(repo, "Cargo.toml", good)
    write(repo, "src/lib.rs", "pub struct Client;\n")
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "allow"


@pytest.mark.parametrize("source", ["src/lib.rs", "src/core.txt"])
def test_explicit_cargo_library_can_be_excluded_from_analysis(repo: Path, commit, write, source):
    write(
        repo, "Cargo.toml",
        f'[package]\nname = "app"\nversion = "0.1.0"\n[lib]\npath = "{source}"\n',
    )
    write(repo, "aed.toml", f'[aed]\nexclude = ["{source}"]\ncargo_advisory = false\n')
    write(repo, source, "pub struct Client;\n")
    commit(repo)

    assert main(["baseline", "--path", str(repo)]) == 0
    stored = json.loads((repo / "aed-baseline.json").read_text(encoding="utf-8"))
    assert not stored["api"]


def test_v3_rust_baseline_preserves_legacy_ratchet(repo: Path, commit, write):
    library = """\
mod methods;
pub union Bits { pub byte: u8 }
pub struct Client;
pub type Alias = Client;
impl Alias { pub fn keep(&self) -> u8 { 0 } }
impl Client { pub fn remove(&self) {} }
"""
    write(repo, "src/lib.rs", library)
    write(repo, "src/methods.rs", "use crate::Client;\nimpl Client { pub fn external(&self) {} }\n")
    # v0.1.7 missed unions and cross-file impls and recorded this method under its alias.
    legacy = {
        "version": 3,
        "api": {
            "src/lib.rs": {
                "Alias": "type:Client",
                "Alias::keep": "fn:(&self)->u8",
                "Client": "struct:",
                "Client::remove": "fn:(&self)",
            },
        },
        "complexity": {
            "src/lib.rs": {"Alias::keep": 1, "Client::remove": 1},
            "src/methods.rs": {"Client::external": 1},
        },
        "dependencies": [],
        "edges": [],
        "test_cases": {},
        "tests": {},
    }
    config = Config()
    baseline.write(repo, config.baseline_path, legacy)
    commit(repo)

    assert verdict(evaluate(repo)) == "allow"
    latest = baseline.collect(repo, config)
    assert latest["version"] == 4
    assert latest["api"]["src/lib.rs"]["crate[@src/lib.rs]::Bits::byte"] == "field:u8"
    assert latest["api"]["src/lib.rs"]["crate[@src/lib.rs]::Client::external"] == "fn:(&self)"
    assert latest["api"]["src/lib.rs"]["crate[@src/lib.rs]::Client::keep"] == "fn:(&self)->u8"
    assert baseline.update(legacy, repo, config, []) == latest

    write(repo, "src/lib.rs", library + "pub struct Added;\n")
    assert any(
        item.rule == "baseline" and "public API grew 4 -> 5" in item.message
        for item in evaluate(repo)
    )

    write(
        repo,
        "src/lib.rs",
        library.replace("keep(&self) -> u8", "keep(&self) -> u16").replace("pub fn remove", "fn remove"),
    )
    commit(repo)
    findings = evaluate(repo)
    assert not any(item.rule == "public-api" for item in findings)
    assert {
        item.message
        for item in findings
        if item.rule == "baseline" and item.path == "src/lib.rs"
    } == {
        "public symbol `Alias::keep` signature changed fn:(&self)->u8 -> fn:(&self)->u16 since baseline",
        "public symbol `Client::remove` removed since baseline",
    }


def test_baseline_tracks_impls_when_visibility_changes_in_another_rust_file(repo: Path, write):
    write(repo, "src/lib.rs", "pub struct Client;\nmod methods;\n")
    write(repo, "src/methods.rs", "use crate::Client;\nimpl Client { pub fn request(&self) {} }\n")
    config = Config()
    before = baseline.collect(repo, config)
    assert "crate[@src/lib.rs]::Client::request" in before["api"]["src/lib.rs"]

    write(repo, "src/lib.rs", "struct Client;\nmod methods;\n")
    changes = [("M", "src/lib.rs", "src/lib.rs")]
    after = baseline.update(before, repo, config, changes)
    assert after == baseline.collect(repo, config)
    assert after["api"] == {}


def test_baseline_blocks_new_edge(repo: Path, commit, write):
    write(repo, "a.py", "value = 1\n")
    write(repo, "b.py", "value = 2\n")
    snapshot(repo)
    commit(repo)
    write(repo, "a.py", "import b\nvalue = 1\n")

    findings = evaluate(repo, Config())
    assert any(item.rule == "baseline" and "new package edges" in item.message for item in findings)
    assert not any(item.rule == "import-cycle" or item.rule == "forbidden-edge" for item in findings)


def test_baseline_blocks_test_removal(repo: Path, commit, write):
    write(
        repo,
        "tests/test_math.py",
        "def test_a():\n    assert 1 == 1\n    assert 2 == 2\n\ndef test_b():\n    assert 3 == 3\n",
    )
    snapshot(repo)
    commit(repo)
    write(repo, "tests/test_math.py", "def test_a():\n    assert 1 == 1\n    assert 2 == 2\n")

    findings = evaluate(repo, Config(block_removed_tests=False))
    assert any(item.rule == "baseline" and "test `test_b` removed" in item.message for item in findings)


def test_baseline_blocks_assertion_drop_without_per_diff(repo: Path, commit, write):
    write(repo, "tests/test_math.py", "def test_a():\n    assert 1 == 1\n    assert 2 == 2\n")
    snapshot(repo)
    commit(repo)
    write(repo, "tests/test_math.py", "def test_a():\n    assert 1 == 1\n")

    findings = evaluate(repo, Config(block_removed_asserts=False))
    assert any(
        item.rule == "baseline" and "assertions are 1 since baseline, was 2" in item.message
        for item in findings
    )


def test_baseline_file_change_requires_adr(repo: Path, commit, write):
    write(repo, "app.py", "value = 1\n")
    snapshot(repo)
    commit(repo)
    (repo / "aed-baseline.json").write_text(
        (repo / "aed-baseline.json").read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )

    findings = evaluate(repo, Config())
    assert any(item.rule == "guard-config" and item.severity == "error" for item in findings)


def test_baseline_missing_is_info(repo: Path, commit, write):
    write(repo, "app.py", "value = 1\n")
    commit(repo)

    findings = evaluate(repo, Config())
    assert any(item.rule == "baseline" and item.severity == "info" for item in findings)
    assert verdict(findings) == "allow"


def test_baseline_malformed_is_error(repo: Path, commit, write):
    write(repo, "aed-baseline.json", "{not json\n")
    commit(repo)

    findings = evaluate(repo, Config())
    assert any(item.rule == "baseline" and item.severity == "error" for item in findings)


def test_baseline_growth_caps_allow_configured_growth(repo: Path, commit, write):
    write(repo, "app.py", "def one() -> None:\n    return None\n")
    snapshot(repo)
    commit(repo)
    write(repo, "app.py", "def one() -> None:\n    return None\n\ndef two() -> None:\n    return None\n")

    findings = evaluate(repo, Config(max_baseline_complexity_growth=1, max_baseline_api_growth=1))
    assert not any(item.rule == "baseline" for item in findings)


def test_baseline_cli_writes_deterministically(repo: Path, commit, write):
    write(repo, "app.py", "def add(x: int) -> int:\n    return x + 1\n")
    commit(repo)

    assert main(["baseline", "--path", str(repo)]) == 0
    first = (repo / "aed-baseline.json").read_text(encoding="utf-8")
    assert main(["baseline", "--path", str(repo)]) == 0
    assert (repo / "aed-baseline.json").read_text(encoding="utf-8") == first
