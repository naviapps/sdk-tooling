use flate2::{Compression, write::GzEncoder};
use sdk_cargo_registry::{
    Notice, NoticeScope, PackageRequest, Result, RetainedNoticeDocument, select_graphs,
    select_locked_graph_from_metadata, verify, verify_retained, verify_with_notice_scope,
    verify_with_retained_notices,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    path::Path,
    process::{Command, Output, Stdio},
};
use tar::{Builder, EntryType, Header};
use tempfile::TempDir;

const NAME: &str = "fixture-crate";
const VERSION: &str = "1.2.3";
const ROOT: &str = "fixture-crate-1.2.3";
const SOURCE: &str = "registry+https://github.com/rust-lang/crates.io-index";
const MANIFEST: &[u8] = b"[package]\nname = 'fixture-crate'\nversion = '1.2.3'\n";

struct Cache {
    temp: TempDir,
    name: &'static str,
}

impl Cache {
    fn new(name: &'static str, files: &[(&str, &[u8])]) -> Self {
        let cache = Self {
            temp: tempfile::tempdir().unwrap(),
            name,
        };
        let root = format!("{name}-{VERSION}");
        let archive = cache.archive();
        fs::create_dir_all(archive.parent().unwrap()).unwrap();
        fs::write(&archive, archive_bytes(&root, files, &[])).unwrap();
        for (path, bytes) in files {
            let path = cache.crate_path().join(path);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, bytes).unwrap();
        }
        fs::write(cache.crate_path().join(".cargo-ok"), b"marker").unwrap();
        fs::write(cache.crate_path().join(".cargo-checksum.json"), b"ignored").unwrap();
        cache
    }

    fn home(&self) -> &Path {
        self.temp.path()
    }

    fn archive(&self) -> std::path::PathBuf {
        self.home()
            .join("registry/cache/index-fixture")
            .join(format!("{}-{VERSION}.crate", self.name))
    }

    fn crate_path(&self) -> std::path::PathBuf {
        self.home()
            .join("registry/src/index-fixture")
            .join(format!("{}-{VERSION}", self.name))
    }

    fn lock(&self) -> String {
        let checksum = sha256_hex(&fs::read(self.archive()).unwrap());
        format!(
            "[[package]]\nname = '{}'\nversion = '{VERSION}'\nsource = '{SOURCE}'\nchecksum = '{checksum}'\n",
            self.name,
        )
    }

    fn request<'a>(&'a self, manifest: &'a Path) -> PackageRequest<'a> {
        PackageRequest {
            name: self.name,
            version: VERSION,
            source: SOURCE,
            manifest_path: manifest,
        }
    }

    fn verify(&self, lock: &str) -> sdk_cargo_registry::Result<Vec<Notice>> {
        let manifest = self.crate_path().join("Cargo.toml");
        Ok(verify(lock.as_bytes(), &[self.request(&manifest)])?
            .remove(0)
            .notices)
    }
}

fn sha256_hex(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn registry_command(
    root: &Path,
    args: &[&str],
    request: &(impl serde::Serialize + ?Sized),
) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_sdk-cargo-registry"))
        .current_dir(root)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    serde_json::to_writer(child.stdin.take().unwrap(), request).unwrap();
    child.wait_with_output().unwrap()
}

#[test]
fn selects_native_and_notice_graphs_from_locked_local_cargo_metadata() {
    let workspace = tempfile::tempdir().unwrap();
    let root = workspace.path();
    fs::create_dir(root.join("src")).unwrap();
    fs::write(root.join("src/lib.rs"), "").unwrap();
    fs::write(
        root.join("Cargo.toml"),
        "[package]\nname = 'fixture-sdk'\nversion = '0.1.0'\nedition = '2024'\n",
    )
    .unwrap();
    let lock = "version = 4\n\n[[package]]\nname = 'fixture-sdk'\nversion = '0.1.0'\n";
    fs::write(root.join("Cargo.lock"), lock).unwrap();
    let cargo = Path::new(env!("CARGO"));
    let request = json!({
        "cargo_metadata": {
            "cargo": cargo,
            "set": {
                "CARGO_HOME": root.join("cargo-home"),
                "RUSTC": cargo.with_file_name(format!("rustc{}", std::env::consts::EXE_SUFFIX)),
            },
            "remove": ["RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"],
        },
        "selections": [{"roots": ["fixture-sdk"], "targets": ["host-tuple"]}],
    });
    let result = json_output(registry_command(root, &["prepare-native"], &request));
    assert_eq!(result["graph"]["packages"][0]["name"], "fixture-sdk");
    assert_eq!(
        result["snapshot"]["lock_digest"],
        sha256_hex(lock.as_bytes())
    );
    let result = registry_command(root, &["verify-selected-notices"], &request);
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert!(!root.join("target").exists());
}

