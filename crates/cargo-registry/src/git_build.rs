use crate::{
    LockIndex, Result, git_checkout, is_link, sha256_hex,
    workspace::{build_path, fallback_build_script, read_input},
};
use serde::{Deserialize, Serialize};
use sha1::{Digest, Sha1};
use std::{
    collections::{BTreeMap, BTreeSet, btree_map::Entry},
    fs,
    path::{Path, PathBuf},
};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct GitPackage {
    name: String,
    version: String,
    source: String,
    manifest_path: String,
    #[serde(skip_serializing)]
    build_scripts: Vec<PathBuf>,
}

#[derive(Serialize)]
pub(crate) struct GitSource {
    package: GitPackage,
    checkout: PathBuf,
    cache_id: String,
    inputs: BTreeMap<String, String>,
}

struct PackageScope {
    package: GitPackage,
    directory: PathBuf,
    extras: BTreeSet<String>,
    required: BTreeSet<String>,
    manifest: String,
    manifest_bytes: Vec<u8>,
    inputs: BTreeMap<String, String>,
}

// Build products and source-control internals are outside the crate's source scope.
const EXCLUDED: &[&str] = &[
    ".git",
    ".jj",
    "target",
    ".native-build",
    "Artifacts",
    "ThirdParty",
    "__pycache__",
];

impl PackageScope {
    fn new(checkout: &Path, package: GitPackage) -> Result<Self> {
        let manifest = Path::new(&package.manifest_path).strip_prefix(checkout)?;
        let directory = manifest
            .parent()
            .ok_or("Git dependency requires a crate directory")?;
        let input = read_input(checkout, manifest)?
            .ok_or("Build input must be a regular file in the pinned Git tree")?;
        let manifest_name = tree_name(manifest)?;
        let mut required = BTreeSet::from([manifest_name.clone()]);
        if let Some(script) =
            fallback_build_script(checkout, directory, &input.bytes, &package.build_scripts)?
            && (script.required || read_input(checkout, &script.relative)?.is_some())
        {
            required.insert(tree_name(&script.relative)?);
        }
        for script in &package.build_scripts {
            let source = build_path(checkout, directory, script)?;
            required.insert(tree_name(&source)?);
        }
        let extras = directory
            .ancestors()
            .skip(1)
            .map(|ancestor| tree_name(&ancestor.join("Cargo.toml")))
            .chain(required.iter().cloned().map(Ok))
            .collect::<Result<_>>()?;
        Ok(Self {
            directory: directory.to_owned(),
            package,
            extras,
            required,
            manifest: manifest_name,
            manifest_bytes: input.bytes,
            inputs: BTreeMap::new(),
        })
    }

    fn selects(&self, path: &Path, name: &str) -> bool {
        self.extras.contains(name)
            || path.strip_prefix(&self.directory).is_ok_and(|suffix| {
                !suffix
                    .iter()
                    .any(|part| EXCLUDED.iter().any(|name| part == *name))
            })
    }
}

pub(crate) fn capture_git(
    index: &LockIndex<'_>,
    selected: Vec<GitPackage>,
) -> Result<Vec<GitSource>> {
    let mut groups = BTreeMap::<_, Vec<_>>::new();
    let mut identities = BTreeSet::new();
    let mut roots = BTreeMap::new();
    for package in selected {
        if !identities.insert((
            package.name.clone(),
            package.version.clone(),
            package.source.clone(),
            package.manifest_path.clone(),
        )) {
            return Err("Cargo Git snapshot contains duplicate package requests".into());
        }
        index.package((&package.name, &package.version, Some(&package.source)))?;
        let revision = package
            .source
            .strip_prefix("git+")
            .and_then(|source| source.split_once('#').map(|(_, revision)| revision))
            .ok_or("Git dependency requires a full immutable commit SHA")?
            .to_owned();
        let manifest = Path::new(&package.manifest_path);
        if !manifest.is_absolute() || manifest.file_name().is_none_or(|name| name != "Cargo.toml") {
            return Err("Cargo Git dependency must have an ordinary manifest".into());
        }
        let directory = manifest
            .parent()
            .ok_or("Git dependency requires a crate directory")?;
        let root = match roots.entry((directory.to_owned(), revision.clone())) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => {
                entry.insert(git_checkout::checkout_root(directory, &revision)?)
            }
        };
        groups
            .entry((root.clone(), revision))
            .or_default()
            .push(package);
    }
    let mut captured = Vec::new();
    for ((root, revision), packages) in groups {
        git_checkout::check_clean(&root)?;
        let scopes = packages
            .into_iter()
            .map(|package| PackageScope::new(&root, package))
            .collect::<Result<Vec<_>>>()?;
        captured.extend(capture_checkout(&root, &revision, scopes)?);
    }
    Ok(captured)
}

