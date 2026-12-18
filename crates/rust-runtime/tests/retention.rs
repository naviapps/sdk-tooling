use sdk_rust_runtime::LIBRARY_NOTICE;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
    process::{Command, Output},
};
use tempfile::TempDir;

const VERSION: &str = "1.99.1";
const REVISION: &str = "0123456789abcdef0123456789abcdef01234567";
const REPOSITORY: &str = "https://github.com/rust-lang/rust";
const ARCHIVE: &str = "https://static.rust-lang.org/dist/rustc-1.99.1-fixture.tar.xz";
const ORIGINALS: [(&str, &[u8]); 3] = [
    ("LICENSE-APACHE", b"Apache fixture\r\n"),
    ("LICENSE-MIT", b"MIT fixture\n"),
    ("COPYRIGHT", b"Copyright fixture\n"),
];
const LIBRARY_BYTES: &[u8] = b"Library notice fixture\r\n";

struct Fixture {
    _temporary: TempDir,
    root: PathBuf,
    source: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        let temporary = tempfile::tempdir().unwrap();
        let root = temporary.path().join("sdk");
        let source = temporary.path().join("public-rust-source");
        fs::create_dir(&root).unwrap();
        fs::create_dir(&source).unwrap();
        pin(&root, VERSION);
        fs::write(source.join("version"), format!("{VERSION}\n")).unwrap();
        fs::write(source.join("git-commit-hash"), format!("{REVISION}\n")).unwrap();
        for (name, bytes) in ORIGINALS
            .into_iter()
            .chain([(LIBRARY_NOTICE, LIBRARY_BYTES)])
        {
            fs::write(source.join(name), bytes).unwrap();
        }
        Self {
            _temporary: temporary,
            root,
            source,
        }
    }

    fn destination(&self) -> PathBuf {
        self.root.join("ThirdParty/Rust")
    }

    fn retain(&self, source: Option<&Path>) -> Output {
        command(&self.root, Path::new("ThirdParty"), source)
    }

    fn initialize(&self) {
        assert_success(self.retain(Some(&self.source)));
    }
}

fn pin(root: &Path, version: &str) {
    fs::write(
        root.join("rust-toolchain.toml"),
        format!("[toolchain]\nchannel = {version:?}\n"),
    )
    .unwrap();
}

fn command(root: &Path, notice_directory: &Path, source: Option<&Path>) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_sdk-rust-runtime"));
    command
        .current_dir(root)
        .env("RUSTC", root.join("missing-rustc"))
        .env("PATH", root.join("missing-tool-path"))
        .env_remove("SDK_TOOLING_RUST_NOTICE_SOURCE")
        .arg("retain")
        .arg(notice_directory);
    if let Some(source) = source {
        command.arg(source);
    } else {
        command.arg("--verify");
    }
    command.output().unwrap()
}

