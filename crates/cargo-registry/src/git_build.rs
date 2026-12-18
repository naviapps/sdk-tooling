use crate::{
    Lock, LockIndex, Notice, PackageRequest, Result, git_checkout, is_link, sha256_hex,
    workspace::{build_path, fallback_build_script, input_file, read_input},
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

/// A locked Git package and explicit paths to verify outside or inside its crate.
pub struct GitBuildRequest<'a> {
    pub package: PackageRequest<'a>,
    /// Exact, portable checkout-relative paths whose files may be absent.
    pub optional_files: &'a [String],
    /// Exact, portable checkout-relative paths to return as original notices.
    pub required_files: &'a [String],
}

#[derive(Debug, PartialEq, Eq)]
pub struct VerifiedGitBuild {
    pub checkout: PathBuf,
    pub notices: Vec<Notice>,
}

/// Verify Git build sources and capture required original notices in request order.
///
/// The entire selected crate, apart from Git metadata and the untracked root
/// Cargo marker, is verified against the pinned commit. Each package's notices
/// are ordered by path and come from the same bytes used to verify its checkout.
pub fn verify_git_build_sources(
    lock_bytes: &[u8],
    requests: &[GitBuildRequest<'_>],
) -> Result<Vec<VerifiedGitBuild>> {
    let lock = Lock::parse(lock_bytes)?;
    let selected = requests
        .iter()
        .map(|request| {
            let package = &request.package;
            let manifest_path = package
                .manifest_path
                .to_str()
                .ok_or("Git source names must be UTF-8")?
                .to_owned();
            Ok(Selection {
                package: GitPackage {
                    name: package.name.to_owned(),
                    version: package.version.to_owned(),
                    source: package.source.to_owned(),
                    manifest_path,
                    build_scripts: Vec::new(),
                },
                build: Some(request),
            })
        })
        .collect::<Result<Vec<_>>>()?;
    let mut captured = capture(&lock.index(), selected, &[".git"])?;
    captured.sort_unstable_by_key(|source| source.position);
    Ok(captured
        .into_iter()
        .map(|source| VerifiedGitBuild {
            checkout: source.checkout,
            notices: source.notices,
        })
        .collect())
}

struct Selection<'a> {
    package: GitPackage,
    build: Option<&'a GitBuildRequest<'a>>,
}

struct PackageScope {
    directory: PathBuf,
    extras: BTreeSet<String>,
    required: BTreeSet<String>,
    manifest: Option<(String, Vec<u8>)>,
    original_paths: BTreeSet<String>,
    captured: CapturedSource,
}

struct CapturedSource {
    position: usize,
    package: GitPackage,
    checkout: PathBuf,
    inputs: BTreeMap<String, String>,
    notices: Vec<Notice>,
}

// Build products and source-control internals are outside the crate's source scope.
const SNAPSHOT_EXCLUDED: &[&str] = &[
    ".git",
    ".jj",
    "target",
    ".native-build",
    "Artifacts",
    "ThirdParty",
    "__pycache__",
];

impl PackageScope {
    fn new(checkout: &Path, position: usize, selection: Selection<'_>) -> Result<Self> {
        let Selection { package, build } = selection;
        let manifest = Path::new(&package.manifest_path).strip_prefix(checkout)?;
        let directory = manifest
            .parent()
            .ok_or("Git dependency requires a crate directory")?
            .to_owned();
        let mut scope = Self {
            directory,
            extras: BTreeSet::new(),
            required: BTreeSet::from([tree_name(manifest)?]),
            manifest: None,
            original_paths: BTreeSet::new(),
            captured: CapturedSource {
                position,
                package,
                checkout: checkout.to_owned(),
                inputs: BTreeMap::new(),
                notices: Vec::new(),
            },
        };
        if let Some(request) = build {
            scope.original_paths = explicit_paths(request.required_files)?;
            scope.required.extend(scope.original_paths.iter().cloned());
            scope.extras = explicit_paths(request.optional_files)?;
        } else {
            scope.configure_snapshot()?;
        }
        scope.extras.extend(scope.required.iter().cloned());
        Ok(scope)
    }

    fn configure_snapshot(&mut self) -> Result<()> {
        let checkout = &self.captured.checkout;
        let package = &self.captured.package;
        let directory = &self.directory;
        let manifest = directory.join("Cargo.toml");
        let input = read_input(checkout, &manifest)?
            .ok_or("Build input must be a regular file in the pinned Git tree")?;
        if let Some(script) =
            fallback_build_script(checkout, directory, &input.bytes, &package.build_scripts)?
            && (script.required || input_file(checkout, &script.relative, false)?.is_some())
        {
            self.required.insert(tree_name(&script.relative)?);
        }
        for script in &package.build_scripts {
            let source = build_path(checkout, directory, script)?;
            self.required.insert(tree_name(&source)?);
        }
        self.extras = directory
            .ancestors()
            .skip(1)
            .map(|ancestor| tree_name(&ancestor.join("Cargo.toml")))
            .collect::<Result<_>>()?;
        self.manifest = Some((tree_name(&manifest)?, input.bytes));
        Ok(())
    }

