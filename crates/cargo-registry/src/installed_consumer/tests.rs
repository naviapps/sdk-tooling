use super::{Binary, Mode, Pins, Resolution, Result, select_executable, verify_metadata};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};

mod git;

const CLIENT: &str = "client-id";
const TARGET: &str = "x86_64-pc-windows-msvc";
const TARGET_BOUNDARY: &str = "The Windows Rust fixture must be inside the fresh target directory";

fn rejected<T>(result: Result<T>, diagnostic: &str) {
    let error = result.err().expect("Expected consumer admission to fail");
    assert!(error.to_string().contains(diagnostic), "{error}");
}

fn no_pins() -> Pins {
    Pins {
        git: BTreeMap::new(),
        registry: BTreeMap::new(),
    }
}

fn package(root: &Path, id: &str, name: &str) -> Value {
    let manifest = root.join(id).join("Cargo.toml");
    fs::create_dir_all(manifest.parent().unwrap()).unwrap();
    fs::write(&manifest, "").unwrap();
    json!({"id": id, "name": name, "version": "1.0.0", "manifest_path": manifest})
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
        let actual = verify_metadata(
            &metadata.to_string(),
            &[client.clone(), cache.clone()],
            &no_pins(),
            None,
            true,
        )
        .unwrap();
        assert_eq!(actual.package_count, 2);
        assert_eq!(
            actual
                .binary
                .as_ref()
                .map(|binary| (binary.package_id.as_str(), binary.name.as_str())),
            selected.map(|name| (CLIENT, name)),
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

fn pe_image(machine: u16) -> [u8; 70] {
    let mut image = [0; 70];
    image[..2].copy_from_slice(b"MZ");
    image[0x3c] = 64;
    image[64..68].copy_from_slice(b"PE\0\0");
    image[68..].copy_from_slice(&machine.to_le_bytes());
    image
}

fn select_reported_executable(target_directory: &Path, records: &[Value]) -> Result<PathBuf> {
    let messages = records
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join("\n");
    select_executable(
        target_directory,
        TARGET,
        &Binary {
            package_id: CLIENT.into(),
            name: "fixture".into(),
        },
        &format!("Cargo progress\n{messages}\n"),
    )
}

#[test]
fn selects_one_target_native_executable_from_a_successful_cargo_build() {
    let temp = tempfile::tempdir().unwrap();
    let target_directory = temp.path().join("Cargo target");
    let executable = target_directory.join(TARGET).join("debug/検証.exe");
    fs::create_dir_all(executable.parent().unwrap()).unwrap();
    let mut image = pe_image(0x8664);
    fs::write(&executable, image).unwrap();
    let run = |records: &[Value]| select_reported_executable(&target_directory, records);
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
    assert_eq!(run(&artifacts).unwrap(), executable);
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
        TARGET_BOUNDARY,
    );

    image[68..].copy_from_slice(&0xaa64_u16.to_le_bytes());
    fs::write(&executable, image).unwrap();
    rejected(
        run(&[matching, finished]),
        "Expected target-native x64 PE image",
    );
}

fn select_path(target_directory: &Path, executable: &Path) -> Result<PathBuf> {
    select_reported_executable(
        target_directory,
        &[
            artifact(CLIENT, "fixture", "bin", Some(executable)),
            json!({"reason": "build-finished", "success": true}),
        ],
    )
}

#[test]
fn rejects_executables_outside_the_selected_target_and_invalid_pe_images() {
    let temp = tempfile::tempdir().unwrap();
    let target_directory = temp.path().join("fresh files");
    let executable = target_directory.join(TARGET).join("debug/検証.EXE");
    let outside = target_directory.join("aarch64-pc-windows-msvc/debug/fixture.exe");
    let wrong_extension = executable.with_extension("txt");
    let valid = pe_image(0x8664);
    for path in [&executable, &outside, &wrong_extension] {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, valid).unwrap();
    }
    let select = |path| select_path(&target_directory, path);
    assert_eq!(select(&executable).unwrap(), executable);
    for path in [
        outside.as_path(),
        executable.parent().unwrap(),
        &wrong_extension,
        Path::new("検証.EXE"),
    ] {
        rejected(select(path), TARGET_BOUNDARY);
    }

    let mut wrong_dos_signature = valid;
    wrong_dos_signature[0] = b'N';
    let mut early_offset = valid;
    early_offset[60] = 63;
    let mut out_of_range_offset = valid;
    out_of_range_offset[60..64].fill(0xff);
    let mut wrong_pe_signature = valid;
    wrong_pe_signature[65] = b'X';
    for image in [
        &valid[..63],
        &wrong_dos_signature,
        &early_offset,
        &out_of_range_offset,
        &valid[..69],
        &wrong_pe_signature,
    ] {
        fs::write(&executable, image).unwrap();
        let error = select(&executable).unwrap_err().to_string();
        assert!(error.contains("Cannot read Windows PE image"), "{error}");
        assert!(error.contains("検証.EXE"), "{error}");
    }
    fs::write(&executable, pe_image(0xaa64)).unwrap();
    rejected(select(&executable), "Expected target-native x64 PE image");
}

