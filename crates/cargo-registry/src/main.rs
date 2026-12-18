use sdk_cargo_registry::{PackageRequest, Result, capture_notices, verify_retained};
use serde::Deserialize;
use serde_json::json;
use std::{
    collections::BTreeMap,
    env, fs,
    io::{self, Read, Write},
    path::PathBuf,
    process::ExitCode,
};

#[derive(Deserialize)]
struct Package {
    name: String,
    version: String,
    source: String,
    manifest_path: PathBuf,
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let notice_directory = match args.as_slice() {
        [] => None,
        [command, directory] if command == "capture" => Some(
            directory
                .to_str()
                .ok_or("Expected a UTF-8 notice directory")?,
        ),
        _ => {
            return Err(
                "Usage: sdk-cargo-registry [capture notice-directory] < packages.json".into(),
            );
        }
    };
    let mut input = Vec::new();
    io::stdin().lock().read_to_end(&mut input)?;
    let packages: Vec<Package> = serde_json::from_slice(&input)?;
    let requests = packages
        .iter()
        .map(|package| PackageRequest {
            name: &package.name,
            version: &package.version,
            source: &package.source,
            manifest_path: &package.manifest_path,
        })
        .collect::<Vec<_>>();
    let root = env::current_dir()?.canonicalize()?;
    let lockfile = root.join("Cargo.lock");
    if !lockfile.symlink_metadata()?.is_file() || lockfile.canonicalize()? != lockfile {
        return Err("Cargo.lock must be a regular file without links".into());
    }
    let lock = fs::read(lockfile)?;
    let mut stdout = io::stdout().lock();
    if let Some(directory) = notice_directory {
        let notices = capture_notices(&lock, &requests, &root, directory)?;
        let encode = |files: BTreeMap<String, Vec<u8>>| {
            files
                .into_iter()
                .map(|(path, bytes)| (path, hex::encode(bytes)))
                .collect::<BTreeMap<_, _>>()
        };
        serde_json::to_writer(
            &mut stdout,
            &json!({"files": encode(notices.files), "retained": encode(notices.retained)}),
        )?;
        writeln!(stdout)?;
    } else {
        verify_retained(&lock, &requests, &root)?;
        writeln!(
            stdout,
            "Verified registry dependency notices against the locked Cargo archives."
        )?;
    }
    Ok(())
}

fn main() -> ExitCode {
    if let Err(error) = run() {
        eprintln!("Registry notices: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
