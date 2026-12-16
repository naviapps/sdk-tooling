use std::{
    io::Write,
    process::{Command, Output, Stdio},
};

fn read_header(arguments: &[&str], header: &[u8]) -> Output {
    let mut inspector = Command::new(env!("CARGO_BIN_EXE_sdk-macos-inspector"))
        .arg("--c-header")
        .args(arguments)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    inspector.stdin.take().unwrap().write_all(header).unwrap();
    inspector.wait_with_output().unwrap()
}

#[test]
fn reads_ordered_abi_values_and_distinct_public_names() {
    let header = br#"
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
void fixture_first /* split
    declaration */ (void);
void fixture_first(void);
"#;
    let output = read_header(
        &[
            "fixture_",
            "FIXTURE_WINDOWS_ABI_VERSION",
            "FIXTURE_ABI_VERSION",
        ],
        header,
    );
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(
        output.stdout,
        b"7\x004294967295\0fixture_first\0fixture_second"
    );
}

#[test]
fn accepts_ascii_function_spacing_and_physical_macro_lines() {
    let header = b"void fixture_one\x0b(void); void fixture_two\x0c(void);\n\
        void fixture_missing\xc2\xa0(void);\n\
        #define FIXTURE_ABI_VERSION 7 /* preserve\r\nphysical lines */ 8\n";
    let output = read_header(&["fixture_", "FIXTURE_ABI_VERSION"], header);
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout, b"7\0fixture_one\0fixture_two");
    let output = read_header(&["fixture_"], b"no declarations");
    assert!(output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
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
        let output = read_header(&["fixture_", "FIXTURE_ABI_VERSION"], header.as_bytes());
        assert_eq!(output.status.code(), Some(2), "{header:?}: {output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert_eq!(
            output.stderr,
            b"Declare one positive uint32 ABI version in FIXTURE_ABI_VERSION\n"
        );
    }
}

#[test]
fn rejects_invalid_identifiers_and_header_text() {
    for (arguments, header, diagnostic) in [
        (
            &["9fixture_"][..],
            b"".as_slice(),
            "A C identifier prefix is required",
        ),
        (
            &["fixture_", "ABI-VERSION"],
            b"",
            "A C identifier macro name is required",
        ),
        (&["fixture_"], b"\xff", "Cannot read C header"),
    ] {
        let output = read_header(arguments, header);
        assert_eq!(output.status.code(), Some(2), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert!(
            String::from_utf8(output.stderr)
                .unwrap()
                .contains(diagnostic)
        );
    }
}
