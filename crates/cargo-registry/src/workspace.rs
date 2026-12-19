#[cfg(feature = "consumer-checks")]
use crate::ordinary_component;
use crate::{Result, is_link};
use std::{
    io,
    path::{Component, Path, PathBuf},
};

#[cfg(feature = "consumer-checks")]
pub(super) fn portable(path: &Path) -> Result<String> {
    let components: Vec<_> = path
        .components()
        .map(|component| match component {
            Component::Normal(name) => name.to_str().filter(|name| ordinary_component(name)),
            _ => None,
        })
        .collect::<Option<_>>()
        .filter(|parts: &Vec<_>| !parts.is_empty())
        .ok_or("Build input escapes its selected source root")?;
    Ok(components.join("/"))
}

pub(super) fn strip_source_root<'a>(root: &Path, path: &'a Path) -> Option<&'a Path> {
    if let Ok(relative) = path.strip_prefix(root) {
        return Some(relative);
    }
    #[cfg(windows)]
    {
        // As in Windows pathlib, drive and directory casing does not change the
        // workspace boundary. Files are always read below the original root.
        let mut relative = path.components();
        if root.components().all(|base| {
            relative.next().is_some_and(|component| {
                base.as_os_str().to_string_lossy().to_lowercase()
                    == component.as_os_str().to_string_lossy().to_lowercase()
            })
        }) {
            return Some(relative.as_path());
        }
    }
    None
}

#[cfg(feature = "consumer-checks")]
pub(crate) fn read_input(root: &Path, path: &Path) -> Result<Option<Vec<u8>>> {
    input_file(root, path, false)?
        .map(std::fs::read)
        .transpose()
        .map_err(Into::into)
}

pub(crate) fn input_file(
    root: &Path,
    path: &Path,
    require_parent_directories: bool,
) -> Result<Option<PathBuf>> {
    let mut current = root.to_owned();
    let mut components = path.components().peekable();
    while let Some(Component::Normal(name)) = components.next() {
        current.push(name);
        let metadata = match current.symlink_metadata() {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error)
                if error.kind() == io::ErrorKind::NotADirectory && !require_parent_directories =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error.into()),
        };
        if is_link(&metadata) {
            return Err("Selected build source contains a link".into());
        }
        if require_parent_directories && components.peek().is_some() && !metadata.is_dir() {
            return Err("Selected Git source must have ordinary parent directories".into());
        }
        if components.peek().is_none() && metadata.is_file() {
            return Ok(Some(current));
        }
    }
    Err("Build input must be a regular file".into())
}
