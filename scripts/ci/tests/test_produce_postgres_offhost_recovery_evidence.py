"""Exact archive selection tests; no decryption or live restore is performed."""
from __future__ import annotations

import gzip
import hashlib
import os
import pwd
import shutil
import subprocess
import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import test_verify_production_hold_release as fixtures

SCRIPT = fixtures.ROOT / "scripts/ops/produce-postgres-offhost-recovery-evidence.py"
SPEC = importlib.util.spec_from_file_location("commonthing_recovery_source", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
producer = importlib.util.module_from_spec(SPEC)
with mock.patch.dict(sys.modules, {"verify_production_hold_release": fixtures.verifier}):
    SPEC.loader.exec_module(producer)



class NativeRootReceiptTests(unittest.TestCase):
    def test_receipt_requires_protected_regular_original(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            receipt = root / producer._NATIVE_ROOT_RECEIPT_NAME
            receipt.write_bytes(b"fixture only")
            receipt.chmod(0o644)
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                self.assertEqual(producer._read_protected_native_receipt(fd, os.getuid()),
                                 b"fixture only")
                receipt.chmod(0o666)
                with self.assertRaises(fixtures.verifier.HoldReleaseError):
                    producer._read_protected_native_receipt(fd, os.getuid())
                receipt.chmod(0o644)
                alias = root / "alias"
                os.link(receipt, alias)
                with self.assertRaises(fixtures.verifier.HoldReleaseError):
                    producer._read_protected_native_receipt(fd, os.getuid())
                receipt.unlink()
                receipt.symlink_to(alias)
                with self.assertRaises(OSError):
                    producer._read_protected_native_receipt(fd, os.getuid())
            finally:
                os.close(fd)

    @unittest.skipUnless(os.environ.get("RUN_COMMONTHING_NATIVE_SOURCE_INTEGRATION") == "1",
                         "opt-in read-only actual native source verification")
    def test_current_native_root_receipt_matches_exact_archive_ciphertext(self):
        raw = producer.read_native_root_receipt()
        with producer.prepare_native_restore_source(
            fixtures.verifier._EXTERNAL_ARCHIVE_ROOT, raw,
        ) as (staged, records, identity):
            self.assertEqual(records["restic_receipt"], raw)
            self.assertEqual(hashlib.sha256(staged.read_bytes()).hexdigest(),
                             identity["ciphertext_sha256"])
            self.assertFalse(identity["postgres_restore_verified"])
            self.assertFalse(identity["release_authorized"])
            print("LIVE SOURCE ONLY: root receipt SHA-256",
                  identity["restic_authority_sha256"], "snapshot", identity["snapshot_id"])
        self.assertFalse(staged.parent.exists())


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


class PreparedPlaintextRestoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fixture = fixtures.ExternalRecoveryEvidenceTests()
        self.fixture.setUp()
        self.fixture.root = self.root
        self.plaintext = self.root / (self.fixture.name + ".sql.gz")
        data = b"p" * 80
        self.plaintext.write_bytes(data)
        self.fixture.plain = hashlib.sha256(data).hexdigest()
        self.records = self.fixture.native_records()
        del self.records["postgres_receipt"]

    def restore(self):
        with mock.patch.object(producer, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.fixture.now
            return producer.restore_verified_plaintext(
                self.plaintext, self.records, archive_root=self.root, now=self.fixture.now,
            )

    def fake_run(self, workspace, env, backup, manifest):
        self.assertEqual(backup.parent.parent, workspace)
        self.assertEqual(manifest.parent, backup.parent)
        self.assertEqual(env["RESTORE_POSTGRES_IMAGE"], producer.POSTGRES_IMAGE)
        self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")
        self.assertEqual(env["HOME"], pwd.getpwuid(os.getuid()).pw_dir)
        self.assertEqual(env["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")
        self.assertNotIn("CONTAINER_HOST", env)
        self.assertNotIn("DOCKER_CONTEXT", env)
        self.assertNotIn("DATABASE_URL", env)
        self.assertNotIn("ALLOW_NONEMPTY_RESTORE_DB", env)
        root = Path(env["BACKUP_DIR"])
        self.assertEqual(sorted(p.name for p in root.iterdir()), [
            self.fixture.name + ".sha256.manifest", self.fixture.name + ".sql.gz",
        ])
        self.assertEqual((root / self.plaintext.name).read_bytes(), self.plaintext.read_bytes())
        self.temp_root = root.parent
        proof = self.fixture.kv({
            "contract": "weltgewebe-postgres-restore-proof-v1",
            "created_at": self.fixture.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "backup_file": self.plaintext.name,
            "backup_sha256": self.fixture.plain,
            "tables": fixtures.verifier._EXTERNAL_TABLES, "result": "ok",
        })
        path = Path(env["RESTORE_PROOF_DIR"]) / (self.fixture.name + ".restore-proof")
        path.write_bytes(proof)
        return None

    def test_exact_single_input_and_non_authorizing_observation(self):
        with mock.patch.object(producer, "_run_supervised_restore", side_effect=self.fake_run):
            observation = self.restore()
        self.assertTrue(observation["postgres_restore_verified"])
        self.assertFalse(observation["decryption_provenance_verified"])
        self.assertFalse(observation["release_authorized"])
        self.assertEqual(observation["plaintext_sha256"], self.fixture.plain)
        self.assertEqual(observation["disposable_restore_proof_sha256"],
                         hashlib.sha256(observation["disposable_restore_proof"]).hexdigest())
        self.assertFalse(self.temp_root.exists())

    def test_wrong_bytes_never_reach_runner(self):
        self.plaintext.write_bytes(b"q" * 80)
        with mock.patch.object(producer, "_run_supervised_restore") as runner:
            with self.assertRaises(fixtures.verifier.HoldReleaseError):
                self.restore()
            runner.assert_not_called()

    def test_failed_runner_does_not_produce_observation(self):
        with mock.patch.object(producer, "_run_supervised_restore",
                               side_effect=subprocess.CalledProcessError(1, ["docker"])):
            with self.assertRaises(fixtures.verifier.HoldReleaseError):
                self.restore()

    def test_success_without_exact_proof_rejected(self):
        with mock.patch.object(producer, "_run_supervised_restore", return_value=None):
            with self.assertRaises(fixtures.verifier.HoldReleaseError):
                self.restore()

    def test_stale_proof_rejected_even_when_runner_succeeds(self):
        def stale(workspace, env, backup, manifest):
            result = self.fake_run(workspace, env, backup, manifest)
            path = Path(env["RESTORE_PROOF_DIR"]) / (self.fixture.name + ".restore-proof")
            raw = path.read_bytes().splitlines()
            path.write_bytes(b"\n".join(
                b"created_at=2026-11-30T05:00:00Z" if line.startswith(b"created_at=")
                else line for line in raw
            ) + b"\n")
            return result
        with mock.patch.object(producer, "_run_supervised_restore", side_effect=stale):
            with self.assertRaises(fixtures.verifier.HoldReleaseError):
                self.restore()

    def test_foreign_proof_field_rejected(self):
        def changed(workspace, env, backup, manifest):
            result = self.fake_run(workspace, env, backup, manifest)
            path = Path(env["RESTORE_PROOF_DIR"]) / (self.fixture.name + ".restore-proof")
            path.write_bytes(path.read_bytes() + b"unexpected=field\n")
            return result
        with mock.patch.object(producer, "_run_supervised_restore", side_effect=changed):
            with self.assertRaises(fixtures.verifier.HoldReleaseError):
                self.restore()

class ProtectedProducerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.identity = self.root / "age-key"
        self.signing = self.root / "signing-key"
        for path in (self.identity, self.signing):
            path.write_bytes(b"synthetic test key placeholder")
            path.chmod(0o600)
        self.args = dict(age_binary=Path("/fixture/age"), identity_file=self.identity,
                         ssh_keygen=Path("/fixture/ssh-keygen"), signing_key=self.signing)

    def test_public_or_symlink_credential_refused_before_restore(self):
        self.signing.chmod(0o644)
        with mock.patch.object(producer, "read_native_root_receipt") as source:
            with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "not private"):
                producer.produce_signed_recovery_envelope(**self.args)
            self.signing.unlink()
            self.signing.symlink_to(self.identity)
            with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "not private"):
                producer.produce_signed_recovery_envelope(**self.args)
            source.assert_not_called()

    def test_restore_failure_never_signs(self):
        with mock.patch.object(producer, "read_native_root_receipt", return_value=b"fixture"), \
             mock.patch.object(producer, "produce_unsigned_recovery_bundle",
                               side_effect=fixtures.verifier.HoldReleaseError("restore failed")), \
             mock.patch.object(producer.subprocess, "run") as signer:
            with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "restore failed"):
                producer.produce_signed_recovery_envelope(**self.args)
            signer.assert_not_called()

    def test_root_receipt_rotation_never_signs(self):
        observed = {
            "bundle": {"restic_receipt": "fixture"}, "age_decryption_performed": True,
            "postgres_restore_verified": True, "release_authorized": False,
        }
        with mock.patch.object(producer, "read_native_root_receipt",
                               side_effect=[b"fixture", b"new"]), \
             mock.patch.object(producer, "produce_unsigned_recovery_bundle", return_value=observed), \
             mock.patch.object(producer.subprocess, "run") as signer:
            with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "changed before signing"):
                producer.produce_signed_recovery_envelope(**self.args)
            signer.assert_not_called()

    def test_final_server_readiness_and_actual_image_pin(self):
        cid = "a" * 64
        calls = []
        probes = 0

        def command(argv, env, **kwargs):
            nonlocal probes
            calls.append(argv)
            if argv[0] in ("run", "create"):
                return cid.encode()
            if argv[0] == "exec":
                probes += 1
                if "-h" not in argv:
                    return b""  # transient socket server would respond
                if probes == 1:
                    raise subprocess.CalledProcessError(1, argv)
            return b""

        with mock.patch.object(producer, "_container_command", side_effect=command), \
             mock.patch.object(producer, "_owned_restore_containers",
                               side_effect=[[cid], [cid], []]), \
             mock.patch.object(producer.time, "sleep"), \
             mock.patch.object(producer.subprocess, "Popen") as process:
            process.return_value.__enter__.return_value.wait.return_value = 0
            producer._run_supervised_restore(self.root, {}, self.identity, self.signing)
        self.assertEqual(calls[0][0], "create")
        self.assertEqual(calls[0][-1], producer.POSTGRES_IMAGE)
        self.assertIn("--pull=never", calls[0])
        self.assertEqual(calls[1], ["start", cid])
        self.assertEqual(probes, 2)
        for argv in calls:
            if argv[0] == "exec":
                self.assertIn("127.0.0.1", argv)
                self.assertEqual(argv[argv.index("-h") + 1], "127.0.0.1")

    def test_invalid_signature_encoding_is_domain_error(self):
        observed = {
            "bundle": {"restic_receipt": "fixture"}, "age_decryption_performed": True,
            "postgres_restore_verified": True, "release_authorized": False,
        }
        malformed = (b"-----BEGIN SSH SIGNATURE-----\n"
                     b"\xff\n-----END SSH SIGNATURE-----\n")
        with mock.patch.object(producer, "read_native_root_receipt", return_value=b"fixture"), \
             mock.patch.object(producer, "produce_unsigned_recovery_bundle", return_value=observed), \
             mock.patch.object(fixtures.verifier, "_validate_recovery_bundle"), \
             mock.patch.object(producer.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, stdout=malformed)):
            with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "signer output invalid"):
                producer.produce_signed_recovery_envelope(**self.args)

    def test_cleanup_failure_cannot_be_a_successful_restore(self):
        cid = "a" * 64
        with mock.patch.object(producer, "_container_command",
                               side_effect=[cid.encode(), b"", b"", b""]) as command, \
             mock.patch.object(producer, "_owned_restore_containers",
                               side_effect=[[cid], [cid], [cid]]), \
             mock.patch.object(producer.subprocess, "Popen") as process:
            process.return_value.__enter__.return_value.wait.return_value = 0
            with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "cleanup not verified"):
                producer._run_supervised_restore(self.root, {}, self.identity, self.signing)
            self.assertEqual(command.call_args.args[0], ["rm", "-f", cid])

    def test_failed_create_still_cleans_its_exact_label_without_start(self):
        cid = "b" * 64
        with mock.patch.object(producer, "_container_command",
                               side_effect=[subprocess.TimeoutExpired(["docker"], 60), b""]) as command, \
             mock.patch.object(producer, "_owned_restore_containers",
                               side_effect=[[cid], []]):
            with self.assertRaises(subprocess.TimeoutExpired):
                producer._run_supervised_restore(self.root, {}, self.identity, self.signing)
            self.assertEqual(command.call_args.args[0], ["rm", "-f", cid])
            self.assertEqual([call.args[0][0] for call in command.call_args_list],
                             ["create", "rm"])

    def test_start_timeout_cleans_known_container_without_import(self):
        cid = "c" * 64
        with mock.patch.object(producer, "_container_command",
                               side_effect=[cid.encode(),
                                            subprocess.TimeoutExpired(["docker"], 60), b""]) as command, \
             mock.patch.object(producer, "_owned_restore_containers",
                               side_effect=[[cid], [cid], []]), \
             mock.patch.object(producer.subprocess, "Popen") as process:
            with self.assertRaises(subprocess.TimeoutExpired):
                producer._run_supervised_restore(self.root, {}, self.identity, self.signing)
            self.assertEqual(command.call_args.args[0], ["rm", "-f", cid])
            self.assertEqual(command.call_args_list[1].args[0], ["start", cid])
            process.assert_not_called()


