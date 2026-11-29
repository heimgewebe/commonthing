from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "security.yml"
DOCKERFILE = ROOT / "apps" / "api" / "Dockerfile"
PINNED_TRIVY_ACTION = re.compile(r"^aquasecurity/trivy-action@[0-9a-f]{40}$")
RENDER_STEP = "Render Trivy findings into job summary and log"


def load_workflow() -> tuple[dict, dict]:
    payload = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    triggers = payload.get("on", payload.get(True))
    assert isinstance(triggers, dict)
    return payload, triggers


def image_scan_steps() -> list[dict]:
    payload, _ = load_workflow()
    return payload["jobs"]["image-scan"]["steps"]


def runtime_base_image(dockerfile: Path = DOCKERFILE) -> str:
    """Last FROM image, parsed like the render step's awk: any case, flags skipped."""
    refs = re.findall(r"(?mi)^\s*FROM\s+(?:--\S+\s+)*(\S+)", dockerfile.read_text(encoding="utf-8"))
    return refs[-1]


BASE_LAYERS = ["sha256:base-layer-1", "sha256:base-layer-2"]
FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_DOCKER_LOG}"
case "$1" in
  pull) exit "${FAKE_DOCKER_PULL_RC:-0}" ;;
  image) printf '%s\\n' "${FAKE_BASE_LAYERS}" ;;
  *) exit 2 ;;
