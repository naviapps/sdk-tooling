use super::relative_path;
use crate::{Result, hash_file, is_link, native_output_inventory, sha256_hex, workspace};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::{self, Cursor, Seek, Write},
    path::{Path, PathBuf},
};

const X64_MACHINE: u16 = 0x8664;
const FIXTURES_CHANGED: &str = "Windows Rust fixture executables changed during acceptance";
const CONSUMER_DIRECTORY: &str = "rust-consumer";
const CONSUMER_REPORT: &str = "rust-consumer.json";
const CONSUMER_CHANGED: &str = "Windows Rust consumer evidence changed during acceptance";

pub(super) fn consumer_report(workspace: &Path) -> PathBuf {
    workspace.join(CONSUMER_DIRECTORY).join(CONSUMER_REPORT)
}

pub(super) struct ConsumerEvidence {
    directory: PathBuf,
    hashes: BTreeMap<String, String>,
}

impl ConsumerEvidence {
    pub(super) fn capture(workspace: &Path) -> Result<Self> {
        let directory = workspace.join(CONSUMER_DIRECTORY);
        let hashes = consumer_hashes(&ordinary_directory(&directory)?)?;
        if !hashes.contains_key(CONSUMER_REPORT) {
            return Err("Expected a Windows Rust consumer report".into());
        }
        Ok(Self { directory, hashes })
    }

    pub(super) fn stage(&self, output: &Path, receipt: &str) -> Result<&BTreeMap<String, String>> {
        let directory = ordinary_directory(&self.directory).map_err(|_| CONSUMER_CHANGED)?;
        if !consumer_hashes(&directory).is_ok_and(|hashes| hashes == self.hashes) {
            return Err(CONSUMER_CHANGED.into());
        }
        let output = ordinary_directory(output)?;
        for name in self.hashes.keys() {
            if name.eq_ignore_ascii_case(receipt) || output.join(name).symlink_metadata().is_ok() {
                return Err("Windows Rust consumer evidence requires distinct output files".into());
            }
        }
        for (name, digest) in &self.hashes {
            let source = ordinary_file(&directory, Path::new(name))?;
            stage_file(&output, Path::new(name), digest, |copy| {
                io::copy(&mut File::open(source)?, copy)?;
                Ok(())
            })?;
        }
        Ok(&self.hashes)
    }
}

fn consumer_hashes(directory: &Path) -> Result<BTreeMap<String, String>> {
    let inventory = native_output_inventory(directory)?;
    if !inventory.links.is_empty()
        || inventory
            .files
            .keys()
            .any(|name| name.contains('/') || relative_path(name).is_err())
    {
        return Err("Windows Rust consumer evidence requires ordinary sidecar files".into());
    }
    Ok(inventory.files)
}

pub(super) struct FixtureInventory {
    pub(super) paths: Vec<PathBuf>,
    pub(super) directory: PathBuf,
    pub(super) hashes: BTreeMap<String, String>,
}

impl FixtureInventory {
    pub(super) fn verify_unchanged(&self) -> Result<()> {
        let names = self.hashes.keys().cloned().collect::<Vec<_>>();
        if fixture_inventory(&self.directory, &names, None)
            .is_ok_and(|inventory| inventory.hashes == self.hashes)
        {
            return Ok(());
        }
        Err(FIXTURES_CHANGED.into())
    }
}

pub(super) fn rust_inputs(root: &Path, packages: &[String]) -> Result<BTreeMap<String, String>> {
    let root = ordinary_directory(root)?;
    let mut paths = [
        PathBuf::from("Cargo.toml"),
        PathBuf::from("Cargo.lock"),
        PathBuf::from("rust-toolchain.toml"),
    ]
    .to_vec();
    let mut pending: Vec<_> = packages
        .iter()
        .map(|name| relative_path(name).map(Path::to_owned))
        .collect::<Result<_>>()?;
    while let Some(relative) = pending.pop() {
        let directory = root.join(&relative);
        if !same_path(&directory, &ordinary_directory(&directory)?) {
            return Err("Windows Rust input tree must be an ordinary directory".into());
        }
        for entry in directory.read_dir()? {
            let entry = entry?;
            let metadata = entry.path().symlink_metadata()?;
            let name = entry.file_name();
            if is_link(&metadata) {
                return Err("Windows Rust input tree must use ordinary paths".into());
            }
            if metadata.is_dir() {
                if name != "target" {
                    pending.push(relative.join(name));
                }
            } else {
                paths.push(relative.join(name));
            }
        }
    }
    paths
        .iter()
        .map(|path| {
            let name = workspace::portable(path)?;
            let bytes = File::open(ordinary_file(&root, path)?)?;
            Ok((name, hex::encode(hash_file(bytes)?.1)))
        })
        .collect()
}

