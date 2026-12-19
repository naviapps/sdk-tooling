//! Verify native Cargo build evidence using the retained standalone implementation.

#[path = "bin/sdk-cargo-build-receipt.rs"]
mod receipt;

pub use receipt::{main, record_request, verify_request};

/// The exact Rust source of the dependency-free standalone verifier.
#[cfg(feature = "source-bytes")]
pub const RECEIPT_SOURCE: &[u8] = include_bytes!("bin/sdk-cargo-build-receipt.rs");
