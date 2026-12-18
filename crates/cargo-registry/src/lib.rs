//! Verify locked Cargo registry archives and capture their original license notices.

use flate2::bufread::GzDecoder;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
    fs::{File, Metadata},
    io::{self, Read},
    path::{Component, Path, PathBuf},
    str,
};
use tar::Archive;

mod retained;
mod snapshot;

pub use retained::{
    CapturedNotices, RetainedNoticeDocument, capture_notices, verify_retained,
    verify_with_retained_notices,
};
#[doc(hidden)]
pub use snapshot::capture_snapshot;

pub type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

#[doc(hidden)]
pub fn read_workspace_lock(root: &Path) -> Result<Vec<u8>> {
    let path = root.join("Cargo.lock");
    if !regular_file_matches(&path, &path)? {
        return Err("Cargo.lock must be a regular file without links".into());
    }
    Ok(std::fs::read(path)?)
}

/// The exact identity and manifest path of a selected Cargo metadata package.
pub struct PackageRequest<'a> {
    pub name: &'a str,
    pub version: &'a str,
    pub source: &'a str,
    pub manifest_path: &'a Path,
}

#[derive(Debug, PartialEq, Eq)]
pub struct Notice {
    /// The portable, slash-separated path within the crate archive.
    pub path: String,
    pub contents: Vec<u8>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct VerifiedPackage {
    pub name: String,
    pub version: String,
    pub notices: Vec<Notice>,
}

/// Where to look for notice filenames in an archive. A declared license file
/// and the bundled SQLite disclaimer are included in both modes.
#[derive(Clone, Copy)]
pub enum NoticeScope {
    TopLevel,
    IncludeNested,
}

struct VerifiedArchive {
    package: VerifiedPackage,
    checksum: String,
    crate_path: PathBuf,
    inputs: Option<Hashes>,
}

#[derive(Deserialize)]
struct Lock {
    #[serde(default)]
    package: Vec<LockedPackage>,
}

#[derive(Deserialize)]
struct LockedPackage {
    name: String,
    version: String,
    source: Option<String>,
    checksum: Option<String>,
}

type LockIdentity<'a> = (&'a str, &'a str, Option<&'a str>);

struct LockIndex<'a>(BTreeMap<LockIdentity<'a>, Option<&'a LockedPackage>>);

#[derive(Deserialize)]
struct Manifest {
    package: Package,
}

#[derive(Deserialize)]
struct Package {
    name: String,
    version: String,
    #[serde(rename = "license-file")]
    license_file: Option<String>,
}

