---
id: docs.security.dalek-backend-advisory
title: "RUSTSEC-2026-0620: Dalek backend mitigation"
doc_type: security
status: active
summary: >
  Documents the temporary stable-Rust build guard for the exact locked Dalek
  version 4.1.3, the upstream AVX-512 advisory and the removal criteria.
relations:
  - type: relates_to
    target: apps/api/build.rs
  - type: relates_to
    target: scripts/ci/check_dalek_backend.py
  - type: relates_to
    target: deny.toml
---

# RUSTSEC-2026-0620: curve25519-dalek AVX-512 backend

The 2026-11-29 advisory identifies incorrect arithmetic in the AVX-512 backend. Version 4.1.3 only includes that implementation under the nightly configuration; stable AVX2 and serial arithmetic are unaffected. See [RUSTSEC-2026-0620](https://rustsec.org/advisories/RUSTSEC-2026-0620) and the [upstream analysis](https://github.com/dalek-cryptography/curve25519-dalek/issues/934).

## Exact scope

The locked registry artifact is curve25519-dalek 4.1.3 with SHA-256 `97fb8b7c4503de7d6ae7b42ab72a5a59857b4c937ec27a3d4539dba95b5ab2be`. The retrieved registry bytes were checked against this checksum. Its build.rs emits the nightly cfg only for a Nightly compiler, and src/backend/mod.rs and src/backend/vector/mod.rs compile the affected backend only under that cfg. The source supports stable compilation as an upstream mitigation. NATS 0.49.1 -> nkeys 0.4.5 -> ed25519-dalek 2.2.0 keeps curve25519-dalek on 4.x. The API also depends directly on ed25519-dalek 2.x. Merely upgrading that direct dependency cannot remove the transitive 4.x instance; even async-nats 0.53.0 still selects nkeys 0.4.

## Guard

The API build script requires a stable Rust release, rejects bootstrap, registry-wide compiler wrappers (workspace-only Clippy wrappers are unaffected), and explicit nightly/AVX-512 flags. It is compiled and executed by Cargo on actual API builds, including the pinned stable 1.89.0 production Docker builder. The separate audit checker executes that same guard, validates the exact lock identity and the stable production builder contract, and rejects drift. These checks cover accidental build-configuration changes, not a malicious compiler or a party able to change all checked-in source and the guards together.

The mitigation is temporary, not a version upgrade or a claim that the published crate is universally unaffected. Review no later than 2027-01-04; remove the mitigation once the entire dependency graph resolves to a corrected release (>=5.1.0). Do not alter unrelated advisories or image-scanner findings.

The local verification compiled the locked dependency graph with stable Rust 1.95.0; the actual Dalek build-script output selected simd without a nightly cfg. The exact production toolchain still requires its normal CI and image-build proof before integration. No unrelated scanner findings are suppressed.
