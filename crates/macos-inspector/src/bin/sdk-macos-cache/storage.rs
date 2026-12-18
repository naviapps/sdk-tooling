use std::collections::BTreeSet;
use std::fs::{self, DirBuilder, File, FileTimes, Metadata};
use std::io::{self, Read};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, symlink};
use std::path::{Path, PathBuf};

use caseless::Caseless;
use rustix::fs::{self as unix, FlockOperation, Mode, OFlags};
use unicode_normalization::UnicodeNormalization;

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn make_private(path: &Path) -> io::Result<()> {
    DirBuilder::new().mode(0o700).create(path)
}

fn private_directory(path: &Path, create: bool) -> io::Result<()> {
    if create {
        match make_private(path) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error),
        }
    }
    let metadata = path.symlink_metadata()?;
    if !metadata.is_dir()
        || metadata.uid() != rustix::process::getuid().as_raw()
        || metadata.mode() & 0o022 != 0
    {
        return Err(invalid(
            "Expected an owned directory without shared write access",
        ));
    }
    Ok(())
}

fn existing(path: &Path) -> io::Result<bool> {
    match path.symlink_metadata() {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

fn read_regular(path: &Path) -> io::Result<File> {
    let file = File::from(unix::open(
        path,
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )?);
    if !file.metadata()?.is_file() {
        return Err(invalid("Expected an ordinary cache file"));
    }
    Ok(file)
}

fn times(metadata: &Metadata) -> io::Result<FileTimes> {
    Ok(FileTimes::new()
        .set_accessed(metadata.accessed()?)
        .set_modified(metadata.modified()?))
}

fn copy_file(source: &Path, destination: &Path) -> io::Result<()> {
    let mut input = read_regular(source)?;
    let metadata = input.metadata()?;
    let mut output = File::create_new(destination)?;
    io::copy(&mut input, &mut output)?;
    output.set_permissions(metadata.permissions())?;
    output.set_times(times(&metadata)?)
}

fn copy_tree(
    source: &Path,
    destination: &Path,
    bundle: &Path,
    seen: &mut BTreeSet<String>,
) -> io::Result<()> {
    let name = source
        .strip_prefix(bundle.parent().unwrap())
        .unwrap()
        .to_str()
        .ok_or_else(|| invalid("Framework name is not UTF-8"))?;
    if !seen.insert(name.nfc().default_case_fold().collect())
        || !valid_name(name.rsplit('/').next().unwrap())
    {
        return Err(invalid("Invalid or aliased framework input"));
    }
    let metadata = source.symlink_metadata()?;
    let kind = metadata.file_type();
    if metadata.mode() & 0o7000 != 0 {
        return Err(invalid("Unexpected framework permissions"));
    }
    if kind.is_symlink() {
        let target = source.read_link()?;
        if target.is_absolute() || !source.canonicalize()?.starts_with(bundle) {
            return Err(invalid("Framework link escapes its bundle"));
        }
        symlink(target, destination)?;
        fs::set_times_nofollow(destination, times(&metadata)?)?;
    } else if kind.is_dir() {
        make_private(destination)?;
        for entry in source.read_dir()? {
            let entry = entry?;
            copy_tree(
                &entry.path(),
                &destination.join(entry.file_name()),
                bundle,
                seen,
            )?;
        }
        fs::set_permissions(destination, metadata.permissions())?;
        fs::set_times(destination, times(&metadata)?)?;
    } else if kind.is_file() {
        copy_file(source, destination)?;
    } else {
        return Err(invalid("Unexpected framework input"));
    }
    Ok(())
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && !name.contains(['/', '\\', ':'])
        && !name.ends_with(['.', ' '])
        && !name.chars().any(|character| character < ' ')
}

fn validate_products(products: &[(String, String)]) -> io::Result<()> {
    let mut names = BTreeSet::new();
    if products.is_empty()
        || !products
            .iter()
            .flat_map(|(bundle, receipt)| [bundle, receipt])
            .all(|name| {
                valid_name(name) && names.insert(name.nfc().default_case_fold().collect::<String>())
            })
    {
        return Err(invalid("Invalid framework or receipt name"));
    }
    Ok(())
}

fn copy_artifacts(
    source: &Path,
    destination: &Path,
    products: &[(String, String)],
) -> io::Result<()> {
    validate_products(products)?;
    private_directory(source, false)?;
    make_private(destination)?;
    for (bundle, receipt) in products {
        let bundle = source.join(bundle);
        private_directory(&bundle, false)?;
        copy_tree(
            &bundle,
            &destination.join(bundle.file_name().unwrap()),
            &bundle,
            &mut BTreeSet::new(),
        )?;
        copy_file(&source.join(receipt), &destination.join(receipt))?;
    }
    Ok(())
}

fn rename_new(source: &Path, destination: &Path) -> io::Result<()> {
    Ok(unix::renameat_with(
        unix::CWD,
        source,
        unix::CWD,
        destination,
        unix::RenameFlags::NOREPLACE,
    )?)
}

#[derive(serde::Serialize)]
pub struct Installed {
    device: u64,
    inode: u64,
}

impl From<&Metadata> for Installed {
    fn from(metadata: &Metadata) -> Self {
        Self {
            device: metadata.dev(),
            inode: metadata.ino(),
        }
    }
}

pub struct Slot {
    path: PathBuf,
    lock_directory: PathBuf,
}

impl Slot {
    pub fn new(directory: &Path, checkout: &Path, package: &str) -> io::Result<Self> {
        let mut bytes = package.bytes();
        if !directory.is_absolute()
            || !bytes
                .next()
                .is_some_and(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit())
            || !bytes.all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
        {
            return Err(invalid(
                "Expected an absolute cache path and simple SDK name",
            ));
        }
        let directory = directory
            .parent()
            .ok_or_else(|| invalid("Expected a cache parent directory"))?
            .canonicalize()?
            .join(
                directory
                    .file_name()
                    .ok_or_else(|| invalid("Expected a cache directory"))?,
            );
        if directory.starts_with(checkout) {
            return Err(invalid("Cache overlaps the SDK checkout"));
        }
        private_directory(&directory, true)?;
        Ok(Self {
            path: directory.join(package),
            lock_directory: directory.join(format!(".{package}-lock")),
        })
    }

    fn lock(&self) -> io::Result<File> {
        private_directory(&self.lock_directory, true)?;
        let lock = File::from(unix::open(
            self.lock_directory.join("native.lock"),
            OFlags::RDWR | OFlags::CREATE | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
            Mode::RUSR | Mode::WUSR,
        )?);
        if !lock.metadata()?.is_file() {
            return Err(invalid("Expected an ordinary cache lock"));
        }
        unix::flock(&lock, FlockOperation::NonBlockingLockExclusive)?;
        Ok(lock)
    }

    pub fn restore(
        &self,
        key: &str,
        destination: &Path,
        products: &[(String, String)],
    ) -> Option<Installed> {
        self.try_restore(key, destination, products).ok()
    }

    fn try_restore(
        &self,
        key: &str,
        destination: &Path,
        products: &[(String, String)],
    ) -> io::Result<Installed> {
        let _lock = self.lock()?;
        private_directory(&self.path, false)?;
        let mut marker = Vec::new();
        read_regular(&self.path.join("key"))?
            .take((key.len() + 1) as u64)
            .read_to_end(&mut marker)?;
        if marker != key.as_bytes() || existing(destination)? {
            return Err(invalid("Cache key differs or destination has artifacts"));
        }
        let scratch = tempfile::Builder::new()
            .prefix(".restore-frameworks-")
            .tempdir_in(destination.parent().unwrap())?;
        let staged = scratch.path().join("Artifacts");
        copy_artifacts(&self.path.join("Artifacts"), &staged, products)?;
        let installed = Installed::from(&staged.symlink_metadata()?);
        rename_new(&staged, destination)?;
        Ok(installed)
    }

    pub fn publish(
        &self,
        key: &str,
        source: &Path,
        products: &[(String, String)],
    ) -> io::Result<()> {
        let _lock = self.lock()?;
        if existing(&self.path)? {
            private_directory(&self.path, false)?;
        }
        // One pending directory per SDK bounds the leftovers from interruption.
        let staging = self.path.with_file_name(format!(
            ".{}-pending",
            self.path.file_name().unwrap().to_str().unwrap(),
        ));
        if existing(&staging)? {
            private_directory(&staging, false)?;
            fs::remove_dir_all(&staging)?;
        }
        make_private(&staging)?;
        let result = (|| {
            let staged = staging.join("snapshot");
            make_private(&staged)?;
            copy_artifacts(source, &staged.join("Artifacts"), products)?;
            fs::write(staged.join("key"), key)?;
            if existing(&self.path)? {
                // Exchange two complete snapshots atomically, including on interruption.
                unix::renameat_with(
                    unix::CWD,
                    &staged,
                    unix::CWD,
                    &self.path,
                    unix::RenameFlags::EXCHANGE,
                )?;
            } else {
                rename_new(&staged, &self.path)?;
            }
            Ok(())
        })();
        let cleanup = fs::remove_dir_all(staging);
        result.and(cleanup)
    }
}
