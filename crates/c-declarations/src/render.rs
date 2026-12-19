use crate::Error;
use crate::output::ordinary_file;
use std::collections::{BTreeMap, HashMap, hash_map::Entry};
use std::ffi::OsString;
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use tempfile::TempDir;
use toml::{Table, Value};

pub struct Renderer<'a> {
    root: &'a Path,
    executable: &'a Path,
    environment: &'a BTreeMap<OsString, OsString>,
    metadata: HashMap<Option<OsString>, TempDir>,
}

impl<'a> Renderer<'a> {
    pub fn new(
        root: &'a Path,
        executable: &'a Path,
        environment: &'a BTreeMap<OsString, OsString>,
    ) -> Self {
        Self {
            root,
            executable,
            environment,
            metadata: HashMap::new(),
        }
    }

    pub fn header(
        &mut self,
        config: &Path,
        source: &Path,
        package: &str,
    ) -> Result<Vec<u8>, Error> {
        ordinary_file(config, false)?;
        ordinary_file(source, false)?;
        let relative_config = config.strip_prefix(self.root)?;
        let settings = fs::read_to_string(config)?
            .parse::<Table>()
            .map_err(|error| {
                format!(
                    "Invalid cbindgen configuration {}: {error}",
                    relative_config.display()
                )
            })?;
        let parse_dependencies = settings
            .get("parse")
            .and_then(|parse| parse.get("parse_deps"))
            .and_then(Value::as_bool)
            == Some(true);

        let mut command = Command::new(self.executable);
        command
            .env_clear()
            .envs(self.environment)
            .current_dir(self.root)
            .arg("--config")
            .arg(config);
        if parse_dependencies {
            if source.file_name().is_none_or(|name| name != "lib.rs") {
                return Err(format!(
                    "Dependency parsing requires the crate entry point: {}",
                    config.display()
                )
                .into());
            }
            let target = (settings
                .get("only_target_dependencies")
                .and_then(Value::as_bool)
                == Some(true))
            .then(|| {
                crate::pinned_tools::environment_value(self.environment, "TARGET")
                    .map_or_else(|| "host-tuple".into(), std::ffi::OsStr::to_os_string)
            });
            let metadata = self.dependency_metadata(target)?;
            command
                .args(["--crate", package, "--metadata"])
                .arg(metadata);
        } else {
            command.arg(source);
        }
        let output = command.stderr(Stdio::inherit()).output().map_err(|error| {
            format!(
                "Could not run cbindgen for {}: {error}",
                relative_config.display()
            )
        })?;
        if !output.status.success() {
            return Err(format!(
                "cbindgen failed for {}: {}",
                relative_config.display(),
                output.status
            )
            .into());
        }
        normalize_header(relative_config, output.stdout)
    }

    fn dependency_metadata(&mut self, target: Option<OsString>) -> Result<PathBuf, Error> {
        let directory = match self.metadata.entry(target) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => {
                let directory = tempfile::Builder::new().prefix("sdk-cbindgen-").tempdir()?;
                let output = File::create_new(directory.path().join("metadata.json"))?;
                let mut command = Command::new("cargo");
                command
                    .env_clear()
                    .envs(self.environment)
                    .current_dir(self.root)
                    .args([
                        "metadata",
                        "--locked",
                        "--all-features",
                        "--format-version",
                        "1",
                    ]);
                if let Some(target) = entry.key() {
                    command.arg("--filter-platform").arg(target);
                }
                let status = command.stdout(output).status().map_err(|error| {
                    format!("Could not resolve locked Cargo metadata for cbindgen: {error}")
                })?;
                if !status.success() {
                    return Err(format!(
                        "Could not resolve locked Cargo metadata for cbindgen: {status}"
                    )
                    .into());
                }
                entry.insert(directory)
            }
        };
        Ok(directory.path().join("metadata.json"))
    }
}

fn normalize_header(config: &Path, bytes: Vec<u8>) -> Result<Vec<u8>, Error> {
    let invalid = || {
        format!(
            "cbindgen returned invalid header text for {}",
            config.display()
        )
    };
    let text = String::from_utf8(bytes).map_err(|_| invalid())?;
    let text = if text.contains('\r') {
        text.replace("\r\n", "\n")
    } else {
        text
    };
    if text.trim().is_empty() || !text.ends_with('\n') || text.contains(['\r', '\0']) {
        return Err(invalid().into());
    }
    Ok(text.into_bytes())
}

pub fn module_map(module: &str, header: &str, umbrella: bool) -> Vec<u8> {
    let directive = if umbrella {
        "umbrella header"
    } else {
        "header"
    };
    format!("framework module {module} {{\n  {directive} \"{header}\"\n  export *\n}}\n")
        .into_bytes()
}

#[cfg(test)]
mod tests;
