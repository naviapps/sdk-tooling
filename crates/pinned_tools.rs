//! Resolve local executables against the repository's mise pins.

use crate::Error;
use std::{
    collections::BTreeMap,
    env,
    ffi::{OsStr, OsString},
    fs,
    path::{Path, PathBuf},
    process::Command,
};
use toml::{Table, Value};

pub(crate) fn read_pins(root: &Path) -> Result<Table, Error> {
    let manifest = root.join("mise.toml");
    let mut document = fs::read_to_string(manifest)?.parse::<Table>()?;
    match document.remove("tools") {
        None => Ok(Table::new()),
        Some(Value::Table(tools)) => Ok(tools),
        _ => Err("mise.toml tools must be a table".into()),
    }
}

pub(crate) fn resolve(
    root: &Path,
    pins: &Table,
    name: &str,
    setting: &str,
    environment: &BTreeMap<OsString, OsString>,
) -> Result<PathBuf, Error> {
    let pin = pins.get(setting).ok_or_else(|| {
        format!(
            "Required tool {name} is not pinned; add {setting} to {}",
            root.join("mise.toml").display()
        )
    })?;
    let version = pin
        .as_str()
        .or_else(|| pin.get("version").and_then(Value::as_str))
        .ok_or_else(|| format!("{setting} must declare a tool version"))?;
    let command = from_path(root, name, environment)
        .ok_or_else(|| format!("Missing {name}; run mise install in {}", root.display()))?;
    let actual = output(
        Command::new(&command)
            .arg("--version")
            .current_dir(root)
            .env_clear()
            .envs(environment),
    )?;
    if !matches_version(&actual, version) {
        return Err(format!("{name} differs from mise.toml: {actual}").into());
    }
    Ok(command)
}

pub(crate) fn output(command: &mut Command) -> Result<String, Error> {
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

pub(crate) fn environment_value<'a>(
    environment: &'a BTreeMap<OsString, OsString>,
    name: &str,
) -> Option<&'a OsStr> {
    #[cfg(windows)]
    return environment
        .iter()
        .find(|(key, _)| key.to_string_lossy().eq_ignore_ascii_case(name))
        .map(|(_, value)| value.as_os_str());
    #[cfg(not(windows))]
    environment.get(OsStr::new(name)).map(OsString::as_os_str)
}

fn from_path(
    root: &Path,
    name: &str,
    environment: &BTreeMap<OsString, OsString>,
) -> Option<PathBuf> {
    let path = environment_value(environment, "PATH")?;
    env::split_paths(path).find_map(|directory| {
        let candidate = root.join(directory).join(name);
        find_executable(candidate, environment)
    })
}

#[cfg(not(windows))]
fn find_executable(candidate: PathBuf, _: &BTreeMap<OsString, OsString>) -> Option<PathBuf> {
    is_executable(&candidate).then_some(candidate)
}

#[cfg(windows)]
fn find_executable(
    candidate: PathBuf,
    environment: &BTreeMap<OsString, OsString>,
) -> Option<PathBuf> {
    let extensions = environment_value(environment, "PATHEXT")
        .unwrap_or_else(|| OsStr::new(".COM;.EXE;.BAT;.CMD"));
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

#[cfg(unix)]
pub(crate) fn is_executable(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;

    fs::metadata(path)
        .is_ok_and(|metadata| metadata.is_file() && metadata.permissions().mode() & 0o111 != 0)
}

#[cfg(not(unix))]
pub(crate) fn is_executable(path: &Path) -> bool {
    path.is_file()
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
mod tests {
    use super::matches_version;

    #[test]
    fn version_output_contains_the_complete_declared_version() {
        assert!(matches_version("ruff 0.17.6", "0.17.6"));
        assert!(matches_version("ShellCheck\nversion: 0.11.0", "0.11.0"));
        assert!(matches_version(
            "cargo-machete v0.9.1-beta.2 (abcdef)",
            "0.9.1-beta.2"
        ));
        assert!(!matches_version("ruff 0.17.60", "0.17.6"));
        assert!(!matches_version("ruff 10.17.6", "0.17.6"));
        assert!(!matches_version("ruff 0.17.6.1", "0.17.6"));
        assert!(!matches_version("ruff 0.17.6", ""));
    }
}