#[test]
fn selects_the_same_graph_from_raw_and_embedded_metadata() {
    let workspace = tempfile::tempdir().unwrap();
    let root = workspace.path().canonicalize().unwrap();
    let metadata = |feature: &str| {
        json!({
            "workspace_root": root,
            "workspace_members": ["fixture"],
            "packages": [{"id": "fixture", "name": "fixture", "version": "0.1.0"}],
            "resolve": {"nodes": [{"id": "fixture", "deps": [], "features": [feature]}]},
        })
        .to_string()
    };
    let macos = metadata("macos");
    let windows = metadata("windows");
    let documents = [("macos", macos.as_bytes()), ("windows", windows.as_bytes())];
    let selected = select_locked_graph_from_metadata(
        &root,
        b"[[package]]\nname = 'fixture'\nversion = '0.1.0'\n",
        &["fixture"],
        documents,
    )
    .unwrap();
    let embedded = json!({
        "metadata": {"macos": macos, "windows": windows},
        "selections": [{"roots": ["fixture"], "targets": ["macos", "windows"]}],
    });
    let embedded = select_graphs(&root, &serde_json::to_vec(&embedded).unwrap()).unwrap();
    let selected: Value = serde_json::from_slice(&selected).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&embedded).unwrap(),
        json!([selected])
    );
    assert_eq!(
        selected["features"]["fixture"],
        json!({"macos": ["macos"], "windows": ["windows"]}),
    );
    let duplicate = [documents[0], documents[0]];
    assert_eq!(
        select_locked_graph_from_metadata(&root, b"", &["fixture"], duplicate)
            .unwrap_err()
            .to_string(),
        "Duplicate Cargo metadata target",
    );
}

