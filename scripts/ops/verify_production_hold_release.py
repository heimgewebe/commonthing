#!/usr/bin/env python3
"""Fail-closed exact authorization and opt-in routine admission for production.

The root-owned authorization binds the exact source/OCI release to genuine
backup and restored-offhost evidence. Privacy and alert operations are monitored
separately; extra acknowledgment hashes do not block a working deployment.
Digest references alone are not independent recovery proofs.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

KIND = "weltgewebe.production-hold-release.v1"
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
REQUIRED_RECEIPTS = (
    "offhost_age_recovery_sha256",
    "restic_authority_sha256",
)
# Existing root authorizations with older operational receipts remain valid.
# New releases need actual recovery instead of five independent sign-off gates.
OPTIONAL_RECEIPTS = (
    "privacy_acceptance_sha256",
    "alarm_delivery_sha256",
    "human_acknowledgement_sha256",
)
RECEIPTS = REQUIRED_RECEIPTS + OPTIONAL_RECEIPTS
FIELDS = frozenset({
    "schema_version", "kind", "environment", "decision", "commit",
    "schaubild_image_digest", "authorized_by", "approved_at",
    "routine_web_releases", "routine_schaubild_releases", "routine_backend_releases", *RECEIPTS,
})
REQUIRED_FIELDS = FIELDS - frozenset((*OPTIONAL_RECEIPTS, "routine_web_releases", "routine_schaubild_releases", "routine_backend_releases"))
HOLD_ROOT = Path("/etc")
ROUTINE_FILE = "production-routine-release.json"
LEGACY_ROUTINE_KIND = "weltgewebe.production-routine-release.v1"
ROUTINE_KIND = "weltgewebe.production-routine-release.v2"
RENDERER_ROUTINE_KIND = "weltgewebe.production-routine-release.v3"
LEGACY_ROUTINE_FIELDS = frozenset({
    "kind", "schema_version", "grant_sha256", "commit",
    "schaubild_image_digest", "ci_run_id", "admitted_at",
})
ROUTINE_RECOVERY_FIELDS = frozenset({
    "recovery_bundle_sha256", "local_backup_manifest_sha256",
    "local_restore_proof_sha256",
})
ROUTINE_FIELDS = LEGACY_ROUTINE_FIELDS | ROUTINE_RECOVERY_FIELDS | {
    "ci_run_attempt", "required_gate_job_id",
}


class HoldReleaseError(ValueError):
    """Absent, unsafe, malformed or nonmatching release authorization."""


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise HoldReleaseError("duplicate authorization JSON key")
        result[key] = value
    return result


def _check_directory(fd: int, uid: int) -> None:
    mode = os.fstat(fd)
    if (not stat.S_ISDIR(mode.st_mode) or mode.st_uid != uid
            or (stat.S_IMODE(mode.st_mode) & 0o022)):
        raise HoldReleaseError("authorization directory is not securely owned")


def _read_protected_json(root: Path, filename: str, expected_uid: int, *,
                         missing_ok: bool = False, max_bytes: int = 4096) -> dict[str, object] | None:
    """Read a single root-controlled JSON object without following links."""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    dir_flags = flags | os.O_DIRECTORY
    root_fd = -1
    parent_fd = -1
    file_fd = -1
    try:
        root_fd = os.open(root, dir_flags)
        _check_directory(root_fd, expected_uid)
        parent_fd = os.open("weltgewebe", dir_flags, dir_fd=root_fd)
        _check_directory(parent_fd, expected_uid)
        file_fd = os.open(filename, flags, dir_fd=parent_fd)
        before = os.fstat(file_fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != expected_uid
                or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
                or not (1 <= before.st_size <= max_bytes)):
            raise HoldReleaseError("authorization must be an owner-only regular file")
        raw = os.read(file_fd, max_bytes + 1)
        after = os.fstat(file_fd)
        if (len(raw) != before.st_size or len(raw) > max_bytes or
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            raise HoldReleaseError("authorization changed during read")
    except FileNotFoundError:
        if missing_ok:
            return None
        raise HoldReleaseError("production HOLD authorization absent") from None
    except OSError as exc:
        raise HoldReleaseError("production HOLD authorization absent or unsafe") from exc
    finally:
        for fd in (file_fd, parent_fd, root_fd):
            if fd >= 0:
                os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HoldReleaseError("authorization JSON is invalid") from exc
    if not isinstance(data, dict):
        raise HoldReleaseError("authorization JSON is not an object")
    return data


def read_authorization(
    root: Path = HOLD_ROOT, *, expected_uid: int = 0,
    expected_commit: str | None = None, expected_image: str | None = None,
) -> dict[str, object]:
    """Open /etc/weltgewebe/production-hold-release.json without following links.

    The root/owner parameter is private to direct unit tests; the CLI has no
    path or uid override and always uses /etc and uid 0.
    """
    if expected_commit is not None and not SHA40.fullmatch(expected_commit):
        raise HoldReleaseError("expected commit must be a complete lowercase SHA")
    if expected_image is not None and not DIGEST.fullmatch(expected_image):
        raise HoldReleaseError("expected image digest must be an immutable SHA-256")

    data = _read_protected_json(root, "production-hold-release.json", expected_uid)
    assert data is not None
    if (not isinstance(data, dict) or not REQUIRED_FIELDS <= data.keys()
            or not data.keys() <= FIELDS):
        raise HoldReleaseError("authorization field matrix is incomplete or unexpected")
    if (type(data["schema_version"]) is not int or data["schema_version"] != 1
            or data["kind"] != KIND or data["environment"] != "production"
            or data["decision"] != "release"):
        raise HoldReleaseError("production HOLD is not explicitly released")
    for opt_in in ("routine_web_releases", "routine_schaubild_releases", "routine_backend_releases"):
        if opt_in in data and type(data[opt_in]) is not bool:
            raise HoldReleaseError(f"{opt_in} opt-in must be boolean")
    if data.get("routine_schaubild_releases") is True and data.get("routine_web_releases") is not True:
        raise HoldReleaseError("Schaubild routine opt-in requires the routine web grant")
    if data.get("routine_backend_releases") is True and data.get("routine_web_releases") is not True:
        raise HoldReleaseError("backend routine opt-in requires the routine web grant")
    commit = data["commit"]
    if not isinstance(commit, str) or not SHA40.fullmatch(commit):
        raise HoldReleaseError("approved commit is invalid")
    if expected_commit is not None and commit != expected_commit:
        raise HoldReleaseError("requested commit differs from approved release")
    image = data["schaubild_image_digest"]
    if not isinstance(image, str) or not DIGEST.fullmatch(image):
        raise HoldReleaseError("approved OCI digest is invalid")
    if expected_image is not None and image != expected_image:
        raise HoldReleaseError("Schaubild OCI digest differs from approved release")
    for name in RECEIPTS:
        if name not in data:
            continue
        value = data[name]
        if not isinstance(value, str) or not SHA256.fullmatch(value):
            raise HoldReleaseError(f"release receipt invalid: {name}")
    who = data["authorized_by"]
    if not isinstance(who, str) or not re.fullmatch(r"[A-Za-z0-9_.@:-]{2,128}", who):
        raise HoldReleaseError("release authorizer is not identified")
    approved_at = data["approved_at"]
    if not isinstance(approved_at, str):
        raise HoldReleaseError("release authorization timestamp missing")
    try:
        parsed = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HoldReleaseError("release authorization timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HoldReleaseError("release authorization timestamp lacks timezone")
    return data


LOCK_SOURCE_PATH = "infra/schauwerk-editor/release-lock.json"
LOCK_SOURCE_FIELDS = frozenset({
    "schema_version", "source_repository", "source_commit",
    "image_repository", "image_digest", "public_base_path",
})


def read_locked_image_identity(
    source_repository: Path, commit: str, *, expected_uid: int = 0,
) -> dict[str, str]:
    """Read the exact Git object, not a mutable worktree or caller-supplied digest.

    The commit object must already exist locally. The production reconciler
    may fetch immutable objects without updating any remote-tracking refs,
    but only after the root HOLD authorizes the exact remote commit.
    """
    if not SHA40.fullmatch(commit):
        raise HoldReleaseError("source commit must be an exact lowercase SHA")
    repository = Path(source_repository)
    if not repository.is_absolute():
        raise HoldReleaseError("source repository must be an absolute directory")
    try:
        info = repository.lstat()
    except OSError as exc:
        raise HoldReleaseError("source repository is unavailable") from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != expected_uid
            or stat.S_IMODE(info.st_mode) & 0o022):
        raise HoldReleaseError("source repository is not securely owned")

    # Never consult inherited Git aliases, replacements, a user config or
    # Git environment overrides while opening a root-authorized commit.
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith("GIT_")
    }
    environment.update({
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    })
    source = f"{commit}:{LOCK_SOURCE_PATH}"
    command = ["git", "--no-optional-locks", "-C", str(repository)]
    # A trusted repo directory alone is insufficient: objects/info/alternates
    # can redirect object lookups to a writable store without a SHA collision.
    # Verify every effective on-disk object entry before reading release bytes.
    try:
        common_output = subprocess.run(
            [*command, "rev-parse", "--git-common-dir"],
            check=False, capture_output=True, text=True, timeout=20,
            env=environment,
        )
        if common_output.returncode != 0 or not common_output.stdout.strip():
            raise HoldReleaseError("Git common object directory is unavailable")
        common_dir = Path(common_output.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = repository / common_dir
        common_dir = common_dir.resolve(strict=True)
        common_mode = common_dir.stat()
        if (not stat.S_ISDIR(common_mode.st_mode)
                or common_mode.st_uid != expected_uid
                or stat.S_IMODE(common_mode.st_mode) & 0o022):
            raise HoldReleaseError("Git common object directory is not securely owned")
        objects = common_dir / "objects"
        if not objects.is_dir() or objects.is_symlink():
            raise HoldReleaseError("Git object directory is missing or redirected")
        alternates = objects / "info" / "alternates"
        if alternates.exists() or alternates.is_symlink():
            raise HoldReleaseError("Git alternate object stores are forbidden")

        def walk_error(error: OSError) -> None:
            raise HoldReleaseError("Git object store traversal failed") from error

        for directory, subdirs, files in os.walk(
            objects, followlinks=False, onerror=walk_error,
        ):
            for name in (*subdirs, *files):
                entry = Path(directory) / name
                metadata = entry.lstat()
                if (stat.S_ISLNK(metadata.st_mode)
                        or metadata.st_uid != expected_uid
                        or stat.S_IMODE(metadata.st_mode) & 0o022):
                    raise HoldReleaseError("Git object store contains an untrusted entry")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HoldReleaseError("Git object store inspection failed") from exc
    try:
        size = subprocess.run(
            [*command, "cat-file", "-s", source],
            check=False, capture_output=True, text=True, timeout=20,
            env=environment,
        )
        if size.returncode != 0:
            raise HoldReleaseError("source commit lock is unavailable")
        try:
            blob_size = int(size.stdout.strip())
        except ValueError as exc:
            raise HoldReleaseError("source commit lock size is invalid") from exc
        if not 1 <= blob_size <= 4096:
            raise HoldReleaseError("source commit lock exceeds admission budget")
        result = subprocess.run(
            [*command, "show", source],
            check=False, capture_output=True, timeout=20, env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HoldReleaseError("source commit lock inspection failed") from exc
    if result.returncode != 0 or len(result.stdout) != blob_size:
        raise HoldReleaseError("source commit lock bytes could not be verified")
    try:
        record = json.loads(
            result.stdout.decode("utf-8"), object_pairs_hook=_unique_pairs,
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HoldReleaseError("source commit lock JSON is invalid") from exc
    if not isinstance(record, dict) or set(record) != LOCK_SOURCE_FIELDS:
        raise HoldReleaseError("source commit lock fields are invalid")
    if (record["schema_version"] != "weltgewebe-schauwerk-runtime-lock.v1"
            or record["source_repository"] != "heimgewebe/schauwerk"
            or record["image_repository"] != "ghcr.io/heimgewebe/schauwerk-schaubild"
            or record["public_base_path"] != "/schaubild"
            or not isinstance(record["source_commit"], str)
            or not SHA40.fullmatch(record["source_commit"])):
        raise HoldReleaseError("source commit lock identity is invalid")
    digest = record["image_digest"]
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise HoldReleaseError("source commit lock OCI digest is invalid")
    return record


def read_locked_image_digest(
    source_repository: Path, commit: str, *, expected_uid: int = 0,
) -> str:
    return read_locked_image_identity(source_repository, commit, expected_uid=expected_uid)["image_digest"]


def _grant_sha256(grant: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(
        grant, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def _valid_renderer_evidence(proof: object, commit: object, digest: object) -> bool:
    if not isinstance(proof, dict) or set(proof) != {
        "consumer_commit", "source_commit", "image_digest", "manifest_digest",
        "config_digest", "platform", "producer_run_id", "producer_run_attempt",
        "build_smoke_job_id", "publish_job_id", "release_authorized",
    }:
        return False
    return (proof["consumer_commit"] == commit and proof["image_digest"] == digest
            and isinstance(proof["source_commit"], str) and SHA40.fullmatch(proof["source_commit"]) is not None
            and all(isinstance(proof[k], str) and DIGEST.fullmatch(proof[k])
                    for k in ("manifest_digest", "config_digest"))
            and proof["platform"] == "linux/amd64"
            and proof["release_authorized"] is False
            and all(type(proof[k]) is int and proof[k] > 0
                    for k in ("producer_run_id", "producer_run_attempt", "build_smoke_job_id", "publish_job_id")))


def _routine_receipt(root: Path, grant: dict[str, object],
                     expected_uid: int) -> dict[str, object] | None:
    receipt = _read_protected_json(root, ROUTINE_FILE, expected_uid, missing_ok=True)
    if receipt is None:
        return None
    legacy = (set(receipt) == LEGACY_ROUTINE_FIELDS
              and type(receipt["schema_version"]) is int
              and receipt["schema_version"] == 1
              and receipt["kind"] == LEGACY_ROUTINE_KIND)
    renderer = (set(receipt) == ROUTINE_FIELDS | {"schaubild_release_evidence"}
                and type(receipt["schema_version"]) is int
                and receipt["schema_version"] == 3
                and receipt["kind"] == RENDERER_ROUTINE_KIND
                and _valid_renderer_evidence(receipt["schaubild_release_evidence"],
                                             receipt["commit"], receipt["schaubild_image_digest"]))
    current = (((set(receipt) == ROUTINE_FIELDS
                 and type(receipt["schema_version"]) is int
                 and receipt["schema_version"] == 2
                 and receipt["kind"] == ROUTINE_KIND) or renderer)
               and all(type(receipt[key]) is int and receipt[key] > 0
                       for key in ("ci_run_attempt", "required_gate_job_id"))
               and all(isinstance(receipt[key], str) and SHA256.fullmatch(receipt[key])
                       for key in ROUTINE_RECOVERY_FIELDS))
    if (not (legacy or current)
            or not isinstance(receipt["grant_sha256"], str)
            or not SHA256.fullmatch(receipt["grant_sha256"])
            or not isinstance(receipt["commit"], str)
            or not SHA40.fullmatch(receipt["commit"])
            or not isinstance(receipt["schaubild_image_digest"], str)
            or not DIGEST.fullmatch(receipt["schaubild_image_digest"])
            or type(receipt["ci_run_id"]) is not int or receipt["ci_run_id"] <= 0
            or not isinstance(receipt["admitted_at"], str)):
        raise HoldReleaseError("routine release receipt is malformed")
    try:
        admitted_at = datetime.fromisoformat(receipt["admitted_at"])
        if admitted_at.tzinfo is None or admitted_at.utcoffset() is None:
            raise ValueError("timezone missing")
    except ValueError as exc:
        raise HoldReleaseError("routine admission timestamp invalid") from exc
    if (receipt["grant_sha256"] != _grant_sha256(grant)
            or (renderer and (grant.get("routine_schaubild_releases") is not True
                              or receipt["schaubild_image_digest"] == grant["schaubild_image_digest"]))
            or (not renderer and receipt["schaubild_image_digest"] != grant["schaubild_image_digest"])):
        return None  # changing the operator decision invalidates every previous admission
    return receipt


def read_effective_authorization(
    root: Path = HOLD_ROOT, *, expected_uid: int = 0,
    expected_commit: str | None = None, expected_image: str | None = None,
) -> dict[str, object]:
    """Exact manual approval or exact derived approval under a live root grant."""
    grant = read_authorization(root, expected_uid=expected_uid)
    if expected_commit is None or expected_commit == grant["commit"]:
        if expected_image is not None and expected_image != grant["schaubild_image_digest"]:
            raise HoldReleaseError("Schaubild OCI digest differs from approved release")
        return grant
    if not SHA40.fullmatch(expected_commit) or grant.get("routine_web_releases") is not True:
        raise HoldReleaseError("requested commit differs from approved release")
    receipt = _routine_receipt(root, grant, expected_uid)
    if (receipt is None or receipt["commit"] != expected_commit
            or receipt["schema_version"] not in (2, 3)):
        # V1 is historical ancestry evidence only; it cannot bypass the
        # new independent recovery and exact CI-attempt admission contract.
        raise HoldReleaseError("requested commit has no exact current routine admission")
    if expected_image is not None and expected_image != receipt["schaubild_image_digest"]:
        raise HoldReleaseError("Schaubild OCI digest differs from approved release")
    return {**grant, "commit": expected_commit,
            "schaubild_image_digest": receipt["schaubild_image_digest"]}


def _routine_git(repository: Path, *args: str) -> bytes:
    # read_locked_image_digest has already checked the root-owned object store.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repository), *args],
            capture_output=True, check=False, timeout=20, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HoldReleaseError("routine source inspection unavailable") from exc
    if result.returncode != 0:
        raise HoldReleaseError("routine source is not a verified descendant")
    return result.stdout


# Initial routine scope deliberately matches the existing synthetic circle,
# session and migration proof, plus bounded read-only health/meta routes.
# Changes to shared persistence, worker, auth, dependencies or external
# delivery still require an exact exceptional release.
ROUTINE_BACKEND_SOURCE = frozenset({
    b"apps/api/src/routes/circles.rs",
    b"apps/api/src/routes/personal_events.rs",
    b"apps/api/src/routes/health.rs",
    b"apps/api/src/routes/meta.rs",
})


def _routine_source_projection(repository: Path, grant: dict[str, object], target: str,
                               *, expected_uid: int = 0) -> tuple[str, bool]:
    backend_changed = False
    anchor = str(grant["commit"])
    if not SHA40.fullmatch(target) or target == anchor:
        raise HoldReleaseError("routine target must be a new full commit")
    anchor_lock = read_locked_image_identity(repository, anchor, expected_uid=expected_uid)
    target_lock = read_locked_image_identity(repository, target, expected_uid=expected_uid)
    if anchor_lock["image_digest"] != grant["schaubild_image_digest"]:
        raise HoldReleaseError("routine anchor differs from approved Schaubild identity")
    changed_renderer = target_lock["image_digest"] != anchor_lock["image_digest"]
    if changed_renderer and grant.get("routine_schaubild_releases") is not True:
        raise HoldReleaseError("routine release changes the approved Schaubild identity")
    if not changed_renderer and target_lock != anchor_lock:
        raise HoldReleaseError("routine release changes Schaubild source without a new image")
    _routine_git(repository, "merge-base", "--is-ancestor", anchor, target)
    raw = _routine_git(repository, "diff", "--raw", "-z", "--no-renames",
                       "--no-ext-diff", "--no-textconv", anchor, target, "--")
    entries = raw.split(b"\0")
    if entries[-1] != b"" or len(entries) % 2 != 1:
        raise HoldReleaseError("routine release has no unambiguous changed file set")
    for metadata, path in zip(entries[0:-1:2], entries[1:-1:2], strict=True):
        fields = metadata.split()
        if (len(fields) != 5 or fields[0] not in (b":000000", b":100644")
                or fields[1] not in (b"000000", b"100644") or fields[4] not in (b"A", b"D", b"M")):
            raise HoldReleaseError("routine release contains a non-regular file change")
        if (path.startswith((b"apps/web/src/lib/auth/", b"apps/web/src/routes/auth/",
                             b"apps/web/src/routes/login/", b"apps/web/src/routes/_dev/auth/"))
                or path in (b"apps/web/src/hooks.client.ts", b"apps/web/src/service-worker.ts",
                            b"apps/web/src/lib/components/TopBarAuth.svelte",
                            b"apps/web/src/lib/components/topBarAuthState.ts",
                            b"apps/web/src/lib/components/TopBar.svelte")):
            raise HoldReleaseError("routine release changes authentication-sensitive code")
        backend_path = path in ROUTINE_BACKEND_SOURCE or path.startswith(b"apps/api/tests/")
        backend_opt_in = grant.get("routine_backend_releases") is True
        if not (path.startswith((b"apps/web/src/", b"apps/web/tests/"))
                # The policy is copied into the API runtime image; the legacy
                # web-only grant may retain its previous scope, but backend opt-in
                # cannot classify a changed policy as an unproved UI-only release.
                or (not backend_opt_in and path == b"policies/performance.v1.json")
                or (changed_renderer and path == LOCK_SOURCE_PATH.encode())
                or (backend_opt_in and (backend_path or
                    (path.startswith(b"docs/") and path.endswith(b".md"))))):
            raise HoldReleaseError("routine release changes a non-UI path; exact approval required")
        backend_changed = backend_changed or backend_path
    return target_lock["image_digest"], backend_changed


def verify_routine_source(repository: Path, grant: dict[str, object], target: str,
                          *, expected_uid: int = 0) -> str:
    return _routine_source_projection(repository, grant, target, expected_uid=expected_uid)[0]


def routine_backend_guard_active(target: str, *, root: Path = HOLD_ROOT,
                                 expected_uid: int = 0) -> bool:
    grant = read_authorization(root, expected_uid=expected_uid)
    return target != grant["commit"] and grant.get("routine_backend_releases") is True


def verify_routine_backend_transition(
    repository: Path, target: str, baseline: object, *, root: Path = HOLD_ROOT,
    expected_uid: int = 0,
) -> str:
    """Return the mandatory exact image ID for an opted-in routine transition.

    Admission only permits preparation. The locked reconciler must supply its
    freshly verified previous release and retained archive, never the last
    admitted target. Both the reconciler and deploy helper call this function;
    the latter additionally validates the live IDs and exact deployment intent.
    No extra receipt or durable authority is created here.
    """
    grant = read_authorization(root, expected_uid=expected_uid)
    if target == grant["commit"] or grant.get("routine_backend_releases") is not True:
        return ""
    read_effective_authorization(root, expected_uid=expected_uid, expected_commit=target)
    verify_routine_source(repository, grant, target, expected_uid=expected_uid)
    if not isinstance(baseline, dict):
        raise HoldReleaseError("routine backend-enabled release requires a verified live baseline")
    base = baseline.get("commit")
    archive = baseline.get("archive")
    archive_hash = baseline.get("web_artifact_sha256")
    if (not isinstance(base, str) or not SHA40.fullmatch(base) or base == target
            or not isinstance(archive, str) or "/" in archive or not archive
            or not isinstance(archive_hash, str) or not SHA256.fullmatch(archive_hash)):
        raise HoldReleaseError("routine backend-enabled release lacks exact rollback baseline")
    anchor = str(grant["commit"])
    _routine_git(repository, "merge-base", "--is-ancestor", anchor, base)
    base_image = read_locked_image_digest(repository, base, expected_uid=expected_uid)
    # Inspect the actual live-to-target delta as well as cumulative grant scope.
    # This catches a backend revert to the grant anchor's content and avoids
    # forcing a new backend proof for every later frontend/renderer-only change.
    target_image, changed = _routine_source_projection(
        repository, {**grant, "commit": base, "schaubild_image_digest": base_image},
        target, expected_uid=expected_uid,
    )
    if not changed:
        return ""
    if target_image != base_image:
        raise HoldReleaseError("routine backend and renderer changes require separate releases")
    proof = baseline.get("backend_compatibility")
    runtime = baseline.get("runtime")
    image_id = re.compile(r"sha256:[0-9a-f]{64}\Z")
    if (not isinstance(proof, dict)
            or set(proof) != {"target_commit", "base_image", "target_image", "scope"}
            or proof["target_commit"] != target
            or proof["scope"] != "synthetic_circle_session_migration_compatibility"
            or any(not isinstance(proof[key], str) or not image_id.fullmatch(proof[key])
                   for key in ("base_image", "target_image"))
            or proof["base_image"] == proof["target_image"]
            or not isinstance(runtime, dict)
            or any(not isinstance(runtime.get(s), dict) or runtime[s].get("image") != proof["base_image"]
                   for s in ("api", "search-worker"))):
        raise HoldReleaseError("routine backend release requires exact successful compatibility proof")
    return proof["target_image"]



def inspect_standing_release_source(
    repository: Path, base: str, target: str, *, expected_uid: int = 0,
) -> dict[str, object]:
    """Project exceptional and unclassified change boundaries, not release authority.

    The caller must bind base to the independently verified last healthy
    deployment (not the last admitted target). Application-level data
    effects and compatibility cannot be established from filenames; a real
    compatibility/rollback proof and exact CI/OCI evidence remain necessary.
    """
    if not SHA40.fullmatch(base) or not SHA40.fullmatch(target) or base == target:
        raise HoldReleaseError("standing release requires distinct exact source commits")
    base_image = read_locked_image_digest(repository, base, expected_uid=expected_uid)
    target_image = read_locked_image_digest(repository, target, expected_uid=expected_uid)
    _routine_git(repository, "merge-base", "--is-ancestor", base, target)
    raw = _routine_git(repository, "diff", "--raw", "-z", "--no-renames",
                       "--no-ext-diff", "--no-textconv", base, target, "--")
    entries = raw.split(b"\0")
    if entries[-1] != b"" or len(entries) % 2 != 1:
        raise HoldReleaseError("standing release changed file set is ambiguous")

    boundaries: dict[str, list[str]] = {}

    def flag(kind: str, path: str) -> None:
        boundaries.setdefault(kind, []).append(path)

    seen: set[str] = set()
    for metadata, raw_path in zip(entries[0:-1:2], entries[1:-1:2], strict=True):
        fields = metadata.split()
        if (len(fields) != 5
                or not re.fullmatch(rb":[0-7]{6}", fields[0])
                or not re.fullmatch(rb"[0-7]{6}", fields[1])
                or fields[4] not in (b"A", b"D", b"M", b"T")):
            raise HoldReleaseError("standing release raw diff entry is invalid")
        try:
            path = raw_path.decode("utf-8")
        except UnicodeError as exc:
            raise HoldReleaseError("standing release path is not UTF-8") from exc
        if (not path or any(part in ("", ".", "..") for part in path.split("/"))
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or path in seen):
            raise HoldReleaseError("standing release path is ambiguous or invalid")
        seen.add(path)

        # Executable scripts, links, submodules and mode changes cannot be
        # silently equated with ordinary application source changes.
        if (fields[0] not in (b":000000", b":100644")
                or fields[1] not in (b"000000", b"100644")):
            flag("nonordinary-file-mode", path)
        known_boundary = False
        if path.startswith("apps/api/migrations/"):
            flag("database-migration", path)
            known_boundary = True
        if path.startswith("scripts/ops/"):
            flag("production-authority", path)
            known_boundary = True
        if (path.startswith((".github/", "scripts/preflight/"))
                or (path.startswith("scripts/ci/") and not path.startswith("scripts/ci/tests/"))):
            flag("ci-authority", path)
            known_boundary = True
        if ((path.startswith(("infra/", "runtime/", "platform/", "configs/"))
                and path != LOCK_SOURCE_PATH)
                or path in ("apps/api/Dockerfile", "apps/api/entrypoint.sh",
                            "apps/api/build.rs", "apps/web/Dockerfile",
                            "apps/web/Caddyfile.container", "apps/web/.npmrc")
                or path.startswith((".env", "apps/web/.env"))):
            flag("runtime-infrastructure", path)
            known_boundary = True
        # Unknown source paths must never become ordinary merely because
        # they were omitted from the list of known exceptional boundaries.
        # Ordinary application/dependency paths still need a separate
        # compatibility proof. This projection itself never authorizes.
        ordinary = (
            path.startswith(("apps/api/src/", "apps/api/tests/",
                             "apps/web/src/", "apps/web/tests/", "apps/web/static/",
                             "scripts/ci/tests/"))
            or (path.startswith("docs/") and path.endswith(".md"))
            or path in (LOCK_SOURCE_PATH, "Cargo.toml", "Cargo.lock",
                        "apps/api/Cargo.toml", "apps/api/Cargo.lock",
                        "apps/web/package.json", "apps/web/pnpm-lock.yaml",
                        "package.json", "pnpm-lock.yaml", "README.md",
                        "apps/api/README.md", "apps/web/README.md",
                        "policies/performance.v1.json")
        )
        if not known_boundary and not ordinary:
            flag("unclassified-source", path)

    return {
        "base_commit": base,
        "target_commit": target,
        "base_schaubild_image_digest": base_image,
        "target_schaubild_image_digest": target_image,
        "changed_path_count": len(seen),
        "exceptional_boundaries": sorted(boundaries),
        "boundary_paths": {kind: sorted(paths) for kind, paths in sorted(boundaries.items())},
        "application_compatibility_proof_required": True,
        "release_authorized": False,
    }



def select_latest_main_ci_run(payload: object, commit: str) -> dict:
    """Return the newest exact push run of the unchanged main CI workflow."""
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise HoldReleaseError("main CI response invalid")
    runs = payload["workflow_runs"]
    exact = [
        run for run in runs if isinstance(run, dict)
        and run.get("head_sha") == commit and run.get("head_branch") == "main"
        and run.get("event") == "push" and run.get("path") == ".github/workflows/ci.yml"
        and isinstance(run.get("repository"), dict)
        and run["repository"].get("full_name") == "heimgewebe/commonthing"
        and isinstance(run.get("head_repository"), dict)
        and run["head_repository"].get("full_name") == "heimgewebe/commonthing"
        and type(run.get("run_number")) is int and type(run.get("run_attempt")) is int
    ]
    if not exact:
        raise HoldReleaseError("exact main CI run missing")
    return max(exact, key=lambda run: (run["run_number"], run["run_attempt"]))


def _select_successful_main_ci_run(payload: object, commit: str) -> dict:
    latest = select_latest_main_ci_run(payload, commit)
    if (latest.get("status") != "completed" or latest.get("conclusion") != "success"
            or type(latest.get("id")) is not int or latest["id"] <= 0):
        raise HoldReleaseError("exact main CI has not succeeded")
    return latest


def select_main_ci_run(payload: object, commit: str) -> int:
    """Only a successful exact main CI run authorizes routine admission."""
    return _select_successful_main_ci_run(payload, commit)["id"]


def fetch_main_ci_runs(commit: str, *, token: str | None = None) -> object:
    if not SHA40.fullmatch(commit):
        raise HoldReleaseError("invalid main CI target")
    url = ("https://api.github.com/repos/heimgewebe/commonthing/actions/workflows/ci.yml/runs"
           f"?head_sha={commit}&branch=main&event=push&per_page=5")
    headers = {
        "Accept": "application/vnd.github+json", "User-Agent": "commonthing-production-reconciler",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise HoldReleaseError("main CI response exceeds budget")
        payload = json.loads(raw)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise HoldReleaseError("main CI evidence unavailable") from exc
    return payload


def select_required_main_ci_job(payload: object, commit: str,
                                run_id: int, attempt: int) -> int:
    """Verify the required gate in the exact workflow attempt, not a prior run."""
    if (not SHA40.fullmatch(commit) or type(run_id) is not int or run_id <= 0
            or type(attempt) is not int or attempt <= 0
            or not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list)
            or type(payload.get("total_count")) is not int
            or not 1 <= payload["total_count"] <= 100
            or payload["total_count"] != len(payload["jobs"])):
        raise HoldReleaseError("exact main CI jobs response is incomplete or invalid")
    matches = [
        job for job in payload["jobs"]
        if isinstance(job, dict) and job.get("name") == "Required merge gate"
    ]
    if len(matches) != 1:
        raise HoldReleaseError("exact main required merge gate missing or ambiguous")
    gate = matches[0]
    if (gate.get("head_sha") != commit
            or type(gate.get("run_id")) is not int or gate["run_id"] != run_id
            or type(gate.get("run_attempt")) is not int or gate["run_attempt"] != attempt
            or gate.get("status") != "completed" or gate.get("conclusion") != "success"
            or type(gate.get("id")) is not int or gate["id"] <= 0):
        raise HoldReleaseError("exact main required merge gate has not succeeded")
    return gate["id"]


def fetch_main_ci_jobs(run_id: int, attempt: int) -> object:
    if type(run_id) is not int or run_id <= 0 or type(attempt) is not int or attempt <= 0:
        raise HoldReleaseError("invalid main CI attempt identity")
    url = ("https://api.github.com/repos/heimgewebe/commonthing/actions/runs/"
           f"{run_id}/attempts/{attempt}/jobs?per_page=100")
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "commonthing-production-reconciler",
    })
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read(2_097_153)
        if len(raw) > 2_097_152:
            raise HoldReleaseError("main CI jobs evidence exceeds budget")
        return json.loads(raw, object_pairs_hook=_unique_pairs)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise HoldReleaseError("main CI jobs evidence unavailable") from exc


def verify_required_main_ci(commit: str) -> dict[str, int]:
    latest = _select_successful_main_ci_run(fetch_main_ci_runs(commit), commit)
    run_id = latest["id"]
    attempt = latest["run_attempt"]
    gate_id = select_required_main_ci_job(fetch_main_ci_jobs(run_id, attempt),
                                         commit, run_id, attempt)
    # A rerun may have started while fetching its predecessor's jobs.
    current = _select_successful_main_ci_run(fetch_main_ci_runs(commit), commit)
    if (current["id"], current["run_attempt"]) != (run_id, attempt):
        raise HoldReleaseError("exact main CI attempt changed during verification")
    return {"ci_run_id": run_id, "ci_run_attempt": attempt, "required_gate_job_id": gate_id}


# Read-only producer evidence: never changes the HOLD or registry.
_SCHAUWERK_REPO = "heimgewebe/schauwerk"
_SCHAUWERK_OCI = "heimgewebe/schauwerk-schaubild"
_OCI_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_OCI_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_OCI_CONFIG_TYPES = (
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
)
_OCI_ACCEPT = ", ".join((*_OCI_INDEX_TYPES, *_OCI_MANIFEST_TYPES))
_PUBLIC_EVIDENCE_MAX = 2 * 1024 * 1024


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise HoldReleaseError("producer evidence redirect must remain HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_public_release_bytes(url: str, *, accept: str = "application/json",
                               registry_token: str | None = None,
                               maximum: int = _PUBLIC_EVIDENCE_MAX) -> bytes:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise HoldReleaseError("producer evidence URL must use HTTPS")
    request = urllib.request.Request(url, headers={
        "Accept": accept, "User-Agent": "commonthing-production-reconciler",
        "Accept-Encoding": "identity",
    })
    if registry_token is not None:
        # Anonymous, repository-scoped read token; do not forward it to a
        # redirected blob-storage URL.
        if urllib.parse.urlsplit(url).netloc != "ghcr.io":
            raise HoldReleaseError("registry evidence token scope invalid")
        request.add_unredirected_header("Authorization", "Bearer " + registry_token)
    try:
        opener = urllib.request.build_opener(_HttpsOnlyRedirect())
        with opener.open(request, timeout=12) as response:
            raw = response.read(maximum + 1)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise HoldReleaseError("public producer evidence unavailable") from exc
    if not 1 <= len(raw) <= maximum:
        raise HoldReleaseError("public producer evidence exceeds size budget or is empty")
    return raw


def _release_json(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, ValueError) as exc:
        raise HoldReleaseError("public producer evidence JSON invalid") from exc
    if not isinstance(value, dict):
        raise HoldReleaseError("public producer evidence must be an object")
    return value


def _select_schaubild_publish_run(payload: dict, source_commit: str) -> dict:
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise HoldReleaseError("producer workflow response invalid")
    exact = [
        run for run in runs if isinstance(run, dict)
        and run.get("head_sha") == source_commit
        and run.get("head_branch") == "main"
        and run.get("event") == "workflow_dispatch"
        and run.get("path") == ".github/workflows/native-schaubild-image.yml"
        and all(isinstance(run.get(key), dict)
                and run[key].get("full_name") == _SCHAUWERK_REPO
                for key in ("repository", "head_repository"))
    ]
    if not exact:
        raise HoldReleaseError("exact Schaubild producer publish missing")
    # Never discard a matching run with an invalid identity and silently
    # select an older successful run: its ordering cannot be established.
    if any(not all(type(run.get(key)) is int and run[key] > 0
                   for key in ("id", "run_number", "run_attempt"))
           for run in exact):
        raise HoldReleaseError("exact Schaubild producer publish identity invalid")
    order = max((run["run_number"], run["run_attempt"]) for run in exact)
    newest = [run for run in exact if (run["run_number"], run["run_attempt"]) == order]
    if len(newest) != 1:
        raise HoldReleaseError("latest exact Schaubild producer publish ambiguous")
    latest = newest[0]
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise HoldReleaseError("latest exact Schaubild producer publish not successful")
    return latest


def _verify_schaubild_publish_jobs(payload: dict, source_commit: str,
                                  run_id: int, attempt: int) -> dict[str, int]:
    jobs = payload.get("jobs")
    count = payload.get("total_count")
    if (not isinstance(jobs, list) or type(count) is not int
            or not 1 <= count <= 100 or count != len(jobs)):
        raise HoldReleaseError("Schaubild producer jobs response incomplete")
    result = {}
    for name in ("build-smoke", "publish"):
        matches = [job for job in jobs if isinstance(job, dict) and job.get("name") == name]
        if len(matches) != 1:
            raise HoldReleaseError("Schaubild producer job missing or ambiguous: " + name)
        job = matches[0]
        if (job.get("head_sha") != source_commit
                or type(job.get("run_id")) is not int or job["run_id"] != run_id
                or type(job.get("run_attempt")) is not int or job["run_attempt"] != attempt
                or type(job.get("id")) is not int or job["id"] <= 0
                or job.get("status") != "completed" or job.get("conclusion") != "success"):
            raise HoldReleaseError("Schaubild producer job not successful: " + name)
        result[name] = job["id"]
    if len(set(result.values())) != 2:
        raise HoldReleaseError("Schaubild producer job identities ambiguous")
    return result


def _oci_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _oci_descriptor(value: object, media_types: tuple[str, ...]) -> tuple[str, int]:
    if (not isinstance(value, dict) or value.get("mediaType") not in media_types
            or not isinstance(value.get("digest"), str)
            or not DIGEST.fullmatch(value["digest"])
            or type(value.get("size")) is not int
            or not 1 <= value["size"] <= _PUBLIC_EVIDENCE_MAX):
        raise HoldReleaseError("Schaubild OCI descriptor invalid")
    return value["digest"], value["size"]


def _verify_schaubild_registry(source_commit: str, expected_digest: str) -> dict[str, str]:
    if not SHA40.fullmatch(source_commit) or not DIGEST.fullmatch(expected_digest):
        raise HoldReleaseError("Schaubild registry reference invalid")
    token_url = "https://ghcr.io/token?" + urllib.parse.urlencode({
        "service": "ghcr.io", "scope": "repository:" + _SCHAUWERK_OCI + ":pull",
    })
    token = _release_json(_read_public_release_bytes(token_url, maximum=65536)).get("token")
    if (not isinstance(token, str) or not 1 <= len(token) <= 16384
            or any(ord(char) < 33 or ord(char) > 126 for char in token)):
        raise HoldReleaseError("public registry read token invalid")
    registry = "https://ghcr.io/v2/" + _SCHAUWERK_OCI

    def manifest(reference: str, size: int | None = None) -> tuple[bytes, dict]:
        raw = _read_public_release_bytes(registry + "/manifests/" + reference,
                                         accept=_OCI_ACCEPT, registry_token=token)
        if ((DIGEST.fullmatch(reference) and _oci_digest(raw) != reference)
                or (size is not None and len(raw) != size)):
            raise HoldReleaseError("Schaubild OCI manifest bytes do not match descriptor")
        value = _release_json(raw)
        if type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 2:
            raise HoldReleaseError("Schaubild OCI manifest schema invalid")
        return raw, value

    tag_raw, _ = manifest(source_commit)
    exact_raw, image = manifest(expected_digest)
    if _oci_digest(tag_raw) != expected_digest or tag_raw != exact_raw:
        raise HoldReleaseError("Schaubild producer commit tag differs from locked digest")
    selected = expected_digest
    if image.get("mediaType") in _OCI_INDEX_TYPES:
        manifests = image.get("manifests")
        if not isinstance(manifests, list):
            raise HoldReleaseError("Schaubild OCI index invalid")
        matches = [
            item for item in manifests if isinstance(item, dict)
            and isinstance(item.get("platform"), dict)
            and item["platform"].get("os") == "linux"
            and item["platform"].get("architecture") == "amd64"
        ]
        if len(matches) != 1:
            raise HoldReleaseError("Schaubild OCI linux/amd64 image missing or ambiguous")
        selected, size = _oci_descriptor(matches[0], _OCI_MANIFEST_TYPES)
        _, image = manifest(selected, size)
    if image.get("mediaType") not in _OCI_MANIFEST_TYPES:
        raise HoldReleaseError("Schaubild OCI image manifest type invalid")
    config_digest, config_size = _oci_descriptor(image.get("config"), _OCI_CONFIG_TYPES)
    config_raw = _read_public_release_bytes(registry + "/blobs/" + config_digest,
                                            registry_token=token)
    if len(config_raw) != config_size or _oci_digest(config_raw) != config_digest:
        raise HoldReleaseError("Schaubild OCI config bytes do not match descriptor")
    config = _release_json(config_raw)
    labels = config.get("config")
    labels = labels.get("Labels") if isinstance(labels, dict) else None
    if (config.get("os") != "linux" or config.get("architecture") != "amd64"
            or not isinstance(labels, dict)
            or labels.get("org.opencontainers.image.source") != "https://github.com/" + _SCHAUWERK_REPO
            or labels.get("org.opencontainers.image.revision") != source_commit):
        raise HoldReleaseError("Schaubild OCI platform or source labels do not match lock")
    return {"manifest_digest": selected, "config_digest": config_digest}


def verify_standing_schaubild_release(repository: Path, target: str,
                                     *, expected_uid: int = 0) -> dict[str, object]:
    """Bind the exact consumer Git lock to real producer and immutable OCI bytes.

    This is release evidence only: no deployment, grant or recovery decision.
    """
    lock = read_locked_image_identity(repository, target, expected_uid=expected_uid)
    source_commit = lock["source_commit"]
    digest = lock["image_digest"]
    runs_url = (
        "https://api.github.com/repos/" + _SCHAUWERK_REPO
        + "/actions/workflows/native-schaubild-image.yml/runs?"
        + urllib.parse.urlencode({"head_sha": source_commit, "branch": "main",
                                  "event": "workflow_dispatch", "per_page": 10})
    )

    def latest() -> dict:
        return _select_schaubild_publish_run(_release_json(
            _read_public_release_bytes(runs_url, accept="application/vnd.github+json")
        ), source_commit)

    run = latest()
    run_id, attempt = run["id"], run["run_attempt"]
    jobs_url = (f"https://api.github.com/repos/{_SCHAUWERK_REPO}/actions/runs/"
                f"{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = _verify_schaubild_publish_jobs(_release_json(
        _read_public_release_bytes(jobs_url, accept="application/vnd.github+json")
    ), source_commit, run_id, attempt)
    registry = _verify_schaubild_registry(source_commit, digest)
    current = latest()
    if (current["id"], current["run_attempt"]) != (run_id, attempt):
        raise HoldReleaseError("Schaubild producer publish attempt changed during verification")
    return {
        "consumer_commit": target, "source_commit": source_commit,
        "image_digest": digest, **registry, "platform": "linux/amd64",
        "producer_run_id": run_id, "producer_run_attempt": attempt,
        "build_smoke_job_id": jobs["build-smoke"], "publish_job_id": jobs["publish"],
        "release_authorized": False,
    }


def verify_main_ci(commit: str) -> int:
    # Historical single-run projection; not sufficient for new admission.
    return select_main_ci_run(fetch_main_ci_runs(commit), commit)


def verify_local_recovery(backup_root: Path = Path("/var/backups/weltgewebe/postgres"),
                          *, expected_uid: int = 0, now: datetime | None = None) -> dict[str, str]:
    """Verify local recovery and identify the exact selected records and data."""
    now = now or datetime.now(timezone.utc)
    for directory in (backup_root, backup_root / "proofs"):
        try:
            info = directory.lstat()
        except OSError as exc:
            raise HoldReleaseError("recovery directory unavailable") from exc
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != expected_uid
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise HoldReleaseError("unsafe recovery directory")

    def read_record(path: Path) -> tuple[dict[str, str], str]:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid
                or stat.S_IMODE(info.st_mode) & 0o022 or not 1 <= info.st_size <= 4096):
            raise HoldReleaseError("unsafe recovery record")
        with path.open("rb") as handle:
            raw = handle.read(4097)
        if len(raw) != info.st_size:
            raise HoldReleaseError("recovery record changed during read")
        lines = raw.decode("utf-8").splitlines()
        pairs = [line.split("=", 1) for line in lines]
        if any(len(pair) != 2 for pair in pairs) or len(dict(pairs)) != len(pairs):
            raise HoldReleaseError("invalid recovery record")
        return dict(pairs), hashlib.sha256(raw).hexdigest()

    def recorded_at(record: dict[str, str]) -> datetime:
        parsed = datetime.fromisoformat(record["created_at"].replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise HoldReleaseError("recovery record timestamp lacks timezone")
        return parsed

    def recent(record: dict[str, str], hours: int) -> bool:
        return 0 <= (now - recorded_at(record)).total_seconds() <= hours * 3600

    def read_named_record(path: Path, suffix: str, file_field: str) -> tuple[dict[str, str], str]:
        stem = path.name.removesuffix(suffix)
        if (not re.fullmatch(r"weltgewebe-postgres-[A-Za-z0-9._-]+", stem)
                or len(stem) > 200 or ".." in stem):
            raise HoldReleaseError("invalid recovery record name")
        record, digest = read_record(path)
        if record.get(file_field) != stem + ".sql.gz":
            raise HoldReleaseError("recovery record file identity mismatch")
        return record, digest

    try:
        # Match postgres-restore-latest-proof.sh: manual labels are valid,
        # encrypted siblings are not local completion manifests, and sequence
        # order wins over wall-clock order whenever a sequence is available.
        backups = []
        seen_sequences: set[int] = set()
        for path in backup_root.glob("weltgewebe-postgres-*.sha256.manifest"):
            if path.name.endswith(".age.sha256.manifest"):
                continue
            record, digest = read_named_record(path, ".sha256.manifest", "file")
            stamp = recorded_at(record)
            sequence = record.get("publication_sequence")
            if sequence is None:
                order = 0
            else:
                if not re.fullmatch(r"[1-9][0-9]{0,17}", sequence):
                    raise HoldReleaseError("invalid backup publication sequence")
                order = int(sequence)
                if order in seen_sequences:
                    raise HoldReleaseError("duplicate backup publication sequence")
                seen_sequences.add(order)
            backups.append((order, stamp, path.name, record, digest))
        proofs = []
        for path in (backup_root / "proofs").glob("weltgewebe-postgres-*.restore-proof"):
            record, digest = read_named_record(path, ".restore-proof", "backup_file")
            proofs.append((recorded_at(record), path.name, record, digest))
        if not backups or not proofs:
            raise HoldReleaseError("backup or restore evidence absent")
        _, _, manifest_name, backup, manifest_sha = max(backups, key=lambda item: item[:3])
        # A restore can be run on an older or manually named dump. Its own
        # recorded observation time, not the dump label, orders restore proof.
        _, proof_name, proof, proof_sha = max(proofs, key=lambda item: item[:2])
        if (backup.get("contract") != "weltgewebe-postgres-backup-v1"
                or proof.get("contract") != "weltgewebe-postgres-restore-proof-v1"
                or proof.get("result") != "ok"
                or not recent(backup, 26) or not recent(proof, 192)
                or not SHA256.fullmatch(backup.get("sha256", ""))
                or not SHA256.fullmatch(proof.get("backup_sha256", ""))):
            raise HoldReleaseError("backup or restore evidence is stale or invalid")
        backup_path = backup_root / backup["file"]
        data = backup_path.lstat()
        if (not stat.S_ISREG(data.st_mode) or data.st_uid != expected_uid
                or stat.S_IMODE(data.st_mode) & 0o022
                or data.st_size <= 0 or data.st_size != int(backup["bytes"])):
            raise HoldReleaseError("current backup file does not match its manifest")
        with backup_path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != backup["sha256"]:
                raise HoldReleaseError("current backup digest does not match its manifest")
        return {
            "backup_manifest": manifest_name,
            "backup_manifest_sha256": manifest_sha,
            "backup_sha256": backup["sha256"],
            "restore_proof": proof_name,
            "restore_proof_sha256": proof_sha,
            "restored_backup_sha256": proof["backup_sha256"],
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HoldReleaseError("backup or restore evidence unavailable") from exc




# The producer/import boundary must authenticate these records before invoking
# this validator. Matching self-reported digests alone are not authorization.
_EXTERNAL_ARCHIVE_ROOT = Path("/home/alex/merges/weltgewebe-production-backups")
_EXTERNAL_RECOVERY_MAX_HOURS = 48
_EXTERNAL_TABLES = (
    "domain_accounts,domain_nodes,domain_edges,sessions,passkey_credentials,_sqlx_migrations"
)


def _recovery_kv(raw: bytes) -> dict[str, str]:
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= 4096:
        raise HoldReleaseError("external recovery record size is invalid")
    try:
        lines = raw.decode("ascii").removesuffix("\n").split("\n")
    except UnicodeError as exc:
        raise HoldReleaseError("external recovery record is not ASCII") from exc
    pairs: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition("=")
        if (not sep or not re.fullmatch(r"[a-z][a-z0-9_]*", key) or key in pairs
                or not value or any(not 32 <= ord(ch) <= 126 for ch in value)):
            raise HoldReleaseError("external recovery record has invalid or duplicate fields")
        pairs[key] = value
    return pairs


def _recovery_stamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise HoldReleaseError("external recovery timestamp is missing")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("timezone missing")
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise HoldReleaseError("external recovery timestamp is invalid") from exc


def _recovery_fields(record: dict, expected: dict) -> None:
    for key, value in expected.items():
        actual = record.get(key)
        if type(actual) is not type(value) or actual != value:
            raise HoldReleaseError(f"external recovery field mismatch: {key}")


def _recovery_sha(value: object, *, image: bool = False) -> str:
    if not isinstance(value, str) or not (DIGEST if image else SHA256).fullmatch(value):
        raise HoldReleaseError("external recovery digest is invalid")
    return value


def _recovery_bytes(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", value):
        raise HoldReleaseError("external recovery artifact size is invalid")
    return int(value)


def _validate_external_recovery_source_records(
    *, age_manifest: bytes, plaintext_manifest: bytes, pull_receipt: bytes,
    restic_receipt: bytes, archive_root: Path, now: datetime,
) -> dict[str, object]:
    """Bind the source records and Restic observation without claiming a PG restore."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise HoldReleaseError("external recovery reference time lacks timezone")
    if not archive_root.is_absolute() or ".." in archive_root.parts:
        raise HoldReleaseError("external recovery archive root is invalid")
    age = _recovery_kv(age_manifest)
    plain = _recovery_kv(plaintext_manifest)
    pull = _recovery_kv(pull_receipt)

    cipher_name = age.get("file", "")
    if (len(cipher_name) > 200 or ".." in cipher_name
            or not re.fullmatch(r"weltgewebe-postgres-[A-Za-z0-9._-]+\.sql\.gz\.age", cipher_name)):
        raise HoldReleaseError("external recovery backup filename is invalid")
    plain_name = cipher_name.removesuffix(".age")
    stem = plain_name.removesuffix(".sql.gz")
    cipher_sha = _recovery_sha(age.get("sha256"))
    plain_sha = _recovery_sha(plain.get("sha256"))
    cipher_size = _recovery_bytes(age.get("bytes"))
    _recovery_bytes(plain.get("bytes"))
    _recovery_fields(age, {
        "contract": "weltgewebe-postgres-backup-age-v1",
        "format": "age-encryption.org/v1", "plaintext_file": plain_name,
        "plaintext_sha256": plain_sha,
    })
    _recovery_fields(plain, {
        "contract": "weltgewebe-postgres-backup-v1",
        "file": plain_name, "tables": _EXTERNAL_TABLES,
    })
    for name in ("publication_sequence", "git_commit"):
        if age.get(name) != plain.get(name):
            raise HoldReleaseError(f"external recovery manifest mismatch: {name}")
    if "git_commit" in age and not SHA40.fullmatch(age["git_commit"]):
        raise HoldReleaseError("external recovery backup source identity is invalid")
    if "publication_sequence" in age:
        _recovery_bytes(age["publication_sequence"])
    _recovery_fields(pull, {
        "contract": "weltgewebe-offhost-backup-pull-v2",
        "remote_host": "commonserver-backup", "file": cipher_name,
        "sha256": cipher_sha, "encryption": "age", "plaintext_sha256": plain_sha,
        "result": "ok",
    })
    if not age.get("recipients") or pull.get("recipients") != age["recipients"]:
        raise HoldReleaseError("external recovery recipient binding mismatch")
    pull_sha = hashlib.sha256(pull_receipt).hexdigest()

    if not isinstance(restic_receipt, bytes) or not 1 <= len(restic_receipt) <= 8192:
        raise HoldReleaseError("external Restic receipt size is invalid")
    try:
        restic = json.loads(restic_receipt.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError) as exc:
        raise HoldReleaseError("external Restic receipt is invalid") from exc
    if not isinstance(restic, dict):
        raise HoldReleaseError("external Restic receipt is not an object")
    # The current native Restic root probe already owns the repository,
    # mount and backup-service identity. Its product-specific extension
    # should never acquire the user's age private key. The separately
    # authenticated PostgreSQL import above proves decryption/import of the
    # exact ciphertext whose actual restored bytes are checked below.
    common = {
        "result": "pass", "host": "heim-pc", "root_execution": True,
        "repository": "/var/lib/heim-pc-backup/restic/heim-pc",
        "restore_mode": "isolated-restic-to-disposable-directory",
        "restic_restore_exit_code": 0, "source_latest_age_pull_receipt_sha256": pull_sha,
    }
    restic_kind = restic.get("kind")
    if restic_kind == "commonthing.restic-artifact-restore.v2":
        native = {
            "schema_version": 2, "kind": restic_kind, **common,
            "repository_id": "85ee278eeb58f42c26745796cb7b23239d4c7c01f5f4d00f2c10e216cefa4972",
            "backup_uuid": "9b626294-7913-4be0-88fa-96b314e96ee5",
            "snapshot_host": "heim-pc-nixos", "snapshot_tag": "nixos-seagate",
            "verified_by": "restic-restore-verify-sha256",
        }
        if set(restic) != native.keys() | {
            "backup_invocation_id", "snapshot_id", "snapshot_created_at",
            "observed_at", "restored_files",
        }:
            raise HoldReleaseError("native Restic artifact proof field matrix is invalid")
        _recovery_fields(restic, native)
        invocation = restic["backup_invocation_id"]
        if not isinstance(invocation, str) or not re.fullmatch(r"[0-9a-f]{32}", invocation):
            raise HoldReleaseError("native Restic backup invocation identity is invalid")
    else:
        # Legacy, manually obtained evidence remains readable for diagnosis.
        # It is not a replacement for the planned native producer contract.
        _recovery_fields(restic, {
            "schema_version": 1, "kind": "commonthing.restic-restore-authority.v1",
            **common, "decrypted_plaintext_sha256": plain_sha, "gzip_verified": True,
            "verified_by": "restic-restore-sha256-equality-age-decryption-gzip",
        })
        if type(restic.get("postgres_import_performed")) is not bool:
            raise HoldReleaseError("external Restic import observation is invalid")
    snapshot_id = _recovery_sha(restic.get("snapshot_id"))
    expected_files = {
        str(archive_root / "latest-pull.receipt"): (len(pull_receipt), pull_sha),
        str(archive_root / cipher_name): (cipher_size, cipher_sha),
        str(archive_root / (stem + ".age.sha256.manifest")):
            (len(age_manifest), hashlib.sha256(age_manifest).hexdigest()),
        str(archive_root / (stem + ".sha256.manifest")):
            (len(plaintext_manifest), hashlib.sha256(plaintext_manifest).hexdigest()),
    }
    restored = restic.get("restored_files")
    if not isinstance(restored, list) or len(restored) != len(expected_files):
        raise HoldReleaseError("external Restic artifact set is incomplete")
    for item in restored:
        if (not isinstance(item, dict) or set(item) != {"archive_path", "bytes", "sha256"}
                or not isinstance(item["archive_path"], str)):
            raise HoldReleaseError("external Restic artifact entry is invalid")
        expected = expected_files.pop(item["archive_path"], None)
        if expected is None:
            raise HoldReleaseError("external Restic artifact path is duplicate or unexpected")
        _recovery_fields(item, {"bytes": expected[0], "sha256": expected[1]})

    backup_at = _recovery_stamp(age.get("created_at"))
    if backup_at != _recovery_stamp(plain.get("created_at")):
        raise HoldReleaseError("external recovery backup timestamp mismatch")
    pull_at = _recovery_stamp(pull.get("pulled_at"))
    snapshot_at = _recovery_stamp(restic.get("snapshot_created_at"))
    restic_at = _recovery_stamp(restic.get("observed_at"))
    if not (backup_at <= pull_at <= snapshot_at <= restic_at <= now):
        raise HoldReleaseError("external recovery observation chronology is invalid")
    if any((now - stamp).total_seconds() > _EXTERNAL_RECOVERY_MAX_HOURS * 3600
           for stamp in (backup_at, snapshot_at, restic_at)):
        raise HoldReleaseError("external recovery data or restore evidence is stale")

    return {
        "ciphertext": cipher_name,
        "pull_receipt_sha256": pull_sha,
        "restic_authority_sha256": hashlib.sha256(restic_receipt).hexdigest(),
        "restic_evidence_kind": restic_kind,
        "ciphertext_sha256": cipher_sha,
        "plaintext_sha256": plain_sha,
        "snapshot_id": snapshot_id,
        "snapshot_created_at": snapshot_at.isoformat(),
        "backup_created_at": backup_at.isoformat(),
        "pull_completed_at": pull_at.isoformat(),
        "restic_restored_at": restic_at.isoformat(),
    }


