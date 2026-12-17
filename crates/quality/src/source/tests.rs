use super::*;
use std::fs;

const MANIFEST: &str = "selected source.json";

fn write(root: &Path, name: &str, contents: &[u8]) {
    let path = root.join(name);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, contents).unwrap();
}

fn manifest(root: &Path, contents: &[u8]) -> (PathBuf, String) {
    write(root, MANIFEST, contents);
    (root.join(MANIFEST), sha256_hex(contents))
}

fn git(root: &Path, args: &[&str]) {
    let output = git_command(root).args(args).output().unwrap();
    assert!(output.status.success(), "{:?}", output);
}

#[test]
fn git_selects_tracked_and_new_files_with_repository_ignore_rules() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    git(root, &["init", "--quiet"]);
    write(root, ".gitignore", b"ignored.py\nowned.py\n");
    for name in [
        "owned.py",
        "ignored.py",
        "removed.py",
        "Sources/Target/main.py",
        "tools/build",
        "tools/new 日本語.py",
        "ThirdParty/original.py",
        "target/generated.py",
    ] {
        write(root, name, b"");
    }
    git(root, &["add", "--force", "owned.py", "removed.py"]);
    fs::remove_file(root.join("removed.py")).unwrap();

    assert_eq!(
        files(root, true).unwrap(),
        [
            ".gitignore",
            "Sources/Target/main.py",
            "owned.py",
            "tools/build",
            "tools/new 日本語.py",
        ]
    );
}

#[test]
fn snapshot_selects_gitless_current_files_and_preserves_exclusions() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    let (path, digest) = manifest(
        &root,
        r#"{"version":1,"files":["Artifacts/generated.py","Sources/Target/main.py","tools/日本語.py"]}"#
            .as_bytes(),
    );
    write(&root, "Sources/Target/main.py", b"first");
    write(&root, "tools/日本語.py", b"");
    write(&root, "not-captured.py", b"");
    write(&root, "Sources/Target/main.py", b"changed");

    let selected = snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest)))
        .unwrap()
        .unwrap();
    assert_eq!(selected, ["Sources/Target/main.py", "tools/日本語.py"]);
    assert_eq!(
        snapshot_files(
            &root,
            Some(dir.path().join(MANIFEST).as_os_str()),
            Some(OsStr::new(&digest)),
        )
        .unwrap()
        .as_ref(),
        Some(&selected),
    );
    assert_eq!(fs::read(root.join(&selected[0])).unwrap(), b"changed");
    assert!(!root.join(".git").exists());

    let (path, digest) = manifest(
        &root,
        br#"{"version":1,"files":["Artifacts/generated.py"]}"#,
    );
    assert_eq!(
        snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest))).unwrap(),
        Some(Vec::new())
    );
}

#[cfg(target_os = "linux")]
#[test]
fn git_rejects_non_utf8_names_without_substituting_paths() {
    use std::os::unix::ffi::OsStrExt;

    let dir = tempfile::tempdir().unwrap();
    git(dir.path(), &["init", "--quiet"]);
    let name = OsStr::from_bytes(b"source-\xff.py");
    fs::write(dir.path().join(name), b"").unwrap();
    let error = files(dir.path(), true).unwrap_err();
    assert!(error.to_string().contains("Git source names must be UTF-8"));
}

