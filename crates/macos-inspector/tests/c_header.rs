#[path = "../../c_header.rs"]
mod header_contract;

use header_contract::CHeader;
use std::{
    collections::BTreeSet,
    ffi::OsStr,
    io::Write,
    process::{Command, Output, Stdio},
};

fn inspect_header(prefix: &str, abi_macro: &str, header: &[u8]) -> Output {
    // Invalid headers must be rejected before opening the library path.
    let mut inspector = Command::new(env!("CARGO_BIN_EXE_sdk-macos-inspector"))
        .args([
            "--inspect-c-header",
            "",
            "11.0",
            "@rpath/CFixture",
            prefix,
            abi_macro,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    inspector.stdin.take().unwrap().write_all(header).unwrap();
    inspector.wait_with_output().unwrap()
}

#[test]
fn reads_abi_values_and_distinct_public_names() {
    let header = r#"
/* cbindgen comment with fixture_hidden() */
#define FIXTURE_TEXT "escaped quote: \" fixture_in_string()"
#define FIXTURE_CHAR 'escaped quote: \' fixture_in_char()'
#define FIXTURE_ABI_VERSION 4294967295u
// #define FIXTURE_ABI_VERSION 1
/*
#define FIXTURE_ABI_VERSION 1
*/
	 # define FIXTURE_WINDOWS_ABI_VERSION/**/7U /* Windows only. */
void fixture_second(void);
void fixture_(void);
void other_fixture_hidden(void);
// void fixture_windows_abi_version(void);
/* void fixture_undelivered(void); */
void fixture_first /* split
    declaration */ (void);
void fixture_first(void);
"#;
    let parsed = CHeader::parse(header, "fixture_", None);
    assert_eq!(
        parsed.functions,
        BTreeSet::from(["fixture_first", "fixture_second"]),
    );
    assert_eq!(
        parsed.version(OsStr::new("FIXTURE_ABI_VERSION")),
        Ok(u32::MAX),
    );
    assert_eq!(
        parsed.version(OsStr::new("FIXTURE_WINDOWS_ABI_VERSION")),
        Ok(7),
    );
}

#[test]
fn accepts_ascii_function_spacing_and_physical_macro_lines() {
    let header = "void fixture_one\u{b}(void); void fixture_two\u{c}(void);\n\
        void fixture_missing\u{a0}(void);\n\
        #define FIXTURE_ABI_VERSION 7 /* preserve\r\nphysical lines */ 8\n";
    let parsed = CHeader::parse(header, "fixture_", None);
    assert_eq!(
        parsed.functions,
        BTreeSet::from(["fixture_one", "fixture_two"]),
    );
    assert_eq!(parsed.version(OsStr::new("FIXTURE_ABI_VERSION")), Ok(7));
}

#[test]
fn rejects_missing_ambiguous_and_invalid_versions() {
    for header in [
        "#define FIXTURE_ABI_VERSION 4294967296\n",
        "#define FIXTURE_ABI_VERSION 0\n",
        "#define FIXTURE_ABI_VERSION 07\n",
        "#define FIXTURE_ABI_VERSION 0x7\n",
        "#define FIXTURE_ABI_VERSION -7\n",
        "#define FIXTURE_ABI_VERSION (7)\n",
        "#define FIXTURE_ABI_VERSION 7UL\n",
        "#define FIXTURE_ABI_VERSION 7'7'\n",
        "#define FIXTURE_ABI_VERSION 7 \"string\"\n",
        "#define FIXTURE_ABI_VERSION 7\n#define FIXTURE_ABI_VERSION replacement\n",
        "#define FIXTURE_ABI_VERSION 7\n#define FIXTURE_ABI_VERSION(x) 7\n",
        "#define FIXTURE_ABI_VERSION_SUFFIX 7\n",
        "\r#define FIXTURE_ABI_VERSION 7\n",
        "/*\n#define FIXTURE_ABI_VERSION 7\n*/\n",
        "#define TEXT \"continued literal\\\n#define FIXTURE_ABI_VERSION 7\\\n\"\n",
    ] {
        assert_eq!(
            CHeader::parse(header, "fixture_", None).version(OsStr::new("FIXTURE_ABI_VERSION")),
            Err("Declare one positive uint32 ABI version in FIXTURE_ABI_VERSION".into()),
            "{header:?}",
        );
    }
}

#[test]
fn rejects_invalid_headers_before_opening_the_library() {
    for (prefix, abi_macro, header, diagnostic) in [
        (
            "9fixture_",
            "FIXTURE_ABI_VERSION",
            b"".as_slice(),
            "A C identifier prefix is required",
        ),
        (
            "fixture_",
            "ABI-VERSION",
            b"",
            "A C identifier macro name is required",
        ),
        (
            "fixture_",
            "FIXTURE_ABI_VERSION",
            b"\xff",
            "Cannot read C header",
        ),
        (
            "fixture_",
            "FIXTURE_ABI_VERSION",
            b"void fixture_first(void);",
            "Declare one positive uint32 ABI version in FIXTURE_ABI_VERSION",
        ),
        (
            "fixture_",
            "FIXTURE_ABI_VERSION",
            b"#define FIXTURE_ABI_VERSION 7u\n",
            "No public C functions match the SDK's declared prefix",
        ),
    ] {
        let output = inspect_header(prefix, abi_macro, header);
        assert_eq!(output.status.code(), Some(2), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert!(
            String::from_utf8(output.stderr)
                .unwrap()
                .contains(diagnostic)
        );
    }
}
