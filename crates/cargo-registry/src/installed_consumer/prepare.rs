use super::{
    declaration::read_plan,
    run::{Request, verify_producer},
};
use crate::{
    Result, git_checkout,
    git_consumer::{Delivery, LockedDonors},
    graph::CargoMetadata,
    inspection::capture,
    is_link,
};
use sdk_windows_pe::msvc::{self, Architecture};
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs, io,
    path::{Path, PathBuf},
    process::Command,
};

#[derive(Default, clap::Args)]
pub struct ConsumerOptions {
    /// Full SDK Git revision (defaults to clean HEAD).
    #[arg(long)]
    pub revision: Option<String>,
    /// Local Git source for the producer.
    #[arg(long)]
    pub git_source: Option<PathBuf>,
    /// Additional verified Git mirror (HTTPS_URL=PATH).
    #[arg(long = "git-dependency-source")]
    pub git_dependency_sources: Vec<String>,
    /// Resolve Git dependency mirrors from the locked producer workspace.
    #[arg(long)]
    pub git_dependencies_from_lock: bool,
    /// Retain evidence at a new path outside the SDK checkout.
    #[arg(long)]
    pub evidence: Option<PathBuf>,
    /// Select the Windows target architecture (arm64 or x64).
    #[arg(long, value_parser = parse_architecture, value_name = "ARCH")]
    pub windows_architecture: Option<Architecture>,
}

fn parse_architecture(value: &str) -> std::result::Result<Architecture, String> {
    match value {
        "arm64" => Ok(Architecture::Arm64),
        "x64" => Ok(Architecture::X64),
        _ => Err("Select MSVC target arm64 or x64".into()),
    }
}

type Environment = BTreeMap<String, String>;

