use crate::{
    Lock, Result,
    git_build::{check_blob, inventory, tree_name, tree_records},
    git_checkout,
    graph::{self, CargoMetadata},
    inspection::capture,
    is_link, read_workspace_lock,
    remote::require_canonical_git_url,
    workspace::input_file,
};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
    fmt::Write as _,
    fs::{self, OpenOptions},
    io::{self, Write as _},
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Delivery {
    pub(super) producer_root: PathBuf,
    pub(super) source: PathBuf,
    pub(super) url: String,
    pub(super) revision: String,
    pub(super) tree: Option<String>,
    pub(super) dependencies: BTreeMap<String, Pin>,
    pub(super) dependency_sources: Option<BTreeMap<String, PathBuf>>,
    pub(super) require_dependency_head: bool,
    pub(super) locked: Option<LockedDonors>,
    pub(super) inherited_notice: Option<(String, String)>,
    pub(super) work_uri: String,
    pub(super) pins: crate::installed_consumer::Pins,
    pub(super) optional: BTreeSet<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct LockedDonors {
    pub(super) cargo_metadata: CargoMetadata,
    pub(super) target: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Pin {
    pub(super) git: String,
    pub(super) rev: String,
}

#[derive(Deserialize)]
struct Metadata {
    workspace_root: PathBuf,
    packages: Vec<Package>,
}

#[derive(Deserialize)]
struct Package {
    name: String,
    version: String,
    source: Option<String>,
    manifest_path: PathBuf,
}

#[derive(Deserialize)]
struct WorkspaceManifest {
    workspace: Workspace,
}

#[derive(Deserialize)]
struct Workspace {
    dependencies: BTreeMap<String, toml::Value>,
}

pub(super) fn git_pins(root: &Path, packages: &[String]) -> Result<BTreeMap<String, Pin>> {
    if packages.is_empty() {
        return Ok(BTreeMap::new());
    }
    let declarations: WorkspaceManifest = toml::from_slice(
        &crate::workspace::read_input(root, Path::new("Cargo.toml"))?
            .ok_or("Expected an ordinary Cargo.toml")?
            .bytes,
    )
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
            require_canonical_git_url(&pin.git)?;
            Ok((name.clone(), pin))
        })
        .collect()
}

impl Delivery {
    pub(super) fn prepare(&self, work: &Path) -> Result<()> {
        require_canonical_git_url(&self.url)?;
        if !git_checkout::is_commit_id(&self.revision)
            || self
                .tree
                .as_deref()
                .is_some_and(|tree| !git_checkout::is_commit_id(tree))
        {
            return Err("Git delivery requires a full immutable commit and tree ID".into());
        }
        let work_uri = self.work_uri.trim_end_matches('/');
        if !work_uri.starts_with("file:///")
            || !work_uri
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b":/%._~-".contains(&byte))
        {
            return Err("Expected a local file URI for the Rust consumer workspace".into());
        }
        if let Some((package, _)) = &self.inherited_notice
            && !self.dependencies.contains_key(package)
        {
            return Err("Select an additional Git dependency for the inherited notice".into());
        }

        let mut repositories = BTreeMap::new();
        for pin in self.dependencies.values() {
            require_canonical_git_url(&pin.git)?;
            if !git_checkout::is_commit_id(&pin.rev) {
                return Err("Cargo Git dependencies require full immutable revisions".into());
            }
            if pin.git == self.url {
                return Err(
                    "The additional SDK Git dependency duplicates the producer repository".into(),
                );
            }
            if repositories
                .insert(pin.git.as_str(), pin.rev.as_str())
                .is_some_and(|rev| rev != pin.rev)
            {
                return Err("Each SDK Git URL needs one exact revision".into());
            }
        }
        let locked;
        let sources = match (&self.dependency_sources, &self.locked) {
            (Some(sources), None) => sources,
            (None, Some(donors)) if !repositories.is_empty() => {
                let root = self.producer_root.canonicalize()?;
                let metadata = donors
                    .cargo_metadata
                    .output(&self.producer_root, &donors.target)?;
                locked = resolve_pinned_checkouts(
                    &root,
                    &metadata,
                    &self.dependencies,
                    Path::new("git"),
                )?;
                &locked
            }
            (None, _) if repositories.is_empty() => &BTreeMap::new(),
            _ => return Err("Supply each SDK Git source once as HTTPS_URL=PATH".into()),
        };
        if !sources
            .keys()
            .map(String::as_str)
            .eq(repositories.keys().copied())
        {
            return Err("Supply each SDK Git source once as HTTPS_URL=PATH".into());
        }

