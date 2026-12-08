#!/usr/bin/env python3
"""Generate and verify hash-bound Weltgewebe review evidence.

The module is intentionally standard-library only.  It is executed from the
trusted default branch by the review-evidence workflow; pull-request code is
never imported or executed by that workflow.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Sequence

if __package__:
    from .attention_impact_contract import (
        attention_impact_decision,
        canonical_product_docs_from_manifest_text,
        product_logic_changes,
        validate_attention_impact_contract_binding,
    )
else:
    from attention_impact_contract import (
        attention_impact_decision,
        canonical_product_docs_from_manifest_text,
        product_logic_changes,
        validate_attention_impact_contract_binding,
    )

SCHEMA_VERSION = 1
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
MAX_EVIDENCE_PAYLOAD_BYTES = 20 * 1024
MIN_REVIEW_REPORT_BYTES = 120
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
REPORT_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
SAFE_OPAQUE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico"}
)
SAFE_OPAQUE_PREFIXES = (
    "docs/",
    "apps/web/static/",
    "apps/web/src/lib/assets/",
    "static/",
)
# Only this exact upstream WOFF2 can be treated like an inspectable asset.
# The trusted workflow derives its SHA-256/byte count/magic from the GitHub
# blob and the companion source+OFL Git blobs; unverified fonts remain opaque.
GARN_FONT_PATH = (
    "apps/web/static/fonts/atkinson-hyperlegible-next-latin-wght-normal.woff2"
)
GARN_FONT_SHA256 = "18b2a1a39a2fa298b0ba5390aca68462669826c90925656f1c1f6796e0e1bbaf"
GARN_FONT_GIT_BLOB = "a9ca4bd6ffda7092b397871cd3b5ad38a372046d"
GARN_FONT_BYTES = 33996
GARN_FONT_PROVENANCE_BLOBS = {
    "apps/web/static/fonts/OFL-Atkinson-Hyperlegible-Next.txt": "9459440df26a30cfb6ed5542485d281bae449e5f",
    "apps/web/static/fonts/README.md": "ed4fb686e498eeffa98f9a6cb7d9a103bf083802",
}
RISK_ORDER = {"R0": 0, "R1": 1, "R2": 2, "R3": 3}
REQUIRED_REVIEWS = {"R0": 0, "R1": 1, "R2": 2, "R3": 2}
AUTHORIZED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
HIGH_RISK_AXES = {
    "security",
    "privacy",
    "data-integrity",
    "concurrency",
    "migration",
    "operations",
}
ALLOWED_AXES = HIGH_RISK_AXES | {
    "correctness",
    "regression",
    "architecture",
    "maintainability",
    "accessibility",
    "user-experience",
    "testing",
}
REVIEW_MODES = {"external", "self-primary", "self-secondary", "self-fallback"}
REVIEW_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
MAX_FALLBACK_REASON_BYTES = 512
RISK_RE = re.compile(r"<!--\s*weltgewebe-risk:\s*(R[0-3])\s*-->", re.IGNORECASE)
EVIDENCE_START_RE = re.compile(r"<!--\s*weltgewebe-review-evidence\b", re.IGNORECASE)
FORWARDED_EVIDENCE_START_RE = re.compile(
    r"<!--\s*weltgewebe-forwarded-review\b", re.IGNORECASE
)


class GovernanceError(RuntimeError):
    """A fail-closed governance error."""


def load_allowed_attesters(path: Path) -> frozenset[str]:
    raw = _load_json(path)
    required = {"schema_version", "allowed_attesters"}
    if not isinstance(raw, dict) or set(raw) != required:
        raise GovernanceError(
            "attester authority file must contain exactly schema_version and allowed_attesters"
        )
    if raw["schema_version"] != SCHEMA_VERSION:
        raise GovernanceError("unsupported attester authority schema")
    values = raw["allowed_attesters"]
    if not isinstance(values, list) or not values:
        raise GovernanceError("allowed_attesters must be a non-empty list")
    normalized: list[str] = []
    for value in values:
        if not isinstance(value, str) or value != value.strip():
            raise GovernanceError("allowed_attesters contains an invalid login")
        if not GITHUB_LOGIN_RE.fullmatch(value):
            raise GovernanceError("allowed_attesters contains an invalid GitHub login")
        normalized.append(value.casefold())
    if len(set(normalized)) != len(normalized):
        raise GovernanceError("allowed_attesters must not contain duplicates")
    return frozenset(normalized)


@dataclass(frozen=True)
class DiffStats:
    changed_files: tuple[str, ...]
    additions: int
    deletions: int
    binary_files: tuple[str, ...]
    opaque_files: tuple[str, ...] = ()
    attention_changed_files: tuple[str, ...] = ()
    verified_font_files: tuple[str, ...] = ()

    @property
    def changed_lines(self) -> int:
        return self.additions + self.deletions

    @property
    def attention_files(self) -> tuple[str, ...]:
        return self.attention_changed_files or self.changed_files


@dataclass(frozen=True)
class Bundle:
    pr_number: int
    base_sha: str
    head_sha: str
    merge_base_sha: str
    diff_sha256: str
    patch_sha256: str
    manifest_path: Path
    diff_path: Path
    patch_path: Path
    request_path: Path
    stats: DiffStats


def _git(repo: Path, args: Sequence[str], *, text: bool = False) -> bytes | str:
    command = [
        "git",
        "-c",
        "core.pager=cat",
        "-c",
        "pager.diff=false",
        "-c",
        "diff.external=",
        "-c",
        "diff.trustExitCode=false",
        "-c",
        "core.fsmonitor=false",
        "-C",
        str(repo),
        *args,
    ]
    completed = subprocess.run(
        command,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
    )
    if completed.returncode != 0:
        stderr = (
            completed.stderr if text else completed.stderr.decode("utf-8", "replace")
        )
        raise GovernanceError(
            f"git command failed ({completed.returncode}): {stderr.strip()}"
        )
    return completed.stdout


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_sha(repo: Path, revision: str) -> str:
    output = _git(repo, ["rev-parse", "--verify", f"{revision}^{{commit}}"], text=True)
    return str(output).strip()


def _decode_git_path(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _parse_numstat_z(raw: bytes) -> tuple[int, int, tuple[str, ...]]:
    """Parse Git's NUL-delimited numstat stream, including rename records.

    A normal record is ``additions<TAB>deletions<TAB>path<NUL>``. For a
    rename/copy Git emits an empty path in that record followed by the old and
    new paths as two additional NUL-delimited fields. Filenames may contain
    tabs, so the first record is split at most twice.
    """

    additions = 0
    deletions = 0
    binary: list[str] = []
    if not raw:
        return additions, deletions, tuple(binary)

    fields = raw.split(b"\0")
    if fields[-1] != b"":
        raise GovernanceError("git numstat stream is not NUL terminated")

    records = iter(fields[:-1])
    for entry in records:
        if not entry:
            raise GovernanceError("git numstat produced an empty record")
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            raise GovernanceError("git numstat produced a malformed record")
        added_raw, deleted_raw, path_raw = parts
        if path_raw:
            path = _decode_git_path(path_raw)
        else:
            try:
                old_path_raw = next(records)
                new_path_raw = next(records)
            except StopIteration as exc:
                raise GovernanceError(
                    "git numstat rename record is incomplete"
                ) from exc
            if not old_path_raw or not new_path_raw:
                raise GovernanceError("git numstat rename paths must not be empty")
            path = _decode_git_path(new_path_raw)
        if not path:
            raise GovernanceError("git numstat path must not be empty")
        if (added_raw == b"-") != (deleted_raw == b"-"):
            raise GovernanceError("git numstat contains a partial binary marker")
        if added_raw == b"-":
            binary.append(path)
            continue
        try:
            added = int(added_raw)
            deleted = int(deleted_raw)
        except ValueError as exc:
            raise GovernanceError("git numstat contains non-numeric totals") from exc
        if added < 0 or deleted < 0:
            raise GovernanceError("git numstat contains negative totals")
        additions += added
        deletions += deleted
    return additions, deletions, tuple(binary)


def _diff_stats(repo: Path, base_sha: str, head_sha: str) -> DiffStats:
    range_spec = f"{base_sha}...{head_sha}"
    names_raw = _git(repo, ["diff", "--name-only", "-z", "--find-renames", range_spec])
    assert isinstance(names_raw, bytes)
    names = tuple(_decode_git_path(part) for part in names_raw.split(b"\0") if part)
    attention_names_raw = _git(
        repo, ["diff", "--name-only", "-z", "--no-renames", range_spec]
    )
    assert isinstance(attention_names_raw, bytes)
    attention_names = tuple(
        dict.fromkeys(
            _decode_git_path(part) for part in attention_names_raw.split(b"\0") if part
        )
    )

    numstat_raw = _git(repo, ["diff", "--numstat", "-z", "--find-renames", range_spec])
    assert isinstance(numstat_raw, bytes)
    additions, deletions, binary_files = _parse_numstat_z(numstat_raw)
    return DiffStats(
        names,
        additions,
        deletions,
        binary_files,
        binary_files,
        attention_names,
    )


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "unknown"


def _canonical_json(data: Any) -> bytes:
    return (
        json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def parse_risk_class(pr_body: str) -> str | None:
    matches = [match.upper() for match in RISK_RE.findall(pr_body or "")]
    if len(matches) != 1:
        return None
    return matches[0]


def _is_safe_opaque_asset(path: str) -> bool:
    lowered = path.lower()
    return (
        lowered.startswith(SAFE_OPAQUE_PREFIXES)
        and Path(lowered).suffix in SAFE_OPAQUE_SUFFIXES
    )


def _partition_opaque_files(
    paths: Iterable[str], *, verified_font_files: Iterable[str] = ()
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    verified = frozenset(verified_font_files)
    reviewable: list[str] = []
    blocking: list[str] = []
    for path in paths:
        allowed = _is_safe_opaque_asset(path) or (
            path in verified and path == GARN_FONT_PATH
        )
        (reviewable if allowed else blocking).append(path)
    return tuple(reviewable), tuple(blocking)


def minimum_risk_for_paths(paths: Iterable[str]) -> str:
    minimum = "R0"
    for raw_path in paths:
        path = raw_path.lower()
        if (
            path.startswith(".github/workflows/")
            or path
            in {
                ".github/grabowski-required-checks.json",
                ".github/review-evidence-authorities.json",
                ".github/pull_request_template.md",
                "scripts/quality/review_governance.py",
                "docs/process/merge-quality-gate.md",
            }
            or path.startswith("infra/")
            or path.startswith("scripts/ops/")
            or "/migrations/" in f"/{path}"
            or any(
                token in path
                for token in ("auth", "security", "privacy", "session", "passkey")
            )
            or path.startswith("docs/deploy/")
            or path.startswith("docs/runbooks/")
        ):
            return "R3"
        if path.endswith(".md"):
            continue
        if _is_safe_opaque_asset(path):
            minimum = max((minimum, "R1"), key=RISK_ORDER.__getitem__)
            continue
        if (
            path.startswith("apps/api/")
            or path.startswith("apps/web/")
            or path.startswith("src/")
            or path.startswith("scripts/")
            or path.startswith("tests/")
            or path.endswith(("cargo.lock", "pnpm-lock.yaml", "package-lock.json"))
            or path.endswith(
                (".rs", ".py", ".ts", ".tsx", ".js", ".mjs", ".svelte", ".sql", ".sh")
            )
        ):
            minimum = "R2"
        else:
            minimum = max((minimum, "R1"), key=RISK_ORDER.__getitem__)
    return minimum


def _r0_scope_valid(stats: DiffStats) -> tuple[bool, str]:
    if stats.changed_lines > 50:
        return (
            False,
            f"R0 permits at most 50 changed lines, found {stats.changed_lines}",
        )
    unsafe = [path for path in stats.changed_files if not path.endswith(".md")]
    if unsafe:
        return False, f"R0 permits Markdown-only changes, found: {', '.join(unsafe)}"
    return True, ""


def _validate_binding(
    *, pr_number: int, base_sha: str, head_sha: str, merge_base_sha: str
) -> None:
    if pr_number < 1:
        raise GovernanceError("PR number must be a positive integer")
    for name, value in (
        ("base_sha", base_sha),
        ("head_sha", head_sha),
        ("merge_base_sha", merge_base_sha),
    ):
        if not SHA40_RE.fullmatch(value):
            raise GovernanceError(f"{name} must be a lowercase 40-character Git SHA")


def _validate_stats(stats: DiffStats) -> None:
    if stats.additions < 0 or stats.deletions < 0:
        raise GovernanceError("diff totals must be non-negative")
    if len(set(stats.changed_files)) != len(stats.changed_files):
        raise GovernanceError("changed_files must not contain duplicates")
    if len(set(stats.binary_files)) != len(stats.binary_files):
        raise GovernanceError("binary_files must not contain duplicates")
    if len(set(stats.opaque_files)) != len(stats.opaque_files):
        raise GovernanceError("opaque_files must not contain duplicates")
    if len(set(stats.attention_files)) != len(stats.attention_files):
        raise GovernanceError("attention_changed_files must not contain duplicates")
    if not set(stats.binary_files).issubset(stats.changed_files):
        raise GovernanceError("binary_files must be a subset of changed_files")
    if not set(stats.opaque_files).issubset(stats.changed_files):
        raise GovernanceError("opaque_files must be a subset of changed_files")
    for field_name, paths in (
        ("changed_files", stats.changed_files),
        ("attention_changed_files", stats.attention_files),
    ):
        for file_path in paths:
            if (
                not isinstance(file_path, str)
                or not file_path
                or file_path != file_path.strip()
                or file_path.startswith("/")
                or any(part in {"", ".", ".."} for part in file_path.split("/"))
                or any(unicodedata.category(char).startswith("C") for char in file_path)
            ):
                raise GovernanceError(f"{field_name} contains an invalid path")


def _build_bundle(
    *,
    output_dir: Path,
    pr_number: int,
    base_sha: str,
    head_sha: str,
    merge_base_sha: str,
    risk_class: str | None,
    diff_bytes: bytes,
    patch_bytes: bytes,
    stats: DiffStats,
    source: str,
) -> Bundle:
    _validate_binding(
        pr_number=pr_number,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
    )
    _validate_stats(stats)
    if not diff_bytes:
        raise GovernanceError("review diff is empty")
    if not patch_bytes:
        raise GovernanceError("review patch is empty")
    if len(diff_bytes) > MAX_ARTIFACT_BYTES or len(patch_bytes) > MAX_ARTIFACT_BYTES:
        raise GovernanceError(
            f"review artifacts exceed the {MAX_ARTIFACT_BYTES}-byte safety limit"
        )
    # Git diff records are LF-framed. bytes.splitlines() also treats a bare CR
    # inside textual hunk content as a boundary and could fabricate a diff header.
    diff_file_count = sum(
        1 for line in diff_bytes.split(b"\n") if line.startswith(b"diff --git ")
    )
    if diff_file_count != len(stats.changed_files):
        raise GovernanceError(
            "review diff file count does not match materialized changed-file list: "
            f"diff={diff_file_count}, metadata={len(stats.changed_files)}"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    diff_hash = _sha256(diff_bytes)
    patch_hash = _sha256(patch_bytes)
    stem = f"weltgewebe-pr-{pr_number}-{_safe_name(head_sha[:12])}-{diff_hash[:12]}"
    diff_path = output_dir / f"{stem}.diff"
    patch_path = output_dir / f"{stem}.patch"
    manifest_path = output_dir / f"{stem}.review.json"
    request_path = output_dir / f"{stem}.review-request.md"
    diff_path.write_bytes(diff_bytes)
    patch_path.write_bytes(patch_bytes)
    reviewable_opaque, blocking_opaque = _partition_opaque_files(
        stats.opaque_files, verified_font_files=stats.verified_font_files
    )

    binding = {
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "merge_base_sha": merge_base_sha,
        "diff_sha256": diff_hash,
        "risk_class": risk_class,
    }
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "kind": "weltgewebe-review-bundle",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source": source,
        "binding": binding,
        "stats": {
            "changed_files": list(stats.changed_files),
            "attention_changed_files": list(stats.attention_files),
            "changed_file_count": len(stats.changed_files),
            "additions": stats.additions,
            "deletions": stats.deletions,
            "binary_files": list(stats.binary_files),
            "opaque_files": list(stats.opaque_files),
            "reviewable_opaque_files": list(reviewable_opaque),
            "blocking_opaque_files": list(blocking_opaque),
        },
        "artifacts": {
            "diff": {
                "filename": diff_path.name,
                "sha256": diff_hash,
                "bytes": len(diff_bytes),
            },
            "patch": {
                "filename": patch_path.name,
                "sha256": patch_hash,
                "bytes": len(patch_bytes),
            },
        },
    }
    manifest_path.write_bytes(_canonical_json(manifest))

    opaque_note = ""
    if reviewable_opaque:
        opaque_note += (
            "\n- Visuell im GitHub-Dateidiff zu prüfende Raster-Assets: "
            + ", ".join(f"`{item}`" for item in reviewable_opaque)
            + "\n"
        )
    if blocking_opaque:
        opaque_note += (
            "\n- Nicht zuverlässig prüfbare und daher blockierende Dateien: "
            + ", ".join(f"`{item}`" for item in blocking_opaque)
            + "\n"
        )
    request = f"""# Weltgewebe – exakter Reviewauftrag

