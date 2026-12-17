use super::matches_version;

#[test]
fn version_output_contains_the_complete_declared_version() {
    assert!(matches_version("ruff 0.17.6", "0.17.6"));
    assert!(matches_version("ShellCheck\nversion: 0.11.0", "0.11.0"));
    assert!(matches_version(
        "cargo-machete v0.9.1-beta.2 (abcdef)",
        "0.9.1-beta.2"
    ));
    assert!(!matches_version("ruff 0.17.60", "0.17.6"));
    assert!(!matches_version("ruff 10.17.6", "0.17.6"));
    assert!(!matches_version("ruff 0.17.6.1", "0.17.6"));
    assert!(!matches_version("ruff 0.17.6", ""));
}
