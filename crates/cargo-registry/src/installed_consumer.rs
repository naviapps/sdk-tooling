use crate::{Lock, Result, graph::Dependency};
use sdk_windows_pe::executable_machine;
use serde::Deserialize;
use serde_json::{Value, value::RawValue};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    path::{Path, PathBuf},
};

mod declaration;
mod evidence;
mod prepare;
mod run;

pub use prepare::ConsumerOptions;

pub fn check_declared_consumer(
    root: &Path,
    options: ConsumerOptions,
    environment: &BTreeMap<String, String>,
    work: &Path,
) -> Result<()> {
    let root = root.canonicalize()?;
    let work = prepare::canonical_local(work)?;
    let request = prepare::prepare(&root, options, environment, &work)?;
    run::run_prepared(request, &work, std::io::stdout().lock())
}

const PUBLIC_REGISTRY: &str = "registry+https://github.com/rust-lang/crates.io-index";
const INVALID_GRAPH: &str = "Invalid Cargo normal graph record";

#[derive(Deserialize)]
pub(super) struct Pins {
    git: BTreeMap<String, String>,
    registry: BTreeMap<String, RegistryPin>,
}

#[derive(Deserialize)]
struct RegistryPin {
    version: String,
    features: Vec<String>,
}

#[derive(Deserialize)]
struct Metadata<'a> {
    packages: Vec<Package>,
    #[serde(borrow)]
    resolve: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct Package {
    id: Option<Value>,
    name: String,
    #[serde(default)]
    version: String,
    source: Option<String>,
    manifest_path: PathBuf,
    default_run: Option<String>,
    #[serde(default)]
    targets: Vec<Target>,
}

#[derive(Deserialize)]
struct Target {
    name: String,
    kind: Vec<String>,
}

impl Target {
    fn is_bin(&self) -> bool {
        self.kind.iter().any(|kind| kind == "bin")
    }
}

#[derive(Deserialize)]
struct Mode {
    public_packages: BTreeSet<String>,
    packages: BTreeSet<String>,
    required_packages: BTreeSet<String>,
    excluded_packages: BTreeSet<String>,
    required_features: BTreeSet<(String, String)>,
    excluded_features: BTreeSet<(String, String)>,
    excluded_package_affixes: BTreeSet<(String, String)>,
}

struct Resolution {
    package_count: usize,
    normal_dependencies: Option<Vec<String>>,
    graph_error: Option<String>,
    binary: Option<Binary>,
}

struct Binary {
    package_id: String,
    name: String,
}

fn verify_lock(lock: &str, pins: &Pins) -> Result<()> {
    let lock = Lock::parse(lock.as_bytes())?;
    verify_identities(
        "Cargo.lock",
        lock.package.iter().map(|package| {
            (
                package.name.as_str(),
                package.version.as_str(),
                package.source.as_deref(),
            )
        }),
        pins,
        None,
    )
}

fn verify_metadata(
    metadata: &str,
    roots: &[PathBuf; 2],
    pins: &Pins,
    mode: Option<&Mode>,
    windows: bool,
) -> Result<Resolution> {
    let metadata: Metadata =
        serde_json::from_str(metadata).map_err(|_| "Invalid Cargo metadata")?;
    let [client, cache] = roots;
    let roots = [evidence_root(client)?, evidence_root(cache)?];
    verify_identities(
        "Cargo metadata",
        metadata.packages.iter().map(|package| {
            (
                package.name.as_str(),
                package.version.as_str(),
                package.source.as_deref(),
            )
        }),
        pins,
        mode,
    )?;
    for package in &metadata.packages {
        let path = evidence_path(&package.manifest_path)?;
        if !roots.iter().any(|root| path.starts_with(root)) {
            return Err("A Rust dependency escaped the fresh client/cache tree".into());
        }
    }
    let root = metadata.resolve.and_then(|resolve| {
        #[derive(Deserialize)]
        struct Root {
            root: Option<String>,
        }
        serde_json::from_str::<Root>(resolve.get()).ok()?.root
    });
    let binary = if windows {
        root.as_deref()
            .and_then(|package_id| select_binary(&metadata.packages, package_id))
    } else {
        None
    };
    let mut resolution = Resolution {
        package_count: metadata.packages.len(),
        normal_dependencies: None,
        graph_error: None,
        binary,
    };
    if let Some(mode) = mode {
        // Keep admitted identities and manifests available for the diagnostic sidecar.
        match verify_normal_graph(&metadata, mode) {
            Ok(names) => {
                resolution.normal_dependencies =
                    Some(names.into_iter().map(str::to_owned).collect())
            }
            Err(error) => resolution.graph_error = Some(error),
        }
    }
    Ok(resolution)
}

