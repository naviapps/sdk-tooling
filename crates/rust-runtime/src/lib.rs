//! Admit exact retained Rust notices and bind them to the compiler used for a build.

use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    ffi::OsStr,
    fs::OpenOptions,
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

pub type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

pub const LIBRARY_NOTICE: &str = "COPYRIGHT-library.html";
const PROVENANCE: &str = "provenance.json";
const ORIGINALS: [&str; 3] = ["LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT"];
const RUST_REPOSITORY: &str = "https://github.com/rust-lang/rust";
const MAX_METADATA: u64 = 1024 * 1024;
const COMPILER_TIMEOUT: Duration = Duration::from_secs(30);

const BUNDLED_1_100_0: [(&str, &[u8]); 4] = [
    (
        PROVENANCE,
        include_bytes!("../../../sdk_tooling/rust-notices/1.100.0/provenance.json"),
    ),
    (
        "LICENSE-APACHE",
        include_bytes!("../../../sdk_tooling/rust-notices/1.100.0/LICENSE-APACHE"),
    ),
    (
        "LICENSE-MIT",
        include_bytes!("../../../sdk_tooling/rust-notices/1.100.0/LICENSE-MIT"),
    ),
    (
        "COPYRIGHT",
        include_bytes!("../../../sdk_tooling/rust-notices/1.100.0/COPYRIGHT"),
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

fn read_file(path: &Path, maximum: u64) -> Result<Vec<u8>> {
    let mut options = OpenOptions::new();
    options.read(true);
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
    let file = options.open(path)?;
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
    let root = root.canonicalize()?;
    let version = stable_pin(&root)?;
    let third_party = root.join("ThirdParty");
    let directory = third_party.join("Rust");
    let present = |path: &Path| -> Result<bool> {
        match path.symlink_metadata() {
            Ok(metadata) if metadata.is_dir() && path.canonicalize()? == path => Ok(true),
            Ok(_) => Err("Rust notice directory must be an ordinary directory".into()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
            Err(error) => Err(error.into()),
        }
    };
    if present(&third_party)? && present(&directory)? {
        retained(version, |name, maximum| {
            read_file(&directory.join(name), maximum)
        })
    } else if version == "1.100.0" {
        retained(version, |name, maximum| {
            BUNDLED_1_100_0
                .iter()
                .find(|(entry, data)| *entry == name && data.len() as u64 <= maximum)
                .map(|(_, data)| data.to_vec())
                .ok_or_else(|| "Missing bundled Rust notice".into())
        })
    } else {
        Err("Missing retained Rust provenance.json; retain the pinned release notices".into())
    }
}

fn retained(version: String, read: impl Fn(&str, u64) -> Result<Vec<u8>>) -> Result<Retained> {
    let provenance = read(PROVENANCE, MAX_METADATA)?;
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

fn compiler_text(root: &Path, compiler: &OsStr, args: [&str; 2]) -> Result<String> {
    let error = "The selected Rust compiler could not provide its notice provenance";
    // A temporary file keeps stdout bounded on read without blocking a child on a pipe.
    let mut output = tempfile::tempfile()?;
    let mut child = Command::new(compiler)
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
    let report = compiler_text(root, compiler, ["--version", "--verbose"])?;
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
        .lines()
        .next()
        .ok_or("Rust compiler did not report its identity")?;
    let sysroot = PathBuf::from(compiler_text(root, compiler, ["--print", "sysroot"])?.trim());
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
    retained.library.verify(&library_notice)?;
    Ok(CompilerNotice {
        banner: banner.into(),
        revision: retained.revision.clone(),
        sysroot,
        library_notice,
    })
}
