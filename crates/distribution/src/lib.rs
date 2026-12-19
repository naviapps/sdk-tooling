//! Read SDK distribution plans and execute their commands without a shell.

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs;
use std::io::{self, Write};
use std::path::Path;
use std::process::Command;
use toml::{Table, Value};
use unicode_general_category::get_general_category;

mod hosted;
#[path = "../../sdk_manifest.rs"]
mod sdk_manifest;
#[path = "../../temp_workspace.rs"]
mod temp_workspace;
pub use hosted::{HostedArguments, HostedPlanArguments};
use sdk_manifest::MANIFEST;

pub type Error = Box<dyn std::error::Error>;
type Plan = BTreeMap<String, Vec<Vec<String>>>;

pub const PLATFORMS: [&str; 3] = ["macos", "windows", "linux"];

/// Read and print the declared command plan from an SDK checkout.
pub fn plan(root: &Path) -> Result<(), Error> {
    let mut output = io::stdout().lock();
    serde_json::to_writer_pretty(&mut output, &load_plan(root)?)?;
    writeln!(output)?;
    Ok(())
}

/// Run a native SDK command plan using the same producer binary for tooling commands.
pub fn check_native(root: &Path, platform: Option<&str>) -> Result<(), Error> {
    let root = root.canonicalize()?;
    let plan = load_plan(&root)?;
    let scratch = tempfile::Builder::new()
        .prefix("sdk-distribution-")
        .tempdir()?;
    let executable = std::env::current_exe()?.canonicalize()?;
    if scratch.path().canonicalize()?.starts_with(&root) {
        return Err("Distribution requires temporary storage outside the SDK checkout".into());
    }
    let result = check(
        &plan,
        &root,
        platform.unwrap_or(std::env::consts::OS),
        scratch.path(),
        &executable,
    );
    let cleanup = temp_workspace::close(scratch);
    match (result, cleanup) {
        (Err(error), Err(cleanup)) => {
            Err(format!("{error}; could not remove distribution workspace: {cleanup}").into())
        }
        (Err(error), Ok(())) => Err(error),
        (Ok(()), cleanup) => Ok(cleanup?),
    }
}

/// Admit a pinned SDK checkout and dispatch its distribution command.
pub fn run_hosted(arguments: HostedArguments, root: &Path) -> Result<(), Error> {
    hosted::run(arguments, root)
}

/// Admit SDK revisions and emit their hosted platform matrix.
pub fn run_hosted_plan(arguments: HostedPlanArguments) -> Result<(), Error> {
    hosted::plan_batch(arguments)
}

fn load_plan(root: &Path) -> Result<Plan, Error> {
    parse_plan(&load_document(root)?)
}

fn load_document(root: &Path) -> Result<Table, Error> {
    let root = root.canonicalize()?;
    let manifest = root.join(MANIFEST);
    let ordinary = manifest.is_file()
        && fs::symlink_metadata(&manifest)?.is_file()
        && manifest.canonicalize()? == manifest;
    if !ordinary {
        return Err(format!("Expected an ordinary {MANIFEST} at {}", root.display()).into());
    }
    Ok(sdk_manifest::parse(&fs::read_to_string(manifest)?)?)
}

fn parse_plan(data: &Table) -> Result<Plan, Error> {
    let distribution = data
        .get("distribution")
        .and_then(Value::as_table)
        .ok_or(format!("Declare [distribution] in {MANIFEST}"))?;
    if distribution.is_empty()
        || distribution
            .keys()
            .any(|key| !PLATFORMS.contains(&key.as_str()))
    {
        return Err("Declare distribution commands under macos or windows or linux".into());
    }

    distribution
        .iter()
        .map(|(platform, settings)| {
            let settings = settings
                .as_table()
                .filter(|table| table.keys().all(|key| key == "commands"))
                .ok_or_else(|| format!("Declare commands for {platform}"))?;
            let commands = settings
                .get("commands")
                .and_then(Value::as_array)
                .and_then(|commands| commands.iter().map(parse_argv).collect::<Option<Vec<_>>>())
                .filter(|commands| !commands.is_empty())
                .ok_or_else(|| {
                    format!("Distribution commands for {platform} must be nonempty argv arrays")
                })?;
            Ok((platform.clone(), commands))
        })
        .collect()
}

