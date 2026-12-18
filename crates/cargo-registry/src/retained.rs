use crate::{Notice, PackageRequest, Result, check_relative_path, open_file, sha256_hex};
use caseless::default_case_fold_str;
use serde::{
    Deserialize, Deserializer,
    de::{MapAccess, Visitor},
};
use std::{
    collections::{BTreeMap, BTreeSet},
    fmt,
    fs::{self, Metadata},
    io::{self, Read},
    marker::PhantomData,
    path::Path,
};

const INDEX_NAME: &str = "registry-upstream-notices.json";
const DIRECTORY: &str = "RegistryUpstream";

#[derive(Default, Deserialize)]
#[serde(transparent)]
pub(super) struct Index(#[serde(deserialize_with = "unique_map")] BTreeMap<String, Record>);

#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Record {
    source: String,
    checksum: String,
    git_sha: String,
    #[serde(deserialize_with = "unique_map")]
    files: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct VcsInfo {
    git: Git,
    #[serde(rename = "path_in_vcs")]
    _path_in_vcs: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Git {
    sha1: String,
    #[serde(default)]
    dirty: bool,
}

/// Verify the selected archives and original notices, including any necessary
/// upstream originals retained under the workspace's `ThirdParty` directory.
///
/// A retained original can cover a crate whose archive contains no notice.
/// The retained record must match the locked archive and its clean Git metadata.
/// Archived notices take precedence, and unused records or files are rejected.
pub fn verify_retained(
    lock_bytes: &[u8],
    requests: &[PackageRequest<'_>],
    workspace_root: &Path,
) -> Result<()> {
    let mut selected = BTreeSet::new();
    for request in requests {
        if !selected.insert(format!("{}-{}", request.name, request.version)) {
            return Err("Registry notice directory has conflicting package identities".into());
        }
    }
    let mut retained = Index::load(&workspace_root.canonicalize()?.join("ThirdParty"))?;
    crate::verify_packages(lock_bytes, requests, Some(&mut retained))?;
    if !retained.0.is_empty() {
        return Err("Registry upstream notices name crates outside the selected graph".into());
    }
    Ok(())
}

impl Index {
    fn load(third_party: &Path) -> Result<Self> {
        if let Some(metadata) = optional_metadata(third_party)? {
            verify_directory(third_party, &metadata)?;
        }
        let manifest = third_party.join(INDEX_NAME);
        let directory = third_party.join(DIRECTORY);
        if optional_metadata(&manifest)?.is_none() {
            if optional_metadata(&directory)?.is_some() {
                return Err("RegistryUpstream requires its ownership manifest".into());
            }
            return Ok(Self::default());
        }
        let index: Self = serde_json::from_reader(open_file(&manifest)?)?;
        if index.0.is_empty() {
            return Err("Invalid registry upstream notice manifest".into());
        }
        let mut expected = BTreeMap::new();
        let mut aliases = BTreeMap::new();
        let mut directories = BTreeSet::new();
        for record in index.0.values() {
            if record.files.is_empty() {
                return Err("Invalid registry upstream notice record".into());
            }
            for (relative, digest) in &record.files {
                check_relative_path(relative)?;
                let name = relative.rsplit('/').next().unwrap_or(relative);
                let existing = expected.entry(relative.as_str()).or_insert(digest.as_str());
                if !lower_hex(digest, 64)
                    || *existing != digest
                    || relative.split('/').any(|part| part.ends_with(['.', ' ']))
                    || matches!(
                        default_case_fold_str(name).as_str(),
                        ".ds_store" | "registry-notices.json" | INDEX_NAME
                    )
                {
                    return Err("Invalid registry upstream notice file owner or hash".into());
                }
                let mut spelling = relative.as_str();
                loop {
                    if *aliases
                        .entry(default_case_fold_str(spelling))
                        .or_insert(spelling)
                        != spelling
                    {
                        return Err("Registry upstream notice paths alias by case".into());
                    }
                    let Some((parent, _)) = spelling.rsplit_once('/') else {
                        break;
                    };
                    directories.insert(parent);
                    spelling = parent;
                }
            }
        }
        verify_files(&directory, expected, &directories)?;
        Ok(index)
    }

    pub(super) fn verify_package(
        &mut self,
        label: &str,
        source: &str,
        checksum: &str,
        notices: &[Notice],
        vcs_info: Option<&[u8]>,
    ) -> Result<()> {
        let record = self.0.remove(label);
        if !notices.is_empty() {
            if record.is_some() {
                return Err("Registry archive already contains license notices".into());
            }
            return Ok(());
        }
        let record = record.ok_or("Missing upstream license notices")?;
        if record.source != source || record.checksum != checksum {
            return Err("Registry upstream notice does not match its locked crate".into());
        }
        let vcs: VcsInfo = serde_json::from_slice(
            vcs_info.ok_or("Registry upstream notice requires archive Git provenance")?,
        )?;
        if !lower_hex(&vcs.git.sha1, 40) || vcs.git.dirty || vcs.git.sha1 != record.git_sha {
            return Err("Registry upstream notice does not match the archive Git revision".into());
        }
        Ok(())
    }
}

fn lower_hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn optional_metadata(path: &Path) -> io::Result<Option<Metadata>> {
    match path.symlink_metadata() {
        Ok(metadata) => Ok(Some(metadata)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}

fn verify_directory(path: &Path, metadata: &Metadata) -> Result<()> {
    if !metadata.is_dir() || path.canonicalize()? != path {
        return Err("Registry upstream notice directory must be an ordinary directory".into());
    }
    Ok(())
}

fn verify_files(
    root: &Path,
    mut expected: BTreeMap<&str, &str>,
    directories: &BTreeSet<&str>,
) -> Result<()> {
    const MISMATCH: &str = "Registry upstream notices differ from their owned paths or hashes";
    verify_directory(root, &root.symlink_metadata()?)?;
    let mut pending = vec![(root.to_path_buf(), String::new())];
    while let Some((path, prefix)) = pending.pop() {
        for entry in fs::read_dir(path)? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_str().ok_or(MISMATCH)?;
            let relative = format!("{prefix}{name}");
            let path = entry.path();
            let metadata = path.symlink_metadata()?;
            if metadata.is_dir() && directories.contains(relative.as_str()) {
                verify_directory(&path, &metadata)?;
                pending.push((path, relative + "/"));
            } else {
                let digest = expected.remove(relative.as_str()).ok_or(MISMATCH)?;
                let mut bytes = Vec::new();
                open_file(&path)?.read_to_end(&mut bytes)?;
                if bytes.is_empty() || sha256_hex(&bytes) != digest {
                    return Err(MISMATCH.into());
                }
            }
        }
    }
    if !expected.is_empty() {
        return Err(MISMATCH.into());
    }
    Ok(())
}

fn unique_map<'de, D, T>(deserializer: D) -> std::result::Result<BTreeMap<String, T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    struct Unique<T>(PhantomData<T>);

    impl<'de, T: Deserialize<'de>> Visitor<'de> for Unique<T> {
        type Value = BTreeMap<String, T>;

        fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
            formatter.write_str("an object with distinct keys")
        }

        fn visit_map<A: MapAccess<'de>>(
            self,
            mut access: A,
        ) -> std::result::Result<Self::Value, A::Error> {
            let mut entries = BTreeMap::new();
            while let Some((key, value)) = access.next_entry()? {
                if entries.insert(key, value).is_some() {
                    return Err(serde::de::Error::custom(
                        "Duplicate registry upstream provenance field",
                    ));
                }
            }
            Ok(entries)
        }
    }

    deserializer.deserialize_map(Unique(PhantomData))
}