@unittest.skipUnless(os.environ.get("RUN_COMMONTHING_PG_INTEGRATION") == "1",
                     "opt-in local disposable PostgreSQL integration test")
class SyntheticPostgresIntegrationTests(unittest.TestCase):
    def test_exact_age_decryption_and_postgres_restore_with_synthetic_data(self):
        # Fresh test-only identities, no production data or signing authority.
        age = shutil.which("age")
        keygen = shutil.which("age-keygen")
        self.assertIsNotNone(age, "opt-in test requires age")
        self.assertIsNotNone(keygen, "opt-in test requires age-keygen")
        f = fixtures.ExternalRecoveryEvidenceTests()
        f.setUp()
        now = datetime.now(timezone.utc)

        def stamp(hours):
            return (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with tempfile.TemporaryDirectory(prefix="commonthing-synthetic-restore-") as directory:
            root = Path(directory)
            f.root = root
            tables = fixtures.verifier._EXTERNAL_TABLES.split(",")
            sql = "\n".join(
                f"CREATE TABLE public.{name} (id integer PRIMARY KEY); "
                f"INSERT INTO public.{name} VALUES (1);" for name in tables
            )
            payload = gzip.compress((sql + "\n").encode())
            f.plain = hashlib.sha256(payload).hexdigest()
            identity_file = root / "synthetic-identity.txt"
            wrong_identity = root / "synthetic-wrong-identity.txt"
            for key in (identity_file, wrong_identity):
                subprocess.run([keygen, "-o", str(key)], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            recipient = subprocess.check_output(
                [keygen, "-y", str(identity_file)], text=True,
            ).strip()
            cipher = subprocess.run(
                [age, "--encrypt", "--recipient", recipient], input=payload,
                capture_output=True, check=True,
            ).stdout
            f.cipher = hashlib.sha256(cipher).hexdigest()
            records = f.native_records()
            del records["postgres_receipt"]

            def update_record(name, updates):
                fields = fixtures.verifier._recovery_kv(records[name])
                fields.update(updates)
                records[name] = f.kv(fields)

            update_record("age_manifest", {"created_at": stamp(4), "bytes": str(len(cipher))})
            update_record("plaintext_manifest", {
                "created_at": stamp(4), "bytes": str(len(payload)),
            })
            update_record("pull_receipt", {"pulled_at": stamp(3)})
            restic = json.loads(records["restic_receipt"])
            restic.update(
                snapshot_created_at=stamp(2), observed_at=stamp(1),
                source_latest_age_pull_receipt_sha256=hashlib.sha256(
                    records["pull_receipt"]
                ).hexdigest(),
            )
            source_names = {
                "latest-pull.receipt": "pull_receipt",
                f.name + ".age.sha256.manifest": "age_manifest",
                f.name + ".sha256.manifest": "plaintext_manifest",
            }
            for item in restic["restored_files"]:
                name = Path(item["archive_path"]).name
                record = source_names.get(name)
                if name == f.name + ".sql.gz.age":
                    item.update(bytes=len(cipher), sha256=f.cipher)
                elif record is not None:
                    item.update(bytes=len(records[record]),
                                sha256=hashlib.sha256(records[record]).hexdigest())
            records["restic_receipt"] = json.dumps(restic).encode()
            (root / (f.name + ".sql.gz.age")).write_bytes(cipher)
            (root / (f.name + ".age.sha256.manifest")).write_bytes(records["age_manifest"])
            (root / (f.name + ".sha256.manifest")).write_bytes(records["plaintext_manifest"])
            (root / "receipts").mkdir()
            (root / "receipts" / (f.name + ".pulled-synthetic.receipt")).write_bytes(records["pull_receipt"])
            (root / "latest-pull.receipt").write_bytes(b"unrelated current pointer")
            with mock.patch.object(producer, "restore_verified_plaintext") as restore:
                with self.assertRaisesRegex(fixtures.verifier.HoldReleaseError, "age decryption failed"):
                    producer.produce_unsigned_recovery_bundle(
                        root, records["restic_receipt"], age_binary=Path(age),
                        identity_file=wrong_identity,
                    )
                restore.assert_not_called()

            def containers():
                return set(subprocess.check_output([
                    "docker", "ps", "-a", "--filter", "name=weltgewebe-restore-proof",
                    "--format", "{{.ID}}",
                ], text=True).splitlines())

            before = containers()
            f.now = datetime.now(timezone.utc)
            sign_root = root / "test-signing"
            sign_root.mkdir(mode=0o700)
            parent, signer, _, _, install, read = f.signed_fixture(sign_root, records)
            signer_binary = shutil.which("ssh-keygen")
            self.assertIsNotNone(signer_binary)
            try:
                # The root receipt source is injected only in this synthetic
                # fixture; actual root-file authority has a separate live test.
                with mock.patch.object(producer, "read_native_root_receipt",
                                       return_value=records["restic_receipt"]), \
                     mock.patch.object(fixtures.verifier, "_EXTERNAL_ARCHIVE_ROOT", root):
                    envelope = producer.produce_signed_recovery_envelope(
                        age_binary=Path(age), identity_file=identity_file,
                        ssh_keygen=Path(signer_binary),
                        signing_key=sign_root / "fixture-signing-key",
                    )
                self.assertFalse((root / (f.name + ".sql.gz")).exists())
                f.now = datetime.now(timezone.utc)
                signed = install(envelope)
                self.assertTrue(signed["source_authenticated"])
                self.assertEqual(signed["plaintext_sha256"], f.plain)
                self.assertEqual(signed["ciphertext_sha256"], f.cipher)
                self.assertEqual(read()["offhost_age_recovery_sha256"],
                                 signed["offhost_age_recovery_sha256"])
                self.assertFalse((parent / fixtures.verifier.ROUTINE_FILE).exists())
                self.assertFalse((parent / "production-hold-release.json").exists())
                signer.unlink()
                with self.assertRaises(fixtures.verifier.HoldReleaseError):
                    read()
                print("SYNTHETIC ONLY: actual protected-producer function, age, PostgreSQL and SSHSIG import; receipt SHA-256",
                      signed["offhost_age_recovery_sha256"])
            finally:
                self.assertEqual(containers(), before, "restore container cleanup discrepancy")


if __name__ == "__main__":
    unittest.main()
