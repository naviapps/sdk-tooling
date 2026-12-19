use crate::{Result, check_relative_path, hash_file, is_link, sha256_hex, workspace};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
    fs::{self, File, FileType, ReadDir},
    io,
    path::{Path, PathBuf},
};

const SOURCE_EXCLUSIONS: &str = "sdk_tooling/source-excludes.txt";
const FFI_INPUTS: &str = "crates/cargo-registry/src/ffi-inputs.json";
const RUST_HELPERS: &[&str] = &[
    SOURCE_EXCLUSIONS,
    "crates/git-repository-variables.txt",
    "crates/cargo-consumer-identity/src/bin/sdk-cargo-build-receipt.rs",
    "crates/macos-inspector/src/lib.rs",
];
const FIXTURE_EXTENSIONS: &[&str] = &["c", "h", "in", "json", "ps1", "py", "rs", "swift", "toml"];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FfiInputs {
    files: BTreeSet<String>,
    registry: String,
    declarations: String,
    aliases: BTreeMap<String, String>,
}

/// Capture the Tooling and SDK support files recorded in Windows acceptance receipts.
pub fn support_inputs(
    root: &Path,
    tooling_root: &Path,
    rust_root: &Path,
) -> Result<BTreeMap<String, String>> {
    let root = root.canonicalize()?;
    let tooling_root = tooling_root.canonicalize()?;
    let rust_root = rust_root.canonicalize()?;
    let exclusions = fs::read_to_string(rust_root.join(SOURCE_EXCLUSIONS))?;
    let excluded: BTreeSet<_> = exclusions.lines().map(OsStr::new).collect();
    let descend = |name: &OsStr| !excluded.contains(name);

    let mut tooling = BTreeMap::new();
    walk(
        &tooling_root.join("sdk_tooling"),
        &descend,
        &mut |path, _| {
            if glob_suffix(path, ".py") {
                tooling.extend([artifact_input(&tooling_root, path)?]);
            }
            Ok(())
        },
    )?;
    for name in RUST_HELPERS {
        tooling.extend([artifact_input(&rust_root, &rust_root.join(name))?]);
    }
    tooling.extend(ffi_inputs(&rust_root)?);

    let mut inputs: BTreeMap<_, _> = tooling
        .into_iter()
        .map(|(key, value)| (format!("@sdk-tooling/{key}"), value))
        .collect();
    for name in ["sdk-tooling.toml", "mise.toml"] {
        let path = root.join(name);
        if path.is_file() {
            inputs.extend([artifact_input(&root, &path)?]);
        }
    }
    if let Some(entries) = directory_entries(&root.join("distribution"))? {
        for entry in entries {
            let path = entry?.path();
            if glob_suffix(&path, ".py") {
                inputs.extend([artifact_input(&root, &path)?]);
            }
        }
    }
    for directory in ["fixtures/consumers", "fixtures/acceptance"] {
        walk(&root.join(directory), &descend, &mut |path, kind| {
            if !kind.is_dir() && fixture_source(path) {
                inputs.extend([artifact_input(&root, path)?]);
            }
            Ok(())
        })?;
    }
    Ok(inputs)
}

fn ffi_inputs(root: &Path) -> Result<BTreeMap<String, String>> {
    let catalog_path = root.join(FFI_INPUTS);
    let catalog_bytes = fs::read(ordinary_file(root, &catalog_path)?)?;
    let catalog: FfiInputs = serde_json::from_slice(&catalog_bytes)?;
    for name in catalog
        .files
        .iter()
        .chain([&catalog.registry, &catalog.declarations])
    {
        check_relative_path(name)?;
    }
    let mut sources: BTreeSet<_> = catalog.files.iter().map(|name| root.join(name)).collect();
    walk(
        &root.join(&catalog.registry),
        &|_| true,
        &mut |path, kind| {
            if kind.is_file() || kind.is_symlink() {
                sources.insert(path.to_owned());
            }
            Ok(())
        },
    )?;

    let mut found_source = false;
    walk(
        &root.join(&catalog.declarations),
        &|name| name != "tests",
        &mut |path, _| {
            if glob_suffix(path, ".rs") && path.file_name() != Some(OsStr::new("tests.rs")) {
                sources.insert(path.to_owned());
                found_source = true;
            }
            Ok(())
        },
    )?;
    if !found_source {
        return Err("Rust helper source is missing for c-declarations".into());
    }

    sources.remove(&catalog_path);
    let mut inputs = BTreeMap::from([(FFI_INPUTS.to_owned(), sha256_hex(&catalog_bytes))]);
    for path in sources {
        let digest = hash_file(File::open(ordinary_file(root, &path)?)?)?.1;
        inputs.insert(relative_key(root, &path)?, hex::encode(digest));
    }
    for (name, target) in catalog.aliases {
        check_relative_path(&name)?;
        let digest = inputs
            .get(&target)
            .filter(|_| catalog.files.contains(&target))
            .ok_or("FFI input alias must target a required file")?
            .clone();
        if inputs.insert(name, digest).is_some() {
            return Err("FFI input alias conflicts with an input path".into());
        }
    }
    Ok(inputs)
}

