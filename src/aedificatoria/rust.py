"""Rust analysis backed by the pinned tree-sitter Rust grammar.

This replaces the former hand-written lexer. The manifest/crate index stays
independent of parsing; item, API, complexity, and test analysis come from the
tree-sitter syntax tree.
"""

from __future__ import annotations

import os
import posixpath
import re
import tomllib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import tree_sitter_rust
from tree_sitter import Language, Node, Parser, Tree

from .config import Config
from .git import _source_file, tracked_files
from .model import ImportRef, TestInfo
from .paths import ConfinedPathError, MAX_SOURCE_BYTES, confined, read_text
from .syntax import tree_sitter_error

NAME = "rust"
EXTENSIONS = (".rs",)

STDLIB = frozenset({"std", "core", "alloc", "proc_macro", "test"})

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    "coverage",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".cache",
    "out",
}

_FUNCTION_TYPES = frozenset({"function_item", "function_signature_item"})
_TYPE_ITEMS = frozenset({"struct_item", "enum_item", "union_item", "type_item"})
_BRANCH_TYPES = frozenset(
    {
        "if_expression",
        "for_expression",
        "while_expression",
        "loop_expression",
        "match_arm",
    }
)
_LOGICAL = frozenset({"&&", "||"})
_TEST_ATTRS = frozenset({"test", "rstest", "test_case"})

_PARSER = Parser(Language(tree_sitter_rust.language()))
_CACHE_TEXT_LIMIT = 32 * 1024  # Characters; larger inputs are parsed without retaining them.


@dataclass(frozen=True)
class RustFile:
    tree: Tree
    path: str


def _parse_uncached(text: str) -> Tree:
    return _PARSER.parse(text.encode("utf-8"))


_parse_cached = lru_cache(maxsize=256)(_parse_uncached)


def _parse_tree(text: str) -> Tree:
    return _parse_cached(text) if len(text) <= _CACHE_TEXT_LIMIT else _parse_uncached(text)


@lru_cache(maxsize=256)
def _manifest_cached(text: str) -> dict:
    return tomllib.loads(text)


def _manifest_data(text: str) -> dict:
    return _manifest_cached(text) if len(text) <= _CACHE_TEXT_LIMIT else tomllib.loads(text)


def parse_text(_path: str, text: str | None) -> RustFile | None:
    if text is None:
        return None
    return RustFile(_parse_tree(text), _path)


def syntax_error(text: str | None) -> tuple[int, str, str] | None:
    if text is None:
        return None
    return tree_sitter_error(_parse_tree(text), text)


def _field(node: Node | None, name: str) -> Node | None:
    return node.child_by_field_name(name) if node is not None else None


def _text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", "replace")


def _line(node: Node) -> int:
    return node.start_point.row + 1


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _visibility(node: Node) -> str:
    return next(
        (_text(child) for child in node.children if child.type == "visibility_modifier"),
        "",
    )


def _is_public(node: Node) -> bool:
    return _visibility(node) == "pub"


def _type_name(node: Node | None) -> str:
    if node is None:
        return ""
    name = _field(node, "name")
    if name is not None:
        return _text(name)
    inner = _field(node, "type")
    if inner is not None:
        return _type_name(inner)
    return _text(node)


def _parameter_signature(parameters: Node | None) -> str:
    if parameters is None:
        return "()"
    parts: list[str] = []
    for child in parameters.named_children:
        if child.type != "parameter":
            parts.append(_text(child))
            continue
        type_node = next(
            (
                named
                for named in reversed(child.named_children)
                if named.type not in {"identifier", "mutable_specifier", "self_parameter"}
            ),
            None,
        )
        parts.append(_text(type_node) if type_node is not None else _text(child))
    return "(" + ",".join(parts) + ")"


def _signature(node: Node) -> str:
    parts: list[str] = []
    type_parameters = _field(node, "type_parameters")
    if type_parameters is not None:
        parts.append(_text(type_parameters))
    parts.append(_parameter_signature(_field(node, "parameters")))
    returns = _field(node, "return_type")
    if returns is not None:
        parts.append("->" + _text(returns))
    return _norm("".join(parts))


def _key(module: tuple[str, ...], owner: str | None, name: str) -> str:
    parts = module + ((owner,) if owner else ()) + (name,)
    return "::".join(parts)


