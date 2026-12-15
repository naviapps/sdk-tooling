use std::{
    io::Write,
    process::{Command, Output, Stdio},
};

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

#[test]
fn cargo_metadata_names_a_default_or_one_binary() {
    for fields in [["", "fixture"].as_slice(), &["fixture", "other", "fixture"]] {
        let output = select("select-binary", fields);
        assert!(output.status.success(), "{output:?}");
        assert_eq!(output.stdout, b"fixture");
        assert!(output.stderr.is_empty());
    }
    for fields in [[""].as_slice(), &["", "a", "b"], &["wrong", "fixture"]] {
        rejected(
            select("select-binary", fields),
            "Select the external Rust fixture binary with default-run",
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
