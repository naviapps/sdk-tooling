use sdk_cargo_registry::{
    PackageRequest, Result, capture_notices, native_output_inventory, read_workspace_lock,
    require_remote_source, support_inputs, verify_retained, verify_selected_notices_from_workspace,
};
use serde::Deserialize;
use std::{
    env,
    ffi::OsStr,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::ExitCode,
};

#[derive(Deserialize)]
struct Package {
    name: String,
    version: String,
    source: String,
    manifest_path: PathBuf,
}

enum Mode<'a> {
    Verify,
    Capture(&'a str),
    VerifySelectedNotices,
}

fn notice_directory(directory: &OsStr) -> Result<&str> {
    directory
        .to_str()
        .ok_or_else(|| "Expected a UTF-8 notice directory".into())
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if let [command, directory] = args.as_slice()
        && command == "native-output-inventory"
    {
        let inventory = native_output_inventory(std::path::Path::new(directory))?;
        let mut stdout = io::stdout().lock();
        serde_json::to_writer(&mut stdout, &inventory)?;
        writeln!(stdout)?;
        return Ok(());
    }
    if let [command, root] = args.as_slice()
        && command == "support-inputs"
    {
        let inputs = support_inputs(Path::new(root), &env::current_exe()?.canonicalize()?)?;
        let mut stdout = io::stdout().lock();
        serde_json::to_writer(&mut stdout, &inputs)?;
        writeln!(stdout)?;
        return Ok(());
    }
    let mode = match args.as_slice() {
        [] => Mode::Verify,
        [command] if command == "verify-selected-notices" => Mode::VerifySelectedNotices,
        [command, directory] if command == "capture" => Mode::Capture(notice_directory(directory)?),
        _ => {
            return Err(concat!(
                "Usage: sdk-cargo-registry ",
                "[verify-selected-notices | capture notice-directory] < request.json\n",
                "       sdk-cargo-registry support-inputs sdk-root",
            )
            .into());
        }
    };
    let mut input = Vec::new();
    io::stdin().lock().read_to_end(&mut input)?;
    let mut stdout = io::stdout().lock();
    let cwd = env::current_dir()?;
    let root = cwd.canonicalize()?;
    if matches!(mode, Mode::VerifySelectedNotices) {
        verify_selected_notices_from_workspace(&input, &root, &cwd)?;
    } else {
        let lock = read_workspace_lock(&root)?;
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
        if let Mode::Capture(directory) = mode {
            let notices = capture_notices(&lock, &requests, &root, directory)?;
            serde_json::to_writer(&mut stdout, &notices)?;
            writeln!(stdout)?;
            return Ok(());
        }
        for request in &requests {
            require_remote_source(request.source)?;
        }
        verify_retained(&lock, &requests, &root)?;
    }
    writeln!(
        stdout,
        "Verified registry dependency notices against the locked Cargo archives."
    )?;
    Ok(())
}

fn main() -> ExitCode {
    if let Err(error) = run() {
        eprintln!("Registry notices: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
