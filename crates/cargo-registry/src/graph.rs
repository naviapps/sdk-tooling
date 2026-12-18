use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    path::{Path, PathBuf},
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
struct DependencyKind {
    kind: Option<String>,
}

#[derive(Deserialize)]
struct Dependency {
    pkg: String,
    dep_kinds: Vec<DependencyKind>,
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
    metadata: BTreeMap<String, String>,
    selections: Vec<Selection>,
}

pub(super) type Features = BTreeMap<String, Vec<String>>;

#[derive(Deserialize, Serialize)]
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
    Ok(serde_json::to_vec(&select(root, request)?)?)
}

pub(super) fn select(
    root: &Path,
    Request {
        metadata,
        selections,
    }: Request,
) -> Result<Vec<Graph>> {
    let metadata: BTreeMap<_, _> = metadata
        .into_iter()
        .map(|(name, document)| {
            let metadata: Metadata =
                serde_json::from_str(&document).map_err(|_| "Invalid Cargo metadata")?;
            require_workspace(root, &metadata.workspace_root)?;
            Ok((name, metadata))
        })
        .collect::<std::result::Result<_, &str>>()?;
    let targets: BTreeMap<_, _> = metadata
        .iter()
        .map(|(name, metadata)| (name.as_str(), Target::from(metadata)))
        .collect();
    let mut graphs = Vec::new();
    for selection in selections {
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
        graphs.push(graph);
    }
    Ok(graphs)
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
