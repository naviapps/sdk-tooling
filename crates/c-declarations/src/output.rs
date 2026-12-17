use std::{
    collections::BTreeMap,
    fs::{self, File, Metadata, OpenOptions, TryLockError},
    io::{self, Write},
    path::{Component, Path, PathBuf},
};

use crate::Error;

pub(crate) fn ordinary_file(path: &Path, allow_missing: bool) -> Result<(), Error> {
    ordinary_path(path, false, allow_missing)?;
    Ok(())
}

fn ordinary_path(path: &Path, directory: bool, allow_missing: bool) -> Result<bool, Error> {
    let kind = if directory { "directory" } else { "file" };
    let invalid = || format!("C bindings require an ordinary {kind}: {}", path.display());
    if !path.is_absolute() || path.components().any(|part| part == Component::ParentDir) {
        return Err(invalid().into());
    }

    let ancestors: Vec<_> = path.ancestors().collect();
    for ancestor in ancestors.into_iter().rev() {
        let metadata = match ancestor.symlink_metadata() {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return if allow_missing {
                    Ok(false)
                } else {
                    Err(invalid().into())
                };
            }
            Err(error) => return Err(error.into()),
        };
        let valid_type = if ancestor != path || directory {
            metadata.is_dir()
        } else {
            metadata.is_file()
        };
        if !valid_type || is_link(&metadata) {
            return Err(invalid().into());
        }
    }
    Ok(true)
}

fn is_link(metadata: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;

        // Junctions and other reparse points can redirect an ordinary lookup.
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
        metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
    }
    #[cfg(not(windows))]
    metadata.is_symlink()
}

pub(crate) fn verify_bundled(
    root: &Path,
    bundled: &BTreeMap<PathBuf, Vec<u8>>,
) -> Result<(), Error> {
    check_root(root)?;
    let changed = different(root, bundled)?;
    if changed.is_empty() {
        return Ok(());
    }
    let names = changed
        .iter()
        .map(|(path, _)| {
            let relative = path.strip_prefix(root)?;
            Ok(relative.to_string_lossy().replace('\\', "/"))
        })
        .collect::<Result<Vec<_>, std::path::StripPrefixError>>()?
        .join(", ");
    Err(format!(
        "Generated C headers or module maps differ: {names}. Rebuild the affected XCFramework."
    )
    .into())
}

pub(crate) fn publish(root: &Path, outputs: &BTreeMap<PathBuf, Vec<u8>>) -> Result<(), Error> {
    check_root(root)?;
    if different(root, outputs)?.is_empty() {
        return Ok(());
    }

    let _lock = publisher_lock(root)?;
    let mut staged = Vec::new();
    for (path, bytes) in different(root, outputs)? {
        let parent = path
            .parent()
            .ok_or("C bindings require a parent directory")?;
        fs::create_dir_all(parent)?;
        ordinary_path(parent, true, false)?;

        let mut builder = tempfile::Builder::new();
        builder.prefix("native-stage-");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;

            builder.permissions(fs::Permissions::from_mode(0o666));
        }
        let mut file = builder.tempfile_in(parent)?;
        file.write_all(bytes)?;
        if fs::read(file.path())? != bytes {
            return Err(format!(
                "Native staging changed the C declaration: {}",
                path.display()
            )
            .into());
        }
        staged.push((path, file));
    }

    for (path, _) in &staged {
        ordinary_file(path, true)?;
    }
    for (path, file) in staged {
        file.persist(path).map_err(|failure| {
            format!(
                "Could not publish C declaration {}: {}",
                path.display(),
                failure.error
            )
        })?;
    }
    Ok(())
}

fn check_root(root: &Path) -> Result<(), Error> {
    ordinary_path(root, true, false)?;
    if root.canonicalize()? != root {
        return Err(format!(
            "C bindings require a canonical SDK checkout: {}",
            root.display()
        )
        .into());
    }
    Ok(())
}

fn different<'a>(
    root: &Path,
    outputs: &'a BTreeMap<PathBuf, Vec<u8>>,
) -> Result<Vec<(&'a Path, &'a [u8])>, Error> {
    let mut changed = Vec::new();
    for (path, bytes) in outputs {
        if !path.starts_with(root) || path == root {
            return Err(format!(
                "C declaration must be inside the SDK checkout: {}",
                path.display()
            )
            .into());
        }
        if path
            .ancestors()
            .skip(1)
            .any(|parent| outputs.contains_key(parent))
        {
            return Err(format!(
                "C declaration cannot contain another output: {}",
                path.display()
            )
            .into());
        }
        if !ordinary_path(path, false, true)? || fs::read(path)? != *bytes {
            changed.push((path.as_path(), bytes.as_slice()));
        }
    }
    Ok(changed)
}

fn publisher_lock(root: &Path) -> Result<File, Error> {
    let directory = root.join(".native-build/c-headers");
    let path = directory.join("native.lock");
    ordinary_path(&directory, true, true)?;
    fs::create_dir_all(&directory)?;
    ordinary_file(&path, true)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&path)?;
    match file.try_lock() {
        Ok(()) => {}
        Err(TryLockError::WouldBlock) => {
            return Err(format!(
                "Another native build owns this SDK checkout: {}",
                path.display()
            )
            .into());
        }
        Err(TryLockError::Error(error)) => return Err(error.into()),
    }
    #[cfg(windows)]
    if file.metadata()?.len() == 0 {
        // The Python publisher and cleaner also lock the first byte of this file.
        (&file).write_all(b"\0")?;
    }
    Ok(file)
}

#[cfg(test)]
mod tests;
