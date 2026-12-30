#!/usr/bin/env rust-script
//! Check the packaged `.crate` archive against the crates.io upload limit
//!
//! crates.io rejects `cargo publish` uploads larger than 10 MiB (10485760 bytes)
//! with an HTTP 413 error. This guard runs `cargo package` to build the archive
//! and fails the release before publishing when the archive is too large, so the
//! release pipeline surfaces a clear, actionable error instead of a late 413.
//!
//! Supports both single-language and multi-language repository structures:
//! - Single-language: Cargo.toml in repository root
//! - Multi-language: Cargo.toml in rust/ subfolder
//!
//! Usage: rust-script scripts/check-crate-size.rs [--rust-root <path>] [--verify]
//!
//! Outputs (written to `GITHUB_OUTPUT`):
//!   - `crate_size_bytes`: size of the generated `.crate` archive in bytes
//!   - `crate_size_check`: 'pass' or 'fail'
//!
//! Reference: <https://doc.rust-lang.org/cargo/reference/publishing.html#packaging-a-crate>
//!
//! ```cargo
//! [features]
//! default = ["standalone-script"]
//! standalone-script = []
//!
//! [dependencies]
//! regex = "1.13.2"
//! serde_json = "1.0.157"
//! ```

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
#[cfg(not(test))]
use std::process::exit;

#[cfg(any(not(test), feature = "standalone-script"))]
#[path = "rust-paths.rs"]
mod rust_paths;
#[cfg(all(test, not(feature = "standalone-script")))]
use super::rust_paths;

/// crates.io hard upload limit for a `.crate` archive (10 MiB).
/// See <https://doc.rust-lang.org/cargo/reference/publishing.html#packaging-a-crate>
const MAX_CRATE_BYTES: u64 = 10 * 1024 * 1024;
/// Warn once the archive grows past 80% of the limit so projects can react
/// before a release is actually blocked.
const WARN_CRATE_BYTES: u64 = MAX_CRATE_BYTES * 8 / 10;
/// `cargo package` may contact the registry index while resolving package
/// metadata, so retry it before treating a transient network failure as final.
const CARGO_PACKAGE_MAX_ATTEMPTS: u8 = 3;
#[cfg(not(test))]
const CARGO_PACKAGE_RETRY_DELAY_SECONDS: u64 = 5;

#[derive(Debug, PartialEq, Eq)]
enum SizeStatus {
    WithinLimit,
    Warning,
    Violation,
}

const fn classify_size(size_bytes: u64) -> SizeStatus {
    if size_bytes > MAX_CRATE_BYTES {
        SizeStatus::Violation
    } else if size_bytes > WARN_CRATE_BYTES {
        SizeStatus::Warning
    } else {
        SizeStatus::WithinLimit
    }
}

fn format_mib(size_bytes: u64) -> String {
    #[allow(clippy::cast_precision_loss)]
    let mib = size_bytes as f64 / (1024.0 * 1024.0);
    format!("{mib:.2} MiB ({size_bytes} bytes)")
}

fn run_cargo_package_with_retries<F, S>(
    mut run_package: F,
    max_attempts: u8,
    mut wait_before_retry: S,
) -> std::io::Result<bool>
where
    F: FnMut() -> std::io::Result<bool>,
    S: FnMut(u8),
{
    let max_attempts = max_attempts.max(1);

    for attempt in 1..=max_attempts {
        if run_package()? {
            return Ok(true);
        }

        if attempt < max_attempts {
            eprintln!(
                "::warning::cargo package failed on attempt {attempt}/{max_attempts}; retrying"
            );
            wait_before_retry(attempt);
        }
    }

    Ok(false)
}

#[cfg(not(test))]
#[path = "github-output.rs"]
mod github_output;

#[cfg(not(test))]
fn set_output(key: &str, value: &str) -> std::io::Result<()> {
    github_output::write_output(key, value)?;
    println!("Output: {key}={value}");
    Ok(())
}

