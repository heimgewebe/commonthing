#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import copy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts.docmeta.report_lifecycle_requirements import (
    build_truth_contract,
    extract_truth_contract_markdown,
    source_snapshot_sha256,
    truth_contract_markdown,
    source_revision_metadata,
    validate_truth_contract,
)

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "docs-guard.yml"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def _contract_for_source(root: Path, source: Path) -> dict[str, object]:
    revision, generated_at, fresh = source_revision_metadata(root, [source])
    if not fresh:
        raise AssertionError("test source must be clean and fresh")
    return build_truth_contract(
        status="pass",
        scope="one exact source",
        complete=True,
        fresh=True,
        method="exact",
        checked_items=1,
        total_items=1,
        failures=0,
        source_revision=revision,
        generated_at=generated_at,
        sources=[
            {
                "path": source.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        ],
        limitations=["repository-only"],
        does_not_establish=["runtime_health"],
    )


class TestReportLifecycleSquashProvenance(unittest.TestCase):
    def test_source_change_requires_exact_head_regeneration_after_squash(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "repo"
            root.mkdir()
            _git(root, "init", "-q")
            _git(root, "config", "user.name", "Test")
            _git(root, "config", "user.email", "test@example.invalid")

            source = root / "docs" / "reports" / "source.md"
            source.parent.mkdir(parents=True)
            source.write_text("source v1\n", encoding="utf-8")
            _git(root, "add", "docs/reports/source.md")
            _git(root, "commit", "-q", "-m", "base source")
            _git(root, "branch", "-M", "main")

            _git(root, "switch", "-q", "-c", "feature")
            source.write_text("source v2\n", encoding="utf-8")
            _git(root, "add", "docs/reports/source.md")
            _git(root, "commit", "-q", "-m", "feature source")
            feature_revision = _git(root, "rev-parse", "HEAD")
            feature_contract = _contract_for_source(root, source)
            self.assertEqual(validate_truth_contract(feature_contract, root=root), ())

            _git(root, "switch", "-q", "main")
            _git(root, "merge", "--squash", "feature")
            _git(root, "commit", "-q", "-m", "squash feature")
            squash_revision = _git(root, "rev-parse", "HEAD")
            self.assertNotEqual(feature_revision, squash_revision)
            self.assertNotEqual(
                subprocess.run(
                    ["git", "merge-base", "--is-ancestor", feature_revision, "HEAD"],
                    cwd=root,
                    check=False,
                ).returncode,
                0,
            )

            feature_violations = validate_truth_contract(feature_contract, root=root)
            self.assertIn("source_revision_not_ancestor", feature_violations)

            rebound_contract = _contract_for_source(root, source)
            self.assertEqual(rebound_contract["source_revision"], squash_revision)
            self.assertEqual(validate_truth_contract(rebound_contract, root=root), ())

            shallow = Path(temp_dir) / "shallow"
            subprocess.run(
                ["git", "clone", "-q", "--depth=1", root.resolve().as_uri(), str(shallow)],
                check=True,
            )
            self.assertIn(
                "source_history_unavailable",
                validate_truth_contract(rebound_contract, root=shallow),
            )

    def test_generated_projection_survives_squash_without_feature_objects(self) -> None:
        from scripts.docmeta.generate_report_lifecycle import generate as generate_overview
        from scripts.docmeta.generate_report_lifecycle_inventory import InventoryConfig, generate
        from scripts.docmeta.validate_report_lifecycle import validate_truth_report

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "repo"
            root.mkdir()
            _git(root, "init", "-q")
            _git(root, "config", "user.name", "Test")
            _git(root, "config", "user.email", "test@example.invalid")
            manifest = root / ".wgx" / "generated-artifacts.yml"
            manifest.parent.mkdir()
            manifest.write_text('{ "schema_version": 2, "artifacts": [] }\n')
            source = root / "docs" / "reports" / "source.md"
            source.parent.mkdir(parents=True)
            source.write_text("---\ndoc_type: reference\nstatus: active\n---\nsource v1\n")
            (source.parent / "another.md").write_text("---\ndoc_type: reference\nstatus: active\n---\nanother source\n")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "base source")
            _git(root, "branch", "-M", "main")
            _git(root, "switch", "-q", "-c", "feature")
            source.write_text("---\ndoc_type: reference\nstatus: active\n---\nsource v2\n")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "feature source")
            source_commit = _git(root, "rev-parse", "HEAD")

            def generate_both(repo):
                overview = generate_overview(repo)
                # Registry validation is covered separately against the real repository.
                with patch(
                    "scripts.docmeta.generate_report_lifecycle_inventory.collect_control_surfaces",
                    return_value=[],
                ):
                    inventory = generate(InventoryConfig(
                        repo_root=repo,
                        reports_dir=repo / "docs" / "reports",
                        output_path=repo / "docs" / "_generated" / "report-lifecycle-inventory.md",
                        primary_search_paths=(repo / "docs",),
                        derived_search_paths=(repo / "docs" / "_generated",),
                    ))
                return [overview, inventory]

            generate_both(root)
            files = generate_both(root)
            expected = [file.read_bytes() for file in files]
            _git(root, "add", "docs/_generated")
            _git(root, "commit", "-q", "-m", "generate projections")
            _git(root, "switch", "-q", "main")
            _git(root, "merge", "--squash", "feature")
            _git(root, "commit", "-q", "-m", "squash feature")
            self.assertNotEqual(source_commit, _git(root, "rev-parse", "HEAD"))
            # A fresh main-only checkout cannot use the feature's source commit.
            checkout = Path(temp_dir) / "main-only"
            _git(root, "clone", "-q", "--no-local", "--single-branch", "--branch", "main",
                 root.resolve().as_uri(), str(checkout))
            self.assertNotEqual(subprocess.run(
                ["git", "cat-file", "-e", source_commit + "^{commit}"],
                cwd=checkout, capture_output=True, check=False,
            ).returncode, 0)
            output_paths = [checkout / file.relative_to(root) for file in files]
            for file in output_paths:
                self.assertEqual(validate_truth_report(file, checkout), ())
            self.assertEqual([file.read_bytes() for file in generate_both(checkout)], expected)
            self.assertEqual(_git(checkout, "status", "--porcelain"), "")

            for file in output_paths:
                original = file.read_text()
                contract = extract_truth_contract_markdown(original)
                self.assertEqual(contract["schema_version"], 2)
                self.assertIn(contract["status"], ("pass", "no_material_drift"))
                self.assertTrue(contract["coverage"]["fresh"])
                self.assertNotIn("source_revision", contract)
                self.assertNotIn("generated_at", contract)
                self.assertIn("invalid_schema_version", validate_truth_contract(contract))
                self.assertIn(
                    "projection_cannot_establish_expected_revision",
                    validate_truth_contract(
                        contract, allow_projection=True, expected_revision=source_commit,
                    ),
                )
                with self.assertRaisesRegex(ValueError, "truth_contract_fence_version_mismatch"):
                    extract_truth_contract_markdown(
                        truth_contract_markdown(contract).replace("audit-report-truth.v2", "audit-report-truth.v1")
                    )

                changed = {**contract, "source_snapshot_sha256": "0" * 64}
                file.write_text(truth_contract_markdown(changed))
                self.assertIn("source_snapshot_mismatch", validate_truth_report(file, checkout))

                # Even a consistently rehashed manifest cannot omit a report.
                changed = copy.deepcopy(contract)
                changed["sources"] = [
                    entry for entry in changed["sources"]
                    if entry["path"] != "docs/reports/another.md"
                ]
                changed["source_snapshot_sha256"] = source_snapshot_sha256(changed["sources"])
                file.write_text(truth_contract_markdown(changed))
                self.assertIn("projection_source_set_mismatch", validate_truth_report(file, checkout))
                file.write_text(original)

            # A new report invalidates the previously complete source set.
            added = checkout / "docs" / "reports" / "added.md"
            added.write_text("untracked report")
            for file in output_paths:
                self.assertIn("projection_source_set_mismatch", validate_truth_report(file, checkout))
            added.unlink()

            # Even a forged matching worktree digest cannot establish fresh HEAD bytes.
            changed_source = checkout / source.relative_to(root)
            changed_source.write_text("different bytes")
            for file in output_paths:
                self.assertTrue(validate_truth_report(file, checkout))
                changed = extract_truth_contract_markdown(file.read_text())
                for entry in changed["sources"]:
                    if entry["path"] == source.relative_to(root).as_posix():
                        entry["sha256"] = hashlib.sha256(changed_source.read_bytes()).hexdigest()
                changed["source_snapshot_sha256"] = source_snapshot_sha256(changed["sources"])
                file.write_text(truth_contract_markdown(changed))
                self.assertIn("projection_sources_not_fresh", validate_truth_report(file, checkout))

            # Regeneration itself cannot claim a positive proof on dirty sources.
            for file in generate_both(checkout):
                dirty = extract_truth_contract_markdown(file.read_text())
                self.assertFalse(dirty["coverage"]["fresh"])
                self.assertNotIn(dirty["status"], ("pass", "healthy", "no_material_drift"))

    def test_docs_guard_validates_committed_projections_without_direct_main_push(self) -> None:
        workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        blocking = jobs["blocking-doc-validations"]
        names = [step.get("name", "") for step in blocking["steps"]]
        self.assertIn("Report lifecycle global strict", names)
        self.assertIn("run-ci-validate", names)
        self.assertNotIn("Rebind report lifecycle provenance for main validation", names)
        self.assertNotIn("reconcile-report-lifecycle-provenance", jobs)
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotIn('git push origin "HEAD:refs/heads/main"', WORKFLOW_PATH.read_text())
        self.assertEqual(blocking["steps"][0]["with"]["fetch-depth"], 0)
        self.assertEqual(jobs["generated-diagnostics"]["steps"][0]["with"]["fetch-depth"], 0)


if __name__ == "__main__":
    unittest.main()