pub(super) fn prepare(
    root: &Path,
    options: ConsumerOptions,
    host_environment: &Environment,
    work: &Path,
) -> Result<Request> {
    if work.canonicalize()?.starts_with(root.canonicalize()?) {
        return Err("External clients must be outside the SDK workspace".into());
    }
    let revision = verify_producer(root, options.revision.as_deref())?;
    let mut git = git_checkout::isolated_command(Path::new("git"), root);
    git.args([
        "rev-parse",
        "--show-toplevel",
        "--verify",
        &format!("{revision}^{{tree}}"),
    ]);
    let output = capture(git, "Git producer tree", None)?;
    let (location, tree) = std::str::from_utf8(&output)?
        .trim_end_matches(['\r', '\n'])
        .rsplit_once('\n')
        .ok_or("Expected the SDK producer tree")?;
    if Path::new(location.trim_end_matches('\r')).canonicalize()? != root
        || !git_checkout::is_commit_id(tree)
    {
        return Err("The SDK checkout differs from its accepted revision".into());
    }
    let tree = tree.to_owned();
    let plan = read_plan(root, &revision)?;
    let repositories: BTreeSet<_> = plan
        .dependencies
        .values()
        .map(|pin| pin.git.clone())
        .collect();
    let target = options.windows_architecture;
    let host = target
        .map(|target| {
            let host = msvc::host_architecture()?;
            if host == Architecture::X64 && target == Architecture::Arm64 {
                return Err("Select the native Windows Rust target or x64 on ARM64".to_owned());
            }
            Ok(host)
        })
        .transpose()?;
    let mut environment = client_environment(host_environment, work, cfg!(windows))?;
    let channel = pinned_channel(root)?;
    environment.extend([
        ("RUSTUP_TOOLCHAIN".into(), channel.clone()),
        ("RUSTUP_AUTO_INSTALL".into(), "0".into()),
        ("MISE_AUTO_INSTALL".into(), "0".into()),
    ]);
    let cargo = executable(&environment, "cargo")?;
    let rustc = executable(&environment, "rustc")?;
    if let Some(target) = target {
        environment.insert("RUSTC".into(), path_text(&rustc)?);
        // The caller selects the target MSVC environment before starting the
        // consumer; retain only its verified linker and C compiler variables.
        let suffix = target.target().replace('-', "_");
        let linker = format!("CARGO_TARGET_{}_LINKER", suffix.to_ascii_uppercase());
        environment.insert(
            linker.clone(),
            host_environment
                .get(&linker)
                .ok_or("Select the MSVC target linker")?
                .clone(),
        );
        if Some(target) != host {
            let compiler = format!("CC_{suffix}");
            environment.insert(
                compiler.clone(),
                host_environment
                    .get(&compiler)
                    .ok_or("Select the MSVC target compiler")?
                    .clone(),
            );
        }
    }
    let compiler = |args: &[&str]| -> Result<String> {
        let mut command = Command::new(&rustc);
        command
            .current_dir(work)
            .env_clear()
            .envs(&environment)
            .args(args);
        Ok(String::from_utf8(capture(
            command,
            "Rust compiler identity",
            None,
        )?)?)
    };
    let version = compiler(&["-vV"])?;
    if !version
        .lines()
        .any(|line| line.strip_prefix("release: ") == Some(channel.as_str()))
    {
        return Err("The prepared Rust compiler differs from the SDK pin".into());
    }
    let host_target = version.lines().find_map(|line| line.strip_prefix("host: "));
    if host.is_some_and(|host| host_target != Some(host.target()))
        || (!plan.modes.is_empty() && host_target.is_none())
    {
        return Err("The Rust compiler host must match the native Windows host".into());
    }
    if let Some(target) = target
        && host_target != Some(target.target())
    {
        let libdir = PathBuf::from(
            compiler(&["--print", "target-libdir", "--target", target.target()])?.trim(),
        );
        if !libdir.is_absolute()
            || !fs::read_dir(&libdir).is_ok_and(|files| {
                files.flatten().any(|file| {
                    file.file_name()
                        .to_str()
                        .is_some_and(|name| name.starts_with("libstd-") && name.ends_with(".rlib"))
                        && file.path().is_file()
                })
            })
        {
            return Err(format!(
                "Install the pinned Rust standard library for {}",
                target.target()
            )
            .into());
        }
    }
    let explicit = !options.git_dependency_sources.is_empty();
    let host_manifest = host_environment
        .get("VM_RUNNER_SOURCE_MANIFEST")
        .filter(|value| !value.is_empty());
    if options.git_dependencies_from_lock
        && !explicit
        && host_manifest.is_some_and(|path| !Path::new(path).is_absolute())
    {
        return Err("VM_RUNNER_SOURCE_MANIFEST must be an absolute path".into());
    }
    let from_lock = options.git_dependencies_from_lock && !explicit && host_manifest.is_none();
    if (explicit || options.git_dependencies_from_lock) && repositories.is_empty() {
        return Err("Declare the installed Rust consumer's SDK Git sources".into());
    }
    let dependency_sources = if explicit {
        Some(explicit_sources(
            root,
            &options.git_dependency_sources,
            &repositories,
        )?)
    } else if from_lock {
        None
    } else {
        Some(
            repositories
                .iter()
                .map(|url| Ok((url.clone(), host_mirror(url, work, host_environment)?)))
                .collect::<Result<_>>()?,
        )
    };
    let locked = if from_lock {
        Some(LockedDonors {
            cargo_metadata: CargoMetadata::with_environment(
                cargo.clone(),
                metadata_environment(host_environment, &environment),
            ),
            target: target.map_or("host-tuple", Architecture::target).to_owned(),
        })
    } else {
        None
    };
    fixture(root, work)?;
    let source = options
        .git_source
        .as_deref()
        .map_or_else(|| root.to_owned(), |path| root.join(path));
    let delivery = Delivery {
        producer_root: root.to_owned(),
        source: canonical_local(&source)?,
        url: plan.url,
        revision,
        tree: Some(tree),
        dependencies: plan.dependencies,
        dependency_sources,
        require_dependency_head: !explicit,
        locked,
        inherited_notice: plan.inherited_notice,
        work_uri: file_uri(work)?,
        pins: plan.pins,
        optional: plan.optional,
    };
    let platform = target
        .map(Architecture::target)
        .or_else(|| (!plan.modes.is_empty()).then_some(host_target).flatten())
        .map(str::to_owned);
    Ok(Request {
        delivery,
        cargo,
        environment,
        platform,
        target: target.map(|value| value.target().to_owned()),
        modes: plan.modes,
        evidence: options.evidence.map(|path| root.join(path)),
        host: host.map(|value| value.target().to_owned()),
    })
}

