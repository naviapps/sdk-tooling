use crate::{
    CapturedNotices, Lock, LockIndex, NoticeScope, PackageRequest, Result,
    git_build::{GitPackage, GitSource, capture_git},
    retained::{Index, load_retained, render_notices},
    sha256_hex, verify_package,
    workspace::{WorkspacePackage, WorkspaceSnapshot, capture_workspace},
};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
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

#[derive(Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(deny_unknown_fields)]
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
#[serde(deny_unknown_fields)]
struct GraphRequest {
    sources: Vec<RegistryKey>,
    notices: Option<Vec<RegistryKey>>,
    locked: Vec<LockOnlyPackage>,
    workspace: Option<Vec<WorkspacePackage>>,
    git: Option<Vec<GitPackage>>,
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
    #[serde(skip_serializing_if = "Option::is_none")]
    workspace: Option<WorkspaceSnapshot>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    git: Vec<GitSource>,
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

/// Merge exact source and notice graph requests and verify the resulting snapshot.
pub fn capture_graph_snapshot(
    lock_bytes: &[u8],
    input: &[u8],
    workspace_root: &Path,
    notice_directory: Option<&str>,
) -> Result<impl Serialize> {
    let request: GraphRequest = serde_json::from_slice(input)?;
    if request.notices.is_some() != notice_directory.is_some() {
        return Err("Select both a registry notice graph and its notice directory".into());
    }
    let mut registry = BTreeMap::new();
    for package in request.sources {
        registry.entry(package).or_insert((true, false));
    }
    for package in request.notices.into_iter().flatten() {
        registry.entry(package).or_insert((false, false)).1 = true;
    }
    let mut requested = Vec::with_capacity(registry.len() + request.locked.len());
    requested.extend(registry.into_iter().map(|(key, (sources, notices))| {
        RequestedPackage::Registry(RegistryPackage {
            name: key.name,
            version: key.version,
            source: key.source,
            manifest_path: key.manifest_path,
            sources,
            notices,
        })
    }));
    requested.extend(request.locked.into_iter().map(RequestedPackage::LockOnly));
    let lock = Lock::parse(lock_bytes)?;
    let index = lock.index();
    let mut snapshot = capture_requested(
        lock_bytes,
        &index,
        &requested,
        workspace_root,
        notice_directory,
        true,
    )?;
    snapshot.workspace = request
        .workspace
        .map(|packages| capture_workspace(workspace_root, &snapshot.lock_digest, packages))
        .transpose()?;
    snapshot.git = capture_git(&index, request.git.unwrap_or_default())?;
    Ok(snapshot)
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
        workspace: None,
        git: Vec::new(),
    })
}