/// Resolve Cargo's effective target directory in the same context as packaging.
fn cargo_target_directory(cargo: &mut Command) -> std::io::Result<PathBuf> {
    let output = cargo
        .args([
            "metadata",
            "--offline",
            "--no-deps",
            "--format-version",
            "1",
        ])
        .output()?;
    if !output.status.success() {
        return Err(std::io::Error::other(format!(
            "cargo metadata failed ({}): {}",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        )));
    }
    let metadata: serde_json::Value = serde_json::from_slice(&output.stdout)?;
    metadata["target_directory"]
        .as_str()
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .ok_or_else(|| {
            std::io::Error::other("cargo metadata returned no absolute target_directory")
        })
}

fn find_crate_archive(target_directory: &Path, name: &str, version: &str) -> Option<PathBuf> {
    let archive = target_directory
        .join("package")
        .join(format!("{name}-{version}.crate"));
    archive.is_file().then_some(archive)
}

fn package_diagnostic(line: &str) -> String {
    match line {
        "warning: ignoring test `integration` as `tests/integration/mod.rs` is not included in the published package"
        | "warning: ignoring test `unit` as `tests/unit/mod.rs` is not included in the published package" => {
            line.replacen("warning:", "note:", 1)
        }
        _ => line.to_owned(),
    }
}

fn run_package(cmd: &mut Command) -> std::io::Result<bool> {
    use std::io::Write;
    let output = cmd.stdout(std::process::Stdio::inherit()).output()?;
    let mut stderr = std::io::stderr().lock();
    for line in output.stderr.split_inclusive(|byte| *byte == b'\n') {
        if let Ok(text) = std::str::from_utf8(line) {
            let message = text.trim_end_matches(['\r', '\n']);
            write!(
                stderr,
                "{}{}",
                package_diagnostic(message),
                &text[message.len()..]
            )?;
        } else {
            stderr.write_all(line)?;
        }
    }
    Ok(output.status.success())
}

fn package_command(name: &str, verify: bool) -> Command {
    let mut cmd = Command::new("cargo");
    cmd.arg("package");
    if verify {
        cmd.arg("--locked");
    } else {
        cmd.args(["--allow-dirty", "--no-verify"]);
    }
    cmd.arg("-p").arg(name);
    cmd
}

