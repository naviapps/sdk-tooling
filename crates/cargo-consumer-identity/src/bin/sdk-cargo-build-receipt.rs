//! Admit native Cargo outputs and verify their portable receipt records.

use std::{
    collections::{BTreeMap, BTreeSet},
    env,
    fmt::Write as _,
    fs,
    io::{self, Read, Write},
    path::Path,
    process::ExitCode,
    str::Split,
};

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

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
struct Package<'a> {
    name: &'a str,
    version: &'a str,
    source: &'a str,
}

impl<'a> Package<'a> {
    fn read(fields: &mut Fields<'a>) -> Check<Self> {
        Ok(Self {
            name: fields.next()?,
            version: fields.next()?,
            source: fields.next()?,
        })
    }
}

#[derive(PartialEq, Eq, PartialOrd, Ord)]
struct Unit<'a> {
    package: Package<'a>,
    target_name: &'a str,
    kind: Vec<&'a str>,
    compilation: &'a str,
    features: Vec<&'a str>,
}

impl<'a> Unit<'a> {
    fn read(fields: &mut Fields<'a>) -> Check<Self> {
        let package = Package::read(fields)?;
        let target_name = fields.next()?;
        let compilation = fields.next()?;
        Ok(Self {
            package,
            target_name,
            compilation,
            kind: fields.list()?,
            features: fields.list()?,
        })
    }

    fn write_json(&self, output: &mut String) {
        output.push('{');
        for (name, field) in [
            ("name", self.package.name),
            ("version", self.package.version),
            ("source", self.package.source),
            ("targetName", self.target_name),
            ("compilation", self.compilation),
        ] {
            write!(output, "\"{name}\":").expect("writing to String");
            json_string(output, field);
            output.push(',');
        }
        output.push_str("\"kind\":");
        json_array(output, &self.kind);
        output.push_str(",\"features\":");
        json_array(output, &self.features);
        output.push('}');
    }

    fn is_library(&self, package: &str, library: &str) -> bool {
        self.package.name == package
            && self.package.source == "workspace"
            && self.target_name == library
            && self.compilation == "target"
            && self.kind.contains(&"cdylib")
    }

    fn well_formed(&self) -> bool {
        [self.package.name, self.package.version, self.target_name]
            .into_iter()
            .all(word)
            && matches!(self.compilation, "host" | "target")
            && !self.kind.is_empty()
            && words(&self.kind)
            && words(&self.features)
    }
}

fn json_string(output: &mut String, value: &str) {
    output.push('"');
    for character in value.chars() {
        match character {
            '"' => output.push_str("\\\""),
            '\\' => output.push_str("\\\\"),
            '\0'..='\u{1f}' => {
                write!(output, "\\u{:04x}", u32::from(character)).expect("writing to String")
            }
            _ => output.push(character),
        }
    }
    output.push('"');
}

fn json_array(output: &mut String, values: &[&str]) {
    output.push('[');
    for (index, value) in values.iter().enumerate() {
        if index != 0 {
            output.push(',');
        }
        json_string(output, value);
    }
    output.push(']');
}

fn word(value: &str) -> bool {
    !value.is_empty()
        && !value.contains(['/', '\\'])
        && value.chars().all(|character| {
            character == ' ' || (!character.is_control() && !character.is_whitespace())
        })
}

fn words(values: &[&str]) -> bool {
    values.iter().copied().all(word) && values.windows(2).all(|pair| pair[0] < pair[1])
}

fn record(fields: &mut Fields<'_>) -> Check<String> {
    let selected = fields.next()?;
    let target = fields.next()?;
    let output = fs::canonicalize(fields.next()?).map_err(|_| INVALID_PATH)?;
    let target_output = output.join(target);
    let expected = fs::canonicalize(fields.next()?).map_err(|_| MISSING_LIBRARY)?;
    let packages: BTreeMap<_, _> = fields
        .rows(|fields| Ok((fields.next()?, (fields.next()?, Package::read(fields)?))))?
        .into_iter()
        .collect();

    let mut units = BTreeSet::new();
    let mut linked = false;
    while let Some(id) = fields.0.next() {
        let manifest = fields.next()?;
        let &(expected_manifest, package) = packages.get(id).ok_or(INVALID_GRAPH)?;
        if manifest != expected_manifest {
            return Err(INVALID_GRAPH);
        }
        let target_name = fields.next()?;
        let mut kind = fields.list()?;
        let crate_types = fields.list()?;
        let paths = fields.list()?;
        let mut features = fields.list()?;
        if paths.is_empty() || !paths.iter().all(|value| Path::new(value).is_absolute()) {
            return Err("Cargo artifact requires absolute paths to its outputs");
        }
        let mut paths = paths
            .into_iter()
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
            if !crate_types.contains(&"cdylib") {
                return Err("Cargo native library isn't a cdylib");
            }
            linked = true;
        }
        kind.sort_unstable();
        features.sort_unstable();
        units.insert(Unit {
            package,
            target_name,
            kind,
            compilation: if target_build { "target" } else { "host" },
            features,
        });
    }
    if !linked {
        return Err(MISSING_LIBRARY);
    }
    let mut output = String::from("[");
    for (index, unit) in units.into_iter().enumerate() {
        if index != 0 {
            output.push(',');
        }
        unit.write_json(&mut output);
    }
    output.push(']');
    Ok(output)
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
                    .any(|feature| !features.contains(feature))
            }) {
                return Err(
                    "Cargo build receipt contains a package or feature outside its dependency graph",
                );
            }
            linked += usize::from(unit.is_library(selected, library));
        }
        if linked != 1 || units.windows(2).any(|pair| pair[0] >= pair[1]) {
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
    let output = record(&mut fields)?;
    fields.finish()?;
    Ok(output)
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
