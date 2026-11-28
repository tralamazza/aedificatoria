"""Persistent metric baseline: monotonic ratchets across commits.

The baseline is a committed JSON snapshot of per-file complexity, public API
symbols, dependencies, package edges, per-test assertion counts, and
parameterized test-case counts. `aed check` compares the working tree against it,
so small increases cannot accumulate commit by commit. Refreshing the baseline is
a deliberate, ADR-gated change.
"""

from __future__ import annotations

import json
import os
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import jsts, languages, pyast, rust
from .config import Config
from .git import _SKIP_DIRS, tracked_source_files
from .model import Finding, TestInfo
from .paths import ConfinedPathError, confined, read_text

VERSION = 4
_LEGACY_VERSIONS = {1, 2, 3}
_EVIDENCE = "Run `aed baseline` with an accepted ADR to reset the ratchet."


class BaselineError(RuntimeError):
    pass


def _source_files(
    root: Path, config: Config, alternates: set[str] | None = None
) -> list[str]:
    if alternates is None:
        alternates = rust._alternate_library_roots(root, config)
    tracked = tracked_source_files(root, config, (*languages.extensions(), "Cargo.toml"))
    return sorted(set(tracked) | alternates)


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


@lru_cache(maxsize=4096)
def _file_facts(
    adapter_name: str,
    extension: str,
    text: str,
) -> tuple[TestInfo, dict[str, int], dict[str, str]]:
    adapter = languages.get("cached" + extension)
    if adapter is None or adapter.name != adapter_name:
        return TestInfo(frozenset(), 0, frozenset()), {}, {}
    tree = adapter.parse_text("cached" + extension, text)
    if tree is None:
        return TestInfo(frozenset(), 0, frozenset()), {}, {}
    surface = {} if adapter_name == rust.NAME else adapter.public_api(tree)
    return adapter.test_info(tree), adapter.complexity(tree), surface


def _collect_file(
    root: Path,
    rel: str,
    config: Config,
    data: dict[str, Any],
    alternates: set[str] = frozenset(),
) -> None:
    if any(part in _SKIP_DIRS for part in Path(rel).parts[:-1]):
        return
    if config.is_excluded(rel) or config.is_metric_excluded(rel):
        return
    primary = languages.get(rel)
    rust_root = rel in alternates
    if primary is None and not rust_root:
        return
    try:
        text = read_text(root, rel)
    except (OSError, UnicodeDecodeError, ConfinedPathError):
        return
    if rust_root:
        info, scores, _ = _file_facts(rust.NAME, ".rs", text)
        surface: dict[str, str] = {}
        if primary is not None and config.is_api(rel):
            _, _, surface = _file_facts(primary.name, Path(rel).suffix, text)
    else:
        assert primary is not None
        info, scores, surface = _file_facts(primary.name, Path(rel).suffix, text)
    if info.counts:
        data["tests"][rel] = dict(sorted(info.counts.items()))
    if info.cases:
        data["test_cases"][rel] = dict(sorted(info.cases.items()))
    if config.is_test(rel):
        return
    if scores:
        data["complexity"][rel] = dict(sorted(scores.items()))
    if config.is_api(rel):
        if primary is not None and primary.name == "python" and Path(rel).name == "__init__.py":
            surface = pyast._resolved_public_api(root, rel, config)
        if surface:
            data["api"][rel] = dict(sorted(surface.items()))


def _dependencies(root: Path, config: Config) -> list[str]:
    imports = languages.project_imports(root, config)
    local: dict[str, set[str]] = {}
    found: list[str] = []
    for language, module in imports:
        if language not in local:
            local[language] = languages.local_packages(root, config, language)
        if module in local[language] or languages.is_stdlib(language, module):
            continue
        found.append(f"{language}:{module}")
    return sorted(found)