        let mut identities = BTreeSet::from([delivery_identity(&self.source)?]);
        prepare_mirror(
            work,
            &self.source,
            "sdk.git",
            &self.revision,
            self.tree.as_deref(),
            false,
        )?;
        let mut rewrites = format!("[url \"{work_uri}/sdk.git\"]\n  insteadOf = {}\n", self.url);
        for (index, (url, revision)) in repositories.into_iter().enumerate() {
            let source = &sources[url];
            if !identities.insert(delivery_identity(source)?) {
                return Err("Each SDK Git repository requires a distinct delivery".into());
            }
            let name = format!("dependency-{index}.git");
            prepare_mirror(
                work,
                source,
                &name,
                revision,
                None,
                self.require_dependency_head || self.locked.is_some(),
            )?;
            if let Some((package, directory)) = &self.inherited_notice
                && self.dependencies[package].git == url
            {
                verify_inherited_notice(
                    &self.producer_root,
                    &self.revision,
                    &work.join(&name),
                    revision,
                    directory,
                )?;
            }
            writeln!(rewrites, "[url \"{work_uri}/{name}\"]\n  insteadOf = {url}")?;
        }
        // Publish the rewrites only after every mirror and inherited notice is admitted.
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(work.join("gitconfig"))
            .map_err(|error| {
                format!("Cannot create private Rust consumer Git configuration: {error}")
            })?
            .write_all(rewrites.as_bytes())?;
        Ok(())
    }
}

fn prepare_mirror(
    work: &Path,
    source: &Path,
    name: &str,
    revision: &str,
    tree: Option<&str>,
    require_head: bool,
) -> Result<()> {
    let metadata = fs::metadata(source)?;
    if !source.is_absolute() || !(metadata.is_dir() || metadata.is_file()) {
        return Err("Git delivery requires a local repository or bundle".into());
    }
    let git = |directory: &Path| {
        let mut command = git_checkout::isolated_command(Path::new("git"), directory);
        command
            .env("GIT_ALLOW_PROTOCOL", "file")
            .env("XDG_CONFIG_HOME", work.join("config"));
        command
    };
    if metadata.is_dir() {
        let mut command = git(source);
        command.args(["rev-parse", "--is-shallow-repository"]);
        if str::from_utf8(&capture(command, "Git source history", None)?)?.trim_end() == "true" {
            return Err("A shallow Git source needs a complete local mirror or bundle".into());
        }
    }
    let mut command = git(work);
    command
        .args(["clone", "--bare", "--no-local", "--"])
        .arg(source)
        .arg(name);
    capture(command, "Git delivery clone", None)?;

    let mirror = work.join(name);
    let mut command = git(&mirror);
    command
        .args(["rev-parse", "--is-shallow-repository"])
        .arg(format!("{revision}^{{commit}}"))
        .arg(format!("{revision}^{{tree}}"));
    if require_head {
        command.arg("HEAD^{commit}");
    }
    let output = capture(command, "Git delivery identity", None)?;
    let mut objects = str::from_utf8(&output)?.lines();
    if objects.next() != Some("false") {
        return Err("The local Git delivery must contain complete history".into());
    }
    let mut command = git(&mirror);
    command.args(["fsck", "--full", "--no-reflogs"]);
    capture(command, "Git delivery integrity", None)?;

    let actual_revision = objects.next();
    let actual_tree = objects.next();
    if actual_revision != Some(revision)
        || actual_tree.is_none()
        || tree.is_some_and(|tree| Some(tree) != actual_tree)
    {
        return Err("The local Git delivery differs from the clean producer commit/tree".into());
    }
    if require_head && objects.next() != Some(revision) {
        return Err("The local Git mirror HEAD differs from the SDK Git pin".into());
    }
    Ok(())
}

#[cfg(unix)]
fn delivery_identity(path: &Path) -> io::Result<(u64, u128)> {
    use std::os::unix::fs::MetadataExt;
    let metadata = fs::metadata(path)?;
    Ok((metadata.dev(), metadata.ino().into()))
}