fn directory_entries(path: &Path) -> Result<Option<ReadDir>> {
    match path.read_dir() {
        Ok(entries) => Ok(Some(entries)),
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
            ) =>
        {
            Ok(None)
        }
        Err(error) => Err(error.into()),
    }
}

fn walk(
    directory: &Path,
    descend: &impl Fn(&OsStr) -> bool,
    visit: &mut impl FnMut(&Path, FileType) -> Result<()>,
) -> Result<()> {
    if let Some(entries) = directory_entries(directory)? {
        for entry in entries {
            let entry = entry?;
            let kind = entry.file_type()?;
            let path = entry.path();
            visit(&path, kind)?;
            if kind.is_dir() && descend(&entry.file_name()) {
                walk(&path, descend, visit)?;
            }
        }
    }
    Ok(())
}

fn glob_suffix(path: &Path, suffix: &str) -> bool {
    let name = path
        .file_name()
        .expect("directory entry name")
        .to_string_lossy();
    if cfg!(windows) {
        name.get(name.len().saturating_sub(suffix.len())..)
            .is_some_and(|ending| ending.eq_ignore_ascii_case(suffix))
    } else {
        name.ends_with(suffix)
    }
}

fn fixture_source(path: &Path) -> bool {
    let name = path
        .file_name()
        .expect("fixture entry name")
        .to_string_lossy();
    name == "Cargo.lock"
        || name
            .trim_start_matches('.')
            .rsplit_once('.')
            .is_some_and(|(_, extension)| FIXTURE_EXTENSIONS.contains(&extension))
}

fn relative_key(root: &Path, path: &Path) -> Result<String> {
    let relative = workspace::strip_source_root(root, path)
        .ok_or_else(|| format!("Support input escapes its source root: {}", path.display()))?;
    let components = relative
        .iter()
        .map(OsStr::to_str)
        .collect::<Option<Vec<_>>>()
        .ok_or("Expected a UTF-8 support input path")?;
    Ok(components.join("/"))
}

fn artifact_input(root: &Path, path: &Path) -> Result<(String, String)> {
    // Resolve parent aliases while retaining the final symbolic link for the receipt.
    let parent = path.parent().ok_or("Expected a support input parent")?;
    let name = path.file_name().ok_or("Expected a support input name")?;
    let path = parent.canonicalize()?.join(name);
    let key = relative_key(root, &path)?;
    let metadata = path.symlink_metadata()?;
    let digest = if metadata.is_symlink() {
        link_hash(&fs::read_link(&path)?)?
    } else if metadata.is_file() && !is_link(&metadata) {
        hex::encode(hash_file(File::open(&path)?)?.1)
    } else {
        return Err(format!(
            "Expected an ordinary support input file: {}",
            path.display()
        )
        .into());
    };
    Ok((key, digest))
}

fn link_hash(target: &Path) -> Result<String> {
    let text = target
        .to_str()
        .ok_or("Expected a UTF-8 support input link")?;
    #[cfg(windows)]
    {
        // Restore the verbatim prefix removed by Rust when Windows can use the short spelling.
        use std::path::{Component, Prefix};

        if let Some(Component::Prefix(prefix)) = target.components().next() {
            match prefix.kind() {
                Prefix::Disk(_) if target.has_root() => {
                    return Ok(sha256_hex(format!(r"symlink:\\?\{text}").as_bytes()));
                }
                Prefix::UNC(..) => {
                    return Ok(sha256_hex(
                        format!(r"symlink:\\?\UNC\{}", &text[2..]).as_bytes(),
                    ));
                }
                _ => {}
            }
        }
    }
    Ok(sha256_hex(format!("symlink:{text}").as_bytes()))
}

