use crate::{Error, ToolSource};
use std::collections::HashMap;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use toml::{Table, Value};

pub(crate) struct Tools<'a> {
    root: &'a Path,
    source: ToolSource,
    pins: Option<Table>,
    commands: HashMap<(String, String), PathBuf>,
}

impl<'a> Tools<'a> {
    pub(crate) fn new(root: &'a Path, source: ToolSource) -> Self {
        Self {
            root,
            source,
            pins: None,
            commands: HashMap::new(),
        }
    }

    fn pins(&mut self) -> Result<&Table, Error> {
        if self.pins.is_none() {
            let manifest = self.root.join("mise.toml");
            let mut document = fs::read_to_string(manifest)?.parse::<Table>()?;
            self.pins = Some(match document.remove("tools") {
                None => Table::new(),
                Some(Value::Table(tools)) => tools,
                _ => return Err("mise.toml tools must be a table".into()),
            });
        }
        Ok(self.pins.as_ref().unwrap())
    }

    pub(crate) fn has_pin(&mut self, setting: &str) -> Result<bool, Error> {
        Ok(self.pins()?.contains_key(setting))
    }

    pub(crate) fn is_current_platform(&mut self, setting: &str) -> Result<bool, Error> {
        let Some(pin) = self.pins()?.get(setting) else {
            return Ok(false);
        };
        let Some(platforms) = pin.get("os") else {
            return Ok(true);
        };
        let platforms = platforms.as_array().ok_or("tool os must be an array")?;
        Ok(platforms
            .iter()
            .any(|platform| platform.as_str() == Some(env::consts::OS)))
    }

    pub(crate) fn require(&mut self, name: &str, setting: &str) -> Result<PathBuf, Error> {
        let key = (name.to_owned(), setting.to_owned());
        if let Some(command) = self.commands.get(&key) {
            return Ok(command.clone());
        }
        let command = match self.source {
            ToolSource::Mise => from_mise(self.root, name)?,
            ToolSource::Path => self.resolve_pinned_tool(name, setting)?,
        };
        self.commands.insert(key, command.clone());
        Ok(command)
    }

    fn resolve_pinned_tool(&mut self, name: &str, setting: &str) -> Result<PathBuf, Error> {
        let root = self.root;
        let pin = self.pins()?.get(setting).ok_or_else(|| {
            format!(
                "Required tool {name} is not pinned; add {setting} to {}",
                root.join("mise.toml").display()
            )
        })?;
        let version = pin
            .as_str()
            .or_else(|| pin.get("version").and_then(Value::as_str))
            .ok_or_else(|| format!("{setting} must declare a tool version"))?;
        let command = from_path(root, name)
            .ok_or_else(|| format!("Missing {name}; run mise install in {}", root.display()))?;
        let actual = output(Command::new(&command).arg("--version").current_dir(root))?;
        if !matches_version(&actual, version) {
            return Err(format!("{name} differs from mise.toml: {actual}").into());
        }
        Ok(command)
    }
}

fn from_mise(root: &Path, name: &str) -> Result<PathBuf, Error> {
    let command = output(
        Command::new("mise")
            .args(["which", name])
            .env("MISE_AUTO_INSTALL", "0")
            .current_dir(root),
    )?;
    let executable = PathBuf::from(command);
    if !executable.is_absolute() || !is_executable(&executable) {
        return Err(format!("mise did not resolve an installed executable for {name}").into());
    }
    Ok(executable)
}

fn output(command: &mut Command) -> Result<String, Error> {
    let result = command.output()?;
    if !result.status.success() {
        return Err(format!(
            "Unable to run {}: {} {}",
            command.get_program().to_string_lossy(),
            result.status,
            String::from_utf8_lossy(&result.stderr).trim(),
        )
        .into());
    }
    Ok(String::from_utf8(result.stdout)?
        .trim_end_matches(['\r', '\n'])
        .to_owned())
}

fn from_path(root: &Path, name: &str) -> Option<PathBuf> {
    let path = env::var_os("PATH")?;
    env::split_paths(&path).find_map(|directory| {
        let candidate = root.join(directory).join(name);
        find_executable(candidate)
    })
}

#[cfg(not(windows))]
fn find_executable(candidate: PathBuf) -> Option<PathBuf> {
    is_executable(&candidate).then_some(candidate)
}

#[cfg(windows)]
fn find_executable(candidate: PathBuf) -> Option<PathBuf> {
    use std::ffi::OsString;

    let extensions =
        env::var_os("PATHEXT").unwrap_or_else(|| OsString::from(".COM;.EXE;.BAT;.CMD"));
    if candidate.extension().is_some() && is_executable(&candidate) {
        return Some(candidate);
    }
    extensions
        .to_string_lossy()
        .split(';')
        .find_map(|extension| {
            let path = candidate.with_extension(extension.trim_start_matches('.'));
            is_executable(&path).then_some(path)
        })
}

fn is_executable(path: &Path) -> bool {
    let Ok(metadata) = fs::metadata(path) else {
        return false;
    };
    if !metadata.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        metadata.permissions().mode() & 0o111 != 0
    }
    #[cfg(not(unix))]
    true
}

fn matches_version(output: &str, version: &str) -> bool {
    if version.is_empty() {
        return false;
    }
    let numeric = |byte: u8| byte.is_ascii_digit() || byte == b'.';
    output.match_indices(version).any(|(start, _)| {
        let bytes = output.as_bytes();
        let before = start.checked_sub(1).and_then(|index| bytes.get(index));
        let after = bytes.get(start + version.len());
        !before.copied().is_some_and(numeric) && !after.copied().is_some_and(numeric)
    })
}

#[cfg(test)]
mod tests;
