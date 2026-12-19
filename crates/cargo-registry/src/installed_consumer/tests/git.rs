use super::super::{Mode, Pins, Result, fixture_dependencies, verify_lock, verify_metadata};
use crate::git_consumer::Delivery;
use serde_json::json;
use std::{
    env,
    ffi::OsStr,
    fs,
    path::{self, Path},
    process::Command,
};

const ORIGIN: &str = "https://github.com/naviapps/consumer-test.git";

fn write(root: &Path, relative: &str, contents: &str) {
    let path = root.join(relative);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, contents).unwrap();
}

fn run(command: &mut Command) -> String {
    let output = command.output().unwrap();
    assert!(output.status.success(), "{command:?}: {output:?}");
    String::from_utf8(output.stdout).unwrap()
}

fn isolated_git(program: impl AsRef<OsStr>, config: &Path) -> Command {
    let mut command = Command::new(program);
    for (name, _) in env::vars_os() {
        if name
            .to_string_lossy()
            .to_ascii_uppercase()
            .starts_with("GIT_")
        {
            command.env_remove(name);
        }
    }
    command
        .env("GIT_CONFIG_GLOBAL", config)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_ALLOW_PROTOCOL", "file");
    command
}

fn rejected_identity<T>(result: Result<T>, label: &str) {
    let error = result
        .err()
        .expect("Expected Git identity admission to fail");
    assert_eq!(
        error.to_string(),
        format!("The client {label} must retain the exact public SDK Git identities")
    );
}

