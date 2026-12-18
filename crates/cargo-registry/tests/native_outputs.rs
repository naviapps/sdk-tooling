use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, path::Path, process::Command};
use tempfile::tempdir;

fn inventory(root: &Path) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_sdk-cargo-registry"))
        .arg("native-output-inventory")
        .arg(root)
        .output()
        .unwrap()
}

fn digest(bytes: &[u8]) -> String {
    hex::encode(Sha256::digest(bytes))
}

#[test]
fn inventories_exact_receipt_bytes_nested_members_and_empty_directories() {
    let directory = tempdir().unwrap();
    let root = directory.path().join("win-x64");
    fs::create_dir_all(root.join("Other/empty")).unwrap();
    let receipt = b"{\"schema\":2}\r\n";
    fs::write(root.join("native-build.json"), receipt).unwrap();
    fs::write(root.join("fixture.dll"), b"native fixture").unwrap();
    fs::write(root.join("Other/notice.txt"), b"license fixture").unwrap();
    let result = inventory(&root);
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&result.stdout).unwrap(),
        json!({
            "files": {
                "Other/notice.txt": digest(b"license fixture"),
                "fixture.dll": digest(b"native fixture"),
                "native-build.json": digest(receipt),
            },
            "links": [],
        })
    );
}

#[cfg(unix)]
#[test]
fn reports_links_without_visiting_the_target() {
    use std::os::unix::fs::symlink;

    let directory = tempdir().unwrap();
    let root = directory.path().join("win-arm64");
    fs::create_dir_all(&root).unwrap();
    fs::write(directory.path().join("notice.txt"), b"outside the root").unwrap();
    symlink("..", root.join("parent")).unwrap();
    symlink("absent", root.join("dangling")).unwrap();
    let result = inventory(&root);
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&result.stdout).unwrap(),
        json!({
            "files": {},
            "links": ["dangling", "parent"],
        })
    );
    assert!(!inventory(&root.join("parent")).status.success());
}
