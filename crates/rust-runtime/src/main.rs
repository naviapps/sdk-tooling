use sdk_rust_runtime::{LIBRARY_NOTICE, Result, read_compiler, read_retained_in, retain_notices};
use serde_json::json;
use std::{env, ffi::OsStr, io, path::Path, process::ExitCode};

fn run() -> Result<()> {
    let arguments = env::args_os().skip(1).collect::<Vec<_>>();
    let root = env::current_dir()?;
    match arguments.as_slice() {
        [command, directory, source] if command == "retain" => {
            let source = (source != "--verify").then(|| Path::new(source));
            retain_notices(&root, Path::new(directory), source)
        }
        [directory, rustc] => capture(&root, Path::new(directory), rustc),
        _ => Err("Usage: sdk-rust-runtime <relative-notice-directory> <rustc> | retain <relative-notice-directory> <verified-source|--verify>".into()),
    }
}

fn capture(root: &Path, directory: &Path, rustc: &OsStr) -> Result<()> {
    let mut retained = read_retained_in(root, directory)?;
    let compiler = read_compiler(root, &retained, rustc)?;
    retained
        .files
        .insert(LIBRARY_NOTICE.into(), compiler.library_notice);
    let files = retained
        .files
        .into_iter()
        .map(|(name, bytes)| (name, serde_json::Value::String(hex::encode(bytes))))
        .collect::<serde_json::Map<_, _>>();
    serde_json::to_writer(
        io::stdout().lock(),
        &json!({
            "files": files,
            "compiler": {
                "banner": compiler.banner,
                "version": retained.version,
                "revision": compiler.revision,
                "sysroot": compiler.sysroot,
                "report": compiler.report,
            },
        }),
    )?;
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