def _finish(
    root: Path,
    config: Config,
    data: dict[str, Any],
    *,
    preserve_index: bool = False,
) -> dict[str, Any]:
    if not preserve_index:
        jsts._clear_index_cache()
    try:
        data["dependencies"] = _dependencies(root, config)
        edges, _packages = languages.package_graph(root, config)
        data["edges"] = [list(edge) for edge in sorted(edges)]
    finally:
        if not preserve_index:
            jsts._clear_index_cache()
    return data


def _copy_data(previous: dict[str, Any]) -> dict[str, Any]:
    alternate_paths = _alternate_rust_paths(previous)
    return {
        "version": VERSION,
        "complexity": {key: dict(value) for key, value in _mapping(previous.get("complexity")).items()},
        "api": {key: _api_symbols(value) for key, value in _mapping(previous.get("api")).items()},
        "dependencies": list(previous.get("dependencies") or []),
        "edges": list(previous.get("edges") or []),
        "tests": {key: dict(value) for key, value in _mapping(previous.get("tests")).items()},
        "test_cases": {key: dict(value) for key, value in _mapping(previous.get("test_cases")).items()},
        **({"rust_api_paths": sorted(alternate_paths)} if alternate_paths else {}),
        **(
            {"rust_source_paths": list(previous["rust_source_paths"])}
            if isinstance(previous.get("rust_source_paths"), list)
            else {}
        ),
    }


def _drop_file(data: dict[str, Any], path: str | None) -> None:
    if path is None:
        return
    for key in ("complexity", "api", "tests", "test_cases"):
        data[key].pop(path, None)


def _refresh_initializers(
    root: Path, config: Config, data: dict[str, Any], alternates: set[str] = frozenset()
) -> None:
    for rel in _source_files(root, config, alternates):
        if Path(rel).name != "__init__.py":
            continue
        data["api"].pop(rel, None)
        _collect_file(root, rel, config, data, alternates)


def _alternate_rust_paths(data: dict[str, Any]) -> set[str]:
    paths = data.get("rust_api_paths")
    return {path for path in paths if isinstance(path, str)} if isinstance(paths, list) else set()


def _alternate_source_paths(data: dict[str, Any]) -> set[str] | None:
    paths = data.get("rust_source_paths")
    if not isinstance(paths, list):
        return None
    return {path for path in paths if isinstance(path, str)}


def _replace_rust_api(data: dict[str, Any], surfaces: dict[str, dict[str, str]]) -> None:
    api = data["api"]
    for rel in tuple(api):
        if rel.endswith(rust.EXTENSIONS):
            del api[rel]
    for rel in _alternate_rust_paths(data):
        symbols = api.get(rel, {})
        remaining = {name: sig for name, sig in symbols.items() if not rust._is_crate_symbol(name)}
        if remaining:
            api[rel] = remaining
        else:
            api.pop(rel, None)
    alternate_paths = sorted(rel for rel in surfaces if not rel.endswith(rust.EXTENSIONS))
    if alternate_paths:
        data["rust_api_paths"] = alternate_paths
    else:
        data.pop("rust_api_paths", None)
    for rel, surface in surfaces.items():
        api.setdefault(rel, {}).update(surface)


def _manifest_changed(changes: list[tuple[str, str | None, str | None]]) -> bool:
    return any(
        path is not None and Path(path).name == "Cargo.toml"
        for _status, old_path, new_path in changes
        for path in (old_path, new_path)
    )


def _apply_changes(
    root: Path,
    config: Config,
    data: dict[str, Any],
    alternates: set[str],
    changes: list[tuple[str, str | None, str | None]],
) -> tuple[bool, set[str]]:
    changed_python = False
    changed_paths: set[str] = set()
    for _status, old_path, new_path in changes:
        _drop_file(data, old_path)
        _drop_file(data, new_path)
        if any(path and path.endswith(".py") for path in (old_path, new_path)):
            changed_python = True
        changed_paths.update(path for path in (old_path, new_path) if path is not None)
        if new_path is not None:
            _collect_file(root, new_path, config, data, alternates)
    return changed_python, changed_paths