fn json_output(output: Output) -> Value {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

fn snapshot_request(cache: &Cache, sources: bool, notices: bool) -> Value {
    json!({
        "name": cache.name,
        "version": VERSION,
        "source": SOURCE,
        "manifest_path": cache.crate_path().join("Cargo.toml"),
        "sources": sources,
        "notices": notices,
    })
}

fn archive_bytes(root: &str, files: &[(&str, &[u8])], extra: &[(&str, EntryType)]) -> Vec<u8> {
    let gzip = GzEncoder::new(Vec::new(), Compression::fast());
    let mut tar = Builder::new(gzip);
    for (path, bytes) in files {
        append(
            &mut tar,
            &format!("{root}/{path}"),
            EntryType::Regular,
            bytes,
        );
    }
    for (path, entry_type) in extra {
        append(&mut tar, path, *entry_type, b"");
    }
    tar.into_inner().unwrap().finish().unwrap()
}

fn append(tar: &mut Builder<impl std::io::Write>, path: &str, kind: EntryType, bytes: &[u8]) {
    let mut header = Header::new_gnu();
    // Preserve the fixture path spelling, including noncanonical components.
    header.as_mut_bytes()[..path.len()].copy_from_slice(path.as_bytes());
    header.set_mode(0o644);
    header.set_size(bytes.len() as u64);
    header.set_entry_type(kind);
    header.set_cksum();
    tar.append(&header, bytes).unwrap();
}

#[test]
fn captures_original_top_level_and_declared_notices_from_the_verified_archive() {
    let cache = Cache::new(
        NAME,
        &[
            (
                "Cargo.toml",
                &[MANIFEST, b"license-file = 'legal/terms.txt'\n"].concat(),
            ),
            (
                "Cargo.toml.orig",
                b"[package]\nlicense-file.workspace = true\n",
            ),
            ("LICENSE-MIT", b"Original body\r\n\xff"),
            ("Licence", b"Original licence\n"),
            ("legal/terms.txt", b"Inherited terms"),
            ("src/vendor/COPYING", b"Nested notice\r\n"),
            ("src/LICENSES/code.rs", b"pub fn code() {}\n"),
            ("src/lib.rs", b"pub fn example() {}\n"),
            ("src/.cargo-ok", b"Archived input"),
        ],
    );
    let notices = cache.verify(&cache.lock()).unwrap();
    assert_eq!(
        notices
            .iter()
            .map(|item| (item.path.as_str(), item.contents.as_slice()))
            .collect::<Vec<_>>(),
        [
            ("LICENSE-MIT", b"Original body\r\n\xff".as_slice()),
            ("Licence", b"Original licence\n".as_slice()),
            ("legal/terms.txt", b"Inherited terms".as_slice()),
        ],
    );
    let path = cache.crate_path().join("Cargo.toml");
    let nested = verify_with_notice_scope(
        cache.lock().as_bytes(),
        &[cache.request(&path)],
        NoticeScope::IncludeNested,
    )
    .unwrap();
    let (extra, common) = nested[0].notices.split_last().unwrap();
    assert_eq!(common, notices);
    assert_eq!(extra.path, "src/vendor/COPYING");
    assert_eq!(extra.contents, b"Nested notice\r\n");
    fs::write(cache.crate_path().join("LICENSE-MIT"), b"later edit").unwrap();
    assert_eq!(notices[0].contents, b"Original body\r\n\xff");
}

#[test]
fn captures_a_declared_license_before_its_manifest() {
    let cache = Cache::new(
        NAME,
        &[
            ("legal/terms.txt", b"Original terms\r\n\xff"),
            (
                "Cargo.toml",
                &[MANIFEST, b"license-file = 'legal/terms.txt'\n"].concat(),
            ),
        ],
    );
    assert_eq!(
        cache.verify(&cache.lock()).unwrap(),
        [Notice {
            path: "legal/terms.txt".into(),
            contents: b"Original terms\r\n\xff".to_vec(),
        }]
    );
}

#[test]
fn requires_exact_unique_locked_registry_identity_and_checksum() {
    let cache = Cache::new(NAME, &[("Cargo.toml", MANIFEST)]);
    let lock = cache.lock();
    let path = cache.crate_path().join("Cargo.toml");
    let request = PackageRequest {
        source: "registry+https://example.com/index",
        ..cache.request(&path)
    };
    assert!(
        verify(lock.as_bytes(), &[request])
            .unwrap_err()
            .to_string()
            .contains("exact Cargo.lock")
    );
    let duplicate = lock.repeat(2);
    let missing_checksum = lock.lines().take(4).collect::<Vec<_>>().join("\n");
    let invalid_checksum = format!("{}\nchecksum = 'BAD'\n", missing_checksum);
    for (input, problem) in [
        (&duplicate, "unique Cargo.lock"),
        (&missing_checksum, "locked checksum"),
        (&invalid_checksum, "locked checksum"),
    ] {
        assert!(
            cache
                .verify(input)
                .unwrap_err()
                .to_string()
                .contains(problem)
        );
    }
    assert!(cache.verify(&lock).unwrap().is_empty());
}

#[test]
fn rejects_archive_changes_and_extra_changed_or_missing_source_files() {
    let cache = Cache::new(
        NAME,
        &[("Cargo.toml", MANIFEST), ("src/lib.rs", b"original")],
    );
    let lock = cache.lock();
    let mut archive = fs::read(cache.archive()).unwrap();
    archive.push(0);
    fs::write(cache.archive(), &archive).unwrap();
    assert!(
        cache
            .verify(&lock)
            .unwrap_err()
            .to_string()
            .contains("locked checksum")
    );
    archive.pop();
    fs::write(cache.archive(), &archive).unwrap();

    let source = cache.crate_path().join("src/lib.rs");
    let extra = cache.crate_path().join("build.rs");
    fs::write(&extra, b"unexpected").unwrap();
    assert!(
        cache
            .verify(&lock)
            .unwrap_err()
            .to_string()
            .contains("verified locked archive")
    );
    fs::remove_file(extra).unwrap();
    let marker_directory = cache.crate_path().join(".cargo-ok");
    fs::remove_file(&marker_directory).unwrap();
    fs::create_dir(&marker_directory).unwrap();
    fs::write(marker_directory.join("unexpected"), b"not a Cargo marker").unwrap();
    assert!(
        cache
            .verify(&lock)
            .unwrap_err()
            .to_string()
            .contains("verified locked archive")
    );
    fs::remove_dir_all(marker_directory).unwrap();
    fs::write(&source, b"changed").unwrap();
    assert!(
        cache
            .verify(&lock)
            .unwrap_err()
            .to_string()
            .contains("verified locked archive")
    );
    fs::remove_file(source).unwrap();
    assert!(
        cache
            .verify(&lock)
            .unwrap_err()
            .to_string()
            .contains("verified locked archive")
    );
}

#[test]
fn rejects_unsafe_archive_entries_even_with_matching_compressed_checksums() {
    let files = [("Cargo.toml", MANIFEST)];
    let cache = Cache::new(NAME, &files);
    for (name, kind, problem) in [
        (
            format!("{ROOT}/../escape"),
            EntryType::Regular,
            "Unsafe relative",
        ),
        (
            format!("{ROOT}/legal//alias"),
            EntryType::Regular,
            "Unsafe relative",
        ),
        (
            format!("{ROOT}/legal\\alias"),
            EntryType::Regular,
            "Unsafe relative",
        ),
        (
            format!("{ROOT}/legal:alias"),
            EntryType::Regular,
            "Unsafe relative",
        ),
        (
            "another-crate/LICENSE".into(),
            EntryType::Regular,
            "unexpected package root",
        ),
        (
            format!("{ROOT}/Cargo.toml"),
            EntryType::Regular,
            "duplicate entries",
        ),
        (
            format!("{ROOT}/Cargo.toml/child"),
            EntryType::Directory,
            "regular file as a directory",
        ),
        (
            format!("{ROOT}/LICENSE"),
            EntryType::Symlink,
            "link or unsupported",
        ),
        (
            format!("{ROOT}/LICENSE"),
            EntryType::Link,
            "link or unsupported",
        ),
        (
            format!("{ROOT}/LICENSE"),
            EntryType::Fifo,
            "link or unsupported",
        ),
    ] {
        fs::write(
            cache.archive(),
            archive_bytes(ROOT, &files, &[(&name, kind)]),
        )
        .unwrap();
        let error = cache.verify(&cache.lock()).unwrap_err().to_string();
        assert!(error.contains(problem), "{name}: {error}");
    }
}

#[cfg(unix)]
#[test]
fn permits_the_cargo_home_alias_and_rejects_links_in_cache_paths() {
    use std::os::unix::fs::symlink;

    let cache = Cache::new(
        NAME,
        &[("Cargo.toml", MANIFEST), ("src/lib.rs", b"original")],
    );
    let lock = cache.lock();
    let aliases = tempfile::tempdir().unwrap();
    let alias = aliases.path().join("cargo-home");
    symlink(cache.home(), &alias).unwrap();
    let source = cache.crate_path();
    let manifest = alias
        .join(source.strip_prefix(cache.home()).unwrap())
        .join("Cargo.toml");
    verify(lock.as_bytes(), &[cache.request(&manifest)]).unwrap();

    for path in [
        cache.home().join("registry"),
        cache.home().join("registry/src"),
        cache.home().join("registry/cache"),
        cache.archive(),
        cache.archive().parent().unwrap().to_path_buf(),
        source.parent().unwrap().to_path_buf(),
        source.join("Cargo.toml"),
        source.join("src/lib.rs"),
        source.join(".cargo-ok"),
    ] {
        let target = aliases.path().join("target");
        fs::rename(&path, &target).unwrap();
        symlink(&target, &path).unwrap();
        assert!(
            cache
                .verify(&lock)
                .unwrap_err()
                .to_string()
                .contains("link")
        );
        fs::remove_file(&path).unwrap();
        fs::rename(target, path).unwrap();
    }
    assert!(verify(lock.as_bytes(), &[cache.request(&manifest.join("."))]).is_err());
}

#[test]
fn rejects_bad_manifest_identity_or_license_file_and_empty_notices() {
    for (manifest, files, problem) in [
        (
            b"[package]\nname = 'other'\nversion = '1.2.3'\n".to_vec(),
            vec![],
            "identity differs",
        ),
        (
            [MANIFEST, b"license-file = '../LICENSE'\n"].concat(),
            vec![],
            "Unsafe relative",
        ),
        (
            [MANIFEST, b"license-file = 'legal/terms'\n"].concat(),
            vec![],
            "license-file is missing",
        ),
        (
            MANIFEST.to_vec(),
            vec![("LICENSE", b"".as_slice())],
            "Missing upstream license notices",
        ),
    ] {
        let mut entries = vec![("Cargo.toml", manifest.as_slice())];
        entries.extend(files);
        let cache = Cache::new(NAME, &entries);
        assert!(
            cache
                .verify(&cache.lock())
                .unwrap_err()
                .to_string()
                .contains(problem)
        );
    }
}

#[test]
fn preserves_bundled_sqlite_disclaimer_and_declared_notice() {
    let manifest = b"[package]\nname = 'libsqlite3-sys'\nversion = '1.2.3'\n";
    let header = b"\r\n/* The author disclaims copyright. */\n#ifndef header";
    let cache = Cache::new(
        "libsqlite3-sys",
        &[
            ("sqlite3/sqlite3.h", header),
            ("Cargo.toml", manifest),
            ("sqlite3/NOTICE.txt", b"Original notice\r\n"),
        ],
    );
    let notices = cache.verify(&cache.lock()).unwrap();
    assert_eq!(notices[0].path, "sqlite3/NOTICE.txt");
    assert_eq!(
        notices[0].contents,
        b"\r\n/* The author disclaims copyright. */\n"
    );
    let path = cache.crate_path().join("Cargo.toml");
    let packages = verify_with_notice_scope(
        cache.lock().as_bytes(),
        &[cache.request(&path)],
        NoticeScope::IncludeNested,
    )
    .unwrap();
    assert_eq!(packages[0].notices[0].path, "sqlite3/NOTICE.txt");
    assert_eq!(packages[0].notices[0].contents, b"Original notice\r\n");

    let declared = Cache::new(
        "libsqlite3-sys",
        &[
            (
                "Cargo.toml",
                &[
                    manifest.as_slice(),
                    b"license-file = 'sqlite3/NOTICE.txt'\n",
                ]
                .concat(),
            ),
            ("sqlite3/sqlite3.h", header),
            ("sqlite3/NOTICE.txt", b"Original notice\r\n"),
        ],
    );
    assert_eq!(
        declared.verify(&declared.lock()).unwrap(),
        [Notice {
            path: "sqlite3/NOTICE.txt".into(),
            contents: b"Original notice\r\n".to_vec(),
        }]
    );
}

#[test]
fn validates_the_complete_gzip_stream() {
    let cache = Cache::new(NAME, &[("Cargo.toml", MANIFEST)]);
    let mut archive = fs::read(cache.archive()).unwrap();
    archive.push(0);
    fs::write(cache.archive(), &archive).unwrap();
    assert!(
        cache
            .verify(&cache.lock())
            .unwrap_err()
            .to_string()
            .contains("after its gzip stream")
    );
    archive.truncate(archive.len() - 2);
    fs::write(cache.archive(), archive).unwrap();
    assert!(cache.verify(&cache.lock()).is_err());
}

const UPSTREAM_SHA: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const VCS_INFO: &[u8] = br#"{"git":{"sha1":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}"#;
const RETAINED_PATH: &str = "originals/LICENSE-MIT";

struct Retained {
    cache: Cache,
    index: Value,
}

impl Retained {
    fn new(extra: &[(&str, &[u8])]) -> Self {
        let mut files = vec![("Cargo.toml", MANIFEST)];
        files.extend_from_slice(extra);
        let cache = Cache::new(NAME, &files);
        let notice = cache
            .home()
            .join("ThirdParty/RegistryUpstream")
            .join(RETAINED_PATH);
        let original = b"Original terms\r\n";
        fs::create_dir_all(notice.parent().unwrap()).unwrap();
        fs::write(&notice, original).unwrap();
        let index = json!({ROOT: {
            "source": SOURCE,
            "checksum": sha256_hex(&fs::read(cache.archive()).unwrap()),
            "gitSha": UPSTREAM_SHA,
            "files": {RETAINED_PATH: sha256_hex(original)},
        }});
        let retained = Self { cache, index };
        retained.write_index(&retained.index);
        retained
    }

    fn third_party(&self) -> std::path::PathBuf {
        self.cache.home().join("ThirdParty")
    }

    fn notice(&self) -> std::path::PathBuf {
        self.third_party()
            .join("RegistryUpstream")
            .join(RETAINED_PATH)
    }

    fn index_path(&self) -> std::path::PathBuf {
        self.third_party().join("registry-upstream-notices.json")
    }

    fn write_index(&self, index: &Value) {
        fs::write(self.index_path(), serde_json::to_vec(index).unwrap()).unwrap();
    }

    fn verify(&self) -> Result<()> {
        let manifest = self.cache.crate_path().join("Cargo.toml");
        verify_retained(
            self.cache.lock().as_bytes(),
            &[self.cache.request(&manifest)],
            self.cache.home(),
        )
    }

    fn rejects(&self, problem: &str) {
        let error = self.verify().unwrap_err().to_string();
        assert!(error.contains(problem), "{error}");
    }
}

#[test]
fn binds_retained_originals_to_selected_registry_package_and_archive_git_claim() {
    let retained = Retained::new(&[(".cargo_vcs_info.json", VCS_INFO)]);
    retained.verify().unwrap();
    for (field, value, diagnostic) in [
        ("source", "registry+https://example.com", "locked crate"),
        ("checksum", &"b".repeat(64), "locked crate"),
        ("gitSha", &"b".repeat(40), "archive Git revision"),
    ] {
        let mut wrong = retained.index.clone();
        wrong[ROOT][field] = json!(value);
        retained.write_index(&wrong);
        retained.rejects(diagnostic);
    }
    let mut stale = retained.index.clone();
    stale["unselected-1.2.3"] = stale[ROOT].clone();
    retained.write_index(&stale);
    retained.rejects("outside the selected graph");
    retained.write_index(&retained.index);
    fs::write(
        retained.cache.crate_path().join(".cargo_vcs_info.json"),
        b"{}",
    )
    .unwrap();
    retained.rejects("differs from its verified locked archive");
}

#[test]
fn admits_only_the_selected_records_and_originals_from_committed_inputs() {
    let retained = Retained::new(&[(".cargo_vcs_info.json", VCS_INFO)]);
    let second = Cache::new(
        "second",
        &[
            (
                "Cargo.toml",
                b"[package]\nname = 'second'\nversion = '1.2.3'\n",
            ),
            (".cargo_vcs_info.json", VCS_INFO),
        ],
    );
    let first_manifest = retained.cache.crate_path().join("Cargo.toml");
    let second_manifest = second.crate_path().join("Cargo.toml");
    let requests = [
        retained.cache.request(&first_manifest),
        second.request(&second_manifest),
    ];
    let lock = retained.cache.lock() + &second.lock();
    let first = serde_json::to_vec(&retained.index).unwrap();
    let mut record = retained.index[ROOT].clone();
    record["checksum"] = json!(sha256_hex(&fs::read(second.archive()).unwrap()));
    let second_label = "second-1.2.3";
    let second = serde_json::to_vec(&json!({
        ROOT: {"source": SOURCE, "checksum": "irrelevant", "gitSha": UPSTREAM_SHA, "files": {}},
        second_label: record,
    }))
    .unwrap();
    let originals = BTreeMap::from([(RETAINED_PATH.into(), b"Original terms\r\n".to_vec())]);
    let verify = |selected, originals: &_| {
        verify_with_retained_notices(
            lock.as_bytes(),
            &requests,
            &[
                RetainedNoticeDocument {
                    manifest: &first,
                    selected: None,
                },
                RetainedNoticeDocument {
                    manifest: &second,
                    selected,
                },
            ],
            originals,
        )
    };
    let selected = [second_label];
    let missing = ["missing"];
    let packages = verify(Some(&selected), &originals).unwrap();
    assert_eq!(packages.len(), 2);
    assert!(packages.iter().all(|package| package.notices.is_empty()));
    assert!(
        verify(None, &originals)
            .unwrap_err()
            .to_string()
            .contains("conflicting")
    );
    assert!(
        verify(Some(&missing), &originals)
            .unwrap_err()
            .to_string()
            .contains("absent")
    );
    let changed = BTreeMap::from([(RETAINED_PATH.into(), b"Modified original\r\n".to_vec())]);
    assert!(
        verify(Some(&selected), &changed)
            .unwrap_err()
            .to_string()
            .contains("owned paths or hashes")
    );
}

#[test]
fn captures_archive_and_retained_notices_in_distribution_format() {
    let retained = Retained::new(&[(".cargo_vcs_info.json", VCS_INFO)]);
    let name = "archive-license";
    let license_path = "legal/©-🔑";
    let archive = Cache::new(
        name,
        &[
            (
                "Cargo.toml",
                format!("[package]\nname = '{name}'\nversion = '{VERSION}'\nlicense-file = '{license_path}'\n")
                    .as_bytes(),
            ),
            (license_path, b"Archive license\n"),
        ],
    );
    let root = retained.cache.home();
    let notice_directory = "legal/External";
    fs::create_dir(root.join("legal")).unwrap();
    fs::rename(retained.third_party(), root.join(notice_directory)).unwrap();
    let mut original_manifest = serde_json::to_vec_pretty(&retained.index).unwrap();
    original_manifest.extend_from_slice(b"\r\n");
    fs::write(
        root.join(notice_directory)
            .join("registry-upstream-notices.json"),
        &original_manifest,
    )
    .unwrap();
    let lock = retained.cache.lock() + &archive.lock();
    fs::write(root.join("Cargo.lock"), &lock).unwrap();
    let packages: Vec<_> = [&retained.cache, &archive]
        .iter()
        .map(|cache| {
            json!({
                "name": cache.name,
                "version": VERSION,
                "source": SOURCE,
                "manifest_path": cache.crate_path().join("Cargo.toml"),
            })
        })
        .collect();
    let directory = format!("{name}-{VERSION}");
    let checksum = sha256_hex(&fs::read(archive.archive()).unwrap());
    let notice_checksum = sha256_hex(b"Archive license\n");
    let index = format!(
        r#"[
  {{
    "checksum": "{checksum}",
    "directory": "{directory}",
    "files": {{
      "legal/\u00a9-\ud83d\udd11": "{notice_checksum}"
    }},
    "source": "{SOURCE}"
  }}
]
"#,
    );
    let capture = json_output(registry_command(
        root,
        &["capture", notice_directory],
        &packages,
    ));
    assert_eq!(
        capture,
        json!({
            "files": {
                format!("{directory}/{license_path}"): hex::encode(b"Archive license\n"),
                "registry-notices.json": hex::encode(index),
            },
            "retained": {
                format!("RegistryUpstream/{RETAINED_PATH}"): hex::encode(b"Original terms\r\n"),
                "registry-upstream-notices.json": hex::encode(original_manifest),
            },
        })
    );
    let registry = json_output(registry_command(
        root,
        &["snapshot", notice_directory],
        &[
            snapshot_request(&retained.cache, false, true),
            snapshot_request(&archive, true, true),
        ],
    ));
    assert_eq!(registry["lock_digest"], sha256_hex(lock.as_bytes()));
    assert_eq!(registry["files"], capture["files"]);
    assert_eq!(registry["retained"], capture["retained"]);
    assert_eq!(
        registry["packages"],
        json!([
            {
                "cache_id": sha256_hex(retained.cache.crate_path().canonicalize().unwrap().as_os_str().as_encoded_bytes()),
                "checksum": sha256_hex(&fs::read(retained.cache.archive()).unwrap()),
                "inputs": null,
            },
            {
                "cache_id": sha256_hex(archive.crate_path().canonicalize().unwrap().as_os_str().as_encoded_bytes()),
                "checksum": checksum,
                "inputs": {
                    "Cargo.toml": sha256_hex(&fs::read(archive.crate_path().join("Cargo.toml")).unwrap()),
                    license_path: notice_checksum,
                },
            },
        ])
    );
}