pub(super) fn remove_fixture_outputs(directory: &Path, names: &[String]) -> Result<()> {
    match directory.symlink_metadata() {
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    }
    let directory = ordinary_directory(directory)?;
    for name in names {
        let relative = relative_path(name)?;
        if workspace::input_file(&directory, relative, true)?.is_some() {
            fs::remove_file(ordinary_file(&directory, relative)?)?;
        }
    }
    Ok(())
}

pub(super) fn fixture_inventory(
    directory: &Path,
    names: &[String],
    stage: Option<&Path>,
) -> Result<FixtureInventory> {
    let references: Vec<_> = names
        .iter()
        .map(|name| {
            let path = relative_path(name)?;
            if path.extension().is_none_or(|extension| extension != "exe") {
                return Err("Windows Rust fixture must be a relative .exe path".into());
            }
            Ok(path)
        })
        .collect::<Result<_>>()?;
    let parent = references
        .first()
        .and_then(|path| path.parent())
        .ok_or("Windows Rust acceptance requires fixture executables")?;
    if references
        .iter()
        .any(|path| path.parent().is_none_or(|path| !same_path(parent, path)))
    {
        return Err("Windows Rust acceptance executables must share a build directory".into());
    }

    let absolute = std::path::absolute(directory)?;
    let build = ordinary_directory(&absolute)?;
    let staging = stage
        .map(|directory| -> Result<_> {
            let directory = std::path::absolute(directory)?;
            ordinary_directory(
                directory
                    .parent()
                    .ok_or("Expected a fixture staging parent")?,
            )?;
            fs::create_dir(&directory)?;
            Ok((ordinary_directory(&directory)?, directory))
        })
        .transpose()?;
    let directory = staging
        .as_ref()
        .map_or_else(|| absolute.join(parent), |(_, directory)| directory.clone());
    let mut inventory = FixtureInventory {
        paths: Vec::with_capacity(names.len()),
        directory,
        hashes: BTreeMap::new(),
    };
    for relative in references {
        let name = relative
            .file_name()
            .ok_or("Expected a Windows Rust fixture filename")?;
        let path = inventory.directory.join(name);
        if inventory
            .paths
            .iter()
            .any(|existing| same_path(existing, &path))
        {
            return Err("Windows Rust acceptance requires distinct fixture executables".into());
        }
        let bytes = fixture_bytes(&build, relative)?;
        let digest = sha256_hex(&bytes);
        if let Some((staging, _)) = &staging {
            stage_file(staging, Path::new(name), &digest, |copy| {
                copy.write_all(&bytes)
            })?;
            if sha256_hex(&fixture_bytes(&build, relative)?) != digest {
                return Err("Native staging changed the accepted artifact bytes".into());
            }
        }
        inventory.paths.push(path);
        inventory
            .hashes
            .insert(workspace::portable(Path::new(name))?, digest);
    }
    Ok(inventory)
}

fn stage_file(
    directory: &Path,
    name: &Path,
    digest: &str,
    write: impl FnOnce(&mut File) -> io::Result<()>,
) -> Result<()> {
    let mut copy = tempfile::NamedTempFile::new_in(directory)?;
    write(copy.as_file_mut())?;
    copy.as_file_mut().rewind()?;
    if hex::encode(hash_file(copy.as_file_mut())?.1) != digest {
        return Err("Native staging changed the accepted artifact bytes".into());
    }
    copy.persist_noclobber(directory.join(name))?;
    Ok(())
}

