"""Real filesystem and schema negative proofs for the immutable root HOLD gate."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/ops/verify_production_hold_release.py"
SPEC = importlib.util.spec_from_file_location("weltgewebe_production_hold_verifier", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)

COMMIT = "a" * 40
IMAGE = "sha256:" + "b" * 64


class HoldReleaseVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="hold-release-gate-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.parent = self.root / "weltgewebe"
        self.parent.mkdir(mode=0o700)
        self.file = self.parent / "production-hold-release.json"
        self.uid = os.getuid()
        self.data = {
            "schema_version": 1,
            "kind": verifier.KIND,
            "environment": "production",
            "decision": "release",
            "commit": COMMIT,
            "schaubild_image_digest": IMAGE,
            "offhost_age_recovery_sha256": "1" * 64,
            "restic_authority_sha256": "2" * 64,
            "privacy_acceptance_sha256": "3" * 64,
            "alarm_delivery_sha256": "4" * 64,
            "human_acknowledgement_sha256": "5" * 64,
            "approved_at": "2026-10-24T07:00:00+00:00",
            "authorized_by": "operator:release",
        }
        self.write()

    def write(self, *, payload: str | None = None, mode: int = 0o600) -> None:
        self.file.write_text(payload if payload is not None else json.dumps(self.data), encoding="utf-8")
        self.file.chmod(mode)

    def check(self, *, commit: str | None = COMMIT, image: str | None = IMAGE) -> dict[str, object]:
        return verifier.read_authorization(
            self.root, expected_uid=self.uid,
            expected_commit=commit, expected_image=image,
        )

    def reject(self, *, commit: str | None = COMMIT, image: str | None = IMAGE) -> None:
        with self.assertRaises(verifier.HoldReleaseError):
            self.check(commit=commit, image=image)

    def test_exact_release_and_oci_digest_are_verified(self) -> None:
        self.assertEqual(self.check()["commit"], COMMIT)
        self.assertEqual(self.check()["schaubild_image_digest"], IMAGE)
        self.assertEqual(self.check(commit=None, image=None)["kind"], verifier.KIND)

    def test_root_validated_approved_commit_projection_exposes_only_sha(self) -> None:
        approval = self.check(commit=None, image=None)
        buffer = io.StringIO()
        with mock.patch.object(verifier.os, "geteuid", return_value=0):
            with mock.patch.object(verifier, "read_authorization", return_value=approval):
                with redirect_stdout(buffer):
                    result = verifier.main(["--approved-commit"])
        self.assertEqual(result, 0)
        self.assertEqual(buffer.getvalue(), COMMIT + "\n")
        self.assertNotIn(IMAGE, buffer.getvalue())
        self.assertNotIn("restic", buffer.getvalue())

    def test_genuine_recovery_only_release_needs_no_formal_ack_hashes(self) -> None:
        for key in verifier.OPTIONAL_RECEIPTS:
            del self.data[key]
        self.write()
        self.assertEqual(self.check()["commit"], COMMIT)
        self.assertEqual(self.check()["restic_authority_sha256"], "2" * 64)

    def test_both_recovery_receipts_remain_mandatory(self) -> None:
        for key in verifier.REQUIRED_RECEIPTS:
            with self.subTest(key=key):
                original = self.data.pop(key)
                self.write()
                self.reject()
                self.data[key] = original

    def test_hold_missing_wrong_commit_or_wrong_oci_deny(self) -> None:
        self.reject(commit="b" * 40)
        self.reject(image="sha256:" + "a" * 64)
        self.file.unlink()
        self.reject()

    def test_invalid_receipts_and_no_production_decision_deny(self) -> None:
        for key, value in (
            ("decision", "hold"),
            ("privacy_acceptance_sha256", ""),
            ("alarm_delivery_sha256", "false"),
            ("human_acknowledgement_sha256", None),
            ("schema_version", True),
            ("authorized_by", ""),
            ("approved_at", "2026-10-24"),
            ("commit", "a" * 39),
            ("schaubild_image_digest", "latest"),
        ):
            with self.subTest(key=key):
                original = self.data[key]
                self.data[key] = value
                self.write()
                self.reject()
                self.data[key] = original

    def test_extra_missing_and_duplicate_fields_deny(self) -> None:
        self.data["untrusted_gate"] = "PASS"
        self.write()
        self.reject()
        del self.data["untrusted_gate"]
        del self.data["offhost_age_recovery_sha256"]
        self.write()
        self.reject()
        self.data["offhost_age_recovery_sha256"] = "1" * 64
        raw = json.dumps(self.data)
        self.write(payload=raw[:-1] + ', "commit": "' + COMMIT + '"}')
        self.reject()

    def test_symlink_hardlink_mode_and_unsafe_parent_deny(self) -> None:
        target = self.root / "original"
        target.write_text(json.dumps(self.data), encoding="utf-8")
        target.chmod(0o600)
        self.file.unlink()
        self.file.symlink_to(target)
        self.reject()
        self.file.unlink()
        os.link(target, self.file)
        self.reject()
        self.file.unlink()
        self.write(mode=0o644)
        self.reject()
        self.write()
        self.parent.chmod(0o777)
        self.reject()

    def test_payload_size_and_partial_json_deny(self) -> None:
        self.write(payload=" " * 4097)
        self.reject()
        self.write(payload='{"schema_version":1')
        self.reject()

    def test_cli_has_no_caller_selected_path_or_uid(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn('parser.add_argument("--root"', source)
        self.assertNotIn('parser.add_argument("--path"', source)
        self.assertNotIn('parser.add_argument("--uid"', source)
        self.assertIn('if os.geteuid() != 0:', source)


    def test_exact_commit_lock_digest_rejects_mismatched_root_grant(self) -> None:
        import subprocess

        repo = self.root / "producer"
        repo.mkdir()
        lock = repo / "infra" / "schauwerk-editor"
        lock.mkdir(parents=True)
        data = {
            "schema_version": "weltgewebe-schauwerk-runtime-lock.v1",
            "source_repository": "heimgewebe/schauwerk",
            "source_commit": "c" * 40,
            "image_repository": "ghcr.io/heimgewebe/schauwerk-schaubild",
            "image_digest": IMAGE,
            "public_base_path": "/schaubild",
        }
        (lock / "release-lock.json").write_text(json.dumps(data), encoding="utf-8")
        for command in (
            ["git", "init", "-q", str(repo)],
            ["git", "-C", str(repo), "add", "infra/schauwerk-editor/release-lock.json"],
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.invalid", "commit", "-qm", "lock"],
        ):
            subprocess.run(command, check=True, capture_output=True, text=True)
        commit = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
        ).strip()
        self.data["commit"] = commit
        self.write()
        self.assertEqual(
            verifier.read_locked_image_digest(repo, commit, expected_uid=self.uid),
            IMAGE,
        )
        alternate = repo / ".git" / "objects" / "info" / "alternates"
        alternate.write_text(str(self.root / "untrusted-objects") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(verifier.HoldReleaseError, "alternate"):
            verifier.read_locked_image_digest(repo, commit, expected_uid=self.uid)
        alternate.unlink()
        self.assertEqual(self.check(commit=commit, image=IMAGE)["commit"], commit)
        self.data["schaubild_image_digest"] = "sha256:" + "d" * 64
        self.write()
        # The caller must bind the same immutable source digest before effects.
        self.reject(commit=commit, image=verifier.read_locked_image_digest(
            repo, commit, expected_uid=self.uid
        ))
        data["image_digest"] = "latest"
        (lock / "release-lock.json").write_text(json.dumps(data), encoding="utf-8")
        # An unchanged immutable source SHA must still resolve to the old blob.
        self.assertEqual(
            verifier.read_locked_image_digest(repo, commit, expected_uid=self.uid),
            IMAGE,
        )
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.read_locked_image_digest(repo, "e" * 40, expected_uid=self.uid)



    def effective(self, commit: str, image: str = IMAGE) -> dict[str, object]:
        return verifier.read_effective_authorization(
            self.root, expected_uid=self.uid, expected_commit=commit, expected_image=image,
        )

    def fixture_repo(self) -> tuple[Path, str]:
        repo = self.root / "routine-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        lock = repo / "infra/schauwerk-editor/release-lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({
            "schema_version": "weltgewebe-schauwerk-runtime-lock.v1",
            "source_repository": "heimgewebe/schauwerk",
            "source_commit": "c" * 40,
            "image_repository": "ghcr.io/heimgewebe/schauwerk-schaubild",
            "image_digest": IMAGE,
            "public_base_path": "/schaubild",
        }))
        base = self.commit(repo)
        self.data["commit"] = base
        self.data["routine_web_releases"] = True
        self.write()
        return repo, base

    def commit(self, repo: Path) -> str:
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture",
        ], check=True)
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    def change(self, repo: Path, path: str, content: str = "test") -> str:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return self.commit(repo)

    @staticmethod
    def routine_recovery_fixture() -> dict:
        return {
            "bundle_sha256": "a" * 64,
            "local_recovery": {
                "backup_manifest_sha256": "b" * 64,
                "restore_proof_sha256": "c" * 64,
            },
        }

    @staticmethod
    def routine_ci_fixture() -> dict:
        return {"ci_run_id": 123, "ci_run_attempt": 2, "required_gate_job_id": 456}

    def admit(self, repo: Path, target: str) -> dict[str, object]:
        with mock.patch.object(verifier, "verify_standing_recovery",
                               return_value=self.routine_recovery_fixture()) as recovery:
            with mock.patch.object(verifier, "verify_required_main_ci",
                                   return_value=self.routine_ci_fixture()) as ci:
                receipt = verifier.admit_routine_release(
                    repo, target, root=self.root, expected_uid=self.uid,
                )
        recovery.assert_called_once_with(root=self.root, expected_uid=self.uid)
        ci.assert_called_once_with(target)
        return receipt


    def test_standing_source_projects_normal_backend_and_renderer_change(self) -> None:
        repo, base = self.fixture_repo()
        self.change(repo, "apps/api/src/domain_db.rs")
        self.change(repo, "apps/api/tests/domain.rs")
        self.change(repo, "apps/web/src/routes/commons/+page.svelte")
        self.change(repo, "Cargo.lock")
        lock = repo / verifier.LOCK_SOURCE_PATH
        record = json.loads(lock.read_text())
        record["image_digest"] = "sha256:" + "d" * 64
        lock.write_text(json.dumps(record))
        target = self.commit(repo)
        projection = verifier.inspect_standing_release_source(
            repo, base, target, expected_uid=self.uid,
        )
        self.assertEqual(projection["exceptional_boundaries"], [])
        self.assertEqual(projection["base_commit"], base)
        self.assertEqual(projection["target_commit"], target)
        self.assertEqual(projection["target_schaubild_image_digest"], record["image_digest"])
        self.assertTrue(projection["application_compatibility_proof_required"])
        self.assertFalse(projection["release_authorized"])

    def test_standing_source_distinguishes_migration_authority_and_ci(self) -> None:
        repo, base = self.fixture_repo()
        self.change(repo, "apps/api/migrations/0001.up.sql", "DROP TABLE fixture;")
        self.change(repo, "scripts/ops/verify_production_hold_release.py")
        self.change(repo, "scripts/ci/check_required.py")
        self.change(repo, ".github/workflows/ci.yml")
        self.change(repo, "infra/compose.yml")
        target = self.change(repo, "apps/api/src/regular.rs")
        projection = verifier.inspect_standing_release_source(
            repo, base, target, expected_uid=self.uid,
        )
        self.assertEqual(set(projection["exceptional_boundaries"]), {
            "database-migration", "production-authority", "ci-authority",
            "runtime-infrastructure",
        })
        self.assertFalse(projection["release_authorized"])

    def test_standing_source_flags_unclassified_and_build_authority_paths(self) -> None:
        repo, base = self.fixture_repo()
        self.change(repo, "Makefile")
        self.change(repo, "scripts/backup-producer.py")
        self.change(repo, "apps/web/Dockerfile")
        self.change(repo, "apps/api/build.rs")
        self.change(repo, "apps/web/package.json")
        self.change(repo, "apps/api/src/domain.rs")
        target = self.change(repo, "docs/release.md")
        projection = verifier.inspect_standing_release_source(
            repo, base, target, expected_uid=self.uid,
        )
        self.assertEqual(projection["boundary_paths"], {
            "runtime-infrastructure": ["apps/api/build.rs", "apps/web/Dockerfile"],
            "unclassified-source": ["Makefile", "scripts/backup-producer.py"],
        })
        self.assertFalse(projection["release_authorized"])

    def test_standing_source_does_not_confuse_admitted_with_healthy_baseline(self) -> None:
        repo, base = self.fixture_repo()
        admitted = self.change(repo, "apps/api/src/domain.rs")
        target = self.change(repo, "apps/api/src/other.rs")
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.inspect_standing_release_source(repo, target, admitted,
                                                      expected_uid=self.uid)
        self.assertFalse(verifier.inspect_standing_release_source(
            repo, base, target, expected_uid=self.uid,
        )["release_authorized"])

    def test_standing_source_exposes_non_regular_file_changes(self) -> None:
        repo, base = self.fixture_repo()
        self.change(repo, "apps/api/src/new.rs")
        file = repo / "apps/api/src/new.rs"
        file.unlink()
        file.symlink_to("/tmp/fixture")
        target = self.commit(repo)
        projection = verifier.inspect_standing_release_source(
            repo, base, target, expected_uid=self.uid,
        )
        self.assertIn("nonordinary-file-mode", projection["exceptional_boundaries"])
        self.assertFalse(projection["release_authorized"])


    def test_standing_grant_is_opt_in_and_exact_receipt_bound(self) -> None:
        repo, base = self.fixture_repo()
        target = self.change(repo, "apps/web/src/routes/commons/+page.svelte")
        raw = self.file.read_bytes()
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(target)
        receipt = self.admit(repo, target)
        self.assertEqual(self.file.read_bytes(), raw, "operator decision must never be overwritten")
        self.assertEqual(receipt["ci_run_id"], 123)
        self.assertEqual(receipt["schema_version"], 2)
        self.assertEqual(receipt["ci_run_attempt"], 2)
        self.assertEqual(receipt["required_gate_job_id"], 456)
        self.assertEqual(receipt["recovery_bundle_sha256"], "a" * 64)
        self.assertEqual(receipt["local_backup_manifest_sha256"], "b" * 64)
        self.assertEqual(receipt["local_restore_proof_sha256"], "c" * 64)
        self.assertEqual(self.effective(target)["commit"], target)
        self.assertEqual(self.effective(base)["commit"], base)
        self.assertEqual((self.parent / verifier.ROUTINE_FILE).stat().st_mode & 0o777, 0o600)
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective("f" * 40)
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(target, "sha256:" + "d" * 64)
        self.data["routine_web_releases"] = False
        self.write()
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(target)
        self.data["routine_web_releases"] = True
        self.data["authorized_by"] = "operator:new-decision"
        self.write()
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(target)
        self.file.unlink()
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(target)

    def test_routine_backend_opt_in_requires_exact_proof_and_live_delta(self) -> None:
        repo, base = self.fixture_repo()
        path = "apps/api/src/routes/meta.rs"
        target = self.change(repo, path, "// candidate")
        with self.assertRaises(verifier.HoldReleaseError):
            self.admit(repo, target)
        self.data["routine_backend_releases"] = True
        self.write()
        self.admit(repo, target)
        self.assertTrue(verifier.routine_backend_guard_active(
            target, root=self.root, expected_uid=self.uid))
        def verify(commit, baseline):
            return verifier.verify_routine_backend_transition(
                repo, commit, baseline, root=self.root, expected_uid=self.uid)
        self.assertEqual(verify(base, None), "", "exact exception remains distinct")
        old, new = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        proof = {"target_commit": target, "base_image": old, "target_image": new,
                 "scope": "synthetic_circle_session_migration_compatibility"}
        baseline = {"commit": base, "archive": "web-old.tar.gz", "web_artifact_sha256": "a" * 64,
                    "runtime": {name: {"image": old} for name in ("api", "search-worker")},
                    "backend_compatibility": proof}
        for invalid in (
            None, {}, {**baseline, "commit": target},
            {**baseline, "backend_compatibility": None},
            {**baseline, "backend_compatibility": {**proof, "target_commit": base}},
            {**baseline, "backend_compatibility": {**proof, "scope": "unproved"}},
            {**baseline, "backend_compatibility": {**proof, "target_image": old}},
            {**baseline, "runtime": {"api": {"image": old}, "search-worker": {"image": new}}},
        ):
            with self.subTest(baseline=invalid):
                with self.assertRaises(verifier.HoldReleaseError):
                    verify(target, invalid)
        self.assertEqual(verify(target, baseline), new)
        # Later UI-only updates do not repeat backend proof merely because
        # the root grant's cumulative diff still contains a backend change.
        ui = self.change(repo, "apps/web/src/test.ts")
        self.admit(repo, ui)
        prior = {"commit": target, "archive": "web-prior.tar.gz", "web_artifact_sha256": "b" * 64}
        self.assertEqual(verify(ui, prior), "")
        with self.assertRaises(verifier.HoldReleaseError):
            verify(ui, None)
        # A revert to the anchor's backend content still changes the live
        # backend; checking only the cumulative root grant diff misses it.
        (repo / path).unlink()
        reverted = self.commit(repo)
        self.admit(repo, reverted)
        with self.assertRaisesRegex(verifier.HoldReleaseError, "compatibility proof"):
            verify(reverted, {**prior, "commit": ui})
        rollback_proof = {**proof, "target_commit": reverted, "base_image": new,
                          "target_image": old}
        self.assertEqual(verify(reverted, {**prior, "commit": ui,
            "backend_compatibility": rollback_proof,
            "runtime": {name: {"image": new} for name in ("api", "search-worker")}}), old)

    def test_backend_routine_excludes_policy_changes_and_live_reverts(self) -> None:
        repo, _ = self.fixture_repo()
        path = "policies/performance.v1.json"
        previous = self.change(repo, path, "{}")
        # Preserve the pre-existing web-only opt-in semantics.
        self.admit(repo, previous)
        self.data["routine_backend_releases"] = True
        self.write()
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_routine_source(repo, self.data, previous, expected_uid=self.uid)
        # A later revert can make the cumulative grant delta purely web-only,
        # but must not hide an actual policy change from the live baseline.
        (repo / path).unlink()
        self.commit(repo)
        target = self.change(repo, "apps/web/src/test.ts")
        self.admit(repo, target)
        baseline = {"commit": previous, "archive": "web-old.tar.gz",
                    "web_artifact_sha256": "a" * 64}
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_routine_backend_transition(
                repo, target, baseline, root=self.root, expected_uid=self.uid)

    def test_backend_routine_excludes_unproved_worker_auth_and_persistence(self) -> None:
        repo, base = self.fixture_repo()
        self.data["routine_backend_releases"] = True
        self.write()
        for path in ("apps/api/src/search/worker.rs", "apps/api/src/domain_db.rs",
                     "apps/api/src/auth/session.rs", "apps/api/src/outbox.rs",
                     "apps/api/migrations/001.sql", "Cargo.lock", "apps/api/Dockerfile",
                     "scripts/ops/anything.sh", "apps/api/src/routes/auth.rs"):
            with self.subTest(path=path):
                subprocess.run(["git", "-C", str(repo), "reset", "--hard", base],
                               check=True, capture_output=True)
                target = self.change(repo, path)
                with self.assertRaises(verifier.HoldReleaseError):
                    self.admit(repo, target)
        for value in ("true", 1, None):
            self.data["routine_backend_releases"] = value
            self.write()
            with self.assertRaises(verifier.HoldReleaseError):
                verifier.read_authorization(self.root, expected_uid=self.uid)
        self.data["routine_backend_releases"] = True
        self.data["routine_web_releases"] = False
        self.write()
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.read_authorization(self.root, expected_uid=self.uid)

    def test_renderer_routine_requires_explicit_grant_and_exact_producer_evidence(self) -> None:
        repo, base = self.fixture_repo()
        lock = repo / verifier.LOCK_SOURCE_PATH
        record = json.loads(lock.read_text())
        record.update(source_commit="d" * 40, image_digest="sha256:" + "e" * 64)
        lock.write_text(json.dumps(record))
        target = self.commit(repo)
        proof = {
            "consumer_commit": target, "source_commit": record["source_commit"],
            "image_digest": record["image_digest"], "manifest_digest": "sha256:" + "1" * 64,
            "config_digest": "sha256:" + "2" * 64, "platform": "linux/amd64",
            "producer_run_id": 321, "producer_run_attempt": 1,
            "build_smoke_job_id": 654, "publish_job_id": 987,
            "release_authorized": False,
        }
        receipt_file = self.parent / verifier.ROUTINE_FILE
        with mock.patch.object(verifier, "verify_standing_schaubild_release",
                               return_value=proof) as producer:
            with self.assertRaises(verifier.HoldReleaseError):
                self.admit(repo, target)
            producer.assert_not_called()
            self.assertFalse(receipt_file.exists())
            self.data["routine_schaubild_releases"] = True
            self.write()
            grant = self.file.read_bytes()
            for invalid in (
                {**proof, "image_digest": IMAGE},
                {**proof, "consumer_commit": base},
                {**proof, "source_commit": "c" * 40},
                {**proof, "release_authorized": True},
                {**proof, "producer_run_attempt": 0},
            ):
                producer.return_value = invalid
                with self.assertRaises(verifier.HoldReleaseError):
                    self.admit(repo, target)
                self.assertFalse(receipt_file.exists())
            producer.side_effect = verifier.HoldReleaseError("producer failed")
            with self.assertRaises(verifier.HoldReleaseError):
                self.admit(repo, target)
            self.assertFalse(receipt_file.exists())
            producer.side_effect = None
            producer.return_value = proof
            receipt = self.admit(repo, target)
            producer.assert_called_with(repo, target, expected_uid=self.uid)
            self.assertEqual(receipt["schema_version"], 3)
            self.assertEqual(receipt["schaubild_release_evidence"], proof)
            self.assertEqual(self.file.read_bytes(), grant)
            self.assertEqual(self.effective(target, record["image_digest"])["commit"], target)
            with self.assertRaises(verifier.HoldReleaseError):
                self.effective(target, IMAGE)
            self.assertEqual(self.effective(base, IMAGE)["commit"], base)
            second = self.change(repo, "apps/web/src/next.ts")
            producer.return_value = {**proof, "consumer_commit": second}
            self.admit(repo, second)
            self.assertEqual(self.file.read_bytes(), grant)
            self.assertEqual(self.effective(second, record["image_digest"])["commit"], second)
            with self.assertRaises(verifier.HoldReleaseError):
                self.effective(target)
            previous = receipt_file.read_bytes()
            backend = self.change(repo, "apps/api/src/domain.rs")
            with self.assertRaises(verifier.HoldReleaseError):
                self.admit(repo, backend)
            self.assertEqual(receipt_file.read_bytes(), previous)
            self.data["routine_schaubild_releases"] = False
            self.write()
            with self.assertRaises(verifier.HoldReleaseError):
                self.effective(second)
            self.assertEqual(self.effective(base)["commit"], base)

    def test_legacy_receipt_is_not_current_admission_but_preserves_ancestry(self) -> None:
        repo, base = self.fixture_repo()
        first = self.change(repo, "apps/web/src/one.ts")
        second = self.change(repo, "apps/web/src/two.ts")
        receipt = self.admit(repo, first)
        legacy = {key: receipt[key] for key in verifier.LEGACY_ROUTINE_FIELDS}
        legacy.update(schema_version=1, kind=verifier.LEGACY_ROUTINE_KIND)
        path = self.parent / verifier.ROUTINE_FILE
        path.write_text(json.dumps(legacy))
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(first)
        self.assertEqual(self.effective(base)["commit"], base)
        self.admit(repo, first)  # same historical target can be re-admitted
        self.assertEqual(self.effective(first)["commit"], first)
        path.write_text(json.dumps(legacy))
        subprocess.run(["git", "-C", str(repo), "reset", "--hard", base],
                       check=True, capture_output=True)
        sibling = self.change(repo, "apps/web/src/sibling.ts")
        with self.assertRaises(verifier.HoldReleaseError):
            self.admit(repo, sibling)
        self.assertEqual(json.loads(path.read_text()), legacy)
        self.admit(repo, second)
        self.assertEqual(self.effective(second)["commit"], second)

    def test_routine_v2_requires_exact_attempt_and_recovery_digests(self) -> None:
        repo, _ = self.fixture_repo()
        target = self.change(repo, "apps/web/src/next.ts")
        receipt = self.admit(repo, target)
        path = self.parent / verifier.ROUTINE_FILE
        for key, invalid in (
            ("ci_run_attempt", True), ("ci_run_attempt", 0),
            ("required_gate_job_id", "456"),
            ("recovery_bundle_sha256", ""),
            ("local_backup_manifest_sha256", None),
            ("local_restore_proof_sha256", "not-a-digest"),
        ):
            with self.subTest(key=key):
                path.write_text(json.dumps({**receipt, key: invalid}))
                with self.assertRaises(verifier.HoldReleaseError):
                    self.effective(target)
        path.write_text(json.dumps(receipt))
        self.assertEqual(self.effective(target)["commit"], target)

    def test_explicit_hold_and_opt_in_invalid_types_deny_routine(self) -> None:
        repo, _ = self.fixture_repo()
        target = self.change(repo, "apps/web/src/test.ts")
        for value in (False, "true", 1, None):
            with self.subTest(value=value):
                self.data["routine_web_releases"] = value
                self.write()
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.admit_routine_release(repo, target, root=self.root, expected_uid=self.uid)
        self.data["routine_web_releases"] = True
        self.data["decision"] = "hold"
        self.write()
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.admit_routine_release(repo, target, root=self.root, expected_uid=self.uid)
        self.assertFalse((self.parent / verifier.ROUTINE_FILE).exists())

    def test_backend_build_policy_oci_and_symlink_changes_require_exact_grant(self) -> None:
        repo, base = self.fixture_repo()
        for path in ("apps/api/src/main.rs", ".github/workflows/ci.yml",
                     "apps/web/package.json", "scripts/ops/anything.sh",
                     "apps/web/src/lib/auth/store.ts", "apps/web/src/hooks.client.ts",
                     "apps/web/src/lib/components/topBarAuthState.ts",
                     "apps/web/src/lib/components/TopBar.svelte",
                     "infra/schauwerk-editor/release-lock.json"):
            with self.subTest(path=path):
                subprocess.run(["git", "-C", str(repo), "reset", "--hard", base],
                               check=True, capture_output=True)
                commit = self.change(repo, path, "changed")
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.verify_routine_source(repo, self.data, commit, expected_uid=self.uid)
        subprocess.run(["git", "-C", str(repo), "reset", "--hard", base], check=True, capture_output=True)
        path = repo / "apps/web/src/linked.ts"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to("/etc/passwd")
        commit = self.commit(repo)
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_routine_source(repo, self.data, commit, expected_uid=self.uid)

    def test_routine_rejects_non_descendant_and_rollback_to_sibling(self) -> None:
        repo, base = self.fixture_repo()
        first = self.change(repo, "apps/web/src/one.ts")
        self.admit(repo, first)
        second = self.change(repo, "apps/web/src/two.ts")
        self.admit(repo, second)
        self.assertEqual(self.effective(second)["commit"], second)
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(first)
        subprocess.run(["git", "-C", str(repo), "reset", "--hard", base], check=True, capture_output=True)
        sibling = self.change(repo, "apps/web/src/sibling.ts")
        with self.assertRaises(verifier.HoldReleaseError):
            self.admit(repo, sibling)
        self.assertEqual(self.effective(second)["commit"], second)

    def test_failed_ci_or_recovery_does_not_publish_receipt(self) -> None:
        repo, _ = self.fixture_repo()
        target = self.change(repo, "apps/web/src/next.ts")
        with mock.patch.object(verifier, "verify_standing_recovery",
                               side_effect=verifier.HoldReleaseError("stale")):
            with mock.patch.object(verifier, "verify_required_main_ci") as ci:
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.admit_routine_release(repo, target, root=self.root, expected_uid=self.uid)
                ci.assert_not_called()
        with mock.patch.object(verifier, "verify_standing_recovery",
                               return_value=self.routine_recovery_fixture()):
            with mock.patch.object(verifier, "verify_required_main_ci",
                                   side_effect=verifier.HoldReleaseError("pending")):
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.admit_routine_release(repo, target, root=self.root, expected_uid=self.uid)
        self.assertFalse((self.parent / verifier.ROUTINE_FILE).exists())

    def test_main_ci_exact_success_and_latest_attempt_only(self) -> None:
        run = {
            "head_sha": COMMIT, "head_branch": "main", "event": "push",
            "path": ".github/workflows/ci.yml",
            "repository": {"full_name": "heimgewebe/commonthing"},
            "head_repository": {"full_name": "heimgewebe/commonthing"},
            "run_number": 1, "run_attempt": 1, "id": 123,
            "status": "completed", "conclusion": "success",
        }
        self.assertEqual(verifier.select_main_ci_run({"workflow_runs": [run]}, COMMIT), 123)
        for changes in (
            {"head_sha": "f" * 40}, {"head_branch": "topic"}, {"event": "pull_request"},
            {"path": ".github/workflows/production-live-contract.yml"},
            {"head_repository": {"full_name": "other/repo"}},
            {"status": "in_progress"}, {"conclusion": "failure"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.select_main_ci_run({"workflow_runs": [{**run, **changes}]}, COMMIT)
        for pending in ({**run, "run_number": 2, "status": "queued"},
                        {**run, "run_attempt": 2, "conclusion": "failure"}):
            with self.assertRaises(verifier.HoldReleaseError):
                verifier.select_main_ci_run({"workflow_runs": [run, pending]}, COMMIT)

    @staticmethod
    def main_ci_run_fixture() -> dict:
        return {
            "head_sha": COMMIT, "head_branch": "main", "event": "push",
            "path": ".github/workflows/ci.yml",
            "repository": {"full_name": "heimgewebe/commonthing"},
            "head_repository": {"full_name": "heimgewebe/commonthing"},
            "run_number": 10, "run_attempt": 2, "id": 123,
            "status": "completed", "conclusion": "success",
        }

    @staticmethod
    def required_gate_fixture() -> dict:
        return {
            "id": 456, "name": "Required merge gate", "head_sha": COMMIT,
            "run_id": 123, "run_attempt": 2, "status": "completed",
            "conclusion": "success",
        }

    def test_required_main_gate_exact_attempt(self) -> None:
        run = self.main_ci_run_fixture()
        job = self.required_gate_fixture()
        runs = {"workflow_runs": [run]}
        jobs = {"total_count": 1, "jobs": [job]}
        with (mock.patch.object(verifier, "fetch_main_ci_runs", return_value=runs) as fetch,
              mock.patch.object(verifier, "fetch_main_ci_jobs", return_value=jobs) as fetch_jobs):
            self.assertEqual(verifier.verify_required_main_ci(COMMIT), {
                "ci_run_id": 123, "ci_run_attempt": 2, "required_gate_job_id": 456,
            })
            self.assertEqual(fetch.call_args_list, [mock.call(COMMIT), mock.call(COMMIT)])
            fetch_jobs.assert_called_once_with(123, 2)


    def test_legacy_main_ci_preserves_single_run_lookup(self) -> None:
        run = self.main_ci_run_fixture()
        with (mock.patch.object(verifier, "fetch_main_ci_runs",
                                return_value={"workflow_runs": [run]}) as fetch,
              mock.patch.object(verifier, "fetch_main_ci_jobs") as jobs):
            self.assertEqual(verifier.verify_main_ci(COMMIT), 123)
            fetch.assert_called_once_with(COMMIT)
            jobs.assert_not_called()

    def test_required_main_gate_rejects_missing_stale_or_skipped_job(self) -> None:
        job = self.required_gate_fixture()
        for field, value in (
            ("head_sha", "f" * 40), ("run_id", 124), ("run_attempt", 1),
            ("status", "queued"), ("conclusion", "skipped"), ("conclusion", "failure"),
            ("id", True), ("name", "Other job"),
        ):
            with self.subTest(field=field, value=value):
                changed = dict(job, **{field: value})
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.select_required_main_ci_job(
                        {"total_count": 1, "jobs": [changed]}, COMMIT, 123, 2,
                    )
        for payload in (
            {"total_count": 0, "jobs": []},
            {"total_count": 2, "jobs": [job]},
            {"total_count": 2, "jobs": [job, job]},
            {"total_count": 101, "jobs": [job]},
            {"total_count": True, "jobs": [job]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.select_required_main_ci_job(payload, COMMIT, 123, 2)

    def test_required_main_gate_rerun_race_denies_admission(self) -> None:
        run = self.main_ci_run_fixture()
        job = self.required_gate_fixture()
        for newer in (
            dict(run, run_attempt=3, status="in_progress", conclusion=None),
            dict(run, run_attempt=3),
            dict(run, run_number=11, id=124, run_attempt=1),
        ):
            with self.subTest(newer=newer):
                with (mock.patch.object(verifier, "fetch_main_ci_runs", side_effect=[
                    {"workflow_runs": [run]}, {"workflow_runs": [run, newer]},
                ]), mock.patch.object(verifier, "fetch_main_ci_jobs",
                                      return_value={"total_count": 1, "jobs": [job]})):
                    with self.assertRaises(verifier.HoldReleaseError):
                        verifier.verify_required_main_ci(COMMIT)

    def test_local_recovery_requires_current_real_file_and_restore_record(self) -> None:
        backup = self.root / "backups"
        backup.mkdir()
        (backup / "proofs").mkdir()
        now = datetime(2026, 11, 24, 20, 0, tzinfo=timezone.utc)
        stem = "weltgewebe-postgres-20261124T000000Z"
        file = backup / (stem + ".sql.gz")
        file.write_bytes(b"backup")
        manifest = backup / (stem + ".sha256.manifest")
        proof = backup / "proofs" / (stem + ".restore-proof")
        def write_records(backup_hours: int = 18, restore_hours: int = 48) -> None:
            manifest.write_text(
                "contract=weltgewebe-postgres-backup-v1\n"
                f"created_at={(now-timedelta(hours=backup_hours)).isoformat()}\n"
                f"file={file.name}\nsha256={hashlib.sha256(file.read_bytes()).hexdigest()}\n"
                f"bytes={file.stat().st_size}\n"
            )
            proof.write_text(
                "contract=weltgewebe-postgres-restore-proof-v1\n"
                f"created_at={(now-timedelta(hours=restore_hours)).isoformat()}\n"
                f"backup_file={file.name}\nbackup_sha256={'1'*64}\nresult=ok\n"
            )
        write_records()
        # The encrypted sibling is not a plaintext backup manifest.
        (backup / (stem + ".age.sha256.manifest")).write_text("encrypted sibling")
        result = verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)
        self.assertEqual(result, {
            "backup_manifest": manifest.name,
            "backup_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "backup_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            "restore_proof": proof.name,
            "restore_proof_sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
            "restored_backup_sha256": "1" * 64,
        })
        for bh, rh in ((27, 48), (18, 193), (-1, 48)):
            write_records(bh, rh)
            with self.assertRaises(verifier.HoldReleaseError):
                verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)
        write_records()
        file.write_bytes(b"broken")  # same length, different checksum
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)
        file.unlink()
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)


    def test_recovery_selection_uses_publication_order_and_restore_time(self) -> None:
        backup = self.root / "backups"
        backup.mkdir()
        proofs = backup / "proofs"
        proofs.mkdir()
        now = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)

        def publish(label: str, hours: int, sequence: int | None) -> None:
            stem = "weltgewebe-postgres-" + label
            data = backup / (stem + ".sql.gz")
            data.write_bytes(label.encode())
            record = (
                "contract=weltgewebe-postgres-backup-v1\n"
                f"created_at={(now-timedelta(hours=hours)).isoformat()}\n"
                f"file={data.name}\nsha256={hashlib.sha256(data.read_bytes()).hexdigest()}\n"
                f"bytes={data.stat().st_size}\n"
            )
            if sequence is not None:
                record += f"publication_sequence={sequence}\n"
            (backup / (stem + ".sha256.manifest")).write_text(record)

        def restored(label: str, hours: int) -> None:
            stem = "weltgewebe-postgres-" + label
            (proofs / (stem + ".restore-proof")).write_text(
                "contract=weltgewebe-postgres-restore-proof-v1\n"
                f"created_at={(now-timedelta(hours=hours)).isoformat()}\n"
                f"backup_file={stem}.sql.gz\nbackup_sha256={'1'*64}\nresult=ok\n"
            )

        # The previous implementation ignored manual backups and selected proofs
        # by filename; the older z-label must not strand the current deployment.
        publish("20261124T000000Z", 28, 1)
        publish("a-manual", 2, 2)
        publish("z-legacy", 1, None)
        restored("z-manual", 240)
        restored("a-manual", 1)
        verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)

        # Publication sequence, not apparent freshness, identifies the latest
        # completed dump, even when a clock correction has moved time backwards.
        publish("older-clock", 27, 3)
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)
        publish("older-clock", 1, 3)
        verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)
        publish("duplicate-sequence", 1, 3)
        with self.assertRaises(verifier.HoldReleaseError):
            verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)

    def test_recovery_selection_legacy_manifests_use_recorded_time(self) -> None:
        backup = self.root / "backups"
        backup.mkdir()
        proofs = backup / "proofs"
        proofs.mkdir()
        now = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)
        for label, hours in (("z-old", 40), ("a-current", 1)):
            stem = "weltgewebe-postgres-" + label
            data = backup / (stem + ".sql.gz")
            data.write_bytes(b"backup")
            stamp = (now-timedelta(hours=hours)).isoformat()
            sha = hashlib.sha256(data.read_bytes()).hexdigest()
            (backup / (stem + ".sha256.manifest")).write_text(
                "contract=weltgewebe-postgres-backup-v1\n"
                f"created_at={stamp}\nfile={data.name}\nsha256={sha}\nbytes=6\n"
            )
            (proofs / (stem + ".restore-proof")).write_text(
                "contract=weltgewebe-postgres-restore-proof-v1\n"
                f"created_at={stamp}\nbackup_file={data.name}\nbackup_sha256={sha}\nresult=ok\n"
            )
        verifier.verify_local_recovery(backup, expected_uid=self.uid, now=now)

    def test_concurrent_operator_revocation_during_admission_leaves_no_effective_grant(self) -> None:
        repo, _ = self.fixture_repo()
        target = self.change(repo, "apps/web/src/new.ts")
        def revoke(_commit: str) -> dict:
            self.data["decision"] = "hold"
            self.write()
            return self.routine_ci_fixture()
        with mock.patch.object(verifier, "verify_standing_recovery",
                               return_value=self.routine_recovery_fixture()):
            with mock.patch.object(verifier, "verify_required_main_ci", side_effect=revoke):
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.admit_routine_release(repo, target, root=self.root, expected_uid=self.uid)
        self.assertFalse((self.parent / verifier.ROUTINE_FILE).exists())
        with self.assertRaises(verifier.HoldReleaseError):
            self.effective(target)



class SchaubildProducerEvidenceTests(unittest.TestCase):
    def fixture(self):
        def encode(value):
            return json.dumps(value, separators=(",", ":")).encode()

        config = encode({
            "architecture": "amd64", "os": "linux",
            "config": {"Labels": {
                "org.opencontainers.image.source": "https://github.com/heimgewebe/schauwerk",
                "org.opencontainers.image.revision": COMMIT,
            }},
        })
        def descriptor(raw, media):
            return {"digest": verifier._oci_digest(raw), "size": len(raw), "mediaType": media}

        image = encode({"schemaVersion": 2, "mediaType": verifier._OCI_MANIFEST_TYPES[0],
                        "config": descriptor(config, verifier._OCI_CONFIG_TYPES[0]), "layers": []})
        selected = {**descriptor(image, verifier._OCI_MANIFEST_TYPES[0]),
                    "platform": {"os": "linux", "architecture": "amd64"}}
        index = encode({"schemaVersion": 2, "mediaType": verifier._OCI_INDEX_TYPES[0],
                        "manifests": [selected, {**selected, "platform": {
                            "os": "unknown", "architecture": "unknown"}}]})
        digest = verifier._oci_digest(index)
        run = {"head_sha": COMMIT, "head_branch": "main", "event": "workflow_dispatch",
               "path": ".github/workflows/native-schaubild-image.yml",
               "repository": {"full_name": "heimgewebe/schauwerk"},
               "head_repository": {"full_name": "heimgewebe/schauwerk"},
               "id": 13, "run_number": 14, "run_attempt": 2,
               "status": "completed", "conclusion": "success"}
        jobs = {"total_count": 2, "jobs": [
            {"name": name, "id": ident, "run_id": 13, "run_attempt": 2,
             "head_sha": COMMIT, "status": "completed", "conclusion": "success"}
            for ident, name in [(21, "build-smoke"), (22, "publish")]
        ]}
        paths = {
            "runs": encode({"workflow_runs": [run]}), "jobs": encode(jobs),
            "token": encode({"token": "public-fixture"}),
            "/manifests/" + COMMIT: index, "/manifests/" + digest: index,
            "/manifests/" + selected["digest"]: image,
            "/blobs/" + verifier._oci_digest(config): config,
        }
        def read(url, **kwargs):
            if "/actions/workflows/" in url:
                return paths["runs"]
            if "/jobs?" in url:
                return paths["jobs"]
            if "/token?" in url:
                return paths["token"]
            for key, raw in paths.items():
                if key.startswith("/") and url.endswith(key):
                    self.assertEqual(kwargs.get("registry_token"), "public-fixture")
                    return raw
            raise AssertionError(url)
        return paths, read, digest, selected["digest"], run, jobs

    def test_exact_index_manifest_config_and_producer_attempt(self):
        paths, read, digest, selected, _, _ = self.fixture()
        with mock.patch.object(verifier, "read_locked_image_identity", return_value={
            "source_commit": COMMIT, "image_digest": digest,
        }), mock.patch.object(verifier, "_read_public_release_bytes", side_effect=read):
            proof = verifier.verify_standing_schaubild_release(Path("/fixture"), "b" * 40)
        self.assertEqual(proof["image_digest"], digest)
        self.assertEqual(proof["manifest_digest"], selected)
        self.assertEqual(proof["producer_run_attempt"], 2)
        self.assertEqual(proof["publish_job_id"], 22)
        self.assertIs(proof["release_authorized"], False)

    def test_registry_rejects_tag_drift_corrupt_manifest_and_config(self):
        for kind in ("tag", "root", "manifest", "config"):
            with self.subTest(kind=kind):
                paths, read, digest, selected, _, _ = self.fixture()
                key = {"tag": "/manifests/" + COMMIT, "root": "/manifests/" + digest,
                       "manifest": "/manifests/" + selected,
                       "config": next(key for key in paths if key.startswith("/blobs/"))}[kind]
                paths[key] += b" "
                with mock.patch.object(verifier, "_read_public_release_bytes", side_effect=read):
                    with self.assertRaises(verifier.HoldReleaseError):
                        verifier._verify_schaubild_registry(COMMIT, digest)

    def test_registry_rejects_ambiguous_platform_and_wrong_labels_even_if_hashes_match(self):
        paths, read, digest, selected, _, _ = self.fixture()
        index = json.loads(paths["/manifests/" + digest])
        index["manifests"].append(index["manifests"][0])
        raw = json.dumps(index).encode()
        changed = verifier._oci_digest(raw)
        paths["/manifests/" + COMMIT] = raw
        paths["/manifests/" + changed] = raw
        with mock.patch.object(verifier, "_read_public_release_bytes", side_effect=read):
            with self.assertRaisesRegex(verifier.HoldReleaseError, "missing or ambiguous"):
                verifier._verify_schaubild_registry(COMMIT, changed)
        paths, read, digest, selected, _, _ = self.fixture()
        # A completely self-consistent manifest for another source is still not
        # the source revision named by this consumer lock.
        config_key = next(key for key in paths if key.startswith("/blobs/"))
        config = json.loads(paths[config_key])
        config["config"]["Labels"]["org.opencontainers.image.revision"] = "c" * 40
        raw_config = json.dumps(config).encode()
        config_digest = verifier._oci_digest(raw_config)
        paths["/blobs/" + config_digest] = raw_config
        image = json.loads(paths["/manifests/" + selected])
        image["config"].update(digest=config_digest, size=len(raw_config))
        raw_image = json.dumps(image).encode()
        changed = verifier._oci_digest(raw_image)
        paths["/manifests/" + changed] = raw_image
        paths["/manifests/" + COMMIT] = raw_image
        with mock.patch.object(verifier, "_read_public_release_bytes", side_effect=read):
            with self.assertRaisesRegex(verifier.HoldReleaseError, "source labels"):
                verifier._verify_schaubild_registry(COMMIT, changed)

    def test_publish_requires_exact_latest_explicit_run_and_both_jobs(self):
        _, _, _, _, run, jobs = self.fixture()
        for change in ({"event": "push"}, {"head_branch": "topic"},
                       {"path": ".github/workflows/ci.yml"}, {"conclusion": "failure"},
                       {"run_attempt": True}):
            with self.subTest(change=change):
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier._select_schaubild_publish_run({"workflow_runs": [{**run, **change}]}, COMMIT)
        with self.assertRaisesRegex(verifier.HoldReleaseError, "ambiguous"):
            verifier._select_schaubild_publish_run({"workflow_runs": [run, {**run, "id": 99}]}, COMMIT)
        newer = {**run, "run_attempt": 3, "status": "in_progress", "conclusion": None}
        with self.assertRaises(verifier.HoldReleaseError):
            verifier._select_schaubild_publish_run({"workflow_runs": [run, newer]}, COMMIT)
        for identity in ({"run_attempt": None}, {"run_number": True}, {"id": 0}):
            with self.subTest(identity=identity):
                malformed_newer = {**run, "id": 14, "run_number": 15,
                                   "status": "in_progress", "conclusion": None, **identity}
                with self.assertRaisesRegex(verifier.HoldReleaseError, "identity invalid"):
                    verifier._select_schaubild_publish_run(
                        {"workflow_runs": [run, malformed_newer]}, COMMIT)
        for job_change in ({"conclusion": "skipped"}, {"run_attempt": 1}, {"head_sha": "d" * 40}):
            with self.subTest(job_change=job_change):
                bad_jobs = {"total_count": 2, "jobs": [
                    jobs["jobs"][0], {**jobs["jobs"][1], **job_change},
                ]}
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier._verify_schaubild_publish_jobs(bad_jobs, COMMIT, 13, 2)

    def test_invalid_registry_reference_and_plain_http_fail_before_network(self):
        with mock.patch.object(verifier.urllib.request, "build_opener") as opener:
            with self.assertRaises(verifier.HoldReleaseError):
                verifier._read_public_release_bytes("http://ghcr.io/v2/")
            with self.assertRaises(verifier.HoldReleaseError):
                verifier._verify_schaubild_registry("../other", IMAGE)
            opener.assert_not_called()

    def test_publish_rerun_during_registry_verification_is_rejected(self):
        paths, read, digest, _, run, _ = self.fixture()
        reads = 0

        def raced(url, **kwargs):
            nonlocal reads
            if "/actions/workflows/" in url:
                reads += 1
                if reads == 2:
                    return json.dumps({"workflow_runs": [{**run, "run_attempt": 3}]}).encode()
            return read(url, **kwargs)

        with mock.patch.object(verifier, "read_locked_image_identity", return_value={
            "source_commit": COMMIT, "image_digest": digest,
        }), mock.patch.object(verifier, "_read_public_release_bytes", side_effect=raced):
            with self.assertRaisesRegex(verifier.HoldReleaseError, "attempt changed"):
                verifier.verify_standing_schaubild_release(Path("/fixture"), "b" * 40)


class ExternalRecoveryEvidenceTests(unittest.TestCase):
    """The evidence contract does not itself grant deployment authority."""

    def setUp(self) -> None:
        self.now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        self.name = "weltgewebe-postgres-20261130T010000Z"
        self.root = Path("/home/alex/merges/weltgewebe-production-backups")
        self.cipher = "a" * 64
        self.plain = "b" * 64

    @staticmethod
    def kv(record: dict[str, object]) -> bytes:
        return ("\n".join(f"{key}={value}" for key, value in record.items()) + "\n").encode()

    def records(self) -> dict[str, bytes]:
        age = self.kv({
            "contract": "weltgewebe-postgres-backup-age-v1",
            "created_at": "2026-11-30T01:00:00Z",
            "file": self.name + ".sql.gz.age", "sha256": self.cipher,
            "bytes": 100, "format": "age-encryption.org/v1",
            "plaintext_file": self.name + ".sql.gz",
            "plaintext_sha256": self.plain, "recipients": "fixture",
        })
        plain = self.kv({
            "contract": "weltgewebe-postgres-backup-v1",
            "created_at": "2026-11-30T01:00:00Z",
            "file": self.name + ".sql.gz", "sha256": self.plain,
            "bytes": 80,
            "tables": "domain_accounts,domain_nodes,domain_edges,sessions,passkey_credentials,_sqlx_migrations",
        })
        pull = self.kv({
            "contract": "weltgewebe-offhost-backup-pull-v2",
            "pulled_at": "2026-11-30T02:00:00Z",
            "remote_host": "commonserver-backup",
            "file": self.name + ".sql.gz.age", "sha256": self.cipher,
            "encryption": "age", "recipients": "fixture",
            "plaintext_sha256": self.plain, "result": "ok",
        })
        pg = self.kv({
            "kind": "commonthing.postgres-offhost-restore.v1", "result": "ok",
            "host": "heim-pc", "mode": "isolated-postgres16-network-none",
            "ciphertext": self.name + ".sql.gz.age",
            "ciphertext_sha256": self.cipher,
            "compressed_plaintext_sha256": self.plain,
            "required_tables": 6, "decrypted_by": "local-age-identity",
            "created_at": "2026-11-30T05:00:00Z",
            "pull_receipt_sha256": hashlib.sha256(pull).hexdigest(),
            "postgres_image_digest": "sha256:" + "c" * 64,
            "disposable_restore_proof_sha256": "d" * 64,
        })
        files = [
            ("latest-pull.receipt", len(pull), hashlib.sha256(pull).hexdigest()),
            (self.name + ".sql.gz.age", 100, self.cipher),
            (self.name + ".age.sha256.manifest", len(age), hashlib.sha256(age).hexdigest()),
            (self.name + ".sha256.manifest", len(plain), hashlib.sha256(plain).hexdigest()),
        ]
        restic = json.dumps({
            "schema_version": 1, "kind": "commonthing.restic-restore-authority.v1",
            "result": "pass", "host": "heim-pc", "root_execution": True,
            "repository": "/var/lib/heim-pc-backup/restic/heim-pc",
            "snapshot_id": "e" * 64,
            "snapshot_created_at": "2026-11-30T03:00:00Z",
            "observed_at": "2026-11-30T04:00:00Z",
            "restore_mode": "isolated-restic-to-disposable-directory",
            "restic_restore_exit_code": 0,
            "restored_files": [
                {"archive_path": str(self.root / name), "bytes": size, "sha256": sha}
                for name, size, sha in files
            ],
            "source_latest_age_pull_receipt_sha256": hashlib.sha256(pull).hexdigest(),
            "decrypted_plaintext_sha256": self.plain, "gzip_verified": True,
            "postgres_import_performed": False,
            "verified_by": "restic-restore-sha256-equality-age-decryption-gzip",
        }).encode()
        return dict(age_manifest=age, plaintext_manifest=plain, pull_receipt=pull,
                    postgres_receipt=pg, restic_receipt=restic)

    def verify(self, records: dict[str, bytes], *, now: datetime | None = None):
        return verifier.validate_external_recovery_records(
            **records, archive_root=self.root, now=now or self.now,
        )

    def test_exact_restore_chain(self) -> None:
        records = self.records()
        result = self.verify(records)
        self.assertEqual(result["offhost_age_recovery_sha256"],
                         hashlib.sha256(records["postgres_receipt"]).hexdigest())
        self.assertEqual(result["restic_authority_sha256"],
                         hashlib.sha256(records["restic_receipt"]).hexdigest())
        self.assertEqual(result["ciphertext_sha256"], self.cipher)
        self.assertNotIn("authorized", result)

    def test_age_receipt_cannot_be_substituted(self) -> None:
        records = self.records()
        for old, new in ((b"required_tables=6", b"required_tables=5"),
                         (b"network-none", b"network-host"),
                         (b"result=ok", b"result=failed"),
                         (self.cipher.encode(), b"f" * 64),
                         (b"host=heim-pc", b"host=commonserver")):
            with self.subTest(old=old):
                changed = dict(records)
                changed["postgres_receipt"] = changed["postgres_receipt"].replace(old, new)
                with self.assertRaises(verifier.HoldReleaseError):
                    self.verify(changed)

    def test_restic_must_restore_the_exact_artifacts(self) -> None:
        for mode in ("missing", "duplicate", "foreign", "bad_hash", "bad_size", "not_restored"):
            with self.subTest(mode=mode):
                records = self.records()
                record = json.loads(records["restic_receipt"])
                files = record["restored_files"]
                if mode == "missing":
                    files.pop()
                elif mode == "duplicate":
                    files.append(files[0])
                elif mode == "foreign":
                    files[0]["archive_path"] = "/foreign/latest-pull.receipt"
                elif mode == "bad_hash":
                    files[2]["sha256"] = "f" * 64
                elif mode == "bad_size":
                    files[1]["bytes"] = 101
                else:
                    record["restic_restore_exit_code"] = 1
                records["restic_receipt"] = json.dumps(record).encode()
                with self.assertRaises(verifier.HoldReleaseError):
                    self.verify(records)

    def test_freshness_is_measured_from_data_and_execution(self) -> None:
        records = self.records()
        self.verify(records, now=self.now + timedelta(hours=36))
        with self.assertRaises(verifier.HoldReleaseError):
            self.verify(records, now=self.now + timedelta(hours=39))
        with self.assertRaises(verifier.HoldReleaseError):
            self.verify(records, now=self.now - timedelta(hours=8))

    def test_snapshot_cannot_precede_pull_or_follow_observation(self) -> None:
        for stamp in ("2026-11-30T01:30:00Z", "2026-11-30T04:30:00Z"):
            records = self.records()
            record = json.loads(records["restic_receipt"])
            record["snapshot_created_at"] = stamp
            records["restic_receipt"] = json.dumps(record).encode()
            with self.assertRaises(verifier.HoldReleaseError):
                self.verify(records)

    def test_reject_duplicate_and_unparseable_records(self) -> None:
        records = self.records()
        for name, value in (
            ("pull_receipt", records["pull_receipt"] + b"result=ok\n"),
            ("restic_receipt", b'{"schema_version":1,"schema_version":1}'),
            ("age_manifest", b""),
            ("postgres_receipt", b"\xff"),
        ):
            with self.subTest(name=name):
                changed = dict(records)
                changed[name] = value
                with self.assertRaises(verifier.HoldReleaseError):
                    self.verify(changed)




    def native_records(self) -> dict[str, bytes]:
        records = self.records()
        restic = json.loads(records["restic_receipt"])
        for key in ("decrypted_plaintext_sha256", "gzip_verified", "postgres_import_performed"):
            del restic[key]
        restic.update(
            schema_version=2, kind="commonthing.restic-artifact-restore.v2",
            repository_id="85ee278eeb58f42c26745796cb7b23239d4c7c01f5f4d00f2c10e216cefa4972",
            backup_uuid="9b626294-7913-4be0-88fa-96b314e96ee5",
            snapshot_host="heim-pc-nixos", snapshot_tag="nixos-seagate",
            backup_invocation_id="f" * 32,
            verified_by="restic-restore-verify-sha256",
        )
        records["restic_receipt"] = json.dumps(restic).encode()
        return records

    def test_native_restic_artifact_proof(self) -> None:
        records = self.native_records()
        result = self.verify(records)
        self.assertEqual(result["restic_evidence_kind"],
                         "commonthing.restic-artifact-restore.v2")
        self.assertEqual(result["ciphertext_sha256"], self.cipher)
        self.assertEqual(result["plaintext_sha256"], self.plain)
        self.assertEqual(result["restic_authority_sha256"],
                         hashlib.sha256(records["restic_receipt"]).hexdigest())

    def test_native_restore_source_is_preparation_not_postgres_proof(self) -> None:
        records = self.native_records()
        del records["postgres_receipt"]
        result = verifier.validate_native_recovery_source_records(
            **records, archive_root=self.root, now=self.now,
        )
        self.assertEqual(result["ciphertext_sha256"], self.cipher)
        self.assertEqual(result["plaintext_sha256"], self.plain)
        self.assertEqual(result["pull_receipt_sha256"],
                         hashlib.sha256(records["pull_receipt"]).hexdigest())
        self.assertFalse(result["postgres_restore_verified"])
        self.assertFalse(result["release_authorized"])
        self.assertNotIn("offhost_age_recovery_sha256", result)
        with self.assertRaises(verifier.HoldReleaseError):
            self.verify({**records, "postgres_receipt": b""})

    def test_native_restore_source_refuses_legacy_mismatch_and_staleness(self) -> None:
        records = self.native_records()
        del records["postgres_receipt"]
        def check(inputs, now=self.now):
            return verifier.validate_native_recovery_source_records(
                **inputs, archive_root=self.root, now=now,
            )
        legacy = self.records()
        del legacy["postgres_receipt"]
        with self.assertRaises(verifier.HoldReleaseError):
            check(legacy)
        for key in ("age_manifest", "plaintext_manifest", "pull_receipt"):
            with self.subTest(key=key):
                with self.assertRaises(verifier.HoldReleaseError):
                    check({**records, key: records[key] + b"extra=changed\n"})
        with self.assertRaises(verifier.HoldReleaseError):
            check(records, self.now + timedelta(hours=49))

    def test_native_restic_artifact_proof_rejects_identity_drift(self) -> None:
        for field, value in (
            ("schema_version", True), ("repository_id", "0" * 64),
            ("backup_uuid", "00000000-0000-0000-0000-000000000000"),
            ("snapshot_host", "foreign"), ("snapshot_tag", "foreign"),
            ("backup_invocation_id", "unknown"), ("root_execution", 1),
            ("verified_by", "restic-ls"), ("restic_restore_exit_code", 1),
            ("gzip_verified", True), ("decrypted_plaintext_sha256", self.plain),
        ):
            with self.subTest(field=field):
                records = self.native_records()
                restic = json.loads(records["restic_receipt"])
                restic[field] = value
                records["restic_receipt"] = json.dumps(restic).encode()
                with self.assertRaises(verifier.HoldReleaseError):
                    self.verify(records)

    def test_native_restic_requires_real_postgres_receipt_for_same_ciphertext(self) -> None:
        records = self.native_records()
        records["postgres_receipt"] = records["postgres_receipt"].replace(
            b"ciphertext_sha256=" + self.cipher.encode(), b"ciphertext_sha256=" + b"0" * 64)
        with self.assertRaises(verifier.HoldReleaseError):
            self.verify(records)
        records = self.native_records()
        records["postgres_receipt"] = b""
        with self.assertRaises(verifier.HoldReleaseError):
            self.verify(records)


    def test_protected_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "weltgewebe"
            parent.mkdir(mode=0o700)
            target = parent / "production-external-recovery.json"
            bundle = {
                "schema_version": 1, "kind": "commonthing.external-recovery-evidence.v1",
                **{name: value.decode("utf-8") for name, value in self.records().items()},
            }
            def check():
                return verifier.read_external_recovery_evidence(
                    root, expected_uid=os.getuid(), archive_root=self.root, now=self.now,
                )
            def write(data):
                target.write_text(json.dumps(data), encoding="utf-8")
                target.chmod(0o600)
            with self.assertRaises(verifier.HoldReleaseError):
                check()
            write(bundle)
            self.assertEqual(check()["ciphertext_sha256"], self.cipher)
            target.chmod(0o644)
            with self.assertRaises(verifier.HoldReleaseError):
                check()
            target.chmod(0o600)
            link = parent / "alias"
            os.link(target, link)
            with self.assertRaises(verifier.HoldReleaseError):
                check()
            link.unlink()
            target.rename(link)
            target.symlink_to(link)
            with self.assertRaises(verifier.HoldReleaseError):
                check()
            target.unlink()
            link.unlink()
            for changed in (
                {**bundle, "authorized": True},
                {**bundle, "schema_version": True},
                {**bundle, "postgres_receipt": {}},
                {**bundle, "restic_receipt": "x" * 70000},
            ):
                write(changed)
                with self.assertRaises(verifier.HoldReleaseError):
                    check()


    def adoption_fixture(self, directory: Path, records: dict[str, bytes]):
        root = directory / "etc"
        parent = root / "weltgewebe"
        parent.mkdir(parents=True, mode=0o700)
        bundle = json.dumps({
            "schema_version": 1, "kind": "commonthing.external-recovery-evidence.v1",
            **{name: value.decode("utf-8") for name, value in records.items()},
        })
        def install(raw: bytes):
            return verifier.adopt_external_recovery_evidence(
                raw, root=root, expected_uid=os.getuid(), archive_root=self.root,
                now=self.now,
            )
        def read():
            return verifier.read_external_recovery_evidence(
                root, expected_uid=os.getuid(), archive_root=self.root, now=self.now,
            )
        return parent, bundle, install, read

    def test_operator_recovery_adoption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent, bundle, install, read = self.adoption_fixture(
                Path(directory), self.native_records(),
            )
            raw = bundle.encode()
            result = install(raw)
            self.assertTrue(result["operator_adopted"])
            self.assertFalse(result["source_authenticated"])
            self.assertTrue(read()["operator_adopted"])
            self.assertEqual(read()["ciphertext_sha256"], self.cipher)
            self.assertEqual(read()["bundle_sha256"], hashlib.sha256(raw).hexdigest())
            target = parent / "production-external-recovery.json"
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            before = target.read_bytes()
            self.assertEqual(install(raw)["bundle_sha256"], result["bundle_sha256"])
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse((parent / "production-hold-release.json").exists())
            self.assertFalse((parent / verifier.ROUTINE_FILE).exists())
            self.assertFalse((parent / "production-recovery-signer.json").exists())

    def test_operator_recovery_rejects_invalid_or_self_adopted_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent, bundle, install, read = self.adoption_fixture(
                Path(directory), self.native_records(),
            )
            good = bundle.encode()
            install(good)
            target = parent / "production-external-recovery.json"
            before = target.read_bytes()
            changed = json.loads(good)
            changed["postgres_receipt"] = "unverified"
            for invalid in (
                json.dumps(changed).encode(),
                json.dumps({**json.loads(good), "operator_adopted": True}).encode(),
                before,
                b'{"schema_version":1,"schema_version":1}',
                b"x" * 65537,
            ):
                with self.assertRaises(verifier.HoldReleaseError):
                    install(invalid)
                self.assertEqual(target.read_bytes(), before)
            self.assertTrue(read()["operator_adopted"])

    def test_operator_recovery_adoption_rejects_older_valid_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent, bundle, install, _ = self.adoption_fixture(
                Path(directory), self.native_records(),
            )
            install(bundle.encode())
            old = json.loads(bundle)
            old["postgres_receipt"] = old["postgres_receipt"].replace(
                "2026-11-30T05:00:00Z", "2026-11-30T04:30:00Z")
            target = parent / "production-external-recovery.json"
            before = target.read_bytes()
            with self.assertRaises(verifier.HoldReleaseError):
                install(json.dumps(old).encode())
            self.assertEqual(target.read_bytes(), before)


    def test_operator_recovery_adoption_rejects_pull_regression(self) -> None:
        records = self.native_records()
        with tempfile.TemporaryDirectory() as directory:
            parent, bundle, install, _ = self.adoption_fixture(Path(directory), records)
            install(bundle.encode())
            old_pull = records["pull_receipt"]
            new_pull = old_pull.replace(b"2026-11-30T02:00:00Z", b"2026-11-30T01:45:00Z")
            old_sha = hashlib.sha256(old_pull).hexdigest()
            new_sha = hashlib.sha256(new_pull).hexdigest()
            records["pull_receipt"] = new_pull
            records["postgres_receipt"] = records["postgres_receipt"].replace(
                old_sha.encode(), new_sha.encode(),
            )
            restic = json.loads(records["restic_receipt"])
            restic["source_latest_age_pull_receipt_sha256"] = new_sha
            for item in restic["restored_files"]:
                if item["archive_path"].endswith("/latest-pull.receipt"):
                    item.update(bytes=len(new_pull), sha256=new_sha)
            records["restic_receipt"] = json.dumps(restic).encode()
            self.assertEqual(self.verify(records)["pull_completed_at"],
                             "2026-11-30T01:45:00+00:00")
            earlier = json.loads(bundle)
            earlier.update({name: value.decode("utf-8") for name, value in records.items()})
            target = parent / "production-external-recovery.json"
            before = target.read_bytes()
            with self.assertRaisesRegex(verifier.HoldReleaseError, "regress"):
                install(json.dumps(earlier).encode())
            self.assertEqual(target.read_bytes(), before)

    def test_operator_recovery_adoption_rejects_snapshot_regression(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent, bundle, install, _ = self.adoption_fixture(
                Path(directory), self.native_records(),
            )
            install(bundle.encode())
            old = json.loads(bundle)
            old["restic_receipt"] = old["restic_receipt"].replace(
                "2026-11-30T03:00:00Z", "2026-11-30T02:30:00Z")
            target = parent / "production-external-recovery.json"
            before = target.read_bytes()
            with self.assertRaises(verifier.HoldReleaseError):
                install(json.dumps(old).encode())
            self.assertEqual(target.read_bytes(), before)

    def test_operator_recovery_rejects_unsafe_persisted_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent, bundle, install, read = self.adoption_fixture(
                Path(directory), self.native_records(),
            )
            raw = bundle.encode()
            install(raw)
            target = parent / "production-external-recovery.json"
            before = target.read_bytes()
            target.chmod(0o644)
            with self.assertRaises(verifier.HoldReleaseError):
                read()
            with self.assertRaises(verifier.HoldReleaseError):
                install(raw)
            self.assertEqual(target.read_bytes(), before)

    def test_legacy_import_cli_not_delegated_and_adoption_requires_root(self) -> None:
        with mock.patch.object(verifier, "adopt_external_recovery_evidence") as adopt:
            with self.assertRaises(SystemExit):
                verifier.main(["--import-external-recovery"])
            with mock.patch.object(verifier.os, "geteuid", return_value=1000):
                self.assertEqual(verifier.main(["--adopt-external-recovery"]), 1)
            adopt.assert_not_called()


    def test_operator_recovery_adoption_requires_native_producer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _, bundle, install, _ = self.adoption_fixture(
                Path(directory), self.records(),
            )
            with self.assertRaises(verifier.HoldReleaseError):
                install(bundle.encode())


    def test_standing_recovery_uses_adopted_native_chain_and_local_recovery(self) -> None:
        evidence = {
            **self.verify(self.native_records()), "operator_adopted": True, "source_authenticated": False,
            "bundle_sha256": "f" * 64,
        }
        with (mock.patch.object(verifier, "read_external_recovery_evidence",
                                return_value=evidence) as read,
              mock.patch.object(verifier, "verify_local_recovery",
                                return_value={"backup_manifest_sha256": "a" * 64}) as local):
            self.assertEqual(verifier.verify_standing_recovery(
                root=self.root, expected_uid=os.getuid(), now=self.now,
            ), {**evidence, "local_recovery": {"backup_manifest_sha256": "a" * 64}})
            read.assert_called_once_with(self.root, expected_uid=os.getuid(), now=self.now)
            local.assert_called_once_with(expected_uid=os.getuid(), now=self.now)

    def test_standing_recovery_real_adopted_and_local_fixture_chain(self) -> None:
        import functools

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent, bundle, install, _ = self.adoption_fixture(
                root, self.native_records(),
            )
            installed = install(bundle.encode())
            backup = root / "local-backup"
            proofs = backup / "proofs"
            proofs.mkdir(parents=True, mode=0o700)
            backup.chmod(0o700)
            stem = "weltgewebe-postgres-local-fixture"
            dump = backup / (stem + ".sql.gz")
            dump.write_bytes(b"fixture local backup")
            digest = hashlib.sha256(dump.read_bytes()).hexdigest()
            (backup / (stem + ".sha256.manifest")).write_bytes(self.kv({
                "contract": "weltgewebe-postgres-backup-v1",
                "created_at": (self.now - timedelta(hours=2)).isoformat(),
                "file": dump.name, "sha256": digest, "bytes": dump.stat().st_size,
            }))
            local_proof = proofs / (stem + ".restore-proof")
            local_proof.write_bytes(self.kv({
                "contract": "weltgewebe-postgres-restore-proof-v1",
                "created_at": (self.now - timedelta(hours=1)).isoformat(),
                "backup_file": dump.name, "backup_sha256": digest, "result": "ok",
            }))
            # Redirect only filesystem/tool locations. Both production
            # validators run their real parsing, adoption and digest checks.
            read_actual = functools.partial(
                verifier.read_external_recovery_evidence,
                archive_root=self.root,
            )
            local_actual = functools.partial(verifier.verify_local_recovery, backup)
            with (mock.patch.object(verifier, "read_external_recovery_evidence",
                                    wraps=read_actual),
                  mock.patch.object(verifier, "verify_local_recovery", wraps=local_actual)):
                result = verifier.verify_standing_recovery(
                    root=parent.parent, expected_uid=os.getuid(), now=self.now,
                )
                self.assertEqual(result["bundle_sha256"], installed["bundle_sha256"])
                self.assertTrue(result["operator_adopted"])
                self.assertFalse(result["source_authenticated"])
                self.assertEqual(result["local_recovery"]["backup_manifest_sha256"],
                                 hashlib.sha256((backup / (stem + ".sha256.manifest")).read_bytes()).hexdigest())
                self.assertEqual(result["local_recovery"]["restore_proof_sha256"],
                                 hashlib.sha256(local_proof.read_bytes()).hexdigest())
                self.assertEqual(result["local_recovery"]["backup_sha256"], digest)
                local_proof.unlink()
                with self.assertRaises(verifier.HoldReleaseError):
                    verifier.verify_standing_recovery(
                        root=parent.parent, expected_uid=os.getuid(), now=self.now,
                    )

    def test_standing_recovery_refuses_unsigned_legacy_or_old_pull(self) -> None:
        evidence = {
            **self.verify(self.native_records()), "operator_adopted": True, "source_authenticated": False,
            "bundle_sha256": "f" * 64,
        }
        for changed in (
            dict(evidence, operator_adopted=False),
            dict(evidence, operator_adopted=1),
            dict(evidence, restic_evidence_kind="commonthing.restic-restore-authority.v1"),
            dict(evidence, bundle_sha256=""),
            dict(evidence, pull_completed_at=(self.now - timedelta(hours=37)).isoformat()),
            dict(evidence, backup_created_at=(self.now - timedelta(hours=37)).isoformat()),
            dict(evidence, pull_completed_at=(self.now + timedelta(seconds=1)).isoformat()),
        ):
            with self.subTest(changed=changed):
                with (mock.patch.object(verifier, "read_external_recovery_evidence",
                                        return_value=changed),
                      mock.patch.object(verifier, "verify_local_recovery") as local):
                    with self.assertRaises(verifier.HoldReleaseError):
                        verifier.verify_standing_recovery(now=self.now)
                    local.assert_not_called()

    def test_standing_recovery_requires_current_local_backup_and_restore(self) -> None:
        evidence = {
            **self.verify(self.native_records()), "operator_adopted": True, "source_authenticated": False,
            "bundle_sha256": "f" * 64,
        }
        with (mock.patch.object(verifier, "read_external_recovery_evidence",
                                return_value=evidence),
              mock.patch.object(verifier, "verify_local_recovery",
                                side_effect=verifier.HoldReleaseError("local restore missing"))):
            with self.assertRaisesRegex(verifier.HoldReleaseError, "local restore missing"):
                verifier.verify_standing_recovery(now=self.now)

    def test_read_only_cli_does_not_admit_release(self) -> None:
        for adopted, status in (
            (False, "evidence_unauthenticated_diagnostic"),
            (True, "evidence_operator_adopted"),
        ):
            with self.subTest(adopted=adopted):
                result = {**self.verify(self.native_records() if adopted else self.records()),
                          "operator_adopted": adopted, "source_authenticated": False}
                buffer = io.StringIO()
                with (mock.patch.object(verifier.os, "geteuid", return_value=0),
                      mock.patch.object(verifier, "read_external_recovery_evidence", return_value=result),
                      mock.patch.object(verifier, "read_authorization") as grant,
                      mock.patch.object(verifier, "admit_routine_release") as admit,
                      redirect_stdout(buffer)):
                    self.assertEqual(verifier.main(["--check-external-recovery"]), 0)
                    grant.assert_not_called()
                    admit.assert_not_called()
                receipt = json.loads(buffer.getvalue())
                self.assertEqual(receipt["status"], status)
                self.assertIs(receipt["operator_adopted"], adopted)
                self.assertFalse(receipt["source_authenticated"])
                self.assertFalse(receipt["release_authorized"])



if __name__ == "__main__":
    unittest.main()