def validate_native_recovery_source_records(
    *, age_manifest: bytes, plaintext_manifest: bytes, pull_receipt: bytes,
    restic_receipt: bytes, archive_root: Path, now: datetime | None = None,
) -> dict[str, object]:
    """Prepare a native restore input; neither authenticate nor authorize it.

    A real PostgreSQL import is still mandatory. The caller must independently
    authenticate the native Restic record and verify the actual ciphertext bytes.
    """
    source = _validate_external_recovery_source_records(
        age_manifest=age_manifest, plaintext_manifest=plaintext_manifest,
        pull_receipt=pull_receipt, restic_receipt=restic_receipt,
        archive_root=archive_root, now=now or datetime.now(timezone.utc),
    )
    if source["restic_evidence_kind"] != "commonthing.restic-artifact-restore.v2":
        raise HoldReleaseError("native Restic source record required")
    return {**source, "postgres_restore_verified": False, "release_authorized": False}


def validate_external_recovery_records(
    *, age_manifest: bytes, plaintext_manifest: bytes, pull_receipt: bytes,
    postgres_receipt: bytes, restic_receipt: bytes, archive_root: Path,
    now: datetime | None = None,
) -> dict[str, object]:
    """Cross-bind original source records and a separate actual PG import.

    Matching bytes are necessary, not producer authentication or release
    authority. Both restore observations must refer to the same ciphertext.
    Freshness of the newest ongoing pull is a separate admission condition.
    """
    now = now or datetime.now(timezone.utc)
    source = _validate_external_recovery_source_records(
        age_manifest=age_manifest, plaintext_manifest=plaintext_manifest,
        pull_receipt=pull_receipt, restic_receipt=restic_receipt,
        archive_root=archive_root, now=now,
    )
    pg = _recovery_kv(postgres_receipt)
    _recovery_fields(pg, {
        "kind": "commonthing.postgres-offhost-restore.v1", "result": "ok",
        "host": "heim-pc", "mode": "isolated-postgres16-network-none",
        "ciphertext": source.pop("ciphertext"),
        "ciphertext_sha256": source["ciphertext_sha256"],
        "compressed_plaintext_sha256": source["plaintext_sha256"],
        "required_tables": "6", "decrypted_by": "local-age-identity",
        "pull_receipt_sha256": source.pop("pull_receipt_sha256"),
    })
    _recovery_sha(pg.get("postgres_image_digest"), image=True)
    _recovery_sha(pg.get("disposable_restore_proof_sha256"))
    pg_at = _recovery_stamp(pg.get("created_at"))
    if not (_recovery_stamp(source["pull_completed_at"]) <= pg_at <= now):
        raise HoldReleaseError("external recovery observation chronology is invalid")
    if (now - pg_at).total_seconds() > _EXTERNAL_RECOVERY_MAX_HOURS * 3600:
        raise HoldReleaseError("external recovery data or restore evidence is stale")
    return {
        **source,
        "offhost_age_recovery_sha256": hashlib.sha256(postgres_receipt).hexdigest(),
        "postgres_restored_at": pg_at.isoformat(),
    }


