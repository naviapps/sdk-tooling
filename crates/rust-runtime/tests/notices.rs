use sdk_rust_runtime::{LIBRARY_NOTICE, read_retained};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{fs, path::Path};

const VERSION: &str = "1.100.0";
const REVISION: &str = "0123456789abcdef0123456789abcdef01234567";
const LIBRARY_BYTES: &[u8] = b"Exact compiler library notice\r\n";

fn pin(root: &Path, version: &str) {
    fs::write(
        root.join("rust-toolchain.toml"),
        format!("[toolchain]\nchannel = {version:?}\n"),
    )
    .unwrap();
}

fn stage(root: &Path) -> String {
    pin(root, VERSION);
    let directory = root.join("ThirdParty/Rust");
    fs::create_dir_all(&directory).unwrap();
    let mut records = serde_json::Map::new();
    for (name, bytes) in [
        ("LICENSE-APACHE", b"Apache example\r\n".as_slice()),
        ("LICENSE-MIT", b"MIT example\n".as_slice()),
        ("COPYRIGHT", b"Copyright example\n".as_slice()),
        (LIBRARY_NOTICE, LIBRARY_BYTES),
    ] {
        records.insert(
            name.into(),
            json!({"bytes": bytes.len(), "sha256": hex::encode(Sha256::digest(bytes))}),
        );
        if name != LIBRARY_NOTICE {
            fs::write(directory.join(name), bytes).unwrap();
        }
    }
    let provenance = serde_json::to_string_pretty(&json!({
        "version": VERSION,
        "provenance": {"repository": "https://github.com/rust-lang/rust", "revision": REVISION},
        "files": records,
    }))
    .unwrap()
        + "\n";
    fs::write(directory.join("provenance.json"), &provenance).unwrap();
    provenance
}

#[test]
fn reads_the_pinned_bundle_without_a_compiler() {
    let workspace = tempfile::tempdir().unwrap();
    pin(workspace.path(), VERSION);
    let retained = read_retained(workspace.path()).unwrap();
    assert_eq!(retained.version, VERSION);
    assert_eq!(retained.files.len(), 4);
    assert!(!retained.files.contains_key(LIBRARY_NOTICE));
    assert_eq!(retained.files["LICENSE-MIT"].len(), 1_068);
    pin(workspace.path(), "nightly");
    assert!(read_retained(workspace.path()).is_err());
    pin(workspace.path(), "1.99.1");
    assert!(read_retained(workspace.path()).is_err());
}

#[test]
fn binds_existing_originals_and_retains_raw_metadata() {
    let workspace = tempfile::tempdir().unwrap();
    let provenance = stage(workspace.path());
    let retained = read_retained(workspace.path()).unwrap();
    assert_eq!(retained.files["LICENSE-APACHE"], b"Apache example\r\n");
    assert_eq!(retained.files["provenance.json"], provenance.as_bytes());
    let directory = workspace.path().join("ThirdParty/Rust");
    fs::write(directory.join("LICENSE-APACHE"), b"Different notice").unwrap();
    assert!(read_retained(workspace.path()).is_err());
    // Missing provenance in a selected retained tree is an error, even if a
    // bundled snapshot exists for the same release.
    fs::remove_file(directory.join("provenance.json")).unwrap();
    assert!(read_retained(workspace.path()).is_err());
}

#[test]
fn rejects_a_duplicate_notice_record() {
    let workspace = tempfile::tempdir().unwrap();
    let provenance = stage(workspace.path());
    let duplicate = provenance.replace(
        "\"COPYRIGHT\": {",
        "\"COPYRIGHT\": {\"bytes\": 1, \"sha256\": \"\"},\n\"COPYRIGHT\": {",
    );
    fs::write(
        workspace.path().join("ThirdParty/Rust/provenance.json"),
        duplicate,
    )
    .unwrap();
    assert!(read_retained(workspace.path()).is_err());
}

#[cfg(unix)]
#[test]
fn verifies_compiler_commit_and_library_notice_without_following_links() {
    use sdk_rust_runtime::read_compiler;
    use std::os::unix::fs::{PermissionsExt, symlink};

    let workspace = tempfile::tempdir().unwrap();
    let root = workspace.path().canonicalize().unwrap();
    stage(&root);
    let retained = read_retained(&root).unwrap();
    let documentation = root.join("sysroot/share/doc/rust");
    fs::create_dir_all(&documentation).unwrap();
    let notice = documentation.join(LIBRARY_NOTICE);
    fs::write(&notice, LIBRARY_BYTES).unwrap();
    let compiler = root.join("rustc");
    let script = |revision: &str| {
        format!(
            "#!/bin/sh\ncase \"$1 $2\" in\n  '--version --verbose') printf '%s\\n' 'rustc {VERSION} (test)' 'release: {VERSION}' 'commit-hash: {revision}' ;;\n  '--print sysroot') printf '%s\\n' \"${{0%/*}}/sysroot\" ;;\n  *) exit 2 ;;\nesac\n"
        )
    };
    fs::write(&compiler, script(REVISION)).unwrap();
    fs::set_permissions(&compiler, fs::Permissions::from_mode(0o700)).unwrap();
    let verified = read_compiler(&root, &retained, compiler.as_os_str()).unwrap();
    assert_eq!(verified.banner, format!("rustc {VERSION} (test)"));
    assert_eq!(verified.revision, REVISION);
    assert_eq!(verified.sysroot, root.join("sysroot"));
    assert_eq!(verified.library_notice, LIBRARY_BYTES);

    fs::write(&compiler, script(&"a".repeat(40))).unwrap();
    assert!(read_compiler(&root, &retained, compiler.as_os_str()).is_err());
    fs::write(&compiler, script(REVISION)).unwrap();
    let original = root.join("linked-notice");
    fs::rename(&notice, &original).unwrap();
    symlink(&original, &notice).unwrap();
    assert!(read_compiler(&root, &retained, compiler.as_os_str()).is_err());
}