#[test]
#[cfg(any(unix, windows))]
fn rejects_an_executable_in_a_redirected_target_root() {
    let temp = tempfile::tempdir().unwrap();
    let target_directory = temp.path().join("target");
    let external = temp.path().join("other").join(TARGET);
    fs::create_dir(&target_directory).unwrap();
    fs::create_dir_all(&external).unwrap();
    fs::write(external.join("fixture.exe"), pe_image(0x8664)).unwrap();
    let linked = target_directory.join(TARGET);
    #[cfg(unix)]
    std::os::unix::fs::symlink(&external, &linked).unwrap();
    #[cfg(windows)]
    if let Err(error) = std::os::windows::fs::symlink_dir(&external, &linked) {
        if error.raw_os_error() == Some(1314) {
            return;
        }
        panic!("Cannot create a test symlink: {error}");
    }
    rejected(
        select_path(&target_directory, &linked.join("fixture.exe")),
        TARGET_BOUNDARY,
    );
}

fn verify_manifest(roots: &[PathBuf; 2], manifest: &Path) -> Result<Resolution> {
    let package = "configuration-storage";
    let revision = "a".repeat(40);
    let identity = format!("git+https://example.org/sdk.git?rev={revision}#{revision}");
    let metadata = json!({"packages": [{
        "name": package, "source": identity, "manifest_path": manifest,
    }]});
    let pins = Pins {
        git: [(package.into(), identity)].into(),
        registry: BTreeMap::new(),
    };
    verify_metadata(&metadata.to_string(), roots, &pins, None, false)
}

#[test]
fn rejects_manifest_paths_outside_the_client_and_fresh_cache() {
    let work = tempfile::tempdir().unwrap();
    let roots = [work.path().join("client"), work.path().join("cargo-home")];
    for root in &roots {
        fs::create_dir(root).unwrap();
    }
    let manifest = roots[1].join("Cargo.toml");
    fs::write(&manifest, "resolved").unwrap();
    verify_manifest(&roots, &manifest).unwrap();

    let outside = work.path().join("cargo-home-sibling/Cargo.toml");
    fs::create_dir(outside.parent().unwrap()).unwrap();
    fs::write(&outside, "developer").unwrap();
    rejected(verify_manifest(&roots, &outside), "escaped");
    rejected(verify_manifest(&roots, Path::new("Cargo.toml")), "absolute");
}

#[test]
#[cfg(unix)]
fn resolves_manifest_symlinks_before_checking_the_client_and_cache_boundary() {
    use std::os::unix::fs::symlink;

    let work = tempfile::tempdir().unwrap();
    let roots = [work.path().join("client"), work.path().join("cargo-home")];
    for root in &roots {
        fs::create_dir(root).unwrap();
    }
    let [client, cache] = &roots;
    let inside = client.join("Cargo.toml");
    let outside = work.path().join("developer-Cargo.toml");
    let alias = cache.join("Cargo.toml");
    fs::write(&inside, "resolved").unwrap();
    fs::write(&outside, "developer").unwrap();
    symlink(&inside, &alias).unwrap();
    verify_manifest(&roots, &alias).unwrap();

    fs::remove_file(&alias).unwrap();
    symlink(&outside, &alias).unwrap();
    rejected(verify_manifest(&roots, &alias), "escaped");

    fs::remove_file(&alias).unwrap();
    fs::remove_dir(cache).unwrap();
    symlink(client, cache).unwrap();
    rejected(
        verify_manifest(&roots, &alias),
        "ordinary client and cache roots",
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
    let mode = Mode {
        public_packages: ["recognition".into(), "rendering".into()].into(),
        packages: ["recognition".into()].into(),
        required_packages: [].into(),
        excluded_packages: ["inactive".into()].into(),
        required_features: [("recognition".into(), "enabled".into())].into(),
        excluded_features: [].into(),
        excluded_package_affixes: [("gesture-".into(), "-ffi".into())].into(),
    };
    let run = |metadata: &Value| {
        verify_metadata(
            &metadata.to_string(),
            &[client.clone(), cache.clone()],
            &no_pins(),
            Some(&mode),
            true,
        )
    };
    let actual = run(&metadata).unwrap();
    assert_eq!(actual.package_count, 7);
    assert_eq!(
        actual.normal_dependencies.unwrap(),
        ["leaf", "leaf", "recognition"]
    );
    assert!(actual.graph_error.is_none());
    let binary = actual.binary.unwrap();
    assert_eq!(
        (binary.package_id.as_str(), binary.name.as_str()),
        (CLIENT, "fixture")
    );

    metadata["resolve"]["nodes"][4]["deps"] = json!([edge("unknown", &[Some("dev")])]);
    let actual = run(&metadata).unwrap();
    assert_eq!(actual.package_count, 7);
    assert!(actual.normal_dependencies.is_none());
    assert_eq!(
        actual.graph_error.as_deref(),
        Some("A Cargo dependency edge refers to an unknown resolve node")
    );
    let binary = actual.binary.unwrap();
    assert_eq!(
        (binary.package_id.as_str(), binary.name.as_str()),
        (CLIENT, "fixture")
    );

    metadata["packages"][1]["source"] = json!("git+https://example.invalid/wrong#unlisted");
    rejected(
        run(&metadata),
        "The client Cargo metadata must retain the exact public SDK Git identities",
    );
}
