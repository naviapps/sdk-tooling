//! Verify native Cargo build evidence using the retained implementation.

#[path = "bin/sdk-cargo-build-receipt.rs"]
mod receipt;

pub use receipt::{
    Artifact, ArtifactTarget, BuildPackage, Package, Unit, completed_artifacts, main, record,
    record_request, verify_request,
};

/// The exact Rust source of the Cargo build evidence verifier.
#[cfg(feature = "source-bytes")]
pub const RECEIPT_SOURCE: &[u8] = include_bytes!("bin/sdk-cargo-build-receipt.rs");
