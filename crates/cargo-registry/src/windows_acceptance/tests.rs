use super::*;

const DECLARATION: &str = r#"
[checks.windows_rust]
name = "sdk-windows"
check = ["--workspace"]
build = ["--release", "--examples"]
"#;

fn declaration(fixtures: &str, options: Options) -> Result<Plan> {
    plan(&format!("{DECLARATION}{fixtures}"), options)
}

#[test]
fn plans_single_msix_only_on_a_disposable_hosted_runner() {
    let text = "executable = 'release/example.exe'\npackaged_desktop = true\nstatic_crt = true";
    let local = declaration(text, Options::default()).unwrap();
    assert!(local.stage);
    assert!(local.static_crt);
    assert!(matches!(
        local.fixtures,
        Fixtures::Single {
            packaged_desktop: Some(false),
            ..
        }
    ));
    let hosted = declaration(
        text,
        Options {
            packaged_desktop: true,
            hosted: true,
            disposable_runner: true,
            ..Options::default()
        },
    )
    .unwrap();
    assert!(matches!(
        hosted.fixtures,
        Fixtures::Single {
            packaged_desktop: Some(true),
            ..
        }
    ));
    assert!(
        declaration(
            text,
            Options {
                packaged_desktop: true,
                hosted: true,
                ..Options::default()
            }
        )
        .is_err()
    );
}

#[test]
fn plans_controller_pair_and_its_optional_report() {
    let pair = "controller = 'release/controller.exe'\ntarget = 'release/owned.exe'\n";
    assert!(matches!(
        declaration(pair, Options::default()).unwrap().fixtures,
        Fixtures::Pair {
            desktop_report: false,
            execute: true,
            ..
        }
    ));
    let report = format!("{pair}desktop_report = true\n");
    assert!(matches!(
        declaration(&report, Options::default()).unwrap().fixtures,
        Fixtures::Pair {
            desktop_report: true,
            execute: false,
            ..
        }
    ));
    let hosted = || Options {
        desktop: true,
        hosted: true,
        ..Options::default()
    };
    assert!(matches!(
        declaration(&report, hosted()).unwrap().fixtures,
        Fixtures::Pair {
            desktop_report: true,
            execute: true,
            ..
        }
    ));
    let detached = format!("{report}detached_source = true\nallow_hosted_desktop = false");
    assert!(declaration(&detached, hosted()).is_err());
    assert!(declaration(&detached, Options::default()).unwrap().stage);
}

#[test]
fn preserves_probe_order_and_workspace_only_consumer_admission() {
    let probes = r#"
desktop_probes = { "debug/z_probe.exe" = [], "debug/a_probe.exe" = ["--owned-desktop", ""] }
rust_consumer = true
"#;
    let normal = declaration(probes, Options::default()).unwrap();
    assert!(normal.run_consumer);
    assert!(matches!(normal.fixtures, Fixtures::Probes { run } if run.is_empty()));
    let workspace_only = || Options {
        desktop: true,
        workspace_only: true,
        captured_commit: Some("a".repeat(40)),
        captured_fingerprint: Some("b".repeat(64)),
        ..Options::default()
    };
    let selected = declaration(probes, workspace_only()).unwrap();
    assert!(selected.rust_consumer);
    assert!(!selected.run_consumer);
    let Fixtures::Probes { run } = selected.fixtures else {
        panic!("Expected probes")
    };
    assert_eq!(run[0].executable, "debug/z_probe.exe");
    assert_eq!(run[1].arguments, ["--owned-desktop", ""]);
    assert!(
        declaration(
            probes,
            Options {
                captured_fingerprint: None,
                ..workspace_only()
            }
        )
        .is_err()
    );
    assert!(
        declaration(
            probes,
            Options {
                hosted: true,
                ..workspace_only()
            }
        )
        .is_err()
    );
}