_EXTERNAL_RECOVERY_FILE = "production-external-recovery.json"
_EXTERNAL_RECOVERY_RECORDS = frozenset({
    "age_manifest", "plaintext_manifest", "pull_receipt",
    "postgres_receipt", "restic_receipt",
})


_ADOPTED_RECOVERY_KIND = "commonthing.operator-adopted-recovery.v1"
_RECOVERY_ENVELOPE_MAX_BYTES = 131072
_RECOVERY_BUNDLE_MAX_BYTES = 65536


def _decode_recovery_json(raw: bytes, limit: int) -> dict[str, object]:
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= limit:
        raise HoldReleaseError("external recovery JSON size is invalid")
    try:
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise HoldReleaseError("external recovery JSON is invalid") from exc
    if not isinstance(record, dict):
        raise HoldReleaseError("external recovery JSON is not an object")
    return record


def _recovery_text_bytes(value: object, limit: int) -> bytes:
    if not isinstance(value, str):
        raise HoldReleaseError("external recovery record is not text")
    try:
        raw = value.encode("utf-8")
    except UnicodeError as exc:
        raise HoldReleaseError("external recovery record encoding is invalid") from exc
    if not 1 <= len(raw) <= limit:
        raise HoldReleaseError("external recovery record size is invalid")
    return raw


