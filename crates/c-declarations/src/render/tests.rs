use super::*;

#[test]
fn headers_use_lf_and_reject_invalid_generator_output() {
    let config = Path::new("cbindgen.toml");
    let header = b"/* \xc3\xa9 */\r\nvoid fixture_run(void);\n";
    assert_eq!(
        normalize_header(config, header.to_vec()).unwrap(),
        b"/* \xc3\xa9 */\nvoid fixture_run(void);\n"
    );

    for output in [
        b"\xff\n".as_slice(),
        b" \r\n\t\n",
        b"void fixture_run(void);",
        b"void\r fixture_run(void);\n",
        b"void\0 fixture_run(void);\n",
    ] {
        let error = normalize_header(config, output.to_vec()).unwrap_err();
        assert_eq!(
            error.to_string(),
            "cbindgen returned invalid header text for cbindgen.toml"
        );
    }
}

#[test]
fn rejects_dependency_parsing_for_a_windows_source_file() {
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path().canonicalize().unwrap();
    let config = root.join("cbindgen-windows.toml");
    let source = root.join("windows.rs");
    fs::write(&config, "[parse]\nparse_deps = true\n").unwrap();
    fs::write(&source, "").unwrap();

    let environment = BTreeMap::new();
    let mut renderer = Renderer::new(&root, Path::new("unused"), &environment);
    let error = renderer.header(&config, &source, "fixture").unwrap_err();
    assert!(
        error
            .to_string()
            .starts_with("Dependency parsing requires the crate entry point")
    );
    assert!(renderer.metadata.is_empty());
}

#[test]
fn module_maps_reference_only_the_portable_header() {
    assert_eq!(
        module_map("CFixture", "fixture.h", true),
        b"framework module CFixture {\n  umbrella header \"fixture.h\"\n  export *\n}\n"
    );
    assert_eq!(
        module_map("CFixture", "fixture.h", false),
        b"framework module CFixture {\n  header \"fixture.h\"\n  export *\n}\n"
    );
}
