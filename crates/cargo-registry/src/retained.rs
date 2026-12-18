use crate::{
    Notice, NoticeScope, PackageRequest, Result, VerifiedArchive, VerifiedPackage,
    check_relative_path, is_link, open_file, sha256_hex,
};
use caseless::default_case_fold_str;
use serde::{
    Deserialize, Deserializer, Serialize, Serializer,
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
const MISMATCH: &str = "Registry upstream notices differ from their owned paths or hashes";

type NoticeFiles = BTreeMap<String, Vec<u8>>;

/// Snapshot of the notice files to ship with a verified registry dependency graph.
#[derive(Serialize)]
pub struct CapturedNotices {
    /// Generated archive originals and their checksum index.
    #[serde(serialize_with = "serialize_files")]
    pub files: NoticeFiles,
    /// Verified workspace-owned upstream originals and their original manifest.
    #[serde(serialize_with = "serialize_files")]
    pub retained: NoticeFiles,
}

fn serialize_files<S: Serializer>(
    files: &NoticeFiles,
    serializer: S,
) -> std::result::Result<S::Ok, S::Error> {
    serializer.collect_map(files.iter().map(|(path, bytes)| (path, hex::encode(bytes))))
}

/// A retained notice inventory captured from an independently verified source.
pub struct RetainedNoticeDocument<'a> {
    /// Exact bytes of `registry-upstream-notices.json`.
    pub manifest: &'a [u8],
    /// Crate directory labels this source owns for the selected graph, or all records.
    pub selected: Option<&'a [&'a str]>,
}

struct OwnedPaths<'a> {
    files: BTreeMap<&'a str, &'a str>,
    directories: BTreeSet<&'a str>,
}

#[derive(Serialize)]
struct ArchiveRecord<'a> {
    checksum: String,
    directory: String,
    files: BTreeMap<String, String>,
    source: &'a str,
}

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
    verify_selected(lock_bytes, requests, workspace_root, "ThirdParty").map(drop)
}

