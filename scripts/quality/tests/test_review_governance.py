from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
import shutil
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from scripts.quality.review_governance import (
    Bundle,
    MergeGroupProof,
    _verify_queue_delta,
    _queue_tree_snapshot,
    _queue_tree_paths_overlap,
    _verify_queue_squash_tree,
    _queue_reusable_bases,
    _observe_merge_group,
    _queue_reuse_candidates,
    resolve_review_targets,
    DiffStats,
    GARN_FONT_BYTES,
    GARN_FONT_GIT_BLOB,
    GARN_FONT_PATH,
    GARN_FONT_PROVENANCE_BLOBS,
    GARN_FONT_SHA256,
    GovernanceError,
    canonical_product_docs_from_manifest_text,
    evaluate_evidence,
    generate_bundle,
    generate_materialized_bundle,
    load_allowed_attesters,
    minimum_risk_for_paths,
    parse_risk_class,
    _materialized_diff_has_text_hunk,
    _materialized_metadata,
    _parse_numstat_z,
    _partition_opaque_files,
)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return completed.stdout.strip()


def _comment(
    record: dict,
    *,
    association: str = "OWNER",
    author: str = "alex",
    report_text: str | None = None,
    report_sha256: str | None = None,
    comment_id: int = 1,
) -> dict:
    report = report_text or (
        f"Unabhängiger Reviewbericht von {record.get('reviewer')} zur Achse "
        f"{record.get('review_axis')}. Der exakte Diff wurde auf Korrektheit, "
        "Regressionen, Fehlerszenarien und die im Auftrag genannten Invarianten "
        "geprüft. Es bleiben keine unaufgelösten Mergeblocker."
    )
    payload = dict(record)
    normalized_report = report.replace("\r\n", "\n").replace("\r", "\n").strip()
    payload["report_sha256"] = (
        report_sha256 or hashlib.sha256(normalized_report.encode("utf-8")).hexdigest()
    )
    return {
        "id": comment_id,
        "body": report
        + "\n<!-- weltgewebe-review-evidence\n"
        + json.dumps(payload)
        + "\n-->",
        "author_association": association,
        "user": {"login": author},
        "html_url": "https://example.invalid/review",
        "created_at": "2026-07-14T12:00:00Z",
        "updated_at": "2026-07-14T12:00:00Z",
    }


def _forwarded_comment(
    bundle: Bundle,
    *,
    reviewer: str,
    axis: str,
    author: str = "alex",
    comment_id: int = 1,
) -> dict:
    report = (
        f"Extern eingeholter Reviewbericht von {reviewer} zur Achse {axis}. "
        "Der vorgelegte Diff wurde vollständig geprüft, einschließlich Korrektheit, "
        "Regressionen und relevanter Fehlerszenarien. Alle benannten Befunde wurden "
        "nachgearbeitet; es verbleiben keine bekannten Mergeblocker."
    )
    payload = {
        "schema_version": 1,
        "base_sha": bundle.base_sha,
        "head_sha": bundle.head_sha,
        "diff_sha256": bundle.diff_sha256,
        "reviewer": reviewer,
        "review_axis": axis,
        "verdict": "PASS",
        "findings_resolved": True,
    }
    return {
        "id": comment_id,
        "body": report
        + "\n<!-- weltgewebe-forwarded-review\n"
        + json.dumps(payload)
        + "\n-->",
        "author_association": "OWNER",
        "user": {"login": author},
        "html_url": "https://example.invalid/forwarded-review",
        "created_at": "2026-07-22T12:00:00Z",
        "updated_at": "2026-07-22T12:00:00Z",
    }


ALLOWED_ATTESTERS = frozenset({"alex"})
TRUSTED_PRODUCT_DOCS = frozenset({"docs/specs/ui-interaction.md"})


def _review(
    bundle: Bundle,
    *,
    state: str = "APPROVED",
    author: str = "alex",
    association: str = "OWNER",
    commit_id: str | None = None,
    review_id: int = 1,
    submitted_at: str = "2026-07-14T12:00:00Z",
) -> dict:
    return {
        "id": review_id,
        "state": state,
        "commit_id": commit_id or bundle.head_sha,
        "author_association": association,
        "user": {"login": author},
        "html_url": "https://example.invalid/native-review",
        "submitted_at": submitted_at,
    }


def _evaluate(
    *,
    bundle: Bundle,
    risk_class: str,
    comments: list[dict],
    reviews: list[dict] | None = None,
    pr_body: str | None = None,
    canonical_product_docs: frozenset[str] | None = TRUSTED_PRODUCT_DOCS,
) -> dict:
    return evaluate_evidence(
        bundle=bundle,
        risk_class=risk_class,
        comments=comments,
        reviews=reviews or [],
        allowed_attesters=ALLOWED_ATTESTERS,
        pr_body=pr_body,
        canonical_product_docs=canonical_product_docs,
    )


def _bundle(
    *,
    paths: tuple[str, ...] = ("docs/example.md",),
    changed_lines: int = 2,
    attention_paths: tuple[str, ...] = (),
) -> Bundle:
    additions = changed_lines // 2
    deletions = changed_lines - additions
    return Bundle(
        pr_number=42,
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_base_sha="c" * 40,
        diff_sha256="d" * 64,
        patch_sha256="e" * 64,
        manifest_path=Path("manifest.json"),
        diff_path=Path("change.diff"),
        patch_path=Path("change.patch"),
        request_path=Path("request.md"),
        stats=DiffStats(paths, additions, deletions, (), (), attention_paths),
    )


def _record(
    bundle: Bundle, *, reviewer: str, axis: str, risk: str, verdict: str = "PASS"
) -> dict:
    return {
        "schema_version": 1,
        "pr_number": bundle.pr_number,
        "base_sha": bundle.base_sha,
        "head_sha": bundle.head_sha,
        "diff_sha256": bundle.diff_sha256,
        "risk_class": risk,
        "reviewer": reviewer,
        "review_axis": axis,
        "verdict": verdict,
        "findings_resolved": verdict == "PASS",
    }


class GarnFontOpaqueReviewPolicyTests(unittest.TestCase):
    def _metadata(self) -> dict:
        return {
            "schema_version": 1,
            "pr_number": 1995,
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "merge_base_sha": "a" * 40,
            "changed_file_count": 3,
            "changed_files": [GARN_FONT_PATH, *GARN_FONT_PROVENANCE_BLOBS],
            "attention_changed_files": [GARN_FONT_PATH, *GARN_FONT_PROVENANCE_BLOBS],
            "additions": 40,
            "deletions": 0,
            "opaque_files": [GARN_FONT_PATH],
            "font_asset_proof": {
                "path": GARN_FONT_PATH,
                "blob_sha": GARN_FONT_GIT_BLOB,
                "sha256": GARN_FONT_SHA256,
                "size": GARN_FONT_BYTES,
                "magic": "wOF2",
                "provenance_blobs": dict(GARN_FONT_PROVENANCE_BLOBS),
            },
        }

    def _parse(self, metadata: dict) -> DiffStats:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metadata.json"
            path.write_text(json.dumps(metadata), encoding="utf-8")
            return _materialized_metadata(path)[-1]

    def test_exact_upstream_font_and_companion_licenses_are_reviewable(self) -> None:
        stats = self._parse(self._metadata())
        self.assertEqual(stats.verified_font_files, (GARN_FONT_PATH,))
        self.assertEqual(
            _partition_opaque_files(
                stats.opaque_files, verified_font_files=stats.verified_font_files
            ),
            ((GARN_FONT_PATH,), ()),
        )

    def test_exact_pinned_font_removal_with_companions_is_reviewable(self) -> None:
        # The trusted workflow checks the exact source blob in the PR base.
        metadata = self._metadata()
        metadata["font_asset_proof"]["operation"] = "removed"
        metadata["additions"] = 0
        metadata["deletions"] = 129
        stats = self._parse(metadata)
        self.assertEqual(stats.verified_font_files, (GARN_FONT_PATH,))
        self.assertEqual(
            _partition_opaque_files(
                stats.opaque_files, verified_font_files=stats.verified_font_files
            ),
            ((GARN_FONT_PATH,), ()),
        )

    def test_font_removal_with_bad_blob_or_companion_is_blocked(self) -> None:
        for change in ("wrong_blob", "missing_license", "other_operation"):
            with self.subTest(change=change):
                metadata = self._metadata()
                metadata["font_asset_proof"]["operation"] = "removed"
                if change == "wrong_blob":
                    metadata["font_asset_proof"]["blob_sha"] = "0" * 40
                elif change == "missing_license":
                    lic = "apps/web/static/fonts/OFL-Atkinson-Hyperlegible-Next.txt"
                    metadata["changed_files"].remove(lic)
                    metadata["attention_changed_files"].remove(lic)
                    metadata["changed_file_count"] -= 1
                else:
                    metadata["font_asset_proof"]["operation"] = "modified"
                with self.assertRaisesRegex(GovernanceError, "font asset proof"):
                    self._parse(metadata)

    def test_font_with_no_byte_proof_remains_blocking(self) -> None:
        metadata = self._metadata()
        del metadata["font_asset_proof"]
        stats = self._parse(metadata)
        self.assertEqual(stats.verified_font_files, ())
        self.assertEqual(
            _partition_opaque_files(stats.opaque_files), ((), (GARN_FONT_PATH,))
        )

    def test_tampered_font_or_provenance_is_rejected(self) -> None:
        mutations = {
            "wrong_sha256": ("sha256", "0" * 64),
            "wrong_blob": ("blob_sha", "0" * 40),
            "wrong_size": ("size", GARN_FONT_BYTES + 1),
            "wrong_magic": ("magic", "OTTO"),
            "wrong_path": ("path", "apps/web/static/fonts/copy.woff2"),
            "bool_size": ("size", True),
            "wrong_license_sha": (
                "provenance_blobs",
                {
                    **GARN_FONT_PROVENANCE_BLOBS,
                    "apps/web/static/fonts/OFL-Atkinson-Hyperlegible-Next.txt": "0"
                    * 40,
                },
            ),
        }
        for name, (field, value) in mutations.items():
            with self.subTest(name=name):
                metadata = self._metadata()
                metadata["font_asset_proof"][field] = value
                with self.assertRaisesRegex(GovernanceError, "font asset proof"):
                    self._parse(metadata)

    def test_missing_license_companion_fails_even_with_correct_font(self) -> None:
        metadata = self._metadata()
        license_path = "apps/web/static/fonts/OFL-Atkinson-Hyperlegible-Next.txt"
        metadata["changed_files"].remove(license_path)
        metadata["attention_changed_files"].remove(license_path)
        metadata["changed_file_count"] -= 1
        with self.assertRaisesRegex(GovernanceError, "font asset proof"):
            self._parse(metadata)

    def test_other_woff2_or_unknown_binary_remain_blocked(self) -> None:
        candidates = (
            "apps/web/static/fonts/other.woff2",
            "apps/web/static/assets/other.woff2",
            "docs/anything.woff2",
            "apps/web/static/fonts/a.wasm",
            "apps/web/static/fonts/a.exe",
        )
        reviewable, blocking = _partition_opaque_files(
            candidates, verified_font_files=(GARN_FONT_PATH,)
        )
        self.assertEqual(reviewable, ())
        self.assertEqual(blocking, candidates)


