#!/usr/bin/env python3
"""Classify a production live receipt against the current main lineage.

`verify_public_release_commit.py` answers one question: is the expected commit
live? A "no" can mean very different things, and only some of them need a
human. This classifier separates them:

* ``current``     the expected commit is live and consistent and still main's head.
* ``superseded``  main's head, a newer commit that contains the expected one, is live
                  and passes every receipt check against that newer commit.
                  This run is not a production proof; the newer commit's own
                  run is. It never resolves an open alert.
* ``pending``     production still serves an older main commit during bounded
                  CI wait or the deploy grace after exact Main CI success.
* ``stale``       CI failed, exceeded its wait budget, or deploy is overdue.
                  A separate oldest-debt bound prevents later merges from
                  postponing the alarm forever.
* ``divergent``   frontend and API disagree, or the live commit is not on the
                  main lineage at all.
* ``invalid``     the expected (or a newer main) commit is live, but the
                  receipt fails for another reason (cache headers, build
                  headers, artifact declaration).
* ``outage``      an endpoint could not be read or did not answer 200.
* ``monitor_failure`` the receipt or required exact CI evidence is unavailable.

The Schaubild release convergence is a mandatory part of the same contract.
When ``--schaubild-receipt`` is given and that receipt is missing or not
``current``, an otherwise non-alerting state becomes ``invalid``; no run can
resolve an alert while Schaubild has not converged. The one exception is a
fully proven ``promotion_pending`` whose promotion has been owed for less than
``--schaubild-pending-grace-seconds``: the app state stays as classified and
the result carries ``schaubild: "pending"``. Unknown, unproven, invalid or
overdue lag still alerts.

Only ``current``, ``superseded`` and ``pending`` exit 0.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Deployment time starts only once exact Main CI has succeeded.
DEFAULT_PENDING_GRACE_SECONDS = 1200
# CI has a 30-minute main job plus a dependent 15-minute Web E2E job.
# Allow setup/queue time but keep a bounded oldest-debt clock.
DEFAULT_MAIN_CI_GRACE_SECONDS = 3600
NON_ALERTING_STATES = frozenset({"current", "superseded", "pending"})
SCHAUBILD_SCHEMA = "weltgewebe-schauwerk-release-convergence.v1"
# Promotion of a published Schaubild release is a reviewed consumer PR, not an
# automatic rollout; hours of lag are routine, a day of it is not.
DEFAULT_SCHAUBILD_PENDING_GRACE_SECONDS = 21600


@dataclass(frozen=True)
class Classification:
    schema_version: int
    state: str
    alert: bool
    expected_commit: str
    main_commit: str
    live_commit: str | None
    reason: str
    frontend_commit: str | None = None
    api_commit: str | None = None
    # "only" when Schaubild is the sole alert cause, "also" when it fails next
    # to another alert, so recovery of either cause changes the fingerprint.
    # "pending" is an excused, still-young promotion lag: never an alert and
    # not part of the fingerprint.
    schaubild: str | None = None
    schaubild_note: str | None = None
    # The failed contract checks behind an ``invalid`` state, so a change of
    # cause on the same commit (one check repaired, another broken) is visible.
    causes: tuple[str, ...] = ()
    rollout_stage: str | None = None
    ci_target_commit: str | None = None
    ci_run_id: int | None = None

    def fingerprint(self) -> str:
        """Stable identity of an alert, used to deduplicate notifications."""
        if self.live_commit is None and (self.frontend_commit or self.api_commit):
            # A split or partly unreadable deployment has no single live
            # commit; keep both sides so A/B -> B/C or a moving outage is a change.
            identity = f"{self.state}:{self.frontend_commit or 'none'}/{self.api_commit or 'none'}"
        else:
            identity = f"{self.state}:{self.live_commit or 'none'}"
        if self.causes:
            digest = hashlib.sha256("\n".join(sorted(self.causes)).encode()).hexdigest()
            identity = f"{identity}#{digest[:12]}"
        if self.schaubild in ("only", "also"):
            return f"{identity}+schaubild-{self.schaubild}"
        return identity


def _is_commit(value: Any) -> bool:
    return isinstance(value, str) and bool(COMMIT_RE.fullmatch(value))


def git_is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool | None:
    """True/False from `git merge-base --is-ancestor`; None if git cannot tell."""
    completed = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    return None


def git_commit_time(repo: Path, commit: str) -> int | None:
    completed = subprocess.run(
        ["git", "-C", str(repo), "show", "-s", "--format=%ct", commit],
        check=False,
        capture_output=True,
        text=True,
    )
    raw = completed.stdout.strip()
    if completed.returncode != 0 or not raw.isdigit():
        return None
    return int(raw)


def git_rollout_start(repo: Path, live: str, target: str) -> int | None:
    """Committer time of the first main commit after ``live`` on the way to ``target``.

    The rollout has been owed since that commit landed. Measuring from
    ``target`` instead would let every further merge restart the grace period
    while production stays stuck on ``live``.
    """
    completed = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--first-parent", "--reverse", f"{live}..{target}"],
        check=False,
        capture_output=True,
        text=True,
    )
    lines = completed.stdout.split()
    if completed.returncode != 0 or not lines:
        return None
    return git_commit_time(repo, lines[0])


@dataclass(frozen=True)
class MainCIObservation:
    commit: str
    state: str
    run_id: int | None = None
    ready_at: int | None = None
    detail: str = ""


def _hold_release_module():
    # Share the exact run selector with routine admission. The tests load
    # scripts directly, so make the sibling import independent of cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import verify_production_hold_release as hold
    finally:
        sys.path.pop(0)
    return hold


def _timestamp(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(parsed.timestamp()) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def main_ci_observation(payload: object, commit: str) -> MainCIObservation:
    hold = _hold_release_module()
    try:
        run = hold.select_latest_main_ci_run(payload, commit)
    except hold.HoldReleaseError as exc:
        return MainCIObservation(commit, "unavailable", detail=str(exc))
    run_id = run.get("id")
    status, conclusion = run.get("status"), run.get("conclusion")
    if (type(run_id) is not int or run_id <= 0
            or run["run_number"] <= 0 or run["run_attempt"] <= 0):
        return MainCIObservation(commit, "unavailable", detail="invalid exact CI run identity")
    if status in ("queued", "in_progress", "waiting", "requested", "pending") and conclusion is None:
        return MainCIObservation(commit, "waiting", run_id, detail=status)
    if status == "completed" and isinstance(conclusion, str) and conclusion:
        if conclusion != "success":
            return MainCIObservation(commit, "failed", run_id, detail=conclusion)
        created, updated = _timestamp(run.get("created_at")), _timestamp(run.get("updated_at"))
        if created is not None and updated is not None and created <= updated:
            return MainCIObservation(commit, "ready", run_id, updated)
    return MainCIObservation(commit, "unavailable", run_id, detail="invalid exact CI status or timestamps")


def observe_main_ci(commit: str) -> MainCIObservation:
    hold = _hold_release_module()
    try:
        payload = hold.fetch_main_ci_runs(commit, token=os.environ.get("GITHUB_TOKEN"))
    except hold.HoldReleaseError as exc:
        return MainCIObservation(commit, "unavailable", detail=str(exc))
    return main_ci_observation(payload, commit)


def revalidate_against(receipt: dict[str, Any], commit: str) -> list[str]:
    """Re-run the receipt checks as if ``commit`` had been the expected one.

    A newer live commit fails the original receipt for its commit fields
    alone. Every other invariant (cache headers, build headers, artifact
    declaration) must still hold before the run may count as ``superseded``.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import verify_public_release_commit as verify
    finally:
        sys.path.pop(0)

    def endpoint(raw: Any) -> Any:
        tree = raw.get("artifact_tree")
        checked_tree = None
        if isinstance(tree, dict):
            # The receipt contains the parser's derived "error" alongside the
            # declaration. Reparse the declaration instead of trusting that
            # an inconsistent stored error:null means the tree is valid.
            if "error" not in tree:
                raise ValueError("artifact_tree has no parser result")
            checked_tree = verify._parse_artifact_tree(
                {"artifact_tree": {key: value for key, value in tree.items() if key != "error"}}
            )
            if checked_tree.error != tree["error"]:
                raise ValueError("artifact_tree parser result contradicts declaration")
        return verify.EndpointResult(
            url=str(raw.get("url") or ""),
            status=raw.get("status"),
            commit=raw.get("commit"),
            version=raw.get("version"),
            headers={str(k).lower(): str(v) for k, v in (raw.get("headers") or {}).items()},
            error=raw.get("error"),
            artifact_tree=checked_tree,
        )

    try:
        result = verify.evaluate(commit, endpoint(receipt["frontend"]), endpoint(receipt["api"]))
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        return [f"receipt cannot be revalidated against {commit}: {exc}"]
    return list(result.reasons)


