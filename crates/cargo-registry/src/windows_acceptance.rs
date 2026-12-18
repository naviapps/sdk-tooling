//! Plan the SDK's declared Windows Rust verification and admit its evidence.

use crate::{
    Result, check_relative_path, git_checkout, is_link, sha256_hex, workspace::input_file,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};
use toml::Table;

mod inputs;

const MANIFEST: &str = "sdk-tooling.toml";
const SOURCE_CHANGED: &str = "Windows Rust sources or tools changed during acceptance";

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "kebab-case", deny_unknown_fields)]
enum Request {
    Plan {
        root: PathBuf,
        options: Options,
    },
    VerifyManifest {
        root: PathBuf,
        normalized_sha256: String,
    },
    Inputs {
        root: PathBuf,
        packages: Vec<String>,
    },
    Fixtures {
        directory: PathBuf,
        names: Vec<String>,
        stage: Option<PathBuf>,
    },
    VerifyFixtures {
        directory: PathBuf,
        names: Vec<String>,
        expected: BTreeMap<String, String>,
    },
    DesktopReport {
        evidence: PathBuf,
    },
    GitPins {
        root: PathBuf,
        packages: Vec<String>,
    },
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Options {
    desktop: bool,
    packaged_desktop: bool,
    workspace_only: bool,
    hosted: bool,
    disposable_runner: bool,
    captured_commit: Option<String>,
    captured_fingerprint: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Declaration {
    name: String,
    check: Vec<String>,
    build: Vec<String>,
    executable: Option<String>,
    controller: Option<String>,
    target: Option<String>,
    desktop_probes: Option<Table>,
    allow_hosted_desktop: Option<bool>,
    input_packages: Option<Vec<String>>,
    git_dependencies: Option<Vec<String>>,
    acceptance: Option<Vec<String>>,
    #[serde(default)]
    desktop_report: bool,
    #[serde(default)]
    packaged_desktop: bool,
    #[serde(default)]
    static_crt: bool,
    #[serde(default)]
    disable_incremental: bool,
    #[serde(default)]
    detached_source: bool,
    #[serde(default)]
    rust_consumer: bool,
}

#[derive(Serialize)]
struct Plan {
    name: String,
    check: Vec<String>,
    build: Vec<String>,
    fixtures: Fixtures,
    stage: bool,
    static_crt: bool,
    disable_incremental: bool,
    detached_source: bool,
    input_packages: Vec<String>,
    git_dependencies: Vec<String>,
    acceptance: Option<Vec<String>>,
    rust_consumer: bool,
    run_consumer: bool,
}

#[derive(Serialize)]
struct AdmittedPlan {
    #[serde(flatten)]
    plan: Plan,
    manifest_sha256: String,
    normalized_sha256: String,
}

#[derive(Serialize)]
#[serde(tag = "kind", rename_all = "kebab-case")]
enum Fixtures {
    Single {
        executable: String,
        packaged_desktop: Option<bool>,
    },
    Pair {
        controller: String,
        target: String,
        desktop_report: bool,
        execute: bool,
    },
    Probes {
        run: Vec<Probe>,
    },
}

#[derive(Serialize)]
struct Probe {
    executable: String,
    arguments: Vec<String>,
}

#[derive(Serialize, Deserialize)]
struct Pin {
    git: String,
    rev: String,
}

#[derive(Deserialize)]
struct WorkspaceManifest {
    workspace: Workspace,
}

#[derive(Deserialize)]
struct Workspace {
    dependencies: BTreeMap<String, toml::Value>,
}

#[doc(hidden)]
pub fn admit_windows_rust(input: &[u8]) -> Result<Value> {
    match serde_json::from_slice(input)? {
        Request::Plan { root, options } => {
            let manifest = read_input(&root, MANIFEST)?;
            let normalized = normalized_manifest(&manifest)?;
            Ok(serde_json::to_value(AdmittedPlan {
                plan: plan(&normalized, options)?,
                manifest_sha256: sha256_hex(&manifest),
                normalized_sha256: sha256_hex(normalized.as_bytes()),
            })?)
        }
        Request::VerifyManifest {
            root,
            normalized_sha256,
        } => {
            let manifest = read_input(&root, MANIFEST)?;
            if sha256_hex(normalized_manifest(&manifest)?.as_bytes()) != normalized_sha256 {
                return Err(SOURCE_CHANGED.into());
            }
            Ok(Value::Null)
        }
        Request::Inputs { root, packages } => Ok(serde_json::to_value(inputs::rust_inputs(
            &root, &packages,
        )?)?),
        Request::Fixtures {
            directory,
            names,
            stage,
        } => Ok(serde_json::to_value(inputs::fixture_inventory(
            &directory,
            &names,
            stage.as_deref(),
        )?)?),
        Request::VerifyFixtures {
            directory,
            names,
            expected,
        } => {
            inputs::verify_fixtures(&directory, &names, &expected)?;
            Ok(Value::Null)
        }
        Request::DesktopReport { evidence } => inputs::desktop_report(&evidence),
        Request::GitPins { root, packages } => {
            Ok(serde_json::to_value(git_pins(&root, &packages)?)?)
        }
    }
}

fn normalized_manifest(bytes: &[u8]) -> Result<String> {
    Ok(std::str::from_utf8(bytes)?
        .replace("\r\n", "\n")
        .replace('\r', "\n"))
}

fn read_input(root: &Path, name: &str) -> Result<Vec<u8>> {
    let expected = || format!("Expected an ordinary file inside the checkout: {name}");
    if !root.is_absolute()
        || !root
            .symlink_metadata()
            .is_ok_and(|m| m.is_dir() && !is_link(&m))
    {
        return Err(expected().into());
    }
    let path = input_file(root, Path::new(name), true)
        .map_err(|_| expected())?
        .ok_or_else(expected)?;
    Ok(fs::read(path)?)
}

fn plan(text: &str, options: Options) -> Result<Plan> {
    let document: Table = toml::from_str(text).map_err(|_| format!("Cannot parse {MANIFEST}"))?;
    if let Some(name) = document.keys().find(|name| {
        !matches!(
            name.as_str(),
            "tooling" | "native" | "checks" | "distribution"
        )
    }) {
        return Err(format!("Unknown {MANIFEST} section: {name}").into());
    }
    // Only the accepted declaration is typed here. Distribution and producer
    // checks have separate readers.
    let declaration: Declaration = document
        .get("checks")
        .and_then(|checks| checks.get("windows_rust"))
        .cloned()
        .ok_or("Declare Windows Rust acceptance under [checks.windows_rust]")?
        .try_into()
        .map_err(|_| "Invalid [checks.windows_rust] declaration")?;
    let name = &declaration.name;
    if !name.starts_with(|character: char| character.is_ascii_lowercase())
        || !name
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
    {
        return Err("Windows Rust acceptance name must be lowercase and hyphenated".into());
    }
    for (field, values) in [
        ("check", Some(&declaration.check)),
        ("build", Some(&declaration.build)),
        ("input_packages", declaration.input_packages.as_ref()),
        ("git_dependencies", declaration.git_dependencies.as_ref()),
        ("acceptance", declaration.acceptance.as_ref()),
    ] {
        if values.is_some_and(|values| {
            values.is_empty()
                || values
                    .iter()
                    .any(|value| value.trim().is_empty() || !literal(value))
        }) {
            return Err(format!(
                "Windows Rust acceptance {field} must be a nonempty array of strings"
            )
            .into());
        }
    }
    let input_packages = declaration.input_packages.unwrap_or_default();
    if input_packages
        .iter()
        .any(|path| relative_path(path).is_err())
    {
        return Err(
            "Native Windows Rust input package must be a canonical path inside the SDK".into(),
        );
    }

    let has_capture = options.captured_commit.is_some() || options.captured_fingerprint.is_some();
    if declaration.rust_consumer && has_capture {
        if !options
            .captured_fingerprint
            .as_deref()
            .is_some_and(|value| lower_hex(value, 64))
        {
            return Err("Captured source requires a valid workspace SHA-256".into());
        }
        if !options
            .captured_commit
            .as_deref()
            .is_some_and(|value| lower_hex(value, 40) || lower_hex(value, 64))
        {
            return Err("Captured source requires the full source commit SHA".into());
        }
    }
    if options.workspace_only && (!declaration.rust_consumer || options.hosted || !has_capture) {
        return Err(
            "Workspace-only acceptance requires a captured source with its fingerprint".into(),
        );
    }
    let has_probes = declaration.desktop_probes.is_some();
    if options.desktop && !(declaration.desktop_report || has_probes) {
        return Err("--desktop requires a declared Windows Rust desktop report or probes".into());
    }
    if options.packaged_desktop && !declaration.packaged_desktop {
        return Err("--packaged-desktop requires a declared Windows Rust MSIX fixture".into());
    }
    if options.packaged_desktop && !(options.hosted && options.disposable_runner) {
        return Err("The MSIX fixture requires a disposable GitHub-hosted Windows runner".into());
    }
    if options.desktop
        && options.hosted
        && (has_probes || declaration.allow_hosted_desktop == Some(false))
    {
        return Err("Desktop effects require an owned interactive Windows desktop".into());
    }

    let single = declaration.executable.is_some();
    let fixtures = match (
        declaration.executable,
        declaration.controller,
        declaration.target,
        declaration.desktop_probes,
    ) {
        (None, None, None, Some(probes))
            if !probes.is_empty()
                && !declaration.desktop_report
                && !declaration.packaged_desktop =>
        {
            let mut run = Vec::<Probe>::new();
            for (executable, arguments) in probes {
                require_exe(&executable, "desktop probe")?;
                let arguments: Vec<String> = arguments
                    .try_into()
                    .map_err(|_| "Windows Rust desktop probe arguments must be literal strings")?;
                if arguments.iter().any(|argument| !literal(argument)) {
                    return Err(
                        "Windows Rust desktop probe arguments must be literal strings".into(),
                    );
                }
                if run
                    .first()
                    .is_some_and(|first| parent(&first.executable) != parent(&executable))
                {
                    return Err("Windows Rust desktop probes must share a build directory".into());
                }
                run.push(Probe {
                    executable,
                    arguments,
                });
            }
            if !options.desktop {
                run.clear();
            }
            Fixtures::Probes { run }
        }
        (_, _, _, Some(_)) => {
            return Err(
                "Declare desktop probes separately from other Windows Rust fixtures".into(),
            );
        }
        (Some(executable), None, None, None) => {
            if declaration.desktop_report {
                return Err("Windows Rust desktop report requires a controller and target".into());
            }
            require_exe(&executable, "executable")?;
            Fixtures::Single {
                executable,
                packaged_desktop: declaration
                    .packaged_desktop
                    .then_some(options.packaged_desktop),
            }
        }
        (None, Some(controller), Some(target), None) => {
            if declaration.packaged_desktop {
                return Err("Windows Rust packaged desktop requires a single executable".into());
            }
            require_exe(&controller, "controller")?;
            require_exe(&target, "target")?;
            if controller.eq_ignore_ascii_case(&target) || parent(&controller) != parent(&target) {
                return Err(
                    "Windows Rust acceptance executables must share a build directory".into(),
                );
            }
            Fixtures::Pair {
                controller,
                target,
                desktop_report: declaration.desktop_report,
                execute: !declaration.desktop_report || options.desktop,
            }
        }
        _ => return Err("Declare one Windows Rust executable or a controller and target".into()),
    };

    Ok(Plan {
        name: declaration.name,
        check: declaration.check,
        build: declaration.build,
        fixtures,
        stage: declaration.detached_source || single,
        static_crt: declaration.static_crt,
        disable_incremental: declaration.disable_incremental,
        detached_source: declaration.detached_source,
        input_packages,
        git_dependencies: declaration.git_dependencies.unwrap_or_default(),
        acceptance: declaration.acceptance,
        rust_consumer: declaration.rust_consumer,
        run_consumer: declaration.rust_consumer && !options.workspace_only,
    })
}

fn git_pins(root: &Path, packages: &[String]) -> Result<BTreeMap<String, Pin>> {
    if packages.is_empty() {
        return Ok(BTreeMap::new());
    }
    let declarations: WorkspaceManifest = toml::from_slice(&read_input(root, "Cargo.toml")?)
        .map_err(|_| "Select Git packages declared in Cargo workspace.dependencies")?;
    packages
        .iter()
        .map(|name| {
            let declared = declarations
                .workspace
                .dependencies
                .get(name)
                .ok_or("Select Git packages declared in Cargo workspace.dependencies")?;
            let pin: Pin = declared
                .clone()
                .try_into()
                .map_err(|_| "Workspace Git dependencies must declare their URL and revision")?;
            if !git_checkout::is_commit_id(&pin.rev) {
                return Err("Cargo Git dependencies require full immutable revisions".into());
            }
            Ok((name.clone(), pin))
        })
        .collect()
}

fn lower_hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn literal(value: &str) -> bool {
    value.chars().all(|character| {
        !character.is_control() && (!character.is_whitespace() || character == ' ')
    })
}

fn relative_path(name: &str) -> Result<&Path> {
    check_relative_path(name)?;
    if name.contains(['<', '>', '"', '|', '?', '*'])
        || name.split('/').any(|part| part.ends_with(['.', ' ']))
    {
        return Err("Expected an ordinary Windows Rust acceptance path".into());
    }
    Ok(Path::new(name))
}

fn parent(value: &str) -> &str {
    value.rsplit_once('/').map_or("", |(parent, _)| parent)
}

fn require_exe(value: &str, label: &str) -> Result<()> {
    if !relative_path(value)
        .is_ok_and(|path| path.extension().is_some_and(|suffix| suffix == "exe"))
    {
        return Err(format!("Windows Rust acceptance {label} must be a relative .exe path").into());
    }
    Ok(())
}

#[cfg(test)]
mod tests;
