//! Admit native Cargo outputs and verify their portable receipt records.

use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::ExitCode,
    str::Split,
};

use serde::{Deserialize, Serialize};
use serde_json::Value;

type Check<T> = Result<T, &'static str>;

const INVALID_WIRE: &str = "Invalid Cargo build evidence record";
const INVALID_GRAPH: &str = "Cargo built a package outside the verified dependency graph";
const INVALID_PATH: &str = "Cargo artifact has an unexpected compilation directory";
const MISSING_LIBRARY: &str = "Cargo didn't report the selected native library";
const INVALID_UNIT: &str = "Cargo build receipt has an invalid compiler artifact";
const ORDERED_BUILD: &str = "Cargo build receipt doesn't identify one ordered native build";

struct Fields<'a>(Split<'a, char>);

impl<'a> Fields<'a> {
    fn next(&mut self) -> Check<&'a str> {
        self.0.next().ok_or(INVALID_WIRE)
    }

    fn count(&mut self) -> Check<usize> {
        let field = self.next()?;
        if !field.bytes().all(|byte| byte.is_ascii_digit()) {
            return Err(INVALID_WIRE);
        }
        field.parse().map_err(|_| INVALID_WIRE)
    }

    fn rows<T>(&mut self, mut read: impl FnMut(&mut Self) -> Check<T>) -> Check<Vec<T>> {
        (0..self.count()?).map(|_| read(self)).collect()
    }

    fn list(&mut self) -> Check<Vec<&'a str>> {
        self.rows(Self::next)
    }

    fn finish(&mut self) -> Check<()> {
        self.0.next().is_none().then_some(()).ok_or(INVALID_WIRE)
    }
}

/// The selected dependency information for a Cargo package ID.
#[derive(Debug, Clone, Copy)]
pub struct BuildPackage<'a> {
    pub id: &'a str,
    pub manifest_path: &'a Path,
    pub name: &'a str,
    pub version: &'a str,
    pub source: Option<&'a str>,
}

impl BuildPackage<'_> {
    fn identity(&self) -> Package {
        Package {
            name: self.name.into(),
            version: self.version.into(),
            source: self
                .source
                .filter(|source| !source.is_empty())
                .unwrap_or("workspace")
                .into(),
        }
    }
}

/// A Cargo compiler-artifact message.
#[derive(Debug, Deserialize)]
pub struct Artifact {
    pub package_id: String,
    pub manifest_path: PathBuf,
    pub target: ArtifactTarget,
    pub filenames: Vec<PathBuf>,
    pub features: Vec<String>,
}

#[derive(Debug, Deserialize)]
pub struct ArtifactTarget {
    pub name: String,
    pub kind: Vec<String>,
    pub crate_types: Vec<String>,
}

impl Artifact {
    fn read(id: &str, fields: &mut Fields<'_>) -> Check<Self> {
        Ok(Self {
            package_id: id.into(),
            manifest_path: fields.next()?.into(),
            target: ArtifactTarget {
                name: fields.next()?.into(),
                kind: fields.list()?.into_iter().map(String::from).collect(),
                crate_types: fields.list()?.into_iter().map(String::from).collect(),
            },
            filenames: fields.list()?.into_iter().map(PathBuf::from).collect(),
            features: fields.list()?.into_iter().map(String::from).collect(),
        })
    }
}

/// Collect compiler artifacts only from one successful Cargo build.
pub fn completed_artifacts(output: &[u8]) -> Check<Vec<Artifact>> {
    let mut artifacts = Vec::new();
    for line in output.split(|&byte| byte == b'\n') {
        if !line.starts_with(b"{") {
            continue;
        }
        let message: Value = serde_json::from_slice(line).map_err(|_| INVALID_UNIT)?;
        match message.get("reason").and_then(Value::as_str) {
            Some("compiler-artifact") => {
                artifacts.push(serde_json::from_value(message).map_err(|_| INVALID_UNIT)?)
            }
            Some("build-finished") if message["success"] == true => return Ok(artifacts),
            Some("build-finished") => break,
            _ => (),
        }
    }
    Err("Cargo didn't report a successful native build")
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct Package {
    pub name: String,
    pub version: String,
    pub source: String,
}

impl Package {
    fn read(fields: &mut Fields<'_>) -> Check<Self> {
        Ok(Self {
            name: fields.next()?.into(),
            version: fields.next()?.into(),
            source: fields.next()?.into(),
        })
    }
}

/// One portable compiled Cargo unit, independent of the producer's filesystem.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Unit {
    #[serde(flatten)]
    pub package: Package,
    pub target_name: String,
    pub compilation: String,
    pub kind: Vec<String>,
    pub features: Vec<String>,
}