fn capture_checkout(
    root: &Path,
    revision: &str,
    mut scopes: Vec<PackageScope>,
) -> Result<Vec<GitSource>> {
    let mut worktree = BTreeSet::new();
    let mut searched = BTreeSet::new();
    let mut query = BTreeSet::new();
    for scope in &scopes {
        if searched.insert(scope.directory.as_path()) {
            inventory(root, &scope.directory, &mut worktree)?;
        }
        if !scope.directory.as_os_str().is_empty() {
            query.insert(tree_name(&scope.directory)?);
        }
        query.extend(scope.extras.iter().cloned());
    }
    let paths = if searched.contains(Path::new("")) {
        Vec::new()
    } else {
        query.iter().map(String::as_str).collect()
    };
    let tree = git_checkout::tree(root, revision, &paths)?;
    for entry in tree
        .split(|byte| *byte == 0)
        .filter(|entry| !entry.is_empty())
    {
        let record = std::str::from_utf8(entry).map_err(|_| "Git source names must be UTF-8")?;
        let (metadata, name) = record
            .split_once('\t')
            .ok_or("Invalid pinned Git tree record")?;
        let path = Path::new(name);
        if tree_name(path)? != name {
            return Err("Unsafe relative Git source path".into());
        }
        let selections: Vec<_> = scopes
            .iter_mut()
            .filter(|scope| scope.selects(path, name))
            .collect();
        if selections.is_empty() {
            continue;
        }
        let mut fields = metadata.split(' ');
        let [Some("100644" | "100755"), Some("blob"), Some(digest), None] =
            std::array::from_fn(|_| fields.next())
        else {
            return Err("Selected Git source contains unsupported links or submodules".into());
        };
        let input = read_input(root, path)?.ok_or("Selected Git source must be a regular file")?;
        let mut blob = Sha1::new();
        blob.update(format!("blob {}\0", input.bytes.len()));
        blob.update(&input.bytes);
        if hex::encode(blob.finalize()) != digest {
            return Err("Git source bytes differ from the pinned commit".into());
        }
        worktree.remove(name);
        for scope in selections {
            if name == scope.manifest && input.bytes != scope.manifest_bytes {
                return Err(
                    "Git source bytes differ from the manifest used to select build inputs".into(),
                );
            }
            scope.inputs.insert(name.to_owned(), input.digest.clone());
        }
    }
    if !worktree.is_empty() {
        return Err("Git source includes uncommitted build inputs".into());
    }
    let mut captured = Vec::new();
    for scope in scopes {
        if scope
            .required
            .iter()
            .any(|name| !scope.inputs.contains_key(name))
        {
            return Err("Build input must be a regular file in the pinned Git tree".into());
        }
        for path in scope
            .extras
            .iter()
            .filter(|name| !scope.inputs.contains_key(*name))
        {
            if read_input(root, Path::new(path))?.is_some() {
                return Err("Git source includes uncommitted build inputs".into());
            }
        }
        captured.push(GitSource {
            package: scope.package,
            checkout: root.to_owned(),
            cache_id: sha256_hex(root.as_os_str().as_encoded_bytes()),
            inputs: scope.inputs,
        });
    }
    Ok(captured)
}

fn tree_name(path: &Path) -> Result<String> {
    let raw = path.to_str().ok_or("Git source names must be UTF-8")?;
    let name = raw.replace(std::path::MAIN_SEPARATOR, "/");
    if name.contains(['\\', ':', '\0'])
        || name.split('/').any(|part| matches!(part, "" | "." | ".."))
    {
        return Err("Unsafe relative Git source path".into());
    }
    Ok(name)
}

fn inventory(root: &Path, directory: &Path, names: &mut BTreeSet<String>) -> Result<()> {
    let mut directories = vec![directory.to_owned()];
    while let Some(directory) = directories.pop() {
        for entry in fs::read_dir(root.join(&directory))? {
            let entry = entry?;
            let leaf = entry.file_name();
            if EXCLUDED.iter().any(|name| leaf == *name) {
                continue;
            }
            let path = directory.join(leaf);
            let entry_path = entry.path();
            if path == Path::new(".cargo-ok") && !entry_path.is_dir() {
                // Cargo's untracked root completion marker is outside the source inventory.
                continue;
            }
            let metadata = fs::symlink_metadata(entry_path)?;
            if is_link(&metadata) {
                return Err("Git source contains a link".into());
            }
            if metadata.is_dir() {
                directories.push(path);
            } else {
                names.insert(tree_name(&path)?);
            }
        }
    }
    Ok(())
}
