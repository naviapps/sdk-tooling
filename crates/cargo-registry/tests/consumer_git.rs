use flate2::{Compression, write::ZlibEncoder};
use serde_json::{Value, json};
use std::{
    env,
    ffi::OsStr,
    fs,
    io::Write as _,
    path::{Path, PathBuf},
    process::{Command, Output, Stdio},
    slice,
};
use tempfile::TempDir;

const DIRECTORY: &str = "ThirdParty/LicenseKit";
const LICENSE: &str = "ThirdParty/LicenseKit/LICENSE";
const ATTRIBUTION: &str = "ThirdParty/LicenseKit/nested/NOTICE";
const ATTRIBUTION_BYTES: &[u8] = b"Original attribution\r\n";
const TREE_MISMATCH: &str = "notice tree differs from the pinned dependency";

struct Repositories {
    temp: TempDir,
    producer: PathBuf,
    upstream: PathBuf,
}

impl Repositories {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let [producer, upstream] = ["producer", "upstream"].map(|name| {
            let root = init(&temp.path().join(name));
            write(&root, ".gitattributes", b"ThirdParty/** -text\n");
            write(&root, "README.md", name.as_bytes());
            write(&root, LICENSE, b"Original license\r\n");
            write(&root, ATTRIBUTION, ATTRIBUTION_BYTES);
            commit(&root);
            root
        });
        Self {
            temp,
            producer,
            upstream,
        }
    }

    fn verify(&self) -> Output {
        verify_notice(
            &self.producer,
            &head(&self.producer),
            &self.upstream,
            &head(&self.upstream),
        )
    }
}

fn init(path: &Path) -> PathBuf {
    fs::create_dir(path).unwrap();
    git(
        path,
        ["init", "--quiet", "--object-format=sha1", "--template="],
    );
    PathBuf::from(git(path, ["rev-parse", "--show-toplevel"]))
}

fn git(root: &Path, args: impl IntoIterator<Item = impl AsRef<OsStr>>) -> String {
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
            "core.longpaths=true",
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=SDK Tooling Fixture",
            "-c",
            "user.email=fixture@example.invalid",
        ])
        .args(args)
        .output()
        .unwrap();
    assert!(output.status.success(), "{command:?}: {output:?}");
    String::from_utf8(output.stdout)
        .unwrap()
        .trim_end()
        .to_owned()
}

fn write(root: &Path, relative: &str, data: &[u8]) {
    let path = root.join(relative);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, data).unwrap();
}

fn commit(root: &Path) {
    git(root, ["add", "--all"]);
    git(root, ["commit", "--quiet", "-m", "Fixture"]);
}

fn head(root: &Path) -> String {
    git(root, ["rev-parse", "HEAD"])
}

fn verify_notice(
    producer: &Path,
    revision: &str,
    upstream: &Path,
    upstream_revision: &str,
) -> Output {
    Command::new(env!("CARGO_BIN_EXE_sdk-cargo-registry"))
        .current_dir(producer)
        .args(["verify-inherited-notice", revision])
        .arg(upstream)
        .args([upstream_revision, DIRECTORY])
        .output()
        .unwrap()
}

fn assert_rejected(output: Output, message: &str) {
    assert!(!output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.starts_with("Registry notices: "), "{stderr}");
    assert!(stderr.contains(message), "{stderr}");
}

