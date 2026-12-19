use crate::Result;
use std::net::Ipv6Addr;

/// Check the identity without rewriting the exact URL Cargo recorded in its lockfile.
pub fn require_remote_source(source: &str) -> Result<()> {
    if is_remote_source(source) {
        Ok(())
    } else {
        Err("Dependency source must be a credential-free remote identity".into())
    }
}

/// Apply the same literal HTTPS URL rules as the consumer's source_url check.
#[cfg(any(feature = "consumer-checks", test))]
pub(super) fn require_canonical_git_url(url: &str) -> Result<()> {
    let invalid = "Select a canonical HTTPS Git URL without credentials, query or fragment";
    let (authority, path) = url
        .strip_prefix("https://")
        .and_then(|rest| rest.split_once('/'))
        .ok_or(invalid)?;
    let (host, port) = authority
        .split_once(':')
        .map_or((authority, None), |(host, port)| (host, Some(port)));
    if host.len() > 253
        || !host.split('.').all(canonical_dns_label)
        || !port.is_none_or(|port| !port.starts_with('0') && port != "443" && valid_port(port))
        || !path.split('/').all(|part| {
            !matches!(part, "" | "." | "..")
                && !part.eq_ignore_ascii_case(".git")
                && part
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"._~-".contains(&byte))
        })
    {
        return Err(invalid.into());
    }
    Ok(())
}

#[cfg(any(feature = "consumer-checks", test))]
fn canonical_dns_label(label: &str) -> bool {
    let bytes = label.as_bytes();
    let alphanumeric = |byte: &u8| byte.is_ascii_lowercase() || byte.is_ascii_digit();
    bytes.len() <= 63
        && bytes.first().is_some_and(alphanumeric)
        && bytes.last().is_some_and(alphanumeric)
        && bytes.iter().all(|byte| alphanumeric(byte) || *byte == b'-')
}

fn is_remote_source(source: &str) -> bool {
    let Some((kind, url)) = source.split_once('+') else {
        return false;
    };
    let Some((scheme, rest)) = url.split_once("://") else {
        return false;
    };
    if !matches!(kind, "registry" | "sparse" | "git")
        || !matches!(scheme, "https" | "http" | "ssh")
        || url
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || c == '\\')
    {
        return false;
    }
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    let host = match authority.split_once('@') {
        Some((user, host)) if scheme == "ssh" && !user.is_empty() && !user.contains(':') => host,
        Some(_) => return false,
        None => authority,
    };
    if !host_without_credentials(host) {
        return false;
    }
    let query = rest.split('#').next().unwrap_or_default().split_once('?');
    query.is_none_or(|(_, query)| {
        let lower = query.to_ascii_lowercase();
        ["token", "password", "secret"]
            .iter()
            .all(|word| !lower.contains(word))
    })
}

fn host_without_credentials(authority: &str) -> bool {
    if let Some(ipv6) = authority.strip_prefix('[') {
        return ipv6.split_once(']').is_some_and(|(host, port)| {
            host.parse::<Ipv6Addr>().is_ok()
                && (port.is_empty() || port.strip_prefix(':').is_some_and(valid_port))
        });
    }
    let (host, port) = authority
        .split_once(':')
        .map_or((authority, None), |(host, port)| (host, Some(port)));
    !host.is_empty()
        && host
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b".-_".contains(&byte))
        && port.is_none_or(valid_port)
}

fn valid_port(port: &str) -> bool {
    port.bytes().all(|byte| byte.is_ascii_digit()) && port.parse::<u16>().is_ok()
}

#[cfg(test)]
mod tests {
    use super::require_canonical_git_url;

    #[test]
    fn requires_literal_https_source_urls() {
        for url in [
            "https://git.example.invalid/Owner/project.git",
            "https://git-lab.example.invalid:8443/Owner/foo_bar~2.git",
        ] {
            assert!(require_canonical_git_url(url).is_ok(), "{url}");
        }
        for url in [
            "ssh://git.example.invalid/a",
            "https://Git.example.invalid/a",
            "https://git..example.invalid/a",
            "https://git-.example.invalid/a",
            "https://git.example.invalid:443/a",
            "https://git.example.invalid:08443/a",
            "https://git.example.invalid:65536/a",
            "https://git.example.invalid/a//b",
            "https://git.example.invalid/a/../b",
            "https://git.example.invalid/a/.GiT",
            "https://git.example.invalid/a%2Fb",
            "https://git.example.invalid/a?rev=main",
            "https://git.example.invalid/a#main",
        ] {
            assert!(require_canonical_git_url(url).is_err(), "{url}");
        }
    }
}
