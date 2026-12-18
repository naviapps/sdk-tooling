#[cfg(any(target_os = "macos", target_os = "linux"))]
#[path = "sdk-macos-cache/key.rs"]
mod key;
#[cfg(any(target_os = "macos", target_os = "linux"))]
#[path = "sdk-macos-cache/storage.rs"]
mod storage;

#[cfg(any(target_os = "macos", target_os = "linux"))]
fn main() -> std::process::ExitCode {
    use std::io;
    use std::path::PathBuf;
    use std::process::ExitCode;

    use serde::Deserialize;
    use serde_json::json;

    #[derive(Deserialize)]
    struct Request {
        checkout: PathBuf,
        directory: PathBuf,
        package: String,
        products: Vec<(String, String)>,
        revision: String,
        producer: String,
        product: Option<String>,
        tooling: std::collections::BTreeMap<String, String>,
        expected_key: Option<String>,
    }

    fn run() -> Result<(), Box<dyn std::error::Error>> {
        let request: Request = serde_json::from_reader(io::stdin().lock())?;
        let checkout = request.checkout.canonicalize()?;
        let slot = storage::Slot::new(&request.directory, &checkout, &request.package)?;
        let artifacts = checkout.join("Artifacts");
        let fingerprint = key::capture(
            &checkout,
            &request.revision,
            &request.producer,
            request.product.as_deref(),
            &request.tooling,
            &request.products,
        )?;
        if let Some(expected) = request.expected_key {
            if expected == fingerprint {
                slot.publish(&fingerprint, &artifacts, &request.products)?;
            }
        } else {
            let installed = slot.restore(&fingerprint, &artifacts, &request.products);
            serde_json::to_writer(
                io::stdout().lock(),
                &json!({"key": fingerprint, "installed": installed}),
            )?;
        }
        Ok(())
    }

    match run() {
        Ok(()) => ExitCode::SUCCESS,
        // The cache is optional. The producer's own diagnostics govern preparation.
        Err(_) => ExitCode::FAILURE,
    }
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn main() -> std::process::ExitCode {
    std::process::ExitCode::FAILURE
}
