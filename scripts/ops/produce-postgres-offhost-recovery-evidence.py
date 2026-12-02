"""Prepare the exact encrypted input of a native Restic recovery observation.

This module prepares the exact source and can execute a real isolated age and
PostgreSQL restore. It is not a trusted signer or release authority. Its caller
must authenticate the root observation and supervise the runtime. Signing is limited to the result of a fresh restore in a protected caller.
No transport or production mutation is performed here.
"""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import signal
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path

import verify_production_hold_release as verifier



_NATIVE_ROOT_RECEIPT_DIR = Path("/var/lib/heim-pc-restic-recovery-probe")
_NATIVE_ROOT_RECEIPT_NAME = "commonthing-artifact-proof.json"


def _read_protected_native_receipt(directory_fd: int, expected_uid: int) -> bytes:
    verifier._check_directory(directory_fd, expected_uid)
    fd = os.open(_NATIVE_ROOT_RECEIPT_NAME,
                 os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                 dir_fd=directory_fd)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != expected_uid
                or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) & 0o022
                or not 1 <= before.st_size <= 8192):
            raise verifier.HoldReleaseError("native Root-Restic receipt is not protected")
        raw = os.read(fd, 8193)
        after = os.fstat(fd)
        current = os.stat(_NATIVE_ROOT_RECEIPT_NAME, dir_fd=directory_fd,
                          follow_symlinks=False)
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                    info.st_ctime_ns, info.st_uid, info.st_mode, info.st_nlink)
        if (len(raw) != before.st_size or identity(before) != identity(after)
                or identity(after) != identity(current)):
            raise verifier.HoldReleaseError("native Root-Restic receipt changed during read")
        return raw
    finally:
        os.close(fd)