def _validate_recovery_bundle(
    bundle: dict[str, object], *, archive_root: Path, now: datetime | None,
) -> dict[str, object]:
    if set(bundle) != _EXTERNAL_RECOVERY_RECORDS | {"schema_version", "kind"}:
        raise HoldReleaseError("external recovery bundle field matrix is invalid")
    _recovery_fields(bundle, {
        "schema_version": 1, "kind": "commonthing.external-recovery-evidence.v1",
    })
    records = {key: _recovery_text_bytes(bundle[key], 8192)
               for key in _EXTERNAL_RECOVERY_RECORDS}
    return validate_external_recovery_records(
        **records, archive_root=archive_root, now=now,
    )


def _validate_adopted_recovery(
    record: dict[str, object], *, archive_root: Path, now: datetime | None,
) -> dict[str, object]:
    """Validate native evidence already adopted by the existing root authority.

    This is an operator attestation, not a cryptographic producer signature.
    The input bundle cannot select or assert its own adoption status.
    """
    if set(record) != {"schema_version", "kind", "bundle"}:
        raise HoldReleaseError("operator-adopted recovery field matrix is invalid")
    _recovery_fields(record, {"schema_version": 1, "kind": _ADOPTED_RECOVERY_KIND})
    raw = _recovery_text_bytes(record["bundle"], _RECOVERY_BUNDLE_MAX_BYTES)
    evidence = _validate_recovery_bundle(
        _decode_recovery_json(raw, _RECOVERY_BUNDLE_MAX_BYTES),
        archive_root=archive_root, now=now,
    )
    if evidence["restic_evidence_kind"] != "commonthing.restic-artifact-restore.v2":
        raise HoldReleaseError("operator adoption requires native Restic artifact evidence")
    return {**evidence, "operator_adopted": True, "source_authenticated": False,
            "bundle_sha256": hashlib.sha256(raw).hexdigest()}


