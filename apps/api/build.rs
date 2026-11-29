// RUSTSEC-2026-0620: curve25519-dalek 4.1.3 only compiles its affected
// AVX-512 backend when its build.rs detects nightly rustc (or an injected
// nightly cfg). Keep ordinary stable AVX2/serial builds; fail closed if the
// upstream workaround can no longer be established. See docs/security/dalek-backend-advisory.md.
use std::{env, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    for key in [
        "RUSTC_BOOTSTRAP",
        "RUSTC_WRAPPER",
        "RUSTC_WORKSPACE_WRAPPER",
        "RUSTFLAGS",
        "CARGO_ENCODED_RUSTFLAGS",
    ] {
        println!("cargo:rerun-if-env-changed={key}");
    }
    let rustc = env::var_os("RUSTC").expect("Cargo must identify the compiler");
    let output = Command::new(rustc)
        .arg("-vV")
        .output()
        .expect("cannot identify Rust compiler");
    assert!(output.status.success(), "rustc -vV failed");
    let version = String::from_utf8(output.stdout).expect("rustc returned non-UTF8 metadata");
    let release = version
        .lines()
        .find_map(|line| line.strip_prefix("release: "))
        .expect("missing rustc release");
    let numbers: Vec<_> = release.split('.').collect();
    assert!(
        numbers.len() == 3
            && numbers
                .iter()
                .all(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit())),
        "RUSTSEC-2026-0620: stable numeric Rust release required, got {release}"
    );
    // Cargo's workspace-only wrapper (including clippy-driver) does not
    // compile registry dependencies. A registry-wide wrapper could change
    // the actual compiler or flags for Dalek, so reject that one.
    assert!(
        env::var_os("RUSTC_WRAPPER").is_none_or(|value| value.is_empty()),
        "RUSTSEC-2026-0620: unverified compiler wrapper RUSTC_WRAPPER"
    );
    assert!(
        env::var_os("RUSTC_BOOTSTRAP").is_none_or(|value| value.is_empty() || value == "-1"),
        "RUSTSEC-2026-0620: nightly bootstrap forbidden"
    );
    for key in ["CARGO_ENCODED_RUSTFLAGS", "RUSTFLAGS"] {
        if let Some(value) = env::var_os(key) {
            let flags = value.to_str().expect("non-UTF8 rust flags");
            assert!(
                !flags.contains("nightly") && !flags.contains("avx512"),
                "RUSTSEC-2026-0620: unsupported explicit nightly/AVX512 flags in {key}"
            );
        }
    }
}