/// Admit the selected Cargo cache entries against the given Cargo.lock bytes.
///
/// Requests retain their order. Each package's notices are ordered by path and
/// captured from the same checksummed archive bytes used to verify its source
/// tree. The caller can enforce its own policy for packages with no notices.
pub fn verify(lock_bytes: &[u8], requests: &[PackageRequest<'_>]) -> Result<Vec<VerifiedPackage>> {
    verify_with_notice_scope(lock_bytes, requests, NoticeScope::TopLevel)
}

/// Verify the same archive and source inputs as [`verify`] with explicit notice selection.
pub fn verify_with_notice_scope(
    lock_bytes: &[u8],
    requests: &[PackageRequest<'_>],
    scope: NoticeScope,
) -> Result<Vec<VerifiedPackage>> {
    Ok(verify_packages(lock_bytes, requests, scope, None)?
        .into_iter()
        .map(|archive| archive.package)
        .collect())
}

fn verify_packages(
    lock_bytes: &[u8],
    requests: &[PackageRequest<'_>],
    scope: NoticeScope,
    mut retained: Option<&mut retained::Index>,
) -> Result<Vec<VerifiedArchive>> {
    let lock = Lock::parse(lock_bytes)?;
    let index = lock.index();
    requests
        .iter()
        .map(|request| verify_package(&index, request, false, Some(scope), retained.as_deref_mut()))
        .collect()
}

impl Lock {
    fn parse(bytes: &[u8]) -> Result<Self> {
        toml::from_slice(bytes).map_err(|_| "Cannot parse Cargo.lock".into())
    }

    fn index(&self) -> LockIndex<'_> {
        let mut index = BTreeMap::new();
        for package in &self.package {
            let identity = (
                package.name.as_str(),
                package.version.as_str(),
                package.source.as_deref(),
            );
            index
                .entry(identity)
                .and_modify(|entry| *entry = None)
                .or_insert(Some(package));
        }
        LockIndex(index)
    }
}

impl<'a> LockIndex<'a> {
    fn package(&self, identity: LockIdentity<'_>) -> Result<&'a LockedPackage> {
        match self.0.get(&identity) {
            Some(Some(package)) => Ok(package),
            Some(None) => Err("No unique Cargo.lock identity".into()),
            None => Err("No exact Cargo.lock identity".into()),
        }
    }
}

fn verify_package(
    lock: &LockIndex<'_>,
    request: &PackageRequest<'_>,
    sources: bool,
    scope: Option<NoticeScope>,
    retained: Option<&mut retained::Index>,
) -> Result<VerifiedArchive> {
    if !ordinary_component(request.name) || !ordinary_component(request.version) {
        return Err("Unsafe Cargo package identity".into());
    }
    verify_locked_package(lock, request, sources, scope, retained).map_err(|error| {
        format!(
            "Registry dependency {}-{}: {error}",
            request.name, request.version
        )
        .into()
    })
}

fn verify_locked_package(
    lock: &LockIndex<'_>,
    request: &PackageRequest<'_>,
    sources: bool,
    scope: Option<NoticeScope>,
    retained: Option<&mut retained::Index>,
) -> Result<VerifiedArchive> {
    if !request.source.starts_with("registry+") && !request.source.starts_with("sparse+") {
        return Err("Expected a registry source".into());
    }
    let record = lock.package((request.name, request.version, Some(request.source)))?;
    let checksum = record
        .checksum
        .as_deref()
        .filter(|checksum| {
            checksum.len() == 64
                && checksum
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        })
        .ok_or("Registry archive requires a locked checksum")?;
    let directory = format!("{}-{}", request.name, request.version);
    let (crate_path, archive_path) = cache_paths(request.manifest_path, &directory)?;
    let mut content = Vec::new();
    open_file(&archive_path)?.read_to_end(&mut content)?;
    if sha256_hex(&content) != checksum {
        return Err("Registry archive differs from its locked checksum".into());
    }
    let archive = index_archive(&content, &directory, retained.is_some())?;
    let manifest: Manifest = toml::from_slice(&archive.manifest)
        .map_err(|_| "Cannot parse the locked registry manifest")?;
    if manifest.package.name != request.name || manifest.package.version != request.version {
        return Err("Registry archive package identity differs".into());
    }
    verify_tree(&crate_path, &archive.files)?;
    let notices = if let Some(scope) = scope {
        extract_notices(
            &content,
            &directory,
            &archive.files,
            &manifest.package,
            scope,
        )?
    } else {
        Vec::new()
    };
    if let Some(retained) = retained {
        retained.verify_package(
            &directory,
            request.source,
            checksum,
            &notices,
            archive.vcs_info.as_deref(),
        )?;
    }
    Ok(VerifiedArchive {
        package: VerifiedPackage {
            name: manifest.package.name,
            version: manifest.package.version,
            notices,
        },
        checksum: checksum.to_owned(),
        crate_path,
        inputs: sources.then_some(archive.files),
    })
}

fn cache_paths(manifest: &Path, directory: &str) -> Result<(PathBuf, PathBuf)> {
    if manifest.is_absolute()
        && manifest.file_name() == Some(OsStr::new("Cargo.toml"))
        && let Some(crate_path) = manifest.parent()
        && crate_path.file_name() == Some(OsStr::new(directory))
        && let Some(bucket) = crate_path.parent()
        && let Some(bucket_name) = bucket.file_name()
        && matches!(
            Path::new(bucket_name).components().next(),
            Some(Component::Normal(_))
        )
        && let Some(source) = bucket.parent()
        && source.file_name() == Some(OsStr::new("src"))
        && let Some(registry) = source.parent()
        && registry.file_name() == Some(OsStr::new("registry"))
        && let Some(home) = registry.parent()
    {
        // Resolve the user's Cargo home alias before requiring ordinary paths
        // through the source and archive buckets for this particular build.
        let registry = home.canonicalize()?.join("registry");
        let source = registry.join("src");
        let cache = registry.join("cache");
        let source_bucket = source.join(bucket_name);
        let cache_bucket = cache.join(bucket_name);
        for path in [&registry, &source, &cache, &source_bucket, &cache_bucket] {
            let metadata = path.symlink_metadata()?;
            if !metadata.is_dir() || is_link(&metadata) {
                return Err("Registry cache directory must not be a link".into());
            }
        }
        let crate_path = source_bucket.join(directory);
        if !regular_file_matches(manifest, &crate_path.join("Cargo.toml"))? {
            return Err("Registry manifest must match its Cargo source path without links".into());
        }
        let archive_path = cache_bucket.join(format!("{directory}.crate"));
        return Ok((crate_path, archive_path));
    }
    Err("Registry dependency is not in its Cargo source cache".into())
}

fn ordinary_component(name: &str) -> bool {
    !name.is_empty()
        && name != "."
        && name != ".."
        && !name.contains(['/', '\\', ':'])
        && !name.bytes().any(|byte| byte.is_ascii_control())
}

fn check_relative_path(name: &str) -> Result<()> {
    if !name.split('/').all(ordinary_component) {
        return Err("Unsafe relative source or notice path".into());
    }
    Ok(())
}

fn open_file(path: &Path) -> Result<File> {
    if !regular_file_matches(path, path)? {
        return Err("Registry source or archive must be a regular file without links".into());
    }
    Ok(File::open(path)?)
}

fn regular_file_matches(path: &Path, canonical: &Path) -> Result<bool> {
    let metadata = path.symlink_metadata()?;
    Ok(metadata.is_file() && !is_link(&metadata) && path.canonicalize()? == canonical)
}

fn is_link(metadata: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;

        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
        metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
    }
    #[cfg(not(windows))]
    metadata.is_symlink()
}

type Hashes = BTreeMap<String, [u8; 32]>;

fn sha256_hex(contents: &[u8]) -> String {
    hex::encode(Sha256::digest(contents))
}

fn hash_file(mut reader: impl Read) -> io::Result<(u64, [u8; 32])> {
    let mut hash = Sha256::new();
    let mut buffer = [0; 16 * 1024];
    let mut length = 0;
    loop {
        let count = reader.read(&mut buffer)?;
        if count == 0 {
            return Ok((length, hash.finalize().into()));
        }
        hash.update(&buffer[..count]);
        length += count as u64;
    }
}

fn open_archive(content: &[u8]) -> Archive<GzDecoder<&[u8]>> {
    Archive::new(GzDecoder::new(content))
}

fn finish_archive(archive: Archive<GzDecoder<&[u8]>>) -> Result<()> {
    // The TAR reader stops at the first zero block. Read the remaining padding
    // and validate the gzip trailer instead of accepting unread archive data.
    let mut gzip = archive.into_inner();
    let mut padding = [0; 8 * 1024];
    loop {
        let count = gzip.read(&mut padding)?;
        if count == 0 {
            break;
        }
        if padding[..count].iter().any(|byte| *byte != 0) {
            return Err("Registry archive has data after its end marker".into());
        }
    }
    if !gzip.into_inner().is_empty() {
        return Err("Registry archive has unexpected data after its gzip stream".into());
    }
    Ok(())
}

struct ArchiveIndex {
    files: Hashes,
    manifest: Vec<u8>,
    vcs_info: Option<Vec<u8>>,
}

fn index_archive(content: &[u8], directory: &str, capture_vcs: bool) -> Result<ArchiveIndex> {
    let mut archive = open_archive(content);
    let mut paths = BTreeSet::new();
    let mut hashes = Hashes::new();
    let mut manifest = None;
    let mut vcs_info = None;
    for entry in archive.entries()? {
        let mut entry = entry?;
        let entry_type = entry.header().entry_type();
        let path_bytes = entry.path_bytes();
        let path = str::from_utf8(&path_bytes)?;
        let path = if entry_type.is_dir() {
            path.strip_suffix('/').unwrap_or(path)
        } else {
            path
        };
        check_relative_path(path)?;
        let (root, relative) = path.split_once('/').unwrap_or((path, ""));
        if root != directory {
            return Err("Registry archive has an unexpected package root".into());
        }
        if !paths.insert(relative.to_owned()) {
            return Err("Registry archive contains duplicate entries".into());
        }
        if entry_type.is_dir() && entry.size() == 0 && entry.link_name_bytes().is_none() {
            continue;
        }
        if !entry_type.is_file() || relative.is_empty() || entry.link_name_bytes().is_some() {
            return Err("Registry archive contains a link or unsupported entry".into());
        }
        let relative = relative.to_owned();
        let (size, digest) = if let Some(metadata) = match relative.as_str() {
            "Cargo.toml" => Some(&mut manifest),
            ".cargo_vcs_info.json" if capture_vcs => Some(&mut vcs_info),
            _ => None,
        } {
            let mut bytes = Vec::new();
            let size = entry.read_to_end(&mut bytes)?;
            let digest = Sha256::digest(&bytes).into();
            *metadata = Some(bytes);
            (size as u64, digest)
        } else {
            hash_file(&mut entry)?
        };
        if size != entry.size() {
            return Err("Registry archive contains a truncated entry".into());
        }
        hashes.insert(relative, digest);
    }
    finish_archive(archive)?;
    for path in paths {
        let mut relative = path.as_str();
        while let Some((parent, _)) = relative.rsplit_once('/') {
            if hashes.contains_key(parent) {
                return Err("Registry archive uses a regular file as a directory".into());
            }
            relative = parent;
        }
    }
    Ok(ArchiveIndex {
        files: hashes,
        manifest: manifest.ok_or("Registry archive has no package manifest")?,
        vcs_info,
    })
}

fn verify_tree(root: &Path, files: &Hashes) -> Result<()> {
    let mut pending = vec![(root.to_path_buf(), String::new())];
    let mut count = 0;
    let mismatch = "Registry source differs from its verified locked archive";
    while let Some((directory, prefix)) = pending.pop() {
        let metadata = directory.symlink_metadata()?;
        if !metadata.is_dir() || is_link(&metadata) || directory.canonicalize()? != directory {
            return Err("Registry source directory must not be a link".into());
        }
        for entry in directory.read_dir()? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_str().ok_or("Registry source path is not UTF-8")?;
            let file_type = entry.file_type()?;
            let path = entry.path();
            let relative = format!("{prefix}{name}");
            if file_type.is_dir() {
                pending.push((path, relative + "/"));
            } else if file_type.is_file() {
                // Cargo can add bookkeeping files directly to the crate root.
                if prefix.is_empty()
                    && matches!(name, ".cargo-ok" | ".cargo-checksum.json")
                    && !files.contains_key(name)
                {
                    if is_link(&entry.metadata()?) {
                        return Err("Registry source contains a link or unsupported entry".into());
                    }
                    continue;
                }
                let expected = files.get(&relative).ok_or(mismatch)?;
                let (_, actual) = hash_file(open_file(&path)?)?;
                if &actual != expected {
                    return Err(mismatch.into());
                }
                count += 1;
            } else {
                return Err("Registry source contains a link or unsupported entry".into());
            }
        }
    }
    if count != files.len() {
        return Err(mismatch.into());
    }
    Ok(())
}

fn extract_notices(
    content: &[u8],
    directory: &str,
    files: &Hashes,
    package: &Package,
    scope: NoticeScope,
) -> Result<Vec<Notice>> {
    let prefixes = ["license", "licence", "copying", "notice", "copyright"];
    let mut wanted: BTreeSet<_> = files
        .keys()
        .map(String::as_str)
        .filter(|path| {
            let name = match scope {
                NoticeScope::TopLevel => path,
                NoticeScope::IncludeNested => path.rsplit('/').next().unwrap_or(path),
            }
            .to_lowercase();
            !name.contains('/') && prefixes.iter().any(|p| name.starts_with(p))
        })
        .collect();
    // Cargo records the resolved license-file in the published Cargo.toml,
    // including licenses inherited from the package's original workspace.
    if let Some(name) = package
        .license_file
        .as_deref()
        .filter(|name| !name.is_empty())
    {
        check_relative_path(name)?;
        if !files.contains_key(name) {
            return Err("Upstream license-file is missing from its verified archive".into());
        }
        wanted.insert(name);
    }
    let sqlite_header = "sqlite3/sqlite3.h";
    let sqlite = package.name == "libsqlite3-sys";
    if wanted.is_empty() && !sqlite {
        return Ok(Vec::new());
    }
    let mut archive = open_archive(content);
    let mut notices = BTreeMap::new();
    let mut disclaimer = None;
    let prefix = format!("{directory}/");
    for entry in archive.entries()? {
        let mut entry = entry?;
        if !entry.header().entry_type().is_file() {
            continue;
        }
        let path_bytes = entry.path_bytes();
        let path = str::from_utf8(&path_bytes)?;
        let relative = path
            .strip_prefix(&prefix)
            .ok_or("Unexpected package root")?;
        if wanted.contains(relative) || (sqlite && relative == sqlite_header) {
            let relative = relative.to_owned();
            let mut bytes = Vec::new();
            entry.read_to_end(&mut bytes)?;
            if sqlite && relative == sqlite_header {
                disclaimer = Some(sqlite_disclaimer(&bytes)?);
            }
            if wanted.contains(relative.as_str()) {
                notices.insert(relative, bytes);
            }
        }
    }
    if sqlite {
        notices
            .entry("sqlite3/NOTICE.txt".into())
            .or_insert(disclaimer.ok_or("Missing bundled SQLite upstream disclaimer")?);
    }
    if notices.values().any(Vec::is_empty) {
        return Err("Missing upstream license notices".into());
    }
    Ok(notices
        .into_iter()
        .map(|(path, contents)| Notice { path, contents })
        .collect())
}

fn sqlite_disclaimer(header: &[u8]) -> Result<Vec<u8>> {
    let start = header
        .iter()
        .take_while(|byte| byte.is_ascii_whitespace() || **byte == b'\x0b')
        .count();
    let missing = "Missing bundled SQLite upstream disclaimer";
    let comment = header[start..].strip_prefix(b"/*").ok_or(missing)?;
    let end = comment
        .windows(2)
        .position(|bytes| bytes == b"*/")
        .ok_or(missing)?;
    let mut notice = header[..start + end + 4].to_vec();
    let text = b"disclaims copyright";
    if !notice.windows(text.len()).any(|part| part == text) {
        return Err(missing.into());
    }
    notice.push(b'\n');
    Ok(notice)
}