def read_external_recovery_evidence(
    root: Path = HOLD_ROOT, *, expected_uid: int = 0,
    archive_root: Path = _EXTERNAL_ARCHIVE_ROOT, now: datetime | None = None,
) -> dict[str, object]:
    """Revalidate the root-controlled adoption; raw diagnostic bundles stay diagnostic."""
    record = _read_protected_json(
        root, _EXTERNAL_RECOVERY_FILE, expected_uid, max_bytes=_RECOVERY_ENVELOPE_MAX_BYTES,
    )
    assert record is not None
    if record.get("kind") == _ADOPTED_RECOVERY_KIND:
        return _validate_adopted_recovery(record, archive_root=archive_root, now=now)
    evidence = _validate_recovery_bundle(record, archive_root=archive_root, now=now)
    return {**evidence, "source_authenticated": False}


def verify_standing_recovery(*, root: Path = HOLD_ROOT, expected_uid: int = 0,
                             now: datetime | None = None) -> dict[str, object]:
    """Require root-adopted real recovery evidence for future standing releases.

    A snapshot-bound successful pull and backup within 36 hours is sufficient
    evidence of a recent successful pull. An older restored chain can remain
    valid for diagnosis for 48 hours, but cannot establish current admission
    until newer native pull evidence is adopted.
    """
    now = now or datetime.now(timezone.utc)
    evidence = read_external_recovery_evidence(root, expected_uid=expected_uid, now=now)
    if (evidence.get("operator_adopted") is not True
            or evidence.get("restic_evidence_kind") != "commonthing.restic-artifact-restore.v2"
            or not isinstance(evidence.get("bundle_sha256"), str)
            or not SHA256.fullmatch(evidence["bundle_sha256"])):
        raise HoldReleaseError("standing release requires operator-adopted native external recovery")
    for field in ("backup_created_at", "pull_completed_at"):
        age = (now - _recovery_stamp(evidence.get(field))).total_seconds()
        if not 0 <= age <= 36 * 3600:
            raise HoldReleaseError("standing release recent off-host backup/pull evidence is stale")
    local_evidence = verify_local_recovery(expected_uid=expected_uid, now=now)
    return {**evidence, "local_recovery": local_evidence}


