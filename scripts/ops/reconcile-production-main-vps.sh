#!/usr/bin/env bash
set -Eeuo pipefail
umask 022

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
run_ops_python() {
  WELTGEWEBE_OPS_SCRIPT_DIR="$SCRIPT_DIR" python3 -I - "$@"
}

SOURCE_CHECKOUT="${WELTGEWEBE_SOURCE_CHECKOUT:-/opt/weltgewebe}"
RELEASE_ROOT="${WELTGEWEBE_RELEASE_ROOT:-/opt/weltgewebe-releases}"
RUNTIME_ENV="${WELTGEWEBE_RUNTIME_ENV:-/etc/weltgewebe/weltgewebe.env}"
STATE_ROOT="${WELTGEWEBE_DEPLOY_STATE_ROOT:-/var/lib/weltgewebe-main-reconciler}"
DOCKER_CONFIG="$STATE_ROOT/docker-config"
export DOCKER_CONFIG
BUILD_USER="${WELTGEWEBE_BUILD_USER:-alex}"
FRONTEND_URL="${WELTGEWEBE_FRONTEND_VERSION_URL:-https://commonthing.net/_app/version.json}"
BASEMAP_IDENTITY_URL="${WELTGEWEBE_FRONTEND_BASEMAP_IDENTITY_URL:-https://commonthing.net/_app/basemap-build.json}"
BASEMAP_LIGHT_STYLE_URL="${WELTGEWEBE_FRONTEND_BASEMAP_LIGHT_STYLE_URL:-https://commonthing.net/local-basemap/style-germany.json}"
BASEMAP_DARK_STYLE_URL="${WELTGEWEBE_FRONTEND_BASEMAP_DARK_STYLE_URL:-https://commonthing.net/local-basemap/style-germany-dark.json}"
BASEMAP_PMTILES_URL="${WELTGEWEBE_FRONTEND_BASEMAP_PMTILES_URL:-https://commonthing.net/local-basemap/basemap-germany.pmtiles}"
SCHAUWERK_MANIFEST_URL="${WELTGEWEBE_SCHAUWERK_MANIFEST_URL:-https://commonthing.net/schaubild/manifest.json}"
API_URL="${WELTGEWEBE_API_VERSION_URL:-https://commonthing.net/api/version}"
# Node 24.22.3-bookworm: GNU tar and Corepack are required by the archive build.
NODE_BUILD_IMAGE="${WELTGEWEBE_NODE_BUILD_IMAGE:-docker.io/library/node@sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623}"
DEPLOY_HELPER="${WELTGEWEBE_DEPLOY_HELPER:-/usr/local/libexec/weltgewebe-deploy-exact-commit}"
AUTHORIZER="/usr/local/libexec/weltgewebe-verify-production-hold-release"
LIVE_VERIFIER="${WELTGEWEBE_LIVE_VERIFIER:-/usr/local/libexec/weltgewebe-verify-public-release}"
ARCHIVE_VALIDATOR="${WELTGEWEBE_ARCHIVE_VALIDATOR:-/usr/local/libexec/weltgewebe-validate-web-deploy-archive}"
readonly PRODUCTION_LOCK_DOMAIN="weltgewebe-production-deployment-v1"
readonly PRODUCTION_LOCK_FILE="$STATE_ROOT/production-deployment.lock"
readonly PRODUCTION_LOCK_FD=9
readonly EX_TEMPFAIL=75
readonly EXIT_APPROVAL_PENDING=76
readonly EXIT_SUPERSEDED_AFTER_MIGRATION=79
readonly EXIT_SUPERSEDED_AFTER_DEPLOY=80
ARTIFACT_ROOT="$STATE_ROOT/artifacts"
RECEIPT_ROOT="$STATE_ROOT/reconcile-receipts"
DEPLOY_RECEIPT_ROOT="$STATE_ROOT/receipts"
MIN_FREE_KIB="${WELTGEWEBE_MIN_FREE_KIB:-4194304}"
BUILD_MIN_FREE_BYTES="${WELTGEWEBE_PRODUCTION_BUILD_MIN_FREE_BYTES:-51539607552}"
temporary_artifact=""
temporary_source=""
source_archive=""
target_commit=""
artifact_sha=""
state_result=""
deploy_invocation_id=""
rollback_baseline=""

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

require_command() {
  command -v "$1" > /dev/null 2>&1 || fail "required command not found: $1"
}

write_lock_contention_receipt() {
  local receipt="$RECEIPT_ROOT/last-contention.json"
  run_ops_python "$receipt" "$PRODUCTION_LOCK_DOMAIN" "$PRODUCTION_LOCK_FILE" << 'PY'
import json
import os
import secrets
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import (SecureMetadataError, SecurePayloadError, read_secure_json, write_secure_json)

path = Path(sys.argv[1])
payload = {
    "schema_version": 1,
    "kind": "weltgewebe_production_lock_contention",
    "environment": "production",
    "lock_domain": sys.argv[2],
    "lock_file": sys.argv[3],
    "entrypoint": "reconciler",
    "requested_commit": None,
    "result": "already_running",
    "recorded_at": datetime.now(timezone.utc).isoformat(),
}
write_secure_json(path, payload)
PY
  printf '%s\n' "$receipt"
}