pub(super) fn publish_receipt(output: &Path, name: &str, receipt: &Value) -> Result<()> {
    let relative = relative_path(name)?;
    if name.contains('/') {
        return Err("Expected a Windows Rust receipt file name".into());
    }
    let output = ordinary_directory(output)?;
    let mut temporary = tempfile::NamedTempFile::new_in(&output)?;
    serde_json::to_writer_pretty(temporary.as_file_mut(), receipt)?;
    temporary.as_file_mut().write_all(b"\n")?;
    temporary.persist_noclobber(output.join(relative))?;
    Ok(())
}

pub(super) fn desktop_report(evidence: &Path) -> Result<Value> {
    let evidence = ordinary_directory(evidence)?;
    let bytes = fs::read(ordinary_file(&evidence, Path::new("result.json"))?)?;
    let result: Value = serde_json::from_slice(&bytes)?;
    if result.get("status").and_then(Value::as_str) != Some("passed") {
        return Err("Owned window acceptance did not pass".into());
    }
    Ok(json!({ "sha256": sha256_hex(&bytes), "result": result }))
}

fn ordinary_directory(path: &Path) -> Result<PathBuf> {
    let absolute = std::path::absolute(path)?;
    let ancestors: Vec<_> = absolute.ancestors().collect();
    for ancestor in ancestors.into_iter().rev() {
        let metadata = ancestor.symlink_metadata()?;
        if is_link(&metadata) || !metadata.is_dir() {
            return Err(format!("Expected an ordinary directory: {}", ancestor.display()).into());
        }
    }
    Ok(absolute.canonicalize()?)
}

fn ordinary_file(root: &Path, relative: &Path) -> Result<PathBuf> {
    let error = || format!("Expected an ordinary file: {}", relative.display());
    let file = workspace::input_file(root, relative, true)
        .map_err(|_| error())?
        .ok_or_else(error)?;
    if !same_path(&file, &file.canonicalize()?) {
        return Err(error().into());
    }
    Ok(file)
}

fn same_path(left: &Path, right: &Path) -> bool {
    workspace::strip_source_root(left, right)
        .is_some_and(|relative| relative.as_os_str().is_empty())
}

