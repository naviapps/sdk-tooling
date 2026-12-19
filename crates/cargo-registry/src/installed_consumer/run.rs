use super::{
    Mode, ascii_name, fixture_dependencies, select_executable, verify_lock, verify_metadata,
};
use crate::{Result, git_consumer::Delivery};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    env, fs,
    io::{BufRead, Write},
    path::{Path, PathBuf},
    process::Command,
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    delivery: Delivery,
    cargo: PathBuf,
    environment: BTreeMap<String, String>,
    platform: Option<String>,
    target: Option<String>,
    modes: Vec<Selection>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Selection {
    name: String,
    features: Vec<String>,
    graph: Mode,
}

#[derive(Serialize)]
#[serde(tag = "event", rename_all = "kebab-case")]
enum Progress<'a> {
    Prepared,
    Resolved {
        mode: Option<&'a str>,
        lock: Option<&'a str>,
        metadata: &'a str,
        package_count: usize,
        normal_dependencies: Option<&'a [String]>,
    },
    Runtime {
        mode: Option<&'a str>,
        output: &'a str,
    },
    CommandFailed {
        command: Vec<String>,
        returncode: i32,
        stdout: String,
        stderr: String,
    },
    Complete,
}

struct ProgressStream<R, W> {
    input: R,
    output: W,
}

impl<R: BufRead, W: Write> ProgressStream<R, W> {
    fn send(&mut self, progress: Progress<'_>) -> Result<()> {
        serde_json::to_writer(&mut self.output, &progress)?;
        writeln!(self.output)?;
        self.output.flush()?;
        Ok(())
    }

    fn checkpoint(&mut self, progress: Progress<'_>) -> Result<()> {
        self.send(progress)?;
        let mut ack = String::new();
        self.input.read_line(&mut ack)?;
        if ack != "ok\n" {
            return Err("The installed consumer evidence was not retained".into());
        }
        Ok(())
    }

    fn command(&mut self, mut command: Command) -> Result<String> {
        let result = command.output()?;
        if result.status.success() {
            return Ok(normalize_output(String::from_utf8(result.stdout)?));
        }
        #[cfg(unix)]
        use std::os::unix::process::ExitStatusExt as _;
        #[cfg(unix)]
        let returncode = result
            .status
            .code()
            .or_else(|| result.status.signal().map(|n| -n));
        #[cfg(not(unix))]
        let returncode = result.status.code();
        self.send(Progress::CommandFailed {
            command: std::iter::once(command.get_program())
                .chain(command.get_args())
                .map(|arg| arg.to_string_lossy().into_owned())
                .collect(),
            returncode: returncode.unwrap_or(1),
            stdout: normalize_output(String::from_utf8_lossy(&result.stdout).into_owned()),
            stderr: normalize_output(String::from_utf8_lossy(&result.stderr).into_owned()),
        })?;
        Err(format!("Installed Rust consumer command failed ({})", result.status).into())
    }
}

fn normalize_output(output: String) -> String {
    output.replace("\r\n", "\n").replace('\r', "\n")
}

/// Deliver, resolve, admit and execute an installed consumer in one session.
pub fn run_installed_consumer<R: BufRead, W: Write>(mut input: R, output: W) -> Result<()> {
    let mut message = String::new();
    input.read_line(&mut message)?;
    let request: Request = serde_json::from_str(&message)
        .map_err(|_| "Invalid installed Rust consumer run request")?;
    let mut stream = ProgressStream { input, output };
    run(request, &env::current_dir()?, &mut stream)?;
    stream.send(Progress::Complete)
}