#[test]
fn matches_binary_notices_at_the_pinned_bare_revision() {
    let repositories = Repositories::new();
    for root in [&repositories.producer, &repositories.upstream] {
        write(
            root,
            "ThirdParty/LicenseKit/nested/著作 権#.txt",
            b"notice\0\xff\r\n",
        );
    }
    write(
        &repositories.upstream,
        "ThirdParty/OtherLicense",
        b"Unrelated notice\n",
    );
    commit(&repositories.producer);
    commit(&repositories.upstream);
    let revision = head(&repositories.producer);
    let upstream_revision = head(&repositories.upstream);
    write(&repositories.upstream, ATTRIBUTION, b"Later attribution\n");
    commit(&repositories.upstream);

    let mirror = repositories.temp.path().join("upstream.git");
    git(
        repositories.temp.path(),
        [
            OsStr::new("clone"),
            OsStr::new("--quiet"),
            OsStr::new("--bare"),
            OsStr::new("--no-local"),
            OsStr::new("--"),
            repositories.upstream.as_os_str(),
            mirror.as_os_str(),
        ],
    );
    let output = verify_notice(
        &repositories.producer,
        &revision,
        &mirror,
        &upstream_revision,
    );
    assert!(output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");

    write(&repositories.producer, "README.md", b"Later producer\n");
    commit(&repositories.producer);
    assert_rejected(
        verify_notice(
            &repositories.producer,
            &revision,
            &mirror,
            &upstream_revision,
        ),
        "differs from its locked revision",
    );
}

#[test]
fn rejects_altered_upstream_blob_bytes_when_the_tree_matches() {
    let repositories = Repositories::new();
    let upstream = &repositories.upstream;
    let oid = git(upstream, ["rev-parse", &format!("HEAD:{ATTRIBUTION}")]);
    let loose = upstream
        .join(".git/objects")
        .join(&oid[..2])
        .join(&oid[2..]);
    let mut contents = ATTRIBUTION_BYTES.to_vec();
    contents[0] = b'X';
    let mut compressed = ZlibEncoder::new(Vec::new(), Compression::default());
    write!(compressed, "blob {}\0", contents.len()).unwrap();
    compressed.write_all(&contents).unwrap();
    // Keep the object ID in the tree and replace the bytes delivered by cat-file.
    fs::rename(&loose, loose.with_extension("original")).unwrap();
    fs::write(loose, compressed.finish().unwrap()).unwrap();

    assert_rejected(repositories.verify(), TREE_MISMATCH);
}

#[test]
fn rejects_a_notice_owned_by_a_nested_checkout() {
    let repositories = Repositories::new();
    let notice = repositories.producer.join(DIRECTORY);
    fs::remove_dir_all(&notice).unwrap();
    git(
        repositories.temp.path(),
        [
            OsStr::new("clone"),
            OsStr::new("--quiet"),
            OsStr::new("--no-local"),
            OsStr::new("--"),
            repositories.producer.as_os_str(),
            notice.as_os_str(),
        ],
    );
    assert_rejected(
        repositories.verify(),
        "must belong to the producer checkout",
    );
}

#[test]
fn requires_a_nonempty_license_in_a_matching_tree() {
    let repositories = Repositories::new();
    for root in [&repositories.producer, &repositories.upstream] {
        write(root, LICENSE, b"");
        commit(root);
    }
    assert_rejected(repositories.verify(), "nonempty LICENSE");

    for root in [&repositories.producer, &repositories.upstream] {
        fs::remove_file(root.join(LICENSE)).unwrap();
        commit(root);
    }
    assert_rejected(repositories.verify(), "nonempty LICENSE");
}

#[test]
fn rejects_different_committed_notice_bytes() {
    let repositories = Repositories::new();
    write(
        &repositories.producer,
        ATTRIBUTION,
        b"Original attribution\n",
    );
    commit(&repositories.producer);
    assert_rejected(repositories.verify(), TREE_MISMATCH);
}

#[test]
fn rejects_an_extra_committed_notice() {
    let repositories = Repositories::new();
    write(
        &repositories.producer,
        "ThirdParty/LicenseKit/EXTRA",
        b"Extra attribution\n",
    );
    commit(&repositories.producer);
    assert_rejected(repositories.verify(), TREE_MISMATCH);
}

#[test]
fn rejects_an_ignored_extra_notice() {
    let repositories = Repositories::new();
    write(
        &repositories.producer,
        ".git/info/exclude",
        b"/ThirdParty/LicenseKit/EXTRA\n",
    );
    write(
        &repositories.producer,
        "ThirdParty/LicenseKit/EXTRA",
        b"Extra attribution\n",
    );
    assert_eq!(
        git(&repositories.producer, ["status", "--porcelain=v1"]),
        ""
    );
    assert_rejected(repositories.verify(), "uncommitted build inputs");
}

#[test]
fn rejects_modified_worktree_bytes_even_when_git_status_is_clean() {
    let repositories = Repositories::new();
    git(
        &repositories.producer,
        ["update-index", "--assume-unchanged", ATTRIBUTION],
    );
    write(
        &repositories.producer,
        ATTRIBUTION,
        b"Modified attribution\n",
    );
    assert_eq!(
        git(&repositories.producer, ["status", "--porcelain=v1"]),
        ""
    );
    assert_rejected(repositories.verify(), "bytes differ from the pinned commit");
}

const GIT_URL: &str = "https://example.invalid/dependency.git";
const MANIFEST: &str = "crates/private/Cargo.toml";

struct Resolver {
    _temp: TempDir,
    workspace: PathBuf,
    checkout: PathBuf,
    revision: String,
    package: Value,
}

impl Resolver {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let checkout = init(&temp.path().join("checkout"));
        let workspace = temp.path().join("workspace");
        write(
            &checkout,
            MANIFEST,
            b"[package]\nname = 'private-dep'\nversion = '1.2.3'\n",
        );
        write(
            &checkout,
            "crates/private/src/lib.rs",
            b"// Original source\n",
        );
        commit(&checkout);
        let revision = head(&checkout);
        let source = format!("git+{GIT_URL}?rev={revision}#{revision}");
        let lock = format!(
            "version = 4\n\n[[package]]\nname = 'private-dep'\nversion = '1.2.3'\nsource = '{source}'\n"
        );
        write(&workspace, "Cargo.lock", lock.as_bytes());
        let package = json!({
            "name": "private-dep",
            "version": "1.2.3",
            "source": source,
            "manifest_path": checkout.join(MANIFEST),
        });
        Self {
            _temp: temp,
            workspace,
            checkout,
            revision,
            package,
        }
    }

    fn resolve(&self, packages: &[Value]) -> Output {
        self.resolve_dependencies(packages, &["private-dep"])
    }

    fn resolve_dependencies(&self, packages: &[Value], names: &[&str]) -> Output {
        let metadata = json!({"workspace_root": self.workspace, "packages": packages});
        let request = json!({
            "metadata": metadata.to_string(),
            "dependencies": names.iter().map(|name| (
                name.to_string(), json!({"git": GIT_URL, "rev": self.revision})
            )).collect::<serde_json::Map<_, _>>(),
        });
        let mut child = Command::new(env!("CARGO_BIN_EXE_sdk-cargo-registry"))
            .current_dir(&self.workspace)
            .arg("resolve-git-checkouts")
            .env("GIT_DIR", self.workspace.join("missing.git"))
            .env("GIT_CONFIG_COUNT", "invalid")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        serde_json::to_writer(child.stdin.take().unwrap(), &request).unwrap();
        child.wait_with_output().unwrap()
    }

    fn second_package(&self, checkout: &Path) -> Value {
        let mut package = self.package.clone();
        package["name"] = json!("second-dep");
        package["manifest_path"] = json!(checkout.join(MANIFEST));
        let lock_path = self.workspace.join("Cargo.lock");
        let lock = fs::read_to_string(lock_path).unwrap();
        let additional = lock
            .split_once("[[package]]")
            .unwrap()
            .1
            .replace("private-dep", "second-dep");
        let lock = format!("{lock}\n[[package]]{additional}");
        write(&self.workspace, "Cargo.lock", lock.as_bytes());
        package
    }
}

