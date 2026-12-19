//! Admit exact retained Rust notices and bind them to the compiler used for a build.

use serde::{
    Deserialize, Deserializer,
    de::{self, MapAccess, SeqAccess, Visitor},
};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::{OsStr, OsString},
    fs::OpenOptions,
    io::{self, Read, Seek, SeekFrom},
    path::{Component, Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

mod retention;
mod retention_source;
pub use retention::retain_notices;

pub type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

pub const LIBRARY_NOTICE: &str = "COPYRIGHT-library.html";
const PROVENANCE: &str = "provenance.json";
const ORIGINALS: [&str; 3] = ["LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT"];
const RUST_REPOSITORY: &str = "https://github.com/rust-lang/rust";
const MAX_METADATA: u64 = 1024 * 1024;
const COMPILER_TIMEOUT: Duration = Duration::from_secs(30);

type NoticeCatalog = &'static [(&'static str, &'static [u8])];

/// Exact Rust release provenance for the native tooling source catalog.
pub const PROVENANCE_SOURCE: &[u8] =
    include_bytes!("../../../resources/rust-notices/1.100.0/provenance.json");

const BUNDLED_1_100_0: NoticeCatalog = &[
    (PROVENANCE, PROVENANCE_SOURCE),
    (
        "LICENSE-APACHE",
        include_bytes!("../../../resources/rust-notices/1.100.0/LICENSE-APACHE"),
    ),
    (
        "LICENSE-MIT",
        include_bytes!("../../../resources/rust-notices/1.100.0/LICENSE-MIT"),
    ),
    (
        "COPYRIGHT",
        include_bytes!("../../../resources/rust-notices/1.100.0/COPYRIGHT"),
    ),
];

pub struct Retained {
    pub version: String,
    /// Three original notices and the exact provenance JSON bytes.
    pub files: BTreeMap<String, Vec<u8>>,
    revision: String,
    library: Record,
}

pub struct CompilerNotice {
    pub banner: String,
    pub revision: String,
    pub sysroot: PathBuf,
    pub library_notice: Vec<u8>,
    /// Verbatim verbose compiler output with normalized line endings.
    pub report: String,
}

struct UniqueKeys;

impl<'de> Deserialize<'de> for UniqueKeys {
    fn deserialize<D: Deserializer<'de>>(input: D) -> std::result::Result<Self, D::Error> {
        input.deserialize_any(Self)
    }
}

impl<'de> Visitor<'de> for UniqueKeys {
    type Value = Self;

    fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("JSON without duplicate object keys")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> std::result::Result<Self, M::Error> {
        let mut keys = BTreeSet::new();
        while let Some(key) = map.next_key::<String>()? {
            if !keys.insert(key) {
                return Err(de::Error::custom("Duplicate Rust notice manifest field"));
            }
            map.next_value::<Self>()?;
        }
        Ok(self)
    }

    fn visit_seq<S: SeqAccess<'de>>(self, mut items: S) -> std::result::Result<Self, S::Error> {
        while items.next_element::<Self>()?.is_some() {}
        Ok(self)
    }

    fn visit_str<E: de::Error>(self, _: &str) -> std::result::Result<Self, E> {
        Ok(self)
    }
    fn visit_bool<E: de::Error>(self, _: bool) -> std::result::Result<Self, E> {
        Ok(self)
    }
    fn visit_i64<E: de::Error>(self, _: i64) -> std::result::Result<Self, E> {
        Ok(self)
    }
    fn visit_u64<E: de::Error>(self, _: u64) -> std::result::Result<Self, E> {
        Ok(self)
    }
    fn visit_f64<E: de::Error>(self, _: f64) -> std::result::Result<Self, E> {
        Ok(self)
    }
    fn visit_unit<E: de::Error>(self) -> std::result::Result<Self, E> {
        Ok(self)
    }
}

#[derive(Deserialize)]
struct Manifest {
    version: String,
    files: Files,
    provenance: Origin,
}