fn verify_identities<'a>(
    label: &str,
    packages: impl Iterator<Item = (&'a str, &'a str, Option<&'a str>)> + Clone,
    pins: &Pins,
    mode: Option<&Mode>,
) -> Result<()> {
    let invalid_git =
        || format!("The client {label} must retain the exact public SDK Git identities");
    let mut allowed = BTreeSet::new();
    let mut visited = BTreeSet::new();
    for (name, _, source) in packages.clone() {
        if let Some(expected) = pins.git.get(name) {
            if source != Some(expected.as_str()) || !visited.insert(name) {
                return Err(invalid_git().into());
            }
            allowed.insert(expected.as_str());
        }
    }
    if pins.git.keys().any(|name| {
        !visited.contains(name.as_str())
            && !mode.is_some_and(|mode| {
                mode.public_packages.contains(name) && !mode.packages.contains(name)
            })
    }) || packages.clone().any(|(_, _, source)| {
        source.is_some_and(|source| source.starts_with("git+") && !allowed.contains(source))
    }) {
        return Err(invalid_git().into());
    }
    for (name, pin) in &pins.registry {
        let version = exact_registry_version(&pin.version)
            .ok_or("Invalid pinned Cargo fixture registry version")?;
        let mut matching = packages.clone().filter(|(package, ..)| *package == name);
        if !matches!(matching.next(), Some((_, actual, Some(PUBLIC_REGISTRY))) if actual == version)
            || matching.next().is_some()
        {
            return Err(format!(
                "The client {label} must retain the pinned crates.io dependency {name}"
            )
            .into());
        }
    }
    Ok(())
}

fn evidence_path(path: &Path) -> Result<PathBuf> {
    if !path.is_absolute() {
        return Err("Cargo metadata requires absolute paths".into());
    }
    path.canonicalize()
        .map_err(|_| "Cannot resolve a path in Cargo metadata".into())
}

fn evidence_root(supplied: &Path) -> Result<PathBuf> {
    let root = evidence_path(supplied)?;
    // Normalize the parent independently so a redirected client or cache
    // cannot establish a new allowed boundary, including on Windows.
    if !is_ordinary_directory(supplied, &root) {
        return Err("Cargo metadata requires ordinary client and cache roots".into());
    }
    Ok(root)
}

fn is_ordinary_directory(supplied: &Path, canonical: &Path) -> bool {
    supplied
        .parent()
        .and_then(|parent| parent.canonicalize().ok())
        .zip(supplied.file_name())
        .is_some_and(|(parent, name)| parent.join(name) == canonical && canonical.is_dir())
}

fn ascii_name(value: &str, punctuation: &[u8]) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || punctuation.contains(&byte))
}

fn fixture_git(source: &str) -> Option<(&str, &str)> {
    let (url, pin) = source.strip_prefix("git+")?.split_once("?rev=")?;
    let (revision, selected) = pin.split_once('#')?;
    let (authority, path) = url.strip_prefix("https://")?.split_once('/')?;
    (ascii_name(authority, b".:-")
        && ascii_name(path, b"._~-/")
        && revision == selected
        && crate::git_checkout::is_commit_id(revision))
    .then_some((url, revision))
}

fn exact_registry_version(pin: &str) -> Option<&str> {
    let value = pin.strip_prefix('=')?;
    let mut parts = value.split('.');
    ((0..3).all(|_| {
        parts.next().is_some_and(|component| {
            !component.is_empty() && component.bytes().all(|byte| byte.is_ascii_digit())
        })
    }) && parts.next().is_none())
    .then_some(value)
}

