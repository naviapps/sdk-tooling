use crate::Result;
use std::{
    io::{self, Read as _, Write as _},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const TIMEOUT: Duration = Duration::from_secs(120);

pub(super) fn capture(
    command: Command,
    operation: &str,
    input: Option<Vec<u8>>,
) -> Result<Vec<u8>> {
    capture_with_timeout(command, operation, input, TIMEOUT, None, false)
}

pub(super) fn capture_owned(
    command: Command,
    operation: &str,
    input: Option<Vec<u8>>,
) -> Result<Vec<u8>> {
    capture_with_timeout(command, operation, input, TIMEOUT, None, true)
}

pub(super) fn capture_limited(command: Command, operation: &str, limit: u64) -> Result<Vec<u8>> {
    capture_with_timeout(command, operation, None, TIMEOUT, Some(limit), true)
}

#[cfg(feature = "consumer-checks")]
pub(super) fn capture_command_limited(
    command: &mut Command,
    operation: &str,
    limit: u64,
) -> Result<Vec<u8>> {
    capture_inner(command, operation, None, TIMEOUT, Some(limit), false)
}

fn capture_with_timeout(
    mut command: Command,
    operation: &str,
    input: Option<Vec<u8>>,
    timeout: Duration,
    limit: Option<u64>,
    own_group: bool,
) -> Result<Vec<u8>> {
    capture_inner(&mut command, operation, input, timeout, limit, own_group)
}

fn capture_inner(
    command: &mut Command,
    operation: &str,
    input: Option<Vec<u8>>,
    timeout: Duration,
    limit: Option<u64>,
    own_group: bool,
) -> Result<Vec<u8>> {
    let failed =
        |reason| format!("Offline Cargo dependency inspection failed ({operation}): {reason}");
    let communication = "could not start or communicate with the subprocess";
    command
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped());
    #[cfg(unix)]
    if own_group {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    let own_group = own_group && cfg!(unix);
    let mut child = command.spawn().map_err(|_| failed(communication))?;
    let mut stdout = child.stdout.take().expect("inspection stdout is piped");
    let writer = input.map(|input| {
        let mut stdin = child.stdin.take().expect("inspection stdin is piped");
        thread::spawn(move || stdin.write_all(&input))
    });
    let stderr = child
        .stderr
        .take()
        .map(|mut stderr| thread::spawn(move || io::copy(&mut stderr, &mut io::sink())));
    let wait_for_stderr = stderr.is_some();
    // Drain output while the child reads any input and the caller waits for it to exit.
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let read = match limit {
            Some(limit) => stdout.by_ref().take(limit + 1).read_to_end(&mut bytes),
            None => stdout.read_to_end(&mut bytes),
        };
        drop(stdout);
        let output = read.and_then(|_| {
            if limit.is_some_and(|limit| bytes.len() as u64 > limit) {
                return Err(io::ErrorKind::FileTooLarge.into());
            }
            if let Some(writer) = writer {
                writer
                    .join()
                    .map_err(|_| io::Error::other("inspection input writer panicked"))??;
            }
            if let Some(stderr) = stderr {
                stderr
                    .join()
                    .map_err(|_| io::Error::other("inspection stderr reader panicked"))??;
            }
            Ok(bytes)
        });
        let _ = send.send(output);
    });
    let deadline = Instant::now() + timeout;
    let terminate = |child: &mut std::process::Child| {
        #[cfg(unix)]
        if own_group {
            // SAFETY: The child owns this process group and has not been reaped.
            unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
        }
        let _ = child.kill();
        let _ = child.wait();
    };
    // Keep the owned group leader unreaped until its streams close. A child
    // can exit while a descendant still owns one of its pipe descriptors.
    let received = if own_group {
        match receive.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
            Ok(Err(error)) if error.kind() == io::ErrorKind::FileTooLarge => {
                terminate(&mut child);
                return Err(failed("output limit exceeded").into());
            }
            Ok(result) => Some(result),
            Err(error) => {
                terminate(&mut child);
                return Err(failed(match error {
                    mpsc::RecvTimeoutError::Timeout => "timed out",
                    mpsc::RecvTimeoutError::Disconnected => communication,
                })
                .into());
            }
        }
    } else {
        None
    };
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(10)),
            outcome => {
                terminate(&mut child);
                let reason = if outcome.is_err() {
                    communication
                } else {
                    "timed out"
                };
                return Err(failed(reason).into());
            }
        }
    };
    // Cargo's two captured streams share the timeout, even after the child exits.
    let output = if status.success() || wait_for_stderr {
        received
            .map(Ok)
            .unwrap_or_else(|| {
                receive.recv_timeout(deadline.saturating_duration_since(Instant::now()))
            })
            .map_err(|error| {
                failed(match error {
                    mpsc::RecvTimeoutError::Timeout => "timed out",
                    mpsc::RecvTimeoutError::Disconnected => communication,
                })
            })?
            .map_err(|error| {
                failed(match error.kind() {
                    io::ErrorKind::FileTooLarge => "output limit exceeded",
                    _ => communication,
                })
            })?
    } else {
        Vec::new()
    };
    if status.success() {
        Ok(output)
    } else if let Some(code) = status.code() {
        Err(failed(&format!("exited with status {code}")).into())
    } else {
        Err(failed("subprocess failed").into())
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn failed_child_with_descendant_holding_stderr_is_classified_as_timed_out() {
        let mut command = Command::new("sh");
        command
            .args(["-c", "sleep 1 >/dev/null & exit 9"])
            .stderr(Stdio::piped());
        let error = capture_with_timeout(
            command,
            "Cargo metadata",
            None,
            Duration::from_millis(150),
            None,
            false,
        )
        .unwrap_err();
        assert_eq!(
            error.to_string(),
            "Offline Cargo dependency inspection failed (Cargo metadata): timed out"
        );
    }

    #[test]
    fn owned_group_is_terminated_when_a_descendant_keeps_a_pipe_open() {
        let directory = tempfile::tempdir().unwrap();
        let sentinel = directory.path().join("late-write");
        let mut command = Command::new("sh");
        command
            .args(["-c", "(sleep 1; touch \"$1\") >&2 & exit 9", "fixture"])
            .arg(&sentinel)
            .stderr(Stdio::piped());
        let error = capture_with_timeout(
            command,
            "Git inspection",
            None,
            Duration::from_millis(100),
            None,
            true,
        )
        .unwrap_err();
        assert!(error.to_string().ends_with("timed out"));
        thread::sleep(Duration::from_millis(1100));
        assert!(!sentinel.exists());
    }

    #[test]
    fn rejects_metadata_larger_than_the_output_limit() {
        let mut command = Command::new("sh");
        command
            .args(["-c", "printf '%s' 12345"])
            .stderr(Stdio::piped());
        let error = capture_limited(command, "Cargo metadata", 4).unwrap_err();
        assert_eq!(
            error.to_string(),
            "Offline Cargo dependency inspection failed (Cargo metadata): output limit exceeded"
        );
    }

    #[test]
    fn oversized_metadata_terminates_its_running_process_group() {
        let directory = tempfile::tempdir().unwrap();
        let sentinel = directory.path().join("late-write");
        let mut command = Command::new("sh");
        command
            .args([
                "-c",
                "(sleep 1; touch \"$1\") >&2 & printf '%s' 12345; sleep 5",
                "fixture",
            ])
            .arg(&sentinel)
            .stderr(Stdio::piped());
        let error = capture_with_timeout(
            command,
            "Cargo metadata",
            None,
            Duration::from_millis(100),
            Some(4),
            true,
        )
        .unwrap_err();
        assert!(error.to_string().ends_with("output limit exceeded"));
        thread::sleep(Duration::from_millis(1100));
        assert!(!sentinel.exists());
    }
}
