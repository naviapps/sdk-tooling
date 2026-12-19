use crate::{
    Result,
    inspection::{capture, capture_owned},
    is_link,
};
use std::{
    collections::BTreeMap,
    env,
    ffi::OsString,
    path::{Component, Path, PathBuf},
    process::{Command, Stdio},
};

#[cfg(windows)]
const NULL_DEVICE: &str = "nul";
#[cfg(not(windows))]
const NULL_DEVICE: &str = "/dev/null";

pub(super) type Environment = BTreeMap<OsString, OsString>;

pub(super) fn is_commit_id(revision: &str) -> bool {
    revision.len() == 40
        && revision
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

pub(super) fn checkout_root(crate_dir: &Path, revision: &str) -> Result<PathBuf> {
    checkout_root_in_environment(crate_dir, revision, Path::new("git"), None)
}

#[cfg(feature = "consumer-checks")]
pub(super) fn checkout_root_with_git(
    crate_dir: &Path,
    revision: &str,
    git: &Path,
) -> Result<PathBuf> {
    checkout_root_in_environment(crate_dir, revision, git, None)
}

pub(super) fn checkout_root_in_environment(
    crate_dir: &Path,
    revision: &str,
    git: &Path,
    environment: Option<&Environment>,
) -> Result<PathBuf> {
    if !is_commit_id(revision) {
        return Err("Git dependency requires a full immutable commit SHA".into());
    }
    let mismatch = "Git dependency differs from its locked revision";
    let output = inspect_with_input(
        crate_dir,
        "Git checkout identity",
        &["rev-parse", "--show-toplevel", "--verify", "HEAD^{commit}"],
        None,
        git,
        environment,
    )?;
    let (location, head) = std::str::from_utf8(&output)
        .map_err(|_| mismatch)?
        .trim_end_matches(['\r', '\n'])
        .rsplit_once('\n')
        .ok_or(mismatch)?;
    let reported_root = Path::new(location.strip_suffix('\r').unwrap_or(location));
    if head != revision
        || !reported_root.is_absolute()
        || !crate_dir.is_absolute()
        || crate_dir
            .components()
            .any(|part| part == Component::ParentDir)
    {
        return Err(mismatch.into());
    }

    let canonical_root = reported_root.canonicalize().map_err(|_| mismatch)?;
    let canonical_crate = crate_dir.canonicalize().map_err(|_| mismatch)?;
    let relative = canonical_crate
        .strip_prefix(&canonical_root)
        .map_err(|_| mismatch)?;
    let mut directories = crate_dir.ancestors();
    for _ in relative.components() {
        ordinary_directory(directories.next().ok_or(mismatch)?)?;
    }
    let root = directories.next().ok_or(mismatch)?;
    // The Git directory and its crate must be ordinary, while a parent of the
    // checkout may be reached through an alias, such as /var on macOS.
    ordinary_directory(root)?;
    if root != reported_root && root.canonicalize().map_err(|_| mismatch)? != canonical_root {
        return Err(mismatch.into());
    }
    // Keep an ordinary path for remap arguments. If only the Windows casing
    // differs, use Cargo's spelling so callers can strip the prefix from its paths.
    Ok(if root == reported_root {
        reported_root
    } else {
        root
    }
    .to_path_buf())
}

fn ordinary_directory(path: &Path) -> Result<()> {
    let ordinary = path
        .symlink_metadata()
        .is_ok_and(|metadata| metadata.is_dir() && !is_link(&metadata));
    if !ordinary {
        return Err("Git dependency differs from its locked revision".into());
    }
    Ok(())
}

pub(super) fn check_clean(root: &Path) -> Result<()> {
    check_clean_in_environment(root, None)
}

pub(super) fn check_clean_in_environment(
    root: &Path,
    environment: Option<&Environment>,
) -> Result<()> {
    let status = inspect_with_input(
        root,
        "Git worktree status",
        &["status", "--porcelain=v1", "--untracked-files=all", "-z"],
        None,
        Path::new("git"),
        environment,
    )?;
    if status
        .split(|byte| *byte == 0)
        .any(|entry| !entry.is_empty() && entry != b"?? .cargo-ok")
    {
        return Err("Git dependency must be clean, including untracked files".into());
    }
    Ok(())
}

pub(super) fn tree(
    root: &Path,
    revision: &str,
    paths: &[&str],
    environment: Option<&Environment>,
) -> Result<Vec<u8>> {
    let mut arguments = vec![
        "--literal-pathspecs",
        "ls-tree",
        "-rz",
        "--full-tree",
        revision,
    ];
    if !paths.is_empty() {
        arguments.push("--");
        arguments.extend_from_slice(paths);
    }
    inspect_with_input(
        root,
        "Git source tree",
        &arguments,
        None,
        Path::new("git"),
        environment,
    )
}

pub(super) fn top_level_tree(root: &Path, tree: &str) -> Result<Vec<u8>> {
    inspect(
        root,
        "Git workspace notices",
        &["ls-tree", "-z", "--full-tree", tree],
    )
}

pub(super) fn notice_tree(root: &Path, revision: &str, directory: &str) -> Result<Vec<u8>> {
    inspect(
        root,
        "Git inherited notice tree",
        &[
            "--literal-pathspecs",
            "ls-tree",
            "-rtz",
            "--full-tree",
            revision,
            "--",
            directory,
        ],
    )
}

pub(super) fn cat_notice_blobs(root: &Path, input: Vec<u8>) -> Result<Vec<u8>> {
    inspect_with_input(
        root,
        "Git inherited notice bytes",
        &["cat-file", "--batch"],
        Some(input),
        Path::new("git"),
        None,
    )
}

fn inspect(root: &Path, operation: &str, arguments: &[&str]) -> Result<Vec<u8>> {
    inspect_with_input(root, operation, arguments, None, Path::new("git"), None)
}

fn inspect_with_input(
    root: &Path,
    operation: &str,
    arguments: &[&str],
    input: Option<Vec<u8>>,
    git: &Path,
    environment: Option<&Environment>,
) -> Result<Vec<u8>> {
    let mut command = isolated_command_in_environment(git, root, environment);
    command.args(arguments);
    if environment.is_some() {
        capture_owned(command, operation, input)
    } else {
        capture(command, operation, input)
    }
}

pub(super) fn isolated_command(git: &Path, root: &Path) -> Command {
    isolated_command_in_environment(git, root, None)
}

fn isolated_command_in_environment(
    git: &Path,
    root: &Path,
    environment: Option<&Environment>,
) -> Command {
    let mut command = Command::new(git);
    if let Some(environment) = environment {
        command
            .env_clear()
            .envs(environment.iter().filter(|(name, _)| {
                !name
                    .to_string_lossy()
                    .to_ascii_uppercase()
                    .starts_with("GIT_")
            }));
    } else {
        for (name, _) in env::vars_os() {
            if name
                .to_string_lossy()
                .to_ascii_uppercase()
                .starts_with("GIT_")
            {
                command.env_remove(name);
            }
        }
    }
    command
        .current_dir(root)
        .arg("-c")
        .arg(format!("core.hooksPath={NULL_DEVICE}"))
        .args(["-c", "core.fsmonitor=false", "-c", "core.longpaths=true"])
        .stderr(Stdio::null());
    command.envs([
        ("GIT_ALLOW_PROTOCOL", ""),
        ("GIT_CONFIG_GLOBAL", NULL_DEVICE),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_NO_LAZY_FETCH", "1"),
        ("GIT_NO_REPLACE_OBJECTS", "1"),
        ("GIT_OPTIONAL_LOCKS", "0"),
        ("GIT_TERMINAL_PROMPT", "0"),
    ]);
    command
}

#[cfg(feature = "consumer-checks")]
pub(super) fn strict_checkout_revision(root: &Path, git: &Path) -> Result<String> {
    let mut command = isolated_command(git, root);
    command.args([
        "status",
        "--porcelain=v2",
        "--branch",
        "--no-ahead-behind",
        "--untracked-files=all",
        "-z",
        "--",
    ]);
    let raw =
        crate::inspection::capture_limited(command, "Windows source checkout", 2 * 1024 * 1024)?;
    let mut revision = None;
    for record in raw
        .split(|byte| *byte == 0)
        .filter(|record| !record.is_empty())
    {
        if let Some(value) = record.strip_prefix(b"# branch.oid ") {
            revision = Some(std::str::from_utf8(value)?.to_owned());
        } else if !record.starts_with(b"# ") {
            return Err("Windows x64 acceptance requires a clean committed checkout".into());
        }
    }
    revision.ok_or_else(|| "Windows x64 acceptance requires a clean committed checkout".into())
}

#[cfg(feature = "consumer-checks")]
pub(super) fn verify_strict_checkout(root: &Path, commit: &str, git: &Path) -> Result<()> {
    let mut command = isolated_command(git, root);
    command.args(["rev-parse", "--show-toplevel"]);
    let location = capture(command, "Windows source root", None)?;
    let location = Path::new(std::str::from_utf8(&location)?.trim_end_matches(['\r', '\n']));
    if dunce::canonicalize(location)? != root || strict_checkout_revision(root, git)? != commit {
        return Err("The SDK checkout differs from its accepted revision".into());
    }
    Ok(())
}
