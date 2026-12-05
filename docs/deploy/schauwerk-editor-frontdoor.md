---
id: deploy.schauwerk-editor-frontdoor
title: Schauwerk Schaubild Frontdoor
doc_type: runbook
status: active
summary: Delivery contract for the separately versioned native Schaubild runtime at the shared Commonthing HTTPS edge.
relations:
  - type: relates_to
    target: infra/caddy/Caddyfile.vps
  - type: relates_to
    target: infra/compose/compose.vps.override.yml
  - type: relates_to
    target: infra/schauwerk-editor/release-lock.json
  - type: relates_to
    target: docs/deploy/vps.md
---
# Schauwerk Schaubild frontdoor

The public entry point is `https://commonthing.net/schaubild/`. Commonthing owns
only the public HTTPS edge and the consumer binding. Renderer and product runtime
remain owned and versioned by `heimgewebe/schauwerk`.

## Runtime boundary

Production runs a private Compose service named `schaubild` from the exact OCI
reference declared in `infra/schauwerk-editor/release-lock.json`:

```text
ghcr.io/heimgewebe/schauwerk-schaubild@sha256:<digest>
```

The lock is `weltgewebe-schauwerk-runtime-lock.v1` and binds exactly:

- `source_repository = heimgewebe/schauwerk`;
- the full 40-hex Schauwerk source commit;
- `image_repository = ghcr.io/heimgewebe/schauwerk-schaubild`;
- one immutable `sha256:` image digest;
- `public_base_path = /schaubild`.

Mutable tags such as `latest` are not deployment authority.

The production registry contract is intentionally credential-free: the
`heimgewebe/schauwerk-schaubild` GHCR package is public so a fresh production
host can pull the exact reviewed digest without a PAT or another long-lived
registry secret. The repository release lock and OCI source/revision checks
remain the authority; public package visibility does not weaken digest pinning.

The current package's public visibility is deliberate and irreversible under
GitHub's package visibility model. Production must not silently introduce a GHCR
credential by replacing it with a private package. Such a replacement would be a
new architecture decision with an explicit secret-management contract. Until
such a decision is reviewed, an uncached private or otherwise unauthenticated
image must fail closed at the exact-digest pull. Organization policy may still
forbid creating additional public packages; that policy is separate from the
deliberate public visibility of this existing runtime package.

The sidecar has no published host port. It runs read-only, drops all Linux
capabilities, enables `no-new-privileges`, and receives only a bounded 64 MiB
`/tmp` tmpfs. Its server binds the Compose network only in explicit
`--trusted-reverse-proxy` mode, admits proxy peers only from
`SCHAUWERK_SCHAUBILD_TRUSTED_PROXY_CIDR` (default: Caddy's pinned address on
the VPS `ingress` network as a `/32`, `10.231.64.2/32`; see
[docs/deploy/vps.md](vps.md)), and is
configured with `--public-base-path /schaubild`. The sidecar sits on the
`ingress` network only, so Caddy is its single network peer.

Caddy owns the public boundary and starts independently of Schaubild health. A
missing or unhealthy renderer may therefore degrade only `/schaubild/*` with an
upstream error while the main site, API and basemap remain available.

- `/schaubild` redirects to `/schaubild/`;
- `handle_path /schaubild/*` strips the public prefix and proxies to
  `schaubild:8765`;
- the upstream `Host` is set to the runtime's admitted loopback-style host
  contract;
- any client-supplied `Forwarded` chain is removed and `X-Forwarded-For` is
  overwritten with exactly Caddy's observed `{remote_host}`; the runtime trusts
  this identity only when the direct peer belongs to the configured proxy CIDR;
- Schaubild responses use the runtime's `Cache-Control: no-store` and security
  headers;
- the outer Schaubild shell and all non-native-viewer Commonthing documents remain
  non-frameable with `frame-ancestors 'none'` and `X-Frame-Options: DENY`;
- generated native viewer resources under `/schaubild/native/*` are the one
  path-scoped framing exception: the shell embeds the viewer in a same-origin
  iframe, so Caddy replaces the upstream framing headers with
  `frame-ancestors 'self'` and `X-Frame-Options: SAMEORIGIN`;
