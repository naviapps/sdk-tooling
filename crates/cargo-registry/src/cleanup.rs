//! Remove only declared ignored build trees while preserving native build locks and rollbacks.
use crate::{Result, is_link};
use caseless::canonical_caseless_match_str;
use std::{
    collections::BTreeSet,
    ffi::OsStr,
    fs::{self, File, Metadata, OpenOptions, TryLockError},
    io::{self, Write as _},
    path::{Path, PathBuf},
    process::{Output, Stdio},
};

fn git(root: &Path, args: &[&str], input: Option<&[u8]>) -> Result<Output> {
    let mut command = crate::git_checkout::isolated_command(Path::new("git"), root);
    command.args(args);
    let mut child = command
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    if let Some(input) = input {
        child.stdin.take().expect("piped stdin").write_all(input)?;
    }
    Ok(child.wait_with_output()?)
}

fn checked(output: Output) -> Result<Vec<u8>> {
    if output.status.success() {
        return Ok(output.stdout);
    }
    Err(format!(
        "Git inspection failed: {}",
        String::from_utf8_lossy(&output.stderr).trim()
    )
    .into())
}

fn rollback(name: &str) -> bool {
    name.starts_with('.') && name.contains(".rollback-")
}

fn relative(name: &OsStr) -> Result<PathBuf> {
    let name = name.to_str().ok_or("Expected a UTF-8 build directory")?;
    let components: Vec<_> = name
        .split('/')
        .filter(|part| !part.is_empty() && *part != ".")
        .collect();
    if name.starts_with('/')
        || name.contains(['\\', ':'])
        || components.is_empty()
        || components.iter().any(|part| {
            *part == ".."
                || canonical_caseless_match_str(part, ".git")
                || part.ends_with(['.', ' '])
                || rollback(part)
        })
    {
        return Err(format!("Expected a checkout-relative build directory: {name}").into());
    }
    Ok(components.into_iter().collect())
}

fn portable(path: &Path) -> Result<String> {
    path.iter()
        .map(|name| name.to_str().ok_or("Expected a UTF-8 build directory"))
        .collect::<std::result::Result<Vec<_>, _>>()
        .map(|parts| parts.join("/"))
        .map_err(Into::into)
}

fn overlaps(left: &str, right: &str) -> bool {
    // Comparing each path component also detects tracked ancestors and descendants.
    left.split('/')
        .zip(right.split('/'))
        .all(|(a, b)| canonical_caseless_match_str(a, b))
}

fn ignored(root: &Path, path: &Path, tracked: &[String]) -> Result<()> {
    let name = portable(path)?;
    if tracked.iter().any(|file| overlaps(file, &name)) {
        return Err(format!("Build directory overlaps tracked files: {name}").into());
    }
    let input = format!("{name}/\0");
    let output = git(
        root,
        &["check-ignore", "--no-index", "--verbose", "-z", "--stdin"],
        Some(input.as_bytes()),
    )?;
    let valid = if output.status.code() == Some(1) {
        false
    } else {
        let stdout = String::from_utf8(checked(output)?)?;
        let fields: Vec<_> = stdout.split('\0').collect();
        match fields.as_slice() {
            [source, _, pattern, _, ""] => {
                source.rsplit('/').next() == Some(".gitignore")
                    && tracked
                        .iter()
                        .any(|file| canonical_caseless_match_str(file, source))
                    && !pattern.starts_with('!')
            }
            _ => false,
        }
    };
    if !valid {
        return Err(
            format!("Build directory must be ignored by a tracked .gitignore: {name}").into(),
        );
    }
    Ok(())
}

fn metadata(path: &Path) -> Result<Option<Metadata>> {
    match path.symlink_metadata() {
        Ok(metadata) => Ok(Some(metadata)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn mount(path: &Path, metadata: &Metadata) -> Result<bool> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let parent = path
            .parent()
            .ok_or("Expected a build directory parent")?
            .metadata()?;
        Ok(metadata.dev() != parent.dev() || metadata.ino() == parent.ino())
    }
    #[cfg(windows)]
    {
        // Directory mount points are reparse points, checked by is_link.
        let _ = (path, metadata);
        Ok(false)
    }
}

fn ordinary_directory(path: &Path) -> Result<Option<Metadata>> {
    let Some(metadata) = metadata(path)? else {
        return Ok(None);
    };
    if is_link(&metadata) || (metadata.is_dir() && mount(path, &metadata)?) {
        return Err(format!(
            "Build directory must be inside the checkout: {}",
            path.display()
        )
        .into());
    }
    if !metadata.is_dir() {
        return Err(format!("Build directory has an unexpected file: {}", path.display()).into());
    }
    Ok(Some(metadata))
}

fn ordinary_lock(path: &Path) -> Result<Option<Metadata>> {
    let Some(metadata) = metadata(path)? else {
        return Ok(None);
    };
    if !metadata.is_file() || is_link(&metadata) {
        return Err(format!("Expected an ordinary native build lock: {}", path.display()).into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if metadata.nlink() != 1 {
            return Err(
                format!("Expected an ordinary native build lock: {}", path.display()).into(),
            );
        }
    }
    #[cfg(windows)]
    if !single_link(&File::open(path)?)? {
        return Err(format!("Expected an ordinary native build lock: {}", path.display()).into());
    }
    Ok(Some(metadata))
}

#[cfg(windows)]
fn single_link(file: &File) -> io::Result<bool> {
    use std::{mem::MaybeUninit, os::windows::io::AsRawHandle};
    use windows_sys::Win32::Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, GetFileInformationByHandle,
    };
    let mut information = MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::uninit();
    // SAFETY: the file handle and output structure are valid for the call.
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), information.as_mut_ptr()) } == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the successful call initialized the structure.
    Ok(unsafe { information.assume_init() }.nNumberOfLinks == 1)
}