#[cfg(not(test))]
fn main() -> std::io::Result<()> {
    let rust_root = match rust_paths::get_rust_root(None, true) {
        Ok(root) => root,
        Err(e) => {
            eprintln!("Error: {e}");
            exit(1);
        }
    };
    let cargo_toml = rust_paths::get_cargo_toml_path(&rust_root);
    let package_manifest = match rust_paths::get_package_manifest_path(&cargo_toml) {
        Ok(path) => path,
        Err(e) => {
            eprintln!("Error: {e}");
            exit(1);
        }
    };
    let package_info = match rust_paths::read_package_info(&package_manifest) {
        Ok(info) => info,
        Err(e) => {
            eprintln!("Error: {e}");
            exit(1);
        }
    };
    let name = package_info.name;
    let version = package_info.version;

    println!("Package: {name}@{version}");
    println!(
        "\nBuilding `.crate` archive to verify it stays under the crates.io {} limit...\n",
        format_mib(MAX_CRATE_BYTES)
    );

    // The pre-version build checks the archive itself. Later size-only
    // checks can run with modified release metadata before publication.
    let verify = std::env::args().any(|arg| arg == "--verify");
    let target_directory = cargo_target_directory(Command::new("cargo").current_dir(&rust_root))?;
    let mut cmd = package_command(&name, verify);
    cmd.current_dir(&rust_root);

    let package_succeeded = match run_cargo_package_with_retries(
        || run_package(&mut cmd),
        CARGO_PACKAGE_MAX_ATTEMPTS,
        |_| {
            std::thread::sleep(std::time::Duration::from_secs(
                CARGO_PACKAGE_RETRY_DELAY_SECONDS,
            ))
        },
    ) {
        Ok(success) => success,
        Err(e) => {
            eprintln!("::error::Failed to execute cargo package: {e}");
            exit(1);
        }
    };
    if !package_succeeded {
        eprintln!("::error::cargo package failed; cannot determine crate archive size");
        exit(1);
    }

    let Some(archive) = find_crate_archive(&target_directory, &name, &version) else {
        eprintln!(
            "::error::Could not find generated archive {name}-{version}.crate under {}",
            target_directory.display()
        );
        exit(1);
    };

    let size_bytes = match fs::metadata(&archive) {
        Ok(meta) => meta.len(),
        Err(e) => {
            eprintln!("::error::Could not read size of {}: {e}", archive.display());
            exit(1);
        }
    };

    set_output("crate_size_bytes", &size_bytes.to_string())?;
    println!("Archive: {}", archive.display());
    println!("Size: {}", format_mib(size_bytes));
    println!("Limit: {}", format_mib(MAX_CRATE_BYTES));

    match classify_size(size_bytes) {
        SizeStatus::Violation => {
            let message = format!(
                "Packaged crate archive is {} which exceeds the crates.io upload limit of {}. \
                 Reduce the package by adding a narrow `include` allowlist in Cargo.toml (or \
                 `exclude` large files such as docs, case studies, generated artifacts, and \
                 experiments). See https://doc.rust-lang.org/cargo/reference/manifest.html#the-exclude-and-include-fields",
                format_mib(size_bytes),
                format_mib(MAX_CRATE_BYTES)
            );
            println!("::error::{message}");
            eprintln!("\nERROR: {message}\n");
            set_output("crate_size_check", "fail")?;
            exit(1);
        }
        SizeStatus::Warning => {
            let message = format!(
                "Packaged crate archive is {} which is approaching the crates.io upload limit of {}. \
                 Consider trimming the package with an `include`/`exclude` allowlist in Cargo.toml.",
                format_mib(size_bytes),
                format_mib(MAX_CRATE_BYTES)
            );
            println!("::warning::{message}");
            println!("\nWARNING: {message}\n");
            set_output("crate_size_check", "pass")?;
            exit(0);
        }
        SizeStatus::WithinLimit => {
            println!("\nCrate archive is within the crates.io upload limit\n");
            set_output("crate_size_check", "pass")?;
            exit(0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pre_version_package_is_locked_and_verified() {
        let cmd = package_command("demo", true);
        assert_eq!(
            cmd.get_args().collect::<Vec<_>>(),
            ["package", "--locked", "-p", "demo"]
        );
    }

    #[test]
    fn only_checkout_tests_are_expected_omissions() {
        for target in ["integration", "unit", "third"] {
            let line = format!(
                "warning: ignoring test `{target}` as `tests/{target}/mod.rs` is not included in the published package"
            );
            assert_eq!(
                package_diagnostic(&line).starts_with("note:"),
                target != "third"
            );
            assert_eq!(package_diagnostic(&format!("{line}!")), format!("{line}!"));
        }
        assert!(!run_package(Command::new("cargo").arg("--invalid-flag")).unwrap());
    }

    #[test]
    fn limit_matches_crates_io_documented_bytes() {
        assert_eq!(MAX_CRATE_BYTES, 10_485_760);
    }

    #[test]
    fn warns_before_blocking() {
        assert_eq!(classify_size(0), SizeStatus::WithinLimit);
        assert_eq!(classify_size(WARN_CRATE_BYTES), SizeStatus::WithinLimit);
        assert_eq!(classify_size(WARN_CRATE_BYTES + 1), SizeStatus::Warning);
        assert_eq!(classify_size(MAX_CRATE_BYTES), SizeStatus::Warning);
    }

    #[test]
    fn blocks_above_hard_limit() {
        assert_eq!(classify_size(MAX_CRATE_BYTES + 1), SizeStatus::Violation);
        // The downstream formal-ai failure: 16.1 MiB compressed must be rejected.
        assert_eq!(
            classify_size(16 * 1024 * 1024 + 100 * 1024),
            SizeStatus::Violation
        );
    }

    #[test]
    fn format_mib_is_human_readable() {
        assert_eq!(format_mib(MAX_CRATE_BYTES), "10.00 MiB (10485760 bytes)");
    }

    #[test]
    fn cargo_package_is_retried_after_transient_failure() {
        let mut attempts = 0;
        let package_succeeded = run_cargo_package_with_retries(
            || {
                attempts += 1;
                Ok(attempts == 2)
            },
            CARGO_PACKAGE_MAX_ATTEMPTS,
            |_| {},
        )
        .unwrap();

        assert!(package_succeeded);
        assert_eq!(attempts, 2);
    }

    #[test]
    fn cargo_package_failure_is_reported_after_all_retries() {
        let mut attempts = 0;
        let mut waits = 0;
        let package_succeeded = run_cargo_package_with_retries(
            || {
                attempts += 1;
                Ok(false)
            },
            CARGO_PACKAGE_MAX_ATTEMPTS,
            |_| {
                waits += 1;
            },
        )
        .unwrap();

        assert!(!package_succeeded);
        assert_eq!(attempts, usize::from(CARGO_PACKAGE_MAX_ATTEMPTS));
        assert_eq!(waits, usize::from(CARGO_PACKAGE_MAX_ATTEMPTS - 1));
    }

    #[test]
    fn resolves_workspace_member_target_directory() {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!("check-crate-size-workspace-{nanos}"));
        fs::create_dir(&root).unwrap();
        #[cfg(unix)]
        let root = root.canonicalize().unwrap();
        let member = root.join("member");
        fs::create_dir_all(member.join("src")).unwrap();
        fs::write(
            root.join("Cargo.toml"),
            "[workspace]\nmembers = [\"member\"]\nresolver = \"2\"\n",
        )
        .unwrap();
        fs::write(
            member.join("Cargo.toml"),
            "[package]\nname = \"demo\"\nversion = \"0.1.0\"\n",
        )
        .unwrap();
        fs::write(member.join("src/lib.rs"), "").unwrap();
        assert_eq!(
            rust_paths::get_package_manifest_path(&member.join("Cargo.toml")).unwrap(),
            member.join("Cargo.toml")
        );
        let stale = member.join("target/package");
        fs::create_dir_all(&stale).unwrap();
        fs::write(stale.join("demo-0.1.0.crate"), "stale").unwrap();
        let package_and_check = |target_override: Option<&Path>, expected: &Path| {
            let cargo = || {
                let mut cmd = Command::new("cargo");
                cmd.current_dir(&member)
                    .env_remove("CARGO_TARGET_DIR")
                    .env_remove("CARGO_BUILD_TARGET_DIR");
                if let Some(path) = target_override {
                    cmd.env("CARGO_TARGET_DIR", path);
                }
                cmd
            };
            let target = cargo_target_directory(&mut cargo()).unwrap();
            assert_eq!(target, expected);
            let output = cargo()
                .args([
                    "package",
                    "--offline",
                    "--allow-dirty",
                    "--no-verify",
                    "-p",
                    "demo",
                ])
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            let archive = find_crate_archive(&target, "demo", "0.1.0").unwrap();
            assert_ne!(fs::read(archive).unwrap(), b"stale");
        };
        package_and_check(None, &root.join("target"));
        let absolute = root.join("custom-target");
        package_and_check(Some(&absolute), &absolute);
        package_and_check(
            Some(Path::new("relative-target")),
            &member.join("relative-target"),
        );
        fs::create_dir_all(root.join(".cargo")).unwrap();
        fs::write(
            root.join(".cargo/config.toml"),
            "[build]\ntarget-dir = \"configured-target\"\n",
        )
        .unwrap();
        package_and_check(None, &root.join("configured-target"));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn find_crate_archive_returns_none_when_missing() {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!("check-crate-size-missing-{nanos}"));
        fs::create_dir_all(&root).unwrap();
        let result = find_crate_archive(&root, "demo", "0.1.0");
        assert_eq!(result, None);
    }

    #[test]
    fn find_crate_archive_locates_generated_archive() {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!("check-crate-size-found-{nanos}"));
        let package_dir = root.join("package");
        fs::create_dir_all(&package_dir).unwrap();
        let archive = package_dir.join("demo-0.1.0.crate");
        fs::write(&archive, b"fake archive").unwrap();

        let result = find_crate_archive(&root, "demo", "0.1.0");
        assert_eq!(result, Some(archive));
    }
}