#[test]
fn admits_one_git_lock_and_the_actual_cargo_feature_modes() {
    let temp = tempfile::tempdir().unwrap();
    let root = path::absolute(temp.path())
        .unwrap()
        .join("consumer with # %");
    let sdk = root.join("sdk");
    write(
        &sdk,
        "Cargo.toml",
        "[workspace]\nresolver = \"3\"\nmembers = [\"recognition\", \"rendering\", \"companion\", \"raster-support\"]\n",
    );
    for (package, manifest) in [
        (
            "recognition",
            "[dependencies]\ncompanion = { path = \"../companion\" }\n",
        ),
        (
            "rendering",
            "[features]\nraster = [\"dep:raster-support\"]\n\
             [dependencies]\nraster-support = { path = \"../raster-support\", optional = true }\n",
        ),
        ("companion", ""),
        ("raster-support", ""),
    ] {
        write(
            &sdk,
            &format!("{package}/Cargo.toml"),
            &format!(
                "[package]\nname = \"{package}\"\nversion = \"1.0.0\"\nedition = \"2024\"\n{manifest}"
            ),
        );
        write(&sdk, &format!("{package}/src/lib.rs"), "");
    }
    let configuration = root.join("gitconfig");
    let git = |arguments: &[&str]| {
        run(isolated_git("git", &configuration)
            .current_dir(&sdk)
            .args([
                "-c",
                "core.hooksPath=.",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
            ])
            .args(arguments))
    };
    git(&["init", "--quiet", "--object-format=sha1", "--template="]);
    git(&["add", "."]);
    git(&["commit", "--quiet", "-m", "Portable SDK fixture"]);
    let revision = git(&["rev-parse", "HEAD"]);
    let revision = revision.trim();
    let identity = format!("git+{ORIGIN}?rev={revision}#{revision}");
    let pins = json!({"git": {"recognition": identity, "rendering": identity}, "registry": {}});
    let mut work_uri = String::from(if cfg!(windows) { "file:///" } else { "file://" });
    for byte in root
        .to_str()
        .unwrap()
        .replace(path::MAIN_SEPARATOR, "/")
        .bytes()
    {
        if byte.is_ascii_alphanumeric() || b":/._~-".contains(&byte) {
            work_uri.push(char::from(byte));
        } else {
            work_uri.push_str(&format!("%{byte:02X}"));
        }
    }
    let tree = git(&["rev-parse", "HEAD^{tree}"]);
    let setup = json!({
        "producer_root": sdk,
        "source": sdk,
        "url": ORIGIN,
        "revision": revision,
        "tree": tree.trim(),
        "dependencies": {},
        "require_dependency_head": false,
        "work_uri": work_uri,
        "pins": pins,
        "optional": ["rendering"],
    });
    let occupied = root.join("occupied");
    let existing_config = "[core]\n\tlongpaths = true\n";
    write(&occupied, "gitconfig", existing_config);
    let mut blocked_setup = setup.clone();
    blocked_setup["work_uri"] = json!(format!("{work_uri}/occupied"));
    let blocked: Delivery = serde_json::from_value(blocked_setup).unwrap();
    let error = blocked.prepare(&occupied).unwrap_err();
    assert!(
        error
            .to_string()
            .starts_with("Cannot create private Rust consumer Git configuration:"),
        "{error}"
    );
    assert_eq!(
        fs::read_to_string(occupied.join("gitconfig")).unwrap(),
        existing_config
    );

    let delivery: Delivery = serde_json::from_value(setup).unwrap();
    let dependencies = fixture_dependencies(&delivery.pins, &delivery.optional).unwrap();
    delivery.prepare(&root).unwrap();
    assert_eq!(
        git(&["ls-remote", "--get-url", ORIGIN]).trim(),
        format!("{work_uri}/sdk.git")
    );
    let client = root.join("client");
    write(
        &client,
        "Cargo.toml",
        &format!(
            "[package]\nname = \"outside-client\"\nversion = \"0.0.0\"\nedition = \"2024\"\n\
             [workspace]\n[features]\ndefault = [\"geometry\"]\ngeometry = [\"dep:rendering\"]\n\
             raster = [\"geometry\", \"rendering/raster\"]\n{}",
            dependencies,
        ),
    );
    write(&client, "src/main.rs", "fn main() {}\n");
    let cargo_home = root.join("cargo-home");
    let cargo = |arguments: &[&str]| {
        run(isolated_git(env!("CARGO"), &configuration)
            .current_dir(&client)
            .env("CARGO_HOME", &cargo_home)
            .env("CARGO_TARGET_DIR", root.join("target"))
            .env("CARGO_NET_GIT_FETCH_WITH_CLI", "true")
            .env(
                "CARGO_NET_OFFLINE",
                if arguments[0] == "generate-lockfile" {
                    "false"
                } else {
                    "true"
                },
            )
            .args(arguments))
    };
    cargo(&["generate-lockfile"]);
    let lock = fs::read_to_string(client.join("Cargo.lock")).unwrap();
    verify_lock(&lock, &delivery.pins).unwrap();
    let mut wrong_pins = Pins {
        git: delivery.pins.git.clone(),
        registry: Default::default(),
    };
    let wrong_identity = format!("git+https://example.org/unrelated?rev={revision}#{revision}");
    wrong_pins.git.insert("recognition".into(), wrong_identity);
    rejected_identity(verify_lock(&lock, &wrong_pins), "Cargo.lock");

    let roots = [client.clone(), cargo_home.clone()];
    for (feature, packages, expected) in [
        (
            "",
            ["recognition"].as_slice(),
            ["companion", "recognition"].as_slice(),
        ),
        (
            "geometry",
            &["recognition", "rendering"],
            &["companion", "recognition", "rendering"],
        ),
        (
            "raster",
            &["recognition", "rendering"],
            &["companion", "raster-support", "recognition", "rendering"],
        ),
    ] {
        let mut arguments = vec![
            "metadata",
            "--locked",
            "--offline",
            "--format-version",
            "1",
            "--no-default-features",
        ];
        if !feature.is_empty() {
            arguments.extend(["--features", feature]);
        }
        let metadata = cargo(&arguments);
        let raster = feature == "raster";
        let mut mode = Mode {
            public_packages: ["recognition".into(), "rendering".into()].into(),
            packages: packages.iter().map(|name| (*name).to_owned()).collect(),
            required_packages: Default::default(),
            excluded_packages: Default::default(),
            required_features: Default::default(),
            excluded_features: Default::default(),
            excluded_package_affixes: Default::default(),
        };
        let raster_feature = ("rendering".into(), "raster".into());
        if raster {
            mode.required_packages.insert("raster-support".into());
            mode.required_features.insert(raster_feature);
        } else {
            mode.excluded_packages.insert("raster-support".into());
            mode.excluded_features.insert(raster_feature);
        }
        let verify =
            |pins: &Pins, mode: &Mode| verify_metadata(&metadata, &roots, pins, Some(mode), false);
        let resolution = verify(&delivery.pins, &mode).unwrap();
        assert_eq!(resolution.package_count, expected.len() + 1);
        assert_eq!(resolution.normal_dependencies.unwrap(), expected);
        assert!(resolution.graph_error.is_none());
        assert!(resolution.binary.is_none());
        if feature.is_empty() {
            mode.packages.insert("rendering".into());
            rejected_identity(verify(&delivery.pins, &mode), "Cargo metadata");
            mode.packages.remove("rendering");
        }
        rejected_identity(verify(&wrong_pins, &mode), "Cargo metadata");
    }
}
