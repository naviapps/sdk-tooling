//! Developer commands for a Rust SDK checkout.

use clap::{Args, Parser, Subcommand};
use std::{
    env,
    ffi::OsString,
    path::{Path, PathBuf},
    process::ExitCode,
};

type Error = Box<dyn std::error::Error>;

#[derive(Parser)]
#[command(version, about = "Check and distribute Rust SDKs")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Check or format first-party source without building the product.
    #[command(disable_help_flag = true)]
    Quality(Forwarded),
    /// Inspect or run a repository's distribution plan.
    Distribution {
        #[command(subcommand)]
        operation: Distribution,
    },
    /// Check an external Rust client from Git.
    #[command(disable_help_flag = true)]
    RustConsumers(Forwarded),
    /// Run declared Rust SDK acceptance on Windows x64.
    WindowsRust {
        /// Run the optional owned fixture.
        #[arg(long)]
        desktop: bool,
        /// Run the optional MSIX fixture.
        #[arg(long)]
        packaged_desktop: bool,
        /// Check a captured workspace without the independent Git consumer.
        #[arg(long)]
        workspace_only: bool,
    },
    /// Verify the original notices for selected Cargo dependencies.
    RegistryNotices {
        /// Workspace package name.
        #[arg(long = "package", required = true)]
        packages: Vec<String>,
        /// Rust target triple.
        #[arg(long = "target", required = true)]
        targets: Vec<String>,
    },
    /// Remove declared local SDK build directories.
    Clean {
        #[arg(required = true)]
        paths: Vec<OsString>,
    },
    /// Run distribution checks for a verified SDK revision on hosted runners.
    Hosted {
        #[arg(long)]
        root: Option<PathBuf>,
        #[command(flatten)]
        arguments: sdk_distribution::HostedArguments,
    },
    /// Plan hosted distribution checks for one or more verified SDK revisions.
    HostedPlan(sdk_distribution::HostedPlanArguments),
}

#[derive(Args)]
struct Forwarded {
    #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
    arguments: Vec<OsString>,
}

#[derive(Subcommand)]
enum Distribution {
    /// Read and print the commands as JSON.
    Plan {
        #[arg(long)]
        root: Option<PathBuf>,
    },
    /// Execute the current host's declared commands.
    Check {
        #[arg(long)]
        root: Option<PathBuf>,
        #[arg(long, value_parser = sdk_distribution::PLATFORMS)]
        platform: Option<String>,
    },
}

fn sdk_root(root: Option<PathBuf>) -> Result<PathBuf, Error> {
    Ok(root.map_or_else(env::current_dir, Ok)?.canonicalize()?)
}

fn clean(root: &Path, paths: Vec<OsString>) -> Result<(), Error> {
    #[cfg(windows)]
    {
        let executable = env::current_exe()?.canonicalize()?;
        if paths
            .iter()
            .any(|path| executable.starts_with(root.join(path)))
        {
            return Err("Use cargo clean or an installed SDK Tooling binary to remove its own build directory".into());
        }
    }
    sdk_cargo_registry::clean_builds(root, &paths).map_err(|error| error as Error)?;
    Ok(())
}

fn run(command: Command) -> Result<ExitCode, Error> {
    match command {
        Command::Quality(forwarded) => {
            let arguments =
                std::iter::once(OsString::from("sdk-tooling quality")).chain(forwarded.arguments);
            return Ok(sdk_quality::run_from(
                sdk_quality::Policy::default(),
                arguments,
            ));
        }
        Command::Distribution { operation } => match operation {
            Distribution::Plan { root } => sdk_distribution::plan(&sdk_root(root)?)?,
            Distribution::Check { root, platform } => {
                sdk_distribution::check_native(&sdk_root(root)?, platform.as_deref())?;
            }
        },
        Command::RustConsumers(forwarded) => {
            sdk_cargo_registry::installed_consumer_cli(forwarded.arguments)
                .map_err(|error| error as Error)?;
        }
        Command::WindowsRust {
            desktop,
            packaged_desktop,
            workspace_only,
        } => {
            let options: Vec<_> = [
                (desktop, "--desktop"),
                (packaged_desktop, "--packaged-desktop"),
                (workspace_only, "--workspace-only"),
            ]
            .into_iter()
            .filter(|(enabled, _)| *enabled)
            .map(|(_, option)| OsString::from(option))
            .collect();
            sdk_cargo_registry::check_windows_rust(&sdk_root(None)?, &options)
                .map_err(|error| error as Error)?;
        }
        Command::RegistryNotices { packages, targets } => {
            sdk_cargo_registry::verify_registry_notices(&sdk_root(None)?, packages, targets)
                .map_err(|error| error as Error)?;
            println!("Verified registry dependency notices against the locked Cargo archives.");
        }
        Command::Clean { paths } => clean(&sdk_root(None)?, paths)?,
        Command::Hosted { root, arguments } => {
            sdk_distribution::run_hosted(arguments, &sdk_root(root)?)?;
        }
        Command::HostedPlan(arguments) => sdk_distribution::run_hosted_plan(arguments)?,
    }
    Ok(ExitCode::SUCCESS)
}

fn main() -> ExitCode {
    match run(Cli::parse().command) {
        Ok(code) => code,
        Err(error) => {
            eprintln!("sdk-tooling: {error}");
            ExitCode::FAILURE
        }
    }
}
