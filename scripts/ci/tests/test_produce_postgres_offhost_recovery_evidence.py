"""Exact archive selection tests; no decryption or live restore is performed."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_verify_production_hold_release as fixtures

SCRIPT = fixtures.ROOT / "scripts/ops/produce-postgres-offhost-recovery-evidence.py"
SPEC = importlib.util.spec_from_file_location("commonthing_recovery_source", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
producer = importlib.util.module_from_spec(SPEC)
with mock.patch.dict(sys.modules, {"verify_production_hold_release": fixtures.verifier}):
    SPEC.loader.exec_module(producer)


class RestoreSourcePreparationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fixture = fixtures.ExternalRecoveryEvidenceTests()
        self.fixture.setUp()
        self.fixture.root = self.root
        self.cipher = b"x" * 100
        self.fixture.cipher = hashlib.sha256(self.cipher).hexdigest()
        self.records = self.fixture.native_records()
        self.stem = self.fixture.name
        self.cipher_path = self.root / (self.stem + ".sql.gz.age")
        self.cipher_path.write_bytes(self.cipher)
        self.age = self.root / (self.stem + ".age.sha256.manifest")
        self.age.write_bytes(self.records["age_manifest"])
        self.plain = self.root / (self.stem + ".sha256.manifest")
        self.plain.write_bytes(self.records["plaintext_manifest"])
        (self.root / "receipts").mkdir()
        self.history = self.root / "receipts" / (self.stem + ".pulled-20261130T020000.000000000Z.receipt")
        self.history.write_bytes(self.records["pull_receipt"])
        (self.root / "latest-pull.receipt").write_bytes(b"newer unrelated pointer")

    def prepare(self, receipt=None):
        return producer.prepare_native_restore_source(
            self.root, self.records["restic_receipt"] if receipt is None else receipt,
            now=self.fixture.now,
        )

    def assert_rejected(self, receipt=None):
        with self.assertRaises(fixtures.verifier.HoldReleaseError):
            with self.prepare(receipt):
                self.fail("invalid source accepted")

    def test_historical_snapshot_not_latest_pointer_and_private_cleanup(self):
        with self.prepare() as (staged, records, identity):
            self.assertEqual(staged.read_bytes(), self.cipher)
            self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
            self.assertEqual(staged.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(records["pull_receipt"], self.records["pull_receipt"])
            self.assertEqual(records["restic_receipt"], self.records["restic_receipt"])
            self.assertFalse(identity["postgres_restore_verified"])
            self.assertFalse(identity["release_authorized"])
            self.assertNotIn("postgres_receipt", records)
            self.cipher_path.write_bytes(b"y" * 100)
            self.assertEqual(staged.read_bytes(), self.cipher)
        self.assertFalse(staged.parent.exists())

    def test_consumer_error_is_not_a_source_error_and_cleans_up(self):
        with self.assertRaisesRegex(OSError, "consumer failed"):
            with self.prepare() as (staged, _records, _identity):
                raise OSError("consumer failed")
        self.assertFalse(staged.parent.exists())

    def test_latest_pointer_cannot_replace_missing_history(self):
        self.history.unlink()
        (self.root / "latest-pull.receipt").write_bytes(self.records["pull_receipt"])
        self.assert_rejected()

    def test_ambiguous_historical_identity_rejected(self):
        self.history.with_name(self.stem + ".pulled-other.receipt").write_bytes(
            self.records["pull_receipt"])
        self.assert_rejected()

    def test_other_history_for_same_backup_not_selected(self):
        self.history.with_name(self.stem + ".pulled-other.receipt").write_bytes(
            self.records["pull_receipt"].replace(b"02:00:00Z", b"02:01:00Z"))
        with self.prepare() as (_, records, _identity):
            self.assertEqual(records["pull_receipt"], self.records["pull_receipt"])

    def test_manifest_and_ciphertext_mismatch(self):
        self.plain.write_bytes(self.records["plaintext_manifest"] + b"extra=changed\n")
        self.assert_rejected()
        self.plain.write_bytes(self.records["plaintext_manifest"])
        self.cipher_path.write_bytes(b"y" * 100)
        self.assert_rejected()
        self.cipher_path.write_bytes(b"x" * 99)
        self.assert_rejected()

    def test_unsafe_archive_members_and_foreign_paths(self):
        self.history.unlink()
        self.history.symlink_to(self.age)
        self.assert_rejected()
        self.history.unlink()
        self.history.write_bytes(self.records["pull_receipt"])
        other = self.root / "other"
        self.cipher_path.rename(other)
        self.cipher_path.symlink_to(other)
        self.assert_rejected()
        self.cipher_path.unlink()
        other.rename(self.cipher_path)
        restic = json.loads(self.records["restic_receipt"])
        restic["restored_files"][1]["archive_path"] = "/foreign/" + self.cipher_path.name
        self.assert_rejected(json.dumps(restic).encode())
        self.assert_rejected(self.fixture.records()["restic_receipt"])


if __name__ == "__main__":
    unittest.main()
