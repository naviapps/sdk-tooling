use serde_json::{Value, json};
use std::{
    fs,
    path::Path,
    process::{Command, Output, Stdio},
};

const CLIENT: &str = "client-id";
const TARGET: &str = "x86_64-pc-windows-msvc";

fn request(input: &Value) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_sdk-cargo-registry"))
        .arg("installed-consumer")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    serde_json::to_writer(child.stdin.take().unwrap(), input).unwrap();
    child.wait_with_output().unwrap()
}

fn response(output: Output) -> Value {
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    serde_json::from_slice(&output.stdout).unwrap()
}

fn rejected(output: Output, diagnostic: &str) {
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert!(stderr.contains(diagnostic), "{stderr}");
}

fn package(root: &Path, id: &str, name: &str) -> Value {
    let manifest = root.join(id).join("Cargo.toml");
    fs::create_dir_all(manifest.parent().unwrap()).unwrap();
    fs::write(&manifest, "").unwrap();
    json!({"id": id, "name": name, "version": "1.0.0", "manifest_path": manifest})
}

fn verify(roots: [&Path; 2], metadata: &Value, mode: Value, windows: bool) -> Value {
    json!({
        "operation": "verify",
        "pins": {"git": {}, "registry": {}},
        "metadata": metadata.to_string(),
        "roots": roots,
        "mode": mode,
        "windows": windows,
    })
}

#[test]
fn uses_the_windows_client_default_or_sole_binary() {
    let temp = tempfile::tempdir().unwrap();
    let client = temp.path().join("client");
    let cache = temp.path().join("cache");
    let mut client_package = package(&client, CLIENT, "client");
    let mut dependency = package(&cache, "dep", "dep");
    dependency["targets"] = json!([{"name": "dep-tool", "kind": ["bin"]}]);
    for (default, names, selected) in [
        (None, ["fixture"].as_slice(), Some("fixture")),
        (Some("検証"), &["other", "検証"], Some("検証")),
        (None, &["other", "fixture"], None),
        (Some("example"), &["fixture"], None),
        (None, &[], None),
    ] {
        client_package["default_run"] = json!(default);
        let mut targets = vec![json!({"name": "example", "kind": ["example"]})];
        targets.extend(
            names
                .iter()
                .map(|name| json!({"name": name, "kind": ["bin"]})),
        );
        client_package["targets"] = json!(targets);
        let metadata =
            json!({"packages": [dependency, client_package], "resolve": {"root": CLIENT}});
        let actual = response(request(&verify(
            [&client, &cache],
            &metadata,
            Value::Null,
            true,
        )));
        assert_eq!(actual["package_count"], 2);
        assert_eq!(
            actual["binary"],
            selected.map_or(
                Value::Null,
                |name| json!({"package_id": CLIENT, "name": name})
            ),
            "default: {default:?}, binaries: {names:?}"
        );
    }
}

fn artifact(package: &str, name: &str, kind: &str, executable: Option<&Path>) -> Value {
    json!({
        "reason": "compiler-artifact",
        "package_id": package,
        "target": {"name": name, "kind": [kind]},
        "executable": executable,
    })
}

#[test]
fn selects_one_target_native_executable_from_a_successful_cargo_build() {
    let temp = tempfile::tempdir().unwrap();
    let target_directory = temp.path().join("Cargo target");
    let executable = target_directory.join(TARGET).join("debug/検証.exe");
    fs::create_dir_all(executable.parent().unwrap()).unwrap();
    let mut image = [0; 70];
    image[..2].copy_from_slice(b"MZ");
    image[0x3c] = 64;
    image[64..68].copy_from_slice(b"PE\0\0");
    image[68..].copy_from_slice(&0x8664_u16.to_le_bytes());
    fs::write(&executable, image).unwrap();

    let run = |records: &[Value]| {
        let messages = records
            .iter()
            .map(Value::to_string)
            .collect::<Vec<_>>()
            .join("\n");
        request(&json!({
            "operation": "select-executable",
            "target_directory": target_directory,
            "target": TARGET,
            "binary": {"package_id": CLIENT, "name": "fixture"},
            "messages": format!("Cargo progress\n{messages}\n"),
        }))
    };
    let mut artifacts = vec![
        artifact("dependency-id", "fixture", "bin", Some(&executable)),
        artifact(CLIENT, "other", "bin", Some(&executable)),
        artifact(CLIENT, "fixture", "lib", Some(&executable)),
        artifact(CLIENT, "fixture", "bin", None),
    ];
    let finished = json!({"reason": "build-finished", "success": true});
    let matching = artifact(CLIENT, "fixture", "bin", Some(&executable));
    let ambiguous = "Cargo must report the freshly built Windows Rust fixture executable";
    artifacts.push(finished.clone());
    rejected(run(&artifacts), ambiguous);

    artifacts.insert(0, matching.clone());
    assert_eq!(response(run(&artifacts)), json!(&executable));
    artifacts.insert(0, matching.clone());
    rejected(run(&artifacts), ambiguous);

    let unfinished = "Cargo didn't report a successful native build";
    rejected(run(std::slice::from_ref(&matching)), unfinished);
    rejected(
        run(&[
            matching.clone(),
            json!({"reason": "build-finished", "success": false}),
        ]),
        unfinished,
    );

    let outside = temp.path().join("outside.exe");
    fs::write(&outside, image).unwrap();
    rejected(
        run(&[
            artifact(CLIENT, "fixture", "bin", Some(&outside)),
            finished.clone(),
        ]),
        "The Windows Rust fixture must be inside the fresh target directory",
    );

    image[68..].copy_from_slice(&0xaa64_u16.to_le_bytes());
    fs::write(&executable, image).unwrap();
    rejected(
        run(&[matching, finished]),
        "Expected target-native x64 PE image",
    );
}