def adopt_external_recovery_evidence(
    raw: bytes, *, root: Path = HOLD_ROOT, expected_uid: int = 0,
    archive_root: Path = _EXTERNAL_ARCHIVE_ROOT, now: datetime | None = None,
) -> dict[str, object]:
    """Adopt a native bundle through the existing trusted production operator.

    The root-only CLI must not be delegated to backup-read identities.
    Adoption validates real restore records and does not authorize a release.
    Legacy diagnostic input cannot assert adoption and legacy signing grants
    use a different, removed CLI option.
    """
    now = now or datetime.now(timezone.utc)
    bundle = _decode_recovery_json(raw, _RECOVERY_BUNDLE_MAX_BYTES)
    _validate_recovery_bundle(bundle, archive_root=archive_root, now=now)
    record = {"schema_version": 1, "kind": _ADOPTED_RECOVERY_KIND,
              "bundle": raw.decode("utf-8")}
    result = _validate_adopted_recovery(record, archive_root=archive_root, now=now)
    stored = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(stored) > _RECOVERY_ENVELOPE_MAX_BYTES:
        raise HoldReleaseError("adopted recovery record is too large")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    root_fd = parent_fd = -1
    temp_name = None
    temp_created = False
    try:
        root_fd = os.open(root, flags)
        _check_directory(root_fd, expected_uid)
        parent_fd = os.open("weltgewebe", flags, dir_fd=root_fd)
        _check_directory(parent_fd, expected_uid)
        # Serialize imports, not deployments. Readers see either the entire
        # previous record or the entire newly validated one.
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        previous = _read_protected_json(
            root, _EXTERNAL_RECOVERY_FILE, expected_uid, missing_ok=True,
            max_bytes=_RECOVERY_ENVELOPE_MAX_BYTES,
        )
        if previous is not None and previous.get("kind") == _ADOPTED_RECOVERY_KIND:
            try:
                old = _validate_adopted_recovery(previous, archive_root=archive_root, now=now)
            except HoldReleaseError:
                # A stale record does not prevent a fresh adoption.
                # Unsafe file metadata above still does.
                old = None
            if old is not None:
                if old["bundle_sha256"] == result["bundle_sha256"]:
                    return result
                for field in ("backup_created_at", "pull_completed_at",
                              "snapshot_created_at", "postgres_restored_at",
                              "restic_restored_at"):
                    if _recovery_stamp(result[field]) < _recovery_stamp(old[field]):
                        raise HoldReleaseError("external recovery import would regress valid evidence")
        # A fresh O_EXCL name under the same descriptor prevents path
        # substitution and makes the replacement durable.
        import secrets
        temp_name = ".external-recovery-" + secrets.token_hex(16)
        descriptor = os.open(
            temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600, dir_fd=parent_fd,
        )
        temp_created = True
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(stored)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, _EXTERNAL_RECOVERY_FILE, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        temp_created = False
        os.fsync(parent_fd)
        persisted = _read_protected_json(
            root, _EXTERNAL_RECOVERY_FILE, expected_uid,
            max_bytes=_RECOVERY_ENVELOPE_MAX_BYTES,
        )
        if persisted != record:
            raise HoldReleaseError("external recovery import readback differs")
    except OSError as exc:
        raise HoldReleaseError("external recovery import failed") from exc
    finally:
        if temp_created and temp_name is not None and parent_fd >= 0:
            try:
                os.unlink(temp_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        for fd in (parent_fd, root_fd):
            if fd >= 0:
                os.close(fd)
    return result


def admit_routine_release(
    repository: Path, target: str, *, root: Path = HOLD_ROOT,
    expected_uid: int = 0,
) -> dict[str, object]:
    """Called only by the lock-holding reconciler; never overwrite the operator's HOLD."""
    grant = read_authorization(root, expected_uid=expected_uid)
    if grant.get("routine_web_releases") is not True:
        raise HoldReleaseError("routine releases not explicitly authorized")
    target_image = verify_routine_source(repository, grant, target, expected_uid=expected_uid)
    previous = _routine_receipt(root, grant, expected_uid)
    if previous is not None:
        _routine_git(repository, "merge-base", "--is-ancestor", str(previous["commit"]), target)
    recovery = verify_standing_recovery(root=root, expected_uid=expected_uid)
    ci = verify_required_main_ci(target)
    receipt = {
        "kind": ROUTINE_KIND, "schema_version": 2, "grant_sha256": _grant_sha256(grant),
        "commit": target, "schaubild_image_digest": target_image,
        **ci, "admitted_at": datetime.now(timezone.utc).isoformat(),
        "recovery_bundle_sha256": recovery["bundle_sha256"],
        "local_backup_manifest_sha256": recovery["local_recovery"]["backup_manifest_sha256"],
        "local_restore_proof_sha256": recovery["local_recovery"]["restore_proof_sha256"],
    }
    if target_image != grant["schaubild_image_digest"]:
        proof = verify_standing_schaubild_release(repository, target, expected_uid=expected_uid)
        target_lock = read_locked_image_identity(repository, target, expected_uid=expected_uid)
        if (not _valid_renderer_evidence(proof, target, target_image)
                or proof["source_commit"] != target_lock["source_commit"]):
            raise HoldReleaseError("routine Schaubild release evidence differs from target")
        receipt.update(kind=RENDERER_ROUTINE_KIND, schema_version=3,
                       schaubild_release_evidence=proof)
    directory = root / "weltgewebe"
    descriptor, temp = tempfile.mkstemp(prefix=".routine-release-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(receipt, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if read_authorization(root, expected_uid=expected_uid) != grant:
            raise HoldReleaseError("operator HOLD changed during routine admission")
        os.replace(temp, directory / ROUTINE_FILE)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    read_effective_authorization(root, expected_uid=expected_uid, expected_commit=target)
    return receipt


def require_reconciler_lock(path: Path) -> None:
    """The routine admission mutator shares the reconciler's already-held fd 9."""
    try:
        fd = 9
        lock = path.lstat()
        opened = os.fstat(fd)
        if (not stat.S_ISREG(lock.st_mode) or not stat.S_ISREG(opened.st_mode)
                or lock.st_uid != 0 or stat.S_IMODE(lock.st_mode) & 0o022
                or (lock.st_dev, lock.st_ino) != (opened.st_dev, opened.st_ino)):
            raise HoldReleaseError("routine admission lock identity invalid")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise HoldReleaseError("routine admission requires the production deployment lock") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--check-external-recovery", action="store_true")
    mode.add_argument("--adopt-external-recovery", action="store_true")
    mode.add_argument("--approved-commit", action="store_true")
    mode.add_argument("--routine-enabled", action="store_true")
    mode.add_argument("--admit-routine")
    mode.add_argument("--commit")
    parser.add_argument("--image-digest")
    parser.add_argument("--source-repository")
    parser.add_argument("--production-lock-file")
    args = parser.parse_args(argv)
    if args.image_digest is not None and args.commit is None:
        parser.error("--image-digest requires --commit")
    if args.source_repository is not None and args.commit is None and args.admit_routine is None:
        parser.error("--source-repository requires --commit or --admit-routine")
    if args.admit_routine is not None and (args.source_repository is None or args.production_lock_file is None):
        parser.error("--admit-routine requires --source-repository and --production-lock-file")
    if args.production_lock_file is not None and args.admit_routine is None:
        parser.error("--production-lock-file requires --admit-routine")
    if os.geteuid() != 0:
        print("production HOLD release verifier must run as root", file=sys.stderr)
        return 1
    try:
        if args.adopt_external_recovery:
            evidence = adopt_external_recovery_evidence(
                sys.stdin.buffer.read(_RECOVERY_BUNDLE_MAX_BYTES + 1),
            )
            print(json.dumps({**evidence, "status": "evidence_adopted",
                              "release_authorized": False}, sort_keys=True))
            return 0
        if args.check_external_recovery:
            evidence = read_external_recovery_evidence()
            status = ("evidence_operator_adopted" if evidence.get("operator_adopted") is True
                      else "evidence_unauthenticated_diagnostic")
            print(json.dumps({**evidence, "status": status,
                              "release_authorized": False}, sort_keys=True))
            return 0
        if args.routine_enabled:
            if read_authorization().get("routine_web_releases") is not True:
                return 1
            return 0
        if args.admit_routine is not None:
            require_reconciler_lock(Path(args.production_lock_file))
            receipt = admit_routine_release(Path(args.source_repository), args.admit_routine)
            print(f"production_routine_release=admitted commit={receipt['commit']} ci_run={receipt['ci_run_id']}")
            return 0
        locked_digest = (
            read_locked_image_digest(Path(args.source_repository), args.commit)
            if args.source_repository is not None else None
        )
        if (locked_digest is not None and args.image_digest is not None
                and locked_digest != args.image_digest):
            raise HoldReleaseError("provided OCI digest differs from the exact source commit")
        authorization = read_effective_authorization(
            expected_commit=args.commit,
            expected_image=locked_digest or args.image_digest,
        )
    except HoldReleaseError as exc:
        print(f"production_hold_release=blocked: {exc}", file=sys.stderr)
        return 1
    if args.approved_commit:
        # Commit-only projection of the same root-owned, receipt-validated HOLD.
        # Never return its internal recovery references or approval metadata.
        print(authorization["commit"])
    else:
        print("production_hold_release=verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
