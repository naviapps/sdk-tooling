#![cfg(target_os = "macos")]

use std::{
    env, fs,
    io::{ErrorKind, Write},
    path::{Path, PathBuf},
    process::{self, Command, Output, Stdio},
    sync::atomic::{AtomicUsize, Ordering},
};

const MINIMUM_MACOS: &str = "11.0";
const INSTALL_NAME: &str = "@rpath/CInspector.framework/Versions/A/CInspector";
const EXPORTS: &[u8] = b"_fixture_second\0_fixture_first\0";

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

fn inspect(library: &Path, minimum: &str, install_name: &str, exports: &[u8]) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_sdk-macos-inspector"));
    command.arg(library).args([minimum, install_name]);
    run_inspector(&mut command, exports)
}

fn inspect_header(library: &Path, header: &[u8]) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_sdk-macos-inspector"));
    command.arg("--inspect-c-header").arg(library).args([
        MINIMUM_MACOS,
        INSTALL_NAME,
        "fixture_",
        "FIXTURE_ABI_VERSION",
    ]);
    run_inspector(&mut command, header)
}

fn run_inspector(command: &mut Command, request: &[u8]) -> Output {
    let mut inspector = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    inspector.stdin.take().unwrap().write_all(request).unwrap();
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

    let output = inspect(&library, MINIMUM_MACOS, INSTALL_NAME, EXPORTS);
    assert!(output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    let output = inspect_header(
        &library,
        b"#define FIXTURE_ABI_VERSION 2u\nint fixture_second(void);\nint fixture_first(void);\n",
    );
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout, b"2\0fixture_first\0fixture_second");
    assert!(output.stderr.is_empty(), "{output:?}");
    rejected(inspect_header(
        &library,
        b"#define FIXTURE_ABI_VERSION 2u\nint fixture_second(void);\n",
    ));
    rejected(inspect_header(
        &library,
        b"#define FIXTURE_ABI_VERSION 2u\n",
    ));
    for exports in [
        b"_fixture_first\0".as_slice(),
        b"_fixture_first\0_fixture_second\0_fixture_internal\0",
    ] {
        rejected(inspect(&library, MINIMUM_MACOS, INSTALL_NAME, exports));
    }
    rejected(inspect(
        &library,
        MINIMUM_MACOS,
        "@rpath/another.dylib",
        EXPORTS,
    ));
    rejected(inspect(&arm, MINIMUM_MACOS, INSTALL_NAME, EXPORTS));

    let different_intel = fixture.slice(&source, "x86_64", "12.0");
    let library = fixture.universal("mixed minimum.dylib", &[&arm, &different_intel]);
    rejected(inspect(&library, MINIMUM_MACOS, INSTALL_NAME, EXPORTS));
}
