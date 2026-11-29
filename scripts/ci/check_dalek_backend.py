"""Validate the exact stable-only mitigation before any advisory disposition.

The same standalone Rust guard is also an automatic Cargo build script for the
API. Running it here keeps the audit path and the actual build path aligned.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
ADVISORY = "RUSTSEC-2026-0620"
EXPECTED = (
    "4.1.3",
    "registry+https://github.com/rust-lang/crates.io-index",
    "97fb8b7c4503de7d6ae7b42ab72a5a59857b4c937ec27a3d4539dba95b5ab2be",
)
REVIEW_AFTER = dt.date(2027, 1, 4)


def check_lock(lock: dict) -> None:
    packages = [p for p in lock["package"] if p["name"] == "curve25519-dalek"]
    actual = [(p.get("version"), p.get("source"), p.get("checksum")) for p in packages]
    if actual != [EXPECTED]:
        raise ValueError(f"{ADVISORY}: exact affected package changed; re-evaluate or remove mitigation: {actual}")


def check_expiry(today: dt.date) -> None:
    if today > REVIEW_AFTER:
        raise ValueError(f"{ADVISORY}: mitigation review overdue ({REVIEW_AFTER})")


def check_build_contract(root: Path) -> None:
    manifest = tomllib.loads((root / "apps/api/Cargo.toml").read_text(encoding="utf-8"))
    if manifest["package"].get("build", "build.rs") != "build.rs":
        raise ValueError(f"{ADVISORY}: automatic API build guard disabled or replaced")
    versions = (root / "toolchain.versions.yml").read_text(encoding="utf-8")
    match = re.search(r'^rust: "(\d+\.\d+\.\d+)"$', versions, re.MULTILINE)
    if not match:
        raise ValueError(f"{ADVISORY}: stable pinned Rust version required")
    docker = (root / "apps/api/Dockerfile").read_text(encoding="utf-8")
    if not re.search(r"^FROM rust:" + re.escape(match.group(1)) + r"-bookworm@sha256:[0-9a-f]{64} AS builder$", docker, re.MULTILINE):
        raise ValueError(f"{ADVISORY}: production Rust builder must match stable toolchain")


def run_build_guard(root: Path) -> None:
    rustc = os.environ.get("RUSTC") or shutil.which("rustc")
    if not rustc:
        raise ValueError(f"{ADVISORY}: rustc unavailable")
    with tempfile.TemporaryDirectory(prefix="dalek-backend-") as tmp:
        binary = Path(tmp) / "guard"
        subprocess.run(
            [rustc, "--edition=2021", str(root / "apps/api/build.rs"), "-o", str(binary)],
            check=True,
        )
        subprocess.run([str(binary)], env={**os.environ, "RUSTC": rustc}, check=True)


def main() -> None:
    check_expiry(dt.datetime.now(dt.timezone.utc).date())
    check_lock(tomllib.loads((ROOT / "Cargo.lock").read_text(encoding="utf-8")))
    check_build_contract(ROOT)
    run_build_guard(ROOT)
    print(f"{ADVISORY}: exact locked 4.1.3, stable build contract and compiler guard verified")


if __name__ == "__main__":
    main()