#[test]
fn registry_snapshot_binds_cache_paths_and_applies_notice_labels_to_notice_rows() {
    let files = [("Cargo.toml", MANIFEST), ("LICENSE", b"Original license\n")];
    let first = Cache::new(NAME, &files);
    let alternate = Cache::new(NAME, &files);
    let root = first.home();
    fs::write(root.join("Cargo.lock"), first.lock()).unwrap();
    let first_request = snapshot_request(&first, true, true);
    let alternate_request = snapshot_request(&alternate, true, false);
    let registry = json_output(registry_command(
        root,
        &["snapshot", "ThirdParty"],
        &[first_request.clone(), alternate_request.clone()],
    ));
    let packages = registry["packages"].as_array().unwrap();
    assert_ne!(packages[0]["cache_id"], packages[1]["cache_id"]);
    assert_eq!(packages[0]["checksum"], packages[1]["checksum"]);
    assert_eq!(packages[0]["inputs"], packages[1]["inputs"]);

    let expect_error = |args: &[&str], requests: &[Value], reason: &str| {
        let output = registry_command(root, args, requests);
        assert!(!output.status.success());
        assert!(output.stdout.is_empty());
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains(reason), "{stderr}");
    };
    expect_error(
        &["snapshot", "ThirdParty"],
        &[
            first_request.clone(),
            snapshot_request(&alternate, false, true),
        ],
        "conflicting package identities",
    );
    expect_error(
        &["snapshot"],
        &[alternate_request.clone(), alternate_request],
        "duplicate package requests",
    );
    expect_error(&["snapshot"], &[first_request], "need a notice directory");
    expect_error(
        &["snapshot"],
        &[snapshot_request(&first, false, false)],
        "needs sources or notices",
    );
}