fn node(id: &str, features: &[&str], deps: &[Value]) -> Value {
    json!({"id": id, "features": features, "deps": deps})
}

fn edge(target: &str, kinds: &[Option<&str>]) -> Value {
    let kinds: Vec<_> = kinds.iter().map(|kind| json!({"kind": kind})).collect();
    json!({"pkg": target, "dep_kinds": kinds})
}

#[test]
fn normal_dependencies_follow_package_ids_and_skip_dev_build_and_inactive_edges() {
    let temp = tempfile::tempdir().unwrap();
    let client = temp.path().join("client");
    let cache = temp.path().join("cache");
    let mut client_package = package(&client, CLIENT, "client");
    client_package["targets"] = json!([{"name": "fixture", "kind": ["bin"]}]);
    let mut metadata = json!({
        "packages": [
            client_package,
            package(&cache, "recognition", "recognition"),
            package(&cache, "leaf-old", "leaf"),
            package(&cache, "leaf-new", "leaf"),
            package(&cache, "rendering", "rendering"),
            package(&cache, "ffi", "gesture-ffi"),
            package(&cache, "inactive", "inactive"),
        ],
        "resolve": {"root": CLIENT, "nodes": [
            node(CLIENT, &[], &[
                edge("recognition", &[None]),
                edge("rendering", &[Some("dev")]),
                edge("ffi", &[Some("build")]),
                edge("inactive", &[]),
            ]),
            node("recognition", &["enabled"], &[edge("leaf-old", &[Some("build"), None])]),
            node("leaf-old", &[], &[edge("leaf-new", &[None])]),
            node("leaf-new", &[], &[edge(CLIENT, &[None])]),
            node("rendering", &[], &[edge("inactive", &[None])]),
            node("ffi", &[], &[]),
            node("inactive", &[], &[]),
        ]},
    });
    let mode = json!({
        "public_packages": ["recognition", "rendering"],
        "packages": ["recognition"],
        "required_packages": [],
        "excluded_packages": ["inactive"],
        "required_features": [["recognition", "enabled"]],
        "excluded_features": [],
        "excluded_package_affixes": [["gesture-", "-ffi"]],
    });
    let run = |metadata: &Value| {
        response(request(&verify(
            [&client, &cache],
            metadata,
            mode.clone(),
            true,
        )))
    };
    let binary = json!({"package_id": CLIENT, "name": "fixture"});
    assert_eq!(
        run(&metadata),
        json!({
            "package_count": 7,
            "normal_dependencies": ["leaf", "leaf", "recognition"],
            "graph_error": null,
            "binary": binary,
        })
    );

    metadata["resolve"]["nodes"][4]["deps"] = json!([edge("unknown", &[Some("dev")])]);
    assert_eq!(
        run(&metadata),
        json!({
            "package_count": 7,
            "normal_dependencies": null,
            "graph_error": "A Cargo dependency edge refers to an unknown resolve node",
            "binary": binary,
        })
    );

    metadata["packages"][1]["source"] = json!("git+https://example.invalid/wrong#unlisted");
    rejected(
        request(&verify([&client, &cache], &metadata, mode, true)),
        "The client Cargo metadata must retain the exact public SDK Git identities",
    );
}