Prüfe ausschließlich den beigefügten Diff. Frühere oder spätere Versionen zählen nicht.

- PR: #{pr_number}
- Risikoklasse: {risk_class or "FEHLT"}
- Basis-Commit: `{base_sha}`
- Head-Commit: `{head_sha}`
- Merge-Basis: `{merge_base_sha}`
- Diff-SHA-256: `{diff_hash}`
- Quelle: `{source}`
- Geänderte Dateien: {len(stats.changed_files)}
- Zeilen: +{stats.additions} / -{stats.deletions}
{opaque_note}
Bewerte mindestens eine klar benannte Achse, etwa `correctness`, `security`,
`data-integrity`, `concurrency`, `architecture`, `testing` oder `operations`.
Benenne konkrete Befunde. Ein PASS ist nur zulässig, wenn alle Mergeblocker behoben
oder nachvollziehbar widerlegt sind. Sichere Raster-Assets in den dokumentierten Doku-/Web-Assetpfaden müssen
im GitHub-Dateidiff visuell geprüft werden. Andere Dateien ohne Textdarstellung
bleiben offene Mergeblocker.

Nach dem Review wird der vollständige Reviewtext als normaler Kommentartext
vor dem Marker hinterlegt. `report_sha256` ist der SHA-256 des getrimmten, auf LF-Zeilenumbrüche
normalisierten UTF-8-Reviewtexts vor dem Marker. Danach folgt genau ein Belegblock:

```text
<VOLLSTÄNDIGER REVIEWTEXT>
<!-- weltgewebe-review-evidence
{{
  "schema_version": 1,
  "pr_number": {pr_number},
  "base_sha": "{base_sha}",
  "head_sha": "{head_sha}",
  "diff_sha256": "{diff_hash}",
  "risk_class": "{risk_class or "R?"}",
  "reviewer": "NAME DES PRÜFERS",
  "report_sha256": "SHA-256 DES REVIEWTEXTS VOR DEM MARKER",
  "review_axis": "correctness",
  "verdict": "PASS",
  "findings_resolved": true
}}
-->
```

Der Kommentar muss von einem freigegebenen GitHub-Attestierer stammen. Leere,
zu kurze, mehrfach markierte oder nicht zum Berichtshash passende Kommentare
zählen nicht. Jeder neue Push, Basiswechsel oder Diffwechsel entwertet den Beleg
automatisch.

