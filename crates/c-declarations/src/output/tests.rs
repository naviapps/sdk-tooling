use super::*;

fn checkout() -> (tempfile::TempDir, PathBuf) {
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path().canonicalize().unwrap();
    (directory, root)
}

#[test]
fn replaces_changed_outputs_and_leaves_current_outputs_alone() {
    let (_directory, root) = checkout();
    let header = root.join("include/example.h");
    let module_map = root.join("module.modulemap");
    fs::create_dir(header.parent().unwrap()).unwrap();
    fs::write(&header, b"stale header").unwrap();
    fs::write(&module_map, b"current module map").unwrap();
    let reference = root.join("original.modulemap");
    fs::hard_link(&module_map, &reference).unwrap();

    publish(
        &root,
        &BTreeMap::from([
            (header.clone(), b"new header".to_vec()),
            (module_map.clone(), b"current module map".to_vec()),
        ]),
    )
    .unwrap();

    assert_eq!(fs::read(header).unwrap(), b"new header");
    fs::write(reference, b"same file").unwrap();
    assert_eq!(fs::read(module_map).unwrap(), b"same file");
}

#[test]
fn refuses_every_write_when_a_destination_ancestor_is_a_file() {
    let (_directory, root) = checkout();
    let first = root.join("first.h");
    fs::write(&first, b"existing header").unwrap();
    fs::write(root.join("second"), b"ordinary file").unwrap();

    let error = publish(
        &root,
        &BTreeMap::from([
            (first.clone(), b"new header".to_vec()),
            (root.join("second/second.h"), b"second header".to_vec()),
        ]),
    )
    .unwrap_err();

    assert!(error.to_string().contains("ordinary file"));
    assert_eq!(fs::read(first).unwrap(), b"existing header");
    assert!(!root.join(".native-build").exists());
}

#[test]
fn refuses_destinations_outside_the_checkout_or_inside_one_another() {
    let (_directory, root) = checkout();
    let (_other, other_root) = checkout();
    let outside = other_root.join("example.h");
    assert!(publish(&root, &BTreeMap::from([(outside.clone(), Vec::new())])).is_err());
    assert!(!outside.exists());

    let directory = root.join("include");
    let header = directory.join("example.h");
    assert!(
        publish(
            &root,
            &BTreeMap::from([(directory.clone(), Vec::new()), (header, Vec::new())]),
        )
        .is_err()
    );
    assert!(!directory.exists());
    assert!(!root.join(".native-build").exists());
}

#[test]
fn shares_the_publisher_lock_and_skips_locking_when_files_match() {
    let (_directory, root) = checkout();
    let header = root.join("include/example.h");
    let outputs = BTreeMap::from([(header.clone(), b"current header".to_vec())]);
    let lock = publisher_lock(&root).unwrap();

    let error = publish(&root, &outputs).unwrap_err();
    assert!(error.to_string().contains("owns this SDK checkout"));
    assert!(!header.exists());

    fs::create_dir(header.parent().unwrap()).unwrap();
    fs::write(&header, b"current header").unwrap();
    publish(&root, &outputs).unwrap();
    drop(lock);

    fs::write(&header, b"stale header").unwrap();
    publish(&root, &outputs).unwrap();
    assert_eq!(fs::read(header).unwrap(), b"current header");
}

#[test]
fn reports_stale_and_missing_bundled_declarations_without_writing() {
    let (_directory, root) = checkout();
    let framework = root.join("Artifacts/CExample.framework/Versions/A");
    let header = framework.join("Headers/example.h");
    let module_map = framework.join("Modules/module.modulemap");
    fs::create_dir_all(header.parent().unwrap()).unwrap();
    fs::write(&header, b"stale header").unwrap();
    let bundled = BTreeMap::from([
        (header.clone(), b"current header".to_vec()),
        (module_map.clone(), b"current module map".to_vec()),
    ]);

    let error = verify_bundled(&root, &bundled).unwrap_err().to_string();
    assert!(error.contains("Headers/example.h"));
    assert!(error.contains("Modules/module.modulemap"));
    assert!(error.contains("Rebuild the affected XCFramework"));
    assert_eq!(fs::read(header).unwrap(), b"stale header");
    assert!(!module_map.exists());
    assert!(!root.join(".native-build").exists());
}

#[cfg(unix)]
#[test]
fn refuses_linked_files_and_directories_even_at_missing_destinations() {
    use std::os::unix::fs::symlink;

    let (_directory, root) = checkout();
    let (_other, other_root) = checkout();
    let source = other_root.join("lib.rs");
    fs::write(&source, b"outside source").unwrap();
    let linked_source = root.join("lib.rs");
    symlink(&source, &linked_source).unwrap();
    assert!(ordinary_file(&linked_source, false).is_err());

    let linked_directory = root.join("include");
    symlink(&other_root, &linked_directory).unwrap();
    let header = linked_directory.join("example.h");
    assert!(ordinary_file(&header, true).is_err());
    assert!(publish(&root, &BTreeMap::from([(header, b"new header".to_vec())])).is_err());
    assert!(!other_root.join("example.h").exists());

    let dangling = root.join("dangling.h");
    symlink(other_root.join("not-found.h"), &dangling).unwrap();
    assert!(ordinary_file(&dangling, true).is_err());
    assert!(!root.join(".native-build").exists());
}

#[cfg(unix)]
#[test]
fn refuses_a_linked_build_directory_or_lock_file() {
    use std::os::unix::fs::symlink;

    let (_directory, root) = checkout();
    let (_other, other_root) = checkout();
    let build = root.join(".native-build");
    symlink(&other_root, &build).unwrap();
    let header = root.join("example.h");
    let outputs = BTreeMap::from([(header.clone(), Vec::new())]);

    assert!(publish(&root, &outputs).is_err());
    assert!(!other_root.join("c-headers").exists());
    fs::remove_file(&build).unwrap();

    let lock_directory = build.join("c-headers");
    fs::create_dir_all(&lock_directory).unwrap();
    let outside_lock = other_root.join("native.lock");
    symlink(&outside_lock, lock_directory.join("native.lock")).unwrap();
    assert!(publish(&root, &outputs).is_err());
    assert!(!outside_lock.exists());
    assert!(!header.exists());
}
