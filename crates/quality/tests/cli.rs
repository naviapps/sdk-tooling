#![cfg(unix)]

use sha2::{Digest, Sha256};
use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::{Command, Output};

#[test]
fn checks_and_formats_current_bytes_of_the_verified_source_selection() {
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let tools = root.join("tool directory");
    fs::create_dir(&tools).unwrap();
    let ruff = tools.join("ruff");
    fs::write(
        &ruff,
        r#"#!/bin/sh
printf '%s\n' "$*" >> "$SDK_QUALITY_TEST_LOG"
case "$1" in
    --version) printf '%s\n' 'ruff 0.17.6' ;;
    check) test "$2" = './source.py' && test "$#" = 2 ;;
    format)
        if test "$2" = '--check'; then
            test "$3" = './source.py' && grep -qx 'value = 1' "$3"
        else
            test "$2" = './source.py' && printf '%s\n' 'value = 1' > "$2"
        fi ;;
    *) exit 1 ;;
esac
"#,
    )
    .unwrap();
    fs::set_permissions(ruff, fs::Permissions::from_mode(0o755)).unwrap();
    fs::write(root.join("mise.toml"), "[tools]\nruff = \"0.17.6\"\n").unwrap();
    fs::write(root.join("source.py"), "value=1\n").unwrap();
    fs::write(root.join("unselected.py"), "value=2\n").unwrap();
    let manifest = br#"{"version":1,"files":["mise.toml","source.py"]}"#;
    let snapshot = root.join("selection.json");
    fs::write(&snapshot, manifest).unwrap();
    let digest: String = Sha256::digest(manifest)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    let log = root.join("commands");
    let path = env::join_paths(
        [tools]
            .into_iter()
            .chain(env::split_paths(&env::var_os("PATH").unwrap())),
    )
    .unwrap();

    let run = |operation| {
        Command::new(env!("CARGO_BIN_EXE_sdk-quality"))
            .arg(operation)
            .args(["--language", "python", "--root"])
            .arg(root)
            .env("PATH", &path)
            .env("VM_RUNNER_SOURCE_FILES", &snapshot)
            .env("VM_RUNNER_SOURCE_FILES_SHA256", &digest)
            .env("SDK_QUALITY_TEST_LOG", &log)
            .output()
            .unwrap()
    };

    let check = run("check");
    assert!(!check.status.success(), "{check:?}");
    assert!(String::from_utf8_lossy(&check.stderr).contains("failed with exit status"));
    assert_eq!(
        recorded_commands(&log),
        [
            "--version",
            "check ./source.py",
            "format --check ./source.py"
        ],
    );

    fs::write(&log, "").unwrap();
    assert_success(run("format"));
    assert_eq!(recorded_commands(&log), ["--version", "format ./source.py"]);
    assert_eq!(
        fs::read_to_string(root.join("source.py")).unwrap(),
        "value = 1\n"
    );
    assert_eq!(
        fs::read_to_string(root.join("unselected.py")).unwrap(),
        "value=2\n"
    );
    assert_success(run("check"));
}

#[test]
fn rust_format_can_be_checked_separately_from_dependency_quality() {
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path().canonicalize().unwrap();
    let tools = root.join("tools");
    fs::create_dir(&tools).unwrap();
    for name in ["cargo", "cargo-machete"] {
        let executable = tools.join(name);
        fs::write(
            &executable,
            r#"#!/bin/sh
printf '%s %s\n' "${0##*/}" "$*" >> "$SDK_QUALITY_TEST_LOG"
if test "$1" = '--version'; then
    printf '%s\n' 'cargo-machete 0.10.1'
fi
"#,
        )
        .unwrap();
        fs::set_permissions(executable, fs::Permissions::from_mode(0o755)).unwrap();
    }
    fs::write(root.join("Cargo.toml"), "[workspace]\n").unwrap();
    fs::write(
        root.join("mise.toml"),
        "[tools]\n\"github:bnjbvr/cargo-machete\" = \"0.10.1\"\n",
    )
    .unwrap();
    let manifest = br#"{"version":1,"files":["Cargo.toml","mise.toml"]}"#;
    let snapshot = root.join("selection.json");
    fs::write(&snapshot, manifest).unwrap();
    let digest: String = Sha256::digest(manifest)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    let log = root.join("commands");
    let path = env::join_paths(
        [tools]
            .into_iter()
            .chain(env::split_paths(&env::var_os("PATH").unwrap())),
    )
    .unwrap();
    let run = |arguments: &[&str]| {
        fs::write(&log, "").unwrap();
        Command::new(env!("CARGO_BIN_EXE_sdk-quality"))
            .args(arguments)
            .args(["--language", "rust", "--root"])
            .arg(&root)
            .env("PATH", &path)
            .env("VM_RUNNER_SOURCE_FILES", &snapshot)
            .env("VM_RUNNER_SOURCE_FILES_SHA256", &digest)
            .env("SDK_QUALITY_TEST_LOG", &log)
            .output()
            .unwrap()
    };

    let format = format!(
        "cargo fmt --manifest-path {} --all",
        root.join("Cargo.toml").display()
    );
    let machete = format!("cargo-machete {}", root.display());
    assert_success(run(&["check"]));
    assert_eq!(
        recorded_commands(&log),
        [
            format!("{format} -- --check"),
            "cargo-machete --version".into(),
            machete.clone()
        ],
    );
    assert_success(run(&["check", "--skip-rust-format"]));
    assert_eq!(
        recorded_commands(&log),
        ["cargo-machete --version".to_owned(), machete],
    );
    assert_success(run(&["format"]));
    assert_eq!(recorded_commands(&log), [format]);
    assert!(!run(&["format", "--skip-rust-format"]).status.success());
    assert!(recorded_commands(&log).is_empty());
}

fn recorded_commands(log: &Path) -> Vec<String> {
    fs::read_to_string(log)
        .unwrap()
        .lines()
        .map(str::to_owned)
        .collect()
}

fn assert_success(output: Output) {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}
