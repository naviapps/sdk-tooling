use crate::{
    ORIGINALS, PROVENANCE, Result, ordinary_directory, ordinary_file_options, read_file, retained,
    retention_source::source_manifest, stable_pin,
};
use serde_json::Value;
use std::{
    fs::{self, File, Metadata},
    io::{self, Write},
    path::Path,
};

/// Retain exact originals from a verified release, publishing the provenance last.
pub fn retain_notices(root: &Path, notice_directory: &Path, source: Option<&Path>) -> Result<()> {
    let root = root.canonicalize()?;
    if !notice_directory
        .to_str()
        .is_some_and(|name| !name.is_empty() && !name.contains(['\\', ':']))
    {
        return Err("Select a checkout-relative Rust notice directory".into());
    }
    let relative = notice_directory.join("Rust");
    let version = stable_pin(&root)?;
    let retained = existing(&root, &relative, &version)?;
    let Some(source) = source else {
        return if retained.is_some() {
            Ok(())
        } else {
            Err("Supply a verified public Rust notice source for initial retention".into())
        };
    };
    let (manifest, files) = source_manifest(source, &version)?;
    if let Some(retained) = retained {
        return require_same_records(&retained, &manifest);
    }

    let _lock = retention_lock(&root)?;
    if let Some(retained) = existing(&root, &relative, &version)? {
        return require_same_records(&retained, &manifest);
    }
    let destination = root.join(&relative);
    let parent = destination
        .parent()
        .ok_or("Missing Rust notice parent directory")?;
    fs::create_dir_all(parent)?;
    ordinary_directory(&root, notice_directory)?.ok_or("Missing Rust notice parent directory")?;
    let stage = tempfile::Builder::new()
        .prefix(".rust-notices-")
        .tempdir_in(parent)?;
    let mut payload = Vec::new();
    for name in ORIGINALS {
        payload.push((name, files[name].as_slice()));
    }
    let mut provenance = serde_json::to_vec_pretty(&manifest)?;
    provenance.push(b'\n');
    payload.push((PROVENANCE, &provenance));
    for &(name, bytes) in &payload {
        let mut file = File::create_new(stage.path().join(name))?;
        file.write_all(bytes)?;
        file.sync_all()?;
    }
    let created = match fs::create_dir(&destination) {
        Ok(()) => true,
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => false,
        Err(error) => return Err(error.into()),
    };
    let result = (|| {
        ordinary_directory(&root, &relative)?.ok_or("Missing Rust notice directory")?;
        verify_existing_tree(&destination)?;
        for (name, bytes) in &files {
            require_equal_if_present(&destination.join(name), bytes)?;
        }
        publish(stage.path(), &destination, &payload, |source, target| {
            fs::hard_link(source, target)
        })
    })();
    if result.is_err() && created {
        // Preserve any complete set or manual file left in the directory.
        let _ = fs::remove_dir(&destination);
    }
    result?;
    let committed =
        existing(&root, &relative, &version)?.ok_or("Missing retained Rust provenance")?;
    require_same_records(&committed, &manifest)
}

fn existing(root: &Path, relative: &Path, version: &str) -> Result<Option<Value>> {
    let Some(directory) = ordinary_directory(root, relative)? else {
        return Ok(None);
    };
    // Never substitute the bundled notice set in an explicit retention operation.
    match directory.join(PROVENANCE).symlink_metadata() {
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    }
    let captured = retained(version.to_owned(), |name, maximum| {
        read_file(&directory.join(name), maximum)
    })?;
    Ok(Some(serde_json::from_slice(&captured.files[PROVENANCE])?))
}

fn require_same_records(retained: &Value, selected: &Value) -> Result<()> {
    if retained["files"] != selected["files"] {
        return Err("Explicit Rust source differs from already retained notice hashes; no upgrade performed".into());
    }
    Ok(())
}

fn retention_lock(root: &Path) -> Result<File> {
    let relative = Path::new(".native-build/rust-notices");
    ordinary_directory(root, relative)?;
    let directory = root.join(relative);
    fs::create_dir_all(&directory)?;
    ordinary_directory(root, relative)?.ok_or("Missing Rust notice lock directory")?;
    let file = ordinary_file_options()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(directory.join("native.lock"))?;
    if !ordinary(&file.metadata()?) {
        return Err("Rust notice lock must be an ordinary file".into());
    }
    file.try_lock()
        .map_err(|error| format!("Could not lock Rust notice retention: {error}"))?;
    Ok(file)
}

fn ordinary(metadata: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
        if metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return false;
        }
    }
    metadata.is_dir() || metadata.is_file()
}