fn run(
    request: Request,
    work: &Path,
    stream: &mut ProgressStream<impl BufRead, impl Write>,
) -> Result<()> {
    let Request {
        delivery,
        cargo,
        mut environment,
        platform,
        target,
        modes,
    } = request;
    if modes.iter().any(|mode| !ascii_name(&mode.name, b"-")) {
        return Err("Invalid installed Rust consumer mode name".into());
    }

    let cargo_home = work.join("cargo-home");
    let target_directory = work.join("target");
    fs::create_dir(&cargo_home)?;
    environment.extend([
        (
            "CARGO_HOME".into(),
            cargo_home.to_str().ok_or("Invalid Cargo home path")?.into(),
        ),
        (
            "CARGO_TARGET_DIR".into(),
            target_directory
                .to_str()
                .ok_or("Invalid Cargo target path")?
                .into(),
        ),
        ("CARGO_NET_GIT_FETCH_WITH_CLI".into(), "true".into()),
    ]);
    let client = work.join("client");
    let manifest_path = client.join("Cargo.toml");
    let manifest = fs::read_to_string(&manifest_path)?;
    let dependencies = fixture_dependencies(&delivery.pins, &delivery.optional)?;
    delivery.prepare(work)?;
    fs::write(manifest_path, format!("{manifest}\n\n{dependencies}"))?;
    stream.checkpoint(Progress::Prepared)?;

    let command = |program: &Path| {
        let mut command = Command::new(program);
        command.current_dir(&client).env_clear().envs(&environment);
        command
    };
    let target_flags: Vec<_> = target
        .as_deref()
        .into_iter()
        .flat_map(|target| ["--target", target])
        .collect();
    let metadata_command = || {
        let mut command = command(&cargo);
        command.args(["metadata", "--format-version", "1"]);
        if let Some(platform) = &platform {
            command.args(["--filter-platform", platform]);
        }
        command
    };
    let default_metadata = if modes.is_empty() {
        Some(stream.command(metadata_command())?)
    } else {
        let mut fetch = command(&cargo);
        fetch.arg("fetch").args(&target_flags);
        stream.command(fetch)?;
        None
    };
    let lock = fs::read_to_string(client.join("Cargo.lock"))?;
    verify_lock(&lock, &delivery.pins)?;

    let roots = [client.clone(), cargo_home];
    let owned = work.join("files");
    fs::create_dir(&owned)?;
    let mut first = true;
    let default_mode = modes.is_empty().then_some(None);
    for selection in modes.iter().map(Some).chain(default_mode) {
        let mode = selection.map(|selection| selection.name.as_str());
        let mut flags = Vec::new();
        if let Some(selection) = selection {
            flags.push("--no-default-features".to_owned());
            if !selection.features.is_empty() {
                flags.extend(["--features".into(), selection.features.join(",")]);
            }
        }
        let metadata = if let Some(metadata) = &default_metadata {
            metadata.clone()
        } else {
            let mut command = metadata_command();
            command.args(["--locked", "--offline"]).args(&flags);
            stream.command(command)?
        };
        let admission = verify_metadata(
            &metadata,
            &roots,
            &delivery.pins,
            selection.map(|mode| &mode.graph),
            target.is_some(),
        )?;
        stream.checkpoint(Progress::Resolved {
            mode,
            lock: first.then_some(&lock),
            metadata: &metadata,
            package_count: admission.package_count,
            normal_dependencies: admission.normal_dependencies.as_deref(),
        })?;
        first = false;
        if let Some(error) = admission.graph_error {
            return Err(error.into());
        }

        let runtime_dir = if let Some(mode) = mode {
            let path = owned.join(mode);
            fs::create_dir(&path)?;
            path
        } else {
            owned.clone()
        };
        let mut cargo = command(&cargo);
        cargo
            .arg(if target.is_some() { "build" } else { "run" })
            .args(["--locked", "--offline"])
            .args(&target_flags)
            .args(&flags);
        let output = if let Some(target) = &target {
            let binary = admission
                .binary
                .ok_or("Select the external Rust fixture binary with default-run")?;
            cargo.args([
                "--bin",
                &binary.name,
                "--message-format=json-render-diagnostics",
            ]);
            let messages = stream.command(cargo)?;
            let executable = select_executable(&target_directory, target, &binary, &messages)?;
            let mut fixture = command(&executable);
            fixture.arg(&runtime_dir);
            stream.command(fixture)?
        } else {
            cargo.arg("--").arg(&runtime_dir);
            stream.command(cargo)?
        };
        stream.checkpoint(Progress::Runtime {
            mode,
            output: &output,
        })?;
    }
    Ok(())
}
