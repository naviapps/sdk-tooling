use crate::tools::Tools;
use crate::{Error, Language, Operation, Policy, WorkflowLinter};
use std::ffi::{OsStr, OsString};
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::Command;

const DPRINT_CONFIGS: [&str; 6] = [
    "dprint.json",
    "dprint.jsonc",
    ".dprint.json",
    ".dprint.jsonc",
    ".config/dprint.json",
    ".config/dprint.jsonc",
];
const DPRINT_POLICY: &[u8] = include_bytes!("../../../.dprint.json");
const SWIFTLINT_POLICY: &[u8] = include_bytes!("../../../.swiftlint.yml");
const WORKFLOW_DIRECTORY: &str = ".github/workflows";
const NULL_DEVICE: &str = if cfg!(windows) { "nul" } else { "/dev/null" };

pub(crate) fn check(
    root: &Path,
    files: &[String],
    operation: Operation,
    languages: &[Language],
    policy: Policy,
) -> Result<(), Error> {
    let mut tools = Tools::new(root, policy.tools);
    if operation == Operation::CheckWorkflows {
        return check_workflows(root, files, policy.workflows, &mut tools);
    }

    let write = operation == Operation::Format;
    if languages.contains(&Language::Python) {
        check_python(root, &paths_with_extension(files, "py"), write, &mut tools)?;
    }
    let data = if languages.contains(&Language::Data) {
        data_paths(files, policy.include_data)
    } else {
        Vec::new()
    };
    let shell = if !cfg!(windows) && languages.contains(&Language::Shell) {
        paths_with_extension(files, "sh")
    } else {
        Vec::new()
    };
    if !data.is_empty() || !shell.is_empty() {
        format_with_dprint(
            root,
            files,
            &data,
            &shell,
            write,
            policy.workflows,
            &mut tools,
        )?;
    }
    if !write && !shell.is_empty() {
        for path in &shell {
            run(
                root,
                Command::new("bash").arg("-n").arg(file_argument(path)),
            )?;
        }
        run(
            root,
            Command::new(tools.require("shellcheck", "shellcheck")?).args(file_arguments(&shell)),
        )?;
    }
    if cfg!(target_os = "macos") && languages.contains(&Language::Swift) {
        check_swift(
            root,
            &paths_with_extension(files, "swift"),
            write,
            policy.workflows,
            &mut tools,
        )?;
    }
    if languages.contains(&Language::Rust) {
        check_rust(root, write, &mut tools)?;
    }
    if !write && languages.contains(&Language::Data) {
        check_workflows(root, files, policy.workflows, &mut tools)?;
    }
    Ok(())
}

fn paths_with_extension<'a>(files: &'a [String], extension: &str) -> Vec<&'a str> {
    files
        .iter()
        .map(String::as_str)
        .filter(|name| Path::new(name).extension() == Some(OsStr::new(extension)))
        .collect()
}

fn data_paths(files: &[String], include: fn(&Path) -> bool) -> Vec<&str> {
    files
        .iter()
        .map(String::as_str)
        .filter(|name| {
            let path = Path::new(name);
            if !matches!(
                path.extension().and_then(OsStr::to_str),
                Some("json" | "jsonc" | "toml" | "yml" | "yaml" | "md")
            ) {
                return false;
            }
            let filename = path
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_uppercase();
            !filename.starts_with("CHANGELOG") && !filename.starts_with("HISTORY") && include(path)
        })
        .collect()
}

fn file_argument(path: &str) -> String {
    format!("./{path}")
}

fn file_arguments<'a>(paths: &'a [&str]) -> impl Iterator<Item = String> + 'a {
    paths.iter().map(|path| file_argument(path))
}

fn dprint_file_argument(path: &str) -> Result<String, Error> {
    if path.contains('\\') {
        return Err(format!("Dprint cannot select a literal backslash in path {path:?}").into());
    }
    // Dprint treats positional filenames as glob patterns.
    let mut argument = String::from("./");
    for character in path.chars() {
        if matches!(character, '*' | '?' | '[' | ']' | '{' | '}') {
            argument.push('[');
            argument.push(character);
            argument.push(']');
        } else {
            argument.push(character);
        }
    }
    Ok(argument)
}

fn selected_policy<'a>(files: &[String], filenames: &'a [&str]) -> Option<&'a Path> {
    filenames
        .iter()
        .find(|filename| files.iter().any(|name| name == **filename))
        .map(Path::new)
}

