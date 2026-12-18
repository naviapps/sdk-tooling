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
    let mut acceptance = Acceptance::default();
    acceptance.request(plan_request(&root)).unwrap();
    let captured_source = || Request::CaptureSource {
        root: detached.clone(),
    };
    fs::write(detached.join(MANIFEST), manifest.replace('\n', "\r\n")).unwrap();
    assert_eq!(
        acceptance.request(captured_source()).unwrap(),
        json!({ "needs_metadata": false })
    );
    fs::write(detached.join(MANIFEST), format!("{manifest}\n# changed")).unwrap();
    assert_eq!(
        acceptance
            .request(captured_source())
            .unwrap_err()
            .to_string(),
        SOURCE_CHANGED
    );
    fs::write(detached.join(MANIFEST), &manifest).unwrap();
    fs::write(root.join(MANIFEST), manifest.replace('\n', "\r\n")).unwrap();
    assert_eq!(
        acceptance
            .request(captured_source())
            .unwrap_err()
            .to_string(),
        SOURCE_CHANGED
    );
}

fn plan_request(root: &Path) -> Request {
    let tooling_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap();
    Request::Plan {
        root: root.to_owned(),
        workspace: root.to_owned(),
        rust_root: tooling_root.clone(),
        tooling_root,
        options: Options::default(),
    }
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
    let mut acceptance = Acceptance::default();
    acceptance.request(plan_request(&root)).unwrap();
    let capture = |acceptance: &mut Acceptance, git: &str, rev: &str| {
        fs::write(
            root.join("Cargo.toml"),
            format!("[workspace.dependencies]\nsdk = {{ git = '{git}', rev = '{rev}' }}"),
        )
        .unwrap();
        acceptance.request(Request::CaptureSource { root: root.clone() })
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
    assert_eq!(
        capture(
            &mut acceptance,
            "https://example.invalid/sdk",
            &"a".repeat(40)
        )
        .unwrap(),
        json!({ "needs_metadata": true })
    );
    for request in [
        Request::CaptureFixtures {},
        Request::Finish {
            output: root.clone(),
            context: ReceiptContext {
                source: "a".repeat(40),
                fingerprint: None,
                host: "x64".into(),
                os: "test".into(),
                run: None,
                attempt: None,
            },
        },
    ] {
        assert_eq!(
            acceptance.request(request).unwrap_err().to_string(),
            "Verify the Windows Rust Git sources first"
        );
    }
    assert!(!root.join("sdk-windows.json").exists());
}