prepare_production_lock_file() {
  if [[ -e "$PRODUCTION_LOCK_FILE" || -L "$PRODUCTION_LOCK_FILE" ]]; then
    [[ -f "$PRODUCTION_LOCK_FILE" && ! -L "$PRODUCTION_LOCK_FILE" ]] ||
      fail "production deployment lock is not a regular file"
  else
    (umask 077 && : > "$PRODUCTION_LOCK_FILE")
  fi
  [[ "$(stat --format=%u "$PRODUCTION_LOCK_FILE")" == "0" ]] ||
    fail "production deployment lock is not root-owned"
  local lock_mode
  lock_mode="$(stat --format=%a "$PRODUCTION_LOCK_FILE")"
  (((8#$lock_mode & 022) == 0)) ||
    fail "production deployment lock is group- or world-writable"
}

acquire_production_lock() {
  local contention_receipt
  prepare_production_lock_file
  exec 9<> "$PRODUCTION_LOCK_FILE"
  if ! flock -n "$PRODUCTION_LOCK_FD"; then
    contention_receipt="$(write_lock_contention_receipt)"
    # Scheduled duplicate invocations may be harmless, but initial start
    # must not treat a lock-contention receipt as completed reconciliation.
    # The installer enables this timer only after the first service succeeded.
    if systemctl is-enabled --quiet weltgewebe-production-reconcile.timer &&
      systemctl is-active --quiet weltgewebe-production-reconcile.timer; then
      echo "production_reconcile=already_running lock_domain=$PRODUCTION_LOCK_DOMAIN receipt=$contention_receipt"
      exit 0
    fi
    echo "ERROR: initial reconciliation lock contention; no successful first-start receipt=$contention_receipt" >&2
    exit "$EX_TEMPFAIL"
  fi
}

new_deploy_invocation_id() {
  python3 -I -c 'import secrets; print(secrets.token_hex(32))'
}

measure_available_build_bytes() {
  df -B1 --output=avail "$ARTIFACT_ROOT" | awk 'NR==2 {print $1}'
}

measure_docker_build_cache_metrics() {
  local raw
  raw="$(docker system df --format '{{json .}}')" || return 1
  DOCKER_SYSTEM_DF_JSON_LINES="$raw" run_ops_python << 'PY_DOCKER_BUILD_CACHE_METRICS'
from decimal import Decimal, InvalidOperation
import json
import os
import re

SIZE = re.compile(r"^(?P<number>[0-9]+(?:\.[0-9]+)?)(?P<unit>B|kB|MB|GB|TB|PB)$")
FACTORS = {
    "B": 1,
    "kB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "PB": 1000**5,
}

def parse_size(value: object, field: str) -> int:
    if not isinstance(value, str):
        raise SystemExit(f"Docker {field} is not text")
    token = value.strip().split(" ", 1)[0]
    match = SIZE.fullmatch(token)
    if match is None:
        raise SystemExit(f"Docker {field} has unsupported size syntax: {value!r}")
    try:
        number = Decimal(match.group("number"))
    except InvalidOperation as exc:
        raise SystemExit(f"Docker {field} is not numeric: {exc}")
    return int(number * FACTORS[match.group("unit")])

rows = []
for line in os.environ.get("DOCKER_SYSTEM_DF_JSON_LINES", "").splitlines():
    if not line.strip():
        continue
    try:
        row = json.loads(line)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Docker system df emitted invalid JSON: {exc}")
    if not isinstance(row, dict):
        raise SystemExit("Docker system df row is not an object")
    if row.get("Type") == "Build Cache":
        rows.append(row)

if not rows:
    print("0\t0\t0")
    raise SystemExit(0)
if len(rows) != 1:
    raise SystemExit("Docker system df emitted multiple Build Cache summaries")
row = rows[0]
try:
    active = int(row.get("Active", ""))
except (TypeError, ValueError) as exc:
    raise SystemExit(f"Docker Build Cache Active is invalid: {exc}")
if active < 0:
    raise SystemExit("Docker Build Cache Active must not be negative")
size = parse_size(row.get("Size"), "Build Cache Size")
reclaimable = parse_size(row.get("Reclaimable"), "Build Cache Reclaimable")
if reclaimable > size:
    raise SystemExit("Docker reclaimable build cache exceeds total build cache")
print(f"{active}\t{size}\t{reclaimable}")
PY_DOCKER_BUILD_CACHE_METRICS
}

ensure_production_build_disk_headroom() {
  local commit="$1"
  local available_before
  local available_after
  local metrics_before
  local metrics_after
  local active_before
  local total_before
  local reclaimable_before
  local active_after
  local total_after
  local reclaimable_after
  local min_free_space_output
  local min_free_space_error_excerpt
  local cleanup_rc
  local cleanup_failure

  available_before="$(measure_available_build_bytes)" ||
    fail "production build disk preflight could not measure free space"
  [[ "$available_before" =~ ^[0-9]+$ ]] ||
    fail "production build disk preflight returned invalid free-space data"
  metrics_before="$(measure_docker_build_cache_metrics)" ||
    fail "production build disk preflight could not inspect Docker build cache"
  IFS=$'\t' read -r active_before total_before reclaimable_before <<< "$metrics_before"
  [[ "$active_before" =~ ^[0-9]+$ && "$total_before" =~ ^[0-9]+$ && "$reclaimable_before" =~ ^[0-9]+$ ]] ||
    fail "production build disk preflight returned invalid Docker build-cache metrics"

  echo "production_disk_preflight=observed commit=$commit available_bytes=$available_before required_bytes=$BUILD_MIN_FREE_BYTES build_cache_total_bytes=$total_before build_cache_reclaimable_bytes=$reclaimable_before build_cache_active=$active_before"
  if ((available_before >= BUILD_MIN_FREE_BYTES)); then
    echo "production_disk_preflight=decision commit=$commit action=none result=sufficient_headroom"
    return 0
  fi

  if ((active_before > 0)); then
    echo "production_disk_preflight=decision commit=$commit action=blocked reason=active_build_cache"
    fail "production build disk pressure cannot be recovered while Docker build cache is active"
  fi
  if ((reclaimable_before <= 0)); then
    echo "production_disk_preflight=decision commit=$commit action=blocked reason=no_reclaimable_build_cache"
    fail "insufficient production build disk headroom and no reclaimable Docker build cache"
  fi

  echo "production_disk_preflight=decision commit=$commit action=prune scope=unused_build_cache_only policy=min_free_space target_free_bytes=$BUILD_MIN_FREE_BYTES"
  cleanup_rc=0
  cleanup_failure=""
  if min_free_space_output="$(docker builder prune --force --min-free-space "$BUILD_MIN_FREE_BYTES" 2>&1)"; then
    echo "production_disk_preflight=capability commit=$commit operation=min_free_space capability=supported"
  else
    cleanup_rc=$?
    if [[ "$min_free_space_output" == *"buildkit v0.17.0+ is required for max-used-space and min-free-space filters"* ]]; then
      echo "production_disk_preflight=capability commit=$commit operation=min_free_space capability=unsupported"
      echo "production_disk_preflight=decision commit=$commit action=prune scope=unused_build_cache_only policy=unused_for_168h"
      if docker builder prune --force --filter until=168h > /dev/null; then
        cleanup_rc=0
      else
        cleanup_rc=$?
        cleanup_failure="unused_for_168h"
      fi
    else
      echo "production_disk_preflight=capability commit=$commit operation=min_free_space capability=unknown"
      printf -v min_free_space_error_excerpt '%q' "${min_free_space_output:0:512}"
      printf 'production_disk_preflight_error=min_free_space_unknown commit=%s detail=%s\n' \
        "$commit" "$min_free_space_error_excerpt" >&2
      cleanup_failure="min_free_space_unknown"
    fi
  fi

  available_after="$(measure_available_build_bytes)" ||
    fail "post-cleanup production build disk preflight could not measure free space"
  [[ "$available_after" =~ ^[0-9]+$ ]] ||
    fail "post-cleanup production build disk preflight returned invalid free-space data"
  metrics_after="$(measure_docker_build_cache_metrics)" ||
    fail "post-cleanup production build disk preflight could not inspect Docker build cache"
  IFS=$'\t' read -r active_after total_after reclaimable_after <<< "$metrics_after"
  [[ "$active_after" =~ ^[0-9]+$ && "$total_after" =~ ^[0-9]+$ && "$reclaimable_after" =~ ^[0-9]+$ ]] ||
    fail "post-cleanup production build disk preflight returned invalid Docker build-cache metrics"
  echo "production_disk_preflight=post_cleanup commit=$commit available_bytes=$available_after required_bytes=$BUILD_MIN_FREE_BYTES build_cache_total_bytes=$total_after build_cache_reclaimable_bytes=$reclaimable_after build_cache_active=$active_after"

  if ((cleanup_rc != 0)); then
    echo "production_disk_preflight=cleanup commit=$commit result=failed policy=$cleanup_failure exit_code=$cleanup_rc"
    fail "bounded Docker build-cache cleanup failed"
  fi
  if ((available_after < BUILD_MIN_FREE_BYTES)); then
    echo "production_disk_preflight=decision commit=$commit action=blocked reason=insufficient_headroom_after_cleanup"
    fail "insufficient production build disk headroom after bounded Docker build-cache cleanup"
  fi
  echo "production_disk_preflight=decision commit=$commit action=continue result=cleanup_sufficient"
}

fetch_main() {
  # A network failure must never fall back to a stale remote-tracking ref.
  # Propagate both commands explicitly because errexit is not reliable in every
  # command-substitution context.
  git -C "$SOURCE_CHECKOUT" fetch --no-tags origin \
    "+refs/heads/main:refs/remotes/origin/main" || return 1
  git -C "$SOURCE_CHECKOUT" rev-parse refs/remotes/origin/main || return 1
}

verify_public_schauwerk_runtime() {
  local expected_image_ref="$1"
  local expected_source_commit="$2"
  local container_ids
  local container_id
  local live_image
  local live_labels
  local live_health
  local health_attempt
  local manifest_json

  [[ "$expected_image_ref" =~ ^ghcr\.io/heimgewebe/schauwerk-schaubild@sha256:[0-9a-f]{64}$ ]] || return 1
  [[ "$expected_source_commit" =~ ^[0-9a-f]{40}$ ]] || return 1

  container_ids="$(
    docker ps \
      --filter 'label=com.docker.compose.project=weltgewebe' \
      --filter 'label=com.docker.compose.service=schaubild' \
      --format '{{.ID}}'
  )" || return 1
  [[ "$(grep -c . <<< "$container_ids")" == "1" ]] || {
    echo "public Schaubild runtime container identity is ambiguous or absent" >&2
    return 1
  }
  container_id="$container_ids"
  live_image="$(docker inspect --format '{{.Config.Image}}' "$container_id")" || return 1
  [[ "$live_image" == "$expected_image_ref" ]] || {
    echo "public Schaubild runtime image differs from reviewed digest" >&2
    return 1
  }
  live_labels="$(docker inspect --format '{{json .Config.Labels}}' "$container_id")" || return 1
  SCHAUWERK_RUNTIME_LABELS_JSON="$live_labels" run_ops_python "$expected_source_commit" << 'PY_SCHAUWERK_IMAGE_LABELS' || return 1
import json
import os
import sys

expected_commit = sys.argv[1]
try:
    labels = json.loads(os.environ["SCHAUWERK_RUNTIME_LABELS_JSON"])
except (KeyError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid Schaubild OCI labels: {exc}")
if not isinstance(labels, dict):
    raise SystemExit("Schaubild OCI labels are missing")
if labels.get("org.opencontainers.image.revision") != expected_commit:
    raise SystemExit("Schaubild OCI revision does not match reviewed source commit")
if labels.get("org.opencontainers.image.source") != "https://github.com/heimgewebe/schauwerk":
    raise SystemExit("Schaubild OCI source does not match Schauwerk repository")
PY_SCHAUWERK_IMAGE_LABELS

  # A freshly recreated container can legitimately remain in Docker's
  # "starting" health state through the configured 10s start period and first
  # probes. Poll only that transient state; fail closed on any other state.
  for ((health_attempt = 1; health_attempt <= 120; health_attempt++)); do
    live_health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$container_id")" || return 1
    if [[ "$live_health" == "healthy" ]]; then
      break
    fi
    if [[ "$live_health" != "starting" ]]; then
      echo "public Schaubild runtime container health is '${live_health:-missing}'" >&2
      return 1
    fi
    if ((health_attempt < 120)); then
      sleep 1
    fi
  done
  [[ "$live_health" == "healthy" ]] || {
    echo "public Schaubild runtime container did not become healthy within 120 seconds" >&2
    return 1
  }

  manifest_json="$(
    curl --fail --silent --show-error \
      --proto '=https' \
      --connect-timeout 5 \
      --max-time 15 \
      --max-filesize 1048576 \
      --header 'Accept-Encoding: identity' \
      "$SCHAUWERK_MANIFEST_URL"
  )" || return 1
  [[ -n "$manifest_json" ]] || return 1
  SCHAUWERK_MANIFEST_JSON="$manifest_json" run_ops_python << 'PY_SCHAUWERK_PUBLIC' || return 1
import json
import os

try:
    manifest = json.loads(os.environ["SCHAUWERK_MANIFEST_JSON"])
except (KeyError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid public Schaubild manifest: {exc}")
if manifest.get("schema_version") != "schauwerk-standalone-editor-manifest.v2":
    raise SystemExit("public Schaubild manifest schema is not native v2")
if manifest.get("editor_engine") != "schauwerk-native-diagram-v1":
    raise SystemExit("public Schaubild editor engine is not native")
if manifest.get("cutover_status") != "native-primary-with-legacy-compatibility":
    raise SystemExit("public Schaubild cutover status is not native-primary")
native = manifest.get("native_renderer")
if not isinstance(native, dict):
    raise SystemExit("public Schaubild native renderer metadata is missing")
if native.get("public_base_path") != "/schaubild":
    raise SystemExit("public Schaubild base path is not canonical")
if native.get("renderer") != "schauwerk-native-diagram-v1":
    raise SystemExit("public Schaubild native renderer identity mismatch")
if native.get("api_path") != "/schaubild/api/native-viewer":
    raise SystemExit("public Schaubild native API path mismatch")
PY_SCHAUWERK_PUBLIC
}

verify_public_germany_basemap_delivery() {
  local commit="$1"
  local expected_style_sha="$2"
  local expected_dark_style_sha="$3"
  local expected_artifact_size="$4"
  local expected_range_sha="$5"
  local identity_json
  local public_style_sha
  local public_dark_style_sha

  identity_json="$(
    curl --fail --silent --show-error \
      --proto '=https' \
      --connect-timeout 5 \
      --max-time 15 \
      --max-filesize 65536 \
      "$BASEMAP_IDENTITY_URL"
  )" || return 1
  [[ -n "$identity_json" ]] || return 1

  BASEMAP_IDENTITY_JSON="$identity_json" run_ops_python "$commit" "$expected_style_sha" << 'PY_PUBLIC_BASEMAP_IDENTITY' || return 1
import json
import os
import re
import sys

commit, style_sha = sys.argv[1:3]
try:
    payload = json.loads(os.environ["BASEMAP_IDENTITY_JSON"])
except (KeyError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid public basemap identity JSON: {exc}")
expected = {
    "schema_version": 1,
    "mode": "local-sovereign",
    "variant": "germany",
    "style_path": "/local-basemap/style-germany.json",
    "source_commit": commit,
    "style_sha256": style_sha,
}
if not isinstance(payload, dict) or payload != expected:
    raise SystemExit(
        "public basemap identity differs from expected nationwide Germany contract: "
        + json.dumps(payload, sort_keys=True)
    )
if not re.fullmatch(r"[0-9a-f]{40}", commit):
    raise SystemExit("expected public source commit is malformed")
if not re.fullmatch(r"[0-9a-f]{64}", style_sha):
    raise SystemExit("expected public style hash is malformed")
PY_PUBLIC_BASEMAP_IDENTITY

  public_style_sha="$(
    curl --fail --silent --show-error \
      --proto '=https' \
      --connect-timeout 5 \
      --max-time 15 \
      --max-filesize 1048576 \
      --header 'Accept-Encoding: identity' \
      "$BASEMAP_LIGHT_STYLE_URL" |
      sha256sum | awk '{print $1}'
  )" || return 1
  if [[ "$public_style_sha" != "$expected_style_sha" ]]; then
    echo "public nationwide Germany light style hash mismatch" >&2
    return 1
  fi

  public_dark_style_sha="$(
    curl --fail --silent --show-error \
      --proto '=https' \
      --connect-timeout 5 \
      --max-time 15 \
      --max-filesize 1048576 \
      --header 'Accept-Encoding: identity' \
      "$BASEMAP_DARK_STYLE_URL" |
      sha256sum | awk '{print $1}'
  )" || return 1
  if [[ "$public_dark_style_sha" != "$expected_dark_style_sha" ]]; then
    echo "public nationwide Germany dark style hash mismatch" >&2
    return 1
  fi

  (
    range_headers="$(mktemp)" || exit 1
    range_body="$(mktemp)" || {
      rm -f -- "$range_headers"
      exit 1
    }
    trap 'rm -f -- "$range_headers" "$range_body"' EXIT
    curl --fail --silent --show-error \
      --proto '=https' \
      --connect-timeout 5 \
      --max-time 15 \
      --max-filesize 127 \
      --header 'Accept-Encoding: identity' \
      --range 0-126 \
      -D "$range_headers" \
      "$BASEMAP_PMTILES_URL" > "$range_body" || exit 1
    run_ops_python "$range_headers" "$range_body" "$expected_artifact_size" "$expected_range_sha" << 'PY_PUBLIC_BASEMAP_RANGE' || exit 1
import hashlib
import re
import sys
from pathlib import Path

headers_path = Path(sys.argv[1])
body_path = Path(sys.argv[2])
expected_size_raw = sys.argv[3]
expected_range_sha = sys.argv[4]
if re.fullmatch(r"[1-9][0-9]*", expected_size_raw) is None:
    raise SystemExit("selected Germany PMTiles size is invalid")
expected_size = int(expected_size_raw)
if expected_size < 127:
    raise SystemExit("selected Germany PMTiles artifact is too small for the range proof")
if re.fullmatch(r"[0-9a-f]{64}", expected_range_sha) is None:
    raise SystemExit("selected Germany PMTiles range hash is invalid")
raw_headers = headers_path.read_text(encoding="iso-8859-1")
blocks = [
    block
    for block in raw_headers.replace("\r\n", "\n").split("\n\n")
    if block.strip()
]
if not blocks:
    raise SystemExit("public Germany PMTiles range response has no headers")
lines = blocks[-1].splitlines()
if not lines or re.fullmatch(r"HTTP/\S+ 206(?: .*)?", lines[0]) is None:
    raise SystemExit("public Germany PMTiles range response is not HTTP 206")
headers = {}
for line in lines[1:]:
    if ":" not in line:
        continue
    name, value = line.split(":", 1)
    headers[name.strip().lower()] = value.strip()
content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
if content_type != "application/octet-stream":
    raise SystemExit("public Germany PMTiles range response has wrong content type")
content_range = headers.get("content-range", "")
if content_range != f"bytes 0-126/{expected_size}":
    raise SystemExit("public Germany PMTiles range response has invalid Content-Range")
if headers.get("content-length") != "127":
    raise SystemExit("public Germany PMTiles range response has invalid Content-Length")
if "bytes" not in headers.get("accept-ranges", "").lower():
    raise SystemExit("public Germany PMTiles range response lacks Accept-Ranges: bytes")
payload = body_path.read_bytes()
if len(payload) != 127:
    raise SystemExit("public Germany PMTiles range response has wrong payload length")
if not payload.startswith(b"PMTiles"):
    raise SystemExit("public Germany PMTiles range response lacks PMTiles signature")
if hashlib.sha256(payload).hexdigest() != expected_range_sha:
    raise SystemExit(
        "public Germany PMTiles range response does not match selected Germany artifact"
    )
PY_PUBLIC_BASEMAP_RANGE
  )
}

write_state() {
  local result="$1"
  local observed_main="${2:-}"
  local detail="${3:-}"
  [[ -n "$target_commit" ]] || return 0
  local receipt="$RECEIPT_ROOT/$target_commit.json"
  run_ops_python "$receipt" "$target_commit" "$result" "$artifact_sha" "$observed_main" "$detail" "${deploy_invocation_id:-}" "${rollback_baseline:-}" << 'PY' || return 1
import json
import os
import secrets
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import (SecureMetadataError, SecurePayloadError, read_secure_json, write_secure_json)

path = Path(sys.argv[1])
payload = {
    "schema_version": 3,
    "target_commit": sys.argv[2],
    "result": sys.argv[3],
    "web_artifact_sha256": sys.argv[4] or None,
    "observed_main": sys.argv[5] or None,
    "detail": sys.argv[6] or None,
    "lock_domain": "weltgewebe-production-deployment-v1",
    "lock_owner_entrypoint": "reconciler",
    "recorded_at": datetime.now(timezone.utc).isoformat(),
}
if payload["result"] in {"deploying", "deployment_failed", "rolled_back", "failed_before_effects"}:
    import re
    if (not re.fullmatch(r"[0-9a-f]{40}", payload["target_commit"])
            or not re.fullmatch(r"[0-9a-f]{64}", payload["web_artifact_sha256"] or "")
            or not re.fullmatch(r"[0-9a-f]{64}", sys.argv[7])):
        raise SystemExit("unsettled deployment state lacks exact invocation identity")
    payload["deploy_invocation_id"] = sys.argv[7]
    if sys.argv[8]:
        base = json.loads(sys.argv[8])
        required = {"commit", "web_artifact_sha256", "archive"}
        optional = {"runtime", "api_version", "backend_compatibility"}
        if (not required.issubset(base) or set(base) - required - optional
                or (("api_version" in base or "backend_compatibility" in base) and "runtime" not in base)
                or ("api_version" in base and (
                    not isinstance(base["api_version"], str)
                    or not re.fullmatch(r"[0-9a-f]{4,40}", base["api_version"])
                    or not base["commit"].startswith(base["api_version"])))
                or not re.fullmatch(r"[0-9a-f]{40}", base["commit"])
                or base["commit"] == payload["target_commit"]
                or not re.fullmatch(r"[0-9a-f]{64}", base["web_artifact_sha256"])
                or base["archive"] not in {
                    f"web-{base['commit']}.tar.gz",
                    f"web-{base['commit']}-{base['web_artifact_sha256']}.tar.gz",
                }):
            raise SystemExit("rollback baseline identity is invalid")
        payload["rollback_baseline"] = base
# The per-commit receipt is mutable progress, including on a later no-op.
# Preserve the last fully verified deployment separately. An observation
# of matching version strings is not a verified deployment.
if payload["result"] == "verified":
    import re
    if (payload["observed_main"] != payload["target_commit"]
            or not re.fullmatch(r"[0-9a-f]{40}", payload["target_commit"])
            or not re.fullmatch(r"[0-9a-f]{64}", payload["web_artifact_sha256"] or "")):
        raise SystemExit("verified deployment state lacks exact source/artifact identity")
    write_secure_json(path.with_name("last-verified.json"), payload)
write_secure_json(path, payload)
PY
  state_result="$result"
}

# A process may die after the helper has begun to change production, including
# before its own receipt is written. Never overwrite this evidence with a new
# observation/build of the same target. Settlement/rollback must resolve it.
require_settled_target() {
  local commit="$1"
  run_ops_python "$RECEIPT_ROOT/$commit.json" "$commit" "${2:-refuse}" \
    "${DEPLOY_RECEIPT_ROOT:-}" "${ARTIFACT_ROOT:-}" << 'PY_UNSETTLED_DEPLOY'
import hashlib
import os
import re
import stat
import sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import read_secure_json

receipt = read_secure_json(sys.argv[1], missing_ok=True)
if receipt is not None:
    if (type(receipt.get("schema_version")) is not int
            or receipt["schema_version"] != 3
            or receipt.get("target_commit") != sys.argv[2]
            or receipt.get("lock_domain") != "weltgewebe-production-deployment-v1"
            or receipt.get("lock_owner_entrypoint") != "reconciler"):
        raise SystemExit("previous reconcile receipt identity is invalid")
    if receipt.get("result") == "rolled_back":
        raise SystemExit("exact target previously rolled back; await a new revision or explicitly authorized direct recovery")
    if receipt.get("result") == "direct_recovery_pending":
        raise SystemExit("explicit direct recovery remains unresolved")
    if receipt.get("result") in {"deploying", "deployment_failed"}:
        if (not isinstance(receipt.get("web_artifact_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["web_artifact_sha256"])
                or not isinstance(receipt.get("deploy_invocation_id"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["deploy_invocation_id"])):
            raise SystemExit("unsettled deployment receipt identity is invalid")
        blocked = "exact target has an unsettled deployment; recovery or settlement required"
        if sys.argv[3] not in {"settle", "effects"}:
            raise SystemExit(blocked)
        commit = sys.argv[2]
        digest = receipt["web_artifact_sha256"]
        invocation = receipt["deploy_invocation_id"]
        # Require the original helper's terminal success, not version labels.
        helper = read_secure_json(Path(sys.argv[4]) / f"{commit}.json", missing_ok=True)
        expected = {
            "schema_version": 5, "environment": "production",
            "commit": commit, "web_artifact_sha256": digest,
            "api_commit": commit, "frontend_commit": commit,
            "observed_main_after_deploy": commit,
            "lock_domain": "weltgewebe-production-deployment-v1",
            "lock_owner_entrypoint": "reconciler", "lock_handoff": "inherited",
            "result": "verified", "deploy_invocation_id": invocation,
        }
        time_keys = ("started_at", "migration_completed_at", "completed_at")
        if sys.argv[3] == "effects":
            # A missing receipt is not a no-effect proof: the helper can
            # already have changed the web tree. But it is also not proof
            # that a runtime rollback is appropriate.
            binding = {key: expected[key] for key in (
                "schema_version", "environment", "commit", "web_artifact_sha256",
                "lock_domain", "lock_owner_entrypoint", "lock_handoff", "deploy_invocation_id",
            )}
            if (helper is None or set(helper) != set(expected) | set(time_keys)
                    or any(helper.get(k) != v for k, v in binding.items())
                    or helper.get("result") not in {"deploying", "failed", "verified"}):
                raise SystemExit(blocked)
            print(helper["result"])
            raise SystemExit(0)
        if (helper is None or set(helper) != set(expected) | set(time_keys)
                or any(helper.get(k) != v for k, v in expected.items())):
            raise SystemExit(blocked)
        try:
            times = [datetime.fromisoformat(helper[k].replace("Z", "+00:00"))
                     for k in time_keys]
            if any(t.utcoffset() is None for t in times) or not times[0] <= times[1] <= times[2]:
                raise ValueError("invalid timestamps")
        except (ValueError, TypeError, AttributeError, OverflowError):
            raise SystemExit(blocked)
        archive = Path(sys.argv[5]) / f"web-{commit}-{digest}.tar.gz"
        def identity(s):
            return (s.st_dev, s.st_ino, s.st_size, s.st_mode, s.st_uid,
                    s.st_nlink, s.st_mtime_ns, s.st_ctime_ns)
        try:
            fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                        or before.st_nlink != 1 or before.st_mode & 0o022):
                    raise ValueError("unsafe archive metadata")
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
                after = os.fstat(stream.fileno())
                current = archive.lstat()
                if (actual != digest or identity(before) != identity(after)
                        or identity(current) != identity(before)):
                    raise ValueError("archive identity changed")
        except (OSError, ValueError):
            raise SystemExit(blocked)
        print(digest, invocation)
PY_UNSETTLED_DEPLOY
}

# An unresolved invocation survives advancement of main. Check before
# admitting a successor: the single current routine grant must not be
# replaced while the preceding production effects remain unsettled.
require_no_other_unsettled_target() {
  local commit="$1"
  run_ops_python "$RECEIPT_ROOT" "$commit" << 'PY_OTHER_UNSETTLED'
import os
import re
import sys
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import read_secure_json, validate_secure_directory

directory = Path(sys.argv[1])
commit = sys.argv[2]
if not re.fullmatch(r"[0-9a-f]{40}", commit):
    raise SystemExit("successor commit is invalid")
if not directory.exists() and not directory.is_symlink():
    raise SystemExit(0)  # initial deployment has no receipt directory
validate_secure_directory(directory)
for path in sorted(directory.iterdir()):
    if not re.fullmatch(r"[0-9a-f]{40}\.json", path.name) or path.stem == commit:
        continue
    receipt = read_secure_json(path)
    if receipt.get("result") == "direct_recovery_pending":
        raise SystemExit("explicit direct recovery remains unresolved")
    if receipt.get("result") not in {"deploying", "deployment_failed"}:
        continue
    if (type(receipt.get("schema_version")) is not int
            or receipt["schema_version"] != 3
            or receipt.get("target_commit") != path.stem
            or receipt.get("lock_domain") != "weltgewebe-production-deployment-v1"
            or receipt.get("lock_owner_entrypoint") != "reconciler"
            or not isinstance(receipt.get("web_artifact_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["web_artifact_sha256"])
            or not isinstance(receipt.get("deploy_invocation_id"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["deploy_invocation_id"])):
        raise SystemExit("unsettled predecessor receipt identity is invalid")
    raise SystemExit(f"unsettled predecessor {path.stem}; recovery or settlement required")
PY_OTHER_UNSETTLED
}

pending_runtime_rollback() {
  local pending commit runtime record settled
  pending="$(
    run_ops_python "$RECEIPT_ROOT" << 'PY_PENDING_RUNTIME_ROLLBACK'
import json
import os
import re
import sys
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import read_secure_json, validate_secure_directory
directory = Path(sys.argv[1])
if not directory.exists() and not directory.is_symlink():
    raise SystemExit(0)
validate_secure_directory(directory)
pending = []
for path in sorted(directory.iterdir()):
    if not re.fullmatch(r"[0-9a-f]{40}\.json", path.name):
        continue
    record = read_secure_json(path)
    if record.get("result") == "direct_recovery_pending":
        raise SystemExit("explicit direct recovery remains unresolved; use the authorized direct recovery path")
    if record.get("result") not in {"deploying", "deployment_failed"}:
        continue
    if (type(record.get("schema_version")) is not int
            or record["schema_version"] != 3
            or record.get("target_commit") != path.stem
            or record.get("lock_domain") != "weltgewebe-production-deployment-v1"
            or record.get("lock_owner_entrypoint") != "reconciler"
            or not isinstance(record.get("web_artifact_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["web_artifact_sha256"])
            or not isinstance(record.get("deploy_invocation_id"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["deploy_invocation_id"])):
        raise SystemExit("unsettled predecessor receipt identity is invalid")
    pending.append(record)
if len(pending) > 1:
    raise SystemExit("multiple unsettled deployments; cannot select a recovery target")
if pending:
    record = pending[0]
    baseline = record.get("rollback_baseline")
    if baseline is not None and not isinstance(baseline, dict):
        raise SystemExit("unsettled rollback baseline is invalid")
    print(record["target_commit"], int(isinstance(baseline, dict) and "runtime" in baseline),
          json.dumps(record, sort_keys=True, separators=(",", ":")), sep="\t")
PY_PENDING_RUNTIME_ROLLBACK
  )" || return 1
  [[ -n "$pending" ]] || return 0
  IFS=$'\t' read -r commit runtime record <<< "$pending"
  if [[ "$runtime" == 1 ]]; then
    printf '%s\n' "$record"
  elif settled="$(require_settled_target "$commit" settle 2> /dev/null)" &&
    [[ -n "$settled" ]]; then
    # Successful helper evidence can settle even without a rollback baseline.
    printf '%s\n' "$record"
  fi
}

read_deploy_terminal_result() {
  local commit="$1"
  local invocation_id="$2"
  local deployment_receipt="$DEPLOY_RECEIPT_ROOT/$commit.json"

  run_ops_python "$deployment_receipt" "$commit" "$invocation_id" << 'PY'
import json
import os
import stat
import sys
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import (SecureMetadataError, SecurePayloadError, read_secure_json, write_secure_json)

MAX_RECEIPT_BYTES = 1048576
path = Path(sys.argv[1])
commit = sys.argv[2]
invocation_id = sys.argv[3]


try:
    payload = read_secure_json(path)
except (OSError, ValueError) as exc:
    raise SystemExit(f"terminal deployment receipt is unsafe: {exc}") from exc
if payload.get("schema_version") != 5:
    raise SystemExit("terminal deployment receipt schema is not current")
if payload.get("commit") != commit:
    raise SystemExit("terminal deployment receipt targets another commit")
if payload.get("deploy_invocation_id") != invocation_id:
    raise SystemExit("terminal deployment receipt does not match current invocation")
if payload.get("lock_domain") != "weltgewebe-production-deployment-v1":
    raise SystemExit("terminal deployment receipt has another lock domain")
if payload.get("lock_owner_entrypoint") != "reconciler":
    raise SystemExit("terminal deployment receipt has another lock owner")
if payload.get("lock_handoff") != "inherited":
    raise SystemExit("terminal deployment receipt is not bound to inherited handoff")
result = payload.get("result")
if result not in {"superseded_after_migration", "superseded_after_deploy"}:
    raise SystemExit(f"unexpected terminal deployment result: {result!r}")
print(result)
PY
}

read_deploy_tempfail_diagnostic() {
  local commit="$1"
  local invocation_id="$2"
  local deployment_receipt="$DEPLOY_RECEIPT_ROOT/$commit.json"
  local contention_receipt="$DEPLOY_RECEIPT_ROOT/contention/$invocation_id.json"
  local legacy_contention_receipt="$DEPLOY_RECEIPT_ROOT/last-contention.json"
  run_ops_python "$deployment_receipt" "$contention_receipt" \
    "$legacy_contention_receipt" "$commit" "$invocation_id" << 'PY'
import json
import os
import stat
import sys
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import (SecureMetadataError, SecurePayloadError, read_secure_json, write_secure_json)

MAX_RECEIPT_BYTES = 1048576
deployment_path = Path(sys.argv[1])
contention_path = Path(sys.argv[2])
legacy_contention_path = Path(sys.argv[3])
commit = sys.argv[4]
invocation_id = sys.argv[5]


def read_safe(path: Path):
    try:
        return read_secure_json(path)
    except FileNotFoundError:
        return None
    except (OSError, SecureMetadataError, SecurePayloadError):
        return "unsafe"


def is_current_contention(payload: object) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("schema_version") == 2
        and payload.get("kind") == "weltgewebe_production_lock_contention"
        and payload.get("requested_commit") == commit
        and payload.get("deploy_invocation_id") == invocation_id
        and payload.get("lock_domain") == "weltgewebe-production-deployment-v1"
        and payload.get("entrypoint") == "reconciler"
        and payload.get("result") == "already_running"
    )


deployment = read_safe(deployment_path)
if deployment == "unsafe":
    print("untrusted_receipt")
elif (
    isinstance(deployment, dict)
    and deployment.get("schema_version") == 5
    and deployment.get("commit") == commit
    and deployment.get("deploy_invocation_id") == invocation_id
    and deployment.get("lock_domain") == "weltgewebe-production-deployment-v1"
    and deployment.get("lock_owner_entrypoint") == "reconciler"
    and deployment.get("lock_handoff") == "inherited"
    and deployment.get("result") == "failed"
):
    print("failed_deployment")
elif isinstance(deployment, dict) and deployment.get("deploy_invocation_id") == invocation_id:
    print("untrusted_receipt")
else:
    contention = read_safe(contention_path)
    if contention == "unsafe":
        print("untrusted_receipt")
    elif is_current_contention(contention):
        print("lock_contention")
    elif contention is None:
        legacy_contention = read_safe(legacy_contention_path)
        if legacy_contention == "unsafe":
            print("untrusted_receipt")
        elif is_current_contention(legacy_contention):
            print("lock_contention")
        else:
            print("unexplained")
    else:
        # The invocation-specific slot is authoritative when present. A
        # conflicting object must not be overruled by the shared legacy slot.
        print("unexplained")
PY
}

repair_observed_deployment_state() {
  local verification_receipt="$1"
  local receipt_commit="${3:-$target_commit}"
  local deployment_receipt="$DEPLOY_RECEIPT_ROOT/$receipt_commit.json"
  local verification_mode="${2:-repair}"

  run_ops_python "$verification_receipt" "$deployment_receipt" "$receipt_commit" "$verification_mode" "${ARTIFACT_ROOT:-}" << 'PY' || return 1
import json
import os
import secrets
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import (SecureMetadataError, SecurePayloadError, read_secure_json, validate_secure_directory, write_secure_json)

MAX_RECEIPT_BYTES = 1048576
verification_path = Path(sys.argv[1])
deployment_path = Path(sys.argv[2])
commit = sys.argv[3]
verification_mode = sys.argv[4]


verification = None
if verification_mode != "reuse-verified-archive":
    try:
        verification = read_secure_json(verification_path)
    except (OSError, SecureMetadataError, SecurePayloadError) as exc:
        raise SystemExit(f"public verification receipt evidence is unsafe: {exc}") from exc
try:
    existing = read_secure_json(deployment_path, missing_ok=True)
except SecurePayloadError:
    if verification_mode in {"rollback-baseline", "reuse-verified-archive"}:
        raise SystemExit("existing deployment receipt is malformed; archive identity unavailable")
    existing = None
except (OSError, SecureMetadataError) as exc:
    raise SystemExit(f"deployment receipt evidence is unsafe: {exc}") from exc


def is_lower_hex(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(character in "0123456789abcdef" for character in value)
    )


SCHEMA5_VERIFIED_KEYS = frozenset(
    {
        "schema_version",
        "environment",
        "commit",
        "web_artifact_sha256",
        "started_at",
        "completed_at",
        "api_commit",
        "frontend_commit",
        "observed_main_after_deploy",
        "migration_completed_at",
        "lock_domain",
        "lock_owner_entrypoint",
        "lock_handoff",
        "result",
        "deploy_invocation_id",
    }
)
SCHEMA5_VERIFIED_OBSERVED_KEYS = SCHEMA5_VERIFIED_KEYS | {"evidence_boundary"}


def parse_aware_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


PUBLIC_VERIFICATION_KEYS = frozenset(
    {
        "schema_version",
        "expected_commit",
        "verified_at",
        "pass",
        "status",
        "pass_scope",
        "identity_verified",
        "artifact_tree_declaration_verified",
        "attestation_verified",
        "provenance_status",
        "reasons",
        "limitations",
        "frontend",
        "api",
    }
)
PUBLIC_ENDPOINT_KEYS = frozenset(
    {"url", "status", "commit", "version", "headers", "error", "artifact_tree"}
)
PUBLIC_ARTIFACT_TREE_KEYS = frozenset(
    {"schema_version", "sha256", "file_count", "compile_revision", "provenance", "error"}
)
PUBLIC_LIMITATIONS = [
    "the public verifier does not reconstruct the deployed artifact tree",
    "artifact provenance is explicitly unattested",
]
LIMITED_EVIDENCE_BOUNDARY = (
    "Exact public identity and declared artifact-tree consistency only; "
    "deployed bytes were not reconstructed and build provenance is unattested."
)
SCHEMA6_LIMITED_KEYS = SCHEMA5_VERIFIED_KEYS | {
    "evidence_boundary",
    "public_verification_schema_version",
    "public_verification_status",
    "public_pass_scope",
    "identity_verified",
    "artifact_tree_declaration_verified",
    "attestation_verified",
    "artifact_tree_schema_version",
    "artifact_tree_sha256",
    "artifact_tree_file_count",
    "artifact_tree_compile_revision",
    "artifact_tree_provenance",
}


def validate_limited_public_verification(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict) or set(payload) != PUBLIC_VERIFICATION_KEYS:
        raise SystemExit("public verification receipt field matrix is invalid")
    if (
        payload.get("schema_version") != 3
        or payload.get("expected_commit") != commit
        or payload.get("pass") is not True
        or payload.get("status") != "consistency_pass_unattested"
        or payload.get("pass_scope")
        != "identity_and_declared_artifact_consistency"
        or payload.get("identity_verified") is not True
        or payload.get("artifact_tree_declaration_verified") is not True
        or payload.get("attestation_verified") is not False
        or payload.get("provenance_status") != "unattested"
        or payload.get("reasons") != []
        or payload.get("limitations") != PUBLIC_LIMITATIONS
        or parse_aware_timestamp(payload.get("verified_at")) is None
    ):
        raise SystemExit("public verification receipt is not an exact limited pass")

    checked_endpoints: dict[str, dict[str, object]] = {}
    for name in ("frontend", "api"):
        endpoint = payload.get(name)
        if not isinstance(endpoint, dict) or set(endpoint) != PUBLIC_ENDPOINT_KEYS:
            raise SystemExit(f"public {name} receipt field matrix is invalid")
        if (
            endpoint.get("status") != 200
            or endpoint.get("commit") != commit
            or endpoint.get("error") is not None
            or not isinstance(endpoint.get("headers"), dict)
        ):
            raise SystemExit(f"public {name} receipt is not commit-bound")
        checked_endpoints[name] = endpoint

    frontend_endpoint = checked_endpoints["frontend"]
    api_endpoint = checked_endpoints["api"]
    if frontend_endpoint.get("version") != commit[:8]:
        raise SystemExit("public frontend receipt version is not commit-bound")
    frontend_headers = frontend_endpoint["headers"]
    assert isinstance(frontend_headers, dict)
    if "no-store" not in str(frontend_headers.get("cache-control", "")).lower():
        raise SystemExit("public frontend receipt lacks no-store evidence")
    api_headers = api_endpoint["headers"]
    assert isinstance(api_headers, dict)
    if (
        api_headers.get("x-weltgewebe-api-build") != commit
        or api_headers.get("x-weltgewebe-build") != commit[:8]
        or api_endpoint.get("artifact_tree") is not None
    ):
        raise SystemExit("public API receipt headers are not commit-bound")

    artifact_tree = frontend_endpoint.get("artifact_tree")
    if not isinstance(artifact_tree, dict) or set(artifact_tree) != PUBLIC_ARTIFACT_TREE_KEYS:
        raise SystemExit("public artifact-tree receipt field matrix is invalid")
    file_count = artifact_tree.get("file_count")
    if (
        artifact_tree.get("schema_version") != 1
        or not is_lower_hex(artifact_tree.get("sha256"), 64)
        or not isinstance(file_count, int)
        or isinstance(file_count, bool)
        or not 1 <= file_count <= (1 << 53) - 1
        or artifact_tree.get("compile_revision") != commit
        or artifact_tree.get("provenance") != "unattested"
        or artifact_tree.get("error") is not None
    ):
        raise SystemExit("public artifact-tree receipt is not a valid unattested declaration")
    return artifact_tree


def is_current_limited_receipt(
    payload: object,
    artifact_tree: dict[str, object],
) -> bool:
    if not isinstance(payload, dict) or set(payload) != SCHEMA6_LIMITED_KEYS:
        return False
    completed_at = parse_aware_timestamp(payload.get("completed_at"))
    return (
        payload.get("schema_version") == 6
        and payload.get("environment") == "production"
        and payload.get("commit") == commit
        and payload.get("web_artifact_sha256") is None
        and payload.get("started_at") is None
        and completed_at is not None
        and payload.get("api_commit") == commit
        and payload.get("frontend_commit") == commit
        and payload.get("observed_main_after_deploy") == commit
        and payload.get("migration_completed_at") is None
        and payload.get("lock_domain") == "weltgewebe-production-deployment-v1"
        and payload.get("lock_owner_entrypoint") == "reconciler"
        and payload.get("lock_handoff") == "public-observation"
        and payload.get("result") == "consistent_observed_unattested"
        and payload.get("deploy_invocation_id") is None
        and payload.get("evidence_boundary") == LIMITED_EVIDENCE_BOUNDARY
        and payload.get("public_verification_schema_version") == 3
        and payload.get("public_verification_status")
        == "consistency_pass_unattested"
        and payload.get("public_pass_scope")
        == "identity_and_declared_artifact_consistency"
        and payload.get("identity_verified") is True
        and payload.get("artifact_tree_declaration_verified") is True
        and payload.get("attestation_verified") is False
        and payload.get("artifact_tree_schema_version") == 1
        and payload.get("artifact_tree_sha256") == artifact_tree.get("sha256")
        and payload.get("artifact_tree_file_count") == artifact_tree.get("file_count")
        and payload.get("artifact_tree_compile_revision") == commit
        and payload.get("artifact_tree_provenance") == "unattested"
    )


def is_current_verified_receipt(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False

    result = payload.get("result")
    if result == "verified":
        expected_keys = SCHEMA5_VERIFIED_KEYS
    elif result == "verified_observed":
        expected_keys = SCHEMA5_VERIFIED_OBSERVED_KEYS
    else:
        return False
    if set(payload) != expected_keys:
        return False

    completed_at = parse_aware_timestamp(payload.get("completed_at"))
    if (
        payload.get("schema_version") != 5
        or payload.get("environment") != "production"
        or payload.get("commit") != commit
        or payload.get("lock_domain") != "weltgewebe-production-deployment-v1"
        or payload.get("api_commit") != commit
        or payload.get("frontend_commit") != commit
        or payload.get("observed_main_after_deploy") != commit
        or completed_at is None
    ):
        return False

    owner = payload.get("lock_owner_entrypoint")
    handoff = payload.get("lock_handoff")
    invocation_id = payload.get("deploy_invocation_id")
    if result == "verified":
        started_at = parse_aware_timestamp(payload.get("started_at"))
        migration_completed_at = parse_aware_timestamp(
            payload.get("migration_completed_at")
        )
        if (
            not is_lower_hex(payload.get("web_artifact_sha256"), 64)
            or started_at is None
            or migration_completed_at is None
            or not started_at <= migration_completed_at <= completed_at
        ):
            return False
        return (
            owner == "deploy-helper"
            and handoff == "direct"
            and invocation_id is None
        ) or (
            owner == "reconciler"
            and handoff == "inherited"
            and is_lower_hex(invocation_id, 64)
        )

    evidence_boundary = payload.get("evidence_boundary")
    return (
        owner == "reconciler"
        and handoff == "public-observation"
        and invocation_id is None
        and payload.get("web_artifact_sha256") is None
        and payload.get("started_at") is None
        and payload.get("migration_completed_at") is None
        and isinstance(evidence_boundary, str)
        and bool(evidence_boundary.strip())
    )


def migrate_schema4_verified_receipt(payload: object) -> dict[str, object] | None:
    if not isinstance(payload, dict):
        return None
    started_at = parse_aware_timestamp(payload.get("started_at"))
    completed_at = parse_aware_timestamp(payload.get("completed_at"))
    migration_completed_at = parse_aware_timestamp(
        payload.get("migration_completed_at")
    )
    expected_keys = {
        "schema_version",
        "environment",
        "commit",
        "web_artifact_sha256",
        "started_at",
        "completed_at",
        "api_commit",
        "frontend_commit",
        "observed_main_after_deploy",
        "migration_completed_at",
        "lock_domain",
        "lock_owner_entrypoint",
        "lock_handoff",
        "result",
    }
    if set(payload) != expected_keys:
        return None
    if (
        payload.get("schema_version") != 4
        or payload.get("environment") != "production"
        or payload.get("commit") != commit
        or not is_lower_hex(payload.get("web_artifact_sha256"), 64)
        or started_at is None
        or completed_at is None
        or payload.get("api_commit") != commit
        or payload.get("frontend_commit") != commit
        or payload.get("observed_main_after_deploy") != commit
        or migration_completed_at is None
        or payload.get("lock_domain") != "weltgewebe-production-deployment-v1"
        or payload.get("lock_owner_entrypoint") != "deploy-helper"
        or payload.get("lock_handoff") != "direct"
        or payload.get("result") != "verified"
    ):
        return None
    if not started_at <= migration_completed_at <= completed_at:
        return None
    migrated = dict(payload)
    migrated["schema_version"] = 5
    migrated["deploy_invocation_id"] = None
    return migrated


if verification_mode in {"rollback-baseline", "reuse-verified-archive"}:
    if verification_mode == "rollback-baseline":
        validate_limited_public_verification(verification)
    # Absence is not corruption. Never infer archive identity from
    # observed version labels, but let authorized successors proceed.
    if existing is None or existing.get("result") != "verified":
        raise SystemExit(0)
    if not is_current_verified_receipt(existing):
        # Validate legacy direct receipts in memory in both modes. Capture
        # and reuse must not rewrite the historical receipt.
        existing = migrate_schema4_verified_receipt(existing)
    if not is_current_verified_receipt(existing) or existing["result"] != "verified":
        raise SystemExit("retained archive lacks verified deployment receipt")
    import hashlib
    digest = existing["web_artifact_sha256"]
    root = Path(sys.argv[5])
    validate_secure_directory(root)
    archive = root / f"web-{commit}-{digest}.tar.gz"
    if not archive.exists() and not archive.is_symlink():
        archive = root / f"web-{commit}.tar.gz"
    try:
        archive.lstat()
    except FileNotFoundError:
        # Either capture no rollback promise or rebuild the authorized
        # exact target. Existing unsafe or corrupt bytes remain fatal.
        raise SystemExit(0)
    def identity(metadata):
        return (metadata.st_dev, metadata.st_ino, metadata.st_size,
                metadata.st_mode, metadata.st_uid, metadata.st_nlink,
                metadata.st_mtime_ns, metadata.st_ctime_ns)
    try:
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                    or before.st_nlink != 1 or before.st_mode & 0o022):
                raise ValueError("unsafe archive metadata")
            if (hashlib.file_digest(stream, "sha256").hexdigest() != digest
                    or identity(os.fstat(stream.fileno())) != identity(before)
                    or identity(archive.lstat()) != identity(before)):
                raise ValueError("archive bytes or identity differ")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"rollback baseline archive is invalid: {exc}") from exc
    print(json.dumps({"commit": commit, "web_artifact_sha256": digest,
                      "archive": archive.name}, sort_keys=True))
    raise SystemExit(0)

artifact_tree = validate_limited_public_verification(verification)
assert isinstance(verification, dict)
frontend = verification["frontend"]
api = verification["api"]
assert isinstance(frontend, dict)
assert isinstance(api, dict)

if is_current_verified_receipt(existing) and existing.get("result") == "verified":
    raise SystemExit(0)
if is_current_limited_receipt(existing, artifact_tree):
    raise SystemExit(0)

migrated_schema4 = migrate_schema4_verified_receipt(existing)
if migrated_schema4 is not None:
    write_secure_json(deployment_path, migrated_schema4)
    raise SystemExit(0)

payload = {
    "schema_version": 6,
    "environment": "production",
    "commit": commit,
    "web_artifact_sha256": None,
    "started_at": None,
    "completed_at": verification.get("verified_at"),
    "api_commit": api.get("commit"),
    "frontend_commit": frontend.get("commit"),
    "observed_main_after_deploy": commit,
    "migration_completed_at": None,
    "lock_domain": "weltgewebe-production-deployment-v1",
    "lock_owner_entrypoint": "reconciler",
    "lock_handoff": "public-observation",
    "result": "consistent_observed_unattested",
    "deploy_invocation_id": None,
    "evidence_boundary": LIMITED_EVIDENCE_BOUNDARY,
    "public_verification_schema_version": verification.get("schema_version"),
    "public_verification_status": verification.get("status"),
    "public_pass_scope": verification.get("pass_scope"),
    "identity_verified": verification.get("identity_verified"),
    "artifact_tree_declaration_verified": verification.get(
        "artifact_tree_declaration_verified"
    ),
    "attestation_verified": verification.get("attestation_verified"),
    "artifact_tree_schema_version": artifact_tree.get("schema_version"),
    "artifact_tree_sha256": artifact_tree.get("sha256"),
    "artifact_tree_file_count": artifact_tree.get("file_count"),
    "artifact_tree_compile_revision": artifact_tree.get("compile_revision"),
    "artifact_tree_provenance": artifact_tree.get("provenance"),
}
write_secure_json(deployment_path, payload)
PY
  [[ "$verification_mode" == "rollback-baseline" || "$verification_mode" == "reuse-verified-archive" ]] && return 0

  ln -sfn "receipts/$receipt_commit.json" "$STATE_ROOT/current.json"

  local candidate_release="$RELEASE_ROOT/$receipt_commit"
  if [[ -e "$candidate_release" ]]; then
    [[ -d "$candidate_release" && ! -L "$candidate_release" ]] ||
      fail "observed release path is unsafe: $candidate_release"
    local release_root_real
    local candidate_real
    local candidate_head
    release_root_real="$(realpath "$RELEASE_ROOT")"
    candidate_real="$(realpath "$candidate_release")"
    case "$candidate_real" in
      "$release_root_real"/*) ;;
      *) fail "observed release escaped the release root" ;;
    esac
    [[ "$(stat --format=%u "$candidate_real")" == "0" ]] ||
      fail "observed release is not root-owned"
    local candidate_mode
    candidate_mode="$(stat --format=%a "$candidate_real")"
    (((8#$candidate_mode & 022) == 0)) ||
      fail "observed release is group- or world-writable"
    candidate_head="$(git -C "$candidate_real" rev-parse HEAD)"
    [[ "$candidate_head" == "$receipt_commit" ]] ||
      fail "observed release does not match the public commit"
    if [[ -L "$STATE_ROOT/current-release" ]]; then
      local previous_release
      previous_release="$(readlink -f "$STATE_ROOT/current-release")" ||
        fail "current release marker is broken"
      case "$previous_release" in
        "$release_root_real"/*)
          if [[ "$previous_release" != "$candidate_real" ]]; then
            ln -sfn "$previous_release" "$STATE_ROOT/previous-release"
          fi
          ;;
        *) fail "current release marker escapes release root" ;;
      esac
    fi
    ln -sfn "$candidate_real" "$STATE_ROOT/current-release"
  fi
}

# Bind the previous release before modifying the new one. Legacy deployments
# need no synthetic last-verified record: their real helper receipt plus
# fresh complete readback and the retained exact archive are sufficient.
capture_verified_rollback_baseline() {
  local marker="$STATE_ROOT/current-release"
  local release root base mode style_sha dark_sha runtime_identity image source proof
  if [[ ! -e "$marker" && ! -L "$marker" ]]; then
    return 0 # first deployment has no previous application release
  fi
  [[ -L "$marker" ]] || return 1
  root="$(realpath -e -- "$RELEASE_ROOT")" || return 1
  release="$(realpath -e -- "$marker")" || return 1
  base="${release##*/}"
  [[ "${release%/*}" == "$root" && "$base" =~ ^[0-9a-f]{40}$ &&
    -d "$release" && ! -L "$release" ]] || return 1
  [[ "$base" != "$target_commit" ]] || return 0
  [[ "$(stat --format=%u "$release")" == 0 ]] || return 1
  mode="$(stat --format=%a "$release")" || return 1
  (((8#$mode & 022) == 0)) || return 1
  [[ "$(git -C "$release" rev-parse HEAD)" == "$base" ]] || return 1
  local rc
  if git -C "$release" diff --quiet --no-ext-diff --ignore-submodules --; then
    :
  else
    rc=$?
    ((rc == 1)) || return 1
    echo "production_rollback_baseline=unavailable reason=previous_release_dirty" >&2
    return 0
  fi
  if git -C "$release" diff --cached --quiet --no-ext-diff --ignore-submodules --; then
    :
  else
    rc=$?
    ((rc == 1)) || return 1
    echo "production_rollback_baseline=unavailable reason=previous_release_dirty" >&2
    return 0
  fi
  if git -C "$SOURCE_CHECKOUT" merge-base --is-ancestor "$base" "$target_commit"; then
    :
  else
    rc=$?
    ((rc == 1)) || return 1
    echo "production_rollback_baseline=unavailable reason=previous_release_not_ancestor" >&2
    return 0
  fi
  style_sha="$(git -C "$SOURCE_CHECKOUT" show "$base:map-style/style-germany.json" | sha256sum | awk '{print $1}')" || return 1
  dark_sha="$(git -C "$SOURCE_CHECKOUT" show "$base:map-style/style-germany-dark.json" | sha256sum | awk '{print $1}')" || return 1
  runtime_identity="$(
    run_ops_python "$AUTHORIZER" "$SOURCE_CHECKOUT" "$base" << 'PY_ROLLBACK_LOCK'
import runpy
import sys
from pathlib import Path
reader = runpy.run_path(sys.argv[1])["read_locked_image_identity"]
lock = reader(Path(sys.argv[2]), sys.argv[3])
print(lock["image_repository"] + "@" + lock["image_digest"], lock["source_commit"])
PY_ROLLBACK_LOCK
  )" || return 1
  read -r image source <<< "$runtime_identity"
  proof="$RECEIPT_ROOT/rollback-observed-$base.json"
  # A degraded previous release is not a verified rollback baseline.
  # Do not make its health a prerequisite for an authorized roll-forward.
  if ! "$LIVE_VERIFIER" --expected-commit "$base" --frontend-url "$FRONTEND_URL" \
    --api-url "$API_URL" --output "$proof" >&2 ||
    ! verify_public_germany_basemap_delivery "$base" "$style_sha" "$dark_sha" \
      "$expected_germany_artifact_size" "$expected_germany_range_sha" ||
    ! verify_public_schauwerk_runtime "$image" "$source"; then
    echo "production_rollback_baseline=unavailable reason=previous_public_readback_failed" >&2
    return 0
  fi
  # The validation-only branch never rewrites either historical receipt.
  local baseline
  baseline="$(repair_observed_deployment_state "$proof" rollback-baseline "$base")" || return 1
  if [[ -z "$baseline" ]]; then
    echo "production_rollback_baseline=unavailable reason=missing_verified_archive_evidence" >&2
    return 0
  fi
  rollback_compose_runtime capture "$baseline" || return 1
}

# Use the existing Compose project and previous release, not its full deploy
# wrapper (which can build, migrate and restart unrelated services).
rollback_compose_runtime() {
  run_ops_python "$1" "$2" "$target_commit" "$SOURCE_CHECKOUT" "$RELEASE_ROOT" \
    "$RUNTIME_ENV" "$ARTIFACT_ROOT" "$ARCHIVE_VALIDATOR" "$AUTHORIZER" << 'PY_ROLLBACK_RUNTIME'
import fcntl
import hashlib
import json
import os
import re
import runpy
import secrets
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

mode, raw, target, checkout, releases, runtime_env, artifacts, validator, authorizer = sys.argv[1:]
base = json.loads(raw)
commit = base["commit"]
apps = ("api", "ollama", "search-worker", "schaubild", "caddy")
data = ("db", "nats")
services = apps + data
hex40 = re.compile(r"[0-9a-f]{40}")
hex64 = re.compile(r"[0-9a-f]{64}")
image_id = re.compile(r"sha256:[0-9a-f]{64}")
proof_scope = "synthetic_circle_session_migration_compatibility"
proof_path = "scripts/ops/backend_version_switch_proof.py"

def require(value, message):
    if not value:
        raise ValueError(message)

def run(args, *, env=None, input=None, cwd=None, timeout=30):
    result = subprocess.run(args, env=env, input=input, cwd=cwd,
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # Compose may include environment values in diagnostics.
        raise ValueError(f"{args[0]} operation failed (exit {result.returncode})")
    return result.stdout.strip()

def git(*args):
    return run(["git", "--no-replace-objects", "-C", checkout, *args])

def docker(*args):
    return run(["docker", *args])

def trusted(path, directory=False):
    path = Path(path)
    meta = path.lstat()
    require((stat.S_ISDIR(meta.st_mode) if directory else stat.S_ISREG(meta.st_mode))
            and meta.st_uid == 0 and not meta.st_mode & 0o022,
            "unsafe rollback source metadata")
    return path

def snapshot(allow_missing=False):
    result = {}
    for service in services:
        ids = docker("ps", "--filter", "label=com.docker.compose.project=weltgewebe",
                     "--filter", f"label=com.docker.compose.service={service}",
                     "--format", "{{.ID}}").splitlines()
        if allow_missing and service in apps and not ids:
            result[service] = None
            continue
        require(len(ids) == 1, "rollback service identity is ambiguous")
        fields = docker("inspect", "--format",
            '{{json .Id}} {{json .Image}} {{json .Config.Image}} '
            '{{json (index .Config.Labels "com.docker.compose.config-hash")}}',
            ids[0])
        decoder = json.JSONDecoder()
        values = []
        while fields:
            item, end = decoder.raw_decode(fields)
            values.append(item)
            fields = fields[end:].lstrip()
        require(len(values) == 4, "rollback service identity fields differ")
        cid, iid, ref, digest = values
        require(hex64.fullmatch(cid) and image_id.fullmatch(iid)
                and isinstance(ref, str) and ref
                and hex64.fullmatch(digest), "rollback service identity is invalid")
        result[service] = {"container": cid, "image": iid, "reference": ref,
                           "config_hash": digest}
    return result

def verify_archive():
    root = trusted(artifacts, True)
    digest = base["web_artifact_sha256"]
    require(hex64.fullmatch(digest), "invalid rollback archive digest")
    name = base["archive"]
    require(name in {f"web-{commit}.tar.gz", f"web-{commit}-{digest}.tar.gz"},
            "invalid rollback archive name")
    archive = trusted(root / name)
    require(archive.stat().st_nlink == 1, "unsafe rollback archive link count")
    with archive.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest,
                "rollback archive changed")
    run([validator, str(archive)])
    build = trusted(release / "apps/web/build", True)
    found = set()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            parts = Path(member.name).parts
            require(parts and parts[0] == "build" and ".." not in parts,
                    "rollback archive member escaped web root")
            path = build.joinpath(*parts[1:])
            if member.isdir():
                trusted(path, True)
            else:
                require(member.isfile(), "rollback archive member is not regular")
                trusted(path)
                require(path.stat().st_nlink == 1, "unsafe rollback web file")
                with path.open("rb") as actual, bundle.extractfile(member) as expected:
                    require(hashlib.file_digest(actual, "sha256").digest()
                            == hashlib.file_digest(expected, "sha256").digest(),
                            "rollback web tree differs from retained archive")
                found.add(path.relative_to(build))
    for directory, subdirs, files in os.walk(build, followlinks=False):
        for name in subdirs:
            trusted(Path(directory) / name, True)
        for name in files:
            path = trusted(Path(directory) / name)
            require(path.relative_to(build) in found, "rollback web tree has extra files")

def compatibility_binding(proof, runtime):
    return (isinstance(proof, dict)
            and set(proof) == {"target_commit", "base_image", "target_image", "scope"}
            and proof["target_commit"] == target
            and proof["scope"] == proof_scope
            and isinstance(proof["target_image"], str)
            and image_id.fullmatch(proof["target_image"]) is not None
            and proof["base_image"] == runtime["api"]["image"] == runtime["search-worker"]["image"]
            and proof["target_image"] != proof["base_image"])


def cleanup_compatibility_resources(run_id):
    # The proof uses a disposable internal network and synthetic data only.
    # A timeout must not remove any other Compose project or production data.
    label = "label=org.heimgewebe.commonthing.backend-compat=" + run_id
    for kind in ("container", "network", "volume"):
        args = (kind, "ls", "--quiet", "--filter", label)
        if kind == "container":
            args = (*args, "--all")
        ids = docker(*args).splitlines()
        if ids:
            docker(kind, "rm", *(["--force", "--volumes"] if kind == "container" else []), *ids)
        require(not docker(*args), "disposable backend proof cleanup incomplete")


def build_and_prove_backend(current, release, proof_source):
    old_id = current["api"]["image"]
    require(old_id == current["search-worker"]["image"],
            "healthy API and worker do not share one image")
    with tempfile.TemporaryDirectory(prefix="weltgewebe-backend-proof-", dir=artifacts) as directory:
        work = Path(directory)
        archive = work / "source.tar"
        iidfile = work / "api.iid"
        # Build once from the exact reviewed Git tree, never from the runtime
        # checkout with its environment, web build, or mounted application data.
        run(["git", "--no-replace-objects", "-C", checkout, "archive",
             "--format=tar", "--output=" + str(archive), target], timeout=120)
        timestamp = git("show", "-s", "--format=%cI", target)
        with archive.open("rb") as stream, (work / "build.log").open("wb") as log:
            result = subprocess.run([
                "docker", "build", "--file", "apps/api/Dockerfile",
                "--build-arg", "GIT_COMMIT_SHA=" + target,
                "--build-arg", "BUILD_TIMESTAMP=" + timestamp,
                "--label", "org.opencontainers.image.revision=" + target,
                "--tag", "weltgewebe-api:" + target,
                "--iidfile", str(iidfile), "-",
            ], stdin=stream, stdout=log, stderr=subprocess.STDOUT, timeout=3600)
        require(result.returncode == 0, "exact backend build failed")
        new_id = iidfile.read_text().strip()
        require(image_id.fullmatch(new_id) and old_id != new_id
                and docker("image", "inspect", "--format", "{{.Id}}", new_id) == new_id,
                "backend build did not return one distinct local image")
        run_id = secrets.token_hex(16)
        # Run the already trusted baseline's existing proof, not a test from
        # the candidate. Do not pass runtime environment values or credentials.
        proof_env = {
            "PATH": os.environ["PATH"], "HOME": str(work), "TMPDIR": str(work),
            "DOCKER_CONFIG": os.environ["DOCKER_CONFIG"],
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "WELTGEWEBE_BACKEND_COMPAT_PROOF": "1",
            "WELTGEWEBE_COMPAT_ENGINE": "docker",
            "WELTGEWEBE_COMPAT_RUN_ID": run_id,
            "WELTGEWEBE_COMPAT_BASE_COMMIT": commit,
            "WELTGEWEBE_COMPAT_TARGET_COMMIT": target,
            "WELTGEWEBE_COMPAT_BASE_IMAGE": old_id,
            "WELTGEWEBE_COMPAT_TARGET_IMAGE": new_id,
        }
        try:
            process = subprocess.Popen(
                [sys.executable, "-I", "-B", str(proof_source),
                 "BackendVersionSwitchProofTests"],
                cwd=release, env=proof_env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, start_new_session=True,
            )
            try:
                output, _ = process.communicate(timeout=900)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise ValueError("isolated backend version switch timed out")
            marker = (f"backend_oci_version_switch=pass base={commit} target={target}"
                      f" base_image={old_id} target_image={new_id} scope={proof_scope}")
            require(process.returncode == 0 and output.splitlines().count(marker) == 1,
                    "exact backend version switch failed")
        finally:
            cleanup_compatibility_resources(run_id)
        require(snapshot() == current, "live baseline changed during isolated backend proof")
        print(marker, file=sys.stderr)
        return {"target_commit": target, "base_image": old_id,
                "target_image": new_id, "scope": proof_scope}


try:
    require(mode in {"capture", "restore"} and hex40.fullmatch(commit)
            and hex40.fullmatch(target) and commit != target, "invalid rollback request")
    git("merge-base", "--is-ancestor", commit, target)
    def compatible_edge_compose():
        changed = git("diff", "--name-only", "--no-ext-diff", "--no-renames",
                      "--ignore-submodules=none", commit, target, "--", "infra/compose")
        if not changed:
            return True
        if changed != "infra/compose/compose.vps.override.yml":
            return False
        # The first rollout adds a dedicated Forgejo frontdoor socket only.
        # Compare native normalized models, not indentation or a path-level
        # assumption. No host environment file is resolved or printed.
        names = ("compose.prod.yml", "compose.vps.override.yml")
        mount = {"type": "bind", "source": "/var/lib/forgejo-course/frontdoor",
                 "target": "/run/forgejo-frontdoor", "read_only": True,
                 "bind": {"create_host_path": True}}
        try:
            with tempfile.TemporaryDirectory(prefix="weltgewebe-edge-model-") as raw_dir:
                directory = Path(raw_dir)
                models = []
                for revision in (commit, target):
                    for name in names:
                        path = "infra/compose/" + name
                        require(git("ls-tree", revision, "--", path).startswith("100644 blob "),
                                "unsafe Compose model source")
                        (directory / name).write_text(git("show", f"{revision}:{path}") + "\n")
                    models.append(json.loads(run([
                        "docker", "compose", "-p", "weltgewebe-edge-model",
                        "-f", str(directory / names[0]), "-f", str(directory / names[1]),
                        "config", "--no-interpolate", "--no-env-resolution",
                        "--no-path-resolution", "--format", "json",
                    ], cwd=directory)))
            before, after = models
            old_edge = before["services"].pop("caddy")
            new_edge = after["services"].pop("caddy")
            old_volumes = old_edge.pop("volumes", [])
            new_volumes = new_edge.pop("volumes", [])
            return (before == after and old_edge == new_edge
                    and mount not in old_volumes and new_volumes.count(mount) == 1
                    and [item for item in new_volumes if item != mount] == old_volumes)
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                subprocess.SubprocessError):
            return False

    # Ordinary unchanged-input rollbacks keep the existing path. For a narrow
    # backend source change, require an actual A -> B -> A proof using the
    # live old image and the exact local image that will be deployed.
    # This does not grant standing backend authorization or permit migrations.
    backend_inputs = (
        "apps/api", "Cargo.toml", "Cargo.lock", ".cargo", ".dockerignore",
        "configs", "contracts", "policies", "toolchain.versions.yml",
        "scripts/dev/generate-demo-data.sh", "scripts/dev/bootstrap-first-account.sh",
        "scripts/ops/search-worker-loop.sh", "scripts/weltgewebe-up",
    )
    migration_path = "apps/api/migrations"
    has_migrations = all(
        git("ls-tree", revision, "--", migration_path).startswith("040000 tree ")
        for revision in (commit, target)
    )
    backend_changes = git(
        "diff", "--name-only", "--no-ext-diff", "--no-renames",
        "--ignore-submodules=none", commit, target, "--", *backend_inputs,
    ).splitlines()
    compatible_inputs = has_migrations and not backend_changes and compatible_edge_compose()
    narrow_backend_change = (has_migrations and bool(backend_changes)
        and all(path.startswith(("apps/api/src/", "apps/api/tests/")) or path in
                {"Cargo.toml", "Cargo.lock", "apps/api/Cargo.toml"}
                for path in backend_changes))
    backend_proof = False
    if narrow_backend_change:
        projection = runpy.run_path(authorizer)["inspect_standing_release_source"](
            Path(checkout), commit, target)
        backend_proof = (not projection["exceptional_boundaries"]
            and projection["base_schaubild_image_digest"] == projection["target_schaubild_image_digest"])
        if backend_proof and mode == "capture":
            # The first rollout that installs protocol 2 remains explicitly
            # approved. Only later releases can reuse this trusted proof.
            proof_tree = git("ls-tree", commit, "--", proof_path)
            overlay_tree = git("ls-tree", target, "--", "infra/compose/compose.api-image.override.yml")
            backend_proof = (proof_tree.startswith("100644 blob ")
                and overlay_tree.startswith("100644 blob ")
                and "BACKEND_VERSION_SWITCH_PROOF_PROTOCOL = 2" in
                    git("show", f"{commit}:{proof_path}").splitlines())
        elif backend_proof:
            backend_proof = compatibility_binding(base.get("backend_compatibility"), base["runtime"])
    if not (compatible_inputs or backend_proof):
        if mode == "capture":
            # Preserve the verified web evidence without claiming runtime
            # rollback authority for an exceptional release.
            print(json.dumps(base, sort_keys=True))
            raise SystemExit(0)
        raise ValueError("backend inputs differ; refusing automatic rollback")
    release = trusted(trusted(releases, True) / commit, True)
    require(run(["git", "-C", str(release), "rev-parse", "HEAD"]) == commit,
            "rollback release identity differs")
    run(["git", "-C", str(release), "diff", "--quiet", "--no-ext-diff",
         "--ignore-submodules", "--"])
    run(["git", "-C", str(release), "diff", "--cached", "--quiet",
         "--no-ext-diff", "--ignore-submodules", "--"])
    trusted(runtime_env)
    # Share the existing weltgewebe-up native Compose lock. The production
    # lock remains held by the reconciler for the complete transaction.
    compose_lock = os.environ.get("WELTGEWEBE_DEPLOY_LOCK_FILE",
                                  "/run/lock/weltgewebe-weltgewebe.deploy.lock")
    fd = os.open(compose_lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    meta = os.fstat(fd)
    require(stat.S_ISREG(meta.st_mode) and meta.st_uid == 0
            and meta.st_nlink == 1 and not meta.st_mode & 0o022,
            "unsafe Compose deployment lock")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for name in ("apps", "apps/web", "infra", "infra/compose",
                 "infra/schauwerk-editor", "scripts", "scripts/ops"):
        trusted(release / name, True)
    verify_archive()
    lock = json.loads(trusted(release / "infra/schauwerk-editor/release-lock.json").read_text())
    require(lock["image_repository"] == "ghcr.io/heimgewebe/schauwerk-schaubild"
            and image_id.fullmatch(lock["image_digest"]), "invalid rollback renderer lock")
    env = os.environ.copy()
    env.update(REPO_DIR=str(release), COMPOSE_PROJECT_NAME="weltgewebe",
               WELTGEWEBE_ENV_FILE=runtime_env, GIT_COMMIT_SHA=commit,
               BUILD_TIMESTAMP=git("show", "-s", "--format=%cI", commit),
               WELTGEWEBE_API_STARTUP_MIGRATIONS="verify-applied",
               SCHAUWERK_SCHAUBILD_IMAGE=lock["image_repository"]+"@"+lock["image_digest"])
    resolver = trusted(release / "scripts/ops/resolve_vps_public_bind.py")
    for family, key in (("ipv4", "CADDY_BIND"), ("ipv6", "CADDY_IPV6_BIND")):
        if not env.get(key):
            address = run([sys.executable, "-I", str(resolver), "--family", family])
            require(family != "ipv4" or bool(address), "rollback IPv4 binding could not be resolved")
            env[key] = address or "127.0.0.1"
    files = [str(trusted(release / "infra/compose" / name))
             for name in ("compose.prod.yml", "compose.vps.override.yml")]
    compose = ["docker", "compose", "--env-file", runtime_env, "-p", "weltgewebe",
               "-f", files[0], "-f", files[1]]
    exact_mode = False
    def projected_hashes(api_id):
        # Hash the resolved model in memory, including the actual API
        # namespace; never write or print resolved env_file values.
        overlay = json.dumps({"services": {
            service: {"network_mode": "container:" + api_id}
            for service in ("ollama", "search-worker")}})
        model = run([*compose, "-f", "-", "config", "--format", "json"],
                    input=overlay, env=env, cwd=release)
        if exact_mode:
            model_services = json.loads(model)["services"]
            require(all(model_services[s]["image"] == api["image"]
                        and model_services[s].get("pull_policy") == "never"
                        for s in ("api", "search-worker")),
                    "rollback exact API image projection differs")
        hashes = dict(line.split() for line in run(
            ["docker", "compose", "-p", "weltgewebe", "-f", "-", "config",
             "--no-interpolate", "--hash", "*"], input=model, env=env,
            cwd=release).splitlines())
        require(set(hashes) == set(services)
                and all(hex64.fullmatch(v) for v in hashes.values()),
                "rollback Compose service matrix differs")
        return hashes

    def matches(snapshot_value, expected):
        if any(snapshot_value[s] is None for s in services):
            return False
        hashes = projected_hashes(snapshot_value["api"]["container"])
        return all(snapshot_value[s]["image"] == expected[s]["image"]
                   and snapshot_value[s]["reference"] == expected[s]["reference"]
                   and snapshot_value[s]["config_hash"] == hashes[s]
                   for s in services)

    current = snapshot(allow_missing=True)
    # The normal deploy uses git rev-parse --short, whose length can vary
    # (and can change as new objects arrive). Preserve the actual prior
    # API image tag rather than inventing a new abbreviation at rollback.
    version_source = current if mode == "capture" else base["runtime"]
    api = version_source["api"]
    worker = version_source["search-worker"]
    tag = re.fullmatch(r"weltgewebe-api:([0-9a-f]{4,40})",
                       api["reference"]) if api is not None else None
    exact_mode = (api is not None and worker is not None
                  and image_id.fullmatch(api["reference"]) is not None
                  and api["reference"] == api["image"] == worker["reference"] == worker["image"])
    version = None
    if exact_mode:
        if mode == "capture":
            # The exact image reference no longer encodes the Git abbreviation.
            # Read only the non-secret build marker from the live Caddy container.
            caddy = current["caddy"]
            if caddy is not None:
                marker = docker("inspect", "--format",
                    '{{range .Config.Env}}{{if eq (index (split . "=") 0) "WELTGEWEBE_BUILD"}}{{println .}}{{end}}{{end}}',
                    caddy["container"])
                match = re.fullmatch(r"WELTGEWEBE_BUILD=([0-9a-f]{4,40})", marker)
                if match is not None:
                    version = match.group(1)
        else:
            version = base.get("api_version")
    elif tag is not None and worker is not None and worker["reference"] == api["reference"]:
        version = tag.group(1)
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{4,40}", version)
            or not commit.startswith(version) or (not exact_mode and "api_version" in base)):
        if mode == "capture":
            require(not backend_proof, "backend proof requires an exact healthy API/worker baseline")
            print("production_rollback_baseline=web_only reason=live_api_version_drift", file=sys.stderr)
            print(json.dumps(base, sort_keys=True))
            raise SystemExit(0)
        raise ValueError("rollback API version identity differs")
    if exact_mode:
        # Reuse the native overlay of the retained source revision. Its
        # resolved service identities are checked alongside the config hashes.
        overlay = trusted(release / "infra/compose/compose.api-image.override.yml")
        compose += ["-f", str(overlay)]
        env["WELTGEWEBE_API_IMAGE_ID"] = api["image"]
    env.update(API_VERSION=version, WELTGEWEBE_BUILD=version)
    if mode == "capture":
        if not matches(current, current):
            # Source/archive trust was already checked. A missing application
            # container or configuration drift removes the runtime rollback
            # promise, not the existing authorized roll-forward path.
            require(not backend_proof, "backend proof requires a matching live runtime model")
            print("production_rollback_baseline=web_only reason=live_runtime_drift", file=sys.stderr)
            print(json.dumps(base, sort_keys=True))
            raise SystemExit(0)
        for service in services:
            if docker("image", "inspect", "--format", "{{.Id}}",
                      current[service]["reference"]) != current[service]["image"]:
                require(not backend_proof, "backend proof requires retained baseline images")
                print("production_rollback_baseline=web_only reason=live_image_reference_drift", file=sys.stderr)
                print(json.dumps(base, sort_keys=True))
                raise SystemExit(0)
        # Retain the mutable local Caddy image even after the next build
        # reuses its default tag. This one native tag is replaced by the
        # following distinct release, not an accumulating archive of images.
        if current["caddy"]["reference"] not in {"weltgewebe-caddy", "weltgewebe-caddy:latest"}:
            require(not backend_proof, "backend proof requires a restorable Caddy image")
            print("production_rollback_baseline=web_only reason=unexpected_caddy_reference", file=sys.stderr)
            print(json.dumps(base, sort_keys=True))
            raise SystemExit(0)
        if backend_proof:
            for directory in ("scripts", "scripts/ops"):
                trusted(release / directory, True)
            proof_source = trusted(release / proof_path)
            require(proof_source.stat().st_nlink == 1, "unsafe backend proof source")
            require(run(["git", "-C", str(release), "hash-object", "--no-filters", str(proof_source)])
                    == git("rev-parse", f"{commit}:{proof_path}"),
                    "trusted backend proof differs from baseline Git object")
            base["backend_compatibility"] = build_and_prove_backend(current, release, proof_source)
        docker("image", "tag", current["caddy"]["image"], "weltgewebe-caddy:rollback")
        base["runtime"] = current
        if exact_mode:
            base["api_version"] = version
        print(json.dumps(base, sort_keys=True))
    else:
        expected = base["runtime"]
        require(set(expected) == set(services), "rollback runtime evidence is incomplete")
        for service in services:
            item = expected[service]
            require(set(item) == {"container", "image", "reference", "config_hash"}
                    and hex64.fullmatch(item["container"]) and image_id.fullmatch(item["image"])
                    and hex64.fullmatch(item["config_hash"]), "invalid rollback runtime record")
        require(projected_hashes(expected["api"]["container"])
                == {s: expected[s]["config_hash"] for s in services},
                "rollback configuration changed since capture")
        require(all(current[s] == expected[s] for s in data),
                "database or message-bus container changed; refusing automatic rollback")
        restore_apps = apps
        if backend_proof:
            require(current["schaubild"] == expected["schaubild"],
                    "independent renderer changed; refusing automatic backend rollback")
            restore_apps = tuple(s for s in apps if s != "schaubild")
            proof = base["backend_compatibility"]
            require(all(current[s] is None or current[s]["image"] in
                        {proof["base_image"], proof["target_image"]}
                        for s in ("api", "search-worker")),
                    "runtime backend image was not part of the compatibility proof")
        for service in services:
            require(docker("image", "inspect", "--format", "{{.Id}}",
                           expected[service]["image"]) == expected[service]["image"],
                    "retained rollback image is unavailable")
        if not matches(current, expected):
            # The original immutable tags are kept; only the project's local
            # Caddy tag can be restored to its captured, retained image.
            for service in services:
                item = expected[service]
                reference = item["reference"]
                if service == "caddy" and reference in {"weltgewebe-caddy", "weltgewebe-caddy:latest"}:
                    require(docker("image", "inspect", "--format", "{{.Id}}",
                                   "weltgewebe-caddy:rollback") == item["image"],
                            "retained Caddy rollback tag differs")
                    docker("image", "tag", item["image"], reference)
                require(docker("image", "inspect", "--format", "{{.Id}}", reference)
                        == item["image"], "rollback image reference changed")
            run([*compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never",
                 "--force-recreate", "--wait", "--wait-timeout", "120", *restore_apps],
                env=env, cwd=release, timeout=180)
        restored = snapshot()
        require(all(restored[s] == expected[s] for s in data),
                "data service identity changed during rollback")
        if backend_proof:
            require(restored["schaubild"] == expected["schaubild"],
                    "independent renderer identity changed during backend rollback")
        require(projected_hashes(expected["api"]["container"])
                == {s: expected[s]["config_hash"] for s in services},
                "rollback configuration changed during restoration")
        require(matches(restored, expected), "restored application identity differs")
        print("rollback_compose_runtime=verified")
except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
    # Do not echo arbitrary subprocess/config/parser content into the journal.
    print("rollback Compose operation refused: " +
          (str(exc) if type(exc) is ValueError and not isinstance(exc, json.JSONDecodeError)
           else type(exc).__name__), file=sys.stderr)
    raise SystemExit(1)
PY_ROLLBACK_RUNTIME
}

load_target_readback_expectations() {
  # Schaubild is a separately versioned native runtime served by this edge.
  # A same-commit no-op therefore needs the exact reviewed OCI digest from this
  # repository commit plus live runtime/public-manifest readback.
  schauwerk_runtime_lock_json="$(
    git -C "$SOURCE_CHECKOUT" show "$target_commit:infra/schauwerk-editor/release-lock.json"
  )" || fail "target commit is missing the Schaubild runtime lock"
  IFS=$'\t' read -r expected_schauwerk_image_ref expected_schauwerk_source_commit <<< "$(
    SCHAUWERK_RUNTIME_LOCK_JSON="$schauwerk_runtime_lock_json" run_ops_python << 'PY_SCHAUWERK_RUNTIME_LOCK'
import json
import os
import re

try:
    payload = json.loads(os.environ["SCHAUWERK_RUNTIME_LOCK_JSON"])
except (KeyError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid Schaubild runtime lock JSON: {exc}")
expected_keys = {
    "schema_version",
    "source_repository",
    "source_commit",
    "image_repository",
    "image_digest",
    "public_base_path",
}
if not isinstance(payload, dict) or set(payload) != expected_keys:
    raise SystemExit("Schaubild runtime lock field matrix is invalid")
if payload.get("schema_version") != "weltgewebe-schauwerk-runtime-lock.v1":
    raise SystemExit("Schaubild runtime lock schema is invalid")
if payload.get("source_repository") != "heimgewebe/schauwerk":
    raise SystemExit("Schaubild runtime lock repository is invalid")
if payload.get("image_repository") != "ghcr.io/heimgewebe/schauwerk-schaubild":
    raise SystemExit("Schaubild runtime image repository is invalid")
if payload.get("public_base_path") != "/schaubild":
    raise SystemExit("Schaubild runtime public base path is invalid")
source_commit = payload.get("source_commit")
image_digest = payload.get("image_digest")
if not isinstance(source_commit, str) or re.fullmatch(r"[0-9a-f]{40}", source_commit) is None:
    raise SystemExit("Schaubild source commit is invalid")
if not isinstance(image_digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest) is None:
    raise SystemExit("Schaubild image digest is invalid")
print(
    f"ghcr.io/heimgewebe/schauwerk-schaubild@{image_digest}\t{source_commit}"
)
PY_SCHAUWERK_RUNTIME_LOCK
  )" || fail "target Schaubild runtime lock is invalid"
  [[ "$expected_schauwerk_image_ref" =~ ^ghcr\.io/heimgewebe/schauwerk-schaubild@sha256:[0-9a-f]{64}$ ]] ||
    fail "target Schaubild image reference is invalid"
  [[ "$expected_schauwerk_source_commit" =~ ^[0-9a-f]{40}$ ]] ||
    fail "target Schaubild source commit is invalid"
  python3 -I "$AUTHORIZER" --commit "$target_commit" \
    --image-digest "${expected_schauwerk_image_ref##*@}" ||
    fail "target OCI digest is not authorized by the production HOLD release"

  # Nationwide Germany is the production sovereign contract. Bind the no-op
  # decision to the exact Germany style in this commit before public readback.
  for germany_style in map-style/style-germany.json map-style/style-germany-dark.json; do
    git -C "$SOURCE_CHECKOUT" cat-file -e "$target_commit:$germany_style" ||
      fail "target commit is missing required nationwide Germany style: $germany_style"
  done
  expected_germany_style_sha="$(
    git -C "$SOURCE_CHECKOUT" show "$target_commit:map-style/style-germany.json" |
      sha256sum | awk '{print $1}'
  )" || return 1
  [[ "$expected_germany_style_sha" =~ ^[0-9a-f]{64}$ ]] ||
    fail "target nationwide Germany style hash is invalid"
  expected_germany_dark_style_sha="$(
    git -C "$SOURCE_CHECKOUT" show "$target_commit:map-style/style-germany-dark.json" |
      sha256sum | awk '{print $1}'
  )" || return 1
  [[ "$expected_germany_dark_style_sha" =~ ^[0-9a-f]{64}$ ]] ||
    fail "target nationwide Germany dark style hash is invalid"

  # The public build label alone is insufficient: the local data aliases that
  # serve nationwide Germany must also be intact before any same-commit no-op.
  germany_basemap_root="$SOURCE_CHECKOUT/build/basemap"
  [[ -d "$germany_basemap_root" && ! -L "$germany_basemap_root" ]] ||
    fail "nationwide Germany basemap artifact root is missing or unsafe"
  germany_basemap_real="$(realpath -e "$germany_basemap_root")" ||
    fail "nationwide Germany basemap artifact root cannot be resolved"
  source_real="$(realpath -e "$SOURCE_CHECKOUT")" || fail "source checkout cannot be resolved"
  [[ "$germany_basemap_real" == "$source_real/build/basemap" ]] ||
    fail "nationwide Germany basemap artifact root escaped the production checkout"
  [[ "$(stat --format=%u "$germany_basemap_real")" == "0" ]] ||
    fail "nationwide Germany basemap artifact root is not root-owned"
  germany_basemap_mode="$(stat --format=%a "$germany_basemap_real")"
  (((8#$germany_basemap_mode & 022) == 0)) ||
    fail "nationwide Germany basemap artifact root is group- or world-writable"
  germany_artifact_target=""
  for germany_alias in basemap-germany.pmtiles basemap-germany.meta.json; do
    germany_path="$germany_basemap_real/$germany_alias"
    [[ -e "$germany_path" || -L "$germany_path" ]] ||
      fail "required nationwide Germany basemap alias is missing: $germany_alias"
    germany_target="$(realpath -e "$germany_path")" ||
      fail "required nationwide Germany basemap alias is broken: $germany_alias"
    case "$germany_target" in
      "$germany_basemap_real"/*) ;;
      *) fail "nationwide Germany basemap alias escapes canonical data root: $germany_alias" ;;
    esac
    [[ -f "$germany_target" && -s "$germany_target" ]] ||
      fail "nationwide Germany basemap alias is not a non-empty regular file: $germany_alias"
    [[ "$(stat --format=%u "$germany_target")" == "0" ]] ||
      fail "nationwide Germany basemap target is not root-owned: $germany_alias"
    germany_target_mode="$(stat --format=%a "$germany_target")"
    (((8#$germany_target_mode & 022) == 0)) ||
      fail "nationwide Germany basemap target is group- or world-writable: $germany_alias"
    if [[ "$germany_alias" == "basemap-germany.pmtiles" ]]; then
      germany_artifact_target="$germany_target"
    fi
  done
  [[ -n "$germany_artifact_target" ]] ||
    fail "nationwide Germany PMTiles target was not selected"
  expected_germany_artifact_size="$(stat --format=%s "$germany_artifact_target")"
  [[ "$expected_germany_artifact_size" =~ ^[0-9]+$ ]] ||
    fail "selected nationwide Germany PMTiles size is invalid"
  ((expected_germany_artifact_size >= 127)) ||
    fail "selected nationwide Germany PMTiles artifact is too small for the range proof"
  expected_germany_range_sha="$(
    run_ops_python "$germany_artifact_target" << 'PY_SELECTED_GERMANY_RANGE'
import hashlib
import sys
from pathlib import Path

artifact_path = Path(sys.argv[1])
with artifact_path.open("rb") as artifact:
    payload = artifact.read(127)
if len(payload) != 127:
    raise SystemExit("selected Germany PMTiles artifact has fewer than 127 bytes")
print(hashlib.sha256(payload).hexdigest())
PY_SELECTED_GERMANY_RANGE
  )" || fail "could not hash the selected nationwide Germany PMTiles range"
  [[ "$expected_germany_range_sha" =~ ^[0-9a-f]{64}$ ]] ||
    fail "selected nationwide Germany PMTiles range hash is invalid"

}

# Called only after the pending failure was durably recorded.
attempt_application_rollback() {
  local base style_sha dark_sha runtime_identity image source proof effects
  # Do not claim a rollback for an unbound helper failure. An exact
  # contention is handled separately as a retryable pre-effect failure.
  effects="$(require_settled_target "$target_commit" effects)" || return 1
  [[ -n "$effects" ]] || return 1
  # Preserve a healthy target for read-only settlement.
  if [[ -n "$(require_settled_target "$target_commit" settle 2> /dev/null)" ]] &&
    "$LIVE_VERIFIER" --expected-commit "$target_commit" --frontend-url "$FRONTEND_URL" --api-url "$API_URL" --wait-seconds 120 --poll-seconds 5 --output "$RECEIPT_ROOT/rollback-check-$target_commit.json" &&
    verify_public_germany_basemap_delivery "$target_commit" "$expected_germany_style_sha" "$expected_germany_dark_style_sha" "$expected_germany_artifact_size" "$expected_germany_range_sha" &&
    verify_public_schauwerk_runtime "$expected_schauwerk_image_ref" "$expected_schauwerk_source_commit"; then
    return 0
  fi
  [[ -n "$rollback_baseline" ]] || return 1
  base="$(
    run_ops_python "$rollback_baseline" << 'PY_ROLLBACK_BASE'
import json
import sys
record = json.loads(sys.argv[1])
if "runtime" in record:
    print(record["commit"])
PY_ROLLBACK_BASE
  )" || return 1
  [[ -n "$base" ]] || return 1
  [[ "$base" =~ ^[0-9a-f]{40}$ && "$base" != "$target_commit" ]] || return 1
  python3 -I "$AUTHORIZER" --commit "$target_commit" --image-digest "${expected_schauwerk_image_ref##*@}" || return 1
  rollback_compose_runtime restore "$rollback_baseline" || return 1
  style_sha="$(git -C "$SOURCE_CHECKOUT" show "$base:map-style/style-germany.json" | sha256sum | awk '{print $1}')" || return 1
  dark_sha="$(git -C "$SOURCE_CHECKOUT" show "$base:map-style/style-germany-dark.json" | sha256sum | awk '{print $1}')" || return 1
  runtime_identity="$(
    run_ops_python "$AUTHORIZER" "$SOURCE_CHECKOUT" "$base" << 'PY_ROLLBACK_VERIFY_LOCK'
import runpy
import sys
from pathlib import Path
reader = runpy.run_path(sys.argv[1])["read_locked_image_identity"]
lock = reader(Path(sys.argv[2]), sys.argv[3])
print(lock["image_repository"] + "@" + lock["image_digest"], lock["source_commit"])
PY_ROLLBACK_VERIFY_LOCK
  )" || return 1
  read -r image source <<< "$runtime_identity"
  proof="$RECEIPT_ROOT/rollback-verified-$target_commit.json"
  "$LIVE_VERIFIER" --expected-commit "$base" --frontend-url "$FRONTEND_URL" --api-url "$API_URL" --wait-seconds 120 --poll-seconds 5 --output "$proof" || return 1
  verify_public_germany_basemap_delivery "$base" "$style_sha" "$dark_sha" "$expected_germany_artifact_size" "$expected_germany_range_sha" || return 1
  verify_public_schauwerk_runtime "$image" "$source" || return 1
  local verified_archive
  verified_archive="$(repair_observed_deployment_state "$proof" rollback-baseline "$base")" || return 1
  [[ -n "$verified_archive" ]] || return 1
  ln -sfn "$RELEASE_ROOT/$base" "$STATE_ROOT/current-release" || return 1
  ln -sfn "receipts/$base.json" "$STATE_ROOT/current.json" || return 1
  write_state rolled_back "$target_commit" "previous application runtime restored and publicly verified" || return 1
  echo "production_reconcile=rolled_back failed=$target_commit restored=$base"
}

# Resume a previous mutation before fetching or admitting a successor.
# A successful original helper takes precedence over rollback.
resume_pending_runtime_rollback() {
  local record="$1" projection
  state_result="settlement_pending"
  projection="$(
    run_ops_python "$record" << 'PY_RESUME_ROLLBACK'
import json
import sys
record = json.loads(sys.argv[1])
print(record["target_commit"])
print(record["web_artifact_sha256"])
print(record["deploy_invocation_id"])
print(json.dumps(record["rollback_baseline"], separators=(",", ":"), sort_keys=True) if record.get("rollback_baseline") else "")
PY_RESUME_ROLLBACK
  )" || return 1
  {
    read -r target_commit
    read -r artifact_sha
    read -r deploy_invocation_id
    read -r rollback_baseline
  } <<< "$projection"
  python3 -I "$AUTHORIZER" --commit "$target_commit" \
    --source-repository "$SOURCE_CHECKOUT" || return 1
  load_target_readback_expectations || return 1
  attempt_application_rollback || return 1
  if [[ "$state_result" == "rolled_back" ]]; then
    echo "production_reconcile=recovered_interrupted_rollback"
    return 0
  fi
  local settled observed proof
  settled="$(require_settled_target "$target_commit" settle)" || return 1
  [[ "$settled" == "$artifact_sha $deploy_invocation_id" ]] || return 1
  proof="$RECEIPT_ROOT/rollback-check-$target_commit.json"
  observed="$(fetch_main)" || return 1
  python3 -I "$AUTHORIZER" --commit "$target_commit" \
    --image-digest "${expected_schauwerk_image_ref##*@}" || return 1
  repair_observed_deployment_state "$proof" || return 1
  if [[ "$observed" == "$target_commit" ]]; then
    write_state verified "$target_commit" "original helper invocation and fresh public readback verified" || return 1
  else
    [[ "$observed" =~ ^[0-9a-f]{40}$ ]] || return 1
    write_state superseded_after_verify "$observed" "original helper invocation verified after main advanced" || return 1
  fi
  ln -sfn "reconcile-receipts/$target_commit.json" "$STATE_ROOT/reconcile-current.json" || return 1
  echo "production_reconcile=settled_verified commit=$target_commit artifact_sha256=$artifact_sha"
}

is_terminal_success_state() {
  case "$1" in
    consistent_observed_unattested | deferred | verified | verified_observed | \
      superseded_after_observe | superseded_after_migration | \
      superseded_after_deploy | superseded_after_verify | rolled_back)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

cleanup() {
  local rc=$?
  trap - EXIT
  if [[ -n "$temporary_artifact" && -f "$temporary_artifact" && ! -L "$temporary_artifact" ]]; then
    rm -f -- "$temporary_artifact"
  fi
  if [[ -n "$temporary_source" && -f "$temporary_source" && ! -L "$temporary_source" ]]; then
    rm -f -- "$temporary_source"
  fi
  if [[ -n "$source_archive" && -f "$source_archive" && ! -L "$source_archive" ]]; then
    rm -f -- "$source_archive"
  fi
  if ((rc != 0)) && [[ -n "$target_commit" ]] &&
    [[ "$state_result" != "settlement_pending" ]] &&
    ! is_terminal_success_state "$state_result"; then
    if [[ "$state_result" == "deploying" ]]; then
      if write_state "deployment_failed" "" "deployment invocation unresolved; reconciler exit code $rc" &&
        [[ -n "${rollback_baseline:-}" ]]; then
        attempt_application_rollback || echo "production rollback unresolved; retained exact failure evidence" >&2
      fi
    elif [[ "$state_result" != "failed_before_effects" ]]; then
      write_state "failed" "" "reconciler exit code $rc" || true
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT

# A commit is not a byte identity: retries can produce different archives.
# Publish by commit AND content hash, never overwrite a verified archive.
publish_web_artifact() {
  local existing_sha mode
  [[ "$target_commit" =~ ^[0-9a-f]{40}$ ]] || fail "frontend artifact commit is invalid"
  [[ -f "$temporary_artifact" && -s "$temporary_artifact" && ! -L "$temporary_artifact" ]] ||
    fail "frontend artifact stream is missing or unsafe"
  [[ "$(stat --format=%u "$temporary_artifact")" == "0" &&
  "$(stat --format=%h "$temporary_artifact")" == "1" ]] ||
    fail "frontend artifact staging ownership is unsafe"
  chmod 0600 "$temporary_artifact"
  artifact_sha="$(sha256sum "$temporary_artifact" | awk '{print $1}')"
  [[ "$artifact_sha" =~ ^[0-9a-f]{64}$ ]] || fail "frontend artifact hash is invalid"
  artifact="$ARTIFACT_ROOT/web-$target_commit-$artifact_sha.tar.gz"
  if [[ -e "$artifact" || -L "$artifact" ]]; then
    [[ -f "$artifact" && ! -L "$artifact" &&
      "$(stat --format=%u "$artifact")" == "0" &&
      "$(stat --format=%h "$artifact")" == "1" ]] ||
      fail "existing content-addressed frontend artifact is unsafe"
    mode="$(stat --format=%a "$artifact")"
    (((8#$mode & 022) == 0)) || fail "existing frontend artifact is writable by other users"
    existing_sha="$(sha256sum "$artifact" | awk '{print $1}')"
    [[ "$existing_sha" == "$artifact_sha" ]] ||
      fail "existing content-addressed frontend artifact is corrupt"
    rm -f -- "$temporary_artifact"
  else
    # The existing production lock serializes publishers. No copy or hardlink
    # is needed, and an unexpected destination must never be overwritten.
    mv -T --no-clobber -- "$temporary_artifact" "$artifact"
    [[ ! -e "$temporary_artifact" ]] || fail "frontend artifact publication conflicted"
  fi
  temporary_artifact=""
  # Make archive and directory entry durable before any verified receipt.
  sync "$artifact" "$ARTIFACT_ROOT"
}

prune_artifacts() {
  local old_artifact protected_commits last_verified verified_commit verified_sha retained_commit candidate
  local -a web_artifacts=() retained_paths=()
  find "$ARTIFACT_ROOT" -maxdepth 1 -type f -name 'source-*.tar' -delete

  # Deferred builds and failed deployments must not evict a usable
  # previous web bundle. Invalid release markers inhibit web pruning.
  if ! protected_commits="$(protected_release_commits)"; then
    echo "skipping web artifact pruning: protected release identity unavailable" >&2
    return 0
  fi
  protected_commits+=$'\n'"$target_commit"

  # Pin the exact last verified bytes, not every retry of the same commit.
  # Legacy commit-only bundles remain retained for pre-upgrade installations.
  if ! last_verified="$(last_verified_identity)"; then
    echo "skipping web artifact pruning: last verified identity unavailable" >&2
    return 0
  fi
  if [[ -n "$last_verified" ]]; then
    read -r verified_commit verified_sha <<< "$last_verified"
    retained_paths+=("$ARTIFACT_ROOT/web-$verified_commit-$verified_sha.tar.gz")
  fi
  if [[ "${artifact_sha:-}" =~ ^[0-9a-f]{64}$ ]]; then
    retained_paths+=("$ARTIFACT_ROOT/web-$target_commit-$artifact_sha.tar.gz")
  fi

  mapfile -t web_artifacts < <(find "$ARTIFACT_ROOT" -maxdepth 1 -type f -name 'web-*.tar.gz' -printf '%T@ %p\n' | sort -nr | cut -d' ' -f2-)
  while IFS= read -r retained_commit; do
    [[ "$retained_commit" =~ ^[0-9a-f]{40}$ ]] || continue
    retained_paths+=("$ARTIFACT_ROOT/web-$retained_commit.tar.gz")
    # Keep one newest content-addressed archive for each ordinary marker.
    # Older failed retry variants remain subject to normal age/count pruning.
    for candidate in "${web_artifacts[@]}"; do
      if [[ "$candidate" == "$ARTIFACT_ROOT/web-$retained_commit-"* &&
        "${candidate##*/}" =~ ^web-[0-9a-f]{40}-[0-9a-f]{64}\.tar\.gz$ ]]; then
        retained_paths+=("$candidate")
        break
      fi
    done
  done <<< "$protected_commits"

  is_retained_web_artifact() {
    local candidate="$1" retained_path
    for retained_path in "${retained_paths[@]}"; do
      [[ "$candidate" == "$retained_path" ]] && return 0
    done
    return 1
  }

  while IFS= read -r old_artifact; do
    is_retained_web_artifact "$old_artifact" && continue
    rm -f -- "$old_artifact"
  done < <(find "$ARTIFACT_ROOT" -maxdepth 1 -type f -name 'web-*.tar.gz' -mtime +7 -print)

  mapfile -t web_artifacts < <(find "$ARTIFACT_ROOT" -maxdepth 1 -type f -name 'web-*.tar.gz' -printf '%T@ %p\n' | sort -nr | cut -d' ' -f2-)
  if ((${#web_artifacts[@]} > 20)); then
    for old_artifact in "${web_artifacts[@]:20}"; do
      is_retained_web_artifact "$old_artifact" && continue
      rm -f -- "$old_artifact"
    done
  fi
}

prune_deploy_contention_receipts() {
  local contention_root="$DEPLOY_RECEIPT_ROOT/contention"
  local old_receipt
  local -a receipts=()

  find "$contention_root" -maxdepth 1 -type f -name '*.json' -mtime +7 -delete
  mapfile -t receipts < <(
    find "$contention_root" -maxdepth 1 -type f -name '*.json' \
      -printf '%T@ %p\n' | sort -nr | cut -d' ' -f2-
  )
  if ((${#receipts[@]} > 20)); then
    for old_receipt in "${receipts[@]:20}"; do
      rm -f -- "$old_receipt"
    done
  fi
}

path_contains_mount() {
  local target_path="$1"
  local boundary_path="$2"
  run_ops_python "$target_path" "$boundary_path" /proc/self/mountinfo << 'PY'
import os
import sys


def decode_mount_path(value: str) -> str:
    for escaped, plain in (
        (r"\040", " "),
        (r"\011", "\t"),
        (r"\012", "\n"),
        (r"\134", "\\"),
    ):
        value = value.replace(escaped, plain)
    return value


target = os.path.realpath(sys.argv[1])
boundary = os.path.realpath(sys.argv[2])
mountinfo_path = sys.argv[3]
boundary_prefix = boundary + os.sep
if target != boundary and not target.startswith(boundary_prefix):
    raise SystemExit(2)
target_prefix = target + os.sep
with open(mountinfo_path, encoding="utf-8") as mountinfo:
    for raw_line in mountinfo:
        fields = raw_line.split()
        if len(fields) < 5:
            raise SystemExit(2)
        mount_path = decode_mount_path(fields[4])
        mount_within_boundary = (
            mount_path == boundary or mount_path.startswith(boundary_prefix)
        )
        target_within_mount = target == mount_path or target.startswith(
            mount_path + os.sep
        )
        mount_within_target = mount_path == target or mount_path.startswith(
            target_prefix
        )
        if mount_within_boundary and (target_within_mount or mount_within_target):
            raise SystemExit(0)
raise SystemExit(1)
PY
}

cleanup_release_runtime_paths() {
  local release_dir="$1"
  local release_real
  local web_parent_path="$release_dir/apps/web"
  local web_build_path="$web_parent_path/build"
  local web_build_real
  local basemap_path="$release_dir/build/basemap"
  local basemap_real
  local mount_rc
  local protected_path
  local unsafe_path

  release_real="$(realpath -e -- "$release_dir")" || return 1
  [[ "$release_real" == "$release_dir" ]] || {
    echo "release cleanup path changed identity: $release_dir" >&2
    return 1
  }

  for protected_path in "$release_real" "$release_dir/apps" "$web_parent_path" "$release_dir/build"; do
    [[ -e "$protected_path" || -L "$protected_path" ]] || continue
    [[ -d "$protected_path" && ! -L "$protected_path" ]] || {
      echo "release cleanup parent is unsafe: $protected_path" >&2
      return 1
    }
    if ! unsafe_path="$(
      find "$protected_path" -maxdepth 0 -xdev \( ! -user "$EUID" -o -perm /022 \) -print -quit
    )"; then
      echo "could not inspect release cleanup parent: $protected_path" >&2
      return 1
    fi
    [[ -z "$unsafe_path" ]] || {
      echo "release cleanup parent is not exclusively owned and protected: $unsafe_path" >&2
      return 1
    }
  done

  for protected_path in "$web_parent_path" "$release_dir/build"; do
    [[ -d "$protected_path" && ! -L "$protected_path" ]] || continue
    if path_contains_mount "$protected_path" "$release_real"; then
      echo "release cleanup parent intersects a mount: $protected_path" >&2
      return 1
    else
      mount_rc=$?
      ((mount_rc == 1)) || {
        echo "could not verify release cleanup parent mount state: $protected_path" >&2
        return 1
      }
    fi
  done

  if [[ -L "$web_build_path" ]]; then
    if ! rm -f -- "$web_build_path"; then
      echo "could not unlink release web build symlink: $web_build_path" >&2
      return 1
    fi
  elif [[ -d "$web_build_path" ]]; then
    web_build_real="$(realpath -e -- "$web_build_path")" || return 1
    case "$web_build_real" in
      "$release_real"/*) ;;
      *)
        echo "release web build escaped release root: $web_build_path" >&2
        return 1
        ;;
    esac
    if path_contains_mount "$web_build_real" "$release_real"; then
      echo "release web build contains a mount: $web_build_path" >&2
      return 1
    else
      mount_rc=$?
      ((mount_rc == 1)) || {
        echo "could not verify release web build mount state: $web_build_path" >&2
        return 1
      }
    fi
    if ! rm -rf --one-file-system -- "$web_build_real"; then
      echo "could not remove release web build: $web_build_path" >&2
      return 1
    fi
  elif [[ -e "$web_build_path" ]]; then
    echo "release web build has an unexpected file type: $web_build_path" >&2
    return 1
  fi
  if [[ -L "$basemap_path" ]]; then
    if ! rm -f -- "$basemap_path"; then
      echo "could not unlink release basemap symlink: $basemap_path" >&2
      return 1
    fi
  elif [[ -d "$basemap_path" ]]; then
    basemap_real="$(realpath -e -- "$basemap_path")" || return 1
    case "$basemap_real" in
      "$release_real"/*) ;;
      *)
        echo "legacy release basemap escaped release root: $basemap_path" >&2
        return 1
        ;;
    esac

    if path_contains_mount "$basemap_real" "$release_real"; then
      echo "legacy release basemap contains a mount: $basemap_path" >&2
      return 1
    else
      mount_rc=$?
      ((mount_rc == 1)) || {
        echo "could not verify legacy release basemap mount state: $basemap_path" >&2
        return 1
      }
    fi

    if ! unsafe_path="$(
      find "$basemap_real" -xdev \
        \( -type f -o -type d \) \
        \( ! -user "$EUID" -o -perm /022 \) -print -quit
    )"; then
      echo "could not inspect legacy release basemap: $basemap_path" >&2
      return 1
    fi
    [[ -z "$unsafe_path" ]] || {
      echo "legacy release basemap is not exclusively owned and protected: $unsafe_path" >&2
      return 1
    }
    if ! rm -rf --one-file-system -- "$basemap_real"; then
      echo "could not remove legacy release basemap: $basemap_path" >&2
      return 1
    fi
  elif [[ -e "$basemap_path" ]]; then
    echo "legacy release basemap has an unexpected file type: $basemap_path" >&2
    return 1
  fi
  rmdir "$release_dir/build" 2> /dev/null || true
}

# Retention is not authorization: these markers identify artifacts that must
# survive pruning, not proof that a release is currently safe to deploy.
protected_release_commits() {
  local release_root_real marker release commit mode
  release_root_real="$(realpath -e -- "$RELEASE_ROOT")" || return 1
  for marker in current-release previous-release; do
    if [[ ! -e "$STATE_ROOT/$marker" && ! -L "$STATE_ROOT/$marker" ]]; then
      if [[ "$marker" == current-release ]]; then
        echo "current release marker is unavailable" >&2
        return 1
      fi
      continue
    fi
    [[ -L "$STATE_ROOT/$marker" ]] || return 1
    release="$(readlink -f -- "$STATE_ROOT/$marker")" || return 1
    commit="${release##*/}"
    [[ "${release%/*}" == "$release_root_real" &&
      "$commit" =~ ^[0-9a-f]{40}$ && -d "$release" && ! -L "$release" ]] || return 1
    [[ "$(stat --format=%u "$release")" == "0" ]] || return 1
    mode="$(stat --format=%a "$release")" || return 1
    (((8#$mode & 022) == 0)) || return 1
    printf '%s\n' "$commit"
  done

  # The deployment helper advances current-release after its own public
  # readback, before the reconciler's additional basemap/renderer checks.
  # Retain the last reconciled candidate even if subsequent attempts have
  # moved both deployment markers. Do not equate this pointer with approval.
  marker="$STATE_ROOT/reconcile-current.json"
  if [[ -e "$marker" || -L "$marker" ]]; then
    [[ -L "$marker" ]] || return 1
    release="$(readlink -- "$marker")" || return 1
    [[ "$release" =~ ^reconcile-receipts/([0-9a-f]{40})\.json$ ]] || return 1
    commit="${BASH_REMATCH[1]}"
    [[ -f "$STATE_ROOT/$release" && ! -L "$STATE_ROOT/$release" ]] || return 1
    [[ "$(stat --format=%u "$STATE_ROOT/$release")" == "0" ]] || return 1
    mode="$(stat --format=%a "$STATE_ROOT/$release")" || return 1
    (((8#$mode & 022) == 0)) || return 1
    printf '%s\n' "$commit"
  fi

  # A newer no-op or partial deploy may move every ordinary marker.
  # Keep the last fully verified release even then; this historical
  # receipt is retention evidence, never automatic rollback authority.
  local last_verified
  last_verified="$(last_verified_identity)" || return 1
  if [[ -n "$last_verified" ]]; then
    printf '%s\n' "${last_verified%% *}"
  fi
}

last_verified_identity() {
  local marker
  marker="$STATE_ROOT/reconcile-receipts/last-verified.json"
  if [[ -e "$marker" || -L "$marker" ]]; then
    run_ops_python "$marker" << 'PY_LAST_VERIFIED'
import os
import re
import sys
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import read_secure_json

receipt = read_secure_json(sys.argv[1])
commit = receipt.get("target_commit")
digest = receipt.get("web_artifact_sha256")
if (type(receipt.get("schema_version")) is not int
        or receipt["schema_version"] != 3
        or receipt.get("result") != "verified"
        or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or receipt.get("observed_main") != commit
        or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or receipt.get("lock_domain") != "weltgewebe-production-deployment-v1"
        or receipt.get("lock_owner_entrypoint") != "reconciler"):
    raise SystemExit("last verified deployment receipt is invalid")
print(commit, digest)
PY_LAST_VERIFIED
  fi
}

prune_releases() {
  local release_root_real protected_commits
  local release_candidates release_dir release_name release_head release_status

  release_root_real="$(realpath -e -- "$RELEASE_ROOT")" || {
    echo "skipping release pruning: release root is unavailable" >&2
    return 0
  }
  if ! protected_commits="$(protected_release_commits)"; then
    echo "skipping release pruning: protected release identity unavailable" >&2
    return 0
  fi

  if ! release_candidates="$(
    find "$release_root_real" -mindepth 1 -maxdepth 1 -type d -mtime +14 -printf '%f\n'
  )"; then
    echo "could not enumerate release pruning candidates" >&2
    return 1
  fi

  while IFS= read -r release_name; do
    [[ -n "$release_name" ]] || continue
    [[ "$release_name" =~ ^[0-9a-f]{40}$ ]] || continue
    release_dir="$release_root_real/$release_name"
    grep -Fxq -- "$release_name" <<< "$protected_commits" && continue
    [[ -d "$release_dir" && ! -L "$release_dir" ]] || continue
    [[ "$(stat --format=%u "$release_dir")" == "0" ]] || continue
    release_head="$(git -C "$release_dir" rev-parse HEAD 2> /dev/null || true)"
    [[ "$release_head" == "$release_name" ]] || continue
    if ! cleanup_release_runtime_paths "$release_dir"; then
      echo "retaining release after guarded cleanup refusal: $release_dir" >&2
      continue
    fi
    if ! release_status="$(git -C "$release_dir" status --porcelain --untracked-files=normal)"; then
      echo "retaining release after Git status failure: $release_dir" >&2
      continue
    fi
    if [[ -z "$release_status" ]]; then
      git -C "$SOURCE_CHECKOUT" worktree remove "$release_dir"
    fi
  done <<< "$release_candidates"
  git -C "$SOURCE_CHECKOUT" worktree prune --expire=now
}

# Docker's restart manager does not retry an engine-level namespace join
# failure after boot. Recover only existing peers of the verified live API;
# never create containers, pull images or select a new release here.
recover_namespace_peers() {
  run_ops_python "$1" "$STATE_ROOT" "$RELEASE_ROOT" << 'PY_NAMESPACE_BOOT'
import json
import os
import re
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, os.environ["WELTGEWEBE_OPS_SCRIPT_DIR"])
from weltgewebe_secure_receipt_io import read_secure_json, validate_secure_directory

mode, state_root, release_root = sys.argv[1:]
state_root = Path(state_root)
release_root = Path(release_root)
peers = ("ollama", "search-worker")
error_prefix = "cannot join network of a non running container: "

def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.DEVNULL, timeout=30
    )

def inspect(*ids):
    return json.loads(docker("inspect", *ids))

def service(row):
    labels = row["Config"]["Labels"] or {}
    return labels.get("com.docker.compose.service")

def candidates():
    ids = docker("ps", "-aq", "--filter", "status=exited", "--filter",
                 "label=com.docker.compose.project=weltgewebe").splitlines()
    if not ids:
        return []
    return [row for row in inspect(*ids)
            if service(row) in peers
            and row["State"].get("Status") == "exited"
            and row["State"].get("Error", "").startswith(error_prefix)]

def member(row, name, release):
    labels = row["Config"]["Labels"] or {}
    return (re.fullmatch(r"[0-9a-f]{64}", row["Id"])
            and re.fullmatch(r"sha256:[0-9a-f]{64}", row["Image"])
            and labels.get("com.docker.compose.project") == "weltgewebe"
            and service(row) == name
            and labels.get("com.docker.compose.oneoff", "").lower() == "false"
            and labels.get("com.docker.compose.project.working_dir")
                == str(release / "infra/compose")
            and labels.get("com.docker.compose.image") == row["Image"]
            and row["HostConfig"]["RestartPolicy"]["Name"] == "always")

def healthy(row):
    return (row["State"].get("Running") is True
            and row["State"].get("Health", {}).get("Status") == "healthy")

def recover():
    stopped = candidates()
    if not stopped:
        return
    if mode == "probe":
        print("candidate")
        return
    if mode != "apply":
        raise ValueError("invalid mode")
    validate_secure_directory(state_root)
    marker = state_root / "current-release"
    current = state_root / "current.json"
    if not marker.is_symlink() or not current.is_symlink():
        return
    if marker.lstat().st_uid != 0 or current.lstat().st_uid != 0:
        return
    release = marker.resolve(strict=True)
    commit = release.name
    if release.parent != release_root.resolve(strict=True) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return
    validate_secure_directory(release)
    if os.readlink(current) != f"receipts/{commit}.json":
        return
    receipt = read_secure_json(state_root / "receipts" / f"{commit}.json")
    if (receipt.get("schema_version") != 5
            or receipt.get("environment") != "production"
            or receipt.get("result") != "verified"
            or receipt.get("lock_domain") != "weltgewebe-production-deployment-v1"
            or any(receipt.get(k) != commit for k in ("commit", "api_commit", "frontend_commit"))):
        return
    # Inspect the canonical existing containers, not a mutable image tag.
    api, ollama, worker = inspect("weltgewebe-api-1", "weltgewebe-ollama-1",
                                  "weltgewebe-search-worker-1")
    if not member(api, "api", release) or not healthy(api):
        return
    if json.loads(docker("exec", api["Id"], "wget", "-qO-",
                         "http://127.0.0.1:8080/version")).get("commit") != commit:
        return
    if (not member(ollama, "ollama", release)
            or not member(worker, "search-worker", release)
            or worker["Image"] != api["Image"]
            or any(row["HostConfig"]["NetworkMode"] != "container:" + api["Id"]
                   for row in (ollama, worker))):
        return
    # The existing provider must still identify its digest-pinned image.
    provider_ref = ollama["Config"].get("Image", "")
    if not re.fullmatch(r"(?:docker\.io/)?ollama/ollama(?::[^@]+)?@sha256:[0-9a-f]{64}",
                        provider_ref):
        return
    provider_image = json.loads(docker("image", "inspect", ollama["Image"]))[0]
    digest = provider_ref.split("@", 1)[1]
    if (provider_image.get("Id") != ollama["Image"]
            or not any(ref.removeprefix("docker.io/") == "ollama/ollama@" + digest
                       for ref in provider_image.get("RepoDigests") or [])):
        return
    # A worker may start only after that existing provider is healthy.
    selected = {row["Id"] for row in stopped}
    for row in (ollama, worker):
        if row["Id"] not in selected:
            continue
        if service(row) == "search-worker" and not healthy(ollama):
            return
        fresh = inspect(row["Id"])[0]
        if (fresh["State"].get("Status") != "exited"
                or fresh["State"].get("Error") != error_prefix + api["Id"]
                or not member(fresh, service(row), release)
                or fresh["Image"] != row["Image"]
                or fresh["HostConfig"]["NetworkMode"] != "container:" + api["Id"]
                or not healthy(inspect(api["Id"])[0])):
            continue
        docker("start", fresh["Id"])
        if not inspect(fresh["Id"])[0]["State"].get("Running"):
            raise ValueError("namespace peer did not start")
        print("production_namespace_peer_recovered=" + service(fresh))
        # Wait until a subsequent timer invocation observes Ollama healthy.
        if service(fresh) == "ollama":
            return

try:
    recover()
except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
    # No release or receipt is written. Ordinary release reconciliation may
    # still repair degraded runtime state; do not emit secrets or inspect JSON.
    print("production_namespace_peer_recovery=unavailable", file=sys.stderr)
    raise SystemExit(1)
PY_NAMESPACE_BOOT
}

[[ "$EUID" -eq 0 ]] || fail "production reconciler must run as root"
[[ -d "$SOURCE_CHECKOUT" && ! -L "$SOURCE_CHECKOUT" ]] || fail "source checkout is unsafe: $SOURCE_CHECKOUT"
[[ -f "$RUNTIME_ENV" && ! -L "$RUNTIME_ENV" ]] || fail "runtime environment is missing or unsafe: $RUNTIME_ENV"
[[ -x "$DEPLOY_HELPER" ]] || fail "deploy helper is not installed: $DEPLOY_HELPER"
[[ -x "$LIVE_VERIFIER" ]] || fail "live verifier is not installed: $LIVE_VERIFIER"
[[ -x "$ARCHIVE_VALIDATOR" ]] || fail "archive validator is not installed: $ARCHIVE_VALIDATOR"
getent passwd "$BUILD_USER" > /dev/null || fail "build user does not exist: $BUILD_USER"
[[ "$MIN_FREE_KIB" =~ ^[0-9]+$ ]] || fail "minimum free space is invalid"
[[ "$BUILD_MIN_FREE_BYTES" =~ ^[0-9]+$ ]] || fail "production build minimum free disk is invalid"
((BUILD_MIN_FREE_BYTES >= 8589934592)) ||
  fail "production build minimum free disk must preserve at least the semantic-search reserve"

for command_name in git docker sha256sum flock install id rm mv awk getent chmod ln readlink find sort cut df stat rmdir python3 realpath tar curl mktemp; do
  require_command "$command_name"
done

# No state dirs, lock-file creation, Git tracking ref updates, build-cache prune,
# migrations or Compose calls are permitted under an uncleared production HOLD.
[[ -f "$AUTHORIZER" && -x "$AUTHORIZER" && ! -L "$AUTHORIZER" ]] ||
  fail "root-owned production HOLD release checker is not installed"
[[ "$(stat --format=%u "$AUTHORIZER")" == "0" ]] ||
  fail "production HOLD checker is not root-owned"
checker_mode="$(stat --format=%a "$AUTHORIZER")"
(((8#$checker_mode & 022) == 0)) ||
  fail "production HOLD checker is group/world writable"
python3 -I "$AUTHORIZER" --preflight ||
  fail "production HOLD release missing or invalid"
[[ "$(stat --format=%u "$SOURCE_CHECKOUT")" == "0" ]] || fail "source checkout is not root-owned"
# A root-owned checkout can still be replaced through a writable ancestor.
# Reject replaceable Git metadata before privileged Git invocations.
require_root_trusted_git_directory_chain() {
  local target="${1%/}" label="$2" path mode uid
  [[ -n "$target" ]] || target="/"
  [[ "$target" == /* ]] || fail "$label must be absolute"
  [[ "$(realpath -e -- "$target")" == "$target" ]] ||
    fail "$label must be canonical and symlink-free: $target"
  path="$target"
  while :; do
    [[ -d "$path" && ! -L "$path" ]] ||
      fail "$label contains an unsafe directory: $path"
    uid="$(stat --format=%u -- "$path")" ||
      fail "$label ownership cannot be inspected: $path"
    [[ "$uid" == "0" ]] ||
      fail "$label includes a non-root-owned directory: $path"
    mode="$(stat --format=%a -- "$path")" ||
      fail "$label mode cannot be inspected: $path"
    if (((8#$mode & 022) != 0)); then
      # Root-owned sticky parents protect root-owned entries; never allow
      # a writable checkout or common directory as the trust target itself.
      if [[ "$path" == "$target" ]] || (((8#$mode & 01000) == 0)); then
        fail "$label includes a replaceable directory: $path"
      fi
    fi
    [[ "$path" == "/" ]] && break
    path="${path%/*}"
    [[ -n "$path" ]] || path="/"
  done
}
require_root_trusted_git_directory_chain "$SOURCE_CHECKOUT" "source checkout"
git_marker="$SOURCE_CHECKOUT/.git"
[[ (-f "$git_marker" || -d "$git_marker") && ! -L "$git_marker" ]] ||
  fail "Git metadata marker is missing or symlinked: $git_marker"
[[ "$(stat --format=%u -- "$git_marker")" == "0" ]] ||
  fail "Git metadata marker is not root-owned: $git_marker"
git_marker_mode="$(stat --format=%a -- "$git_marker")" ||
  fail "Git metadata marker mode cannot be inspected"
(((8#$git_marker_mode & 022) == 0)) ||
  fail "Git metadata is group/world writable: $git_marker"

# Forbid metadata links before Git can read a redirected config as root.
# A root-owned symlink itself says nothing about who can edit its target.
if [[ -d "$git_marker" ]]; then
  [[ -z "$(find "$git_marker" -xdev -type l -print -quit)" ]] ||
    fail "Git metadata contains a symlink before privileged Git access"
fi

git_common_dir="$(git -C "$SOURCE_CHECKOUT" rev-parse --git-common-dir)"
[[ "$git_common_dir" == /* ]] || git_common_dir="$SOURCE_CHECKOUT/$git_common_dir"
git_common_dir="$(readlink -f "$git_common_dir")"
require_root_trusted_git_directory_chain "$git_common_dir" "Git common directory"
# Linked worktrees can store Git metadata outside the .git marker.
# Deny symlinks in the resolved common directory before remote Git access.
[[ -z "$(find "$git_common_dir" -xdev -type l -print -quit)" ]] ||
  fail "Git common metadata contains a symlink"
unsafe_git_path="$(find "$git_common_dir" -xdev \( ! -user root -o -perm /022 \) -print -quit)"
[[ -z "$unsafe_git_path" ]] || fail "Git object store is not entirely root-owned and non-writable by group/world: $unsafe_git_path"
# A root-owned alternates pointer may reference an attacker-writable external
# object store. Reject all Git object indirection before any root Git operation.
[[ -z "${GIT_ALTERNATE_OBJECT_DIRECTORIES:-}" && -z "${GIT_OBJECT_DIRECTORY:-}" ]] ||
  fail "Git object database environment overrides are not allowed"
[[ ! -e "$git_common_dir/objects/info/alternates" && ! -L "$git_common_dir/objects/info/alternates" ]] ||
  fail "Git alternate object stores are not trusted for production"
[[ -z "$(find "$git_common_dir/objects" -xdev -type l -print -quit)" ]] ||
  fail "Git object store contains a symlink outside the trust boundary"

# Existing pending runtime evidence is not a request for a new release.
# The unlocked scan is only a hint; authoritative selection is lock-held.
if [[ -d "$RECEIPT_ROOT" || -L "$RECEIPT_ROOT" ]]; then
  pending_runtime="$(pending_runtime_rollback)" || fail "pending deployment evidence is unsafe"
  if [[ -n "$pending_runtime" ]]; then
    [[ -f "$PRODUCTION_LOCK_FILE" && ! -L "$PRODUCTION_LOCK_FILE" ]] ||
      fail "pending rollback lacks existing production lock"
    acquire_production_lock
    pending_runtime="$(pending_runtime_rollback)" || fail "pending deployment evidence is unsafe"
    if [[ -n "$pending_runtime" ]]; then
      resume_pending_runtime_rollback "$pending_runtime" ||
        fail "previous deployment is not settled; recovery remains pending"
      exit 0
    fi
    exec 9>&-
  fi
fi

# Restore already-deployed namespace peers after an engine boot ordering
# failure even if a newer main is held or a previous target rolled back.
# This is not new-release admission. The existing lock and prior verified
# receipt are mandatory; unsettled runtime rollback always takes precedence.
if [[ -L "$STATE_ROOT/current-release" && -f "$PRODUCTION_LOCK_FILE" &&
  ! -L "$PRODUCTION_LOCK_FILE" ]]; then
  namespace_candidate="$(recover_namespace_peers probe)" || namespace_candidate=""
  if [[ "$namespace_candidate" == "candidate" ]]; then
    acquire_production_lock
    pending_runtime="$(pending_runtime_rollback)" || fail "pending deployment evidence is unsafe"
    if [[ -z "$pending_runtime" ]]; then
      python3 -I "$AUTHORIZER" --preflight ||
        fail "production HOLD withdrawn before namespace recovery"
      recover_namespace_peers apply || true
    fi
    exec 9>&-
  fi
fi

# Read-only remote identity check BEFORE creating state directories or locks.
# The later, lock-held fetch must agree and still match this root decision.
preflight_main="$(git -C "$SOURCE_CHECKOUT" ls-remote --exit-code origin refs/heads/main | awk 'NR==1 {print $1}')" ||
  fail "cannot determine exact remote main before reconciliation"
[[ "$preflight_main" =~ ^[0-9a-f]{40}$ ]] ||
  fail "preflight remote main is invalid"
# An unapproved newer main must not poison the scheduler while the previous
# independently approved release remains untouched. Exit 76 is treated as a
# non-failed, explicitly pending result by the systemd unit; it is NOT a
# successful deployment and does not create state, Git refs or Docker effects.
# Any malformed/withdrawn HOLD remains fatal through the preceding --preflight.
approval_error=""
routine_lock_held=false
admitted_routine_commit=""
if ! approval_error="$(python3 -I "$AUTHORIZER" --commit "$preflight_main" 2>&1)"; then
  approved_commit="$(python3 -I "$AUTHORIZER" --approved-commit)" ||
    fail "production HOLD approval could not be revalidated"
  [[ "$approved_commit" =~ ^[0-9a-f]{40}$ ]] ||
    fail "production HOLD approved commit projection is invalid"
  if [[ "$approved_commit" == "$preflight_main" ]]; then
    printf '%s\n' "$approval_error" >&2
    fail "production HOLD rejected its own approved commit"
  fi
  if ! python3 -I "$AUTHORIZER" --routine-enabled; then
    echo "production_reconcile=awaiting_approval reason=routine_not_enabled approved=$approved_commit remote=$preflight_main no_deploy_effects=true"
    exit "$EXIT_APPROVAL_PENDING"
  fi
  # Routine admission is only available on an initialized production instance.
  # Reuse the existing deployment lock, not a second authorization service.
  [[ -f "$PRODUCTION_LOCK_FILE" && ! -L "$PRODUCTION_LOCK_FILE" ]] ||
    fail "routine admission requires the existing production deployment lock"
  acquire_production_lock
  routine_lock_held=true
  require_no_other_unsettled_target "$preflight_main" ||
    fail "previous deployment is not settled; no successor admission"
  if ! git -C "$SOURCE_CHECKOUT" cat-file -e "$preflight_main^{commit}" 2> /dev/null; then
    git -C "$SOURCE_CHECKOUT" fetch --no-write-fetch-head --no-tags \
      --no-auto-gc --no-recurse-submodules origin "$preflight_main" ||
      fail "routine source object fetch failed"
  fi
  if ! python3 -I "$AUTHORIZER" --admit-routine "$preflight_main" \
    --source-repository "$SOURCE_CHECKOUT" --production-lock-file "$PRODUCTION_LOCK_FILE"; then
    echo "production_reconcile=awaiting_approval reason=routine_admission_rejected approved=$approved_commit remote=$preflight_main no_deploy_effects=true"
    exit "$EXIT_APPROVAL_PENDING"
  fi
  admitted_routine_commit="$preflight_main"
fi
# Admission must bind the OCI digest from immutable source bytes before
# shared state directories, tracking refs, timers, locks or Docker effects.
# A new main may require a bounded object-only fetch. It must not write
# FETCH_HEAD or any remote-tracking ref; normal fetch_main stays lock-held.
if ! git -C "$SOURCE_CHECKOUT" cat-file -e "$preflight_main^{commit}" 2> /dev/null; then
  git -C "$SOURCE_CHECKOUT" fetch --no-write-fetch-head --no-tags \
    --no-auto-gc --no-recurse-submodules origin "$preflight_main" ||
    fail "authorized source object preflight could not fetch exact commit"
fi
python3 -I "$AUTHORIZER" --commit "$preflight_main" \
  --source-repository "$SOURCE_CHECKOUT" ||
  fail "source OCI digest differs from the production HOLD release"

install -d -o root -g root -m 0711 "$STATE_ROOT"
install -d -o root -g root -m 0700 \
  "$ARTIFACT_ROOT" "$RECEIPT_ROOT" "$DEPLOY_RECEIPT_ROOT" "$DOCKER_CONFIG"
install -d -o root -g root -m 0700 "$DEPLOY_RECEIPT_ROOT/contention"
install -d -o root -g root -m 0755 "$RELEASE_ROOT"
if [[ "$routine_lock_held" != true ]]; then
  acquire_production_lock
  require_no_other_unsettled_target "$preflight_main" ||
    fail "previous deployment is not settled; no successor attempt"
fi
prune_deploy_contention_receipts

available_kib="$(df -Pk "$ARTIFACT_ROOT" | awk 'NR==2 {print $4}')"
[[ "$available_kib" =~ ^[0-9]+$ ]] || fail "could not determine free disk space"
((available_kib >= MIN_FREE_KIB)) || fail "insufficient free disk space: ${available_kib}KiB available"

target_commit="$(fetch_main)"
[[ "$target_commit" =~ ^[0-9a-f]{40}$ ]] || fail "origin/main did not resolve to a full commit"
# Main may advance between the preflight and lock-held fetch.
if [[ "$target_commit" != "$preflight_main" ]] && ! require_no_other_unsettled_target "$target_commit"; then
  target_commit=""
  fail "previous deployment is not settled; no successor attempt"
fi
if ! settlement_identity="$(require_settled_target "$target_commit" settle)"; then
  # The EXIT trap must not replace the very evidence that stopped the retry.
  target_commit=""
  fail "previous deployment is not settled; no new deployment attempt"
fi
if [[ -n "$settlement_identity" ]]; then
  # Preserve original intent until every readback passes.
  state_result="settlement_pending"
  read -r artifact_sha deploy_invocation_id <<< "$settlement_identity"
  [[ "$artifact_sha" =~ ^[0-9a-f]{64}$ && "$deploy_invocation_id" =~ ^[0-9a-f]{64}$ ]] ||
    fail "settlement identity projection is invalid"
fi
python3 -I "$AUTHORIZER" --commit "$target_commit" ||
  fail "origin/main does not equal the authorized production release"
if [[ "$state_result" != "settlement_pending" ]]; then
  write_state "observed" "$target_commit" "reconcile started"
fi

load_target_readback_expectations

initial_receipt="$RECEIPT_ROOT/observed-$target_commit.json"
if "$LIVE_VERIFIER" \
  --expected-commit "$target_commit" \
  --frontend-url "$FRONTEND_URL" \
  --api-url "$API_URL" \
  --output "$initial_receipt"; then
  basemap_identity_matches=0
  if verify_public_germany_basemap_delivery \
    "$target_commit" "$expected_germany_style_sha" "$expected_germany_dark_style_sha" \
    "$expected_germany_artifact_size" "$expected_germany_range_sha"; then
    basemap_identity_matches=1
  fi
  schauwerk_identity_matches=0
  if verify_public_schauwerk_runtime "$expected_schauwerk_image_ref" "$expected_schauwerk_source_commit"; then
    schauwerk_identity_matches=1
  fi
  observed_main="$(fetch_main)"
  if [[ "$observed_main" != "$target_commit" ]]; then
    [[ "$state_result" != "settlement_pending" ]] ||
      fail "unsettled deployment: main advanced during readback"
    write_state "superseded_after_observe" "$observed_main" "main advanced after public readback"
    echo "production_reconcile=superseded observed=$target_commit current=$observed_main"
    exit 0
  fi
  if [[ "$basemap_identity_matches" == "1" && "$schauwerk_identity_matches" == "1" ]]; then
    if [[ "$state_result" == "settlement_pending" ]]; then
      python3 -I "$AUTHORIZER" --commit "$target_commit" \
        --image-digest "${expected_schauwerk_image_ref##*@}" ||
        fail "production HOLD was withdrawn during settlement"
      [[ "$(require_settled_target "$target_commit" settle)" == "$settlement_identity" ]] ||
        fail "settlement evidence changed during readback"
      repair_observed_deployment_state "$initial_receipt"
      write_state "verified" "$target_commit" "original helper invocation and fresh public readback verified"
      ln -sfn "reconcile-receipts/$target_commit.json" "$STATE_ROOT/reconcile-current.json"
      echo "production_reconcile=settled_verified commit=$target_commit artifact_sha256=$artifact_sha"
      exit 0
    fi
    repair_observed_deployment_state "$initial_receipt"
    write_state "consistent_observed_unattested" "$target_commit" \
      "public identity, artifact declaration, Germany basemap delivery, and reviewed Schauwerk release matched; provenance remains unattested"
    ln -sfn "reconcile-receipts/$target_commit.json" "$STATE_ROOT/reconcile-current.json"
    prune_artifacts
    prune_releases
    echo "production_reconcile=noop commit=$target_commit state=consistent_observed_unattested basemap_variant=germany schauwerk_release=verified"
    exit 0
  fi
  [[ "$state_result" != "settlement_pending" ]] ||
    fail "unsettled deployment: public basemap or Schaubild verification failed"
  if [[ "$schauwerk_identity_matches" != "1" ]]; then
    write_state "schauwerk_release_identity_drift" "$target_commit" \
      "public commit matched but the public Schaubild runtime did not match the reviewed OCI digest; redeploy required"
    echo "production_reconcile=repair_required commit=$target_commit reason=schaubild_runtime_image_identity_drift"
  else
    write_state "basemap_identity_drift" "$target_commit" \
      "public commit matched but nationwide Germany basemap identity or delivery routes did not; rebuild required"
    echo "production_reconcile=repair_required commit=$target_commit reason=basemap_identity_drift"
  fi
fi

[[ "$state_result" != "settlement_pending" ]] ||
  fail "unsettled deployment: public release verification failed"

# An already-admitted target may have failed on a previous invocation.
# Refresh exact CI and recovery before trying to change the live release again.
# The healthy no-op path above never spends additional GitHub API calls.
approved_commit="$(python3 -I "$AUTHORIZER" --approved-commit)" ||
  fail "production HOLD approval could not be revalidated before mutation"
[[ "$approved_commit" =~ ^[0-9a-f]{40}$ ]] ||
  fail "production HOLD approved commit projection is invalid"
if [[ "$target_commit" != "$approved_commit" && "$target_commit" != "$admitted_routine_commit" ]]; then
  if ! python3 -I "$AUTHORIZER" --admit-routine "$target_commit" \
    --source-repository "$SOURCE_CHECKOUT" --production-lock-file "$PRODUCTION_LOCK_FILE"; then
    write_state "deferred" "$target_commit" "routine admission refresh rejected before mutation"
    echo "production_reconcile=awaiting_approval reason=routine_refresh_rejected approved=$approved_commit remote=$target_commit no_deploy_effects=true"
    exit "$EXIT_APPROVAL_PENDING"
  fi
fi
python3 -I "$AUTHORIZER" --commit "$target_commit" \
  --image-digest "${expected_schauwerk_image_ref##*@}" ||
  fail "production HOLD was withdrawn before build-cache or release mutation"
# Every real deploy may build images, even when reusing an existing web
# archive. Keep the existing disk/cache preflight before any such build.
ensure_production_build_disk_headroom "$target_commit"
rollback_baseline="$(capture_verified_rollback_baseline)" ||
  fail "previous live release cannot establish an exact rollback baseline"
# Root admission is permission to prepare, not to skip the real proof.
# Check before creating the deploying intent or building any web artifact.
run_ops_python "$AUTHORIZER" "$SOURCE_CHECKOUT" "$target_commit" "$rollback_baseline" << 'PY_ROUTINE_BACKEND_GUARD' ||
import json
import runpy
import sys
from pathlib import Path
authorizer, checkout, target, raw = sys.argv[1:]
v = runpy.run_path(authorizer)
try:
    v["verify_routine_backend_transition"](
        Path(checkout), target, json.loads(raw) if raw else None,
    )
except (ValueError, OSError) as exc:
    raise SystemExit("routine backend transition refused: " + str(exc)) from None
PY_ROUTINE_BACKEND_GUARD
  fail "routine backend transition lacks required compatibility evidence"
# A verified historical deployment already has an exact archive. Reuse it
# rather than generating different bytes for the same source revision.
retained_archive="$(repair_observed_deployment_state /dev/null reuse-verified-archive)" ||
  fail "verified web artifact cannot be reused"
if [[ -n "$retained_archive" ]]; then
  read -r artifact_sha archive_name <<< "$(
    run_ops_python "$retained_archive" << 'PY_REUSE_ARCHIVE'
import json
import sys
record = json.loads(sys.argv[1])
print(record["web_artifact_sha256"], record["archive"])
PY_REUSE_ARCHIVE
  )"
  [[ "$artifact_sha" =~ ^[0-9a-f]{64}$ ]] || fail "retained archive hash is invalid"
  artifact="$ARTIFACT_ROOT/$archive_name"
  # Normalize a legacy archive name to the existing content-addressed
  # publisher, preserving the original bytes and legacy file.
  temporary_artifact="$ARTIFACT_ROOT/.web-$target_commit.$$.tmp"
  install -m 0600 "$artifact" "$temporary_artifact"
  [[ "$(sha256sum "$temporary_artifact" | awk '{print $1}')" == "$artifact_sha" ]] ||
    fail "retained archive changed during staging"
  echo "production_reconcile=reuse_verified_artifact commit=$target_commit artifact_sha256=$artifact_sha"
else
  build_uid="$(id -u "$BUILD_USER")"
  build_gid="$(id -g "$BUILD_USER")"
  [[ "$build_uid" =~ ^[0-9]+$ && "$build_gid" =~ ^[0-9]+$ ]] || fail "build user IDs are invalid"
  commit_epoch="$(git -C "$SOURCE_CHECKOUT" show -s --format=%ct "$target_commit")"
  [[ "$commit_epoch" =~ ^[0-9]+$ ]] || fail "target commit timestamp is invalid"

  # The nationwide Germany styles and persistent data aliases were validated
  # before the public no-op decision; reuse that proof for the build path.
  write_state "building" "$target_commit" "nationwide Germany basemap pre-build guard passed"

  source_archive="$ARTIFACT_ROOT/source-$target_commit.tar"
  temporary_source="$source_archive.tmp.$$"
  git -C "$SOURCE_CHECKOUT" archive --format=tar --output="$temporary_source" "$target_commit"
  mv "$temporary_source" "$source_archive"
  temporary_source=""
  chmod 0444 "$source_archive"
  write_state "building" "$target_commit" "source archive exported"

  temporary_artifact="$ARTIFACT_ROOT/.web-$target_commit.$$.tmp"
  (
    ulimit -f 262144
    docker run --rm \
      --platform linux/amd64 \
      --user "$build_uid:$build_gid" \
      --cap-drop ALL \
      --security-opt no-new-privileges \
      --pids-limit 512 \
      --memory 2g \
      --cpus 2 \
      --read-only \
      --tmpfs /tmp:rw,exec,nosuid,nodev,size=1g,mode=1777 \
      --tmpfs /workspace:rw,exec,nosuid,nodev,size=3g,mode=1777 \
      --network bridge \
      --mount "type=bind,src=$source_archive,dst=/source.tar,readonly" \
      --workdir /workspace \
      --env HOME=/tmp/home \
      --env COREPACK_HOME=/tmp/corepack \
      --env npm_config_cache=/tmp/npm-cache \
      --env CI=true \
      --env SOURCE_DATE_EPOCH="$commit_epoch" \
      --env GIT_COMMIT_SHA="$target_commit" \
      --env PUBLIC_BASEMAP_MODE=local-sovereign \
      --env PUBLIC_BASEMAP_VARIANT=germany \
      "$NODE_BUILD_IMAGE" \
      sh -lc '{ actual_node="$(node --version)" && echo "production_node_version=$actual_node" && test "$actual_node" = v24.22.3 && /usr/bin/tar -xf /source.tar -C /workspace && cd /workspace/apps/web && mkdir -p "$HOME" "$COREPACK_HOME" "$npm_config_cache" /tmp/bin && corepack enable --install-directory /tmp/bin pnpm && export PATH="/tmp/bin:$PATH" && pnpm install --frozen-lockfile && pnpm build; } >&2 && exec /usr/bin/tar --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner -czf - build'
  ) > "$temporary_artifact"
  rm -f -- "$source_archive"
  source_archive=""
fi

[[ -s "$temporary_artifact" && ! -L "$temporary_artifact" ]] || fail "frontend build stream is missing or unsafe"
"$ARCHIVE_VALIDATOR" "$temporary_artifact"

# Prove that the immutable web bundle was actually built for nationwide
# Germany. A correct environment variable is not enough; the bundle's own
# machine-readable identity must match the exact commit and Germany style.
basemap_identity_json="$(
  tar -xOzf "$temporary_artifact" build/_app/basemap-build.json 2> /dev/null
)" || fail "frontend artifact is missing readable basemap build identity"
[[ -n "$basemap_identity_json" ]] || fail "frontend basemap build identity is empty"
if ! BASEMAP_IDENTITY_JSON="$basemap_identity_json" run_ops_python "$target_commit" "$expected_germany_style_sha" << 'PY_BASEMAP_IDENTITY'; then
import json
import os
import re
import sys

commit, style_sha = sys.argv[1:3]
try:
    payload = json.loads(os.environ["BASEMAP_IDENTITY_JSON"])
except (KeyError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid basemap identity JSON: {exc}")
expected = {
    "schema_version": 1,
    "mode": "local-sovereign",
    "variant": "germany",
    "style_path": "/local-basemap/style-germany.json",
    "source_commit": commit,
    "style_sha256": style_sha,
}
if not isinstance(payload, dict) or payload != expected:
    raise SystemExit(
        "basemap identity differs from expected nationwide Germany contract: "
        + json.dumps(payload, sort_keys=True)
    )
if not re.fullmatch(r"[0-9a-f]{40}", commit):
    raise SystemExit("expected source commit is malformed")
if not re.fullmatch(r"[0-9a-f]{64}", style_sha):
    raise SystemExit("expected style hash is malformed")
PY_BASEMAP_IDENTITY

  fail "frontend basemap build identity mismatch"
fi

publish_web_artifact
write_state "artifact_validated" "$target_commit" "frontend artifact ready"

current_main="$(fetch_main)"
if [[ "$current_main" != "$target_commit" ]]; then
  write_state "deferred" "$current_main" "main advanced after build"
  prune_artifacts
  echo "production_reconcile=deferred built=$target_commit current=$current_main"
  exit 0
fi

deploy_invocation_id="$(new_deploy_invocation_id)"
[[ "$deploy_invocation_id" =~ ^[0-9a-f]{64}$ ]] ||
  fail "deploy invocation identity generation failed"
python3 -I "$AUTHORIZER" --commit "$target_commit" \
  --image-digest "${expected_schauwerk_image_ref##*@}" ||
  fail "production HOLD was withdrawn before deploy and migrations"
# Persist intent before the first potentially mutating helper invocation.
# An interrupted process must leave the exact source/artifact/invocation.
write_state "deploying" "$target_commit" "deployment helper invocation starting"
backend_image_args=()
if [[ -n "$rollback_baseline" ]]; then
  selected_image="$(
    run_ops_python "$rollback_baseline" << 'PY_BACKEND_IMAGE'
import json
import sys
record = json.loads(sys.argv[1])
print(record.get("backend_compatibility", {}).get("target_image", ""))
PY_BACKEND_IMAGE
  )" || fail "backend compatibility image projection failed"
  if [[ -n "$selected_image" ]]; then
    [[ "$selected_image" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "selected backend image is invalid"
    backend_image_args=(--api-image-id "$selected_image")
  fi
fi
set +e
WELTGEWEBE_PRODUCTION_LOCK_FD="$PRODUCTION_LOCK_FD" \
  WELTGEWEBE_PRODUCTION_LOCK_DOMAIN="$PRODUCTION_LOCK_DOMAIN" \
  WELTGEWEBE_PRODUCTION_LOCK_OWNER_ENTRYPOINT="reconciler" \
  WELTGEWEBE_DEPLOY_INVOCATION_ID="$deploy_invocation_id" \
  "$DEPLOY_HELPER" \
  --commit "$target_commit" \
  --web-artifact "$artifact" \
  --web-sha256 "$artifact_sha" \
  "${backend_image_args[@]}"
deploy_rc=$?
set -e
deploy_result=""
case "$deploy_rc" in
  0) ;;

  "$EXIT_SUPERSEDED_AFTER_MIGRATION")
    deploy_result="$(read_deploy_terminal_result "$target_commit" "$deploy_invocation_id")"
    [[ "$deploy_result" == "superseded_after_migration" ]] ||
      fail "deploy helper exit/result mismatch: exit=$deploy_rc result=$deploy_result"
    ;;
  "$EXIT_SUPERSEDED_AFTER_DEPLOY")
    deploy_result="$(read_deploy_terminal_result "$target_commit" "$deploy_invocation_id")"
    [[ "$deploy_result" == "superseded_after_deploy" ]] ||
      fail "deploy helper exit/result mismatch: exit=$deploy_rc result=$deploy_result"
    ;;
  "$EX_TEMPFAIL")
    tempfail_diagnostic="$(read_deploy_tempfail_diagnostic "$target_commit" "$deploy_invocation_id")"
    case "$tempfail_diagnostic" in
      failed_deployment)
        fail "deploy helper returned child temporary failure after writing a failed receipt for the current invocation"
        ;;
      lock_contention)
        write_state "failed_before_effects" "$target_commit" "exact helper lock contention before deployment effects"
        fail "deploy helper reported production lock contention during inherited handoff"
        ;;
      untrusted_receipt)
        fail "deploy helper returned temporary failure with unsafe receipt evidence"
        ;;
      *)
        fail "deploy helper returned unexplained temporary failure under inherited production lock"
        ;;
    esac
    ;;
  *)
    fail "deploy helper failed with exit code $deploy_rc"
    ;;
esac

if [[ -n "$deploy_result" ]]; then
  current_main="$(fetch_main)"
  case "$deploy_result" in
    superseded_after_migration)
      write_state \
        "superseded_after_migration" \
        "$current_main" \
        "migration completed; full deploy skipped after main advanced"
      echo "production_reconcile=superseded_after_migration migrated=$target_commit current=$current_main"
      ;;
    superseded_after_deploy)
      write_state \
        "superseded_after_deploy" \
        "$current_main" \
        "full deploy completed after main advanced"
      echo "production_reconcile=superseded_after_deploy deployed=$target_commit current=$current_main"
      ;;
    *)
      fail "unexpected superseded reason: $deploy_result"
      ;;
  esac
  prune_artifacts
  exit 0
fi

final_receipt="$RECEIPT_ROOT/public-$target_commit.json"
"$LIVE_VERIFIER" \
  --expected-commit "$target_commit" \
  --frontend-url "$FRONTEND_URL" \
  --api-url "$API_URL" \
  --wait-seconds 120 \
  --poll-seconds 5 \
  --output "$final_receipt"
verify_public_germany_basemap_delivery \
  "$target_commit" "$expected_germany_style_sha" "$expected_germany_dark_style_sha" \
  "$expected_germany_artifact_size" "$expected_germany_range_sha" ||
  fail "public nationwide Germany basemap delivery mismatch after deploy"
verify_public_schauwerk_runtime "$expected_schauwerk_image_ref" "$expected_schauwerk_source_commit" ||
  fail "public Schaubild runtime does not match the reviewed OCI digest after deploy"

current_main="$(fetch_main)"
if [[ "$current_main" != "$target_commit" ]]; then
  write_state "superseded_after_verify" "$current_main" "public readback passed after main advanced"
  prune_artifacts
  echo "production_reconcile=superseded verified=$target_commit current=$current_main"
  exit 0
fi

write_state "verified" "$current_main" "public readback and main identity agree"
ln -sfn "reconcile-receipts/$target_commit.json" "$STATE_ROOT/reconcile-current.json"
prune_artifacts
prune_releases
echo "production_reconcile=verified commit=$target_commit artifact_sha256=$artifact_sha receipt=$RECEIPT_ROOT/$target_commit.json"
