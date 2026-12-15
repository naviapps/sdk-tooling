use std::{
    env, fs,
    io::ErrorKind,
    path::{Path, PathBuf},
    process::{self, Command, Output, Stdio},
    sync::atomic::{AtomicUsize, Ordering},
};

static NEXT: AtomicUsize = AtomicUsize::new(0);

struct Rules(PathBuf);

impl Rules {
    fn new() -> Self {
        loop {
            let directory = env::temp_dir().join(format!(
                "sdk-dep-info-{}-{}",
                process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            match fs::create_dir(&directory) {
                Ok(()) => return Self(directory),
                Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("Could not create an isolated rule directory: {error}"),
            }
        }
    }

    fn write(&self, name: &str, bytes: &[u8]) -> PathBuf {
        let path = self.0.join(name);
        fs::write(&path, bytes).unwrap();
        path
    }

    fn compiler_rule(&self, source: &Path, name: &str) -> PathBuf {
        let path = self.0.join(name);
        let output = Command::new(env::var_os("RUSTC").unwrap_or_else(|| "rustc".into()))
            .current_dir(&self.0)
            .args([
                "--edition=2024",
                "--crate-name",
                "sdk_dep_info_fixture",
                "--crate-type",
                "lib",
                "--emit=dep-info",
                "-o",
            ])
            .arg(&path)
            .arg(source)
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        path
    }

    fn read(&self, required: &str, files: &[&Path]) -> Output {
        Command::new(env!("CARGO_BIN_EXE_sdk-macos-inspector"))
            .arg("--production-sources")
            .arg(&self.0)
            .args(["target", required])
            .args(files)
            .stdin(Stdio::null())
            .output()
            .unwrap()
    }
}

impl Drop for Rules {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn preserves_spaces_and_unicode_in_compiler_generated_rules() {
    let rules = Rules::new();
    let source = r#"#[path = "gesture \u{a0}空\u{2028} module.rs"] mod shared;
pub use shared::probe;
"#;
    let first = rules.write("first input.rs", source.as_bytes());
    let second = rules.write("second input.rs", source.as_bytes());
    let shared = rules.write(
        "gesture \u{a0}空\u{2028} module.rs",
        b"pub fn probe() -> u32 { 1 }\n",
    );
    let first_rule = rules.compiler_rule(&first, "first output.d");
    let second_rule = rules.compiler_rule(&second, "second output.d");

    let output = rules.read("first input.rs", &[&first_rule, &second_rule]);
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    let text = String::from_utf8(output.stdout).unwrap();
    let selected: Vec<_> = text
        .split('\0')
        .map(|name| rules.0.join(name).canonicalize().unwrap())
        .collect();
    let expected = [&first, &shared, &second].map(|path| path.canonicalize().unwrap());
    assert_eq!(selected, expected);
}

#[test]
fn merges_crlf_and_lone_cr_rules_in_path_order() {
    let rules = Rules::new();
    let first = rules.write(
        "first rule.d",
        b"# compiler comment\r\noutput: first.rs \\\r\n target/generated.rs\r\n",
    );
    let second = rules.write(
        "second rule.d",
        b"# compiler comment\routput: second.rs \\\r with\\ space.rs\r",
    );

    let output = rules.read("first.rs", &[&first, &second]);
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(output.stdout, b"first.rs\0second.rs\0with space.rs");
}

#[test]
fn reports_only_the_failed_read_and_withholds_earlier_output() {
    let rules = Rules::new();
    let first = rules.write("first rule.d", b"output: first.rs\n");
    let malformed = rules.write("依存 malformed.d", b"output: invalid\xff");
    let missing = rules.0.join("missing last.d");

    for failed in [&malformed, &missing] {
        let output = rules.read("first.rs", &[&first, failed]);
        assert_eq!(output.status.code(), Some(1), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert!(
            stderr.contains(failed.file_name().unwrap().to_str().unwrap()),
            "{stderr}"
        );
        assert!(!stderr.contains("first rule.d"), "{stderr}");
    }
}

#[test]
fn rejects_a_malformed_later_rule_without_publishing_an_inventory() {
    let rules = Rules::new();
    let first = rules.write("first rule.d", b"output: first.rs\n");
    let invalid = rules.write("invalid rule.d", b"missing rule\n");
    let output = rules.read("first.rs", &[&first, &invalid]);
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
}