def classify(
    receipt: dict[str, Any] | None,
    *,
    expected_commit: str,
    main_commit: str,
    now: Callable[[], float],
    pending_grace_seconds: int,
    is_ancestor: Callable[[str, str], bool | None],
    rollout_start: Callable[[str, str], int | None],
    main_ci: Callable[[str], MainCIObservation],
    main_ci_grace_seconds: int = DEFAULT_MAIN_CI_GRACE_SECONDS,
) -> Classification:
    observed: dict[str, str | None] = {"frontend": None, "api": None}

    def result(
        state: str, live: str | None, reason: str, causes: tuple[str, ...] = ()
    ) -> Classification:
        return Classification(
            schema_version=1,
            state=state,
            alert=state not in NON_ALERTING_STATES,
            expected_commit=expected_commit,
            main_commit=main_commit,
            live_commit=live,
            reason=reason,
            frontend_commit=observed["frontend"],
            api_commit=observed["api"],
            causes=causes,
        )

    def failed(state: str, live: str | None, reason: str) -> Classification:
        # Without a single live commit, the reason is the failure identity:
        # HTTP 500 turning into a timeout on the same commits is a change.
        return result(state, live, reason, (reason,))

    if not isinstance(receipt, dict):
        return result("monitor_failure", None, "production live receipt is missing or unreadable")

    frontend = receipt.get("frontend") if isinstance(receipt.get("frontend"), dict) else {}
    api = receipt.get("api") if isinstance(receipt.get("api"), dict) else {}
    frontend_commit = frontend.get("commit")
    api_commit = api.get("commit")
    # Recorded before any return so outage and split fingerprints carry
    # whichever side is still readable.
    observed["frontend"] = frontend_commit if _is_commit(frontend_commit) else None
    observed["api"] = api_commit if _is_commit(api_commit) else None

    # Both sides are collected, so a changed API failure behind an unchanged
    # frontend failure is still a new diagnosis.
    readback_failures = [
        f"{name} readback failed: HTTP {endpoint.get('status')!r}, "
        f"error {endpoint.get('error')!r}"
        for name, endpoint in (("frontend", frontend), ("api", api))
        if endpoint.get("error") or endpoint.get("status") != 200
    ]
    if readback_failures:
        return result("outage", None, "; ".join(readback_failures), tuple(readback_failures))

    if not (_is_commit(frontend_commit) and _is_commit(api_commit)):
        return failed(
            "divergent",
            None,
            f"live commit is not a full SHA on both endpoints: frontend {frontend_commit!r}, "
            f"API {api_commit!r}",
        )
    if frontend_commit != api_commit:
        return failed(
            "divergent",
            None,
            f"frontend serves {frontend_commit}, API serves {api_commit}",
        )
    live = frontend_commit

    def lag(live: str, target: str) -> Classification:
        # The grace period excuses only commit lag, never another contract failure.
        failures = revalidate_against(receipt, live)
        if failures:
            return result("invalid", live, "; ".join(failures), tuple(failures))
        # The reconciler deploys the current main, not a superseded target.
        if target != main_commit:
            if is_ancestor(target, main_commit) is not True:
                return result("divergent", live, f"rollout target {target} is not on main {main_commit}")
            target = main_commit
        # Preserve the oldest missing commit as a separate hard debt bound,
        # even when newer commits cancel and restart the required CI.
        owed_since = rollout_start(live, target)
        if owed_since is None:
            return result(
                "stale", live, f"rollout start after {live} is unknown; treating lag as stale"
            )
        ci = main_ci(target)
        # Sample only after the provider response: CI may have completed
        # while the request was in flight. All age bounds share this sample.
        observed_at = int(now())
        age = observed_at - owed_since
        if age < 0:
            # A future timestamp (clock skew, imported commit) must not extend
            # the grace period indefinitely.
            return result(
                "stale", live, f"the first commit after {live} is dated {-age}s in the future"
            )

        def rollout(state: str, stage: str, reason: str, cause: str = "") -> Classification:
            return replace(
                result(state, live, reason, (cause,) if cause else ()),
                rollout_stage=stage,
                ci_target_commit=target,
                ci_run_id=ci.run_id if ci.commit == target else None,
            )

        if ci.commit != target or ci.state == "unavailable":
            return rollout("monitor_failure", "ci_unavailable",
                           f"exact main CI evidence unavailable for {target}: {ci.detail}",
                           "main-ci-evidence-unavailable")
        if ci.state == "failed":
            return rollout("stale", "ci_failed",
                           f"exact main CI for {target} failed: {ci.detail}",
                           f"main-ci-failed:{ci.detail}")
        if ci.state == "waiting":
            if age < main_ci_grace_seconds:
                return rollout("pending", "ci_waiting",
                               f"exact main CI for {target} is {ci.detail}; oldest rollout debt {age}s")
            return rollout("stale", "ci_wait_overdue",
                           f"main CI still waiting after {age}s without a rollout",
                           "main-ci-wait-overdue")
        if (ci.state != "ready" or type(ci.ready_at) is not int
                or not owed_since <= ci.ready_at <= observed_at):
            return rollout("monitor_failure", "ci_unavailable",
                           f"invalid exact main CI readiness timestamp for {target}",
                           "main-ci-readiness-invalid")
        ready_age = observed_at - ci.ready_at
        # A later successful run can start the deploy clock, but cannot
        # postpone an already excessive oldest-debt age without bound.
        if (ready_age < pending_grace_seconds
                and age < main_ci_grace_seconds + pending_grace_seconds):
            return rollout("pending", "deploy_pending",
                           f"exact main CI for {target} succeeded {ready_age}s ago; "
                           f"rollout grace {pending_grace_seconds}s")
        return rollout("stale", "deploy_overdue",
                       f"older main commit {live} is still live {ready_age}s after "
                       f"exact CI success; oldest rollout debt {age}s",
                       "deploy-overdue")

    if live == expected_commit:
        if receipt.get("pass") is True:
            # A boolean from a partially written or forged receipt is not
            # proof. Re-run every endpoint invariant before reporting recovery.
            proof_failures = []
            if receipt.get("schema_version") != 3:
                proof_failures.append("production verifier receipt schema_version is not 3")
            if receipt.get("expected_commit") != expected_commit:
                proof_failures.append("production verifier receipt expected_commit mismatch")
            if receipt.get("reasons") != []:
                proof_failures.append("production verifier receipt pass contradicts reasons")
            proof_failures.extend(revalidate_against(receipt, live))
            if proof_failures:
                return result("invalid", live, "; ".join(proof_failures), tuple(proof_failures))
            if main_commit == expected_commit:
                return result("current", live, "expected commit is live and consistent")
            # main moved after the run resolved its target: this receipt proves
            # an older commit and must not resolve an alarm for the newer one.
            if is_ancestor(live, main_commit):
                return lag(live, main_commit)
            return result("divergent", live, f"live commit {live} is not on main {main_commit}")
        reasons = receipt.get("reasons")
        causes = tuple(str(r) for r in reasons) if isinstance(reasons, list) and reasons else (
            "receipt did not pass",
        )
        return result("invalid", live, "; ".join(causes), causes)

    expected_is_older = is_ancestor(expected_commit, live)
    if expected_is_older:
        on_main = is_ancestor(live, main_commit)
        if on_main:
            if live != main_commit:
                # An intermediate commit is live while main has moved further.
                return lag(live, main_commit)
            failures = revalidate_against(receipt, live)
            if failures:
                return result("invalid", live, "; ".join(failures), tuple(failures))
            return result(
                "superseded",
                live,
                f"newer main commit {live} containing {expected_commit} is live",
            )
        return result("divergent", live, f"live commit {live} is not on main {main_commit}")

    live_is_older = is_ancestor(live, expected_commit)
    if live_is_older:
        return lag(live, expected_commit)

    if expected_is_older is None or live_is_older is None:
        return result("divergent", live, f"live commit {live} is unknown to the main history")
    return result("divergent", live, f"live commit {live} diverges from {expected_commit}")