Bei R2/R3 darf dieselbe Prüferidentität zwei methodisch getrennte
Eigenreview-Pässe attestieren, ohne zuvor ein Fremdreview anzufordern.
Der erste ergänzt "review_mode": "self-primary", der zweite
"review_mode": "self-secondary"; beide benötigen unterschiedliche
review_session-Werte. Reviewachsen und Berichtshashes müssen ebenfalls
verschieden sein. Bei R3 muss mindestens eine Hochrisikoachse vorliegen.
Eine Unabhängigkeit der beiden Self-Reviews wird nicht behauptet.
Historische self-fallback-Belege mit dokumentiertem fallback_reason bleiben gültig.
"""
    request_path.write_text(request, encoding="utf-8")
    return Bundle(
        pr_number=pr_number,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        diff_sha256=diff_hash,
        patch_sha256=patch_hash,
        manifest_path=manifest_path,
        diff_path=diff_path,
        patch_path=patch_path,
        request_path=request_path,
        stats=stats,
    )


def generate_bundle(
    *,
    repo: Path,
    output_dir: Path,
    base_revision: str,
    head_revision: str,
    pr_number: int,
    risk_class: str | None,
) -> Bundle:
    repo = repo.resolve()
    base_sha = _resolve_sha(repo, base_revision)
    head_sha = _resolve_sha(repo, head_revision)
    merge_base = str(_git(repo, ["merge-base", base_sha, head_sha], text=True)).strip()
    range_spec = f"{base_sha}...{head_sha}"
    diff_bytes = _git(
        repo,
        [
            "diff",
            "--binary",
            "--full-index",
            "--find-renames",
            "--no-ext-diff",
            range_spec,
        ],
    )
    patch_bytes = _git(
        repo,
        [
            "format-patch",
            "--stdout",
            "--binary",
            "--full-index",
            "--no-signature",
            f"{merge_base}..{head_sha}",
        ],
    )
    assert isinstance(diff_bytes, bytes)
    assert isinstance(patch_bytes, bytes)
    return _build_bundle(
        output_dir=output_dir,
        pr_number=pr_number,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base,
        risk_class=risk_class,
        diff_bytes=diff_bytes,
        patch_bytes=patch_bytes,
        stats=_diff_stats(repo, base_sha, head_sha),
        source="local-git-binary",
    )


def _materialized_metadata(path: Path) -> tuple[int, str, str, str, DiffStats]:
    raw = _load_json(path)
    if not isinstance(raw, dict):
        raise GovernanceError("materialized metadata must be a JSON object")
    required = {
        "schema_version",
        "pr_number",
        "base_sha",
        "head_sha",
        "merge_base_sha",
        "changed_file_count",
        "changed_files",
        "additions",
        "deletions",
        "opaque_files",
    }
    optional = {"attention_changed_files", "font_asset_proof"}
    if not required.issubset(raw) or not set(raw).issubset(required | optional):
        missing = sorted(required - set(raw))
        extra = sorted(set(raw) - required - optional)
        raise GovernanceError(
            f"materialized metadata keys mismatch; missing={missing}, extra={extra}"
        )
    schema_version = raw["schema_version"]
    if (
        not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version != SCHEMA_VERSION
    ):
        raise GovernanceError("unsupported materialized metadata schema")
    pr_number = raw["pr_number"]
    additions = raw["additions"]
    deletions = raw["deletions"]
    changed_file_count = raw["changed_file_count"]
    changed_files = raw["changed_files"]
    attention_changed_files = raw.get("attention_changed_files", changed_files)
    opaque_files = raw["opaque_files"]
    if not isinstance(pr_number, int) or isinstance(pr_number, bool):
        raise GovernanceError("materialized pr_number must be an integer")
    for name, value in (
        ("changed_file_count", changed_file_count),
        ("additions", additions),
        ("deletions", deletions),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise GovernanceError(f"materialized {name} must be a non-negative integer")
    if not isinstance(changed_files, list) or not all(
        isinstance(item, str) for item in changed_files
    ):
        raise GovernanceError("materialized changed_files must be a string list")
    if not isinstance(attention_changed_files, list) or not all(
        isinstance(item, str) for item in attention_changed_files
    ):
        raise GovernanceError(
            "materialized attention_changed_files must be a string list"
        )
    if not isinstance(opaque_files, list) or not all(
        isinstance(item, str) for item in opaque_files
    ):
        raise GovernanceError("materialized opaque_files must be a string list")
    if changed_file_count != len(changed_files):
        raise GovernanceError(
            "materialized changed_file_count does not match file list"
        )
    stats = DiffStats(
        tuple(changed_files),
        additions,
        deletions,
        (),
        tuple(opaque_files),
        tuple(attention_changed_files),
    )
    base_sha = raw["base_sha"]
    head_sha = raw["head_sha"]
    merge_base_sha = raw["merge_base_sha"]
    if not all(
        isinstance(value, str) for value in (base_sha, head_sha, merge_base_sha)
    ):
        raise GovernanceError("materialized Git SHAs must be strings")
    _validate_binding(
        pr_number=pr_number,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
    )
    _validate_stats(stats)
    proof = raw.get("font_asset_proof")
    if proof is not None:
        expected_keys = {
            "path",
            "blob_sha",
            "sha256",
            "size",
            "magic",
            "provenance_blobs",
        }
        # The trusted workflow may also verify the removal of this exact
        # pinned font and both license/source companions from the PR base.
        # All unknown WOFF2 and other opaque paths stay blocked.
        exact_keys = (
            expected_keys | {"operation"}
            if (isinstance(proof, dict) and proof.get("operation") == "removed")
            else expected_keys
        )
        if not isinstance(proof, dict) or set(proof) != exact_keys:
            raise GovernanceError("font asset proof fields are invalid")
        if (
            proof["path"] != GARN_FONT_PATH
            or proof["blob_sha"] != GARN_FONT_GIT_BLOB
            or proof["sha256"] != GARN_FONT_SHA256
            or type(proof["size"]) is not int
            or proof["size"] != GARN_FONT_BYTES
            or proof["magic"] != "wOF2"
            or proof["provenance_blobs"] != GARN_FONT_PROVENANCE_BLOBS
            or GARN_FONT_PATH not in stats.opaque_files
            or not set(GARN_FONT_PROVENANCE_BLOBS).issubset(stats.changed_files)
        ):
            raise GovernanceError(
                "font asset proof failed exact font/provenance binding"
            )
        stats = DiffStats(
            stats.changed_files,
            stats.additions,
            stats.deletions,
            stats.binary_files,
            stats.opaque_files,
            stats.attention_changed_files,
            (GARN_FONT_PATH,),
        )
    return pr_number, base_sha, head_sha, merge_base_sha, stats


def _materialized_diff_has_text_hunk(diff_bytes: bytes, path: str) -> bool:
    """Return true only when the exact GitHub diff positively exposes text for path.

    The Files API may omit its per-file patch field for both binary files and
    oversized textual diffs. Missing patch therefore remains an opaque
    candidate. We clear that candidate only when the separately downloaded,
    hash-bound full PR diff contains an ordinary textual hunk for the exact path.

    Git-quoted, renamed, or otherwise ambiguous paths deliberately fail closed.
    """

    try:
        encoded = path.encode("utf-8", "strict")
    except UnicodeEncodeError:
        return False
    if any(byte in encoded for byte in (0, 10, 13)):
        return False

    header = b"diff --git a/" + encoded + b" b/" + encoded + b"\n"
    if diff_bytes.startswith(header):
        start = 0
    else:
        anchored_header = b"\n" + header
        anchored_start = diff_bytes.find(anchored_header)
        if anchored_start < 0:
            return False
        start = anchored_start + 1
    next_start = diff_bytes.find(b"\ndiff --git ", start + len(header))
    end = len(diff_bytes) if next_start < 0 else next_start
    section = diff_bytes[start:end]
    if b"\nGIT binary patch\n" in section or b"\nBinary files " in section:
        return False
    return b"\n@@ " in section


def _resolve_materialized_opaque_files(
    stats: DiffStats, diff_bytes: bytes
) -> DiffStats:
    unresolved = tuple(
        path
        for path in stats.opaque_files
        if not _materialized_diff_has_text_hunk(diff_bytes, path)
    )
    return DiffStats(
        stats.changed_files,
        stats.additions,
        stats.deletions,
        stats.binary_files,
        unresolved,
        stats.attention_changed_files,
        stats.verified_font_files,
    )


def generate_materialized_bundle(
    *,
    output_dir: Path,
    metadata_file: Path,
    diff_file: Path,
    patch_file: Path,
    risk_class: str | None,
) -> Bundle:
    pr_number, base_sha, head_sha, merge_base_sha, stats = _materialized_metadata(
        metadata_file
    )
    diff_bytes = diff_file.read_bytes()
    stats = _resolve_materialized_opaque_files(stats, diff_bytes)
    return _build_bundle(
        output_dir=output_dir,
        pr_number=pr_number,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        risk_class=risk_class,
        diff_bytes=diff_bytes,
        patch_bytes=patch_file.read_bytes(),
        stats=stats,
        source="github-pull-api",
    )


def _flatten_comments(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise GovernanceError("comments JSON must be a list")
    flattened: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, list):
            flattened.extend(entry for entry in item if isinstance(entry, dict))
        elif isinstance(item, dict):
            flattened.append(item)
    return flattened


def _flatten_reviews(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise GovernanceError("reviews JSON must be a list")
    flattened: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, list):
            flattened.extend(entry for entry in item if isinstance(entry, dict))
        elif isinstance(item, dict):
            flattened.append(item)
    return flattened


def _normalized_report_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _github_timestamp(value: Any) -> dt.datetime:
    if not isinstance(value, str) or not value:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _numeric_id(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _decode_evidence_payload(
    body: str, payload_start: int
) -> tuple[dict[str, Any] | None, str | None]:
    """Decode one JSON object and require an adjacent comment terminator.

    ``JSONDecoder.raw_decode`` tracks the JSON boundary correctly even when a
    JSON string itself contains ``-->``. A first-substring search cannot do so.
    """

    source = body[payload_start:].lstrip()
    try:
        record, consumed = json.JSONDecoder().raw_decode(source)
    except json.JSONDecodeError:
        return None, "malformed"
    payload_text = source[:consumed]
    if len(payload_text.encode("utf-8")) > MAX_EVIDENCE_PAYLOAD_BYTES:
        return None, "oversized"
    remainder = source[consumed:].lstrip()
    if not remainder.startswith(("-->", "--!>")):
        return None, "malformed"
    if not isinstance(record, dict):
        return None, "malformed"
    return record, None


def _evidence_blocks(
    comments: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    evidence: list[dict[str, Any]] = []
    parse_failures = 0
    oversized_payloads = 0
    for comment_index, comment in enumerate(comments):
        body = comment.get("body") or ""
        if not isinstance(body, str):
            continue
        starts = list(EVIDENCE_START_RE.finditer(body))
        for block_index, match in enumerate(starts):
            record, failure = _decode_evidence_payload(body, match.end())
            if failure is not None:
                parse_failures += 1
                if failure == "oversized":
                    oversized_payloads += 1
                continue
            assert record is not None
            report_text = _normalized_report_text(body[: match.start()])
            report_bytes = report_text.encode("utf-8")
            record = dict(record)
            record["_payload_keys"] = tuple(record.keys())
            record["_comment_index"] = comment_index
            record["_block_index"] = block_index
            record["_comment_evidence_block_count"] = len(starts)
            record["_report_text_bytes"] = len(report_bytes)
            record["_report_text_sha256"] = _sha256(report_bytes)
            record["_author_association"] = str(
                comment.get("author_association") or ""
            ).upper()
            user = comment.get("user") or {}
            record["_comment_author"] = (
                user.get("login") if isinstance(user, dict) else None
            )
            record["_comment_url"] = comment.get("html_url")
            record["_comment_id"] = _numeric_id(comment.get("id"))
            record["_updated_at"] = (
                comment.get("updated_at") or comment.get("created_at") or ""
            )
            evidence.append(record)
    return evidence, parse_failures, oversized_payloads


def _forwarded_evidence_blocks(
    comments: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    evidence: list[dict[str, Any]] = []
    parse_failures = 0
    oversized_payloads = 0
    for comment_index, comment in enumerate(comments):
        body = comment.get("body") or ""
        if not isinstance(body, str):
            continue
        starts = list(FORWARDED_EVIDENCE_START_RE.finditer(body))
        for block_index, match in enumerate(starts):
            record, failure = _decode_evidence_payload(body, match.end())
            if failure is not None:
                parse_failures += 1
                if failure == "oversized":
                    oversized_payloads += 1
                continue
            assert record is not None
            report_text = _normalized_report_text(body[: match.start()])
            report_bytes = report_text.encode("utf-8")
            record = dict(record)
            record["_payload_keys"] = tuple(record.keys())
            record["_comment_index"] = comment_index
            record["_block_index"] = block_index
            record["_comment_evidence_block_count"] = len(starts)
            record["_report_text_bytes"] = len(report_bytes)
            record["_report_text_sha256"] = _sha256(report_bytes)
            record["_author_association"] = str(
                comment.get("author_association") or ""
            ).upper()
            user = comment.get("user") or {}
            record["_comment_author"] = (
                user.get("login") if isinstance(user, dict) else None
            )
            record["_comment_url"] = comment.get("html_url")
            record["_comment_id"] = _numeric_id(comment.get("id"))
            record["_updated_at"] = (
                comment.get("updated_at") or comment.get("created_at") or ""
            )
            evidence.append(record)
    return evidence, parse_failures, oversized_payloads


def _native_review_evidence(
    *,
    reviews: Sequence[dict[str, Any]],
    head_sha: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int, int]:
    latest: dict[str, dict[str, Any]] = {}
    unauthorized = 0
    malformed = 0
    for index, review in enumerate(reviews):
        state = str(review.get("state") or "").upper()
        if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            continue
        user = review.get("user") or {}
        login = user.get("login") if isinstance(user, dict) else None
        association = str(review.get("author_association") or "").upper()
        if not isinstance(login, str) or not GITHUB_LOGIN_RE.fullmatch(login):
            malformed += 1
            continue
        if association not in AUTHORIZED_ASSOCIATIONS:
            unauthorized += 1
            continue
        commit_id = review.get("commit_id")
        if not isinstance(commit_id, str) or not SHA40_RE.fullmatch(commit_id):
            malformed += 1
            continue
        ordering = (
            _github_timestamp(review.get("submitted_at")),
            _numeric_id(review.get("id")),
            index,
        )
        key = login.casefold()
        previous = latest.get(key)
        if previous is None or ordering >= previous["_ordering"]:
            latest[key] = {
                "reviewer": login,
                "attester": login,
                "state": state,
                "commit_id": commit_id,
                "review_axis": "github-approval",
                "review_url": review.get("html_url"),
                "_ordering": ordering,
            }

    accepted: list[dict[str, Any]] = []
    blocking: list[dict[str, Any]] = []
    stale = 0
    for record in latest.values():
        if record["commit_id"] != head_sha:
            stale += 1
            continue
        if record["state"] == "APPROVED":
            accepted.append(record)
        elif record["state"] == "CHANGES_REQUESTED":
            blocking.append(record)
    return accepted, blocking, stale, unauthorized, malformed


# Native queue proof is deliberately separate from ordinary exact-head reviews.
# Only the trusted review workflow requests it; no caller-supplied list
# of equivalent bases is accepted by the CLI.
MERGE_GROUP_BRANCH_RE = re.compile(
    r"gh-readonly-queue/main/pr-([1-9][0-9]*)-([0-9a-f]{40})"
)
MAX_QUEUE_COMPARE_FILES = 299  # GitHub compare exposes at most 300 files.
MAX_REVIEW_REUSE_BASES = 8


@dataclass(frozen=True)
class MergeGroupProof:
    run_id: int
    group_sha: str
    base_sha: str
    pr_number: int
    head_sha: str
    diff_sha256: str
    reusable_bases: frozenset[str]
    observed_pr_base_sha: str | None = None


def _queue_fail(message: str) -> None:
    raise GovernanceError("merge group: " + message)


def _queue_sha(value: Any) -> bool:
    return isinstance(value, str) and SHA40_RE.fullmatch(value) is not None


def _queue_compare_files(
    comparison: dict[str, Any], *, base: str, head: str
) -> list[dict[str, Any]]:
    # Refuse paginated/truncated commit or file observations rather than
    # interpreting an incomplete comparison as a disjoint change.
    commits = comparison.get("commits")
    files = comparison.get("files")
    total = comparison.get("total_commits")
    if (
        comparison.get("status") != "ahead"
        or (comparison.get("base_commit") or {}).get("sha") != base
        or (comparison.get("merge_base_commit") or {}).get("sha") != base
        or not isinstance(total, int)
        or isinstance(total, bool)
        or not isinstance(commits, list)
        or not commits
        or len(commits) != total
        or commits[-1].get("sha") != head
        or not isinstance(files, list)
        or len(files) > MAX_QUEUE_COMPARE_FILES
    ):
        _queue_fail("incomplete or non-ancestor compare")
    return files


def _queue_file_identity(
    files: Sequence[dict[str, Any]],
) -> dict[str, tuple[str, str, str | None]]:
    result: dict[str, tuple[str, str, str | None]] = {}
    for entry in files:
        name = entry.get("filename")
        status = entry.get("status")
        sha = entry.get("sha")
        previous = entry.get("previous_filename")
        if (
            not isinstance(name, str)
            or not name
            or name in result
            or status not in {"added", "removed", "modified", "renamed", "copied", "changed"}
            or not _queue_sha(sha)
            or (status in {"renamed", "copied"} and not isinstance(previous, str))
            or (previous is not None and (not isinstance(previous, str) or not previous))
        ):
            _queue_fail("invalid or duplicate changed-file identity")
        result[name] = (status, sha, previous)
    return result


def _queue_paths(files: Sequence[dict[str, Any]]) -> set[str]:
    identities = _queue_file_identity(files)
    return set(identities) | {
        previous for _, _, previous in identities.values() if previous is not None
    }


def _queue_run_identity(
    run: dict[str, Any], *, repository: str, run_id: int, expected_group_sha: str
) -> tuple[str, int, str]:
    branch = run.get("head_branch")
    match = MERGE_GROUP_BRANCH_RE.fullmatch(branch) if isinstance(branch, str) else None
    if (
        run.get("id") != run_id
        or run.get("event") != "merge_group"
        or run.get("path") != ".github/workflows/ci.yml"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or (run.get("repository") or {}).get("full_name") != repository
        or (run.get("head_repository") or {}).get("full_name") != repository
        or not _queue_sha(expected_group_sha)
        or run.get("head_sha") != expected_group_sha
        or match is None
    ):
        _queue_fail("run is not the successful exact-repository CI merge group")
    return branch, int(match.group(1)), match.group(2)


# The recursive Git tree response must be complete and content-addressed.
# This is only needed for a one-parent SQUASH group: two-parent MERGE
# retains its existing exact parent, file and diff checks.
MAX_QUEUE_TREE_ENTRIES = 20_000
QUEUE_TREE_TIMEOUT = 15


def _queue_tree_snapshot(
    response: Any, *, root: str,
) -> dict[str, tuple[str, str, str]]:
    """Verify every recursive Git tree object, then return its leaf identities.

    Include empty directory objects as leaves; otherwise directory identity
    is implied by its children. No candidate file is read or executed.
    """
    if (
        not isinstance(response, dict)
        or response.get("sha") != root
        or response.get("truncated") is not False
        or not isinstance(response.get("tree"), list)
        or len(response["tree"]) > MAX_QUEUE_TREE_ENTRIES
        or not _queue_sha(root)
    ):
        _queue_fail("incomplete or unbound recursive tree")
    entries: dict[str, tuple[str, str, str]] = {}
    children: dict[str, list[str]] = {"": []}
    allowed = {
        ("040000", "tree"), ("100644", "blob"), ("100755", "blob"),
        ("120000", "blob"), ("160000", "commit"),
    }
    for entry in response["tree"]:
        if not isinstance(entry, dict):
            _queue_fail("invalid recursive tree entry")
        path, mode, kind, sha = (
            entry.get("path"), entry.get("mode"), entry.get("type"), entry.get("sha")
        )
        if (
            not isinstance(path, str)
            or len(path) > 4096
            or any(part in {"", ".", ".."} or "\x00" in part for part in path.split("/"))
            or path in entries
            or not isinstance(mode, str)
            or not isinstance(kind, str)
            or (mode, kind) not in allowed
            or not _queue_sha(sha)
        ):
            _queue_fail("invalid or duplicate recursive tree entry")
        entries[path] = (mode, kind, sha)
        if kind == "tree":
            children[path] = []
    for path in entries:
        parent = path.rpartition("/")[0]
        if parent not in children:
            _queue_fail("recursive tree omitted parent or contains path collision")
        children[parent].append(path)
    try:
        for directory, paths in children.items():
            items = []
            for path in paths:
                mode, kind, sha = entries[path]
                name = path.rpartition("/")[2].encode("utf-8")
                order = name + (b"/" if kind == "tree" else b"")
                body = mode.lstrip("0").encode("ascii") + b" " + name + b"\0" + bytes.fromhex(sha)
                items.append((order, body))
            payload = b"".join(body for _, body in sorted(items))
            actual = hashlib.sha1(
                b"tree " + str(len(payload)).encode("ascii") + b"\0" + payload,
                usedforsecurity=False,
            ).hexdigest()
            expected = root if not directory else entries[directory][2]
            if actual != expected:
                _queue_fail("recursive tree object hash mismatch")
    except UnicodeError as exc:
        raise GovernanceError("merge group: unsupported tree path encoding") from exc
    return {
        path: identity for path, identity in entries.items()
        if identity[1] != "tree" or not children[path]
    }


def _queue_commit_tree(repository: str, sha: str) -> str:
    commit = _queue_api(repository, f"git/commits/{sha}", timeout=QUEUE_TREE_TIMEOUT)
    tree_object = commit.get("tree") if isinstance(commit, dict) else None
    tree = tree_object.get("sha") if isinstance(tree_object, dict) else None
    if not isinstance(commit, dict) or commit.get("sha") != sha or not _queue_sha(tree):
        _queue_fail("commit tree identity unavailable")
    return tree


def _queue_changed_tree_paths(
    left: dict[str, tuple[str, str, str]], right: dict[str, tuple[str, str, str]],
) -> set[str]:
    return {path for path in left.keys() | right.keys() if left.get(path) != right.get(path)}


def _queue_tree_paths_overlap(left: set[str], right: set[str]) -> bool:
    # Prefix conflicts include directory-to-file and gitlink transitions.
    def contains_descendant(paths: set[str], candidates: set[str]) -> bool:
        ordered = sorted(candidates)
        for path in paths:
            prefix = path + "/"
            index = bisect_left(ordered, prefix)
            if index < len(ordered) and ordered[index].startswith(prefix):
                return True
        return False

    return bool(left & right or contains_descendant(left, right) or contains_descendant(right, left))


def _verify_queue_squash_tree(
    *, repository: str, base: str, head: str, group: str,
    group_commit: dict[str, Any], pr_files: Sequence[dict[str, Any]],
) -> None:
    # GitHub's exact base...head compare identifies the PR's merge base,
    # including a branch that is behind the group base. Its changed-file
    # list is not used as a completeness proof: all four trees are verified.
    compare = _queue_api(repository, f"compare/{base}...{head}", timeout=QUEUE_TREE_TIMEOUT)
    if not isinstance(compare, dict):
        _queue_fail("PR merge base unavailable")
    ancestor_object = compare.get("merge_base_commit")
    base_object = compare.get("base_commit")
    ancestor = ancestor_object.get("sha") if isinstance(ancestor_object, dict) else None
    if (
        not isinstance(base_object, dict)
        or base_object.get("sha") != base
        or compare.get("status") not in ("ahead", "diverged")
        or not _queue_sha(ancestor)
    ):
        _queue_fail("PR merge base unavailable")
    # The group tree is bound to the same exact commit used for parent checks.
    detail = group_commit.get("commit")
    tree_object = detail.get("tree") if isinstance(detail, dict) else None
    group_tree = tree_object.get("sha") if isinstance(tree_object, dict) else None
    if group_commit.get("sha") != group or not _queue_sha(group_tree):
        _queue_fail("group tree identity unavailable")
    roots = {
        sha: _queue_commit_tree(repository, sha)
        for sha in dict.fromkeys((ancestor, base, head))
    }
    roots[group] = group_tree
    snapshots = {
        root: _queue_tree_snapshot(
            _queue_api(repository, f"git/trees/{root}?recursive=1", timeout=QUEUE_TREE_TIMEOUT),
            root=root,
        )
        for root in sorted(set(roots.values()))
    }
    original, current, proposed, combined = (
        snapshots[roots[sha]] for sha in (ancestor, base, head, group)
    )
    pr_delta = _queue_changed_tree_paths(original, proposed)
    base_delta = _queue_changed_tree_paths(original, current)
    if (
        not pr_delta
        or not pr_delta <= _queue_paths(pr_files)
        or _queue_tree_paths_overlap(pr_delta, base_delta)
    ):
        _queue_fail("SQUASH requires a complete disjoint PR tree delta")
    expected = dict(current)
    for path in pr_delta:
        if path in proposed:
            expected[path] = proposed[path]
        else:
            expected.pop(path, None)
    if expected != combined:
        _queue_fail("SQUASH combined tree differs from exact reviewed delta")


def _verify_queue_delta(
    *,
    run: dict[str, Any],
    repository: str,
    run_id: int,
    expected_group_sha: str,
    bundle: Bundle,
    pr: dict[str, Any],
    commit: dict[str, Any],
    ref: dict[str, Any],
    pr_files: Sequence[dict[str, Any]],
    comparison: dict[str, Any],
    group_diff: bytes,
    projected_base_comparison: dict[str, Any] | None = None,
) -> None:
    branch, number, base = _queue_run_identity(
        run, repository=repository, run_id=run_id, expected_group_sha=expected_group_sha
    )
    parents = [parent.get("sha") for parent in commit.get("parents", [])]
    if (
        number != bundle.pr_number
        or pr.get("number") != number
        or pr.get("state") != "open"
        or pr.get("draft") is not False
        or (pr.get("base") or {}).get("ref") != "main"
        or ((pr.get("base") or {}).get("repo") or {}).get("full_name") != repository
        or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repository
        or (pr.get("base") or {}).get("sha") != bundle.base_sha
        or (pr.get("head") or {}).get("sha") != bundle.head_sha
        or commit.get("sha") != expected_group_sha
        # Only exact single-PR MERGE or SQUASH shapes; the latter also
        # requires the independent complete combined-tree proof below.
        or parents not in ([base, bundle.head_sha], [base])
        or ref.get("ref") != "refs/heads/" + branch
        or (ref.get("object") or {}).get("type") != "commit"
        or (ref.get("object") or {}).get("sha") != expected_group_sha
    ):
        _queue_fail("PR, live queue ref or single-PR merge parents do not bind")
    # GitHub can retain an older PR base projection even after main advances.
    # Only an exact forward ancestry comparison with a complete, disjoint
    # context permits group evaluation against that stable PR observation.
    if bundle.base_sha != base:
        if not isinstance(projected_base_comparison, dict):
            _queue_fail("missing projected-base ancestry evidence")
        projected_delta = _queue_paths(_queue_compare_files(
            projected_base_comparison, base=bundle.base_sha, head=base,
        ))
        reviewed_paths = set(bundle.stats.changed_files) | set(bundle.stats.attention_files)
        if _queue_tree_paths_overlap(projected_delta, reviewed_paths):
            _queue_fail("projected base advance overlaps reviewed paths")
    files = _queue_compare_files(comparison, base=base, head=expected_group_sha)
    if (
        not isinstance(pr_files, list)
        or not 0 < len(pr_files) <= MAX_QUEUE_COMPARE_FILES
        or pr.get("changed_files") != len(pr_files)
        or set(_queue_file_identity(pr_files)) != set(bundle.stats.changed_files)
        or _queue_file_identity(pr_files) != _queue_file_identity(files)
        or not group_diff
        or len(group_diff) > MAX_ARTIFACT_BYTES
        or _sha256(group_diff) != bundle.diff_sha256
    ):
        _queue_fail("actual combined-tree delta differs from the reviewed PR")
    if parents == [base]:
        _verify_queue_squash_tree(
            repository=repository, base=base, head=bundle.head_sha,
            group=expected_group_sha, group_commit=commit, pr_files=pr_files,
        )


def _queue_reuse_candidates(
    bundle: Bundle,
    comments: Sequence[dict[str, Any]],
    allowed_attesters: frozenset[str],
) -> set[str]:
    records = _evidence_blocks(comments)[0] + _forwarded_evidence_blocks(comments)[0]
    bases = {
        record["base_sha"]
        for record in records
        if _queue_sha(record.get("base_sha"))
        and record.get("base_sha") != bundle.base_sha
        and record.get("head_sha") == bundle.head_sha
        and record.get("diff_sha256") == bundle.diff_sha256
        and record.get("_author_association") in AUTHORIZED_ASSOCIATIONS
        and str(record.get("_comment_author") or "").casefold() in allowed_attesters
    }
    if len(bases) > MAX_REVIEW_REUSE_BASES:
        return set()  # exact-current-base evidence remains sufficient
    return bases


def _queue_reusable_bases(
    *,
    bundle: Bundle,
    prior_comparisons: dict[str, dict[str, Any]],
) -> frozenset[str]:
    result = set()
    for prior, comparison in prior_comparisons.items():
        if not _queue_sha(prior) or prior == bundle.base_sha:
            _queue_fail("invalid prior review base")
        try:
            files = _queue_compare_files(comparison, base=prior, head=bundle.base_sha)
            paths = _queue_paths(files)
        except _QUEUE_DISCOVERY_ERRORS:
            # Do not combine a positive older review with an unknown older
            # context that may contain a relevant negative verdict. Ordinary
            # exact-current-base evaluation remains available.
            return frozenset()
        reviewed_paths = set(bundle.stats.changed_files) | set(bundle.stats.attention_files)
        if not _queue_tree_paths_overlap(paths, reviewed_paths):
            result.add(prior)
    return frozenset(result)


def _queue_api(
    repository: str, endpoint: str, *, raw_diff: bool = False, timeout: int = 45,
) -> Any:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        _queue_fail("invalid repository")
    command = ["gh", "api", "-H", "X-GitHub-Api-Version: 2022-11-28"]
    if raw_diff:
        command += ["-H", "Accept: application/vnd.github.diff"]
    data = subprocess.check_output(
        command + [f"repos/{repository}/{endpoint}"], timeout=timeout
    )
    if len(data) > MAX_ARTIFACT_BYTES:
        _queue_fail("API response exceeds artifact limit")
    return data if raw_diff else json.loads(data)


MAX_ACTIVE_QUEUE_REFS = 8
MAX_QUEUE_CI_RUNS = 20
QUEUE_DISCOVERY_TIMEOUT = 10  # at most 9 calls, below the 3-minute resolver job limit


def _positive_number(value: Any) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        _queue_fail("invalid PR or CI run number")
    return int(value)


def _queue_target(
    *, repository: str, run: dict[str, Any], ref: dict[str, Any], pr_number: int
) -> dict[str, Any]:
    run_id = _positive_number(run.get("id"))
    group_sha = (ref.get("object") or {}).get("sha")
    branch, number, _ = _queue_run_identity(
        run, repository=repository, run_id=run_id, expected_group_sha=group_sha
    )
    if (
        number != pr_number
        or ref.get("ref") != "refs/heads/" + branch
        or (ref.get("object") or {}).get("type") != "commit"
    ):
        _queue_fail("CI run does not bind the active PR group ref")
    return {
        "key": "group-" + group_sha,
        "pr_number": pr_number,
        "group_run_id": str(run_id),
        "group_sha": group_sha,
    }


# API failures must never erase the ordinary PR status target. Only
# validated repository-owned group refs can become failure-status targets.
_QUEUE_DISCOVERY_ERRORS = (
    GovernanceError, subprocess.SubprocessError, OSError, ValueError,
    TypeError, AttributeError,
)


def _live_group_targets(
    repository: str, pr_number: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Observe bounded active groups, retaining known targets on API failure."""
    prefix = f"gh-readonly-queue/main/pr-{pr_number}-"
    refs = _queue_api(
        repository, f"git/matching-refs/heads/{prefix}", timeout=QUEUE_DISCOVERY_TIMEOUT,
    )
    if not isinstance(refs, list) or len(refs) > MAX_ACTIVE_QUEUE_REFS:
        _queue_fail("incomplete or excessive active group refs")
    targets: list[dict[str, Any]] = []
    observed: dict[str, dict[str, Any]] = {}
    failed = False
    for ref in refs:
        if not isinstance(ref, dict):
            failed = True
            continue
        name = ref.get("ref")
        obj = ref.get("object")
        branch = name.removeprefix("refs/heads/") if isinstance(name, str) else ""
        match = MERGE_GROUP_BRANCH_RE.fullmatch(branch)
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if (
            match is None
            or int(match.group(1)) != pr_number
            or name != "refs/heads/" + branch
            or not isinstance(obj, dict)
            or obj.get("type") != "commit"
            or not _queue_sha(sha)
            or sha in observed
        ):
            failed = True
            continue
        observed[sha] = ref

    for sha, ref in observed.items():
        try:
            runs = _queue_api(
                repository,
                f"actions/workflows/ci.yml/runs?event=merge_group&head_sha={sha}"
                f"&per_page={MAX_QUEUE_CI_RUNS}",
                timeout=QUEUE_DISCOVERY_TIMEOUT,
            )
            entries = runs.get("workflow_runs")
            if (
                not isinstance(entries, list)
                or len(entries) != runs.get("total_count")
                or len(entries) > MAX_QUEUE_CI_RUNS
                or not all(isinstance(entry, dict) for entry in entries)
            ):
                _queue_fail("incomplete group CI run listing")
            successful = [
                run for run in entries
                if run.get("status") == "completed" and run.get("conclusion") == "success"
            ]
            if successful:
                run = max(successful, key=lambda entry: _positive_number(entry.get("id")))
                targets.append(_queue_target(
                    repository=repository, run=run, ref=ref, pr_number=pr_number
                ))
        except _QUEUE_DISCOVERY_ERRORS:
            failed = True

    if failed:
        # A partial listing cannot authorize positive publication. All known
        # exact group refs receive failure-only targets, even without CI IDs.
        # Unknown refs cannot be addressed safely; the PR head is blocked too.
        return [{
            "key": "group-" + sha, "pr_number": pr_number,
            "group_run_id": "", "group_sha": sha, "discovery_failed": "true",
        } for sha in observed], True
    return targets, False