class AttentionImpactReviewGateTests(unittest.TestCase):
    def _r2_comments(self, bundle: Bundle) -> list[dict]:
        return [
            _comment(
                _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2"),
                comment_id=1,
            ),
            _comment(
                _record(bundle, reviewer="Reviewer B", axis="testing", risk="R2"),
                comment_id=2,
            ),
        ]

    def test_product_logic_requires_attention_marker(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body="",
        )
        self.assertFalse(result["pass"])
        self.assertTrue(result["attention_impact_required"])
        self.assertIsNone(result["attention_impact_decision"])
        self.assertTrue(
            any("Attention impact:" in reason for reason in result["reasons"]),
            result["reasons"],
        )

    def test_contract_marker_satisfies_edit_sensitive_meta_gate(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts", "docs/specs/ui-interaction.md"))
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body="<!-- weltgewebe-attention-impact: contract -->",
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["attention_impact_decision"], "contract")

    def test_rename_out_of_product_logic_still_requires_attention_marker(self) -> None:
        bundle = _bundle(
            paths=("docs/old.ts",),
            attention_paths=("apps/web/src/old.ts", "docs/old.ts"),
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body="",
        )
        self.assertFalse(result["pass"])
        self.assertTrue(result["attention_impact_required"])
        self.assertTrue(
            any("Attention impact:" in reason for reason in result["reasons"]),
            result["reasons"],
        )

    def test_contract_marker_cannot_be_swapped_in_after_none_pass(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        none_body = (
            "<!-- weltgewebe-attention-impact: none -->\n"
            "<!-- weltgewebe-attention-rationale: Pure refactor with no personal domain semantics change. -->"
        )
        initial = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body=none_body,
        )
        self.assertTrue(initial["pass"], initial["reasons"])

        edited = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body="<!-- weltgewebe-attention-impact: contract -->",
        )
        self.assertFalse(edited["pass"])
        self.assertTrue(
            any("canonical product contract" in reason for reason in edited["reasons"]),
            edited["reasons"],
        )

    def test_none_marker_requires_concrete_rationale(self) -> None:
        bundle = _bundle(paths=("contracts/domain/message.schema.json",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body="<!-- weltgewebe-attention-impact: none -->",
        )
        self.assertFalse(result["pass"])
        self.assertTrue(any("rationale" in reason for reason in result["reasons"]))

        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=self._r2_comments(bundle),
            pr_body=(
                "<!-- weltgewebe-attention-impact: none -->\n"
                "<!-- weltgewebe-attention-rationale: Schema-only compatibility refactor; no personal domain semantics change. -->"
            ),
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["attention_impact_decision"], "none")

    def test_non_product_diff_does_not_require_marker(self) -> None:
        bundle = _bundle(paths=("docs/example.md",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R0",
            comments=[],
            pr_body="",
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertFalse(result["attention_impact_required"])


class TrustedProductManifestTests(unittest.TestCase):
    def test_extracts_product_docs_from_trusted_manifest(self) -> None:
        manifest = (
            "zones:\n"
            "  product:\n"
            "    path: docs/specs/\n"
            "    canonical_docs:\n"
            "      - alpha.md\n"
            "      - beta.md\n"
            "  reality:\n"
            "    path: runtime/\n"
        )
        self.assertEqual(
            canonical_product_docs_from_manifest_text(manifest),
            {"docs/specs/alpha.md", "docs/specs/beta.md"},
        )

    def test_manifest_parser_fails_closed_on_duplicate_product_zone(self) -> None:
        manifest = (
            "zones:\n"
            "  product:\n"
            "    path: docs/specs/\n"
            "    canonical_docs:\n"
            "      - alpha.md\n"
            "  product:\n"
            "    path: docs/other/\n"
            "    canonical_docs:\n"
            "      - beta.md\n"
        )
        with self.assertRaises(ValueError):
            canonical_product_docs_from_manifest_text(manifest)


class RiskParsingTests(unittest.TestCase):
    def test_exactly_one_risk_marker_is_required(self) -> None:
        self.assertEqual(parse_risk_class("<!-- weltgewebe-risk: R2 -->"), "R2")
        self.assertIsNone(parse_risk_class("none"))
        self.assertIsNone(
            parse_risk_class("<!-- weltgewebe-risk: R1 --><!-- weltgewebe-risk: R2 -->")
        )
        self.assertIsNone(
            parse_risk_class("<!-- weltgewebe-risk: R2 --><!-- weltgewebe-risk: R2 -->")
        )

    def test_sensitive_paths_raise_minimum_risk(self) -> None:
        self.assertEqual(minimum_risk_for_paths(["docs/example.md"]), "R0")
        self.assertEqual(minimum_risk_for_paths(["apps/web/README.md"]), "R0")
        self.assertEqual(minimum_risk_for_paths(["docs/images/map.png"]), "R1")
        self.assertEqual(minimum_risk_for_paths(["apps/web/static/map.webp"]), "R1")
        self.assertEqual(minimum_risk_for_paths(["apps/web/src/app.ts"]), "R2")
        self.assertEqual(minimum_risk_for_paths([".github/workflows/ci.yml"]), "R3")
        self.assertEqual(
            minimum_risk_for_paths([".github/review-evidence-authorities.json"]),
            "R3",
        )
        self.assertEqual(
            minimum_risk_for_paths(["scripts/quality/review_governance.py"]),
            "R3",
        )
        self.assertEqual(
            minimum_risk_for_paths(["docs/process/merge-quality-gate.md"]),
            "R3",
        )
        self.assertEqual(
            minimum_risk_for_paths([".github/PULL_REQUEST_TEMPLATE.md"]),
            "R3",
        )
        self.assertEqual(minimum_risk_for_paths(["apps/api/src/auth.rs"]), "R3")


class BundleTests(unittest.TestCase):
    def test_numstat_parser_handles_tabs_and_mixed_rename_records(self) -> None:
        raw = b"3\t2\tpath\twith-tab.txt\0-\t-\t\0old.bin\0docs/new.bin\0"
        additions, deletions, binary = _parse_numstat_z(raw)
        self.assertEqual((additions, deletions), (3, 2))
        self.assertEqual(binary, ("docs/new.bin",))

    def test_numstat_parser_rejects_malformed_streams(self) -> None:
        malformed = (
            b"1\t0\tfile.txt",
            b"-\t1\tfile.bin\0",
            b"1\t0\t\0old.txt\0",
        )
        for raw in malformed:
            with self.subTest(raw=raw):
                with self.assertRaises(GovernanceError):
                    _parse_numstat_z(raw)

    def test_bundle_hash_is_deterministic_for_same_commits(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir) / "repo"
            repo.mkdir()
            _git(repo, "init")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.invalid")
            (repo / "README.md").write_text("one\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "base")
            base = _git(repo, "rev-parse", "HEAD")
            (repo / "README.md").write_text("one\ntwo\n", encoding="utf-8")
            _git(repo, "commit", "-am", "change")
            head = _git(repo, "rev-parse", "HEAD")

            first = generate_bundle(
                repo=repo,
                output_dir=Path(temp_dir) / "out-1",
                base_revision=base,
                head_revision=head,
                pr_number=7,
                risk_class="R0",
            )
            second = generate_bundle(
                repo=repo,
                output_dir=Path(temp_dir) / "out-2",
                base_revision=base,
                head_revision=head,
                pr_number=7,
                risk_class="R0",
            )
            self.assertEqual(first.diff_sha256, second.diff_sha256)
            self.assertEqual(first.patch_sha256, second.patch_sha256)
            self.assertEqual(
                first.diff_path.read_bytes(), second.diff_path.read_bytes()
            )
            self.assertEqual(first.stats.changed_files, ("README.md",))

    def test_local_binary_bundle_marks_binary_as_opaque(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.invalid")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "base")
            base = _git(repo, "rev-parse", "HEAD")

            (repo / "image.bin").write_bytes(b"\x00\x01binary-payload\xff")
            _git(repo, "add", "image.bin")
            _git(repo, "commit", "-m", "add binary")
            head = _git(repo, "rev-parse", "HEAD")

            bundle = generate_bundle(
                repo=repo,
                output_dir=Path(temp_dir) / "out",
                base_revision=base,
                head_revision=head,
                pr_number=9,
                risk_class="R2",
            )
            self.assertEqual(bundle.stats.binary_files, ("image.bin",))
            self.assertEqual(bundle.stats.opaque_files, ("image.bin",))
            manifest = json.loads(bundle.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["stats"]["binary_files"], ["image.bin"])
            self.assertEqual(manifest["stats"]["opaque_files"], ["image.bin"])
            self.assertIn(
                "Nicht zuverlässig prüfbare und daher blockierende Dateien",
                bundle.request_path.read_text(encoding="utf-8"),
            )

    def test_local_binary_rename_uses_destination_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.invalid")
            (repo / "old.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00binary")
            _git(repo, "add", "old.png")
            _git(repo, "commit", "-m", "base image")
            base = _git(repo, "rev-parse", "HEAD")
            (repo / "docs").mkdir()
            _git(repo, "mv", "old.png", "docs/new.png")
            _git(repo, "commit", "-m", "rename image")
            head = _git(repo, "rev-parse", "HEAD")

            bundle = generate_bundle(
                repo=repo,
                output_dir=Path(temp_dir) / "out",
                base_revision=base,
                head_revision=head,
                pr_number=10,
                risk_class="R1",
            )
            self.assertEqual(bundle.stats.changed_files, ("docs/new.png",))
            self.assertEqual(
                set(bundle.stats.attention_files), {"old.png", "docs/new.png"}
            )
            self.assertEqual(bundle.stats.binary_files, ("docs/new.png",))

    def test_local_multiple_text_and_binary_renames_are_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.invalid")
            (repo / "old.txt").write_text("unchanged text\n", encoding="utf-8")
            (repo / "old.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00binary")
            _git(repo, "add", "old.txt", "old.png")
            _git(repo, "commit", "-m", "base files")
            base = _git(repo, "rev-parse", "HEAD")

            (repo / "docs").mkdir()
            _git(repo, "mv", "old.txt", "docs/new.txt")
            _git(repo, "mv", "old.png", "docs/new.png")
            _git(repo, "commit", "-m", "rename files")
            head = _git(repo, "rev-parse", "HEAD")

            bundle = generate_bundle(
                repo=repo,
                output_dir=Path(temp_dir) / "out",
                base_revision=base,
                head_revision=head,
                pr_number=11,
                risk_class="R1",
            )
            self.assertEqual(
                bundle.stats.changed_files,
                ("docs/new.png", "docs/new.txt"),
            )
            self.assertEqual(bundle.stats.binary_files, ("docs/new.png",))
            self.assertEqual(
                set(bundle.stats.attention_files),
                {"old.txt", "old.png", "docs/new.txt", "docs/new.png"},
            )
            self.assertEqual(bundle.stats.changed_lines, 0)

    def test_materialized_github_bundle_is_hash_bound_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_file = root / "pr.diff"
            patch_file = root / "pr.patch"
            metadata_file = root / "metadata.json"
            diff_file.write_bytes(
                b"diff --git a/a.txt b/a.txt\n+new\n"
                b"diff --git a/image.png b/image.png\nBinary files differ\n"
            )
            patch_file.write_bytes(b"From abc Mon Sep 17 00:00:00 2001\n+new\n")
            metadata = {
                "schema_version": 1,
                "pr_number": 17,
                "base_sha": "a" * 40,
                "head_sha": "b" * 40,
                "merge_base_sha": "c" * 40,
                "changed_file_count": 2,
                "changed_files": ["a.txt", "image.png"],
                "additions": 1,
                "deletions": 0,
                "opaque_files": ["image.png"],
            }
            metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
            bundle = generate_materialized_bundle(
                output_dir=root / "out",
                metadata_file=metadata_file,
                diff_file=diff_file,
                patch_file=patch_file,
                risk_class="R2",
            )
            self.assertEqual(
                bundle.diff_sha256,
                __import__("hashlib").sha256(diff_file.read_bytes()).hexdigest(),
            )
            self.assertEqual(bundle.stats.opaque_files, ("image.png",))
            manifest = json.loads(bundle.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["source"], "github-pull-api")
            self.assertEqual(manifest["stats"]["opaque_files"], ["image.png"])

            metadata["changed_file_count"] = 1
            metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
            with self.assertRaises(GovernanceError):
                generate_materialized_bundle(
                    output_dir=root / "invalid",
                    metadata_file=metadata_file,
                    diff_file=diff_file,
                    patch_file=patch_file,
                    risk_class="R2",
                )

            metadata["changed_file_count"] = 2
            metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
            diff_file.write_bytes(b"diff --git a/a.txt b/a.txt\n+new\n")
            with self.assertRaisesRegex(GovernanceError, "diff file count"):
                generate_materialized_bundle(
                    output_dir=root / "truncated",
                    metadata_file=metadata_file,
                    diff_file=diff_file,
                    patch_file=patch_file,
                    risk_class="R2",
                )

            metadata["changed_file_count"] = True
            metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
            with self.assertRaisesRegex(GovernanceError, "non-negative integer"):
                generate_materialized_bundle(
                    output_dir=root / "boolean-count",
                    metadata_file=metadata_file,
                    diff_file=diff_file,
                    patch_file=patch_file,
                    risk_class="R2",
                )

    def test_materialized_diff_file_count_uses_lf_boundaries_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_file = root / "pr.diff"
            patch_file = root / "pr.patch"
            metadata_file = root / "metadata.json"
            diff_file.write_bytes(
                b"diff --git a/carrier.txt b/carrier.txt\n"
                b"--- a/carrier.txt\n"
                b"+++ b/carrier.txt\n"
                b"@@ -1 +1 @@\n"
                b"-old\n"
                b"+prefix\rdiff --git a/fake.txt b/fake.txt\n"
            )
            patch_file.write_bytes(diff_file.read_bytes())
            metadata_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pr_number": 20,
                        "base_sha": "a" * 40,
                        "head_sha": "b" * 40,
                        "merge_base_sha": "c" * 40,
                        "changed_file_count": 1,
                        "changed_files": ["carrier.txt"],
                        "additions": 1,
                        "deletions": 1,
                        "opaque_files": [],
                    }
                ),
                encoding="utf-8",
            )

            bundle = generate_materialized_bundle(
                output_dir=root / "out",
                metadata_file=metadata_file,
                diff_file=diff_file,
                patch_file=patch_file,
                risk_class="R2",
            )

            self.assertEqual(bundle.stats.changed_files, ("carrier.txt",))

    def test_review_workflow_keeps_all_nonremoved_patchless_files_opaque_candidates(self) -> None:
        workflow_path = (
            Path(__file__).resolve().parents[3]
            / ".github/workflows/review-evidence.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        match = re.search(
            r"opaque_files:\s*\[(.*?)\n\s*\]",
            workflow,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match)
        block = match.group(1)
        self.assertIn('select(', block)
        self.assertIn('.status != "removed" or', block)
        self.assertIn(
            '.filename == "apps/web/static/fonts/atkinson-hyperlegible-next-latin-wght-normal.woff2"',
            block,
        )
        # The pinned WOFF2 needs its opaque candidate so its original proof
        # is checked even on removal. Every other removed binary stays absent.
        self.assertIn(
            'select((has("patch") | not) or .patch == null)',
            block,
        )
        self.assertNotIn(".additions", block)
        self.assertNotIn(".deletions", block)

    def test_materialized_patchless_text_is_resolved_by_full_diff_hunk(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_file = root / "pr.diff"
            patch_file = root / "pr.patch"
            metadata_file = root / "metadata.json"
            diff_file.write_bytes(
                b"diff --git a/large.py b/large.py\n"
                b"index 1111111..2222222 100644\n"
                b"--- a/large.py\n"
                b"+++ b/large.py\n"
                b"@@ -1 +1,2 @@\n"
                b" old\n"
                b"+new\n"
            )
            patch_file.write_bytes(diff_file.read_bytes())
            metadata_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pr_number": 18,
                        "base_sha": "a" * 40,
                        "head_sha": "b" * 40,
                        "merge_base_sha": "c" * 40,
                        "changed_file_count": 1,
                        "changed_files": ["large.py"],
                        "additions": 5000,
                        "deletions": 20,
                        "opaque_files": ["large.py"],
                    }
                ),
                encoding="utf-8",
            )

            bundle = generate_materialized_bundle(
                output_dir=root / "out",
                metadata_file=metadata_file,
                diff_file=diff_file,
                patch_file=patch_file,
                risk_class="R3",
            )

            self.assertEqual(bundle.stats.opaque_files, ())

    def test_materialized_text_hunk_proof_rejects_binary_markers(self) -> None:
        for binary_marker in (
            b"GIT binary patch\nliteral 0\n",
            b"Binary files a/blob.bin and b/blob.bin differ\n",
        ):
            with self.subTest(binary_marker=binary_marker):
                diff_bytes = (
                    b"diff --git a/blob.bin b/blob.bin\n"
                    + binary_marker
                    + b"@@ -1 +1 @@\n"
                )
                self.assertFalse(
                    _materialized_diff_has_text_hunk(diff_bytes, "blob.bin")
                )

    def test_materialized_text_hunk_proof_rejects_quoted_and_renamed_paths(
        self,
    ) -> None:
        quoted = b'diff --git "a/space name.py" "b/space name.py"\n@@ -1 +1 @@\n'
        renamed = (
            b"diff --git a/old.py b/new.py\n"
            b"similarity index 90%\n"
            b"rename from old.py\n"
            b"rename to new.py\n"
            b"@@ -1 +1 @@\n"
        )
        self.assertFalse(_materialized_diff_has_text_hunk(quoted, "space name.py"))
        self.assertFalse(_materialized_diff_has_text_hunk(renamed, "new.py"))

    def test_materialized_text_hunk_proof_ignores_embedded_fake_headers(self) -> None:
        diff_bytes = (
            b"diff --git a/carrier.txt b/carrier.txt\n"
            b"--- a/carrier.txt\n"
            b"+++ b/carrier.txt\n"
            b"@@ -1 +1,3 @@\n"
            b" safe\n"
            b"+diff --git a/target.py b/target.py\n"
            b"+@@ -1 +1 @@\n"
        )
        self.assertFalse(_materialized_diff_has_text_hunk(diff_bytes, "target.py"))

    def test_materialized_patchless_file_without_text_hunk_stays_opaque(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_file = root / "pr.diff"
            patch_file = root / "pr.patch"
            metadata_file = root / "metadata.json"
            diff_file.write_bytes(
                b"diff --git a/large.py b/large.py\n"
                b"index 1111111..2222222 100644\n"
                b"--- a/large.py\n"
                b"+++ b/large.py\n"
            )
            patch_file.write_bytes(diff_file.read_bytes())
            metadata_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pr_number": 19,
                        "base_sha": "a" * 40,
                        "head_sha": "b" * 40,
                        "merge_base_sha": "c" * 40,
                        "changed_file_count": 1,
                        "changed_files": ["large.py"],
                        "additions": 5000,
                        "deletions": 20,
                        "opaque_files": ["large.py"],
                    }
                ),
                encoding="utf-8",
            )

            bundle = generate_materialized_bundle(
                output_dir=root / "out",
                metadata_file=metadata_file,
                diff_file=diff_file,
                patch_file=patch_file,
                risk_class="R3",
            )

            self.assertEqual(bundle.stats.opaque_files, ("large.py",))

    def test_materialized_paths_reject_controls_and_opaque_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_file = root / "pr.diff"
            patch_file = root / "pr.patch"
            metadata_file = root / "metadata.json"
            diff_file.write_bytes(b"diff --git a/a.txt b/a.txt\n+new\n")
            patch_file.write_bytes(b"From abc Mon Sep 17 00:00:00 2001\n+new\n")
            metadata = {
                "schema_version": 1,
                "pr_number": 17,
                "base_sha": "a" * 40,
                "head_sha": "b" * 40,
                "merge_base_sha": "c" * 40,
                "changed_file_count": 1,
                "changed_files": ["bad\nname.txt"],
                "additions": 1,
                "deletions": 0,
                "opaque_files": [],
            }
            metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
            with self.assertRaisesRegex(GovernanceError, "invalid path"):
                generate_materialized_bundle(
                    output_dir=root / "bad-path",
                    metadata_file=metadata_file,
                    diff_file=diff_file,
                    patch_file=patch_file,
                    risk_class="R2",
                )

            metadata["changed_files"] = ["a.txt"]
            metadata["opaque_files"] = ["a.txt", "a.txt"]
            metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
            with self.assertRaisesRegex(GovernanceError, "opaque_files.*duplicates"):
                generate_materialized_bundle(
                    output_dir=root / "duplicate-opaque",
                    metadata_file=metadata_file,
                    diff_file=diff_file,
                    patch_file=patch_file,
                    risk_class="R2",
                )

    def test_materialized_bundle_enforces_artifact_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_file = root / "pr.diff"
            patch_file = root / "pr.patch"
            metadata_file = root / "metadata.json"
            diff_file.write_bytes(b"diff --git a/a.txt b/a.txt\n" + b"x" * 80)
            patch_file.write_bytes(b"p" * 80)
            metadata_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pr_number": 17,
                        "base_sha": "a" * 40,
                        "head_sha": "b" * 40,
                        "merge_base_sha": "c" * 40,
                        "changed_file_count": 1,
                        "changed_files": ["a.txt"],
                        "additions": 1,
                        "deletions": 0,
                        "opaque_files": [],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("scripts.quality.review_governance.MAX_ARTIFACT_BYTES", 64):
                with self.assertRaisesRegex(GovernanceError, "safety limit"):
                    generate_materialized_bundle(
                        output_dir=root / "out",
                        metadata_file=metadata_file,
                        diff_file=diff_file,
                        patch_file=patch_file,
                        risk_class="R1",
                    )

    def test_local_patch_uses_merge_base_not_moving_base_tip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.invalid")
            (repo / "common.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", "common.txt")
            _git(repo, "commit", "-m", "common base")
            _git(repo, "branch", "feature")

            (repo / "main-only.txt").write_text("main side\n", encoding="utf-8")
            _git(repo, "add", "main-only.txt")
            _git(repo, "commit", "-m", "main side change")
            main_tip = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "feature")
            (repo / "feature.txt").write_text("feature side\n", encoding="utf-8")
            _git(repo, "add", "feature.txt")
            _git(repo, "commit", "-m", "feature side change")
            feature_tip = _git(repo, "rev-parse", "HEAD")

            bundle = generate_bundle(
                repo=repo,
                output_dir=Path(temp_dir) / "out",
                base_revision=main_tip,
                head_revision=feature_tip,
                pr_number=8,
                risk_class="R2",
            )
            patch = bundle.patch_path.read_text(encoding="utf-8")
            self.assertIn("feature side change", patch)
            self.assertNotIn("main side change", patch)


