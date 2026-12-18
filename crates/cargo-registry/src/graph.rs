use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

#[derive(Deserialize, PartialEq, Serialize)]
struct Package {
    id: String,
    name: String,
    #[serde(flatten)]
    descriptor: Map<String, Value>,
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

#[derive(Deserialize)]
struct Selection {
    roots: Vec<String>,
    targets: Vec<String>,
}

#[derive(Deserialize)]
struct Request {
    metadata: BTreeMap<String, Metadata>,
    selections: Vec<Selection>,
}

#[derive(Default, Serialize)]
struct Graph<'a> {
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
        roots: &[String],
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

/// Select the normal and build dependency closure for each requested Cargo graph.
pub fn select_graphs(input: &[u8]) -> Result<Vec<u8>> {
    let request: Request =
        serde_json::from_slice(input).map_err(|_| "Invalid Cargo graph selection request")?;
    let targets: BTreeMap<_, _> = request
        .metadata
        .iter()
        .map(|(name, metadata)| (name.as_str(), Target::from(metadata)))
        .collect();
    let mut graphs = Vec::new();
    for selection in &request.selections {
        let mut graph = Graph::default();
        let mut selected = HashMap::new();
        for name in &selection.targets {
            let (&name, target) = targets
                .get_key_value(name.as_str())
                .ok_or("Missing Cargo metadata for selected target")?;
            graph.add_target(&mut selected, name, target, &selection.roots)?;
        }
        graphs.push(graph);
    }
    // Serialize while the selected descriptors still borrow from the metadata.
    Ok(serde_json::to_vec(&graphs)?)
}