def resolve_review_targets(
    *, repository: str, event_name: str, event: dict[str, Any],
    dispatch_pr_number: str = "",
) -> list[dict[str, Any]]:
    """Resolve PR and group status targets from authenticated GitHub observations."""
    if (event.get("repository") or {}).get("full_name") != repository:
        _queue_fail("foreign event repository")
    if event_name == "workflow_run":
        payload = event.get("workflow_run") or {}
        run_id = _positive_number(payload.get("id"))
        group_sha = payload.get("head_sha")
        try:
            run = _queue_api(repository, f"actions/runs/{run_id}")
            branch, pr_number, _ = _queue_run_identity(
                run, repository=repository, run_id=run_id, expected_group_sha=group_sha
            )
            return [_queue_target(
                repository=repository, run=run,
                ref=_queue_api(repository, f"git/ref/heads/{branch}"), pr_number=pr_number
            )]
        except _QUEUE_DISCOVERY_ERRORS:
            # Only a complete, authenticated workflow_run event can identify
            # a failure-only group target when its live API observations fail.
            # An invalid/ambiguous payload still fails without publishing.
            _, pr_number, _ = _queue_run_identity(
                payload, repository=repository, run_id=run_id,
                expected_group_sha=group_sha,
            )
            return [{
                "key": "group-" + group_sha, "pr_number": pr_number,
                "group_run_id": "", "group_sha": group_sha,
                "discovery_failed": "true",
            }]
    if event_name in {"pull_request_target", "pull_request_review"}:
        pr_number = _positive_number((event.get("pull_request") or {}).get("number"))
    elif event_name == "issue_comment":
        issue = event.get("issue") or {}
        if issue.get("pull_request") is None:
            _queue_fail("comment does not belong to a PR")
        pr_number = _positive_number(issue.get("number"))
    elif event_name == "workflow_dispatch":
        pr_number = _positive_number(dispatch_pr_number)
    else:
        _queue_fail("unsupported review target event")
    pr_target = {
        "key": f"pr-{pr_number}", "pr_number": pr_number,
        "group_run_id": "", "group_sha": "",
    }
    try:
        targets, failed = _live_group_targets(repository, pr_number)
    except _QUEUE_DISCOVERY_ERRORS:
        targets, failed = [], True
    if failed:
        # Do not let a previously green PR status survive a failed discovery.
        # No positive group status may be inferred from absent observations.
        pr_target["discovery_failed"] = "true"
        print("merge group discovery incomplete; blocking known targets",
              file=sys.stderr)
    return [pr_target, *targets]