def _function_api(
    node: Node,
    module: tuple[str, ...],
    owner: str | None,
    default_public: bool,
    api: dict[str, str],
) -> None:
    if not default_public and not _is_public(node):
        return
    name = _field(node, "name")
    if name is not None:
        api[_key(module, owner, _text(name))] = "fn:" + _signature(node)


def _record_api(node: Node, module: tuple[str, ...], api: dict[str, str]) -> None:
    if not _is_public(node):
        return
    name = _field(node, "name")
    if name is None:
        return
    key = _key(module, None, _text(name))
    type_parameters = _field(node, "type_parameters")
    kind = node.type.removesuffix("_item")
    api[key] = f"{kind}:" + _norm(_text(type_parameters))
    body = _field(node, "body")
    if body is None:
        return
    for field in body.named_children:
        if field.type != "field_declaration" or _visibility(field) != "pub":
            continue
        field_name = _field(field, "name")
        if field_name is not None:
            api[f"{key}::{_text(field_name)}"] = "field:" + _norm(_text(_field(field, "type")))


def _enum_api(node: Node, module: tuple[str, ...], api: dict[str, str]) -> None:
    if not _is_public(node):
        return
    name = _field(node, "name")
    if name is None:
        return
    key = _key(module, None, _text(name))
    api[key] = "enum"
    body = _field(node, "body")
    if body is None:
        return
    for variant in body.named_children:
        if variant.type != "enum_variant":
            continue
        variant_name = _field(variant, "name")
        if variant_name is not None:
            api[f"{key}::{_text(variant_name)}"] = "variant"


def _named_item_api(node: Node, module: tuple[str, ...], api: dict[str, str]) -> None:
    if not _is_public(node):
        return
    name = _field(node, "name")
    if name is None:
        return
    kind = node.type.removesuffix("_item")
    api[_key(module, None, _text(name))] = f"{kind}:" + _norm(_text(_field(node, "type")))


_ModulePath = tuple[str, ...]


def _path_parts(node: Node | None) -> _ModulePath:
    if node is None:
        return ()
    if node.type == "generic_type":
        return _path_parts(_field(node, "type"))
    if node.type in {"scoped_identifier", "scoped_type_identifier"}:
        prefix = _field(node, "path")
        parts = ("",) if prefix is None else _path_parts(prefix)
        name = _field(node, "name")
        return (*parts, _text(name).removeprefix("r#")) if parts and name else ()
    if node.type in {"identifier", "type_identifier", "crate", "self", "super"}:
        return (_text(node).removeprefix("r#"),)
    return ()


def _use_bindings(
    node: Node | None,
    prefix: _ModulePath = (),
) -> Iterator[tuple[str, _ModulePath]]:
    if node is None:
        return
    if node.type == "use_list":
        for child in node.named_children:
            yield from _use_bindings(child, prefix)
        return
    if node.type == "scoped_use_list":
        path = _field(node, "path")
        parts = ("",) if path is None else _path_parts(path)
        if parts:
            yield from _use_bindings(_field(node, "list"), prefix + parts)
        return
    alias = _field(node, "alias")
    parts = _path_parts(_field(node, "path") if node.type == "use_as_clause" else node)
    if parts:
        target = prefix if prefix and parts == ("self",) else prefix + parts
        name = _text(alias).removeprefix("r#") if alias is not None else target[-1]
        if name and name != "_":
            yield name, target


@dataclass
class _ApiModule:
    file: str
    body: Node
    types: dict[str, Node] = field(default_factory=dict)
    imports: dict[str, _ModulePath] = field(default_factory=dict)


def _api_modules(tree: RustFile, files: dict[str, RustFile]) -> dict[_ModulePath, _ApiModule]:
    modules: dict[_ModulePath, _ApiModule] = {}

    def visit(path: _ModulePath, directory: str, module: _ApiModule) -> None:
        modules[path] = module
        for child in module.body.named_children:
            if child.type == "use_declaration":
                module.imports.update(_use_bindings(_field(child, "argument")))
                continue
            if child.type not in _TYPE_ITEMS and child.type != "mod_item":
                continue
            name_node = _field(child, "name")
            if name_node is None:
                continue
            name = _text(name_node)
            binding = name.removeprefix("r#")
            if child.type != "mod_item":
                module.types[binding] = child
                continue
            child_path = (*path, binding)
            child_dir = posixpath.join(directory, binding)
            body = _field(child, "body")
            if body is not None:
                visit(child_path, child_dir, _ApiModule(module.file, body))
                continue
            flat = files.get(child_dir + ".rs")
            nested = files.get(posixpath.join(child_dir, "mod.rs"))
            if (flat is None) != (nested is None):
                source = flat or nested
                assert source is not None
                visit(child_path, child_dir, _ApiModule(source.path, source.tree.root_node))

    visit((), posixpath.dirname(tree.path), _ApiModule(tree.path, tree.tree.root_node))
    return modules