def update(
    previous: dict[str, Any],
    root: Path,
    config: Config,
    changes: list[tuple[str, str | None, str | None]],
    *,
    preserve_index: bool = False,
) -> dict[str, Any]:
    """Recompute changed paths and dependent package export surfaces."""
    if _manifest_changed(changes):
        # Manifest edits can add, remove, or relocate library roots; all facts can change.
        return _collect(root, config, preserve_index=preserve_index)
    data = _copy_data(previous)
    if not preserve_index:
        jsts._clear_index_cache()
    alternates = rust._alternate_library_roots(root, config)
    if _alternate_source_paths(previous) is None and alternates:
        return _collect(root, config, preserve_index=preserve_index)
    changed_python, changed_paths = _apply_changes(root, config, data, alternates, changes)
    if changed_python:
        _refresh_initializers(root, config, data, alternates)
    legacy = previous.get("version") in _LEGACY_VERSIONS
    surfaces = rust._project_api(root, config, changed_paths=None if legacy else changed_paths)
    if surfaces is not None:
        _replace_rust_api(data, surfaces)
    data["rust_source_paths"] = sorted(alternates)
    return _finish(root, config, data, preserve_index=preserve_index)


def collect(
    root: Path,
    config: Config,
    *,
    preserve_index: bool = False,
) -> dict[str, Any]:
    return _collect(root, config, preserve_index=preserve_index)


def _collect(
    root: Path,
    config: Config,
    *,
    preserve_index: bool = False,
    legacy_rust_api: bool = False,
    alternate_metrics: bool = True,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": VERSION,
        "complexity": {},
        "api": {},
        "dependencies": [],
        "edges": [],
        "tests": {},
        "test_cases": {},
    }
    alternates = rust._alternate_library_roots(root, config) if alternate_metrics else set()
    sources = _source_files(root, config, alternates)
    for rel in sources:
        _collect_file(root, rel, config, data, alternates)
    data["rust_source_paths"] = sorted(alternates)
    if any(rust._rust_api_path(rel) for rel in sources):
        _replace_rust_api(data, rust._project_api(root, config, legacy=legacy_rust_api) or {})
    return _finish(root, config, data, preserve_index=preserve_index)


def _baseline_path(root: Path, path: str) -> Path:
    try:
        candidate = confined(root, path)
    except ConfinedPathError as exc:
        raise BaselineError(str(exc)) from exc
    raw = root / Path(path)
    if raw.is_symlink():
        raise BaselineError(f"baseline path must not be a symlink: {path}")
    return candidate


def load(root: Path, path: str) -> dict[str, Any] | None:
    candidate = _baseline_path(root, path)
    if not candidate.is_file():
        return None
    try:
        if candidate.stat().st_size > 64 * 1024 * 1024:
            raise BaselineError("baseline exceeds 64 MiB")
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BaselineError(str(exc)) from exc
    if not isinstance(data, dict) or data.get("version") not in {*_LEGACY_VERSIONS, VERSION}:
        raise BaselineError(f"unsupported baseline format (expected version {VERSION})")
    return data


def write(root: Path, path: str, data: dict[str, Any]) -> Path:
    candidate = _baseline_path(root, path)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    handle = -1
    temporary = ""
    try:
        handle, temporary = tempfile.mkstemp(prefix=".aed-baseline-", dir=candidate.parent)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            handle = -1
            stream.write(payload)
        os.replace(temporary, candidate)
    except OSError as exc:
        raise BaselineError(f"could not write baseline {path}: {exc}") from exc
    finally:
        if handle >= 0:
            os.close(handle)
        if temporary:
            Path(temporary).unlink(missing_ok=True)
    return candidate


def _nested_total(mapping: dict[str, Any]) -> int:
    return sum(
        score
        for values in mapping.values()
        for score in _mapping(values).values()
        if isinstance(score, int)
    )


