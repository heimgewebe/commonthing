"""Prepare the exact encrypted input of a native Restic recovery observation.

This module is a preparation library, not a trusted producer or a release
authority. Its caller must authenticate the root observation, perform an actual
isolated PostgreSQL restore and validate that result. No decryption, signing,
transport or production mutation is performed here.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from contextlib import contextmanager, ExitStack
from datetime import datetime
from pathlib import Path

import verify_production_hold_release as verifier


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
