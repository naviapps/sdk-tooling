use sdk_rust_runtime::{LIBRARY_NOTICE, Result, read_compiler, read_retained_in};
use serde_json::json;
use std::{env, io, path::Path, process::ExitCode};

fn capture() -> Result<()> {
    let arguments = env::args_os().skip(1).collect::<Vec<_>>();
    let [directory, rustc] = arguments.as_slice() else {
        return Err("Usage: sdk-rust-runtime <relative-notice-directory> <rustc>".into());
    };
    let root = env::current_dir()?;
    let mut retained = read_retained_in(&root, Path::new(directory))?;
    let compiler = read_compiler(&root, &retained, rustc)?;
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
    match capture() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
