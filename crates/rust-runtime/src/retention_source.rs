use super::{
    LIBRARY_NOTICE, MAX_METADATA, ORIGINALS, PROVENANCE, RUST_REPOSITORY, Result, UniqueKeys,
    lowercase_hex, read_file,
};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    io,
    path::{Component, Path, PathBuf},
    str,
};

const NAMES: [&str; 4] = [ORIGINALS[0], ORIGINALS[1], ORIGINALS[2], LIBRARY_NOTICE];
const UNSAFE_PATH: &str = "Unsafe relative source or notice path";
const SOURCE_MISMATCH: &str = "Rust source notice differs from its explicit provenance";

struct Notice {
    bytes: Vec<u8>,
    sha256: String,
}

impl Notice {
    fn new(bytes: Vec<u8>) -> Self {
        let sha256 = sha256(&bytes);
        Self { bytes, sha256 }
    }
}

type Notices = BTreeMap<String, Notice>;
type Originals = BTreeMap<String, Vec<u8>>;

pub(super) fn source_manifest(source: &Path, version: &str) -> Result<(Value, Originals)> {
    if is_retained_directory(source) {
        return Err("Another SDK's retained Rust notices are not an upstream source".into());
    }
    if !source.symlink_metadata().is_ok_and(|entry| entry.is_dir()) {
        return Err("Rust notice directory must be an ordinary directory".into());
    }
    let root = source.canonicalize()?;
    if is_retained_directory(&root) {
        return Err("Another SDK's retained Rust notices are not an upstream source".into());
    }
    let (notices, proof) = match root.join(PROVENANCE).symlink_metadata() {
        Ok(_) => prepared_manifest(&root, version)?,
        Err(error) if error.kind() == io::ErrorKind::NotFound => release_tree(&root, version)?,
        Err(error) => return Err(error.into()),
    };
    let mut files = Map::new();
    let mut originals = BTreeMap::new();
    for (name, notice) in notices {
        let record = json!({ "bytes": notice.bytes.len(), "sha256": notice.sha256 });
        files.insert(name.clone(), record);
        originals.insert(name, notice.bytes);
    }
    let manifest = json!({
        "schemaVersion": 1,
        "component": "Rust runtime and standard library",
        "version": version,
        "provenance": proof,
        "files": files,
    });
    Ok((manifest, originals))
}

fn is_retained_directory(path: &Path) -> bool {
    fn named(path: &Path, name: &str) -> bool {
        path.file_name()
            .and_then(|entry| entry.to_str())
            .is_some_and(|entry| entry.eq_ignore_ascii_case(name))
    }
    named(path, "Rust")
        && path
            .parent()
            .is_some_and(|parent| named(parent, "ThirdParty"))
}

fn source_path(root: &Path, name: &str) -> Result<PathBuf> {
    let relative = Path::new(name);
    if name.contains(['\\', ':'])
        || !relative
            .components()
            .any(|part| matches!(part, Component::Normal(_)))
        || relative
            .components()
            .any(|part| !matches!(part, Component::Normal(_) | Component::CurDir))
    {
        return Err(UNSAFE_PATH.into());
    }
    let path = root.join(relative);
    if !path.canonicalize()?.starts_with(root) {
        return Err("Rust source notice path escapes its selected tree".into());
    }
    Ok(path)
}

fn sha256(bytes: &[u8]) -> String {
    hex::encode(Sha256::digest(bytes))
}

