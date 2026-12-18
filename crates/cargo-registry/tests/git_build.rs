use sdk_cargo_registry::{
    GitBuildRequest, GitNoticeRequest, Notice, PackageRequest, VerifiedPackage,
    verify_git_build_sources, verify_git_package_notices,
};
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

const CRATE_PATH: &str = "crates/member";
const CONFIG: &str = ".cargo/config.toml";
const NOTICE: &str = "ThirdParty/Upstream/LICENSE";
const ORIGINAL: &[u8] = b"Original upstream notice\r\nSecond line\r\n";
const MEMBER_INPUT: &str = "crates/member/ThirdParty/embedded.txt";

struct Checkout {
    _directory: tempfile::TempDir,
    root: PathBuf,
    name: &'static str,
    source: String,
    manifest: PathBuf,
}

impl Checkout {
    fn new(name: &'static str) -> Self {
        let manifest = format!("[package]\nname = '{name}'\nversion = '1.0.0'\n");
        Self::with_files(
            name,
            CRATE_PATH,
            &[
                ("Cargo.toml", b"[workspace]\nmembers = ['crates/member']\n"),
                (CONFIG, b"[build]\njobs = 1\n"),
                (NOTICE, ORIGINAL),
                (MEMBER_INPUT, b"Embedded input"),
                (".gitignore", b"**/extra-input\n.cargo/config\n"),
                ("crates/member/Cargo.toml", manifest.as_bytes()),
            ],
        )
    }

    fn with_files(name: &'static str, directory: &str, files: &[(&str, &[u8])]) -> Self {
        let tempdir = tempfile::tempdir().unwrap();
        let root = tempdir.path().join(name);
        fs::create_dir(&root).unwrap();
        git(&root, &["init", "--object-format=sha1"]);
        // Use Git's ordinary absolute path even when the system temp path is aliased.
        let root = PathBuf::from(git(&root, &["rev-parse", "--show-toplevel"]));
        for (path, bytes) in files {
            write(&root.join(path), bytes);
        }
        git(&root, &["add", "."]);
        git(&root, &["commit", "-m", "Fixture"]);
        let revision = git(&root, &["rev-parse", "HEAD"]);
        let source = format!("git+https://example.invalid/{name}.git?rev={revision}#{revision}");
        write(&root.join(".cargo-ok"), b"untracked Cargo marker");
        Self {
            _directory: tempdir,
            manifest: root.join(directory).join("Cargo.toml"),
            root,
            name,
            source,
        }
    }

    fn request<'a>(
        &'a self,
        optional_files: &'a [String],
        required_files: &'a [String],
    ) -> GitBuildRequest<'a> {
        GitBuildRequest {
            package: self.package(),
            optional_files,
            required_files,
        }
    }

    fn package(&self) -> PackageRequest<'_> {
        PackageRequest {
            name: self.name,
            version: "1.0.0",
            source: &self.source,
            manifest_path: &self.manifest,
        }
    }

    fn notice_request<'a>(&'a self, license_file: Option<&'a str>) -> GitNoticeRequest<'a> {
        GitNoticeRequest {
            package: self.package(),
            license_file,
        }
    }

    fn lock_entry(&self) -> String {
        format!(
            "[[package]]\nname = '{}'\nversion = '1.0.0'\nsource = '{}'\n",
            self.name, self.source
        )
    }

    fn change_without_dirty_status(&self, path: &str, bytes: &[u8]) {
        git(&self.root, &["update-index", "--assume-unchanged", path]);
        write(&self.root.join(path), bytes);
        assert_eq!(git(&self.root, &["status", "--porcelain"]), "?? .cargo-ok");
    }
}

fn write(path: &Path, bytes: &[u8]) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, bytes).unwrap();
}

