use super::{deployment_version, inspect, request};
use std::io::{self, Cursor, Read, Seek, SeekFrom};

const ARM64: u32 = 0x0100_000c;
const X86_64: u32 = 0x0100_0007;
const ARM: usize = 128;
const INTEL: usize = 512;
const MINIMUM: u32 = 11 << 16;
const INSTALL_NAME: &[u8] = b"@rpath/CFixture";

const BUILD: usize = 32;
const ID: usize = BUILD + 24;
const SYMTAB: usize = ID + 40;
const UUID: usize = SYMTAB + 24;
const SYMBOLS: usize = UUID + 24;
const STRINGS: usize = SYMBOLS + 6 * 16;
const EXPECTED: &[u8] = b"_public\0_private\0_common\0";

fn le(data: &mut [u8], position: usize, value: u32) {
    data[position..position + 4].copy_from_slice(&value.to_le_bytes());
}

fn be(data: &mut [u8], position: usize, value: u32) {
    data[position..position + 4].copy_from_slice(&value.to_be_bytes());
}

fn fat_value(data: &mut [u8], position: usize, value: usize, wide: bool) {
    if wide {
        data[position..position + 8].copy_from_slice(&(value as u64).to_be_bytes());
    } else {
        be(data, position, value.try_into().unwrap());
    }
}

fn slice(cpu: u32, subtype: u32) -> Vec<u8> {
    let mut image = vec![0; STRINGS];
    for (index, value) in [0xfeed_facf, cpu, subtype, 6, 4, (SYMBOLS - 32) as u32]
        .into_iter()
        .enumerate()
    {
        le(&mut image, index * 4, value);
    }
    for (position, kind, size) in [
        (BUILD, 0x32, 24),
        (ID, 0xd, 40),
        (SYMTAB, 2, 24),
        (UUID, 0x1b, 24),
    ] {
        le(&mut image, position, kind);
        le(&mut image, position + 4, size);
    }
    le(&mut image, BUILD + 8, 1);
    le(&mut image, BUILD + 12, MINIMUM);
    le(&mut image, ID + 8, 24);
    image[ID + 24..ID + 24 + INSTALL_NAME.len()].copy_from_slice(INSTALL_NAME);

    image.push(0);
    let entries = [
        ("_public", 0x0f, 8),
        ("_private", 0x1f, 8),
        ("_local", 0x0e, 8),
        ("_debug", 0x2f, 8),
        ("_undefined", 0x01, 0),
        ("_common", 0x01, 4),
    ];
    for (index, (name, kind, value)) in entries.into_iter().enumerate() {
        let position = SYMBOLS + index * 16;
        let name_offset = (image.len() - STRINGS) as u32;
        le(&mut image, position, name_offset);
        image[position + 4] = kind;
        le(&mut image, position + 8, value);
        image.extend_from_slice(name.as_bytes());
        image.push(0);
    }
    let length = (image.len() - STRINGS) as u32;
    for (index, value) in [SYMBOLS as u32, entries.len() as u32, STRINGS as u32, length]
        .into_iter()
        .enumerate()
    {
        le(&mut image, SYMTAB + 8 + index * 4, value);
    }
    image
}

fn fat(wide: bool) -> Vec<u8> {
    let (entry_size, offset_size) = if wide { (32, 8) } else { (20, 4) };
    let mut image = vec![0; INTEL];
    be(&mut image, 0, if wide { 0xcafe_babf } else { 0xcafe_babe });
    be(&mut image, 4, 2);
    for (index, (cpu, subtype, offset)) in [(ARM64, 0, ARM), (X86_64, 3, INTEL)]
        .into_iter()
        .enumerate()
    {
        let position = 8 + index * entry_size;
        let thin = slice(cpu, subtype);
        be(&mut image, position, cpu);
        be(&mut image, position + 4, subtype);
        fat_value(&mut image, position + 8, offset, wide);
        fat_value(&mut image, position + 8 + offset_size, thin.len(), wide);
        image.resize(image.len().max(offset + thin.len()), 0);
        image[offset..offset + thin.len()].copy_from_slice(&thin);
    }
    image
}