fn prepared_manifest(root: &Path, version: &str) -> Result<(Notices, Value)> {
    let raw = read_file(&source_path(root, PROVENANCE)?, MAX_METADATA)?;
    serde_json::from_slice::<UniqueKeys>(&raw)?;
    let supplied: Value = serde_json::from_slice(&raw)?;
    if supplied["version"].as_str() != Some(version) {
        return Err("Explicit Rust notice source version differs from the SDK pin".into());
    }
    let missing = "Explicit Rust notice source lacks public Rust revision/hash provenance";
    let origin = &supplied["provenance"];
    let repository = origin["repository"].as_str().ok_or(missing)?;
    if repository != "rust-lang/rust"
        && repository != RUST_REPOSITORY
        && repository.strip_suffix(".git") != Some(RUST_REPOSITORY)
    {
        return Err(missing.into());
    }
    let revision = origin["revision"]
        .as_str()
        .filter(|revision| lowercase_hex(revision, 40))
        .ok_or(missing)?;
    let records = supplied["files"]
        .as_object()
        .filter(|records| {
            records.len() == NAMES.len() && NAMES.iter().all(|name| records.contains_key(*name))
        })
        .ok_or(missing)?;
    let mut proof = json!({
        "kind": "public-source-manifest",
        "repository": RUST_REPOSITORY,
        "revision": revision,
        "sourceManifestSHA256": sha256(&raw),
    });
    if origin.get("sourceArchiveURL").is_some() || origin.get("sourceArchiveSHA256").is_some() {
        let invalid = "Explicit Rust archive provenance differs from the pinned public source";
        let archive = origin["sourceArchiveURL"]
            .as_str()
            .filter(|url| valid_archive_url(url, version))
            .ok_or(invalid)?;
        let digest = origin["sourceArchiveSHA256"]
            .as_str()
            .filter(|digest| lowercase_hex(digest, 64))
            .ok_or(invalid)?;
        proof["sourceArchiveURL"] = json!(archive);
        proof["sourceArchiveSHA256"] = json!(digest);
    }

    let mut notices = BTreeMap::new();
    for name in NAMES {
        let record = &records[name];
        let size = record["bytes"]
            .as_u64()
            .filter(|size| *size != 0)
            .ok_or(SOURCE_MISMATCH)?;
        let relative = match record.get("path") {
            Some(path) => path.as_str().ok_or(UNSAFE_PATH)?,
            None => name,
        };
        let path = source_path(root, relative)?;
        let notice = Notice::new(read_file(&path, size).map_err(|_| SOURCE_MISMATCH)?);
        if notice.bytes.len() as u64 != size
            || record["sha256"].as_str() != Some(notice.sha256.as_str())
        {
            return Err(SOURCE_MISMATCH.into());
        }
        notices.insert(name.into(), notice);
    }
    Ok((notices, proof))
}

fn valid_archive_url(url: &str, version: &str) -> bool {
    let Some((scheme, location)) = url.split_once("://") else {
        return false;
    };
    scheme.eq_ignore_ascii_case("https")
        && !url.contains(['?', '#'])
        && !url.chars().any(char::is_control)
        && location
            .strip_prefix("static.rust-lang.org/dist/")
            .is_some_and(|path| path.contains(version))
}

fn release_tree(root: &Path, version: &str) -> Result<(Notices, Value)> {
    let stamp = if root.join("version").try_exists()? {
        "version"
    } else {
        "src/version"
    };
    let stamp_bytes = read_file(&source_path(root, stamp)?, MAX_METADATA)?;
    if str::from_utf8(&stamp_bytes)?.split_whitespace().next() != Some(version) {
        return Err("Explicit Rust source tree version differs from the SDK pin".into());
    }
    let revision = read_file(&source_path(root, "git-commit-hash")?, MAX_METADATA)?;
    let revision = str::from_utf8(&revision)?.trim();
    if !lowercase_hex(revision, 40) {
        return Err("Rust source tree requires its full release commit stamp".into());
    }
    let mut notices = BTreeMap::new();
    let mut paths = BTreeMap::new();
    for name in NAMES {
        let relative = if root.join(name).try_exists()? {
            name.to_owned()
        } else {
            format!("share/doc/rust/{name}")
        };
        if !root.join(&relative).is_file() {
            return Err(format!("Pinned Rust notice source is incomplete ({name}); supply a complete verified public source").into());
        }
        let bytes = read_file(&source_path(root, &relative)?, u64::MAX)?;
        if bytes.is_empty() {
            return Err(format!("Pinned Rust source contains an empty notice: {name}").into());
        }
        notices.insert(name.into(), Notice::new(bytes));
        paths.insert(name, relative);
    }
    let proof = json!({
        "kind": "public-release-tree",
        "repository": RUST_REPOSITORY,
        "revision": revision,
        "versionFile": stamp,
        "versionFileSHA256": sha256(&stamp_bytes),
        "sourceFiles": paths,
    });
    Ok((notices, proof))
}
