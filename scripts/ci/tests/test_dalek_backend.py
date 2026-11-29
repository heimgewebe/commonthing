from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest

from scripts.ci import check_dalek_backend as guard


class DalekAdvisoryTest(unittest.TestCase):
    def test_exact_lock_and_build_contract(self) -> None:
        lock = tomllib.loads((guard.ROOT / "Cargo.lock").read_text(encoding="utf-8"))
        guard.check_lock(lock)
        guard.check_build_contract(guard.ROOT)

    def test_lock_drift_and_multiple_versions_fail(self) -> None:
        version, source, checksum = guard.EXPECTED
        package = {"name": "curve25519-dalek", "version": version, "source": source, "checksum": checksum}
        for packages in (
            [],
            [{**package, "version": "5.1.0"}],
            [{**package, "checksum": "0" * 64}],
            [{**package, "source": "git+https://example.invalid"}],
            [package, {**package, "version": "5.1.0"}],
        ):
            with self.subTest(packages=packages), self.assertRaises(ValueError):
                guard.check_lock({"package": packages})

    def test_build_contract_rejects_disabled_guard_or_nightly_builder(self) -> None:
        files = ("apps/api/Cargo.toml", "toolchain.versions.yml", "apps/api/Dockerfile")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in files:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((guard.ROOT / name).read_bytes())
            manifest = root / files[0]
            text = manifest.read_text(encoding="utf-8")
            manifest.write_text(text.replace("[package]", "[package]\nbuild = false"), encoding="utf-8")
            with self.assertRaises(ValueError):
                guard.check_build_contract(root)
            manifest.write_text(text, encoding="utf-8")
            versions = root / files[1]
            versions.write_text('rust: "nightly"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                guard.check_build_contract(root)
            versions.write_bytes((guard.ROOT / files[1]).read_bytes())
            docker = root / files[2]
            docker.write_text(docker.read_text().replace("FROM rust:", "FROM unverified-rust:", 1))
            with self.assertRaises(ValueError):
                guard.check_build_contract(root)

    def test_review_expiry_fails_closed(self) -> None:
        guard.check_expiry(guard.REVIEW_AFTER)
        with self.assertRaises(ValueError):
            guard.check_expiry(guard.REVIEW_AFTER + dt.timedelta(days=1))


class ActualCompilerGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rustc = shutil.which("rustc")
        if cls.rustc is None:
            raise unittest.SkipTest("rustc required for the executable guard test")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.binary = Path(cls.tmp.name) / "guard"
        subprocess.run(
            [cls.rustc, "--edition=2021", str(guard.ROOT / "apps/api/build.rs"), "-o", str(cls.binary)],
            check=True,
        )

    def run_guard(self, **overrides: str) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        for key in ("RUSTC_BOOTSTRAP", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS"):
            env.pop(key, None)
        env.update(RUSTC=self.rustc, **overrides)
        return subprocess.run([str(self.binary)], env=env, capture_output=True, text=True, check=False)

    def test_stable_rustc_passes(self) -> None:
        result = self.run_guard()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_workspace_only_wrapper_does_not_affect_registry_dependencies(self) -> None:
        result = self.run_guard(RUSTC_WORKSPACE_WRAPPER="clippy-driver")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_explicit_unsafe_flags_and_compiler_overrides_fail(self) -> None:
        for overrides in (
            {"RUSTC_BOOTSTRAP": "1"},
            {"RUSTC_BOOTSTRAP": "curve25519_dalek"},
            {"RUSTC_WRAPPER": "/tmp/custom-wrapper"},
            {"CARGO_ENCODED_RUSTFLAGS": "--cfg\x1fnightly"},
            {"CARGO_ENCODED_RUSTFLAGS": "--cfg=nightly"},
            {"RUSTFLAGS": "--cfg nightly"},
            {"RUSTFLAGS": "-C target-feature=+avx512ifma,+avx512vl"},
        ):
            with self.subTest(overrides=overrides):
                result = self.run_guard(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(guard.ADVISORY, result.stderr)

    def test_nightly_and_nonstandard_release_fail(self) -> None:
        fake = Path(self.tmp.name) / "fake-rustc"
        for release in ("1.96.0-nightly", "1.96.0-beta.1", "unknown"):
            fake.write_text(f"#!/bin/sh\nprintf '%s\\n' 'release: {release}'\n", encoding="utf-8")
            fake.chmod(0o700)
            result = subprocess.run(
                [str(self.binary)], env={**os.environ, "RUSTC": str(fake)},
                capture_output=True, text=True, check=False,
            )
            with self.subTest(release=release):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("stable numeric Rust release required", result.stderr)


if __name__ == "__main__":
    unittest.main()
