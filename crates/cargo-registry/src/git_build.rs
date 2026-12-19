use crate::{
    Lock, LockIndex, Notice, PackageRequest, Result, VerifiedPackage, git_checkout, is_link,
    sha256_hex,
    workspace::{build_path, fallback_build_script, input_file, read_input, strip_source_root},
};
use sha1::{Digest, Sha1};
use std::{
    borrow::Cow,
    collections::{BTreeMap, BTreeSet, btree_map::Entry},
    fs, io,
    path::{Component, Path, PathBuf},
};

pub(crate) struct GitPackage {
    pub(crate) name: String,
    pub(crate) version: String,
    pub(crate) source: String,
    pub(crate) manifest_path: String,
    pub(crate) build_scripts: Vec<PathBuf>,
}

pub(crate) struct GitSource {
    pub(crate) package: GitPackage,
    pub(crate) checkout: PathBuf,
    pub(crate) cache_id: String,
    pub(crate) inputs: BTreeMap<String, String>,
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

/// A locked Git package and Cargo metadata's optional upstream license-file.
pub struct GitNoticeRequest<'a> {
    pub package: PackageRequest<'a>,
    pub license_file: Option<&'a str>,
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
    verify_git_build_sources_in_environment(lock_bytes, requests, None)
}

/// Verify Git build sources with an explicit process environment for Git inspection.
pub fn verify_git_build_sources_with_environment(
    lock_bytes: &[u8],
    requests: &[GitBuildRequest<'_>],
    environment: &git_checkout::Environment,
) -> Result<Vec<VerifiedGitBuild>> {
    verify_git_build_sources_in_environment(lock_bytes, requests, Some(environment))
}

fn verify_git_build_sources_in_environment(
    lock_bytes: &[u8],
    requests: &[GitBuildRequest<'_>],
    environment: Option<&git_checkout::Environment>,
) -> Result<Vec<VerifiedGitBuild>> {
    let lock = Lock::parse(lock_bytes)?;
    let selected = requests
        .iter()
        .map(|request| Selection::request(&request.package, SelectionMode::Build(request)))
        .collect::<Result<Vec<_>>>()?;
    let mut captured = capture(&lock.index(), selected, &[".git"], environment)?;
    captured.sort_unstable_by_key(|source| source.position);
    Ok(captured
        .into_iter()
        .map(|source| VerifiedGitBuild {
            checkout: source.checkout,
            notices: source.notices,
        })
        .collect())
}

/// Verify locked Git checkouts and capture each package's original notices in request order.
///
/// Notices include matching files recursively within the crate, top-level files in
/// the nearest ancestor workspace, and the declared license-file. Paths are
/// relative to that workspace, or to the crate when there is no ancestor workspace.
/// The caller can enforce its own policy for packages without notices.
pub fn verify_git_package_notices(
    lock_bytes: &[u8],
    requests: &[GitNoticeRequest<'_>],
) -> Result<Vec<VerifiedPackage>> {
    let lock = Lock::parse(lock_bytes)?;
    let selected = requests
        .iter()
        .map(|request| {
            Selection::request(
                &request.package,
                SelectionMode::Notices(request.license_file),
            )
        })
        .collect::<Result<Vec<_>>>()?;
    let mut captured = capture(&lock.index(), selected, &[".git"], None)?;
    captured.sort_unstable_by_key(|source| source.position);
    Ok(captured
        .into_iter()
        .map(|source| VerifiedPackage {
            name: source.package.name,
            version: source.package.version,
            notices: source.notices,
        })
        .collect())
}

struct Selection<'a> {
    package: GitPackage,
    mode: SelectionMode<'a>,
}

enum SelectionMode<'a> {
    Snapshot,
    Build(&'a GitBuildRequest<'a>),
    Notices(Option<&'a str>),
}

impl<'a> Selection<'a> {
    fn request(package: &PackageRequest<'_>, mode: SelectionMode<'a>) -> Result<Self> {
        Ok(Self {
            package: GitPackage {
                name: package.name.to_owned(),
                version: package.version.to_owned(),
                source: package.source.to_owned(),
                manifest_path: package
                    .manifest_path
                    .to_str()
                    .ok_or("Git source names must be UTF-8")?
                    .to_owned(),
                build_scripts: Vec::new(),
            },
            mode,
        })
    }
}

struct PackageScope {
    directory: PathBuf,
    extras: BTreeSet<String>,
    required: BTreeSet<String>,
    manifest: Option<(String, Vec<u8>)>,
    original_paths: BTreeSet<String>,
    notice_scope: Option<GitNoticeScope>,
    captured: CapturedSource,
}

struct GitNoticeScope {
    workspace: PathBuf,
    top_level: BTreeSet<String>,
    explicit: Option<String>,
}

#[derive(Default)]
struct NoticeInputs {
    manifests: BTreeMap<String, Option<WorkspaceManifest>>,
    workspace_notices: BTreeMap<PathBuf, BTreeSet<String>>,
}

struct WorkspaceManifest {
    bytes: Vec<u8>,
    declares_workspace: bool,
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
    fn new(
        checkout: &Path,
        revision: &str,
        position: usize,
        selection: Selection<'_>,
        notice_inputs: &mut NoticeInputs,
    ) -> Result<Self> {
        let Selection { package, mode } = selection;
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
            notice_scope: None,
            captured: CapturedSource {
                position,
                package,
                checkout: checkout.to_owned(),
                inputs: BTreeMap::new(),
                notices: Vec::new(),
            },
        };
        match mode {
            SelectionMode::Snapshot => scope.configure_snapshot()?,
            SelectionMode::Build(request) => {
                scope.original_paths = explicit_paths(request.required_files)?;
                scope.required.extend(scope.original_paths.iter().cloned());
                scope.extras = explicit_paths(request.optional_files)?;
            }
            SelectionMode::Notices(license_file) => {
                scope.configure_notices(revision, license_file, notice_inputs)?;
            }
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

    fn configure_notices(
        &mut self,
        revision: &str,
        license_file: Option<&str>,
        inputs: &mut NoticeInputs,
    ) -> Result<()> {
        let checkout = &self.captured.checkout;
        let mut workspace = self.directory.clone();
        for ancestor in self.directory.ancestors().skip(1) {
            let manifest = ancestor.join("Cargo.toml");
            let name = tree_name(&manifest)?;
            self.extras.insert(name.clone());
            if workspace == self.directory && inputs.is_workspace(checkout, &manifest, name)? {
                workspace = ancestor.to_owned();
            }
        }
        let top_level = if workspace == self.directory {
            BTreeSet::new()
        } else {
            inputs
                .top_level_notices(checkout, revision, &workspace)?
                .clone()
        };
        let explicit = license_file
            .filter(|name| !name.is_empty())
            .map(|name| notice_file(checkout, &self.directory, &workspace, Path::new(name)))
            .transpose()?;
        self.extras.extend(top_level.iter().cloned());
        self.extras.extend(explicit.iter().cloned());
        self.notice_scope = Some(GitNoticeScope {
            workspace,
            top_level,
            explicit,
        });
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

    fn notice_path(&mut self, path: &Path, name: &str) -> Result<Option<String>> {
        if self.original_paths.remove(name) {
            return Ok(Some(name.to_owned()));
        }
        let Some(scope) = &mut self.notice_scope else {
            return Ok(None);
        };
        let explicit = scope.explicit.as_deref() == Some(name);
        if explicit {
            scope.explicit = None;
        }
        if explicit
            || scope.top_level.contains(name)
            || (path.starts_with(&self.directory) && is_git_notice_name(name))
        {
            return Ok(Some(tree_name(path.strip_prefix(&scope.workspace)?)?));
        }
        Ok(None)
    }
}

impl NoticeInputs {
    fn is_workspace(&mut self, checkout: &Path, manifest: &Path, name: String) -> Result<bool> {
        let manifest = match self.manifests.entry(name) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => {
                let observed = if let Some(file) = input_file(checkout, manifest, true)? {
                    let bytes = fs::read(file)?;
                    let document: toml::Table = std::str::from_utf8(&bytes)
                        .ok()
                        .and_then(|text| toml::from_str(text).ok())
                        .ok_or("Git workspace discovery requires a valid Cargo.toml")?;
                    Some(WorkspaceManifest {
                        bytes,
                        declares_workspace: document.contains_key("workspace"),
                    })
                } else {
                    None
                };
                entry.insert(observed)
            }
        };
        Ok(manifest
            .as_ref()
            .is_some_and(|manifest| manifest.declares_workspace))
    }

    fn top_level_notices(
        &mut self,
        checkout: &Path,
        revision: &str,
        workspace: &Path,
    ) -> Result<&BTreeSet<String>> {
        Ok(match self.workspace_notices.entry(workspace.to_owned()) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => {
                let tree = if workspace.as_os_str().is_empty() {
                    revision.to_owned()
                } else {
                    format!("{revision}:{}", tree_name(workspace)?)
                };
                let listing = git_checkout::top_level_tree(checkout, &tree)?;
                let mut notices = BTreeSet::new();
                for entry in tree_records(&listing) {
                    let (metadata, name) = entry?;
                    if metadata.split(' ').nth(1) != Some("blob") || !is_git_notice_name(name) {
                        continue;
                    }
                    if tree_name(Path::new(name))? != name {
                        return Err("Unsafe relative Git source path".into());
                    }
                    notices.insert(tree_name(&workspace.join(name))?);
                }
                entry.insert(notices)
            }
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
            mode: SelectionMode::Snapshot,
        })
        .collect();
    Ok(capture(index, selected, SNAPSHOT_EXCLUDED, None)?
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
    environment: Option<&git_checkout::Environment>,
) -> Result<Vec<CapturedSource>> {
    let mut groups = BTreeMap::<_, Vec<_>>::new();
    let mut identities = BTreeSet::new();
    let mut roots = BTreeMap::new();
    for (position, selection) in selected.into_iter().enumerate() {
        let package = &selection.package;
        if !matches!(selection.mode, SelectionMode::Notices(_))
            && !identities.insert((
                package.name.clone(),
                package.version.clone(),
                package.source.clone(),
                package.manifest_path.clone(),
            ))
        {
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
            Entry::Vacant(entry) => entry.insert(git_checkout::checkout_root_in_environment(
                directory,
                &revision,
                Path::new("git"),
                environment,
            )?),
        };
        groups
            .entry((root.clone(), revision))
            .or_default()
            .push((position, selection));
    }
    let mut captured = Vec::new();
    for ((root, revision), packages) in groups {
        git_checkout::check_clean_in_environment(&root, environment)?;
        let mut notice_inputs = NoticeInputs::default();
        let scopes = packages
            .into_iter()
            .map(|(position, selection)| {
                PackageScope::new(&root, &revision, position, selection, &mut notice_inputs)
            })
            .collect::<Result<Vec<_>>>()?;
        captured.extend(capture_checkout(
            &root,
            &revision,
            scopes,
            excluded,
            &notice_inputs.manifests,
            environment,
        )?);
    }
    Ok(captured)
}

fn capture_checkout(
    root: &Path,
    revision: &str,
    mut scopes: Vec<PackageScope>,
    excluded: &[&str],
    notice_manifests: &BTreeMap<String, Option<WorkspaceManifest>>,
    environment: Option<&git_checkout::Environment>,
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
    let tree = git_checkout::tree(root, revision, &paths, environment)?;
    for entry in tree_records(&tree) {
        let (metadata, name) = entry?;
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
        // The bytes that chose the ancestor workspace must themselves match
        // this pinned tree. Reuse those reads across overlapping package scopes.
        let bytes = match notice_manifests.get(name) {
            Some(Some(manifest)) => Cow::Borrowed(manifest.bytes.as_slice()),
            Some(None) => {
                return Err(
                    "Git source bytes differ from the manifest used to select notices".into(),
                );
            }
            None => {
                let file = input_file(root, path, true)?
                    .ok_or("Selected Git source must be a regular file")?;
                Cow::Owned(fs::read(file)?)
            }
        };
        check_blob(&bytes, digest)?;
        worktree.remove(name);
        let mut digest = None;
        for scope in selections {
            scope.extras.remove(name);
            scope.required.remove(name);
            if let Some((manifest, manifest_bytes)) = &scope.manifest {
                if name == manifest && bytes.as_ref() != manifest_bytes {
                    return Err(
                        "Git source bytes differ from the manifest used to select build inputs"
                            .into(),
                    );
                }
                scope.captured.inputs.insert(
                    name.to_owned(),
                    digest.get_or_insert_with(|| sha256_hex(&bytes)).clone(),
                );
            } else if let Some(path) = scope.notice_path(path, name)? {
                scope.captured.notices.push(Notice {
                    path,
                    contents: bytes.to_vec(),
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
        if scope
            .notice_scope
            .as_ref()
            .is_some_and(|scope| scope.explicit.is_some())
        {
            return Err("Upstream license-file is missing from its verified Git source".into());
        }
        if !scope.required.is_empty() {
            return Err("Build input must be a regular file in the pinned Git tree".into());
        }
        let require_parent_directories = scope.manifest.is_none();
        for path in scope.extras {
            if notice_manifests.get(&path).is_some_and(Option::is_some)
                || input_file(root, Path::new(&path), require_parent_directories)?.is_some()
            {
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

pub(super) fn check_blob(bytes: &[u8], digest: &str) -> Result<()> {
    let mut blob = Sha1::new();
    blob.update(format!("blob {}\0", bytes.len()));
    blob.update(bytes);
    if hex::encode(blob.finalize()) != digest {
        return Err("Git source bytes differ from the pinned commit".into());
    }
    Ok(())
}

pub(super) fn tree_records(listing: &[u8]) -> impl Iterator<Item = Result<(&str, &str)>> {
    listing
        .split(|byte| *byte == 0)
        .filter(|entry| !entry.is_empty())
        .map(|entry| {
            let record =
                std::str::from_utf8(entry).map_err(|_| "Git source names must be UTF-8")?;
            record
                .split_once('\t')
                .ok_or_else(|| "Invalid pinned Git tree record".into())
        })
}

fn is_git_notice_name(path: &str) -> bool {
    let name = path.rsplit('/').next().unwrap_or(path).to_lowercase();
    ["license", "copying", "notice", "copyright"]
        .iter()
        .any(|prefix| name.starts_with(prefix))
}

fn notice_file(root: &Path, directory: &Path, workspace: &Path, path: &Path) -> Result<String> {
    let unsafe_notice = "Unsafe upstream notice";
    let (mut normalized, relative) = if path.is_absolute() {
        (
            PathBuf::new(),
            strip_source_root(root, path).ok_or(unsafe_notice)?,
        )
    } else {
        (directory.to_owned(), path)
    };
    for component in relative.components() {
        match component {
            Component::ParentDir => {
                // Check directories that disappear during normalization as the
                // pinned input check only sees the resulting file path.
                match fs::symlink_metadata(root.join(&normalized)) {
                    Ok(metadata) if metadata.is_dir() && !is_link(&metadata) => (),
                    Err(error) if error.kind() == io::ErrorKind::NotFound => (),
                    _ => return Err(unsafe_notice.into()),
                }
                if !normalized.pop() {
                    return Err(unsafe_notice.into());
                }
            }
            Component::Normal(name) => normalized.push(name),
            Component::CurDir => (),
            _ => return Err(unsafe_notice.into()),
        }
    }
    if !normalized.starts_with(workspace) {
        return Err(unsafe_notice.into());
    }
    tree_name(&normalized)
}

pub(super) fn tree_name(path: &Path) -> Result<String> {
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

pub(super) fn inventory(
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
