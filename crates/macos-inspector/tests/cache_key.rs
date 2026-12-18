#![cfg(target_os = "macos")]

use std::fs::{self, File};
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use serde_json::{Value, json};

const COMMITTED: &str = "[tasks.sdk-tooling]\nrun = \"uvx sdk-tooling\"\n";

struct Fixture {
    _temp: tempfile::TempDir,
    root: PathBuf,
    toolchain: PathBuf,
    bin: PathBuf,
    checkout: PathBuf,
    env: std::collections::BTreeMap<String, String>,
    product: Option<&'static str>,
    mise_env: Value,
}

fn script(directory: &Path, name: &str, body: &str) {
    let path = directory.join(name);
    fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}

impl Fixture {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let toolchain = root.join("toolchain");
        let bin = toolchain.join("bin");
        fs::create_dir_all(&bin).unwrap();
        for target in ["aarch64-apple-darwin", "x86_64-apple-darwin"] {
            let library = toolchain.join("lib/rustlib").join(target).join("lib");
            fs::create_dir_all(&library).unwrap();
            File::create(library.join("libstd.rlib")).unwrap();
        }
        for tool in [
            "sh", "python", "python3", "uvx", "cargo", "cbindgen", "cc", "codesign",
        ] {
            script(&bin, tool, "printf 'tool version\\n'");
        }
        script(
            &bin,
            "git",
            "printf '[tasks.sdk-tooling]\\nrun = \"uvx sdk-tooling\"\\n'",
        );
        script(
            &bin,
            "mise",
            r#"case "$1" in
                 tasks) printf '{"source":"%s/mise.toml","config_sources":["%s/mise.toml"],"dir":"%s","run":["uvx sdk-tooling"],"cache":{"enabled":false}}\n' "$PWD" "$PWD" "$PWD";;
                 settings) printf 'sh -o errexit -c\n';;
                 env) printf '%s\n' "$FIXTURE_MISE_ENV";;
                 exec) [ "${FIXTURE_NO_JOBS:-}" != YES ] && printf '%s\n' "$CARGO_BUILD_JOBS";;
                 *) exit 1;;
               esac"#,
        );
        script(
            &bin,
            "rustc",
            r#"case "$1" in
                 --print) printf '%s\n' "$FIXTURE_SYSROOT";;
                 -vV) printf 'rustc version\n';;
                 *) exit 1;;
               esac"#,
        );
        script(
            &bin,
            "xcrun",
            r#"case "$1" in
                 --find) printf '%s/bin/cc\n' "$FIXTURE_SYSROOT";;
                 *) printf 'Xcode and SDK version\n';;
               esac"#,
        );
        let mut fixture = Self {
            _temp: temp,
            checkout: PathBuf::new(),
            env: [
                ("HOME".into(), root.to_string_lossy().into_owned()),
                ("PATH".into(), bin.to_string_lossy().into_owned()),
                ("RUSTUP_TOOLCHAIN".into(), "1.100.0".into()),
                (
                    "FIXTURE_SYSROOT".into(),
                    toolchain.to_string_lossy().into_owned(),
                ),
            ]
            .into(),
            root,
            toolchain,
            bin,
            product: None,
            mise_env: json!({}),
        };
        fixture.select_checkout("first");
        fixture
    }

    fn select_checkout(&mut self, name: &str) {
        self.checkout = self.root.join(name);
        fs::create_dir(&self.checkout).unwrap();
        fs::write(self.checkout.join("mise.toml"), COMMITTED).unwrap();
    }

    fn key(&self) -> Option<String> {
        let mut child = Command::new(env!("CARGO_BIN_EXE_sdk-macos-cache"))
            .env_clear()
            .envs(&self.env)
            .env("FIXTURE_MISE_ENV", self.mise_env.to_string())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let input = json!({
            "checkout": self.checkout,
            "directory": self.root.join("cache"),
            "package": "fixture-sdk",
            "products": [["Example.xcframework", "example.build.json"]],
            "revision": "1".repeat(40),
            "producer": "2".repeat(40),
            "product": self.product,
            "tooling": {},
        });
        child
            .stdin
            .take()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        let output = child.wait_with_output().unwrap();
        output.status.success().then(|| {
            let response: Value = serde_json::from_slice(&output.stdout).unwrap();
            response["key"].as_str().unwrap().to_owned()
        })
    }
}

