use crate::{Error, ToolSource, pinned_tools};
use std::collections::HashMap;
use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;
use toml::Table;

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
            self.pins = Some(pinned_tools::read_pins(self.root)?);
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
            ToolSource::Path => pinned_tools::resolve(
                self.root,
                self.pins()?,
                name,
                setting,
                &std::env::vars_os().collect(),
            )?,
        };
        self.commands.insert(key, command.clone());
        Ok(command)
    }
}

fn from_mise(root: &Path, name: &str) -> Result<PathBuf, Error> {
    let command = pinned_tools::output(
        Command::new("mise")
            .args(["which", name])
            .env("MISE_AUTO_INSTALL", "0")
            .current_dir(root),
    )?;
    let executable = PathBuf::from(command);
    if !executable.is_absolute() || !pinned_tools::is_executable(&executable) {
        return Err(format!("mise did not resolve an installed executable for {name}").into());
    }
    Ok(executable)
}