impl Unit {
    fn read(fields: &mut Fields<'_>) -> Check<Self> {
        let package = Package::read(fields)?;
        let target_name = fields.next()?.into();
        let compilation = fields.next()?.into();
        Ok(Self {
            package,
            target_name,
            compilation,
            kind: fields.list()?.into_iter().map(String::from).collect(),
            features: fields.list()?.into_iter().map(String::from).collect(),
        })
    }

    fn is_library(&self, package: &str, library: &str) -> bool {
        self.package.name == package
            && self.package.source == "workspace"
            && self.target_name == library
            && self.compilation == "target"
            && self.kind.iter().any(|kind| kind == "cdylib")
    }

    fn well_formed(&self) -> bool {
        [&self.package.name, &self.package.version, &self.target_name]
            .into_iter()
            .all(|value| word(value))
            && matches!(self.compilation.as_str(), "host" | "target")
            && !self.kind.is_empty()
            && words(&self.kind)
            && words(&self.features)
    }

    fn order_key(&self) -> (&Package, &str, &[String], &str, &[String]) {
        (
            &self.package,
            &self.target_name,
            &self.kind,
            &self.compilation,
            &self.features,
        )
    }
}

fn word(value: &str) -> bool {
    !value.is_empty()
        && !value.contains(['/', '\\'])
        && value.chars().all(|character| {
            character == ' ' || (!character.is_control() && !character.is_whitespace())
        })
}

fn words(values: &[String]) -> bool {
    values.iter().all(|value| word(value)) && values.windows(2).all(|pair| pair[0] < pair[1])
}