class AuthorityTests(unittest.TestCase):
    def test_authority_file_is_strict_and_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "authorities.json"
            path.write_text(
                json.dumps(
                    {"schema_version": 1, "allowed_attesters": ["Alex-DerMohr"]}
                ),
                encoding="utf-8",
            )
            self.assertEqual(load_allowed_attesters(path), frozenset({"alex-dermohr"}))
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "allowed_attesters": ["alex", "ALEX"],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(GovernanceError):
                load_allowed_attesters(path)


class EvidenceTests(unittest.TestCase):
    def test_r1_accepts_one_exact_authorized_review(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[
                _comment(
                    _record(
                        bundle, reviewer="Reviewer A", axis="correctness", risk="R1"
                    )
                )
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])

    def test_stale_review_is_rejected(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        record = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1")
        record["head_sha"] = "f" * 40
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[_comment(record)])
        self.assertFalse(result["pass"])
        self.assertEqual(result["stale_evidence_count"], 1)

    def test_r2_requires_distinct_reviewer_identities_and_axes(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        comments = [
            _comment(
                _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
            ),
            _comment(_record(bundle, reviewer="Reviewer B", axis="testing", risk="R2")),
        ]
        result = _evaluate(bundle=bundle, risk_class="R2", comments=comments)
        self.assertTrue(result["pass"], result["reasons"])

        duplicate = [
            _comment(
                _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
            ),
            _comment(_record(bundle, reviewer="Reviewer A", axis="testing", risk="R2")),
        ]
        result = _evaluate(bundle=bundle, risk_class="R2", comments=duplicate)
        self.assertFalse(result["pass"])
        self.assertIn("two distinct reviewer identities", " ".join(result["reasons"]))

    def test_r2_accepts_explicit_self_review_fallback_pair(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        primary = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        primary.update(
            {"review_mode": "self-primary", "review_session": "pass-primary"}
        )
        fallback = _record(bundle, reviewer="Reviewer A", axis="testing", risk="R2")
        fallback.update(
            {
                "review_mode": "self-fallback",
                "review_session": "pass-fallback",
                "fallback_reason": (
                    "External review was attempted but unavailable because the "
                    "configured provider quota was exhausted."
                ),
            }
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(fallback, comment_id=2),
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(
            {review["review_mode"] for review in result["accepted_reviews"]},
            {"self-primary", "self-fallback"},
        )

    def test_r2_accepts_regular_self_review_pair_without_provider_attempt(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        primary = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        primary.update(
            {"review_mode": "self-primary", "review_session": "review-correctness"}
        )
        secondary = _record(bundle, reviewer="Reviewer A", axis="testing", risk="R2")
        secondary.update(
            {"review_mode": "self-secondary", "review_session": "review-testing"}
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(secondary, comment_id=2),
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(
            {entry["review_mode"] for entry in result["accepted_reviews"]},
            {"self-primary", "self-secondary"},
        )

    def test_r3_regular_self_review_pair_requires_security_axis(self) -> None:
        bundle = _bundle(paths=(".github/workflows/ci.yml",))
        primary = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R3")
        primary.update(
            {"review_mode": "self-primary", "review_session": "review-contract"}
        )
        secondary = _record(bundle, reviewer="Reviewer A", axis="testing", risk="R3")
        secondary.update(
            {"review_mode": "self-secondary", "review_session": "review-tests"}
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R3",
            comments=[
                _comment(primary, comment_id=1),
                _comment(secondary, comment_id=2),
            ],
        )
        self.assertFalse(result["pass"])
        self.assertIn("R3 requires", " ".join(result["reasons"]))
        secondary["review_axis"] = "security"
        result = _evaluate(
            bundle=bundle,
            risk_class="R3",
            comments=[
                _comment(primary, comment_id=1),
                _comment(secondary, comment_id=2),
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])

    def test_regular_self_review_pair_rejects_same_session_or_extraneous_reason(
        self,
    ) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        primary = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        primary.update({"review_mode": "self-primary", "review_session": "shared"})
        secondary = _record(bundle, reviewer="Reviewer A", axis="testing", risk="R2")
        secondary.update({"review_mode": "self-secondary", "review_session": "shared"})
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(secondary, comment_id=2),
            ],
        )
        self.assertFalse(result["pass"])
        secondary["review_session"] = "new-pass"
        secondary["fallback_reason"] = (
            "Provider failures are not required for regular self review"
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(secondary, comment_id=2),
            ],
        )
        self.assertFalse(result["pass"])
        self.assertGreaterEqual(result["malformed_evidence_count"], 1)

    def test_self_review_fallback_requires_distinct_sessions_and_reason(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        primary = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        primary.update({"review_mode": "self-primary", "review_session": "same-pass"})
        fallback = _record(bundle, reviewer="Reviewer A", axis="testing", risk="R2")
        fallback.update({"review_mode": "self-fallback", "review_session": "same-pass"})
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(fallback, comment_id=2),
            ],
        )
        self.assertFalse(result["pass"])
        self.assertGreaterEqual(result["malformed_evidence_count"], 1)

        fallback["fallback_reason"] = (
            "External reviewer unavailable after a documented provider quota failure."
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(fallback, comment_id=2),
            ],
        )
        self.assertFalse(result["pass"])
        self.assertIn("distinct review sessions", " ".join(result["reasons"]))

        fallback["review_session"] = "fallback-pass"
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[
                _comment(primary, comment_id=1),
                _comment(fallback, comment_id=2),
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])

    def test_self_review_optional_fields_fail_closed(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        external = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        external["review_session"] = 7
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[_comment(external)],
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

        primary = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        primary.update(
            {
                "review_mode": "self-primary",
                "review_session": " pass-primary",
            }
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R2",
            comments=[_comment(primary)],
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

    def test_r3_requires_high_risk_axis(self) -> None:
        bundle = _bundle(paths=(".github/workflows/ci.yml",))
        low_risk_comments = [
            _comment(
                _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R3")
            ),
            _comment(_record(bundle, reviewer="Reviewer B", axis="testing", risk="R3")),
        ]
        result = _evaluate(bundle=bundle, risk_class="R3", comments=low_risk_comments)
        self.assertFalse(result["pass"])
        self.assertIn("R3 requires", " ".join(result["reasons"]))

        high_risk_comments = low_risk_comments + [
            _comment(_record(bundle, reviewer="Reviewer C", axis="security", risk="R3"))
        ]
        result = _evaluate(bundle=bundle, risk_class="R3", comments=high_risk_comments)
        self.assertTrue(result["pass"], result["reasons"])

    def test_report_hash_must_match_substantive_comment_text(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        mismatched = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1"),
            report_sha256="0" * 64,
        )
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[mismatched])
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

        too_short = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1"),
            report_text="zu kurz",
        )
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[too_short])
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

    def test_r2_requires_distinct_review_report_hashes(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        shared_report = (
            "Derselbe ausführliche Bericht wird absichtlich zweimal verwendet. "
            "Er beschreibt Korrektheit, Tests, Regressionen und Fehlerszenarien, "
            "darf aber nicht als zwei unabhängige Prüfberichte gezählt werden."
        )
        comments = [
            _comment(
                _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2"),
                report_text=shared_report,
            ),
            _comment(
                _record(bundle, reviewer="Reviewer B", axis="testing", risk="R2"),
                report_text=shared_report,
            ),
        ]
        result = _evaluate(bundle=bundle, risk_class="R2", comments=comments)
        self.assertFalse(result["pass"])
        self.assertIn("two distinct review reports", " ".join(result["reasons"]))

    def test_safe_raster_asset_is_reviewable_with_r1_approval(self) -> None:
        base = _bundle(paths=("docs/images/map.png",), changed_lines=0)
        bundle = Bundle(
            pr_number=base.pr_number,
            base_sha=base.base_sha,
            head_sha=base.head_sha,
            merge_base_sha=base.merge_base_sha,
            diff_sha256=base.diff_sha256,
            patch_sha256=base.patch_sha256,
            manifest_path=base.manifest_path,
            diff_path=base.diff_path,
            patch_path=base.patch_path,
            request_path=base.request_path,
            stats=DiffStats(
                ("docs/images/map.png",),
                0,
                0,
                (),
                ("docs/images/map.png",),
            ),
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[_review(bundle)],
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["reviewable_opaque_files"], ["docs/images/map.png"])
        self.assertEqual(result["blocking_opaque_files"], [])

    def test_unsafe_opaque_file_still_blocks(self) -> None:
        base = _bundle(paths=("docs/report.pdf",), changed_lines=0)
        bundle = Bundle(
            pr_number=base.pr_number,
            base_sha=base.base_sha,
            head_sha=base.head_sha,
            merge_base_sha=base.merge_base_sha,
            diff_sha256=base.diff_sha256,
            patch_sha256=base.patch_sha256,
            manifest_path=base.manifest_path,
            diff_path=base.diff_path,
            patch_path=base.patch_path,
            request_path=base.request_path,
            stats=DiffStats(("docs/report.pdf",), 0, 0, (), ("docs/report.pdf",)),
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[_review(bundle)],
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["blocking_opaque_files"], ["docs/report.pdf"])
        self.assertIn("opaque files outside", " ".join(result["reasons"]))

    def test_r1_accepts_native_current_head_approval(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[_review(bundle)],
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["accepted_reviews"][0]["kind"], "github-approval")

    def test_r1_deduplicates_native_and_attested_review_by_identity(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        comment = _comment(
            _record(bundle, reviewer="Alex", axis="correctness", risk="R1")
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[comment],
            reviews=[_review(bundle, author="alex")],
        )
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["accepted_review_count"], 1)
        self.assertEqual(
            [review["kind"] for review in result["accepted_reviews"]],
            ["attested-report"],
        )

    def test_native_approval_must_match_current_head_and_does_not_replace_r2_reports(
        self,
    ) -> None:
        r1_bundle = _bundle(paths=("config/example.json",))
        stale = _evaluate(
            bundle=r1_bundle,
            risk_class="R1",
            comments=[],
            reviews=[_review(r1_bundle, commit_id="f" * 40)],
        )
        self.assertFalse(stale["pass"])
        self.assertEqual(stale["stale_native_review_count"], 1)

        r2_bundle = _bundle(paths=("apps/web/src/app.ts",))
        r2 = _evaluate(
            bundle=r2_bundle,
            risk_class="R2",
            comments=[],
            reviews=[_review(r2_bundle)],
        )
        self.assertFalse(r2["pass"])
        self.assertEqual(r2["accepted_review_count"], 0)

    def test_native_approval_requires_trusted_github_association(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[
                _review(
                    bundle,
                    author="outside-reviewer",
                    association="CONTRIBUTOR",
                )
            ],
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["unauthorized_native_review_count"], 1)

    def test_current_head_changes_requested_blocks_r1(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[_review(bundle, state="CHANGES_REQUESTED")],
        )
        self.assertFalse(result["pass"])
        self.assertIn("request changes", " ".join(result["reasons"]))

    def test_latest_native_review_state_wins_and_dismissal_invalidates(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        approved = _review(
            bundle,
            state="APPROVED",
            review_id=1,
            submitted_at="2026-07-14T12:00:00Z",
        )
        changes_requested = _review(
            bundle,
            state="CHANGES_REQUESTED",
            review_id=2,
            submitted_at="2026-07-14T13:00:00Z",
        )
        blocked = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[approved, changes_requested],
        )
        self.assertFalse(blocked["pass"])
        self.assertIn("request changes", " ".join(blocked["reasons"]))

        dismissed = _review(
            bundle,
            state="DISMISSED",
            review_id=3,
            submitted_at="2026-07-14T14:00:00Z",
        )
        invalidated = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[],
            reviews=[approved, dismissed],
        )
        self.assertFalse(invalidated["pass"])
        self.assertEqual(invalidated["accepted_review_count"], 0)

    def test_report_hash_normalizes_crlf_and_bare_cr(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        report = (
            "Ausführlicher Bericht zur Korrektheit.\r\n"
            "Geprüft wurden Regressionen, Fehlerszenarien und Invarianten.\r"
            "Es verbleiben keine Mergeblocker und alle Befunde sind aufgelöst."
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[
                _comment(
                    _record(
                        bundle, reviewer="Reviewer A", axis="correctness", risk="R1"
                    ),
                    report_text=report,
                )
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])

    def test_malformed_and_multiple_evidence_blocks_are_diagnostic(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        malformed = {
            "id": 1,
            "body": "Bericht<!-- weltgewebe-review-evidence {kaputt} -->",
            "author_association": "OWNER",
            "user": {"login": "alex"},
        }
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[malformed])
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

        first = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1")
        )
        first["body"] += first["body"][
            first["body"].index("<!-- weltgewebe-review-evidence") :
        ]
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[first])
        self.assertFalse(result["pass"])
        self.assertGreaterEqual(result["malformed_evidence_count"], 2)

    def test_invalid_base_sha_is_diagnostic_in_both_review_formats(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        valid = _comment(_record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1"))
        for invalid in ([], {}, 17, None, "not-a-sha"):
            for bad in (
                _comment({**_record(bundle, reviewer="Reviewer B", axis="correctness", risk="R1"),
                          "base_sha": invalid}, comment_id=2),
                _forwarded_comment(replace(bundle, base_sha=invalid),
                                   reviewer="Reviewer B", axis="correctness", comment_id=2),
            ):
                with self.subTest(invalid=invalid, body=bad["body"]):
                    result = _evaluate(bundle=bundle, risk_class="R1", comments=[valid, bad])
                    self.assertTrue(result["pass"], result["reasons"])
                    self.assertEqual(result["malformed_evidence_count"], 1)
                    self.assertFalse(_evaluate(bundle=bundle, risk_class="R1", comments=[bad])["pass"])

    def test_evidence_json_may_contain_html_comment_terminator_text(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[
                _comment(
                    _record(
                        bundle,
                        reviewer="Reviewer --> A",
                        axis="correctness",
                        risk="R1",
                    )
                )
            ],
        )
        self.assertTrue(result["pass"], result["reasons"])

    def test_alternate_html_comment_terminator_is_accepted(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        comment = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1")
        )
        comment["body"] = comment["body"].replace("\n-->", "\n--!>")
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[comment],
        )
        self.assertTrue(result["pass"], result["reasons"])

    def test_oversized_evidence_payload_is_reported_separately(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        oversized = _record(
            bundle,
            reviewer="R" * (21 * 1024),
            axis="correctness",
            risk="R1",
        )
        result = _evaluate(
            bundle=bundle,
            risk_class="R1",
            comments=[_comment(oversized)],
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)
        self.assertEqual(result["oversized_evidence_count"], 1)

    def test_unicode_equivalent_reviewer_names_are_not_distinct(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",))
        composed = "Revér A"
        decomposed = "Reve\u0301r A"
        comments = [
            _comment(
                _record(bundle, reviewer=composed, axis="correctness", risk="R2"),
                comment_id=1,
            ),
            _comment(
                _record(bundle, reviewer=decomposed, axis="testing", risk="R2"),
                comment_id=2,
            ),
        ]
        result = _evaluate(bundle=bundle, risk_class="R2", comments=comments)
        self.assertFalse(result["pass"])
        self.assertIn("two distinct reviewer identities", " ".join(result["reasons"]))

    def test_same_timestamp_uses_higher_comment_id_deterministically(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        passed = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1"),
            comment_id=10,
        )
        blocked = _comment(
            _record(
                bundle,
                reviewer="Reviewer A",
                axis="correctness",
                risk="R1",
                verdict="BLOCKED",
            ),
            comment_id=11,
        )
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[blocked, passed])
        self.assertFalse(result["pass"])
        self.assertIn("blocking verdicts", " ".join(result["reasons"]))

    def test_findings_resolved_must_be_true_for_pass(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        record = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1")
        record["findings_resolved"] = False
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[_comment(record)])
        self.assertFalse(result["pass"])
        self.assertEqual(result["accepted_review_count"], 0)

    def test_evidence_schema_and_reviewer_are_strict(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        extra = _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1")
        extra["unexpected"] = "not allowed"
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[_comment(extra)])
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

        boolean_schema = _record(
            bundle, reviewer="Reviewer A", axis="correctness", risk="R1"
        )
        boolean_schema["schema_version"] = True
        result = _evaluate(
            bundle=bundle, risk_class="R1", comments=[_comment(boolean_schema)]
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

        control_name = _record(
            bundle, reviewer="Reviewer\nA", axis="correctness", risk="R1"
        )
        result = _evaluate(
            bundle=bundle, risk_class="R1", comments=[_comment(control_name)]
        )
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

    def test_latest_blocking_verdict_overrides_prior_pass(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        passed = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1")
        )
        blocked = _comment(
            _record(
                bundle,
                reviewer="Reviewer A",
                axis="correctness",
                risk="R1",
                verdict="BLOCKED",
            )
        )
        blocked["updated_at"] = "2026-07-14T13:00:00Z"
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[passed, blocked])
        self.assertFalse(result["pass"])
        self.assertIn("blocking verdicts", " ".join(result["reasons"]))

    def test_r0_fails_closed_for_non_markdown_or_large_change(self) -> None:
        code_bundle = _bundle(paths=("script.py",), changed_lines=2)
        result = _evaluate(bundle=code_bundle, risk_class="R0", comments=[])
        self.assertFalse(result["pass"])

        large_bundle = _bundle(paths=("docs/example.md",), changed_lines=51)
        result = _evaluate(bundle=large_bundle, risk_class="R0", comments=[])
        self.assertFalse(result["pass"])

    def test_unauthorized_comment_does_not_count(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        comment = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1"),
            association="NONE",
        )
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[comment])
        self.assertFalse(result["pass"])
        self.assertEqual(result["unauthorized_evidence_count"], 1)

    def test_unlisted_attester_does_not_count_even_with_owner_role(self) -> None:
        bundle = _bundle(paths=("config/example.json",))
        comment = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R1"),
            association="OWNER",
            author="mallory",
        )
        result = _evaluate(bundle=bundle, risk_class="R1", comments=[comment])
        self.assertFalse(result["pass"])
        self.assertEqual(result["unauthorized_evidence_count"], 1)