fn parse_argv(value: &Value) -> Option<Vec<String>> {
    let arguments = value.as_array()?;
    let command = arguments.first()?.as_str()?;
    if command.trim().is_empty() {
        return None;
    }
    arguments
        .iter()
        .map(|argument| {
            let argument = argument.as_str()?;
            (!argument.is_empty() && argument.chars().all(printable)).then(|| argument.to_owned())
        })
        .collect()
}

fn printable(character: char) -> bool {
    // A literal ASCII space is printable. Other Unicode separators and "Other" characters aren't.
    character == ' '
        || !get_general_category(character)
            .abbreviation()
            .starts_with(['C', 'Z'])
}

fn check(
    plan: &Plan,
    root: &Path,
    platform: &str,
    temp: &Path,
    executable: &Path,
) -> Result<(), Error> {
    let commands = plan
        .get(platform)
        .ok_or_else(|| format!("No distribution commands declared for {platform}"))?;
    if platform != std::env::consts::OS {
        return Err(format!("The {platform} plan requires a {platform} host").into());
    }
    if commands
        .iter()
        .flatten()
        .any(|argument| argument.contains("{tooling}") || argument.contains("{tooling-rust}"))
    {
        return Err(
            "Use {temp} and remove obsolete Tooling-source placeholders from the distribution plan"
                .into(),
        );
    }
    for declared in commands {
        let argv: Vec<_> = declared
            .iter()
            .map(|argument| expand(argument, temp))
            .collect();
        {
            let mut output = io::stdout().lock();
            write!(output, "[distribution]")?;
            for argument in &argv {
                write!(output, " {}", argument.to_string_lossy())?;
            }
            writeln!(output)?;
            output.flush()?;
        }
        let (program, arguments) = argv.split_first().expect("validated argv");
        let mut command = Command::new(if program == "sdk-tooling" {
            executable.as_os_str()
        } else {
            program
        });
        let status = command.args(arguments).current_dir(root).status()?;
        if !status.success() {
            return Err(format!(
                "Distribution command failed ({status}): {}",
                program.to_string_lossy()
            )
            .into());
        }
    }
    Ok(())
}

fn expand(argument: &str, temp: &Path) -> OsString {
    let mut parts = argument.split("{temp}");
    let mut output = OsString::from(parts.next().unwrap_or_default());
    for part in parts {
        output.push(temp);
        output.push(part);
    }
    output
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_printable_unicode_and_literal_spaces() {
        let source = r#"
            [distribution.linux]
            commands = [["make", " ", " café ", "e\u0301", "日本語"]]
        "#;
        assert_eq!(
            parse_plan(&sdk_manifest::parse(source).unwrap()).unwrap()["linux"][0],
            ["make", " ", " café ", "e\u{0301}", "日本語"]
        );
        for invalid in [
            r#"[" ", "argument"]"#,
            r#"["make", ""]"#,
            r#"["make", "\u00a0"]"#,
            r#"["make", "\u200b"]"#,
            r#"["make", "\uE000"]"#,
        ] {
            let source = format!("[distribution.linux]\ncommands = [{invalid}]");
            assert!(
                parse_plan(&sdk_manifest::parse(&source).unwrap()).is_err(),
                "{invalid}"
            );
        }
    }

    #[test]
    fn expands_only_declared_tokens_and_does_not_reexpand_paths() {
        assert_eq!(
            expand("{temp}/{temp}:{unknown}:$literal", Path::new("work {temp}")),
            "work {temp}/work {temp}:{unknown}:$literal"
        );
    }
}