def schaubild_failure(path: Path) -> str | None:
    """Reason the Schaubild convergence receipt fails, or None if it is current."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"Schaubild release convergence receipt is unreadable: {exc}"
    if not isinstance(payload, dict):
        return "Schaubild release convergence receipt is not an object"
    if payload.get("state") != "current" or payload.get("action_required") is not False:
        # The release pair and the error are part of the failure, so a new
        # desired release or a new diagnosis is reported, not deduplicated away.
        details = "".join(
            f", {key} {payload[key]!r}"
            for key in ("locked_source_commit", "desired_source_commit", "error")
            if key in payload
        )
        return (
            f"Schaubild release convergence is not current: state {payload.get('state')!r}, "
            f"action_required {payload.get('action_required')!r}{details}"
        )
    # A bare {"state": "current"} is no proof: the whole producer shape
    # (schauwerk_release_convergence.evaluate_convergence) must be present.
    problem = _schaubild_proof_problem(payload)
    if problem:
        return f"Schaubild release convergence receipt reports current without proof: {problem}"
    return None


def _schaubild_proof_problem(payload: dict[str, Any]) -> str | None:
    if payload.get("schema_version") != SCHAUBILD_SCHEMA:
        return f"schema {payload.get('schema_version')!r}, expected {SCHAUBILD_SCHEMA!r}"
    locked = payload.get("locked_source_commit")
    desired = payload.get("desired_source_commit")
    if not (_is_commit(locked) and _is_commit(desired)) or locked != desired:
        return f"no agreeing release pair: locked {locked!r}, desired {desired!r}"
    digest = payload.get("locked_image_digest")
    if not isinstance(digest, str) or not IMAGE_DIGEST_RE.fullmatch(digest):
        return f"locked_image_digest {digest!r} is not a sha256 image digest"
    run_id = payload.get("desired_workflow_run_id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        return f"desired_workflow_run_id {run_id!r} is not a positive integer"
    published = payload.get("desired_published_at")
    try:
        parsed = datetime.fromisoformat(str(published).replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if not isinstance(published, str) or parsed is None or parsed.tzinfo is None:
        return f"desired_published_at {published!r} is not a timestamp with timezone"
    return None


def schaubild_pending_note(path: Path, *, now: float, grace_seconds: int) -> str | None:
    """Note for a proven promotion lag younger than the grace, else None.

    Everything but a well-formed ``promotion_pending`` with a valid
    ``pending_since`` inside the grace stays a failure.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("state") != "promotion_pending" or payload.get("action_required") is not True:
        return None
    locked, desired = payload.get("locked_source_commit"), payload.get("desired_source_commit")
    if not (_is_commit(locked) and _is_commit(desired)) or locked == desired:
        return None
    # Same proof fields as a current receipt, except that the pair differs.
    if _schaubild_proof_problem({**payload, "locked_source_commit": desired}):
        return None
    try:
        since = datetime.fromisoformat(str(payload.get("pending_since")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if since.tzinfo is None:
        return None
    # The first unpromoted publish cannot be newer than the latest one; a
    # receipt claiming a young lag behind an older release is contradictory.
    # desired_published_at is already validated by _schaubild_proof_problem.
    published = datetime.fromisoformat(str(payload["desired_published_at"]).replace("Z", "+00:00"))
    if since > published:
        return None
    age = int(now - since.timestamp())
    if age < 0 or age >= grace_seconds:
        return None
    return (
        f"Schaubild promotion to {desired} pending for {age}s "
        f"(grace {grace_seconds}s), locked {locked}"
    )


def with_schaubild(classification: Classification, failure: str | None) -> Classification:
    if failure is None:
        return classification
    if classification.alert:
        # Keep the more specific alert, but record Schaubild so it stays visible.
        return replace(
            classification,
            reason=f"{classification.reason}; {failure}",
            schaubild="also",
            causes=(*classification.causes, failure),
        )
    return replace(
        classification,
        state="invalid",
        alert=True,
        reason=failure,
        schaubild="only",
        causes=(failure,),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--main-commit", required=True)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument(
        "--pending-grace-seconds", type=int, default=DEFAULT_PENDING_GRACE_SECONDS
    )
    parser.add_argument("--main-ci-grace-seconds", type=int, default=DEFAULT_MAIN_CI_GRACE_SECONDS)
    parser.add_argument("--schaubild-receipt", type=Path)
    parser.add_argument(
        "--schaubild-pending-grace-seconds",
        type=int,
        default=DEFAULT_SCHAUBILD_PENDING_GRACE_SECONDS,
    )
    parser.add_argument("--output", type=Path, required=True)
    return parser


def load_receipt(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    for name in ("expected_commit", "main_commit"):
        if not COMMIT_RE.fullmatch(getattr(args, name)):
            print(f"ERROR: --{name.replace('_', '-')} must be a full SHA", file=sys.stderr)
            return 2
    if min(args.pending_grace_seconds, args.main_ci_grace_seconds,
           args.schaubild_pending_grace_seconds) < 0:
        print("ERROR: grace seconds must not be negative", file=sys.stderr)
        return 2

    classification = classify(
        load_receipt(args.receipt),
        expected_commit=args.expected_commit,
        main_commit=args.main_commit,
        now=time.time,
        pending_grace_seconds=args.pending_grace_seconds,
        is_ancestor=lambda a, d: git_is_ancestor(args.repo, a, d),
        rollout_start=lambda live, target: git_rollout_start(args.repo, live, target),
        main_ci=observe_main_ci,
        main_ci_grace_seconds=args.main_ci_grace_seconds,
    )
    if args.schaubild_receipt is not None:
        failure = schaubild_failure(args.schaubild_receipt)
        note = failure and schaubild_pending_note(
            args.schaubild_receipt, now=time.time(), grace_seconds=args.schaubild_pending_grace_seconds
        )
        if note:
            classification = replace(classification, schaubild="pending", schaubild_note=note)
        else:
            classification = with_schaubild(classification, failure)
    payload = asdict(classification)
    payload["fingerprint"] = classification.fingerprint()
    args.output.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    print(f"production_live_state={classification.state} reason={classification.reason}")
    if classification.schaubild_note:
        print(f"schaubild_convergence=pending {classification.schaubild_note}")
    return 1 if classification.alert else 0


if __name__ == "__main__":
    raise SystemExit(main())