fn pinned_channel(root: &Path) -> Result<String> {
    let input = crate::workspace::read_input(root, Path::new("rust-toolchain.toml"))?
        .ok_or("Expected an ordinary rust-toolchain.toml")?;
    let manifest: toml::Value = toml::from_slice(&input.bytes)?;
    Ok(manifest
        .get("toolchain")
        .and_then(|table| table.get("channel"))
        .and_then(toml::Value::as_str)
        .ok_or("Declare the SDK Rust toolchain channel")?
        .to_owned())
}

fn executable(environment: &Environment, name: &str) -> Result<PathBuf> {
    let paths = env::split_paths(
        environment
            .get("PATH")
            .ok_or("Select the SDK's pinned Rust tools on PATH")?,
    );
    for path in paths {
        let path = path.join(if cfg!(windows) {
            format!("{name}.exe")
        } else {
            name.to_owned()
        });
        if path.is_file() && path.is_absolute() {
            return Ok(path);
        }
    }
    Err(format!("Select the SDK's pinned {name} on PATH").into())
}

pub(super) fn canonical_local(path: &Path) -> Result<PathBuf> {
    let canonical = path.canonicalize()?;
    #[cfg(windows)]
    {
        let spelling = canonical.to_str().ok_or("Expected a UTF-8 local path")?;
        if let Some(path) = spelling.strip_prefix(r"\\?\") {
            if path.starts_with("UNC\\") {
                return Err("Git delivery requires a local path".into());
            }
            return Ok(PathBuf::from(path));
        }
    }
    Ok(canonical)
}

fn path_text(path: &Path) -> Result<String> {
    Ok(path
        .to_str()
        .ok_or("Expected a UTF-8 local path")?
        .to_owned())
}

