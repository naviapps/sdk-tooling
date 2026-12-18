use super::{AdmittedPlan, Fixtures, inputs::FixtureInventory};
use crate::Result;
use serde::Serialize;
use std::{
    fs,
    path::{Path, PathBuf},
};

const MSIX_TIMEOUT_SECONDS: u64 = 180;

#[derive(Serialize)]
#[serde(untagged)]
enum Argument {
    Literal(String),
    Path { path: PathBuf },
}

impl From<&str> for Argument {
    fn from(value: &str) -> Self {
        Self::Literal(value.into())
    }
}

impl From<&Path> for Argument {
    fn from(path: &Path) -> Self {
        Self::Path { path: path.into() }
    }
}

#[derive(Serialize)]
pub(super) struct Command {
    argv: Vec<Argument>,
    cwd: PathBuf,
    artifacts_dir: Option<PathBuf>,
    timeout: Option<u64>,
}

impl Command {
    fn new(program: &Path, cwd: &Path) -> Self {
        Self {
            argv: vec![program.into()],
            cwd: cwd.into(),
            artifacts_dir: None,
            timeout: None,
        }
    }
}

pub(super) fn fixture(
    admitted: &AdmittedPlan,
    inventory: &FixtureInventory,
    index: usize,
    output: Option<&Path>,
) -> Result<Option<Command>> {
    let fixtures = &admitted.plan.fixtures;
    let requires_output = matches!(
        fixtures,
        Fixtures::Pair {
            desktop_report: true,
            ..
        }
    );
    if requires_output != output.is_some() {
        return Err("Windows Rust fixture evidence must match the admitted plan".into());
    }
    let command = match (fixtures, index) {
        (Fixtures::Single { .. }, 0) => Command::new(&inventory.paths[0], &inventory.directory),
        (
            Fixtures::Single {
                packaged_desktop: Some(true),
                ..
            },
            1,
        ) => {
            let work = admitted.workspace.join("msix");
            fs::create_dir(&work)?;
            let mut command = Command::new(&inventory.paths[0], &work);
            command.argv.push("--verify-msix".into());
            command.timeout = Some(MSIX_TIMEOUT_SECONDS);
            command
        }
        (Fixtures::Pair { execute: true, .. }, 0) => {
            let cwd = if output.is_some() {
                &inventory.directory
            } else {
                &admitted.root
            };
            let mut command = Command::new(&inventory.paths[0], cwd);
            command.argv.push(inventory.paths[1].as_path().into());
            if let Some(output) = output {
                command.argv.push(output.join("desktop").as_path().into());
                command.artifacts_dir = Some(output.into());
            }
            command
        }
        (Fixtures::Probes { run }, index) => {
            let Some(probe) = run.get(index) else {
                return Ok(None);
            };
            let mut command = Command::new(&inventory.paths[index], &admitted.root);
            command.argv.extend(
                probe
                    .arguments
                    .iter()
                    .map(|argument| argument.as_str().into()),
            );
            command
        }
        _ => return Ok(None),
    };
    Ok(Some(command))
}
