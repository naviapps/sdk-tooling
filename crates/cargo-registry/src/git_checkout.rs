use crate::{Result, is_link};
use std::{
    env,
    io::{Read as _, Write as _},
    path::{Component, Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

#[cfg(windows)]
const NULL_DEVICE: &str = "nul";
#[cfg(not(windows))]
const NULL_DEVICE: &str = "/dev/null";
const TIMEOUT: Duration = Duration::from_secs(120);

pub(super) fn is_commit_id(revision: &str) -> bool {
    revision.len() == 40
        && revision
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

pub(super) fn checkout_root(crate_dir: &Path, revision: &str) -> Result<PathBuf> {
    checkout_root_with_git(crate_dir, revision, Path::new("git"))
}

pub(super) fn checkout_root_with_git(
    crate_dir: &Path,
    revision: &str,
    git: &Path,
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
    let status = inspect(
        root,
        "Git worktree status",
        &["status", "--porcelain=v1", "--untracked-files=all", "-z"],
    )?;
    if status
        .split(|byte| *byte == 0)
        .any(|entry| !entry.is_empty() && entry != b"?? .cargo-ok")
    {
        return Err("Git dependency must be clean, including untracked files".into());
    }
    Ok(())
}

pub(super) fn tree(root: &Path, revision: &str, paths: &[&str]) -> Result<Vec<u8>> {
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
    inspect(root, "Git source tree", &arguments)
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
    )
}

fn inspect(root: &Path, operation: &str, arguments: &[&str]) -> Result<Vec<u8>> {
    inspect_with_input(root, operation, arguments, None, Path::new("git"))
}

fn inspect_with_input(
    root: &Path,
    operation: &str,
    arguments: &[&str],
    input: Option<Vec<u8>>,
    git: &Path,
) -> Result<Vec<u8>> {
    let failed =
        |reason| format!("Offline Cargo dependency inspection failed ({operation}): {reason}");
    let communication = "could not start or communicate with the subprocess";
    let mut command = Command::new(git);
    command
        .current_dir(root)
        .arg("-c")
        .arg(format!("core.hooksPath={NULL_DEVICE}"))
        .args(["-c", "core.fsmonitor=false", "-c", "core.longpaths=true"])
        .args(arguments)
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    for (name, _) in env::vars_os() {
        if name
            .to_string_lossy()
            .to_ascii_uppercase()
            .starts_with("GIT_")
        {
            command.env_remove(name);
        }
    }
    command.envs([
        ("GIT_ALLOW_PROTOCOL", ""),
        ("GIT_CONFIG_GLOBAL", NULL_DEVICE),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_NO_LAZY_FETCH", "1"),
        ("GIT_NO_REPLACE_OBJECTS", "1"),
        ("GIT_OPTIONAL_LOCKS", "0"),
        ("GIT_TERMINAL_PROMPT", "0"),
    ]);
    let mut child = command.spawn().map_err(|_| failed(communication))?;
    let mut stdout = child.stdout.take().expect("Git stdout is piped");
    let writer = input.map(|input| {
        let mut stdin = child.stdin.take().expect("Git stdin is piped");
        thread::spawn(move || stdin.write_all(&input))
    });
    // Drain output while Git reads any input and the caller waits for it to exit.
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let output = stdout.read_to_end(&mut bytes).and_then(|_| {
            if let Some(writer) = writer {
                writer
                    .join()
                    .map_err(|_| std::io::Error::other("Git input writer panicked"))??;
            }
            Ok(bytes)
        });
        let _ = send.send(output);
    });
    let deadline = Instant::now() + TIMEOUT;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(10)),
            outcome => {
                let _ = child.kill();
                let _ = child.wait();
                let reason = if outcome.is_err() {
                    communication
                } else {
                    "timed out"
                };
                return Err(failed(reason).into());
            }
        }
    };
    if !status.success() {
        if let Some(code) = status.code() {
            return Err(failed(&format!("exited with status {code}")).into());
        }
        return Err(failed("subprocess failed").into());
    }
    receive
        .recv_timeout(deadline.saturating_duration_since(Instant::now()))
        .map_err(|error| {
            failed(match error {
                mpsc::RecvTimeoutError::Timeout => "timed out",
                mpsc::RecvTimeoutError::Disconnected => communication,
            })
        })?
        .map_err(|_| failed(communication).into())
}
