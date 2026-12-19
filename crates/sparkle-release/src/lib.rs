//! Validate Sparkle appcasts, release builds and artifacts.

use base64::{Engine, engine::general_purpose::STANDARD};
use ed25519_dalek::{Signature, StreamVerifier, VerifyingKey};
use roxmltree::{Document, Node};
use sha2::{Digest, Sha256};
use std::{
    borrow::Cow,
    cmp::Ordering,
    fmt::{self, Write as _},
    io::{self, Read},
};

pub const MAXIMUM_APPCAST_BYTES: usize = 1024 * 1024;
const MAXIMUM_BUILD_DIGITS: usize = 4300;
const SPARKLE: &str = "http://www.andymatuschak.org/xml-namespaces/sparkle";

#[derive(Debug)]
pub struct Enclosure {
    build: String,
    length: u64,
    signature: String,
}

impl Enclosure {
    /// Read one release from an appcast and bind it to the expected version and URL.
    pub fn parse(bytes: &[u8], version: &str, artifact_url: &str) -> Result<Self, String> {
        const MALFORMED: &str = "Malformed appcast XML";
        if bytes.len() > MAXIMUM_APPCAST_BYTES {
            return Err("Appcast exceeds the size limit".into());
        }
        let xml = decode_xml(bytes, false).ok_or(MALFORMED)?;
        let xml = xml.strip_prefix('\u{feff}').unwrap_or(&xml);
        if xml.contains("<!DOCTYPE") {
            return Err("Appcast must not contain a document type declaration".into());
        }
        let document = Document::parse(xml).map_err(|_| MALFORMED)?;
        let rss = document.root_element();
        let channel = only_child(rss, |node| plain_tag(node, "channel"))
            .filter(|_| plain_tag(&rss, "rss"))
            .ok_or("Appcast must contain one RSS channel")?;
        let item = only_child(channel, |node| plain_tag(node, "item"))
            .ok_or("Appcast must contain one release item")?;
        if version.is_empty()
            || release_text(item, "shortVersionString").as_deref() != Some(version)
        {
            return Err(format!("Appcast marketing version must match {version}"));
        }
        let build = release_text(item, "version")
            .filter(|text| text.len() <= MAXIMUM_BUILD_DIGITS && positive_decimal(text))
            .ok_or("Appcast must contain one numeric Sparkle build number")?;
        let enclosure = only_child(item, |node| plain_tag(node, "enclosure"))
            .filter(|node| !artifact_url.is_empty() && node.attribute("url") == Some(artifact_url))
            .ok_or("Appcast enclosure must match the expected artifact URL")?;
        let length = enclosure
            .attribute("length")
            .filter(|text| positive_decimal(text))
            .and_then(|text| text.parse().ok())
            .ok_or("Appcast must declare a positive artifact length")?;
        let signature = enclosure
            .attribute((SPARKLE, "edSignature"))
            .filter(|text| !text.is_empty() && text.trim() == *text)
            .ok_or(
                "Appcast must include Sparkle signature metadata without surrounding whitespace",
            )?
            .to_owned();
        Ok(Self {
            build,
            length,
            signature,
        })
    }

    pub fn build(&self) -> &str {
        &self.build
    }

    pub fn length(&self) -> u64 {
        self.length
    }

    pub fn signature(&self) -> &str {
        &self.signature
    }

    /// Return the artifact's SHA-256 after checking the length and any supplied
    /// SHA-256 digest or trusted Ed25519 public key.
    ///
    /// Reads to EOF. Use `Read::take` to impose an input limit.
    pub fn verify_artifact(
        &self,
        artifact: impl Read,
        expected_sha256: Option<&str>,
        trusted_public_key: Option<&str>,
    ) -> Result<[u8; 32], ArtifactError> {
        let mut verifier = trusted_public_key
            .map(|key| signature_verifier(key, &self.signature))
            .transpose()?
            .flatten();
        let digest = check_artifact(artifact, expected_sha256, self.length, |chunk| {
            if let Some(verifier) = &mut verifier {
                verifier.update(chunk);
            }
        })?;
        if trusted_public_key.is_some()
            && verifier
                .and_then(|verifier| verifier.finalize_and_verify().ok())
                .is_none()
        {
            return Err(ArtifactError::SignatureMismatch);
        }
        Ok(digest)
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum BuildAdvanceError {
    InvalidCurrentBuild,
    InvalidPublishedFeed,
    NotNewer { published: String },
}

impl fmt::Display for BuildAdvanceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidCurrentBuild => f.write_str("Invalid current Sparkle build number"),
            Self::InvalidPublishedFeed => f.write_str("Could not read published Sparkle builds"),
            Self::NotNewer { published } => write!(f, "Build must be newer than {published}"),
        }
    }
}

impl std::error::Error for BuildAdvanceError {}

