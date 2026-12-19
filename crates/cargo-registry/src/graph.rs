use crate::{Lock, Result, inspection::capture_limited};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap, btree_map::Entry},
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

#[derive(Clone, Deserialize, PartialEq, Serialize)]
pub(super) struct Package {
    pub(super) id: String,
    pub(super) name: String,
    pub(super) version: String,
    #[serde(flatten)]
    pub(super) descriptor: Map<String, Value>,
}

impl Package {
    fn sort_key(&self) -> (&str, &str, &str) {
        (&self.name, &self.version, self.source().unwrap_or_default())
    }

    pub(super) fn source(&self) -> Option<&str> {
        self.descriptor.get("source").and_then(Value::as_str)
    }
}

#[derive(Deserialize)]
pub(super) struct DependencyKind {
    pub(super) kind: Option<String>,
}

#[derive(Deserialize)]
pub(super) struct Dependency {
    pub(super) pkg: String,
    pub(super) dep_kinds: Vec<DependencyKind>,
}

#[derive(Deserialize)]
struct Node {
    id: String,
    deps: Vec<Dependency>,
    #[serde(default)]
    features: Vec<String>,
}

#[derive(Deserialize)]
struct Resolve {
    nodes: Vec<Node>,
}

#[derive(Deserialize)]
struct Metadata {
    workspace_root: PathBuf,
    packages: Vec<Package>,
    workspace_members: Vec<String>,
    resolve: Resolve,
}

struct Target<'a> {
    packages: HashMap<&'a str, &'a Package>,
    members: &'a [String],
    nodes: HashMap<&'a str, &'a Node>,
}

impl<'a> From<&'a Metadata> for Target<'a> {
    fn from(metadata: &'a Metadata) -> Self {
        Self {
            packages: metadata
                .packages
                .iter()
                .map(|p| (p.id.as_str(), p))
                .collect(),
            members: &metadata.workspace_members,
            nodes: metadata
                .resolve
                .nodes
                .iter()
                .map(|n| (n.id.as_str(), n))
                .collect(),
        }
    }
}

#[derive(Deserialize, Serialize)]
pub(super) struct Selection {
    pub(super) roots: BTreeSet<String>,
    pub(super) targets: BTreeSet<String>,
}

#[derive(Deserialize)]
pub(super) struct Request {
    metadata: Option<BTreeMap<String, String>>,
    cargo_metadata: Option<CargoMetadata>,
    selections: Vec<Selection>,
}