fn assert_success(output: Output) {
    assert!(output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
}

fn assert_rejected(output: Output) {
    assert!(!output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(!output.stderr.is_empty(), "{output:?}");
}

fn sha256(bytes: &[u8]) -> String {
    hex::encode(Sha256::digest(bytes))
}

fn records() -> Value {
    Value::Object(
        ORIGINALS
            .into_iter()
            .chain([(LIBRARY_NOTICE, LIBRARY_BYTES)])
            .map(|(name, bytes)| {
                (
                    name.into(),
                    json!({"bytes": bytes.len(), "sha256": sha256(bytes)}),
                )
            })
            .collect(),
    )
}

fn prepared_manifest() -> Value {
    json!({
        "version": VERSION,
        "provenance": {
            "repository": "rust-lang/rust",
            "revision": REVISION,
            "sourceArchiveURL": ARCHIVE,
            "sourceArchiveSHA256": "b".repeat(64),
        },
        "files": records(),
    })
}

fn snapshot(directory: &Path) -> BTreeMap<String, Vec<u8>> {
    fs::read_dir(directory)
        .unwrap()
        .map(|entry| {
            let entry = entry.unwrap();
            (
                entry.file_name().into_string().unwrap(),
                fs::read(entry.path()).unwrap(),
            )
        })
        .collect()
}

#[test]
fn retains_three_exact_originals_and_records_all_four_notices() {
    let fixture = Fixture::new();
    fixture.initialize();
    let files = snapshot(&fixture.destination());
    assert_eq!(files.len(), 4);
    for (name, bytes) in ORIGINALS {
        assert_eq!(files[name], bytes);
    }
    let manifest: Value = serde_json::from_slice(&files["provenance.json"]).unwrap();
    assert_eq!(manifest["version"], VERSION);
    assert_eq!(manifest["files"], records());
    assert_eq!(
        manifest["provenance"],
        json!({
            "kind": "public-release-tree",
            "repository": REPOSITORY,
            "revision": REVISION,
            "versionFile": "version",
            "versionFileSHA256": sha256(format!("{VERSION}\n").as_bytes()),
            "sourceFiles": {
                "LICENSE-APACHE": "LICENSE-APACHE",
                "LICENSE-MIT": "LICENSE-MIT",
                "COPYRIGHT": "COPYRIGHT",
                "COPYRIGHT-library.html": "COPYRIGHT-library.html",
            },
        })
    );
}

#[test]
fn reads_source_tree_version_and_distribution_notice_locations() {
    let fixture = Fixture::new();
    let source = &fixture.source;
    fs::create_dir(source.join("src")).unwrap();
    fs::rename(source.join("version"), source.join("src/version")).unwrap();
    let docs = source.join("share/doc/rust");
    fs::create_dir_all(&docs).unwrap();
    fs::rename(source.join(LIBRARY_NOTICE), docs.join(LIBRARY_NOTICE)).unwrap();
    fixture.initialize();
    let manifest: Value =
        serde_json::from_slice(&fs::read(fixture.destination().join("provenance.json")).unwrap())
            .unwrap();
    assert_eq!(manifest["provenance"]["versionFile"], "src/version");
    assert_eq!(
        manifest["provenance"]["sourceFiles"][LIBRARY_NOTICE],
        "share/doc/rust/COPYRIGHT-library.html"
    );
    assert_eq!(manifest["files"], records());
}

#[test]
fn accepts_nested_prepared_source_records_and_binds_raw_manifest_bytes() {
    let fixture = Fixture::new();
    let source = &fixture.source;
    let mut prepared = prepared_manifest();
    prepared["files"]["LICENSE-MIT"]["path"] = json!("notices/LICENSE-MIT");
    fs::create_dir(source.join("notices")).unwrap();
    fs::rename(
        source.join("LICENSE-MIT"),
        source.join("notices/LICENSE-MIT"),
    )
    .unwrap();
    let raw = serde_json::to_string_pretty(&prepared).unwrap() + "\r\n";
    fs::write(source.join("provenance.json"), &raw).unwrap();
    fixture.initialize();
    let files = snapshot(&fixture.destination());
    assert_eq!(files["LICENSE-MIT"], b"MIT fixture\n");
    let manifest: Value = serde_json::from_slice(&files["provenance.json"]).unwrap();
    assert_eq!(manifest["files"], records());
    assert_eq!(
        manifest["provenance"],
        json!({
            "kind": "public-source-manifest",
            "repository": REPOSITORY,
            "revision": REVISION,
            "sourceArchiveURL": ARCHIVE,
            "sourceArchiveSHA256": "b".repeat(64),
            "sourceManifestSHA256": sha256(raw.as_bytes()),
        })
    );
}

#[test]
fn rejects_invalid_prepared_provenance_even_when_the_release_tree_is_complete() {
    let fixture = Fixture::new();
    let path = fixture.source.join("provenance.json");
    for (field, value) in [
        ("/version", json!("1.99.0")),
        (
            "/provenance/repository",
            json!("naviapps/configuration-storage"),
        ),
        ("/provenance/revision", json!("01234")),
        (
            "/provenance/sourceArchiveURL",
            json!("https://example.org/dist/rustc-1.99.1-fixture.tar.xz"),
        ),
        ("/provenance/sourceArchiveSHA256", json!("b".repeat(63))),
        ("/files/LICENSE-MIT/sha256", json!("c".repeat(64))),
    ] {
        let mut manifest = prepared_manifest();
        *manifest.pointer_mut(field).unwrap() = value;
        fs::write(&path, manifest.to_string()).unwrap();
        assert_rejected(fixture.retain(Some(&fixture.source)));
        assert!(!fixture.root.join("ThirdParty").exists(), "{field}");
    }
    let manifest = prepared_manifest().to_string();
    fs::write(
        path,
        manifest.replacen("\"version\":", "\"version\":\"1.99.0\",\"version\":", 1),
    )
    .unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(!fixture.root.join("ThirdParty").exists());
}

#[test]
fn rejects_mismatched_and_incomplete_release_trees_before_writing() {
    let fixture = Fixture::new();
    let version = fixture.source.join("version");
    fs::write(&version, b"1.99.0\n").unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(!fixture.root.join("ThirdParty").exists());

    fs::write(version, format!("{VERSION}\n")).unwrap();
    fs::remove_file(fixture.source.join(LIBRARY_NOTICE)).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(!fixture.root.join("ThirdParty").exists());
}

#[test]
fn verifies_only_the_scoped_notice_owner_and_preserves_other_owners() {
    let fixture = Fixture::new();
    fixture.initialize();
    let default = snapshot(&fixture.destination());
    let scoped = Path::new("legal/External");
    assert_success(command(&fixture.root, scoped, Some(&fixture.source)));
    assert_eq!(snapshot(&fixture.root.join(scoped).join("Rust")), default);
    fs::write(
        fixture.root.join(scoped).join("Rust/LICENSE-MIT"),
        b"changed",
    )
    .unwrap();

    assert_rejected(command(&fixture.root, scoped, None));
    assert_success(fixture.retain(None));
    assert_eq!(snapshot(&fixture.destination()), default);
}

#[test]
fn validates_existing_notices_without_a_source_or_rewriting_raw_provenance() {
    let fixture = Fixture::new();
    fixture.initialize();
    fs::remove_dir_all(&fixture.source).unwrap();
    let destination = fixture.destination();
    let path = destination.join("provenance.json");
    let manifest: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    fs::write(&path, manifest.to_string() + "\r\n").unwrap();
    let before = snapshot(&destination);
    assert_success(fixture.retain(None));
    assert_eq!(snapshot(&destination), before);

    let mut unverified = manifest.clone();
    unverified["provenance"]["repository"] = json!("https://example.org/rust");
    for invalid in [
        unverified.to_string(),
        manifest
            .to_string()
            .replacen("\"version\":", "\"version\":\"1.99.0\",\"version\":", 1),
    ] {
        fs::write(&path, &invalid).unwrap();
        assert_rejected(fixture.retain(None));
        assert_eq!(fs::read(&path).unwrap(), invalid.as_bytes());
    }
}

#[test]
fn checks_explicit_sources_against_all_retained_records_without_upgrading() {
    let fixture = Fixture::new();
    fixture.initialize();
    let destination = fixture.destination();
    let before = snapshot(&destination);
    assert_success(fixture.retain(Some(&fixture.source)));

    let version = fixture.source.join("version");
    fs::write(&version, b"1.99.0\n").unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert_eq!(snapshot(&destination), before);

    fs::write(version, format!("{VERSION}\n")).unwrap();
    let mut changed = LIBRARY_BYTES.to_vec();
    changed[0] ^= 1;
    fs::write(fixture.source.join(LIBRARY_NOTICE), changed).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert_eq!(snapshot(&destination), before);
}

#[test]
fn preserves_retained_corruption_for_explicit_recovery() {
    let fixture = Fixture::new();
    fixture.initialize();
    let destination = fixture.destination();
    fs::write(destination.join("LICENSE-MIT"), b"MIT changed\n").unwrap();
    let before = snapshot(&destination);
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert_eq!(snapshot(&destination), before);
}

#[test]
fn adopts_equal_unmanifested_originals_and_keeps_manual_files() {
    let fixture = Fixture::new();
    let destination = fixture.destination();
    fs::create_dir_all(&destination).unwrap();
    fs::write(destination.join("LICENSE-MIT"), b"MIT fixture\n").unwrap();
    fs::write(
        destination.join("README-original.txt"),
        b"manual explanation",
    )
    .unwrap();
    fixture.initialize();
    let files = snapshot(&destination);
    assert_eq!(files["README-original.txt"], b"manual explanation");
    for (name, bytes) in ORIGINALS {
        assert_eq!(files[name], bytes);
    }
    assert!(files.contains_key("provenance.json"));
    assert_success(fixture.retain(None));
}

#[test]
fn preserves_different_unmanifested_originals_without_publishing() {
    let fixture = Fixture::new();
    let destination = fixture.destination();
    fs::create_dir_all(&destination).unwrap();
    fs::write(destination.join("COPYRIGHT"), b"manual original").unwrap();
    let before = snapshot(&destination);
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert_eq!(snapshot(&destination), before);
}

#[test]
fn rejects_using_another_sdk_snapshot_as_an_upstream_source() {
    let fixture = Fixture::new();
    fixture.initialize();
    let source = fixture.destination();
    let other = fixture.root.with_file_name("another-sdk");
    fs::create_dir(&other).unwrap();
    pin(&other, VERSION);
    assert_rejected(command(&other, Path::new("ThirdParty"), Some(&source)));
    assert!(!other.join("ThirdParty").exists());
}

#[test]
fn requires_a_local_snapshot_or_verified_source_even_for_a_bundled_release() {
    let fixture = Fixture::new();
    pin(&fixture.root, "1.100.0");
    assert_rejected(fixture.retain(None));
    assert!(!fixture.root.join("ThirdParty").exists());
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(!fixture.root.join("ThirdParty").exists());
}

#[test]
fn rejects_absolute_and_escaping_notice_directories() {
    let fixture = Fixture::new();
    let outside = fixture.root.with_file_name("outside");
    for directory in [outside.as_path(), Path::new("../outside")] {
        assert_rejected(command(&fixture.root, directory, Some(&fixture.source)));
        assert!(!outside.exists());
    }
}

#[test]
fn rejects_prepared_source_paths_outside_the_selected_tree() {
    let fixture = Fixture::new();
    let outside = fixture.source.with_file_name("outside-MIT");
    fs::write(outside, b"MIT fixture\n").unwrap();
    let mut manifest = prepared_manifest();
    manifest["files"]["LICENSE-MIT"]["path"] = json!("../outside-MIT");
    fs::write(fixture.source.join("provenance.json"), manifest.to_string()).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(!fixture.root.join("ThirdParty").exists());
}

#[cfg(unix)]
#[test]
fn rejects_symlinked_source_subtrees_that_escape_the_selected_tree() {
    use std::os::unix::fs::symlink;

    let fixture = Fixture::new();
    let outside = fixture.source.with_file_name("outside");
    fs::create_dir(&outside).unwrap();
    fs::write(outside.join("LICENSE-MIT"), b"MIT fixture\n").unwrap();
    symlink(&outside, fixture.source.join("redirect")).unwrap();
    let mut manifest = prepared_manifest();
    manifest["files"]["LICENSE-MIT"]["path"] = json!("redirect/LICENSE-MIT");
    fs::write(fixture.source.join("provenance.json"), manifest.to_string()).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(!fixture.root.join("ThirdParty").exists());
}

#[cfg(unix)]
#[test]
fn rejects_symlinked_destinations_and_originals_without_clobbering_targets() {
    use std::os::unix::fs::symlink;

    let fixture = Fixture::new();
    let outside = fixture.root.with_file_name("outside");
    fs::create_dir(&outside).unwrap();
    let parent = fixture.root.join("ThirdParty");
    symlink(&outside, &parent).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(snapshot(&outside).is_empty());

    fs::remove_file(&parent).unwrap();
    fs::create_dir(&parent).unwrap();
    let destination = fixture.destination();
    symlink(&outside, &destination).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(snapshot(&outside).is_empty());

    fs::remove_file(&destination).unwrap();
    fs::create_dir(&destination).unwrap();
    let original = outside.join("LICENSE-MIT");
    fs::write(&original, b"MIT fixture\n").unwrap();
    let linked = destination.join("LICENSE-MIT");
    symlink(&original, &linked).unwrap();
    assert_rejected(fixture.retain(Some(&fixture.source)));
    assert!(linked.is_symlink());
    assert_eq!(fs::read(original).unwrap(), b"MIT fixture\n");
    assert_eq!(fs::read_dir(destination).unwrap().count(), 1);
}
