use super::{Mode, PUBLIC_REGISTRY, Pins, RegistryPin, ascii_name, run::Selection};
use crate::{
    Lock, Result,
    git_consumer::{Pin, git_pins},
    remote::require_canonical_git_url,
    workspace,
};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Declaration {
    git_url: String,
    rust_packages: Vec<String>,
    #[serde(default)]
    rust_git_dependencies: Vec<String>,
    #[serde(default)]
    rust_registry_dependencies: BTreeMap<String, Vec<String>>,
    rust_inherited_notice: Option<InheritedNotice>,
    rust_modes: Option<toml::Table>,
    #[serde(default)]
    rust_excluded_package_affixes: Vec<Affix>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct InheritedNotice {
    package: String,
    directory: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Affix {
    prefix: String,
    suffix: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ModeDeclaration {
    packages: Vec<String>,
    #[serde(default)]
    features: Vec<String>,
    #[serde(default)]
    required_packages: Vec<String>,
    #[serde(default)]
    excluded_packages: Vec<String>,
    #[serde(default)]
    required_features: BTreeMap<String, Vec<String>>,
    #[serde(default)]
    excluded_features: BTreeMap<String, Vec<String>>,
}

pub(super) struct DeclaredPlan {
    pub(super) url: String,
    pub(super) dependencies: BTreeMap<String, Pin>,
    pub(super) inherited_notice: Option<(String, String)>,
    pub(super) modes: Vec<Selection>,
    pub(super) pins: Pins,
    pub(super) optional: BTreeSet<String>,
}

pub(super) fn read_plan(root: &Path, revision: &str) -> Result<DeclaredPlan> {
    let input = workspace::read_input(root, Path::new("sdk-tooling.toml"))?
        .ok_or("Expected an ordinary sdk-tooling.toml")?;
    let document: toml::Table = toml::from_slice(&input.bytes)?;
    if document.keys().any(|name| {
        !matches!(
            name.as_str(),
            "tooling" | "native" | "checks" | "distribution"
        )
    }) {
        return Err("Unknown sdk-tooling.toml section".into());
    }
    let declaration = document
        .get("checks")
        .and_then(|checks| checks.get("rust_c"))
        .ok_or("Declare [checks.rust_c]")?;
    if declaration.get("c").is_some() {
        return Err("[checks.rust_c.c] requires the SDK revision's original tooling pin".into());
    }
    let declaration: Declaration = declaration.clone().try_into()?;
    require_canonical_git_url(&declaration.git_url)?;
    let public = names(&declaration.rust_packages)?;
    if public.is_empty() {
        return Err("Select public Rust SDK packages".into());
    }
    let packages = names(&declaration.rust_git_dependencies)?;
    if !public.is_disjoint(&packages) {
        return Err(
            "The additional SDK Git dependency needs a unique package and full revision".into(),
        );
    }
    let dependencies = git_pins(root, &declaration.rust_git_dependencies)?;
    let mut repositories = BTreeMap::new();
    for pin in dependencies.values() {
        if pin.git == declaration.git_url {
            return Err(
                "The additional SDK Git dependency duplicates the producer repository".into(),
            );
        }
        if repositories
            .insert(&pin.git, &pin.rev)
            .is_some_and(|previous| previous != &pin.rev)
        {
            return Err("Each SDK Git URL needs one exact revision".into());
        }
    }
    let inherited_notice = declaration
        .rust_inherited_notice
        .map(|notice| -> Result<_> {
            if !dependencies.contains_key(&notice.package) {
                return Err(
                    "The inherited Git notice must select a declared Rust Git dependency".into(),
                );
            }
            let relative = Path::new(&notice.directory);
            if crate::git_build::tree_name(relative)? != notice.directory {
                return Err(
                    "rust_c.rust_inherited_notice.directory must be a canonical relative path"
                        .into(),
                );
            }
            Ok((notice.package, notice.directory))
        })
        .transpose()?;
    let registry = registry_pins(root, declaration.rust_registry_dependencies)?;
    let modes = select_modes(
        declaration.rust_modes,
        declaration.rust_excluded_package_affixes,
        &public,
    )?;
    let optional = public
        .iter()
        .filter(|name| {
            modes
                .iter()
                .any(|mode| !mode.graph.packages.contains(*name))
        })
        .cloned()
        .collect();
    let mut git = BTreeMap::new();
    let identity = format!("git+{}?rev={revision}#{revision}", declaration.git_url);
    for name in &public {
        git.insert(name.clone(), identity.clone());
    }
    for (name, pin) in &dependencies {
        git.insert(
            name.clone(),
            format!("git+{}?rev={}#{}", pin.git, pin.rev, pin.rev),
        );
    }
    let pins = Pins { git, registry };
    // Validate the same dependency declarations before any source delivery.
    super::fixture_dependencies(&pins, &optional)?;
    Ok(DeclaredPlan {
        url: declaration.git_url,
        dependencies,
        inherited_notice,
        modes,
        pins,
        optional,
    })
}

fn names(values: &[String]) -> Result<BTreeSet<String>> {
    let names: BTreeSet<_> = values.iter().cloned().collect();
    if names.len() != values.len() || names.iter().any(|name| !ascii_name(name, b"_-")) {
        return Err("Select distinct nonempty Cargo package names".into());
    }
    Ok(names)
}

fn registry_pins(
    root: &Path,
    declared: BTreeMap<String, Vec<String>>,
) -> Result<BTreeMap<String, RegistryPin>> {
    if declared.is_empty() {
        return Ok(BTreeMap::new());
    }
    let lock = Lock::parse(&crate::read_workspace_lock(root)?)?;
    declared
        .into_iter()
        .map(|(name, features)| {
            let mut matching = lock.package.iter().filter(|entry| {
                entry.name == name && entry.source.as_deref() == Some(PUBLIC_REGISTRY)
            });
            let (Some(entry), None) = (matching.next(), matching.next()) else {
                return Err(
                    format!("Cargo.lock must select one crates.io dependency {name}").into(),
                );
            };
            Ok((
                name,
                RegistryPin {
                    version: format!("={}", entry.version),
                    features,
                },
            ))
        })
        .collect()
}

fn feature_pairs(values: BTreeMap<String, Vec<String>>) -> Result<BTreeSet<(String, String)>> {
    let mut pairs = BTreeSet::new();
    for (name, features) in values {
        if !ascii_name(&name, b"_-") || features.iter().any(|feature| !ascii_name(feature, b"_+.-"))
        {
            return Err("Invalid Cargo package feature selection".into());
        }
        pairs.extend(features.into_iter().map(|feature| (name.clone(), feature)));
    }
    Ok(pairs)
}

fn select_modes(
    declared: Option<toml::Table>,
    affixes: Vec<Affix>,
    public: &BTreeSet<String>,
) -> Result<Vec<Selection>> {
    let Some(declared) = declared else {
        if !affixes.is_empty() {
            return Err("Rust modes must cover the public SDK packages".into());
        }
        return Ok(Vec::new());
    };
    let exclusions = affixes
        .into_iter()
        .map(|rule| {
            if !ascii_name(&rule.prefix, b"_-") || !ascii_name(&rule.suffix, b"_-") {
                return Err(
                    "rust_c.rust_excluded_package_affixes needs nonempty prefix/suffix tables"
                        .into(),
                );
            }
            Ok((rule.prefix, rule.suffix))
        })
        .collect::<Result<BTreeSet<_>>>()?;
    let mut modes = Vec::new();
    let mut covered = BTreeSet::new();
    for (name, declaration) in declared {
        let mode: ModeDeclaration = declaration.try_into()?;
        let packages = names(&mode.packages)?;
        let required = names(&mode.required_packages)?;
        if !name.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
            || !name
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
            || packages.is_empty()
            || !packages.is_subset(public)
            || mode
                .features
                .iter()
                .any(|feature| !ascii_name(feature, b"_+.-"))
        {
            return Err(format!("[checks.rust_c.rust_modes.{name}] must name valid features and select public SDK packages").into());
        }
        if !public.is_disjoint(&required) {
            return Err(format!("Declare public SDK packages in {name}.packages").into());
        }
        covered.extend(packages.iter().cloned());
        modes.push(Selection {
            name,
            features: mode.features,
            graph: Mode {
                public_packages: public.clone(),
                packages,
                required_packages: required,
                excluded_packages: names(&mode.excluded_packages)?,
                required_features: feature_pairs(mode.required_features)?,
                excluded_features: feature_pairs(mode.excluded_features)?,
                excluded_package_affixes: exclusions.clone(),
            },
        });
    }
    if modes.is_empty() || &covered != public {
        return Err("Rust modes must cover the public SDK packages".into());
    }
    Ok(modes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn plan_selects_committed_package_pins_and_modes_from_the_declarations() {
        let temp = tempfile::tempdir().unwrap();
        let root = &temp.path().canonicalize().unwrap();
        let revision = "a".repeat(40);
        let upstream = "b".repeat(40);
        fs::write(
            root.join("Cargo.toml"),
            format!(
                r#"
[workspace.dependencies]
support = {{git = "https://example.org/team/support", rev = "{upstream}"}}
"#
            ),
        )
        .unwrap();
        fs::write(
            root.join("Cargo.lock"),
            format!(
                r#"
version = 4
[[package]]
name = "tokio"
version = "1.49.0"
source = "{PUBLIC_REGISTRY}"
[[package]]
name = "tokio"
version = "0.1.0"
"#
            ),
        )
        .unwrap();
        let manifest = r#"
[checks.rust_c]
git_url = "https://example.org/team/sdk.git"
rust_packages = ["example-sdk", "example-codec"]
rust_git_dependencies = ["support"]
rust_registry_dependencies = {tokio = ["rt"]}
rust_inherited_notice = {package = "support", directory = "ThirdParty/Example"}
rust_excluded_package_affixes = [{prefix = "example-", suffix = "-ffi"}]
[checks.rust_c.rust_modes.base]
packages = ["example-sdk"]
excluded_packages = ["compression"]
excluded_features = {example-codec = ["compress"]}
[checks.rust_c.rust_modes.compressed]
features = ["compressed"]
packages = ["example-sdk", "example-codec"]
required_packages = ["compression"]
required_features = {example-codec = ["compress"]}
"#;
        let path = root.join("sdk-tooling.toml");
        fs::write(&path, manifest).unwrap();
        let plan = read_plan(root, &revision).unwrap();
        assert_eq!(plan.dependencies["support"].rev, upstream);
        assert_eq!(plan.pins.registry["tokio"].version, "=1.49.0");
        assert_eq!(plan.pins.registry["tokio"].features, ["rt"]);
        assert_eq!(
            plan.inherited_notice,
            Some(("support".into(), "ThirdParty/Example".into()))
        );
        assert_eq!(plan.optional, BTreeSet::from(["example-codec".to_owned()]));
        assert_eq!(
            plan.modes
                .iter()
                .map(|mode| mode.name.as_str())
                .collect::<Vec<_>>(),
            ["base", "compressed"]
        );
        assert_eq!(plan.modes[1].features, ["compressed"]);
        assert!(
            plan.modes[0]
                .graph
                .excluded_features
                .contains(&("example-codec".into(), "compress".into()))
        );
        assert!(
            plan.modes[1]
                .graph
                .required_features
                .contains(&("example-codec".into(), "compress".into()))
        );
        assert!(
            plan.modes[0]
                .graph
                .excluded_package_affixes
                .contains(&("example-".into(), "-ffi".into()))
        );
        fs::write(
            &path,
            manifest.replace(
                "packages = [\"example-sdk\", \"example-codec\"]\nrequired",
                "packages = [\"example-sdk\"]\nrequired",
            ),
        )
        .unwrap();
        assert!(
            read_plan(root, &revision)
                .err()
                .unwrap()
                .to_string()
                .contains("must cover the public SDK packages")
        );
        fs::write(&path, "[checks.rust_c.c]\n").unwrap();
        assert!(
            read_plan(root, &revision)
                .err()
                .unwrap()
                .to_string()
                .contains("requires the SDK revision's original tooling pin")
        );
    }
}
