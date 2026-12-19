#![cfg(target_os = "macos")]

use sdk_macos_inspector::{
    FrameworkContract, FrameworkMembers, assemble_xcframework, inspect_signed_framework,
};
use std::{
    env,
    ffi::OsStr,
    fs,
    io::{ErrorKind, Write},
    os::unix::fs::symlink,
    path::{Path, PathBuf},
    process::{self, Command, Output, Stdio},
    sync::atomic::{AtomicUsize, Ordering},
};

const MINIMUM_MACOS: &str = "11.0";
const INSTALL_NAME: &str = "@rpath/CInspector.framework/Versions/A/CInspector";
const HEADER: &[u8] =
    b"#define FIXTURE_ABI_VERSION 2u\nint fixture_second(void);\nint fixture_first(void);\n";

static NEXT: AtomicUsize = AtomicUsize::new(0);

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        loop {
            let directory = env::temp_dir().join(format!(
                "sdk-macos-inspector-{}-{}",
                process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            match fs::create_dir(&directory) {
                Ok(()) => return Self(directory),
                Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("Could not create an isolated Mach-O fixture: {error}"),
            }
        }
    }

    fn slice(&self, source: &Path, architecture: &str, minimum_macos: &str) -> PathBuf {
        let library = self.0.join(format!("{architecture}-{minimum_macos}.dylib"));
        let output = Command::new("xcrun")
            .args([
                "clang",
                "-target",
                &format!("{architecture}-apple-macos{minimum_macos}"),
                "-dynamiclib",
                "-fvisibility=hidden",
                "-install_name",
                INSTALL_NAME,
                "-o",
            ])
            .arg(&library)
            .arg(source)
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        library
    }

    fn universal(&self, name: &str, slices: &[&Path]) -> PathBuf {
        let library = self.0.join(name);
        let output = Command::new("xcrun")
            .args(["lipo", "-create", "-output"])
            .arg(&library)
            .args(slices)
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        library
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn inspect_header(library: &Path, install_name: &str, header: &[u8]) -> Output {
    let mut inspector = Command::new(env!("CARGO_BIN_EXE_sdk-macos-inspector"))
        .arg("--inspect-c-header")
        .arg(library)
        .args([
            MINIMUM_MACOS,
            install_name,
            "fixture_",
            "FIXTURE_ABI_VERSION",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    inspector.stdin.take().unwrap().write_all(header).unwrap();
    inspector.wait_with_output().unwrap()
}

fn rejected(output: Output) {
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(!output.stderr.is_empty(), "{output:?}");
}

#[test]
fn verifies_a_native_universal_library_and_rejects_different_contracts() {
    let fixture = Fixture::new();
    let source = fixture.0.join("fixture input.c");
    fs::write(
        &source,
        b"
int fixture_internal(void) { return 1; }
__attribute__((visibility(\"default\"))) int fixture_first(void) { return fixture_internal(); }
__attribute__((visibility(\"default\"))) int fixture_second(void) { return 2; }
",
    )
    .unwrap();
    let arm = fixture.slice(&source, "arm64", MINIMUM_MACOS);
    let intel = fixture.slice(&source, "x86_64", MINIMUM_MACOS);
    let library = fixture.universal("fixture lib.dylib", &[&intel, &arm]);

    let output = inspect_header(&library, INSTALL_NAME, HEADER);
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout, b"2");
    assert!(output.stderr.is_empty(), "{output:?}");
    verify_signed_framework(&fixture, &library);
    verify_assembly(&fixture, [&arm, &intel]);
    rejected(inspect_header(
        &library,
        INSTALL_NAME,
        b"#define FIXTURE_ABI_VERSION 2u\nint fixture_second(void);\n",
    ));
    rejected(inspect_header(
        &library,
        INSTALL_NAME,
        b"#define FIXTURE_ABI_VERSION 2u\n",
    ));
    rejected(inspect_header(
        &library,
        INSTALL_NAME,
        &[HEADER, b"int fixture_internal(void);\n"].concat(),
    ));
    rejected(inspect_header(&library, "@rpath/another.dylib", HEADER));
    rejected(inspect_header(&arm, INSTALL_NAME, HEADER));

    let different_intel = fixture.slice(&source, "x86_64", "12.0");
    let library = fixture.universal("mixed minimum.dylib", &[&arm, &different_intel]);
    rejected(inspect_header(&library, INSTALL_NAME, HEADER));
}

fn verify_assembly(fixture: &Fixture, libraries: [&Path; 2]) {
    let root = fixture.0.canonicalize().unwrap();
    let work = root.join("assembly");
    fs::create_dir(&work).unwrap();
    let output = root.join("CInspector.xcframework");
    let headers = [
        (OsStr::new("fixture.h"), HEADER),
        (
            OsStr::new("nested/other.h"),
            b"/* second header */\n".as_slice(),
        ),
    ];
    let module_map = b"framework module CInspector { header \"fixture.h\" export * }\n";
    let info_plist = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>CInspector</string>
<key>CFBundleIdentifier</key><string>org.example.CInspector</string>
<key>CFBundleName</key><string>CInspector</string>
<key>CFBundlePackageType</key><string>FMWK</string>
<key>CFBundleVersion</key><string>1</string>
<key>MinimumOSVersion</key><string>11.0</string>
</dict></plist>"#;
    let notices = b"Fixture notice.\n";
    assemble_xcframework(
        &output,
        &work,
        OsStr::new("CInspector"),
        libraries,
        FrameworkMembers {
            headers: &headers,
            module_map,
            info_plist,
            notices,
        },
        &env::vars_os().collect(),
    )
    .unwrap();
    let framework = output.join("macos-arm64_x86_64/CInspector.framework");
    for (path, expected) in [
        ("Headers/fixture.h", HEADER),
        ("Headers/nested/other.h", headers[1].1),
        ("Modules/module.modulemap", module_map.as_slice()),
        ("Resources/Info.plist", info_plist.as_slice()),
        ("Resources/ThirdPartyNotices.txt", notices.as_slice()),
    ] {
        assert_eq!(fs::read(framework.join(path)).unwrap(), expected);
    }
    assert_eq!(
        inspect_signed_framework(
            &framework.join("CInspector"),
            &framework,
            HEADER,
            FrameworkContract {
                minimum_macos: OsStr::new(MINIMUM_MACOS),
                install_name: OsStr::new(INSTALL_NAME),
                symbol_prefix: OsStr::new("fixture_"),
                abi_macro: OsStr::new("FIXTURE_ABI_VERSION"),
            },
            Some(2),
            &env::vars_os().collect(),
        ),
        Ok(2)
    );
}

fn verify_signed_framework(fixture: &Fixture, library: &Path) {
    let framework = fixture.0.join("CInspector.framework");
    let version = framework.join("Versions/A");
    fs::create_dir_all(version.join("Resources")).unwrap();
    symlink("A", framework.join("Versions/Current")).unwrap();
    for name in ["CInspector", "Resources"] {
        symlink(
            Path::new("Versions/Current").join(name),
            framework.join(name),
        )
        .unwrap();
    }
    let binary = version.join("CInspector");
    fs::copy(library, &binary).unwrap();
    let info = version.join("Resources/Info.plist");
    let plist = r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>CInspector</string>
<key>CFBundleIdentifier</key><string>org.example.CInspector</string>
<key>CFBundlePackageType</key><string>FMWK</string>
</dict></plist>"#;
    fs::write(&info, plist).unwrap();
    let output = Command::new("codesign")
        .args(["--force", "--sign", "-", "--timestamp=none"])
        .arg(&framework)
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");

    let inspect = |library: &Path, expected_abi| {
        inspect_signed_framework(
            library,
            &framework,
            HEADER,
            FrameworkContract {
                minimum_macos: OsStr::new(MINIMUM_MACOS),
                install_name: OsStr::new(INSTALL_NAME),
                symbol_prefix: OsStr::new("fixture_"),
                abi_macro: OsStr::new("FIXTURE_ABI_VERSION"),
            },
            expected_abi,
            &std::env::vars_os().collect(),
        )
    };
    assert_eq!(inspect(&framework.join("CInspector"), Some(2)), Ok(2));
    assert_eq!(
        inspect(&binary, Some(3)),
        Err("Native ABI receipt differs from the public headers".into())
    );
    assert_eq!(
        inspect(library, None),
        Err("Native framework library escapes its bundle".into())
    );
    fs::write(info, format!("{plist}\n")).unwrap();
    assert!(
        inspect(&binary, None)
            .unwrap_err()
            .starts_with("Native framework signature verification failed")
    );
}
