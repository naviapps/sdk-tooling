#![cfg(any(target_os = "macos", target_os = "linux"))]

use std::fs::{self, File};
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::path::PathBuf;

use rustix::fs::{FlockOperation, flock};

#[path = "../src/bin/sdk-macos-cache/storage.rs"]
mod storage;

const PACKAGE: &str = "fixture-sdk";
const KEY: &str = "fixture-build";
const BUNDLE: &str = "Example.xcframework";
const RECEIPT: &str = "example.build.json";

struct Fixture {
    _scratch: tempfile::TempDir,
    checkout: PathBuf,
    directory: PathBuf,
    source: PathBuf,
    products: [(String, String); 1],
}

impl Fixture {
    fn new() -> Self {
        let scratch = tempfile::tempdir().unwrap();
        let root = scratch.path().canonicalize().unwrap();
        let source = root.join("source/Artifacts");
        let checkout = root.join("checkout");
        fs::create_dir(&checkout).unwrap();
        let library = source.join(BUNDLE).join("Versions/A");
        fs::create_dir_all(&library).unwrap();
        fs::write(library.join("Example"), "library").unwrap();
        fs::set_permissions(library.join("Example"), fs::Permissions::from_mode(0o755)).unwrap();
        symlink("A", library.parent().unwrap().join("Current")).unwrap();
        symlink(
            "Versions/Current/Example",
            source.join(BUNDLE).join("Example"),
        )
        .unwrap();
        fs::write(source.join(RECEIPT), "receipt").unwrap();
        fs::write(source.join("unrelated"), "ignored").unwrap();
        Self {
            _scratch: scratch,
            checkout,
            directory: root.join("cache"),
            source,
            products: [(BUNDLE.into(), RECEIPT.into())],
        }
    }

    fn slot(&self) -> storage::Slot {
        storage::Slot::new(&self.directory, &self.checkout, PACKAGE).unwrap()
    }

    fn publish(&self, key: &str) -> std::io::Result<()> {
        self.slot().publish(key, &self.source, &self.products)
    }

    fn restore(&self, key: &str) -> bool {
        self.slot()
            .restore(key, &self.checkout.join("Artifacts"), &self.products)
            .is_some()
    }

    fn snapshot(&self) -> PathBuf {
        self.directory.join(PACKAGE)
    }
}

#[test]
fn restores_independent_bytes_and_literal_links_for_declared_products() {
    let fixture = Fixture::new();
    assert!(!fixture.restore(KEY));
    fixture.publish(KEY).unwrap();
    assert!(!fixture.restore("another-key"));
    assert!(fixture.restore(KEY));
    let artifacts = fixture.checkout.join("Artifacts");
    assert!(!artifacts.join("unrelated").exists());
    let link = artifacts.join(BUNDLE).join("Example");
    assert_eq!(
        link.read_link().unwrap(),
        PathBuf::from("Versions/Current/Example")
    );
    assert_eq!(link.metadata().unwrap().mode() & 0o777, 0o755);
    let source = fixture.source.join(BUNDLE).join("Example");
    assert_ne!(
        source.metadata().unwrap().ino(),
        link.metadata().unwrap().ino()
    );
    fs::write(link, "consumer changes").unwrap();
    assert_eq!(fs::read(source).unwrap(), b"library");
}

#[test]
fn rejects_linked_receipts_and_escaping_links_without_installing_artifacts() {
    let fixture = Fixture::new();
    fixture.publish(KEY).unwrap();
    let artifacts = fixture.snapshot().join("Artifacts");
    let receipt = artifacts.join(RECEIPT);
    fs::remove_file(&receipt).unwrap();
    symlink(fixture.source.join(RECEIPT), receipt).unwrap();
    assert!(!fixture.restore(KEY));
    assert!(!fixture.checkout.join("Artifacts").exists());
    fixture.publish(KEY).unwrap();
    symlink(
        fixture.source.join(RECEIPT),
        artifacts.join(BUNDLE).join("escape"),
    )
    .unwrap();
    assert!(!fixture.restore(KEY));
    assert!(!fixture.checkout.join("Artifacts").exists());
}

#[test]
fn failed_copy_retains_the_previous_snapshot_and_removes_pending_files() {
    let fixture = Fixture::new();
    fixture.publish(KEY).unwrap();
    fs::remove_file(fixture.source.join(RECEIPT)).unwrap();
    assert!(fixture.publish("other-key").is_err());
    assert!(fixture.restore(KEY));
    assert!(
        !fixture
            .directory
            .join(format!(".{PACKAGE}-pending"))
            .exists()
    );
}

#[test]
fn refuses_linked_slots_and_existing_destinations() {
    let fixture = Fixture::new();
    fixture.publish(KEY).unwrap();
    let previous = fixture.checkout.join("previous");
    fs::rename(fixture.snapshot(), &previous).unwrap();
    symlink(&previous, fixture.snapshot()).unwrap();
    assert!(!fixture.restore(KEY));
    assert!(fixture.publish(KEY).is_err());
    assert!(previous.join("Artifacts").join(RECEIPT).is_file());
    fs::remove_file(fixture.snapshot()).unwrap();
    fs::rename(previous, fixture.snapshot()).unwrap();
    let artifacts = fixture.checkout.join("Artifacts");
    fs::create_dir(&artifacts).unwrap();
    assert!(!fixture.restore(KEY));
    assert_eq!(artifacts.read_dir().unwrap().count(), 0);
}

#[test]
fn both_operations_use_the_existing_per_package_lock() {
    let fixture = Fixture::new();
    fixture.publish(KEY).unwrap();
    let lock = File::open(
        fixture
            .directory
            .join(format!(".{PACKAGE}-lock/native.lock")),
    )
    .unwrap();
    flock(&lock, FlockOperation::NonBlockingLockExclusive).unwrap();
    assert!(!fixture.restore(KEY));
    assert!(fixture.publish(KEY).is_err());
    drop(lock);
    assert!(fixture.restore(KEY));
}
