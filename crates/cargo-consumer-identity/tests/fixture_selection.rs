use std::{
    io::Write,
    path::Path,
    process::{Command, Output, Stdio},
};

const PINNED_SOURCE: &str = "git+https://example.org/sdk?rev=aaa#aaa";

fn request(operation: &str, input: &[u8]) -> Output {
    let mut process = Command::new(env!("CARGO_BIN_EXE_sdk-cargo-consumer-identity"))
        .arg(operation)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    process.stdin.take().unwrap().write_all(input).unwrap();
    process.wait_with_output().unwrap()
}

fn select(operation: &str, fields: &[&str]) -> Output {
    request(operation, fields.join("\0").as_bytes())
}

fn rejected(output: Output, diagnostic: &str) {
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());
    assert_eq!(output.stderr, format!("{diagnostic}\n").as_bytes());
}

fn cargo_metadata(operation: &str, source: &str, extra_records: &[[&str; 5]]) -> Output {
    let root = env!("CARGO_MANIFEST_DIR");
    let manifest = Path::new(root).join("Cargo.toml");
    let mut fields = vec![root, root];
    fields.extend(["git", "sdk", PINNED_SOURCE, "", ""]);
    fields.extend([
        "package",
        "sdk",
        source,
        "1.0.0",
        manifest.to_str().unwrap(),
    ]);
    fields.extend(["package", "client", "", "1.0.0", manifest.to_str().unwrap()]);
    fields.extend(extra_records.iter().flatten().copied());
    select(operation, &fields)
}

#[test]
fn verified_windows_cargo_metadata_names_a_default_or_one_binary() {
    for (default, binaries, selection) in [
        (Some(""), ["fixture"].as_slice(), "=fixture"),
        (Some("fixture"), &["other", "fixture"], "=fixture"),
        (Some(""), &[], "="),
        (Some(""), &[""], "="),
        (Some(""), &["a", "b"], "="),
        (Some("wrong"), &["fixture"], "="),
        (None, &[], "="),
    ] {
        let mut records = Vec::new();
        if let Some(default) = default {
            records.push(["fixture", default, "", "", ""]);
        }
        records.extend(binaries.iter().map(|&name| ["bin", name, "", "", ""]));
        let output = cargo_metadata("Windows Cargo metadata", PINNED_SOURCE, &records);
        assert!(output.status.success(), "{output:?}");
        assert_eq!(output.stdout, selection.as_bytes());
        assert!(output.stderr.is_empty());
    }
}

#[test]
fn invalid_windows_cargo_identity_cannot_select_a_binary() {
    rejected(
        cargo_metadata(
            "Windows Cargo metadata",
            "git+https://example.org/sdk?rev=aaa#bbb",
            &[["fixture", "", "", "", ""], ["bin", "fixture", "", "", ""]],
        ),
        "The client Cargo metadata must retain the exact public SDK Git identities",
    );
}

#[test]
fn fixture_records_require_windows_cargo_metadata_and_one_fixture() {
    let fixture = ["fixture", "", "", "", ""];
    let bin = ["bin", "fixture", "", "", ""];
    for (operation, records) in [
        ("Cargo metadata", [fixture, bin].as_slice()),
        ("Windows Cargo metadata", &[bin, fixture]),
        ("Windows Cargo metadata", &[fixture, bin, fixture]),
    ] {
        rejected(
            cargo_metadata(operation, PINNED_SOURCE, records),
            "Invalid Cargo package evidence record",
        );
    }
}

#[test]
fn cargo_build_must_identify_one_executable_for_the_selected_client_binary() {
    let path = "C:\\fixture path\\検証.exe";
    let mut fields = vec![
        "Cargo target",
        "x86_64-pc-windows-msvc",
        "client-id",
        "fixture",
    ];
    for record in [
        ["dependency-id", "fixture", "bin", "dep.exe"],
        ["client-id", "other", "bin", "other.exe"],
        ["client-id", "fixture", "", "library"],
        ["client-id", "fixture", "bin", ""],
    ] {
        fields.extend(record);
    }
    let diagnostic = "Cargo must report the freshly built Windows Rust fixture executable";
    rejected(select("select-executable", &fields), diagnostic);
    fields.extend(["client-id", "fixture", "bin", path]);
    rejected(
        select("select-executable", &fields),
        "The Windows Rust fixture must be inside the fresh target directory",
    );
    fields.extend(["client-id", "fixture", "bin", path]);
    rejected(select("select-executable", &fields), diagnostic);
    fields.push("unpaired");
    rejected(
        select("select-executable", &fields),
        "Incomplete Cargo fixture artifact record",
    );
}

#[test]
fn corrupt_utf8_cannot_select_a_different_artifact_path() {
    let input = b"target\0x86_64-pc-windows-msvc\0client-id\0fixture\0client-id\0fixture\0bin\0C:\\fixture-\xff.exe";
    rejected(
        request("select-executable", input),
        "Cannot read Cargo package evidence",
    );
}