#[test]
fn matches_across_checkout_paths_and_invalidates_producer_inputs() {
    let mut fixture = Fixture::new();
    let initial = fixture.key().unwrap();
    fixture.select_checkout("second");
    assert_eq!(fixture.key().unwrap(), initial);
    fixture.product = Some("recognition");
    let product = fixture.key().unwrap();
    assert_ne!(product, initial);
    fixture.product = None;
    script(&fixture.bin, "cargo", "printf 'different tool version\\n'");
    let compiler = fixture.key().unwrap();
    assert_ne!(compiler, initial);
    fs::write(
        fixture
            .toolchain
            .join("lib/rustlib/x86_64-apple-darwin/lib/libstd.rlib"),
        "new runtime",
    )
    .unwrap();
    assert_ne!(fixture.key().unwrap(), compiler);
}

#[test]
fn path_order_is_significant_when_command_lookup_changes() {
    let mut fixture = Fixture::new();
    let first = fixture.root.join("path-first");
    let second = fixture.root.join("path-second");
    for (directory, name) in [(&first, "tool-a"), (&second, "tool-b")] {
        fs::create_dir(directory).unwrap();
        script(directory, name, "exit 0");
    }
    let path =
        |a: &Path, b: &Path| format!("{}:{}:{}", fixture.bin.display(), a.display(), b.display());
    fixture.mise_env["PATH"] = json!(path(&first, &second));
    let before = fixture.key().unwrap();
    fixture.mise_env["PATH"] = json!(path(&second, &first));
    assert_eq!(fixture.key().unwrap(), before);
    script(&second, "tool-a", "exit 0");
    let reversed = fixture.key().unwrap();
    fixture.mise_env["PATH"] = json!(path(&first, &second));
    assert_ne!(fixture.key().unwrap(), reversed);
}

#[test]
fn refuses_unsupported_environments_and_hashes_the_job_count_spelling() {
    let mut fixture = Fixture::new();
    let initial = fixture.key().unwrap();
    fixture.env.insert("CARGO_BUILD_JOBS".into(), "2".into());
    let two = fixture.key().unwrap();
    assert_ne!(initial, two);
    for jobs in ["02", "+2"] {
        fixture.env.insert("CARGO_BUILD_JOBS".into(), jobs.into());
        assert_ne!(fixture.key().unwrap(), two);
    }
    for jobs in ["", "0", "-1", "default", "2.0", "٢", "2147483648"] {
        fixture.env.insert("CARGO_BUILD_JOBS".into(), jobs.into());
        assert!(fixture.key().is_none());
    }
    fixture.env.insert("CARGO_BUILD_JOBS".into(), "2".into());
    fixture.env.insert("FIXTURE_NO_JOBS".into(), "YES".into());
    assert!(fixture.key().is_none());
    fixture.env.remove("FIXTURE_NO_JOBS");
    fixture.env.remove("CARGO_BUILD_JOBS");
    for variable in [
        "RUSTC_WRAPPER",
        "CARGO_ENCODED_RUSTFLAGS",
        "SDKROOT",
        "SOURCE_DATE_EPOCH",
    ] {
        fixture.mise_env = json!({variable: "override"});
        assert!(fixture.key().is_none());
    }
    fixture.mise_env = json!({});
    let original_path = fixture.env["PATH"].clone();
    fixture
        .env
        .insert("PATH".into(), format!("relative:{original_path}"));
    assert!(fixture.key().is_none());
    fixture.env.insert("PATH".into(), original_path);
    fs::create_dir(fixture.checkout.join(".cargo")).unwrap();
    fs::write(fixture.checkout.join(".cargo/config.toml"), "").unwrap();
    assert!(fixture.key().is_none());
}

#[test]
fn refuses_modified_checkout_configuration() {
    let fixture = Fixture::new();
    assert!(fixture.key().is_some());
    fs::write(
        fixture.checkout.join("mise.toml"),
        format!("{COMMITTED}# modified"),
    )
    .unwrap();
    assert!(fixture.key().is_none());
}
