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
    failed(output, 2, diagnostic);
}

fn rejected_graph(output: Output, diagnostic: &str) {
    failed(output, 3, diagnostic);
}

fn failed(output: Output, status: i32, diagnostic: &str) {
    assert_eq!(output.status.code(), Some(status));
    assert!(output.stdout.is_empty());
    assert_eq!(output.stderr, format!("{diagnostic}\n").as_bytes());
}

fn cargo_metadata(operation: &str, source: &str, extra_records: &[[&str; 5]]) -> Output {
    let root = env!("CARGO_MANIFEST_DIR");
    let manifest = Path::new(root).join("Cargo.toml");
    let mut fields = vec![root, root];
    let mode = operation.ends_with(" mode");
    fields.extend(["git", "sdk", PINNED_SOURCE, "", ""]);
    fields.extend([
        "package",
        "sdk",
        source,
        "1.0.0",
        manifest.to_str().unwrap(),
    ]);
    if mode {
        fields.push("sdk");
    }
    fields.extend(["package", "client", "", "1.0.0", manifest.to_str().unwrap()]);
    if mode {
        fields.push("client");
    }
    fields.extend(extra_records.iter().flatten().copied());
    if mode {
        fields.extend(["normal-graph", "client", "node", "client", "", ""]);
    }
    select(operation, &fields)
}

