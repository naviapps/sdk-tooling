use crate::{Result, hash_file, is_link, sha256_hex, workspace};
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
    fs::{self, File, FileType, ReadDir},
    io,
    path::Path,
};

const SOURCE_EXCLUSIONS: &str = include_str!("../../../resources/source-excludes.txt");
const FIXTURE_EXTENSIONS: &[&str] = &["c", "h", "in", "json", "ps1", "py", "rs", "swift", "toml"];

/// Capture the executing native verifier and SDK support files for acceptance.
pub fn support_inputs(root: &Path, executable: &Path) -> Result<BTreeMap<String, String>> {
    let root = root.canonicalize()?;
    let metadata = executable.symlink_metadata()?;
    if !metadata.is_file() || is_link(&metadata) {
        return Err("Expected the ordinary native SDK Tooling executable".into());
    }
    let digest = hex::encode(hash_file(File::open(executable)?)?.1);
    let mut inputs = BTreeMap::from([("@sdk-tooling/executable".to_owned(), digest)]);
    let excluded: BTreeSet<_> = SOURCE_EXCLUSIONS.lines().map(OsStr::new).collect();
    let descend = |name: &OsStr| !excluded.contains(name);
    for name in ["sdk-tooling.toml", "mise.toml"] {
        let path = root.join(name);
        if path.is_file() {
            inputs.extend([artifact_input(&root, &path)?]);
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

#[cfg(test)]
mod tests {
    use super::*;

    fn write(root: &Path, name: &str) {
        let path = root.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, name).unwrap();
    }

    #[test]
    fn captures_native_executable_and_fixture_sources_excluding_generated_outputs() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("sdk");
        let executable = temp.path().join("sdk-tooling");
        fs::write(&executable, b"linked binary").unwrap();
        let sdk_inputs = [
            "sdk-tooling.toml",
            "mise.toml",
            "fixtures/acceptance/windows/Cargo.lock",
            "fixtures/acceptance/windows/config.json",
            "fixtures/acceptance/windows/main.rs",
            "fixtures/consumers/rust/Cargo.toml.in",
            "fixtures/consumers/rust/Cargo.toml",
        ];
        for name in sdk_inputs.into_iter().chain([
            "fixtures/acceptance/windows/.py",
            "fixtures/acceptance/windows/target/generated.rs",
            "fixtures/consumers/swift/.build/state.json",
            "fixtures/consumers/c/fixture.C",
            "fixtures/consumers/c/fixture.bin",
        ]) {
            write(&root, name);
        }
        let hashes = support_inputs(&root, &executable).unwrap();
        let mut expected: BTreeMap<_, _> = sdk_inputs
            .into_iter()
            .map(|name| (name.to_owned(), sha256_hex(name.as_bytes())))
            .collect();
        expected.insert(
            "@sdk-tooling/executable".into(),
            sha256_hex(b"linked binary"),
        );
        assert_eq!(hashes, expected);
        fs::write(&executable, b"changed binary").unwrap();
        assert_ne!(support_inputs(&root, &executable).unwrap(), hashes);
    }

    #[cfg(unix)]
    #[test]
    fn records_source_links_without_following_them_and_rejects_linked_tooling() {
        use std::os::unix::fs::symlink;
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("sdk");
        let executable = temp.path().join("sdk-tooling");
        fs::write(&executable, b"linked binary").unwrap();
        write(&root, "fixtures/acceptance/original.rs");
        write(&root, "extra/ignored.rs");
        let fixtures = root.join("fixtures/acceptance");
        symlink("missing.rs", fixtures.join("broken.rs")).unwrap();
        symlink("../../extra", fixtures.join("directory")).unwrap();
        symlink("fixtures/acceptance/original.rs", root.join("mise.toml")).unwrap();
        let hashes = support_inputs(&root, &executable).unwrap();
        assert_eq!(
            hashes["fixtures/acceptance/broken.rs"],
            sha256_hex(b"symlink:missing.rs")
        );
        assert_eq!(
            hashes["mise.toml"],
            sha256_hex(b"symlink:fixtures/acceptance/original.rs")
        );
        assert!(!hashes.contains_key("fixtures/acceptance/directory/ignored.rs"));
        let alias = temp.path().join("alias");
        symlink(executable, &alias).unwrap();
        assert!(support_inputs(&root, &alias).is_err());
    }
}
