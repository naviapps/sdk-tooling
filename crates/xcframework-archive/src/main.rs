use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, DateTime, System, ZipWriter};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

const DIRECTORY: u32 = 0o040000;
const REGULAR: u32 = 0o100000;
const SYMLINK: u32 = 0o120000;
const FILE_TYPE: u32 = 0o170000;

#[derive(Deserialize)]
struct Request {
    members: Vec<(String, u32)>,
    receipt: String,
}

#[derive(Serialize)]
struct FileRecord {
    file: String,
    bytes: u64,
    sha256: String,
}

impl FileRecord {
    fn new(path: &Path, bytes: u64, sha256: String) -> Result<Self> {
        let file = path
            .file_name()
            .and_then(std::ffi::OsStr::to_str)
            .ok_or("Expected an archive output name")?
            .to_owned();
        Ok(Self {
            file,
            bytes,
            sha256,
        })
    }
}

#[derive(Serialize)]
struct Archive {
    #[serde(flatten)]
    zip: FileRecord,
    receipt: FileRecord,
}

#[derive(Serialize)]
struct Capture {
    archive: Archive,
    members: BTreeMap<String, String>,
}

fn copy_and_hash(mut input: impl Read, mut output: impl Write) -> io::Result<String> {
    let mut digest = Sha256::new();
    let mut buffer = [0; 64 * 1024];
    loop {
        let count = match input.read(&mut buffer) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            result => result?,
        };
        if count == 0 {
            return Ok(hex::encode(digest.finalize()));
        }
        let block = &buffer[..count];
        output.write_all(block)?;
        digest.update(block);
    }
}

fn write_archive(
    bundle: &Path,
    output: &Path,
    members: Vec<(String, u32)>,
) -> Result<(FileRecord, BTreeMap<String, String>)> {
    let parent = bundle.parent().ok_or("Expected an XCFramework path")?;
    let bundle_name = bundle.file_name().ok_or("Expected an XCFramework name")?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(output)?;
    let mut archive = ZipWriter::new(file).set_auto_large_file();
    let mut digests = BTreeMap::new();
    for (name, mode) in members {
        let mut components = name.split('/');
        if components.next().map(std::ffi::OsStr::new) != Some(bundle_name)
            || name.contains(['\\', ':', '\0'])
            || components.any(|part| matches!(part, "" | "." | ".."))
        {
            return Err("Invalid XCFramework member name".into());
        }
        let options = SimpleFileOptions::default()
            .system(System::Unix)
            .last_modified_time(DateTime::default())
            .external_attributes(mode << 16)
            .compression_method(CompressionMethod::Stored);
        let path = parent.join(&name);
        let file_type = path.symlink_metadata()?.file_type();
        match mode & FILE_TYPE {
            DIRECTORY if file_type.is_dir() => {
                archive.add_directory(name, options.external_attributes(mode << 16 | 0x10))?;
            }
            SYMLINK if file_type.is_symlink() => {
                let target = path.read_link()?;
                let target = target.as_os_str().as_encoded_bytes();
                archive.start_file(&name, options)?;
                archive.write_all(target)?;
                let mut digest = Sha256::new();
                digest.update(b"symlink:");
                digest.update(target);
                digests.insert(name, hex::encode(digest.finalize()));
            }
            REGULAR if file_type.is_file() => {
                archive.start_file(
                    &name,
                    options
                        .compression_method(CompressionMethod::Deflated)
                        .compression_level(Some(9)),
                )?;
                let digest = copy_and_hash(File::open(path)?, &mut archive)?;
                digests.insert(name, digest);
            }
            _ => return Err(format!("Invalid XCFramework member type: {name}").into()),
        }
    }
    let mut file = archive.finish()?;
    file.rewind()?;
    let zip = FileRecord::new(
        output,
        file.metadata()?.len(),
        copy_and_hash(file, io::sink())?,
    )?;
    Ok((zip, digests))
}

fn run() -> Result<()> {
    let [bundle, output, receipt_path]: [PathBuf; 3] = std::env::args_os()
        .skip(1)
        .map(PathBuf::from)
        .collect::<Vec<_>>()
        .try_into()
        .map_err(|_| "Provide an XCFramework directory, a new ZIP path and a new receipt path")?;
    let Request { members, receipt } = serde_json::from_reader(io::stdin().lock())?;
    let (zip, members) = write_archive(&bundle, &output, members)?;
    let bytes = receipt.as_bytes();
    File::create_new(&receipt_path)?.write_all(bytes)?;
    let receipt = FileRecord::new(
        &receipt_path,
        bytes.len().try_into()?,
        hex::encode(Sha256::digest(bytes)),
    )?;
    let archive = Archive { zip, receipt };
    serde_json::to_writer(io::stdout().lock(), &Capture { archive, members })?;
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("XCFramework archive failed: {error}");
            ExitCode::FAILURE
        }
    }
}