def _command_resolve_review_targets(args: argparse.Namespace) -> int:
    targets = resolve_review_targets(
        repository=args.repository,
        event_name=args.event_name,
        event=_load_json(Path(args.event_file)),
        dispatch_pr_number=args.dispatch_pr_number,
    )
    print("matrix=" + json.dumps({"include": targets}, separators=(",", ":")))
    return 0



def _observe_merge_group(
    *,
    repository: str,
    run_id: int,
    expected_group_sha: str,
    bundle: Bundle,
    pr_files: list[dict[str, Any]],
    comments: Sequence[dict[str, Any]],
    allowed_attesters: frozenset[str],
) -> MergeGroupProof:
    run = _queue_api(repository, f"actions/runs/{run_id}")
    branch, number, base = _queue_run_identity(
        run, repository=repository, run_id=run_id, expected_group_sha=expected_group_sha
    )
    pr = _queue_api(repository, f"pulls/{number}")
    compare = f"compare/{base}...{expected_group_sha}"
    projected_base_comparison = (
        _queue_api(repository, f"compare/{bundle.base_sha}...{base}")
        if bundle.base_sha != base else None
    )
    _verify_queue_delta(
        run=run,
        repository=repository,
        run_id=run_id,
        expected_group_sha=expected_group_sha,
        bundle=bundle,
        pr=pr,
        commit=_queue_api(repository, f"commits/{expected_group_sha}"),
        ref=_queue_api(repository, f"git/ref/heads/{branch}"),
        pr_files=pr_files,
        comparison=_queue_api(repository, compare),
        group_diff=_queue_api(repository, compare, raw_diff=True),
        projected_base_comparison=projected_base_comparison,
    )
    # Reuse is judged against the actual tested group base, never merely the
    # lagging PR projection. Keep the original materialized bundle unchanged.
    group_bundle = replace(bundle, base_sha=base)
    prior_comparisons = {}
    try:
        for prior in sorted(_queue_reuse_candidates(group_bundle, comments, allowed_attesters)):
            prior_comparisons[prior] = (
                projected_base_comparison
                if prior == bundle.base_sha and projected_base_comparison is not None
                else _queue_api(repository, f"compare/{prior}...{base}")
            )
    except _QUEUE_DISCOVERY_ERRORS:
        # Optional historical evidence must not block exact current reviews.
        # Discard ALL reuse if any candidate base cannot be observed. The
        # mandatory combined-tree and final live identity checks remain fatal.
        prior_comparisons = {}
    live_ref = _queue_api(repository, f"git/ref/heads/{branch}")
    if (
        live_ref.get("ref") != "refs/heads/" + branch
        or (live_ref.get("object") or {}).get("type") != "commit"
        or (live_ref.get("object") or {}).get("sha") != expected_group_sha
    ):
        _queue_fail("live queue ref changed during observation")
    live_pr = _queue_api(repository, f"pulls/{number}")
    if (
        live_pr.get("state") != "open"
        or live_pr.get("draft") is not False
        or (live_pr.get("base") or {}).get("sha") != bundle.base_sha
        or (live_pr.get("head") or {}).get("sha") != bundle.head_sha
    ):
        _queue_fail("PR changed during observation")
    return MergeGroupProof(
        run_id=run_id,
        group_sha=expected_group_sha,
        base_sha=base,
        pr_number=number,
        head_sha=bundle.head_sha,
        diff_sha256=bundle.diff_sha256,
        reusable_bases=_queue_reusable_bases(
            bundle=group_bundle, prior_comparisons=prior_comparisons
        ),
        observed_pr_base_sha=bundle.base_sha if bundle.base_sha != base else None,
    )


