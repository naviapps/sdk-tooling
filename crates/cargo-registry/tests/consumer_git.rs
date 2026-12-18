use flate2::{Compression, write::ZlibEncoder};
use sdk_cargo_registry::{Result, verify_inherited_notice};
use std::{
    ffi::OsStr,
    fs,
    io::Write as _,
    path::{Path, PathBuf},
};
use tempfile::TempDir;

#[path = "support/git_consumer.rs"]
mod fixture;

use fixture::{commit, git, head, init, write};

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

    fn verify(&self) -> Result<()> {
        verify_notice(
            &self.producer,
            &head(&self.producer),
            &self.upstream,
            &head(&self.upstream),
        )
    }
}

fn verify_notice(
    producer: &Path,
    revision: &str,
    upstream: &Path,
    upstream_revision: &str,
) -> Result<()> {
    verify_inherited_notice(producer, revision, upstream, upstream_revision, DIRECTORY)
}

fn assert_rejected(result: Result<()>, message: &str) {
    let error = result.unwrap_err().to_string();
    assert!(error.contains(message), "{error}");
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
    output.unwrap();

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
