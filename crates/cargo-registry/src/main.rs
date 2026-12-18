use sdk_cargo_registry::{PackageRequest, Result, verify_retained};
use serde::Deserialize;
use std::{
    env, fs,
    io::{self, Read},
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
    if env::args_os().len() != 1 {
        return Err("Read the selected Cargo metadata packages from standard input".into());
    }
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
    verify_retained(&fs::read(lockfile)?, &requests, &root)
}

fn main() -> ExitCode {
    if let Err(error) = run() {
        eprintln!("Registry notices: {error}");
        return ExitCode::FAILURE;
    }
    println!("Verified registry dependency notices against the locked Cargo archives.");
    ExitCode::SUCCESS
}
