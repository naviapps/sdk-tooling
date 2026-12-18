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