- the path-specific CSP permits `connect-src 'self'` for the native render API
  and permits `frame-src 'self' https://embed.diagrams.net`: same-origin for the
  native viewer, plus the remote origin for explicit legacy
  Mermaid/JSON-Canvas/draw.io compatibility.

No renderer implementation is copied into Commonthing.

## Admission

Before the first mutating full VPS Compose action, `scripts/weltgewebe-up`
validates the repository-owned runtime lock and exports its exact digest reference
as `SCHAUWERK_SCHAUBILD_IMAGE`. The authoritative Compose render must then show
exactly that image on the `schaubild` service and `pull_policy: missing`. The
digest remains immutable deployment authority, while an already cached exact
digest can be reused when GHCR is temporarily unavailable. If the digest is not
cached, Compose still pulls that exact digest before the sidecar can start.

A missing, malformed, mutable, wrong-repository or wrong-base-path lock fails
closed. Bounded `api` and `migration` deployment scopes do not own the public
Schaubild cutover.

## Release convergence and promotion

A successful completed `workflow_dispatch` run of Schauwerk's
`native-schaubild-image.yml` is the producer-side acceptance event. Commonthing
does not treat a merge, a Pages deployment, a mutable container tag, or a merely
successful build as an accepted Schaubild production release.

The existing `production-live-contract.yml` checks this producer signal on its
five-minute schedule and on the normal production-live triggers. It compares the
latest accepted Schauwerk source commit with the source commit in
`infra/schauwerk-editor/release-lock.json` and writes a
`weltgewebe-schauwerk-release-convergence.v1` receipt:

- `current` means the accepted source commit is already represented by the
  consumer lock;
- `promotion_pending` means an accepted producer release exists that has not
  yet been promoted into the consumer lock;
- `invalid` means the producer evidence or consumer lock could not be verified.

A non-current convergence result never suppresses the ordinary public
frontend/API identity readback, and a young lag is not a Commonthing app
outage. The classifier (`classify_production_live_state.py`) judges both
observations in one step. A `promotion_pending` receipt that carries the full
proof and a `pending_since` (publish time of the first accepted release after
the locked one, so later publishes do not restart the clock) younger than
`--schaubild-pending-grace-seconds` (21600 in the workflow) leaves the app
state as classified and is reported as `schaubild: "pending"` in
`production-live-state.json`, without changing the alert fingerprint. Overdue,
undated, contradictory (`pending_since` after `desired_published_at`),
unproven, `invalid` or missing convergence evidence stays an
`invalid` alert with `schaubild: "only"`/`"also"`; app failures stay alerts
regardless. This keeps "new release not promoted" distinct from unrelated
production drift without a second state machine.

Promotion remains a consumer-authorized mutation rather than a producer
cross-repository write. `scripts/preflight/schauwerk_editor_promotion.py`
builds a plan from three exact evidence inputs: the accepted Schauwerk workflow
runs, GHCR package-version metadata, and OCI identity labels read from the exact
digest-qualified image. Planning fails unless the accepted full source-commit
tag resolves to one image digest and that image reports both
`org.opencontainers.image.revision=<source_commit>` and
`org.opencontainers.image.source=https://github.com/heimgewebe/schauwerk`.

When GitHub denies the separate `read:packages` API scope, the existing
`schauwerk_editor_promotion.py plan` also accepts `--public-oci-evidence` in
place of `--package-versions`. The evidence is collected directly from the
public GHCR tag using `skopeo inspect` (digest and OCI labels). The JSON
contains exactly `schema_version=weltgewebe-schauwerk-public-oci-tag.v1`,
`image_repository`, `source_commit` (the full commit tag), `digest`
and `labels`. The planner verifies the same accepted producer commit,
public repository, digest syntax, exact image-source/revision labels, and
independent digest-qualified image-identity evidence. The plan records
`package_evidence_source=public-oci-tag` and
`package_version_id=null`, never a fabricated GitHub package version.
The existing plan hash, lock-preimage CAS and fresh workflow-run readback
remain unchanged.


