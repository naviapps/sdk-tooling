use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use caseless::Caseless;
use rustix::fs::{Access, access};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;

const BUILD_ENV_DEFAULTS: &[&str] = &[
    "CARGO_BUILD_JOBS",
    "CARGO_HOME",
    "CARGO_MANIFEST_DIR",
    "CARGO_MANIFEST_PATH",
    "CARGO_NET_OFFLINE",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "RUST_LOG",
    "RUST_RECURSION_COUNT",
    "RUSTUP_AUTO_INSTALL",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "RUSTUP_TOOLCHAIN_SOURCE",
    "UV_OFFLINE",
];
const BUILD_ENV_PREFIXES: &[&str] = &[
    "AR_",
    "BINDGEN_",
    "CARGO_",
    "CC",
    "CFLAGS",
    "CMAKE_",
    "CODESIGN_",
    "CPPFLAGS",
    "CXX",
    "DISTCC_",
    "DYLD_",
    "HOST_",
    "LD_",
    "LDFLAGS",
    "PKG_CONFIG",
    "PYTHON",
    "RUST",
    "SDKROOT",
    "TARGET_",
    "UV_",
];
const BUILD_ENV_OVERRIDES: &[&str] = &[
    "AR",
    "AS",
    "BASH_ENV",
    "CARGO",
    "COMPILER_PATH",
    "CPATH",
    "C_INCLUDE_PATH",
    "CPLUS_INCLUDE_PATH",
    "ENV",
    "GCC_EXEC_PREFIX",
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_WORK_TREE",
    "LD",
    "LIBRARY_PATH",
    "LIPO",
    "MACOSX_DEPLOYMENT_TARGET",
    "NM",
    "OBJCFLAGS",
    "OBJCXXFLAGS",
    "RANLIB",
    "STRIP",
    "SOURCE_DATE_EPOCH",
    "TARGET",
    "ZERO_AR_DATE",
];
const TOOLS: &[&str] = &[
    "sh", "git", "python", "python3", "uvx", "rustc", "cargo", "cbindgen", "cc", "xcrun",
    "codesign",
];
const TARGETS: &[&str] = &["aarch64-apple-darwin", "x86_64-apple-darwin"];

type Environment = BTreeMap<String, String>;
type Identity = (PathBuf, u64, u64, u64, i64, i64);
type PathLookup = (BTreeSet<PathBuf>, BTreeMap<String, Vec<PathBuf>>);

fn unavailable() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "Cannot fingerprint the SDK producer",
    )
}

fn custom_build(environment: &Environment) -> bool {
    let jobs = environment
        .get("CARGO_BUILD_JOBS")
        .map_or("1", String::as_str);
    let jobs = jobs.strip_prefix('+').unwrap_or(jobs);
    jobs.is_empty()
        || !jobs.bytes().all(|byte| byte.is_ascii_digit())
        || !jobs.parse::<i32>().is_ok_and(|jobs| jobs > 0)
        || environment.keys().any(|name| {
            !BUILD_ENV_DEFAULTS.contains(&name.as_str())
                && !name.starts_with("CARGO_PKG_")
                && (BUILD_ENV_OVERRIDES.contains(&name.as_str())
                    || BUILD_ENV_PREFIXES
                        .iter()
                        .any(|prefix| name.starts_with(prefix)))
        })
}

fn tool_identity(path: &Path) -> io::Result<Identity> {
    let path = path.canonicalize()?;
    let metadata = path.metadata()?;
    if !metadata.is_file() {
        return Err(unavailable());
    }
    Ok((
        path,
        metadata.dev(),
        metadata.ino(),
        metadata.len(),
        metadata.mtime(),
        metadata.mtime_nsec(),
    ))
}

fn executable(path: &Path) -> bool {
    access(path, Access::EXEC_OK).is_ok() && path.is_file()
}

fn absolute_path(environment: &Environment) -> io::Result<impl Iterator<Item = PathBuf>> {
    let path = environment.get("PATH").ok_or_else(unavailable)?;
    if env::split_paths(path).any(|entry| !entry.is_absolute()) {
        return Err(unavailable());
    }
    Ok(env::split_paths(path))
}

fn path_tool(name: &str, environment: &Environment) -> io::Result<PathBuf> {
    absolute_path(environment)?
        .map(|directory| directory.join(name))
        .find(|candidate| executable(candidate))
        .ok_or_else(unavailable)
}

