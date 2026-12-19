use super::*;

struct Fixture {
    workspace: tempfile::TempDir,
    root: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        let workspace = tempfile::tempdir().unwrap();
        let root = workspace.path().canonicalize().unwrap().join("sdk");
        fs::create_dir(&root).unwrap();
        let fixture = Self { workspace, root };
        fixture.git(&["init", "--quiet", "--template="]);
        fixture.file(
            ".gitignore",
            b"/target/\n/.build/\n/build/\n/.native-build/\n",
        );
        fixture.file("Artifacts/framework", b"distribution binary");
        fixture.file("Artifacts/native-build.json", b"distribution receipt");
        fixture.git(&["add", "--all"]);
        fixture.git(&["commit", "--quiet", "-m", "Fixture"]);
        fixture
    }

    fn git(&self, args: &[&str]) {
        let output = crate::git_checkout::isolated_command(Path::new("git"), &self.root)
            .args([
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
            ])
            .args(args)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stdout)
        );
    }

    fn file(&self, relative: &str, data: &[u8]) -> PathBuf {
        let path = self.root.join(relative);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, data).unwrap();
        path
    }

    fn clean(&self, paths: &[&str]) -> Result<()> {
        clean_builds(&self.root, paths)
    }

    fn rejects(&self, paths: &[&str], message: &str) {
        let error = self.clean(paths).unwrap_err().to_string();
        assert!(error.contains(message), "{error}");
    }
}

#[test]
fn removes_declared_builds_idempotently_preserving_other_paths() {
    let fixture = Fixture::new();
    for path in [
        "target/debug/tool",
        ".build/package",
        "build/bindings/package",
    ] {
        fixture.file(path, b"generated");
    }
    let other = fixture.file("build/other/result", b"other");
    for _ in 0..2 {
        fixture
            .clean(&["target", ".build", "build/bindings", ".native-build"])
            .unwrap();
    }
    for path in ["target", ".build", "build/bindings", ".native-build"] {
        assert!(!fixture.root.join(path).exists(), "{path}");
    }
    assert_eq!(fs::read(other).unwrap(), b"other");
    assert_eq!(
        fs::read(fixture.root.join("Artifacts/framework")).unwrap(),
        b"distribution binary"
    );
    assert_eq!(
        fs::read(fixture.root.join("Artifacts/native-build.json")).unwrap(),
        b"distribution receipt"
    );
}

#[test]
fn requires_tracked_ignore_and_preserves_committed_artifacts_after_staged_removal() {
    let fixture = Fixture::new();
    let ignore = fixture.file("外部 SDK/.gitignore", b"/target/\n");
    fixture.git(&["add", "--", "外部 SDK/.gitignore"]);
    let unicode_build = fixture.file("外部 SDK/target/debug/result", b"generated");
    fixture.clean(&["外部 SDK/target"]).unwrap();
    assert!(!unicode_build.exists());
    assert_eq!(fs::read(ignore).unwrap(), b"/target/\n");
    let kept = fixture.file(".build/debug/item", b"generated");
    fixture.file(".gitignore", b"/.build/\n/Artifacts/\n");
    fixture.git(&[
        "rm",
        "--cached",
        "--",
        "Artifacts/framework",
        "Artifacts/native-build.json",
    ]);
    fixture.rejects(&[".build", "Artifacts"], "tracked");
    assert!(kept.exists());
    for path in ["Artifacts/framework", "Artifacts/native-build.json"] {
        assert!(fixture.root.join(path).is_file());
    }
}

#[test]
fn rejects_untracked_local_ignores_invalid_paths_and_unexpected_files() {
    let fixture = Fixture::new();
    fixture.file(".git/info/exclude", b"/.private/\n");
    let private = fixture.file(".private/data", b"private");
    for path in [".private", "unignored"] {
        fixture.rejects(&[path], "tracked .gitignore");
    }
    for path in [
        ".git",
        "../outside",
        "/absolute",
        "build/.package.rollback-1",
        "build/trailing.",
        "build/trailing ",
    ] {
        fixture.rejects(&[path], "checkout-relative");
    }
    assert!(private.is_file());
    let unexpected = fixture.file("target", b"file");
    fixture.rejects(&["target"], "unexpected file");
    assert!(unexpected.is_file());
}

#[test]
fn refuses_symlink_ancestors_and_preserves_outside_directory() {
    let fixture = Fixture::new();
    let external = fixture.workspace.path().join("outside");
    fs::create_dir_all(external.join("bindings")).unwrap();
    let marker = external.join("bindings/marker");
    fs::write(&marker, b"outside").unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(&external, fixture.root.join("build")).unwrap();
    #[cfg(windows)]
    if let Err(error) = std::os::windows::fs::symlink_dir(&external, fixture.root.join("build")) {
        if error.raw_os_error() == Some(1314) {
            return;
        }
        panic!("{error}");
    }
    fixture.rejects(&["build/bindings"], "inside the checkout");
    assert_eq!(fs::read(marker).unwrap(), b"outside");
}

#[test]
fn holds_all_native_locks_before_deleting_and_preserves_rollbacks() {
    let fixture = Fixture::new();
    let target = fixture.file("target/debug/item", b"generated");
    let native = fixture.file(".native-build/packages/package", b"generated");
    let windows = fixture.file("build/windows/win-x64/temp", b"generated");
    let rollback = fixture.file(
        "build/windows/win-x64/.package.rollback-1/previous.nupkg",
        b"previous",
    );
    let native_directory = fixture.root.join(".native-build");
    let windows_directory = fixture.root.join("build/windows");
    drop(lock(&native_directory).unwrap());
    {
        let _guard = lock(&windows_directory).unwrap();
        fixture.rejects(
            &["target", ".native-build", "build"],
            "Another native build owns",
        );
        for path in [&target, &native, &windows] {
            assert!(path.is_file());
        }
    }
    fixture.rejects(
        &["build/windows/win-x64/.package.rollback-1"],
        "checkout-relative",
    );
    fixture
        .clean(&["target", ".native-build", "build"])
        .unwrap();
    for path in [&target, &native, &windows] {
        assert!(!path.exists());
    }
    for path in [
        rollback,
        native_directory.join("native.lock"),
        windows_directory.join("native.lock"),
    ] {
        assert!(path.is_file());
    }
}