#[test]
fn rejects_mixed_invalid_and_untyped_declarations() {
    for fixtures in [
        "executable = 'release/app.exe'\ncontroller = 'release/controller.exe'",
        "executable = 'release/app.exe'\ndesktop_report = true",
        "executable = '../app.exe'",
        "executable = 'release./app.exe'",
        "executable = 'release/app.exe'\ninput_packages = ['../workspace']",
        "executable = 'release/app.exe'\ndetached_source = 'true'",
        "executable = 'release/app.exe'\nstatic_ct = true",
        "desktop_probes = { '../app.exe' = [] }",
        "desktop_probes = { 'release/app.cmd' = [] }",
        "desktop_probes = { 'release/app.exe' = '--owned-desktop' }",
        "desktop_probes = { 'release/app.exe' = [false] }",
        "desktop_probes = { 'release/app.exe' = [], 'debug/app.exe' = [] }",
        "controller = 'release/APP.exe'\ntarget = 'release/app.exe'",
    ] {
        assert!(
            declaration(fixtures, Options::default()).is_err(),
            "{fixtures}"
        );
    }
}

#[test]
fn binds_the_manifest_bytes_and_accepts_detached_windows_line_endings() {
    let checkout = tempfile::tempdir().unwrap();
    let root = checkout.path().canonicalize().unwrap();
    let detached = root.join("detached");
    fs::create_dir(&detached).unwrap();
    let manifest = format!("{DECLARATION}executable = 'release/app.exe'\ndetached_source = true\n");
    fs::write(root.join(MANIFEST), &manifest).unwrap();
    let mut acceptance = admitted(&root);
    fs::write(detached.join(MANIFEST), manifest.replace('\n', "\r\n")).unwrap();
    assert!(!acceptance.capture_source(detached.clone()).unwrap());
    fs::write(detached.join(MANIFEST), format!("{manifest}\n# changed")).unwrap();
    assert_eq!(
        acceptance
            .capture_source(detached.clone())
            .unwrap_err()
            .to_string(),
        SOURCE_CHANGED
    );
    fs::write(detached.join(MANIFEST), &manifest).unwrap();
    fs::write(root.join(MANIFEST), manifest.replace('\n', "\r\n")).unwrap();
    assert_eq!(
        acceptance
            .capture_source(detached.clone())
            .unwrap_err()
            .to_string(),
        SOURCE_CHANGED
    );
}

fn admitted(root: &Path) -> Acceptance {
    Acceptance::admit(
        root.to_owned(),
        root.to_owned(),
        std::env::current_exe().unwrap().canonicalize().unwrap(),
        Options::default(),
    )
    .unwrap()
}

#[test]
fn verifies_declared_git_pins_before_fixtures_or_receipt() {
    let checkout = tempfile::tempdir().unwrap();
    let root = checkout.path().canonicalize().unwrap();
    fs::write(
        root.join(MANIFEST),
        format!("{DECLARATION}executable = 'release/app.exe'\ngit_dependencies = ['sdk']\n"),
    )
    .unwrap();
    let mut acceptance = admitted(&root);
    let capture = |acceptance: &mut Acceptance, git: &str, rev: &str| {
        fs::write(
            root.join("Cargo.toml"),
            format!("[workspace.dependencies]\nsdk = {{ git = '{git}', rev = '{rev}' }}"),
        )
        .unwrap();
        acceptance.capture_source(root.clone())
    };
    assert_eq!(
        capture(&mut acceptance, "https://example.invalid/sdk", "main")
            .unwrap_err()
            .to_string(),
        "Cargo Git dependencies require full immutable revisions"
    );
    assert_eq!(
        capture(
            &mut acceptance,
            "https://token@example.invalid/sdk",
            &"a".repeat(40)
        )
        .unwrap_err()
        .to_string(),
        "Select a canonical HTTPS Git URL without credentials, query or fragment"
    );
    assert!(
        capture(
            &mut acceptance,
            "https://example.invalid/sdk",
            &"a".repeat(40)
        )
        .unwrap()
    );
    let context = ReceiptContext {
        source: "a".repeat(40),
        fingerprint: None,
        host: "x64".into(),
        os: "test".into(),
        run: None,
        attempt: None,
    };
    assert_eq!(
        acceptance.capture_fixtures().unwrap_err().to_string(),
        "Verify the Windows Rust Git sources first"
    );
    assert_eq!(
        acceptance.finish(&root, context).unwrap_err().to_string(),
        "Verify the Windows Rust Git sources first"
    );
    assert!(!root.join("sdk-windows.json").exists());
}