def read_native_root_receipt() -> bytes:
    """Read only the existing root-owned native producer output.

    No caller-controlled path, owner or environment override. Every
    ancestor and the original file must remain root-owned and protected.
    The receipt contents still need the exact native source validator.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with ExitStack() as stack:
            directory_fd = os.open("/", flags)
            stack.callback(os.close, directory_fd)
            verifier._check_directory(directory_fd, 0)
            for part in _NATIVE_ROOT_RECEIPT_DIR.parts[1:]:
                directory_fd = os.open(part, flags, dir_fd=directory_fd)
                stack.callback(os.close, directory_fd)
                verifier._check_directory(directory_fd, 0)
            return _read_protected_native_receipt(directory_fd, 0)
    except OSError as exc:
        raise verifier.HoldReleaseError("native Root-Restic receipt unavailable or unsafe") from exc


@contextmanager
def _regular_reader(directory_fd: int, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                 dir_fd=directory_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise verifier.HoldReleaseError("archive member is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream, before.st_size
        after = os.fstat(fd)
        before_identity = (before.st_dev, before.st_ino, before.st_size,
                           before.st_mtime_ns, before.st_ctime_ns)
        after_identity = (after.st_dev, after.st_ino, after.st_size,
                          after.st_mtime_ns, after.st_ctime_ns)
        if before_identity != after_identity:
            raise verifier.HoldReleaseError("archive member changed during read")
    finally:
        os.close(fd)


def _small_record(directory_fd: int, name: str) -> bytes:
    with _regular_reader(directory_fd, name) as (stream, size):
        if not 1 <= size <= 4096:
            raise verifier.HoldReleaseError("archive record size invalid")
        raw = stream.read(4097)
        if len(raw) != size:
            raise verifier.HoldReleaseError("archive record changed during read")
        return raw


def _archived_pull(directory_fd: int, stem: str, expected_digest: str) -> bytes:
    """Never use the mutable latest-pull pointer as historical evidence."""
    matched = None
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            if not (entry.name.startswith(stem + ".pulled-")
                    and entry.name.endswith(".receipt")):
                continue
            raw = _small_record(directory_fd, entry.name)
            if hashlib.sha256(raw).hexdigest() != expected_digest:
                continue
            if matched is not None:
                raise verifier.HoldReleaseError("archived pull identity is ambiguous")
            matched = raw
    if matched is None:
        raise verifier.HoldReleaseError("exact archived pull receipt absent")
    return matched


def _ciphertext_name(restic: dict, archive_root: Path) -> str:
    if restic.get("kind") != "commonthing.restic-artifact-restore.v2":
        raise verifier.HoldReleaseError("native Restic source record required")
    files = restic.get("restored_files")
    if not isinstance(files, list) or len(files) != 4:
        raise verifier.HoldReleaseError("native Restic artifact set is incomplete")
    names = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("archive_path"), str):
            raise verifier.HoldReleaseError("native Restic artifact path invalid")
        path = Path(item["archive_path"])
        if str(archive_root / path.name) != item["archive_path"]:
            raise verifier.HoldReleaseError("native Restic artifact outside archive")
        names.append(path.name)
    candidates = [name for name in names if len(name) <= 200 and ".." not in name
                  and re.fullmatch(r"weltgewebe-postgres-[A-Za-z0-9._-]+\.sql\.gz\.age", name)]
    if len(candidates) != 1:
        raise verifier.HoldReleaseError("native ciphertext identity missing or ambiguous")
    cipher = candidates[0]
    stem = cipher.removesuffix(".sql.gz.age")
    if set(names) != {cipher, "latest-pull.receipt", stem + ".age.sha256.manifest",
                      stem + ".sha256.manifest"}:
        raise verifier.HoldReleaseError("native Restic artifact identities disagree")
    return cipher


@contextmanager
def prepare_native_restore_source(archive_root: Path, restic_receipt: bytes, *,
                                  now: datetime | None = None):
    """Yield (private ciphertext path, original records, unprivileged source identity).

    The file exists only within this context. It contains exactly the bytes
    copied and hashed here, not a path that may follow a newer archive member.
    The original Restic record must be authenticated by the future caller.
    Neither a successful preparation nor matching hashes prove a PG restore.
    """
    if not archive_root.is_absolute() or ".." in archive_root.parts:
        raise verifier.HoldReleaseError("external recovery archive root is invalid")
    restic = verifier._decode_recovery_json(restic_receipt, 8192)
    cipher = _ciphertext_name(restic, archive_root)
    stem = cipher.removesuffix(".sql.gz.age")
    expected_pull = verifier._recovery_sha(restic.get("source_latest_age_pull_receipt_sha256"))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        try:
            archive_fd = os.open(archive_root, flags)
            stack.callback(os.close, archive_fd)
            receipts_fd = os.open("receipts", flags, dir_fd=archive_fd)
            stack.callback(os.close, receipts_fd)
            records = {
                "age_manifest": _small_record(archive_fd, stem + ".age.sha256.manifest"),
                "plaintext_manifest": _small_record(archive_fd, stem + ".sha256.manifest"),
                "pull_receipt": _archived_pull(receipts_fd, stem, expected_pull),
                "restic_receipt": restic_receipt,
            }
            identity = verifier.validate_native_recovery_source_records(
                **records, archive_root=archive_root, now=now,
            )
            size = verifier._recovery_bytes(verifier._recovery_kv(records["age_manifest"])["bytes"])
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="commonthing-restore-input-")))
            staged = temp / cipher
            digest = hashlib.sha256()
            count = 0
            with _regular_reader(archive_fd, cipher) as (stream, actual_size):
                if actual_size != size:
                    raise verifier.HoldReleaseError("archive ciphertext size mismatch")
                dest = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
                with os.fdopen(dest, "wb") as target:
                    while chunk := stream.read(min(1024 * 1024, size - count + 1)):
                        count += len(chunk)
                        if count > size:
                            raise verifier.HoldReleaseError("archive ciphertext grew during read")
                        digest.update(chunk)
                        target.write(chunk)
            if count != size or digest.hexdigest() != identity["ciphertext_sha256"]:
                raise verifier.HoldReleaseError("archive ciphertext digest mismatch")
        except OSError as exc:
            raise verifier.HoldReleaseError("native archive preparation unavailable") from exc
        yield staged, records, identity


# Keep the existing restore runner's pin, not a mutable image tag.
POSTGRES_IMAGE = "postgres:16.15@sha256:5db6dac2ef5dcff512f4f00a009c3c332b9f2f28f24277175bf3e4a3d02ef83a"
_RESTORE_PROOF_RUNNER = Path(__file__).resolve().with_name("postgres-restore-proof.sh")
_RESTORE_LABEL = "org.heimgewebe.commonthing.recovery-run"


def _container_command(args: list[str], env: dict[str, str], *,
                       cwd: Path, timeout: int = 20) -> bytes:
    result = subprocess.run(
        ["docker", *args], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=timeout,
    )
    return result.stdout


def _owned_restore_containers(run_id: str, env: dict[str, str], cwd: Path) -> list[str]:
    raw = _container_command(
        ["ps", "-a", "--no-trunc", "--filter", f"label={_RESTORE_LABEL}={run_id}",
         "--format", "{{.ID}}"], env, cwd=cwd,
    )
    ids = raw.decode("ascii").splitlines()
    if any(not re.fullmatch(r"[a-f0-9]{64}", item) for item in ids):
        raise verifier.HoldReleaseError("restore container inventory invalid")
    return ids


def _run_supervised_restore(root: Path, env: dict[str, str], backup: Path,
                            manifest: Path) -> None:
    """Reuse the existing import/proof helper and verify disposable cleanup.

    The protected service must additionally supervise its cgroup and remove
    its own dedicated engine's leftover containers after forced interruption.
    """
    run_id = uuid.uuid4().hex
    name = "weltgewebe-restore-proof-" + run_id
    try:
        raw = _container_command(
            ["create", "--name", name, "--label", f"{_RESTORE_LABEL}={run_id}",
             "--pull=never", "--network", "none",
             "--tmpfs", "/var/lib/postgresql/data:rw,nosuid,nodev,size=512m",
             "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
             "-e", "POSTGRES_DB=weltgewebe_restore_proof", POSTGRES_IMAGE],
            env, cwd=root, timeout=60,
        )
        cid = raw.decode("ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{64}", cid):
            raise verifier.HoldReleaseError("restore container ID invalid")
        if _owned_restore_containers(run_id, env, root) != [cid]:
            raise verifier.HoldReleaseError("restore container ownership mismatch")
        # Creation and start are separate: an ambiguous create timeout
        # must never be followed by a start of an unidentified container.
        _container_command(["start", cid], env, cwd=root, timeout=60)
        deadline = time.monotonic() + 60
        while True:
            try:
                _container_command(
                    ["exec", cid, "pg_isready", "-h", "127.0.0.1", "-U", "postgres",
                     "-d", "weltgewebe_restore_proof"], env, cwd=root, timeout=5,
                )
                break
            except subprocess.CalledProcessError:
                if time.monotonic() >= deadline:
                    raise verifier.HoldReleaseError("disposable PostgreSQL not ready") from None
                time.sleep(1)
        restore_env = {
            **env, "BACKUP_FILE": str(backup), "BACKUP_MANIFEST": str(manifest),
            "RESTORE_POSTGRES_CONTAINER": name,
        }
        with subprocess.Popen(
            ["bash", str(_RESTORE_PROOF_RUNNER)], cwd=root, env=restore_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        ) as process:
            try:
                if process.wait(timeout=300):
                    raise verifier.HoldReleaseError("isolated PostgreSQL import failed")
            except BaseException:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                raise
    finally:
        # The random label binds cleanup even if create failed before returning
        # its ID. A late daemon-side create could still appear after this
        # inventory, but no start was requested for that unknown ID.
        # The dedicated service must sweep such leftovers before another run.
        for cid in _owned_restore_containers(run_id, env, root):
            _container_command(["rm", "-f", cid], env, cwd=root)
        if _owned_restore_containers(run_id, env, root):
            raise verifier.HoldReleaseError("restore container cleanup not verified")


def restore_verified_plaintext(
    plaintext: Path, records: dict[str, bytes], *, archive_root: Path,
    now: datetime | None = None,
) -> dict[str, object]:
    """Run the existing disposable restore on one exact supplied plaintext.

    The caller owns the separately authorized decryption step and its
    provenance. This function deliberately does not emit a signed producer
    record, claim decryption, or authorize a release. It runs only with a
    private single-backup directory, a pinned image and the existing
    network-none PostgreSQL helper. The caller must supervise the runtime
    and handle any interrupted container lifecycle.
    """
    identity = verifier.validate_native_recovery_source_records(
        **records, archive_root=archive_root, now=now,
    )
    manifest = verifier._recovery_kv(records["plaintext_manifest"])
    expected_size = verifier._recovery_bytes(manifest["bytes"])
    name = manifest["file"]
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with tempfile.TemporaryDirectory(prefix="commonthing-pg-restore-") as directory:
        root = Path(directory)
        data = root / "input"
        proofs = root / "proofs"
        for path in (data, proofs):
            path.mkdir(mode=0o700)
        staged = data / name
        try:
            parent = os.open(plaintext.parent, flags)
            try:
                digest = hashlib.sha256()
                count = 0
                with _regular_reader(parent, plaintext.name) as (source, size):
                    if size != expected_size:
                        raise verifier.HoldReleaseError("restore plaintext size mismatch")
                    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
                    with os.fdopen(fd, "wb") as target:
                        while chunk := source.read(min(1024 * 1024, expected_size - count + 1)):
                            count += len(chunk)
                            if count > expected_size:
                                raise verifier.HoldReleaseError("restore plaintext grew during read")
                            digest.update(chunk)
                            target.write(chunk)
            finally:
                os.close(parent)
            if count != expected_size or digest.hexdigest() != identity["plaintext_sha256"]:
                raise verifier.HoldReleaseError("restore plaintext digest mismatch")
            manifest_path = data / (name.removesuffix(".sql.gz") + ".sha256.manifest")
            fd = os.open(manifest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(records["plaintext_manifest"])
        except OSError as exc:
            raise verifier.HoldReleaseError("restore plaintext preparation unavailable") from exc

        # Do not inherit DATABASE_URL, container selectors, bypass flags,
        # Docker context/configuration or caller-controlled restore settings.
        env = {
            "PATH": "/run/current-system/sw/bin:/usr/bin:/bin",
            # Rootless Podman resolves its existing storage from the actual
            # account home, not a temporary HOME or caller-provided override.
            "HOME": pwd.getpwuid(os.getuid()).pw_dir,
            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
            "LC_ALL": "C", "DOCKER_HOST": "unix:///var/run/docker.sock",
            "BACKUP_DIR": str(data), "RESTORE_PROOF_DIR": str(proofs),
            "RESTORE_POSTGRES_IMAGE": POSTGRES_IMAGE,
        }
        started_at = datetime.now(timezone.utc).replace(microsecond=0)
        try:
            _run_supervised_restore(root, env, staged, manifest_path)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise verifier.HoldReleaseError("isolated PostgreSQL restore did not complete") from exc
        finished_at = datetime.now(timezone.utc)
        proof_name = name.removesuffix(".sql.gz") + ".restore-proof"
        try:
            proofs_fd = os.open(proofs, flags)
            try:
                proof = _small_record(proofs_fd, proof_name)
            finally:
                os.close(proofs_fd)
        except OSError as exc:
            raise verifier.HoldReleaseError("isolated PostgreSQL restore proof unavailable") from exc
        parsed = verifier._recovery_kv(proof)
        if set(parsed) != {"contract", "created_at", "backup_file",
                           "backup_sha256", "tables", "result"}:
            raise verifier.HoldReleaseError("isolated PostgreSQL restore proof field matrix invalid")
        verifier._recovery_fields(parsed, {
            "contract": "weltgewebe-postgres-restore-proof-v1",
            "backup_file": name, "backup_sha256": identity["plaintext_sha256"],
            "tables": verifier._EXTERNAL_TABLES, "result": "ok",
        })
        proof_at = verifier._recovery_stamp(parsed.get("created_at"))
        if not (max(started_at, verifier._recovery_stamp(identity["pull_completed_at"]))
                <= proof_at <= finished_at):
            raise verifier.HoldReleaseError("isolated PostgreSQL restore proof chronology invalid")
        return {
            "kind": "commonthing.prepared-plaintext-restore-observation.v1",
            "plaintext_sha256": identity["plaintext_sha256"],
            "pull_receipt_sha256": identity["pull_receipt_sha256"],
            "postgres_image": POSTGRES_IMAGE,
            "disposable_restore_proof": proof,
            "disposable_restore_proof_sha256": hashlib.sha256(proof).hexdigest(),
            "postgres_restore_verified": True,
            "decryption_provenance_verified": False,
            "release_authorized": False,
        }


def produce_unsigned_recovery_bundle(
    archive_root: Path, restic_receipt: bytes, *,
    age_binary: Path, identity_file: Path,
) -> dict[str, object]:
    """Decrypt the exact staged ciphertext and perform the real PG restore.

    This is a library entry point for a future credential-owning service,
    not a CLI or signing oracle. The service must pin the executable,
    authenticate the Root-Restic observation, supervise the complete
    container lifecycle and separately sign the exact bundle. Neither
    credentials nor plaintext are returned or persisted in the archive.
    """
    if not age_binary.is_absolute() or not identity_file.is_absolute():
        raise verifier.HoldReleaseError("recovery runtime paths must be absolute")
    with prepare_native_restore_source(archive_root, restic_receipt) as (
        ciphertext, records, identity,
    ):
        # The private directory is created by the source preparer; the
        # exact plaintext bytes are staged here only for this execution.
        plaintext = ciphertext.parent / ciphertext.name.removesuffix(".age")
        try:
            fd = os.open(plaintext, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "wb") as stream:
                subprocess.run(
                    [str(age_binary), "--decrypt", "--identity", str(identity_file),
                     str(ciphertext)],
                    stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.DEVNULL,
                    env={"PATH": "/run/current-system/sw/bin:/usr/bin:/bin",
                         "HOME": pwd.getpwuid(os.getuid()).pw_dir, "LC_ALL": "C"},
                    cwd=ciphertext.parent, check=True, timeout=120,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise verifier.HoldReleaseError("isolated age decryption failed") from exc
        observed = restore_verified_plaintext(
            plaintext, records, archive_root=archive_root,
        )
        proof = verifier._recovery_kv(observed["disposable_restore_proof"])
        postgres_receipt = {
            "kind": "commonthing.postgres-offhost-restore.v1", "result": "ok",
            "host": "heim-pc", "mode": "isolated-postgres16-network-none",
            "ciphertext": identity["ciphertext"],
            "ciphertext_sha256": identity["ciphertext_sha256"],
            "compressed_plaintext_sha256": observed["plaintext_sha256"],
            "required_tables": 6, "decrypted_by": "local-age-identity",
            "created_at": proof["created_at"],
            "pull_receipt_sha256": observed["pull_receipt_sha256"],
            "postgres_image_digest": POSTGRES_IMAGE.split("@", 1)[1],
            "disposable_restore_proof_sha256": observed["disposable_restore_proof_sha256"],
        }
        records["postgres_receipt"] = (
            "\n".join(f"{key}={value}" for key, value in postgres_receipt.items()) + "\n"
        ).encode("utf-8")
        evidence = verifier.validate_external_recovery_records(
            **records, archive_root=archive_root,
        )
        bundle = {
            "schema_version": 1, "kind": "commonthing.external-recovery-evidence.v1",
            **{key: raw.decode("utf-8") for key, raw in records.items()},
        }
        return {
            "bundle": bundle, "evidence": evidence,
            "postgres_restore_verified": True,
            "age_decryption_performed": True,
            "decryption_provenance_verified": False,
            "source_authenticated": False,
            "release_authorized": False,
        }


def _require_service_credential(path: Path) -> None:
    # The protected service owns credential provisioning and parent paths.
    # This additional check rejects ordinary readable or replaceable files.
    if not path.is_absolute():
        raise verifier.HoldReleaseError("service credential path must be absolute")
    try:
        info = path.lstat()
    except OSError as exc:
        raise verifier.HoldReleaseError("service credential unavailable") from exc
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid not in (0, os.geteuid())
            or stat.S_IMODE(info.st_mode) & 0o077
            or not 1 <= info.st_size <= 16384):
        raise verifier.HoldReleaseError("service credential is not private")


def produce_signed_recovery_envelope(*, age_binary: Path, identity_file: Path,
                                     ssh_keygen: Path, signing_key: Path) -> bytes:
    """Create only evidence derived from this invocation's actual restore.

    No raw bundle, root receipt, archive path or namespace is accepted from a
    caller. The immutable service must supply both protected credentials and
    pinned executables; the library itself cannot establish service authority.
    """
    _require_service_credential(identity_file)
    _require_service_credential(signing_key)
    if not ssh_keygen.is_absolute():
        raise verifier.HoldReleaseError("signer binary path must be absolute")
    original = read_native_root_receipt()
    observed = produce_unsigned_recovery_bundle(
        verifier._EXTERNAL_ARCHIVE_ROOT, original,
        age_binary=age_binary, identity_file=identity_file,
    )
    if (observed["age_decryption_performed"] is not True
            or observed["postgres_restore_verified"] is not True
            or observed["release_authorized"] is not False
            or observed["bundle"]["restic_receipt"].encode("utf-8") != original
            or read_native_root_receipt() != original):
        raise verifier.HoldReleaseError("native source changed before signing")
    bundle = json.dumps(observed["bundle"], sort_keys=True, separators=(",", ":"))
    raw = bundle.encode("utf-8")
    verifier._validate_recovery_bundle(
        observed["bundle"], archive_root=verifier._EXTERNAL_ARCHIVE_ROOT, now=None,
    )
    if len(raw) > verifier._RECOVERY_BUNDLE_MAX_BYTES:
        raise verifier.HoldReleaseError("recovery bundle too large")
    try:
        result = subprocess.run(
            [str(ssh_keygen), "-Y", "sign", "-f", str(signing_key),
             "-n", verifier._RECOVERY_NAMESPACE],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=15, env={"PATH": "/run/current-system/sw/bin:/usr/bin:/bin",
                                        "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise verifier.HoldReleaseError("recovery signing failed") from exc
    signature = result.stdout
    if (not 1 <= len(signature) <= 16384
            or not signature.startswith(b"-----BEGIN SSH SIGNATURE-----\n")
            or not signature.endswith(b"-----END SSH SIGNATURE-----\n")):
        raise verifier.HoldReleaseError("recovery signer output invalid")
    try:
        signature_text = signature.decode("ascii")
    except UnicodeDecodeError as exc:
        raise verifier.HoldReleaseError("recovery signer output invalid") from exc
    if read_native_root_receipt() != original:
        raise verifier.HoldReleaseError("native source changed during signing")
    return json.dumps({
        "schema_version": 1, "kind": verifier._SIGNED_RECOVERY_KIND,
        "bundle": bundle, "signature": signature_text,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