#[test]
fn resolves_the_root_of_a_dirty_checkout_with_a_nested_crate() {
    let resolver = Resolver::new();
    write(
        &resolver.checkout,
        "crates/private/src/lib.rs",
        b"// Dirty source\n",
    );
    let mut sibling = resolver.package.clone();
    sibling["name"] = json!("sibling-dep");
    sibling["source"] = json!("git+https://example.invalid/sibling.git?branch=main#ignored");
    let output = resolver.resolve(&[sibling, resolver.package.clone()]);
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    let checkouts: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(checkouts, json!({(GIT_URL): resolver.checkout}));
}

#[test]
fn packages_from_one_url_must_use_the_same_checkout() {
    let resolver = Resolver::new();
    #[cfg(windows)]
    let alias = resolver.checkout.with_file_name("cHeCkOuT");
    #[cfg(not(windows))]
    let alias = &resolver.checkout;
    let mut second = resolver.second_package(alias.as_ref());
    let names = ["private-dep", "second-dep"];
    let output = resolver.resolve_dependencies(&[resolver.package.clone(), second.clone()], &names);
    assert!(output.status.success(), "{output:?}");
    let checkouts: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(checkouts, json!({(GIT_URL): resolver.checkout}));

    let clone = resolver.workspace.join("other");
    git(
        &resolver.workspace,
        [
            OsStr::new("clone"),
            OsStr::new("--quiet"),
            OsStr::new("--no-local"),
            OsStr::new("--"),
            resolver.checkout.as_os_str(),
            clone.as_os_str(),
        ],
    );
    second["manifest_path"] = json!(clone.join(MANIFEST));
    assert_rejected(
        resolver.resolve_dependencies(&[resolver.package.clone(), second], &names),
        "Each Cargo Git repository requires one resolved checkout",
    );
}