/// Verify locked archives using retained originals captured from committed sources.
///
/// The originals map is keyed relative to `RegistryUpstream`. Selected records
/// must have distinct crate identities, and every original must match its owned
/// hash. Returned packages contain only notice bytes sourced from their archives.
pub fn verify_with_retained_notices(
    lock_bytes: &[u8],
    requests: &[PackageRequest<'_>],
    documents: &[RetainedNoticeDocument<'_>],
    originals: &BTreeMap<String, Vec<u8>>,
) -> Result<Vec<VerifiedPackage>> {
    let mut index = Index::default();
    for document in documents {
        let mut source = Index::parse(document.manifest)?;
        let records = if let Some(names) = document.selected {
            let mut records = BTreeMap::new();
            for &name in names {
                let (name, record) = source
                    .0
                    .remove_entry(name)
                    .ok_or("Registry upstream notice record is absent from its selected source")?;
                records.insert(name, record);
            }
            records
        } else {
            source.0
        };
        for (name, record) in records {
            if index.0.insert(name, record).is_some() {
                return Err("Registry upstream notices have conflicting package owners".into());
            }
        }
    }
    let expected = index.owned_paths()?.files;
    if expected.len() != originals.len()
        || !expected.iter().all(|(&path, &digest)| {
            originals
                .get(path)
                .is_some_and(|bytes| !bytes.is_empty() && sha256_hex(bytes) == digest)
        })
    {
        return Err(MISMATCH.into());
    }
    Ok(index
        .verify_archives(lock_bytes, requests)?
        .into_iter()
        .map(|archive| archive.package)
        .collect())
}

/// Capture distribution-ready notices from the same bytes verified for the
/// selected locked archives and workspace-owned originals.
pub fn capture_notices(
    lock_bytes: &[u8],
    requests: &[PackageRequest<'_>],
    workspace_root: &Path,
    notice_directory: &str,
) -> Result<CapturedNotices> {
    let (archives, retained) =
        verify_selected(lock_bytes, requests, workspace_root, notice_directory)?;
    render_notices(
        archives
            .into_iter()
            .zip(requests.iter().map(|request| request.source)),
        retained,
    )
}

pub(super) fn render_notices<'a>(
    archives: impl Iterator<Item = (VerifiedArchive, &'a str)>,
    retained: NoticeFiles,
) -> Result<CapturedNotices> {
    let mut files = BTreeMap::new();
    let mut records = Vec::new();
    for (archive, source) in archives {
        let package = archive.package;
        if package.notices.is_empty() {
            continue;
        }
        let directory = format!("{}-{}", package.name, package.version);
        let mut digests = BTreeMap::new();
        for notice in package.notices {
            digests.insert(notice.path.clone(), sha256_hex(&notice.contents));
            files.insert(format!("{directory}/{}", notice.path), notice.contents);
        }
        records.push(ArchiveRecord {
            checksum: archive.checksum,
            directory,
            files: digests,
            source,
        });
    }
    records.sort_unstable_by(|a, b| a.directory.cmp(&b.directory));
    files.insert(
        "registry-notices.json".into(),
        notice_index_bytes(&records)?,
    );
    Ok(CapturedNotices { files, retained })
}

fn notice_index_bytes(records: &[ArchiveRecord<'_>]) -> Result<Vec<u8>> {
    use std::fmt::Write;

    // Preserve the published index bytes, including ASCII JSON escapes.
    let json = serde_json::to_string_pretty(records)?;
    let mut index = String::with_capacity(json.len() + 1);
    for character in json.chars() {
        if character.is_ascii() && character != '\u{7f}' {
            index.push(character);
        } else {
            for unit in character.encode_utf16(&mut [0; 2]) {
                write!(index, "\\u{unit:04x}")?;
            }
        }
    }
    index.push('\n');
    Ok(index.into_bytes())
}

fn verify_selected(
    lock_bytes: &[u8],
    requests: &[PackageRequest<'_>],
    workspace_root: &Path,
    notice_directory: &str,
) -> Result<(Vec<VerifiedArchive>, NoticeFiles)> {
    let (mut retained, files) = load_retained(workspace_root, notice_directory)?;
    let archives = retained.verify_archives(lock_bytes, requests)?;
    Ok((archives, files))
}

pub(super) fn load_retained(
    workspace_root: &Path,
    notice_directory: &str,
) -> Result<(Index, NoticeFiles)> {
    check_relative_path(notice_directory)?;
    let mut directory = workspace_root.canonicalize()?;
    for component in notice_directory.split('/') {
        directory.push(component);
        if let Some(metadata) = optional_metadata(&directory)? {
            verify_directory(&directory, &metadata)?;
        }
    }
    Index::load(&directory)
}

impl Index {
    fn parse(bytes: &[u8]) -> Result<Self> {
        let index: Self = serde_json::from_slice(bytes)?;
        if index.0.is_empty() {
            return Err("Invalid registry upstream notice manifest".into());
        }
        Ok(index)
    }

    fn load(third_party: &Path) -> Result<(Self, NoticeFiles)> {
        let manifest = third_party.join(INDEX_NAME);
        let directory = third_party.join(DIRECTORY);
        if optional_metadata(&manifest)?.is_none() {
            if optional_metadata(&directory)?.is_some() {
                return Err("RegistryUpstream requires its ownership manifest".into());
            }
            return Ok((Self::default(), BTreeMap::new()));
        }
        let mut manifest_bytes = Vec::new();
        open_file(&manifest)?.read_to_end(&mut manifest_bytes)?;
        let index = Self::parse(&manifest_bytes)?;
        let expected = index.owned_paths()?;
        let mut files = verify_files(&directory, expected.files, &expected.directories)?;
        files.insert(INDEX_NAME.into(), manifest_bytes);
        Ok((index, files))
    }

    fn owned_paths(&self) -> Result<OwnedPaths<'_>> {
        let mut expected = BTreeMap::new();
        let mut aliases = BTreeMap::new();
        let mut directories = BTreeSet::new();
        for record in self.0.values() {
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
        if directories
            .iter()
            .any(|parent| expected.contains_key(parent))
        {
            return Err("Registry upstream notice path is both a file and a directory".into());
        }
        Ok(OwnedPaths {
            files: expected,
            directories,
        })
    }

    fn verify_archives(
        &mut self,
        lock_bytes: &[u8],
        requests: &[PackageRequest<'_>],
    ) -> Result<Vec<VerifiedArchive>> {
        Self::check_selection(
            requests
                .iter()
                .map(|request| (request.name, request.version)),
        )?;
        let archives =
            crate::verify_packages(lock_bytes, requests, NoticeScope::TopLevel, Some(self))?;
        self.require_consumed()?;
        Ok(archives)
    }

    pub(super) fn check_selection<'a>(
        packages: impl Iterator<Item = (&'a str, &'a str)>,
    ) -> Result<()> {
        let mut selected = BTreeSet::new();
        for (name, version) in packages {
            if !selected.insert(format!("{name}-{version}")) {
                return Err("Registry notice directory has conflicting package identities".into());
            }
        }
        Ok(())
    }

    pub(super) fn require_consumed(&self) -> Result<()> {
        if !self.0.is_empty() {
            return Err("Registry upstream notices name crates outside the selected graph".into());
        }
        Ok(())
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
    if !metadata.is_dir() || is_link(metadata) || path.canonicalize()? != path {
        return Err("Registry upstream notice directory must be an ordinary directory".into());
    }
    Ok(())
}

fn verify_files(
    root: &Path,
    mut expected: BTreeMap<&str, &str>,
    directories: &BTreeSet<&str>,
) -> Result<NoticeFiles> {
    verify_directory(root, &root.symlink_metadata()?)?;
    let mut pending = vec![(root.to_path_buf(), String::new())];
    let mut files = BTreeMap::new();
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
                files.insert(format!("{DIRECTORY}/{relative}"), bytes);
            }
        }
    }
    if !expected.is_empty() {
        return Err(MISMATCH.into());
    }
    Ok(files)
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