fn client_environment(host: &Environment, work: &Path, windows: bool) -> Result<Environment> {
    const COMMON: &[&str] = &[
        "CFFIXED_USER_HOME",
        "COMSPEC",
        "DEVELOPER_DIR",
        "HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "NO_PROXY",
        "PATH",
        "PATHEXT",
        "RUSTUP_HOME",
        "SYSTEMROOT",
        "TZ",
        "WINDIR",
    ];
    const WINDOWS: &[&str] = &[
        "ALLUSERSPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_ARCHITEW6432",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "SYSTEMDRIVE",
        "USERPROFILE",
        "EXTERNAL_INCLUDE",
        "INCLUDE",
        "LIB",
        "LIBPATH",
        "UCRTVERSION",
        "UNIVERSALCRTSDKDIR",
        "VCINSTALLDIR",
        "VCTOOLSINSTALLDIR",
        "VCTOOLSVERSION",
        "VSCMD_ARG_HOST_ARCH",
        "VSCMD_ARG_TGT_ARCH",
        "VSCMD_VER",
        "VSLANG",
        "VSINSTALLDIR",
        "WINDOWSSDKDIR",
        "WINDOWSSDKLIBVERSION",
        "WINDOWSSDKVERSION",
    ];
    let mut environment: Environment = host
        .iter()
        .filter_map(|(key, value)| {
            let key = if windows {
                key.to_ascii_uppercase()
            } else {
                key.clone()
            };
            (COMMON.contains(&key.as_str()) || (windows && WINDOWS.contains(&key.as_str())))
                .then(|| (key, value.clone()))
        })
        .collect();
    environment
        .entry("PATH".into())
        .or_insert_with(|| "/usr/bin:/bin:/usr/sbin:/sbin".into());
    for (key, name) in [
        ("TMPDIR", "tmp"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
    ] {
        let path = work.join(name);
        fs::create_dir(&path)?;
        environment.insert(key.into(), path_text(&path)?);
    }
    if cfg!(windows) {
        for key in ["TEMP", "TMP"] {
            environment.insert(key.into(), environment["TMPDIR"].clone());
        }
    }
    environment.extend([
        (
            "GIT_CONFIG_GLOBAL".into(),
            path_text(&work.join("gitconfig"))?,
        ),
        ("GIT_CONFIG_NOSYSTEM".into(), "1".into()),
        ("GIT_TERMINAL_PROMPT".into(), "0".into()),
        ("GIT_ALLOW_PROTOCOL".into(), "file".into()),
        ("GIT_NO_REPLACE_OBJECTS".into(), "1".into()),
        ("GIT_NO_LAZY_FETCH".into(), "1".into()),
    ]);
    Ok(environment)
}

fn metadata_environment(host: &Environment, client: &Environment) -> Environment {
    let variables: BTreeSet<_> = include_str!("../../../git-repository-variables.txt")
        .lines()
        .collect();
    let mut environment = host.clone();
    environment.extend(
        client
            .iter()
            .filter(|(key, _)| !key.starts_with("GIT_") && key.as_str() != "XDG_CONFIG_HOME")
            .map(|(key, value)| (key.clone(), value.clone())),
    );
    environment.retain(|key, _| {
        let upper = key.to_ascii_uppercase();
        !variables.contains(upper.as_str())
            && !["TOKEN", "PASSWORD", "SECRET"]
                .iter()
                .any(|word| upper.contains(word))
            && !matches!(
                upper.as_str(),
                "SSH_AUTH_SOCK" | "GIT_ASKPASS" | "SSH_ASKPASS"
            )
    });
    environment.extend([
        ("CARGO_NET_OFFLINE".into(), "true".into()),
        ("GIT_TERMINAL_PROMPT".into(), "0".into()),
        (
            "GIT_CONFIG_GLOBAL".into(),
            if cfg!(windows) { "nul" } else { "/dev/null" }.into(),
        ),
        ("GIT_CONFIG_NOSYSTEM".into(), "1".into()),
    ]);
    environment
}

fn explicit_sources(
    root: &Path,
    arguments: &[String],
    repositories: &BTreeSet<String>,
) -> Result<BTreeMap<String, PathBuf>> {
    let error = "Supply each SDK Git source once as HTTPS_URL=PATH";
    let mut sources = BTreeMap::new();
    for argument in arguments {
        let (url, path) = argument.split_once('=').ok_or(error)?;
        if path.is_empty()
            || !repositories.contains(url)
            || sources.insert(url.to_owned(), root.join(path)).is_some()
        {
            return Err(error.into());
        }
    }
    if !sources.keys().eq(repositories.iter()) {
        return Err(error.into());
    }
    for path in sources.values_mut() {
        *path = canonical_local(path)?;
    }
    Ok(sources)
}

fn host_mirror(url: &str, work: &Path, host: &Environment) -> Result<PathBuf> {
    let config = PathBuf::from(
        host.get("GIT_CONFIG_GLOBAL")
            .ok_or("Supply a local Git mirror with --git-dependency-source")?,
    );
    if !config.is_absolute()
        || config
            .to_str()
            .is_none_or(|path| path.starts_with("//") || path.starts_with(r"\\"))
        || !config
            .symlink_metadata()
            .is_ok_and(|metadata| metadata.is_file() && !is_link(&metadata))
    {
        return Err("Supply a local Git mirror with --git-dependency-source".into());
    }
    let mut command = git_checkout::isolated_command(Path::new("git"), work);
    command.args(["config", "--file"]).arg(config).args([
        "--no-includes",
        "--null",
        "--name-only",
        "--fixed-value",
        "--get-regexp",
        "^url\\..*\\.insteadof$",
        url,
    ]);
    let output = command.output()?;
    let error = || format!("Expected one exact local Git mirror for {url}");
    let key = std::str::from_utf8(&output.stdout)?
        .strip_suffix('\0')
        .ok_or_else(error)?;
    if !output.status.success() || key.contains('\0') {
        return Err(error().into());
    }
    let uri = key
        .strip_prefix("url.")
        .and_then(|key| key.strip_suffix(".insteadof"))
        .ok_or_else(error)?;
    let path = local_file_uri(uri)?;
    if !path
        .symlink_metadata()
        .is_ok_and(|metadata| metadata.is_dir() && !is_link(&metadata))
    {
        return Err("The host Git mirror must be a local directory".into());
    }
    Ok(path)
}

pub(super) fn file_uri(path: &Path) -> Result<String> {
    let spelling = path_text(path)?.replace('\\', "/");
    // Verbatim drive paths are emitted by Windows canonicalize(). Git's
    // local file transport expects the ordinary drive spelling.
    let spelling = spelling.strip_prefix("//?/").unwrap_or(&spelling);
    if spelling.starts_with("//") || !path.is_absolute() {
        return Err("Expected a local file URI for the Rust consumer workspace".into());
    }
    let mut uri = String::from(if cfg!(windows) { "file:///" } else { "file://" });
    for byte in spelling.bytes() {
        if byte.is_ascii_alphanumeric() || b":/._~-".contains(&byte) {
            uri.push(char::from(byte));
        } else {
            uri.push_str(&format!("%{byte:02X}"));
        }
    }
    Ok(uri)
}

fn local_file_uri(uri: &str) -> Result<PathBuf> {
    let path = uri
        .strip_prefix("file:///")
        .ok_or("The host Git mirror must be a local directory")?;
    let mut bytes = Vec::new();
    let mut encoded = path.as_bytes().iter().copied();
    while let Some(byte) = encoded.next() {
        if byte == b'%' {
            let high = encoded
                .next()
                .and_then(|byte| char::from(byte).to_digit(16))
                .ok_or("Invalid file URI")?;
            let low = encoded
                .next()
                .and_then(|byte| char::from(byte).to_digit(16))
                .ok_or("Invalid file URI")?;
            bytes.push((high * 16 + low) as u8);
        } else {
            bytes.push(byte);
        }
    }
    let path = String::from_utf8(bytes)?;
    let path = if cfg!(windows) {
        path
    } else {
        format!("/{path}")
    };
    if path.starts_with("//") || path.starts_with("\\\\") || path.contains('\0') {
        return Err("The host Git mirror must be a local directory".into());
    }
    let path = PathBuf::from(path);
    if !path.is_absolute() {
        return Err("The host Git mirror must be a local directory".into());
    }
    Ok(path)
}

fn fixture(root: &Path, work: &Path) -> Result<()> {
    let mut source = root.to_owned();
    for part in ["fixtures", "consumers", "rust"] {
        source.push(part);
        if !source
            .symlink_metadata()
            .is_ok_and(|metadata| metadata.is_dir() && !is_link(&metadata))
        {
            return Err("Expected an ordinary Rust fixture directory".into());
        }
    }
    let client = work.join("client");
    fs::create_dir(&client)?;
    let manifest = fixture_header(&source)?;
    // Copy only the fixture-owned source tree, never its developer Cargo state.
    copy_fixture(&source.join("src"), &client.join("src"))?;
    fs::write(client.join("Cargo.toml"), manifest)?;
    Ok(())
}

fn fixture_header(fixture: &Path) -> Result<String> {
    const DEFAULT: &str = "[package]\nname = \"sdk-rust-consumer\"\nversion = \"0.0.0\"\nedition = \"2024\"\npublish = false\n\n[workspace]\n";
    let path = fixture.join("Cargo.toml.in");
    match path.symlink_metadata() {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(DEFAULT.into()),
        Ok(metadata) if metadata.is_file() && !is_link(&metadata) => (),
        _ => return Err("Expected an ordinary Rust fixture manifest template".into()),
    }
    let header = fs::read_to_string(path)?;
    let manifest: toml::Table = toml::from_str(&header)?;
    if manifest.keys().any(|key| {
        !matches!(
            key.as_str(),
            "package" | "workspace" | "features" | "bin" | "lib"
        )
    }) || !manifest
        .get("package")
        .and_then(toml::Value::as_table)
        .is_some_and(|package| !package.contains_key("workspace"))
        || !manifest
            .get("workspace")
            .and_then(toml::Value::as_table)
            .is_some_and(|workspace| workspace.keys().all(|key| key == "resolver"))
    {
        return Err("The Rust fixture template may declare its own package, workspace, features and targets; SDK Tooling generates all dependencies".into());
    }
    Ok(header)
}

fn copy_fixture(source: &Path, target: &Path) -> Result<()> {
    if !source
        .symlink_metadata()
        .is_ok_and(|metadata| metadata.is_dir() && !is_link(&metadata))
    {
        return Err("Expected an ordinary Rust fixture source directory".into());
    }
    fs::create_dir(target)?;
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        let metadata = entry.path().symlink_metadata()?;
        let destination = target.join(entry.file_name());
        if is_link(&metadata) {
            return Err("Rust fixture source must not contain links".into());
        }
        if metadata.is_dir() {
            copy_fixture(&entry.path(), &destination)?;
        } else if metadata.is_file() {
            fs::copy(entry.path(), destination)?;
        } else {
            return Err("Expected ordinary Rust fixture source files".into());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fixture_manifest_retains_features_and_rejects_dependency_overrides() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        assert!(fixture_header(root).unwrap().contains("sdk-rust-consumer"));
        let package = "[package]\nname = \"test\"\nversion = \"0.0.0\"\n";
        let workspace = "[workspace]\n";
        let template = root.join("Cargo.toml.in");
        let good = format!("{package}{workspace}[features]\npaint = []\n");
        fs::write(&template, &good).unwrap();
        assert_eq!(fixture_header(root).unwrap(), good);
        for invalid in [
            package.to_owned(),
            format!("{package}workspace = \"../developer\"\n{workspace}"),
            format!("{package}{workspace}members = [\"../developer\"]\n"),
            format!(
                "{package}{workspace}[dependencies]\nproducer = {{ path = \"../developer\" }}\n"
            ),
            format!("{package}{workspace}[dev-dependencies]\n"),
            format!("{package}{workspace}[build-dependencies]\n"),
            format!("{package}{workspace}[workspace.dependencies]\n"),
            format!("{package}{workspace}[patch.crates-io]\n"),
        ] {
            fs::write(&template, invalid).unwrap();
            assert!(fixture_header(root).is_err());
        }
    }

    #[test]
    fn each_explicit_source_requires_an_exact_unique_repository_url() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("file with = sign");
        fs::create_dir(&path).unwrap();
        let url = "https://example.org/team/library";
        let repositories = BTreeSet::from([url.to_owned()]);
        let good = format!("{url}={}", path.display());
        assert_eq!(
            explicit_sources(temp.path(), std::slice::from_ref(&good), &repositories).unwrap()[url],
            canonical_local(&path).unwrap()
        );
        for inputs in [
            vec![path.display().to_string()],
            vec![format!("other={}", path.display())],
            vec![good.clone(), good],
            vec![format!("{url}=")],
        ] {
            assert!(explicit_sources(temp.path(), &inputs, &repositories).is_err());
        }
    }

    #[test]
    fn host_delivery_reads_only_one_exact_local_file_rewrite() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        let path = root.join("repository with #? %");
        // Windows filenames cannot contain '?'. The URI contract still uses
        // encoded spaces, '#' and '%' on both platforms.
        let path = if cfg!(windows) {
            root.join("repository with # %")
        } else {
            path
        };
        fs::create_dir(&path).unwrap();
        let config = root.join("host.gitconfig");
        let uri = file_uri(&path).unwrap();
        let url = "https://example.org/team/library";
        let environment =
            BTreeMap::from([("GIT_CONFIG_GLOBAL".into(), path_text(&config).unwrap())]);
        let valid = format!("[url \"{uri}\"]\n  insteadOf = {url}\n");
        fs::write(&config, &valid).unwrap();
        assert_eq!(host_mirror(url, root, &environment).unwrap(), path);
        for invalid in [
            format!("[url \"{uri}\"]\n  insteadOf = {url}/descendant\n"),
            format!("{valid}{valid}"),
            format!("[url \"https://other.example.org/foo\"]\n  insteadOf = {url}\n"),
        ] {
            fs::write(&config, invalid).unwrap();
            assert!(host_mirror(url, root, &environment).is_err());
        }
    }
}