#[test]
fn admits_owned_probe_sequence_and_prevents_publication_after_drift() {
    let temporary = tempfile::tempdir().unwrap();
    let root = temporary.path().join("sdk");
    let workspace = temporary.path().join("work");
    fs::create_dir(&root).unwrap();
    fs::create_dir(&workspace).unwrap();
    let root = root.canonicalize().unwrap();
    let workspace = workspace.canonicalize().unwrap();
    let executable = std::env::current_exe().unwrap().canonicalize().unwrap();
    fs::write(root.join(MANIFEST), format!("{DECLARATION}desktop_probes = {{ 'release/first.exe' = [], 'release/second.exe' = ['--owned-desktop'] }}\ninput_packages = ['crates']\n")).unwrap();
    fs::create_dir_all(root.join("crates/fixture/src")).unwrap();
    fs::write(root.join("Cargo.toml"), "[workspace]\n").unwrap();
    fs::write(root.join("Cargo.lock"), "version = 4\n").unwrap();
    fs::write(
        root.join("rust-toolchain.toml"),
        "[toolchain]\nchannel = '1.100.0'\n",
    )
    .unwrap();
    fs::write(
        root.join("crates/fixture/Cargo.toml"),
        "[package]\nname = 'fixture'\n",
    )
    .unwrap();
    let source = root.join("crates/fixture/src/lib.rs");
    fs::write(&source, "// fixture").unwrap();
    let build = workspace.join("target").join(TARGET).join("release");
    fs::create_dir_all(&build).unwrap();
    let image = |marker: u8| {
        let mut bytes = vec![0; 70];
        bytes[..2].copy_from_slice(b"MZ");
        bytes[60..64].copy_from_slice(&64_u32.to_le_bytes());
        bytes[64..68].copy_from_slice(b"PE\0\0");
        bytes[68..70].copy_from_slice(&0x8664_u16.to_le_bytes());
        bytes.push(marker);
        bytes
    };
    fs::write(build.join("first.exe"), image(1)).unwrap();
    fs::write(build.join("second.exe"), image(2)).unwrap();
    let acceptance = || {
        let mut acceptance = Acceptance::admit(
            root.clone(),
            workspace.clone(),
            executable.clone(),
            Options {
                desktop: true,
                ..Options::default()
            },
        )
        .unwrap();
        assert!(!acceptance.capture_source(root.clone()).unwrap());
        assert_eq!(acceptance.capture_fixtures().unwrap(), Some(false));
        acceptance
    };
    let context = || ReceiptContext {
        source: "a".repeat(40),
        fingerprint: None,
        host: "x64".into(),
        os: "fixture".into(),
        run: None,
        attempt: None,
    };
    let output = workspace.join("evidence");
    fs::create_dir(&output).unwrap();
    let mut candidate = acceptance();
    fs::write(&source, "// changed").unwrap();
    assert!(candidate.next_scheduled_fixture(None).is_err());
    fs::write(&source, "// fixture").unwrap();
    let mut candidate = acceptance();
    assert!(candidate.next_scheduled_fixture(None).unwrap().is_some());
    fs::write(build.join("second.exe"), image(3)).unwrap();
    assert!(candidate.next_scheduled_fixture(None).is_err());
    fs::write(build.join("second.exe"), image(2)).unwrap();
    let mut candidate = acceptance();
    assert!(candidate.next_scheduled_fixture(None).unwrap().is_some());
    assert!(candidate.next_scheduled_fixture(None).unwrap().is_some());
    assert!(candidate.next_scheduled_fixture(None).unwrap().is_none());
    fs::write(build.join("second.exe"), image(3)).unwrap();
    assert!(candidate.finish(&output, context()).is_err());
    assert!(!output.join("sdk-windows.json").exists());
    fs::write(build.join("second.exe"), image(2)).unwrap();
    let receipt = candidate.finish(&output, context()).unwrap();
    let document: Value = serde_json::from_slice(&fs::read(receipt).unwrap()).unwrap();
    assert_eq!(document["desktopProbes"], json!(["first", "second"]));
    assert_eq!(
        document["desktopExecutables"]["second.exe"],
        sha256_hex(&image(2))
    );
}
