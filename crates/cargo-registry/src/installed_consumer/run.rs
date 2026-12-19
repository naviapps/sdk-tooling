use super::{
    Mode, ascii_name, evidence::Evidence, fixture_dependencies, select_executable, verify_lock,
    verify_metadata,
};
use crate::{Result, git_consumer::Delivery};
use std::{
    collections::BTreeMap,
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::Command,
};

pub(super) struct Request {
    pub(super) delivery: Delivery,
    pub(super) cargo: PathBuf,
    pub(super) environment: BTreeMap<String, String>,
    pub(super) platform: Option<String>,
    pub(super) target: Option<String>,
    pub(super) modes: Vec<Selection>,
    pub(super) evidence: Option<PathBuf>,
    pub(super) host: Option<String>,
}

pub(super) struct Selection {
    pub(super) name: String,
    pub(super) features: Vec<String>,
    pub(super) graph: Mode,
}

fn command_output(mut command: Command) -> Result<String> {
    let result = command.output()?;
    if result.status.success() {
        return Ok(normalize_output(String::from_utf8(result.stdout)?));
    }
    eprint!(
        "{}{}",
        String::from_utf8_lossy(&result.stdout),
        String::from_utf8_lossy(&result.stderr)
    );
    Err(format!("Installed Rust consumer command failed ({})", result.status).into())
}

fn normalize_output(output: String) -> String {
    output.replace("\r\n", "\n").replace('\r', "\n")
}

pub(super) fn run_prepared(request: Request, work: &Path, mut output: impl Write) -> Result<()> {
    if request
        .modes
        .iter()
        .any(|mode| !ascii_name(&mode.name, b"-"))
    {
        return Err("Invalid installed Rust consumer mode name".into());
    }
    let mut evidence = Evidence::new(
        request.evidence.as_deref(),
        &request.delivery,
        &request.modes,
    )?;
    let result = run(&request, work, &mut evidence);
    evidence.finish(&result)?;
    result?;
    write!(output, "{}", evidence.output())?;
    writeln!(
        output,
        "Exact SDK Git revision/tree: {} / {}",
        request.delivery.revision,
        request.delivery.tree.as_deref().unwrap_or("")
    )?;
    Ok(())
}

fn run(request: &Request, work: &Path, evidence: &mut Evidence) -> Result<()> {
    let Request {
        delivery,
        cargo,
        environment,
        platform,
        target,
        modes,
        ..
    } = request;
    let mut environment = environment.clone();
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
    if let Some((package, directory)) = &delivery.inherited_notice {
        eprintln!(
            "Inherited Git notice {directory} matches {package} at {}.",
            delivery.dependencies[package].rev
        );
    }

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
        let mut command = command(cargo);
        command.args(["metadata", "--format-version", "1"]);
        if let Some(platform) = platform {
            command.args(["--filter-platform", platform]);
        }
        command
    };
    let default_metadata = if modes.is_empty() {
        Some(command_output(metadata_command())?)
    } else {
        let mut fetch = command(cargo);
        fetch.arg("fetch").args(&target_flags);
        command_output(fetch)?;
        None
    };
    let lock = fs::read_to_string(client.join("Cargo.lock"))?;
    verify_lock(&lock, &delivery.pins)?;

    let roots = [client.clone(), cargo_home];
    let owned = work.join("files");
    fs::create_dir(&owned)?;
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
            command_output(command)?
        };
        let admission = verify_metadata(
            &metadata,
            &roots,
            &delivery.pins,
            selection.map(|mode| &mode.graph),
            target.is_some(),
        )?;
        evidence.resolution(request, mode, &lock, &metadata, &admission)?;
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
        let mut cargo = command(cargo);
        cargo
            .arg(if target.is_some() { "build" } else { "run" })
            .args(["--locked", "--offline"])
            .args(&target_flags)
            .args(&flags);
        let output = if let Some(target) = target {
            let binary = admission
                .binary
                .ok_or("Select the external Rust fixture binary with default-run")?;
            cargo.args([
                "--bin",
                &binary.name,
                "--message-format=json-render-diagnostics",
            ]);
            let messages = command_output(cargo)?;
            let executable = select_executable(&target_directory, target, &binary, &messages)?;
            let mut fixture = command(&executable);
            fixture.arg(&runtime_dir);
            command_output(fixture)?
        } else {
            cargo.arg("--").arg(&runtime_dir);
            command_output(cargo)?
        };
        evidence.runtime(mode, &output)?;
    }
    verify_producer(&delivery.producer_root, Some(&delivery.revision))?;
    Ok(())
}

pub(super) fn verify_producer(root: &Path, revision: Option<&str>) -> Result<String> {
    let head = crate::git_checkout::strict_checkout_revision(root, Path::new("git"))
        .map_err(|_| "The producer source must be a clean committed SDK tree")?;
    if !crate::git_checkout::is_commit_id(&head) {
        return Err("The producer source must be a clean committed SDK tree".into());
    }
    if let Some(revision) = revision {
        if !crate::git_checkout::is_commit_id(revision) {
            return Err("Provide a full 40-character SDK commit ID".into());
        }
        if head != revision {
            return Err("The producer source HEAD must equal the requested SDK revision".into());
        }
    }
    Ok(head)
}