def evaluate_evidence(
    *,
    bundle: Bundle,
    risk_class: str | None,
    comments: Sequence[dict[str, Any]],
    allowed_attesters: frozenset[str],
    reviews: Sequence[dict[str, Any]] = (),
    pr_body: str | None = None,
    canonical_product_docs: frozenset[str] | None = None,
    merge_group_proof: MergeGroupProof | None = None,
) -> dict[str, Any]:
    current_review_base = bundle.base_sha
    if merge_group_proof is not None:
        observed_base = (
            merge_group_proof.base_sha if merge_group_proof.observed_pr_base_sha is None
            else merge_group_proof.observed_pr_base_sha
        )
        if (
            (observed_base, merge_group_proof.pr_number, merge_group_proof.head_sha,
             merge_group_proof.diff_sha256)
            != (bundle.base_sha, bundle.pr_number, bundle.head_sha, bundle.diff_sha256)
            or not _queue_sha(merge_group_proof.base_sha)
        ):
            _queue_fail("proof does not bind this review bundle")
        current_review_base = merge_group_proof.base_sha
    review_bases = {current_review_base}
    if merge_group_proof is not None:
        review_bases.update(merge_group_proof.reusable_bases)
    if not allowed_attesters or any(
        not isinstance(login, str) or not GITHUB_LOGIN_RE.fullmatch(login)
        for login in allowed_attesters
    ):
        raise GovernanceError(
            "allowed_attesters must be a non-empty set of GitHub logins"
        )
    normalized_attesters = frozenset(login.casefold() for login in allowed_attesters)
    reasons: list[str] = []
    attention_impact_required = False
    attention_impact_value = None
    if pr_body is not None:
        attention_impact_required = bool(
            product_logic_changes(bundle.stats.attention_files)
        )
        attention_impact_value = attention_impact_decision(pr_body)
        if attention_impact_required and canonical_product_docs is None:
            reasons.append(
                "Attention impact: trusted canonical product docs are unavailable"
            )
        else:
            reasons.extend(
                f"Attention impact: {reason}"
                for reason in validate_attention_impact_contract_binding(
                    pr_body=pr_body,
                    changed_files=bundle.stats.attention_files,
                    canonical_product_docs=canonical_product_docs or (),
                )
            )
    if risk_class is None:
        reasons.append(
            "PR body must contain exactly one risk marker: <!-- weltgewebe-risk: R0|R1|R2|R3 -->"
        )
        risk_class = "R3"

    reviewable_opaque, blocking_opaque = _partition_opaque_files(
        bundle.stats.opaque_files,
        verified_font_files=bundle.stats.verified_font_files,
    )
    if blocking_opaque:
        reasons.append(
            "opaque files outside the reviewable image/verified-font policy block the review evidence gate: "
            + ", ".join(blocking_opaque)
        )

    minimum_risk = minimum_risk_for_paths(bundle.stats.changed_files)
    if RISK_ORDER[risk_class] < RISK_ORDER[minimum_risk]:
        reasons.append(
            f"declared risk {risk_class} is below path-derived minimum {minimum_risk}"
        )
    if risk_class == "R0":
        valid, detail = _r0_scope_valid(bundle.stats)
        if not valid:
            reasons.append(detail)

    records, evidence_parse_failures, oversized_evidence = _evidence_blocks(comments)
    forwarded_records, forwarded_parse_failures, forwarded_oversized = (
        _forwarded_evidence_blocks(comments)
    )
    total_blocks_by_comment = {
        index: len(EVIDENCE_START_RE.findall(str(comment.get("body") or "")))
        + len(FORWARDED_EVIDENCE_START_RE.findall(str(comment.get("body") or "")))
        for index, comment in enumerate(comments)
    }
    for record in [*records, *forwarded_records]:
        record["_comment_evidence_block_count"] = total_blocks_by_comment.get(
            int(record.get("_comment_index", -1)), 0
        )
    exact: list[dict[str, Any]] = []
    stale = 0
    unauthorized = 0
    malformed = evidence_parse_failures + forwarded_parse_failures
    oversized_evidence += forwarded_oversized
    for record in records:
        comment_author = str(record.get("_comment_author") or "").strip()
        if (
            record.get("_author_association") not in AUTHORIZED_ASSOCIATIONS
            or comment_author.casefold() not in normalized_attesters
        ):
            unauthorized += 1
            continue
        required_fields = {
            "schema_version",
            "pr_number",
            "base_sha",
            "head_sha",
            "diff_sha256",
            "risk_class",
            "reviewer",
            "report_sha256",
            "review_axis",
            "verdict",
            "findings_resolved",
        }
        optional_fields = {"review_mode", "review_session", "fallback_reason"}
        payload_keys = record.get("_payload_keys", ())
        payload_key_set = (
            set(payload_keys) if isinstance(payload_keys, tuple) else set()
        )
        if (
            not isinstance(payload_keys, tuple)
            or any(str(key).startswith("_") for key in payload_keys)
            or not required_fields.issubset(payload_key_set)
            or not payload_key_set.issubset(required_fields | optional_fields)
        ):
            malformed += 1
            continue
        schema_version = record.get("schema_version")
        pr_number = record.get("pr_number")
        if (
            not isinstance(schema_version, int)
            or isinstance(schema_version, bool)
            or not isinstance(pr_number, int)
            or isinstance(pr_number, bool)
            or not _queue_sha(record.get("base_sha"))
        ):
            malformed += 1
            continue
        if (
            schema_version != SCHEMA_VERSION
            or pr_number != bundle.pr_number
            or record.get("base_sha") not in review_bases
            or record.get("head_sha") != bundle.head_sha
            or record.get("diff_sha256") != bundle.diff_sha256
            or str(record.get("risk_class", "")).upper() != risk_class
        ):
            stale += 1
            continue
        reviewer_value = record.get("reviewer")
        reviewer_raw = reviewer_value if isinstance(reviewer_value, str) else ""
        reviewer = unicodedata.normalize("NFC", reviewer_raw.strip())
        report_sha256 = str(record.get("report_sha256") or "").strip()
        axis = str(record.get("review_axis") or "").strip().lower()
        verdict = str(record.get("verdict") or "").strip().upper()
        review_mode_present = "review_mode" in payload_key_set
        review_session_present = "review_session" in payload_key_set
        fallback_reason_present = "fallback_reason" in payload_key_set
        review_mode_raw = record.get("review_mode", "external")
        review_mode = (
            review_mode_raw.strip().lower() if isinstance(review_mode_raw, str) else ""
        )
        review_session_raw = record.get("review_session", "")
        review_session = (
            review_session_raw.strip() if isinstance(review_session_raw, str) else ""
        )
        fallback_reason_raw = record.get("fallback_reason", "")
        fallback_reason = (
            unicodedata.normalize("NFC", fallback_reason_raw.strip())
            if isinstance(fallback_reason_raw, str)
            else ""
        )
        self_review_fields_valid = True
        if review_mode == "external":
            self_review_fields_valid = (
                (not review_mode_present or review_mode_raw == review_mode_raw.strip())
                and not review_session_present
                and not fallback_reason_present
            )
        elif review_mode in {"self-primary", "self-secondary", "self-fallback"}:
            self_review_fields_valid = bool(
                review_mode_present
                and isinstance(review_mode_raw, str)
                and review_mode_raw == review_mode_raw.strip()
                and review_session_present
                and isinstance(review_session_raw, str)
                and review_session_raw == review_session_raw.strip()
                and REVIEW_SESSION_RE.fullmatch(review_session)
            )
            if review_mode in {"self-primary", "self-secondary"}:
                self_review_fields_valid = (
                    self_review_fields_valid and not fallback_reason_present
                )
            else:
                fallback_bytes = len(fallback_reason.encode("utf-8"))
                self_review_fields_valid = (
                    self_review_fields_valid
                    and fallback_reason_present
                    and isinstance(fallback_reason_raw, str)
                    and fallback_reason_raw == fallback_reason_raw.strip()
                    and 20 <= fallback_bytes <= MAX_FALLBACK_REASON_BYTES
                    and not any(
                        unicodedata.category(char).startswith("C")
                        for char in fallback_reason
                    )
                )
        else:
            self_review_fields_valid = False
        if (
            not reviewer
            or reviewer_raw != reviewer_raw.strip()
            or len(reviewer) > 120
            or any(unicodedata.category(char).startswith("C") for char in reviewer)
            or not REPORT_SHA256_RE.fullmatch(report_sha256)
            or report_sha256 != record.get("_report_text_sha256")
            or record.get("_report_text_bytes", 0) < MIN_REVIEW_REPORT_BYTES
            or record.get("_comment_evidence_block_count") != 1
            or axis not in ALLOWED_AXES
            or verdict not in {"PASS", "BLOCKED", "FAIL"}
            or not isinstance(record.get("findings_resolved"), bool)
            or not self_review_fields_valid
        ):
            malformed += 1
            continue
        record["reviewer"] = reviewer
        record["report_sha256"] = report_sha256
        record["review_axis"] = axis
        record["verdict"] = verdict
        record["review_mode"] = review_mode
        record["review_session"] = review_session or None
        record["fallback_reason"] = fallback_reason or None
        exact.append(record)

    for record in forwarded_records:
        comment_author = str(record.get("_comment_author") or "").strip()
        if (
            record.get("_author_association") not in AUTHORIZED_ASSOCIATIONS
            or comment_author.casefold() not in normalized_attesters
        ):
            unauthorized += 1
            continue
        required_fields = {
            "schema_version",
            "base_sha",
            "head_sha",
            "diff_sha256",
            "reviewer",
            "review_axis",
            "verdict",
            "findings_resolved",
        }
        payload_keys = record.get("_payload_keys", ())
        if (
            not isinstance(payload_keys, tuple)
            or any(str(key).startswith("_") for key in payload_keys)
            or set(payload_keys) != required_fields
        ):
            malformed += 1
            continue
        schema_version = record.get("schema_version")
        if (not isinstance(schema_version, int) or isinstance(schema_version, bool)
                or not _queue_sha(record.get("base_sha"))):
            malformed += 1
            continue
        if (
            schema_version != SCHEMA_VERSION
            or record.get("base_sha") not in review_bases
            or record.get("head_sha") != bundle.head_sha
            or record.get("diff_sha256") != bundle.diff_sha256
        ):
            stale += 1
            continue
        reviewer_value = record.get("reviewer")
        reviewer_raw = reviewer_value if isinstance(reviewer_value, str) else ""
        reviewer = unicodedata.normalize("NFC", reviewer_raw.strip())
        axis = str(record.get("review_axis") or "").strip().lower()
        verdict = str(record.get("verdict") or "").strip().upper()
        if (
            not reviewer
            or reviewer_raw != reviewer_raw.strip()
            or len(reviewer) > 120
            or any(unicodedata.category(char).startswith("C") for char in reviewer)
            or record.get("_report_text_bytes", 0) < MIN_REVIEW_REPORT_BYTES
            or record.get("_comment_evidence_block_count") != 1
            or axis not in ALLOWED_AXES
            or verdict not in {"PASS", "BLOCKED", "FAIL"}
            or not isinstance(record.get("findings_resolved"), bool)
        ):
            malformed += 1
            continue
        record["reviewer"] = reviewer
        record["report_sha256"] = record["_report_text_sha256"]
        record["review_axis"] = axis
        record["verdict"] = verdict
        record["_forwarded"] = True
        exact.append(record)

    latest: dict[tuple[str, str], dict[str, Any]] = {}
    current_latest: dict[tuple[str, str], dict[str, Any]] = {}

    def ordering(record: dict[str, Any]) -> tuple:
        return (
            _github_timestamp(record.get("_updated_at")),
            int(record.get("_comment_id", 0)),
            int(record.get("_comment_index", 0)),
            int(record.get("_block_index", 0)),
        )

    for record in exact:
        key = (record["reviewer"].casefold(), record["review_axis"])
        previous = latest.get(key)
        if previous is None or ordering(record) >= ordering(previous):
            latest[key] = record
        if record.get("base_sha") == current_review_base:
            previous_current = current_latest.get(key)
            if previous_current is None or ordering(record) >= ordering(previous_current):
                current_latest[key] = record

    # A reused positive must never overrule a current-base negative or a
    # PASS with unresolved findings, even when the older-base attestation
    # is edited later. A later negative on a verified reusable base still
    # blocks an earlier current-base PASS.
    if merge_group_proof is not None:
        for key, record in current_latest.items():
            if (
                record["verdict"] != "PASS" or record.get("findings_resolved") is not True
            ) and latest[key]["verdict"] == "PASS":
                latest[key] = record

    blocking = [record for record in latest.values() if record["verdict"] != "PASS"]
    if blocking:
        reasons.append(
            "current exact review evidence contains blocking verdicts: "
            + ", ".join(
                f"{record['reviewer']}/{record['review_axis']}={record['verdict']}"
                for record in blocking
            )
        )

    accepted = [
        record
        for record in latest.values()
        if record["verdict"] == "PASS" and record.get("findings_resolved") is True
    ]
    (
        native_accepted,
        native_blocking,
        stale_native,
        unauthorized_native,
        malformed_native,
    ) = _native_review_evidence(
        reviews=reviews,
        head_sha=bundle.head_sha,
    )
    if native_blocking:
        reasons.append(
            "current-head GitHub reviews request changes: "
            + ", ".join(record["reviewer"] for record in native_blocking)
        )

    attested_reviewer_ids = {
        unicodedata.normalize("NFC", record["reviewer"]).casefold()
        for record in accepted
    }
    quick_approvals = (
        [
            record
            for record in native_accepted
            if unicodedata.normalize("NFC", record["reviewer"]).casefold()
            not in attested_reviewer_ids
        ]
        if risk_class == "R1"
        else []
    )
    required = REQUIRED_REVIEWS[risk_class]
    accepted_count = len(accepted) + len(quick_approvals)
    if accepted_count < required:
        suffix = (
            " (native current-head APPROVED reviews count for R1)"
            if risk_class == "R1"
            else ""
        )
        reasons.append(
            f"risk {risk_class} requires {required} exact PASS reviews, found {accepted_count}{suffix}"
        )

    reviewer_names = {record["reviewer"].casefold() for record in accepted}
    report_hashes = {record["report_sha256"] for record in accepted}
    axes = {record["review_axis"] for record in accepted}
    if required >= 2:
        self_primary = [
            record for record in accepted if record.get("review_mode") == "self-primary"
        ]
        self_secondary = [
            record
            for record in accepted
            if record.get("review_mode") == "self-secondary"
        ]
        self_fallback = [
            record
            for record in accepted
            if record.get("review_mode") == "self-fallback"
        ]
        primary_sessions = {
            record.get("review_session")
            for record in self_primary
            if record.get("review_session")
        }
        secondary_sessions = {
            record.get("review_session")
            for record in self_secondary
            if record.get("review_session")
        }
        fallback_sessions = {
            record.get("review_session")
            for record in self_fallback
            if record.get("review_session")
        }
        regular_self_pair = (
            len(reviewer_names) == 1
            and bool(primary_sessions)
            and bool(secondary_sessions)
            and primary_sessions.isdisjoint(secondary_sessions)
        )
        explicit_self_fallback = (
            len(reviewer_names) == 1
            and bool(primary_sessions)
            and bool(fallback_sessions)
            and primary_sessions.isdisjoint(fallback_sessions)
            and all(record.get("fallback_reason") for record in self_fallback)
        )
        if len(reviewer_names) < 2 and not (
            regular_self_pair or explicit_self_fallback
        ):
            reasons.append(
                "R2/R3 require two distinct reviewer identities or a "
                "self-primary/self-secondary pair with distinct review sessions "
                "(legacy self-fallback with a documented reason remains valid)"
            )
        if len(report_hashes) < 2:
            reasons.append("R2/R3 require at least two distinct review reports")
        if len(axes) < 2:
            reasons.append("R2/R3 require at least two distinct review axes")
    if risk_class == "R3" and not (axes & HIGH_RISK_AXES):
        reasons.append(
            "R3 requires at least one security, privacy, data-integrity, concurrency, migration or operations review"
        )

    accepted_summary = [
        {
            "kind": (
                "forwarded-external-review"
                if record.get("_forwarded")
                else "attested-report"
            ),
            "reviewer": record["reviewer"],
            "report_sha256": record["report_sha256"],
            "review_axis": record["review_axis"],
            "review_mode": record.get("review_mode", "external"),
            "review_session": record.get("review_session"),
            "attester": record.get("_comment_author"),
            "comment_url": record.get("_comment_url"),
            **({"reviewed_base_sha": record["base_sha"]} if merge_group_proof else {}),
        }
        for record in sorted(
            accepted,
            key=lambda item: (item["review_axis"], item["reviewer"].casefold()),
        )
    ]
    accepted_summary.extend(
        {
            "kind": "github-approval",
            "reviewer": record["reviewer"],
            "report_sha256": None,
            "review_axis": "github-approval",
            "attester": record["attester"],
            "comment_url": record.get("review_url"),
        }
        for record in sorted(
            quick_approvals, key=lambda item: item["reviewer"].casefold()
        )
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "weltgewebe-review-evaluation",
        "pass": not reasons,
        "risk_class": risk_class,
        "minimum_risk_class": minimum_risk,
        "attention_impact_required": attention_impact_required,
        "attention_impact_decision": attention_impact_value,
        "binding": {
            "pr_number": bundle.pr_number,
            "base_sha": bundle.base_sha,
            "head_sha": bundle.head_sha,
            "merge_base_sha": bundle.merge_base_sha,
            "diff_sha256": bundle.diff_sha256,
        },
        "reviewable_opaque_files": list(reviewable_opaque),
        "blocking_opaque_files": list(blocking_opaque),
        "required_review_count": required,
        "accepted_review_count": accepted_count,
        "accepted_reviews": accepted_summary,
        "stale_evidence_count": stale,
        "unauthorized_evidence_count": unauthorized,
        "malformed_evidence_count": malformed,
        "oversized_evidence_count": oversized_evidence,
        "stale_native_review_count": stale_native,
        "unauthorized_native_review_count": unauthorized_native,
        "malformed_native_review_count": malformed_native,
        "reasons": reasons,
        **({"merge_group": {
            "run_id": merge_group_proof.run_id,
            "group_sha": merge_group_proof.group_sha,
            "base_sha": merge_group_proof.base_sha,
            **({"observed_pr_base_sha": merge_group_proof.observed_pr_base_sha}
               if merge_group_proof.observed_pr_base_sha is not None else {}),
            "reusable_bases": sorted(merge_group_proof.reusable_bases),
        }} if merge_group_proof else {}),
    }


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GovernanceError(f"cannot read JSON {path}: {exc}") from exc