def _resolve_receiver(
    modules: dict[_ModulePath, _ApiModule],
    scope: _ModulePath,
    receiver: Node | None,
) -> tuple[_ModulePath, str] | None:
    parts = _path_parts(receiver)
    seen: set[tuple[_ModulePath, str]] = set()
    while parts:
        name, rest = parts[0], parts[1:]
        if name == "crate":
            scope, parts = (), rest
            continue
        if name == "self":
            parts = rest
            continue
        if name == "super" and scope:
            scope, parts = scope[:-1], rest
            continue
        module = modules[scope]
        if rest and (*scope, name) in modules:
            scope, parts = (*scope, name), rest
            continue
        # A root-qualified external path is not a binding in this crate.
        if not name or (scope, name) in seen:
            return None
        seen.add((scope, name))
        item = module.types.get(name) if not rest else None
        if item is not None:
            if item.type != "type_item":
                return (scope, _text(_field(item, "name"))) if _is_public(item) else None
            parts = _path_parts(_field(item, "type"))
        elif name in module.imports:
            parts = module.imports[name] + rest
        else:
            return None
    return None


def _trait_api(node: Node, module: _ModulePath, api: dict[str, str]) -> None:
    name = _field(node, "name")
    if name is None or not _is_public(node):
        return
    owner = _text(name)
    api[_key(module, None, owner)] = "trait"
    body = _field(node, "body")
    if body is not None:
        for child in body.named_children:
            _item_api(child, module, owner, True, api)


def _item_api(
    node: Node,
    module: tuple[str, ...],
    owner: str | None,
    default_public: bool,
    api: dict[str, str],
) -> None:
    kind = node.type
    if kind in _FUNCTION_TYPES:
        _function_api(node, module, owner, default_public, api)
    elif kind in {"struct_item", "union_item"}:
        _record_api(node, module, api)
    elif kind == "enum_item":
        _enum_api(node, module, api)
    elif kind in {"const_item", "static_item", "type_item"}:
        _named_item_api(node, module, api)


def _legacy_api(tree: RustFile) -> dict[str, str]:
    """Project a file onto the API identities stored by v0.1.7 baselines."""
    public_types: set[str] = set()
    api: dict[str, str] = {}

    def visit(
        container: Node,
        module: _ModulePath,
        *,
        index: bool,
        owner: str | None = None,
    ) -> None:
        for child in container.named_children:
            kind = child.type
            if kind == "mod_item":
                name = _field(child, "name")
                body = _field(child, "body")
                if name is not None and body is not None:
                    visit(body, (*module, _text(name)), index=index)
            elif index:
                if kind in {"struct_item", "enum_item", "type_item"} and _is_public(child):
                    name = _field(child, "name")
                    if name is not None:
                        public_types.add(_key(module, None, _text(name)))
            elif kind == "impl_item":
                # Legacy snapshots used the syntactic leaf, before resolving aliases.
                impl_owner = _type_name(_field(child, "type"))
                body = _field(child, "body")
                if impl_owner and body is not None and _key(module, None, impl_owner) in public_types:
                    visit(body, module, index=False, owner=impl_owner)
            elif kind == "trait_item":
                _trait_api(child, module, api)
            elif kind != "union_item":
                _item_api(child, module, owner, False, api)

    visit(tree.tree.root_node, (), index=True)
    visit(tree.tree.root_node, (), index=False)
    return api