fn path_lookup(path: &str) -> io::Result<PathLookup> {
    // Disjoint directories can move without changing the selected commands.
    let mut directories = BTreeSet::new();
    let mut commands = BTreeMap::<_, Vec<_>>::new();
    for directory in env::split_paths(path) {
        if !directories.insert(directory.clone()) {
            continue;
        }
        let entries = match directory.read_dir() {
            Ok(entries) => entries,
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
                ) =>
            {
                continue;
            }
            Err(error) => return Err(error),
        };
        let mut names = BTreeSet::<String>::new();
        for entry in entries {
            let entry = entry?;
            if executable(&entry.path()) {
                let name = entry.file_name();
                names.insert(
                    name.to_str()
                        .ok_or_else(unavailable)?
                        .nfc()
                        .default_case_fold()
                        .collect(),
                );
            }
        }
        for name in names {
            commands.entry(name).or_default().push(directory.clone());
        }
    }
    Ok((directories, commands))
}

fn configured(
    root: &Path,
    cargo_home: &Path,
    config_home: &Path,
    config_dirs: &str,
) -> io::Result<bool> {
    let cargo = std::iter::once(cargo_home.to_path_buf())
        .chain(root.ancestors().map(|parent| parent.join(".cargo")));
    for directory in cargo {
        for name in ["config", "config.toml"] {
            if present(&directory.join(name))? {
                return Ok(true);
            }
        }
    }
    let config_dirs = if config_dirs.is_empty() {
        "/etc/xdg"
    } else {
        config_dirs
    };
    let uv = root
        .ancestors()
        .map(Path::to_path_buf)
        .chain(
            std::iter::once(config_home.to_path_buf())
                .chain(env::split_paths(config_dirs))
                .map(|directory| directory.join("uv")),
        )
        .chain(std::iter::once(PathBuf::from("/etc/uv")));
    for directory in uv {
        if present(&directory.join("uv.toml"))? {
            return Ok(true);
        }
    }
    for parent in root.ancestors() {
        let path = parent.join("pyproject.toml");
        if present(&path)? {
            let config: toml::Table =
                toml::from_str(&fs::read_to_string(path)?).map_err(io::Error::other)?;
            if config
                .get("tool")
                .and_then(|table| table.get("uv"))
                .is_some()
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

fn present(path: &Path) -> io::Result<bool> {
    match path.symlink_metadata() {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

fn absent_ok(path: &Path) -> io::Result<PathBuf> {
    match path.canonicalize() {
        Ok(path) => Ok(path),
        Err(error) if error.kind() == io::ErrorKind::NotFound && !present(path)? => {
            let parent = absent_ok(path.parent().ok_or_else(unavailable)?)?;
            Ok(parent.join(path.file_name().ok_or_else(unavailable)?))
        }
        Err(error) => Err(error),
    }
}

fn rust_runtime(sysroot: &Path) -> io::Result<Vec<Identity>> {
    if !sysroot.is_absolute() {
        return Err(unavailable());
    }
    let library = sysroot.join("lib");
    let mut files = Vec::new();
    for file in fs::read_dir(&library)? {
        let file = file?.path();
        if file
            .extension()
            .is_some_and(|extension| extension == "dylib")
        {
            files.push(file);
        }
    }
    for target in TARGETS {
        let directory = library.join("rustlib").join(target).join("lib");
        let mut entries = fs::read_dir(&directory)?;
        if !entries.any(|entry| {
            entry.is_ok_and(|file| {
                let name = file.file_name();
                name.as_encoded_bytes().starts_with(b"libstd")
                    && name.as_encoded_bytes().ends_with(b".rlib")
            })
        }) {
            return Err(unavailable());
        }
        let mut directories = vec![directory];
        while let Some(directory) = directories.pop() {
            for entry in directory.read_dir()? {
                let entry = entry?;
                let path = entry.path();
                if entry.file_type()?.is_dir() {
                    directories.push(path);
                } else if !path.is_dir() {
                    files.push(path);
                }
            }
        }
    }
    files.sort_unstable();
    files.iter().map(|file| tool_identity(file)).collect()
}

struct Producer<'a> {
    root: &'a Path,
    environment: &'a Environment,
}

impl Producer<'_> {
    fn probe(&self, command: &Path, arguments: &[&str]) -> io::Result<String> {
        let output = Command::new(command)
            .args(arguments)
            .current_dir(self.root)
            .env_clear()
            .envs(self.environment)
            .stderr(Stdio::null())
            .output()?;
        if !output.status.success() {
            return Err(unavailable());
        }
        String::from_utf8(output.stdout).map_err(io::Error::other)
    }

    fn probes<'a>(
        &self,
        commands: impl IntoIterator<Item = (&'a Path, &'a [&'a str])>,
    ) -> io::Result<Vec<String>> {
        std::thread::scope(|scope| {
            let running: Vec<_> = commands
                .into_iter()
                .map(|(command, arguments)| scope.spawn(move || self.probe(command, arguments)))
                .collect();
            running
                .into_iter()
                .map(|probe| {
                    probe
                        .join()
                        .map_err(|_| unavailable())?
                        .map(|output| output.trim().to_owned())
                })
                .collect()
        })
    }
}

fn base_revision(revision: &str) -> bool {
    matches!(revision.len(), 40 | 64)
        && revision
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn producer_environment(
    root: &Path,
    revision: &str,
    selected: &Environment,
    mise: &Path,
) -> io::Result<Environment> {
    let configuration = root.join("mise.toml");
    let base = Producer {
        root,
        environment: selected,
    };
    let git = path_tool("git", selected)?;
    let source = format!("{revision}:mise.toml");
    let results = base.probes([
        (git.as_path(), &["--no-optional-locks", "show", &source][..]),
        (mise, &["tasks", "info", "sdk-tooling", "--json"][..]),
        (
            mise,
            &["settings", "get", "unix_default_inline_shell_args"][..],
        ),
        (mise, &["env", "--json"][..]),
    ])?;
    let [committed, task, shell, effective] = results.as_slice() else {
        return Err(unavailable());
    };
    if fs::read_to_string(&configuration)?.trim() != committed || shell != "sh -o errexit -c" {
        return Err(unavailable());
    }
    let task: Value = serde_json::from_str(task)?;
    let parsed: toml::Table = toml::from_str(committed).map_err(io::Error::other)?;
    let command = parsed
        .get("tasks")
        .and_then(|tasks| tasks.get("sdk-tooling"))
        .and_then(|task| task.get("run"))
        .and_then(toml::Value::as_str)
        .ok_or_else(unavailable)?;
    if task["source"].as_str() != configuration.to_str()
        || task["config_sources"] != json!([configuration])
        || task["dir"].as_str() != root.to_str()
        || task["run"] != json!([command])
        || task["cache"]["enabled"] != false
        || [
            "depends",
            "depends_post",
            "daemons",
            "secrets",
            "wait_for",
            "env",
            "tools",
            "shell",
            "interactive",
            "raw",
            "file",
            "skip_if",
            "outputs",
            "sources",
        ]
        .iter()
        .any(|name| match &task[name] {
            Value::Null | Value::Bool(false) => false,
            Value::String(value) => !value.is_empty(),
            Value::Array(value) => !value.is_empty(),
            Value::Object(value) => !value.is_empty(),
            _ => true,
        })
    {
        return Err(unavailable());
    }
    let mut environment = selected.clone();
    environment.extend(serde_json::from_str::<Environment>(effective)?);
    if custom_build(&environment)
        || environment.get("RUSTUP_TOOLCHAIN") != selected.get("RUSTUP_TOOLCHAIN")
        || absolute_path(&environment)?.any(|entry| entry.starts_with(root))
    {
        return Err(unavailable());
    }
    // Mise's JSON output omits variables removed by configuration.
    if let Some(jobs) = environment.get("CARGO_BUILD_JOBS")
        && base.probe(
            mise,
            &["exec", "--", "/usr/bin/printenv", "CARGO_BUILD_JOBS"],
        )? != format!("{jobs}\n")
    {
        return Err(unavailable());
    }
    Ok(environment)
}

pub fn capture(
    root: &Path,
    revision: &str,
    producer: &str,
    product: Option<&str>,
    tooling: &BTreeMap<String, String>,
    products: &[(String, String)],
) -> io::Result<String> {
    let selected: Environment = env::vars_os()
        .map(|(key, value)| {
            Ok((
                key.into_string().map_err(|_| unavailable())?,
                value.into_string().map_err(|_| unavailable())?,
            ))
        })
        .collect::<io::Result<_>>()?;
    if !base_revision(revision) || !base_revision(producer) || custom_build(&selected) {
        return Err(unavailable());
    }

    let mise = path_tool("mise", &selected)?;
    let environment = producer_environment(root, revision, &selected, &mise)?;
    let home = Path::new(environment.get("HOME").ok_or_else(unavailable)?);
    let homes = [
        ("CARGO_HOME", ".cargo"),
        ("RUSTUP_HOME", ".rustup"),
        ("XDG_CONFIG_HOME", ".config"),
    ]
    .map(|(name, default)| {
        (
            name,
            environment
                .get(name)
                .map_or_else(|| home.join(default), PathBuf::from),
        )
    });
    let config_dirs = environment
        .get("XDG_CONFIG_DIRS")
        .map_or("", String::as_str);
    if !home.is_absolute()
        || homes.iter().any(|(_, path)| !path.is_absolute())
        || configured(root, &homes[0].1, &homes[2].1, config_dirs)?
    {
        return Err(unavailable());
    }

    let tools: BTreeMap<_, _> = TOOLS
        .iter()
        .map(|&name| Ok((name, path_tool(name, &environment)?)))
        .collect::<io::Result<_>>()?;
    let rustc = &tools["rustc"];
    let cargo = &tools["cargo"];
    if rustc.parent() != cargo.parent()
        || rustc.parent() != env::split_paths(&selected["PATH"]).next().as_deref()
    {
        return Err(unavailable());
    }
    let effective = Producer {
        root,
        environment: &environment,
    };
    let xcrun = tools["xcrun"].as_path();
    let versions = effective.probes([
        (Path::new("/usr/bin/sw_vers"), &["-buildVersion"][..]),
        (xcrun, &["xcodebuild", "-version"]),
        (xcrun, &["--sdk", "macosx", "--show-sdk-path"]),
        (xcrun, &["--sdk", "macosx", "--show-sdk-build-version"]),
        (xcrun, &["--find", "clang"]),
        (xcrun, &["--find", "ld"]),
        (xcrun, &["--find", "lipo"]),
        (xcrun, &["--find", "strip"]),
        (rustc, &["-vV"]),
        (cargo, &["-V"]),
        (&tools["cbindgen"], &["--version"]),
        (&tools["uvx"], &["--version"]),
        (&tools["python"], &["--version"]),
        (rustc, &["--print", "sysroot"]),
    ])?;
    let xcode: Vec<_> = versions[4..8]
        .iter()
        .map(|path| tool_identity(Path::new(path)))
        .collect::<io::Result<_>>()?;
    let inputs = json!({
        "schema": 4,
        "revision": revision,
        "producer": producer,
        "product": product,
        "products": products,
        "tooling": tooling,
        "cache": [
            hex::encode(Sha256::digest(include_bytes!("../sdk-macos-cache.rs"))),
            hex::encode(Sha256::digest(include_bytes!("key.rs"))),
            hex::encode(Sha256::digest(include_bytes!("storage.rs"))),
            hex::encode(Sha256::digest(include_bytes!("../../../Cargo.toml"))),
            hex::encode(Sha256::digest(include_bytes!("../../../../../Cargo.lock"))),
        ],
        "host": [env::consts::ARCH, &versions[0]],
        "xcode": &versions[1..4],
        "xcode_tools": xcode,
        "mise": tool_identity(&mise)?,
        "tools": tools.iter()
            .map(|(&name, path)| Ok((name, tool_identity(path)?)))
            .collect::<io::Result<BTreeMap<_, _>>>()?,
        "versions": &versions[8..13],
        "rust_runtime": rust_runtime(Path::new(&versions[13]))?,
        "home": home.canonicalize()?,
        "homes": homes.iter()
            .map(|(name, path)| Ok((*name, absent_ok(path)?)))
            .collect::<io::Result<BTreeMap<_, _>>>()?,
        "path": path_lookup(&environment["PATH"])?,
        "environment": ([
            "CARGO_BUILD_JOBS", "DEVELOPER_DIR", "DYLD_FALLBACK_LIBRARY_PATH",
            "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_DIRS",
        ].map(|name| (name, environment.get(name)))),
    });
    Ok(hex::encode(Sha256::digest(serde_json::to_vec(&inputs)?)))
}
