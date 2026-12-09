from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[3]
RUNNING_IN_GITHUB_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


class ProductionReconcilerContractTests(unittest.TestCase):
    def read(self, relative: str) -> str:
        return (ROOT / relative).read_text(encoding="utf-8")

    def test_namespace_boot_recovery_reuses_native_lock_and_pending_guard(self) -> None:
        source = self.read("scripts/ops/reconcile-production-main-vps.sh")
        start = source.index("# Restore already-deployed namespace peers")
        end = source.index("# Read-only remote identity check", start)
        guard = source[start:end]
        for marker in ('recover_namespace_peers probe', 'acquire_production_lock',
                       'pending_runtime_rollback', '--preflight',
                       'recover_namespace_peers apply', 'exec 9>&-'):
            self.assertIn(marker, guard)
        self.assertLess(guard.index('acquire_production_lock'), guard.index('pending_runtime_rollback'))
        self.assertLess(guard.index('--preflight'), guard.index('recover_namespace_peers apply'))
        self.assertLess(source.index('python3 -I "$AUTHORIZER" --preflight'), start)

    def test_namespace_boot_recovery_exercises_engine_start_failure(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch

        source = self.read("scripts/ops/reconcile-production-main-vps.sh")
        python = source.split("<< 'PY_NAMESPACE_BOOT'\n", 1)[1].split("\nPY_NAMESPACE_BOOT", 1)[0]
        commit = "a" * 40
        aid, oid, wid = ("1" * 64, "2" * 64, "3" * 64)
        ai, oi = ("sha256:" + "4" * 64, "sha256:" + "5" * 64)
        error = "cannot join network of a non running container: " + aid

        def row(name, cid, image, namespace, *, running=True, healthy=True, error=""):
            return {"Id": cid, "Image": image, "Config": {"Labels": {
                "com.docker.compose.project": "weltgewebe",
                "com.docker.compose.service": name,
                "com.docker.compose.oneoff": "False",
                "com.docker.compose.project.working_dir": str(release / "infra/compose"),
                "com.docker.compose.image": image},
                "Image": "ollama/ollama:0.12.6@sha256:" + "6" * 64
                if name == "ollama" else "weltgewebe-api:test"},
                "State": {"Status": "running" if running else "exited", "Running": running,
                          "Health": {"Status": "healthy" if healthy else "starting"},
                          "Error": error},
                "HostConfig": {"NetworkMode": namespace, "RestartPolicy": {"Name": "always"}}}

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state"
            releases = Path(temporary) / "releases"
            release = releases / commit
            release.mkdir(parents=True)
            (state / "receipts").mkdir(parents=True)
            (state / "current-release").symlink_to(release)
            (state / "current.json").symlink_to(f"receipts/{commit}.json")
            receipt = {"schema_version": 5, "environment": "production",
                       "result": "verified", "lock_domain": "weltgewebe-production-deployment-v1",
                       "commit": commit, "api_commit": commit, "frontend_commit": commit}

            def execute(case, mode="apply"):
                rows = {
                    "api": row("api", aid, ai, "weltgewebe_default"),
                    "ollama": row("ollama", oid, oi, "container:" + aid),
                    "search-worker": row("search-worker", wid, ai, "container:" + aid,
                                         running=False, error=error),
                }
                starts = []
                version = commit
                data = dict(receipt)
                if case == "both":
                    rows["ollama"]["State"].update(Status="exited", Running=False, Error=error)
                elif case == "manual_stop":
                    rows["search-worker"]["State"]["Error"] = ""
                elif case == "wrong_namespace":
                    rows["search-worker"]["HostConfig"]["NetworkMode"] = "container:" + "9" * 64
                elif case == "wrong_error":
                    rows["search-worker"]["State"]["Error"] = error[:-1] + "9"
                elif case == "unhealthy_api":
                    rows["api"]["State"]["Health"]["Status"] = "starting"
                elif case == "wrong_image":
                    rows["search-worker"]["Image"] = oi
                    rows["search-worker"]["Config"]["Labels"]["com.docker.compose.image"] = oi
                elif case == "wrong_provider_digest":
                    rows["ollama"]["Config"]["Image"] = "ollama/ollama:latest"
                elif case == "wrong_provider_bytes":
                    rows["ollama"]["Config"]["Image"] = "ollama/ollama@sha256:" + "7" * 64
                elif case == "wrong_release":
                    version = "b" * 40
                elif case == "unverified":
                    data["result"] = "failed"
                elif case == "provider_starting":
                    rows["ollama"]["State"]["Health"]["Status"] = "starting"
                by_id = {r["Id"]: r for r in rows.values()}
                def docker(argv, **kwargs):
                    command = argv[1]
                    if command == "ps":
                        return "\n".join(r["Id"] for r in rows.values()
                                         if r["State"]["Status"] == "exited")
                    if command == "inspect":
                        return json.dumps([by_id[i] if i in by_id else rows[i.removeprefix("weltgewebe-").removesuffix("-1")] for i in argv[2:]])
                    if command == "exec":
                        return json.dumps({"commit": version})
                    if command == "image":
                        self.assertEqual(argv[2:], ["inspect", oi])
                        return json.dumps([{"Id": oi, "RepoDigests": ["ollama/ollama@sha256:" + "6" * 64]}])
                    if command == "start":
                        starts.append(argv[2])
                        by_id[argv[2]]["State"].update(Status="running", Running=True)
                        return argv[2]
                    self.fail(f"unexpected Docker effect: {command}")
                real_lstat = Path.lstat

                def fixture_lstat(path, *args, **kwargs):
                    observed = real_lstat(path, *args, **kwargs)
                    if path in (state / "current-release", state / "current.json"):
                        # Preserve the actual file type, inode and device;
                        # only simulate root ownership of these two markers.
                        return os.stat_result((*observed[:4], 0, *observed[5:]))
                    return observed

                ops = str(ROOT / "scripts/ops")
                sys.path.insert(0, ops)
                try:
                    import weltgewebe_secure_receipt_io as receipts
                    # Fixture ownership differs from the production root;
                    # substitute only the metadata/receipt readers.
                    with patch.object(receipts, "validate_secure_directory"), \
                         patch.object(receipts, "read_secure_json", return_value=data), \
                         patch.object(Path, "lstat", autospec=True, side_effect=fixture_lstat), \
                         patch.object(subprocess, "check_output", side_effect=docker), \
                         patch.object(sys, "argv", ["-", mode, str(state), str(releases)]), \
                         patch.dict(os.environ, {"WELTGEWEBE_OPS_SCRIPT_DIR": ops}), \
                         contextlib.redirect_stdout(io.StringIO()):
                        exec(compile(python, "<namespace-boot>", "exec"), {})
                finally:
                    sys.path.remove(ops)
                return starts

            self.assertEqual(execute("worker", mode="probe"), [])
            self.assertEqual(execute("worker"), [wid])
            self.assertEqual(execute("both"), [oid])
            for case in ("manual_stop", "wrong_namespace", "wrong_error", "unhealthy_api",
                         "wrong_image", "wrong_provider_digest", "wrong_provider_bytes",
                         "wrong_release", "unverified", "provider_starting"):
                with self.subTest(case=case):
                    self.assertEqual(execute(case), [])

    def test_privileged_inline_python_uses_isolated_import_path(self) -> None:
        scripts = (
            self.read("scripts/ops/deploy-exact-commit-vps.sh"),
            self.read("scripts/ops/reconcile-production-main-vps.sh"),
        )
        for script in scripts:
            self.assertNotIn('export PYTHONPATH="$SCRIPT_DIR"', script)
            self.assertIn(
                'WELTGEWEBE_OPS_SCRIPT_DIR="$SCRIPT_DIR" python3 -I - "$@"',
                script,
            )
            self.assertNotIn("python3 - ", script)
            self.assertNotIn("python3 -c ", script)
            self.assertEqual(
                script.count("from weltgewebe_secure_receipt_io import"),
                script.count(
                    'sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])'
                ),
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attacker = root / "attacker"
            trusted = root / "trusted"
            attacker.mkdir()
            trusted.mkdir()
            marker = root / "attacker-ran"
            (attacker / "sitecustomize.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('site')\n",
                encoding="utf-8",
            )
            (attacker / "weltgewebe_secure_receipt_io.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('module')\nSOURCE = 'attacker'\n",
                encoding="utf-8",
            )
            (trusted / "weltgewebe_secure_receipt_io.py").write_text(
                "SOURCE = 'trusted'\n",
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment["WELTGEWEBE_OPS_SCRIPT_DIR"] = str(trusted)
            result = subprocess.run(
                [sys.executable, "-I", "-"],
                cwd=attacker,
                env=environment,
                input=(
                    "import os\n"
                    "import sys\n"
                    "sys.path.insert(0, os.environ['WELTGEWEBE_OPS_SCRIPT_DIR'])\n"
                    "from weltgewebe_secure_receipt_io import SOURCE\n"
                    "print(SOURCE)\n"
                ),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(result.stdout.strip(), "trusted")
            self.assertFalse(marker.exists())

    def test_recovery_import_bootstrap_is_separate_from_release(self) -> None:
        installer = self.read("scripts/ops/install-production-reconciler.sh")
        self.assertIn("--recovery-import-only cannot be combined with deployment modes", installer)
        gate = installer.index("if ((RECOVERY_IMPORT_ONLY == 0)); then")
        branch = installer.index("if ((RECOVERY_IMPORT_ONLY == 1)); then")
        self.assertIn('python3 -I "$authorization_checker" --commit "$COMMIT"', installer[gate:branch])
        self.assertIn("prepare_recovery_import\n  exit 0", installer[branch:])
        self.assertLess(branch, installer.index('timer_was_enabled=0'))
        self.assertLess(branch, installer.index('systemctl disable --now'))
        self.assertLess(branch, installer.index('atomic_install "$staging/weltgewebe-verify-production-hold-release"'))
        function = installer[installer.index("prepare_recovery_import() ("):branch]
        self.assertNotIn("systemctl", function)
        self.assertNotIn("sudoers", function)
        self.assertNotIn("production-hold-release.json", function)
        self.assertNotIn("production-recovery-signer.json", function)

    def test_recovery_import_bootstrap_exact_source_and_fail_closed(self) -> None:
        installer = self.read("scripts/ops/install-production-reconciler.sh")
        start = installer.index("prepare_recovery_import() (")
        end = installer.index("if ((RECOVERY_IMPORT_ONLY == 1)); then", start)
        function = installer[start:end]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            repo.mkdir()
            destination = root / "trusted"
            destination.mkdir()
            target = destination / "weltgewebe-recovery-import-verifier"
            target.write_bytes(b"old")
            source = repo / "scripts/ops/verify_production_hold_release.py"
            source.parent.mkdir(parents=True)
            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
            git("init", "-b", "main")
            git("config", "user.name", "Recovery fixture")
            git("config", "user.email", "recovery@example.invalid")
            git("remote", "add", "origin", str(repo))

            def commit(content: str) -> str:
                source.write_text(content, encoding="utf-8")
                git("add", "scripts/ops/verify_production_hold_release.py")
                git("commit", "-m", "fixture")
                return git("rev-parse", "HEAD")

            def run(revision: str, *, trusted: bool = True) -> subprocess.CompletedProcess[str]:
                # Redirect only the hard-coded destination in this test fixture.
                # Production has no destination parameter. The root-owned
                # ancestor guard is exercised by existing installer tests.
                isolated = function.replace(
                    '"/usr/local/libexec/weltgewebe-recovery-import-verifier"',
                    shlex.quote(str(target)),
                )
                guard = '[[ "$1" == ' + shlex.quote(str(destination)) + ' ]]'
                if not trusted:
                    guard = "return 1"
                script = (
                    "set -Eeuo pipefail\n"
                    "fail() { echo \"$*\" >&2; exit 1; }\n"
                    "require_root_trusted_git_directory_chain() { " + guard + "; }\n"
                    + isolated
                    + "\nREPO_DIR=" + shlex.quote(str(repo))
                    + "\nCOMMIT=" + shlex.quote(revision)
                    + "\nprepare_recovery_import\n"
                )
                return subprocess.run(
                    ["bash", "-c", script], text=True, capture_output=True,
                    check=False,
                )

            approved = "# --adopt-external-recovery\nprint('reviewed')\n"
            revision = commit(approved)
            # The installer must read the commit object, never mutable worktree bytes.
            source.write_text("raise RuntimeError('unreviewed')\n", encoding="utf-8")
            self.assertNotEqual(run(revision, trusted=False).returncode, 0)
            self.assertEqual(target.read_bytes(), b"old")
            passed = run(revision)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            self.assertIn("release_authorized=false", passed.stdout)
            self.assertEqual(target.read_text(encoding="utf-8"), approved)
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)

            missing = commit("print('no import')\n")
            self.assertNotEqual(run(missing).returncode, 0)
            broken = commit("# --adopt-external-recovery\nnot valid python !\n")
            self.assertNotEqual(run(broken).returncode, 0)
            # Main advanced: the former valid commit may not be republished.
            self.assertNotEqual(run(revision).returncode, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), approved)
            self.assertEqual(list(destination.iterdir()), [target])

    def test_deploy_helper_rechecks_main_after_public_readback(self) -> None:
        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        self.assertGreaterEqual(script.count("fetch_main"), 3)
        deploy = script.index('"$release_dir/scripts/weltgewebe-up"')
        public_readback = script.index('api_body_file="$(mktemp', deploy)
        post_check = script.index('post_deploy_main="$(fetch_main)"', public_readback)
        verified_link = script.index('ln -sfn "receipts/$COMMIT.json"', post_check)
        self.assertLess(deploy, public_readback)
        self.assertLess(public_readback, post_check)
        self.assertLess(post_check, verified_link)
        self.assertIn("superseded_after_deploy", script)
        self.assertIn("readonly EX_TEMPFAIL=75", script)
        self.assertIn("readonly EXIT_SUPERSEDED_AFTER_MIGRATION=79", script)
        self.assertIn("readonly EXIT_SUPERSEDED_AFTER_DEPLOY=80", script)
        self.assertIn('exit "$EXIT_SUPERSEDED_AFTER_DEPLOY"', script)
        self.assertNotIn("curl -fsSI", script)
        self.assertIn("--max-filesize 1048576", script)
        self.assertIn("write_bounded_response", script)
        self.assertIn('api_body_file="$(mktemp', script)
        self.assertIn("awk -F':'", script)

    def test_reconciler_requires_germany_artifacts_before_frontend_build(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        guard = script.index("# Nationwide Germany is the production sovereign contract.")
        docker_build = script.index("docker run --rm", guard)
        self.assertLess(guard, docker_build)
        for marker in (
            "basemap-germany.pmtiles",
            "basemap-germany.meta.json",
            "map-style/style-germany.json",
            "map-style/style-germany-dark.json",
            "--env PUBLIC_BASEMAP_VARIANT=germany",
        ):
            self.assertIn(marker, script)
        self.assertIn("nationwide Germany basemap alias escapes canonical data root", script)
        self.assertIn("nationwide Germany basemap target is group- or world-writable", script)
        self.assertIn("build/_app/basemap-build.json", script)
        self.assertIn("frontend basemap build identity mismatch", script)
        self.assertIn("WELTGEWEBE_FRONTEND_BASEMAP_IDENTITY_URL", script)
        self.assertIn("WELTGEWEBE_FRONTEND_BASEMAP_LIGHT_STYLE_URL", script)
        self.assertIn("WELTGEWEBE_FRONTEND_BASEMAP_DARK_STYLE_URL", script)
        self.assertIn("WELTGEWEBE_FRONTEND_BASEMAP_PMTILES_URL", script)
        self.assertIn("verify_public_germany_basemap_delivery", script)
        self.assertIn('verify_public_germany_basemap_delivery "$base" "$style_sha" "$dark_sha"', script)
        self.assertIn(
            "<< 'PY_PUBLIC_BASEMAP_IDENTITY' || return 1", script
        )
        self.assertIn("reason=basemap_identity_drift", script)
        self.assertIn(
            "public nationwide Germany basemap delivery mismatch after deploy", script
        )
        self.assertIn("/local-basemap/style-germany.json", script)
        self.assertIn("/local-basemap/style-germany-dark.json", script)
        self.assertIn("/local-basemap/basemap-germany.pmtiles", script)
        self.assertIn("--range 0-126", script)
        self.assertIn("public Germany PMTiles range response is not HTTP 206", script)

    def test_reconciler_binds_noop_and_postdeploy_to_schaubild_runtime_lock(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        self.assertIn("WELTGEWEBE_SCHAUWERK_MANIFEST_URL", script)
        self.assertIn("infra/schauwerk-editor/release-lock.json", script)
        self.assertIn("weltgewebe-schauwerk-runtime-lock.v1", script)
        self.assertIn("ghcr.io/heimgewebe/schauwerk-schaubild", script)
        self.assertIn("verify_public_schauwerk_runtime", script)
        rollback = script[script.index("attempt_application_rollback() {"):
                          script.index("\n}\n\nis_terminal_success_state()", script.index("attempt_application_rollback() {"))]
        self.assertIn("rollback_compose_runtime restore", rollback)
        self.assertIn('verify_public_schauwerk_runtime "$image" "$source"', rollback)
        self.assertIn('verify_public_germany_basemap_delivery "$base" "$style_sha" "$dark_sha"', rollback)
        self.assertIn("write_state rolled_back", rollback)
        self.assertIn('verify_public_schauwerk_runtime "$image" "$source"', script)
        self.assertIn("org.opencontainers.image.revision", script)
        self.assertIn("org.opencontainers.image.source", script)
        self.assertIn('"$expected_schauwerk_source_commit"', script)
        self.assertIn("reason=schaubild_runtime_image_identity_drift", script)
        self.assertIn(
            "public Schaubild runtime does not match the reviewed OCI digest after deploy",
            script,
        )
        self.assertIn("schauwerk-standalone-editor-manifest.v2", script)
        self.assertIn("schauwerk-native-diagram-v1", script)
        no_op = script.index(
            'if [[ "$basemap_identity_matches" == "1" && "$schauwerk_identity_matches" == "1" ]]'
        )
        repair = script.index("repair_observed_deployment_state", no_op)
        self.assertLess(no_op, repair)

    def test_schaubild_runtime_health_waits_through_starting(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        start = script.index("verify_public_schauwerk_runtime() {")
        end = script.index(
            "\n}\n\nverify_public_germany_basemap_delivery()", start
        ) + 2
        function = script[start:end]
        expected_image_ref = (
            "ghcr.io/heimgewebe/schauwerk-schaubild@sha256:" + "d" * 64
        )
        with tempfile.TemporaryDirectory() as temporary:
            health_counter = Path(temporary) / "health-counter"
            environment = os.environ.copy()
            environment["EXPECTED_IMAGE_REF"] = expected_image_ref
            environment["EXPECTED_SOURCE_COMMIT"] = "c" * 40
            environment["HEALTH_COUNTER"] = str(health_counter)
            harness = f"""\
set -euo pipefail
{function}
sleep() {{ :; }}
docker() {{
  if [[ "$1" == "ps" ]]; then
    printf 'schaubild-runtime\\n'
    return 0
  fi
  if [[ "$1" == "inspect" && "${3:-}" == '{{{{.Config.Image}}}}' ]]; then
    printf '%s\\n' "$EXPECTED_IMAGE_REF"
    return 0
  fi
  if [[ "$1" == "inspect" && "${3:-}" == '{{{{json .Config.Labels}}}}' ]]; then
    printf '%s\\n' '{{"org.opencontainers.image.revision":"cccccccccccccccccccccccccccccccccccccccc","org.opencontainers.image.source":"https://github.com/heimgewebe/schauwerk"}}'
    return 0
  fi
  if [[ "$1" == "inspect" && "${3:-}" == '{{{{if .State.Health}}}}{{{{.State.Health.Status}}}}{{{{end}}}}' ]]; then
    count=0
    if [[ -e "$HEALTH_COUNTER" ]]; then
      count="$(cat "$HEALTH_COUNTER")"
    fi
    count=$((count + 1))
    printf '%s\\n' "$count" > "$HEALTH_COUNTER"
    if (( count == 1 )); then
      printf 'starting\\n'
    else
      printf 'healthy\\n'
    fi
    return 0
  fi
  return 97
}}
curl() {{
  printf '%s\\n' '{{"schema_version":"schauwerk-standalone-editor-manifest.v2","editor_engine":"schauwerk-native-diagram-v1","cutover_status":"native-primary-with-legacy-compatibility","native_renderer":{{"renderer":"schauwerk-native-diagram-v1","api_path":"/schaubild/api/native-viewer","public_base_path":"/schaubild"}}}}'
}}
run_ops_python() {{
  python3 -I - "$@"
}}
SCHAUWERK_MANIFEST_URL='https://example.invalid/schaubild/manifest.json'
verify_public_schauwerk_runtime "$EXPECTED_IMAGE_REF" "$EXPECTED_SOURCE_COMMIT"
"""
            result = subprocess.run(
                ["bash", "-c", harness],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(health_counter.read_text(encoding="utf-8").strip(), "2")

    def test_deploy_helper_runs_bounded_migrations_before_full_deploy(self) -> None:
        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        migration = script.index("run_release_deploy migration")
        post_migration_main = script.index('remote_main="$(fetch_main)"', migration)
        full = script.index("run_release_deploy full", post_migration_main)
        public_readback = script.index('api_headers="$(mktemp', full)
        self.assertLess(migration, post_migration_main)
        self.assertLess(post_migration_main, full)
        self.assertLess(full, public_readback)
        self.assertIn('write_deploy_receipt "superseded_after_migration"', script)
        self.assertIn('"$completed_at" "" "" "$remote_main"', script)
        self.assertIn("production_deployment=superseded_after_migration", script)
        self.assertIn("migration_completed_at", script)
        self.assertIn("production_deployment_phase=migration state=starting", script)
        self.assertIn("production_deployment_phase=migration state=completed", script)
        self.assertIn("production_deployment_phase=full state=starting", script)
        self.assertIn('exit "$EXIT_SUPERSEDED_AFTER_MIGRATION"', script)
        self.assertIn("--deploy-scope migration", script)
        self.assertIn('"+refs/heads/main:refs/remotes/origin/main" || return 1', script)
        self.assertIn("rev-parse refs/remotes/origin/main || return 1", script)

    def test_migration_skip_is_decided_before_receipt_overwrite(self) -> None:
        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        decision = script.index("if can_skip_migration; then")
        receipt = script.index('write_deploy_receipt "deploying"', decision)
        migration = script.index("run_release_deploy migration", receipt)
        self.assertLess(decision, receipt)
        self.assertLess(receipt, migration)
        self.assertIn('if [[ "$skip_migration" == true ]]; then', script)
        self.assertIn("reason=verified_unchanged_migrations", script)
        self.assertIn('"--", "apps/api/migrations/"', script)
        self.assertIn('git("merge-base", "--is-ancestor", previous, target)', script)

    def test_deploy_helper_preserves_legacy_checkout_and_binds_main(self) -> None:
        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        self.assertIn("+refs/heads/main:refs/remotes/origin/main", script)
        self.assertIn('worktree add --detach "$release_dir" "$COMMIT"', script)
        for forbidden in ("git reset", "git clean", "git switch", "git pull"):
            self.assertNotIn(forbidden, script)
        self.assertIn(
            'PRODUCTION_LOCK_FILE="${STATE_ROOT}/production-deployment.lock"',
            script,
        )
        self.assertIn("WELTGEWEBE_PRODUCTION_LOCK_FD", script)
        self.assertIn("WELTGEWEBE_DEPLOY_INVOCATION_ID", script)
        self.assertIn("inherited deploy invocation identity is invalid", script)
        self.assertIn('lock_handoff="inherited"', script)
        self.assertIn("production_deployment=already_running", script)
        receipt_io = self.read("scripts/ops/weltgewebe_secure_receipt_io.py")
        self.assertIn("from weltgewebe_secure_receipt_io import", script)
        self.assertIn("write_secure_json", script)
        for receipt_guard in (
            "os.O_EXCL",
            "O_NOFOLLOW",
            "os.fchmod(file_fd, mode)",
            "metadata.st_nlink != 1",
            "os.replace(",
        ):
            self.assertIn(receipt_guard, receipt_io)
        self.assertIn(
            '"$release_dir/scripts/weltgewebe-up" "${arguments[@]}" 9>&-', script
        )
        self.assertNotIn("${STATE_ROOT}/deploy.lock", script)
        self.assertIn("ARCHIVE_VALIDATOR", script)
        self.assertIn("validate_release_tree", script)
        self.assertIn("release contains unexpected state", script)
        self.assertIn("release directory is not root-owned", script)
        self.assertIn(
            'find "$release_dir/apps/web/build" -type f -exec chmod 0644', script
        )
        self.assertIn('ln -s "$basemap_real" "$release_dir/build/basemap"', script)
        self.assertIn("basemap link escapes the canonical data root", script)
        self.assertIn("-type l -print0", script)
        self.assertIn(
            'install -d -o root -g root -m 0700 "$STATE_ROOT/receipts"', script
        )

    def test_deploy_helper_requires_immutable_root_artifact(self) -> None:
        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        self.assertIn("web artifact escaped the root-owned artifact directory", script)
        self.assertIn("web artifact is not root-owned", script)
        self.assertIn("web artifact is group- or world-writable", script)
        self.assertIn("web artifact has unexpected hard links", script)
        self.assertIn("web artifact changed during validation", script)
        self.assertGreaterEqual(script.count('sha256sum "$artifact_real"'), 2)
        self.assertIn('write_deploy_receipt \\\n      "failed"', script)

    def run_release_cleanup(self, release: Path) -> subprocess.CompletedProcess[str]:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        start = script.index("path_contains_mount() {")
        end = script.index("\nprune_releases() {", start)
        cleanup_functions = script[start:end]
        command = f"""set -Eeuo pipefail
SCRIPT_DIR={str(ROOT / 'scripts/ops')!r}
run_ops_python() {{
  WELTGEWEBE_OPS_SCRIPT_DIR="$SCRIPT_DIR" python3 -I - "$@"
}}
{cleanup_functions}
cleanup_release_runtime_paths "$1"
"""
        return subprocess.run(
            ["bash", "-c", command, "release-cleanup-test", str(release)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

    def run_deploy_web_cleanup(self, release: Path) -> subprocess.CompletedProcess[str]:
        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        start = script.index("path_contains_mount() {")
        end = script.index("\nwrite_deploy_receipt() {", start)
        cleanup_functions = script[start:end]
        command = f"""set -Eeuo pipefail
SCRIPT_DIR={str(ROOT / 'scripts/ops')!r}
run_ops_python() {{
  WELTGEWEBE_OPS_SCRIPT_DIR="$SCRIPT_DIR" python3 -I - "$@"
}}
fail() {{
  echo "ERROR: $*" >&2
  exit 1
}}
release_dir="$1"
release_real="$(realpath -e -- "$release_dir")"
{cleanup_functions}
remove_release_web_build
"""
        return subprocess.run(
            ["bash", "-c", command, "deploy-web-cleanup-test", str(release)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_reconciler_preserves_explicit_terminal_success_states(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        start = script.index("is_terminal_success_state() {")
        end = script.index("\ntrap cleanup EXIT", start)
        cleanup_functions = script[start:end]
        terminal_states = (
            "consistent_observed_unattested",
            "deferred",
            "verified",
            "verified_observed",
            "superseded_after_observe",
            "superseded_after_migration",
            "superseded_after_deploy",
            "superseded_after_verify",
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = f"""set +e
temporary_artifact=""
temporary_source=""
source_archive=""
target_commit=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
state_result="$1"
OUTPUT="$2"
write_state() {{
  printf '%s\n' "$1" > "$OUTPUT"
}}
{cleanup_functions}
false
cleanup
"""
            for state in terminal_states:
                output = root / f"{state}.txt"
                result = subprocess.run(
                    ["bash", "-c", command, "state-test", state, str(output)],
                    cwd=ROOT,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 1, state)
                self.assertFalse(output.exists(), state)

            output = root / "building.txt"
            result = subprocess.run(
                ["bash", "-c", command, "state-test", "building", str(output)],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(output.read_text(encoding="utf-8"), "failed\n")

        self.assertIn('! is_terminal_success_state "$state_result"', script)
        self.assertNotIn('^\(verified|superseded\)', script)

    def test_deploy_helper_web_cleanup_is_boundary_guarded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / ("6" * 40)
            web = release / "apps/web"
            external = root / "external-web"
            web.mkdir(parents=True)
            external.mkdir()
            sentinel = external / "sentinel"
            sentinel.write_text("persistent", encoding="utf-8")
            (web / "build").symlink_to(external, target_is_directory=True)

            result = self.run_deploy_web_cleanup(release)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((web / "build").exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "persistent")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / ("7" * 40)
            apps = release / "apps"
            external = root / "external-web"
            external_build = external / "build"
            apps.mkdir(parents=True)
            external_build.mkdir(parents=True)
            sentinel = external_build / "sentinel"
            sentinel.write_text("persistent", encoding="utf-8")
            (apps / "web").symlink_to(external, target_is_directory=True)

            result = self.run_deploy_web_cleanup(release)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cleanup parent is unsafe", result.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "persistent")

        script = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        self.assertIn('path_contains_mount "$web_build_real" "$release_real"', script)
        self.assertIn('rm -rf --one-file-system -- "$web_build_real"', script)
        self.assertNotIn('rm -rf -- "$release_dir/apps/web/build"', script)

    def test_reconciler_prunes_legacy_basemap_directory_safely(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / ("a" * 40)
            legacy_basemap = release / "build/basemap"
            web_build = release / "apps/web/build"
            persistent_basemap = root / "persistent-basemap"
            legacy_basemap.mkdir(parents=True)
            web_build.mkdir(parents=True)
            persistent_basemap.mkdir()
            (legacy_basemap / "legacy.pmtiles").write_text("legacy", encoding="utf-8")
            (web_build / "index.html").write_text("generated", encoding="utf-8")
            sentinel = persistent_basemap / "canonical.pmtiles"
            sentinel.write_text("persistent", encoding="utf-8")
            (legacy_basemap / "external-link").symlink_to(sentinel)

            result = self.run_release_cleanup(release)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(legacy_basemap.exists())
            self.assertFalse(web_build.exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "persistent")

    def test_reconciler_unlinks_basemap_symlink_without_following_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / ("b" * 40)
            build = release / "build"
            persistent_basemap = root / "persistent-basemap"
            build.mkdir(parents=True)
            persistent_basemap.mkdir()
            sentinel = persistent_basemap / "canonical.pmtiles"
            sentinel.write_text("persistent", encoding="utf-8")
            (build / "basemap").symlink_to(persistent_basemap, target_is_directory=True)

            result = self.run_release_cleanup(release)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((build / "basemap").exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "persistent")

    def test_reconciler_unlinks_web_build_symlink_without_following_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / ("f" * 40)
            web = release / "apps/web"
            external = root / "external-web"
            web.mkdir(parents=True)
            external.mkdir()
            sentinel = external / "sentinel"
            sentinel.write_text("persistent", encoding="utf-8")
            (web / "build").symlink_to(external, target_is_directory=True)

            result = self.run_release_cleanup(release)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((web / "build").exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "persistent")

    def test_reconciler_refuses_intermediate_web_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / ("1" * 40)
            apps = release / "apps"
            external = root / "external-web"
            external_build = external / "build"
            apps.mkdir(parents=True)
            external_build.mkdir(parents=True)
            sentinel = external_build / "sentinel"
            sentinel.write_text("persistent", encoding="utf-8")
            (apps / "web").symlink_to(external, target_is_directory=True)

            result = self.run_release_cleanup(release)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("release cleanup parent is unsafe", result.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "persistent")

    def test_reconciler_refuses_unprotected_legacy_basemap_content(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            release = Path(temporary) / ("c" * 40)
            legacy_basemap = release / "build/basemap"
            legacy_basemap.mkdir(parents=True)
            unsafe = legacy_basemap / "mutable.pmtiles"
            unsafe.write_text("mutable", encoding="utf-8")
            unsafe.chmod(0o666)

            result = self.run_release_cleanup(release)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not exclusively owned and protected", result.stderr)
            self.assertTrue(unsafe.exists())

    def fixture_receipt_python(self) -> str:
        # Production uses uid 0. Exercise the same descriptor-bound reader
        # and writer in a non-root temporary test directory.
        code = (
            "import functools,os,sys;"
            "sys.path.insert(0,os.environ['WELTGEWEBE_OPS_SCRIPT_DIR']);"
            "import weltgewebe_secure_receipt_io as io;"
            "io.read_secure_json=functools.partial(io.read_secure_json,expected_uid=os.getuid());"
            "io.write_secure_json=functools.partial(io.write_secure_json,expected_uid=os.getuid());"
            "exec(compile(sys.stdin.read(),'<receipt-fixture>','exec'))"
        )
        return (
            "run_ops_python() { WELTGEWEBE_OPS_SCRIPT_DIR="
            + shlex.quote(str(ROOT / "scripts/ops")) + " "
            + shlex.quote(sys.executable) + " -I -c " + shlex.quote(code)
            + ' "$@"; }'
        )

    def run_artifact_retention(self, root: Path) -> subprocess.CompletedProcess[str]:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        artifact_functions = script[
            script.index("prune_artifacts() {"):
            script.index("\nprune_deploy_contention_receipts() {")
        ]
        release_functions = script[
            script.index("path_contains_mount() {"):
            script.index('\n[[ "$EUID" -eq 0 ]]')
        ]
        command = f"""set -Eeuo pipefail
STATE_ROOT="$1/state"
RELEASE_ROOT="$1/releases"
ARTIFACT_ROOT="$1/artifacts"
SOURCE_CHECKOUT="$1/source"
target_commit="$2"
{self.fixture_receipt_python()}
# Only emulate privileged ownership and Git worktree bookkeeping.
# All age, count, path, mode, marker, and removal operations are real.
stat() {{
  if [[ "$1" == "--format=%u" ]]; then
    printf '0\\n'
  else
    command stat "$@"
  fi
}}
git() {{
  if [[ "$3" == "rev-parse" && "$4" == "HEAD" ]]; then
    printf '%s\\n' "${{2##*/}}"
  elif [[ "$3" == "worktree" && "$4" == "remove" ]]; then
    command rm -rf -- "$5"
  elif [[ "$3" != "status" && "$3" != "worktree" ]]; then
    return 1
  fi
}}
{artifact_functions}
{release_functions}
cleanup_release_runtime_paths() {{ return 0; }}
prune_artifacts
prune_releases
"""
        return subprocess.run(
            ["bash", "-c", command, "artifact-retention", str(root), "d" * 40],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )

    def make_retention_fixture(self, root: Path) -> None:
        for directory in ("state/reconcile-receipts", "releases", "artifacts", "source"):
            (root / directory).mkdir(parents=True)
        for letter in "abcde":
            commit = letter * 40
            release = root / "releases" / commit
            release.mkdir()
            artifact = root / "artifacts" / f"web-{commit}.tar.gz"
            artifact.write_text("fixture", encoding="utf-8")
            for path in (release, artifact):
                os.utime(path, (1_600_000_000, 1_600_000_000))
        state = root / "state"
        (state / "current-release").symlink_to(root / "releases" / ("a" * 40))
        (state / "previous-release").symlink_to(root / "releases" / ("b" * 40))
        receipt = state / "reconcile-receipts" / f'{"c" * 40}.json'
        receipt.write_text("{}", encoding="utf-8")
        receipt.chmod(0o600)
        (state / "reconcile-current.json").symlink_to(
            f'reconcile-receipts/{"c" * 40}.json'
        )

    def test_reconciler_preserves_rollback_artifacts_across_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_retention_fixture(root)
            artifacts = root / "artifacts"
            # Exercise the count cap as well as age: keep the current,
            # previous, last reconciled, and in-progress target, even
            # when all four are older than twenty unrelated builds.
            for number in range(25):
                artifact = artifacts / f"web-{number:040x}.tar.gz"
                artifact.write_text("newer unrelated fixture", encoding="utf-8")
            result = self.run_artifact_retention(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            for letter in "abcd":
                self.assertTrue(
                    (artifacts / f"web-{letter * 40}.tar.gz").is_file(), letter
                )
            for letter in "abc":
                self.assertTrue((root / "releases" / (letter * 40)).is_dir(), letter)
            self.assertFalse((artifacts / f'web-{"e" * 40}.tar.gz').exists())
            self.assertFalse((root / "releases" / ("e" * 40)).exists())
            self.assertEqual(len(list(artifacts.glob("web-*.tar.gz"))), 24)

    def test_same_commit_rebuild_preserves_exact_verified_bytes(self) -> None:
        import hashlib
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        publisher = script[script.index("publish_web_artifact() {"):
                           script.index("\nprune_artifacts() {")]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_retention_fixture(root)
            artifacts = root / "artifacts"
            commit = "e" * 40
            first = b"first verified build"
            second = b"second failed build of same source"
            first_sha = hashlib.sha256(first).hexdigest()
            second_sha = hashlib.sha256(second).hexdigest()
            (artifacts / ".first").write_bytes(first)
            (artifacts / ".second").write_bytes(second)
            (artifacts / ".duplicate").write_bytes(first)
            command = f"""set -Eeuo pipefail
ARTIFACT_ROOT="$1/artifacts"
target_commit={commit}
fail() {{ echo "$*" >&2; exit 1; }}
stat() {{
  if [[ "$1" == "--format=%u" ]]; then printf '0\\n'; else command stat "$@"; fi
}}
{publisher}
temporary_artifact="$ARTIFACT_ROOT/.first"
publish_web_artifact
first_inode="$(stat --format=%i "$artifact")"
temporary_artifact="$ARTIFACT_ROOT/.second"
publish_web_artifact
temporary_artifact="$ARTIFACT_ROOT/.duplicate"
publish_web_artifact
[[ "$(stat --format=%i "$artifact")" == "$first_inode" ]]
"""
            result = subprocess.run(["bash", "-c", command, "publication", str(root)],
                                    cwd=ROOT, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            old = artifacts / f"web-{commit}-{first_sha}.tar.gz"
            new = artifacts / f"web-{commit}-{second_sha}.tar.gz"
            self.assertEqual(old.read_bytes(), first)
            self.assertEqual(new.read_bytes(), second)
            self.assertEqual(old.stat().st_nlink, 1)
            self.assertFalse((artifacts / ".duplicate").exists())
            receipt = root / "state/reconcile-receipts/last-verified.json"
            receipt.write_text(json.dumps({
                "schema_version": 3, "result": "verified",
                "target_commit": commit, "observed_main": commit,
                "web_artifact_sha256": first_sha,
                "lock_domain": "weltgewebe-production-deployment-v1",
                "lock_owner_entrypoint": "reconciler",
            }), encoding="utf-8")
            receipt.chmod(0o600)
            os.utime(old, (1_600_000_000, 1_600_000_000))
            # Retain exact old bytes plus the newest candidate, not all retries.
            stale = artifacts / f"web-{commit}-{'7' * 64}.tar.gz"
            stale.write_bytes(b"obsolete candidate")
            os.utime(stale, (1_600_000_001, 1_600_000_001))
            result = self.run_artifact_retention(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(old.read_bytes(), first)
            self.assertEqual(new.read_bytes(), second)
            self.assertFalse(stale.exists())

    def test_content_addressed_publication_refuses_unsafe_existing_bytes(self) -> None:
        import hashlib
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        publisher = script[script.index("publish_web_artifact() {"):
                           script.index("\nprune_artifacts() {")]
        for unsafe in ("corrupt", "symlink", "hardlink", "writable"):
            with self.subTest(unsafe=unsafe), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                payload = b"candidate"
                staging = root / ".staging"
                staging.write_bytes(payload)
                digest = hashlib.sha256(payload).hexdigest()
                destination = root / f"web-{'e' * 40}-{digest}.tar.gz"
                other = root / "other"
                if unsafe in ("symlink", "hardlink"):
                    other.write_bytes(payload)
                    if unsafe == "symlink":
                        destination.symlink_to(other)
                    else:
                        os.link(other, destination)
                else:
                    destination.write_bytes(b"wrong" if unsafe == "corrupt" else payload)
                    destination.chmod(0o666 if unsafe == "writable" else 0o600)
                before = destination.read_bytes()
                command = f"""set -Eeuo pipefail
ARTIFACT_ROOT="$1"
target_commit={'e' * 40}
temporary_artifact="$1/.staging"
fail() {{ echo "$*" >&2; exit 1; }}
stat() {{
  if [[ "$1" == "--format=%u" ]]; then printf '0\\n'; else command stat "$@"; fi
}}
{publisher}
publish_web_artifact
"""
                result = subprocess.run(["bash", "-c", command, "publication", str(root)],
                                        cwd=ROOT, text=True, capture_output=True, check=False)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(destination.read_bytes(), before)
                self.assertEqual(staging.read_bytes(), payload)

    def test_last_verified_receipt_survives_noop_and_failed_candidate(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        writer = script[script.index("write_state() {"):
                        script.index("\nread_deploy_terminal_result() {")]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_retention_fixture(root)
            state = root / "state"
            receipt = state / "reconcile-receipts/last-verified.json"
            command = f"""set -Eeuo pipefail
RECEIPT_ROOT="$1/state/reconcile-receipts"
{self.fixture_receipt_python()}
{writer}
target_commit={"e" * 40}
artifact_sha={"1" * 64}
write_state verified "$target_commit" 'full public verification'
cp "$RECEIPT_ROOT/last-verified.json" "$1/before.json"
write_state observed "$target_commit" 'periodic observation'
write_state consistent_observed_unattested "$target_commit" 'version only'
target_commit={"d" * 40}
artifact_sha={"2" * 64}
write_state building "$target_commit" 'next candidate'
write_state failed "" 'candidate failure'
cmp "$RECEIPT_ROOT/last-verified.json" "$1/before.json"
"""
            result = subprocess.run(
                ["bash", "-c", command, "last-verified", str(root)],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            healthy = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(healthy["target_commit"], "e" * 40)
            self.assertEqual(healthy["result"], "verified")
            self.assertEqual(healthy["web_artifact_sha256"], "1" * 64)
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            result = self.run_artifact_retention(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "releases" / ("e" * 40)).is_dir())
            self.assertTrue((root / "artifacts" / f'web-{"e" * 40}.tar.gz').is_file())

    def test_unsettled_deployment_preserves_exact_failure_and_blocks_repeat(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        writer = script[script.index("write_state() {"):
                        script.index("\nread_deploy_terminal_result() {")]
        cleanup = script[script.index("is_terminal_success_state() {"):
                         script.index("\n# A commit is not a byte identity")]
        for state in ("build-failure", "deployment-failure", "interrupted", "verified"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.make_retention_fixture(root)
                receipt_root = root / "state/reconcile-receipts"
                command = f"""set -Eeuo pipefail
RECEIPT_ROOT="$1/state/reconcile-receipts"
{self.fixture_receipt_python()}
{writer}
{cleanup}
target_commit={'d' * 40}
artifact_sha={'2' * 64}
deploy_invocation_id={'3' * 64}
state_result=""
temporary_artifact=""
temporary_source=""
source_archive=""
write_state building "$target_commit" "build started"
case "$2" in
  build-failure) exit 7 ;;
  deployment-failure)
    write_state deploying "$target_commit" "helper starting"
    exit 42 ;;
  interrupted)
    write_state deploying "$target_commit" "helper starting"
    trap - EXIT
    exit 9 ;;
  verified)
    write_state deploying "$target_commit" "helper starting"
    write_state verified "$target_commit" "public readback passed" ;;
esac
"""
                result = subprocess.run(
                    ["bash", "-c", command, "attempt", str(root), state],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                expected = {"build-failure": (7, "failed"),
                            "deployment-failure": (42, "deployment_failed"),
                            "interrupted": (9, "deploying"),
                            "verified": (0, "verified")}[state]
                self.assertEqual(result.returncode, expected[0], result.stderr)
                path = receipt_root / f"{'d' * 40}.json"
                before = path.read_bytes()
                evidence = json.loads(before)
                self.assertEqual(evidence["result"], expected[1])
                retry = f"""set -Eeuo pipefail
RECEIPT_ROOT="$1/state/reconcile-receipts"
{self.fixture_receipt_python()}
{writer}
require_settled_target {'d' * 40}
"""
                retried = subprocess.run(
                    ["bash", "-c", retry, "retry", str(root)],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                if state in ("deployment-failure", "interrupted"):
                    self.assertNotEqual(retried.returncode, 0)
                    self.assertIn("unsettled deployment", retried.stderr)
                    self.assertEqual(evidence["deploy_invocation_id"], "3" * 64)
                    self.assertEqual(evidence["web_artifact_sha256"], "2" * 64)
                else:
                    self.assertEqual(retried.returncode, 0, retried.stderr)
                self.assertEqual(path.read_bytes(), before)

    def test_unsettled_deployment_rejects_unsafe_previous_receipt(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        guard = script[script.index("require_settled_target() {"):
                       script.index("\nread_deploy_terminal_result() {")]
        for invalid in ("wrong-commit", "wrong-invocation", "missing-artifact", "symlink", "writable"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.make_retention_fixture(root)
                receipt_root = root / "state/reconcile-receipts"
                path = receipt_root / f"{'d' * 40}.json"
                payload = {
                    "schema_version": 3, "target_commit": "d" * 40,
                    "lock_domain": "weltgewebe-production-deployment-v1",
                    "lock_owner_entrypoint": "reconciler",
                    "result": "deployment_failed",
                    "deploy_invocation_id": "3" * 64,
                    "web_artifact_sha256": "2" * 64,
                }
                if invalid == "wrong-commit":
                    payload["target_commit"] = "a" * 40
                elif invalid == "wrong-invocation":
                    payload["deploy_invocation_id"] = "invalid"
                elif invalid == "missing-artifact":
                    del payload["web_artifact_sha256"]
                destination = path.with_name("other.json") if invalid == "symlink" else path
                destination.write_text(json.dumps(payload), encoding="utf-8")
                destination.chmod(0o666 if invalid == "writable" else 0o600)
                if invalid == "symlink":
                    path.symlink_to(destination)
                before = destination.read_bytes()
                command = f"""set -Eeuo pipefail
RECEIPT_ROOT="$1/state/reconcile-receipts"
{self.fixture_receipt_python()}
{guard}
require_settled_target {'d' * 40}
"""
                result = subprocess.run(
                    ["bash", "-c", command, "unsafe-receipt", str(root)],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(destination.read_bytes(), before)

    def test_invalid_last_verified_receipt_inhibits_pruning(self) -> None:
        for invalid in ("wrong-result", "wrong-commit", "wrong-digest", "symlink", "unsafe-mode"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.make_retention_fixture(root)
                receipt = root / "state/reconcile-receipts/last-verified.json"
                payload = {
                    "schema_version": 3, "result": "verified",
                    "target_commit": "e" * 40, "observed_main": "e" * 40,
                    "web_artifact_sha256": "1" * 64,
                    "lock_domain": "weltgewebe-production-deployment-v1",
                    "lock_owner_entrypoint": "reconciler",
                }
                if invalid == "wrong-result":
                    payload["result"] = "consistent_observed_unattested"
                elif invalid == "wrong-commit":
                    payload["observed_main"] = "a" * 40
                elif invalid == "wrong-digest":
                    payload["web_artifact_sha256"] = None
                if invalid == "symlink":
                    other = receipt.with_name("other.json")
                    other.write_text(json.dumps(payload), encoding="utf-8")
                    receipt.symlink_to(other)
                else:
                    receipt.write_text(json.dumps(payload), encoding="utf-8")
                    receipt.chmod(0o666 if invalid == "unsafe-mode" else 0o600)
                result = self.run_artifact_retention(root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("skipping web artifact pruning", result.stderr)
                self.assertIn("skipping release pruning", result.stderr)
                self.assertTrue((root / "releases" / ("e" * 40)).is_dir())

    def test_reconciler_refuses_pruning_on_ambiguous_retention_markers(self) -> None:
        for invalid in ("missing-current", "outside-previous", "broken-reconciled",
                        "nonlink-reconciled", "unsafe-receipt-mode"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.make_retention_fixture(root)
                state = root / "state"
                if invalid == "missing-current":
                    (state / "current-release").unlink()
                elif invalid == "outside-previous":
                    (state / "previous-release").unlink()
                    (state / "previous-release").symlink_to(root)
                elif invalid == "broken-reconciled":
                    (state / "reconcile-current.json").unlink()
                    (state / "reconcile-current.json").symlink_to(
                        f'reconcile-receipts/{"f" * 40}.json'
                    )
                elif invalid == "nonlink-reconciled":
                    (state / "reconcile-current.json").unlink()
                    (state / "reconcile-current.json").write_text("{}", encoding="utf-8")
                else:
                    (state / "reconcile-current.json").resolve().chmod(0o666)
                result = self.run_artifact_retention(root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("skipping web artifact pruning", result.stderr)
                self.assertIn("skipping release pruning", result.stderr)
                for letter in "abcde":
                    self.assertTrue(
                        (root / "artifacts" / f"web-{letter * 40}.tar.gz").exists()
                    )
                    self.assertTrue((root / "releases" / (letter * 40)).exists())

    def test_reconciler_retains_release_when_guarded_cleanup_refuses(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        start = script.index("path_contains_mount() {")
        end = script.index('\n[[ "$EUID" -eq 0 ]]', start)
        cleanup_functions = script[start:end]
        command = f"""set -Eeuo pipefail
SCRIPT_DIR={str(ROOT / 'scripts/ops')!r}
STATE_ROOT="$1/state"
RELEASE_ROOT="$1/releases"
SOURCE_CHECKOUT="$1/source"
mkdir -p "$STATE_ROOT" "$RELEASE_ROOT" "$SOURCE_CHECKOUT"
protected_release="$RELEASE_ROOT/0000000000000000000000000000000000000000"
mkdir -p "$protected_release"
ln -s "$protected_release" "$STATE_ROOT/current-release"
run_ops_python() {{
  WELTGEWEBE_OPS_SCRIPT_DIR="$SCRIPT_DIR" python3 -I - "$@"
}}
stat() {{
  printf '0\n'
}}
git() {{
  if [[ "$#" -ge 4 && "$1" == "-C" && "$3" == "rev-parse" && "$4" == "HEAD" ]]; then
    printf '%s\n' "${{2##*/}}"
  fi
  return 0
}}
rm() {{
  if [[ "${{FAIL_WEB_RM:-0}}" == "1" && "$*" == *"/apps/web/build"* ]]; then
    return 1
  fi
  command rm "$@"
}}
{cleanup_functions}
prune_releases
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / "releases" / ("d" * 40)
            unsafe = release / "build/basemap/mutable.pmtiles"
            unsafe.parent.mkdir(parents=True)
            unsafe.write_text("mutable", encoding="utf-8")
            unsafe.chmod(0o666)
            old = 1_600_000_000
            os.utime(release, (old, old))

            result = subprocess.run(
                ["bash", "-c", command, "release-prune-test", str(root)],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(unsafe.exists())
            self.assertIn(
                "retaining release after guarded cleanup refusal", result.stderr
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / "releases" / ("e" * 40)
            generated = release / "apps/web/build/index.html"
            generated.parent.mkdir(parents=True)
            generated.write_text("generated", encoding="utf-8")
            old = 1_600_000_000
            os.utime(release, (old, old))
            environment = dict(os.environ)
            environment["FAIL_WEB_RM"] = "1"

            result = subprocess.run(
                ["bash", "-c", command, "release-prune-test", str(root)],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(generated.exists())
            self.assertIn("could not remove release web build", result.stderr)
            self.assertIn(
                "retaining release after guarded cleanup refusal", result.stderr
            )

    def test_mount_intersection_detects_ancestor_and_descendant_mounts(self) -> None:
        for script_path in (
            "scripts/ops/reconcile-production-main-vps.sh",
            "scripts/ops/deploy-exact-commit-vps.sh",
        ):
            script = self.read(script_path)
            function_start = script.index("path_contains_mount() {")
            source_start = script.index("import os\n", function_start)
            source_end = script.index("\nPY\n}", source_start)
            source = script[source_start:source_end]

            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                boundary = root / "release"
                target = boundary / "apps/web/build"
                target.mkdir(parents=True)

                def probe(*mount_paths: Path) -> int:
                    mountinfo = root / "mountinfo"
                    mountinfo.write_text(
                        "".join(
                            f"36 25 0:32 / {path} rw - ext4 /dev/root rw\n"
                            for path in mount_paths
                        ),
                        encoding="utf-8",
                    )
                    return subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-",
                            str(target),
                            str(boundary),
                            str(mountinfo),
                        ],
                        input=source,
                        text=True,
                        capture_output=True,
                        check=False,
                    ).returncode

                self.assertEqual(probe(boundary / "apps/web"), 0, script_path)
                self.assertEqual(probe(target / "cache"), 0, script_path)
                self.assertEqual(probe(boundary), 0, script_path)
                self.assertEqual(
                    probe(Path("/"), root / "outside"), 1, script_path
                )

    def test_reconciler_release_cleanup_is_mount_and_boundary_guarded(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        self.assertIn('/proc/self/mountinfo', script)
        self.assertIn('mount_within_boundary', script)
        self.assertIn('target_within_mount', script)
        self.assertIn('legacy release basemap contains a mount', script)
        self.assertIn('legacy release basemap escaped release root', script)
        self.assertIn('rm -rf --one-file-system -- "$basemap_real"', script)
        self.assertNotIn('rm -f -- "$release_dir/build/basemap"', script)

    def test_reconciler_build_cache_cleanup_is_backend_capability_bounded(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        active_block = script.index("reason=active_build_cache")
        min_free_prune = script.index(
            'docker builder prune --force --min-free-space "$BUILD_MIN_FREE_BYTES"'
        )
        incompatibility = script.index(
            "buildkit v0.17.0+ is required for max-used-space and "
            "min-free-space filters"
        )
        fallback_prune = script.index(
            "docker builder prune --force --filter until=168h"
        )
        post_cleanup = script.index("production_disk_preflight=post_cleanup")

        self.assertLess(active_block, min_free_prune)
        self.assertLess(min_free_prune, incompatibility)
        self.assertLess(incompatibility, fallback_prune)
        self.assertLess(min_free_prune, post_cleanup)
        self.assertLess(fallback_prune, post_cleanup)
        allowed_prune_shapes = (
            re.compile(
                r'^if min_free_space_output="\$\(docker builder prune --force '
                r'--min-free-space "\$BUILD_MIN_FREE_BYTES" 2>&1\)"; then$'
            ),
            re.compile(
                r"^if docker builder prune --force --filter until=168h "
                r"> /dev/null; then$"
            ),
        )
        prune_lines = [
            line.strip()
            for line in script.splitlines()
            if "docker builder prune" in line
        ]
        matched_shapes = []
        for line in prune_lines:
            matches = [
                index
                for index, pattern in enumerate(allowed_prune_shapes)
                if pattern.fullmatch(line)
            ]
            self.assertEqual(
                len(matches), 1, f"unexpected Docker builder prune shape: {line}"
            )
            matched_shapes.append(matches[0])
        self.assertCountEqual(matched_shapes, range(len(allowed_prune_shapes)))
        self.assertIn("docker system df --format '{{json .}}'", script)
        for forbidden_probe in (
            r"\bdocker\s+buildx(?:\s|$)",
            r"\bdocker\s+(?:--version|version|info)(?:\s|$)",
            r"\bdocker\s+builder(?:\s+prune)?\s+--help(?:\s|$)",
        ):
            self.assertNotRegex(script, forbidden_probe)
        for forbidden in (
            "docker builder prune --all",
            "docker system prune",
            "docker image prune",
            "docker container prune",
            "docker volume prune",
            "docker image rm",
            "docker rmi",
        ):
            self.assertNotIn(forbidden, script)

    def test_reconciler_has_bounded_storage_and_state_transitions(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        for state in (
            "observed",
            "building",
            "artifact_validated",
            "deferred",
            "superseded_after_observe",
            "superseded_after_deploy",
            "superseded_after_verify",
            "verified_observed",
            "consistent_observed_unattested",
            "verified",
            "failed",
        ):
            self.assertIn(f'"{state}"', script)
        self.assertIn("MIN_FREE_KIB", script)
        self.assertIn("prune_artifacts", script)
        self.assertIn("prune_releases", script)
        self.assertIn("current release marker is unavailable", script)
        self.assertIn("retaining release after Git status failure", script)
        self.assertIn('realpath -e -- "$RELEASE_ROOT"', script)
        self.assertIn(
            '"+refs/heads/main:refs/remotes/origin/main" || return 1', script
        )
        self.assertIn(
            "rev-parse refs/remotes/origin/main || return 1", script
        )
        self.assertIn("observed release is group- or world-writable", script)
        self.assertIn('rm -f -- "$source_archive"', script)
        self.assertIn('worktree remove "$release_dir"', script)
        self.assertNotIn("worktree remove --force", script)
        self.assertIn("web_artifacts[@]:20", script)
        self.assertIn("repair_observed_deployment_state", script)
        self.assertIn('"migration_completed_at": None', script)
        self.assertIn("build provenance is unattested", script)
        self.assertIn('"schema_version": 6', script)
        self.assertIn('"attestation_verified": verification.get', script)
        self.assertIn('ln -sfn "receipts/$receipt_commit.json"', script)
        self.assertIn('chmod 0600 "$temporary_artifact"', script)
        self.assertIn('mv -T --no-clobber -- "$temporary_artifact" "$artifact"', script)
        self.assertIn('sync "$artifact" "$ARTIFACT_ROOT"', script)
        self.assertIn('DOCKER_CONFIG="$STATE_ROOT/docker-config"', script)
        self.assertIn("export DOCKER_CONFIG", script)
        self.assertIn('"$DEPLOY_RECEIPT_ROOT" "$DOCKER_CONFIG"', script)
        self.assertIn(
            'PRODUCTION_LOCK_FILE="$STATE_ROOT/production-deployment.lock"',
            script,
        )
        self.assertIn("production_reconcile=already_running", script)
        self.assertIn("readonly EX_TEMPFAIL=75", script)
        self.assertIn("readonly EXIT_SUPERSEDED_AFTER_MIGRATION=79", script)
        self.assertIn("readonly EXIT_SUPERSEDED_AFTER_DEPLOY=80", script)
        self.assertIn('case "$deploy_rc" in', script)
        self.assertIn("new_deploy_invocation_id", script)
        self.assertIn('WELTGEWEBE_DEPLOY_INVOCATION_ID="$deploy_invocation_id"', script)
        self.assertIn("does not match current invocation", script)
        self.assertIn("read_deploy_tempfail_diagnostic", script)
        receipt_io = self.read("scripts/ops/weltgewebe_secure_receipt_io.py")
        self.assertIn("from weltgewebe_secure_receipt_io import", script)
        self.assertIn("read_secure_json", script)
        self.assertIn("write_secure_json", script)
        for receipt_guard in (
            "O_NOFOLLOW",
            "os.fstat(file_fd)",
            "metadata.st_nlink != 1",
            "os.read(file_fd",
            "DEFAULT_MAX_BYTES = 1024 * 1024",
        ):
            self.assertIn(receipt_guard, receipt_io)
        self.assertIn("production lock contention during inherited handoff", script)
        self.assertIn("child temporary failure", script)
        self.assertIn("unexpected superseded reason", script)
        self.assertIn(
            'WELTGEWEBE_PRODUCTION_LOCK_OWNER_ENTRYPOINT="reconciler"',
            script,
        )
        self.assertNotIn("$STATE_ROOT/reconcile.lock", script)

    def test_reconciler_build_cannot_write_release_or_source(self) -> None:
        script = self.read("scripts/ops/reconcile-production-main-vps.sh")
        self.assertIn(
            "docker.io/library/node@sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623",
            script,
        )
        for expected in (
            "docker run --rm",
            "--cap-drop ALL",
            "--security-opt no-new-privileges",
            "--read-only",
            "--pids-limit 512",
            "--memory 2g",
            "--cpus 2",
            "--tmpfs /workspace:rw,exec,nosuid,nodev,size=3g,mode=1777",
            "dst=/source.tar,readonly",
            'GIT_COMMIT_SHA="$target_commit"',
            'actual_node="$(node --version)" && echo "production_node_version=$actual_node" && test "$actual_node" = v24.22.3 && /usr/bin/tar',
        ):
            self.assertIn(expected, script)
        for forbidden in (
            "/var/run/docker.sock",
            "SSH_AUTH_SOCK",
            "--privileged",
            "dst=/opt/weltgewebe",
            "dst=/opt/weltgewebe-releases",
        ):
            self.assertNotIn(forbidden, script)

    def test_production_reconciler_is_in_critical_impl_registry(self) -> None:
        registry = self.read("audit/impl-registry.yaml")
        start = registry.index("  - id: impl.workflow.production-main-reconcile\n")
        next_entry = registry.find("\n  - id:", start + 1)
        entry = registry[start : next_entry if next_entry != -1 else len(registry)]
        for expected in (
            "path: scripts/ops/reconcile-production-main-vps.sh",
            "criticality: high",
            "evidence_level: ci",
            "docs/deploy/merge-to-live.md",
            "docs/deploy/schauwerk-editor-frontdoor.md",
            "scripts/ci/tests/test_production_reconciler_contract.py",
            "scripts/ci/tests/test_deploy_exact_commit_integration.py",
            ".github/workflows/production-live-contract.yml",
        ):
            self.assertIn(expected, entry)

    def test_schauwerk_release_guards_are_in_critical_impl_registry(self) -> None:
        registry = self.read("audit/impl-registry.yaml")
        expectations = {
            "impl.guard.schauwerk-release-convergence": (
                "path: scripts/preflight/schauwerk_release_convergence.py",
                "docs/deploy/schauwerk-editor-frontdoor.md",
                "scripts/ci/tests/test_schauwerk_release_convergence.py",
                ".github/workflows/production-live-contract.yml",
            ),
            "impl.guard.schauwerk-editor-promotion": (
                "path: scripts/preflight/schauwerk_editor_promotion.py",
                "docs/deploy/schauwerk-editor-frontdoor.md",
                "scripts/ci/tests/test_schauwerk_editor_promotion.py",
                "scripts/ci/tests/test_schauwerk_editor_release_preflight.py",
            ),
        }
        for implementation_id, expected_fields in expectations.items():
            start = registry.index(f"  - id: {implementation_id}\n")
            next_entry = registry.find("\n  - id:", start + 1)
            entry = registry[start : next_entry if next_entry != -1 else len(registry)]
            self.assertIn("criticality: high", entry)
            self.assertIn("evidence_level: ci", entry)
            for expected in expected_fields:
                self.assertIn(expected, entry)

    def test_production_hold_verifier_is_registered_as_critical_guard(self) -> None:
        registry = self.read("audit/impl-registry.yaml")
        self.assertIn("id: impl.guard.production-hold-release", registry)
        self.assertIn("path: scripts/ops/verify_production_hold_release.py", registry)
        self.assertIn("docs/deploy/production-hold-first-start.md", registry)
        self.assertIn("scripts/ci/tests/test_verify_production_hold_release.py", registry)
        self.assertIn(".github/workflows/production-live-contract.yml", registry)

    def test_secure_receipt_helper_is_in_critical_impl_registry(self) -> None:
        registry = self.read("audit/impl-registry.yaml")
        self.assertIn("id: impl.guard.secure-receipt-io", registry)
        self.assertIn("path: scripts/ops/weltgewebe_secure_receipt_io.py", registry)
        self.assertIn("scripts/ci/tests/test_secure_receipt_io.py", registry)
        self.assertIn(".github/workflows/production-live-contract.yml", registry)

    def test_public_verifier_writes_receipts_through_safe_descriptors(self) -> None:
        script = self.read("scripts/ops/verify_public_release_commit.py")
        receipt_io = self.read("scripts/ops/weltgewebe_secure_receipt_io.py")
        self.assertIn(
            "from weltgewebe_secure_receipt_io import write_secure_json", script
        )
        self.assertIn("write_secure_json(", script)
        for guard in (
            "os.O_EXCL",
            "O_NOFOLLOW",
            "os.fchmod(file_fd, mode)",
            "os.fstat(file_fd)",
            "metadata.st_nlink != 1",
            "os.replace(",
        ):
            self.assertIn(guard, receipt_io)
        self.assertNotIn('temporary.open("w"', script)

    def test_systemd_timer_uses_completion_relative_cadence(self) -> None:
        service = self.read(
            "infra/systemd/system/weltgewebe-production-reconcile.service"
        )
        timer = self.read("infra/systemd/system/weltgewebe-production-reconcile.timer")
        self.assertIn(
            "EnvironmentFile=-/etc/weltgewebe/production-reconciler.env", service
        )
        self.assertIn("TimeoutStartSec=7200", service)
        self.assertIn("NoNewPrivileges=true", service)
        self.assertIn("OnUnitInactiveSec=2min", timer)
        self.assertIn("OnActiveSec=2min", timer)
        self.assertNotIn("OnBootSec=", timer)
        self.assertNotIn("OnUnitActiveSec", timer)
        self.assertNotIn("Persistent=true", timer)
        self.assertIn(
            "ExecStart=/usr/local/libexec/weltgewebe-reconcile-production-main",
            service,
        )
        self.assertIn("Unit=weltgewebe-production-reconcile.service", timer)

    def test_activator_timer_mode_selection_is_fail_closed(self) -> None:
        script_text = self.read(
            "scripts/ops/activate-production-reconciler-from-release.sh"
        )
        start = script_text.index("select_reconciler_start_mode() {")
        end = script_text.index("\n}\n", start) + 2
        selector = script_text[start:end]
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "systemctl"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'case "$*" in\n'
                '  *UnitFileState*) echo "$TEST_FILE_STATE" ;;\n'
                '  *ActiveState*) echo "$TEST_ACTIVE_STATE" ;;\n'
                "  *) exit 92 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            binary.chmod(0o755)
            probe_script = (
                "set -euo pipefail\n"
                'fail() { echo "$*" >&2; exit 1; }\n'
                + selector
                + "\nselect_reconciler_start_mode\n"
            )
            for file_state, active_state, expected in (
                ("disabled", "inactive", "initial"),
                ("enabled", "active", "deferred"),
                ("disabled", "active", None),
                ("enabled", "inactive", None),
                ("masked", "inactive", None),
                ("not-found", "inactive", None),
            ):
                with self.subTest(file_state=file_state, active_state=active_state):
                    env = os.environ.copy()
                    env["PATH"] = tmp + os.pathsep + env["PATH"]
                    env["TEST_FILE_STATE"] = file_state
                    env["TEST_ACTIVE_STATE"] = active_state
                    actual = subprocess.run(
                        ["bash", "-c", probe_script],
                        check=False, env=env, text=True, capture_output=True,
                    )
                    if expected is None:
                        self.assertNotEqual(actual.returncode, 0)
                        self.assertIn("unsupported production timer state", actual.stderr)
                    else:
                        self.assertEqual(actual.returncode, 0, actual.stderr)
                        self.assertEqual(actual.stdout.strip(), expected)

    def test_reentrant_activation_requires_exact_handoff(self) -> None:
        activator = self.read("scripts/ops/activate-production-reconciler-from-release.sh")
        hold = activator.index('python3 -I "$authorization_checker" --commit "$COMMIT"')
        start = activator.index('reconciler_service_state="$(systemctl show --property=ActiveState --value weltgewebe-production-reconcile.service)"')
        end = activator.index("\nfi\n", start) + 3
        self.assertLess(hold, start)
        self.assertLess(end, activator.index('install_mode="$(select_reconciler_start_mode)"'))
        script = (
            'set -euo pipefail\nfail() { echo "$*" >&2; exit 1; }\n'
            'COMMIT="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'
            'release_dir_real="/isolated"\n'
            + activator[start:end] + "\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "systemctl"
            fake.write_text(
                '#!/usr/bin/env bash\n'
                'case "$*" in\n'
                '  "show --property=ActiveState --value weltgewebe-production-reconcile.service") echo activating ;;\n'
                '  *UnitFileState*) echo disabled ;;\n'
                '  *ActiveState*) echo inactive ;;\n'
                '  *) exit 91 ;;\n'
                'esac\n'
            )
            fake.chmod(0o755)
            valid = {
                "WELTGEWEBE_PRODUCTION_LOCK_OWNER_ENTRYPOINT": "reconciler",
                "WELTGEWEBE_PRODUCTION_LOCK_DOMAIN": "weltgewebe-production-deployment-v1",
                "WELTGEWEBE_DEPLOY_INVOCATION_ID": "b" * 64,
            }
            for omitted in (None, *valid):
                with self.subTest(omitted=omitted):
                    env = {**os.environ, **valid, "PATH": tmp + os.pathsep + os.environ["PATH"]}
                    if omitted:
                        del env[omitted]
                    result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True)
                    if omitted is None:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn("activation=already_running", result.stdout)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("requires exact inherited deployment handoff", result.stderr)

    def test_production_git_object_store_rejects_alternates_and_symlinks(self) -> None:
        for file in (
            "scripts/ops/install-production-reconciler.sh",
            "scripts/ops/reconcile-production-main-vps.sh",
            "scripts/ops/deploy-exact-commit-vps.sh",
        ):
            with self.subTest(file=file):
                source = self.read(file)
                self.assertIn('objects/info/alternates', source)
                self.assertIn('Git alternate object stores are not trusted', source)
                self.assertIn('find "$git_common_dir/objects" -xdev -type l', source)
                self.assertLess(
                    source.index('Git alternate object stores are not trusted'),
                    source.index('ls-remote'),
                )
        checker = self.read("scripts/ops/verify_production_hold_release.py")
        self.assertIn("Git alternate object stores are forbidden", checker)
        self.assertIn("os.walk(", checker)

    def test_root_git_checkout_path_and_metadata_are_trusted_before_git(self) -> None:
        for script_name, variable in (
            ("scripts/ops/install-production-reconciler.sh", "$REPO_DIR"),
            ("scripts/ops/reconcile-production-main-vps.sh", "$SOURCE_CHECKOUT"),
            ("scripts/ops/deploy-exact-commit-vps.sh", "$SOURCE_CHECKOUT"),
        ):
            with self.subTest(script=script_name):
                source = self.read(script_name)
                definition = source.index("require_root_trusted_git_directory_chain() {")
                checkout_guard = source.index(
                    f'require_root_trusted_git_directory_chain "{variable}" "source checkout"'
                )
                marker_guard = source.index(f'git_marker="{variable}/.git"')
                first_common_git = source.index(
                    f'git -C "{variable}" rev-parse --git-common-dir'
                )
                common_guard = source.index(
                    'require_root_trusted_git_directory_chain "$git_common_dir" "Git common directory"'
                )
                self.assertLess(definition, checkout_guard)
                self.assertLess(checkout_guard, marker_guard)
                self.assertLess(marker_guard, first_common_git)
                self.assertLess(first_common_git, common_guard)
                self.assertIn("Git metadata is group/world writable", source)
                self.assertIn('find "$git_marker" -xdev -type l -print -quit', source)
                self.assertLess(
                    source.index('find "$git_marker" -xdev -type l -print -quit'),
                    first_common_git,
                )
                self.assertIn('find "$git_common_dir" -xdev -type l -print -quit', source)
                self.assertLess(
                    source.index('Git common metadata contains a symlink'),
                    source.index('ls-remote'),
                )


                # Invoke the real, shipped predicate without filesystem writes.
                # /etc has a root-owned path chain; /tmp is root-owned sticky,
                # but must never itself be an effective writable checkout.
                end = source.index("\n}", definition) + 2
                function = source[definition:end]
                # Rootless reviewer sandboxes can map host UID 0 to overflow
                # UID 65534. Expect rejection there rather than inventing a
                # trusted root directory, while keeping the static guards.
                trusted_etc = all(
                    os.stat(candidate).st_uid == 0
                    and not (os.stat(candidate).st_mode & 0o022)
                    for candidate in ("/", "/etc")
                ) and not Path("/etc").is_symlink()
                for directory, allowed in (("/etc", trusted_etc), ("/tmp", False)):
                    command = (
                        "set -euo pipefail\n"
                        'fail() { echo "REJECT:$*" >&2; exit 1; }\n'
                        + function + "\n"
                        + f'require_root_trusted_git_directory_chain "{directory}" "source checkout"\n'
                    )
                    result = subprocess.run(
                        ["bash", "-c", command], check=False,
                        text=True, capture_output=True,
                    )
                    self.assertEqual(
                        result.returncode == 0, allowed,
                        f"{script_name}:{directory}: {result.stderr}",
                    )

    def test_root_git_metadata_config_symlink_is_rejected_before_git(self) -> None:
        for script_name in (
            "scripts/ops/install-production-reconciler.sh",
            "scripts/ops/reconcile-production-main-vps.sh",
            "scripts/ops/deploy-exact-commit-vps.sh",
        ):
            with self.subTest(script=script_name):
                source = self.read(script_name)
                start = source.index('if [[ -d "$git_marker" ]]; then')
                end = source.index("\nfi", start) + 3
                guard = source[start:end]
                with tempfile.TemporaryDirectory() as temp:
                    marker = Path(temp) / ".git"
                    marker.mkdir()
                    config = marker / "config"
                    outside = Path(temp) / "untrusted-config"
                    outside.write_text("[core]\n", encoding="utf-8")
                    script = (
                        "set -euo pipefail\n"
                        'fail() { echo "REJECT:$*" >&2; exit 1; }\n'
                        + "git_marker=" + shlex.quote(str(marker)) + "\n"
                        + guard + "\n"
                    )
                    config.write_text("[core]\n", encoding="utf-8")
                    ok = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True)
                    self.assertEqual(ok.returncode, 0, ok.stderr)
                    config.unlink()
                    config.symlink_to(outside)
                    denied = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True)
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn("Git metadata contains a symlink", denied.stderr)

    def test_unapproved_newer_main_is_pending_before_any_deploy_side_effect(self) -> None:
        reconciler = self.read("scripts/ops/reconcile-production-main-vps.sh")
        checker = self.read("scripts/ops/verify_production_hold_release.py")
        unit = self.read("infra/systemd/system/weltgewebe-production-reconcile.service")
        self.assertIn("readonly EXIT_APPROVAL_PENDING=76", reconciler)
        self.assertIn("SuccessExitStatus=76", unit)
        self.assertIn('mode.add_argument("--approved-commit", action="store_true")', checker)
        self.assertIn('print(authorization["commit"])', checker)
        self.assertIn("production_reconcile=awaiting_approval", reconciler)
        self.assertIn("no_deploy_effects=true", reconciler)
        self.assertIn("reason=routine_not_enabled", reconciler)
        self.assertIn("reason=routine_admission_rejected", reconciler)
        self.assertLess(
            reconciler.index('python3 -I "$AUTHORIZER" --preflight'),
            reconciler.index('python3 -I "$AUTHORIZER" --approved-commit'),
        )
        self.assertLess(
            reconciler.index('exit "$EXIT_APPROVAL_PENDING"'),
            reconciler.index('install -d -o root -g root -m 0711 "$STATE_ROOT"'),
        )
        self.assertLess(
            reconciler.index('exit "$EXIT_APPROVAL_PENDING"'),
            reconciler.index('target_commit="$(fetch_main)"'),
        )

    def test_oci_grant_is_bound_before_all_root_side_effects(self) -> None:
        installer = self.read("scripts/ops/install-production-reconciler.sh")
        activator = self.read("scripts/ops/activate-production-reconciler-from-release.sh")
        reconciler = self.read("scripts/ops/reconcile-production-main-vps.sh")
        deploy = self.read("scripts/ops/deploy-exact-commit-vps.sh")

        checked_installer = 'python3 -I "$authorization_checker" --commit "$COMMIT" \\\n  --source-repository "$REPO_DIR"'
        checked_activator = 'python3 -I "$authorization_checker" --commit "$COMMIT" \\\n  --source-repository "$release_dir_real"'
        checked_reconciler = 'python3 -I "$AUTHORIZER" --commit "$preflight_main" \\\n  --source-repository "$SOURCE_CHECKOUT"'
        checked_deploy = 'python3 -I "$AUTHORIZER" --commit "$COMMIT" \\\n  --source-repository "$SOURCE_CHECKOUT"'
        self.assertIn(checked_installer, installer)
        self.assertLess(
            installer.index(checked_installer), installer.index("systemctl disable --now"),
        )
        self.assertLess(
            installer.index(checked_installer), installer.index('if ((PREFLIGHT_ONLY == 1)); then'),
        )
        self.assertIn(checked_activator, activator)
        self.assertLess(
            activator.index(checked_activator),
            activator.index('python3 -I "$web_push_bootstrap"'),
        )
        self.assertIn(checked_reconciler, reconciler)
        self.assertLess(
            reconciler.index(checked_reconciler),
            reconciler.index('install -d -o root -g root -m 0711 "$STATE_ROOT"'),
        )
        self.assertIn("--no-write-fetch-head", reconciler)
        self.assertLess(
            reconciler.index('python3 -I "$AUTHORIZER" --commit "$preflight_main"'),
            reconciler.index("--no-write-fetch-head"),
        )
        self.assertLess(
            reconciler.index("--no-write-fetch-head"), reconciler.index(checked_reconciler),
        )
        self.assertIn(checked_deploy, deploy)
        # No externally configured Git transport may run as root until
        # repository and Git common-dir provenance have been checked.
        first_network_git = deploy.index('preflight_main="$(git -C "$SOURCE_CHECKOUT" ls-remote')
        owner_check = deploy.index('[[ "$(stat --format=%u "$SOURCE_CHECKOUT")" == "0" ]]')
        common_dir_guard = deploy.index('unsafe_git_path="$(find "$git_common_dir"')
        self.assertLess(owner_check, first_network_git)
        self.assertLess(common_dir_guard, first_network_git)
        self.assertLess(
            deploy.index(checked_deploy),
            deploy.index('install -d -o root -g root -m 0711 "$STATE_ROOT"'),
        )

    def test_first_activation_holds_all_mutations_until_root_release(self) -> None:
        installer = self.read("scripts/ops/install-production-reconciler.sh")
        activator = self.read(
            "scripts/ops/activate-production-reconciler-from-release.sh"
        )
        reconciler = self.read("scripts/ops/reconcile-production-main-vps.sh")
        timer = self.read("infra/systemd/system/weltgewebe-production-reconcile.timer")

        approval = 'python3 -I "$authorization_checker" --commit "$COMMIT"'
        self.assertIn(approval, installer)
        self.assertLess(
            installer.index(approval),
            installer.index('git -C "$REPO_DIR" ls-remote'),
        )
        self.assertLess(
            installer.index(approval),
            installer.index("systemctl disable --now"),
        )
        self.assertLess(
            installer.index('if ((PREFLIGHT_ONLY == 1)); then'),
            installer.index("staging=" + '"$(mktemp'),
        )
        self.assertLess(
            installer.index("systemctl start weltgewebe-production-reconcile.service",
                            installer.index("systemctl daemon-reload")),
            installer.index(
                "systemctl enable --now weltgewebe-production-reconcile.timer",
                installer.index("systemctl start weltgewebe-production-reconcile.service",
                                installer.index("systemctl daemon-reload")),
            ),
        )
        self.assertLess(
            activator.index('--preflight-only'),
            activator.index('python3 -I "$web_push_bootstrap"'),
        )
        self.assertLess(
            activator.index("production timer state changed before VAPID provisioning"),
            activator.index('python3 -I "$web_push_bootstrap"'),
        )
        self.assertIn(
            "initial installation requires disabled and inactive production reconcile timer",
            installer,
        )
        self.assertLess(
            activator.index('python3 -I "$authorization_checker" --commit "$COMMIT"'),
            activator.index('--preflight-only'),
        )
        self.assertLess(
            reconciler.index('python3 -I "$AUTHORIZER" --preflight'),
            reconciler.index('install -d -o root -g root -m 0711 "$STATE_ROOT"'),
        )
        self.assertLess(
            reconciler.index('python3 -I "$AUTHORIZER" --commit "$target_commit"'),
            reconciler.index('write_state "observed"'),
        )
        self.assertIn('--image-digest "${expected_schauwerk_image_ref##*@}"', reconciler)
        direct_deploy = self.read("scripts/ops/deploy-exact-commit-vps.sh")
        self.assertLess(
            direct_deploy.index('python3 -I "$AUTHORIZER" --commit "$COMMIT"'),
            direct_deploy.index('install -d -o root -g root -m 0711 "$STATE_ROOT"'),
        )
        self.assertLess(
            direct_deploy.index('production HOLD withdrawn immediately before database migration'),
            direct_deploy.index("run_release_deploy migration"),
        )
        self.assertLess(
            direct_deploy.index('production HOLD withdrawn before full deployment'),
            direct_deploy.index("run_release_deploy full"),
        )
        self.assertIn("OnActiveSec=2min", timer)
        self.assertNotIn("OnBootSec=", timer)

    def test_installer_is_exact_commit_bound_and_parameterizes_build_user(self) -> None:
        script = self.read("scripts/ops/install-production-reconciler.sh")
        self.assertIn("--commit", script)
        self.assertIn('remote_main" == "$COMMIT', script)
        self.assertIn('git -C "$REPO_DIR" show "$COMMIT:$source_path"', script)
        self.assertIn("production-reconciler.env", script)
        self.assertIn("installed-contract.sha256", script)
        self.assertIn("/var/lib/weltgewebe-main-reconciler/docker-config", script)
        self.assertNotIn("Environment=WELTGEWEBE_BUILD_USER=alex", script)
        self.assertIn("systemctl start weltgewebe-production-reconcile.service", script)

    def test_installer_deferred_update_is_atomic_and_non_recursive(self) -> None:
        script = self.read("scripts/ops/install-production-reconciler.sh")
        self.assertIn("--defer-reconcile", script)
        self.assertIn(
            "deferred installation requires an existing enabled and active production reconcile timer",
            script,
        )
        self.assertIn("atomic_install()", script)
        self.assertIn("mv -fT --", script)
        self.assertIn("require_matching_sha256", script)
        for installed_path in (
            "/usr/local/libexec/weltgewebe-deploy-exact-commit",
            "/usr/local/libexec/weltgewebe-reconcile-production-main",
            "/usr/local/libexec/weltgewebe-validate-web-deploy-archive",
            "/usr/local/libexec/weltgewebe-verify-public-release",
            "/usr/local/libexec/weltgewebe_secure_receipt_io.py",
            "/etc/systemd/system/weltgewebe-production-reconcile.service",
            "/etc/systemd/system/weltgewebe-production-reconcile.timer",
        ):
            self.assertIn(installed_path, script)
        helper_install = script.index(
            'atomic_install "$staging/weltgewebe_secure_receipt_io.py"'
        )
        deploy_install = script.index(
            'atomic_install "$staging/weltgewebe-deploy-exact-commit"'
        )
        reconcile_install = script.index(
            'atomic_install "$staging/weltgewebe-reconcile-production-main"'
        )
        verifier_install = script.index(
            'atomic_install "$staging/weltgewebe-verify-public-release"'
        )
        self.assertLess(helper_install, deploy_install)
        self.assertLess(helper_install, reconcile_install)
        self.assertLess(helper_install, verifier_install)
        staged_verify = script.index("systemd-analyze verify")
        self.assertIn(
            '"$staging/weltgewebe-production-reconcile.service"',
            script[staged_verify:],
        )
        first_binary_install = script.index(
            'atomic_install "$staging/weltgewebe-deploy-exact-commit"'
        )
        first_unit_install = script.index(
            'atomic_install "$staging/weltgewebe-production-reconcile.service"'
        )
        self.assertLess(first_binary_install, staged_verify)
        self.assertLess(staged_verify, first_unit_install)
        deferred = script.index(
            "if ((DEFER_RECONCILE == 1)); then",
            script.index("systemctl daemon-reload"),
        )
        normal_start = script.index("else", deferred)
        deferred_branch = script[deferred:normal_start]
        self.assertIn("systemctl is-enabled --quiet", deferred_branch)
        self.assertIn("systemctl is-active --quiet", deferred_branch)
        self.assertNotIn("systemctl start", deferred_branch)
        self.assertIn("mode=$install_mode", script)

    def test_release_activation_is_exact_path_bound_and_precedes_docker(self) -> None:
        activator = self.read(
            "scripts/ops/activate-production-reconciler-from-release.sh"
        )
        up = self.read("scripts/weltgewebe-up")
        self.assertIn("production reconciler activation must run as root", activator)
        self.assertIn('"$release_dir_real" == "$release_root_real/$COMMIT"', activator)
        self.assertIn("require_root_safe_directory", activator)
        self.assertIn("require_root_safe_regular_file", activator)
        self.assertIn(
            'require_root_safe_directory "$release_root_real" "resolved release root"',
            activator,
        )
        self.assertIn(
            'require_root_safe_directory "$release_dir_real" "resolved release directory"',
            activator,
        )
        self.assertIn("rev-parse --verify 'HEAD^{commit}'", activator)
        self.assertIn("release directory is not a valid Git repository", activator)
        self.assertIn('release_head" == "$COMMIT', activator)
        self.assertIn("--defer-reconcile", activator)
        self.assertIn("--preflight-only", activator)
        self.assertIn(
            'if [[ "$DEPLOY_TARGET" == "vps" && "$PLAN_ONLY" == "0" ]]; then',
            up,
        )
        self.assertIn('release_root="${release_root%/}"', up)
        self.assertIn('release_dir="${REPO_DIR%/}"', up)
        self.assertIn('release_commit="$(basename -- "$release_dir")"', up)
        self.assertIn('activation_owner_uid="$(id -u)"', up)
        self.assertIn('stat --format=%u -- "$reconciler_activator"', up)
        self.assertIn("((8#$activation_mode & 022))", up)
        activation = up.index(">> Production reconciler contract activation:")
        bake = up.index("# --- Bake Configuration ---")
        docker_config = up.index('docker compose "${BASE_ARGS[@]}" config', bake)
        self.assertLess(activation, bake)
        self.assertLess(bake, docker_config)

    def test_vps_caddy_binding_is_public_and_fail_closed(self) -> None:
        up = self.read("scripts/weltgewebe-up")
        self.assertIn("resolve_vps_public_bind.py", up)
        repo_resolution = up.index('REPO_DIR="$FOUND_REPO"')
        resolver = up.index('PUBLIC_BIND_RESOLVER="$REPO_DIR/scripts/ops/resolve_vps_public_bind.py"')
        self.assertLess(repo_resolution, resolver)
        self.assertIn('$PUBLIC_BIND_RESOLVER --family ipv4', up)
        self.assertIn('$PUBLIC_BIND_RESOLVER --family ipv6', up)
        self.assertIn('export CADDY_BIND="$VPS_PUBLIC_CADDY_IPV4"', up)
        self.assertIn('export CADDY_IPV6_BIND="${VPS_PUBLIC_CADDY_IPV6:-127.0.0.1}"', up)
        conflict = up.index('if echo "$ERR_CONTENT" | grep -Eq')
        vps_guard = up.index('if [[ "$DEPLOY_TARGET" == "vps" ]]; then', conflict)
        fallback = up.index('CMD_RETRY=("${CMD_BASE[@]}" "--scale" "caddy=0")', conflict)
        self.assertLess(vps_guard, fallback)
        self.assertIn(
            "refusing to continue without public Caddy",
            up[vps_guard:fallback],
        )

    def test_full_vps_deploy_refreshes_caddy_bind_mounts_after_web_replacement(self) -> None:
        up = self.read("scripts/weltgewebe-up")
        full = up.index('if [[ "$DEPLOY_SCOPE" == "full" ]]; then')
        compose = up.index('CMD_BASE=("docker" "compose"', full)
        refresh_guard = up.index('if [[ "$DEPLOY_TARGET" == "vps" ]]; then', compose)
        refresh = up.index('CADDY_REFRESH_CMD=(', refresh_guard)
        self.assertLess(compose, refresh_guard)
        self.assertLess(refresh_guard, refresh)
        refresh_slice = up[refresh : up.index('  else\n    CMD=("${CMD_BASE[@]}"', refresh)]
        self.assertIn('"--no-deps" "--force-recreate" "--no-build"', refresh_slice)
        self.assertIn('CADDY_REFRESH_CMD+=("caddy")', refresh_slice)
        self.assertIn('CADDY_REFRESH_CMD+=("--pull" "never")', refresh_slice)
        self.assertIn('if [[ "$EXACT_VPS_APPLICATION_UPDATE" == "1" ]]', refresh_slice)
        self.assertIn("Refreshing VPS Caddy bind mounts", refresh_slice)
        self.assertIn("VPS Caddy bind-mount refresh failed.", refresh_slice)
        self.assertNotIn('"db"', refresh_slice)
        self.assertNotIn('"nats"', refresh_slice)

    def test_weltgewebe_up_normalizes_release_trailing_slashes(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="weltgewebe-release-activation-"
        ) as tmp:
            root = Path(tmp)
            commit = "a" * 40
            release_root = root / "releases"
            release_dir = release_root / commit
            (release_dir / "infra" / "compose").mkdir(parents=True)
            (release_dir / "scripts" / "ops").mkdir(parents=True)
            shutil.copy2(
                ROOT / "scripts" / "ops" / "resolve_vps_public_bind.py",
                release_dir / "scripts" / "ops" / "resolve_vps_public_bind.py",
            )
            for activation_dir in (
                release_root,
                release_dir,
                release_dir / "scripts",
                release_dir / "scripts" / "ops",
            ):
                activation_dir.chmod(0o755)
            (release_dir / "infra" / "compose" / "compose.prod.yml").write_text(
                "services: {}\n", encoding="utf-8"
            )
            runtime_env = root / "runtime.env"
            runtime_env.write_text("TEST_ONLY=1\n", encoding="utf-8")
            activation_log = root / "activation.log"
            activator = (
                release_dir
                / "scripts"
                / "ops"
                / "activate-production-reconciler-from-release.sh"
            )
            activator.write_text(
                "#!/usr/bin/env bash\n"
                "set -eu\n"
                f"printf '%s\\n' \"$*\" > {activation_log!s}\n",
                encoding="utf-8",
            )
            activator.chmod(0o755)

            # The release wrapper now queries systemd before running a
            # trusted activator; this isolated fixture cannot use host systemd.
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            fake_systemctl = fake_bin / "systemctl"
            fake_systemctl.write_text(
                '#!/usr/bin/env bash\n'
                'case "$*" in\n'
                '  "show --property=UnitFileState --value weltgewebe-production-reconcile.timer") echo disabled ;;\n'
                '  "show --property=ActiveState --value weltgewebe-production-reconcile.timer") echo inactive ;;\n'
                '  "show --property=ActiveState --value weltgewebe-production-reconcile.service") echo inactive ;;\n'
                '  *) exit 94 ;;\n'
                'esac\n',
                encoding="utf-8",
            )
            fake_systemctl.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
            env.update(
                {
                    "DEPLOY_TARGET": "vps",
                    "CADDY_BIND": "203.0.113.10",
                    "CADDY_IPV6_BIND": "[2001:db8::10]",
                    "ENV_FILE": str(runtime_env),
                    "REPO_DIR": f"{release_dir}/",
                    "WELTGEWEBE_DEPLOY_LOCK_FILE": str(root / "deploy.lock"),
                    "WELTGEWEBE_RELEASE_ROOT": f"{release_root}/",
                    "WELTGEWEBE_STATE_DIR": str(root / "state"),
                }
            )
            completed = subprocess.run(
                [str(ROOT / "scripts" / "weltgewebe-up"), "--no-pull"],
                cwd=ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertTrue(activation_log.is_file())
            activation_args = activation_log.read_text(encoding="utf-8").strip()
            self.assertIn(f"--release-dir {release_dir}", activation_args)
            self.assertIn(f"--commit {commit}", activation_args)

            activation_log.unlink()
            activator.chmod(0o775)
            unsafe = subprocess.run(
                [str(ROOT / "scripts" / "weltgewebe-up"), "--no-pull"],
                cwd=ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(unsafe.returncode, 0)
            self.assertFalse(activation_log.exists())
            self.assertIn(
                "production reconciler activator has unsafe ownership or mode",
                unsafe.stderr,
            )

    def test_release_activator_rejects_unsafe_and_non_git_releases(self) -> None:
        if os.geteuid() == 0:
            # Lokal ist die Testpraemisse unter Root nicht herstellbar. Im
            # Required GitHub-CI darf daraus aber kein stiller gruener Skip
            # werden: dort ist die Nicht-Root-Ausfuehrung Teil der Testumgebung.
            if RUNNING_IN_GITHUB_ACTIONS:
                self.fail(
                    "GitHub Actions must run the release-root ownership proof "
                    "as a non-root test process"
                )
            self.skipTest("release-root ownership check requires a non-root test process")

        sudo_probe = subprocess.run(
            ["sudo", "-n", "true"],
            check=False,
            capture_output=True,
            text=True,
        )
        if sudo_probe.returncode != 0:
            if RUNNING_IN_GITHUB_ACTIONS:
                self.fail(
                    "GitHub Actions requires passwordless sudo for root-safety tests"
                )
            self.skipTest("passwordless sudo is unavailable for root-safety tests")

        base = Path(tempfile.mkdtemp(prefix="weltgewebe-activator-root-"))
        commit = "b" * 40
        script = (
            ROOT / "scripts" / "ops" / "activate-production-reconciler-from-release.sh"
        )
        build_user = os.environ.get("USER", "runner")
        try:
            unsafe_root = base / "unsafe-releases"
            unsafe_dir = unsafe_root / commit
            (unsafe_dir / "scripts" / "ops").mkdir(parents=True)
            unsafe = subprocess.run(
                [
                    "sudo",
                    "-n",
                    "env",
                    f"WELTGEWEBE_RELEASE_ROOT={unsafe_root}",
                    str(script),
                    "--release-dir",
                    str(unsafe_dir),
                    "--commit",
                    commit,
                    "--build-user",
                    build_user,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(unsafe.returncode, 0)
            self.assertIn("release root is not root-owned", unsafe.stderr)

            safe_root = base / "safe-releases"
            safe_dir = safe_root / commit
            installer = (
                safe_dir / "scripts" / "ops" / "install-production-reconciler.sh"
            )
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "install",
                    "-d",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    "-m",
                    "0755",
                    str(installer.parent),
                ],
                check=True,
            )
            true_bin = shutil.which("true")
            self.assertIsNotNone(true_bin)
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "install",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    "-m",
                    "0755",
                    true_bin,
                    str(installer),
                ],
                check=True,
            )
            invalid_git = subprocess.run(
                [
                    "sudo",
                    "-n",
                    "env",
                    f"WELTGEWEBE_RELEASE_ROOT={safe_root}",
                    str(script),
                    "--release-dir",
                    str(safe_dir),
                    "--commit",
                    commit,
                    "--build-user",
                    build_user,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(invalid_git.returncode, 0)
            self.assertIn(
                "release directory is not a valid Git repository", invalid_git.stderr
            )

            release_root_link = base / "release-root-link"
            release_root_link.symlink_to(safe_root, target_is_directory=True)
            symlinked = subprocess.run(
                [
                    "sudo",
                    "-n",
                    "env",
                    f"WELTGEWEBE_RELEASE_ROOT={release_root_link}",
                    str(script),
                    "--release-dir",
                    str(safe_dir),
                    "--commit",
                    commit,
                    "--build-user",
                    build_user,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(symlinked.returncode, 0)
            self.assertIn("release root is missing or unsafe", symlinked.stderr)
        finally:
            subprocess.run(
                ["sudo", "-n", "rm", "-rf", "--", str(base)],
                check=False,
                capture_output=True,
                text=True,
            )

    def test_staged_unit_verification_allows_missing_initial_env_file(self) -> None:
        installer = self.read("scripts/ops/install-production-reconciler.sh")
        service = self.read(
            "infra/systemd/system/weltgewebe-production-reconcile.service"
        )
        self.assertIn(
            "EnvironmentFile=-/etc/weltgewebe/production-reconciler.env", service
        )
        staged_verify = installer.index("systemd-analyze verify")
        env_install = installer.index(
            'atomic_install "$staging/production-reconciler.env"'
        )
        self.assertLess(staged_verify, env_install)

    def test_release_activator_rejects_non_root_execution(self) -> None:
        if os.geteuid() == 0:
            if RUNNING_IN_GITHUB_ACTIONS:
                self.fail(
                    "GitHub Actions must run the non-root activator guard proof "
                    "as a non-root test process"
                )
            self.skipTest("non-root guard requires a non-root test process")
        completed = subprocess.run(
            [
                str(
                    ROOT
                    / "scripts"
                    / "ops"
                    / "activate-production-reconciler-from-release.sh"
                ),
                "--release-dir",
                "/tmp/not-a-production-release",
                "--commit",
                "0" * 40,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("must run as root", completed.stderr)

    def test_github_contract_serializes_main_observers(self) -> None:
        workflow = self.read(".github/workflows/production-live-contract.yml")
        self.assertIn("production-live-main", workflow)
        self.assertIn(
            "github.event_name == 'pull_request' || github.event_name == 'push'",
            workflow,
        )
        self.assertIn("ref: main", workflow)
        self.assertIn('cron: "*/5 * * * *"', workflow)
        self.assertIn("wait_seconds=1200", workflow)
        self.assertNotIn("production-live-contract-${{ github.event_name }}", workflow)
        self.assertIn("+refs/heads/main:refs/remotes/origin/main", workflow)
        self.assertIn('BASE_SHA="$(git rev-parse refs/remotes/origin/main)"', workflow)
        self.assertIn('git diff --binary "$BASE_SHA...$HEAD_SHA"', workflow)
        self.assertIn("review-diff-manifest.txt", workflow)
        self.assertIn("review-diff-pr-", workflow)
        self.assertIn(
            '"scripts/ops/activate-production-reconciler-from-release.sh"', workflow
        )
        self.assertIn('"scripts/weltgewebe-up"', workflow)
        self.assertIn(
            "bash -n scripts/ops/activate-production-reconciler-from-release.sh",
            workflow,
        )
        self.assertIn("bash -n scripts/weltgewebe-up", workflow)
        convergence = workflow.index(
            "- name: Resolve latest accepted Schauwerk Schaubild release"
        )
        live_readback = workflow.index(
            "- name: Verify public frontend and API identity", convergence
        )
        convergence_upload = workflow.index(
            "- name: Upload Schaubild release convergence receipt", live_readback
        )
        classify = workflow.index(
            "- name: Classify production live state", convergence_upload
        )
        self.assertLess(convergence, live_readback)
        self.assertLess(live_readback, convergence_upload)
        self.assertLess(convergence_upload, classify)
        # The classifier is the single judge of app state and Schaubild
        # convergence; no second all-or-nothing gate may fail the app job.
        self.assertNotIn("Enforce Schaubild release convergence", workflow)
        self.assertNotIn('payload.get("state") != "current"', workflow)
        self.assertIn("--schaubild-receipt schaubild-release-convergence.json", workflow[classify:])
        self.assertIn("--schaubild-pending-grace-seconds 21600", workflow[classify:])
        self.assertIn("--main-ci-grace-seconds 3600", workflow[classify:])
        self.assertIn("GITHUB_TOKEN: " + chr(36) + "{{ github.token }}", workflow[classify:])
        self.assertIn("actions: read", workflow[workflow.index("  verify-live-commit:"):classify])
        convergence_slice = workflow[convergence:live_readback]
        self.assertIn("continue-on-error: true", convergence_slice)
        self.assertIn('"state": "invalid"', convergence_slice)
        self.assertIn(
            "https://api.github.com/repos/heimgewebe/schauwerk/actions/workflows",
            convergence_slice,
        )
        self.assertIn("GITHUB_TOKEN: " + chr(36) + "{{ github.token }}", convergence_slice)
        self.assertIn("Authorization: Bearer $GITHUB_TOKEN", convergence_slice)
        self.assertIn("--header 'Accept: application/vnd.github+json'", convergence_slice)


if __name__ == "__main__":
    unittest.main()