fn ordinary_file(root: &Path, path: &Path) -> Result<PathBuf> {
    let relative = path.strip_prefix(root)?;
    workspace::input_file(root, relative, true)
        .ok()
        .flatten()
        .ok_or_else(|| {
            format!(
                "Rust helper requires ordinary input files: {}",
                path.display()
            )
            .into()
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    const CATALOG: &[u8] = include_bytes!("ffi-inputs.json");

    fn write(root: &Path, name: &str) {
        let path = root.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, name).unwrap();
    }

    fn tooling_sources(tooling: &Path, rust: &Path) {
        for name in [
            "sdk_tooling/adapters.py",
            "sdk_tooling/nested/fixture.py",
            "sdk_tooling/target/ignored.py",
        ] {
            write(tooling, name);
        }
        let catalog: FfiInputs = serde_json::from_slice(CATALOG).unwrap();
        for name in RUST_HELPERS
            .iter()
            .copied()
            .chain(catalog.files.iter().map(String::as_str))
        {
            write(rust, name);
        }
        for name in [
            "crates/c-declarations/src/render.rs",
            "crates/c-declarations/src/tests/ignored.rs",
            "crates/c-declarations/src/render/tests.rs",
            "crates/c-declarations/src/render/ignored.txt",
            "crates/cargo-registry/src/tests.rs",
            "crates/cargo-registry/src/tests/expected.txt",
        ] {
            write(rust, name);
        }
        fs::write(rust.join(FFI_INPUTS), CATALOG).unwrap();
        fs::write(rust.join(SOURCE_EXCLUSIONS), b"target\n.build\n").unwrap();
    }

    #[test]
    fn installed_rust_sources_keep_the_checkout_receipt_keys() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("sdk");
        let checkout = temp.path().join("tooling");
        let installed = temp.path().join("site-packages");
        let bundled = installed.join("sdk_tooling/rust-source");
        tooling_sources(&checkout, &checkout);
        tooling_sources(&installed, &bundled);

        let sdk_inputs = [
            "sdk-tooling.toml",
            "mise.toml",
            "distribution/verify_windows.py",
            "fixtures/acceptance/windows/Cargo.lock",
            "fixtures/acceptance/windows/config.json",
            "fixtures/acceptance/windows/main.rs",
            "fixtures/acceptance/windows/run.ps1",
            "fixtures/consumers/c/main.c",
            "fixtures/consumers/c/test.h",
            "fixtures/consumers/rust/Cargo.toml.in",
            "fixtures/consumers/rust/Cargo.toml",
            "fixtures/consumers/swift/Package.swift",
            "fixtures/consumers/macos/probe.py",
        ];
        for name in sdk_inputs.into_iter().chain([
            "distribution/tests/ignored.py",
            "fixtures/acceptance/windows/.py",
            "fixtures/acceptance/windows/target/generated.rs",
            "fixtures/consumers/swift/.build/state.json",
            "fixtures/consumers/c/fixture.C",
            "fixtures/consumers/c/fixture.bin",
        ]) {
            write(&root, name);
        }
        let hashes = support_inputs(&root, &checkout, &checkout).unwrap();
        assert_eq!(hashes, support_inputs(&root, &installed, &bundled).unwrap());
        let mut expected: BTreeMap<_, _> = sdk_inputs
            .into_iter()
            .map(|name| (name.to_owned(), sha256_hex(name.as_bytes())))
            .collect();
        for name in [
            "Cargo.lock",
            "Cargo.toml",
            "crates/c-declarations/Cargo.toml",
            "crates/c-declarations/src/render.rs",
            "crates/c_header.rs",
            "crates/cargo-consumer-identity/src/bin/sdk-cargo-build-receipt.rs",
            "crates/cargo-registry/Cargo.toml",
            "crates/cargo-registry/src/lib.rs",
            "crates/cargo-registry/src/main.rs",
            "crates/cargo-registry/src/tests.rs",
            "crates/cargo-registry/src/tests/expected.txt",
            "crates/git-repository-variables.txt",
            "crates/macos-inspector/src/lib.rs",
            "crates/pe_header.rs",
            "crates/pinned_tools.rs",
            "crates/windows-pe/Cargo.toml",
            "crates/windows-pe/src/lib.rs",
            "rust-toolchain.toml",
            "sdk_tooling/adapters.py",
            "sdk_tooling/nested/fixture.py",
        ] {
            expected.insert(format!("@sdk-tooling/{name}"), sha256_hex(name.as_bytes()));
        }
        expected.extend([
            (
                format!("@sdk-tooling/{SOURCE_EXCLUSIONS}"),
                sha256_hex(b"target\n.build\n"),
            ),
            (
                "@sdk-tooling/crates/c-declarations/Cargo.lock".into(),
                sha256_hex(b"Cargo.lock"),
            ),
            (
                "@sdk-tooling/crates/cargo-registry/src/ffi-inputs.json".into(),
                sha256_hex(CATALOG),
            ),
        ]);
        assert_eq!(hashes, expected);
    }

    #[test]
    fn catalog_edits_supply_the_receipt_rules_and_hash() {
        use serde_json::{Value, json};

        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("sdk");
        let checkout = temp.path().join("tooling");
        tooling_sources(&checkout, &checkout);
        write(&root, "sdk-tooling.toml");

        let source = "crates/another_helper.rs";
        let alias = "crates/another_helper/source.rs";
        write(&checkout, source);
        let mut catalog: Value = serde_json::from_slice(CATALOG).unwrap();
        catalog["files"].as_array_mut().unwrap().push(json!(source));
        catalog["aliases"][alias] = json!(source);
        let catalog_path = checkout.join(FFI_INPUTS);
        let edited = serde_json::to_vec(&catalog).unwrap();
        fs::write(&catalog_path, &edited).unwrap();

        let hashes = support_inputs(&root, &checkout, &checkout).unwrap();
        assert_eq!(
            hashes[&format!("@sdk-tooling/{FFI_INPUTS}")],
            sha256_hex(&edited),
        );
        assert_eq!(
            hashes[&format!("@sdk-tooling/{source}")],
            sha256_hex(source.as_bytes())
        );
        assert_eq!(
            hashes[&format!("@sdk-tooling/{alias}")],
            hashes[&format!("@sdk-tooling/{source}")]
        );

        catalog["aliases"][alias] = json!("crates/cargo-registry/src/tests.rs");
        fs::write(&catalog_path, serde_json::to_vec(&catalog).unwrap()).unwrap();
        assert!(support_inputs(&root, &checkout, &checkout).is_err());

        let aliases = catalog["aliases"].as_object_mut().unwrap();
        aliases.remove(alias);
        aliases.insert("../invalid_alias".into(), json!(source));
        fs::write(&catalog_path, serde_json::to_vec(&catalog).unwrap()).unwrap();
        assert!(support_inputs(&root, &checkout, &checkout).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn source_links_are_recorded_without_following_them_and_rust_links_are_rejected() {
        use std::os::unix::fs::symlink;

        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("sdk");
        let checkout = temp.path().join("tooling");
        tooling_sources(&checkout, &checkout);
        write(&root, "fixtures/acceptance/original.py");
        write(&root, "extra/ignored.py");
        let fixtures = root.join("fixtures/acceptance");
        symlink("missing.py", fixtures.join("broken.py")).unwrap();
        symlink("../../extra", fixtures.join("directory")).unwrap();
        symlink("fixtures/acceptance/original.py", root.join("mise.toml")).unwrap();
        symlink("missing.toml", root.join("sdk-tooling.toml")).unwrap();

        let hashes = support_inputs(&root, &checkout, &checkout).unwrap();
        assert_eq!(
            hashes["fixtures/acceptance/broken.py"],
            sha256_hex(b"symlink:missing.py")
        );
        assert_eq!(
            hashes["mise.toml"],
            sha256_hex(b"symlink:fixtures/acceptance/original.py")
        );
        assert!(!hashes.contains_key("fixtures/acceptance/directory/ignored.py"));
        assert!(!hashes.contains_key("sdk-tooling.toml"));

        symlink(
            "main.rs",
            checkout.join("crates/cargo-registry/src/linked.rs"),
        )
        .unwrap();
        assert!(support_inputs(&root, &checkout, &checkout).is_err());
    }
}
