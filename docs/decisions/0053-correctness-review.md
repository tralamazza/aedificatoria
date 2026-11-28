# 0053. Harden the guard and preserve API identity

- Status: accepted
- Date: 2026-11-28

## Context

The first composite action could import code from the checkout, expose raw
logs to the runner's command parser, and miss common ancestors in shallow
checkouts. Local checks could select their base from the same candidate policy
they were meant to check. Review also found false positives and false negatives
in ABI, dependency, baseline, and history analysis.

## Decision

- Isolate the versioned action subprocess from checkout imports. Suspend
  workflow commands for diagnostics, and render CI reports from a valid
  completed check. Shadow mode suppresses findings, not tool errors, and
  honors the selected report sinks.
- Honor an explicit comparison base first. Otherwise read the committed
  repository policy at `HEAD` directly from Git; staged and working-tree
  policy still govern the candidate and are still checked for changes.
- Resolve Rust inherent methods via explicit local paths in library targets
  (including Cargo `[lib].path`). Compare package/library identity and qualified
  Rust symbols, independent of declaration or impl file, and retain declaration
  paths for diagnostics. Libraries without a unique Cargo identity use their
  crate root path. Exclude recognized binary roots from library discovery;
  standalone analysis may still see build scripts. Include public unions and
  fields. Do not follow symlinked manifests; use conventional roots when
  manifest metadata is ineligible. A candidate manifest read, parse, or explicit
  library target error blocks analysis and baseline refresh rather than erasing
  its API. Existing library files intentionally excluded from analysis are not
  missing targets. Discover explicit library roots by filename even without a
  `.rs` extension, analyze them for API, syntax, tests, and complexity, and record
  alternate API paths in the v4 snapshot when needed. Record alternate analysis
  roots in the snapshot; snapshots without that key compare alternate-root tests
  and complexity with the old `.rs`-only projection until refreshed. Restrict
  alternate roots to the Git source inventory and check newly activated roots
  even when unchanged. Manifest validation is not gated on Rust changes;
  `use`-based dependency and edge scanning remains `.rs`-only. Wildcard imports
  and `#[path]` module attributes are not resolved.
  Compare old Rust snapshots with the old per-file projection until refreshed;
  use the new scanner for live diffs.
- Share bounded, process-local Rust syntax-tree and Cargo TOML caches across
  analysis passes. Only cache small inputs by exact text; do not cache repository
  inventories or the result of checking whether a target exists.
- Check structural C/C++ layouts for definitions alongside variables and use the
  same overload compatibility rule for diffs and the baseline.
- Qualify dependency identities by language in baseline schema v4; read older
  unqualified names without requiring a flag-day refresh. Refresh this repo's
  snapshot with the new metrics and leave the growth caps unchanged.
- Preserve an existing snapshot on `aed init --baseline`. In history, refresh
  aliases when inherited TypeScript config changes and choose the newest
  GitLab MR window before ordering it for analysis.

## Alternatives considered

- Accept reports based on file existence alone. Rejected: a partial report
  can remain after an infrastructure failure.
- Drop legacy Rust metrics on upgrade. Rejected: it would silently disable
  the Rust API ratchet until users refresh.
- Compare impl locations or match methods by bare name across the repository.
  Rejected: moves are not public API breaks, and unrelated receivers are
  not interchangeable.

## Consequences

The verifier implementation and snapshot change together; old snapshots remain
usable with their original Rust and dependency resolution limits. A refreshed
snapshot may add newly resolved library symbols and omit executable-only
symbols; dependency identities no longer collide across ecosystems.

## Invariants

- Candidate config cannot choose its own default comparison base.
- Rust method relocation alone does not shrink the current-format API surface.
- Cargo library source relocation alone does not change the library API; a
  change to the public module path does.
- Shadow mode never turns an unsuccessful analysis or report into success.
- Existing archive-fallback coverage and all configured caps remain in place.

## Rollback

Revert the implementation and its matching baseline together. Do not carry a
v4 snapshot back to a release that only understands v1–v3.
