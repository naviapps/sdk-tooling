use std::{
    collections::{BTreeMap, BTreeSet},
    env,
    fs::File,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::ExitCode,
};

#[path = "../../pe_header.rs"]
mod pe_header;

const PUBLIC_REGISTRY: &str = "registry+https://github.com/rust-lang/crates.io-index";
const LOCK_AND_METADATA: &str = "Cargo.lock and metadata";
const WINDOWS_METADATA: &str = "Windows Cargo metadata";
const WINDOWS_LOCK_AND_METADATA: &str = "Windows Cargo.lock and metadata";

struct Package<'a> {
    id: &'a str,
    name: &'a str,
    source: &'a str,
    version: &'a str,
    manifest: &'a str,
}

#[derive(Debug, PartialEq)]
enum Verification {
    Identity,
    Selection(String),
    RejectedGraph(String),
}

fn verify(operation: &str, input: &str) -> Result<Verification, String> {
    // NUL framing preserves paths and Git identities containing whitespace.
    let mut fields = input.split('\0');
    let mode = operation.strip_suffix(" mode");
    let operation = mode.unwrap_or(operation);
    let select_windows_binary = matches!(operation, WINDOWS_METADATA | WINDOWS_LOCK_AND_METADATA);
    let includes_lock = matches!(operation, LOCK_AND_METADATA | WINDOWS_LOCK_AND_METADATA);
    let label = match operation {
        LOCK_AND_METADATA | WINDOWS_LOCK_AND_METADATA if mode.is_none() => "Cargo metadata",
        WINDOWS_METADATA => "Cargo metadata",
        _ => operation,
    };
    let roots = match label {
        "Cargo.lock" if mode.is_none() => None,
        "Cargo metadata" => Some([
            fields.next().unwrap_or_default(),
            fields.next().unwrap_or_default(),
        ]),
        _ => return Err("Invalid Cargo evidence label".into()),
    };
    let mut locked_packages = Vec::new();
    let mut packages = Vec::new();
    let mut git = BTreeMap::new();
    let mut registry = Vec::new();
    let mut fixture_default = None;
    let mut binaries = Vec::new();
    while let Some(record) = fields.next() {
        if mode.is_some() && record == "normal-graph" {
            break;
        }
        let [Some(first), Some(second), Some(third), Some(fourth)] =
            std::array::from_fn(|_| fields.next())
        else {
            return Err("Incomplete Cargo package evidence record".into());
        };
        match (record, first, second, third, fourth) {
            ("git", name, source, optional @ ("" | "optional"), "") => {
                git.insert(name, (source, optional == "optional"));
            }
            ("registry", name, PUBLIC_REGISTRY, version, "") => registry.push((
                name,
                exact_registry_version(version)
                    .ok_or("Invalid pinned Cargo fixture registry version")?,
            )),
            ("locked-package", name, source, version, "") if includes_lock => {
                locked_packages.push(Package {
                    id: "",
                    name,
                    source,
                    version,
                    manifest: "",
                });
            }
            ("package", name, source, version, manifest)
                if roots.is_none() == manifest.is_empty() =>
            {
                let id = match mode {
                    Some(_) => fields
                        .next()
                        .ok_or("Incomplete Cargo package evidence record")?,
                    None => "",
                };
                packages.push(Package {
                    id,
                    name,
                    source,
                    version,
                    manifest,
                });
            }
            ("fixture", default, "", "", "")
                if select_windows_binary && fixture_default.is_none() =>
            {
                fixture_default = Some(default);
            }
            ("bin", name, "", "", "") if fixture_default.is_some() => binaries.push(name),
            _ => return Err("Invalid Cargo package evidence record".into()),
        }
    }
    if includes_lock {
        verify_identities("Cargo.lock", &locked_packages, &git, &registry)?;
    }
    let roots = match roots {
        Some([client, cache]) => Some([evidence_root(client)?, evidence_root(cache)?]),
        None => None,
    };
    verify_identities(label, &packages, &git, &registry)?;
    if let Some(roots) = roots {
        for package in &packages {
            let path = evidence_path(package.manifest)?;
            if !roots.iter().any(|root| path.starts_with(root)) {
                return Err("A Rust dependency escaped the fresh client/cache tree".into());
            }
        }
    }
    let binary = fixture_default
        .and_then(|default| select_binary(default, &binaries))
        .unwrap_or_default();
    if mode.is_some() {
        return Ok(match verify_normal_graph(&packages, fields) {
            // Cargo target names can contain newlines, so the binary occupies the final field.
            Ok(names) => Verification::Selection(format!("={names}\n\n{binary}")),
            Err(message) => Verification::RejectedGraph(message),
        });
    }
    Ok(if select_windows_binary {
        Verification::Selection(format!("={binary}"))
    } else {
        Verification::Identity
    })
}

