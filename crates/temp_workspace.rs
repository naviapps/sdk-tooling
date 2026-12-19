//! Remove a completed temporary workspace, including Windows lock recovery.

use std::io;

pub(crate) fn close(work: tempfile::TempDir) -> io::Result<()> {
    #[cfg(not(windows))]
    return work.close();
    #[cfg(windows)]
    {
        // Windows can briefly keep executable file handles after a fixture exits.
        let path = work.keep();
        let mut result = std::fs::remove_dir_all(&path);
        for delay in [100, 200, 400, 800, 1600, 3200, 6400, 12800] {
            if !result
                .as_ref()
                .is_err_and(|error| matches!(error.raw_os_error(), Some(5 | 32 | 33 | 145)))
            {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(delay));
            result = std::fs::remove_dir_all(&path);
        }
        match result {
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            result => result,
        }
    }
}
