use sdk_cargo_registry::{
    PackageRequest, Result, capture_notices, capture_snapshot, installed_consumer,
    native_output_inventory, prepare_native_from_workspace, read_workspace_lock,
    require_remote_source, resolve_git_checkouts, run_windows_rust_admission,
    verify_inherited_notice, verify_retained, verify_selected_notices_from_workspace,
};
use serde::Deserialize;
use std::{
    env,
    ffi::OsStr,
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

enum Mode<'a> {
    Verify,
    Capture(&'a str),
    Snapshot(Option<&'a str>),
    PrepareNative(Option<&'a str>),
    VerifySelectedNotices,
    ResolveGitCheckouts,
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
    if let [command, revision, upstream, upstream_revision, directory] = args.as_slice()
        && command == "verify-inherited-notice"
    {
        return verify_inherited_notice(
            &env::current_dir()?,
            revision
                .to_str()
                .ok_or("Expected an immutable Git revision")?,
            std::path::Path::new(upstream),
            upstream_revision
                .to_str()
                .ok_or("Expected an immutable Git revision")?,
            notice_directory(directory)?,
        );
    }
    if matches!(args.as_slice(), [command] if command == "windows-rust") {
        return run_windows_rust_admission(io::stdin().lock(), io::stdout().lock());
    }
    let mode = match args.as_slice() {
        [] => Mode::Verify,
        [command] if command == "verify-selected-notices" => Mode::VerifySelectedNotices,
        [command] if command == "prepare-native" => Mode::PrepareNative(None),
        [command, directory] if command == "prepare-native" => {
            Mode::PrepareNative(Some(notice_directory(directory)?))
        }
        [command] if command == "resolve-git-checkouts" => Mode::ResolveGitCheckouts,
        [command, directory] if command == "capture" => Mode::Capture(notice_directory(directory)?),
        [command] if command == "snapshot" => Mode::Snapshot(None),
        [command, directory] if command == "snapshot" => {
            Mode::Snapshot(Some(notice_directory(directory)?))
        }
        _ => {
            return Err(
                concat!(
                    "Usage: sdk-cargo-registry ",
                    "[verify-selected-notices | resolve-git-checkouts | capture notice-directory | ",
                    "snapshot [notice-directory] | ",
                    "prepare-native [notice-directory]] < request.json\n",
                    "       sdk-cargo-registry verify-inherited-notice revision upstream upstream-revision notice-directory\n",
                    "       sdk-cargo-registry windows-rust < requests.jsonl",
                )
                    .into(),
            );
        }
    };
    let mut input = Vec::new();
    io::stdin().lock().read_to_end(&mut input)?;
    let mut stdout = io::stdout().lock();
    let cwd = env::current_dir()?;
    if matches!(mode, Mode::ResolveGitCheckouts) {
        serde_json::to_writer(&mut stdout, &resolve_git_checkouts(&cwd, &input)?)?;
        writeln!(stdout)?;
        return Ok(());
    }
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
    if env::args_os().skip(1).eq(["installed-consumer"]) {
        let result = (|| -> Result<()> {
            let mut input = Vec::new();
            io::stdin().lock().read_to_end(&mut input)?;
            let mut stdout = io::stdout().lock();
            stdout.write_all(&installed_consumer(&input)?)?;
            Ok(())
        })();
        if let Err(error) = result {
            eprintln!("{error}");
            return ExitCode::from(2);
        }
        return ExitCode::SUCCESS;
    }
    if let Err(error) = run() {
        eprintln!("Registry notices: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