#[test]
fn verified_windows_cargo_metadata_names_a_default_or_one_binary() {
    for (default, binaries, selection) in [
        (Some(""), ["fixture"].as_slice(), "=fixture"),
        (Some("fixture"), &["other", "fixture"], "=fixture"),
        (
            Some("line\nbreak"),
            &["other", "line\nbreak"],
            "=line\nbreak",
        ),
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
        for (operation, expected) in [
            ("Windows Cargo metadata", selection.to_owned()),
            (
                "Windows Cargo metadata mode",
                format!("=\n\n{}", &selection[1..]),
            ),
        ] {
            normal_names(
                cargo_metadata(operation, PINNED_SOURCE, &records),
                &expected,
            );
        }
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

fn normal_graph(packages: &[(&str, &str)], records: &[[&str; 4]]) -> Output {
    let packages = [
        &[("client", "outside-client"), ("recognition", "recognition")],
        packages,
    ]
    .concat();
    let mut graph = vec!["client"];
    for (id, _) in &packages {
        graph.extend(["node", id, "", ""]);
    }
    for record in [
        ["edge", "client", "recognition", ""],
        ["public-package", "recognition", "", ""],
        ["public-package", "rendering", "", ""],
        ["require-package", "recognition", "", ""],
    ] {
        graph.extend(record);
    }
    graph.extend(records.iter().flatten().copied());
    metadata_mode(&packages, &graph)
}

fn metadata_mode(packages: &[(&str, &str)], graph: &[&str]) -> Output {
    let root = env!("CARGO_MANIFEST_DIR");
    let manifest = Path::new(root).join("Cargo.toml");
    let mut fields = vec![root, root];
    for &(id, name) in packages {
        fields.extend(["package", name, "", "1.0.0", manifest.to_str().unwrap(), id]);
    }
    fields.push("normal-graph");
    fields.extend(graph);
    select("Cargo metadata mode", &fields)
}

fn normal_names(output: Output, expected: &str) {
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty());
    assert_eq!(output.stdout, expected.as_bytes());
}

#[test]
fn normal_dependencies_follow_ids_and_skip_dev_build_and_disconnected_nodes() {
    normal_names(
        normal_graph(
            &[
                ("rendering", "rendering"),
                ("ffi", "gesture-recognition-ffi"),
                ("leaf 1", "leaf"),
                ("leaf 2", "leaf"),
                ("inactive", "inactive"),
            ],
            &[
                ["edge", "client", "rendering", "dev"],
                ["edge", "client", "ffi", "build"],
                ["edge", "rendering", "inactive", ""],
                ["edge", "recognition", "leaf 1", "build"],
                ["edge", "recognition", "leaf 1", ""],
                ["edge", "recognition", "leaf 1", ""],
                ["edge", "leaf 1", "leaf 2", ""],
                ["edge", "leaf 2", "client", ""],
                ["exclude-package-affixes", "gesture-", "-ffi", ""],
                ["exclude-package", "inactive", "", ""],
            ],
        ),
        "=leaf\nleaf\nrecognition\n\n",
    );
    normal_names(
        metadata_mode(
            &[("client", "outside-client")],
            &["client", "node", "client", "", ""],
        ),
        "=\n\n",
    );
}

#[test]
fn normal_dependencies_require_declared_public_packages_with_no_duplicates() {
    let diagnostic = "The selected normal graph differs from the declared public SDK packages";
    rejected_graph(
        normal_graph(&[], &[["require-package", "rendering", "", ""]]),
        diagnostic,
    );
    for unexpected in ["recognition", "rendering"] {
        rejected_graph(
            normal_graph(
                &[("unexpected", unexpected)],
                &[["edge", "recognition", "unexpected", ""]],
            ),
            diagnostic,
        );
    }
}

#[test]
fn normal_dependencies_enforce_raster_features_and_packages_independently() {
    let fixture = [
        ["edge", "client", "rendering", ""],
        ["require-package", "rendering", "", ""],
    ];
    let require_raster = ["require-feature", "rendering", "raster", ""];
    let require_skia = ["require-package", "tiny-skia", "", ""];
    let exclude_raster = ["exclude-feature", "rendering", "raster", ""];
    let exclude_skia = ["exclude-package", "tiny-skia", "", ""];
    let enable_raster = ["feature", "rendering", "raster", ""];
    let enable_skia = ["edge", "rendering", "skia", ""];
    let check = |extra: &[[&str; 4]]| {
        normal_graph(
            &[("rendering", "rendering"), ("skia", "tiny-skia")],
            &[fixture.as_slice(), extra].concat(),
        )
    };
    normal_names(
        check(&[exclude_raster, exclude_skia]),
        "=recognition\nrendering\n\n",
    );
    normal_names(
        check(&[enable_raster, enable_skia, require_raster, require_skia]),
        "=recognition\nrendering\ntiny-skia\n\n",
    );
    rejected_graph(
        check(&[enable_skia, require_raster, require_skia]),
        "The selected normal graph is missing required Cargo feature \"rendering\"/\"raster\"",
    );
    rejected_graph(
        check(&[enable_raster, require_raster, require_skia]),
        "The selected normal graph is missing required Cargo package \"tiny-skia\"",
    );
    rejected_graph(
        check(&[enable_raster, exclude_raster, exclude_skia]),
        "The selected normal graph contains excluded Cargo feature \"rendering\"/\"raster\"",
    );
    rejected_graph(
        check(&[enable_skia, exclude_raster, exclude_skia]),
        "The selected normal graph contains excluded Cargo package \"tiny-skia\"",
    );
}

#[test]
fn normal_dependency_affixes_match_a_prefix_and_suffix_together() {
    let check = |name| {
        normal_graph(
            &[("dependency", name)],
            &[
                ["edge", "recognition", "dependency", ""],
                ["exclude-package-affixes", "gesture-", "-ffi", ""],
                ["exclude-package-affixes", "gesture-", "-windows", ""],
            ],
        )
    };
    normal_names(check("gesture-utils"), "=gesture-utils\nrecognition\n\n");
    normal_names(check("other-ffi"), "=other-ffi\nrecognition\n\n");
    for name in ["gesture-client-ffi", "gesture-client-windows"] {
        rejected_graph(
            check(name),
            &format!("The selected normal graph contains excluded Cargo package {name:?}"),
        );
    }
}

#[test]
fn malformed_normal_dependency_evidence_fails_without_a_result() {
    rejected_graph(
        metadata_mode(&[], &["client", "node", "client", ""]),
        "Incomplete Cargo normal graph record",
    );
    rejected_graph(
        metadata_mode(&[], &["unknown"]),
        "The Cargo normal graph must identify the client and every resolved package",
    );
    rejected_graph(
        normal_graph(&[], &[["edge", "client", "unlisted", "dev"]]),
        "A Cargo dependency edge refers to an unknown resolve node",
    );
    for record in [
        ["edge", "client", "recognition", "runtime"],
        ["exclude-package-affixes", "gesture-", "", ""],
        ["require-feature", "recognition", "", ""],
    ] {
        rejected_graph(
            normal_graph(&[], &[record]),
            "Invalid Cargo normal graph record",
        );
    }
    rejected_graph(
        normal_graph(&[("leaf", "leaf\nextra")], &[]),
        "Invalid Cargo normal graph record",
    );
    rejected_graph(
        normal_graph(&[("recognition", "duplicate")], &[]),
        "Duplicate package ID in the Cargo normal graph",
    );
}
