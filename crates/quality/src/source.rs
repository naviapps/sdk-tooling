use std::env;
use std::error::Error;
use std::ffi::OsStr;
use std::fs::{File, Metadata};
use std::io::{self, Read};
use std::path::{Component, Path, PathBuf};
use std::process::Command;

use caseless::Caseless;
use serde::Deserialize;
use sha2::{Digest, Sha256};

const EXCLUDED: &str = include_str!("../../../sdk_tooling/source-excludes.txt");

const GIT_REPOSITORY_VARIABLES: &[&str] = &[
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
];

const MANIFEST_LIMIT: u64 = 16 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Manifest {
    version: u64,
    files: Vec<String>,
}

pub(crate) fn files(root: &Path, git_only: bool) -> Result<Vec<String>, Box<dyn Error>> {
    let root = root.canonicalize()?;
    if !git_only
        && let Some(selected) = snapshot_files(
            &root,
            env::var_os("VM_RUNNER_SOURCE_FILES").as_deref(),
            env::var_os("VM_RUNNER_SOURCE_FILES_SHA256").as_deref(),
        )?
    {
        return Ok(selected);
    }

    let output = git_command(&root)
        .args([
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ])
        .output()?;
    if !output.status.success() {
        return Err(format!(
            "git ls-files exited with {}: {}",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim_end()
        )
        .into());
    }
    let mut names: Vec<_> = std::str::from_utf8(&output.stdout)
        .map_err(|_| "Git source names must be UTF-8")?
        .split('\0')
        .filter(|name| !name.is_empty())
        .map(str::to_owned)
        .collect();
    names.sort_unstable();
    names.dedup();
    select_files(&root, names, false)
}

fn git_command(root: &Path) -> Command {
    let mut command = Command::new("git");
    command.current_dir(root).env("GIT_NO_REPLACE_OBJECTS", "1");
    for (key, _) in env::vars_os() {
        if GIT_REPOSITORY_VARIABLES
            .iter()
            .any(|variable| key.eq_ignore_ascii_case(variable))
        {
            command.env_remove(key);
        }
    }
    command
}

fn snapshot_files(
    root: &Path,
    name: Option<&OsStr>,
    digest: Option<&OsStr>,
) -> Result<Option<Vec<String>>, Box<dyn Error>> {
    if name.is_none() && digest.is_none() {
        return Ok(None);
    }
    let name = name
        .and_then(OsStr::to_str)
        .filter(|name| !name.is_empty())
        .ok_or("Source selection requires a manifest path and SHA-256")?;
    let digest = digest
        .and_then(OsStr::to_str)
        .filter(|digest| {
            digest.len() == 64
                && digest
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        })
        .ok_or("Source selection requires a manifest path and SHA-256")?;
    let path_error = "Source selection requires the ordinary workspace manifest";
    let path = Path::new(name);
    if !path.is_absolute()
        || name.starts_with("//")
        || (cfg!(windows) && name.contains('/'))
        || has_ascii_control(name)
        || path
            .components()
            .any(|part| matches!(part, Component::ParentDir | Component::CurDir))
        || path.components().collect::<PathBuf>().as_os_str() != path.as_os_str()
    {
        return Err(path_error.into());
    }
    let parent = path.parent().ok_or(path_error)?;
    if parent.canonicalize().map_err(|_| path_error)? != root {
        return Err(path_error.into());
    }
    let name = path.file_name().ok_or(path_error)?;
    let path = root.join(name);
    let metadata = path.symlink_metadata().map_err(|_| path_error)?;
    if is_link(&metadata) || !metadata.is_file() {
        return Err(path_error.into());
    }
    let manifest = File::open(path)?;
    if !manifest.metadata()?.is_file() {
        return Err("Source selection manifest must be an ordinary file".into());
    }
    let mut contents = Vec::new();
    manifest
        .take(MANIFEST_LIMIT + 1)
        .read_to_end(&mut contents)?;
    if contents.len() as u64 > MANIFEST_LIMIT || sha256_hex(&contents) != digest {
        return Err("Source selection manifest exceeds its bound or differs from SHA-256".into());
    }

    let contents = std::str::from_utf8(&contents)?;
    if !contents.trim_start().starts_with('{') {
        return Err("Invalid source selection manifest".into());
    }
    let manifest: Manifest = serde_json::from_str(contents)
        .map_err(|error| format!("Invalid source selection manifest: {error}"))?;
    if manifest.version != 1 || manifest.files.is_empty() || manifest.files.len() > 100_000 {
        return Err("Invalid source selection manifest".into());
    }
    if manifest.files.windows(2).any(|pair| pair[0] >= pair[1]) {
        return Err("Source selection names must be sorted and unique".into());
    }
    let name = name.to_str().ok_or(path_error)?;
    for file in &manifest.files {
        if !portable_name(file)
            || file
                .chars()
                .default_case_fold()
                .eq(name.chars().default_case_fold())
        {
            return Err(format!("Unsafe source selection name: {file}").into());
        }
    }
    select_files(root, manifest.files, true).map(Some)
}

fn sha256_hex(contents: &[u8]) -> String {
    Sha256::digest(contents)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn portable_name(name: &str) -> bool {
    !has_ascii_control(name)
        && !name.contains('\\')
        && !name.split('/').any(|part| matches!(part, "" | "." | ".."))
        && !name
            .split_once(':')
            .is_some_and(|(drive, _)| drive.chars().count() == 1)
        && !(cfg!(windows) && name.contains(':'))
}

fn has_ascii_control(name: &str) -> bool {
    name.bytes().any(|byte| byte.is_ascii_control())
}

fn select_files(
    root: &Path,
    names: Vec<String>,
    explicit: bool,
) -> Result<Vec<String>, Box<dyn Error>> {
    let mut result = Vec::new();
    for name in names {
        let relative = Path::new(&name);
        let parent = relative
            .parent()
            .filter(|_| {
                relative
                    .components()
                    .all(|part| matches!(part, Component::Normal(_)))
            })
            .ok_or_else(|| format!("Static check input escapes the repository: {name}"))?;
        if parent
            .iter()
            .any(|part| EXCLUDED.lines().any(|excluded| part == excluded))
        {
            continue;
        }
        if ordinary_file(root, relative)? {
            result.push(name);
        } else if explicit {
            return Err(
                format!("Selected source is missing or not an ordinary file: {name}").into(),
            );
        }
    }
    Ok(result)
}

fn ordinary_file(root: &Path, relative: &Path) -> Result<bool, Box<dyn Error>> {
    let paths: Vec<_> = relative
        .ancestors()
        .filter(|path| !path.as_os_str().is_empty())
        .collect();
    for path in paths.into_iter().rev() {
        let metadata = match root.join(path).symlink_metadata() {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
            Err(error) => return Err(error.into()),
        };
        if is_link(&metadata) {
            return Err(format!(
                "Static checks require ordinary first-party files: {}",
                relative.display()
            )
            .into());
        }
        if path == relative {
            return Ok(metadata.is_file());
        }
        if !metadata.is_dir() {
            return Ok(false);
        }
    }
    Ok(false)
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

#[cfg(test)]
mod tests;