/// Compare a candidate build against every release in a bounded published feed.
/// Historical feeds may carry a version on the enclosure and use UTF-16 XML.
pub fn verify_build_advance(current: &str, feed: impl Read) -> Result<(), BuildAdvanceError> {
    use BuildAdvanceError::{InvalidCurrentBuild, InvalidPublishedFeed, NotNewer};

    let current = significant_build(current).ok_or(InvalidCurrentBuild)?;
    let mut bytes = Vec::new();
    feed.take(MAXIMUM_APPCAST_BYTES as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| InvalidPublishedFeed)?;
    if bytes.len() > MAXIMUM_APPCAST_BYTES {
        return Err(InvalidPublishedFeed);
    }
    let published = highest_published_build(&bytes).ok_or(InvalidPublishedFeed)?;
    if compare_builds(current, &published).is_gt() {
        Ok(())
    } else {
        Err(NotNewer { published })
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Encoding {
    Utf8,
    Utf16Le,
    Utf16Be,
}

fn decode_xml(bytes: &[u8], allow_utf16: bool) -> Option<Cow<'_, str>> {
    use Encoding::*;

    let (encoding, bytes) = match bytes {
        [0xff, 0xfe, data @ ..] if allow_utf16 => (Utf16Le, data),
        [0xfe, 0xff, data @ ..] if allow_utf16 => (Utf16Be, data),
        [b'<' | b' ' | b'\t' | b'\r' | b'\n', 0, ..] if allow_utf16 => (Utf16Le, bytes),
        [0, b'<' | b' ' | b'\t' | b'\r' | b'\n', ..] if allow_utf16 => (Utf16Be, bytes),
        _ => (Utf8, bytes),
    };
    let xml = if encoding == Utf8 {
        Cow::Borrowed(str::from_utf8(bytes).ok()?)
    } else {
        let (pairs, remainder) = bytes.as_chunks::<2>();
        if !remainder.is_empty() {
            return None;
        }
        let read = if encoding == Utf16Le {
            u16::from_le_bytes
        } else {
            u16::from_be_bytes
        };
        Cow::Owned(
            char::decode_utf16(pairs.iter().copied().map(read))
                .collect::<Result<String, _>>()
                .ok()?,
        )
    };
    let text = xml.strip_prefix('\u{feff}').unwrap_or(&xml);
    // roxmltree validates declaration syntax but trusts its caller to decode the bytes.
    if let Some((header, _)) = text
        .strip_prefix("<?xml")
        .filter(|header| header.starts_with([' ', '\t', '\r', '\n']))
        .and_then(|header| header.split_once("?>"))
        && let Some((_, attribute)) = header.split_once("encoding")
    {
        let quoted = attribute
            .trim_ascii_start()
            .strip_prefix('=')?
            .trim_ascii_start();
        let quote = quoted
            .chars()
            .next()
            .filter(|ch| matches!(ch, '\'' | '"'))?;
        let (name, _) = quoted[1..].split_once(quote)?;
        let matches_encoding = match encoding {
            Utf8 => {
                let utf8 = ["UTF-8", "UTF8", "UTF_8"];
                let ascii = ["US-ASCII", "ASCII", "US_ASCII"];
                utf8.iter().any(|alias| name.eq_ignore_ascii_case(alias))
                    || (text.is_ascii()
                        && ascii.iter().any(|alias| name.eq_ignore_ascii_case(alias)))
            }
            Utf16Le => name.eq_ignore_ascii_case("UTF-16") || name.eq_ignore_ascii_case("UTF-16LE"),
            Utf16Be => name.eq_ignore_ascii_case("UTF-16") || name.eq_ignore_ascii_case("UTF-16BE"),
        };
        if !matches_encoding {
            return None;
        }
    }
    Some(xml)
}

fn decimal(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit())
}

fn positive_decimal(text: &str) -> bool {
    !text.starts_with('0') && decimal(text)
}

fn significant_build(text: &str) -> Option<&str> {
    if text.len() > MAXIMUM_BUILD_DIGITS || !decimal(text) {
        return None;
    }
    let significant = text.trim_start_matches('0');
    Some(if significant.is_empty() {
        "0"
    } else {
        significant
    })
}

fn compare_builds(left: &str, right: &str) -> Ordering {
    left.len().cmp(&right.len()).then_with(|| left.cmp(right))
}

fn highest_published_build(bytes: &[u8]) -> Option<String> {
    let xml = decode_xml(bytes, true)?;
    // Parsing options leave document type declarations disabled.
    let document = Document::parse(&xml).ok()?;
    let items = document
        .root_element()
        .children()
        .filter(|child| plain_tag(child, "channel"))
        .flat_map(|channel| channel.children().filter(|child| plain_tag(child, "item")));
    let mut highest: Option<String> = None;
    for item in items {
        let version = if let Some(element) = item
            .children()
            .find(|child| child.has_tag_name((SPARKLE, "version")))
        {
            Cow::Owned(leading_text(element))
        } else {
            Cow::Borrowed(
                item.children()
                    .find(|child| plain_tag(child, "enclosure"))?
                    .attribute((SPARKLE, "version"))?,
            )
        };
        let build = significant_build(&version)?;
        if highest
            .as_deref()
            .is_none_or(|previous| compare_builds(build, previous).is_gt())
        {
            highest = Some(build.to_owned());
        }
    }
    highest
}

fn plain_tag(node: &Node<'_, '_>, name: &str) -> bool {
    node.has_tag_name(name) && node.tag_name().namespace().is_none_or(str::is_empty)
}