def _complexity_findings(
    baseline: dict[str, Any], head: dict[str, Any], config: Config
) -> list[Finding]:
    base_map = _mapping(baseline.get("complexity"))
    head_map = _mapping(head.get("complexity"))
    findings: list[Finding] = []
    for file, functions in base_map.items():
        current = _mapping(head_map.get(file))
        for name, score in _mapping(functions).items():
            value = current.get(name)
            if isinstance(score, int) and isinstance(value, int) and value > score:
                findings.append(
                    Finding(
                        "baseline",
                        "error",
                        f"`{name}` complexity grew {score} -> {value} since baseline",
                        path=file,
                        evidence=_EVIDENCE,
                    )
                )
    base_total = _nested_total(base_map)
    head_total = _nested_total(head_map)
    allowed = base_total + max(0, config.max_baseline_complexity_growth)
    if head_total > allowed:
        findings.append(
            Finding(
                "baseline",
                "error",
                f"total complexity grew {base_total} -> {head_total} since baseline "
                f"(allowed +{max(0, config.max_baseline_complexity_growth)})",
                evidence=_EVIDENCE,
            )
        )
    return findings


def _api_symbols(value: object) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(name): str(signature) for name, signature in value.items()}
    if isinstance(value, list):
        return {str(name): "" for name in value}
    return {}


def _rust_api_lookup(data: dict[str, Any], api: dict[str, Any]) -> dict[tuple[str, str], str]:
    alternates = _alternate_rust_paths(data)
    return rust._api_lookup({
        rel: _api_symbols(symbols) for rel, symbols in api.items()
        if rel.endswith(rust.EXTENSIONS) or rel in alternates
    })


def _matched_alternate_api(
    base_symbols: dict[str, str],
    file: str,
    rust_head: dict[tuple[str, str], str],
    head_map: dict[str, Any],
) -> dict[str, str]:
    crate_symbols = {
        name: signature
        for name, signature in base_symbols.items()
        if rust._is_crate_symbol(name)
    }
    matched = rust._matching_api(crate_symbols, file, rust_head)
    other_symbols = {
        name: signature
        for name, signature in base_symbols.items()
        if not rust._is_crate_symbol(name)
    }
    if other_symbols:
        head_file = _api_symbols(head_map.get(file))
        matched.update(
            {name: signature for name, signature in head_file.items() if name in other_symbols}
        )
    return matched


def _api_findings(baseline: dict[str, Any], head: dict[str, Any], config: Config) -> list[Finding]:
    base_map = _mapping(baseline.get("api"))
    head_map = _mapping(head.get("api"))
    rust_head = _rust_api_lookup(head, head_map)
    alternates = _alternate_rust_paths(baseline)
    findings: list[Finding] = []
    for file, symbols in base_map.items():
        base_symbols = _api_symbols(symbols)
        if file.endswith(rust.EXTENSIONS) or file in alternates:
            head_symbols = _matched_alternate_api(base_symbols, file, rust_head, head_map)
        else:
            head_symbols = _api_symbols(head_map.get(file))
        for symbol, signature in base_symbols.items():
            if symbol not in head_symbols:
                findings.append(
                    Finding(
                        "baseline",
                        "error",
                        f"public symbol `{symbol}` removed since baseline",
                        path=file,
                        evidence=_EVIDENCE,
                    )
                )
            elif signature and head_symbols[symbol] and not languages._compatible_signature(
                signature, head_symbols[symbol]
            ):
                findings.append(
                    Finding(
                        "baseline",
                        "error",
                        f"public symbol `{symbol}` signature changed "
                        f"{signature} -> {head_symbols[symbol]} since baseline",
                        path=file,
                        evidence=_EVIDENCE,
                    )
                )
    base_total = sum(len(_api_symbols(value)) for value in base_map.values())
    head_total = sum(len(_api_symbols(value)) for value in head_map.values())
    if head_total > base_total + max(0, config.max_baseline_api_growth):
        findings.append(
            Finding(
                "baseline",
                "error",
                f"public API grew {base_total} -> {head_total} symbols since baseline "
                f"(allowed +{max(0, config.max_baseline_api_growth)})",
                evidence=_EVIDENCE,
            )
        )
    return findings


