use super::{
    Resolution,
    run::{Request, Selection},
};
use crate::{Result, git_consumer::Delivery, sha256_hex};
use serde_json::{Value, json};
use std::{
    fs::{self, File, OpenOptions},
    io::{Seek, Write},
    path::{Path, PathBuf},
};

pub(super) struct Evidence {
    destination: Option<PathBuf>,
    report: Option<File>,
    record: Value,
    first_resolution: bool,
    output: String,
}

impl Evidence {
    pub(super) fn new(
        destination: Option<&Path>,
        delivery: &Delivery,
        modes: &[Selection],
    ) -> Result<Self> {
        let destination = destination
            .map(|path| -> Result<PathBuf> {
                let parent = path.parent().ok_or("Missing consumer evidence directory")?;
                let name = path
                    .file_name()
                    .ok_or("Missing consumer evidence filename")?;
                let resolved = resolve_directory(parent)?.join(name);
                if resolved.starts_with(delivery.producer_root.canonicalize()?) {
                    return Err(
                        "Retained consumer evidence must remain outside the SDK checkout".into(),
                    );
                }
                let mut paths = vec![resolved.clone(), resolved.with_extension("Cargo.lock")];
                if modes.is_empty() {
                    paths.push(metadata_path(&resolved, None));
                } else {
                    paths.extend(
                        modes
                            .iter()
                            .map(|mode| metadata_path(&resolved, Some(&mode.name))),
                    );
                }
                for path in paths {
                    if path.symlink_metadata().is_ok() {
                        return Err(format!(
                            "Consumer evidence output already exists: {}",
                            path.display()
                        )
                        .into());
                    }
                }
                fs::create_dir_all(resolved.parent().expect("resolved directory"))?;
                Ok(resolved)
            })
            .transpose()?;
        let report = destination.as_deref().map(create_file).transpose()?;
        let record = json!({
            "sdkRevision": delivery.revision,
            "sdkTree": delivery.tree,
            "remoteAuthenticationTested": false,
            "nativeRebuilt": false,
            "state": "running",
        });
        let mut evidence = Self {
            destination,
            report,
            record,
            first_resolution: true,
            output: String::new(),
        };
        evidence.save()?;
        Ok(evidence)
    }

    pub(super) fn resolution(
        &mut self,
        request: &Request,
        mode: Option<&str>,
        lock: &str,
        metadata: &str,
        admission: &Resolution,
    ) -> Result<()> {
        let delivery = &request.delivery;
        let package_count = admission.package_count;
        let normal_dependencies = admission.normal_dependencies.as_deref();
        let host = request.host.as_deref();
        let target = request.target.as_deref();
        if self.first_resolution {
            let mut rust = json!({
                "delivery": "complete-local-Git-mirror",
                "mirrorTree": delivery.tree,
                "gitIdentity": format!("git+{}?rev={}#{}", delivery.url, delivery.revision, delivery.revision),
                "cargoLockSHA256": sha256_hex(lock.as_bytes()),
            });
            if let (Some(host), Some(target)) = (host, target) {
                rust["host"] = json!(host);
                rust["target"] = json!(target);
            }
            if !delivery.dependencies.is_empty() {
                rust["gitDependencies"] = json!(
                    delivery
                        .dependencies
                        .iter()
                        .map(|(name, pin)| {
                            (name, format!("git+{}?rev={}#{}", pin.git, pin.rev, pin.rev))
                        })
                        .collect::<std::collections::BTreeMap<_, _>>()
                );
            }
            if !delivery.pins.registry.is_empty() {
                rust["registryDependencies"] = json!(delivery.pins.registry.iter().map(|(name, pin)| {
                    (name, json!({"version": &pin.version[1..], "features": pin.features, "source": super::PUBLIC_REGISTRY}))
                }).collect::<std::collections::BTreeMap<_, _>>());
            }
            self.record["rust"] = rust;
        }
        let rust = &mut self.record["rust"];
        if let Some(mode) = mode {
            rust["modes"][mode] =
                json!({"state": "resolved", "resolvedPackageCount": package_count});
        } else {
            rust["resolvedPackageCount"] = json!(package_count);
        }
        if let Some(destination) = &self.destination {
            if self.first_resolution {
                create_file(&destination.with_extension("Cargo.lock"))?
                    .write_all(lock.as_bytes())?;
            }
            create_file(&metadata_path(destination, mode))?.write_all(metadata.as_bytes())?;
        }
        self.first_resolution = false;
        if let (Some(mode), Some(names)) = (mode, normal_dependencies) {
            rust["modes"][mode]["checks"] = json!({"normalDependencies": names});
            rust["modes"][mode]["state"] = json!("checked");
        }
        self.save()
    }

    pub(super) fn runtime(&mut self, mode: Option<&str>, output: &str) -> Result<()> {
        self.output.push_str(output);
        if let Some(mode) = mode {
            self.record["rust"]["modes"][mode]["state"] = json!("passed");
            self.record["rust"]["modes"][mode]["runtimeOutput"] = json!(output);
        }
        self.save()
    }

    pub(super) fn finish(&mut self, result: &Result<()>) -> Result<()> {
        match result {
            Ok(()) => {
                self.record["state"] = json!("passed");
                let rust = &mut self.record["rust"];
                rust["runtimeOutput"] = json!(self.output);
                if let (Some(host), Some(target)) = (rust["host"].as_str(), rust["target"].as_str())
                {
                    rust["execution"] = json!(if host == target { "native" } else { "emulated" });
                }
            }
            Err(error) => {
                self.record["state"] = json!("failed");
                self.record["failure"] = json!(error.to_string());
            }
        }
        self.save()
    }

    fn save(&mut self) -> Result<()> {
        if let Some(file) = &mut self.report {
            file.rewind()?;
            serde_json::to_writer_pretty(&mut *file, &self.record)?;
            file.write_all(b"\n")?;
            let length = file.stream_position()?;
            file.set_len(length)?;
            file.flush()?;
        }
        Ok(())
    }

    pub(super) fn output(&self) -> &str {
        &self.output
    }
}

fn create_file(path: &Path) -> Result<File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .map_err(|error| {
            format!(
                "Cannot retain consumer evidence {}: {error}",
                path.display()
            )
            .into()
        })
}

fn metadata_path(destination: &Path, mode: Option<&str>) -> PathBuf {
    destination.with_extension(match mode {
        Some(mode) => format!("{mode}.cargo-metadata.json"),
        None => "cargo-metadata.json".to_owned(),
    })
}

fn resolve_directory(path: &Path) -> Result<PathBuf> {
    if path.exists() {
        return Ok(path.canonicalize()?);
    }
    let parent = path.parent().ok_or("Invalid consumer evidence directory")?;
    let name = path
        .file_name()
        .ok_or("Invalid consumer evidence directory")?;
    Ok(resolve_directory(parent)?.join(name))
}