fn verify_existing_tree(path: &Path) -> Result<()> {
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        let metadata = entry.path().symlink_metadata()?;
        if !ordinary(&metadata) {
            return Err(
                "Rust notice directory must contain only ordinary files and directories".into(),
            );
        }
        if metadata.is_dir() {
            verify_existing_tree(&entry.path())?;
        }
    }
    Ok(())
}

fn require_equal_if_present(path: &Path, bytes: &[u8]) -> Result<bool> {
    match path.symlink_metadata() {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.into()),
        Ok(metadata) if ordinary(&metadata) && metadata.is_file() => {
            if metadata.len() != bytes.len() as u64 || read_file(path, metadata.len())? != bytes {
                return Err(
                    "Existing Rust notice differs from selected pinned source; preserving originals"
                        .into(),
                );
            }
            Ok(true)
        }
        Ok(_) => Err("Source or notice must be a regular file".into()),
    }
}

fn publish(
    stage: &Path,
    destination: &Path,
    payload: &[(&str, &[u8])],
    link: impl Fn(&Path, &Path) -> io::Result<()>,
) -> Result<()> {
    let mut attempted = Vec::new();
    let result = (|| {
        for &(name, bytes) in payload {
            let path = destination.join(name);
            if name == PROVENANCE {
                for &(original, expected) in &payload[..payload.len() - 1] {
                    if !require_equal_if_present(&destination.join(original), expected)? {
                        return Err("Rust notices changed during retention".into());
                    }
                }
            } else if require_equal_if_present(&path, bytes)? {
                continue;
            }
            attempted.push(name);
            link(&stage.join(name), &path)?;
        }
        Ok(())
    })();
    if result.is_err() {
        for name in attempted.into_iter().rev() {
            let path = destination.join(name);
            let identity = file_identity(&path).ok();
            if identity.is_none() || identity != file_identity(&stage.join(name)).ok() {
                continue;
            }
            if name == PROVENANCE {
                // A failure after linking provenance leaves a committed set.
                break;
            }
            fs::remove_file(path)?;
        }
    }
    result
}

#[cfg(unix)]
fn file_identity(path: &Path) -> io::Result<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    let metadata = path.symlink_metadata()?;
    Ok((metadata.dev(), metadata.ino()))
}

#[cfg(windows)]
fn file_identity(path: &Path) -> io::Result<(u64, u64)> {
    use std::{mem::MaybeUninit, os::windows::io::AsRawHandle};
    use windows_sys::Win32::Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, GetFileInformationByHandle,
    };
    let file = ordinary_file_options().read(true).open(path)?;
    let mut information = MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::uninit();
    // The handle remains open and the OS fills the result on success.
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), information.as_mut_ptr()) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let information = unsafe { information.assume_init() };
    Ok((
        u64::from(information.dwVolumeSerialNumber),
        (u64::from(information.nFileIndexHigh) << 32) | u64::from(information.nFileIndexLow),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn publication_rolls_back_new_files_until_provenance_is_linked() {
        for (failure, after_link, committed) in [
            ("LICENSE-MIT", true, false),
            (PROVENANCE, false, false),
            (PROVENANCE, true, true),
        ] {
            let root = tempfile::tempdir().unwrap();
            let stage = root.path().join("stage");
            let destination = root.path().join("notices");
            fs::create_dir(&stage).unwrap();
            fs::create_dir(&destination).unwrap();
            let payload = [
                ("COPYRIGHT", b"original copyright".as_slice()),
                ("LICENSE-MIT", b"original license"),
                (PROVENANCE, b"record"),
            ];
            for &(name, bytes) in &payload {
                fs::write(stage.join(name), bytes).unwrap();
            }
            fs::write(destination.join("COPYRIGHT"), payload[0].1).unwrap();
            fs::write(destination.join("manual.txt"), b"owner's text").unwrap();
            let result = publish(&stage, &destination, &payload, |source, target| {
                let inject = target.file_name() == Some(failure.as_ref());
                if !inject || after_link {
                    fs::hard_link(source, target)?;
                }
                if inject {
                    return Err(io::Error::other("injected publication failure"));
                }
                Ok(())
            });
            assert!(result.is_err());
            assert_eq!(
                fs::read(destination.join("COPYRIGHT")).unwrap(),
                payload[0].1
            );
            assert_eq!(
                fs::read(destination.join("manual.txt")).unwrap(),
                b"owner's text"
            );
            assert_eq!(destination.join("LICENSE-MIT").exists(), committed);
            assert_eq!(destination.join(PROVENANCE).exists(), committed);
        }
    }
}