fn fixture_dependencies(pins: &Pins, optional: &BTreeSet<String>) -> Result<String> {
    let mut dependencies = BTreeMap::new();
    for (name, source) in &pins.git {
        if !ascii_name(name, b"_-") {
            return Err("Invalid Cargo fixture dependency name".into());
        }
        let (url, rev) = fixture_git(source).ok_or("Invalid pinned Cargo fixture Git source")?;
        let optional = if optional.contains(name) {
            ", optional = true"
        } else {
            ""
        };
        dependencies.insert(name, format!("git = \"{url}\", rev = \"{rev}\"{optional}"));
    }
    if pins.registry.len() > 1 {
        return Err("Specify at most one pinned public registry dependency".into());
    }
    for (name, pin) in &pins.registry {
        if !ascii_name(name, b"_-") {
            return Err("Invalid Cargo fixture dependency name".into());
        }
        let version = exact_registry_version(&pin.version)
            .ok_or("Invalid pinned Cargo fixture registry version")?;
        let mut seen = BTreeSet::new();
        let mut features = Vec::new();
        for feature in &pin.features {
            if !ascii_name(feature, b"_+.-") {
                return Err("Invalid Cargo fixture registry feature".into());
            }
            if !seen.insert(feature) {
                return Err(format!("Duplicate Cargo fixture registry feature for {name}").into());
            }
            features.push(format!("\"{feature}\""));
        }
        let value = format!(
            "version = \"={version}\", features = [{}]",
            features.join(", ")
        );
        if dependencies.insert(name, value).is_some() {
            return Err(format!("Duplicate Cargo fixture dependency {name}").into());
        }
    }
    let mut output = String::from("[dependencies]\n");
    for (name, value) in dependencies {
        // These interpolated values are limited to TOML-safe ASCII.
        output.push_str(&format!("{name} = {{ {value} }}\n"));
    }
    Ok(output)
}

fn select_binary(packages: &[Package], package_id: &str) -> Option<Binary> {
    let mut matching = packages
        .iter()
        .filter(|package| package.id.as_ref().and_then(Value::as_str) == Some(package_id));
    let (Some(package), None) = (matching.next(), matching.next()) else {
        return None;
    };
    let mut bins = package.targets.iter().filter(|target| target.is_bin());
    let name = match package
        .default_run
        .as_deref()
        .filter(|name| !name.is_empty())
    {
        Some(default) => bins.find(|bin| bin.name == default)?.name.as_str(),
        None => {
            let (Some(bin), None) = (bins.next(), bins.next()) else {
                return None;
            };
            (!bin.name.is_empty()).then_some(bin.name.as_str())?
        }
    };
    Some(Binary {
        package_id: package_id.to_owned(),
        name: name.to_owned(),
    })
}

#[derive(Deserialize)]
#[serde(tag = "reason", rename_all = "kebab-case")]
enum Message {
    CompilerArtifact {
        package_id: String,
        target: Target,
        executable: Option<PathBuf>,
    },
    BuildFinished {
        success: bool,
    },
    #[serde(other)]
    Other,
}

fn select_executable(
    target_directory: &Path,
    target: &str,
    binary: &Binary,
    messages: &str,
) -> Result<PathBuf> {
    let error = "Cargo must report the freshly built Windows Rust fixture executable";
    let unfinished = "Cargo didn't report a successful native build";
    let mut matches = Vec::new();
    let mut finished = false;
    for line in messages.lines().filter(|line| line.starts_with('{')) {
        match serde_json::from_str(line).map_err(|_| "Invalid Cargo build message")? {
            Message::CompilerArtifact {
                package_id,
                target,
                executable: Some(executable),
            } if package_id == binary.package_id
                && target.name == binary.name
                && target.is_bin()
                && !executable.as_os_str().is_empty() =>
            {
                matches.push(executable);
            }
            Message::BuildFinished { success: true } => {
                finished = true;
                break;
            }
            Message::BuildFinished { success: false } => return Err(unfinished.into()),
            _ => (),
        }
    }
    if !finished {
        return Err(unfinished.into());
    }
    let [executable] = matches.as_slice() else {
        return Err(error.into());
    };
    let boundary_error = "The Windows Rust fixture must be inside the fresh target directory";
    let (architecture, machine) = match target {
        "x86_64-pc-windows-msvc" => ("x64", 0x8664),
        "aarch64-pc-windows-msvc" => ("arm64", 0xaa64),
        _ => return Err(boundary_error.into()),
    };
    if !target_directory.is_absolute()
        || !executable.is_absolute()
        || !executable
            .extension()
            .is_some_and(|extension| extension.eq_ignore_ascii_case("exe"))
        || !executable
            .symlink_metadata()
            .is_ok_and(|metadata| metadata.file_type().is_file() && !crate::is_link(&metadata))
    {
        return Err(boundary_error.into());
    }
    let canonical_target_directory = target_directory
        .canonicalize()
        .map_err(|_| boundary_error)?;
    let canonical_root = target_directory
        .join(target)
        .canonicalize()
        .map_err(|_| boundary_error)?;
    if !is_ordinary_directory(target_directory, &canonical_target_directory)
        || canonical_root != canonical_target_directory.join(target)
        || !executable
            .canonicalize()
            .is_ok_and(|canonical| canonical.starts_with(&canonical_root))
    {
        return Err(boundary_error.into());
    }
    let read_error = |error| {
        format!(
            "Cannot read Windows PE image {}: {error}",
            executable.display()
        )
    };
    if executable_machine(File::open(executable).map_err(read_error)?).map_err(read_error)?
        != machine
    {
        return Err(format!(
            "Expected target-native {architecture} PE image: {}",
            executable.display()
        )
        .into());
    }
    Ok(executable.clone())
}