The optional `plan-public` command now collects the public workflow and OCI
evidence directly instead of requiring an operator to assemble three JSON
files. It uses the fixed producer workflow endpoint, the exact commit tag and
a separate credential-free digest-qualified Skopeo read on linux/amd64. It
rereads the accepted workflow before emitting the existing hash-bound plan.
It does not change the runtime lock. Choose a new plan output file.

```bash
nix shell github:NixOS/nixpkgs/1f607aa79b6356ed45d3cd3c8079c196e79efa2c#skopeo \
  --command python3 scripts/preflight/schauwerk_editor_promotion.py plan-public \
  --lock infra/schauwerk-editor/release-lock.json --output /tmp/schaubild-plan.json
```

With the normal consumer mutation authority, `apply-public` takes the existing
`--lock`, `--plan` and explicit `--expected-plan-sha256` arguments, retrieves
fresh workflow evidence and calls the unchanged CAS apply. These commands do
not grant PR, merge or production-release authority. Offline evidence-file
modes remain available. The caller needs `gh` and `skopeo` for planning, and
`gh` for apply.

The promotion plan binds the lock preimage SHA-256 and has its own plan digest.
Apply requires a fresh workflow-runs evidence snapshot and revalidates that the
latest accepted producer release still has exactly the plan's source commit and
workflow run id before any consumer-lock mutation. A newer accepted producer
release therefore invalidates the older plan instead of being silently skipped.
The lock mutation itself remains compare-and-swap: any lock change between plan
and apply fails instead of overwriting concurrent work. A current source/digest
pair is a byte-preserving no-op. Missing images, ambiguous package digests,
mismatched commit/source labels, stale producer evidence, stale plans, and
changed lock preimages all fail closed. A producer release accepted after that
fresh observation is detected by the recurring convergence observer and returns
the consumer to `promotion_pending`; this contract does not claim a distributed
transaction across GitHub and the consumer lock.

The convergence receipt alone does not prove image-digest correctness. Digest
admission is established by the promotion evidence and then rechecked on the
deployment path: before full VPS Compose mutation, `scripts/weltgewebe-up`
inspects or pulls the exact locked digest and validates its OCI source/revision
labels. Postdeploy and the production reconciler repeat that source/revision
check on the unique running Schaubild container in addition to exact image-ref,
health, manifest, native API, and asset checks.

## Post-deploy readback

A successful full deployment is not complete until all of these are observed:

1. the running `weltgewebe` Compose service `schaubild` is unique and healthy;
2. its configured image equals the exact reviewed `image@sha256:digest`;
3. `/schaubild/` returns 200 through the freshly deployed Caddy listener;
4. `/schaubild/manifest.json` reports
   `schauwerk-standalone-editor-manifest.v2`;
5. `editor_engine == schauwerk-native-diagram-v1`;
6. `cutover_status == native-primary-with-legacy-compatibility`;
7. the native renderer metadata reports
   `api_path == /schaubild/api/native-viewer`;
8. the public native POST/viewer path remains same-origin and bounded;
9. the generated native viewer response exposes exactly one same-origin framing
   contract (`frame-ancestors 'self'` plus `X-Frame-Options: SAMEORIGIN`) so
   the product shell can display the native result without widening framing for
   the rest of Commonthing.

The production reconciler includes the exact OCI image identity plus public native
manifest semantics in its same-commit no-op decision. A matching Commonthing
frontend/API commit is insufficient when Schaubild still runs another digest.

## Manual readback

```bash
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' \
  https://commonthing.net/schaubild
curl -fsSI https://commonthing.net/schaubild/
curl -fsS https://commonthing.net/schaubild/manifest.json
```

A browser readback must additionally confirm that canonical
`schauwerk-representation-input.v1` input reaches the native viewer rather than
the diagrams.net compatibility surface.

## Rollback

Rollback uses another reviewed immutable Schauwerk digest. Update the runtime lock
to the verified previous source commit and `image_digest`, then run the normal
full exact-revision Commonthing deployment. A locally cached exact rollback digest
remains usable during a temporary registry outage; an uncached digest still
requires the registry. Do not retag an existing mutable name and do not directly
mutate the running container.

If the shared-edge change itself causes a regression, restore the prior Commonthing
revision through the existing exact-revision production path. In either case,
repeat container-identity, manifest, CSP and public browser readback before calling
the rollback verified.