class MergeGroupEvidenceTests(unittest.TestCase):
    repository = "heimgewebe/commonthing"
    run_id = 1234
    group = "f" * 40
    prior = "1" * 40

    def setUp(self) -> None:
        self.diff = b"diff --git a/docs/example.md b/docs/example.md\n"
        self.bundle = replace(
            _bundle(), diff_sha256=hashlib.sha256(self.diff).hexdigest()
        )
        self.base = self.bundle.base_sha
        self.head = self.bundle.head_sha
        self.branch = f"gh-readonly-queue/main/pr-42-{self.base}"
        repo = {"full_name": self.repository}
        self.run = {
            "id": self.run_id,
            "event": "merge_group",
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "repository": repo,
            "head_repository": repo,
            "head_sha": self.group,
            "head_branch": self.branch,
        }
        self.pr = {
            "number": 42, "state": "open", "draft": False,
            "base": {"sha": self.base, "ref": "main", "repo": repo},
            "head": {"sha": self.head, "repo": repo},
            "changed_files": 1,
        }
        self.commit = {
            "sha": self.group,
            "parents": [{"sha": self.base}, {"sha": self.head}],
        }
        self.ref = {
            "ref": "refs/heads/" + self.branch,
            "object": {"type": "commit", "sha": self.group},
        }
        self.files = [
            {"filename": "docs/example.md", "status": "modified", "sha": "2" * 40}
        ]
        self.comparison = self._compare(self.base, self.group, self.files)

    @staticmethod
    def _compare(base: str, head: str, files: list[dict]) -> dict:
        return {
            "status": "ahead",
            "base_commit": {"sha": base},
            "merge_base_commit": {"sha": base},
            "total_commits": 1,
            "commits": [{"sha": head}],
            "files": files,
        }

    def _verify(self, **overrides) -> None:
        inputs = {
            "run": self.run, "repository": self.repository,
            "run_id": self.run_id, "expected_group_sha": self.group,
            "bundle": self.bundle, "pr": self.pr, "commit": self.commit,
            "ref": self.ref, "pr_files": self.files,
            "comparison": self.comparison, "group_diff": self.diff,
        }
        inputs.update(overrides)
        _verify_queue_delta(**inputs)

    def test_exact_single_pr_merge_delta(self) -> None:
        self._verify()

    def _advanced_base_fixture(self):
        projected = self.base
        base = "3" * 40
        branch = f"gh-readonly-queue/main/pr-42-{base}"
        run = {**self.run, "head_branch": branch}
        ref = {**self.ref, "ref": "refs/heads/" + branch}
        commit = {**self.commit, "parents": [{"sha": base}, {"sha": self.head}]}
        comparison = self._compare(base, self.group, self.files)
        delta = [{"filename": "other.txt", "status": "modified", "sha": "4" * 40}]
        advance = self._compare(projected, base, delta)
        return base, branch, run, ref, commit, comparison, advance

    def test_advanced_group_base_accepts_only_proven_disjoint_projection(self) -> None:
        base, _, run, ref, commit, comparison, advance = self._advanced_base_fixture()
        inputs = dict(run=run, ref=ref, commit=commit, comparison=comparison)
        self._verify(**inputs, projected_base_comparison=advance)
        for invalid in (
            None,
            {**advance, "status": "diverged"},
            {**advance, "total_commits": 2},
            {**advance, "merge_base_commit": {"sha": self.prior}},
            {**advance, "files": self.files},
            {**advance, "files": [{"filename": "docs", "status": "removed", "sha": "4" * 40}]},
            {**advance, "files": [{**self.files[0], "filename": "other.txt", "status": "renamed", "previous_filename": "docs/example.md"}]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(GovernanceError):
                self._verify(**inputs, projected_base_comparison=invalid)
        with self.assertRaises(GovernanceError):
            self._verify(**inputs, projected_base_comparison=advance,
                         pr={**self.pr, "base": {**self.pr["base"], "sha": base}})

    def test_advanced_group_base_uses_exact_projection_and_blocks_current_negative(self) -> None:
        base, branch, run, ref, commit, comparison, advance = self._advanced_base_fixture()
        projected_pass = _comment(
            _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1"),
            comment_id=2,
        )
        current_negative = _comment(
            _record(replace(self.bundle, base_sha=base), reviewer="reviewer",
                    axis="correctness", risk="R1", verdict="BLOCKED"),
            comment_id=1,
        )
        endpoints = {
            f"actions/runs/{self.run_id}": run,
            "pulls/42": self.pr,
            f"commits/{self.group}": commit,
            f"git/ref/heads/{branch}": ref,
            f"compare/{base}...{self.group}": comparison,
            f"compare/{self.base}...{base}": advance,
        }
        def api(repo, endpoint, *, raw_diff=False):
            self.assertEqual(repo, self.repository)
            return self.diff if raw_diff else endpoints[endpoint]

        with mock.patch("scripts.quality.review_governance._queue_api", side_effect=api):
            proof = _observe_merge_group(
                repository=self.repository, run_id=self.run_id,
                expected_group_sha=self.group, bundle=self.bundle,
                pr_files=self.files, comments=[projected_pass, current_negative],
                allowed_attesters=ALLOWED_ATTESTERS,
            )
        self.assertEqual(proof.base_sha, base)
        self.assertEqual(proof.observed_pr_base_sha, self.base)
        self.assertEqual(proof.reusable_bases, frozenset({self.base}))
        self.assertTrue(self._evaluate_group([projected_pass], proof)["pass"])
        self.assertFalse(self._evaluate_group([projected_pass, current_negative], proof)["pass"])
        self.assertFalse(self._evaluate_group(
            [projected_pass], replace(proof, reusable_bases=frozenset())
        )["pass"])
        with self.assertRaises(GovernanceError):
            self._evaluate_group([projected_pass], replace(proof, observed_pr_base_sha=self.prior))

    def test_advanced_group_base_refuses_projection_drift_after_compare(self) -> None:
        base, branch, run, ref, commit, comparison, advance = self._advanced_base_fixture()
        endpoints = {
            f"actions/runs/{self.run_id}": run,
            f"commits/{self.group}": commit,
            f"git/ref/heads/{branch}": ref,
            f"compare/{base}...{self.group}": comparison,
            f"compare/{self.base}...{base}": advance,
        }
        reads = 0
        def api(repo, endpoint, *, raw_diff=False):
            nonlocal reads
            if raw_diff:
                return self.diff
            if endpoint == "pulls/42":
                reads += 1
                return self.pr if reads == 1 else {**self.pr, "base": {**self.pr["base"], "sha": base}}
            return endpoints[endpoint]

        with mock.patch("scripts.quality.review_governance._queue_api", side_effect=api):
            with self.assertRaisesRegex(GovernanceError, "PR changed during observation"):
                _observe_merge_group(
                    repository=self.repository, run_id=self.run_id,
                    expected_group_sha=self.group, bundle=self.bundle,
                    pr_files=self.files, comments=[], allowed_attesters=ALLOWED_ATTESTERS,
                )

    def test_wrong_run_repository_event_workflow_head_or_state(self) -> None:
        for changes in (
            {"id": 999}, {"event": "pull_request"},
            {"path": ".github/workflows/other.yml"}, {"status": "in_progress"},
            {"conclusion": "failure"}, {"head_sha": "0" * 40},
            {"head_repository": {"full_name": "other/repo"}},
            {"head_branch": "main"}, {"head_branch": self.branch + "/extra"},
            {"head_branch": self.branch.replace("pr-42-", "pr-43-")},
        ):
            with self.subTest(changes=changes), self.assertRaises(GovernanceError):
                self._verify(run={**self.run, **changes})

    def test_wrong_pr_or_multiple_parents_or_obsolete_ref(self) -> None:
        for overrides in (
            {"pr": {**self.pr, "state": "closed"}},
            {"pr": {**self.pr, "draft": True}},
            {"pr": {**self.pr, "base": {**self.pr["base"], "sha": self.prior}}},
            {"pr": {**self.pr, "head": {**self.pr["head"], "sha": self.prior}}},
            {"commit": {**self.commit, "parents": self.commit["parents"] + [{"sha": self.prior}]}},
            {"commit": {**self.commit, "parents": list(reversed(self.commit["parents"]))}},
            {"ref": {**self.ref, "object": {"type": "commit", "sha": self.prior}}},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(GovernanceError):
                self._verify(**overrides)

    def test_initial_queue_contract_rejects_stacked_and_unproved_squash_groups(self) -> None:
        with mock.patch("scripts.quality.review_governance._queue_api", return_value={}):
            for parents in (
                [{"sha": self.prior}, {"sha": self.head}],
                [{"sha": self.base}],
            ):
                with self.subTest(parents=parents), self.assertRaises(GovernanceError):
                    self._verify(commit={**self.commit, "parents": parents})

    def _tree_fixtures(self, *, overlap=False):
        # Actual Git object IDs, including directory order, file modes,
        # symlinks, and an unrelated base change; no live provider effects.
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            _git(repo, "init", "-q")
            _git(repo, "config", "user.email", "queue-test@example.invalid")
            _git(repo, "config", "user.name", "Queue test")
            (repo / "docs").mkdir()
            (repo / "docs/example.md").write_text("before\n")
            (repo / "other").write_text("old\n")
            (repo / "link").symlink_to("other")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "ancestor")
            ancestor = _git(repo, "rev-parse", "HEAD")
            (repo / "docs/example.md").write_text("reviewed\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "PR")
            head = _git(repo, "rev-parse", "HEAD")
            _git(repo, "checkout", "--detach", ancestor)
            (repo / "other").write_text("base only\n")
            if overlap:
                (repo / "docs/example.md").write_text("conflicting base\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "new base")
            base = _git(repo, "rev-parse", "HEAD")
            if overlap:
                _git(repo, "commit", "--allow-empty", "-qm", "unproved group")
            else:
                _git(repo, "cherry-pick", head)
            group = _git(repo, "rev-parse", "HEAD")
            responses = {}
            roots = {}
            for sha in (ancestor, base, head, group):
                root = _git(repo, "rev-parse", sha + "^{tree}")
                roots[sha] = root
                responses[f"git/commits/{sha}"] = {"sha": sha, "tree": {"sha": root}}
                data = subprocess.check_output(
                    ["git", "-C", str(repo), "ls-tree", "-r", "-t", "-z", sha]
                )
                entries = []
                for item in data.split(b"\0"):
                    if not item:
                        continue
                    identity, path = item.split(b"\t", 1)
                    mode, kind, blob = identity.decode("ascii").split()
                    entries.append({"mode": mode, "type": kind, "sha": blob,
                                    "path": path.decode("utf-8")})
                responses[f"git/trees/{root}?recursive=1"] = {
                    "sha": root, "truncated": False, "tree": entries,
                }
            responses[f"compare/{base}...{head}"] = {
                "status": "diverged", "base_commit": {"sha": base},
                "merge_base_commit": {"sha": ancestor},
            }
            return base, head, group, roots, responses

    def test_squash_tree_proof_accepts_actual_disjoint_git_trees(self) -> None:
        base, head, group, roots, responses = self._tree_fixtures()
        bundle = replace(self.bundle, base_sha=base, head_sha=head)
        branch = f"gh-readonly-queue/main/pr-42-{base}"
        run = {**self.run, "head_sha": group, "head_branch": branch}
        pr = {**self.pr, "base": {**self.pr["base"], "sha": base},
              "head": {**self.pr["head"], "sha": head}}
        ref = {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": group}}
        files = [{**self.files[0], "sha": next(
            e["sha"] for e in responses[f"git/trees/{roots[head]}?recursive=1"]["tree"]
            if e["path"] == "docs/example.md"
        )}]
        commit = {"sha": group, "parents": [{"sha": base}],
                  "commit": {"tree": {"sha": roots[group]}}}
        with mock.patch("scripts.quality.review_governance._queue_api",
                        side_effect=lambda repo, endpoint, **kw: responses[endpoint]):
            self._verify(run=run, bundle=bundle, pr=pr, commit=commit, ref=ref,
                         expected_group_sha=group, pr_files=files,
                         comparison=self._compare(base, group, files))
            # The real provider can project the old PR base while its live
            # one-parent group already uses the new base. Require both the
            # complete disjoint advance and the identical combined tree.
            projected = responses[f"compare/{base}...{head}"]["merge_base_commit"]["sha"]
            old_bundle = replace(bundle, base_sha=projected, merge_base_sha=projected)
            old_pr = {**pr, "base": {**pr["base"], "sha": projected}}
            advance = self._compare(projected, base, [{
                "filename": "other", "status": "modified",
                "sha": next(e["sha"] for e in responses[f"git/trees/{roots[base]}?recursive=1"]["tree"]
                            if e["path"] == "other"),
            }])
            self._verify(run=run, bundle=old_bundle, pr=old_pr, commit=commit,
                         ref=ref, expected_group_sha=group, pr_files=files,
                         comparison=self._compare(base, group, files),
                         projected_base_comparison=advance)
            with self.assertRaisesRegex(GovernanceError, "missing projected-base"):
                self._verify(run=run, bundle=old_bundle, pr=old_pr, commit=commit,
                             ref=ref, expected_group_sha=group, pr_files=files,
                             comparison=self._compare(base, group, files))
            # A different valid tree cannot be accepted as the combined tree.
            with self.assertRaisesRegex(GovernanceError, "combined tree differs"):
                self._verify(run=run, bundle=bundle, pr=pr,
                             commit={**commit, "commit": {"tree": {"sha": roots[base]}}},
                             ref=ref, expected_group_sha=group, pr_files=files,
                             comparison=self._compare(base, group, files))

    def test_squash_tree_rejects_real_overlapping_base_delta(self) -> None:
        base, head, group, roots, responses = self._tree_fixtures(overlap=True)
        commit = {"sha": group, "parents": [{"sha": base}],
                  "commit": {"tree": {"sha": roots[group]}}}
        with mock.patch("scripts.quality.review_governance._queue_api",
                        side_effect=lambda repo, endpoint, **kw: responses[endpoint]):
            with self.assertRaisesRegex(GovernanceError, "complete disjoint"):
                _verify_queue_squash_tree(repository=self.repository, base=base,
                                          head=head, group=group, group_commit=commit,
                                          pr_files=self.files)

    def test_squash_tree_rejects_unreviewed_paths_and_unbound_group(self) -> None:
        base, head, group, roots, responses = self._tree_fixtures()
        commit = {"sha": group, "parents": [{"sha": base}],
                  "commit": {"tree": {"sha": roots[group]}}}
        with mock.patch("scripts.quality.review_governance._queue_api",
                        side_effect=lambda repo, endpoint, **kw: responses[endpoint]):
            with self.assertRaisesRegex(GovernanceError, "complete disjoint"):
                _verify_queue_squash_tree(
                    repository=self.repository, base=base, head=head, group=group,
                    group_commit=commit, pr_files=[{**self.files[0], "filename": "other"}],
                )
            with self.assertRaisesRegex(GovernanceError, "group tree identity"):
                _verify_queue_squash_tree(
                    repository=self.repository, base=base, head=head, group=group,
                    group_commit={**commit, "sha": self.prior}, pr_files=self.files,
                )

    def test_recursive_tree_rejects_truncation_missing_or_modified_entries(self) -> None:
        base, _, _, roots, responses = self._tree_fixtures()
        root = roots[base]
        snapshot = responses[f"git/trees/{root}?recursive=1"]
        self.assertIn("link", _queue_tree_snapshot(snapshot, root=root))
        for changed in (
            {**snapshot, "truncated": True},
            {**snapshot, "tree": snapshot["tree"][:-1]},
            {**snapshot, "tree": snapshot["tree"] + snapshot["tree"][:1]},
            {**snapshot, "tree": [
                {**entry, "mode": "100755"} if entry["path"] == "other" else entry
                for entry in snapshot["tree"]
            ]},
            {**snapshot, "tree": [
                entry for entry in snapshot["tree"] if entry["path"] != "docs"
            ]},
        ):
            with self.subTest(changed=changed), self.assertRaises(GovernanceError):
                _queue_tree_snapshot(changed, root=root)

    def test_tree_delta_rejects_prefix_and_exact_conflicts(self) -> None:
        for left, right in (
            ({"docs"}, {"docs/example.md"}),
            ({"docs/example.md"}, {"docs"}),
            ({"docs/example.md"}, {"docs/example.md"}),
        ):
            self.assertTrue(_queue_tree_paths_overlap(left, right))
        self.assertFalse(_queue_tree_paths_overlap({"docs/example.md"}, {"docs/other.md"}))

    def test_changed_group_delta_rejects_even_when_pr_head_unchanged(self) -> None:
        for overrides in (
            {"group_diff": self.diff + b"unexpected"},
            {"comparison": {**self.comparison, "files": [{**self.files[0], "sha": "3" * 40}]}},
            {"comparison": {**self.comparison, "files": self.files * 2}},
            {"comparison": {**self.comparison, "total_commits": 2}},
            {"comparison": {**self.comparison, "commits": [{"sha": self.prior}]}},
            {"comparison": {**self.comparison, "merge_base_commit": {"sha": self.prior}}},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(GovernanceError):
                self._verify(**overrides)

    def test_reuse_only_for_complete_ancestor_compare_without_overlap(self) -> None:
        disjoint = [
            {"filename": "docs/other.md", "status": "modified", "sha": "3" * 40}
        ]
        compare = self._compare(self.prior, self.base, disjoint)
        self.assertEqual(
            _queue_reusable_bases(bundle=self.bundle, prior_comparisons={self.prior: compare}),
            frozenset({self.prior}),
        )
        for invalid in (
            {**compare, "status": "diverged"},
            {**compare, "files": [None]},
            {**compare, "files": [{**disjoint[0], "status": []}]},
            {**compare, "total_commits": 2},
            {**compare, "files": self.files},
            {**compare, "files": [{**disjoint[0], "status": "renamed", "previous_filename": "docs/example.md"}]},
            {**compare, "files": [{"filename": f"docs/{i}.md", "status": "modified", "sha": "3" * 40} for i in range(300)]},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    _queue_reusable_bases(bundle=self.bundle, prior_comparisons={self.prior: invalid}),
                    frozenset(),
                )

    def _proof(self, **changes) -> MergeGroupProof:
        proof = MergeGroupProof(
            run_id=self.run_id, group_sha=self.group, base_sha=self.base,
            pr_number=42, head_sha=self.head, diff_sha256=self.bundle.diff_sha256,
            reusable_bases=frozenset({self.prior}),
        )
        return replace(proof, **changes)

    def _evaluate_group(self, comments: list[dict], proof: MergeGroupProof | None) -> dict:
        return evaluate_evidence(
            bundle=self.bundle, risk_class="R1", comments=comments,
            allowed_attesters=ALLOWED_ATTESTERS, merge_group_proof=proof,
        )

    def test_prior_attestation_reuse_requires_verified_group_proof(self) -> None:
        record = _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1")
        comment = _comment({**record, "base_sha": self.prior})
        self.assertFalse(self._evaluate_group([comment], None)["pass"])
        self.assertFalse(self._evaluate_group([comment], self._proof(reusable_bases=frozenset()))["pass"])
        result = self._evaluate_group([comment], self._proof())
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["accepted_reviews"][0]["reviewed_base_sha"], self.prior)
        self.assertEqual(result["merge_group"]["group_sha"], self.group)
        self.assertEqual(result["binding"]["base_sha"], self.base)
        with self.assertRaises(GovernanceError):
            self._evaluate_group([comment], self._proof(head_sha=self.prior))

    def test_current_blocked_review_cannot_be_overwritten_by_reused_pass(self) -> None:
        record = _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1")
        prior_pass = _comment({**record, "base_sha": self.prior}, comment_id=2)
        current_fail = _comment(
            _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1", verdict="BLOCKED"),
            comment_id=1,
        )
        self.assertFalse(self._evaluate_group([current_fail, prior_pass], self._proof())["pass"])

    def test_current_unresolved_findings_cannot_be_overwritten_by_reused_pass(self) -> None:
        record = _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1")
        current_unresolved = _comment({**record, "findings_resolved": False}, comment_id=1)
        prior_pass = _comment({**record, "base_sha": self.prior}, comment_id=2)
        for comments in ([current_unresolved, prior_pass], [prior_pass, current_unresolved]):
            with self.subTest(order=[comment["id"] for comment in comments]):
                result = self._evaluate_group(comments, self._proof())
                self.assertFalse(result["pass"], result)
                self.assertEqual(result["accepted_review_count"], 0)
        self.assertFalse(self._evaluate_group([current_unresolved], None)["pass"])
        current_resolved = _comment(record, comment_id=3)
        self.assertTrue(self._evaluate_group(
            [current_unresolved, prior_pass, current_resolved], self._proof()
        )["pass"])

    def test_later_negative_on_verified_prior_base_still_blocks(self) -> None:
        current_pass = _comment(
            _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1"),
            comment_id=1,
        )
        prior_fail = _comment({
            **_record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1", verdict="BLOCKED"),
            "base_sha": self.prior,
        }, comment_id=2)
        for comments in ([current_pass, prior_fail], [prior_fail, current_pass]):
            self.assertFalse(self._evaluate_group(comments, self._proof())["pass"])

    def test_newer_current_pass_resolves_older_prior_negative(self) -> None:
        prior_fail = _comment({
            **_record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1", verdict="BLOCKED"),
            "base_sha": self.prior,
        }, comment_id=1)
        current_pass = _comment(
            _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1"),
            comment_id=2,
        )
        self.assertTrue(self._evaluate_group([prior_fail, current_pass], self._proof())["pass"])

    def test_unknown_prior_comparison_disables_all_reuse(self) -> None:
        valid = self._compare(self.prior, self.base, [
            {"filename": "docs/other.md", "status": "modified", "sha": "3" * 40},
        ])
        unknown = self._compare("4" * 40, self.base, [])
        unknown["total_commits"] = 2
        self.assertEqual(_queue_reusable_bases(
            bundle=self.bundle, prior_comparisons={self.prior: valid, "4" * 40: unknown},
        ), frozenset())

    def test_forwarded_prior_review_reuses_only_exact_head_and_diff(self) -> None:
        comment = _forwarded_comment(
            replace(self.bundle, base_sha=self.prior), reviewer="reviewer", axis="correctness",
        )
        self.assertFalse(self._evaluate_group([comment], None)["pass"])
        self.assertTrue(self._evaluate_group([comment], self._proof())["pass"])

    def test_live_ref_drift_after_comparison_is_rejected(self) -> None:
        # All API observations are materialized fixtures, never a production PASS.
        calls = {
            f"actions/runs/{self.run_id}": self.run,
            "pulls/42": self.pr,
            f"commits/{self.group}": self.commit,
            f"compare/{self.base}...{self.group}": self.comparison,
        }
        reads = 0

        def api(repo, endpoint, *, raw_diff=False):
            nonlocal reads
            self.assertEqual(repo, self.repository)
            if raw_diff:
                return self.diff
            if endpoint == f"git/ref/heads/{self.branch}":
                reads += 1
                return self.ref if reads == 1 else {**self.ref, "object": {"type": "commit", "sha": self.prior}}
            return calls[endpoint]

        with mock.patch("scripts.quality.review_governance._queue_api", side_effect=api):
            with self.assertRaisesRegex(GovernanceError, "live queue ref changed"):
                _observe_merge_group(
                    repository=self.repository, run_id=self.run_id,
                    expected_group_sha=self.group, bundle=self.bundle,
                    pr_files=self.files, comments=[], allowed_attesters=ALLOWED_ATTESTERS,
                )


    def test_optional_prior_lookup_failure_preserves_fresh_reviews(self) -> None:
        record = _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1")
        older = _comment({**record, "base_sha": self.prior}, comment_id=1)
        current = _comment(record, comment_id=2)
        calls = {
            f"actions/runs/{self.run_id}": self.run,
            "pulls/42": self.pr,
            f"commits/{self.group}": self.commit,
            f"git/ref/heads/{self.branch}": self.ref,
            f"compare/{self.base}...{self.group}": self.comparison,
        }

        def api(repo, endpoint, *, raw_diff=False):
            self.assertEqual(repo, self.repository)
            if raw_diff:
                return self.diff
            if endpoint == f"compare/{self.prior}...{self.base}":
                raise OSError("historical comparison unavailable")
            return calls[endpoint]

        with mock.patch("scripts.quality.review_governance._queue_api", side_effect=api) as lookup:
            proof = _observe_merge_group(
                repository=self.repository, run_id=self.run_id,
                expected_group_sha=self.group, bundle=self.bundle,
                pr_files=self.files, comments=[older, current], allowed_attesters=ALLOWED_ATTESTERS,
            )
        self.assertEqual(proof.reusable_bases, frozenset())
        self.assertIn(f"compare/{self.prior}...{self.base}", [call.args[1] for call in lookup.call_args_list])
        self.assertTrue(self._evaluate_group([older, current], proof)["pass"])
        self.assertFalse(self._evaluate_group([older], proof)["pass"])
        self.assertEqual(lookup.call_args_list[-1].args[1], "pulls/42")
        self.assertEqual(lookup.call_args_list[-2].args[1], f"git/ref/heads/{self.branch}")

    def test_many_prior_bases_preserve_exact_current_review_without_reuse(self) -> None:
        record = _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1")
        prior_comments = [
            _comment({**record, "base_sha": f"{i:040x}"}, comment_id=i)
            for i in range(1, 10)
        ]
        current = _comment(record, comment_id=10)
        comments = [*prior_comments, current]
        self.assertEqual(_queue_reuse_candidates(self.bundle, comments, ALLOWED_ATTESTERS), set())
        result = self._evaluate_group(comments, self._proof(reusable_bases=frozenset()))
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["accepted_reviews"][0]["reviewed_base_sha"], self.base)
        self.assertFalse(self._evaluate_group(
            prior_comments, self._proof(reusable_bases=frozenset()),
        )["pass"])

    def _resolve(self, event_name="issue_comment", *, refs=None, runs=None):
        endpoints = {
            "git/matching-refs/heads/gh-readonly-queue/main/pr-42-":
                [self.ref] if refs is None else refs,
            f"actions/workflows/ci.yml/runs?event=merge_group&head_sha={self.group}&per_page=20":
                {"total_count": 1, "workflow_runs": [self.run]} if runs is None else runs,
            f"actions/runs/{self.run_id}": self.run,
            f"git/ref/heads/{self.branch}": self.ref,
        }
        event = {
            "repository": {"full_name": self.repository},
            "issue": {"number": 42, "pull_request": {}},
            "pull_request": {"number": 42},
            "workflow_run": {"id": self.run_id, "head_sha": self.group},
        }
        with mock.patch(
            "scripts.quality.review_governance._queue_api",
            side_effect=lambda repo, endpoint, **kwargs: endpoints[endpoint],
        ):
            return resolve_review_targets(
                repository=self.repository, event_name=event_name, event=event,
                dispatch_pr_number="42",
            )

    def test_review_mutations_recheck_live_group_and_original_head(self) -> None:
        for event_name in (
            "issue_comment", "pull_request_review", "pull_request_target", "workflow_dispatch",
        ):
            with self.subTest(event_name=event_name):
                targets = self._resolve(event_name)
                self.assertEqual(targets, [
                    {"key": "pr-42", "pr_number": 42, "group_run_id": "", "group_sha": ""},
                    {"key": f"group-{self.group}", "pr_number": 42,
                     "group_run_id": str(self.run_id), "group_sha": self.group},
                ])
        self.assertEqual(self._resolve("workflow_run"), [targets[1]])

    def test_review_recheck_without_live_or_successful_group_only_targets_head(self) -> None:
        for options in (
            {"refs": []},
            {"runs": {"total_count": 0, "workflow_runs": []}},
            {"runs": {"total_count": 1, "workflow_runs": [{**self.run, "conclusion": "failure"}]}},
            {"runs": {"total_count": 1, "workflow_runs": [{**self.run, "status": "in_progress", "conclusion": None}]}},
        ):
            with self.subTest(options=options):
                self.assertEqual(self._resolve(**options), [
                    {"key": "pr-42", "pr_number": 42, "group_run_id": "", "group_sha": ""},
                ])

    def test_discovery_failure_preserves_pr_and_blocks_known_groups(self) -> None:
        pr = {"key": "pr-42", "pr_number": 42, "group_run_id": "",
              "group_sha": "", "discovery_failed": "true"}
        group = {"key": f"group-{self.group}", "pr_number": 42,
                 "group_run_id": "", "group_sha": self.group, "discovery_failed": "true"}
        foreign = {**self.ref, "ref": self.ref["ref"].replace("pr-42-", "pr-43-")}
        for options, expected in (
            ({"refs": [foreign]}, [pr]),
            ({"refs": [self.ref, self.ref]}, [pr, group]),
            ({"runs": {"total_count": 2, "workflow_runs": [self.run]}}, [pr, group]),
            ({"runs": {"total_count": 1, "workflow_runs": [
                {**self.run, "event": "pull_request"}]}}, [pr, group]),
            ({"runs": {"total_count": 1, "workflow_runs": [
                {**self.run, "head_sha": self.prior}]}}, [pr, group]),
            ({"runs": {"total_count": 1, "workflow_runs": [
                {**self.run, "repository": {"full_name": "other/repo"}}]}}, [pr, group]),
        ):
            with self.subTest(options=options):
                self.assertEqual(self._resolve(**options), expected)

    def test_discovery_api_errors_do_not_erase_status_targets(self) -> None:
        event = {"repository": {"full_name": self.repository},
                 "issue": {"number": 42, "pull_request": {}}}
        pr = {"key": "pr-42", "pr_number": 42, "group_run_id": "",
              "group_sha": "", "discovery_failed": "true"}
        group = {"key": f"group-{self.group}", "pr_number": 42,
                 "group_run_id": "", "group_sha": self.group, "discovery_failed": "true"}
        for error in (subprocess.CalledProcessError(1, ["gh", "api"]),
                      subprocess.TimeoutExpired(["gh", "api"], 45)):
            for observations, expected in (([error], [pr]), ([[self.ref], error], [pr, group])):
                with self.subTest(error=type(error).__name__, observations=len(observations)):
                    with mock.patch(
                        "scripts.quality.review_governance._queue_api", side_effect=observations
                    ):
                        self.assertEqual(resolve_review_targets(
                            repository=self.repository, event_name="issue_comment", event=event,
                        ), expected)

    def test_workflow_run_api_failure_retains_only_authenticated_negative_group(self) -> None:
        event = {"repository": {"full_name": self.repository},
                 "workflow_run": self.run}
        expected = [{
            "key": f"group-{self.group}", "pr_number": 42, "group_run_id": "",
            "group_sha": self.group, "discovery_failed": "true",
        }]
        for error in (subprocess.CalledProcessError(1, ["gh", "api"]),
                      subprocess.TimeoutExpired(["gh", "api"], 45)):
            for observations in ([error], [self.run, error]):
                with self.subTest(error=type(error).__name__, reads=len(observations)):
                    with mock.patch("scripts.quality.review_governance._queue_api",
                                    side_effect=observations):
                        self.assertEqual(resolve_review_targets(
                            repository=self.repository, event_name="workflow_run", event=event,
                        ), expected)
        for override in (
            {"head_sha": []}, {"head_branch": "main"}, {"event": "pull_request"},
            {"head_repository": {"full_name": "foreign/repo"}}, {"path": "other.yml"},
        ):
            with self.subTest(override=override), mock.patch(
                "scripts.quality.review_governance._queue_api",
                side_effect=OSError("unavailable"),
            ):
                with self.assertRaises(GovernanceError):
                    resolve_review_targets(
                        repository=self.repository, event_name="workflow_run",
                        event={**event, "workflow_run": {**self.run, **override}},
                    )

    def test_late_negative_review_recheck_produces_group_failure_receipt(self) -> None:
        targets = self._resolve("issue_comment")
        record = _record(self.bundle, reviewer="reviewer", axis="correctness", risk="R1")
        initial = self._evaluate_group([_comment(record)], self._proof())
        self.assertTrue(initial["pass"])
        negative = _comment(_record(
            self.bundle, reviewer="reviewer", axis="correctness", risk="R1",
            verdict="BLOCKED",
        ), comment_id=2)
        refreshed = self._evaluate_group([_comment(record), negative], self._proof())
        self.assertFalse(refreshed["pass"])
        self.assertEqual(refreshed["merge_group"]["group_sha"], targets[1]["group_sha"])




class WorkflowContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[3]
        self.workflow = (
            self.repo_root / ".github/workflows/review-evidence.yml"
        ).read_text(encoding="utf-8")
        self.workflow_data = yaml.safe_load(self.workflow)
        self.review_job = self.workflow_data["jobs"]["review-evidence"]

    def test_privileged_workflow_executes_only_literal_main_code(self) -> None:
        self.assertIn("pull_request_target:", self.workflow)
        self.assertIn(
            "types: [opened, synchronize, reopened, edited, ready_for_review]",
            self.workflow,
        )
        self.assertIn("attention_changed_files", self.workflow)
        self.assertIn("previous_filename", self.workflow)
        self.assertIn("issue_comment:", self.workflow)
        self.assertIn("pull_request_review:", self.workflow)
        self.assertIn("ref: main", self.workflow)
        self.assertIn("fetch-depth: 1", self.workflow)
        self.assertIn("persist-credentials: false", self.workflow)
        self.assertNotIn("github.event.pull_request.head.sha", self.workflow)
        self.assertNotIn("github.event.pull_request.head.ref", self.workflow)
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository",
            self.workflow,
        )
        self.assertIn(
            "github.event.pull_request.user.login != 'dependabot[bot]'",
            self.workflow,
        )
        self.assertIn("github.event.comment.author_association", self.workflow)
        self.assertIn("types: [created, edited, deleted]", self.workflow)
        self.assertIn(
            "contains(github.event.comment.body, '<!-- weltgewebe-review-evidence')",
            self.workflow,
        )
        self.assertIn(
            "startsWith(github.event.comment.body, '/review-evidence recheck')",
            self.workflow,
        )
        self.assertNotIn("actions/checkout@v", self.workflow)
        self.assertNotIn("git fetch", self.workflow)
        self.assertNotIn("refs/pull/", self.workflow)
        self.assertNotIn("git checkout", self.workflow)
        self.assertIn("Accept: application/vnd.github.diff", self.workflow)
        self.assertIn("Accept: application/vnd.github.patch", self.workflow)
        self.assertIn("pr-before.json", self.workflow)
        self.assertIn("pr-after.json", self.workflow)
        self.assertIn("diff_file_count", self.workflow)
        self.assertIn("max_artifact_bytes", self.workflow)
        self.assertIn("/reviews?per_page=100", self.workflow)
        self.assertIn("--reviews-file", self.workflow)
        self.assertIn("Refresh current-head evidence before publication", self.workflow)
        self.assertNotIn("continue-on-error: true", self.workflow)
        self.assertIn(
            "scripts/quality/review_governance.py evaluate-materialized",
            self.workflow,
        )
        self.assertIn(
            "--authorities-file .github/review-evidence-authorities.json",
            self.workflow,
        )

    def test_queue_review_uses_trusted_workflow_run_and_exact_final_receipt(self) -> None:
        self.assertEqual(self.workflow_data["on"]["workflow_run"], {
            "workflows": ["CI"], "types": ["completed"],
            "branches": ["gh-readonly-queue/main/pr-*"],
        })
        self.assertNotIn("merge_group", self.workflow_data["on"])
        self.assertEqual(self.workflow_data["permissions"]["actions"], "read")
        self.assertIn("github.event.workflow_run.event == 'merge_group'", self.workflow_data["jobs"]["resolve-targets"]["if"])
        self.assertIn("github.event.workflow_run.conclusion == 'success'", self.workflow_data["jobs"]["resolve-targets"]["if"])
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", self.workflow_data["jobs"]["resolve-targets"]["if"])
        resolver = self.workflow_data["jobs"]["resolve-targets"]
        self.assertEqual(resolver["permissions"], {"actions": "read", "contents": "read"})
        self.assertEqual(self.review_job["needs"], "resolve-targets")
        self.assertEqual(self.review_job["strategy"]["matrix"],
                         "${{ fromJSON(needs.resolve-targets.outputs.matrix) }}")
        self.assertIs(self.review_job["strategy"]["fail-fast"], False)
        self.assertIn("resolve-review-targets", self.workflow)
        self.assertIn("TARGET_GROUP_SHA: ${{ matrix.group_sha }}", self.workflow)
        self.assertIn("TARGET_GROUP_RUN_ID: ${{ matrix.group_run_id }}", self.workflow)
        self.assertIn("DISCOVERY_FAILED: ${{ matrix.discovery_failed }}", self.workflow)
        self.assertIn('echo "discovery_failed=${DISCOVERY_FAILED}"', self.workflow)
        self.assertIn('write_internal_failure "active merge group discovery incomplete"', self.workflow)
        self.assertIn("steps.evaluate.outputs.discovery_failed != 'true'", self.workflow)
        publisher = next(step for step in self.review_job["steps"]
                         if step.get("name") == "Publish exact-head gate status")
        self.assertIn("steps.evaluate.outputs.status_sha != ''", publisher["if"])
        self.assertIn('-n "${HEAD_SHA}"', publisher["run"])


        self.assertEqual(self.workflow.count("--merge-group-run-id"), 2)
        self.assertEqual(self.workflow.count("--pr-files-file"), 2)
        self.assertIn('status_sha="${group_sha:-${head_sha}}"', self.workflow)
        self.assertIn('.merge_group.group_sha == $group', self.workflow)
        self.assertIn('.binding.head_sha == $head', self.workflow)
        self.assertIn('REFRESH_OUTCOME: ${{ steps.refresh.outcome }}', self.workflow)
        self.assertIn('"${REFRESH_OUTCOME}" == "success"', self.workflow)
        for step_id in ("refresh", "publish"):
            step = next(step for step in self.review_job["steps"]
                        if (step.get("id") == "refresh" if step_id == "refresh"
                            else step.get("name") == "Publish exact-head gate status"))
            self.assertIn("!cancelled()", step["if"])



    def test_legacy_trusted_main_resolves_only_ordinary_pr_after_empty_group_listing(self) -> None:
        if not shutil.which("jq") or not shutil.which("timeout"):
            self.skipTest("jq and timeout required for actual resolver script")
        resolver = next(step for step in self.workflow_data["jobs"]["resolve-targets"]["steps"]
                        if step.get("id") == "targets")
        cases = (
            ("pull_request_review", "[]", 0, "legacy", True, "false"),
            ("pull_request_review", "[{}]", 0, "legacy", True, "true"),
            ("pull_request_review", "invalid", 0, "legacy", True, "true"),
            ("pull_request_review", "", 1, "legacy", True, "true"),
            ("pull_request_review", "[]", 0, "legacy", False, None),
            ("workflow_run", "[]", 0, "legacy", True, None),
            ("pull_request_review", "[]", 0, "new-failure", True, None),
        )
        for event_name, refs, api_rc, cli, own_repo, expected in cases:
            with self.subTest(event=event_name, refs=refs, rc=api_rc, cli=cli, own_repo=own_repo):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    python = root / "python3"
                    python.write_text(
                        '#!/bin/sh\n'
                        'if [ "$2" = "--help" ]; then\n'
                        '  if [ "$CLI" = "new-failure" ]; then echo resolve-review-targets;\n'
                        '  else echo "bundle-materialized,evaluate-materialized"; fi\n'
                        '  exit 0\n'
                        'fi\nexit 2\n'
                    )
                    python.chmod(0o700)
                    gh = root / "gh"
                    gh.write_text(
                        '#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE"\n'
                        'printf "%s" "$REFS"\nexit "$API_RC"\n'
                    )
                    gh.chmod(0o700)
                    repo = "heimgewebe/commonthing"
                    event = {
                        "repository": {"full_name": repo},
                        "pull_request": {
                            "number": 42,
                            "head": {"repo": {"full_name": repo if own_repo else "foreign/repo"}},
                            "base": {"ref": "main", "repo": {"full_name": repo}},
                        },
                    }
                    event_path = root / "event.json"
                    event_path.write_text(json.dumps(event))
                    output = root / "output"
                    capture = root / "capture"
                    env = {
                        **os.environ,
                        "PATH": str(root) + os.pathsep + os.environ["PATH"],
                        "EVENT_NAME": event_name,
                        "EVENT_PATH": str(event_path),
                        "REPOSITORY": repo,
                        "DISPATCH_PR_NUMBER": "",
                        "GH_API_VERSION": "2022-11-28",
                        "GITHUB_OUTPUT": str(output),
                        "REFS": refs, "API_RC": str(api_rc), "CLI": cli,
                        "CAPTURE": str(capture),
                    }
                    result = subprocess.run(["bash", "-c", resolver["run"]], env=env,
                                            capture_output=True, text=True)
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(output.exists() and output.read_text())
                        self.assertFalse(capture.exists())
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(output.read_text().split("=", 1)[1]), {
                            "include": [{
                                "key": "pr-42", "pr_number": 42,
                                "group_run_id": "", "group_sha": "",
                                "discovery_failed": expected,
                            }],
                        })
                        self.assertIn("repos/heimgewebe/commonthing/git/matching-refs/heads/"
                                      "gh-readonly-queue/main/pr-42-", capture.read_text())

    def test_known_group_discovery_failure_publishes_without_pr_api(self) -> None:
        if not shutil.which("jq"):
            self.skipTest("jq required to exercise the actual publication scripts")
        evaluate = next(step for step in self.review_job["steps"]
                        if step.get("id") == "evaluate")
        publish = next(step for step in self.review_job["steps"]
                       if step.get("name") == "Publish exact-head gate status")
        group = "f" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gh = root / "gh"
            gh.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$CAPTURE\"\n")
            gh.chmod(0o700)
            capture = root / "args"
            env = {
                **os.environ,
                "PATH": str(root) + os.pathsep + os.environ["PATH"],
                "CAPTURE": str(capture),
                "RUNNER_TEMP": str(root),
                "GITHUB_OUTPUT": str(root / "outputs"),
                "REPOSITORY": "heimgewebe/commonthing",
                "PR_NUMBER": "42",
                "TARGET_GROUP_RUN_ID": "",
                "TARGET_GROUP_SHA": group,
                "DISCOVERY_FAILED": "true",
                "GH_API_VERSION": "2022-11-28",
                "REVIEW_EVIDENCE_CONTEXT": "Review evidence gate",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "1234",
            }
            result = subprocess.run(["bash", "-c", evaluate["run"]], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse(capture.exists(), "failure-only group must not need a PR API read")
            outputs = dict(line.split("=", 1) for line in
                           (root / "outputs").read_text().splitlines())
            self.assertEqual(outputs["status_sha"], group)
            self.assertNotIn("head_sha", outputs)
            self.assertEqual(outputs["discovery_failed"], "true")
            env.update(HEAD_SHA="", GROUP_SHA=outputs["group_sha"],
                       STATUS_SHA=outputs["status_sha"], REFRESH_OUTCOME="skipped",
                       OUTPUT_DIR=outputs["output_dir"])
            subprocess.run(["bash", "-c", publish["run"]], env=env,
                           check=True, capture_output=True, text=True)
            args = capture.read_text().splitlines()
            self.assertIn(f"repos/heimgewebe/commonthing/statuses/{group}", args)
            self.assertIn("state=failure", args)

    def test_publisher_targets_only_freshly_verified_exact_commit(self) -> None:
        if not shutil.which("jq"):
            self.skipTest("jq required to exercise the actual publication script")
        step = next(
            step for step in self.review_job["steps"]
            if step.get("name") == "Publish exact-head gate status"
        )
        head = "b" * 40
        group = "f" * 40
        for group_sha, status_sha, receipt, refresh, expected in (
            ("", head, {"pass": True, "binding": {"head_sha": head}}, "success", "success"),
            (group, group, {"pass": True, "binding": {"head_sha": head}, "merge_group": {"group_sha": group}}, "success", "success"),
            (group, group, {"pass": True, "binding": {"head_sha": head}}, "success", "failure"),
            (group, group, {"pass": True, "binding": {"head_sha": head}, "merge_group": {"group_sha": group}}, "failure", "failure"),
            (group, group, {"pass": True, "binding": {"head_sha": head}, "merge_group": {"group_sha": "0" * 40}}, "success", "failure"),
            ("", head, {"pass": False, "binding": {"head_sha": head}}, "success", "failure"),
            (group, group, {"pass": False, "binding": {"head_sha": head},
                            "merge_group": {"group_sha": group}}, "failure", "failure"),
            ("", head, {"pass": False, "reasons": ["active merge group discovery incomplete"]},
             "skipped", "failure"),
            (group, group, {"pass": False, "reasons": ["active merge group discovery incomplete"]},
             "skipped", "failure"),
        ):
            with self.subTest(group=group_sha, refresh=refresh, expected=expected, receipt=receipt):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    (root / "evaluation.json").write_text(json.dumps(receipt))
                    gh = root / "gh"
                    gh.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$CAPTURE\"\n")
                    gh.chmod(0o700)
                    capture = root / "args"
                    env = {
                        **os.environ,
                        "PATH": str(root) + os.pathsep + os.environ["PATH"],
                        "CAPTURE": str(capture),
                        "REPOSITORY": "heimgewebe/commonthing",
                        "HEAD_SHA": head,
                        "STATUS_SHA": status_sha,
                        "GROUP_SHA": group_sha,
                        "REFRESH_OUTCOME": refresh,
                        "OUTPUT_DIR": str(root),
                        "GH_API_VERSION": "2022-11-28",
                        "REVIEW_EVIDENCE_CONTEXT": "Review evidence gate",
                        "GITHUB_SERVER_URL": "https://github.com",
                        "GITHUB_RUN_ID": "1234",
                    }
                    subprocess.run(
                        ["bash", "-c", step["run"]], env=env,
                        check=True, capture_output=True, text=True,
                    )
                    args = capture.read_text().splitlines()
                    self.assertIn(f"repos/heimgewebe/commonthing/statuses/{status_sha}", args)
                    self.assertIn(f"state={expected}", args)
                    self.assertIn("context=Review evidence gate", args)
                    if group_sha:
                        self.assertNotIn(f"repos/heimgewebe/commonthing/statuses/{head}", args)

    def test_all_actions_are_pinned_to_full_commit_sha(self) -> None:
        action_lines = [
            line.strip()
            for line in self.workflow.splitlines()
            if line.strip().startswith("uses:")
        ]
        self.assertGreaterEqual(len(action_lines), 2)
        for line in action_lines:
            match = re.fullmatch(r"uses: [^@\s]+@([0-9a-f]{40})(?:\s+#.*)?", line)
            self.assertIsNotNone(match, line)

    def test_status_context_stays_out_of_grabowski_required_check_catalog(self) -> None:
        required = json.loads(
            (self.repo_root / ".github/grabowski-required-checks.json").read_text(
                encoding="utf-8"
            )
        )
        required_context = self.workflow_data["env"]["REVIEW_EVIDENCE_CONTEXT"]
        self.assertNotIn(required_context, required["required_checks"])
        self.assertEqual(required["required_checks"], ["Required merge gate"])
        self.assertEqual(required_context, "Review evidence gate")
        self.assertEqual(self.review_job["name"], "Review evidence evaluator")
        self.assertNotEqual(self.review_job["name"], required_context)
        self.assertNotIn("concurrency", self.workflow_data)
        concurrency = self.review_job["concurrency"]
        self.assertEqual(
            concurrency["group"],
            "review-evidence-${{ matrix.key }}",
        )
        self.assertIs(concurrency["cancel-in-progress"], True)
        eligibility = self.workflow_data["jobs"]["resolve-targets"]["if"]
        self.assertIn("github.event.action == 'edited'", eligibility)
        self.assertIn("github.event_name != 'pull_request_target'", eligibility)
        self.assertIn("github.event_name != 'pull_request_review'", eligibility)

        evaluate_step = next(
            step
            for step in self.review_job["steps"]
            if step.get("name") == "Resolve PR and evaluate exact review evidence"
        )
        publish_step = next(
            step
            for step in self.review_job["steps"]
            if step.get("name") == "Publish exact-head gate status"
        )
        self.assertIn("statuses/${status_sha}", evaluate_step["run"])
        self.assertIn("-f state=pending", evaluate_step["run"])
        self.assertIn('-f context="${REVIEW_EVIDENCE_CONTEXT}"', evaluate_step["run"])
        self.assertEqual(
            publish_step["env"]["HEAD_SHA"],
            "${{ steps.evaluate.outputs.head_sha }}",
        )
        self.assertIn("statuses/${STATUS_SHA}", publish_step["run"])
        self.assertIn('-f state="${state}"', publish_step["run"])
        self.assertIn("state=success", publish_step["run"])
        self.assertIn("state=failure", publish_step["run"])
        self.assertIn('-f context="${REVIEW_EVIDENCE_CONTEXT}"', publish_step["run"])
        self.assertNotIn("context='Review evidence evaluator'", self.workflow)
        self.assertNotIn('context="Review evidence evaluator"', self.workflow)

    def test_cancellable_review_job_name_is_distinct_from_required_status_context(
        self,
    ) -> None:
        # GitHub requires both a check run and a commit status when both share a
        # configured required-check name. Keep the cancellable evaluator job name
        # distinct from the explicit required commit-status context.
        required_context = self.workflow_data["env"]["REVIEW_EVIDENCE_CONTEXT"]
        self.assertEqual(self.review_job["name"], "Review evidence evaluator")
        self.assertEqual(required_context, "Review evidence gate")
        self.assertNotEqual(self.review_job["name"], required_context)

    def test_pr_template_contains_single_risk_marker(self) -> None:
        template = (self.repo_root / ".github/PULL_REQUEST_TEMPLATE.md").read_text(
            encoding="utf-8"
        )
        self.assertEqual(template.count("<!-- weltgewebe-risk: R? -->"), 1)
        self.assertIn("R3 = auth, privacy, security", template)


class ForwardedExternalReviewTests(unittest.TestCase):
    def test_owner_forwarded_external_reviews_count_for_r2(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        comments = [
            _forwarded_comment(
                bundle, reviewer="External LLM A", axis="correctness", comment_id=11
            ),
            _forwarded_comment(
                bundle, reviewer="External LLM B", axis="testing", comment_id=12
            ),
        ]
        result = _evaluate(bundle=bundle, risk_class="R2", comments=comments)
        self.assertTrue(result["pass"], result["reasons"])
        self.assertEqual(result["accepted_review_count"], 2)
        self.assertEqual(
            {item["kind"] for item in result["accepted_reviews"]},
            {"forwarded-external-review"},
        )

    def test_forwarded_review_is_stale_after_base_or_diff_change(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        comment = _forwarded_comment(
            bundle, reviewer="External LLM A", axis="correctness"
        )
        changed_base = Bundle(**{**bundle.__dict__, "base_sha": "e" * 40})
        changed_diff = Bundle(**{**bundle.__dict__, "diff_sha256": "f" * 64})
        self.assertEqual(
            _evaluate(bundle=changed_base, risk_class="R2", comments=[comment])[
                "stale_evidence_count"
            ],
            1,
        )
        self.assertEqual(
            _evaluate(bundle=changed_diff, risk_class="R2", comments=[comment])[
                "stale_evidence_count"
            ],
            1,
        )

    def test_forwarded_review_rejects_internal_prefixed_payload_keys(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        comment = _forwarded_comment(
            bundle, reviewer="External LLM A", axis="correctness"
        )
        comment["body"] = comment["body"].replace(
            '"findings_resolved": true',
            '"findings_resolved": true, "_forwarded": true',
        )
        result = _evaluate(bundle=bundle, risk_class="R2", comments=[comment])
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

    def test_mixed_native_and_forwarded_blocks_in_one_comment_are_rejected(
        self,
    ) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        native = _comment(
            _record(bundle, reviewer="Reviewer A", axis="correctness", risk="R2")
        )
        forwarded = _forwarded_comment(bundle, reviewer="Reviewer B", axis="testing")
        native["body"] += "\n" + forwarded["body"]
        result = _evaluate(bundle=bundle, risk_class="R2", comments=[native])
        self.assertFalse(result["pass"])
        self.assertGreaterEqual(result["malformed_evidence_count"], 2)

    def test_forwarded_review_rejects_boolean_schema_version(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        comment = _forwarded_comment(
            bundle, reviewer="External LLM A", axis="correctness"
        )
        comment["body"] = comment["body"].replace(
            '"schema_version": 1',
            '"schema_version": true',
        )
        result = _evaluate(bundle=bundle, risk_class="R2", comments=[comment])
        self.assertFalse(result["pass"])
        self.assertEqual(result["malformed_evidence_count"], 1)

    def test_forwarded_blocking_verdict_does_not_count(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        comment = _forwarded_comment(
            bundle, reviewer="External LLM A", axis="correctness"
        )
        comment["body"] = (
            comment["body"]
            .replace(
                '"verdict": "PASS"',
                '"verdict": "BLOCKED"',
            )
            .replace(
                '"findings_resolved": true',
                '"findings_resolved": false',
            )
        )
        result = _evaluate(bundle=bundle, risk_class="R2", comments=[comment])
        self.assertFalse(result["pass"])
        self.assertEqual(result["accepted_review_count"], 0)
        self.assertTrue(
            any("blocking verdicts" in reason for reason in result["reasons"])
        )

    def test_forwarded_review_is_stale_after_head_change(self) -> None:
        bundle = _bundle(paths=("apps/web/src/app.ts",), changed_lines=20)
        comment = _forwarded_comment(
            bundle, reviewer="External LLM A", axis="correctness"
        )
        changed = Bundle(**{**bundle.__dict__, "head_sha": "f" * 40})
        result = _evaluate(bundle=changed, risk_class="R2", comments=[comment])
        self.assertFalse(result["pass"])
        self.assertEqual(result["stale_evidence_count"], 1)


if __name__ == "__main__":
    unittest.main()
