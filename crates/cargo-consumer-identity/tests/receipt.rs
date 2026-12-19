use sdk_cargo_consumer_identity::{
    BuildPackage, completed_artifacts, record, record_request, verify_request,
};
use std::{
    io::Write,
    path::Path,
    process::{Command, Output, Stdio},
};

fn run_cli(operation: &str, request: &[u8]) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_sdk-cargo-build-receipt"))
        .arg(operation)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(request).unwrap();
    child.wait_with_output().unwrap()
}

#[test]
fn records_the_same_ordered_units_as_the_cli() {
    let output = Path::new(env!("CARGO_MANIFEST_DIR"));
    let artifact = output.join("src/bin/sdk-cargo-build-receipt.rs");
    let manifest = output.join("Cargo.toml");
    let request = [
        "ffi",
        "src",
        output.to_str().unwrap(),
        artifact.to_str().unwrap(),
        "1",
        "ffi-id",
        manifest.to_str().unwrap(),
        "ffi",
        "1.0.0",
        "workspace",
        "ffi-id",
        manifest.to_str().unwrap(),
        "ffi_lib",
        "1",
        "cdylib",
        "1",
        "cdylib",
        "1",
        artifact.to_str().unwrap(),
        "2",
        "zeta",
        "alpha",
    ]
    .join("\0");
    let expected = concat!(
        r#"[{"name":"ffi","version":"1.0.0","source":"workspace","targetName":"ffi_lib","#,
        r#""compilation":"target","kind":["cdylib"],"features":["alpha","zeta"]}]"#,
    );
    let message = serde_json::json!({
        "reason": "compiler-artifact",
        "package_id": "ffi-id",
        "manifest_path": &manifest,
        "target": {"name": "ffi_lib", "kind": ["cdylib"], "crate_types": ["cdylib"]},
        "filenames": [&artifact],
        "features": ["zeta", "alpha"],
    });
    let messages =
        format!("{message}\n{{\"reason\":\"build-finished\",\"success\":true}}\n{message}");
    let artifacts = completed_artifacts(messages.as_bytes()).unwrap();
    assert_eq!(artifacts.len(), 1);
    let packages = [BuildPackage {
        id: "ffi-id",
        manifest_path: &manifest,
        name: "ffi",
        version: "1.0.0",
        source: None,
    }];
    let units = record("ffi", "src", output, &artifact, &packages, &artifacts).unwrap();
    assert_eq!(serde_json::to_string(&units).unwrap(), expected);
    assert!(record("ffi", "src", output, &artifact, &[], &artifacts).is_err());
    assert!(
        record(
            "ffi",
            "wrong-target",
            output,
            &artifact,
            &packages,
            &artifacts
        )
        .is_err()
    );
    assert!(completed_artifacts(message.to_string().as_bytes()).is_err());
    assert!(completed_artifacts(br#"{"reason":"build-finished","success":false}"#).is_err());
    assert_eq!(record_request(request.as_bytes()).unwrap(), expected);
    let output = run_cli("record", request.as_bytes());
    assert!(output.status.success());
    assert_eq!(output.stdout, expected.as_bytes());
    assert!(output.stderr.is_empty());

    let invalid = request.replacen("ffi-id", "wrong-id", 1);
    let error = record_request(invalid.as_bytes()).unwrap_err();
    let output = run_cli("record", invalid.as_bytes());
    assert_eq!(output.status.code(), Some(2));
    assert_eq!(String::from_utf8(output.stderr).unwrap().trim(), error);
    assert!(output.stdout.is_empty());
}

#[test]
fn verifies_the_same_graph_and_rejects_invalid_requests() {
    let request = [
        "ffi",
        "ffi_lib",
        "1",
        "target",
        "1",
        "target",
        "1",
        "ffi",
        "1",
        "target",
        "1",
        "ffi",
        "1.0.0",
        "workspace",
        "1",
        "target",
        "2",
        "alpha",
        "zeta",
        "1",
        "ffi",
        "1.0.0",
        "workspace",
        "ffi_lib",
        "target",
        "1",
        "cdylib",
        "2",
        "alpha",
        "zeta",
    ]
    .join("\0");
    verify_request(request.as_bytes()).unwrap();
    let output = run_cli("verify", request.as_bytes());
    assert!(output.status.success());
    assert!(output.stdout.is_empty() && output.stderr.is_empty());

    for invalid in [
        format!("{request}\0extra").into_bytes(),
        request.replace("ffi_lib", "").into_bytes(),
        vec![0xff],
    ] {
        let error = verify_request(&invalid).unwrap_err();
        let output = run_cli("verify", &invalid);
        assert_eq!(output.status.code(), Some(2));
        assert_eq!(String::from_utf8(output.stderr).unwrap().trim(), error);
        assert!(output.stdout.is_empty());
    }
}