fn only_child<'a, 'input>(
    node: Node<'a, 'input>,
    matches: impl FnMut(&Node<'a, 'input>) -> bool,
) -> Option<Node<'a, 'input>> {
    let mut children = node.children().filter(matches);
    let first = children.next()?;
    children.next().is_none().then_some(first)
}

fn release_text(item: Node<'_, '_>, name: &str) -> Option<String> {
    let node = only_child(item, |node| node.has_tag_name((SPARKLE, name)))?;
    if node.children().any(|child| child.is_element()) {
        return None;
    }
    Some(leading_text(node))
}

fn leading_text(node: Node<'_, '_>) -> String {
    // Include text split by comments or CDATA before any nested element.
    node.children()
        .take_while(|child| !child.is_element())
        .filter(Node::is_text)
        .filter_map(|child| child.text())
        .collect()
}

pub fn format_sha256(digest: &[u8; 32]) -> String {
    let mut text = String::with_capacity(64);
    for byte in digest {
        write!(text, "{byte:02x}").expect("writing to a String succeeds");
    }
    text
}

/// Decode exactly 64 lowercase ASCII hexadecimal digits.
pub fn parse_sha256(text: &str) -> Option<[u8; 32]> {
    fn nibble(byte: u8) -> Option<u8> {
        match byte {
            b'0'..=b'9' => Some(byte - b'0'),
            b'a'..=b'f' => Some(byte - b'a' + 10),
            _ => None,
        }
    }

    let text: &[u8; 64] = text.as_bytes().try_into().ok()?;
    let mut digest = [0; 32];
    for (byte, &[high, low]) in digest.iter_mut().zip(text.as_chunks::<2>().0) {
        *byte = (nibble(high)? << 4) | nibble(low)?;
    }
    Some(digest)
}

/// Parse a manifest line without its line ending, preserving the filename.
pub fn parse_sha256sum_line(line: &str) -> Option<([u8; 32], &str)> {
    let (digest, filename) = line.split_once("  ")?;
    if filename.is_empty() {
        return None;
    }
    Some((parse_sha256(digest)?, filename))
}

#[derive(Debug)]
pub enum ArtifactError {
    Read(io::Error),
    Checksum,
    Length,
    PublicKey,
    SignatureEncoding,
    SignatureMismatch,
}

impl fmt::Display for ArtifactError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Read(error) => write!(f, "Could not read the artifact: {error}"),
            Self::Checksum => f.write_str("Artifact checksum differs from the expected SHA-256"),
            Self::Length => f.write_str("Artifact length differs from the appcast enclosure"),
            Self::PublicKey => f.write_str("Expected a valid Ed25519 public key"),
            Self::SignatureEncoding => f.write_str("Expected a valid Ed25519 signature"),
            Self::SignatureMismatch => {
                f.write_str("The Sparkle signature does not match the artifact and public key")
            }
        }
    }
}

impl std::error::Error for ArtifactError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Read(error) => Some(error),
            _ => None,
        }
    }
}

fn check_artifact(
    mut artifact: impl Read,
    expected_sha256: Option<&str>,
    length: u64,
    mut signed_chunk: impl FnMut(&[u8]),
) -> Result<[u8; 32], ArtifactError> {
    let mut sha = Sha256::new();
    let mut buffer = [0; 64 * 1024];
    let mut size = 0u64;
    loop {
        let count = match artifact.read(&mut buffer) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            result => result.map_err(ArtifactError::Read)?,
        };
        if count == 0 {
            break;
        }
        let chunk = &buffer[..count];
        sha.update(chunk);
        size = size
            .checked_add(count as u64)
            .ok_or(ArtifactError::Length)?;
        if size <= length {
            signed_chunk(chunk);
        }
    }
    let digest = sha.finalize().into();
    if expected_sha256.is_some_and(|expected| expected != format_sha256(&digest)) {
        return Err(ArtifactError::Checksum);
    }
    if size != length {
        return Err(ArtifactError::Length);
    }
    Ok(digest)
}

fn signature_verifier(key: &str, signature: &str) -> Result<Option<StreamVerifier>, ArtifactError> {
    let key = STANDARD
        .decode(key.trim())
        .ok()
        .and_then(|bytes| VerifyingKey::try_from(bytes.as_slice()).ok())
        .ok_or(ArtifactError::PublicKey)?;
    let signature = STANDARD
        .decode(signature)
        .ok()
        .and_then(|bytes| Signature::from_slice(&bytes).ok())
        .ok_or(ArtifactError::SignatureEncoding)?;
    Ok(strict_verifier(&key, &signature))
}

fn strict_verifier(key: &VerifyingKey, signature: &Signature) -> Option<StreamVerifier> {
    // Match verify_strict's additional checks on the public key and signature point.
    if key.is_weak()
        || VerifyingKey::from_bytes(signature.r_bytes())
            .ok()?
            .is_weak()
    {
        return None;
    }
    key.verify_stream(signature).ok()
}

#[cfg(test)]
mod appcast_tests;

#[cfg(test)]
mod tests;