def _dependency_findings(
    baseline: dict[str, Any], head: dict[str, Any], config: Config
) -> list[Finding]:
    base = set(baseline.get("dependencies") or [])
    current = set(head.get("dependencies") or [])
    if baseline.get("version") in _LEGACY_VERSIONS:
        added = sorted(key for key in current if key.partition(":")[2] not in base)
    else:
        added = sorted(current - base)
    if len(added) <= max(0, config.max_baseline_dependency_growth):
        return []
    listing = ", ".join(added[:8])
    if len(added) > 8:
        listing += f", +{len(added) - 8} more"
    return [
        Finding(
            "baseline",
            "error",
            f"new dependencies since baseline: {listing}",
            evidence=_EVIDENCE,
        )
    ]


def _edge_findings(baseline: dict[str, Any], head: dict[str, Any], config: Config) -> list[Finding]:
    base = {tuple(edge) for edge in baseline.get("edges") or [] if isinstance(edge, list) and len(edge) == 2}
    current = {tuple(edge) for edge in head.get("edges") or [] if isinstance(edge, list) and len(edge) == 2}
    added = sorted(current - base)
    if len(added) <= max(0, config.max_baseline_edge_growth):
        return []
    listing = ", ".join(f"{source} -> {target}" for source, target in added[:8])
    if len(added) > 8:
        listing += f", +{len(added) - 8} more"
    return [
        Finding(
            "baseline",
            "error",
            f"new package edges since baseline: {listing}",
            evidence=_EVIDENCE,
        )
    ]


def _test_findings(baseline: dict[str, Any], head: dict[str, Any]) -> list[Finding]:
    base_map = _mapping(baseline.get("tests"))
    head_map = _mapping(head.get("tests"))
    findings: list[Finding] = []
    for file, tests in base_map.items():
        current = _mapping(head_map.get(file))
        for name, count in _mapping(tests).items():
            if name not in current:
                findings.append(
                    Finding(
                        "baseline",
                        "error",
                        f"test `{name}` removed since baseline",
                        path=file,
                        evidence=_EVIDENCE,
                    )
                )
            elif isinstance(count, int) and isinstance(current[name], int) and current[name] < count:
                findings.append(
                    Finding(
                        "baseline",
                        "error",
                        f"test `{name}` assertions are {current[name]} since baseline, was {count}",
                        path=file,
                        evidence=_EVIDENCE,
                    )
                )
    return findings


def _test_case_findings(baseline: dict[str, Any], head: dict[str, Any]) -> list[Finding]:
    base_map = _mapping(baseline.get("test_cases"))
    head_map = _mapping(head.get("test_cases"))
    findings: list[Finding] = []
    for file, cases in base_map.items():
        current = _mapping(head_map.get(file))
        for name, count in _mapping(cases).items():
            if not isinstance(count, int) or name not in current:
                continue
            now = current[name]
            if isinstance(now, int) and now < count:
                findings.append(
                    Finding(
                        "baseline",
                        "error",
                        f"test `{name}` parameterized cases are {now} since baseline, was {count}",
                        path=file,
                        evidence=_EVIDENCE,
                    )
                )
    return findings


def compare(
    baseline: dict[str, Any], head: dict[str, Any], config: Config
) -> list[Finding]:
    findings = _complexity_findings(baseline, head, config)
    findings.extend(_api_findings(baseline, head, config))
    findings.extend(_dependency_findings(baseline, head, config))
    findings.extend(_edge_findings(baseline, head, config))
    findings.extend(_test_findings(baseline, head))
    findings.extend(_test_case_findings(baseline, head))
    return findings
