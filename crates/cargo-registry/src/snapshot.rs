use crate::{
    CapturedNotices, Lock, LockIndex, NoticeScope, PackageRequest, Result,
    git_build::{GitPackage, GitSource, capture_git},
    graph::{self, Features, Graph, Package},
    read_workspace_lock,
    remote::require_remote_source,
    retained::{Index, load_retained, render_notices},
    sha256_hex, verify_package, verify_retained,
    workspace::{self, WorkspacePackage, WorkspaceSnapshot, build_path, capture_workspace},
};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Component, Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RegistryPackage {
    name: String,
    version: String,
    source: String,
    manifest_path: String,
    sources: bool,
    notices: bool,
}

#[derive(Clone, Eq, Ord, PartialEq, PartialOrd, Serialize)]
struct RegistryKey {
    name: String,
    version: String,
    source: String,
    manifest_path: String,
}

impl RegistryPackage {
    fn key(&self) -> RegistryKey {
        RegistryKey {
            name: self.name.clone(),
            version: self.version.clone(),
            source: self.source.clone(),
            manifest_path: self.manifest_path.clone(),
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LockOnlyPackage {
    name: String,
    version: String,
    source: Option<String>,
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum RequestedPackage {
    Registry(RegistryPackage),
    LockOnly(LockOnlyPackage),
}

#[derive(Deserialize)]
struct NativeRequest {
    #[serde(flatten)]
    graphs: graph::Request,
    #[serde(default)]
    script_roots: bool,
}

#[derive(Serialize)]
struct NativePreparation {
    graph: Graph,
    snapshot: GraphSnapshot,
}

impl RegistryKey {
    fn from_package(package: &Package, source: &str) -> Result<Self> {
        Ok(Self {
            name: package.name.clone(),
            version: package.version.clone(),
            source: source.to_owned(),
            manifest_path: manifest_path(package)?.to_owned(),
        })
    }

    fn select(graph: &Graph) -> Result<Vec<Self>> {
        graph
            .packages
            .iter()
            .filter_map(|package| {
                let source = package.source()?;
                is_registry(source).then(|| Self::from_package(package, source))
            })
            .collect()
    }
}

fn manifest_path(package: &Package) -> Result<&str> {
    package
        .descriptor
        .get("manifest_path")
        .and_then(serde_json::Value::as_str)
        .ok_or_else(|| "Missing Cargo package manifest path".into())
}

#[derive(Deserialize)]
struct BuildTarget {
    kind: Vec<String>,
    src_path: PathBuf,
}

#[derive(Serialize)]
struct BuildProvenance {
    roots: Vec<String>,
    targets: Vec<String>,
    #[serde(rename = "workspaceInputs")]
    workspace_inputs: BTreeMap<String, String>,
    packages: Vec<BuildDependency>,
}

#[derive(Serialize)]
struct BuildDependency {
    name: String,
    version: String,
    source: String,
    features: Features,
    inputs: BTreeMap<String, String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    checksum: Option<String>,
}

enum BuildInputs {
    Workspace(String),
    Registry(RegistryKey),
    Git(RegistryKey),
}

#[derive(Serialize)]
struct CacheIdentity {
    package: RegistryKey,
    cache_id: String,
}

#[derive(Serialize)]
struct GraphSnapshot {
    lock_digest: String,
    provenance: BuildProvenance,
    remaps: BTreeSet<(PathBuf, String)>,
    cache_ids: Vec<CacheIdentity>,
    script_roots: BTreeSet<String>,
    #[serde(flatten)]
    notices: CapturedNotices,
}

#[derive(Serialize)]
struct SnapshotPackage {
    #[serde(skip_serializing_if = "Option::is_none")]
    package: Option<RegistryKey>,
    cache_id: String,
    checksum: String,
    inputs: Option<BTreeMap<String, String>>,
}

#[derive(Serialize)]
struct Snapshot {
    lock_digest: String,
    packages: Vec<SnapshotPackage>,
    #[serde(flatten)]
    notices: CapturedNotices,
}

/// Capture the locked registry inputs requested by the CLI as one snapshot.
pub fn capture_snapshot(
    lock_bytes: &[u8],
    input: &[u8],
    workspace_root: &Path,
    notice_directory: Option<&str>,
) -> Result<impl Serialize> {
    let requested: Vec<RequestedPackage> = serde_json::from_slice(input)?;
    let lock = Lock::parse(lock_bytes)?;
    capture_requested(
        lock_bytes,
        &lock.index(),
        &requested,
        workspace_root,
        notice_directory,
        false,
    )
}

/// Verify only the locked registry notices selected by the requested Cargo graph.
pub fn verify_selected_notices(
    lock_bytes: &[u8],
    input: &[u8],
    workspace_root: &Path,
) -> Result<()> {
    verify_notices(input, workspace_root, workspace_root, || Ok(lock_bytes))
}

pub fn verify_selected_notices_from_workspace(
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
) -> Result<()> {
    verify_notices(input, workspace_root, cwd, || {
        read_workspace_lock(workspace_root)
    })
}

/// Verify notices directly using the SDK's locked Cargo graph and host tools.
pub fn verify_registry_notices(
    root: &Path,
    packages: Vec<String>,
    targets: Vec<String>,
) -> Result<()> {
    let root = root.canonicalize()?;
    let cargo = std::env::split_paths(&std::env::var_os("PATH").ok_or("Select Cargo on PATH")?)
        .map(|directory| {
            root.join(directory)
                .join(if cfg!(windows) { "cargo.exe" } else { "cargo" })
        })
        .find(|path| path.is_file())
        .ok_or("Select Cargo on PATH")?;
    let mut environment = BTreeMap::new();
    for (key, value) in std::env::vars_os() {
        let key = key
            .into_string()
            .map_err(|_| "Expected a UTF-8 environment name")?;
        let upper = key.to_ascii_uppercase();
        if !["TOKEN", "PASSWORD", "SECRET"]
            .iter()
            .any(|word| upper.contains(word))
            && !matches!(
                upper.as_str(),
                "SSH_AUTH_SOCK" | "GIT_ASKPASS" | "SSH_ASKPASS"
            )
        {
            environment.insert(
                key,
                value
                    .into_string()
                    .map_err(|_| "Expected a UTF-8 environment value")?,
            );
        }
    }
    environment.extend([
        ("GIT_TERMINAL_PROMPT".into(), "0".into()),
        (
            "GIT_CONFIG_GLOBAL".into(),
            if cfg!(windows) { "nul" } else { "/dev/null" }.into(),
        ),
        ("GIT_CONFIG_NOSYSTEM".into(), "1".into()),
        ("CARGO_NET_OFFLINE".into(), "true".into()),
        ("RUSTUP_AUTO_INSTALL".into(), "0".into()),
    ]);
    let request = graph::Request::with_cargo(
        graph::CargoMetadata::with_environment(cargo, environment),
        graph::Selection {
            roots: packages.into_iter().collect(),
            targets: targets.into_iter().collect(),
        },
    );
    verify_notices_request(request, &root, &root, || read_workspace_lock(&root))
}

fn verify_notices<L: AsRef<[u8]>>(
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
    read_lock: impl FnOnce() -> Result<L>,
) -> Result<()> {
    let request =
        serde_json::from_slice(input).map_err(|_| "Invalid Cargo notice selection request")?;
    verify_notices_request(request, workspace_root, cwd, read_lock)
}

fn verify_notices_request<L: AsRef<[u8]>>(
    request: graph::Request,
    workspace_root: &Path,
    cwd: &Path,
    read_lock: impl FnOnce() -> Result<L>,
) -> Result<()> {
    let [graph]: [Graph; 1] = graph::select(workspace_root, cwd, request)?
        .try_into()
        .map_err(|_| "Select one Cargo graph for notice verification")?;
    let lock_bytes = read_lock()?;
    let packages = RegistryKey::select(&graph)?;
    let mut requests = Vec::with_capacity(packages.len());
    for package in &packages {
        require_remote_source(&package.source)?;
        requests.push(PackageRequest {
            name: &package.name,
            version: &package.version,
            source: &package.source,
            manifest_path: Path::new(&package.manifest_path),
        });
    }
    verify_retained(lock_bytes.as_ref(), &requests, workspace_root)
}

/// Select native build and optional notice graphs from one batch of Cargo metadata.
pub fn prepare_native(
    lock_bytes: &[u8],
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
    notice_directory: Option<&str>,
) -> Result<impl Serialize> {
    prepare(input, workspace_root, cwd, notice_directory, || {
        Ok(lock_bytes)
    })
}

pub fn prepare_native_from_workspace(
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
    notice_directory: Option<&str>,
) -> Result<impl Serialize> {
    prepare(input, workspace_root, cwd, notice_directory, || {
        read_workspace_lock(workspace_root)
    })
}

fn prepare<L: AsRef<[u8]>>(
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
    notice_directory: Option<&str>,
    read_lock: impl FnOnce() -> Result<L>,
) -> Result<NativePreparation> {
    let NativeRequest {
        graphs,
        script_roots,
    } = serde_json::from_slice(input).map_err(|_| "Invalid native Cargo preparation request")?;
    let mut graphs = graph::select(workspace_root, cwd, graphs)?.into_iter();
    let lock_bytes = read_lock()?;
    let graph = graphs
        .next()
        .ok_or("Missing native Cargo build selection")?;
    let notices = graphs
        .next()
        .as_ref()
        .map(RegistryKey::select)
        .transpose()?;
    if graphs.next().is_some() {
        return Err("Native Cargo preparation accepts only build and notice selections".into());
    }
    let snapshot = capture_selected(
        lock_bytes.as_ref(),
        &graph,
        notices,
        cwd,
        notice_directory,
        script_roots,
    )?;
    Ok(NativePreparation { graph, snapshot })
}

fn is_registry(source: &str) -> bool {
    source.starts_with("registry+") || source.starts_with("sparse+")
}

fn validate_sources(graph: &Graph) -> Result<()> {
    for package in &graph.packages {
        if let Some(source) = package.source() {
            require_remote_source(source)?;
        } else if !graph.workspace.contains(&package.id) {
            return Err("External path patches are not immutable dependencies".into());
        }
    }
    Ok(())
}

fn capture_selected(
    lock_bytes: &[u8],
    graph: &Graph,
    notices: Option<Vec<RegistryKey>>,
    workspace_root: &Path,
    notice_directory: Option<&str>,
    capture_script_roots: bool,
) -> Result<GraphSnapshot> {
    if notices.is_some() != notice_directory.is_some() {
        return Err("Select both a registry notice graph and its notice directory".into());
    }
    validate_sources(graph)?;
    for key in notices.iter().flatten() {
        if !is_registry(&key.source) {
            return Err("Expected a registry source".into());
        }
        require_remote_source(&key.source)?;
    }
    let lock = Lock::parse(lock_bytes)?;
    let index = lock.index();
    let mut workspace = Vec::new();
    let mut script_roots = BTreeSet::new();
    let mut git = Vec::new();
    let mut registry = BTreeMap::new();
    let mut selected = Vec::with_capacity(graph.packages.len());
    for package in &graph.packages {
        let targets = package
            .descriptor
            .get("targets")
            .map(Vec::<BuildTarget>::deserialize)
            .transpose()
            .map_err(|_| "Invalid Cargo package targets")?
            .unwrap_or_default();
        let scripts = targets.into_iter().filter_map(|target| {
            target
                .kind
                .iter()
                .any(|kind| kind == "custom-build")
                .then_some(target.src_path)
        });
        let manifest_path = Path::new(manifest_path(package)?);
        let directory = manifest_path
            .parent()
            .ok_or("Missing Cargo package directory")?;
        let is_workspace = graph.workspace.contains(&package.id);
        if is_workspace && (package.source().is_some() || !manifest_path.is_absolute()) {
            return Err("Workspace package escapes the selected root".into());
        }
        let mut record = BuildDependency {
            name: package.name.clone(),
            version: package.version.clone(),
            source: package.source().unwrap_or_default().to_owned(),
            features: graph
                .features
                .get(&package.id)
                .ok_or("Missing Cargo package features")?
                .clone(),
            inputs: BTreeMap::new(),
            checksum: None,
        };
        let inputs = if is_workspace {
            index.package((&record.name, &record.version, None))?;
            record.source = "workspace".into();
            let package_directory = build_path(workspace_root, Path::new(""), directory)?;
            let build_scripts = scripts
                .map(|path| {
                    if capture_script_roots {
                        let within_package = path.strip_prefix(directory).is_ok_and(|relative| {
                            path.is_absolute()
                                && !relative
                                    .components()
                                    .any(|part| part == Component::ParentDir)
                        });
                        if !within_package {
                            return Err(
                                "Local build script must stay inside its package input root".into(),
                            );
                        }
                    }
                    build_path(workspace_root, Path::new(""), &path)
                })
                .collect::<Result<Vec<_>>>()?;
            if capture_script_roots && !build_scripts.is_empty() {
                let relative = workspace::strip_source_root(workspace_root, directory)
                    .ok_or("Local build-script package escapes the repository")?;
                let relative = if relative.as_os_str().is_empty() {
                    ".".into()
                } else {
                    workspace::portable(relative)?
                };
                script_roots.insert(relative);
            }
            workspace.push(WorkspacePackage {
                id: package.id.clone(),
                directory: package_directory,
                build_scripts,
            });
            BuildInputs::Workspace(package.id.clone())
        } else {
            let key = RegistryKey::from_package(package, &record.source)?;
            if record.source.starts_with("git+") {
                git.push(GitPackage {
                    name: key.name.clone(),
                    version: key.version.clone(),
                    source: key.source.clone(),
                    manifest_path: key.manifest_path.clone(),
                    build_scripts: scripts.collect(),
                });
                BuildInputs::Git(key)
            } else if is_registry(&record.source) {
                registry.insert(key.clone(), (true, false));
                BuildInputs::Registry(key)
            } else {
                return Err("External path patches are not immutable dependencies".into());
            }
        };
        selected.push((record, inputs));
    }
    for package in notices.into_iter().flatten() {
        registry.entry(package).or_insert((false, false)).1 = true;
    }
    let requested: Vec<_> = registry
        .into_iter()
        .map(|(key, (sources, notices))| {
            RequestedPackage::Registry(RegistryPackage {
                name: key.name,
                version: key.version,
                source: key.source,
                manifest_path: key.manifest_path,
                sources,
                notices,
            })
        })
        .collect();
    let snapshot = capture_requested(
        lock_bytes,
        &index,
        &requested,
        workspace_root,
        notice_directory,
        true,
    )?;
    let workspace = capture_workspace(workspace_root, &snapshot.lock_digest, workspace)?;
    let git = capture_git(&index, git)?;
    build_snapshot(
        graph.selection.roots.iter().cloned().collect(),
        graph.selection.targets.iter().cloned().collect(),
        selected,
        snapshot,
        workspace,
        git,
        script_roots,
    )
}

fn build_snapshot(
    roots: Vec<String>,
    targets: Vec<String>,
    selected: Vec<(BuildDependency, BuildInputs)>,
    snapshot: Snapshot,
    mut workspace: WorkspaceSnapshot,
    git: Vec<GitSource>,
    script_roots: BTreeSet<String>,
) -> Result<GraphSnapshot> {
    let mut registry = BTreeMap::new();
    let mut git_sources = BTreeMap::new();
    let mut cache_ids = Vec::new();
    for package in snapshot.packages {
        let key = package
            .package
            .ok_or("Missing verified registry package identity")?;
        cache_ids.push(CacheIdentity {
            package: key.clone(),
            cache_id: package.cache_id,
        });
        if let Some(inputs) = package.inputs {
            registry.insert(key, (package.checksum, inputs));
        }
    }
    for git in git {
        let GitSource {
            package,
            cache_id,
            checkout,
            inputs,
        } = git;
        let key = RegistryKey {
            name: package.name,
            version: package.version,
            source: package.source,
            manifest_path: package.manifest_path,
        };
        cache_ids.push(CacheIdentity {
            package: key.clone(),
            cache_id,
        });
        git_sources.insert(key, (checkout, inputs));
    }
    let mut remaps = BTreeSet::new();
    let mut packages = Vec::with_capacity(selected.len());
    for (mut record, selection) in selected {
        match selection {
            BuildInputs::Workspace(id) => {
                record.inputs = workspace
                    .packages
                    .remove(&id)
                    .ok_or("Missing verified workspace inputs")?;
                workspace.inputs.extend(
                    record
                        .inputs
                        .iter()
                        .filter(|(name, _)| name.rsplit('/').next() == Some("Cargo.toml"))
                        .map(|(name, digest)| (name.clone(), digest.clone())),
                );
            }
            BuildInputs::Registry(key) => {
                let (checksum, inputs) = registry
                    .remove(&key)
                    .ok_or("Missing verified registry inputs")?;
                record.checksum = Some(checksum);
                record.inputs = inputs;
                remaps.insert((
                    Path::new(&key.manifest_path)
                        .parent()
                        .ok_or("Missing Cargo package directory")?
                        .to_path_buf(),
                    format!("/cargo/registry/{}-{}", key.name, key.version),
                ));
            }
            BuildInputs::Git(key) => {
                let (checkout, inputs) = git_sources
                    .remove(&key)
                    .ok_or("Missing verified Git inputs")?;
                record.inputs = inputs;
                let (_, revision) = key
                    .source
                    .rsplit_once('#')
                    .ok_or("Missing verified Git revision")?;
                remaps.insert((checkout, format!("/cargo/git/{revision}")));
            }
        }
        packages.push(record);
    }
    Ok(GraphSnapshot {
        lock_digest: snapshot.lock_digest,
        provenance: BuildProvenance {
            roots,
            targets,
            workspace_inputs: workspace.inputs,
            packages,
        },
        remaps,
        cache_ids,
        notices: snapshot.notices,
        script_roots,
    })
}

fn capture_requested(
    lock_bytes: &[u8],
    index: &LockIndex<'_>,
    requested: &[RequestedPackage],
    workspace_root: &Path,
    notice_directory: Option<&str>,
    include_keys: bool,
) -> Result<Snapshot> {
    let mut registry = Vec::new();
    let mut selected = BTreeSet::new();
    for package in requested {
        let package = match package {
            RequestedPackage::Registry(package) => package,
            RequestedPackage::LockOnly(LockOnlyPackage {
                name,
                version,
                source,
            }) => {
                let source = source.as_deref();
                if source.is_some_and(|source| !source.starts_with("git+")) {
                    return Err("Registry packages need source or notice verification".into());
                }
                index.package((name, version, source))?;
                continue;
            }
        };
        if !(package.sources || package.notices) {
            return Err("Registry snapshot package needs sources or notices".into());
        }
        if package.notices && notice_directory.is_none() {
            return Err("Registry snapshot notices need a notice directory".into());
        }
        if !selected.insert((
            &package.name,
            &package.version,
            &package.source,
            Path::new(&package.manifest_path),
        )) {
            return Err("Registry snapshot contains duplicate package requests".into());
        }
        registry.push(package);
    }

    let mut retained = notice_directory
        .map(|directory| load_retained(workspace_root, directory))
        .transpose()?;
    Index::check_selection(
        registry
            .iter()
            .filter(|package| package.notices)
            .map(|package| (package.name.as_str(), package.version.as_str())),
    )?;
    let mut packages = Vec::with_capacity(registry.len());
    let mut notice_archives = Vec::new();
    for package in registry {
        let request = PackageRequest {
            name: &package.name,
            version: &package.version,
            source: &package.source,
            manifest_path: Path::new(&package.manifest_path),
        };
        let mut archive = verify_package(
            index,
            &request,
            package.sources,
            package.notices.then_some(NoticeScope::TopLevel),
            retained
                .as_mut()
                .filter(|_| package.notices)
                .map(|(index, _)| index),
        )?;
        packages.push(SnapshotPackage {
            package: include_keys.then(|| package.key()),
            // Keep the checkout path local while distinguishing distinct cache entries.
            cache_id: sha256_hex(archive.crate_path.as_os_str().as_encoded_bytes()),
            checksum: archive.checksum.clone(),
            inputs: archive.inputs.take().map(|files| {
                files
                    .into_iter()
                    .map(|(path, digest)| (path, hex::encode(digest)))
                    .collect()
            }),
        });
        if package.notices {
            notice_archives.push((archive, request.source));
        }
    }
    let notices = if let Some((index, retained_files)) = retained {
        index.require_consumed()?;
        render_notices(notice_archives.into_iter(), retained_files)?
    } else {
        CapturedNotices {
            files: BTreeMap::new(),
            retained: BTreeMap::new(),
        }
    };
    Ok(Snapshot {
        lock_digest: sha256_hex(lock_bytes),
        packages,
        notices,
    })
}