def _write_failure(output_dir: Path, message: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": "weltgewebe-review-evaluation",
        "pass": False,
        "reasons": [message],
    }
    (output_dir / "evaluation.json").write_bytes(_canonical_json(payload))


def _command_bundle(args: argparse.Namespace) -> int:
    body = (
        Path(args.pr_body_file).read_text(encoding="utf-8") if args.pr_body_file else ""
    )
    risk_class = parse_risk_class(body)
    bundle = generate_bundle(
        repo=Path(args.repo),
        output_dir=Path(args.output_dir),
        base_revision=args.base_sha,
        head_revision=args.head_sha,
        pr_number=args.pr_number,
        risk_class=risk_class,
    )
    print(bundle.manifest_path)
    return 0


def _command_bundle_materialized(args: argparse.Namespace) -> int:
    body = (
        Path(args.pr_body_file).read_text(encoding="utf-8") if args.pr_body_file else ""
    )
    bundle = generate_materialized_bundle(
        output_dir=Path(args.output_dir),
        metadata_file=Path(args.metadata_file),
        diff_file=Path(args.diff_file),
        patch_file=Path(args.patch_file),
        risk_class=parse_risk_class(body),
    )
    print(bundle.manifest_path)
    return 0


def _evaluate_and_write(
    *,
    output_dir: Path,
    bundle: Bundle,
    risk_class: str | None,
    pr_body: str,
    comments_file: Path,
    reviews_file: Path | None,
    authorities_file: Path,
    merge_group_run_id: int | None = None,
    merge_group_sha: str | None = None,
    repository: str | None = None,
    pr_files_file: Path | None = None,
) -> int:
    raw_comments = _load_json(comments_file)
    comments = _flatten_comments(raw_comments)
    reviews = _flatten_reviews(_load_json(reviews_file)) if reviews_file else []
    trusted_manifest = (
        Path(__file__).resolve().parents[2] / "manifest" / "repo-index.yaml"
    ).read_text(encoding="utf-8")
    trusted_product_docs = frozenset(
        canonical_product_docs_from_manifest_text(trusted_manifest)
    )
    allowed_attesters = load_allowed_attesters(authorities_file)
    merge_group_proof = None
    if merge_group_run_id is not None:
        if not repository or not merge_group_sha or pr_files_file is None:
            _queue_fail("missing trusted materialized inputs")
        merge_group_proof = _observe_merge_group(
            repository=repository,
            run_id=merge_group_run_id,
            expected_group_sha=merge_group_sha,
            bundle=bundle,
            pr_files=_load_json(pr_files_file),
            comments=comments,
            allowed_attesters=allowed_attesters,
        )
    elif any(value is not None for value in (merge_group_sha, repository, pr_files_file)):
        _queue_fail("partial merge group arguments")
    evaluation = evaluate_evidence(
        bundle=bundle,
        risk_class=risk_class,
        comments=comments,
        reviews=reviews,
        allowed_attesters=allowed_attesters,
        pr_body=pr_body,
        canonical_product_docs=trusted_product_docs,
        merge_group_proof=merge_group_proof,
    )
    (output_dir / "evaluation.json").write_bytes(_canonical_json(evaluation))
    print(json.dumps(evaluation, sort_keys=True))
    return 0 if evaluation["pass"] else 1