#[test]
fn registry_snapshot_checks_workspace_and_git_identities_against_the_same_lock() {
    let cache = Cache::new(NAME, &[("Cargo.toml", MANIFEST), ("LICENSE", b"License\n")]);
    let root = cache.home();
    let git_source = "git+https://example.org/dependency?rev=0123#0123";
    let git_record = format!(
        "\n[[package]]\nname = \"dependency\"\nversion = \"1.0.0\"\nsource = \"{git_source}\"\n"
    );
    let lock = format!(
        "{}\n[[package]]\nname = \"workspace\"\nversion = \"0.1.0\"\n{git_record}",
        cache.lock()
    );
    fs::write(root.join("Cargo.lock"), &lock).unwrap();
    let workspace = json!({"name": "workspace", "version": "0.1.0", "source": null});
    let git = json!({"name": "dependency", "version": "1.0.0", "source": git_source});
    let registry = snapshot_request(&cache, true, false);
    let request = [workspace.clone(), registry.clone(), git.clone()];
    let snapshot = json_output(registry_command(root, &["snapshot"], &request));
    assert_eq!(snapshot["lock_digest"], sha256_hex(lock.as_bytes()));
    let registry_only = json_output(registry_command(root, &["snapshot"], &[registry]));
    assert_eq!(snapshot, registry_only);

    let expect_error = |requests: &[Value], reason: &str| {
        let output = registry_command(root, &["snapshot"], requests);
        assert!(!output.status.success());
        assert!(output.stdout.is_empty());
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains(reason), "{stderr}");
    };
    let mut wrong_workspace = workspace;
    wrong_workspace["version"] = json!("0.2.0");
    expect_error(&[wrong_workspace], "No exact Cargo.lock identity");
    let mut wrong_git = git;
    wrong_git["source"] = json!("git+https://example.org/dependency?rev=0123#4567");
    expect_error(&[wrong_git], "No exact Cargo.lock identity");
    expect_error(
        &[json!({"name": NAME, "version": VERSION, "source": SOURCE})],
        "Registry packages need source or notice verification",
    );
    fs::write(root.join("Cargo.lock"), lock + &git_record).unwrap();
    expect_error(&request, "No unique Cargo.lock identity");
}