#[test]
fn requires_one_exact_immutable_metadata_and_lock_identity() {
    let resolver = Resolver::new();
    let mut package = resolver.package.clone();
    let branch_source = package["source"]
        .as_str()
        .unwrap()
        .replace("?rev=", "?branch=");
    for source in [Value::Null, json!(branch_source)] {
        package["source"] = source;
        assert_rejected(
            resolver.resolve(slice::from_ref(&package)),
            "metadata must select one immutable private-dep dependency",
        );
    }
    assert_rejected(
        resolver.resolve(&[resolver.package.clone(), package]),
        "metadata must select one immutable private-dep dependency",
    );

    let mut package = resolver.package.clone();
    package["version"] = json!("9.0.0");
    assert_rejected(resolver.resolve(&[package]), "no exact Cargo.lock identity");
}

#[test]
fn rejects_checkout_head_at_another_commit() {
    let resolver = Resolver::new();
    git(
        &resolver.checkout,
        [
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "Another revision",
        ],
    );
    assert_rejected(
        resolver.resolve(slice::from_ref(&resolver.package)),
        "checkout for private-dep differs from its pinned revision",
    );
}

#[test]
fn rejects_missing_manifests_and_manifests_outside_a_checkout() {
    let resolver = Resolver::new();
    let mut package = resolver.package.clone();
    package["manifest_path"] = json!(resolver.checkout.join("missing/Cargo.toml"));
    assert_rejected(
        resolver.resolve(slice::from_ref(&package)),
        "must have an ordinary manifest",
    );

    write(&resolver.workspace, "Cargo.toml", b"[workspace]\n");
    package["manifest_path"] = json!(resolver.workspace.join("Cargo.toml"));
    assert_rejected(
        resolver.resolve(&[package]),
        "checkout for private-dep differs",
    );
}

#[cfg(unix)]
#[test]
fn rejects_linked_manifests_and_linked_ancestors() {
    use std::os::unix::fs::symlink;

    let resolver = Resolver::new();
    let mut package = resolver.package.clone();
    let manifest = resolver.checkout.join(MANIFEST);
    let linked_file = resolver.workspace.join("Cargo.toml");
    symlink(&manifest, &linked_file).unwrap();
    package["manifest_path"] = json!(linked_file);
    assert_rejected(
        resolver.resolve(slice::from_ref(&package)),
        "must have an ordinary manifest",
    );

    let linked_crate = resolver.workspace.join("linked");
    symlink(manifest.parent().unwrap(), &linked_crate).unwrap();
    package["manifest_path"] = json!(linked_crate.join("Cargo.toml"));
    assert_rejected(
        resolver.resolve(&[package]),
        "checkout for private-dep differs",
    );
}