fn verify_identities(
    label: &str,
    packages: &[Package<'_>],
    git: &BTreeMap<&str, (&str, bool)>,
    registry: &[(&str, &str)],
) -> Result<(), String> {
    let invalid_git =
        || format!("The client {label} must retain the exact public SDK Git identities");
    let mut allowed = BTreeSet::new();
    let mut visited = BTreeSet::new();
    for package in packages {
        if let Some((source, _)) = git.get(package.name) {
            if *source != package.source || !visited.insert(package.name) {
                return Err(invalid_git());
            }
            allowed.insert(*source);
        }
    }
    if git
        .iter()
        .any(|(name, (_, optional))| !optional && !visited.contains(name))
        || packages
            .iter()
            .any(|package| package.source.starts_with("git+") && !allowed.contains(package.source))
    {
        return Err(invalid_git());
    }
    for &(name, version) in registry {
        let mut matching = packages.iter().filter(|package| package.name == name);
        let exact = matching
            .next()
            .is_some_and(|package| package.version == version && package.source == PUBLIC_REGISTRY);
        if !exact || matching.next().is_some() {
            return Err(format!(
                "The client {label} must retain the pinned crates.io dependency {name}"
            ));
        }
    }
    Ok(())
}

fn evidence_path(value: &str) -> Result<PathBuf, String> {
    let path = Path::new(value);
    if !path.is_absolute() {
        return Err("Cargo metadata requires absolute paths".into());
    }
    path.canonicalize()
        .map_err(|_| "Cannot resolve a path in Cargo metadata".into())
}

fn evidence_root(value: &str) -> Result<PathBuf, String> {
    let supplied = Path::new(value);
    let root = evidence_path(value)?;
    // Normalize the parent independently so a redirected client or cache
    // cannot establish a new allowed boundary, including on Windows.
    if !is_ordinary_directory(supplied, &root) {
        return Err("Cargo metadata requires ordinary client and cache roots".into());
    }
    Ok(root)
}

fn is_ordinary_directory(supplied: &Path, canonical: &Path) -> bool {
    supplied
        .parent()
        .and_then(|parent| parent.canonicalize().ok())
        .zip(supplied.file_name())
        .is_some_and(|(parent, name)| parent.join(name) == canonical && canonical.is_dir())
}

enum FixtureDependency<'a> {
    Git {
        url: &'a str,
        revision: &'a str,
        optional: bool,
    },
    Registry {
        version: &'a str,
    },
}

fn ascii_name(value: &str, punctuation: &[u8]) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || punctuation.contains(&byte))
}

fn fixture_git(source: &str) -> Option<(&str, &str)> {
    let (url, pin) = source.strip_prefix("git+")?.split_once("?rev=")?;
    let (revision, selected) = pin.split_once('#')?;
    let (authority, path) = url.strip_prefix("https://")?.split_once('/')?;
    (ascii_name(authority, b".:-")
        && ascii_name(path, b"._~-/")
        && revision == selected
        && revision.len() == 40
        && revision
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)))
    .then_some((url, revision))
}

fn exact_registry_version(pin: &str) -> Option<&str> {
    let value = pin.strip_prefix('=')?;
    let mut parts = value.split('.');
    ((0..3).all(|_| {
        parts.next().is_some_and(|component| {
            !component.is_empty() && component.bytes().all(|byte| byte.is_ascii_digit())
        })
    }) && parts.next().is_none())
    .then_some(value)
}

