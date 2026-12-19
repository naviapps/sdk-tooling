use sdk_cargo_registry::{
    PackageRequest, Result, capture_notices, capture_snapshot, clean_builds,
    native_output_inventory, prepare_native_from_workspace, read_workspace_lock,
    require_remote_source, support_inputs, verify_retained, verify_selected_notices_from_workspace,
};
#[cfg(feature = "consumer-checks")]
use sdk_cargo_registry::{check_windows_rust, installed_consumer_cli};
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
    Snapshot(Option<&'a str>),
    PrepareNative(Option<&'a str>),
    VerifySelectedNotices,
}

fn notice_directory(directory: &OsStr) -> Result<&str> {
    directory
        .to_str()
        .ok_or_else(|| "Expected a UTF-8 notice directory".into())
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    #[cfg(feature = "consumer-checks")]
    if let [command, arguments @ ..] = args.as_slice()
        && command == "rust-consumers"
    {
        return installed_consumer_cli(arguments.iter().cloned());
    }

    if let [command, root, paths @ ..] = args.as_slice()
        && command == "clean-builds"
        && !paths.is_empty()
    {
        return clean_builds(Path::new(root), paths);
    }
    if let [command, directory] = args.as_slice()
        && command == "native-output-inventory"
    {
        let inventory = native_output_inventory(std::path::Path::new(directory))?;
        let mut stdout = io::stdout().lock();
        serde_json::to_writer(&mut stdout, &inventory)?;
        writeln!(stdout)?;
        return Ok(());
    }
    #[cfg(feature = "consumer-checks")]
    if let [command, root, options @ ..] = args.as_slice()
        && command == "windows-rust-check"
    {
        return check_windows_rust(Path::new(root), options);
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
        [command] if command == "prepare-native" => Mode::PrepareNative(None),
        [command, directory] if command == "prepare-native" => {
            Mode::PrepareNative(Some(notice_directory(directory)?))
        }
        [command, directory] if command == "capture" => Mode::Capture(notice_directory(directory)?),
        [command] if command == "snapshot" => Mode::Snapshot(None),
        [command, directory] if command == "snapshot" => {
            Mode::Snapshot(Some(notice_directory(directory)?))
        }
        _ => {
            return Err(concat!(
                "Usage: sdk-cargo-registry ",
                "[verify-selected-notices | capture notice-directory | ",
                "snapshot [notice-directory] | ",
                "prepare-native [notice-directory]] < request.json\n",
                "       sdk-cargo-registry windows-rust-check sdk-root [options] (consumer-checks feature)\n",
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
    if let Mode::PrepareNative(directory) = mode {
        let preparation = prepare_native_from_workspace(&input, &root, &cwd, directory)?;
        serde_json::to_writer(&mut stdout, &preparation)?;
        writeln!(stdout)?;
        return Ok(());
    }
    if matches!(mode, Mode::VerifySelectedNotices) {
        verify_selected_notices_from_workspace(&input, &root, &cwd)?;
    } else {
        let lock = read_workspace_lock(&root)?;
        if let Mode::Snapshot(directory) = mode {
            let snapshot = capture_snapshot(&lock, &input, &root, directory)?;
            serde_json::to_writer(&mut stdout, &snapshot)?;
            writeln!(stdout)?;
            return Ok(());
        }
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
