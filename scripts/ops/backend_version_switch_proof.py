"""Shared isolated backend compatibility proof, used by CI and production.

The production caller binds this module to the last verified release's exact
Git blob and invokes it only against disposable data and exact local images.
This file is part of the production authority boundary, not ordinary tests.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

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
