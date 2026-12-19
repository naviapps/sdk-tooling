//! Shared top-level schema of an SDK Tooling manifest.

pub(crate) const MANIFEST: &str = "sdk-tooling.toml";

pub(crate) fn parse(text: &str) -> Result<toml::Table, String> {
    let document: toml::Table = text
        .parse::<toml::Table>()
        .map_err(|error| error.to_string())?;
    let mut unknown: Vec<_> = document
        .keys()
        .filter(|name| !matches!(name.as_str(), "tooling" | "checks" | "distribution"))
        .map(String::as_str)
        .collect();
    unknown.sort_unstable();
    if !unknown.is_empty() {
        return Err(format!(
            "Unknown {MANIFEST} section: {}",
            unknown.join(", ")
        ));
    }
    Ok(document)
}