fn fixture_dependencies(input: &str) -> Result<String, String> {
    let fields: Vec<_> = input.split('\0').collect();
    let (records, remainder) = fields.as_chunks::<4>();
    if !remainder.is_empty() {
        return Err("Incomplete Cargo fixture dependency record".into());
    }
    let mut dependencies = BTreeMap::new();
    let mut features = BTreeMap::<&str, Vec<&str>>::new();
    let mut registry_declared = false;
    for &[kind, name, value, option] in records {
        if !ascii_name(name, b"_-") {
            return Err("Invalid Cargo fixture dependency name".into());
        }
        let dependency = match (kind, option) {
            ("git", "" | "optional") => {
                let (url, revision) =
                    fixture_git(value).ok_or("Invalid pinned Cargo fixture Git source")?;
                FixtureDependency::Git {
                    url,
                    revision,
                    optional: option == "optional",
                }
            }
            ("registry", version) if value == PUBLIC_REGISTRY => {
                if registry_declared {
                    return Err("Specify at most one pinned public registry dependency".into());
                }
                registry_declared = true;
                let version = exact_registry_version(version)
                    .ok_or("Invalid pinned Cargo fixture registry version")?;
                FixtureDependency::Registry { version }
            }
            ("registry-feature", "") if ascii_name(value, b"_+.-") => {
                let entry = features.entry(name).or_default();
                if entry.contains(&value) {
                    return Err(format!(
                        "Duplicate Cargo fixture registry feature for {name}"
                    ));
                }
                entry.push(value);
                continue;
            }
            _ => return Err("Invalid Cargo fixture dependency record".into()),
        };
        if dependencies.insert(name, dependency).is_some() {
            return Err(format!("Duplicate Cargo fixture dependency {name}"));
        }
    }
    let mut output = String::from("[dependencies]\n");
    for (name, dependency) in dependencies {
        // Git components, versions, and features are already limited to TOML-safe ASCII.
        let value = match dependency {
            FixtureDependency::Git {
                url,
                revision,
                optional,
            } => {
                let optional = if optional { ", optional = true" } else { "" };
                format!("git = \"{url}\", rev = \"{revision}\"{optional}")
            }
            FixtureDependency::Registry { version } => {
                let features = features
                    .remove(name)
                    .unwrap_or_default()
                    .iter()
                    .map(|feature| format!("\"{feature}\""))
                    .collect::<Vec<_>>()
                    .join(", ");
                format!("version = \"={version}\", features = [{features}]")
            }
        };
        output.push_str(&format!("{name} = {{ {value} }}\n"));
    }
    if let Some((name, _)) = features.first_key_value() {
        return Err(format!(
            "Cargo fixture features require a registry dependency for {name}"
        ));
    }
    Ok(output)
}

