use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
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
struct Member {
    name: String,
    mode: u32,
    link: Option<Vec<u8>>,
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
    members: Vec<Member>,
) -> Result<BTreeMap<String, String>> {
    let parent = bundle.parent().ok_or("Expected an XCFramework path")?;
    let bundle_name = bundle.file_name().ok_or("Expected an XCFramework name")?;
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output)?;
    let mut archive = ZipWriter::new(file).set_auto_large_file();
    let mut digests = BTreeMap::new();
    for Member { name, mode, link } in members {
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
        match (mode & FILE_TYPE, link) {
            (DIRECTORY, None) => {
                archive.add_directory(name, options.external_attributes(mode << 16 | 0x10))?;
            }
            (SYMLINK, Some(target)) => {
                archive.start_file(&name, options)?;
                archive.write_all(&target)?;
                let mut digest = Sha256::new();
                digest.update(b"symlink:");
                digest.update(&target);
                digests.insert(name, hex::encode(digest.finalize()));
            }
            (REGULAR, None) => {
                let path = parent.join(&name);
                if !path.symlink_metadata()?.is_file() {
                    return Err(format!("Expected an ordinary framework file: {name}").into());
                }
                archive.start_file(
                    &name,
                    options
                        .compression_method(CompressionMethod::Deflated)
                        .compression_level(Some(9)),
                )?;
                let digest = copy_and_hash(File::open(path)?, &mut archive)?;
                digests.insert(name, digest);
            }
            _ => return Err("Invalid XCFramework member type".into()),
        }
    }
    archive.finish()?;
    Ok(digests)
}

fn run() -> Result<()> {
    let [bundle, output]: [PathBuf; 2] = std::env::args_os()
        .skip(1)
        .map(PathBuf::from)
        .collect::<Vec<_>>()
        .try_into()
        .map_err(|_| "Provide an XCFramework directory and a new ZIP path")?;
    let members = serde_json::from_reader(io::stdin().lock())?;
    let digests = write_archive(&bundle, &output, members)?;
    serde_json::to_writer(io::stdout().lock(), &digests)?;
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