fn git(root: &Path, arguments: &[&str]) -> String {
    let null = if cfg!(windows) { "nul" } else { "/dev/null" };
    let mut command = Command::new("git");
    for (name, _) in env::vars_os() {
        if name
            .to_string_lossy()
            .to_ascii_uppercase()
            .starts_with("GIT_")
        {
            command.env_remove(name);
        }
    }
    let output = command
        .current_dir(root)
        .env("GIT_CONFIG_GLOBAL", null)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .args([
            "-c",
            &format!("core.hooksPath={null}"),
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.longpaths=true",
            "-c",
            "user.name=SDK Tooling Fixture",
            "-c",
            "user.email=fixture@example.invalid",
        ])
        .args(arguments)
        .output()
        .unwrap();
    assert!(output.status.success(), "{command:?}: {output:?}");
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

#[test]
fn captures_exact_originals_outside_the_crate_in_request_order() {
    let a = Checkout::new("a");
    let b = Checkout::new("b");
    let lock = a.lock_entry() + &b.lock_entry();
    let optional = [CONFIG.to_owned(), ".cargo/config".to_owned()];
    let required = [NOTICE.to_owned()];
    let mut requests = [
        a.request(&optional, &required),
        b.request(&optional, &required),
    ];
    if a.root < b.root {
        requests.swap(0, 1);
    }
    let captured = verify_git_build_sources(lock.as_bytes(), &requests).unwrap();
    for (result, request) in captured.iter().zip(requests) {
        assert_eq!(
            result.checkout.join(CRATE_PATH).join("Cargo.toml"),
            request.package.manifest_path
        );
        assert_eq!(
            result.notices,
            [Notice {
                path: NOTICE.to_owned(),
                contents: ORIGINAL.to_vec(),
            }]
        );
    }
}

#[test]
fn rejects_unverified_originals_and_optional_build_inputs() {
    let checkout = Checkout::new("fixture");
    let lock = checkout.lock_entry();
    let optional = [CONFIG.to_owned(), ".cargo/config".to_owned()];
    let required = [NOTICE.to_owned()];
    let verify = |optional: &[String], required: &[String]| {
        verify_git_build_sources(lock.as_bytes(), &[checkout.request(optional, required)])
    };
    assert!(
        verify(&optional, &["Missing".to_owned()])
            .unwrap_err()
            .to_string()
            .contains("missing required original notices")
    );
    assert!(
        verify(&["../outside".to_owned()], &required)
            .unwrap_err()
            .to_string()
            .contains("Unsafe relative")
    );
    assert!(
        verify(&["Cargo.toml/child".to_owned()], &required)
            .unwrap_err()
            .to_string()
            .contains("ordinary parent directories")
    );
    let ignored_config = checkout.root.join(".cargo/config");
    write(&ignored_config, b"Ignored config");
    assert!(
        verify(&optional, &required)
            .unwrap_err()
            .to_string()
            .contains("uncommitted build inputs")
    );
    fs::remove_file(ignored_config).unwrap();
    for (path, original) in [
        (CONFIG, b"[build]\njobs = 1\n".as_slice()),
        (NOTICE, ORIGINAL),
    ] {
        checkout.change_without_dirty_status(path, b"Different bytes");
        assert!(
            verify(&optional, &required)
                .unwrap_err()
                .to_string()
                .contains("bytes differ")
        );
        write(&checkout.root.join(path), original);
    }
}

#[test]
fn checks_the_full_crate_and_the_exact_lock_identity() {
    let checkout = Checkout::new("fixture");
    let lock = checkout.lock_entry();
    let mut request = checkout.request(&[], &[]);
    request.package.version = "0.0.0";
    assert!(
        verify_git_build_sources(lock.as_bytes(), &[request])
            .unwrap_err()
            .to_string()
            .contains("No exact Cargo.lock identity")
    );
    let ignored = checkout
        .root
        .join(CRATE_PATH)
        .join("ThirdParty/extra-input");
    write(&ignored, b"Ignored build input");
    assert!(
        verify_git_build_sources(lock.as_bytes(), &[checkout.request(&[], &[])])
            .unwrap_err()
            .to_string()
            .contains("uncommitted build inputs")
    );
    fs::remove_file(ignored).unwrap();
    checkout.change_without_dirty_status(MEMBER_INPUT, b"Different input");
    assert!(
        verify_git_build_sources(lock.as_bytes(), &[checkout.request(&[], &[])])
            .unwrap_err()
            .to_string()
            .contains("bytes differ")
    );
}

const MEMBER: &str = "outer/nested/crates/member";
const SIBLING: &str = "outer/nested/crates/sibling/Cargo.toml";
const RELATIVE_LICENSE: &str = "../../legal/terms.txt";
const DECLARED: &[u8] = b"Declared original\r\n\xff";

fn notice_checkout() -> Checkout {
    Checkout::with_files(
        "member",
        MEMBER,
        &[
            ("Cargo.toml", b"[workspace]\n"),
            ("LICENSE", b"Outer workspace notice"),
            ("outer/nested/Cargo.toml", b"[workspace]\n"),
            ("outer/nested/License.Apache", ORIGINAL),
            ("outer/nested/Notice-empty", b""),
            ("outer/nested/LiCeNcE", b"Different prefix"),
            ("outer/nested/NOTICE-DIRECTORY/README", b"Not a file"),
            ("outer/nested/legal/terms.txt", DECLARED),
            ("outer/nested/legal/COPYING", b"Not at workspace root"),
            (
                "outer/nested/crates/member/Cargo.toml",
                b"[package]\nname = 'member'\nversion = '1.0.0'\n[workspace]\n",
            ),
            (
                "outer/nested/crates/member/vendor/Copyright.txt",
                b"Member notice",
            ),
            (
                "outer/nested/crates/member/vendor/licence.txt",
                b"Different prefix",
            ),
            (
                "outer/nested/crates/member/NOTICE-DIRECTORY/README",
                b"Basename does not match",
            ),
            (SIBLING, b"[package]\nname = 'sibling'\nversion = '1.0.0'\n"),
            (
                "outer/nested/crates/sibling/vendor/CoPYiNG",
                b"Sibling notice",
            ),
            (
                ".gitignore",
                b"/outer/nested/crates/Cargo.toml\n/outer/nested/legal/local.txt\n",
            ),
        ],
    )
}

fn originals(package: &VerifiedPackage) -> Vec<(&str, &[u8])> {
    package
        .notices
        .iter()
        .map(|notice| (notice.path.as_str(), notice.contents.as_slice()))
        .collect()
}

#[test]
fn captures_git_notices_in_workspace_paths_and_request_order() {
    let shared = notice_checkout();
    let standalone = Checkout::with_files(
        "standalone",
        "crates/standalone",
        &[
            (
                "Cargo.toml",
                b"[package]\nname = 'outside'\nversion = '1.0.0'\n",
            ),
            ("LICENSE", b"Outside the standalone crate"),
            (
                "crates/standalone/Cargo.toml",
                b"[package]\nname = 'standalone'\nversion = '1.0.0'\n[workspace]\n",
            ),
            ("crates/standalone/nested/NOTICE", b"Standalone notice"),
        ],
    );
    let lock = shared.lock_entry()
        + &standalone.lock_entry()
        + &format!(
            "[[package]]\nname = 'sibling'\nversion = '1.0.0'\nsource = '{}'\n",
            shared.source
        );
    let sibling_manifest = shared.root.join(SIBLING);
    let absolute_license = shared.root.join("outer/nested/legal/terms.txt");
    let captures = verify_git_package_notices(
        lock.as_bytes(),
        &[
            GitNoticeRequest {
                package: PackageRequest {
                    name: "sibling",
                    version: "1.0.0",
                    source: &shared.source,
                    manifest_path: &sibling_manifest,
                },
                license_file: Some(absolute_license.to_str().unwrap()),
            },
            standalone.notice_request(Some("")),
            shared.notice_request(Some(RELATIVE_LICENSE)),
            shared.notice_request(None),
        ],
    )
    .unwrap();
    assert_eq!(
        captures
            .iter()
            .map(|package| (package.name.as_str(), package.version.as_str()))
            .collect::<Vec<_>>(),
        [
            ("sibling", "1.0.0"),
            ("standalone", "1.0.0"),
            ("member", "1.0.0"),
            ("member", "1.0.0"),
        ]
    );
    assert_eq!(
        originals(&captures[0]),
        [
            ("License.Apache", ORIGINAL),
            ("Notice-empty", b""),
            ("crates/sibling/vendor/CoPYiNG", b"Sibling notice"),
            ("legal/terms.txt", DECLARED),
        ]
    );
    assert_eq!(
        originals(&captures[1]),
        [("nested/NOTICE", b"Standalone notice".as_slice())]
    );
    assert_eq!(
        originals(&captures[2]),
        [
            ("License.Apache", ORIGINAL),
            ("Notice-empty", b""),
            ("crates/member/vendor/Copyright.txt", b"Member notice"),
            ("legal/terms.txt", DECLARED),
        ]
    );
    assert_eq!(
        originals(&captures[3]),
        [
            ("License.Apache", ORIGINAL),
            ("Notice-empty", b""),
            ("crates/member/vendor/Copyright.txt", b"Member notice"),
        ]
    );
}

#[test]
fn binds_ancestor_manifests_and_selected_notice_bytes_to_git() {
    let checkout = notice_checkout();
    let lock = checkout.lock_entry();
    let verify = || verify_git_package_notices(lock.as_bytes(), &[checkout.notice_request(None)]);
    assert!(verify().is_ok());
    for (path, replacement) in [
        ("Cargo.toml", b"[package]\n".as_slice()),
        ("outer/nested/Cargo.toml", b"[package]\n"),
        ("outer/nested/License.Apache", b"Different notice"),
    ] {
        let original = fs::read(checkout.root.join(path)).unwrap();
        checkout.change_without_dirty_status(path, replacement);
        assert!(verify().is_err(), "accepted changed {path}");
        write(&checkout.root.join(path), &original);
    }
    assert!(verify().is_ok());
    let ignored_manifest = checkout.root.join("outer/nested/crates/Cargo.toml");
    write(&ignored_manifest, b"[workspace]\n");
    assert_eq!(
        git(&checkout.root, &["status", "--porcelain"]),
        "?? .cargo-ok"
    );
    assert!(verify().is_err(), "accepted an untracked ancestor manifest");
    fs::remove_file(ignored_manifest).unwrap();
    fs::remove_file(checkout.root.join("outer/nested/Cargo.toml")).unwrap();
    assert_eq!(
        git(&checkout.root, &["status", "--porcelain"]),
        "?? .cargo-ok"
    );
    assert!(
        verify().is_err(),
        "accepted a missing tracked ancestor manifest"
    );
}

#[test]
fn requires_declared_git_license_to_be_tracked_within_workspace() {
    let checkout = notice_checkout();
    let lock = checkout.lock_entry();
    write(
        &checkout.root.join("outer/nested/legal/local.txt"),
        b"Ignored file",
    );
    let outside = checkout.root.join("LICENSE");
    for path in [
        "../../legal/missing.txt",
        "../../legal/local.txt",
        "../../../../LICENSE",
        outside.to_str().unwrap(),
    ] {
        assert!(
            verify_git_package_notices(lock.as_bytes(), &[checkout.notice_request(Some(path))])
                .is_err(),
            "accepted {path}"
        );
    }
}

#[cfg(unix)]
#[test]
fn rejects_links_in_declared_git_license_paths() {
    use std::os::unix::fs::symlink;

    let checkout = notice_checkout();
    let legal = checkout.root.join("outer/nested/legal");
    fs::create_dir(legal.join("ordinary")).unwrap();
    symlink("terms.txt", legal.join("alias.txt")).unwrap();
    symlink("ordinary", legal.join("alias-dir")).unwrap();
    git(
        &checkout.root,
        &[
            "add",
            "outer/nested/legal/alias.txt",
            "outer/nested/legal/alias-dir",
        ],
    );
    git(&checkout.root, &["commit", "-m", "Link fixtures"]);
    let revision = git(&checkout.root, &["rev-parse", "HEAD"]);
    let checkout = Checkout {
        source: format!("git+https://example.invalid/member.git?rev={revision}#{revision}"),
        ..checkout
    };
    let lock = checkout.lock_entry();
    assert!(
        verify_git_package_notices(
            lock.as_bytes(),
            &[checkout.notice_request(Some("../../legal/ordinary/../terms.txt"))]
        )
        .is_ok()
    );
    for path in [
        "../../legal/alias.txt",
        "../../legal/alias-dir/../terms.txt",
    ] {
        assert!(
            verify_git_package_notices(lock.as_bytes(), &[checkout.notice_request(Some(path))])
                .is_err(),
            "accepted {path}"
        );
    }
}