#[test]
fn registry_snapshot_distinguishes_source_only_verification_from_an_empty_notice_graph() {
    let retained = Retained::new(&[(".cargo_vcs_info.json", VCS_INFO)]);
    let root = retained.cache.home();
    fs::write(root.join("Cargo.lock"), retained.cache.lock()).unwrap();
    let notice_request = snapshot_request(&retained.cache, false, true);
    let mut legacy_request = notice_request.clone();
    legacy_request.as_object_mut().unwrap().remove("notices");
    legacy_request.as_object_mut().unwrap().remove("sources");
    let legacy = registry_command(root, &[], &[legacy_request]);
    assert!(legacy.status.success());
    assert_eq!(
        legacy.stdout,
        b"Verified registry dependency notices against the locked Cargo archives.\n"
    );

    let notice_failure = registry_command(root, &["snapshot", "ThirdParty"], &[] as &[Value]);
    assert!(!notice_failure.status.success());
    assert!(String::from_utf8_lossy(&notice_failure.stderr).contains("outside the selected graph"));
    let file = retained.notice();
    fs::write(file, b"corrupt retained").unwrap();
    let source_only = json_output(registry_command(
        root,
        &["snapshot"],
        &[snapshot_request(&retained.cache, true, false)],
    ));
    assert_eq!(source_only["files"], json!({}));
    assert_eq!(source_only["retained"], json!({}));
    assert!(source_only["packages"][0]["inputs"]["Cargo.toml"].is_string());
    let empty = json_output(registry_command(
        root,
        &["snapshot", "Other"],
        &[] as &[Value],
    ));
    assert_eq!(empty["packages"], json!([]));
    assert_eq!(
        empty["files"],
        json!({"registry-notices.json": hex::encode(b"[]\n")})
    );
    assert_eq!(empty["retained"], json!({}));
}