def _crate_api(
    modules: dict[_ModulePath, _ApiModule],
    surfaces: dict[str, dict[str, str]],
    prefix: _ModulePath = (),
) -> None:
    for scope, module in modules.items():
        api = surfaces.setdefault(module.file, {})
        module_path = (*prefix, *scope)
        for child in module.body.named_children:
            if child.type == "trait_item":
                _trait_api(child, module_path, api)
            elif child.type == "impl_item":
                body = _field(child, "body")
                if body is None or _field(child, "trait") is not None:
                    continue
                receiver = _resolve_receiver(modules, scope, _field(child, "type"))
                if receiver is None:
                    continue
                owner_scope, owner = receiver
                owner_module = modules[owner_scope]
                owner_path = (*prefix, *owner_scope, owner)
                target = surfaces.setdefault(owner_module.file, {})
                for item in body.named_children:
                    _item_api(item, owner_path, None, False, target)
            else:
                _item_api(child, module_path, None, False, api)


def public_api(tree: RustFile | None) -> dict[str, str]:
    if tree is None:
        return {}
    surfaces: dict[str, dict[str, str]] = {}
    _crate_api(_api_modules(tree, {}), surfaces)
    return surfaces[tree.path]


def _read_source(root: Path, rel: str) -> RustFile | None:
    try:
        return parse_text(rel, read_text(root, rel))
    except (OSError, UnicodeDecodeError, ConfinedPathError):
        return None


def _legacy_project_api(
    root: Path, config: Config, sources: list[str]
) -> dict[str, dict[str, str]]:
    return {
        rel: surface
        for rel in sources
        if config.is_api(rel)
        and not config.is_metric_excluded(rel)
        and (tree := _read_source(root, rel)) is not None
        and (surface := _legacy_api(tree))
    }


class _CargoManifestError(ValueError):
    def __init__(self, path: str, reason: str) -> None:
        super().__init__(path, reason)
        self.path = path
        self.reason = reason

    def __str__(self) -> str:
        return f"{self.path}: {self.reason}"


def _library_string(library: dict, key: str, default: str, manifest: str) -> str:
    value = library.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise _CargoManifestError(manifest, f"[lib].{key} must be a nonempty string")
    return value


def _require_library_file(root: Path, manifest: str, path: str, rel: str) -> None:
    try:
        exists = confined(root, rel).is_file()
    except (OSError, ValueError) as exc:
        raise _CargoManifestError(manifest, f"could not resolve [lib].path {path!r}: {exc}") from exc
    if not exists:
        raise _CargoManifestError(manifest, f"[lib].path {path!r} does not name an existing file")


def _cargo_library(root: Path, manifest: str) -> tuple[str, str] | None:
    try:
        data = _manifest_data(read_text(root, manifest))
    except (OSError, ValueError) as exc:
        raise _CargoManifestError(manifest, f"could not read Cargo manifest: {exc}") from exc
    library = data.get("lib")
    package = data.get("package")
    if not isinstance(package, dict) or not isinstance(name := package.get("name"), str):
        if library is not None:
            raise _CargoManifestError(manifest, "[lib] requires a package name")
        return None
    if library is None and package.get("autolib") is False:
        return None
    if library is not None and not isinstance(library, dict):
        raise _CargoManifestError(manifest, "[lib] must be a table")
    fields = library if library is not None else {}
    path = _library_string(fields, "path", "src/lib.rs", manifest)
    target = _library_string(fields, "name", name.replace("-", "_"), manifest)
    rel = posixpath.normpath(posixpath.join(posixpath.dirname(manifest), path))
    if library is not None:
        _require_library_file(root, manifest, path, rel)
    return rel, f"{name}/{target}"


def _library_candidate(root: Path, manifest: str, *, strict: bool) -> tuple[str, str] | None:
    try:
        return _cargo_library(root, manifest)
    except _CargoManifestError:
        if strict:
            raise
        return None


