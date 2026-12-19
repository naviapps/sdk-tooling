use super::*;
use BuildAdvanceError::{InvalidCurrentBuild, InvalidPublishedFeed, NotNewer};

fn check_build(current: &str, bytes: &[u8]) -> Result<(), BuildAdvanceError> {
    verify_build_advance(current, bytes)
}

fn feed(items: &str) -> String {
    format!(r#"<rss xmlns:s="{SPARKLE}"><channel>{items}</channel></rss>"#)
}

fn version(value: &str) -> String {
    feed(&format!("<item><s:version>{value}</s:version></item>"))
}

#[test]
fn considers_every_direct_item_in_every_plain_channel() {
    let xml = format!(
        r#"<x:arbitrary xmlns:x="urn:not-rss" xmlns:s="{SPARKLE}">
          <channel>
            <item><s:version>2</s:version></item>
            <container><item><s:version>999</s:version></item></container>
            <x:item><s:version>999</s:version></x:item>
          </channel>
          <x:channel><item><s:version>999</s:version></item></x:channel>
          <channel><item><enclosure s:version="99"/></item></channel>
        </x:arbitrary>"#
    );
    assert_eq!(
        highest_published_build(xml.as_bytes()).as_deref(),
        Some("99")
    );
    assert!(check_build("3", xml.as_bytes()).is_err());
    assert!(check_build("100", xml.as_bytes()).is_ok());
    let reset_namespace = format!(
        r#"<rss xmlns="urn:root" xmlns:s="{SPARKLE}">
            <channel xmlns=""><item><s:version>2</s:version></item></channel>
        </rss>"#
    );
    assert!(check_build("3", reset_namespace.as_bytes()).is_ok());
}

#[test]
fn uses_the_first_expanded_version_or_the_first_plain_enclosure() {
    let xml = feed(
        r#"<item><x:version xmlns:x="urn:other">800</x:version>
          <s:version>1<!-- annotated -->2<?annotation note?>3<![CDATA[4]]><x/>ignored</s:version>
          <s:version>99999</s:version><enclosure s:version="99999"/></item>
        <item><x:enclosure xmlns:x="urn:other" s:version="99999"/>
          <enclosure s:version="310"/><enclosure s:version="99999"/></item>"#,
    );
    assert_eq!(
        highest_published_build(xml.as_bytes()).as_deref(),
        Some("1234")
    );
    for xml in [
        feed(r#"<item><s:version/><enclosure s:version="3"/></item>"#),
        feed(r#"<item><enclosure/><enclosure s:version="3"/></item>"#),
        feed(r#"<item><s:version><child/>3</s:version></item>"#),
        format!(
            r#"<rss xmlns:s="{SPARKLE}"><channel xmlns="urn:other"><item><s:version>3</s:version></item></channel></rss>"#
        ),
    ] {
        assert!(highest_published_build(xml.as_bytes()).is_none(), "{xml}");
    }
}

#[test]
fn refuses_invalid_items_even_after_a_valid_largest_build() {
    for input in [
        "",
        "<html>unavailable</html>",
        "<rss><channel><item></channel>",
        &feed("<item><s:version>99</s:version></item><item/>"),
        &feed("<item><s:version>99</s:version></item><item><s:version>invalid</s:version></item>"),
        &version(" 9"),
        &version("9\n"),
        &version("９"),
        &version("+9"),
        &version("1.2"),
    ] {
        assert_eq!(
            check_build("100", input.as_bytes()),
            Err(InvalidPublishedFeed),
            "{input}"
        );
    }
    assert_eq!(
        highest_published_build(version("&#x30;0&#57;").as_bytes()).as_deref(),
        Some("9")
    );
}

#[test]
fn compares_significant_digits_without_machine_integer_overflow() {
    for build in ["9223372036854775808", "18446744073709551616"] {
        let xml = version(build);
        assert_eq!(
            check_build("0002", xml.as_bytes()),
            Err(NotNewer {
                published: build.into()
            })
        );
        assert!(check_build(build, xml.as_bytes()).is_err());
        assert!(check_build(&format!("{build}0"), xml.as_bytes()).is_ok());
    }
    assert!(check_build("10", version("0009").as_bytes()).is_ok());
    assert!(check_build("09", version("0009").as_bytes()).is_err());
    assert!(check_build("0", version("00").as_bytes()).is_err());
    assert!(check_build("1", version("00").as_bytes()).is_ok());
    let max = "9".repeat(MAXIMUM_BUILD_DIGITS);
    assert!(check_build("2", version(&max).as_bytes()).is_err());
    assert_eq!(highest_published_build(version(&max).as_bytes()), Some(max));
    let excessive = "0".repeat(MAXIMUM_BUILD_DIGITS + 1);
    assert_eq!(
        check_build("2", version(&excessive).as_bytes()),
        Err(InvalidPublishedFeed)
    );
}

#[test]
fn supports_standard_xml_encodings_without_processing_dtds() {
    let input = version("3");
    for (encoding, marker, encode) in [
        (
            "UTF-16",
            [0xff, 0xfe],
            u16::to_le_bytes as fn(u16) -> [u8; 2],
        ),
        (
            "UTF-16BE",
            [0xfe, 0xff],
            u16::to_be_bytes as fn(u16) -> [u8; 2],
        ),
    ] {
        let xml = format!(r#"<?xml version="1.0" encoding="{encoding}"?>{input}"#);
        let bytes: Vec<_> = marker
            .into_iter()
            .chain(xml.encode_utf16().flat_map(encode))
            .collect();
        assert!(check_build("4", &bytes).is_ok());
        assert_eq!(
            check_build("4", &bytes[..bytes.len() - 1]),
            Err(InvalidPublishedFeed)
        );
    }
    assert!(check_build("4", format!("\u{feff}{input}").as_bytes()).is_ok());
    for alias in ["US-ASCII", "ASCII", "US_ASCII", "UTF_8"] {
        let xml = format!(r#"<?xml version="1.0" encoding="{alias}"?>{input}"#);
        assert!(check_build("4", xml.as_bytes()).is_ok());
    }
    for xml in [
        format!(r#"<?xml version="1.0" encoding="unknown"?>{input}"#),
        format!(r#"<?xml version="1.0" encoding="ISO-8859-1"?>{input}"#),
        format!(
            r#"<!DOCTYPE rss [<!ENTITY version "3">]>{}"#,
            version("&version;")
        ),
        format!(r#"<!DOCTYPE rss SYSTEM "https://example.invalid/appcast.dtd">{input}"#),
    ] {
        assert_eq!(
            check_build("4", xml.as_bytes()),
            Err(InvalidPublishedFeed),
            "{xml}"
        );
    }
}

#[test]
fn bounds_published_feed_bytes_and_rejects_read_errors() {
    let input = version("3");
    let padding = MAXIMUM_APPCAST_BYTES - input.len();
    let feed = || {
        input
            .as_bytes()
            .chain(io::repeat(b' ').take(padding as u64))
    };
    assert_eq!(verify_build_advance("4", feed()), Ok(()));
    assert_eq!(
        verify_build_advance("4", feed().chain(&b" "[..])),
        Err(InvalidPublishedFeed)
    );

    struct Unreadable;
    impl Read for Unreadable {
        fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("read failure"))
        }
    }
    assert_eq!(
        verify_build_advance("4", Unreadable),
        Err(InvalidPublishedFeed)
    );
    assert_eq!(
        verify_build_advance("+4", Unreadable),
        Err(InvalidCurrentBuild)
    );
}