fn check(image: &[u8]) -> Result<(), String> {
    inspect(
        Cursor::new(image),
        MINIMUM,
        INSTALL_NAME,
        &request(EXPECTED).unwrap(),
    )
}

#[test]
fn accepts_both_fat_headers_and_nlist_defined_external_symbols() {
    assert_eq!(deployment_version("11.0"), Some(MINIMUM));
    assert!(deployment_version("11.0.1").is_none());
    assert!(deployment_version("11.00").is_none());
    for exports in [b"".as_slice(), b"_one", b"_one\0_one\0", b"_one\0\0"] {
        assert!(request(exports).is_err());
    }
    for wide in [false, true] {
        let image = fat(wide);
        check(&image).unwrap();
        let missing_common = request(b"_private\0_public\0").unwrap();
        assert!(inspect(Cursor::new(&image), MINIMUM, INSTALL_NAME, &missing_common).is_err());
    }
}

#[test]
fn reads_only_metadata_in_a_padded_slice_and_detects_truncation() {
    struct MeasuredImage {
        cursor: Cursor<Vec<u8>>,
        bytes_read: usize,
        truncate_after_length_check: Option<usize>,
    }

    impl Read for MeasuredImage {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            let count = self.cursor.read(buffer)?;
            self.bytes_read += count;
            Ok(count)
        }
    }

    impl Seek for MeasuredImage {
        fn seek(&mut self, position: SeekFrom) -> io::Result<u64> {
            let offset = self.cursor.seek(position)?;
            if position == SeekFrom::End(0)
                && let Some(length) = self.truncate_after_length_check.take()
            {
                self.cursor.get_mut().truncate(length);
            }
            Ok(offset)
        }
    }

    let mut image = fat(false);
    let unpadded_size = image.len();
    image.resize(1024 * 1024, 0);
    let slice_size = image.len() - INTEL;
    fat_value(&mut image, 8 + 20 + 12, slice_size, false);
    let exports = request(EXPECTED).unwrap();
    let mut image = MeasuredImage {
        cursor: Cursor::new(image),
        bytes_read: 0,
        truncate_after_length_check: None,
    };
    inspect(&mut image, MINIMUM, INSTALL_NAME, &exports).unwrap();
    assert!(image.bytes_read < 1024, "read {} bytes", image.bytes_read);

    image.cursor.set_position(0);
    image.truncate_after_length_check = Some(unpadded_size);
    assert_eq!(
        inspect(&mut image, MINIMUM, INSTALL_NAME, &exports),
        Err("Truncated Mach-O range".into())
    );
}

#[test]
fn rejects_truncated_overlapping_and_duplicate_slices() {
    let image = fat(false);
    for end in [0, 7, 47, ARM + 31, INTEL + 31, image.len() - 1] {
        assert!(check(&image[..end]).is_err(), "prefix of length {end}");
    }
    let mut overlap = image.clone();
    // Extend the declared first slice over the second without changing its valid contents.
    be(&mut overlap, 20, (INTEL - ARM + 1) as u32);
    assert!(check(&overlap).is_err(), "overlapping slices");

    let mut duplicate = image.clone();
    be(&mut duplicate, 28, ARM64);
    be(&mut duplicate, 32, 0);
    le(&mut duplicate, INTEL + 4, ARM64);
    le(&mut duplicate, INTEL + 8, 0);
    assert!(check(&duplicate).is_err(), "two arm64 slices");

    let mut wide = fat(true);
    wide[16..24].copy_from_slice(&u64::MAX.to_be_bytes());
    assert!(check(&wide).is_err(), "out-of-bounds fat64 offset");
}