def _command_evaluate(args: argparse.Namespace) -> int:
    output_dir = Path(args.output_dir)
    try:
        body = Path(args.pr_body_file).read_text(encoding="utf-8")
        risk_class = parse_risk_class(body)
        bundle = generate_bundle(
            repo=Path(args.repo),
            output_dir=output_dir,
            base_revision=args.base_sha,
            head_revision=args.head_sha,
            pr_number=args.pr_number,
            risk_class=risk_class,
        )
        return _evaluate_and_write(
            output_dir=output_dir,
            bundle=bundle,
            risk_class=risk_class,
            pr_body=body,
            comments_file=Path(args.comments_file),
            reviews_file=Path(args.reviews_file) if args.reviews_file else None,
            authorities_file=Path(args.authorities_file),
        )
    except Exception as exc:  # fail closed and preserve a machine-readable receipt
        _write_failure(output_dir, f"internal governance failure: {exc}")
        print(f"review governance failed closed: {exc}", file=sys.stderr)
        return 2


def _command_evaluate_materialized(args: argparse.Namespace) -> int:
    output_dir = Path(args.output_dir)
    try:
        body = Path(args.pr_body_file).read_text(encoding="utf-8")
        risk_class = parse_risk_class(body)
        bundle = generate_materialized_bundle(
            output_dir=output_dir,
            metadata_file=Path(args.metadata_file),
            diff_file=Path(args.diff_file),
            patch_file=Path(args.patch_file),
            risk_class=risk_class,
        )
        return _evaluate_and_write(
            output_dir=output_dir,
            bundle=bundle,
            risk_class=risk_class,
            pr_body=body,
            comments_file=Path(args.comments_file),
            reviews_file=Path(args.reviews_file) if args.reviews_file else None,
            authorities_file=Path(args.authorities_file),
            merge_group_run_id=args.merge_group_run_id,
            merge_group_sha=args.merge_group_sha,
            repository=args.repository,
            pr_files_file=Path(args.pr_files_file) if args.pr_files_file else None,
        )
    except Exception as exc:  # fail closed and preserve a machine-readable receipt
        _write_failure(output_dir, f"internal governance failure: {exc}")
        print(f"review governance failed closed: {exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    resolve = subparsers.add_parser("resolve-review-targets")
    resolve.add_argument("--repository", required=True)
    resolve.add_argument("--event-name", required=True)
    resolve.add_argument("--event-file", required=True)
    resolve.add_argument("--dispatch-pr-number", default="")

    bundle = subparsers.add_parser("bundle")
    bundle.add_argument("--repo", required=True)
    bundle.add_argument("--output-dir", required=True)
    bundle.add_argument("--base-sha", required=True)
    bundle.add_argument("--head-sha", required=True)
    bundle.add_argument("--pr-number", required=True, type=int)
    bundle.add_argument("--pr-body-file")

    evaluate = subparsers.add_parser("evaluate")
    evaluate.add_argument("--repo", required=True)
    evaluate.add_argument("--output-dir", required=True)
    evaluate.add_argument("--base-sha", required=True)
    evaluate.add_argument("--head-sha", required=True)
    evaluate.add_argument("--pr-number", required=True, type=int)
    evaluate.add_argument("--pr-body-file", required=True)
    evaluate.add_argument("--comments-file", required=True)
    evaluate.add_argument("--reviews-file")
    evaluate.add_argument("--authorities-file", required=True)

    for name in ("bundle-materialized", "evaluate-materialized"):
        command = subparsers.add_parser(name)
        command.add_argument("--output-dir", required=True)
        command.add_argument("--metadata-file", required=True)
        command.add_argument("--diff-file", required=True)
        command.add_argument("--patch-file", required=True)
        command.add_argument("--pr-body-file", required=name == "evaluate-materialized")
        if name == "evaluate-materialized":
            command.add_argument("--comments-file", required=True)
            command.add_argument("--reviews-file")
            command.add_argument("--authorities-file", required=True)
            command.add_argument("--merge-group-run-id", type=int)
            command.add_argument("--merge-group-sha")
            command.add_argument("--repository")
            command.add_argument("--pr-files-file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "resolve-review-targets":
        return _command_resolve_review_targets(args)
    if args.command == "bundle":
        return _command_bundle(args)
    if args.command == "bundle-materialized":
        return _command_bundle_materialized(args)
    if args.command == "evaluate-materialized":
        return _command_evaluate_materialized(args)
    return _command_evaluate(args)


if __name__ == "__main__":
    raise SystemExit(main())