fn select_binary<'a>(default: &'a str, binaries: &[&'a str]) -> Option<&'a str> {
    if !default.is_empty() {
        return binaries.contains(&default).then_some(default);
    }
    match binaries {
        [binary] if !binary.is_empty() => Some(binary),
        _ => None,
    }
}

fn select_executable(input: &str) -> Result<&str, String> {
    let error = "Cargo must report the freshly built Windows Rust fixture executable";
    let fields: Vec<_> = input.split('\0').collect();
    let [target_directory, target, root, binary, rows @ ..] = fields.as_slice() else {
        return Err(error.into());
    };
    let (records, remainder) = rows.as_chunks::<4>();
    if !remainder.is_empty() {
        return Err("Incomplete Cargo fixture artifact record".into());
    }
    let mut matches = records.iter().filter_map(|[id, name, kind, executable]| {
        (id == root && name == binary && *kind == "bin" && !executable.is_empty())
            .then_some(*executable)
    });
    let (Some(executable), None) = (matches.next(), matches.next()) else {
        return Err(error.into());
    };
    let target_directory = Path::new(target_directory);
    let executable_path = Path::new(executable);
    let boundary_error = "The Windows Rust fixture must be inside the fresh target directory";
    let (architecture, machine) = match *target {
        "x86_64-pc-windows-msvc" => ("x64", 0x8664),
        "aarch64-pc-windows-msvc" => ("arm64", 0xaa64),
        _ => return Err(boundary_error.into()),
    };
    if !target_directory.is_absolute()
        || !executable_path.is_absolute()
        || !executable_path
            .extension()
            .is_some_and(|extension| extension.eq_ignore_ascii_case("exe"))
        || !executable_path
            .symlink_metadata()
            .is_ok_and(|metadata| metadata.file_type().is_file())
    {
        return Err(boundary_error.into());
    }
    let target_root = target_directory.join(target);
    let canonical_target_directory = target_directory
        .canonicalize()
        .map_err(|_| boundary_error)?;
    let canonical_root = target_root.canonicalize().map_err(|_| boundary_error)?;
    if !is_ordinary_directory(target_directory, &canonical_target_directory)
        || canonical_root != canonical_target_directory.join(target)
        || !executable_path
            .canonicalize()
            .is_ok_and(|canonical| canonical.starts_with(&canonical_root))
    {
        return Err(boundary_error.into());
    }
    verify_executable_machine(executable_path, architecture, machine)?;
    Ok(executable)
}

fn verify_executable_machine(path: &Path, architecture: &str, machine: u16) -> Result<(), String> {
    let path_display = path.display();
    let read_error = |error| format!("Cannot read Windows PE image {path_display}: {error}");
    let file = File::open(path).map_err(read_error)?;
    let (_, actual_machine) = pe_header::read_executable_header(file).map_err(read_error)?;
    if actual_machine != machine {
        return Err(format!(
            "Expected target-native {architecture} PE image: {path_display}"
        ));
    }
    Ok(())
}

fn verify_normal_graph<'a>(
    packages: &[Package<'a>],
    mut fields: impl Iterator<Item = &'a str>,
) -> Result<String, String> {
    let root = fields.next().unwrap_or_default();
    let fields: Vec<_> = fields.collect();
    let (records, remainder) = fields.as_chunks::<4>();
    if !remainder.is_empty() {
        return Err("Incomplete Cargo normal graph record".into());
    }

    let mut package_names = BTreeMap::new();
    for &Package { id, name, .. } in packages {
        if id.is_empty()
            || name.is_empty()
            || name
                .chars()
                .any(|character| character.is_whitespace() || character.is_control())
        {
            return Err("Invalid Cargo normal graph record".into());
        }
        if package_names.insert(id, name).is_some() {
            return Err("Duplicate package ID in the Cargo normal graph".into());
        }
    }
    let mut nodes = BTreeMap::<_, Vec<_>>::new();
    let mut features = Vec::new();
    let mut edges = Vec::new();
    let mut public_packages = BTreeSet::new();
    let mut required_packages = BTreeSet::new();
    let mut excluded_packages = BTreeSet::new();
    let mut excluded_affixes = BTreeSet::new();
    let mut required_features = BTreeSet::new();
    let mut excluded_features = BTreeSet::new();
    for &[record, first, second, third] in records {
        if first.is_empty() {
            return Err("Invalid Cargo normal graph record".into());
        }
        match (record, second, third) {
            ("node", "", "") => {
                if nodes.insert(first, Vec::new()).is_some() {
                    return Err("Duplicate resolve node in the Cargo normal graph".into());
                }
            }
            ("feature", feature, "") if !feature.is_empty() => features.push((first, feature)),
            ("edge", target, kind @ ("" | "dev" | "build")) if !target.is_empty() => {
                edges.push((first, target, kind));
            }
            ("public-package", "", "") => {
                public_packages.insert(first);
            }
            ("require-package", "", "") => {
                required_packages.insert(first);
            }
            ("exclude-package", "", "") => {
                excluded_packages.insert(first);
            }
            ("exclude-package-affixes", suffix, "") if !suffix.is_empty() => {
                excluded_affixes.insert((first, suffix));
            }
            ("require-feature", feature, "") if !feature.is_empty() => {
                required_features.insert((first, feature));
            }
            ("exclude-feature", feature, "") if !feature.is_empty() => {
                excluded_features.insert((first, feature));
            }
            _ => return Err("Invalid Cargo normal graph record".into()),
        }
    }

    if !nodes.contains_key(root) || !nodes.keys().all(|id| package_names.contains_key(id)) {
        return Err(
            "The Cargo normal graph must identify the client and every resolved package".into(),
        );
    }
    let unknown_edge = "A Cargo dependency edge refers to an unknown resolve node";
    for (source, target, kind) in edges {
        if !nodes.contains_key(target) {
            return Err(unknown_edge.into());
        }
        let targets = nodes.get_mut(source).ok_or(unknown_edge)?;
        if kind.is_empty() {
            targets.push(target);
        }
    }

    let mut selected = BTreeSet::new();
    let mut pending = vec![root];
    while let Some(id) = pending.pop() {
        if selected.insert(id) {
            pending.extend(&nodes[id]);
        }
    }
    selected.remove(root);
    let mut names: Vec<_> = selected.iter().map(|id| package_names[id]).collect();
    names.sort_unstable();
    let mut enabled = BTreeSet::new();
    for (id, feature) in features {
        if !nodes.contains_key(id) {
            return Err("An enabled Cargo feature refers to an unknown resolve node".into());
        }
        if selected.contains(id) {
            enabled.insert((package_names[id], feature));
        }
    }

    let public_selected = names.iter().filter(|name| public_packages.contains(*name));
    if !public_selected.eq(public_packages.intersection(&required_packages)) {
        return Err(
            "The selected normal graph differs from the declared public SDK packages".into(),
        );
    }
    for name in required_packages {
        if names.binary_search(&name).is_err() {
            return Err(format!(
                "The selected normal graph is missing required Cargo package {name:?}"
            ));
        }
    }
    for name in &names {
        if excluded_packages.contains(name)
            || excluded_affixes
                .iter()
                .any(|(prefix, suffix)| name.starts_with(prefix) && name.ends_with(suffix))
        {
            return Err(format!(
                "The selected normal graph contains excluded Cargo package {name:?}"
            ));
        }
    }
    if let Some((name, feature)) = required_features.difference(&enabled).next() {
        return Err(format!(
            "The selected normal graph is missing required Cargo feature {name:?}/{feature:?}"
        ));
    }
    if let Some((name, feature)) = excluded_features.intersection(&enabled).next() {
        return Err(format!(
            "The selected normal graph contains excluded Cargo feature {name:?}/{feature:?}"
        ));
    }
    Ok(names.join("\n"))
}

fn run() -> Result<ExitCode, String> {
    let operation = env::args().nth(1).ok_or("Missing Cargo evidence label")?;
    let mut input = String::new();
    io::stdin()
        .read_to_string(&mut input)
        .map_err(|_| "Cannot read Cargo package evidence")?;
    let rendered;
    let selected = match operation.as_str() {
        "select-executable" => select_executable(&input)?,
        "fixture-dependencies" => {
            rendered = fixture_dependencies(&input)?;
            &rendered
        }
        _ => match verify(&operation, &input)? {
            Verification::Identity => return Ok(ExitCode::SUCCESS),
            Verification::Selection(selection) => {
                rendered = selection;
                &rendered
            }
            Verification::RejectedGraph(message) => {
                eprintln!("{message}");
                // Package identity and manifest paths were already verified.
                return Ok(ExitCode::from(3));
            }
        },
    };
    io::stdout()
        .lock()
        .write_all(selected.as_bytes())
        .map_err(|_| "Cannot write Cargo verifier result")?;
    Ok(ExitCode::SUCCESS)
}

fn main() -> ExitCode {
    match run() {
        Ok(status) => status,
        Err(message) => {
            eprintln!("{message}");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{LOCK_AND_METADATA, PUBLIC_REGISTRY as PUBLIC, fixture_dependencies, verify};

    const PRIMARY: &str = "git+https://github.com/naviapps/sdk.git?rev=aaa#aaa";
    const EXTRA: &str = "git+https://github.com/naviapps/extra.git?rev=bbb#bbb";

    fn evidence(records: &[[&str; 4]]) -> String {
        records
            .iter()
            .flatten()
            .copied()
            .collect::<Vec<_>>()
            .join("\0")
    }

    fn verify_evidence(label: &str, records: &[[&str; 4]]) -> Result<(), String> {
        let root = env!("CARGO_MANIFEST_DIR");
        let manifest = std::path::Path::new(root).join("Cargo.toml");
        let mut fields = Vec::new();
        let metadata = matches!(label, "Cargo metadata" | LOCK_AND_METADATA);
        if metadata {
            fields.extend([root, root]);
        }
        for record in records {
            fields.extend(record);
            fields.push(if metadata && record[0] == "package" {
                manifest.to_str().unwrap()
            } else {
                ""
            });
        }
        verify(label, &fields.join("\0")).map(|_| ())
    }

    #[test]
    fn checks_lock_and_metadata_independently_against_the_same_pins() {
        let records = [
            ["git", "producer", PRIMARY, ""],
            ["registry", "library", PUBLIC, "=1.0.0"],
            ["locked-package", "producer", PRIMARY, "0.1.0"],
            ["locked-package", "library", PUBLIC, "1.0.0"],
            ["package", "producer", PRIMARY, "0.1.0"],
            ["package", "library", PUBLIC, "1.0.0"],
        ];
        assert_eq!(verify_evidence(LOCK_AND_METADATA, &records), Ok(()));
        for (label, producer, library) in [("Cargo.lock", 2, 3), ("Cargo metadata", 4, 5)] {
            let mut wrong_git = records;
            wrong_git[producer][2] = EXTRA;
            assert_eq!(
                verify_evidence(LOCK_AND_METADATA, &wrong_git),
                Err(format!(
                    "The client {label} must retain the exact public SDK Git identities"
                ))
            );
            let mut wrong_registry = records;
            wrong_registry[library][3] = "2.0.0";
            assert_eq!(
                verify_evidence(LOCK_AND_METADATA, &wrong_registry),
                Err(format!(
                    "The client {label} must retain the pinned crates.io dependency library"
                ))
            );
        }
    }

    #[test]
    fn renders_ordered_fixture_dependencies_from_exact_git_and_registry_claims() {
        let revision = "a".repeat(40);
        let url = "https://git.example.org:8443/group/sub-group/library.git";
        let git = format!("git+{url}?rev={revision}#{revision}");
        let proof = evidence(&[
            ["registry-feature", "tokio", "rt", ""],
            ["git", "sdk-render", &git, "optional"],
            ["registry", "tokio", PUBLIC, "=1.54.1"],
            ["registry-feature", "tokio", "macros", ""],
            ["git", "sdk", &git, ""],
        ]);
        assert_eq!(
            fixture_dependencies(&proof),
            Ok(format!(
                concat!(
                    "[dependencies]\n",
                    "sdk = {{ git = \"{url}\", rev = \"{revision}\" }}\n",
                    "sdk-render = {{ git = \"{url}\", rev = \"{revision}\", optional = true }}\n",
                    "tokio = {{ version = \"=1.54.1\", features = [\"rt\", \"macros\"] }}\n",
                ),
                url = url,
                revision = revision,
            ))
        );
    }

    #[test]
    fn rejects_untrusted_or_ambiguous_fixture_dependencies() {
        let revision = "a".repeat(40);
        let valid = format!("git+https://example.org/sdk?rev={revision}#{revision}");
        let cases = [
            vec![["git", "sdk", PRIMARY, ""]],
            vec![["git", "sdk", &valid, "wrong"]],
            vec![["git", "sdk\nother", &valid, ""]],
            vec![
                ["git", "sdk", &valid, ""],
                ["registry", "sdk", PUBLIC, "=1.0.0"],
            ],
            vec![["registry", "sdk", "registry+https://example.org", "1.0.0"]],
            vec![["registry", "sdk", PUBLIC, "=1.0"]],
            vec![["registry", "sdk", PUBLIC, "1.0.0"]],
            vec![
                ["registry", "sdk", PUBLIC, "=1.0.0"],
                ["registry", "second", PUBLIC, "=2.0.0"],
            ],
            vec![["registry", "sdk", PUBLIC, "=1.0.0-alpha"]],
            vec![["registry-feature", "sdk", "rt", ""]],
            vec![
                ["git", "sdk", &valid, ""],
                ["registry-feature", "sdk", "rt", ""],
            ],
            vec![
                ["registry", "sdk", PUBLIC, "=1.0.0"],
                ["registry-feature", "sdk", "rt", ""],
                ["registry-feature", "sdk", "rt", ""],
            ],
            vec![["registry-feature", "sdk", "\"\n", ""]],
            vec![["package", "sdk", &valid, "1.0.0"]],
        ];
        for records in cases {
            assert!(
                fixture_dependencies(&evidence(&records)).is_err(),
                "{records:?}"
            );
        }
        assert!(fixture_dependencies("git\0sdk").is_err());
        for unsafe_url in [
            "https://example.org/sdk\"",
            "https://user@example.org/sdk",
            "https:///sdk",
            "https://example.org/",
            "https://example.org/sdk\\other",
            "https://example.org/sdk\n",
            "https://example.org/sdk%23other",
            "https://example.org/sdk?branch=main",
            "https://example.org/sdk#tag",
        ] {
            let source = format!("git+{unsafe_url}?rev={revision}#{revision}");
            assert!(fixture_dependencies(&evidence(&[["git", "sdk", &source, ""]])).is_err());
        }
        let other = "b".repeat(40);
        let mismatched = format!("git+https://example.org/sdk?rev={revision}#{other}");
        assert!(fixture_dependencies(&evidence(&[["git", "sdk", &mismatched, ""]])).is_err());
    }

    #[test]
    fn accepts_exact_gits_and_other_packages_with_the_same_pinned_workspace_identity() {
        let records = [
            ["git", "producer", PRIMARY, ""],
            ["git", "dependency", EXTRA, ""],
            ["package", "producer", PRIMARY, "1.0.0"],
            ["package", "dependency", EXTRA, "1.0.0"],
            ["package", "workspace-companion", EXTRA, "1.0.0"],
            ["package", "public-crate", PUBLIC, "1.0.0"],
        ];
        for label in ["Cargo.lock", "Cargo metadata"] {
            assert_eq!(verify_evidence(label, &records), Ok(()));
        }
    }

    #[test]
    fn rejects_missing_duplicate_wrong_source_and_undeclared_git_dependencies() {
        for rows in [
            vec![],
            vec![["package", "producer", EXTRA, "1.0.0"]],
            vec![
                ["package", "producer", PRIMARY, "1.0.0"],
                ["package", "dependency", EXTRA, "1.0.0"],
                ["package", "dependency", EXTRA, "2.0.0"],
            ],
            vec![
                ["package", "producer", PRIMARY, "1.0.0"],
                ["package", "dependency", EXTRA, "1.0.0"],
                ["package", "unexpected", "git+file:///local", "1.0.0"],
            ],
        ] {
            let mut records = vec![
                ["git", "producer", PRIMARY, ""],
                ["git", "dependency", EXTRA, ""],
            ];
            records.extend(rows);
            for label in ["Cargo.lock", "Cargo metadata"] {
                assert_eq!(
                    verify_evidence(label, &records),
                    Err(format!(
                        "The client {label} must retain the exact public SDK Git identities"
                    ))
                );
            }
        }
    }

    #[test]
    fn an_optional_package_may_be_absent_but_its_observed_identity_is_checked() {
        let mut records = vec![
            ["git", "producer", PRIMARY, ""],
            ["git", "optional", PRIMARY, "optional"],
            ["package", "producer", PRIMARY, "1.0.0"],
        ];
        assert_eq!(verify_evidence("Cargo metadata", &records), Ok(()));
        records.push(["package", "optional", PRIMARY, "1.0.0"]);
        assert_eq!(verify_evidence("Cargo metadata", &records), Ok(()));
        records.last_mut().unwrap()[2] = EXTRA;
        assert!(verify_evidence("Cargo metadata", &records).is_err());
    }

    #[test]
    fn registry_identity_requires_exact_source_and_version_and_a_single_match() {
        let base = [
            ["git", "producer", PRIMARY, ""],
            ["package", "producer", PRIMARY, "1.0.0"],
            ["registry", "tokio", PUBLIC, "=1.54.1"],
        ];
        let accepted = ["package", "tokio", PUBLIC, "1.54.1"];
        assert_eq!(
            verify_evidence("Cargo.lock", &[&base[..], &[accepted]].concat()),
            Ok(())
        );
        for rows in [
            vec![],
            vec![["package", "tokio", PUBLIC, "1.54.2"]],
            vec![[
                "package",
                "tokio",
                "registry+https://example.invalid",
                "1.54.1",
            ]],
            vec![accepted, accepted],
        ] {
            let records = [&base[..], &rows].concat();
            for label in ["Cargo.lock", "Cargo metadata"] {
                assert_eq!(
                    verify_evidence(label, &records),
                    Err(format!(
                        "The client {label} must retain the pinned crates.io dependency tokio"
                    ))
                );
            }
        }
    }

    #[test]
    fn git_failure_precedes_a_registry_failure() {
        let records = [
            ["git", "producer", PRIMARY, ""],
            ["registry", "tokio", PUBLIC, "=1.54.1"],
        ];
        assert_eq!(
            verify_evidence("Cargo.lock", &records),
            Err("The client Cargo.lock must retain the exact public SDK Git identities".into())
        );
    }

    #[test]
    fn rejects_incomplete_evidence_before_checking_claims() {
        assert_eq!(
            verify("Cargo.lock", "package\0producer\0some-source"),
            Err("Incomplete Cargo package evidence record".into())
        );
    }
}
