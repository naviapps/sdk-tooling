use crate::{Result, is_link, ordinary_component, sha256_hex};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, btree_map::Entry},
    fs, io,
    path::{Component, Path, PathBuf},
};

type Digests = BTreeMap<String, String>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WorkspacePackage {
    id: String,
    directory: PathBuf,
    build_scripts: Vec<PathBuf>,
}

#[derive(Serialize)]
pub(crate) struct WorkspaceSnapshot {
    inputs: Digests,
    packages: BTreeMap<String, Digests>,
}

pub(crate) struct Input {
    pub(crate) bytes: Vec<u8>,
    pub(crate) digest: String,
}

struct Inputs<'a> {
    root: &'a Path,
    files: BTreeMap<PathBuf, Option<Input>>,
}

impl Inputs<'_> {
    fn get(&mut self, path: &Path) -> Result<Option<&Input>> {
        let input = match self.files.entry(path.to_owned()) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => entry.insert(read_input(self.root, path)?),
        };
        Ok(input.as_ref())
    }

    fn require(&mut self, path: &Path) -> Result<&Input> {
        self.get(path)?
            .ok_or_else(|| "Build input must be a regular file".into())
    }
}

pub(crate) fn capture_workspace(
    root: &Path,
    lock_digest: &str,
    selected: Vec<WorkspacePackage>,
) -> Result<WorkspaceSnapshot> {
    let mut files = Inputs {
        root,
        files: BTreeMap::new(),
    };
    let mut inputs = BTreeMap::from([
        ("Cargo.lock".into(), lock_digest.into()),
        (
            "Cargo.toml".into(),
            files.require(Path::new("Cargo.toml"))?.digest.clone(),
        ),
    ]);
    let config_dir = root.join(".cargo");
    let config_alias = config_dir
        .symlink_metadata()
        .is_ok_and(|metadata| is_link(&metadata));
    for name in [
        "rust-toolchain.toml",
        "rust-toolchain",
        ".cargo/config",
        ".cargo/config.toml",
    ] {
        let path = Path::new(name);
        let digest = if config_alias && path.starts_with(".cargo") {
            // Workspace config can use an aliased .cargo directory. Build inputs
            // selected below still reject links within their source boundary.
            read_input(&config_dir, path.strip_prefix(".cargo")?)?.map(|input| input.digest)
        } else {
            files.get(path)?.map(|input| input.digest.clone())
        };
        if let Some(digest) = digest {
            inputs.insert(name.into(), digest);
        }
    }
    let mut packages = BTreeMap::new();
    for package in selected {
        let directory = relative_directory(&package.directory)?;
        let manifest = directory.join("Cargo.toml");
        let input = files.require(&manifest)?;
        let mut hashes = BTreeMap::from([(portable(&manifest)?, input.digest.clone())]);
        let fallback =
            fallback_build_script(root, directory, &input.bytes, &package.build_scripts)?;
        let mut scripts = package.build_scripts;
        if let Some(path) = fallback
            && (path.required || files.get(&path.relative)?.is_some())
        {
            scripts.push(path.relative);
        }
        for parent in directory.ancestors().skip(1) {
            let path = parent.join("Cargo.toml");
            if let Some(input) = files.get(&path)? {
                hashes.insert(portable(&path)?, input.digest.clone());
            }
        }
        for path in scripts {
            let name = portable(&path)?;
            let digest = if path == Path::new("Cargo.lock") {
                lock_digest
            } else {
                &files.require(&path)?.digest
            };
            hashes.insert(name, digest.to_owned());
        }
        if packages.insert(package.id, hashes).is_some() {
            return Err("Workspace snapshot contains duplicate packages".into());
        }
    }
    Ok(WorkspaceSnapshot { inputs, packages })
}

fn relative_directory(path: &Path) -> Result<&Path> {
    if path == Path::new(".") {
        Ok(Path::new(""))
    } else {
        portable(path)?;
        Ok(path)
    }
}

fn portable(path: &Path) -> Result<String> {
    let components: Vec<_> = path
        .components()
        .map(|component| match component {
            Component::Normal(name) => name.to_str().filter(|name| ordinary_component(name)),
            _ => None,
        })
        .collect::<Option<_>>()
        .filter(|parts: &Vec<_>| !parts.is_empty())
        .ok_or("Build input escapes its selected source root")?;
    Ok(components.join("/"))
}

pub(crate) struct BuildScript {
    pub(crate) relative: PathBuf,
    pub(crate) required: bool,
}

pub(crate) fn fallback_build_script(
    root: &Path,
    directory: &Path,
    manifest: &[u8],
    declared: &[PathBuf],
) -> Result<Option<BuildScript>> {
    if !declared.is_empty() {
        return Ok(None);
    }
    let document: toml::Table = std::str::from_utf8(manifest)
        .ok()
        .and_then(|text| toml::from_str(text).ok())
        .ok_or("Build source requires a valid Cargo.toml")?;
    Ok(
        match document
            .get("package")
            .and_then(|package| package.get("build"))
        {
            Some(toml::Value::Boolean(false)) => None,
            Some(toml::Value::String(path)) => Some(BuildScript {
                relative: build_path(root, directory, Path::new(path))?,
                required: true,
            }),
            _ => Some(BuildScript {
                relative: directory.join("build.rs"),
                required: false,
            }),
        },
    )
}

pub(crate) fn build_path(root: &Path, directory: &Path, path: &Path) -> Result<PathBuf> {
    let absolute = std::path::absolute(root.join(directory).join(path))?;
    let mut normalized = PathBuf::new();
    for component in absolute.components() {
        match component {
            Component::ParentDir => {
                normalized.pop();
            }
            component => normalized.push(component),
        }
    }
    strip_source_root(root, &normalized)
        .map(Path::to_owned)
        .ok_or_else(|| "Build input escapes its selected source root".into())
}

pub(super) fn strip_source_root<'a>(root: &Path, path: &'a Path) -> Option<&'a Path> {
    if let Ok(relative) = path.strip_prefix(root) {
        return Some(relative);
    }
    #[cfg(windows)]
    {
        // As in Windows pathlib, drive and directory casing does not change the
        // workspace boundary. Files are always read below the original root.
        let mut relative = path.components();
        if root.components().all(|base| {
            relative.next().is_some_and(|component| {
                base.as_os_str().to_string_lossy().to_lowercase()
                    == component.as_os_str().to_string_lossy().to_lowercase()
            })
        }) {
            return Some(relative.as_path());
        }
    }
    None
}

pub(crate) fn read_input(root: &Path, path: &Path) -> Result<Option<Input>> {
    let Some(file) = input_file(root, path, false)? else {
        return Ok(None);
    };
    let bytes = fs::read(file)?;
    let digest = sha256_hex(&bytes);
    Ok(Some(Input { bytes, digest }))
}

pub(crate) fn input_file(
    root: &Path,
    path: &Path,
    require_parent_directories: bool,
) -> Result<Option<PathBuf>> {
    let mut current = root.to_owned();
    let mut components = path.components().peekable();
    while let Some(Component::Normal(name)) = components.next() {
        current.push(name);
        let metadata = match current.symlink_metadata() {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error)
                if error.kind() == io::ErrorKind::NotADirectory && !require_parent_directories =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error.into()),
        };
        if is_link(&metadata) {
            return Err("Selected build source contains a link".into());
        }
        if require_parent_directories && components.peek().is_some() && !metadata.is_dir() {
            return Err("Selected Git source must have ordinary parent directories".into());
        }
        if components.peek().is_none() && metadata.is_file() {
            return Ok(Some(current));
        }
    }
    Err("Build input must be a regular file".into())
}