fn fixture_bytes(root: &Path, relative: &Path) -> Result<Vec<u8>> {
    let file = ordinary_file(root, relative)?;
    let bytes = fs::read(&file)?;
    if !sdk_windows_pe::executable_machine(Cursor::new(&bytes))
        .is_ok_and(|machine| machine == X64_MACHINE)
    {
        return Err(format!("Expected target-native x64 PE image: {}", file.display()).into());
    }
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pe(machine: u16, body: &[u8]) -> Vec<u8> {
        let mut bytes = vec![0; 64];
        bytes[..2].copy_from_slice(b"MZ");
        bytes[60..64].copy_from_slice(&64_u32.to_le_bytes());
        bytes.extend_from_slice(b"PE\0\0");
        bytes.extend_from_slice(&machine.to_le_bytes());
        bytes.extend_from_slice(body);
        bytes
    }

    #[test]
    fn captures_nested_sources_and_data_while_excluding_cargo_outputs() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let package = root.join("crates/fixture");
        fs::create_dir_all(package.join("examples/data")).unwrap();
        fs::create_dir(package.join("target")).unwrap();
        for path in [
            "Cargo.lock",
            "Cargo.toml",
            "rust-toolchain.toml",
            "crates/fixture/examples/data/target",
            "crates/fixture/examples/data/expected.json",
            "crates/fixture/target/output",
        ] {
            fs::write(root.join(path), path).unwrap();
        }
        let packages = ["crates/fixture".into()];
        let hashes = rust_inputs(&root, &packages).unwrap();
        assert_eq!(hashes.len(), 5);
        let file = "crates/fixture/examples/data/expected.json";
        assert_eq!(hashes[file], sha256_hex(file.as_bytes()));
        fs::write(root.join(file), b"changed").unwrap();
        assert_ne!(rust_inputs(&root, &packages).unwrap(), hashes);
        assert!(rust_inputs(&root, &["crates/../crates/fixture".into()]).is_err());
    }

    #[test]
    fn removes_only_declared_fixture_executables_before_the_explicit_build() {
        let temp = tempfile::tempdir().unwrap();
        let build = temp.path().canonicalize().unwrap().join("target");
        let names = [
            "debug/examples/fixture.exe".into(),
            "debug/examples/missing.exe".into(),
        ];
        remove_fixture_outputs(&build, &names).unwrap();
        fs::create_dir_all(build.join("debug/examples")).unwrap();
        let fixture = build.join(&names[0]);
        let dependency = build.join("debug/examples/other.exe");
        fs::write(&fixture, pe(X64_MACHINE, b"checked")).unwrap();
        fs::write(&dependency, b"cached dependency").unwrap();
        remove_fixture_outputs(&build, &names).unwrap();
        assert!(!fixture.exists());
        assert_eq!(fs::read(&dependency).unwrap(), b"cached dependency");
        assert!(fixture_inventory(&build, &names[..1], None).is_err());
        fs::write(&fixture, pe(X64_MACHINE, b"built")).unwrap();
        assert!(fixture_inventory(&build, &names[..1], None).is_ok());
    }

    #[test]
    fn stages_only_selected_x64_fixtures_and_checks_the_receipt_bytes() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let build = root.join("build");
        let stage = root.join("consumer");
        fs::create_dir_all(build.join("debug/examples")).unwrap();
        let names = ["debug/examples/z.exe".into(), "debug/examples/a.exe".into()];
        let controller = pe(X64_MACHINE, b"controller");
        fs::write(build.join(&names[0]), &controller).unwrap();
        fs::write(build.join(&names[1]), pe(X64_MACHINE, b"child")).unwrap();
        fs::write(build.join("debug/examples/ignored.dll"), b"dll").unwrap();
        let inventory = fixture_inventory(&build, &names, Some(&stage)).unwrap();
        assert_eq!(inventory.directory, stage);
        assert_eq!(inventory.paths, [stage.join("z.exe"), stage.join("a.exe")]);
        assert_eq!(stage.read_dir().unwrap().count(), 2);
        assert_eq!(inventory.hashes["z.exe"], sha256_hex(&controller));
        assert_eq!(fs::read(&inventory.paths[0]).unwrap(), controller);
        inventory.verify_unchanged().unwrap();
        fs::write(stage.join("z.exe"), pe(X64_MACHINE, b"replaced")).unwrap();
        assert_eq!(
            inventory.verify_unchanged().unwrap_err().to_string(),
            FIXTURES_CHANGED
        );
        fs::write(build.join(&names[0]), pe(0xaa64, b"arm64")).unwrap();
        assert!(fixture_inventory(&build, &names, None).is_err());
        assert!(fixture_inventory(&build, &["../z.exe".into()], None).is_err());
    }

    #[test]
    fn publishes_complete_receipt_without_replacing_existing_files() {
        let temp = tempfile::tempdir().unwrap();
        let output = temp.path().canonicalize().unwrap();
        let name = "receipt.json";
        let path = output.join(name);
        let receipt = json!({"z": "passed", "a": [1]});
        let nested = output.join("nested");
        fs::create_dir(&nested).unwrap();
        assert!(publish_receipt(&output, "nested/receipt.json", &receipt).is_err());
        fs::remove_dir(nested).unwrap();

        fs::write(&path, b"existing receipt").unwrap();
        assert!(publish_receipt(&output, name, &receipt).is_err());
        assert_eq!(fs::read(&path).unwrap(), b"existing receipt");
        assert_eq!(output.read_dir().unwrap().count(), 1);

        fs::remove_file(&path).unwrap();
        publish_receipt(&output, name, &receipt).unwrap();
        assert_eq!(
            fs::read(&path).unwrap(),
            b"{\n  \"a\": [\n    1\n  ],\n  \"z\": \"passed\"\n}\n"
        );
        assert_eq!(output.read_dir().unwrap().count(), 1);
    }

    #[test]
    fn report_matches_the_parsed_bytes_and_requires_a_passed_status() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let report = root.join("result.json");
        let bytes = br#"{ "status": "passed", "steps": ["geometry", "lifecycle"] }"#;
        fs::write(&report, bytes).unwrap();
        let admitted = desktop_report(&root).unwrap();
        assert_eq!(admitted["sha256"], sha256_hex(bytes));
        assert_eq!(
            admitted["result"]["steps"],
            json!(["geometry", "lifecycle"])
        );
        for invalid in [r#"{"status":"failed"}"#, r#"["passed"]"#] {
            fs::write(&report, invalid).unwrap();
            assert!(desktop_report(&root).is_err());
        }
    }

    #[test]
    fn consumer_sidecars_keep_their_inventory_bytes_and_distinct_names() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let report = consumer_report(&root);
        let directory = report.parent().unwrap();
        let output = root.join("output");
        fs::create_dir(directory).unwrap();
        fs::create_dir(&output).unwrap();
        let files = [
            (CONSUMER_REPORT, r#"{"state":"passed"}"#),
            ("rust-consumer.Cargo.lock", "retained lock"),
            ("rust-consumer.geometry.cargo-metadata.json", "geometry"),
            ("rust-consumer.raster.cargo-metadata.json", "raster"),
        ];
        for (name, contents) in files {
            fs::write(directory.join(name), contents).unwrap();
        }
        let evidence = ConsumerEvidence::capture(&root).unwrap();
        let extra = directory.join("rust-consumer.extra.cargo-metadata.json");
        fs::write(&extra, b"extra metadata").unwrap();
        assert_eq!(
            evidence
                .stage(&output, "fixture.json")
                .unwrap_err()
                .to_string(),
            CONSUMER_CHANGED
        );
        fs::remove_file(extra).unwrap();
        assert!(evidence.stage(&output, CONSUMER_REPORT).is_err());
        assert_eq!(output.read_dir().unwrap().count(), 0);
        let saved_lock = output.join("rust-consumer.Cargo.lock");
        fs::write(&saved_lock, b"previous lock").unwrap();
        assert!(evidence.stage(&output, "fixture.json").is_err());
        assert_eq!(fs::read(&saved_lock).unwrap(), b"previous lock");
        fs::remove_file(saved_lock).unwrap();
        let hashes = evidence.stage(&output, "fixture.json").unwrap();
        assert_eq!(hashes.len(), files.len());
        for (name, contents) in files {
            assert_eq!(hashes[name], sha256_hex(contents.as_bytes()));
            assert_eq!(fs::read(output.join(name)).unwrap(), contents.as_bytes());
        }
    }

    #[cfg(unix)]
    #[test]
    fn rejects_links_in_source_trees_and_beneath_fixture_and_report_paths() {
        use std::os::unix::fs::symlink;

        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let actual = root.join("actual");
        let linked = root.join("linked");
        fs::create_dir_all(actual.join("child")).unwrap();
        fs::write(actual.join("child/fixture.exe"), pe(X64_MACHINE, b"")).unwrap();
        fs::write(actual.join("child/result.json"), br#"{"status":"passed"}"#).unwrap();
        symlink(&actual, &linked).unwrap();
        assert!(remove_fixture_outputs(&linked.join("child"), &["fixture.exe".into()]).is_err());
        assert!(remove_fixture_outputs(&root, &["linked/child/fixture.exe".into()]).is_err());
        assert!(actual.join("child/fixture.exe").exists());
        assert!(fixture_inventory(&linked.join("child"), &["fixture.exe".into()], None).is_err());
        assert!(fixture_inventory(&root, &["linked/child/fixture.exe".into()], None).is_err());
        assert!(desktop_report(&linked.join("child")).is_err());
        assert!(publish_receipt(&linked.join("child"), "receipt.json", &json!({})).is_err());
        assert!(ConsumerEvidence::capture(&linked).is_err());
        let report = consumer_report(&root);
        fs::create_dir(report.parent().unwrap()).unwrap();
        symlink(actual.join("child/result.json"), report).unwrap();
        assert!(ConsumerEvidence::capture(&root).is_err());
        symlink(&linked, actual.join("target")).unwrap();
        let error = rust_inputs(&root, &["actual".into()]).unwrap_err();
        assert_eq!(
            error.to_string(),
            "Windows Rust input tree must use ordinary paths"
        );
    }
}
