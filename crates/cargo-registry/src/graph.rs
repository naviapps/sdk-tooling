use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    path::{Path, PathBuf},
};

#[derive(Deserialize, PartialEq, Serialize)]
struct Package {
    id: String,
    name: String,
    version: String,
    #[serde(flatten)]
    descriptor: Map<String, Value>,
}

impl Package {
    fn sort_key(&self) -> (&str, &str, &str) {
        let source = self.descriptor.get("source").and_then(Value::as_str);
        (&self.name, &self.version, source.unwrap_or_default())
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
struct Selection {
    roots: BTreeSet<String>,
    targets: BTreeSet<String>,
}

#[derive(Deserialize)]
struct Request {
    metadata: BTreeMap<String, String>,
    selections: Vec<Selection>,
}

#[derive(Serialize)]
struct Graph<'a> {
    #[serde(flatten)]
    selection: &'a Selection,
    packages: Vec<&'a Package>,
    workspace: BTreeSet<&'a str>,
    features: BTreeMap<&'a str, BTreeMap<&'a str, Vec<&'a str>>>,
}

impl<'a> Graph<'a> {
    fn add_target(
        &mut self,
        selected: &mut HashMap<&'a str, &'a Package>,
        name: &'a str,
        target: &Target<'a>,
        roots: &BTreeSet<String>,
    ) -> Result<()> {
        let mut pending = Vec::new();
        for root in roots {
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
                self.packages.push(package);
            }
            if members.contains(id) {
                self.workspace.insert(id);
            }
            let mut features: Vec<_> = node.features.iter().map(String::as_str).collect();
            features.sort_unstable();
            self.features.entry(id).or_default().insert(name, features);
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
    let Request {
        metadata,
        selections,
    } = serde_json::from_slice(input).map_err(|_| "Invalid Cargo graph selection request")?;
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
    for selection in &selections {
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
        for name in &selection.targets {
            let (&name, target) = targets
                .get_key_value(name.as_str())
                .ok_or("Missing Cargo metadata for selected target")?;
            graph.add_target(&mut selected, name, target, &selection.roots)?;
        }
        graph.packages.sort_by_key(|package| package.sort_key());
        graphs.push(graph);
    }
    // Serialize while the selected descriptors still borrow from the metadata.
    Ok(serde_json::to_vec(&graphs)?)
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
