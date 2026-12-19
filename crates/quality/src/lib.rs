//! Source formatting and static checks with the repository's declared tools.

mod checks;
#[path = "../../pinned_tools.rs"]
mod pinned_tools;
mod source;
mod tools;

use clap::{Parser, ValueEnum};
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

pub(crate) type Error = Box<dyn std::error::Error>;

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
enum Operation {
    Check,
    Format,
    CheckWorkflows,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
enum Language {
    Python,
    Swift,
    Rust,
    Shell,
    Data,
}

impl Language {
    const ALL: &[Self] = &[
        Self::Python,
        Self::Swift,
        Self::Rust,
        Self::Shell,
        Self::Data,
    ];
}

/// Selects how the repository's developer tools are located.
#[derive(Clone, Copy)]
pub enum ToolSource {
    /// Find commands on PATH and verify their versions against mise.toml.
    Path,
    /// Ask mise for the locally installed command from the active configuration.
    Mise,
}

/// Selects the workflow linter and the inputs it supports.
#[derive(Clone, Copy)]
pub enum WorkflowLinter {
    /// Check workflows and composite actions with Jactionlint.
    Jactionlint,
    /// Check top-level workflows with Actionlint.
    Actionlint,
}

/// Local repository choices shared by the command-line driver and applications.
#[derive(Clone, Copy)]
pub struct Policy {
    pub tools: ToolSource,
    pub workflows: WorkflowLinter,
    pub include_data: fn(&Path) -> bool,
    pub git_only: bool,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            tools: ToolSource::Path,
            workflows: WorkflowLinter::Jactionlint,
            include_data: |_| true,
            git_only: false,
        }
    }
}

#[derive(Parser)]
#[command(
    version,
    about = "Check or format first-party source without building the product"
)]
struct Arguments {
    operation: Operation,

    #[arg(long)]
    root: Option<PathBuf>,

    #[arg(long = "language", value_enum)]
    languages: Vec<Language>,

    /// Leave Rust formatting to the caller's source check; still check dependencies.
    #[arg(long)]
    skip_rust_format: bool,
}

/// Parses the command line and executes the selected checks.
pub fn run(policy: Policy) -> ExitCode {
    run_from(policy, std::env::args_os())
}

/// Execute the quality command from an enclosing CLI's arguments.
pub fn run_from(policy: Policy, arguments: impl IntoIterator<Item = OsString>) -> ExitCode {
    match execute(Arguments::parse_from(arguments), policy) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("sdk-quality: {error}");
            ExitCode::FAILURE
        }
    }
}

fn execute(arguments: Arguments, policy: Policy) -> Result<(), Error> {
    if arguments.operation == Operation::CheckWorkflows && !arguments.languages.is_empty() {
        return Err("--language is available for check and format".into());
    }
    if arguments.skip_rust_format && arguments.operation != Operation::Check {
        return Err("--skip-rust-format is available for check".into());
    }
    let root = match arguments.root {
        Some(root) => root,
        None => std::env::current_dir()?,
    }
    .canonicalize()?;
    let files = if arguments.operation == Operation::CheckWorkflows
        && matches!(policy.workflows, WorkflowLinter::Actionlint)
    {
        Vec::new()
    } else {
        source::files(&root, policy.git_only)?
    };
    let languages = if arguments.languages.is_empty() {
        Language::ALL
    } else {
        &arguments.languages
    };
    checks::check(
        &root,
        &files,
        arguments.operation,
        languages,
        arguments.skip_rust_format,
        policy,
    )
}
