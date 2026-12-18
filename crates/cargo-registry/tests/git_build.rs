use sdk_cargo_registry::{GitBuildRequest, Notice, PackageRequest, verify_git_build_sources};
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
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().join(name);
        fs::create_dir(&root).unwrap();
        git(&root, &["init", "--object-format=sha1"]);
        // Use Git's ordinary absolute path even when the system temp path is aliased.
        let root = PathBuf::from(git(&root, &["rev-parse", "--show-toplevel"]));
        let manifest = root.join(CRATE_PATH).join("Cargo.toml");
        for (path, bytes) in [
            (
                "Cargo.toml",
                b"[workspace]\nmembers = ['crates/member']\n".as_slice(),
            ),
            (CONFIG, b"[build]\njobs = 1\n"),
            (NOTICE, ORIGINAL),
            (MEMBER_INPUT, b"Embedded input"),
            (".gitignore", b"**/extra-input\n.cargo/config\n"),
        ] {
            write(&root.join(path), bytes);
        }
        write(
            &manifest,
            format!("[package]\nname = '{name}'\nversion = '1.0.0'\n").as_bytes(),
        );
        git(&root, &["add", "."]);
        git(&root, &["commit", "-m", "Fixture"]);
        let revision = git(&root, &["rev-parse", "HEAD"]);
        let source = format!("git+https://example.invalid/{name}.git?rev={revision}#{revision}");
        write(&root.join(".cargo-ok"), b"untracked Cargo marker");
        Self {
            _directory: directory,
            root,
            name,
            source,
            manifest,
        }
    }

    fn request<'a>(
        &'a self,
        optional_files: &'a [String],
        required_files: &'a [String],
    ) -> GitBuildRequest<'a> {
        GitBuildRequest {
            package: PackageRequest {
                name: self.name,
                version: "1.0.0",
                source: &self.source,
                manifest_path: &self.manifest,
            },
            optional_files,
            required_files,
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