enum Configuration {
    Local(PathBuf),
    Bundled {
        path: PathBuf,
        _directory: tempfile::TempDir,
    },
}

impl Configuration {
    fn bundled(filename: &str, bytes: &[u8]) -> Result<Self, Error> {
        let directory = tempfile::tempdir()?;
        let path = directory.path().join(filename);
        fs::write(&path, bytes)?;
        Ok(Self::Bundled {
            path,
            _directory: directory,
        })
    }

    fn path(&self) -> &Path {
        match self {
            Self::Local(path) | Self::Bundled { path, .. } => path,
        }
    }
}

fn check_python(
    root: &Path,
    paths: &[&str],
    write: bool,
    tools: &mut Tools<'_>,
) -> Result<(), Error> {
    if paths.is_empty() {
        return Ok(());
    }
    let executable = tools.require("ruff", "ruff")?;
    let mut format = Command::new(&executable);
    format.arg("format");
    if !write {
        run(
            root,
            Command::new(&executable)
                .arg("check")
                .args(file_arguments(paths)),
        )?;
        format.arg("--check");
    }
    run(root, format.args(file_arguments(paths)))
}

fn format_with_dprint(
    root: &Path,
    files: &[String],
    data: &[&str],
    shell: &[&str],
    write: bool,
    workflows: WorkflowLinter,
    tools: &mut Tools<'_>,
) -> Result<(), Error> {
    let (local, first, second) = match workflows {
        WorkflowLinter::Actionlint => (Some(Path::new(".dprint.json")), shell, data),
        WorkflowLinter::Jactionlint => match selected_policy(files, &DPRINT_CONFIGS) {
            Some(path) => (Some(path), data, shell),
            None if !data.is_empty()
                && root.join("mise.toml").is_file()
                && tools.has_pin("dprint")? =>
            {
                (None, data, &[][..])
            }
            None => return Ok(()),
        },
    };
    let arguments = first
        .iter()
        .chain(second)
        .map(|path| dprint_file_argument(path))
        .collect::<Result<Vec<_>, _>>()?;

    let mut command = Command::new(tools.require("dprint", "dprint")?);
    let configuration = match local {
        Some(path) => Configuration::Local(path.to_owned()),
        None => Configuration::bundled("dprint.json", DPRINT_POLICY)?,
    };
    command
        .arg(if write { "fmt" } else { "check" })
        .arg("--config")
        .arg(configuration.path());
    if local.is_none() {
        command.arg("--config-discovery=false");
    }
    run(root, command.args(arguments))
}

fn check_swift(
    root: &Path,
    paths: &[&str],
    write: bool,
    workflows: WorkflowLinter,
    tools: &mut Tools<'_>,
) -> Result<(), Error> {
    if paths.is_empty() {
        return Ok(());
    }
    let mut format = Command::new("xcrun");
    format.arg("swift-format");
    if write {
        format.args(["format", "--in-place"]);
    } else {
        format.args(["lint", "--strict"]);
    }
    run(root, format.arg("--parallel").args(file_arguments(paths)))?;
    if write {
        return Ok(());
    }

    let explicit = root.join(".swiftlint.yml");
    let configuration = match workflows {
        WorkflowLinter::Actionlint => Configuration::Local(PathBuf::from(".swiftlint.yml")),
        WorkflowLinter::Jactionlint if explicit.is_file() => Configuration::Local(explicit),
        WorkflowLinter::Jactionlint => Configuration::bundled("swiftlint.yml", SWIFTLINT_POLICY)?,
    };
    let mut lint = Command::new(tools.require("swiftlint", "swiftlint")?);
    lint.args([
        "lint",
        "--strict",
        "--quiet",
        "--disable-sourcekit",
        "--config",
    ])
    .arg(configuration.path())
    .arg("--use-script-input-files")
    .env("SCRIPT_INPUT_FILE_COUNT", paths.len().to_string());
    for (index, path) in paths.iter().enumerate() {
        lint.env(format!("SCRIPT_INPUT_FILE_{index}"), root.join(path));
    }
    run(root, &mut lint)
}