#[cfg(windows)]
fn delivery_identity(path: &Path) -> io::Result<(u64, u128)> {
    use std::{
        mem::MaybeUninit,
        os::windows::{fs::OpenOptionsExt, io::AsRawHandle},
    };
    use windows_sys::Win32::Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, FILE_FLAG_BACKUP_SEMANTICS, FILE_ID_INFO, FileIdInfo,
        GetFileInformationByHandle, GetFileInformationByHandleEx,
    };

    let file = OpenOptions::new()
        .access_mode(0)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)?;
    let mut extended = MaybeUninit::<FILE_ID_INFO>::uninit();
    // The file owns the live handle and the arguments describe a writable result buffer.
    if unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FileIdInfo,
            extended.as_mut_ptr().cast(),
            size_of::<FILE_ID_INFO>() as u32,
        )
    } != 0
    {
        let extended = unsafe { extended.assume_init() };
        return Ok((
            extended.VolumeSerialNumber,
            u128::from_le_bytes(extended.FileId.Identifier),
        ));
    }
    let mut legacy = MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::uninit();
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), legacy.as_mut_ptr()) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let legacy = unsafe { legacy.assume_init() };
    Ok((
        legacy.dwVolumeSerialNumber.into(),
        (u128::from(legacy.nFileIndexHigh) << 32) | u128::from(legacy.nFileIndexLow),
    ))
}

pub(super) fn resolve_pinned_checkouts(
    root: &Path,
    metadata: &[u8],
    pins: &BTreeMap<String, Pin>,
    git: &Path,
) -> Result<BTreeMap<String, PathBuf>> {
    let metadata: Metadata =
        serde_json::from_slice(metadata).map_err(|_| "Invalid Cargo metadata")?;
    graph::require_workspace(root, &metadata.workspace_root)?;
    let lock = Lock::parse(&read_workspace_lock(root)?)?;
    let index = lock.index();
    let mut checkouts = BTreeMap::<String, PathBuf>::new();
    for (name, pin) in pins {
        if !git_checkout::is_commit_id(&pin.rev) {
            return Err("Cargo Git dependencies require full immutable revisions".into());
        }
        let expected = format!("git+{}?rev={}#{}", pin.git, pin.rev, pin.rev);
        let mut matching = metadata
            .packages
            .iter()
            .filter(|package| &package.name == name);
        let package = match (matching.next(), matching.next()) {
            (Some(package), None) if package.source.as_deref() == Some(&expected) => package,
            _ => {
                return Err(
                    format!("Cargo metadata must select one immutable {name} dependency").into(),
                );
            }
        };
        index
            .package((name, &package.version, Some(&expected)))
            .map_err(|_| "Selected dependency has no exact Cargo.lock identity")?;
        let manifest = &package.manifest_path;
        if !manifest.is_absolute()
            || manifest.file_name() != Some(OsStr::new("Cargo.toml"))
            || !manifest
                .symlink_metadata()
                .is_ok_and(|metadata| metadata.is_file() && !is_link(&metadata))
        {
            return Err("Cargo Git dependency must have an ordinary manifest".into());
        }
        let crate_dir = manifest
            .parent()
            .ok_or("Cargo Git dependency requires a crate directory")?;
        let checkout =
            git_checkout::checkout_root_with_git(crate_dir, &pin.rev, git).map_err(|error| {
                format!("Cargo checkout for {name} differs from its pinned revision: {error}")
            })?;
        if let Some(previous) = checkouts.get(&pin.git) {
            // On Windows the same checkout can be spelled differently across manifests.
            if previous != &checkout && previous.canonicalize()? != checkout.canonicalize()? {
                return Err("Each Cargo Git repository requires one resolved checkout".into());
            }
        } else {
            checkouts.insert(pin.git.clone(), checkout);
        }
    }
    Ok(checkouts)
}