#[test]
fn invalid_snapshot_input_cannot_fall_back_to_git() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    let (path, digest) = manifest(&root, br#"{"version":1,"files":["source.py"]}"#);
    write(&root, "source.py", b"");
    let digest = OsStr::new(&digest);
    let path = path.as_os_str();
    assert_eq!(snapshot_files(&root, None, None).unwrap(), None);
    for (path, digest) in [
        (None, Some(digest)),
        (Some(path), None),
        (Some(OsStr::new("")), Some(digest)),
        (Some(path), Some(OsStr::new(""))),
        (Some(path), Some(OsStr::new(&"0".repeat(64)))),
        (Some(path), Some(OsStr::new(&"A".repeat(64)))),
    ] {
        assert!(snapshot_files(&root, path, digest).is_err());
    }
    write(&root, MANIFEST, br#"{"version":1,"files":["other.py"]}"#);
    assert!(snapshot_files(&root, Some(path), Some(digest)).is_err());
}

#[test]
fn snapshot_rejects_noncanonical_manifest_paths_and_missing_sources() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    let (_, digest) = manifest(&root, br#"{"version":1,"files":["source.py"]}"#);
    write(&root, "source.py", b"");
    let digest = Some(OsStr::new(&digest));
    for name in [MANIFEST, "./selected source.json", "outside.json"] {
        assert!(snapshot_files(&root, Some(OsStr::new(name)), digest).is_err());
    }
    let sep = std::path::MAIN_SEPARATOR;
    for middle in [
        format!(".{sep}"),
        format!("sub{sep}..{sep}"),
        sep.to_string(),
    ] {
        let noncanonical = format!("{}{sep}{middle}{MANIFEST}", root.display());
        assert!(snapshot_files(&root, Some(OsStr::new(&noncanonical)), digest).is_err());
    }
    let (path, digest) = manifest(&root, br#"{"version":1,"files":["missing.py"]}"#);
    let digest = Some(OsStr::new(&digest));
    assert!(snapshot_files(&root, Some(path.as_os_str()), digest).is_err());
    fs::create_dir(root.join("missing.py")).unwrap();
    assert!(snapshot_files(&root, Some(path.as_os_str()), digest).is_err());
}

#[test]
fn invalid_snapshot_documents_and_source_names_are_rejected() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    write(&root, "source.py", b"");
    for contents in [
        &b"not JSON"[..],
        &b"\xff\xfe{\x00"[..],
        &b"\xef\xbb\xbf{}"[..],
        br#"[1,["source.py"]]"#,
        br#"{"version":true,"files":["source.py"]}"#,
        br#"{"version":2,"files":["source.py"]}"#,
        br#"{"version":1,"files":[]}"#,
        br#"{"version":1,"files":[1]}"#,
        br#"{"version":1,"files":["source.py"],"extra":true}"#,
        br#"{"version":1,"version":1,"files":["source.py"]}"#,
        br#"{"version":1,"files":["source.py","source.py"]}"#,
        br#"{"version":1,"files":["z.py","a.py"]}"#,
    ] {
        let (path, digest) = manifest(&root, contents);
        assert!(
            snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest))).is_err(),
            "{:?}",
            contents,
        );
    }
    for name in [
        "",
        ".",
        "./source.py",
        "../source.py",
        "/source.py",
        "a//b.py",
        "a/./b.py",
        "a/../b.py",
        "a/",
        "a\\b.py",
        "C:source.py",
        "C:/source.py",
        "a\n.py",
        "a\0.py",
        MANIFEST,
        "SELECTED SOURCE.JSON",
        "ſelected source.json",
    ] {
        let contents = serde_json::json!({"version": 1, "files": [name]});
        let (path, digest) = manifest(&root, contents.to_string().as_bytes());
        let error =
            snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest))).unwrap_err();
        assert!(
            error.to_string().contains("Unsafe source selection name"),
            "{error}"
        );
    }
}

#[test]
fn snapshot_rejects_overlong_bytes_and_inventories() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    let (path, digest) = manifest(&root, &vec![b' '; MANIFEST_LIMIT as usize + 1]);
    let error =
        snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest))).unwrap_err();
    assert!(error.to_string().contains("exceeds its bound"));

    let files: Vec<_> = (0..100_001)
        .map(|index| format!("Artifacts/{index:06}"))
        .collect();
    let contents = serde_json::json!({"version": 1, "files": files}).to_string();
    let (path, digest) = manifest(&root, contents.as_bytes());
    let error =
        snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest))).unwrap_err();
    assert!(
        error
            .to_string()
            .contains("Invalid source selection manifest")
    );
}

#[cfg(unix)]
#[test]
fn linked_inputs_are_rejected_and_a_manifest_parent_alias_is_allowed() {
    use std::os::unix::fs::symlink;

    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    write(&root, "target/original.py", b"");
    write(&root, "source.py", b"");
    let (path, digest) = manifest(&root, br#"{"version":1,"files":["source.py"]}"#);
    let digest = Some(OsStr::new(&digest));
    let alias = root.join("alias");
    symlink(&root, &alias).unwrap();
    assert_eq!(
        snapshot_files(&root, Some(alias.join(MANIFEST).as_os_str()), digest).unwrap(),
        Some(vec!["source.py".into()])
    );
    fs::rename(&path, root.join("actual.json")).unwrap();
    symlink(root.join("actual.json"), &path).unwrap();
    assert!(snapshot_files(&root, Some(path.as_os_str()), digest).is_err());
    fs::remove_file(path).unwrap();

    symlink(root.join("target"), root.join("Sources")).unwrap();
    let (path, digest) = manifest(&root, br#"{"version":1,"files":["Sources/original.py"]}"#);
    let error =
        snapshot_files(&root, Some(path.as_os_str()), Some(OsStr::new(&digest))).unwrap_err();
    assert!(error.to_string().contains("ordinary first-party files"));
}
