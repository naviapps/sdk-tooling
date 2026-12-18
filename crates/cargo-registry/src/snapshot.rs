use crate::{
    CapturedNotices, Lock, NoticeScope, PackageRequest, Result,
    retained::{Index, load_retained, render_notices},
    sha256_hex, verify_package,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RegistryPackage {
    name: String,
    version: String,
    source: String,
    manifest_path: PathBuf,
    sources: bool,
    notices: bool,
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum RequestedPackage {
    Registry(RegistryPackage),
    LockOnly {
        name: String,
        version: String,
        source: Option<String>,
    },
}

#[derive(Serialize)]
struct SnapshotPackage {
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
    let index = lock.index();
    let mut registry = Vec::new();
    let mut selected = BTreeSet::new();
    for package in &requested {
        let package = match package {
            RequestedPackage::Registry(package) => package,
            RequestedPackage::LockOnly {
                name,
                version,
                source,
            } => {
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
            &package.manifest_path,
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
            manifest_path: &package.manifest_path,
        };
        let mut archive = verify_package(
            &index,
            &request,
            package.sources,
            package.notices.then_some(NoticeScope::TopLevel),
            retained
                .as_mut()
                .filter(|_| package.notices)
                .map(|(index, _)| index),
        )?;
        packages.push(SnapshotPackage {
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