/// Verify the producer's retained notice tree against the admitted upstream
/// commit. The upstream can be a bare Git mirror with a different HEAD.
pub fn verify_inherited_notice(
    root: &Path,
    revision: &str,
    upstream: &Path,
    upstream_revision: &str,
    directory: &str,
) -> Result<()> {
    let mismatch = "The inherited Git notice tree differs from the pinned dependency";
    let relative = Path::new(directory);
    if tree_name(relative)? != directory {
        return Err("Unsafe relative Git source path".into());
    }
    if !git_checkout::is_commit_id(upstream_revision) {
        return Err("Git dependency requires a full immutable commit SHA".into());
    }
    let notice = root.join(relative);
    if !notice.is_dir() {
        return Err("The inherited Git notice directory is missing".into());
    }
    let repository = git_checkout::checkout_root(&notice, revision)?;
    if repository.canonicalize()? != root.canonicalize()? {
        return Err(
            "The inherited Git notice directory must belong to the producer checkout".into(),
        );
    }
    git_checkout::check_clean(&repository)?;

    let listing = git_checkout::notice_tree(&repository, revision, directory)?;
    let entries = notice_entries(&listing, directory)?;
    let mut paths = BTreeSet::new();
    inventory(&repository, relative, &[".git"], &mut paths)?;
    let license = format!("{directory}/LICENSE");
    let mut license_present = false;
    let mut blobs = Vec::new();
    for &(metadata, name) in &entries {
        let path = Path::new(name);
        if tree_name(path)? != name {
            return Err("Unsafe relative Git source path".into());
        }
        let mut fields = metadata.split(' ');
        let [mode, kind, oid, extra] = std::array::from_fn(|_| fields.next());
        if kind == Some("tree") {
            continue;
        }
        let (Some("100644" | "100755"), Some("blob"), Some(oid), None) = (mode, kind, oid, extra)
        else {
            return Err("Selected Git source contains unsupported links or submodules".into());
        };
        let file = input_file(&repository, path, true)?
            .ok_or("Selected Git source must be a regular file")?;
        let bytes = fs::read(file)?;
        check_blob(&bytes, oid)?;
        paths.remove(name);
        license_present |= name == license && !bytes.is_empty();
        blobs.push((oid, bytes));
    }
    if !paths.is_empty() {
        return Err("Git source includes uncommitted build inputs".into());
    }
    if !license_present {
        return Err("The inherited Git notice directory requires a nonempty LICENSE".into());
    }

    let upstream_listing = git_checkout::notice_tree(upstream, upstream_revision, directory)?;
    if entries != notice_entries(&upstream_listing, directory)? {
        return Err(mismatch.into());
    }
    // Send object IDs so filenames never need to be escaped in the batch protocol.
    let mut input = Vec::new();
    for (oid, _) in &blobs {
        input.extend(oid.as_bytes());
        input.push(b'\n');
    }
    let output = git_checkout::cat_notice_blobs(upstream, input)?;
    if !matches_notice_batch(&output, &blobs) {
        return Err(mismatch.into());
    }
    Ok(())
}

fn notice_entries<'a>(tree: &'a [u8], directory: &str) -> Result<Vec<(&'a str, &'a str)>> {
    let prefix = format!("{directory}/");
    tree_records(tree)
        .filter(|entry| {
            entry.as_ref().map_or(true, |(_, name)| {
                *name == directory || name.starts_with(&prefix)
            })
        })
        .collect()
}

fn matches_notice_batch(mut output: &[u8], blobs: &[(&str, Vec<u8>)]) -> bool {
    for (oid, bytes) in blobs {
        let header = format!("{oid} blob {}\n", bytes.len());
        let Some(remaining) = output
            .strip_prefix(header.as_bytes())
            .and_then(|output| output.strip_prefix(bytes.as_slice()))
            .and_then(|output| output.strip_prefix(b"\n"))
        else {
            return false;
        };
        output = remaining;
    }
    output.is_empty()
}

#[cfg(test)]
mod tests {
    use super::matches_notice_batch;

    #[test]
    fn requires_exact_framing_and_no_extra_batch_bytes() {
        let blobs = [
            ("first", b"a\n\0\xff".to_vec()),
            ("second", b"b\r\n".to_vec()),
        ];
        let response = b"first blob 4\na\n\0\xff\nsecond blob 3\nb\r\n\n";
        assert!(matches_notice_batch(response, &blobs));
        assert!(!matches_notice_batch(
            &response[..response.len() - 1],
            &blobs
        ));
        assert!(!matches_notice_batch(
            &response.as_slice().repeat(2),
            &blobs
        ));
    }
}

#[cfg(test)]
mod checkout_tests;
