use sdk_rust_runtime::{
    LIBRARY_NOTICE, read_bundled_manifest, read_retained, read_retained_in, read_retained_manifest,
    verify_library_notice,
};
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
fn uses_only_bundled_originals_with_a_scoped_manifest() {
    let workspace = tempfile::tempdir().unwrap();
    let root = workspace.path();
    pin(root, VERSION);
    let bundled = read_retained(root).unwrap();
    let local_provenance = stage(root);
    let manifest = Path::new("ThirdParty/Product/Rust/provenance.json");
    let directory = root.join(manifest.parent().unwrap());
    fs::create_dir_all(&directory).unwrap();
    fs::write(directory.join("LICENSE-MIT"), b"Unrelated local original").unwrap();
    fs::write(root.join(manifest), &bundled.files["provenance.json"]).unwrap();

    let retained = read_bundled_manifest(root, manifest).unwrap();
    assert_eq!(retained.files, bundled.files);
    assert_ne!(
        retained.files["LICENSE-MIT"],
        read_retained(root).unwrap().files["LICENSE-MIT"]
    );

    fs::write(root.join(manifest), local_provenance).unwrap();
    assert!(read_bundled_manifest(root, manifest).is_err());
    pin(root, "1.99.1");
    assert!(read_bundled_manifest(root, manifest).is_err());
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

    let repeated_proof = provenance.replace(
        "\"provenance\": {",
        "\"provenance\": { \"audit\": [{\"kind\": 1, \"kind\": 2}],",
    );
    fs::write(
        workspace.path().join("ThirdParty/Rust/provenance.json"),
        repeated_proof,
    )
    .unwrap();
    assert!(read_retained(workspace.path()).is_err());
}

#[test]
fn verifies_a_scoped_manifest_with_catalog_originals_and_artifact_html() {
    let workspace = tempfile::tempdir().unwrap();
    let root = workspace.path();
    let provenance = stage(root);
    fs::create_dir(root.join("ThirdParty/Product")).unwrap();
    fs::rename(
        root.join("ThirdParty/Rust"),
        root.join("ThirdParty/Product/Rust"),
    )
    .unwrap();
    let parent = Path::new("ThirdParty/Product");
    let manifest = parent.join("Rust/provenance.json");
    let mut originals = read_retained_in(root, parent).unwrap().files;
    originals.remove("provenance.json");
    for name in originals.keys() {
        fs::remove_file(root.join(parent).join("Rust").join(name)).unwrap();
    }
    let retained = read_retained_manifest(root, &manifest, &originals).unwrap();
    assert_eq!(retained.files["provenance.json"], provenance.as_bytes());
    assert_eq!(retained.files["LICENSE-APACHE"], b"Apache example\r\n");
    verify_library_notice(&retained, LIBRARY_BYTES).unwrap();
    assert!(verify_library_notice(&retained, b"Altered artifact notice").is_err());
    assert!(read_retained_manifest(root, &root.join(&manifest), &originals).is_err());
    originals.insert("LICENSE-MIT".into(), b"Altered original".to_vec());
    assert!(read_retained_manifest(root, &manifest, &originals).is_err());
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
    let reported_sysroot = root.join("reported sysroot");
    symlink(root.join("sysroot"), &reported_sysroot).unwrap();
    let compiler = root.join("rustc");
    let script = |release: &str, revision: &str, sysroot: &str| {
        format!(
            "#!/bin/sh\n[ \"${{RUSTUP_AUTO_INSTALL:-}}\" = 0 ] && [ \"${{CARGO_NET_OFFLINE:-}}\" = true ] || exit 2\ncase \"$1 $2\" in\n  '--version --verbose') printf '%s\\r\\n' 'rustc {release} (test)' 'release: {release}' 'commit-hash: {revision}' ;;\n  '--print sysroot') printf '%s\\n' \"{sysroot}\" ;;\n  *) exit 2 ;;\nesac\n"
        )
    };
    let sysroot = "${0%/*}/reported sysroot";
    fs::write(&compiler, script(VERSION, REVISION, sysroot)).unwrap();
    fs::set_permissions(&compiler, fs::Permissions::from_mode(0o700)).unwrap();
    let verified = read_compiler(&root, &retained, compiler.as_os_str()).unwrap();
    assert_eq!(verified.banner, format!("rustc {VERSION} (test)"));
    assert_eq!(verified.revision, REVISION);
    assert_eq!(verified.sysroot, reported_sysroot);
    assert_eq!(verified.library_notice, LIBRARY_BYTES);
    assert_eq!(
        verified.report,
        format!("rustc {VERSION} (test)\nrelease: {VERSION}\ncommit-hash: {REVISION}\n")
    );
    fs::create_dir(root.join("legal")).unwrap();
    fs::rename(root.join("ThirdParty"), root.join("legal/Scoped")).unwrap();
    let capture = || {
        std::process::Command::new(env!("CARGO_BIN_EXE_sdk-rust-runtime"))
            .arg("legal/Scoped")
            .arg(&compiler)
            .current_dir(&root)
            .output()
            .unwrap()
    };
    let output = capture();
    assert!(output.status.success(), "{:?}", output.stderr);
    let captured: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let files = captured["files"].as_object().unwrap();
    assert_eq!(files.len(), 5);
    for (name, bytes) in retained.files.iter() {
        assert_eq!(files[name], hex::encode(bytes));
    }
    assert_eq!(files[LIBRARY_NOTICE], hex::encode(LIBRARY_BYTES));
    assert_eq!(
        captured["compiler"],
        json!({
            "banner": verified.banner,
            "version": VERSION,
            "revision": verified.revision,
            "sysroot": verified.sysroot,
            "report": verified.report,
        })
    );

    let rejected = |error: &str| {
        let output = capture();
        assert!(!output.status.success());
        assert!(output.stdout.is_empty());
        let message = String::from_utf8(output.stderr).unwrap();
        assert!(message.contains(error), "{message}");
    };
    for (release, revision, sysroot, error) in [
        ("1.99.0", REVISION, sysroot, "release and commit"),
        (VERSION, &"a".repeat(40), sysroot, "release and commit"),
        (VERSION, REVISION, "relative", "installed absolute sysroot"),
    ] {
        fs::write(&compiler, script(release, revision, sysroot)).unwrap();
        rejected(error);
    }
    fs::write(&compiler, script(VERSION, REVISION, sysroot)).unwrap();
    fs::write(
        root.join("legal/Scoped/Rust").join(LIBRARY_NOTICE),
        LIBRARY_BYTES,
    )
    .unwrap();
    let mut changed = LIBRARY_BYTES.to_vec();
    changed[0] ^= 1;
    fs::write(&notice, changed).unwrap();
    rejected("differs from retained provenance");
    fs::remove_file(&notice).unwrap();
    assert!(!capture().status.success());

    let original = root.join("linked-notice");
    fs::write(&original, LIBRARY_BYTES).unwrap();
    symlink(&original, &notice).unwrap();
    rejected("library notice contains a symlink");
}