#[test]
fn registry_snapshot_skips_notice_selection_for_sources_only() {
    let cache = Cache::new(
        NAME,
        &[(
            "Cargo.toml",
            &[MANIFEST, b"license-file = 'absent.txt'\n"].concat(),
        )],
    );
    let root = cache.home();
    fs::write(root.join("Cargo.lock"), cache.lock()).unwrap();
    let sources = json_output(registry_command(
        root,
        &["snapshot"],
        &[snapshot_request(&cache, true, false)],
    ));
    assert!(sources["packages"][0]["inputs"]["Cargo.toml"].is_string());
    let result = registry_command(
        root,
        &["snapshot", "ThirdParty"],
        &[snapshot_request(&cache, true, true)],
    );
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr).contains("license-file is missing"));
}

#[test]
fn rejects_unowned_paths_changed_originals_and_duplicate_manifest_fields() {
    let retained = Retained::new(&[(".cargo_vcs_info.json", VCS_INFO)]);
    let unresolved = retained.notice().with_file_name("unowned");
    fs::create_dir(&unresolved).unwrap();
    retained.rejects("owned paths or hashes");
    fs::remove_dir(&unresolved).unwrap();
    fs::write(&unresolved, "unowned").unwrap();
    retained.rejects("owned paths or hashes");
    fs::remove_file(&unresolved).unwrap();
    let mut alias = retained.index.clone();
    alias[ROOT]["files"]["originals/license-mit"] = alias[ROOT]["files"][RETAINED_PATH].clone();
    retained.write_index(&alias);
    retained.rejects("alias by case");
    let mut alias = retained.index.clone();
    let digest = alias[ROOT]["files"][RETAINED_PATH].clone();
    alias[ROOT]["files"]["straße/LICENSE"] = digest.clone();
    alias[ROOT]["files"]["STRASSE/NOTICE"] = digest;
    retained.write_index(&alias);
    retained.rejects("alias by case");
    let duplicate = format!(r#"{{"{ROOT}":{0},"{ROOT}":{0}}}"#, retained.index[ROOT]);
    fs::write(retained.index_path(), duplicate).unwrap();
    retained.rejects("Duplicate registry upstream provenance field");
    retained.write_index(&retained.index);
    fs::write(retained.notice(), b"replacement").unwrap();
    retained.rejects("owned paths or hashes");
    fs::remove_file(retained.index_path()).unwrap();
    retained.rejects("requires its ownership manifest");
    fs::remove_dir_all(retained.third_party().join("RegistryUpstream")).unwrap();
    retained.rejects("Missing upstream license notices");
}

#[test]
fn rejects_retained_originals_that_override_an_archived_notice_or_git_claim() {
    for (files, diagnostic) in [
        (vec![("LICENSE", b"archive".as_slice())], "already contains license notices"),
        (vec![("LICENSE", b"".as_slice())], "Missing upstream license notices"),
        (vec![], "requires archive Git provenance"),
        (
            vec![(
                ".cargo_vcs_info.json",
                br#"{"git":{"sha1":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","dirty":true}}"#.as_slice(),
            )],
            "archive Git revision",
        ),
        (
            vec![(
                ".cargo_vcs_info.json",
                br#"{"git":{"sha1":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","dirty":true,"dirty":false}}"#.as_slice(),
            )],
            "duplicate field",
        ),
    ] {
        Retained::new(&files).rejects(diagnostic);
    }
}

#[cfg(unix)]
#[test]
fn rejects_links_in_retained_originals_and_their_parent_directory() {
    use sdk_cargo_registry::capture_notices;
    use std::os::unix::fs::symlink;

    let retained = Retained::new(&[(".cargo_vcs_info.json", VCS_INFO)]);
    for path in [
        retained.notice(),
        retained.notice().parent().unwrap().to_path_buf(),
    ] {
        let other = retained.cache.home().join("substitute");
        fs::rename(&path, &other).unwrap();
        symlink(&other, &path).unwrap();
        assert!(retained.verify().is_err());
        fs::remove_file(&path).unwrap();
        fs::rename(&other, &path).unwrap();
    }
    retained.verify().unwrap();
    symlink(retained.cache.home(), retained.cache.home().join("alias")).unwrap();
    let manifest = retained.cache.crate_path().join("Cargo.toml");
    assert!(
        capture_notices(
            retained.cache.lock().as_bytes(),
            &[retained.cache.request(&manifest)],
            retained.cache.home(),
            "alias/ThirdParty",
        )
        .is_err()
    );
}