#[test]
fn rejects_inconsistent_slice_metadata_and_invalid_symbol_ranges() {
    let image = fat(false);
    for (label, offset, value) in [
        ("inner CPU mismatch", 4, ARM64),
        ("inner subtype mismatch", 8, 0x8000_0003),
        ("non-dylib file type", 12, 2),
        ("out-of-sync nlist", 24, 0x0400_0000),
        ("trailing load commands", 16, 3),
        ("invalid command size", BUILD + 4, 7),
        ("invalid build tool count", BUILD + 20, 1),
        ("wrong platform", BUILD + 8, 2),
        ("invalid install-name offset", ID + 8, 20),
        ("symtab overlaps load commands", SYMTAB + 8, ID as u32),
        ("strings overlap nlist", SYMTAB + 16, SYMBOLS as u32),
        ("oversized nlist", SYMTAB + 12, u32::MAX),
        ("export string index outside table", SYMBOLS, u32::MAX),
    ] {
        let mut malformed = image.clone();
        le(&mut malformed, INTEL + offset, value);
        assert!(check(&malformed).is_err(), "{label}");
    }
    let mut duplicate_command = image.clone();
    duplicate_command.copy_within(INTEL + SYMTAB..INTEL + UUID, INTEL + UUID);
    assert!(check(&duplicate_command).is_err(), "duplicate LC_SYMTAB");

    let mut strings_outside_slice = image.clone();
    le(
        &mut strings_outside_slice,
        ARM + SYMTAB + 16,
        (INTEL - ARM + STRINGS) as u32,
    );
    assert!(
        check(&strings_outside_slice).is_err(),
        "strings in next slice"
    );

    let mut duplicate_export = image.clone();
    let local = INTEL + SYMBOLS + 2 * 16;
    le(&mut duplicate_export, local, 1);
    duplicate_export[local + 4] = 0x0f;
    assert!(check(&duplicate_export).is_err(), "duplicate export");

    let mut unterminated = image;
    *unterminated.last_mut().unwrap() = b'!';
    assert!(check(&unterminated).is_err(), "unterminated export");
}

mod dep_info {
    use super::super::{clang_dependencies, rust_dependencies};

    #[test]
    fn decodes_make_escapes_without_shell_tokenization() {
        let text = concat!(
            "output: /source/a\\ b.rs /source/a\\#b.rs /source/dollar$$.rs \\\n ",
            r"C:\w\source.rs /source/quoted'file'.rs literal\\path.rs",
            "\n/source/a\\ b.rs:\n",
        );
        assert_eq!(
            rust_dependencies(text).unwrap(),
            [
                "/source/a b.rs",
                "/source/a#b.rs",
                "/source/dollar$.rs",
                r"C:\w\source.rs",
                "/source/quoted'file'.rs",
                r"literal\path.rs",
            ]
        );
    }

    #[test]
    fn selects_the_first_non_comment_rule_even_if_later_rules_are_valid() {
        assert_eq!(
            rust_dependencies("# comment\n\nfirst: left.rs\nsecond: right.rs").unwrap(),
            ["left.rs"]
        );
        assert_eq!(
            rust_dependencies("   \nvalid: ok.rs"),
            Err("Rust dependency information has no dependency rule")
        );
    }

    #[test]
    fn rejects_missing_rule_and_missing_sources_distinctly() {
        for text in ["", "not a rule", "# comment\n", "output:\tfile"] {
            assert_eq!(
                rust_dependencies(text),
                Err("Rust dependency information has no dependency rule")
            );
        }
        for text in ["output: ", "output: \t", "output: \\\n"] {
            assert_eq!(
                rust_dependencies(text),
                Err("Rust dependency information contains no sources")
            );
        }
    }

    #[test]
    fn clang_requires_one_rule_for_the_requested_target() {
        let continued =
            "sdk-consumer: main.c \\\n  SDK\\ header\\ \\#$$.h quote's.h non\u{a0}breaking.h\n";
        assert_eq!(
            clang_dependencies(continued, "sdk-consumer").unwrap(),
            [
                "main.c",
                "SDK header #$.h",
                "quote's.h",
                "non\u{a0}breaking.h"
            ]
        );
        for text in ["", "other: header.h", "sdk-consumer: header.h\nother:"] {
            assert_eq!(
                clang_dependencies(text, "sdk-consumer"),
                Err("Expected one Clang dependency rule for the C consumer")
            );
        }
    }
}