impl Request {
    pub(super) fn with_cargo(cargo_metadata: CargoMetadata, selection: Selection) -> Self {
        Self {
            metadata: None,
            cargo_metadata: Some(cargo_metadata),
            selections: vec![selection],
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct CargoMetadata {
    cargo: PathBuf,
    #[serde(default)]
    clear_env: bool,
    set: BTreeMap<String, String>,
    remove: Vec<String>,
}

impl CargoMetadata {
    pub(super) fn with_environment(cargo: PathBuf, environment: BTreeMap<String, String>) -> Self {
        Self {
            cargo,
            clear_env: true,
            set: environment,
            remove: Vec::new(),
        }
    }

    pub(super) fn output(&self, cwd: &Path, target: &str) -> Result<Vec<u8>> {
        const MAX_METADATA_BYTES: u64 = 64 * 1024 * 1024;
        if !self.cargo.is_absolute() {
            return Err("Cargo metadata requires an absolute executable path".into());
        }
        let mut command = Command::new(&self.cargo);
        command.current_dir(cwd).stderr(Stdio::piped());
        if self.clear_env {
            command.env_clear();
        }
        for name in &self.remove {
            command.env_remove(name);
        }
        command.envs(&self.set).args([
            "metadata",
            "--locked",
            "--offline",
            "--format-version",
            "1",
            "--filter-platform",
            target,
        ]);
        capture_limited(command, "Cargo metadata", MAX_METADATA_BYTES)
    }

    fn read(
        self,
        root: &Path,
        cwd: &Path,
        selections: &[Selection],
    ) -> Result<BTreeMap<String, Metadata>> {
        let mut metadata = BTreeMap::new();
        for target in selections.iter().flat_map(|selection| &selection.targets) {
            if let Entry::Vacant(entry) = metadata.entry(target.clone()) {
                let output = self.output(cwd, target)?;
                entry.insert(parse_metadata(root, &output)?);
            }
        }
        Ok(metadata)
    }
}

pub(super) type Features = BTreeMap<String, Vec<String>>;

#[derive(Serialize)]
pub(super) struct Graph {
    #[serde(flatten)]
    pub(super) selection: Selection,
    pub(super) packages: Vec<Package>,
    pub(super) workspace: BTreeSet<String>,
    pub(super) features: BTreeMap<String, Features>,
}

impl Graph {
    fn add_target<'a>(
        &mut self,
        selected: &mut HashMap<&'a str, &'a Package>,
        name: &str,
        target: &Target<'a>,
    ) -> Result<()> {
        let mut pending = Vec::new();
        for root in &self.selection.roots {
            let mut matching = target.members.iter().filter_map(|id| {
                let package = target.packages.get(id.as_str())?;
                (package.name == *root).then_some(id.as_str())
            });
            match (matching.next(), matching.next()) {
                (Some(id), None) => pending.push(id),
                _ => {
                    return Err(
                        format!("Missing unambiguous selected workspace package: {root}").into(),
                    );
                }
            }
        }
        let members: BTreeSet<_> = target.members.iter().map(String::as_str).collect();
        let mut visited = BTreeSet::new();
        while let Some(id) = pending.pop() {
            if !visited.insert(id) {
                continue;
            }
            let package = *target
                .packages
                .get(id)
                .ok_or("Missing Cargo package descriptor")?;
            let node = target.nodes.get(id).ok_or("Missing Cargo resolve node")?;
            if let Some(previous) = selected.insert(id, package) {
                if previous != package {
                    return Err("Cargo package descriptor changed between targets".into());
                }
            } else {
                // Existing receipts use a stable package sort after depth-first traversal.
                self.packages.push(package.clone());
            }
            if members.contains(id) {
                self.workspace.insert(id.to_owned());
            }
            let mut features = node.features.clone();
            features.sort_unstable();
            self.features
                .entry(id.to_owned())
                .or_default()
                .insert(name.to_owned(), features);
            pending.extend(node.deps.iter().filter_map(|dependency| {
                dependency
                    .dep_kinds
                    .iter()
                    .any(|kind| matches!(kind.kind.as_deref(), None | Some("build")))
                    .then_some(dependency.pkg.as_str())
            }));
        }
        Ok(())
    }
}

/// Admit locked Cargo metadata and select each requested normal and build graph.
pub fn select_graphs(root: &Path, input: &[u8]) -> Result<Vec<u8>> {
    let request =
        serde_json::from_slice(input).map_err(|_| "Invalid Cargo graph selection request")?;
    Ok(serde_json::to_vec(&select(root, root, request)?)?)
}

/// Select one normal and build graph and admit its workspace and Git lock identities.
/// Provide the canonical workspace root and the output of locked, platform-filtered Cargo
/// metadata for each target. Registry archive admission belongs to the notice renderer.
pub fn select_locked_graph_from_metadata<'a>(
    root: &Path,
    lock: &[u8],
    roots: &[&str],
    documents: impl IntoIterator<Item = (&'a str, &'a [u8])>,
) -> Result<Vec<u8>> {
    let mut metadata = BTreeMap::new();
    for (target, document) in documents {
        let Entry::Vacant(entry) = metadata.entry(target.to_owned()) else {
            return Err("Duplicate Cargo metadata target".into());
        };
        entry.insert(parse_metadata(root, document)?);
    }
    let selection = Selection {
        roots: roots.iter().map(|root| (*root).to_owned()).collect(),
        targets: metadata.keys().cloned().collect(),
    };
    let graph = select_graph(selection, &index_targets(&metadata))?;
    let lock = Lock::parse(lock)?;
    let index = lock.index();
    for package in &graph.packages {
        let source = match package.descriptor.get("source") {
            None | Some(Value::Null) => None,
            Some(Value::String(source)) if source.starts_with("git+") => Some(source.as_str()),
            Some(Value::String(_)) => continue,
            _ => return Err("Invalid Cargo package source".into()),
        };
        index.package((&package.name, &package.version, source))?;
    }
    Ok(serde_json::to_vec(&graph)?)
}

pub(super) fn select(
    root: &Path,
    cwd: &Path,
    Request {
        metadata,
        cargo_metadata,
        selections,
    }: Request,
) -> Result<Vec<Graph>> {
    let metadata = match (metadata, cargo_metadata) {
        (Some(documents), None) => documents
            .into_iter()
            .map(|(name, document)| Ok((name, parse_metadata(root, document.as_bytes())?)))
            .collect::<std::result::Result<_, &str>>()?,
        (None, Some(cargo)) => cargo.read(root, cwd, &selections)?,
        _ => return Err("Select exactly one source of Cargo metadata".into()),
    };
    let targets = index_targets(&metadata);
    selections
        .into_iter()
        .map(|selection| select_graph(selection, &targets))
        .collect()
}

fn index_targets(metadata: &BTreeMap<String, Metadata>) -> BTreeMap<&str, Target<'_>> {
    metadata
        .iter()
        .map(|(name, metadata)| (name.as_str(), Target::from(metadata)))
        .collect()
}

fn select_graph(selection: Selection, targets: &BTreeMap<&str, Target<'_>>) -> Result<Graph> {
    if selection.roots.is_empty() || selection.targets.is_empty() {
        return Err("Select package names and at least one target".into());
    }
    let mut graph = Graph {
        selection,
        packages: Vec::new(),
        workspace: BTreeSet::new(),
        features: BTreeMap::new(),
    };
    let mut selected = HashMap::new();
    for name in graph.selection.targets.clone() {
        let (&name, target) = targets
            .get_key_value(name.as_str())
            .ok_or("Missing Cargo metadata for selected target")?;
        graph.add_target(&mut selected, name, target)?;
    }
    graph
        .packages
        .sort_by(|left, right| left.sort_key().cmp(&right.sort_key()));
    Ok(graph)
}

fn parse_metadata(root: &Path, document: &[u8]) -> std::result::Result<Metadata, &'static str> {
    let metadata: Metadata =
        serde_json::from_slice(document).map_err(|_| "Invalid Cargo metadata")?;
    require_workspace(root, &metadata.workspace_root)?;
    Ok(metadata)
}

pub(super) fn require_workspace(
    root: &Path,
    reported: &Path,
) -> std::result::Result<(), &'static str> {
    if reported
        .canonicalize()
        .is_ok_and(|workspace| workspace == root)
    {
        Ok(())
    } else {
        Err("Cargo resolved a different workspace root")
    }
}