#[derive(Deserialize)]
struct Origin {
    repository: String,
    revision: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Files {
    #[serde(rename = "LICENSE-APACHE")]
    apache: Record,
    #[serde(rename = "LICENSE-MIT")]
    mit: Record,
    #[serde(rename = "COPYRIGHT")]
    copyright: Record,
    #[serde(rename = "COPYRIGHT-library.html")]
    library: Record,
}

impl Files {
    fn originals(&self) -> [(&str, &Record); 3] {
        [
            (ORIGINALS[0], &self.apache),
            (ORIGINALS[1], &self.mit),
            (ORIGINALS[2], &self.copyright),
        ]
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Record {
    bytes: u64,
    sha256: String,
}

impl Record {
    fn valid(&self) -> bool {
        self.bytes != 0 && lowercase_hex(&self.sha256, 64)
    }

    fn verify(&self, bytes: &[u8]) -> Result<()> {
        if bytes.len() as u64 != self.bytes || hex::encode(Sha256::digest(bytes)) != self.sha256 {
            return Err("Rust runtime notice differs from retained provenance".into());
        }
        Ok(())
    }
}

fn lowercase_hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn stable_pin(root: &Path) -> Result<String> {
    #[derive(Deserialize)]
    struct Pin {
        toolchain: Toolchain,
    }
    #[derive(Deserialize)]
    struct Toolchain {
        channel: String,
    }
    let pin: Pin = toml::from_slice(&read_file(&root.join("rust-toolchain.toml"), MAX_METADATA)?)?;
    let version = pin.toolchain.channel;
    if version.matches('.').count() != 2
        || !version
            .split('.')
            .all(|part| !part.is_empty() && part.bytes().all(|byte| byte.is_ascii_digit()))
    {
        return Err("Rust runtime retention requires an exact pinned release version".into());
    }
    Ok(version)
}

fn ordinary_file_options() -> OpenOptions {
    let mut options = OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_FLAG_OPEN_REPARSE_POINT;
        options.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    options
}

fn read_file(path: &Path, maximum: u64) -> Result<Vec<u8>> {
    let file = ordinary_file_options().read(true).open(path)?;
    let metadata = file.metadata()?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
        if metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err("Source or notice must be a regular file".into());
        }
    }
    let size = metadata.len();
    if !metadata.is_file() || size > maximum {
        return Err("Source or notice must be a bounded regular file".into());
    }
    let mut bytes = Vec::new();
    file.take(size.saturating_add(1)).read_to_end(&mut bytes)?;
    if bytes.len() as u64 != size {
        return Err("Source or notice changed while reading".into());
    }
    Ok(bytes)
}

/// Read the pinned retained originals or the SDK Tooling snapshot for that release.
/// No compiler or network operation is performed by this step.
pub fn read_retained(root: &Path) -> Result<Retained> {
    read_retained_in(root, Path::new("ThirdParty"))
}

/// Read the retained set under a repository-relative notice directory.
pub fn read_retained_in(root: &Path, notice_directory: &Path) -> Result<Retained> {
    let root = root.canonicalize()?;
    let version = stable_pin(&root)?;
    if let Some(directory) = ordinary_directory(&root, &notice_directory.join("Rust"))? {
        retained(version, |name, maximum| {
            read_file(&directory.join(name), maximum)
        })
    } else if let Some(catalog) = bundled_catalog(&version) {
        retained(version, |name, maximum| {
            read_catalog(catalog, name, maximum)
        })
    } else {
        Err("Missing retained Rust provenance.json; retain the pinned release notices".into())
    }
}

fn bundled_catalog(version: &str) -> Option<NoticeCatalog> {
    (version == "1.100.0").then_some(BUNDLED_1_100_0)
}

fn read_catalog(catalog: NoticeCatalog, name: &str, maximum: u64) -> Result<Vec<u8>> {
    catalog
        .iter()
        .find(|(entry, data)| *entry == name && data.len() as u64 <= maximum)
        .map(|(_, data)| data.to_vec())
        .ok_or_else(|| "Missing bundled Rust notice".into())
}

fn ordinary_directory(root: &Path, relative: &Path) -> Result<Option<PathBuf>> {
    if !relative
        .components()
        .all(|part| matches!(part, Component::Normal(_)))
    {
        return Err("Rust notice directory must be inside its repository".into());
    }
    let mut directory = root.to_path_buf();
    for part in relative.components() {
        directory.push(part);
        match directory.symlink_metadata() {
            Ok(metadata) if metadata.is_dir() && directory.canonicalize()? == directory => {}
            Ok(_) => return Err("Rust notice directory must be an ordinary directory".into()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error.into()),
        }
    }
    Ok(Some(directory))
}

/// Verify original catalog bytes against a repository-relative retained manifest.
pub fn read_retained_manifest(
    root: &Path,
    manifest: &Path,
    originals: &BTreeMap<String, Vec<u8>>,
) -> Result<Retained> {
    if originals.len() != ORIGINALS.len()
        || ORIGINALS.iter().any(|name| !originals.contains_key(*name))
    {
        return Err("Rust source catalog must supply the three original notices".into());
    }
    let root = root.canonicalize()?;
    let directory = manifest_directory(&root, manifest)?;
    retained_from_manifest(stable_pin(&root)?, &directory, |name, maximum| {
        originals
            .get(name)
            .filter(|bytes| bytes.len() as u64 <= maximum)
            .cloned()
            .ok_or_else(|| "Rust runtime notice differs from retained provenance".into())
    })
}

/// Verify a repository-relative manifest using the pinned release's bundled originals.
pub fn read_bundled_manifest(root: &Path, manifest: &Path) -> Result<Retained> {
    let root = root.canonicalize()?;
    let directory = manifest_directory(&root, manifest)?;
    let version = stable_pin(&root)?;
    let catalog = bundled_catalog(&version)
        .ok_or("SDK Tooling does not bundle notices for the pinned Rust release")?;
    retained_from_manifest(version, &directory, |name, maximum| {
        read_catalog(catalog, name, maximum)
    })
}

fn manifest_directory(root: &Path, manifest: &Path) -> Result<PathBuf> {
    let parent = manifest
        .parent()
        .ok_or("Expected a retained Rust notice manifest")?;
    if manifest.file_name() != Some(OsStr::new(PROVENANCE)) {
        return Err("Expected a retained Rust notice manifest".into());
    }
    ordinary_directory(root, parent)?.ok_or_else(|| "Missing retained Rust provenance.json".into())
}

fn retained_from_manifest(
    version: String,
    directory: &Path,
    read_original: impl Fn(&str, u64) -> Result<Vec<u8>>,
) -> Result<Retained> {
    retained(version, |name, maximum| {
        if name == PROVENANCE {
            read_file(&directory.join(name), maximum)
        } else {
            read_original(name, maximum)
        }
    })
}

fn retained(version: String, read: impl Fn(&str, u64) -> Result<Vec<u8>>) -> Result<Retained> {
    let provenance = read(PROVENANCE, MAX_METADATA)?;
    serde_json::from_slice::<UniqueKeys>(&provenance)?;
    let manifest: Manifest = serde_json::from_slice(&provenance)?;
    if manifest.version != version {
        return Err("Retained Rust runtime provenance differs from the pinned compiler".into());
    }
    let origin = manifest.provenance;
    if origin.repository != RUST_REPOSITORY || !lowercase_hex(&origin.revision, 40) {
        return Err(
            "Retained Rust runtime provenance requires the full Rust release commit".into(),
        );
    }
    let mut files = BTreeMap::from([(PROVENANCE.into(), provenance)]);
    for (name, record) in manifest.files.originals() {
        if !record.valid() {
            return Err("Invalid Rust runtime notice provenance record".into());
        }
        let bytes = read(name, record.bytes)?;
        record.verify(&bytes)?;
        files.insert(name.into(), bytes);
    }
    let library = manifest.files.library;
    if !library.valid() {
        return Err("Invalid Rust runtime notice provenance record".into());
    }
    Ok(Retained {
        version,
        files,
        revision: origin.revision,
        library,
    })
}

fn compiler_text(
    root: &Path,
    compiler: &OsStr,
    args: [&str; 2],
    environment: Option<&BTreeMap<OsString, OsString>>,
) -> Result<String> {
    let error = "The selected Rust compiler could not provide its notice provenance";
    // A temporary file keeps stdout bounded on read without blocking a child on a pipe.
    let mut output = tempfile::tempfile()?;
    let mut command = Command::new(compiler);
    if let Some(environment) = environment {
        command.env_clear().envs(environment);
    }
    #[cfg(unix)]
    if environment.is_some() {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    let mut child = command
        .args(args)
        .current_dir(root)
        .envs([("RUSTUP_AUTO_INSTALL", "0"), ("CARGO_NET_OFFLINE", "true")])
        .stdin(Stdio::null())
        .stdout(output.try_clone()?)
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| error)?;
    let deadline = Instant::now() + COMPILER_TIMEOUT;
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => break,
            Ok(Some(_)) => return Err(error.into()),
            Ok(None)
                if Instant::now() < deadline
                    && output
                        .metadata()
                        .is_ok_and(|metadata| metadata.len() <= MAX_METADATA) =>
            {
                thread::sleep(Duration::from_millis(10));
            }
            _ => {
                #[cfg(unix)]
                if environment.is_some() {
                    // SAFETY: The child owns this process group and has not been reaped.
                    unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
                }
                let _ = child.kill();
                let _ = child.wait();
                return Err(error.into());
            }
        }
    }
    output.seek(SeekFrom::Start(0))?;
    let mut text = String::new();
    output.take(MAX_METADATA + 1).read_to_string(&mut text)?;
    if text.len() as u64 > MAX_METADATA {
        return Err(error.into());
    }
    Ok(text)
}