#[derive(Default)]
struct Protected {
    locks: BTreeSet<PathBuf>,
    retained: BTreeSet<PathBuf>,
}

impl Protected {
    fn inspect_lock(&mut self, directory: &Path) -> Result<()> {
        if ordinary_lock(&directory.join("native.lock"))?.is_some() {
            self.locks.insert(directory.to_owned());
        }
        Ok(())
    }

    fn walk(&mut self, directory: &Path) -> Result<()> {
        self.inspect_lock(directory)?;
        for entry in fs::read_dir(directory)? {
            let entry = entry?;
            let path = entry.path();
            let name = entry.file_name();
            let metadata = entry.path().symlink_metadata()?;
            if rollback(&name.to_string_lossy()) {
                self.retained.insert(path);
            } else if metadata.is_dir() && !is_link(&metadata) {
                ordinary_directory(&path)?;
                self.walk(&path)?;
            }
        }
        Ok(())
    }
}

fn directories(root: &Path, path: &Path) -> Result<Vec<PathBuf>> {
    let mut directories = Vec::new();
    let mut current = root.to_owned();
    for component in path.strip_prefix(root)?.components() {
        current.push(component);
        ordinary_directory(&current)?;
        directories.push(current.clone());
    }
    Ok(directories)
}

fn protected(root: &Path, paths: &[PathBuf]) -> Result<Protected> {
    let mut protected = Protected::default();
    for path in paths {
        for directory in directories(root, path)? {
            protected.inspect_lock(&directory)?;
        }
        if ordinary_directory(path)?.is_none() {
            continue;
        }
        if canonical_caseless_match_str(&portable(path.strip_prefix(root)?)?, ".native-build") {
            protected.locks.insert(path.clone());
        }
        protected.walk(path)?;
    }
    protected
        .retained
        .extend(protected.locks.iter().map(|path| path.join("native.lock")));
    Ok(protected)
}

fn lock(directory: &Path) -> Result<File> {
    ordinary_directory(directory)?;
    let path = directory.join("native.lock");
    ordinary_lock(&path)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&path)?;
    ordinary_lock(&path)?.ok_or("Native build lock disappeared")?;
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
    if !single_link(&file)? {
        return Err("Expected an ordinary native build lock".into());
    } else if file.metadata()?.len() == 0 {
        (&file).write_all(b"\0")?;
    }
    Ok(file)
}

fn remove(path: &Path, retained: &BTreeSet<PathBuf>, ancestors: &BTreeSet<PathBuf>) -> Result<()> {
    if retained.contains(path)
        || path.file_name().is_some_and(|name| {
            canonical_caseless_match_str(&name.to_string_lossy(), "native.lock")
        })
    {
        return Ok(());
    }
    let Some(metadata) = metadata(path)? else {
        return Ok(());
    };
    if ancestors.contains(path) {
        ordinary_directory(path)?.ok_or("Protected build directory disappeared")?;
        for child in fs::read_dir(path)? {
            remove(&child?.path(), retained, ancestors)?;
        }
    } else if is_link(&metadata) {
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if metadata.file_attributes() & 0x10 != 0 {
                fs::remove_dir(path)?;
                return Ok(());
            }
        }
        fs::remove_file(path)?;
    } else if metadata.is_dir() {
        ordinary_directory(path)?;
        fs::remove_dir_all(path)?;
    } else {
        fs::remove_file(path)?;
    }
    Ok(())
}

/// Remove only explicitly declared, tracked-ignore-covered local build directories.
pub fn clean_builds(root: &Path, names: &[impl AsRef<OsStr>]) -> Result<()> {
    let root = root.canonicalize()?;
    let top = String::from_utf8(checked(git(
        &root,
        &["rev-parse", "--show-toplevel"],
        None,
    )?)?)?;
    if Path::new(top.trim_end_matches(['\r', '\n'])).canonicalize()? != root {
        return Err("Run clean from the SDK checkout root".into());
    }
    let mut tracked = Vec::new();
    for args in [
        &["ls-files", "-z"][..],
        &["ls-tree", "-rz", "--name-only", "HEAD"][..],
    ] {
        let output = String::from_utf8(checked(git(&root, args, None)?)?)?;
        tracked.extend(
            output
                .split('\0')
                .filter(|name| !name.is_empty())
                .map(str::to_owned),
        );
    }
    let relative: BTreeSet<_> = names
        .iter()
        .map(|name| relative(name.as_ref()))
        .collect::<Result<_>>()?;
    for path in &relative {
        directories(&root, &root.join(path))?;
        ignored(&root, path, &tracked)?;
    }
    let paths: Vec<_> = relative
        .iter()
        .filter(|path| {
            !path
                .ancestors()
                .skip(1)
                .any(|parent| relative.contains(parent))
        })
        .map(|path| root.join(path))
        .collect();
    let first = protected(&root, &paths)?;
    let _locks: Vec<_> = first
        .locks
        .iter()
        .map(|directory| lock(directory))
        .collect::<Result<_>>()?;
    let current = protected(&root, &paths)?;
    if current.locks != first.locks {
        return Err("Native build locks changed during cleanup. Run clean again.".into());
    }
    let ancestors = current
        .retained
        .iter()
        .flat_map(|path| path.ancestors().skip(1).map(Path::to_owned))
        .collect();
    for path in &paths {
        remove(path, &current.retained, &ancestors)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests;
