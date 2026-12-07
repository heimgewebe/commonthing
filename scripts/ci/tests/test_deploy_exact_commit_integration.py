from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import shutil
import shlex
import subprocess
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parents[3]
DEPLOY_SCRIPT = ROOT / "scripts" / "ops" / "deploy-exact-commit-vps.sh"
RECONCILE_SCRIPT = ROOT / "scripts" / "ops" / "reconcile-production-main-vps.sh"
VALIDATOR = ROOT / "scripts" / "ops" / "validate_web_deploy_archive.py"

GIT_MAINTENANCE_ENV = {
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "maintenance.auto",
    "GIT_CONFIG_VALUE_0": "false",
    "GIT_CONFIG_KEY_1": "gc.auto",
    "GIT_CONFIG_VALUE_1": "0",
}


def run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    effective_env = None if env is None else env.copy()
    if argv and Path(argv[0]).name == "git":
        effective_env = os.environ.copy() if effective_env is None else effective_env
        effective_env.update(GIT_MAINTENANCE_ENV)
        effective_env["GIT_CONFIG_GLOBAL"] = os.devnull
        effective_env["GIT_CONFIG_NOSYSTEM"] = "1"

    result = subprocess.run(
        argv,
        cwd=cwd,
        env=effective_env,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"command failed ({result.returncode}): {argv!r}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


class MigrationSkipEvidenceTests(unittest.TestCase):
    """Exercise the actual decision with real Git and secure receipt I/O."""

    def test_migration_branch_skips_only_when_evidence_decision_passes(self) -> None:
        script = DEPLOY_SCRIPT.read_text()
        start = script.index('if [[ "$skip_migration" == true ]]; then')
        end = script.index('\nremote_main="$(fetch_main)"', start)
        branch = script[start:end]
        # Load only the pure validator definitions from the authoritative heredoc.
        reconciler = RECONCILE_SCRIPT.read_text()
        helpers = reconciler[reconciler.index("def is_lower_hex("):
                             reconciler.index("PUBLIC_VERIFICATION_KEYS =")]
        validator = reconciler[reconciler.index("def is_current_verified_receipt("):
                               reconciler.index("\ndef ", reconciler.index("def is_current_verified_receipt("))]
        namespace = {"datetime": datetime, "timezone": timezone, "commit": "fixture"}
        exec(helpers + validator, namespace)
        for skip in ("true", "false"):
            with self.subTest(skip=skip):
                harness = (
                    'set -euo pipefail\n'
                    'COMMIT=fixture; last_observed_main=fixture; migration_completed_at=""\n'
                    f'skip_migration={skip}\n'
                    'run_release_deploy() { echo "deploy:$1"; }\n'
                    'write_deploy_receipt() { printf "receipt:%s:%s\\n" "$1" "$migration_completed_at"; }\n'
                    'date() { echo 2026-07-27T00:00:30Z; }\n'
                    + branch
                    + '\nrun_release_deploy full\n'
                    + 'printf "migration_completed_at=%s\\n" "$migration_completed_at"\n'
                )
                result = run(["bash", "-c", harness])
                self.assertIn("deploy:full", result.stdout)
                self.assertEqual("deploy:migration" in result.stdout, skip == "false")
                self.assertIn(
                    "migration_completed_at=2026-07-27T00:00:30Z\n",
                    result.stdout,
                )
                self.assertIn("receipt:deploying:2026-07-27T00:00:30Z\n", result.stdout)
                completed = result.stdout.split("migration_completed_at=", 1)[1].strip()
                payload = DeployExactCommitIntegrationTests.schema5_verified_receipt(
                    type("Fixture", (), {"commit": "fixture"})(),
                    migration_completed_at=completed,
                )
                self.assertTrue(namespace["is_current_verified_receipt"](payload))
                for invalid in (None, "2026-07-26T23:59:59Z", "2026-07-27T00:01:01Z"):
                    payload["migration_completed_at"] = invalid
                    self.assertFalse(namespace["is_current_verified_receipt"](payload))
                if skip == "true":
                    self.assertIn("state=skipped", result.stderr)

    def test_skip_requires_complete_unchanged_release_evidence(self) -> None:
        script = DEPLOY_SCRIPT.read_text()
        function = script[script.index("can_skip_migration() {"):
                          script.index("\nrequire_command()")]
        # Only adapt the root ownership expectation for this rootless harness.
        function = function.replace(
            'read_secure_json(Path(state) / "receipts" / f"{previous}.json")',
            'read_secure_json(Path(state) / "receipts" / f"{previous}.json", expected_uid=os.getuid())',
        )
        for case in (
            "unchanged", "added", "edited", "deleted", "renamed", "drift",
            "missing_receipt", "failed_receipt", "observed_receipt", "bad_time",
            "unsafe_receipt", "unknown_commit", "curl_failure", "git_failure",
            "unknown_field", "bad_lock", "wrong_receipt_commit", "duplicate_public",
            "symlink_receipt", "duplicate_receipt",
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                source = root / "source"
                run(["git", "init", "-b", "main", str(source)])
                run(["git", "config", "user.name", "Test"], cwd=source)
                run(["git", "config", "user.email", "test@example.invalid"], cwd=source)
                migrations = source / "apps/api/migrations"
                migrations.mkdir(parents=True)
                migration = migrations / "001.sql"
                migration.write_text("select 1;\n")
                run(["git", "add", "."], cwd=source)
                run(["git", "commit", "-m", "previous"], cwd=source)
                previous = run(["git", "rev-parse", "HEAD"], cwd=source).stdout.strip()
                if case == "added":
                    (migrations / "002.sql").write_text("select 2;\n")
                elif case == "edited":
                    migration.write_text("select 2;\n")
                elif case == "deleted":
                    migration.unlink()
                elif case == "renamed":
                    migration.rename(migrations / "renamed.sql")
                (source / "frontend.txt").write_text("new frontend\n")
                run(["git", "add", "-A"], cwd=source)
                run(["git", "commit", "-m", "target"], cwd=source)
                target = run(["git", "rev-parse", "HEAD"], cwd=source).stdout.strip()
                state = root / "state"
                receipts = state / "receipts"
                receipts.mkdir(parents=True, mode=0o700)
                payload = DeployExactCommitIntegrationTests.schema5_verified_receipt(
                    type("Fixture", (), {"commit": previous})())
                if case == "failed_receipt":
                    payload["result"] = "failed"
                elif case == "observed_receipt":
                    payload["result"] = "verified_observed"
                elif case == "bad_time":
                    payload["completed_at"] = "not-a-time"
                if case == "unknown_field":
                    payload["unknown"] = True
                elif case == "bad_lock":
                    payload["lock_handoff"] = "public-observation"
                elif case == "wrong_receipt_commit":
                    payload["api_commit"] = target
                receipt = receipts / f"{previous}.json"
                if case != "missing_receipt":
                    receipt.write_text(json.dumps(payload))
                    receipt.chmod(0o666 if case == "unsafe_receipt" else 0o600)
                    if case == "symlink_receipt":
                        actual = receipts / "actual.json"
                        receipt.rename(actual)
                        receipt.symlink_to(actual)
                    elif case == "duplicate_receipt":
                        receipt.write_text(json.dumps(payload)[:-1] + ', "result":"verified"}')
                bin_dir = root / "bin"
                bin_dir.mkdir()
                curl = bin_dir / "curl"
                curl.write_text(
                    f"#!{shutil.which('bash')}\n"
                    + ("exit 22\n" if case == "curl_failure" else
                       'commit="$PREVIOUS"\n'
                       + ('[[ "${!#}" != frontend ]] || commit="$TARGET"\n'
                          if case == "drift" else "")
                       + "printf '{\"commit\":\"%s\"}' \"$commit\"\n")
                )
                if case == "duplicate_public":
                    curl.write_text(f"#!{shutil.which('bash')}\n"
                                    + "printf '{\"commit\":\"%s\",\"commit\":\"%s\"}' \"$PREVIOUS\" \"$PREVIOUS\"\n")
                curl.chmod(0o755)
                env = os.environ.copy()
                env.update(PATH=f"{bin_dir}:{env['PATH']}", PREVIOUS=previous, TARGET=target)
                harness = (
                    'set -euo pipefail\nexport PATH="$TEST_BIN:$PATH"\n'
                    + 'run_ops_python() { WELTGEWEBE_OPS_SCRIPT_DIR="$OPS" "$TEST_PYTHON" -I - "$@"; }\n'
                    + function.replace('            "curl",', f'            {str(curl)!r},')
                    .replace('["git", "--no-replace-objects"',
                             f'[{str(bin_dir / "git")!r}, "--no-replace-objects"'
                             if case == "git_failure" else '["git", "--no-replace-objects"')
                    + '\ncan_skip_migration\n'
                )
                env.update(TEST_PYTHON=os.readlink("/proc/self/exe"), TEST_BIN=str(bin_dir), OPS=str(ROOT / "scripts/ops"), SOURCE_CHECKOUT=str(source),
                           STATE_ROOT=str(state), COMMIT="f" * 40 if case == "unknown_commit" else target,
                           API_URL="api", FRONTEND_URL="frontend")
                if case == "git_failure":
                    git = bin_dir / "git"
                    git.write_text(f"#!{shutil.which('bash')}\nexit 128\n")
                    git.chmod(0o755)
                result = run(["bash", "-c", harness], env=env, check=False)
                self.assertEqual(result.returncode == 0, case == "unchanged", result.stderr)


class GitFixtureIsolationTests(unittest.TestCase):
    def test_run_ignores_inherited_global_git_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            hooks = root / "hooks"
            hooks.mkdir()
            pre_push = hooks / "pre-push"
            pre_push.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            pre_push.chmod(0o755)
            global_config = root / "global.gitconfig"
            global_config.write_text(
                f"[core]\n\thooksPath = {hooks}\n",
                encoding="utf-8",
            )
            remote = root / "remote.git"
            seed = root / "seed"

            with mock.patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": str(global_config),
                    "GIT_CONFIG_NOSYSTEM": "1",
                },
            ):
                run(["git", "init", "--bare", str(remote)])
                run(["git", "init", "-b", "main", str(seed)])
                run(["git", "config", "user.name", "Integration Test"], cwd=seed)
                run(
                    ["git", "config", "user.email", "integration@example.invalid"],
                    cwd=seed,
                )
                (seed / "fixture.txt").write_text("fixture\n", encoding="utf-8")
                run(["git", "add", "fixture.txt"], cwd=seed)
                run(["git", "commit", "-m", "fixture"], cwd=seed)
                run(["git", "remote", "add", "origin", str(remote)], cwd=seed)
                result = run(["git", "push", "-u", "origin", "main"], cwd=seed)

            self.assertEqual(result.returncode, 0)

    def test_privileged_skips_without_passwordless_sudo(self) -> None:
        denied = subprocess.CompletedProcess(
            args=["/usr/bin/sudo", "-n", "true"],
            returncode=1,
            stdout="",
            stderr="sudo: a password is required",
        )
        with (
            mock.patch.object(os, "geteuid", return_value=1000),
            mock.patch.object(shutil, "which", return_value="/usr/bin/sudo"),
            mock.patch.object(subprocess, "run", return_value=denied) as run_mock,
        ):
            with self.assertRaisesRegex(unittest.SkipTest, "passwordless sudo"):
                DeployExactCommitIntegrationTests.privileged(["chown", "target"])
        run_mock.assert_called_once_with(
            ["/usr/bin/sudo", "-n", "true"],
            text=True,
            capture_output=True,
            check=False,
        )

    def test_timer_status_shim_is_rootless_and_strict(self) -> None:
        # This helper is test-only. Run the fixture under a normal user, even
        # when root-only integration cases cannot execute without sudo.
        with tempfile.TemporaryDirectory(prefix="timer-status-fixture-") as tmp:
            fixture = object.__new__(DeployExactCommitIntegrationTests)
            fixture.bin = Path(tmp)
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    shim = fixture._stub_reconciler_timer(enabled=enabled)
                    try:
                        for args, expected in (
                            (["is-enabled", "--quiet", "weltgewebe-production-reconcile.timer"], 0 if enabled else 1),
                            (["is-active", "--quiet", "weltgewebe-production-reconcile.timer"], 0 if enabled else 1),
                            (["is-active", "--quiet", "unrelated.service"], 94),
                        ):
                            with self.subTest(argv=args):
                                observed = subprocess.run(
                                    [str(shim), *args],
                                    capture_output=True,
                                    text=True,
                                    timeout=5,
                                    check=False,
                                )
                                self.assertEqual(observed.returncode, expected, observed.stderr)
                    finally:
                        shim.unlink()
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_docker_shim_expands_schauwerk_drift_controls(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            case = object.__new__(DeployExactCommitIntegrationTests)
            case.bin = Path(raw_root) / "bin"
            case.bin.mkdir()
            case.make_command_shims()
            rendered = (case.bin / "docker").read_text(encoding="utf-8")

        self.assertIn('${TEST_PUBLIC_SCHAUWERK_REVISION_BROKEN:-0}', rendered)
        self.assertIn('${TEST_DEPLOY_MARKER:-}', rendered)
        self.assertNotIn(r'\${TEST_PUBLIC_SCHAUWERK_REVISION_BROKEN:-0}', rendered)
        self.assertNotIn(r'\${TEST_DEPLOY_MARKER:-}', rendered)


class DeployExactCommitIntegrationTests(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.addCleanup(self.restore_test_ownership)
        self.remote = self.root / "remote.git"
        self.source = self.root / "source"
        self.seed = self.root / "seed"
        self.releases = self.root / "releases"
        self.state = self.root / "state"
        self.runtime_env = self.root / "runtime.env"
        self.bin = self.root / "bin"
        self.artifact = self.state / "artifacts" / "web.tar.gz"
        self.runtime_env.write_text("TEST_RUNTIME=1\n", encoding="utf-8")
        self.bin.mkdir()

        run(["git", "init", "--bare", str(self.remote)])
        run(["git", "init", "-b", "main", str(self.seed)])
        run(["git", "config", "user.name", "Integration Test"], cwd=self.seed)
        run(
            ["git", "config", "user.email", "integration@example.invalid"],
            cwd=self.seed,
        )
        (self.seed / "apps/web").mkdir(parents=True)
        (self.seed / "scripts").mkdir()
        (self.seed / "map-style").mkdir()
        (self.seed / "apps/web/placeholder.txt").write_text("web\n", encoding="utf-8")
        (self.seed / "map-style/style-germany.json").write_text(
            '{"name":"Germany fixture"}\n', encoding="utf-8"
        )
        (self.seed / "map-style/style-germany-dark.json").write_text(
            '{"name":"Germany dark fixture"}\n', encoding="utf-8"
        )
        self.schauwerk_manifest = self.root / "schauwerk-manifest.json"
        self.schauwerk_manifest.write_text(
            json.dumps(
                {
                    "schema_version": "schauwerk-standalone-editor-manifest.v2",
                    "editor_engine": "schauwerk-native-diagram-v1",
                    "cutover_status": "native-primary-with-legacy-compatibility",
                    "native_renderer": {
                        "renderer": "schauwerk-native-diagram-v1",
                        "api_path": "/schaubild/api/native-viewer",
                        "public_base_path": "/schaubild",
                    },
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        (self.seed / "infra/schauwerk-editor").mkdir(parents=True)
        (self.seed / "infra/schauwerk-editor/release-lock.json").write_text(
            json.dumps(
                {
                    "schema_version": "weltgewebe-schauwerk-runtime-lock.v1",
                    "source_repository": "heimgewebe/schauwerk",
                    "source_commit": "c" * 40,
                    "image_repository": "ghcr.io/heimgewebe/schauwerk-schaubild",
                    "image_digest": "sha256:" + "d" * 64,
                    "public_base_path": "/schaubild",
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        up_script = self.seed / "scripts/weltgewebe-up"
        up_script.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                if [[ -e /proc/$$/fd/9 ]]; then
                  printf 'production lock descriptor leaked into weltgewebe-up\n' >&2
                  exit 94
                fi
                if [[ -n "${TEST_UP_UMASK_LOG:-}" ]]; then
                  umask >> "$TEST_UP_UMASK_LOG"
                fi
                if [[ -n "${TEST_UP_LOG:-}" ]]; then
                  printf '%s\n' "$*" >> "$TEST_UP_LOG"
                fi
                if [[ ("${ADVANCE_REMOTE_ON_MIGRATION:-0}" == "1" && " $* " == *" --deploy-scope migration "*) || ("${ADVANCE_REMOTE_ON_DEPLOY:-0}" == "1" && " $* " != *" --deploy-scope migration "*) ]]; then
                  work="$(mktemp -d)"
                  git clone --quiet "$TEST_REMOTE" "$work/repo"
                  git -C "$work/repo" config user.name "Integration Test"
                  git -C "$work/repo" config user.email "integration@example.invalid"
                  printf 'advanced\\n' > "$work/repo/advanced.txt"
                  git -C "$work/repo" add advanced.txt
                  git -C "$work/repo" commit --quiet -m advance
                  git -C "$work/repo" push --quiet origin HEAD:main
                  rm -rf "$work"
                fi
                if [[ "${BREAK_REMOTE_ON_MIGRATION:-0}" == "1" && " $* " == *" --deploy-scope migration "* ]]; then
                  mv "$TEST_REMOTE" "${TEST_REMOTE}.offline"
                fi
                if [[ "${FAIL_FULL_DEPLOY:-0}" == "1" && " $* " != *" --deploy-scope migration "* ]]; then
                  exit 42
                fi
                if [[ "${TEMPFAIL_FULL_DEPLOY:-0}" == "1" && " $* " != *" --deploy-scope migration "* ]]; then
                  exit 75
                fi
                if [[ -n "${TEST_DEPLOY_MARKER:-}" && " $* " != *" --deploy-scope migration "* ]]; then
                  touch "$TEST_DEPLOY_MARKER"
                fi
                """
            ),
            encoding="utf-8",
        )
        up_script.chmod(0o755)
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "fixture"], cwd=self.seed)
        run(["git", "remote", "add", "origin", str(self.remote)], cwd=self.seed)
        run(["git", "push", "-u", "origin", "main"], cwd=self.seed)
        run(
            [
                "git",
                "--git-dir",
                str(self.remote),
                "symbolic-ref",
                "HEAD",
                "refs/heads/main",
            ]
        )
        run(["git", "clone", "--no-local", "--branch", "main", str(self.remote), str(self.source)])
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.source).stdout.strip()

        (self.source / "build/basemap").mkdir(parents=True)
        (self.source / "build/basemap/map.pmtiles").write_bytes(b"pmtiles")
        germany_pmtiles = self.source / "build/basemap/basemap-germany-fixture.pmtiles"
        germany_meta = self.source / "build/basemap/basemap-germany-fixture.meta.json"
        germany_pmtiles.write_bytes(b"PMTiles" + b"\0" * 120)
        germany_meta.write_text('{"fixture":true}\n', encoding="utf-8")
        (self.source / "build/basemap/basemap-germany.pmtiles").symlink_to(germany_pmtiles.name)
        (self.source / "build/basemap/basemap-germany.meta.json").symlink_to(germany_meta.name)

        self.make_artifact()
        self.make_hold_test_fixture()
        self.make_command_shims()

        run(
            self.privileged(
                [
                    "chown",
                    "-R",
                    "root:root",
                    str(self.source),
                    str(self.state),
                    str(self.runtime_env),
                ]
            )
        )
        run(
            self.privileged(
                [
                    "chmod",
                    "-R",
                    "go-w",
                    str(self.source),
                    str(self.state),
                    str(self.runtime_env),
                ]
            )
        )

        # Model the production trust boundary: an unprivileged test runner
        # may write sibling artifacts but must not replace this root-owned
        # source checkout. The root-owned sticky parent protects the existing
        # child while allowing the test runner group to manage its own files.
        run(self.privileged(["chown", f"root:{os.getgid()}", str(self.root)]))
        run(self.privileged(["chmod", "1770", str(self.root)]))

    def assert_path_absent_as_root(self, path: Path) -> None:
        # Keep the protected fixture permissions identical to production.
        result = run(self.privileged(["test", "!", "-e", str(path)]), check=False)
        self.assertEqual(result.returncode, 0, f"expected absent fixture path: {path}")

    def restore_test_ownership(self) -> None:
        if not self.root.exists():
            return
        try:
            command = self.privileged(
                [
                    "chown",
                    "-R",
                    f"{os.getuid()}:{os.getgid()}",
                    str(self.root),
                ]
            )
        except unittest.SkipTest:
            return
        run(command, check=False)

    @staticmethod
    def privileged(argv: list[str]) -> list[str]:
        if os.geteuid() == 0:
            return argv
        sudo = shutil.which("sudo")
        if sudo is None:
            raise unittest.SkipTest(
                "sudo is required for the root-bound deployment integration test"
            )
        probe = subprocess.run(
            [sudo, "-n", "true"],
            text=True,
            capture_output=True,
            check=False,
        )
        if probe.returncode != 0:
            raise unittest.SkipTest(
                "passwordless sudo is unavailable for the root-bound deployment integration test"
            )
        return [sudo, "-n", *argv]

    def make_artifact(self, *, basemap_variant: str = "germany") -> None:
        tree = self.root / "artifact-tree/build"
        if tree.parent.exists():
            shutil.rmtree(tree.parent)
        (tree / "_app").mkdir(parents=True)
        (tree / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
        (tree / "_app/version.json").write_text(
            json.dumps({"commit": self.commit, "version": self.commit[:8]}) + "\n",
            encoding="utf-8",
        )
        # The source checkout is intentionally root-owned after fixture setup.
        # Hash it through the test's existing scoped sudo reader instead of
        # bypassing the ownership boundary or copying the protected file.
        germany_style_sha = run(
            self.privileged([
                "sha256sum", str(self.source / "map-style/style-germany.json")
            ])
        ).stdout.split()[0]
        self.assertRegex(germany_style_sha, r"^[0-9a-f]{64}$")
        if basemap_variant == "germany":
            identity = {
                "schema_version": 1,
                "mode": "local-sovereign",
                "variant": "germany",
                "style_path": "/local-basemap/style-germany.json",
                "source_commit": self.commit,
                "style_sha256": germany_style_sha,
            }
        elif basemap_variant == "regional":
            identity = {
                "schema_version": 1,
                "mode": "local-sovereign",
                "variant": "regional",
                "style_path": "/local-basemap/style.json",
                "source_commit": self.commit,
                "style_sha256": "0" * 64,
            }
        else:
            raise ValueError(f"unsupported fixture basemap variant: {basemap_variant}")
        (tree / "_app/basemap-build.json").write_text(
            json.dumps(identity, sort_keys=True) + "\n", encoding="utf-8"
        )
        # Artifact storage is also deliberately root-owned in this fixture.
        run(self.privileged([
            "install", "-d", "-o", "root", "-g", "root", "-m", "0700",
            str(self.artifact.parent),
        ]))
        staged_artifact = self.root / "web-artifact-staging.tar.gz"
        with tarfile.open(staged_artifact, "w:gz") as bundle:
            bundle.add(tree, arcname="build")
        staged_artifact_sha = run(
            ["sha256sum", str(staged_artifact)]
        ).stdout.split()[0]
        if os.access(self.artifact.parent, os.W_OK):
            staged_artifact.replace(self.artifact)
        else:
            run(
                self.privileged(
                    [
                        "install",
                        "-o",
                        "root",
                        "-g",
                        "root",
                        "-m",
                        "0600",
                        str(staged_artifact),
                        str(self.artifact),
                    ]
                )
            )
            staged_artifact.unlink()
        self.artifact_sha = staged_artifact_sha

    def make_hold_test_fixture(self) -> None:
        """Run copied production scripts against a separate root-owned test grant.

        Only the temporary script copies bind the test checker; no environment
        override or writable authorizer is introduced in production entrypoints.
        """
        self.test_ops = self.root / "test-ops"
        self.test_ops.mkdir(mode=0o755)
        self.test_deploy_script = self.test_ops / DEPLOY_SCRIPT.name
        self.test_reconcile_script = self.test_ops / RECONCILE_SCRIPT.name
        self.test_hold_checker = self.test_ops / "verify_production_hold_release.py"
        self.hold_etc = self.root / "hold-etc"
        self.hold_file = self.hold_etc / "weltgewebe" / "production-hold-release.json"
        self.hold_data = {
            "schema_version": 1,
            "kind": "weltgewebe.production-hold-release.v1",
            "environment": "production",
            "decision": "release",
            "commit": self.commit,
            "schaubild_image_digest": "sha256:" + "d" * 64,
            "offhost_age_recovery_sha256": "1" * 64,
            "restic_authority_sha256": "2" * 64,
            "privacy_acceptance_sha256": "3" * 64,
            "alarm_delivery_sha256": "4" * 64,
            "human_acknowledgement_sha256": "5" * 64,
            "approved_at": "2026-10-24T07:00:00+00:00",
            "authorized_by": "operator:isolated-test-fixture",
        }
        run(self.privileged([
            "install", "-d", "-o", "root", "-g", "root", "-m", "0700",
            str(self.hold_etc), str(self.hold_file.parent),
        ]))
        self.install_root_json(self.hold_file, self.hold_data)
        checker_source = (ROOT / "scripts/ops/verify_production_hold_release.py").read_text(
            encoding="utf-8"
        )
        original_root = 'HOLD_ROOT = Path("/etc")'
        if checker_source.count(original_root) != 1:
            raise AssertionError("test HOLD checker source changed unexpectedly")
        checker_source = checker_source.replace(
            original_root,
            f"HOLD_ROOT = Path({str(self.hold_etc)!r})",
            1,
        )
        self.test_hold_checker.write_text(checker_source, encoding="utf-8")
        self.test_hold_checker.chmod(0o755)

        assignment = 'AUTHORIZER="/usr/local/libexec/weltgewebe-verify-production-hold-release"'
        for source, target in (
            (DEPLOY_SCRIPT, self.test_deploy_script),
            (RECONCILE_SCRIPT, self.test_reconcile_script),
        ):
            content = source.read_text(encoding="utf-8")
            if content.count(assignment) != 1:
                raise AssertionError(f"production HOLD assignment changed: {source.name}")
            target.write_text(
                content.replace(assignment, f'AUTHORIZER="{self.test_hold_checker}"', 1),
                encoding="utf-8",
            )
            target.chmod(0o755)
        shutil.copy2(
            ROOT / "scripts/ops/weltgewebe_secure_receipt_io.py",
            self.test_ops / "weltgewebe_secure_receipt_io.py",
        )
        run(self.privileged(["chown", "-R", "root:root", str(self.test_ops)]))
        run(self.privileged(["chmod", "go-w", str(self.test_ops)]))

    def make_command_shims(self) -> None:
        docker = self.bin / "docker"
        docker.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                expected_config="$WELTGEWEBE_DEPLOY_STATE_ROOT/docker-config"
                [[ "${DOCKER_CONFIG:-}" == "$expected_config" ]] || {
                  printf 'unexpected DOCKER_CONFIG: %s\n' "${DOCKER_CONFIG:-<unset>}" >&2
                  exit 91
                }
                [[ -d "$DOCKER_CONFIG" ]] || {
                  printf 'DOCKER_CONFIG directory is missing\n' >&2
                  exit 92
                }
                [[ "$(stat -c %a "$DOCKER_CONFIG")" == "700" ]] || {
                  printf 'DOCKER_CONFIG mode is not 700\n' >&2
                  exit 93
                }
                if [[ "$1" == "system" && "${2:-}" == "df" ]]; then
                  printf '{"Active":"0","Reclaimable":"0B","Size":"0B","TotalCount":"0","Type":"Build Cache"}\n'
                  exit 0
                fi
                if [[ "$1" == "ps" && "$*" == *"label=com.docker.compose.service=schaubild"* ]]; then
                  printf 'schaubild-runtime\n'
                  exit 0
                fi
                if [[ "$1" == "image" && "${2:-}" == "inspect" ]]; then
                  if [[ "${3:-}" == "--format" && "${4:-}" == '{{json .Config.Labels}}' ]]; then
                    printf '{"org.opencontainers.image.revision":"cccccccccccccccccccccccccccccccccccccccc","org.opencontainers.image.source":"https://github.com/heimgewebe/schauwerk"}\n'
                  fi
                  exit 0
                fi
                if [[ "$1" == "pull" ]]; then
                  exit 0
                fi
                if [[ "$1" == "inspect" && "${2:-}" == "--format" ]]; then
                  case "${3:-}" in
                    '{{.Config.Image}}')
                      printf 'ghcr.io/heimgewebe/schauwerk-schaubild@sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd\n'
                      ;;
                    '{{json .Config.Labels}}')
                      if [[ "${TEST_PUBLIC_SCHAUWERK_REVISION_BROKEN:-0}" == "1" && ( -z "${TEST_DEPLOY_MARKER:-}" || ! -e "$TEST_DEPLOY_MARKER" ) ]]; then
                        printf '{"org.opencontainers.image.revision":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","org.opencontainers.image.source":"https://github.com/heimgewebe/schauwerk"}\\n'
                      else
                        printf '{"org.opencontainers.image.revision":"cccccccccccccccccccccccccccccccccccccccc","org.opencontainers.image.source":"https://github.com/heimgewebe/schauwerk"}\\n'
                      fi
                      ;;
                    '{{if .State.Health}}{{.State.Health.Status}}{{end}}')
                      if [[ "${TEST_SCHAUWERK_HEALTH_STARTING_ONCE:-0}" == "1" ]]; then
                        health_state_file="$WELTGEWEBE_DEPLOY_STATE_ROOT/schaubild-health-probe-count"
                        if [[ ! -e "$health_state_file" ]]; then
                          : > "$health_state_file"
                          printf 'starting\n'
                          exit 0
                        fi
                      fi
                      printf 'healthy\n'
                      ;;
                    *)
                      exit 97
                      ;;
                  esac
                  exit 0
                fi
                cat "$TEST_WEB_ARTIFACT"
                """
            ),
            encoding="utf-8",
        )
        docker.chmod(0o755)

        real_df = shutil.which("df")
        if real_df is None:
            raise RuntimeError("df is required by the reconciler integration fixture")
        df = self.bin / "df"
        df.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                if [[ "${1:-}" == "-B1" && "${2:-}" == "--output=avail" ]]; then
                  printf 'Avail\n100000000000\n'
                  exit 0
                fi
                exec __REAL_DF__ "$@"
                """
            ).replace("__REAL_DF__", shlex.quote(real_df)),
            encoding="utf-8",
        )
        df.chmod(0o755)

        curl = self.bin / "curl"
        curl.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                headers=""
                range=""
                url="${!#}"
                while (($#)); do
                  case "$1" in
                    -D)
                      headers="$2"
                      shift 2
                      ;;
                    --range)
                      range="$2"
                      shift 2
                      ;;
                    *) shift ;;
                  esac
                done
                public_commit="${PUBLIC_COMMIT:-$TEST_COMMIT}"
                if [[ -n "${TEST_DEPLOY_MARKER:-}" && -e "$TEST_DEPLOY_MARKER" ]]; then
                  public_commit="$TEST_COMMIT"
                fi
                if [[ "$url" == *"/schaubild/manifest.json" ]]; then
                  if [[ "${TEST_PUBLIC_SCHAUWERK_MANIFEST_BROKEN:-0}" == "1" && ( -z "${TEST_DEPLOY_MARKER:-}" || ! -e "$TEST_DEPLOY_MARKER" ) ]]; then
                    printf '{"fixture":"stale-schauwerk"}\n'
                  else
                    cat "$TEST_SCHAUWERK_MANIFEST"
                  fi
                elif [[ "$url" == *"/api/version" ]]; then
                  if [[ -n "$headers" ]]; then
                    {
                      printf 'HTTP/1.1 200 OK\\r\\n'
                      printf 'X-Weltgewebe-API-Build: %s\\r\\n' "$public_commit"
                      printf 'X-Weltgewebe-Build: %s\\r\\n' "${public_commit:0:8}"
                      printf '\\r\\n'
                    } > "$headers"
                  fi
                  printf '{"commit":"%s","version":"0.1.0"}\\n' "$public_commit"
                elif [[ "$url" == *"/_app/basemap-build.json" ]]; then
                  public_variant="${TEST_PUBLIC_BASEMAP_VARIANT:-germany}"
                  if [[ -n "${TEST_DEPLOY_MARKER:-}" && -e "$TEST_DEPLOY_MARKER" ]]; then
                    public_variant="germany"
                  fi
                  if [[ "$public_variant" == "germany" ]]; then
                    style_sha="$(sha256sum "$WELTGEWEBE_SOURCE_CHECKOUT/map-style/style-germany.json" | awk '{print $1}')"
                    printf '{"schema_version":1,"mode":"local-sovereign","variant":"germany","style_path":"/local-basemap/style-germany.json","source_commit":"%s","style_sha256":"%s"}\\n' \
                      "$public_commit" "$style_sha"
                  else
                    printf '{"schema_version":1,"mode":"local-sovereign","variant":"regional","style_path":"/local-basemap/style.json","source_commit":"%s","style_sha256":"%064d"}\\n' \
                      "$public_commit" 0
                  fi
                elif [[ "$url" == *"/local-basemap/style-germany.json" ]]; then
                  if [[ "${TEST_PUBLIC_LIGHT_STYLE_BROKEN:-0}" == "1" ]]; then
                    printf '{"name":"broken light style"}\\n'
                  else
                    cat "$WELTGEWEBE_SOURCE_CHECKOUT/map-style/style-germany.json"
                  fi
                elif [[ "$url" == *"/local-basemap/style-germany-dark.json" ]]; then
                  if [[ "${TEST_PUBLIC_DARK_STYLE_BROKEN:-0}" == "1" ]]; then
                    printf '{"name":"broken dark style"}\\n'
                  else
                    cat "$WELTGEWEBE_SOURCE_CHECKOUT/map-style/style-germany-dark.json"
                  fi
                elif [[ "$url" == *"/local-basemap/basemap-germany.pmtiles" ]]; then
                  [[ "$range" == "0-126" ]] || exit 98
                  pmtiles="$WELTGEWEBE_SOURCE_CHECKOUT/build/basemap/basemap-germany.pmtiles"
                  size="$(stat -Lc %s "$pmtiles")"
                  if [[ "${TEST_PUBLIC_PMTILES_RANGE_BROKEN:-0}" == "1" ]]; then
                    {
                      printf 'HTTP/1.1 200 OK\\r\\n'
                      printf 'Content-Type: application/octet-stream\\r\\n'
                      printf 'Content-Length: 127\\r\\n'
                      printf '\\r\\n'
                    } > "$headers"
                  else
                    {
                      printf 'HTTP/1.1 206 Partial Content\\r\\n'
                      printf 'Content-Type: application/octet-stream\\r\\n'
                      printf 'Accept-Ranges: bytes\\r\\n'
                      printf 'Content-Range: bytes 0-126/%s\\r\\n' "$size"
                      printf 'Content-Length: 127\\r\\n'
                      printf '\\r\\n'
                    } > "$headers"
                  fi
                  head -c 127 "$pmtiles"
                else
                  printf '{"commit":"%s","version":"%s"}\\n' \
                    "$public_commit" "${public_commit:0:8}"
                fi
                """
            ).lstrip(),
            encoding="utf-8",
        )
        curl.chmod(0o755)

        verifier = self.bin / "verify-public"
        verifier.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import sys
                from datetime import datetime, timezone
                from pathlib import Path

                args = sys.argv[1:]
                commit = args[args.index("--expected-commit") + 1]
                output = Path(args[args.index("--output") + 1])
                marker = os.environ.get("TEST_DEPLOY_MARKER")
                deployed = marker is None or Path(marker).exists()
                observed_commit = commit if deployed else os.environ["PUBLIC_COMMIT"]
                passed = observed_commit == commit
                artifact_tree = {
                    "schema_version": 1,
                    "sha256": "a" * 64,
                    "file_count": 103,
                    "compile_revision": observed_commit,
                    "provenance": "unattested",
                    "error": None,
                }
                payload = {
                    "schema_version": int(
                        os.environ.get("TEST_PUBLIC_VERIFICATION_SCHEMA", "3")
                    ),
                    "expected_commit": commit,
                    "verified_at": datetime.now(timezone.utc).isoformat(),
                    "pass": passed,
                    "status": os.environ.get(
                        "TEST_PUBLIC_VERIFICATION_STATUS",
                        "consistency_pass_unattested" if passed else "failed",
                    ),
                    "pass_scope": os.environ.get(
                        "TEST_PUBLIC_PASS_SCOPE",
                        "identity_and_declared_artifact_consistency" if passed else "none",
                    ),
                    "identity_verified": passed,
                    "artifact_tree_declaration_verified": passed,
                    "attestation_verified": (
                        os.environ.get("TEST_PUBLIC_ATTESTATION_VERIFIED", "0") == "1"
                    ),
                    "provenance_status": "unattested",
                    "reasons": [] if passed else ["public commit differs"],
                    "limitations": [
                        "the public verifier does not reconstruct the deployed artifact tree",
                        "artifact provenance is explicitly unattested",
                    ] if passed else [],
                    "frontend": {
                        "url": "https://example.invalid/_app/version.json",
                        "status": 200,
                        "commit": observed_commit,
                        "version": observed_commit[:8],
                        "headers": {"cache-control": "no-store"},
                        "error": None,
                        "artifact_tree": artifact_tree,
                    },
                    "api": {
                        "url": "https://example.invalid/api/version",
                        "status": 200,
                        "commit": observed_commit,
                        "version": "0.1.0",
                        "headers": {
                            "x-weltgewebe-api-build": observed_commit,
                            "x-weltgewebe-build": observed_commit[:8],
                        },
                        "error": None,
                        "artifact_tree": None,
                    },
                }
                if os.environ.get("TEST_PUBLIC_EXTRA_FIELD"):
                    payload["untrusted_extension"] = "value"
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(payload) + "\\n", encoding="utf-8")
                raise SystemExit(0 if passed else 1)
                """
            ),
            encoding="utf-8",
        )
        verifier.chmod(0o755)

        blocking_verifier = self.bin / "blocking-verify-public"
        blocking_verifier.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                : > "$TEST_LOCK_OWNER_READY"
                while [[ ! -e "$TEST_LOCK_OWNER_RELEASE" ]]; do
                  sleep 0.02
                done
                exec "$TEST_VERIFY_PUBLIC" "$@"
                """
            ),
            encoding="utf-8",
        )
        blocking_verifier.chmod(0o755)

        forbidden_deploy = self.bin / "forbidden-deploy"
        forbidden_deploy.write_text("#!/usr/bin/env bash\nexit 99\n", encoding="utf-8")
        forbidden_deploy.chmod(0o755)

        tempfail_deploy = self.bin / "tempfail-deploy"
        tempfail_deploy.write_text("#!/usr/bin/env bash\nexit 75\n", encoding="utf-8")
        tempfail_deploy.chmod(0o755)

        inherited_deploy = self.bin / "inherited-deploy"
        inherited_deploy.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                exec 9<> "$TEST_INHERITED_LOCK_TARGET"
                flock -n 9
                if [[ "${TEST_CLOSE_INHERITED_FD:-0}" == "1" ]]; then
                  exec 9>&-
                fi
                exec "$TEST_DEPLOY_SCRIPT" "$@"
                """
            ),
            encoding="utf-8",
        )
        inherited_deploy.chmod(0o755)

        exit_code_deploy = self.bin / "exit-code-deploy"
        exit_code_deploy.write_text(
            '#!/usr/bin/env bash\nexit "${TEST_DEPLOY_EXIT_CODE:?}"\n',
            encoding="utf-8",
        )
        exit_code_deploy.chmod(0o755)

        terminal_receipt_deploy = self.bin / "terminal-receipt-deploy"
        terminal_receipt_deploy.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                commit = args[args.index("--commit") + 1]
                receipt = (
                    Path(os.environ["WELTGEWEBE_DEPLOY_STATE_ROOT"])
                    / "receipts"
                    / f"{commit}.json"
                )
                receipt.parent.mkdir(parents=True, exist_ok=True)
                schema_version = int(os.environ.get("TEST_DEPLOY_RECEIPT_SCHEMA", "5"))
                payload = {
                    "schema_version": schema_version,
                    "commit": commit,
                    "result": os.environ["TEST_DEPLOY_RECEIPT_RESULT"],
                    "lock_domain": "weltgewebe-production-deployment-v1",
                    "lock_owner_entrypoint": "reconciler",
                    "lock_handoff": "inherited",
                    "deploy_invocation_id": os.environ[
                        "WELTGEWEBE_DEPLOY_INVOCATION_ID"
                    ],
                }
                if schema_version != 5:
                    payload.pop("deploy_invocation_id")
                receipt.write_text(json.dumps(payload) + "\\n", encoding="utf-8")
                shape = os.environ.get("TEST_DEPLOY_RECEIPT_SHAPE", "regular")
                if shape == "mode":
                    receipt.chmod(0o666)
                elif shape == "owner":
                    os.chown(receipt, 65534, 65534)
                elif shape == "hardlink":
                    os.link(receipt, receipt.with_name(f"{receipt.name}.alias"))
                elif shape == "symlink":
                    receipt.unlink()
                    receipt.symlink_to(Path(os.environ["WELTGEWEBE_RUNTIME_ENV"]))
                elif shape == "oversize":
                    receipt.write_bytes(b"x" * 1048577)
                elif shape != "regular":
                    raise SystemExit(f"unknown receipt shape: {shape}")
                raise SystemExit(int(os.environ["TEST_DEPLOY_EXIT_CODE"]))
                """
            ),
            encoding="utf-8",
        )
        terminal_receipt_deploy.chmod(0o755)

        contention_receipt_deploy = self.bin / "contention-receipt-deploy"
        contention_receipt_deploy.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                commit = args[args.index("--commit") + 1]
                receipt = (
                    Path(os.environ["WELTGEWEBE_DEPLOY_STATE_ROOT"])
                    / "receipts"
                    / "last-contention.json"
                )
                receipt.parent.mkdir(parents=True, exist_ok=True)
                schema_version = int(os.environ.get("TEST_CONTENTION_SCHEMA", "2"))
                payload = {
                    "schema_version": schema_version,
                    "kind": "weltgewebe_production_lock_contention",
                    "requested_commit": commit,
                    "lock_domain": "weltgewebe-production-deployment-v1",
                    "entrypoint": "reconciler",
                    "result": "already_running",
                    "deploy_invocation_id": os.environ[
                        "WELTGEWEBE_DEPLOY_INVOCATION_ID"
                    ],
                }
                if schema_version != 2:
                    payload.pop("deploy_invocation_id")
                receipt.write_text(json.dumps(payload) + "\\n", encoding="utf-8")
                shape = os.environ.get("TEST_CONTENTION_RECEIPT_SHAPE", "regular")
                if shape == "mode":
                    receipt.chmod(0o666)
                elif shape == "owner":
                    os.chown(receipt, 65534, 65534)
                elif shape == "hardlink":
                    os.link(receipt, receipt.with_name(f"{receipt.name}.alias"))
                elif shape == "symlink":
                    receipt.unlink()
                    receipt.symlink_to(Path(os.environ["WELTGEWEBE_RUNTIME_ENV"]))
                elif shape == "oversize":
                    receipt.write_bytes(b"x" * 1048577)
                elif shape != "regular":
                    raise SystemExit(f"unknown contention receipt shape: {shape}")
                raise SystemExit(75)
                """
            ),
            encoding="utf-8",
        )
        contention_receipt_deploy.chmod(0o755)

        lock_contention_deploy = self.bin / "lock-contention-deploy"
        lock_contention_deploy.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                set -euo pipefail
                exec 9<> "$WELTGEWEBE_DEPLOY_STATE_ROOT/production-deployment.lock"
                exec "$TEST_DEPLOY_SCRIPT" "$@"
                """
            ),
            encoding="utf-8",
        )
        lock_contention_deploy.chmod(0o755)

        successful_deploy = self.bin / "successful-deploy"
        successful_deploy.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            ': "${TEST_DEPLOY_MARKER:?}"\n'
            'touch "$TEST_DEPLOY_MARKER"\n',
            encoding="utf-8",
        )
        successful_deploy.chmod(0o755)

    def base_environment(self) -> dict[str, str]:
        inherited_path = os.environ.get("PATH", "/usr/bin:/bin")
        return {
            **GIT_MAINTENANCE_ENV,
            "PATH": f"{self.bin}:{inherited_path}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "WELTGEWEBE_SOURCE_CHECKOUT": str(self.source),
            "WELTGEWEBE_RELEASE_ROOT": str(self.releases),
            "WELTGEWEBE_RUNTIME_ENV": str(self.runtime_env),
            "WELTGEWEBE_DEPLOY_STATE_ROOT": str(self.state),
            "WELTGEWEBE_ARCHIVE_VALIDATOR": str(VALIDATOR),
            "WELTGEWEBE_FRONTEND_VERSION_URL": (
                "https://example.invalid/_app/version.json"
            ),
            "WELTGEWEBE_FRONTEND_BASEMAP_IDENTITY_URL": (
                "https://example.invalid/_app/basemap-build.json"
            ),
            "WELTGEWEBE_FRONTEND_BASEMAP_LIGHT_STYLE_URL": (
                "https://example.invalid/local-basemap/style-germany.json"
            ),
            "WELTGEWEBE_FRONTEND_BASEMAP_DARK_STYLE_URL": (
                "https://example.invalid/local-basemap/style-germany-dark.json"
            ),
            "WELTGEWEBE_FRONTEND_BASEMAP_PMTILES_URL": (
                "https://example.invalid/local-basemap/basemap-germany.pmtiles"
            ),
            "WELTGEWEBE_API_VERSION_URL": "https://example.invalid/api/version",
            "WELTGEWEBE_SCHAUWERK_MANIFEST_URL": (
                "https://example.invalid/schaubild/manifest.json"
            ),
            "TEST_COMMIT": self.commit,
            "TEST_SCHAUWERK_MANIFEST": str(
                getattr(self, "schauwerk_manifest", self.root / "schauwerk-manifest.json")
            ),
            "TEST_REMOTE": str(self.remote),
            "TEST_WEB_ARTIFACT": str(self.artifact),
            "TEST_UP_LOG": str(self.root / "weltgewebe-up.log"),
            "TEST_UP_UMASK_LOG": str(self.root / "weltgewebe-up-umask.log"),
        }

    def deploy(
        self,
        *,
        advance: bool,
        advance_after_migration: bool = False,
        break_remote_after_migration: bool = False,
        fail_full: bool = False,
        umask: str | None = None,
        recover_pending: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        deploy_env = self.base_environment()
        deploy_env["ADVANCE_REMOTE_ON_DEPLOY"] = "1" if advance else "0"
        deploy_env["ADVANCE_REMOTE_ON_MIGRATION"] = (
            "1" if advance_after_migration else "0"
        )
        deploy_env["BREAK_REMOTE_ON_MIGRATION"] = (
            "1" if break_remote_after_migration else "0"
        )
        deploy_env["FAIL_FULL_DEPLOY"] = "1" if fail_full else "0"
        command = [
            "env",
            *[f"{key}={value}" for key, value in deploy_env.items()],
            str(self.test_deploy_script),
            "--commit",
            self.commit,
            "--web-artifact",
            str(self.artifact),
            "--web-sha256",
            self.artifact_sha,
        ]
        if recover_pending:
            command.append("--recover-pending")
        if umask is not None:
            command = [
                "bash",
                "-c",
                'umask "$1"; shift; exec "$@"',
                "bash",
                umask,
                *command,
            ]
        return run(self.privileged(command), check=False)

    def deploy_with_inherited_handoff(
        self,
        *,
        environment_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        lock_target = self.state / "production-deployment.lock"
        deploy_env = self.base_environment()
        deploy_env.update(
            {
                "WELTGEWEBE_PRODUCTION_LOCK_FD": "9",
                "WELTGEWEBE_PRODUCTION_LOCK_DOMAIN": (
                    "weltgewebe-production-deployment-v1"
                ),
                "WELTGEWEBE_PRODUCTION_LOCK_OWNER_ENTRYPOINT": "reconciler",
                "WELTGEWEBE_DEPLOY_INVOCATION_ID": "a" * 64,
                "TEST_INHERITED_LOCK_TARGET": str(lock_target),
                "TEST_DEPLOY_SCRIPT": str(self.test_deploy_script),
            }
        )
        if environment_overrides:
            deploy_env.update(environment_overrides)
        argv = self.privileged(
            [
                "env",
                *[f"{key}={value}" for key, value in deploy_env.items()],
                str(self.bin / "inherited-deploy"),
                "--commit",
                self.commit,
                "--web-artifact",
                str(self.artifact),
                "--web-sha256",
                self.artifact_sha,
            ]
        )
        return run(argv, check=False)

    def install_root_text(self, path: Path, content: str) -> None:
        source = (
            self.root
            / f"receipt-source-{len(list(self.root.glob('receipt-source-*')))}.json"
        )
        source.write_text(content, encoding="utf-8")
        run(
            self.privileged(
                [
                    "install",
                    "-d",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    "-m",
                    "0700",
                    str(path.parent),
                ]
            )
        )
        run(
            self.privileged(
                [
                    "install",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    "-m",
                    "0600",
                    str(source),
                    str(path),
                ]
            )
        )

    def install_root_json(self, path: Path, payload: dict[str, object]) -> None:
        self.install_root_text(path, json.dumps(payload) + "\n")

    def reconcile_existing_public_commit(
        self, *, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        reconcile_env = self.base_environment()
        reconcile_env.update(
            {
                "WELTGEWEBE_BUILD_USER": "root",
                "WELTGEWEBE_LIVE_VERIFIER": str(self.bin / "verify-public"),
                "WELTGEWEBE_DEPLOY_HELPER": str(self.bin / "forbidden-deploy"),
                "WELTGEWEBE_MIN_FREE_KIB": "1",
            }
        )
        if extra_env:
            reconcile_env.update(extra_env)
        argv = self.privileged(
            [
                "env",
                *[f"{key}={value}" for key, value in reconcile_env.items()],
                str(self.test_reconcile_script),
            ]
        )
        return run(argv, check=False)

    def reconcile_stale_public_commit(
        self,
        *,
        advance_after_migration: bool = False,
        advance_during_deploy: bool = False,
        deploy_helper: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        reconcile_env = self.base_environment()
        reconcile_env.update(
            {
                "WELTGEWEBE_BUILD_USER": "root",
                "WELTGEWEBE_LIVE_VERIFIER": str(self.bin / "verify-public"),
                "WELTGEWEBE_DEPLOY_HELPER": str(deploy_helper or self.test_deploy_script),
                "WELTGEWEBE_MIN_FREE_KIB": "1",
                "PUBLIC_COMMIT": "0" * 40,
                "TEST_DEPLOY_MARKER": str(self.root / "deploy-complete"),
                "ADVANCE_REMOTE_ON_MIGRATION": (
                    "1" if advance_after_migration else "0"
                ),
                "ADVANCE_REMOTE_ON_DEPLOY": "1" if advance_during_deploy else "0",
            }
        )
        if extra_env:
            reconcile_env.update(extra_env)
        argv = self.privileged(
            [
                "env",
                *[f"{key}={value}" for key, value in reconcile_env.items()],
                str(self.test_reconcile_script),
            ]
        )
        return run(argv, check=False)

    def test_hold_blocks_missing_wrong_commit_and_oci_before_deploy_effects(self) -> None:
        for case in ("missing", "wrong_commit", "wrong_digest"):
            with self.subTest(case=case):
                if case == "missing":
                    run(self.privileged(["rm", "--", str(self.hold_file)]))
                else:
                    blocked = dict(self.hold_data)
                    if case == "wrong_commit":
                        blocked["commit"] = "0" * 40
                    else:
                        blocked["schaubild_image_digest"] = "sha256:" + "e" * 64
                        self.assertNotEqual(
                            blocked["schaubild_image_digest"],
                            self.hold_data["schaubild_image_digest"],
                        )
                    self.install_root_json(self.hold_file, blocked)
                result = self.reconcile_stale_public_commit(
                    deploy_helper=self.test_deploy_script
                )
                self.assertNotEqual(result.returncode, 0)
                if case == "wrong_commit":
                    # A valid but different HOLD is a pending release, not a
                    # failed production deployment or authorization bypass.
                    self.assertEqual(result.returncode, 76)
                    self.assertIn("production_reconcile=awaiting_approval", result.stdout)
                    self.assertIn("reason=routine_not_enabled", result.stdout)
                    self.assertIn("no_deploy_effects=true", result.stdout)
                    self.assertNotIn("production_hold_release=blocked:", result.stderr)
                else:
                    self.assertIn("production_hold_release=blocked:", result.stderr)
                if case == "wrong_digest":
                    self.assertIn("Schaubild OCI digest differs", result.stderr)
                self.assertFalse((self.root / "weltgewebe-up.log").exists())
                self.assertFalse((self.root / "deploy-complete").exists())

    def test_routine_rejection_reports_distinct_pending_reason_without_effects(self) -> None:
        root_grant = {**self.hold_data, "routine_web_releases": True}
        self.install_root_json(self.hold_file, root_grant)
        self.install_root_text(self.state / "production-deployment.lock", "")
        (self.seed / "non-ui.txt").write_text("outside approved routine scope\n")
        run(["git", "add", "non-ui.txt"], cwd=self.seed)
        run(["git", "commit", "-m", "non-UI successor"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        result = self.reconcile_stale_public_commit(deploy_helper=self.test_deploy_script)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 76, result.stdout + result.stderr)
        self.assertIn("production_reconcile=awaiting_approval", result.stdout)
        self.assertIn("reason=routine_admission_rejected", result.stdout)
        self.assertIn("no_deploy_effects=true", result.stdout)
        self.assertIn("routine release changes a non-UI path", result.stderr)
        self.assertEqual(json.loads(self.hold_file.read_text()), root_grant)
        self.assertFalse((self.hold_file.parent / "production-routine-release.json").exists())
        self.assertFalse((self.root / "weltgewebe-up.log").exists())
        self.assertFalse((self.root / "deploy-complete").exists())

    def test_routine_ui_successor_uses_existing_reconciler_without_rewriting_hold(self) -> None:
        self.exercise_routine_successor(renderer_change=False)

    def test_routine_renderer_successor_uses_existing_reconciler_without_rewriting_hold(self) -> None:
        self.exercise_routine_successor(renderer_change=True)

    def exercise_routine_successor(self, *, renderer_change: bool) -> None:
        baseline = self.commit
        root_grant = {**self.hold_data, "routine_web_releases": True}
        if renderer_change:
            root_grant["routine_schaubild_releases"] = True
        self.install_root_json(self.hold_file, root_grant)
        self.install_root_text(self.state / "production-deployment.lock", "")
        checker = run(self.privileged(["cat", str(self.test_hold_checker)])).stdout
        insertion = 'if __name__ == "__main__":'
        self.assertEqual(checker.count(insertion), 1)
        checker = checker.replace(insertion, (
            "def verify_standing_recovery(*args, **kwargs):\n"
            "    return {'bundle_sha256': 'a' * 64, 'local_recovery': "
            "{'backup_manifest_sha256': 'b' * 64, 'restore_proof_sha256': 'c' * 64}}\n"
            "def verify_required_main_ci(commit):\n"
            "    return {'ci_run_id': 123, 'ci_run_attempt': 2, 'required_gate_job_id': 456}\n"
            "def verify_standing_schaubild_release(repository, target, **kwargs):\n"
            "    lock = read_locked_image_identity(repository, target, **kwargs)\n"
            "    return {'consumer_commit': target, 'source_commit': lock['source_commit'], "
            "'image_digest': lock['image_digest'], 'manifest_digest': 'sha256:' + '1'*64, "
            "'config_digest': 'sha256:' + '2'*64, 'platform': 'linux/amd64', "
            "'producer_run_id': 321, 'producer_run_attempt': 1, 'build_smoke_job_id': 654, "
            "'publish_job_id': 987, 'release_authorized': False}\n\n"
        ) + insertion)
        self.install_root_text(self.test_hold_checker, checker)
        run(self.privileged(["chmod", "0755", str(self.test_hold_checker)]))
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "routine.ts").write_text("export const routine = true;\n")
        if renderer_change:
            lock = self.seed / "infra/schauwerk-editor/release-lock.json"
            record = json.loads(lock.read_text())
            record.update(source_commit="f" * 40, image_digest="sha256:" + "e" * 64)
            lock.write_text(json.dumps(record))
            docker = self.bin / "docker"
            source = docker.read_text()
            self.assertIn("d" * 64, source)
            self.assertIn("c" * 40, source)
            docker.write_text(source.replace("d" * 64, "e" * 64).replace("c" * 40, "f" * 40))
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "routine successor"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        self.assertNotEqual(self.commit, baseline)
        self.make_artifact()
        result = self.reconcile_stale_public_commit(deploy_helper=self.test_deploy_script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("production_routine_release=admitted", result.stdout)
        self.assertIn("production_reconcile=verified", result.stdout)
        self.assertEqual(json.loads(run(self.privileged(["cat", str(self.hold_file)])).stdout), root_grant)
        receipt = json.loads(run(self.privileged(["cat", str(self.hold_file.parent / "production-routine-release.json")])).stdout)
        self.assertEqual(receipt["commit"], self.commit)
        self.assertEqual(receipt["schema_version"], 3 if renderer_change else 2)
        if renderer_change:
            self.assertEqual(receipt["schaubild_image_digest"], "sha256:" + "e" * 64)
            self.assertEqual(receipt["schaubild_release_evidence"]["consumer_commit"], self.commit)
            self.assertEqual(receipt["schaubild_release_evidence"]["producer_run_id"], 321)
        self.assertEqual(receipt["ci_run_id"], 123)
        self.assertEqual(receipt["ci_run_attempt"], 2)
        self.assertEqual(receipt["required_gate_job_id"], 456)
        self.assertEqual(receipt["recovery_bundle_sha256"], "a" * 64)
        self.assertEqual(receipt["local_backup_manifest_sha256"], "b" * 64)
        self.assertEqual(receipt["local_restore_proof_sha256"], "c" * 64)
        marker = self.root / "deploy-complete"
        self.assertTrue(marker.exists())
        receipt_path = self.hold_file.parent / "production-routine-release.json"
        admitted_bytes = run(self.privileged(["cat", str(receipt_path)])).stdout
        log = self.root / "weltgewebe-up.log"
        previous_calls = run(self.privileged(["cat", str(log)])).stdout

        # Recovery may go stale after a successful admission. The unchanged
        # healthy deployment needs no API call or new admission, but a retry
        # with live identity drift must verify current evidence again.
        checker = run(self.privileged(["cat", str(self.test_hold_checker)])).stdout
        checker = checker.replace(insertion, (
            "def verify_standing_recovery(*args, **kwargs):\n"
            "    raise HoldReleaseError('fixture stale recovery')\n\n"
        ) + insertion)
        self.install_root_text(self.test_hold_checker, checker)
        run(self.privileged(["chmod", "0755", str(self.test_hold_checker)]))
        result = self.reconcile_existing_public_commit(extra_env={"PUBLIC_COMMIT": self.commit})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("production_reconcile=noop", result.stdout)
        self.assertEqual(run(self.privileged(["cat", str(receipt_path)])).stdout, admitted_bytes)
        self.assertEqual(run(self.privileged(["cat", str(log)])).stdout, previous_calls)

        run(self.privileged(["rm", "--", str(marker)]))
        result = self.reconcile_stale_public_commit(deploy_helper=self.test_deploy_script)
        self.assertEqual(result.returncode, 76, result.stdout + result.stderr)
        self.assertIn("reason=routine_refresh_rejected", result.stdout)
        self.assertIn("fixture stale recovery", result.stderr)
        self.assertEqual(run(self.privileged(["cat", str(receipt_path)])).stdout, admitted_bytes)
        self.assertEqual(run(self.privileged(["cat", str(log)])).stdout, previous_calls)
        self.assertFalse(marker.exists())

        # Direct root invocation shares the production lock. It must not
        # bypass recovery freshness by reusing an old derived admission.
        direct = self.deploy(advance=False)
        self.assertNotEqual(direct.returncode, 0, direct.stdout + direct.stderr)
        self.assertIn("fixture stale recovery", direct.stderr)
        self.assertEqual(run(self.privileged(["cat", str(log)])).stdout, previous_calls)
        self.assertFalse(marker.exists())
        self.restore_test_ownership()

    def test_reconciler_repairs_same_commit_regional_public_bundle(self) -> None:
        marker = self.root / "deploy-complete"
        result = self.reconcile_existing_public_commit(
            extra_env={
                "WELTGEWEBE_DEPLOY_HELPER": str(self.test_deploy_script),
                "PUBLIC_COMMIT": self.commit,
                "TEST_PUBLIC_BASEMAP_VARIANT": "regional",
                "TEST_DEPLOY_MARKER": str(marker),
            }
        )
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())
        self.assertIn("reason=basemap_identity_drift", result.stdout)
        self.assertIn("production_reconcile=verified", result.stdout)
        self.assertNotIn("production_reconcile=noop", result.stdout)

    def test_same_commit_repair_reuses_verified_archive(self) -> None:
        self.exercise_verified_archive_repair(corrupt=False)

    def test_same_commit_repair_refuses_corrupt_verified_archive(self) -> None:
        self.exercise_verified_archive_repair(corrupt=True)

    def test_same_commit_repair_rebuilds_missing_verified_archive(self) -> None:
        self.exercise_verified_archive_repair(corrupt=False, missing=True)

    def exercise_verified_archive_repair(self, *, corrupt: bool, missing: bool = False) -> None:
        initial = self.reconcile_stale_public_commit()
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        receipt_path = self.state / "receipts" / f"{self.commit}.json"

        def read(path):
            return run(self.privileged(["cat", str(path)])).stdout

        before = read(receipt_path)
        current_dir = Path(run(self.privileged(["readlink", "-f",
            str(self.state / "current-release")])).stdout.strip())
        previous_dir = current_dir.parent / ("f" * 40)
        run(self.privileged(["mkdir", "-p", str(previous_dir)]))
        marker = self.state / "previous-release"
        run(self.privileged(["ln", "-sfn", str(previous_dir), str(marker)]))
        digest = json.loads(before)["web_artifact_sha256"]
        archive = self.state / "artifacts" / f"web-{self.commit}-{digest}.tar.gz"
        legacy = self.state / "artifacts" / f"web-{self.commit}.tar.gz"
        if missing:
            run(self.privileged(["rm", str(archive)]))
        else:
            run(self.privileged(["mv", str(archive), str(legacy)]))
        if corrupt:
            self.install_root_text(legacy, "corrupt")
        calls = read(self.root / "weltgewebe-up.log")
        run(self.privileged(["rm", str(self.root / "deploy-complete")]))
        # Disable the build adapter: only the verified historical archive
        # can satisfy this repair.
        docker = self.bin / "docker"
        source = docker.read_text()
        endpoint = 'cat "$TEST_WEB_ARTIFACT"'
        self.assertEqual(source.count(endpoint), 1)
        if not missing:
            docker.write_text(source.replace(endpoint, 'exit 91', 1))
        result = self.reconcile_stale_public_commit(
            extra_env={"PUBLIC_COMMIT": self.commit,
                       "TEST_PUBLIC_SCHAUWERK_MANIFEST_BROKEN": "1"})
        if corrupt:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("verified web artifact cannot be reused", result.stderr)
            self.assertEqual(read(receipt_path), before)
            self.assertEqual(read(self.root / "weltgewebe-up.log"), calls)
            self.assert_path_absent_as_root(archive)
        elif missing:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("production_reconcile=reuse_verified_artifact", result.stdout)
            self.assertIn("production_reconcile=verified", result.stdout)
            self.assertEqual(json.loads(read(receipt_path))["result"], "verified")
            self.restore_test_ownership()
            self.assertTrue(archive.exists())
        else:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("production_reconcile=reuse_verified_artifact", result.stdout)
            self.assertEqual(json.loads(read(receipt_path))["web_artifact_sha256"], digest)
            self.assertIn("production_reconcile=verified", result.stdout)
            self.restore_test_ownership()
            self.assertEqual(archive.read_bytes(), legacy.read_bytes())
        self.assertEqual(run(self.privileged(["readlink", str(marker)])).stdout.strip(),
                         str(previous_dir))
        self.restore_test_ownership()

    def test_reconciler_keeps_same_commit_germany_public_bundle_as_noop(self) -> None:
        result = self.reconcile_existing_public_commit(
            extra_env={"PUBLIC_COMMIT": self.commit}
        )
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("production_reconcile=noop", result.stdout)
        self.assertIn("basemap_variant=germany", result.stdout)
        self.assertIn("schauwerk_release=verified", result.stdout)
        self.assertNotIn("reason=basemap_identity_drift", result.stdout)
        self.assertNotIn("reason=schaubild_runtime_image_identity_drift", result.stdout)

    def test_reconciler_repairs_same_commit_with_stale_public_schauwerk_release(self) -> None:
        marker = self.root / "deploy-complete"
        result = self.reconcile_existing_public_commit(
            extra_env={
                "WELTGEWEBE_DEPLOY_HELPER": str(self.test_deploy_script),
                "PUBLIC_COMMIT": self.commit,
                "TEST_PUBLIC_SCHAUWERK_MANIFEST_BROKEN": "1",
                "TEST_DEPLOY_MARKER": str(marker),
            }
        )
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())
        self.assertIn("reason=schaubild_runtime_image_identity_drift", result.stdout)
        self.assertIn("production_reconcile=verified", result.stdout)
        self.assertNotIn("production_reconcile=noop", result.stdout)

    def test_reconciler_repairs_same_commit_with_schauwerk_source_label_drift(self) -> None:
        marker = self.root / "deploy-complete"
        result = self.reconcile_existing_public_commit(
            extra_env={
                "WELTGEWEBE_DEPLOY_HELPER": str(self.test_deploy_script),
                "PUBLIC_COMMIT": self.commit,
                "TEST_PUBLIC_SCHAUWERK_REVISION_BROKEN": "1",
                "TEST_DEPLOY_MARKER": str(marker),
            }
        )
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())
        self.assertIn("reason=schaubild_runtime_image_identity_drift", result.stdout)
        self.assertIn("production_reconcile=verified", result.stdout)
        self.assertNotIn("production_reconcile=noop", result.stdout)

    def assert_reconciler_rejects_broken_public_germany_delivery(
        self, environment_flag: str
    ) -> None:
        result = self.reconcile_existing_public_commit(
            extra_env={"PUBLIC_COMMIT": self.commit, environment_flag: "1"}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reason=basemap_identity_drift", result.stdout)
        self.assertNotIn("production_reconcile=noop", result.stdout)

    def test_reconciler_rejects_same_commit_with_broken_public_germany_light_style(
        self,
    ) -> None:
        self.assert_reconciler_rejects_broken_public_germany_delivery(
            "TEST_PUBLIC_LIGHT_STYLE_BROKEN"
        )

    def test_reconciler_rejects_same_commit_with_broken_public_germany_dark_style(
        self,
    ) -> None:
        self.assert_reconciler_rejects_broken_public_germany_delivery(
            "TEST_PUBLIC_DARK_STYLE_BROKEN"
        )

    def test_reconciler_rejects_same_commit_without_public_germany_pmtiles_range(
        self,
    ) -> None:
        self.assert_reconciler_rejects_broken_public_germany_delivery(
            "TEST_PUBLIC_PMTILES_RANGE_BROKEN"
        )

    def test_reconciler_rejects_same_commit_public_bundle_with_missing_germany_pmtiles_alias(
        self,
    ) -> None:
        run(
            self.privileged(
                [
                    "rm",
                    "-f",
                    str(self.source / "build/basemap/basemap-germany.pmtiles"),
                ]
            )
        )
        result = self.reconcile_existing_public_commit(
            extra_env={"PUBLIC_COMMIT": self.commit}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("production_reconcile=noop", result.stdout)
        self.assertIn(
            "required nationwide Germany basemap alias is missing: basemap-germany.pmtiles",
            result.stderr,
        )

    def test_reconciler_rejects_same_commit_public_bundle_with_broken_germany_meta_alias(
        self,
    ) -> None:
        meta_alias = self.source / "build/basemap/basemap-germany.meta.json"
        run(self.privileged(["rm", "-f", str(meta_alias)]))
        run(
            self.privileged(
                [
                    "ln",
                    "-s",
                    "missing-germany.meta.json",
                    str(meta_alias),
                ]
            )
        )
        result = self.reconcile_existing_public_commit(
            extra_env={"PUBLIC_COMMIT": self.commit}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("production_reconcile=noop", result.stdout)
        self.assertIn(
            "required nationwide Germany basemap alias is broken: basemap-germany.meta.json",
            result.stderr,
        )

    def test_reconciler_rejects_a_regional_frontend_artifact(self) -> None:
        self.make_artifact(basemap_variant="regional")
        result = self.reconcile_stale_public_commit()
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("frontend basemap build identity mismatch", result.stderr)
        self.assertFalse((self.root / "deploy-complete").exists())

    def test_reconciler_exports_private_docker_config_to_build(self) -> None:
        result = self.reconcile_stale_public_commit()
        docker_config = self.state / "docker-config"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(docker_config.stat().st_uid, 0)
        self.assertEqual(docker_config.stat().st_gid, 0)
        self.assertEqual(docker_config.stat().st_mode & 0o777, 0o700)
        self.restore_test_ownership()
        receipt = json.loads(
            (self.state / "reconcile-receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "verified")
        deployment_receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(
            deployment_receipt["lock_domain"], "weltgewebe-production-deployment-v1"
        )
        self.assertEqual(deployment_receipt["lock_owner_entrypoint"], "reconciler")
        self.assertEqual(deployment_receipt["lock_handoff"], "inherited")
        self.assertRegex(
            deployment_receipt["deploy_invocation_id"],
            r"^[0-9a-f]{64}$",
        )

    def test_reconciler_projects_migration_only_supersession_exactly(self) -> None:
        result = self.reconcile_stale_public_commit(advance_after_migration=True)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("production_reconcile=superseded_after_migration", result.stdout)
        deploy_receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        reconcile_receipt = json.loads(
            (self.state / "reconcile-receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(deploy_receipt["result"], "superseded_after_migration")
        self.assertEqual(reconcile_receipt["result"], "superseded_after_migration")
        self.assertIn("full deploy skipped", reconcile_receipt["detail"])
        deploy_calls = (self.root / "weltgewebe-up.log").read_text().splitlines()
        self.assertEqual(len(deploy_calls), 1)
        self.assertIn("--deploy-scope migration", deploy_calls[0])
        self.assertFalse((self.root / "deploy-complete").exists())

    def test_reconciler_projects_post_deploy_supersession_exactly(self) -> None:
        result = self.reconcile_stale_public_commit(advance_during_deploy=True)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("production_reconcile=superseded_after_deploy", result.stdout)
        deploy_receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        reconcile_receipt = json.loads(
            (self.state / "reconcile-receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(deploy_receipt["result"], "superseded_after_deploy")
        self.assertEqual(reconcile_receipt["result"], "superseded_after_deploy")
        self.assertIn("full deploy completed", reconcile_receipt["detail"])
        deploy_calls = (self.root / "weltgewebe-up.log").read_text().splitlines()
        self.assertEqual(len(deploy_calls), 2)
        self.assertTrue((self.root / "deploy-complete").exists())

    def test_reconciler_settles_successful_helper_after_main_advance_without_baseline(self) -> None:
        wrapper = self.bin / "interrupted-after-success"
        wrapper.write_text(
            '#!/usr/bin/env bash\nset -euo pipefail\n'
            '"$TEST_DEPLOY_SCRIPT" "$@"\nexit 42\n', encoding="utf-8"
        )
        wrapper.chmod(0o755)
        result = self.reconcile_stale_public_commit(
            deploy_helper=wrapper, extra_env={"TEST_DEPLOY_SCRIPT": str(self.test_deploy_script)})
        self.assertNotEqual(result.returncode, 0)
        failed = self.commit
        pending = self.state / "reconcile-receipts" / f"{failed}.json"

        def read(path):
            return run(self.privileged(["cat", str(path)])).stdout

        original = json.loads(read(pending))
        self.assertEqual(original["result"], "deployment_failed")
        self.assertNotIn("rollback_baseline", original)
        helper_path = self.state / "receipts" / f"{failed}.json"
        helper = read(helper_path)
        self.assertEqual(json.loads(helper)["result"], "verified")
        self.assertEqual(json.loads(helper)["deploy_invocation_id"], original["deploy_invocation_id"])
        calls = read(self.root / "weltgewebe-up.log")
        grant = read(self.hold_file)
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "next.ts").write_text("export const next = true;\n")
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "successor after interrupted helper"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        retry = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "forbidden-deploy",
            extra_env={"PUBLIC_COMMIT": failed, "TEST_COMMIT": failed})
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("production_reconcile=settled_verified", retry.stdout)
        settled = json.loads(read(pending))
        self.assertEqual(settled["result"], "superseded_after_verify")
        self.assertEqual(settled["observed_main"], self.commit)
        self.assertEqual(settled["web_artifact_sha256"], original["web_artifact_sha256"])
        self.assertEqual(read(helper_path), helper)
        self.assertEqual(read(self.hold_file), grant)
        self.assertEqual(read(self.root / "weltgewebe-up.log"), calls)
        self.assert_path_absent_as_root(self.state / "reconcile-receipts" / f"{self.commit}.json")
        self.restore_test_ownership()

    def test_reconciler_settles_successful_interrupted_helper_without_redeploy(self) -> None:
        wrapper = self.bin / "interrupted-after-success"
        wrapper.write_text(
            '#!/usr/bin/env bash\nset -euo pipefail\n'
            '"$TEST_DEPLOY_SCRIPT" "$@"\nexit 42\n', encoding="utf-8"
        )
        wrapper.chmod(0o755)
        result = self.reconcile_stale_public_commit(
            deploy_helper=wrapper, extra_env={"TEST_DEPLOY_SCRIPT": str(self.test_deploy_script)}
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("deploy helper failed with exit code 42", result.stderr)
        pending_path = self.state / "reconcile-receipts" / f"{self.commit}.json"
        helper_path = self.state / "receipts" / f"{self.commit}.json"

        def read(path):
            return run(self.privileged(["cat", str(path)])).stdout

        pending = read(pending_path)
        helper = read(helper_path)
        self.assertEqual(json.loads(pending)["result"], "deployment_failed")
        self.assertEqual(json.loads(helper)["result"], "verified")
        self.assertEqual(json.loads(pending)["deploy_invocation_id"],
                         json.loads(helper)["deploy_invocation_id"])
        calls = read(self.root / "weltgewebe-up.log")
        self.install_root_json(helper_path, {**json.loads(helper), "deploy_invocation_id": "f" * 64})
        retry = self.reconcile_stale_public_commit(deploy_helper=self.bin / "forbidden-deploy")
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(read(pending_path), pending)
        self.install_root_json(helper_path, json.loads(helper))
        digest = json.loads(pending)["web_artifact_sha256"]
        artifact = self.state / "artifacts" / f"web-{self.commit}-{digest}.tar.gz"
        held = artifact.with_suffix(".held")
        run(self.privileged(["mv", str(artifact), str(held)]))
        self.install_root_text(artifact, "corrupt")
        retry = self.reconcile_stale_public_commit(deploy_helper=self.bin / "forbidden-deploy")
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(read(pending_path), pending)
        run(self.privileged(["mv", "-f", str(held), str(artifact)]))
        retry = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "forbidden-deploy",
            extra_env={"TEST_PUBLIC_VERIFICATION_SCHEMA": "99"},
        )
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(read(pending_path), pending)
        retry = self.reconcile_stale_public_commit(deploy_helper=self.bin / "forbidden-deploy")
        self.restore_test_ownership()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("production_reconcile=settled_verified", retry.stdout)
        self.assertEqual((self.root / "weltgewebe-up.log").read_text(), calls)
        self.assertEqual(json.loads(helper_path.read_text()), json.loads(helper))
        verified = json.loads(pending_path.read_text())
        self.assertEqual(verified["result"], "verified")
        self.assertEqual(verified["web_artifact_sha256"], digest)
        self.assertEqual(json.loads((self.state / "reconcile-receipts/last-verified.json").read_text()), verified)

    def test_reconciler_binds_verified_legacy_rollback_baseline(self) -> None:
        self.exercise_legacy_rollback_baseline(schema4=False)

    def test_reconciler_binds_schema4_direct_rollback_baseline(self) -> None:
        self.exercise_legacy_rollback_baseline(schema4=True)

    def exercise_legacy_rollback_baseline(self, *, schema4: bool) -> None:
        baseline = self.commit
        initial = self.reconcile_stale_public_commit()
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        receipt_path = self.state / "receipts" / f"{baseline}.json"

        def read(path):
            return run(self.privileged(["cat", str(path)])).stdout

        before = read(receipt_path)
        if schema4:
            legacy_receipt = json.loads(before)
            legacy_receipt.update(schema_version=4, lock_owner_entrypoint="deploy-helper", lock_handoff="direct")
            del legacy_receipt["deploy_invocation_id"]
            self.install_root_json(receipt_path, legacy_receipt)
            before = read(receipt_path)
        digest = json.loads(before)["web_artifact_sha256"]
        archive = self.state / "artifacts" / f"web-{baseline}-{digest}.tar.gz"
        legacy = self.state / "artifacts" / f"web-{baseline}.tar.gz"
        run(self.privileged(["mv", str(archive), str(legacy)]))
        run(self.privileged(["rm", str(self.state / "reconcile-receipts/last-verified.json")]))
        run(self.privileged(["rm", str(self.root / "deploy-complete")]))
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "next.ts").write_text("export const next = true;\n")
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "next release"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        self.install_root_json(self.hold_file, {**self.hold_data, "commit": self.commit})
        self.make_artifact()
        # A corrupt legacy archive cannot become a recovery candidate.
        held = legacy.with_suffix(".held")
        run(self.privileged(["mv", str(legacy), str(held)]))
        self.install_root_text(legacy, "corrupt")
        calls = read(self.root / "weltgewebe-up.log")
        refused = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "forbidden-deploy",
            extra_env={"PUBLIC_COMMIT": baseline},
        )
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("rollback baseline archive is invalid", refused.stderr)
        self.assertIn("cannot establish an exact rollback baseline", refused.stderr)
        self.assertEqual(read(self.root / "weltgewebe-up.log"), calls)
        self.assertEqual(read(receipt_path), before)
        run(self.privileged(["mv", "-f", str(held), str(legacy)]))
        failure = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "tempfail-deploy",
            extra_env={"PUBLIC_COMMIT": baseline},
        )
        self.assertNotEqual(failure.returncode, 0, failure.stdout + failure.stderr)
        self.assertIn("unexplained temporary failure", failure.stderr)
        pending = json.loads(read(self.state / "reconcile-receipts" / f"{self.commit}.json"))
        self.assertEqual(pending["rollback_baseline"], {
            "commit": baseline, "web_artifact_sha256": digest, "archive": legacy.name,
        })
        self.assertEqual(read(receipt_path), before)
        self.restore_test_ownership()
        self.assertFalse((self.state / "reconcile-receipts/last-verified.json").exists())
        self.assertEqual(json.loads((self.state / "reconcile-receipts" / f"rollback-observed-{baseline}.json").read_text())["expected_commit"], baseline)

    def test_reconciler_rolls_forward_from_unhealthy_previous_release(self) -> None:
        baseline = self.commit
        initial = self.reconcile_stale_public_commit()
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        run(self.privileged(["rm", str(self.root / "deploy-complete")]))
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "fix.ts").write_text("export const fixed = true;\n")
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "repair degraded production"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        self.install_root_json(self.hold_file, {**self.hold_data, "commit": self.commit})
        self.make_artifact()
        result = self.reconcile_stale_public_commit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("production_rollback_baseline=unavailable", result.stderr)
        self.assertIn("production_reconcile=verified", result.stdout)
        self.restore_test_ownership()
        self.assertEqual(json.loads((self.state / "reconcile-receipts" / f"{self.commit}.json").read_text())["result"], "verified")
        self.assertEqual(json.loads((self.state / "receipts" / f"{baseline}.json").read_text())["result"], "verified")

    def test_reconciler_rolls_forward_without_historical_helper_receipt(self) -> None:
        self.exercise_missing_rollback_evidence(missing_receipt=True)

    def test_reconciler_rolls_forward_without_historical_archive(self) -> None:
        self.exercise_missing_rollback_evidence(missing_receipt=False)

    def test_reconciler_rolls_forward_after_dirty_previous_release(self) -> None:
        self.exercise_missing_rollback_evidence(previous_dirty=True)

    def test_reconciler_rolls_forward_after_nonancestor_previous_release(self) -> None:
        self.exercise_missing_rollback_evidence(nonancestor=True)

    def exercise_missing_rollback_evidence(self, *, missing_receipt: bool = False,
                                           previous_dirty: bool = False,
                                           nonancestor: bool = False) -> None:
        baseline = self.commit
        initial = self.reconcile_stale_public_commit()
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        receipt_path = self.state / "receipts" / f"{baseline}.json"
        proof = json.loads(run(self.privileged(["cat", str(receipt_path)])).stdout)
        archive = self.state / "artifacts" / f"web-{baseline}-{proof['web_artifact_sha256']}.tar.gz"
        reason = "missing_verified_archive_evidence"
        if previous_dirty:
            release = Path(run(self.privileged(["readlink", "-f",
                str(self.state / "current-release")])).stdout.strip())
            self.install_root_text(release / "map-style/style-germany.json", "changed\n")
            reason = "previous_release_dirty"
        elif nonancestor:
            reason = "previous_release_not_ancestor"
        else:
            run(self.privileged(["rm", str(receipt_path if missing_receipt else archive)]))
        run(self.privileged(["rm", str(self.root / "deploy-complete")]))
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "next.ts").write_text("export const next = true;\n")
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "authorized successor without historical evidence"], cwd=self.seed)
        if nonancestor:
            # This repository and its remote are disposable integration fixtures.
            self.commit = run(["git", "commit-tree", "HEAD^{tree}", "-m",
                               "independently authorized root revision"], cwd=self.seed).stdout.strip()
            run(["git", "push", "--force", "origin", f"{self.commit}:refs/heads/main"], cwd=self.seed)
        else:
            run(["git", "push", "origin", "main"], cwd=self.seed)
            self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        self.install_root_json(self.hold_file, {**self.hold_data, "commit": self.commit})
        self.make_artifact()
        result = self.reconcile_stale_public_commit(extra_env={"PUBLIC_COMMIT": baseline})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("reason=" + reason, result.stderr)
        self.assertIn("production_reconcile=verified", result.stdout)
        self.restore_test_ownership()

    def test_reconciler_restores_compatible_application_without_data_recreation(self) -> None:
        self.exercise_runtime_rollback(data_drift=False)

    def test_reconciler_refuses_rollback_after_database_container_change(self) -> None:
        self.exercise_runtime_rollback(data_drift=True)

    def test_reconciler_resumes_interrupted_rollback_before_recreate(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, interruption="before")

    def test_reconciler_resumes_interrupted_rollback_after_recreate(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, interruption="after")

    def test_reconciler_does_not_restore_backend_change_with_same_migrations(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, backend_change=True)

    def test_reconciler_does_not_restore_compose_change_with_same_migrations(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, compose_change=True)

    def test_reconciler_restores_after_verified_forgejo_frontdoor_addition(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, edge_change=True)

    def test_reconciler_refuses_writable_forgejo_frontdoor_addition(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, unsafe_edge_change=True)

    def test_reconciler_rolls_forward_after_live_caddy_tag_drift(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, tag_drift=True)

    def test_reconciler_rolls_forward_after_live_api_tag_drift(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, api_tag_drift=True)

    def test_reconciler_restores_with_explicit_caddy_bind(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, explicit_bind=True)

    def test_reconciler_restores_exact_local_api_and_worker_image(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, exact_api_image=True)

    def test_reconciler_resumes_interrupted_exact_image_rollback(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, exact_api_image=True, interruption="after")

    def test_reconciler_refuses_mismatched_exact_worker_image(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, exact_api_image=True, api_tag_drift=True)

    def test_reconciler_rolls_back_proved_backend_without_rebuild(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, backend_change=True, proved_backend=True)

    def test_reconciler_uses_proved_backend_on_success(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, backend_change=True, proved_backend=True,
                                       successful_backend=True)

    def test_reconciler_blocks_failed_backend_proof_before_deploy(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, backend_change=True, proved_backend=True,
                                       proof_failure=True)

    def test_reconciler_refuses_substituted_proved_backend_image(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, backend_change=True, proved_backend=True,
                                       selected_drift=True)

    def test_reconciler_refuses_retained_reference_drift_after_backend_proof(self) -> None:
        self.exercise_runtime_rollback(data_drift=False, backend_change=True, proved_backend=True,
                                       retained_reference_drift=True)

    def exercise_runtime_rollback(self, *, data_drift: bool, interruption: str = "",
                                  backend_change: bool = False, compose_change: bool = False,
                                  edge_change: bool = False, unsafe_edge_change: bool = False,
                                  tag_drift: bool = False, api_tag_drift: bool = False,
                                  explicit_bind: bool = False,
                                  exact_api_image: bool = False,
                                  proved_backend: bool = False, proof_failure: bool = False,
                                  successful_backend: bool = False, selected_drift: bool = False,
                                  retained_reference_drift: bool = False) -> None:
        import hashlib
        import sys

        # Use a migration-compatible pair of real Git revisions. The Docker
        # shim models identities and command effects, not a real daemon.
        for rel, content in (
            ("apps/api/migrations/001.sql", "SELECT 1;\n"),
            ("infra/compose/compose.prod.yml", "services: {}\n"),
            ("infra/compose/compose.vps.override.yml",
             json.dumps({"services": {"caddy": {"volumes": []}, "api": {"environment": {}}}})),
            ("scripts/ops/resolve_vps_public_bind.py", "print('127.0.0.1')\n"),
            ("infra/compose/compose.api-image.override.yml",
             (ROOT / "infra/compose/compose.api-image.override.yml").read_text()),
        ):
            path = self.seed / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        if proved_backend:
            # Exercise the orchestration boundary with a deterministic proof
            # fixture; the separate OCI compatibility test uses real Docker.
            proof = self.seed / "scripts/ci/tests/test_deploy_exact_commit_integration.py"
            proof.parent.mkdir(parents=True, exist_ok=True)
            proof.write_text(
                "BACKEND_VERSION_SWITCH_PROOF_PROTOCOL = 2\n"
                "import os, re, sys\n"
                "from pathlib import Path\n"
                "assert sys.argv[1:] == ['BackendVersionSwitchProofTests']\n"
                "assert 'DATABASE_URL' not in os.environ\n"
                "assert re.fullmatch(r'[0-9a-f]{32}', os.environ['WELTGEWEBE_COMPAT_RUN_ID'])\n"
                f"Path({str(self.root / 'proof-called')!r}).write_text('one proof')\n"
                + ("raise SystemExit(23)\n" if proof_failure else
                   "print('backend_oci_version_switch=pass base=' + os.environ['WELTGEWEBE_COMPAT_BASE_COMMIT']"
                   " + ' target=' + os.environ['WELTGEWEBE_COMPAT_TARGET_COMMIT']"
                   " + ' base_image=' + os.environ['WELTGEWEBE_COMPAT_BASE_IMAGE']"
                   " + ' target_image=' + os.environ['WELTGEWEBE_COMPAT_TARGET_IMAGE']"
                   " + ' scope=synthetic_circle_session_migration_compatibility')\n")
            )
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "compatible rollback fixture"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        baseline = self.commit
        self.install_root_json(self.hold_file, {**self.hold_data, "commit": baseline})
        self.make_artifact()
        initial = self.reconcile_stale_public_commit()
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        run(self.privileged(["rm", str(self.root / "deploy-complete")]))

        apps = ["api", "ollama", "search-worker", "schaubild", "caddy"]
        services = apps + ["db", "nats"]
        def digest(value):
            return hashlib.sha256(value.encode()).hexdigest()
        api_id = digest("old-api")
        # Model a deployment with a non-eight-character native Git tag.
        native_version = run(["git", "-c", "core.abbrev=12", "rev-parse", "--short", baseline],
                             cwd=self.seed).stdout.strip()
        self.assertGreaterEqual(len(native_version), 12)
        references = {
            "api": "weltgewebe-api:" + native_version,
            "search-worker": "weltgewebe-api:" + native_version,
            "caddy": "weltgewebe-caddy",
            "ollama": "fixture/ollama@sha256:" + "1" * 64,
            "schaubild": "ghcr.io/heimgewebe/schauwerk-schaubild@sha256:" + "d" * 64,
            "db": "fixture/db@sha256:" + "2" * 64,
            "nats": "fixture/nats@sha256:" + "3" * 64,
        }
        if exact_api_image:
            references["api"] = references["search-worker"] = "sha256:" + digest("old exact API image")
        if api_tag_drift:
            references["search-worker"] = (
                "sha256:" + digest("wrong exact worker image") if exact_api_image
                else "weltgewebe-api:" + native_version[:8])
        def config_hash(service, namespace):
            return digest(service + ":" + baseline + ":" +
                          (namespace if service in ("ollama", "search-worker") else ""))
        before = {
            service: {
                "container": digest("old-" + service),
                "image": (references[service] if references[service].startswith("sha256:")
                          else "sha256:" + digest(references[service])),
                "reference": references[service],
                "config_hash": config_hash(service, api_id),
            } for service in services
        }
        simulation = self.root / "rollback-runtime.json"
        refs = {v["reference"]: v["image"] for v in before.values()}
        if tag_drift:
            refs["weltgewebe-caddy"] = "sha256:" + digest("unrelated tag")
        simulation.write_text(json.dumps({
            "base": baseline, "old": before, "current": before,
            "refs": refs,
            "calls": [], "data_drift": data_drift, "interruption": interruption,
            "exact_api_image": exact_api_image, "native_version": native_version,
            "backend_builds": [], "edge_builds": [], "selected_drift": selected_drift,
            "retained_reference_drift": retained_reference_drift,
            "expected_bind": ["192.0.2.1", "[2001:db8::1]"] if explicit_bind else None,
        }))
        docker = self.bin / "docker"
        docker.rename(self.bin / "docker-original")
        docker.write_text("#!" + sys.executable + "\n" + textwrap.dedent(r"""
            import hashlib, json, os, sys, tarfile
            from pathlib import Path
            args = sys.argv[1:]
            path = Path(os.environ["TEST_ROLLBACK_RUNTIME"])
            state = json.loads(path.read_text())
            def digest(value):
                return hashlib.sha256(value.encode()).hexdigest()
            def hashes(namespace):
                return {s: digest(s + ":" + state["base"] + ":" +
                    (namespace if s in ("ollama", "search-worker") else ""))
                    for s in state["old"]}
            def save():
                path.write_text(json.dumps(state))
            if args[0] == "build":
                if "--iidfile" in args:
                    assert args[-1] == "-"
                    assert "GIT_COMMIT_SHA=" + state["target"] in args
                    assert "org.opencontainers.image.revision=" + state["target"] in args
                    assert "weltgewebe-api:" + state["target"] in args
                    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
                        names = {member.name for member in archive}
                    assert "apps/api/src/main.rs" in names and ".git" not in names
                    assert "runtime.env" not in names
                    image = "sha256:" + digest("candidate-" + state["target"])
                    Path(args[args.index("--iidfile")+1]).write_text(image)
                    state["refs"]["weltgewebe-api:" + state["target"]] = image
                    state["backend_builds"].append(image)
                else:
                    assert args[1:3] == ["--tag", "weltgewebe-caddy:latest"]
                    assert Path(args[-1]).name == "caddy"
                    state["edge_builds"].append("caddy")
                save()
                sys.exit(0)
            if args[0] in ("container", "network", "volume") and args[1] == "ls":
                assert any(x.startswith("label=org.heimgewebe.commonthing.backend-compat=") for x in args)
                sys.exit(0)
            if args[0] == "ps":
                service = next(x.rsplit("=", 1)[1] for x in args
                               if x.startswith("label=com.docker.compose.service="))
                item = state["current"][service]
                if item is not None:
                    print(item["container"])
                sys.exit(0)
            if args[:2] == ["inspect", "--format"] and args[2].startswith("{{json .Id}}"):
                item = next(x for x in state["current"].values()
                            if x is not None and x["container"] == args[-1])
                print(" ".join(json.dumps(item[k]) for k in
                              ("container", "image", "reference", "config_hash")))
                sys.exit(0)
            if args[:3] == ["inspect", "--format", "{{.Id}} {{.Image}}"]:
                item = next(x for x in state["current"].values()
                            if x is not None and x["container"] == args[-1])
                print(item["container"], item["image"])
                sys.exit(0)
            if args[:3] == ["image", "inspect", "--format"] and "org.opencontainers.image.revision" in args[3]:
                assert args[-1] == state["backend_builds"][-1]
                print(state["target"])
                sys.exit(0)
            if args[:2] == ["inspect", "--format"] and "WELTGEWEBE_BUILD" in args[2]:
                assert args[-1] == state["current"]["caddy"]["container"]
                print("WELTGEWEBE_BUILD=" + state["native_version"])
                sys.exit(0)
            if args[:4] == ["image", "inspect", "--format", "{{.Id}}"]:
                ref = args[-1]
                known = set(state["refs"].values()) | {x["image"] for x in state["old"].values()}
                image = state["refs"].get(ref, ref if ref in known else None)
                if image is None:
                    sys.exit(1)
                print(image)
                sys.exit(0)
            if args[:2] == ["image", "tag"]:
                state["refs"][args[3]] = state["refs"].get(args[2], args[2])
                save()
                sys.exit(0)
            if args[0] == "compose" and "config" in args:
                if "--no-env-resolution" in args:
                    assert "--no-interpolate" in args and "--no-path-resolution" in args
                    files = [Path(args[i+1]) for i, value in enumerate(args) if value == "-f"]
                    assert len(files) == 2 and files[1].name == "compose.vps.override.yml"
                    print(files[1].read_text())
                    sys.exit(0)
                assert os.environ["WELTGEWEBE_API_STARTUP_MIGRATIONS"] == "verify-applied"
                expected_version = (state["native_version"] if state["exact_api_image"]
                                    else state["old"]["api"]["reference"].split(":", 1)[1])
                assert os.environ["API_VERSION"] == expected_version
                assert os.environ["WELTGEWEBE_BUILD"] == expected_version
                if state["expected_bind"]:
                    assert [os.environ["CADDY_BIND"], os.environ["CADDY_IPV6_BIND"]] == state["expected_bind"]
                model = json.load(sys.stdin)
                if "--hash" in args:
                    for service, value in hashes(model["namespace"]).items():
                        print(service, value)
                else:
                    ns = model["services"]["ollama"]["network_mode"].split(":", 1)[1]
                    assert model["services"]["search-worker"]["network_mode"] == "container:" + ns
                    rendered = {"namespace": ns}
                    if state["exact_api_image"]:
                        files = [Path(args[i+1]).name for i, value in enumerate(args) if value == "-f"]
                        assert "compose.api-image.override.yml" in files
                        assert os.environ["WELTGEWEBE_API_IMAGE_ID"] == state["old"]["api"]["image"]
                        rendered["services"] = {
                            s: {"image": state["old"][s]["image"], "pull_policy": "never"}
                            for s in ("api", "search-worker")}
                    print(json.dumps(rendered))
                sys.exit(0)
            if args[0] == "compose" and "up" in args:
                actual = args[args.index("up"):]
                apps = ["api", "ollama", "search-worker", "schaubild", "caddy"]
                assert actual == ["up", "-d", "--no-deps", "--no-build", "--pull", "never",
                    "--force-recreate", "--wait", "--wait-timeout", "120", *apps], actual
                assert Path.cwd().name == state["base"]
                if state["exact_api_image"]:
                    files = [Path(args[i+1]).name for i, value in enumerate(args) if value == "-f"]
                    assert "compose.api-image.override.yml" in files
                    assert os.environ["WELTGEWEBE_API_IMAGE_ID"] == state["old"]["api"]["image"]
                assert os.environ["WELTGEWEBE_API_STARTUP_MIGRATIONS"] == "verify-applied"
                expected_version = (state["native_version"] if state["exact_api_image"]
                                    else state["old"]["api"]["reference"].split(":", 1)[1])
                assert os.environ["API_VERSION"] == expected_version
                assert os.environ["WELTGEWEBE_BUILD"] == expected_version
                if state["expected_bind"]:
                    assert [os.environ["CADDY_BIND"], os.environ["CADDY_IPV6_BIND"]] == state["expected_bind"]
                assert all(state["refs"][state["old"][s]["reference"]] == state["old"][s]["image"] for s in apps)
                if state["interruption"] == "before":
                    state["interruption"] = ""
                    save()
                    sys.exit(42)
                namespace = digest("restored-api")
                for service in apps:
                    state["current"][service] = {**state["old"][service],
                        "container": digest("restored-" + service),
                        "config_hash": hashes(namespace)[service]}
                state["calls"].append(actual)
                interrupted = state["interruption"] == "after"
                state["interruption"] = ""
                save()
                sys.exit(42 if interrupted else 0)
            original = Path(__file__).with_name("docker-original")
            os.execvp("bash", ["bash", str(original), *args])
        """))
        docker.chmod(0o755)
        wrapper = self.bin / "partial-failure"
        wrapper.write_text("#!" + sys.executable + "\n" + textwrap.dedent(r"""
            import hashlib, json, os, subprocess, sys
            from pathlib import Path
            path = Path(os.environ["TEST_ROLLBACK_RUNTIME"])
            state = json.loads(path.read_text())
            arguments = sys.argv[1:]
            if state["backend_builds"]:
                assert arguments[arguments.index("--api-image-id")+1] == state["backend_builds"][0]
                if state["selected_drift"]:
                    arguments[arguments.index("--api-image-id")+1] = "sha256:" + "e" * 64
                if state["retained_reference_drift"]:
                    state["refs"]["weltgewebe-caddy"] = "sha256:" + "f" * 64
                    path.write_text(json.dumps(state))
            child = subprocess.run([os.environ["TEST_DEPLOY_SCRIPT"], *arguments],
                env={**os.environ, "FAIL_FULL_DEPLOY": "1"},
                pass_fds=(int(os.environ["WELTGEWEBE_PRODUCTION_LOCK_FD"]),))
            assert child.returncode != 0
            if state["selected_drift"] or state["retained_reference_drift"]:
                sys.exit(child.returncode)
            commit = sys.argv[sys.argv.index("--commit") + 1]
            receipt = json.loads((Path(os.environ["WELTGEWEBE_DEPLOY_STATE_ROOT"])
                / "receipts" / (commit + ".json")).read_text())
            assert receipt["result"] == "failed"
            assert receipt["migration_completed_at"]
            assert receipt["deploy_invocation_id"] == os.environ["WELTGEWEBE_DEPLOY_INVOCATION_ID"]
            rc = child.returncode
            path = Path(os.environ["TEST_ROLLBACK_RUNTIME"])
            state = json.loads(path.read_text())
            # Simulate partial application replacement with a missing API and
            # the mutable Caddy tag moved to a new image. Data is unchanged
            # except in the deliberate negative scenario.
            for service in ("api", "search-worker", "ollama"):
                state["current"][service] = None
            changed_image = "sha256:" + hashlib.sha256(b"new caddy").hexdigest()
            state["current"]["caddy"]["image"] = changed_image
            state["refs"]["weltgewebe-caddy"] = changed_image
            if state["data_drift"]:
                state["current"]["db"]["container"] = hashlib.sha256(b"new database").hexdigest()
            path.write_text(json.dumps(state))
            sys.exit(rc)
        """))
        wrapper.chmod(0o755)
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "next.ts").write_text("export const next = true;\n")
        if backend_change:
            source = self.seed / "apps/api/src/main.rs"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("fn main() {}\n")
        if compose_change or edge_change or unsafe_edge_change:
            path = self.seed / "infra/compose/compose.vps.override.yml"
            model = json.loads(path.read_text())
            if compose_change:
                model["services"]["api"]["environment"]["EXAMPLE"] = "changed"
            else:
                model["services"]["caddy"]["volumes"].append({
                    "type": "bind", "source": "/var/lib/forgejo-course/frontdoor",
                    "target": "/run/forgejo-frontdoor", "read_only": not unsafe_edge_change,
                    "bind": {"create_host_path": True},
                })
            path.write_text(json.dumps(model))
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "failing compatible successor"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        self.install_root_json(self.hold_file, {**self.hold_data, "commit": self.commit})
        self.make_artifact()
        state = json.loads(simulation.read_text())
        state["target"] = self.commit
        simulation.write_text(json.dumps(state))
        calls_before = run(self.privileged(["cat", str(self.root / "weltgewebe-up.log")])).stdout
        extra = {
            "PUBLIC_COMMIT": baseline,
            "TEST_ROLLBACK_RUNTIME": str(simulation),
            "TEST_DEPLOY_SCRIPT": str(self.test_deploy_script),
            "WELTGEWEBE_DEPLOY_LOCK_FILE": str(self.root / "compose-rollback.lock"),
        }
        if explicit_bind:
            extra.update(CADDY_BIND="192.0.2.1", CADDY_IPV6_BIND="[2001:db8::1]")
        if tag_drift or api_tag_drift:
            result = self.reconcile_stale_public_commit(extra_env=extra)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            reason = "live_api_version_drift" if api_tag_drift else "live_image_reference_drift"
            self.assertIn("reason=" + reason, result.stderr)
            self.assertIn("production_reconcile=verified", result.stdout)
            runtime = json.loads(run(self.privileged(["cat", str(simulation)])).stdout)
            self.assertEqual(runtime["calls"], [])
            self.assertNotIn("weltgewebe-caddy:rollback", runtime["refs"])
            self.restore_test_ownership()
            return
        result = self.reconcile_stale_public_commit(
            deploy_helper=None if successful_backend else wrapper, extra_env=extra)
        if proved_backend:
            runtime = json.loads(run(self.privileged(["cat", str(simulation)])).stdout)
            self.assertEqual(len(runtime["backend_builds"]), 1, result.stdout + result.stderr)
            chosen = runtime["backend_builds"][0]
            self.assertEqual(run(self.privileged(["cat", str(self.root / "proof-called")])).stdout,
                             "one proof")
            calls = run(self.privileged(["cat", str(self.root / "weltgewebe-up.log")])).stdout
            if proof_failure or selected_drift or retained_reference_drift:
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, calls_before)
                self.assertEqual(runtime["edge_builds"], [])
                self.assertEqual(runtime["current"], before)
                self.assertIn("exact backend version switch failed" if proof_failure
                              else "selected backend compatibility binding rejected", result.stderr)
                if retained_reference_drift:
                    self.assertIn("retained runtime image reference changed before selected deployment",
                                  result.stderr)
                self.restore_test_ownership()
                return
            self.assertEqual(runtime["edge_builds"], [], result.stdout + result.stderr)
            self.assertTrue(calls.startswith(calls_before))
            additional = calls[len(calls_before):].splitlines()
            self.assertEqual(len(additional), 1, result.stdout + result.stderr)
            self.assertIn("--no-build --api-image-id " + chosen, additional[0])
            self.assertNotIn("--force-build", additional[0])
            self.assertNotIn("--deploy-scope migration", additional[0])
            if successful_backend:
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("production_reconcile=verified", result.stdout)
                self.restore_test_ownership()
                return
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        pending = self.state / "reconcile-receipts" / f"{self.commit}.json"
        proof = run(self.privileged(["cat", str(pending)])).stdout
        record = json.loads(proof)
        runtime = json.loads(run(self.privileged(["cat", str(simulation)])).stdout)
        self.assertIn("rollback_baseline", record, result.stdout + result.stderr)
        if (backend_change and not proved_backend) or compose_change or unsafe_edge_change:
            self.assertNotIn("runtime", record["rollback_baseline"])
            self.assertEqual(record["result"], "deployment_failed")
            self.assertEqual(runtime["calls"], [])
            self.assertNotIn("weltgewebe-caddy:rollback", runtime["refs"])
            self.restore_test_ownership()
            return
        self.assertEqual(record["rollback_baseline"]["runtime"], before)
        if proved_backend:
            self.assertEqual(record["rollback_baseline"]["backend_compatibility"], {
                "target_commit": self.commit, "base_image": before["api"]["image"],
                "target_image": runtime["backend_builds"][0],
                "scope": "synthetic_circle_session_migration_compatibility"})
        if exact_api_image:
            self.assertEqual(record["rollback_baseline"]["api_version"], native_version)
        else:
            self.assertNotIn("api_version", record["rollback_baseline"])
        self.assertEqual(runtime["current"]["nats"], before["nats"])
        if interruption:
            self.assertEqual(record["result"], "deployment_failed", result.stdout + result.stderr)
            self.assertEqual(len(runtime["calls"]), int(interruption == "after"))
            failed = self.commit
            # The next scheduler cycle must recover the previous attempt,
            # even if a newer main is now available without authorization.
            (web / "next.ts").write_text("export const next = false;\n")
            run(["git", "add", "."], cwd=self.seed)
            run(["git", "commit", "-m", "newer main during recovery"], cwd=self.seed)
            run(["git", "push", "origin", "main"], cwd=self.seed)
            self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
            grant = run(self.privileged(["cat", str(self.hold_file)])).stdout
            retry = self.reconcile_stale_public_commit(
                deploy_helper=self.bin / "forbidden-deploy", extra_env=extra)
            self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
            self.assertIn("production_reconcile=recovered_interrupted_rollback", retry.stdout)
            self.assertEqual(run(self.privileged(["cat", str(self.hold_file)])).stdout, grant)
            self.assertEqual(json.loads(grant)["commit"], failed)
            record = json.loads(run(self.privileged(["cat", str(pending)])).stdout)
            runtime = json.loads(run(self.privileged(["cat", str(simulation)])).stdout)
            self.assertEqual(record["result"], "rolled_back")
            self.assertEqual(record["rollback_baseline"]["runtime"], before)
            self.assertEqual(runtime["current"]["db"], before["db"])
            self.assertEqual(runtime["current"]["nats"], before["nats"])
            self.assertEqual(len(runtime["calls"]), 1)
            self.assert_path_absent_as_root(self.state / "reconcile-receipts" / f"{self.commit}.json")
            self.restore_test_ownership()
            return
        if data_drift:
            self.assertEqual(record["result"], "deployment_failed", result.stdout + result.stderr)
            self.assertIn("database or message-bus container changed", result.stderr)
            self.assertEqual(runtime["calls"], [])
        else:
            self.assertEqual(record["result"], "rolled_back", result.stdout + result.stderr)
            self.assertIn("production_reconcile=rolled_back", result.stdout + result.stderr)
            self.assertEqual(runtime["current"]["db"], before["db"])
            self.assertEqual(len(runtime["calls"]), 1)
            self.assertEqual(runtime["refs"]["weltgewebe-caddy"], before["caddy"]["image"])
            self.assertEqual(Path(run(self.privileged(["readlink", "-f",
                str(self.state / "current-release")])).stdout.strip()).name, baseline)
            for service in apps:
                self.assertEqual(runtime["current"][service]["image"], before[service]["image"])
                self.assertNotEqual(runtime["current"][service]["container"], before[service]["container"])
            retry = self.reconcile_stale_public_commit(
                deploy_helper=self.bin / "forbidden-deploy", extra_env=extra)
            self.assertNotEqual(retry.returncode, 0)
            self.assertIn("exact target previously rolled back", retry.stderr)
            self.assertEqual(run(self.privileged(["cat", str(pending)])).stdout, proof)
        self.restore_test_ownership()

    def test_reconciler_preserves_pending_predecessor_when_main_advances(self) -> None:
        predecessor = self.commit
        grant = {**self.hold_data, "routine_web_releases": True}
        self.install_root_json(self.hold_file, grant)
        failure = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "tempfail-deploy"
        )
        self.assertNotEqual(failure.returncode, 0)
        pending = self.state / "reconcile-receipts" / f"{predecessor}.json"

        def read(path):
            return run(self.privileged(["cat", str(path)])).stdout

        before = read(pending)
        self.assertEqual(json.loads(before)["result"], "deployment_failed")
        # A newer, otherwise ordinary UI commit must not replace the grant
        # while the original invocation still needs recovery.
        web = self.seed / "apps/web/src"
        web.mkdir(parents=True)
        (web / "next.ts").write_text("export const next = true;\n")
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-m", "ordinary successor"], cwd=self.seed)
        run(["git", "push", "origin", "main"], cwd=self.seed)
        self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
        retry = self.reconcile_stale_public_commit(deploy_helper=self.bin / "forbidden-deploy")
        self.assertNotEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn(f"unsettled predecessor {predecessor}", retry.stderr)
        self.assertIn("no successor admission", retry.stderr)
        self.assertEqual(read(pending), before)
        self.assertEqual(json.loads(read(self.hold_file)), grant)
        self.restore_test_ownership()
        self.assertFalse((self.hold_file.parent / "production-routine-release.json").exists())
        self.assert_path_absent_as_root(self.state / "reconcile-receipts" / f"{self.commit}.json")
        self.assertFalse((self.root / "weltgewebe-up.log").exists())

    def test_direct_recovery_respects_pending_and_rolled_back_reconciler_attempts(self) -> None:
        failure = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "tempfail-deploy")
        self.assertNotEqual(failure.returncode, 0)
        pending = self.state / "reconcile-receipts" / f"{self.commit}.json"

        def read(path):
            return run(self.privileged(["cat", str(path)])).stdout

        original = json.loads(read(pending))
        self.assertEqual(original["result"], "deployment_failed")
        for state in ("deploying", "deployment_failed", "rolled_back"):
            with self.subTest(state=state):
                self.install_root_json(pending, {**original, "result": state})
                before = read(pending)
                result = self.deploy(advance=False)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("direct recovery must first settle", result.stderr)
                self.assertEqual(read(pending), before)
                self.assertFalse((self.root / "weltgewebe-up.log").exists())
                self.assert_path_absent_as_root(self.state / "receipts" / f"{self.commit}.json")
        self.restore_test_ownership()

    def test_explicit_direct_recovery_settles_original_pending_after_success(self) -> None:
        self.exercise_direct_pending_recovery(successor=False)

    def test_explicit_direct_recovery_settles_predecessor_after_success(self) -> None:
        self.exercise_direct_pending_recovery(successor=True)

    def test_explicit_direct_recovery_retries_suppressed_exact_commit(self) -> None:
        self.exercise_direct_pending_recovery(successor=False, suppressed=True)

    def exercise_direct_pending_recovery(self, *, successor: bool, suppressed: bool = False) -> None:
        import hashlib

        failure = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "tempfail-deploy")
        self.assertNotEqual(failure.returncode, 0)
        pending = self.state / "reconcile-receipts" / f"{self.commit}.json"
        before = run(self.privileged(["cat", str(pending)])).stdout
        original = json.loads(before)
        self.assertEqual(original["result"], "deployment_failed")
        if suppressed:
            original["result"] = "rolled_back"
            self.install_root_json(pending, original)
            before = run(self.privileged(["cat", str(pending)])).stdout
        if successor:
            web = self.seed / "apps/web/src"
            web.mkdir(parents=True)
            (web / "recover.ts").write_text("export const recovered = true;\n")
            run(["git", "add", "."], cwd=self.seed)
            run(["git", "commit", "-m", "approved recovery successor"], cwd=self.seed)
            run(["git", "push", "origin", "main"], cwd=self.seed)
            self.commit = run(["git", "rev-parse", "HEAD"], cwd=self.seed).stdout.strip()
            self.install_root_json(self.hold_file, {**self.hold_data, "commit": self.commit})
            self.make_artifact()
        refused = self.deploy(advance=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(run(self.privileged(["cat", str(pending)])).stdout, before)
        failed = self.deploy(advance=False, fail_full=True, recover_pending=True)
        self.assertNotEqual(failed.returncode, 0)
        interrupted = run(self.privileged(["cat", str(pending)])).stdout
        intent = json.loads(interrupted)
        self.assertEqual(intent["result"], "direct_recovery_pending")
        self.assertEqual(intent["direct_recovery_intent"]["prior_result"], original["result"])
        self.assertEqual(intent["deploy_invocation_id"], original["deploy_invocation_id"])
        self.assertEqual(intent["web_artifact_sha256"], original["web_artifact_sha256"])
        calls = run(self.privileged(["cat", str(self.root / "weltgewebe-up.log")])).stdout
        automatic = self.reconcile_stale_public_commit(deploy_helper=self.bin / "forbidden-deploy")
        self.assertNotEqual(automatic.returncode, 0)
        self.assertIn("explicit direct recovery remains unresolved", automatic.stderr)
        self.assertEqual(run(self.privileged(["cat", str(pending)])).stdout, interrupted)
        self.assertEqual(run(self.privileged(["cat", str(self.root / "weltgewebe-up.log")])).stdout, calls)
        recovered = self.deploy(advance=False, recover_pending=True)
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertIn("production_deployment=settled_pending_by_direct_recovery", recovered.stdout)
        settled = json.loads(run(self.privileged(["cat", str(pending)])).stdout)
        helper = json.loads(run(self.privileged(["cat", str(self.state / "receipts" / f"{self.commit}.json")])).stdout)
        self.assertEqual(settled["result"], "settled_by_direct_recovery")
        self.assertEqual(settled["deploy_invocation_id"], original["deploy_invocation_id"])
        self.assertEqual(settled["web_artifact_sha256"], original["web_artifact_sha256"])
        self.assertEqual(settled["direct_recovery"]["prior_result"], original["result"])
        self.assertEqual(settled["direct_recovery"]["commit"], self.commit)
        self.assertEqual(settled["direct_recovery"]["web_artifact_sha256"], self.artifact_sha)
        self.assertEqual(settled["direct_recovery"]["helper_payload_sha256"],
            hashlib.sha256(json.dumps(helper, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
        self.restore_test_ownership()

    def test_explicit_direct_recovery_requires_pending_invocation(self) -> None:
        result = self.deploy(advance=False, recover_pending=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("explicit recovery requires exactly one pending invocation", result.stderr)
        self.assert_path_absent_as_root(self.root / "weltgewebe-up.log")
        self.restore_test_ownership()

    def test_reconciler_rejects_unbound_tempfail_without_supersession(self) -> None:
        result = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "tempfail-deploy"
        )
        # Exercise the actual second scheduler invocation. The ordinary
        # helper must never be reached and the failure receipt must survive.
        receipt_path = self.state / "reconcile-receipts" / f"{self.commit}.json"
        before = run(self.privileged(["cat", str(receipt_path)])).stdout
        retry = self.reconcile_stale_public_commit()
        after = run(self.privileged(["cat", str(receipt_path)])).stdout
        self.restore_test_ownership()
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn("previous deployment is not settled", retry.stderr)
        self.assertEqual(before, after)
        self.assertFalse((self.root / "weltgewebe-up.log").exists())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "unexplained temporary failure under inherited production lock",
            result.stderr,
        )
        receipt = json.loads(
            (self.state / "reconcile-receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "deployment_failed")
        self.assertRegex(receipt["deploy_invocation_id"], r"^[0-9a-f]{64}$")
        self.assertRegex(receipt["web_artifact_sha256"], r"^[0-9a-f]{64}$")
        self.assertFalse((self.state / "receipts" / f"{self.commit}.json").exists())

    def test_deploy_helper_rejects_each_invalid_inherited_handoff_branch(self) -> None:
        cases = (
            (
                "descriptor number",
                {"WELTGEWEBE_PRODUCTION_LOCK_FD": "8"},
                "inherited production lock descriptor is invalid",
            ),
            (
                "domain",
                {"WELTGEWEBE_PRODUCTION_LOCK_DOMAIN": "other-domain"},
                "inherited production lock domain is invalid",
            ),
            (
                "owner",
                {"WELTGEWEBE_PRODUCTION_LOCK_OWNER_ENTRYPOINT": "deploy-helper"},
                "inherited production lock owner is invalid",
            ),
            (
                "invocation identity",
                {"WELTGEWEBE_DEPLOY_INVOCATION_ID": ""},
                "inherited deploy invocation identity is invalid",
            ),
            (
                "closed descriptor",
                {"TEST_CLOSE_INHERITED_FD": "1"},
                "inherited production lock descriptor is not open",
            ),
            (
                "lock target",
                {
                    "TEST_INHERITED_LOCK_TARGET": str(
                        self.state / "wrong-production.lock"
                    )
                },
                "inherited production lock targets an unexpected file",
            ),
        )
        for label, overrides, expected_error in cases:
            with self.subTest(label=label):
                result = self.deploy_with_inherited_handoff(
                    environment_overrides=overrides
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected_error, result.stderr)

    def test_reconciler_rejects_stale_terminal_receipt_for_new_invocation(self) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            {
                "schema_version": 5,
                "commit": self.commit,
                "result": "superseded_after_migration",
                "lock_domain": "weltgewebe-production-deployment-v1",
                "lock_owner_entrypoint": "reconciler",
                "lock_handoff": "inherited",
                "deploy_invocation_id": "b" * 64,
            },
        )
        result = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "exit-code-deploy",
            extra_env={"TEST_DEPLOY_EXIT_CODE": "79"},
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "terminal deployment receipt does not match current invocation",
            result.stderr,
        )

    def test_reconciler_rejects_both_exit_result_mismatches(self) -> None:
        cases = (
            (79, "superseded_after_deploy"),
            (80, "superseded_after_migration"),
        )
        for exit_code, result_value in cases:
            with self.subTest(exit_code=exit_code, result=result_value):
                self.remove_deploy_test_receipts()
                result = self.reconcile_stale_public_commit(
                    deploy_helper=self.bin / "terminal-receipt-deploy",
                    extra_env={
                        "TEST_DEPLOY_EXIT_CODE": str(exit_code),
                        "TEST_DEPLOY_RECEIPT_RESULT": result_value,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("deploy helper exit/result mismatch", result.stderr)
        self.restore_test_ownership()

    def test_reconciler_identifies_child_tempfail_from_current_failed_receipt(
        self,
    ) -> None:
        contention = self.state / "receipts" / "last-contention.json"
        run(
            self.privileged(
                [
                    "install",
                    "-d",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    "-m",
                    "0700",
                    str(contention.parent),
                ]
            )
        )
        run(self.privileged(["ln", "-s", str(self.runtime_env), str(contention)]))
        result = self.reconcile_stale_public_commit(
            extra_env={"TEMPFAIL_FULL_DEPLOY": "1"}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "child temporary failure after writing a failed receipt for the current invocation",
            result.stderr,
        )
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "failed")
        self.assertRegex(receipt["deploy_invocation_id"], r"^[0-9a-f]{64}$")

    def test_reconciler_ignores_stale_failed_receipt_for_tempfail(self) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            {
                "schema_version": 5,
                "commit": self.commit,
                "result": "failed",
                "lock_domain": "weltgewebe-production-deployment-v1",
                "lock_owner_entrypoint": "reconciler",
                "lock_handoff": "inherited",
                "deploy_invocation_id": "b" * 64,
            },
        )
        result = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "exit-code-deploy",
            extra_env={"TEST_DEPLOY_EXIT_CODE": "75"},
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "unexplained temporary failure under inherited production lock",
            result.stderr,
        )
        self.assertNotIn("child temporary failure", result.stderr)

    def test_reconciler_rejects_each_unsafe_tempfail_receipt_shape(self) -> None:
        for shape in ("mode", "owner", "hardlink", "symlink", "oversize"):
            with self.subTest(shape=shape):
                self.remove_deploy_test_receipts()
                result = self.reconcile_stale_public_commit(
                    deploy_helper=self.bin / "terminal-receipt-deploy",
                    extra_env={
                        "TEST_DEPLOY_EXIT_CODE": "75",
                        "TEST_DEPLOY_RECEIPT_RESULT": "failed",
                        "TEST_DEPLOY_RECEIPT_SHAPE": shape,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "deploy helper returned temporary failure with unsafe receipt evidence",
                    result.stderr,
                )
        self.restore_test_ownership()

    def test_reconciler_identifies_actual_inherited_lock_contention(self) -> None:
        result = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "lock-contention-deploy",
            extra_env={"TEST_DEPLOY_SCRIPT": str(self.test_deploy_script)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "production lock contention during inherited handoff",
            result.stderr,
        )
        receipt = json.loads(run(self.privileged(
            ["cat", str(self.state / "receipts" / "last-contention.json")])).stdout)
        self.assertEqual(receipt["schema_version"], 2)
        self.assertEqual(receipt["requested_commit"], self.commit)
        self.assertRegex(receipt["deploy_invocation_id"], r"^[0-9a-f]{64}$")
        reconcile = json.loads(run(self.privileged(
            ["cat", str(self.state / "reconcile-receipts" / f"{self.commit}.json")])).stdout)
        self.assertEqual(reconcile["result"], "failed_before_effects")
        self.assertEqual(reconcile["deploy_invocation_id"], receipt["deploy_invocation_id"])
        self.assertFalse((self.root / "weltgewebe-up.log").exists())
        retry = self.reconcile_stale_public_commit()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("production_reconcile=verified", retry.stdout)
        self.restore_test_ownership()

    def remove_deploy_test_receipts(self) -> None:
        # Independent negative scenarios share a temporary fixture. Reset
        # only their synthetic receipts, never a production retry marker.
        receipt_root = self.state / "receipts"
        run(
            self.privileged(
                [
                    "rm",
                    "-f",
                    str(receipt_root / f"{self.commit}.json"),
                    str(receipt_root / f"{self.commit}.json.alias"),
                    str(receipt_root / "last-contention.json"),
                    str(receipt_root / "last-contention.json.alias"),
                    str(self.state / "reconcile-receipts" / f"{self.commit}.json"),
                ]
            )
        )

    def test_reconciler_rejects_unsafe_terminal_receipt_shapes(self) -> None:
        for shape in ("mode", "owner", "hardlink", "symlink", "oversize"):
            with self.subTest(shape=shape):
                self.remove_deploy_test_receipts()
                result = self.reconcile_stale_public_commit(
                    deploy_helper=self.bin / "terminal-receipt-deploy",
                    extra_env={
                        "TEST_DEPLOY_EXIT_CODE": "79",
                        "TEST_DEPLOY_RECEIPT_RESULT": "superseded_after_migration",
                        "TEST_DEPLOY_RECEIPT_SHAPE": shape,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("terminal deployment receipt is unsafe", result.stderr)
        self.restore_test_ownership()

    def test_reconciler_rejects_schema4_terminal_receipt(self) -> None:
        result = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "terminal-receipt-deploy",
            extra_env={
                "TEST_DEPLOY_EXIT_CODE": "79",
                "TEST_DEPLOY_RECEIPT_RESULT": "superseded_after_migration",
                "TEST_DEPLOY_RECEIPT_SCHEMA": "4",
            },
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "terminal deployment receipt schema is not current", result.stderr
        )

    def test_reconciler_rejects_unsafe_contention_receipt_shapes(self) -> None:
        for shape in ("mode", "owner", "hardlink", "symlink", "oversize"):
            with self.subTest(shape=shape):
                self.remove_deploy_test_receipts()
                result = self.reconcile_stale_public_commit(
                    deploy_helper=self.bin / "contention-receipt-deploy",
                    extra_env={"TEST_CONTENTION_RECEIPT_SHAPE": shape},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unsafe receipt evidence", result.stderr)
        self.restore_test_ownership()

    def test_reconciler_rejects_schema1_contention_receipt(self) -> None:
        result = self.reconcile_stale_public_commit(
            deploy_helper=self.bin / "contention-receipt-deploy",
            extra_env={"TEST_CONTENTION_SCHEMA": "1"},
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "unexplained temporary failure under inherited production lock",
            result.stderr,
        )

    def start_blocking_reconciler(self) -> tuple[subprocess.Popen[str], Path]:
        ready = self.root / "lock-owner-ready"
        release = self.root / "lock-owner-release"
        reconcile_env = self.base_environment()
        reconcile_env.update(
            {
                "WELTGEWEBE_BUILD_USER": "root",
                "WELTGEWEBE_LIVE_VERIFIER": str(self.bin / "blocking-verify-public"),
                "WELTGEWEBE_DEPLOY_HELPER": str(self.bin / "forbidden-deploy"),
                "WELTGEWEBE_MIN_FREE_KIB": "1",
                "TEST_LOCK_OWNER_READY": str(ready),
                "TEST_LOCK_OWNER_RELEASE": str(release),
                "TEST_VERIFY_PUBLIC": str(self.bin / "verify-public"),
            }
        )
        argv = self.privileged(
            [
                "env",
                *[f"{key}={value}" for key, value in reconcile_env.items()],
                str(self.test_reconcile_script),
            ]
        )
        process = subprocess.Popen(
            argv,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(250):
            if ready.exists():
                return process, release
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                raise AssertionError(
                    f"blocking reconciler exited early ({process.returncode})\n"
                    f"stdout:\n{stdout}\nstderr:\n{stderr}"
                )
            __import__("time").sleep(0.02)
        process.terminate()
        process.wait(timeout=5)
        raise AssertionError("blocking reconciler did not acquire the production lock")

    def finish_blocking_reconciler(
        self, process: subprocess.Popen[str], release: Path
    ) -> tuple[str, str]:
        release.write_text("release\n", encoding="utf-8")
        try:
            stdout, stderr = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
            raise AssertionError(
                f"blocking reconciler did not finish\nstdout:\n{stdout}\nstderr:\n{stderr}"
            )
        self.assertEqual(process.returncode, 0, stderr)
        return stdout, stderr

    def _stub_reconciler_timer(self, *, enabled: bool) -> Path:
        # Only this integration fixture owns the fake systemd command. This
        # proves the scheduled-duplicate branch without changing production.
        stub = self.bin / "systemctl"
        if stub.exists() or stub.is_symlink():
            raise AssertionError("systemctl fixture already exists")
        ok = "0" if enabled else "1"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'case "$*" in\n'
            '  "is-enabled --quiet weltgewebe-production-reconcile.timer" | '
            '"is-active --quiet weltgewebe-production-reconcile.timer") '
            f'exit {ok} ;;\n'
            "  *) exit 94 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return stub

    def test_timer_and_installer_reconcile_starts_share_one_owner(self) -> None:
        systemctl = self._stub_reconciler_timer(enabled=True)
        try:
            owner, release = self.start_blocking_reconciler()
            try:
                contender = self.reconcile_existing_public_commit()
                self.assertEqual(contender.returncode, 0, contender.stderr)
                self.assertIn("production_reconcile=already_running", contender.stdout)
            finally:
                self.finish_blocking_reconciler(owner, release)
        finally:
            systemctl.unlink()
        self.restore_test_ownership()
        receipt = json.loads(
            (self.state / "reconcile-receipts" / "last-contention.json").read_text()
        )
        self.assertEqual(receipt["kind"], "weltgewebe_production_lock_contention")
        self.assertEqual(receipt["entrypoint"], "reconciler")
        self.assertEqual(receipt["result"], "already_running")
        self.assertEqual(receipt["lock_domain"], "weltgewebe-production-deployment-v1")
        self.assertFalse((self.root / "weltgewebe-up.log").exists())

    def test_initial_reconciler_lock_contention_does_not_report_success(self) -> None:
        systemctl = self._stub_reconciler_timer(enabled=False)
        try:
            owner, release = self.start_blocking_reconciler()
            try:
                contender = self.reconcile_existing_public_commit()
                self.assertEqual(contender.returncode, 75, contender.stderr)
                self.assertIn("initial reconciliation lock contention", contender.stderr)
                self.assertNotIn("production_reconcile=already_running", contender.stdout)
            finally:
                self.finish_blocking_reconciler(owner, release)
        finally:
            systemctl.unlink()
        self.restore_test_ownership()
        receipt = json.loads(
            (self.state / "reconcile-receipts" / "last-contention.json").read_text()
        )
        self.assertEqual(receipt["result"], "already_running")
        self.assertEqual(receipt["entrypoint"], "reconciler")
        self.assertFalse((self.root / "weltgewebe-up.log").exists())

    def test_reconciler_owner_rejects_direct_helper_without_deploy_effects(
        self,
    ) -> None:
        owner, release = self.start_blocking_reconciler()
        try:
            contender = self.deploy(advance=False)
            self.assertEqual(contender.returncode, 75, contender.stderr)
            self.assertIn("production_deployment=already_running", contender.stderr)
        finally:
            self.finish_blocking_reconciler(owner, release)
        self.restore_test_ownership()
        receipt = json.loads(
            (self.state / "receipts" / "last-contention.json").read_text()
        )
        self.assertEqual(receipt["kind"], "weltgewebe_production_lock_contention")
        self.assertEqual(receipt["entrypoint"], "deploy-helper")
        self.assertEqual(receipt["requested_commit"], self.commit)
        self.assertEqual(receipt["result"], "already_running")
        self.assertEqual(receipt["lock_domain"], "weltgewebe-production-deployment-v1")
        self.assertFalse((self.root / "weltgewebe-up.log").exists())

    def test_stale_lock_file_without_owner_does_not_block_deploy(self) -> None:
        lock_path = self.state / "production-deployment.lock"
        run(self.privileged(["touch", str(lock_path)]))
        run(self.privileged(["chmod", "0600", str(lock_path)]))
        result = self.deploy(advance=False)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "verified")
        self.assertEqual(receipt["lock_handoff"], "direct")

    def test_success_marks_exact_commit_current(self) -> None:
        result = self.deploy(advance=False)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        deploy_calls = (
            (self.root / "weltgewebe-up.log").read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(len(deploy_calls), 2)
        self.assertIn("--deploy-scope migration", deploy_calls[0])
        self.assertNotIn("--with-caddy", deploy_calls[0])
        self.assertIn("--with-caddy", deploy_calls[1])
        self.assertNotIn("--deploy-scope migration", deploy_calls[1])
        receipt_path = self.state / "receipts" / f"{self.commit}.json"
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["result"], "verified")
        self.assertEqual(receipt["schema_version"], 5)
        self.assertEqual(receipt["lock_domain"], "weltgewebe-production-deployment-v1")
        self.assertEqual(receipt["lock_owner_entrypoint"], "deploy-helper")
        self.assertEqual(receipt["lock_handoff"], "direct")
        self.assertIsNone(receipt["deploy_invocation_id"])
        self.assertIsInstance(receipt["migration_completed_at"], str)
        self.assertEqual(receipt["observed_main_after_deploy"], self.commit)
        current = (self.state / "current.json").resolve()
        self.assertEqual(current, receipt_path)

    def test_direct_recovery_receipt_is_mode_0600_under_permissive_umask(self) -> None:
        result = self.deploy(advance=False, umask="000")
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = self.state / "receipts" / f"{self.commit}.json"
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def schema4_verified_receipt(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": 4,
            "environment": "production",
            "commit": self.commit,
            "web_artifact_sha256": "a" * 64,
            "started_at": "2026-07-27T00:00:00+00:00",
            "completed_at": "2026-07-27T00:01:00+00:00",
            "api_commit": self.commit,
            "frontend_commit": self.commit,
            "observed_main_after_deploy": self.commit,
            "migration_completed_at": "2026-07-27T00:00:30+00:00",
            "lock_domain": "weltgewebe-production-deployment-v1",
            "lock_owner_entrypoint": "deploy-helper",
            "lock_handoff": "direct",
            "result": "verified",
        }
        payload.update(overrides)
        return payload

    def assert_observed_recovery_timestamps(self, receipt: dict[str, object]) -> None:
        verification = json.loads(
            (
                self.state / "reconcile-receipts" / f"observed-{self.commit}.json"
            ).read_text()
        )
        self.assertIsNone(receipt["started_at"])
        self.assertEqual(receipt["completed_at"], verification["verified_at"])
        self.assertIsNone(receipt["migration_completed_at"])

    def test_public_noop_migrates_trusted_direct_schema4_verified_receipt(
        self,
    ) -> None:
        original = self.schema4_verified_receipt()
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json", original
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["schema_version"], 5)
        self.assertEqual(receipt["result"], "verified")
        self.assertIsNone(receipt["deploy_invocation_id"])
        for key, value in original.items():
            if key != "schema_version":
                self.assertEqual(receipt[key], value)

    def test_public_noop_does_not_promote_inherited_schema4_receipt(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(
                lock_owner_entrypoint="reconciler", lock_handoff="inherited"
            ),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["schema_version"], 6)
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertIsNone(receipt["deploy_invocation_id"])
        self.assertIsNone(receipt["web_artifact_sha256"])

    def test_public_noop_does_not_promote_inconsistent_schema4_receipt(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(api_commit="f" * 40),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertIsNone(receipt["web_artifact_sha256"])

    def test_public_noop_does_not_promote_incomplete_schema4_receipt(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(completed_at=""),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assert_observed_recovery_timestamps(receipt)

    def test_public_noop_does_not_promote_schema4_with_invalid_timestamps(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(started_at="not-a-time"),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assert_observed_recovery_timestamps(receipt)

    def test_public_noop_does_not_promote_schema4_with_overflowing_timestamp(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(started_at="0001-01-01T00:00:00+23:59"),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assert_observed_recovery_timestamps(receipt)

    def test_public_noop_does_not_promote_schema4_with_inconsistent_timestamps(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(
                migration_completed_at="2026-07-27T00:02:00+00:00"
            ),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assert_observed_recovery_timestamps(receipt)

    def test_public_noop_does_not_promote_schema4_with_unknown_metadata(
        self,
    ) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            self.schema4_verified_receipt(untrusted_extension="value"),
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertNotIn("untrusted_extension", receipt)

    def test_public_noop_does_not_promote_schema4_with_duplicate_keys(
        self,
    ) -> None:
        serialized = json.dumps(self.schema4_verified_receipt())
        conflicting_commit = "f" * 40
        serialized = serialized.replace(
            f'"commit": "{self.commit}"',
            f'"commit": "{conflicting_commit}", "commit": "{self.commit}"',
            1,
        )
        self.install_root_text(
            self.state / "receipts" / f"{self.commit}.json", serialized + "\n"
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assert_observed_recovery_timestamps(receipt)

    def schema5_verified_receipt(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": 5,
            "environment": "production",
            "commit": self.commit,
            "web_artifact_sha256": "a" * 64,
            "started_at": "2026-07-27T00:00:00+00:00",
            "completed_at": "2026-07-27T00:01:00+00:00",
            "api_commit": self.commit,
            "frontend_commit": self.commit,
            "observed_main_after_deploy": self.commit,
            "migration_completed_at": "2026-07-27T00:00:30+00:00",
            "lock_domain": "weltgewebe-production-deployment-v1",
            "lock_owner_entrypoint": "deploy-helper",
            "lock_handoff": "direct",
            "result": "verified",
            "deploy_invocation_id": None,
        }
        payload.update(overrides)
        return payload

    def assert_schema5_receipt_rewritten_as_observed(
        self, payload: dict[str, object]
    ) -> dict[str, object]:
        self.install_root_json(self.state / "receipts" / f"{self.commit}.json", payload)
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["schema_version"], 6)
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertEqual(receipt["lock_domain"], "weltgewebe-production-deployment-v1")
        self.assertFalse(receipt["attestation_verified"])
        return receipt

    def test_public_noop_preserves_valid_direct_schema5_verified_receipt(self) -> None:
        original = self.schema5_verified_receipt()
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json", original
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt, original)

    def test_public_noop_preserves_valid_inherited_schema5_verified_receipt(
        self,
    ) -> None:
        original = self.schema5_verified_receipt(
            lock_owner_entrypoint="reconciler",
            lock_handoff="inherited",
            deploy_invocation_id="b" * 64,
        )
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json", original
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt, original)

    def test_public_noop_rewrites_schema5_verified_with_unknown_field(self) -> None:
        receipt = self.assert_schema5_receipt_rewritten_as_observed(
            self.schema5_verified_receipt(untrusted_extension="value")
        )
        self.assertNotIn("untrusted_extension", receipt)

    def test_public_noop_rewrites_schema5_verified_with_naive_timestamp(self) -> None:
        self.assert_schema5_receipt_rewritten_as_observed(
            self.schema5_verified_receipt(started_at="2026-07-27T00:00:00")
        )

    def test_public_noop_rewrites_schema5_verified_with_invalid_timestamp(self) -> None:
        self.assert_schema5_receipt_rewritten_as_observed(
            self.schema5_verified_receipt(completed_at="not-a-time")
        )

    def test_public_noop_rewrites_schema5_verified_with_overflowing_timestamp(
        self,
    ) -> None:
        self.assert_schema5_receipt_rewritten_as_observed(
            self.schema5_verified_receipt(started_at="0001-01-01T00:00:00+23:59")
        )

    def test_public_noop_rewrites_schema5_verified_with_wrong_time_order(self) -> None:
        self.assert_schema5_receipt_rewritten_as_observed(
            self.schema5_verified_receipt(
                migration_completed_at="2026-07-27T00:02:00+00:00"
            )
        )

    def test_public_noop_rewrites_legacy_schema5_observed_receipt_as_limited(
        self,
    ) -> None:
        original = self.schema5_verified_receipt(
            web_artifact_sha256=None,
            started_at=None,
            migration_completed_at=None,
            lock_owner_entrypoint="reconciler",
            lock_handoff="public-observation",
            result="verified_observed",
            evidence_boundary="Exact public readback only.",
        )
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json", original
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["schema_version"], 6)
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertFalse(receipt["attestation_verified"])

    def test_public_noop_rewrites_schema5_observed_with_unknown_field(self) -> None:
        payload = self.schema5_verified_receipt(
            web_artifact_sha256=None,
            started_at=None,
            migration_completed_at=None,
            lock_owner_entrypoint="reconciler",
            lock_handoff="public-observation",
            result="verified_observed",
            evidence_boundary="Exact public readback only.",
            untrusted_extension="value",
        )
        receipt = self.assert_schema5_receipt_rewritten_as_observed(payload)
        self.assertNotIn("untrusted_extension", receipt)

    def test_public_noop_rewrites_invalid_schema5_verified_receipt(self) -> None:
        self.install_root_json(
            self.state / "receipts" / f"{self.commit}.json",
            {
                "schema_version": 5,
                "environment": "production",
                "commit": self.commit,
                "web_artifact_sha256": "a" * 64,
                "started_at": "2026-07-27T00:00:00+00:00",
                "completed_at": "2026-07-27T00:01:00+00:00",
                "api_commit": self.commit,
                "frontend_commit": self.commit,
                "observed_main_after_deploy": self.commit,
                "migration_completed_at": "2026-07-27T00:00:30+00:00",
                "lock_domain": "unexpected-domain",
                "lock_owner_entrypoint": "deploy-helper",
                "lock_handoff": "direct",
                "result": "verified",
                "deploy_invocation_id": None,
            },
        )
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["schema_version"], 6)
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertEqual(receipt["lock_domain"], "weltgewebe-production-deployment-v1")

    def test_main_advancing_after_migration_is_superseded_before_full_deploy(
        self,
    ) -> None:
        result = self.deploy(advance=False, advance_after_migration=True)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 79, result.stderr)
        deploy_calls = (
            (self.root / "weltgewebe-up.log").read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(len(deploy_calls), 1)
        self.assertIn("--deploy-scope migration", deploy_calls[0])
        receipt_path = self.state / "receipts" / f"{self.commit}.json"
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["result"], "superseded_after_migration")
        self.assertIsInstance(receipt["migration_completed_at"], str)
        self.assertIsNone(receipt["api_commit"])
        self.assertIsNone(receipt["frontend_commit"])
        self.assertNotEqual(receipt["observed_main_after_deploy"], self.commit)
        self.assertFalse((self.state / "current.json").exists())

    def test_full_deploy_failure_after_migration_records_completed_phase(self) -> None:
        result = self.deploy(advance=False, fail_full=True)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 42, result.stderr)
        deploy_calls = (
            (self.root / "weltgewebe-up.log").read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(len(deploy_calls), 2)
        self.assertIn("--deploy-scope migration", deploy_calls[0])
        self.assertIn("--with-caddy", deploy_calls[1])
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "failed")
        self.assertIsInstance(receipt["migration_completed_at"], str)
        self.assertIsNone(receipt["api_commit"])
        self.assertIsNone(receipt["frontend_commit"])
        self.assertFalse((self.state / "current.json").exists())

    def test_main_fetch_failure_after_migration_records_completed_phase(self) -> None:
        result = self.deploy(advance=False, break_remote_after_migration=True)
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(result.returncode, 75, result.stderr)
        deploy_calls = (
            (self.root / "weltgewebe-up.log").read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(len(deploy_calls), 1)
        self.assertIn("--deploy-scope migration", deploy_calls[0])
        receipt = json.loads(
            (self.state / "receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(receipt["result"], "failed")
        self.assertIsInstance(receipt["migration_completed_at"], str)
        self.assertIsNone(receipt["api_commit"])
        self.assertIsNone(receipt["frontend_commit"])
        self.assertFalse((self.state / "current.json").exists())

    def test_main_advancing_during_deploy_is_not_marked_current(self) -> None:
        result = self.deploy(advance=True)
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 80, result.stderr)
        receipt_path = self.state / "receipts" / f"{self.commit}.json"
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["result"], "superseded_after_deploy")
        self.assertNotEqual(receipt["observed_main_after_deploy"], self.commit)
        self.assertFalse((self.state / "current.json").exists())

    def test_public_noop_rejects_generic_pass_without_limited_status(self) -> None:
        result = self.reconcile_existing_public_commit(
            extra_env={"TEST_PUBLIC_VERIFICATION_STATUS": "verified"}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not an exact limited pass", result.stderr)
        self.assertFalse((self.state / "current.json").exists())

    def test_public_noop_rejects_attestation_claim_without_verifier_support(
        self,
    ) -> None:
        result = self.reconcile_existing_public_commit(
            extra_env={"TEST_PUBLIC_ATTESTATION_VERIFIED": "1"}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not an exact limited pass", result.stderr)
        self.assertFalse((self.state / "current.json").exists())

    def test_public_noop_rejects_unknown_verification_receipt_fields(self) -> None:
        result = self.reconcile_existing_public_commit(
            extra_env={"TEST_PUBLIC_EXTRA_FIELD": "1"}
        )
        self.restore_test_ownership()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("field matrix is invalid", result.stderr)
        self.assertFalse((self.state / "current.json").exists())

    def test_public_noop_waits_for_transient_schaubild_starting_health(self) -> None:
        result = self.reconcile_existing_public_commit(
            extra_env={"TEST_SCHAUWERK_HEALTH_STARTING_ONCE": "1"}
        )
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.state / "schaubild-health-probe-count").exists())

    def test_public_noop_repairs_missing_deployment_receipt(self) -> None:
        result = self.reconcile_existing_public_commit()
        self.restore_test_ownership()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt_path = self.state / "receipts" / f"{self.commit}.json"
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["schema_version"], 6)
        self.assertEqual(receipt["result"], "consistent_observed_unattested")
        self.assertEqual(receipt["lock_domain"], "weltgewebe-production-deployment-v1")
        self.assertEqual(receipt["lock_owner_entrypoint"], "reconciler")
        self.assertEqual(receipt["lock_handoff"], "public-observation")
        self.assertIsNone(receipt["deploy_invocation_id"])
        self.assertIsNone(receipt["migration_completed_at"])
        self.assertIsNone(receipt["web_artifact_sha256"])
        self.assertIn("build provenance is unattested", receipt["evidence_boundary"])
        self.assertEqual(receipt["public_verification_schema_version"], 3)
        self.assertEqual(
            receipt["public_verification_status"], "consistency_pass_unattested"
        )
        self.assertEqual(
            receipt["public_pass_scope"],
            "identity_and_declared_artifact_consistency",
        )
        self.assertTrue(receipt["identity_verified"])
        self.assertTrue(receipt["artifact_tree_declaration_verified"])
        self.assertFalse(receipt["attestation_verified"])
        self.assertEqual(receipt["artifact_tree_sha256"], "a" * 64)
        self.assertEqual(receipt["artifact_tree_compile_revision"], self.commit)
        self.assertEqual(receipt["artifact_tree_provenance"], "unattested")
        self.assertEqual((self.state / "current.json").resolve(), receipt_path)
        reconcile_receipt = json.loads(
            (self.state / "reconcile-receipts" / f"{self.commit}.json").read_text()
        )
        self.assertEqual(reconcile_receipt["result"], "consistent_observed_unattested")



# A production caller may supply a private run identity for exact cleanup
# after timeout. Keep the same test for CI and the live candidate proof.
BACKEND_VERSION_SWITCH_PROOF_PROTOCOL = 2


class BackendVersionSwitchProofTests(unittest.TestCase):
    """Diagnostic, not release authority: real A -> B -> A on synthetic PostgreSQL."""

    @unittest.skipUnless(
        os.environ.get("WELTGEWEBE_BACKEND_COMPAT_PROOF") == "1",
        "requires two explicitly built API revisions and disposable local PostgreSQL",
    )
    def test_persistent_circle_and_session_across_exact_versions(self) -> None:
        import hashlib
        import http.client
        import http.cookiejar
        import io
        import secrets
        import socket
        import time
        import urllib.error
        import urllib.request
        import uuid

        base, target = (
            os.environ["WELTGEWEBE_COMPAT_" + key + "_COMMIT"]
            for key in ("BASE", "TARGET")
        )
        image_ids = [os.environ.get("WELTGEWEBE_COMPAT_" + key + "_IMAGE", "")
                     for key in ("BASE", "TARGET")]
        binary_paths = [os.environ.get("WELTGEWEBE_COMPAT_" + key + "_BINARY", "")
                        for key in ("BASE", "TARGET")]
        image_mode = all(image_ids)
        self.assertTrue(
            (image_mode and not any(binary_paths))
            or (all(binary_paths) and not any(image_ids)),
            "provide exactly one complete pair of image IDs or binary paths",
        )
        self.assertRegex(base, r"^[0-9a-f]{40}$")
        self.assertRegex(target, r"^[0-9a-f]{40}$")
        self.assertNotEqual(base, target)
        binaries = []
        if image_mode:
            for image in image_ids:
                self.assertRegex(image, r"^sha256:[0-9a-f]{64}$")
            self.assertNotEqual(*image_ids)
        else:
            binaries = [Path(path).resolve(strict=True) for path in binary_paths]
            with binaries[0].open('rb') as previous, binaries[1].open('rb') as successor:
                self.assertNotEqual(hashlib.file_digest(previous, 'sha256').digest(),
                                    hashlib.file_digest(successor, 'sha256').digest())
        run(["git", "merge-base", "--is-ancestor", base, target], cwd=ROOT)
        # This first compatibility probe is intentionally limited to unchanged
        # migrations/configuration, not arbitrary source or schema changes.
        run(["git", "diff", "--quiet", base, target, "--",
             "apps/api/migrations", "configs"], cwd=ROOT)
        self.assertTrue(run(
            ["git", "diff", "--name-only", base, target, "--", "apps/api/src",
             "apps/api/Cargo.toml", "apps/api/build.rs", "Cargo.toml", "Cargo.lock"],
            cwd=ROOT,
        ).stdout.strip(), "must exercise changed backend inputs")

        with tempfile.TemporaryDirectory(prefix="backend-version-proof-") as directory:
            scratch = Path(directory)
            run_id = os.environ.get("WELTGEWEBE_COMPAT_RUN_ID", uuid.uuid4().hex)
            self.assertRegex(run_id, r"^[0-9a-f]{32}$")
            name = "weltgewebe-compat-" + run_id
            run_label = "org.heimgewebe.commonthing.backend-compat=" + run_id
            database = "weltgewebe_compatibility_proof"
            password = secrets.token_hex(24)
            engine_name = os.environ.get("WELTGEWEBE_COMPAT_ENGINE", "podman")
            self.assertIn(engine_name, ("podman", "docker"))
            engine = (["podman", "--remote=false"] if engine_name == "podman"
                      else ["docker", "--host", "unix:///var/run/docker.sock"])
            if engine_name == "docker" and not image_mode:
                version = run(engine + ["version", "--format", "{{.Server.Version}}"]).stdout.strip()
                major = version.split(".", 1)[0]
                self.assertTrue(major.isdecimal() and int(major) >= 28,
                                "Docker >=28 required for safe loopback-only publication")
            db_env = {**os.environ, "POSTGRES_PASSWORD": password}
            network, volume, api_name = (name + suffix for suffix in ("-net", "-data", "-api"))
            db_args = ["--publish", "127.0.0.1::5432"]
            def canonical_id(value):
                return "sha256:" + value.strip().removeprefix("sha256:")

            if image_mode:
                for image in image_ids:
                    self.assertEqual(canonical_id(run(
                        engine + ["image", "inspect", "--format", "{{.Id}}", image]
                    ).stdout), image)
                db_args = ["--network", network, "--network-alias", "db"]
            try:
                if image_mode:
                    run(engine + ["network", "create", "--internal", "--label", run_label, network])
                    self.addCleanup(run, engine + ["network", "rm", network])
                    run(engine + ["volume", "create", "--label", run_label, volume])
                    self.addCleanup(run, engine + ["volume", "rm", volume])
                run(engine + [
                    "run", "--rm", "--detach", "--name", name, "--label", run_label,
                    *(["--pull=never"] if image_mode and "WELTGEWEBE_COMPAT_RUN_ID" in os.environ else []),
                    *db_args,
                    "--env", "POSTGRES_DB=" + database,
                    "--env", "POSTGRES_PASSWORD",
                    "docker.io/library/postgres:16.15@sha256:5db6dac2ef5dcff512f4f00a009c3c332b9f2f28f24277175bf3e4a3d02ef83a",
                ], env=db_env)
                for _ in range(120):
                    ready = run(engine + [
                        "exec", name, "pg_isready", "-h", "127.0.0.1",
                        "-U", "postgres", "-d", database,
                    ], check=False)
                    if ready.returncode == 0:
                        break
                    time.sleep(0.5)
                else:
                    self.fail("disposable PostgreSQL did not become ready")
                if image_mode:
                    mapping = "db:5432"
                else:
                    mapping = run(engine + ["port", name, "5432/tcp"]).stdout.strip()
                    self.assertRegex(mapping, r"^127\.0\.0\.1:[0-9]+$")
                db_url = "postgres://postgres:" + password + "@" + mapping + "/" + database

                def sql(statement: str) -> str:
                    return run(engine + [
                        "exec", name, "psql", "-X", "-U", "postgres", "-d", database,
                        "-v", "ON_ERROR_STOP=1", "-Atc", statement,
                    ]).stdout.strip()

                if image_mode:
                    port = 8080
                else:
                    with socket.socket() as listener:
                        listener.bind(("127.0.0.1", 0))
                        port = listener.getsockname()[1]
                origin = f"http://127.0.0.1:{port}"
                cookies = {account: http.cookiejar.CookieJar()
                           for account in ("compat-a", "compat-b", "compat-c", "compat-guest")}
                clients = {
                    account: urllib.request.build_opener(
                        urllib.request.ProxyHandler({}),
                        urllib.request.HTTPCookieProcessor(jar),
                    )
                    for account, jar in cookies.items()
                }

                class ResponseSocket:
                    """Adapt one captured HTTP stream to the stdlib HTTP parser."""

                    def __init__(self, data):
                        self.data = data

                    def makefile(self, *args, **kwargs):
                        return io.BytesIO(self.data)

                def exchange(account, method, path, data=None, timeout=5):
                    payload = None if data is None else json.dumps(data).encode()
                    req = urllib.request.Request(
                        origin + path, data=payload, method=method,
                        headers={"Origin": origin, "Content-Type": "application/json"},
                    )
                    if image_mode:
                        # Docker internal bridges need not support host-published
                        # ports. Use the actual API container's loopback socket;
                        # no published ports, extra images, or remote dev login.
                        cookies[account].add_cookie_header(req)
                        headers = req.header_items() + [
                            ("Host", f"127.0.0.1:{port}"),
                            ("Connection", "close"),
                            ("Content-Length", str(len(payload or b""))),
                        ]
                        wire = (f"{method} {path} HTTP/1.1\r\n" + "".join(
                            f"{key}: {value}\r\n" for key, value in headers
                        ) + "\r\n").encode("ascii") + (payload or b"")
                        output = subprocess.run(
                            engine + ["exec", "-i", container_id, "bash", "-c",
                                      "exec 3<>/dev/tcp/127.0.0.1/8080; "
                                      "cat >&3 && cat <&3"],
                            input=wire, capture_output=True, check=True, timeout=timeout,
                        )
                        with http.client.HTTPResponse(ResponseSocket(output.stdout),
                                                      method=method) as response:
                            response.begin()
                            cookies[account].extract_cookies(response, req)
                            return response.status, response.read()
                    try:
                        with clients[account].open(req, timeout=timeout) as response:
                            return response.status, response.read()
                    except urllib.error.HTTPError as error:
                        with error:
                            return error.code, error.read()

                def request(account, method, path, status, data=None):
                    actual, raw = exchange(account, method, path, data)
                    self.assertIn(actual, (status,) if isinstance(status, int) else status,
                                  f"{method} {path}: {raw[:300]!r}")
                    return json.loads(raw) if raw else None

                proc = None
                log = None
                container_id = None
                def stop():
                    nonlocal proc, log, container_id
                    if container_id is not None:
                        try:
                            run(engine + ["stop", "--time", "10", container_id])
                        finally:
                            run(engine + ["rm", "-f", container_id])
                            container_id = None
                    if proc is not None:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=10)
                        proc = None
                    if log is not None:
                        log.close()
                        log = None

                def start(index, revision, migrate):
                    nonlocal proc, log, container_id
                    stop()
                    log_path = scratch / f"api-{revision}.log"
                    env = {
                        "PATH": os.environ.get("PATH", ""),
                        "HOME": str(scratch),
                        "XDG_CONFIG_HOME": str(scratch / "config"),
                        "XDG_DATA_HOME": str(scratch / "data"),
                        "XDG_STATE_HOME": str(scratch / "state"),
                        "GEWEBE_IN_DIR": str(scratch / "gewebe"),
                        "APP_CONFIG_PATH": str(ROOT / "configs/app.defaults.yml"),
                        "DATABASE_URL": db_url,
                        "API_BIND": f"127.0.0.1:{port}",
                        "APP_BASE_URL": origin,
                        "WELTGEWEBE_API_STARTUP_MIGRATIONS": migrate,
                        "WELTGEWEBE_DOMAIN_READ_SOURCE": "postgres",
                        "WELTGEWEBE_DOMAIN_ACCOUNT_WRITE_SOURCE": "postgres",
                        "WELTGEWEBE_DOMAIN_NODE_WRITE_SOURCE": "postgres",
                        "WELTGEWEBE_DOMAIN_EDGE_WRITE_SOURCE": "postgres",
                        "WELTGEWEBE_SEARCH_OLLAMA_URL": "http://127.0.0.1:9/",
                        "AUTH_DEV_LOGIN": "1",
                        "AUTH_COOKIE_SECURE": "0",
                        "CSRF_ALLOWED_ORIGINS": origin,
                    }
                    if image_mode:
                        for key in ("PATH", "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                    "XDG_STATE_HOME", "APP_CONFIG_PATH"):
                            del env[key]
                        env.update(GEWEBE_IN_DIR="/data", GEWEBE_SEED_REAL="false",
                                   GEWEBE_SEED_DEMO="false", AUTH_DEV_LOGIN_ALLOW_REMOTE="0")
                        command = engine + [
                            "run", "--detach", "--pull=never", "--name", api_name,
                            "--label", run_label, "--network", network, "--volume", f"{volume}:/data",
                        ]
                        for key in sorted(env):
                            command.extend(("--env", key))
                        try:
                            container_id = run(
                                command + [image_ids[index]], env={**os.environ, **env}
                            ).stdout.strip()
                        except BaseException:
                            run(engine + ["rm", "-f", api_name], check=False)
                            raise
                        self.assertRegex(container_id, r"^[0-9a-f]{64}$")
                        observed_image = run(engine + [
                            "container", "inspect", "--format", "{{.Image}}", container_id,
                        ]).stdout
                        self.assertEqual(canonical_id(observed_image), image_ids[index])
                    else:
                        log = log_path.open("ab")
                        proc = subprocess.Popen(
                            [str(binaries[index])], cwd=scratch, env=env,
                            stdout=log, stderr=subprocess.STDOUT,
                        )
                    for _ in range(200):
                        if image_mode:
                            running = run(engine + [
                                "container", "inspect", "--format", "{{.State.Running}}", container_id,
                            ]).stdout.strip()
                            if running != "true":
                                output = run(engine + ["logs", container_id], check=False)
                                self.fail(f"API container {revision} exited: "
                                          f"{(output.stdout + output.stderr)[-2000:]}")
                        elif proc.poll() is not None:
                            self.fail(f"API {revision} exited: {log_path.read_text()[-2000:]}")
                        try:
                            health, _ = exchange("compat-a", "GET", "/health/live", timeout=2)
                            if health == 200:
                                break
                        except (OSError, http.client.HTTPException, subprocess.SubprocessError):
                            pass
                        time.sleep(0.25)
                    else:
                        if image_mode:
                            output = run(engine + ["logs", container_id], check=False)
                            diagnostic = (output.stdout + output.stderr)[-2000:]
                        else:
                            diagnostic = log_path.read_text()[-2000:]
                        self.fail(f"API {revision} did not become ready: {diagnostic}")
                    version = request("compat-a", "GET", "/version", 200)
                    self.assertEqual(version["commit"], revision)
                    expected = run(["git", "show", "-s", "--format=%cI", revision],
                                   cwd=ROOT).stdout.strip()
                    self.assertEqual(datetime.fromisoformat(version["build_timestamp"]),
                                     datetime.fromisoformat(expected))

                def verify_sessions():
                    for account in clients:
                        self.assertEqual(request(account, "GET", "/auth/me", 200)["account_id"],
                                         account)

                def events(account):
                    return request(account, "GET", "/personal-events", 200)["items"]

                try:
                    start(0, base, "run")
                    for account in clients:
                        role = "gast" if account == "compat-guest" else "weber"
                        sql("INSERT INTO domain_accounts(id,title,kind,role,map_state,location_lat,location_lon) "
                            f"VALUES ('{account}','{account}','garnrolle','{role}','not_on_map',53.555,10.055)")
                        request(account, "POST", "/auth/dev/login", 200, {"account_id": account})
                    verify_sessions()
                    ledger = sql("SELECT version,checksum,success FROM _sqlx_migrations ORDER BY version")
                    self.assertTrue(ledger)
                    circle = request("compat-a", "POST", "/circles", 201, {
                        "kind": "household", "name": "Version-switch proof",
                        "invitee_account_id": "compat-b",
                    })["id"]
                    self.assertRegex(circle, r"^[0-9a-f-]{36}$")
                    self.assertIn("circle_invited", [e["event_kind"] for e in events("compat-b")])
                    self.assertEqual(events("compat-guest"), [])

                    start(1, target, "verify-applied")
                    verify_sessions()
                    self.assertIn("circle_invited", [e["event_kind"] for e in events("compat-b")])
                    request("compat-b", "POST", f"/circles/{circle}/accept", (200, 204))
                    request("compat-a", "POST", f"/circles/{circle}/invitations", 204,
                            {"account_id": "compat-c"})
                    self.assertEqual(events("compat-guest"), [])

                    start(0, base, "verify-applied")
                    verify_sessions()
                    self.assertIn("circle_joined", [e["event_kind"] for e in events("compat-a")])
                    self.assertIn("circle_invited", [e["event_kind"] for e in events("compat-c")])
                    self.assertEqual(events("compat-guest"), [])
                    request("compat-c", "POST", f"/circles/{circle}/accept", (200, 204))
                    self.assertEqual(
                        sql("SELECT account_id,status FROM domain_audience_circle_members "
                            f"WHERE circle_id='{circle}' ORDER BY account_id"),
                        "compat-a|active\ncompat-b|active\ncompat-c|active",
                    )
                    self.assertEqual(sql(
                        "SELECT version,checksum,success FROM _sqlx_migrations ORDER BY version"
                    ), ledger)
                finally:
                    stop()
            finally:
                run(engine + ["rm", "-f", name], check=False)

        scope = "scope=synthetic_circle_session_migration_compatibility"
        if image_mode:
            print(f"backend_oci_version_switch=pass base={base} target={target} "
                  f"base_image={image_ids[0]} target_image={image_ids[1]} {scope}")
        else:
            print(f"backend_version_switch=pass base={base} target={target} {scope}")


if __name__ == "__main__":
    unittest.main()
