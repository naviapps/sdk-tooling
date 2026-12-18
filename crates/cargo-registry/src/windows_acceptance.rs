//! Plan the SDK's declared Windows Rust verification and admit its evidence.

use crate::{
    Result, check_relative_path, git_checkout,
    git_consumer::{Pin, resolve_pinned_checkouts},
    graph::CargoMetadata,
    is_link,
    remote::require_canonical_git_url,
    sha256_hex, support_inputs,
    workspace::input_file,
};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use std::{
    collections::BTreeMap,
    fs,
    io::{BufRead, Write},
    path::{Path, PathBuf},
};
use toml::Table;

mod inputs;
mod schedule;

const MANIFEST: &str = "sdk-tooling.toml";
const TARGET: &str = "x86_64-pc-windows-msvc";
const SOURCE_CHANGED: &str = "Windows Rust sources or tools changed during acceptance";

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "kebab-case", deny_unknown_fields)]
enum Request {
    Plan {
        root: PathBuf,
        workspace: PathBuf,
        tooling_root: PathBuf,
        rust_root: PathBuf,
        options: Options,
    },
    CaptureSource {
        root: PathBuf,
    },
    VerifyGitSources {
        cargo_metadata: CargoMetadata,
        git: PathBuf,
    },
    VerifySupport {},
    CaptureConsumer {},
    CaptureFixtures {},
    NextFixture {
        output: Option<PathBuf>,
    },
    Finish {
        output: PathBuf,
        context: ReceiptContext,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReceiptContext {
    source: String,
    fingerprint: Option<String>,
    host: String,
    os: String,
    run: Option<String>,
    attempt: Option<String>,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Options {
    desktop: bool,
    packaged_desktop: bool,
    workspace_only: bool,
    hosted: bool,
    disposable_runner: bool,
    captured_commit: Option<String>,
    captured_fingerprint: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Declaration {
    name: String,
    check: Vec<String>,
    build: Vec<String>,
    executable: Option<String>,
    controller: Option<String>,
    target: Option<String>,
    desktop_probes: Option<Table>,
    allow_hosted_desktop: Option<bool>,
    input_packages: Option<Vec<String>>,
    git_dependencies: Option<Vec<String>>,
    acceptance: Option<Vec<String>>,
    #[serde(default)]
    desktop_report: bool,
    #[serde(default)]
    packaged_desktop: bool,
    #[serde(default)]
    static_crt: bool,
    #[serde(default)]
    disable_incremental: bool,
    #[serde(default)]
    detached_source: bool,
    #[serde(default)]
    rust_consumer: bool,
}

struct Plan {
    name: String,
    check: Vec<String>,
    build: Vec<String>,
    fixtures: Fixtures,
    stage: bool,
    static_crt: bool,
    disable_incremental: bool,
    detached_source: bool,
    input_packages: Vec<String>,
    git_dependencies: Vec<String>,
    acceptance: Option<Vec<String>>,
    rust_consumer: bool,
    run_consumer: bool,
}

struct AdmittedPlan {
    plan: Plan,
    root: PathBuf,
    workspace: PathBuf,
    normalized_sha256: String,
    support: SupportInputs,
}

struct SupportInputs {
    tooling_root: PathBuf,
    rust_root: PathBuf,
    hashes: BTreeMap<String, String>,
}

enum Fixtures {
    Single {
        executable: String,
        packaged_desktop: Option<bool>,
    },
    Pair {
        controller: String,
        target: String,
        desktop_report: bool,
        execute: bool,
    },
    Probes {
        run: Vec<Probe>,
    },
}

struct Probe {
    executable: String,
    arguments: Vec<String>,
}

#[derive(Deserialize)]
struct WorkspaceManifest {
    workspace: Workspace,
}

#[derive(Deserialize)]
struct Workspace {
    dependencies: BTreeMap<String, toml::Value>,
}

#[derive(Default)]
struct Acceptance {
    admitted: Option<AdmittedPlan>,
    source: Option<SourceInputs>,
    consumer: Option<inputs::ConsumerEvidence>,
    fixtures: Option<inputs::FixtureInventory>,
    next_fixture: Option<usize>,
    fixture_output: Option<PathBuf>,
    desktop_report: Option<Value>,
}

struct SourceInputs {
    root: PathBuf,
    hashes: BTreeMap<String, String>,
    pending_git_pins: BTreeMap<String, Pin>,
    git_sources: BTreeMap<String, String>,
}

#[doc(hidden)]
pub fn run_windows_rust_admission(input: impl BufRead, mut output: impl Write) -> Result<()> {
    let mut acceptance = Acceptance::default();
    for line in input.split(b'\n') {
        let result = serde_json::from_slice(&line?)
            .map_err(Into::into)
            .and_then(|request| acceptance.request(request));
        let failed = result.is_err();
        let response = match result {
            Ok(result) => json!({ "result": result }),
            Err(error) => json!({ "error": error.to_string() }),
        };
        serde_json::to_writer(&mut output, &response)?;
        writeln!(output)?;
        output.flush()?;
        if failed {
            break;
        }
    }
    Ok(())
}

impl Acceptance {
    fn request(&mut self, request: Request) -> Result<Value> {
        match request {
            Request::Plan {
                root,
                workspace,
                tooling_root,
                rust_root,
                options,
            } => {
                let manifest = read_input(&root, MANIFEST)?;
                let normalized = normalized_manifest(&manifest)?;
                let plan = plan(&normalized, options)?;
                let hashes = support_inputs(&root, &tooling_root, &rust_root)?;
                if hashes.get(MANIFEST) != Some(&sha256_hex(&manifest)) {
                    return Err(SOURCE_CHANGED.into());
                }
                let build = (!matches!(&plan.fixtures, Fixtures::Probes { run } if run.is_empty()))
                    .then(|| {
                        json!({
                            "selection": plan.build,
                            "target_dir": workspace.join("target"),
                            "static_crt": plan.static_crt,
                        })
                    });
                let response = json!({
                    "name": plan.name,
                    "check": plan.check,
                    "build": build,
                    "disable_incremental": plan.disable_incremental,
                    "detached_source": plan.detached_source,
                    "consumer_report": plan.run_consumer.then(|| inputs::consumer_report(&workspace)),
                });
                let admitted = AdmittedPlan {
                    plan,
                    root,
                    workspace,
                    normalized_sha256: sha256_hex(normalized.as_bytes()),
                    support: SupportInputs {
                        tooling_root,
                        rust_root,
                        hashes,
                    },
                };
                *self = Self {
                    admitted: Some(admitted),
                    ..Self::default()
                };
                Ok(response)
            }
            Request::CaptureSource { root } => self.capture_source(root),
            Request::VerifyGitSources {
                cargo_metadata,
                git,
            } => self.verify_git_sources(&cargo_metadata, &git),
            Request::VerifySupport {} => {
                self.admitted()?.verify_support()?;
                Ok(Value::Null)
            }
            Request::CaptureConsumer {} => self.capture_consumer(),
            Request::CaptureFixtures {} => self.capture_fixtures(),
            Request::NextFixture { output } => self.next_fixture(output.as_deref()),
            Request::Finish { output, context } => self.finish(&output, context),
        }
    }

    fn admitted(&self) -> Result<&AdmittedPlan> {
        self.admitted
            .as_ref()
            .ok_or("Admit the Windows Rust plan first".into())
    }

    fn capture_source(&mut self, root: PathBuf) -> Result<Value> {
        let admitted = self.admitted()?;
        admitted.verify_support()?;
        let plan = &admitted.plan;
        if plan.detached_source {
            let manifest = read_input(&root, MANIFEST)?;
            if sha256_hex(normalized_manifest(&manifest)?.as_bytes()) != admitted.normalized_sha256
            {
                return Err(SOURCE_CHANGED.into());
            }
        }
        let hashes = source_hashes(&root, plan)?;
        let pending_git_pins = git_pins(&root, &plan.git_dependencies)?;
        let needs_metadata = !pending_git_pins.is_empty();
        self.source = Some(SourceInputs {
            root,
            hashes,
            pending_git_pins,
            git_sources: BTreeMap::new(),
        });
        Ok(json!({ "needs_metadata": needs_metadata }))
    }

    fn verify_git_sources(&mut self, cargo: &CargoMetadata, git: &Path) -> Result<Value> {
        let source = self
            .source
            .as_mut()
            .ok_or("Capture the Windows Rust source inputs first")?;
        if source.pending_git_pins.is_empty() || !git.is_absolute() {
            return Err(
                "Expected pending Windows Rust Git sources and an absolute Git executable".into(),
            );
        }
        resolve_pinned_checkouts(
            &source.root.canonicalize()?,
            &cargo.output(&source.root, TARGET)?,
            &source.pending_git_pins,
            git,
        )?;
        source.git_sources = std::mem::take(&mut source.pending_git_pins)
            .into_iter()
            .map(|(name, pin)| (name, pin.rev))
            .collect();
        Ok(Value::Null)
    }

    fn verified_source(&self) -> Result<&SourceInputs> {
        let source = self
            .source
            .as_ref()
            .ok_or("Capture the Windows Rust source inputs first")?;
        if !source.pending_git_pins.is_empty() {
            return Err("Verify the Windows Rust Git sources first".into());
        }
        Ok(source)
    }

    fn verify_inputs(&self, admitted: &AdmittedPlan) -> Result<&SourceInputs> {
        let source = self.verified_source()?;
        admitted.verify_support()?;
        if source_hashes(&source.root, &admitted.plan)? != source.hashes {
            return Err(SOURCE_CHANGED.into());
        }
        Ok(source)
    }

    fn capture_consumer(&mut self) -> Result<Value> {
        let admitted = self.admitted()?;
        self.verified_source()?;
        if !admitted.plan.run_consumer || self.consumer.is_some() {
            return Err("Expected a pending Windows Rust consumer check".into());
        }
        self.consumer = Some(inputs::ConsumerEvidence::capture(&admitted.workspace)?);
        Ok(Value::Null)
    }

    fn consumer_evidence(&self, plan: &Plan) -> Result<Option<&inputs::ConsumerEvidence>> {
        plan.run_consumer
            .then(|| {
                self.consumer
                    .as_ref()
                    .ok_or_else(|| "Capture the Windows Rust consumer evidence first".into())
            })
            .transpose()
    }

    fn capture_fixtures(&mut self) -> Result<Value> {
        let admitted = self.admitted()?;
        self.verified_source()?;
        let plan = &admitted.plan;
        self.consumer_evidence(plan)?;
        let workspace = &admitted.workspace;
        let names = match &plan.fixtures {
            Fixtures::Single { executable, .. } => vec![executable.clone()],
            Fixtures::Pair {
                controller, target, ..
            } => vec![controller.clone(), target.clone()],
            Fixtures::Probes { run } => run.iter().map(|probe| probe.executable.clone()).collect(),
        };
        let stage = plan.stage.then(|| workspace.join("consumer"));
        let fixtures = inputs::fixture_inventory(
            &workspace.join("target").join(TARGET),
            &names,
            stage.as_deref(),
        )?;
        let run = match &plan.fixtures {
            Fixtures::Pair { execute: false, .. } => None,
            Fixtures::Pair { desktop_report, .. } => Some(*desktop_report),
            _ => Some(false),
        };
        self.next_fixture = run.map(|_| 0);
        self.fixtures = Some(fixtures);
        Ok(run.map_or(
            Value::Null,
            |needs_output| json!({ "needs_output": needs_output }),
        ))
    }

    fn next_fixture(&mut self, output: Option<&Path>) -> Result<Value> {
        let index = self
            .next_fixture
            .ok_or("Prepare the Windows Rust fixtures first")?;
        let admitted = self.admitted()?;
        let inventory = self.fixtures()?;
        if index == 0 {
            self.verify_inputs(admitted)?;
        } else if self.fixture_output.as_deref() != output {
            return Err("Windows Rust fixture output changed during acceptance".into());
        }
        if let Some(command) = schedule::fixture(admitted, inventory, index, output)? {
            inventory.verify_unchanged()?;
            self.fixture_output = output.map(Path::to_owned);
            self.next_fixture = Some(index + 1);
            return Ok(serde_json::to_value(command)?);
        }
        if let Some(output) = output {
            self.desktop_report = Some(inputs::desktop_report(&output.join("desktop"))?);
        }
        self.next_fixture = None;
        Ok(Value::Null)
    }

    fn fixtures(&self) -> Result<&inputs::FixtureInventory> {
        self.fixtures
            .as_ref()
            .ok_or("Capture the Windows Rust fixture executables first".into())
    }

    fn finish(&self, output: &Path, context: ReceiptContext) -> Result<Value> {
        if self.next_fixture.is_some() {
            return Err("Complete the Windows Rust fixtures first".into());
        }
        if self.fixture_output.is_some() && self.fixture_output.as_deref() != Some(output) {
            return Err("Windows Rust fixture output changed during acceptance".into());
        }
        let admitted = self.admitted()?;
        let plan = &admitted.plan;
        let source = self.verify_inputs(admitted)?;
        let mut fields: Map<String, Value> = [
            ("source", json!(context.source)),
            ("workspaceFingerprint", json!(context.fingerprint)),
            ("target", json!(TARGET)),
            ("runtime", json!("win-x64")),
            ("hostArchitecture", json!(context.host)),
            ("supportInputs", json!(admitted.support.hashes)),
            ("os", json!(context.os)),
            ("run", json!(context.run)),
            ("attempt", json!(context.attempt)),
        ]
        .into_iter()
        .map(|(name, value)| (name.to_owned(), value))
        .collect();
        if !source.hashes.is_empty() {
            fields.insert("rustInputs".into(), json!(source.hashes));
        }
        if !source.git_sources.is_empty() {
            fields.insert("gitSources".into(), json!(source.git_sources));
        }
        if let Some(acceptance) = &plan.acceptance {
            fields.insert("acceptance".into(), json!(acceptance));
        }
        if !matches!(&plan.fixtures, Fixtures::Probes { run } if run.is_empty()) {
            let inventory = self.fixtures()?;
            inventory.verify_unchanged()?;
            let key = if matches!(plan.fixtures, Fixtures::Single { .. }) {
                "fixtureExecutables"
            } else {
                "desktopExecutables"
            };
            fields.insert(key.into(), json!(inventory.hashes));
        }
        match &plan.fixtures {
            Fixtures::Single {
                packaged_desktop: Some(selected),
                ..
            } => {
                fields.insert("packagedDesktop".into(), json!(selected));
            }
            Fixtures::Pair {
                desktop_report: true,
                execute,
                ..
            } => {
                let report = if *execute {
                    self.desktop_report
                        .clone()
                        .ok_or("Expected Windows Rust desktop report")?
                } else {
                    Value::Null
                };
                fields.insert("desktopFixture".into(), report);
            }
            Fixtures::Probes { run } => {
                let probes = run
                    .iter()
                    .map(|probe| {
                        Path::new(&probe.executable)
                            .file_stem()
                            .and_then(|name| name.to_str())
                            .ok_or("Expected a Windows Rust desktop probe name")
                    })
                    .collect::<std::result::Result<Vec<_>, _>>()?;
                fields.insert("desktopProbes".into(), json!(probes));
            }
            _ => {}
        }
        let filename = format!("{}.json", plan.name);
        if let Some(evidence) = self.consumer_evidence(plan)? {
            let hashes = evidence.stage(output, &filename)?;
            fields.insert("rustConsumer".into(), json!(hashes));
        } else if plan.rust_consumer {
            fields.insert("rustConsumer".into(), Value::Null);
        }
        inputs::publish_receipt(output, &filename, &Value::Object(fields))?;
        Ok(serde_json::to_value(output.join(filename))?)
    }
}

impl AdmittedPlan {
    fn verify_support(&self) -> Result<()> {
        let support = &self.support;
        if support_inputs(&self.root, &support.tooling_root, &support.rust_root)? != support.hashes
        {
            return Err(SOURCE_CHANGED.into());
        }
        Ok(())
    }
}

fn source_hashes(root: &Path, plan: &Plan) -> Result<BTreeMap<String, String>> {
    if plan.input_packages.is_empty() {
        return Ok(BTreeMap::new());
    }
    inputs::rust_inputs(root, &plan.input_packages)
}

fn normalized_manifest(bytes: &[u8]) -> Result<String> {
    Ok(std::str::from_utf8(bytes)?
        .replace("\r\n", "\n")
        .replace('\r', "\n"))
}

fn read_input(root: &Path, name: &str) -> Result<Vec<u8>> {
    let expected = || format!("Expected an ordinary file inside the checkout: {name}");
    if !root.is_absolute()
        || !root
            .symlink_metadata()
            .is_ok_and(|m| m.is_dir() && !is_link(&m))
    {
        return Err(expected().into());
    }
    let path = input_file(root, Path::new(name), true)
        .map_err(|_| expected())?
        .ok_or_else(expected)?;
    Ok(fs::read(path)?)
}

fn plan(text: &str, options: Options) -> Result<Plan> {
    let document: Table = toml::from_str(text).map_err(|_| format!("Cannot parse {MANIFEST}"))?;
    if let Some(name) = document.keys().find(|name| {
        !matches!(
            name.as_str(),
            "tooling" | "native" | "checks" | "distribution"
        )
    }) {
        return Err(format!("Unknown {MANIFEST} section: {name}").into());
    }
    // Only the accepted declaration is typed here. Distribution and producer
    // checks have separate readers.
    let declaration: Declaration = document
        .get("checks")
        .and_then(|checks| checks.get("windows_rust"))
        .cloned()
        .ok_or("Declare Windows Rust acceptance under [checks.windows_rust]")?
        .try_into()
        .map_err(|_| "Invalid [checks.windows_rust] declaration")?;
    let name = &declaration.name;
    if !name.starts_with(|character: char| character.is_ascii_lowercase())
        || !name
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
    {
        return Err("Windows Rust acceptance name must be lowercase and hyphenated".into());
    }
    for (field, values) in [
        ("check", Some(&declaration.check)),
        ("build", Some(&declaration.build)),
        ("input_packages", declaration.input_packages.as_ref()),
        ("git_dependencies", declaration.git_dependencies.as_ref()),
        ("acceptance", declaration.acceptance.as_ref()),
    ] {
        if values.is_some_and(|values| {
            values.is_empty()
                || values
                    .iter()
                    .any(|value| value.trim().is_empty() || !literal(value))
        }) {
            return Err(format!(
                "Windows Rust acceptance {field} must be a nonempty array of strings"
            )
            .into());
        }
    }
    let input_packages = declaration.input_packages.unwrap_or_default();
    if input_packages
        .iter()
        .any(|path| relative_path(path).is_err())
    {
        return Err(
            "Native Windows Rust input package must be a canonical path inside the SDK".into(),
        );
    }

    let has_capture = options.captured_commit.is_some() || options.captured_fingerprint.is_some();
    if declaration.rust_consumer && has_capture {
        if !options
            .captured_fingerprint
            .as_deref()
            .is_some_and(|value| lower_hex(value, 64))
        {
            return Err("Captured source requires a valid workspace SHA-256".into());
        }
        if !options
            .captured_commit
            .as_deref()
            .is_some_and(|value| lower_hex(value, 40) || lower_hex(value, 64))
        {
            return Err("Captured source requires the full source commit SHA".into());
        }
    }
    if options.workspace_only && (!declaration.rust_consumer || options.hosted || !has_capture) {
        return Err(
            "Workspace-only acceptance requires a captured source with its fingerprint".into(),
        );
    }
    let has_probes = declaration.desktop_probes.is_some();
    if options.desktop && !(declaration.desktop_report || has_probes) {
        return Err("--desktop requires a declared Windows Rust desktop report or probes".into());
    }
    if options.packaged_desktop && !declaration.packaged_desktop {
        return Err("--packaged-desktop requires a declared Windows Rust MSIX fixture".into());
    }
    if options.packaged_desktop && !(options.hosted && options.disposable_runner) {
        return Err("The MSIX fixture requires a disposable GitHub-hosted Windows runner".into());
    }
    if options.desktop
        && options.hosted
        && (has_probes || declaration.allow_hosted_desktop == Some(false))
    {
        return Err("Desktop effects require an owned interactive Windows desktop".into());
    }

    let single = declaration.executable.is_some();
    let fixtures = match (
        declaration.executable,
        declaration.controller,
        declaration.target,
        declaration.desktop_probes,
    ) {
        (None, None, None, Some(probes))
            if !probes.is_empty()
                && !declaration.desktop_report
                && !declaration.packaged_desktop =>
        {
            let mut run = Vec::<Probe>::new();
            for (executable, arguments) in probes {
                require_exe(&executable, "desktop probe")?;
                let arguments: Vec<String> = arguments
                    .try_into()
                    .map_err(|_| "Windows Rust desktop probe arguments must be literal strings")?;
                if arguments.iter().any(|argument| !literal(argument)) {
                    return Err(
                        "Windows Rust desktop probe arguments must be literal strings".into(),
                    );
                }
                if run
                    .first()
                    .is_some_and(|first| parent(&first.executable) != parent(&executable))
                {
                    return Err("Windows Rust desktop probes must share a build directory".into());
                }
                run.push(Probe {
                    executable,
                    arguments,
                });
            }
            if !options.desktop {
                run.clear();
            }
            Fixtures::Probes { run }
        }
        (_, _, _, Some(_)) => {
            return Err(
                "Declare desktop probes separately from other Windows Rust fixtures".into(),
            );
        }
        (Some(executable), None, None, None) => {
            if declaration.desktop_report {
                return Err("Windows Rust desktop report requires a controller and target".into());
            }
            require_exe(&executable, "executable")?;
            Fixtures::Single {
                executable,
                packaged_desktop: declaration
                    .packaged_desktop
                    .then_some(options.packaged_desktop),
            }
        }
        (None, Some(controller), Some(target), None) => {
            if declaration.packaged_desktop {
                return Err("Windows Rust packaged desktop requires a single executable".into());
            }
            require_exe(&controller, "controller")?;
            require_exe(&target, "target")?;
            if controller.eq_ignore_ascii_case(&target) || parent(&controller) != parent(&target) {
                return Err(
                    "Windows Rust acceptance executables must share a build directory".into(),
                );
            }
            Fixtures::Pair {
                controller,
                target,
                desktop_report: declaration.desktop_report,
                execute: !declaration.desktop_report || options.desktop,
            }
        }
        _ => return Err("Declare one Windows Rust executable or a controller and target".into()),
    };

    Ok(Plan {
        name: declaration.name,
        check: declaration.check,
        build: declaration.build,
        fixtures,
        stage: declaration.detached_source || single,
        static_crt: declaration.static_crt,
        disable_incremental: declaration.disable_incremental,
        detached_source: declaration.detached_source,
        input_packages,
        git_dependencies: declaration.git_dependencies.unwrap_or_default(),
        acceptance: declaration.acceptance,
        rust_consumer: declaration.rust_consumer,
        run_consumer: declaration.rust_consumer && !options.workspace_only,
    })
}

fn git_pins(root: &Path, packages: &[String]) -> Result<BTreeMap<String, Pin>> {
    if packages.is_empty() {
        return Ok(BTreeMap::new());
    }
    let declarations: WorkspaceManifest = toml::from_slice(&read_input(root, "Cargo.toml")?)
        .map_err(|_| "Select Git packages declared in Cargo workspace.dependencies")?;
    packages
        .iter()
        .map(|name| {
            let declared = declarations
                .workspace
                .dependencies
                .get(name)
                .ok_or("Select Git packages declared in Cargo workspace.dependencies")?;
            let pin: Pin = declared
                .clone()
                .try_into()
                .map_err(|_| "Workspace Git dependencies must declare their URL and revision")?;
            if !git_checkout::is_commit_id(&pin.rev) {
                return Err("Cargo Git dependencies require full immutable revisions".into());
            }
            require_canonical_git_url(&pin.git)?;
            Ok((name.clone(), pin))
        })
        .collect()
}

fn lower_hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn literal(value: &str) -> bool {
    value.chars().all(|character| {
        !character.is_control() && (!character.is_whitespace() || character == ' ')
    })
}

fn relative_path(name: &str) -> Result<&Path> {
    check_relative_path(name)?;
    if name.contains(['<', '>', '"', '|', '?', '*'])
        || name.split('/').any(|part| part.ends_with(['.', ' ']))
    {
        return Err("Expected an ordinary Windows Rust acceptance path".into());
    }
    Ok(Path::new(name))
}

fn parent(value: &str) -> &str {
    value.rsplit_once('/').map_or("", |(parent, _)| parent)
}

fn require_exe(value: &str, label: &str) -> Result<()> {
    if !relative_path(value)
        .is_ok_and(|path| path.extension().is_some_and(|suffix| suffix == "exe"))
    {
        return Err(format!("Windows Rust acceptance {label} must be a relative .exe path").into());
    }
    Ok(())
}

#[cfg(test)]
mod tests;
