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
    capture_with_timeout(command, operation, input, TIMEOUT, None)
}

pub(super) fn capture_limited(command: Command, operation: &str, limit: u64) -> Result<Vec<u8>> {
    capture_with_timeout(command, operation, None, TIMEOUT, Some(limit))
}

#[cfg(feature = "consumer-checks")]
pub(super) fn capture_command_limited(
    command: &mut Command,
    operation: &str,
    limit: u64,
) -> Result<Vec<u8>> {
    capture_inner(command, operation, None, TIMEOUT, Some(limit))
}

fn capture_with_timeout(
    mut command: Command,
    operation: &str,
    input: Option<Vec<u8>>,
    timeout: Duration,
    limit: Option<u64>,
) -> Result<Vec<u8>> {
    capture_inner(&mut command, operation, input, timeout, limit)
}

fn capture_inner(
    command: &mut Command,
    operation: &str,
    input: Option<Vec<u8>>,
    timeout: Duration,
    limit: Option<u64>,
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
    // Cargo's two captured streams share the timeout, even after the child exits.
    let output = if status.success() || wait_for_stderr {
        receive
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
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
        )
        .unwrap_err();
        assert_eq!(
            error.to_string(),
            "Offline Cargo dependency inspection failed (Cargo metadata): timed out"
        );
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
}