esac
"""


def vulnerability(
    vuln_id: str, pkg: str, severity: str, url: str | None = None, layer: str | None = None
) -> dict:
    finding = {
        "VulnerabilityID": vuln_id,
        "PkgName": pkg,
        "InstalledVersion": "1.0",
        "FixedVersion": "1.1",
        "Severity": severity,
        "PrimaryURL": url,
    }
    if layer is not None:
        finding["Layer"] = {"DiffID": layer}
    return finding


class SecurityWorkflowContractTest(unittest.TestCase):
    def test_trivy_scans_the_production_api_image_and_blocks_high_severity_findings(self) -> None:
        _, triggers = load_workflow()
        steps = image_scan_steps()

        build_step = next(step for step in steps if step.get("name") == "Build production API image")
        build_command = build_step["run"]
        self.assertIn("--file apps/api/Dockerfile", build_command)
        self.assertIn("GIT_COMMIT_SHA=${GITHUB_SHA}", build_command)
        self.assertIn("BUILD_TIMESTAMP=", build_command)
        self.assertIn("weltgewebe-api:trivy-scan", build_command)

        trivy_step = next(
            step for step in steps if str(step.get("uses", "")).startswith("aquasecurity/trivy-action@")
        )
        self.assertRegex(trivy_step["uses"], PINNED_TRIVY_ACTION)
        inputs = trivy_step["with"]
        self.assertEqual(inputs["scan-type"], "image")
        self.assertEqual(inputs["image-ref"], "weltgewebe-api:trivy-scan")
        self.assertEqual(inputs["scanners"], "vuln")
        self.assertEqual(inputs["vuln-type"], "os,library")
        self.assertEqual(inputs["severity"], "HIGH,CRITICAL")
        self.assertIs(inputs["ignore-unfixed"], True)
        self.assertEqual(str(inputs["exit-code"]), "1")
        self.assertEqual(inputs["format"], "json")
        self.assertEqual(inputs["output"], "trivy-image-report.json")

        trigger_paths = set(triggers["pull_request"]["paths"])
        self.assertLessEqual(
            {
                ".github/workflows/security.yml",
                "apps/api/Dockerfile",
                "apps/api/entrypoint.sh",
                "Cargo.lock",
            },
            trigger_paths,
        )

    def test_trivy_installer_bypasses_moving_upstream_setup_without_disabling_scan(self) -> None:
        steps = image_scan_steps()
        names = [step.get("name") for step in steps]
        install_name = "Install pinned Trivy binary from GitHub release"
        install = steps[names.index(install_name)]
        scan = next(step for step in steps if str(step.get("uses", "")).startswith("aquasecurity/trivy-action@"))
        self.assertLess(names.index(install_name), steps.index(scan))
        command = install["run"]
        self.assertIn("version=\"0.70.0\"", command)
        self.assertIn("releases/download/v${version}", command)
        self.assertIn("trivy_${version}_checksums.txt", command)
        self.assertIn("sha256sum --check --status", command)
        self.assertIn("echo \"${RUNNER_TEMP}/trivy-bin\" >> \"${GITHUB_PATH}\"", command)
        self.assertNotIn("get.trivy.dev", command)
        self.assertIs(scan["with"]["skip-setup-trivy"], True)
        self.assertEqual(scan["with"]["version"], "v0.70.0")
        self.assertEqual(str(scan["with"]["exit-code"]), "1")
        self.assertEqual(scan["with"]["severity"], "HIGH,CRITICAL")

    def test_weekly_security_jobs_compare_the_schedule_string_directly(self) -> None:
        payload, _ = load_workflow()
        raw = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("github.event.schedule.cron", raw)
        self.assertIn("github.event.schedule == '10 3 * * 0'", payload["jobs"]["deny"]["if"])
        self.assertIn("github.event.schedule == '25 3 * * 0'", payload["jobs"]["sbom"]["if"])
        self.assertIn("github.event.schedule == '25 3 * * 0'", payload["jobs"]["image-scan"]["if"])

    def test_findings_are_rendered_after_the_scan_even_when_it_fails(self) -> None:
        steps = image_scan_steps()
        names = [step.get("name") for step in steps]
        scan_index = next(
            index
            for index, step in enumerate(steps)
            if str(step.get("uses", "")).startswith("aquasecurity/trivy-action@")
        )
        render_index = names.index(RENDER_STEP)
        upload_index = names.index("Upload Trivy image report")
        self.assertLess(scan_index, render_index)
        self.assertLess(render_index, upload_index)

        render_step = steps[render_index]
        self.assertEqual(render_step.get("if"), "always()")
        self.assertEqual(render_step["env"]["TRIVY_REPORT"], steps[scan_index]["with"]["output"])


    def test_pnpm_audit_blocks_high_findings_in_shipped_dependencies(self) -> None:
        payload, triggers = load_workflow()
        job = payload["jobs"]["pnpm-audit"]
        self.assertIn("github.event_name == 'pull_request'", job["if"])
        self.assertIn("github.event.schedule == '45 2 * * *'", job["if"])
        script = next(step["run"] for step in job["steps"] if "pnpm audit" in str(step.get("run", "")))
        self.assertIn("set -euo pipefail", script)
        self.assertIn("pnpm audit --prod --audit-level=high", script)
        self.assertIn("cd apps/web && pnpm audit --audit-level=high", script)
        self.assertNotIn("cd apps/web && pnpm audit --prod", script)
        self.assertIn('exit "${status}"', script)
        self.assertLessEqual(
            {"pnpm-lock.yaml", "apps/web/pnpm-lock.yaml", "apps/web/package.json"},
            set(triggers["pull_request"]["paths"]),
        )


    def test_pnpm_web_bundled_dev_dependency_finding_fails_job(self) -> None:
        """SvelteKit is a devDependency but must still be audited in the built web app."""
        package = json.loads((ROOT / "apps/web/package.json").read_text(encoding="utf-8"))
        self.assertIn("@sveltejs/kit", package["devDependencies"])
        job = load_workflow()[0]["jobs"]["pnpm-audit"]
        script = next(step["run"] for step in job["steps"] if "pnpm audit" in str(step.get("run", "")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "apps/web").mkdir(parents=True)
            (root / "bin").mkdir()
            fake_pnpm = root / "bin/pnpm"
            fake_pnpm.write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$PWD" == */apps/web && "${FAKE_WEB_HIGH:-0}" == 1 && "$*" != *"--prod"* ]]; then\n'
                '  echo "HIGH advisory in bundled @sveltejs/kit" >&2\n'
                '  exit 1\n'
                'fi\n',
                encoding="utf-8",
            )
            fake_pnpm.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                "FAKE_WEB_HIGH": "1",
            }
            rejected = subprocess.run(
                ["bash", "-c", script], cwd=root, env=env,
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
            self.assertIn("high or critical advisory in web build dependencies", rejected.stdout)
            env["FAKE_WEB_HIGH"] = "0"
            accepted = subprocess.run(
                ["bash", "-c", script], cwd=root, env=env,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "render step needs bash and jq")
class TrivyReportRenderingTest(unittest.TestCase):
    """Runs the workflow's own render script against synthetic Trivy reports."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        render_step = next(step for step in image_scan_steps() if step.get("name") == RENDER_STEP)
        self.script = render_step["run"]
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake_docker = bin_dir / "docker"
        fake_docker.write_text(FAKE_DOCKER, encoding="utf-8")
        fake_docker.chmod(0o755)
        self.docker_log = self.tmp / "docker.log"
        self.docker_env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "FAKE_DOCKER_LOG": str(self.docker_log),
            "FAKE_BASE_LAYERS": json.dumps(BASE_LAYERS),
        }

    def render(
        self,
        report: dict | None,
        *,
        pull_fails: bool = False,
        inspect_output: str | None = None,
        cwd: Path = ROOT,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        report_path = self.tmp / "trivy-image-report.json"
        report_path.unlink(missing_ok=True)
        if report is not None:
            report_path.write_text(json.dumps(report), encoding="utf-8")
        summary_path = self.tmp / "summary.md"
        summary_path.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            **self.docker_env,
            "FAKE_DOCKER_PULL_RC": "1" if pull_fails else "0",
            **({"FAKE_BASE_LAYERS": inspect_output} if inspect_output is not None else {}),
            "TRIVY_REPORT": str(report_path),
            "GITHUB_STEP_SUMMARY": str(summary_path),
        }
        result = subprocess.run(
            ["bash", "-c", self.script],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return result, summary_path.read_text(encoding="utf-8")

    def assert_log_carries_summary(self, result: subprocess.CompletedProcess[str], summary: str) -> None:
        log_without_annotations = "".join(
            line for line in result.stdout.splitlines(keepends=True) if not line.startswith("::")
        )
        self.assertEqual(log_without_annotations, summary)

    @staticmethod
    def table_rows(summary: str) -> list[str]:
        return [line for line in summary.splitlines() if line.startswith("| ") and "---" not in line][1:]

    def test_findings_become_a_sorted_table_with_their_layer_provenance(self) -> None:
        report = {
            "Metadata": {"OS": {"Family": "debian", "Name": "12.15"}, "RepoDigests": []},
            "Results": [
                {
                    "Class": "os-pkgs",
                    "Type": "debian",
                    "Vulnerabilities": [
                        vulnerability("CVE-2026-2222", "zlib1g", "HIGH", layer=BASE_LAYERS[1]),
                        vulnerability(
                            "CVE-2026-1111",
                            "libssl3",
                            "CRITICAL",
                            "https://avd.example/cve-2026-1111",
                            layer="sha256:layer-after-last-from",
                        ),
                    ],
                },
                {
                    "Class": "lang-pkgs",
                    "Type": "rustbinary",
                    "Vulnerabilities": [vulnerability("GHSA-0000", "odd|crate", "HIGH", "https://gh.example/a")],
                },
            ],
        }
        result, summary = self.render(report)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"pull --quiet {runtime_base_image()}", self.docker_log.read_text(encoding="utf-8"))
        self.assertIn("## Trivy API image: 3 behebbare HIGH/CRITICAL-Treffer", summary)
        self.assertIn(f"`{runtime_base_image()}`, 2 Basisschichten ermittelt", summary)
        self.assertIn("Im Image erkannt: debian 12.15", summary)
        self.assertEqual(
            self.table_rows(summary),
            [
                "| Dockerfile-Schicht (debian) | libssl3 | 1.0 | 1.1 | CRITICAL | "
                "[CVE-2026-1111](https://avd.example/cve-2026-1111) |",
                "| Abhängigkeit (rustbinary) | odd\\|crate | 1.0 | 1.1 | HIGH | [GHSA-0000](https://gh.example/a) |",
                "| Basisimage (debian) | zlib1g | 1.0 | 1.1 | HIGH | "
                "[CVE-2026-2222](https://nvd.nist.gov/vuln/detail/CVE-2026-2222) |",
            ],
        )
        self.assertIn("::error title=Trivy API image::3 behebbare HIGH/CRITICAL-Treffer", result.stdout)
        self.assertNotIn("::error", summary)
        self.assert_log_carries_summary(result, summary)

    def test_os_packages_are_never_called_base_image_without_layer_proof(self) -> None:
        findings = [
            vulnerability("CVE-2026-3333", "libpcre2-8-0", "HIGH", layer=BASE_LAYERS[0]),
            vulnerability("CVE-2026-4444", "wget", "HIGH"),
        ]
        report = {"Metadata": {}, "Results": [{"Class": "os-pkgs", "Type": "debian", "Vulnerabilities": findings}]}

        _, unreachable_base = self.render(report, pull_fails=True)
        self.assertNotIn("| Basisimage", unreachable_base)
        self.assertEqual(unreachable_base.count("| OS-Paket, Schicht unbekannt (debian) |"), 2)
        self.assertIn("Basisschichten nicht ermittelt", unreachable_base)

        # A failed inspect may still print something; it must not break jq or
        # pass as layer proof.
        for garbage in ("", "[", '"sha256:base-layer-1"', "[]", "[1]"):
            with self.subTest(inspect_output=garbage):
                result, garbled = self.render(report, inspect_output=garbage)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("| Basisimage", garbled)
                self.assertEqual(garbled.count("| OS-Paket, Schicht unbekannt (debian) |"), 2)

        _, known_base = self.render(report)
        rows = self.table_rows(known_base)
        self.assertTrue(rows[0].startswith("| Basisimage (debian) | libpcre2-8-0 |"), rows)
        self.assertTrue(rows[1].startswith("| OS-Paket, Schicht unbekannt (debian) | wget |"), rows)

    def test_an_empty_primary_url_falls_back_to_nvd(self) -> None:
        report = {
            "Metadata": {},
            "Results": [
                {"Class": "lang-pkgs", "Type": "cargo", "Vulnerabilities": [vulnerability("CVE-2026-5555", "c", "HIGH", "")]}
            ],
        }
        _, summary = self.render(report)

        self.assertIn("[CVE-2026-5555](https://nvd.nist.gov/vuln/detail/CVE-2026-5555)", summary)
        self.assertNotIn("]()", summary)

    def test_the_runtime_base_is_the_last_from_in_any_case_and_with_flags(self) -> None:
        dockerfile = self.tmp / "apps" / "api" / "Dockerfile"
        dockerfile.parent.mkdir(parents=True)
        dockerfile.write_text(
            "FROM rust:1 AS build\nRUN true\nfrom\t--platform=linux/amd64 debian:runtime@sha256:abc AS runtime\n",
            encoding="utf-8",
        )
        self.assertEqual(runtime_base_image(dockerfile), "debian:runtime@sha256:abc")

        result, summary = self.render({"Metadata": {}, "Results": []}, cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pull --quiet debian:runtime@sha256:abc", self.docker_log.read_text(encoding="utf-8"))
        self.assertIn("`debian:runtime@sha256:abc`, 2 Basisschichten ermittelt", summary)

    def test_a_missing_dockerfile_still_renders_the_report(self) -> None:
        report = {
            "Metadata": {},
            "Results": [
                {"Class": "os-pkgs", "Type": "debian", "Vulnerabilities": [vulnerability("CVE-2026-6666", "x", "HIGH")]}
            ],
        }
        result, summary = self.render(report, cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("`?`, Basisschichten nicht ermittelt", summary)
        self.assertIn("| OS-Paket, Schicht unbekannt (debian) | x |", summary)
        self.assert_log_carries_summary(result, summary)

        result, summary = self.render(None, cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Trivy API image: kein Report", summary)
        self.assert_log_carries_summary(result, summary)
        self.assertFalse(self.docker_log.exists(), "no base to pull without a Dockerfile")

    def test_results_without_vulnerabilities_render_as_clean(self) -> None:
        report = {
            "Metadata": {"OS": {"Family": "debian", "Name": "12.15"}},
            "Results": [{"Class": "os-pkgs", "Type": "debian"}, {"Class": "lang-pkgs", "Type": "cargo"}],
        }
        result, summary = self.render(report)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Trivy API image: 0 behebbare HIGH/CRITICAL-Treffer", summary)
        self.assertIn("Keine Treffer oberhalb der Schwelle.", summary)
        self.assertNotIn("::error", result.stdout)
        self.assert_log_carries_summary(result, summary)

    def test_a_missing_report_is_named_without_failing_the_step(self) -> None:
        result, summary = self.render(None)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Trivy API image: kein Report", summary)
        self.assert_log_carries_summary(result, summary)

    def test_more_than_a_hundred_findings_are_truncated_with_a_pointer(self) -> None:
        findings = [
            vulnerability(f"CVE-2026-{index:04d}", f"pkg{index:03d}", "HIGH", layer=BASE_LAYERS[0])
            for index in range(101)
        ]
        report = {"Metadata": {}, "Results": [{"Class": "os-pkgs", "Type": "debian", "Vulnerabilities": findings}]}
        result, summary = self.render(report)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Trivy API image: 101 behebbare HIGH/CRITICAL-Treffer", summary)
        self.assertEqual(summary.count("| Basisimage (debian) |"), 100)
        self.assertIn("Artefakt `trivy-api-image-report`", summary)


if __name__ == "__main__":
    unittest.main()


FAKE_SCANNER = """#!/usr/bin/env bash
# Stands in for cargo: `cargo tree` prints per-crate fake graphs. Scanner calls emit
# reports on the same streams as the real tools and fail unless overridden.
if [ "$1" = "tree" ]; then
  if [[ "$*" == *libsqlite3-sys* ]]; then
    printf '%s' "${FAKE_SQLITE_TREE:-}"
  else
    printf '%s' "${FAKE_TREE:-}"
  fi
  exit 0
fi
if [ "$1" = "audit" ]; then
  printf '{"settings":{"ignore":%s},"vulnerabilities":{"found":true,"count":1}}\\n' \
    "${FAKE_AUDIT_IGNORES:-[\"RUSTSEC-2023-0071\"]}"
  exit "${FAKE_SCAN_EXIT:-1}"
fi
if [ "$1" = "deny" ]; then
  printf '{"type":"diagnostic"}\\n' >&2
fi
exit "${FAKE_SCAN_EXIT:-1}"
"""


def job_step(job: str, name: str) -> dict:
    payload, _ = load_workflow()
    return next(step for step in payload["jobs"][job]["steps"] if step.get("name") == name)


def run_with_fake_cargo(
    script: str, workdir: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    bin_dir = workdir / "bin"
    bin_dir.mkdir(exist_ok=True)
    cargo = bin_dir / "cargo"
    cargo.write_text(FAKE_SCANNER, encoding="utf-8")
    cargo.chmod(0o755)
    run_env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **(env or {})}
    # `bash -e` without pipefail is GitHub's default shell, the weakest case.
    return subprocess.run(
        ["bash", "-e", "-c", script], cwd=workdir, env=run_env, capture_output=True, text=True, check=False
    )


class RustScannerSignalTest(unittest.TestCase):
    """A failing Rust scanner must fail its job while the report survives."""

    def test_scanner_steps_fail_on_findings_and_keep_the_report(self) -> None:
        cases = [
            ("audit", "Run cargo audit (JSON report)", "cargo-audit-report.json"),
            ("deny", "Run cargo deny (JSON report)", "cargo-deny-report.json"),
        ]
        for job, name, report in cases:
            with self.subTest(job=job), tempfile.TemporaryDirectory() as tmp:
                step = job_step(job, name)
                self.assertEqual(step.get("shell"), "bash")
                result = run_with_fake_cargo(step["run"], Path(tmp))
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue((Path(tmp) / report).read_text(encoding="utf-8").strip())

    def test_the_former_tee_pipeline_would_have_passed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_with_fake_cargo("cargo audit --json | tee cargo-audit-report.json", Path(tmp))
            self.assertEqual(result.returncode, 0)

    def test_audit_and_deny_run_on_every_filtered_pull_request(self) -> None:
        payload, triggers = load_workflow()
        self.assertIn(".cargo/audit.toml", triggers["pull_request"]["paths"])
        for job in ("audit", "deny"):
            condition = payload["jobs"][job]["if"]
            self.assertIn("github.event_name == 'pull_request' ||", condition)
            self.assertNotIn("labels", condition)

    def test_dalek_guard_runs_before_both_scanners(self) -> None:
        payload, triggers = load_workflow()
        for path in ("apps/api/build.rs", "scripts/ci/check_dalek_backend.py", "scripts/ci/tests/test_dalek_backend.py"):
            self.assertIn(path, triggers["pull_request"]["paths"])
        for job, scanner in (("audit", "Run cargo audit (JSON report)"), ("deny", "Run cargo deny (JSON report)")):
            steps = payload["jobs"][job]["steps"]
            names = [step.get("name") for step in steps]
            guard_index = names.index("Verify Dalek backend mitigation")
            self.assertLess(guard_index, names.index(scanner))
            self.assertEqual(steps[guard_index]["run"], "python3 scripts/ci/check_dalek_backend.py")
            self.assertNotIn("continue-on-error", steps[guard_index])
        api = (ROOT / ".github/workflows/api.yml").read_text(encoding="utf-8")
        self.assertIn("run: python3 scripts/ci/check_dalek_backend.py\n      - name: cargo audit", api)
        justfile = (ROOT / "Justfile").read_text(encoding="utf-8")
        self.assertEqual(justfile.count("\tcargo deny check"), 2)
        self.assertEqual(justfile.count("\tpython3 scripts/ci/check_dalek_backend.py\n\tpython3 -m unittest scripts.ci.tests.test_dalek_backend -v\n\tcargo deny check"), 2)

    def test_audit_rejects_an_unproved_configured_exception(self) -> None:
        step = job_step("audit", "Run cargo audit (JSON report)")
        with tempfile.TemporaryDirectory() as tmp:
            result = run_with_fake_cargo(
                step["run"],
                Path(tmp),
                {
                    "FAKE_SCAN_EXIT": "0",
                    "FAKE_AUDIT_IGNORES": '["RUSTSEC-2023-0071","RUSTSEC-2099-9999"]',
                },
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected cargo audit exceptions", result.stdout)


class CargoAuditExceptionTest(unittest.TestCase):
    STEP = "Verify cargo audit exceptions still hold"

    def run_guard(
        self, audit_toml: str, tree: str = "", sqlite_tree: str = ""
    ) -> subprocess.CompletedProcess:
        script = job_step("audit", self.STEP)["run"]
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            (workdir / ".cargo").mkdir()
            (workdir / ".cargo" / "audit.toml").write_text(audit_toml, encoding="utf-8")
            return run_with_fake_cargo(script, workdir, {"FAKE_TREE": tree, "FAKE_SQLITE_TREE": sqlite_tree})

    def test_repository_exceptions_are_explicit_and_dated(self) -> None:
        text = (ROOT / ".cargo" / "audit.toml").read_text(encoding="utf-8")
        self.assertEqual(
            tomllib.loads(text)["advisories"]["ignore"],
            ["RUSTSEC-2023-0071", "RUSTSEC-2026-0459", "RUSTSEC-2026-0620"],
        )
        self.assertRegex(text, r"(?m)^# review-after: \d{4}-\d{2}-\d{2}$")

    def test_guard_passes_while_rsa_is_not_compiled(self) -> None:
        result = self.run_guard("# review-after: 2999-01-01\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_guard_fails_once_rsa_enters_the_build_graph(self) -> None:
        result = self.run_guard("# review-after: 2999-01-01\n", tree="rsa v0.9.10\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no longer holds", result.stdout)

    def test_guard_fails_once_sqlite_enters_the_build_graph(self) -> None:
        result = self.run_guard(
            "# review-after: 2999-01-01\n",
            sqlite_tree="libsqlite3-sys v0.30.1\n",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RUSTSEC-2026-0459", result.stdout)

    def test_guard_fails_after_the_review_date_or_without_one(self) -> None:
        self.assertNotEqual(self.run_guard("# review-after: 2000-01-01\n").returncode, 0)
        self.assertNotEqual(self.run_guard("[advisories]\n").returncode, 0)
