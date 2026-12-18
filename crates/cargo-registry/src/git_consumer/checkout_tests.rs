use super::{Pin, Result, resolve_pinned_checkouts};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    ffi::OsStr,
    fs,
    path::{Path, PathBuf},
    slice,
};
use tempfile::TempDir;

#[path = "../../tests/support/git_consumer.rs"]
mod fixture;

use fixture::{commit, git, head, init, write};

fn assert_rejected(result: Result<BTreeMap<String, PathBuf>>, message: &str) {
    let error = result.unwrap_err().to_string();
    assert!(error.contains(message), "{error}");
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

    fn resolve(&self, packages: &[Value]) -> Result<BTreeMap<String, PathBuf>> {
        self.resolve_dependencies(packages, &["private-dep"])
    }

    fn resolve_dependencies(
        &self,
        packages: &[Value],
        names: &[&str],
    ) -> Result<BTreeMap<String, PathBuf>> {
        let metadata = json!({"workspace_root": self.workspace, "packages": packages});
        let pins = names
            .iter()
            .map(|name| {
                (
                    name.to_string(),
                    Pin {
                        git: GIT_URL.to_owned(),
                        rev: self.revision.clone(),
                    },
                )
            })
            .collect();
        resolve_pinned_checkouts(
            &self.workspace.canonicalize().unwrap(),
            &serde_json::to_vec(&metadata).unwrap(),
            &pins,
            Path::new("git"),
        )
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
    assert_eq!(
        output.unwrap(),
        BTreeMap::from([(GIT_URL.to_owned(), resolver.checkout.clone())])
    );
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
    assert_eq!(
        output.unwrap(),
        BTreeMap::from([(GIT_URL.to_owned(), resolver.checkout.clone())])
    );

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