#[derive(Deserialize)]
struct Resolve {
    root: String,
    nodes: Vec<Node>,
}

#[derive(Deserialize)]
struct Node {
    id: String,
    features: Vec<String>,
    deps: Vec<Dependency>,
}

fn verify_normal_graph<'a>(
    metadata: &'a Metadata,
    mode: &Mode,
) -> std::result::Result<Vec<&'a str>, String> {
    let resolve: Resolve = serde_json::from_str(metadata.resolve.ok_or(INVALID_GRAPH)?.get())
        .map_err(|_| INVALID_GRAPH)?;
    let mut package_names = BTreeMap::new();
    for package in &metadata.packages {
        let id = package
            .id
            .as_ref()
            .and_then(Value::as_str)
            .ok_or(INVALID_GRAPH)?;
        let name = package.name.as_str();
        if id.is_empty()
            || id.contains('\0')
            || name.is_empty()
            || name
                .chars()
                .any(|character| character.is_whitespace() || character.is_control())
        {
            return Err(INVALID_GRAPH.into());
        }
        if package_names.insert(id, name).is_some() {
            return Err("Duplicate package ID in the Cargo normal graph".into());
        }
    }
    let mut nodes = BTreeMap::new();
    for node in &resolve.nodes {
        if node.id.is_empty()
            || node.id.contains('\0')
            || node
                .features
                .iter()
                .any(|feature| feature.is_empty() || feature.contains('\0'))
        {
            return Err(INVALID_GRAPH.into());
        }
        if nodes.insert(node.id.as_str(), node).is_some() {
            return Err("Duplicate resolve node in the Cargo normal graph".into());
        }
    }
    let root = resolve.root.as_str();
    if !nodes.contains_key(root) || !nodes.keys().all(|id| package_names.contains_key(id)) {
        return Err(
            "The Cargo normal graph must identify the client and every resolved package".into(),
        );
    }
    for node in &resolve.nodes {
        for dependency in &node.deps {
            if !dependency
                .dep_kinds
                .iter()
                .all(|kind| matches!(kind.kind.as_deref(), None | Some("dev" | "build")))
            {
                return Err(INVALID_GRAPH.into());
            }
            if !dependency.dep_kinds.is_empty() && !nodes.contains_key(dependency.pkg.as_str()) {
                return Err("A Cargo dependency edge refers to an unknown resolve node".into());
            }
        }
    }

    let mut selected = BTreeSet::new();
    let mut pending = vec![root];
    while let Some(id) = pending.pop() {
        if selected.insert(id) {
            pending.extend(nodes[id].deps.iter().filter_map(|dependency| {
                dependency
                    .dep_kinds
                    .iter()
                    .any(|kind| kind.kind.is_none())
                    .then_some(dependency.pkg.as_str())
            }));
        }
    }
    selected.remove(root);
    let mut names: Vec<_> = selected.iter().map(|id| package_names[id]).collect();
    names.sort_unstable();
    let enabled: BTreeSet<_> = selected
        .iter()
        .flat_map(|id| {
            nodes[id]
                .features
                .iter()
                .map(|feature| (package_names[id], feature.as_str()))
        })
        .collect();

    let required: BTreeSet<_> = mode.packages.union(&mode.required_packages).collect();
    let public_selected = names
        .iter()
        .copied()
        .filter(|name| mode.public_packages.contains(*name));
    let public_required = required
        .iter()
        .filter(|name| mode.public_packages.contains(**name));
    if !public_selected.eq(public_required.map(|name| name.as_str())) {
        return Err(
            "The selected normal graph differs from the declared public SDK packages".into(),
        );
    }
    for name in required {
        if names.binary_search(&name.as_str()).is_err() {
            return Err(format!(
                "The selected normal graph is missing required Cargo package {name:?}"
            ));
        }
    }
    for name in &names {
        if mode.excluded_packages.contains(*name)
            || mode
                .excluded_package_affixes
                .iter()
                .any(|(prefix, suffix)| name.starts_with(prefix) && name.ends_with(suffix))
        {
            return Err(format!(
                "The selected normal graph contains excluded Cargo package {name:?}"
            ));
        }
    }
    for (name, feature) in &mode.required_features {
        if !enabled.contains(&(name.as_str(), feature.as_str())) {
            return Err(format!(
                "The selected normal graph is missing required Cargo feature {name:?}/{feature:?}"
            ));
        }
    }
    for (name, feature) in &mode.excluded_features {
        if enabled.contains(&(name.as_str(), feature.as_str())) {
            return Err(format!(
                "The selected normal graph contains excluded Cargo feature {name:?}/{feature:?}"
            ));
        }
    }
    Ok(names)
}