def _library_roots(
    files: dict[str, RustFile], manifests: list[str], targets: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    candidates = [(rel, identity) for rel, identity in targets if rel in files]
    counts = Counter(identity for _, identity in candidates)
    conventional = {
        posixpath.join(posixpath.dirname(manifest), "src/lib.rs") for manifest in manifests
    }
    roots = [
        (rel, identity if counts[identity] == 1 else _path_crate(rel))
        for rel, identity in candidates
    ]
    roots.extend(
        (rel, _path_crate(rel))
        for rel in files
        if rel not in conventional and (rel in {"lib.rs", "src/lib.rs"} or rel.endswith("/src/lib.rs"))
    )
    return roots


def _path_crate(path: str) -> str:
    return "@" + path.replace("%", "%25").replace("]", "%5D")


def _standalone_api_source(rel: str, files: dict[str, RustFile], manifest_dirs: set[Path]) -> bool:
    if rel == "main.rs" or re.search(r"(?:^|/)src/(?:main\.rs$|bin/)", rel):
        return False
    # Within a conventional source tree only modules reached from the library
    # contribute API. Do not reclassify a binary module when its entry point moves.
    return not any(
        parent.name == "src"
        and (
            (parent / "lib.rs").as_posix() in files
            or parent.parent in manifest_dirs
        )
        for parent in Path(rel).parents
    )


def _rust_api_path(path: str) -> bool:
    return path.endswith(EXTENSIONS) or posixpath.basename(path) == "Cargo.toml"


def _library_targets(
    root: Path, config: Config, paths: list[str], *, strict: bool
) -> tuple[list[str], list[tuple[str, str]]]:
    manifests = [
        rel for rel in paths
        if posixpath.basename(rel) == "Cargo.toml" and _manifest_source(root, rel, config)
    ]
    targets = [
        target for rel in manifests
        if (target := _library_candidate(root, rel, strict=strict)) is not None
    ]
    return manifests, targets


def _alternate_library_roots(
    root: Path, config: Config, *, strict: bool = True
) -> set[str]:
    """Non-.rs explicit library roots that need Rust analysis in their own right."""
    paths = tracked_files(root)
    allowed = set(paths)
    _manifests, targets = _library_targets(root, config, paths, strict=strict)
    return {
        rel
        for rel, _identity in targets
        if not rel.endswith(EXTENSIONS) and rel in allowed and _source_file(root, rel, config)
    }


def _read_project_sources(
    root: Path, config: Config, paths: list[str], roots: set[str]
) -> dict[str, RustFile]:
    return {
        rel: tree
        for rel in paths
        if (rel.endswith(EXTENSIONS) or rel in roots)
        and _source_file(root, rel, config)
        and (tree := _read_source(root, rel)) is not None
    }


def _project_api(
    root: Path, config: Config, *, legacy: bool = False, strict_manifests: bool = True,
    changed_paths: set[str] | None = None,
) -> dict[str, dict[str, str]] | None:
    """Collect library API, or return None when the supplied changes cannot affect it."""
    if changed_paths is not None and not changed_paths:
        return None
    paths = tracked_files(root)
    if legacy:
        sources = [rel for rel in paths if _source_file(root, rel, config, EXTENSIONS)]
        return _legacy_project_api(root, config, sources)
    manifests, targets = _library_targets(root, config, paths, strict=strict_manifests)
    roots = {rel for rel, _ in targets}
    if changed_paths is not None and roots.isdisjoint(changed_paths) and not any(
        _rust_api_path(rel) for rel in changed_paths
    ):
        return None
    files = _read_project_sources(root, config, paths, roots)
    return _library_api(config, files, manifests, targets)


def _manifest_source(root: Path, rel: str, config: Config) -> bool:
    return (
        _source_file(root, rel, config, ("Cargo.toml",))
        and not config.is_test(rel)
        and not config.is_metric_excluded(rel)
    )


def _is_library_api_path(config: Config, rel: str) -> bool:
    if config.is_api(rel):
        return True
    # Apply Rust API globs to explicit roots with alternate extensions as well.
    return (
        not rel.endswith(EXTENSIONS)
        and not config.is_test(rel)
        and config.is_api(posixpath.splitext(rel)[0] + ".rs")
    )


def _is_crate_symbol(symbol: str) -> bool:
    return symbol.startswith("crate[")


def _library_api(
    config: Config, files: dict[str, RustFile], manifests: list[str],
    targets: list[tuple[str, str]],
) -> dict[str, dict[str, str]]:
    manifest_dirs = {Path(rel).parent for rel in manifests}
    surfaces: dict[str, dict[str, str]] = {}
    for rel, identity in _library_roots(files, manifests, targets):
        _crate_api(_api_modules(files[rel], files), surfaces, (f"crate[{identity}]",))
    # Files outside recognized source trees retain standalone API analysis.
    for rel, tree in files.items():
        if rel not in surfaces and _standalone_api_source(rel, files, manifest_dirs):
            surfaces[rel] = public_api(tree)
    return {
        rel: surface
        for rel, surface in surfaces.items()
        if surface and _is_library_api_path(config, rel) and not config.is_metric_excluded(rel)
    }


def _api_identity(
    path: str, symbol: str, renames: dict[str, str] | None = None
) -> tuple[str, str]:
    if not _is_crate_symbol(symbol):
        return (renames.get(path, path) if renames else path), symbol
    if renames and symbol.startswith("crate[@"):
        owner, _, member = symbol.removeprefix("crate[@").partition("]::")
        old_root = owner.replace("%5D", "]").replace("%25", "%")
        if old_root in renames:
            symbol = f"crate[{_path_crate(renames[old_root])}]::{member}"
    return "", symbol


def _api_lookup(surfaces: dict[str, dict[str, str]]) -> dict[tuple[str, str], str]:
    return {
        _api_identity(path, symbol): signature
        for path, surface in surfaces.items()
        for symbol, signature in surface.items()
    }


def _matching_api(
    symbols: dict[str, str], path: str, head: dict[tuple[str, str], str],
    renames: dict[str, str] | None = None,
) -> dict[str, str]:
    return {
        symbol: signature
        for symbol in symbols
        if (signature := head.get(_api_identity(path, symbol, renames))) is not None
    }


def _branches(node: Node) -> int:
    total = 0
    if node.type in _BRANCH_TYPES:
        total += 1
    elif node.type == "binary_expression":
        operator = _field(node, "operator")
        if operator is not None and _text(operator) in _LOGICAL:
            total += 1
    for child in node.named_children:
        if child.type in _FUNCTION_TYPES:
            continue
        total += _branches(child)
    return total


def _record_function(
    node: Node,
    module: tuple[str, ...],
    owner: str | None,
    scores: dict[str, int],
) -> None:
    name = _field(node, "name")
    body = _field(node, "body")
    if name is None or body is None:
        return
    scores[_key(module, owner, _text(name))] = 1 + _branches(body)


def _collect_scores(
    container: Node,
    module: tuple[str, ...],
    owner: str | None,
    scores: dict[str, int],
) -> None:
    for child in container.named_children:
        kind = child.type
        if kind == "mod_item":
            name = _field(child, "name")
            body = _field(child, "body")
            if name is not None and body is not None:
                _collect_scores(body, module + (_text(name),), None, scores)
        elif kind == "impl_item":
            impl_owner = _type_name(_field(child, "type"))
            body = _field(child, "body")
            if impl_owner and body is not None:
                _collect_scores(body, module, impl_owner, scores)
        elif kind == "trait_item":
            name = _field(child, "name")
            body = _field(child, "body")
            if name is not None and body is not None:
                _collect_scores(body, module, _text(name), scores)
        elif kind == "function_item":
            _record_function(child, module, owner, scores)
            body = _field(child, "body")
            if body is not None:
                _collect_scores(body, module, None, scores)
        elif kind in {"source_file", "declaration_list", "block"}:
            _collect_scores(child, module, owner, scores)


def complexity(tree: RustFile | None) -> dict[str, int]:
    if tree is None:
        return {}
    scores: dict[str, int] = {}
    _collect_scores(tree.tree.root_node, (), None, scores)
    return scores


def _strip_attr(text: str) -> str:
    body = text.strip()
    body = body[2:] if body.startswith("#[") else body
    body = body[:-1] if body.endswith("]") else body
    return body.split("(", 1)[0]


def _is_test_attr(text: str) -> bool:
    parts = [part for part in re.split(r"[^A-Za-z0-9_]+", _strip_attr(text)) if part]
    return bool(parts) and parts[-1] in _TEST_ATTRS


def _is_ignore_attr(text: str) -> bool:
    return "ignore" in re.split(r"[^a-z0-9_]+", text.lower())


def _assertion_nodes(node: Node) -> int:
    total = 0
    if node.type == "macro_invocation":
        macro = _field(node, "macro")
        name = _text(macro)
        if name.startswith("assert") or name.startswith("prop_assert"):
            total += 1
    for child in node.named_children:
        total += _assertion_nodes(child)
    return total


def _collect_tests(
    container: Node,
    module: tuple[str, ...],
    inherited_skip: bool,
    functions: set[str],
    skips: set[str],
    nodes: list[tuple[str, Node]],
) -> None:
    attributes: list[str] = []
    for child in container.named_children:
        if child.type == "attribute_item":
            attributes.append(_text(child))
            continue
        if child.type in {"line_comment", "block_comment"}:
            continue
        if child.type == "function_item":
            if any(_is_test_attr(attribute) for attribute in attributes):
                name = _field(child, "name")
                if name is not None:
                    key = _key(module, None, _text(name))
                    functions.add(key)
                    if inherited_skip or any(_is_ignore_attr(attr) for attr in attributes):
                        skips.add(key)
                    nodes.append((key, child))
            attributes = []
            continue
        if child.type == "mod_item":
            name = _field(child, "name")
            body = _field(child, "body")
            if name is not None and body is not None:
                _collect_tests(
                    body,
                    module + (_text(name),),
                    inherited_skip,
                    functions,
                    skips,
                    nodes,
                )
            attributes = []
            continue
        if child.type in {"source_file", "declaration_list", "impl_item", "trait_item"}:
            _collect_tests(child, module, inherited_skip, functions, skips, nodes)
            attributes = []
            continue
        attributes = []


def test_info(tree: RustFile | None) -> TestInfo:
    if tree is None:
        return TestInfo(frozenset(), 0, frozenset())
    functions: set[str] = set()
    skips: set[str] = set()
    nodes: list[tuple[str, Node]] = []
    _collect_tests(tree.tree.root_node, (), False, functions, skips, nodes)
    counts = {key: _assertion_nodes(node) for key, node in nodes}
    return TestInfo(frozenset(functions), sum(counts.values()), frozenset(skips), counts)


def _use_root(node: Node | None) -> str:
    if node is None:
        return ""
    if node.type in {"identifier", "type_identifier", "crate", "self", "super"}:
        return _text(node)
    if node.type in {"scoped_identifier", "scoped_type_identifier"}:
        path = _field(node, "path")
        return _use_root(path) if path is not None else _text(node).split("::")[0]
    if node.type in {"scoped_use_list", "use_as_clause"}:
        return _use_root(_field(node, "path"))
    if node.type == "use_wildcard":
        for child in node.named_children:
            root = _use_root(child)
            if root:
                return root
    if node.type == "use_list":
        for child in node.named_children:
            root = _use_root(child)
            if root:
                return root
    return ""


def _collect_imports(node: Node, specs: list[tuple[str, int]]) -> None:
    if node.type == "use_declaration":
        root = _use_root(_field(node, "argument"))
        if root:
            specs.append((root, _line(node)))
    elif node.type == "extern_crate_declaration":
        name = _field(node, "name")
        if name is not None:
            specs.append((_text(name), _line(node)))
    for child in node.named_children:
        _collect_imports(child, specs)


def imports(tree: RustFile) -> list[ImportRef]:
    specs: list[tuple[str, int]] = []
    _collect_imports(tree.tree.root_node, specs)
    refs: list[ImportRef] = []
    seen: set[str] = set()
    for module, line in specs:
        if module in {"crate", "self", "super", "*"} or module in seen:
            continue
        seen.add(module)
        refs.append(ImportRef(module=module, level=0, line=line))
    return refs


def is_stdlib(module: str) -> bool:
    return module in STDLIB


def _read_manifest(root: Path, rel: str) -> tuple[str, dict[str, tuple[str, int]]]:
    try:
        text = read_text(root, rel)
    except (OSError, UnicodeDecodeError, ConfinedPathError):
        return "", {}
    try:
        data = _manifest_data(text)
    except tomllib.TOMLDecodeError:
        data = {}
    name = ""
    package = data.get("package")
    if isinstance(package, dict) and isinstance(package.get("name"), str):
        name = package["name"].replace("-", "_")
    deps: dict[str, tuple[str, int]] = {}
    table = ""
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        header = re.match(r"^\[(.+?)\]\s*$", stripped)
        if header:
            table = header.group(1).strip().strip('"')
            member = re.match(
                r"^(?:workspace\.|target\..+\.)?(?:dev-|build-)?dependencies\.([A-Za-z0-9_-]+)$",
                table,
            )
            if member:
                deps.setdefault(member.group(1).replace("-", "_"), (rel, number))
            continue
        if not _is_dependency_table(table):
            continue
        key = re.match(r"""^["']?([A-Za-z0-9_.-]+)["']?\s*=""", stripped)
        if key:
            dependency = key.group(1).replace("-", "_").split(".", 1)[0]
            deps.setdefault(dependency, (rel, number))
    return name, deps


def declared_dependencies(root: Path, _config: Config) -> dict[str, tuple[str, int]]:
    manifests, _ = _repo_files(root)
    found: dict[str, tuple[str, int]] = {}
    for rel in manifests:
        if (
            _config.is_excluded(rel)
            or _config.is_test(rel)
            or _config.is_metric_excluded(rel)
        ):
            continue
        _, deps = _read_manifest(root, rel)
        for dependency, site in deps.items():
            found.setdefault(dependency, site)
    return found


def _is_dependency_table(table: str) -> bool:
    return (
        re.fullmatch(
            r"(?:workspace\.|target\..+\.)?(?:dev-|build-)?dependencies",
            table,
        )
        is not None
    )


def _repo_files(root: Path) -> tuple[list[str], list[str]]:
    manifests: list[str] = []
    sources: list[str] = []
    for rel in tracked_files(root):
        name = posixpath.basename(rel)
        full = root / rel
        if full.is_symlink():
            continue
        try:
            if full.stat().st_size > MAX_SOURCE_BYTES:
                continue
        except OSError:
            continue
        if name == "Cargo.toml":
            manifests.append(rel)
        elif name.endswith(".rs"):
            sources.append(rel)
    return manifests, sources


def _collect_modules(node: Node, modules: set[str]) -> None:
    if node.type == "mod_item":
        name = _field(node, "name")
        if name is not None:
            modules.add(_text(name))
    for child in node.named_children:
        _collect_modules(child, modules)


class RepoIndex:
    """Crate names, module names, declared dependencies, and parsed sources."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.crates: dict[str, str] = {}
        self.modules: set[str] = set()
        self.deps: dict[str, tuple[str, int]] = {}
        self.files: dict[str, RustFile] = {}
        self._scan()

    def _scan(self) -> None:
        manifests, sources = _repo_files(self.root)
        for rel in manifests:
            name, deps = _read_manifest(self.root, rel)
            if name:
                self.crates[posixpath.dirname(rel)] = name
            for dependency, site in deps.items():
                self.deps.setdefault(dependency, site)
        for rel in sources:
            tree = _read_source(self.root, rel)
            if tree is None:
                continue
            self.files[rel] = tree
            self.modules.add(Path(rel).stem)
            _collect_modules(tree.tree.root_node, self.modules)

    def crate_of(self, rel: str) -> str:
        directory = posixpath.dirname(rel)
        while True:
            name = self.crates.get(directory)
            if name:
                return name
            if not directory:
                return ""
            directory = posixpath.dirname(directory)


def _usable(rel: str, config: Config) -> bool:
    return (
        not config.is_excluded(rel)
        and not config.is_test(rel)
        and not config.is_metric_excluded(rel)
    )


def package_edges(root: Path, config: Config) -> tuple[set[tuple[str, str]], set[str]]:
    index = RepoIndex(root)
    files = {rel: tree for rel, tree in index.files.items() if _usable(rel, config)}
    packages = {
        package for rel in files if (package := index.crate_of(rel))
    }
    edges: set[tuple[str, str]] = set()
    for rel, tree in files.items():
        package = index.crate_of(rel)
        if not package:
            continue
        for ref in imports(tree):
            if ref.module in packages and ref.module != package:
                edges.add((package, ref.module))
    return edges, packages


def project_imports(root: Path, config: Config) -> dict[str, tuple[str, int]]:
    index = RepoIndex(root)
    found: dict[str, tuple[str, int]] = {
        dependency: site
        for dependency, site in index.deps.items()
        if _usable(site[0], config)
    }
    for rel, tree in index.files.items():
        if not _usable(rel, config):
            continue
        for ref in imports(tree):
            if ref.level != 0 or not ref.module:
                continue
            found.setdefault(ref.module, (rel, ref.line))
    return found


def local_packages(root: Path, _config: Config) -> set[str]:
    index = RepoIndex(root)
    return set(index.crates.values()) | {
        Path(rel).stem for rel in index.files if _usable(rel, _config)
    }