/// Admit Cargo outputs against the selected dependency graph and return ordered receipt units.
pub fn record(
    selected: &str,
    target: &str,
    output: &Path,
    library: &Path,
    packages: &[BuildPackage<'_>],
    artifacts: &[Artifact],
) -> Check<Vec<Unit>> {
    let output = fs::canonicalize(output).map_err(|_| INVALID_PATH)?;
    let target_output = output.join(target);
    let expected = fs::canonicalize(library).map_err(|_| MISSING_LIBRARY)?;
    let packages: BTreeMap<_, _> = packages
        .iter()
        .map(|package| (package.id, package))
        .collect();

    let mut units = Vec::new();
    let mut linked = false;
    for artifact in artifacts {
        let package = packages
            .get(artifact.package_id.as_str())
            .ok_or(INVALID_GRAPH)?;
        if artifact.manifest_path.as_os_str() != package.manifest_path.as_os_str() {
            return Err(INVALID_GRAPH);
        }
        if artifact.filenames.is_empty()
            || !artifact.filenames.iter().all(|path| path.is_absolute())
        {
            return Err("Cargo artifact requires absolute paths to its outputs");
        }
        let mut paths = artifact
            .filenames
            .iter()
            .map(|path| fs::canonicalize(path).map_err(|_| INVALID_PATH))
            .collect::<Check<Vec<_>>>()?;
        let first = paths.pop().ok_or(INVALID_PATH)?;
        let target_build = first.starts_with(&target_output);
        if !first.starts_with(&output)
            || paths.iter().any(|path| {
                !path.starts_with(&output) || path.starts_with(&target_output) != target_build
            })
        {
            return Err(INVALID_PATH);
        }
        if first == expected || paths.contains(&expected) {
            if linked || package.name != selected || !target_build {
                return Err("Cargo reported an ambiguous native library");
            }
            if !artifact
                .target
                .crate_types
                .iter()
                .any(|kind| kind == "cdylib")
            {
                return Err("Cargo native library isn't a cdylib");
            }
            linked = true;
        }
        let mut kind = artifact.target.kind.clone();
        let mut features = artifact.features.clone();
        kind.sort_unstable();
        features.sort_unstable();
        units.push(Unit {
            package: package.identity(),
            target_name: artifact.target.name.clone(),
            kind,
            compilation: if target_build { "target" } else { "host" }.into(),
            features,
        });
    }
    if !linked {
        return Err(MISSING_LIBRARY);
    }
    units.sort_unstable_by(|left, right| left.order_key().cmp(&right.order_key()));
    units.dedup();
    Ok(units)
}

fn verify(fields: &mut Fields<'_>) -> Check<()> {
    let selected = fields.next()?;
    let library = fields.next()?;
    let mut expected = fields.list()?;
    let targets = fields.list()?;
    if targets.iter().collect::<BTreeSet<_>>() != expected.iter().collect() {
        return Err("Cargo build receipt differs from the selected targets");
    }
    expected.sort_unstable();
    if fields.list()? != [selected] || fields.list()? != expected {
        return Err("Cargo build receipt requires verified dependency information");
    }
    let packages: BTreeMap<_, BTreeMap<_, _>> = fields
        .rows(|fields| {
            let package = Package::read(fields)?;
            let features = fields.rows(|fields| Ok((fields.next()?, fields.list()?)))?;
            Ok((package, features.into_iter().collect()))
        })?
        .into_iter()
        .collect();
    for target in targets {
        let units = fields.rows(Unit::read)?;
        if units.is_empty() {
            return Err("Cargo build receipt has no compiled units");
        }
        let mut linked = 0;
        for unit in &units {
            if !unit.well_formed() {
                return Err(INVALID_UNIT);
            }
            let resolved = packages
                .get(&unit.package)
                .and_then(|features_by_target| features_by_target.get(target));
            if resolved.is_none_or(|features| {
                unit.features
                    .iter()
                    .any(|feature| !features.contains(&feature.as_str()))
            }) {
                return Err(
                    "Cargo build receipt contains a package or feature outside its dependency graph",
                );
            }
            linked += usize::from(unit.is_library(selected, library));
        }
        if linked != 1
            || units
                .windows(2)
                .any(|pair| pair[0].order_key() >= pair[1].order_key())
        {
            return Err(ORDERED_BUILD);
        }
    }
    Ok(())
}

fn request_fields(request: &[u8]) -> Check<Fields<'_>> {
    let input = std::str::from_utf8(request).map_err(|_| INVALID_WIRE)?;
    Ok(Fields(input.split('\0')))
}

/// Check the native Cargo artifact records and return ordered JSON receipt units.
pub fn record_request(request: &[u8]) -> Check<String> {
    let mut fields = request_fields(request)?;
    let selected = fields.next()?;
    let target = fields.next()?;
    let output = Path::new(fields.next()?);
    let library = Path::new(fields.next()?);
    let packages = fields.rows(|fields| {
        Ok(BuildPackage {
            id: fields.next()?,
            manifest_path: Path::new(fields.next()?),
            name: fields.next()?,
            version: fields.next()?,
            source: Some(fields.next()?),
        })
    })?;
    let mut artifacts = Vec::new();
    while let Some(id) = fields.0.next() {
        artifacts.push(Artifact::read(id, &mut fields)?);
    }
    fields.finish()?;
    let units = record(selected, target, output, library, &packages, &artifacts)?;
    serde_json::to_string(&units).map_err(|_| INVALID_UNIT)
}

/// Verify the portable receipt units against the selected dependency graph.
pub fn verify_request(request: &[u8]) -> Check<()> {
    let mut fields = request_fields(request)?;
    verify(&mut fields)?;
    fields.finish()
}

fn run() -> Check<()> {
    let mut input = Vec::new();
    io::stdin()
        .read_to_end(&mut input)
        .map_err(|_| INVALID_WIRE)?;
    let output = match env::args().nth(1).as_deref() {
        Some("record") => record_request(&input),
        Some("verify") => return verify_request(&input),
        _ => Err("Invalid Cargo build evidence operation"),
    }?;
    io::stdout()
        .lock()
        .write_all(output.as_bytes())
        .map_err(|_| "Cannot write Cargo build receipt")
}

/// Run the standalone verifier from stdin, keeping its exit status and diagnostics.
pub fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::from(2)
        }
    }
}