/// Verify the selected rustc's release, commit, installed sysroot and library notice.
pub fn read_compiler(root: &Path, retained: &Retained, compiler: &OsStr) -> Result<CompilerNotice> {
    read_compiler_in_environment(root, retained, compiler, None)
}

/// Verify the compiler and library notice using an explicit process environment.
pub fn read_compiler_with_environment(
    root: &Path,
    retained: &Retained,
    compiler: &OsStr,
    environment: &BTreeMap<OsString, OsString>,
) -> Result<CompilerNotice> {
    read_compiler_in_environment(root, retained, compiler, Some(environment))
}

fn read_compiler_in_environment(
    root: &Path,
    retained: &Retained,
    compiler: &OsStr,
    environment: Option<&BTreeMap<OsString, OsString>>,
) -> Result<CompilerNotice> {
    let report = compiler_text(root, compiler, ["--version", "--verbose"], environment)?
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    let releases = report
        .lines()
        .filter_map(|line| line.strip_prefix("release: "));
    let revisions = report
        .lines()
        .filter_map(|line| line.strip_prefix("commit-hash: "));
    if releases.ne([retained.version.as_str()]) || revisions.ne([retained.revision.as_str()]) {
        return Err("Rust compiler differs from the retained notice release and commit".into());
    }
    let banner = report
        .trim()
        .lines()
        .next()
        .ok_or("Rust compiler did not report its identity")?;
    let sysroot =
        PathBuf::from(compiler_text(root, compiler, ["--print", "sysroot"], environment)?.trim());
    if !sysroot.is_absolute() || !sysroot.is_dir() {
        return Err("Rust compiler did not report an installed absolute sysroot".into());
    }
    let path = sysroot
        .canonicalize()?
        .join("share/doc/rust")
        .join(LIBRARY_NOTICE);
    if path.canonicalize()? != path {
        return Err("Rust compiler library notice contains a symlink".into());
    }
    let library_notice = read_file(&path, retained.library.bytes)?;
    verify_library_notice(retained, &library_notice)?;
    Ok(CompilerNotice {
        banner: banner.into(),
        revision: retained.revision.clone(),
        sysroot,
        library_notice,
        report,
    })
}

/// Verify retained artifact bytes without querying or installing a compiler.
pub fn verify_library_notice(retained: &Retained, bytes: &[u8]) -> Result<()> {
    retained.library.verify(bytes)
}