#[cfg(test)]
mod tests;

/// Standalone installed-consumer command using the SDK's selected host tools.
pub fn installed_consumer_cli(
    arguments: impl IntoIterator<Item = std::ffi::OsString>,
) -> Result<()> {
    use sdk_windows_pe::msvc::{self, Architecture};
    let mut options = ConsumerOptions::default();
    let mut arguments = arguments.into_iter();
    let value = |arguments: &mut _| -> Result<std::ffi::OsString> {
        Iterator::next(arguments).ok_or_else(|| "Missing installed consumer option value".into())
    };
    let text = |value: std::ffi::OsString| -> Result<String> {
        value
            .into_string()
            .map_err(|_| "Expected a UTF-8 installed consumer option".into())
    };
    while let Some(argument) = arguments.next() {
        match argument.to_str().unwrap_or_default() {
            "--revision" => options.revision = Some(text(value(&mut arguments)?)?),
            "--git-source" => options.git_source = Some(value(&mut arguments)?.into()),
            "--git-dependency-source" => options
                .git_dependency_sources
                .push(text(value(&mut arguments)?)?),
            "--git-dependencies-from-lock" => options.git_dependencies_from_lock = true,
            "--evidence" => options.evidence = Some(value(&mut arguments)?.into()),
            "--language" if value(&mut arguments)? == "rust" => (),
            "--windows-architecture" => {
                options.windows_architecture = Some(text(value(&mut arguments)?)?)
            }
            "--help" | "-h" => {
                println!(
                    "rust-c-consumers [--revision SHA] [--git-source PATH] [--git-dependency-source HTTPS_URL=PATH] [--git-dependencies-from-lock] [--evidence PATH] [--windows-architecture arm64|x64]"
                );
                return Ok(());
            }
            _ => return Err("Unknown installed consumer option".into()),
        }
    }
    let host_environment: msvc::Environment = std::env::vars_os().collect();
    let environment = if let Some(target) = options.windows_architecture.as_deref() {
        let host = msvc::host_architecture()?;
        let target = match target {
            "arm64" => Architecture::Arm64,
            "x64" => Architecture::X64,
            _ => return Err("Select MSVC target arm64 or x64".into()),
        };
        if host == Architecture::X64 && target == Architecture::Arm64 {
            return Err("Select the native Windows Rust target or x64 on ARM64".into());
        }
        let mut selected = msvc::select_environment(
            host,
            target,
            host_environment,
            false,
            |description, command, _| {
                let output = command.output().map_err(|error| error.to_string())?;
                if !output.status.success() {
                    return Err(format!("{description} failed: {}", output.status));
                }
                Ok(output.stdout)
            },
        )?;
        msvc::configure_cargo_target(&mut selected, target, host != target, None);
        selected.environment
    } else {
        host_environment
    };
    let environment = environment
        .into_iter()
        .filter_map(|(key, value)| Some((key.into_string().ok()?, value.into_string().ok()?)))
        .collect();
    let root = std::env::current_dir()?;
    let work = tempfile::Builder::new().prefix("sdk-").tempdir()?;
    let result = check_declared_consumer(&root, options, &environment, work.path());
    #[cfg(not(windows))]
    let cleanup = work.close();
    #[cfg(windows)]
    let cleanup = {
        // Windows can hold executable file locks briefly after exit.
        let path = work.keep();
        let mut result = std::fs::remove_dir_all(&path);
        for delay in [100, 200, 400, 800, 1600, 3200, 6400, 12800] {
            if !result
                .as_ref()
                .is_err_and(|error| matches!(error.raw_os_error(), Some(5 | 32 | 33 | 145)))
            {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(delay));
            result = std::fs::remove_dir_all(&path);
        }
        result
    };
    match (result, cleanup) {
        (Err(error), Err(cleanup)) => {
            Err(format!("{error}; could not remove consumer workspace: {cleanup}").into())
        }
        (Err(error), Ok(())) => Err(error),
        (Ok(()), cleanup) => Ok(cleanup?),
    }
}