    fn selects(&self, path: &Path, name: &str, excluded: &[&str]) -> bool {
        self.extras.contains(name)
            || path.strip_prefix(&self.directory).is_ok_and(|suffix| {
                !suffix
                    .iter()
                    .any(|part| excluded.iter().any(|name| part == *name))
            })
    }
}

pub(crate) fn capture_git(
    index: &LockIndex<'_>,
    selected: Vec<GitPackage>,
) -> Result<Vec<GitSource>> {
    let selected = selected
        .into_iter()
        .map(|package| Selection {
            package,
            build: None,
        })
        .collect();
    Ok(capture(index, selected, SNAPSHOT_EXCLUDED)?
        .into_iter()
        .map(|source| GitSource {
            package: source.package,
            cache_id: sha256_hex(source.checkout.as_os_str().as_encoded_bytes()),
            checkout: source.checkout,
            inputs: source.inputs,
        })
        .collect())
}

fn capture(
    index: &LockIndex<'_>,
    selected: Vec<Selection<'_>>,
    excluded: &[&str],
) -> Result<Vec<CapturedSource>> {
    let mut groups = BTreeMap::<_, Vec<_>>::new();
    let mut identities = BTreeSet::new();
    let mut roots = BTreeMap::new();
    for (position, selection) in selected.into_iter().enumerate() {
        let package = &selection.package;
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
            .push((position, selection));
    }
    let mut captured = Vec::new();
    for ((root, revision), packages) in groups {
        git_checkout::check_clean(&root)?;
        let scopes = packages
            .into_iter()
            .map(|(position, selection)| PackageScope::new(&root, position, selection))
            .collect::<Result<Vec<_>>>()?;
        captured.extend(capture_checkout(&root, &revision, scopes, excluded)?);
    }
    Ok(captured)
}

fn capture_checkout(
    root: &Path,
    revision: &str,
    mut scopes: Vec<PackageScope>,
    excluded: &[&str],
) -> Result<Vec<CapturedSource>> {
    let mut worktree = BTreeSet::new();
    let mut searched = BTreeSet::new();
    let mut query = BTreeSet::new();
    for scope in &scopes {
        if searched.insert(scope.directory.as_path()) {
            inventory(root, &scope.directory, excluded, &mut worktree)?;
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
            .filter(|scope| scope.selects(path, name, excluded))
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
        let file =
            input_file(root, path, true)?.ok_or("Selected Git source must be a regular file")?;
        let bytes = fs::read(file)?;
        let mut blob = Sha1::new();
        blob.update(format!("blob {}\0", bytes.len()));
        blob.update(&bytes);
        if hex::encode(blob.finalize()) != digest {
            return Err("Git source bytes differ from the pinned commit".into());
        }
        worktree.remove(name);
        let mut digest = None;
        for scope in selections {
            scope.extras.remove(name);
            scope.required.remove(name);
            if let Some((manifest, manifest_bytes)) = &scope.manifest {
                if name == manifest && &bytes != manifest_bytes {
                    return Err(
                        "Git source bytes differ from the manifest used to select build inputs"
                            .into(),
                    );
                }
                scope.captured.inputs.insert(
                    name.to_owned(),
                    digest.get_or_insert_with(|| sha256_hex(&bytes)).clone(),
                );
            } else if scope.original_paths.remove(name) {
                scope.captured.notices.push(Notice {
                    path: name.to_owned(),
                    contents: bytes.clone(),
                });
            }
        }
    }
    if !worktree.is_empty() {
        return Err("Git source includes uncommitted build inputs".into());
    }
    let mut captured = Vec::new();
    for mut scope in scopes {
        if !scope.original_paths.is_empty() {
            return Err("Git dependency is missing required original notices".into());
        }
        if !scope.required.is_empty() {
            return Err("Build input must be a regular file in the pinned Git tree".into());
        }
        let require_parent_directories = scope.manifest.is_none();
        for path in scope.extras {
            if input_file(root, Path::new(&path), require_parent_directories)?.is_some() {
                return Err("Git source includes uncommitted build inputs".into());
            }
        }
        scope
            .captured
            .notices
            .sort_unstable_by(|a, b| a.path.cmp(&b.path));
        captured.push(scope.captured);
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

fn explicit_paths(names: &[String]) -> Result<BTreeSet<String>> {
    names
        .iter()
        .map(|name| {
            if tree_name(Path::new(name))? != *name {
                return Err("Unsafe relative Git source path".into());
            }
            Ok(name.clone())
        })
        .collect()
}

fn inventory(
    root: &Path,
    directory: &Path,
    excluded: &[&str],
    names: &mut BTreeSet<String>,
) -> Result<()> {
    let mut directories = vec![directory.to_owned()];
    while let Some(directory) = directories.pop() {
        for entry in fs::read_dir(root.join(&directory))? {
            let entry = entry?;
            let leaf = entry.file_name();
            if excluded.iter().any(|name| leaf == *name) {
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