fn check_rust(root: &Path, write: bool, tools: &mut Tools<'_>) -> Result<(), Error> {
    let manifest = root.join("Cargo.toml");
    if !manifest.is_file() {
        return Ok(());
    }
    let web_manifest = root.join("bindings/web/rust/Cargo.toml");
    let manifests = [manifest.as_path()]
        .into_iter()
        .chain(web_manifest.is_file().then_some(web_manifest.as_path()));
    for manifest in manifests {
        let mut command = Command::new("cargo");
        command
            .args(["fmt", "--manifest-path"])
            .arg(manifest)
            .arg("--all");
        if !write {
            command.args(["--", "--check"]);
        }
        run(root, &mut command)?;
    }
    if !write {
        run(
            root,
            Command::new(tools.require("cargo-machete", "github:bnjbvr/cargo-machete")?).arg(root),
        )?;
    }
    Ok(())
}

fn sdk_workflow_paths(files: &[String]) -> Vec<&str> {
    files
        .iter()
        .map(String::as_str)
        .filter(|name| {
            let path = Path::new(name);
            (name.starts_with(".github/workflows/")
                && matches!(
                    path.extension().and_then(OsStr::to_str),
                    Some("yml" | "yaml")
                ))
                || (name.starts_with(".github/actions/")
                    && matches!(
                        path.file_name().and_then(OsStr::to_str),
                        Some("action.yml" | "action.yaml")
                    ))
        })
        .collect()
}

fn app_workflow_paths(root: &Path) -> Result<Vec<PathBuf>, Error> {
    let directory = Path::new(WORKFLOW_DIRECTORY);
    let entries = match fs::read_dir(root.join(directory)) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(error.into()),
    };
    let mut yml = Vec::new();
    let mut yaml = Vec::new();
    for entry in entries {
        let name = entry?.file_name();
        if name.as_encoded_bytes().starts_with(b".") {
            continue;
        }
        let name = Path::new(&name);
        match name.extension().and_then(OsStr::to_str) {
            Some("yml") => yml.push(directory.join(name)),
            Some("yaml") => yaml.push(directory.join(name)),
            _ => {}
        }
    }
    yml.sort_unstable();
    yaml.sort_unstable();
    yml.extend(yaml);
    Ok(yml)
}

fn check_workflows(
    root: &Path,
    files: &[String],
    linter: WorkflowLinter,
    tools: &mut Tools<'_>,
) -> Result<(), Error> {
    match linter {
        WorkflowLinter::Jactionlint => {
            let definitions = sdk_workflow_paths(files);
            if definitions.is_empty() {
                return Ok(());
            }
            let configuration = selected_policy(
                files,
                &[".github/jactionlint.yaml", ".github/jactionlint.yml"],
            )
            .map_or_else(|| PathBuf::from(NULL_DEVICE), |path| root.join(path));
            let mut command = Command::new(tools.require("jactionlint", "jactionlint")?);
            command
                .args(["--profile=correctness", "--no-online", "--config-file"])
                .arg(configuration);
            for name in ["shellcheck", "ruff"] {
                let mut argument = OsString::from(format!("--{name}="));
                if tools.is_current_platform(name)? {
                    argument.push(tools.require(name, name)?);
                }
                command.arg(argument);
            }
            run(
                root,
                command
                    .arg("--pyflakes=")
                    .args(file_arguments(&definitions)),
            )
        }
        WorkflowLinter::Actionlint => {
            let definitions = app_workflow_paths(root)?;
            if definitions.is_empty() {
                return Err("No workflow files found.".into());
            }
            let mut shellcheck = OsString::from("-shellcheck=");
            shellcheck.push(tools.require("shellcheck", "shellcheck")?);
            run(
                root,
                Command::new(tools.require("actionlint", "actionlint")?)
                    .arg(shellcheck)
                    .arg("-pyflakes=")
                    .args(definitions),
            )
        }
    }
}

fn run(root: &Path, command: &mut Command) -> Result<(), Error> {
    let label = std::iter::once(command.get_program())
        .chain(command.get_args())
        .take(6)
        .map(OsStr::to_string_lossy)
        .collect::<Vec<_>>()
        .join(" ");
    {
        let mut stdout = io::stdout().lock();
        writeln!(stdout, "[quality] {label}")?;
        stdout.flush()?;
    }
    let status = command
        .current_dir(root)
        .status()
        .map_err(|error| format!("Could not run {label}: {error}"))?;
    if !status.success() {
        return Err(format!("{label} failed with {status}").into());
    }
    Ok(())
}

#[cfg(test)]
mod tests;
