use serde_json::{Value, json};
use std::{
    env,
    ffi::OsStr,
    fs,
    path::{self, Path},
    process::{Command, Output, Stdio},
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

fn request(body: &Value) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_sdk-cargo-registry"))
        .arg("installed-consumer")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    serde_json::to_writer(command.stdin.take().unwrap(), body).unwrap();
    command.wait_with_output().unwrap()
}

fn admitted(body: &Value) -> Value {
    let output = request(body);
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty());
    serde_json::from_slice(&output.stdout).unwrap()
}

fn rejected_identity(body: &Value, label: &str) {
    let output = request(body);
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty());
    assert_eq!(
        output.stderr,
        format!("The client {label} must retain the exact public SDK Git identities\n").as_bytes()
    );
}

#[test]
fn admits_one_git_lock_and_the_actual_cargo_feature_modes() {
    let temp = tempfile::tempdir().unwrap();
    let root = path::absolute(temp.path()).unwrap();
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
    let dependencies = admitted(&json!({
        "operation": "fixture-dependencies",
        "pins": pins,
        "optional": ["rendering"],
    }));
    let client = root.join("client");
    write(
        &client,
        "Cargo.toml",
        &format!(
            "[package]\nname = \"outside-client\"\nversion = \"0.0.0\"\nedition = \"2024\"\n\
             [workspace]\n[features]\ndefault = [\"geometry\"]\ngeometry = [\"dep:rendering\"]\n\
             raster = [\"geometry\", \"rendering/raster\"]\n{}",
            dependencies.as_str().unwrap(),
        ),
    );
    write(&client, "src/main.rs", "fn main() {}\n");
    let sdk_path = sdk.to_str().unwrap().replace(path::MAIN_SEPARATOR, "/");
    git(&[
        "config",
        "--file",
        configuration.to_str().unwrap(),
        "--add",
        &format!("url.{sdk_path}.insteadOf"),
        ORIGIN,
    ]);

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
    let mut lock_request =
        json!({"operation": "verify", "pins": pins, "lock": lock, "windows": false});
    assert!(admitted(&lock_request).is_null());
    let wrong_identity = format!("git+https://example.org/unrelated?rev={revision}#{revision}");
    lock_request["pins"]["git"]["recognition"] = json!(wrong_identity);
    rejected_identity(&lock_request, "Cargo.lock");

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
        let raster_packages = ["raster-support"];
        let raster_features = [("rendering", "raster")];
        let raster = feature == "raster";
        let mut verification = json!({
            "operation": "verify",
            "pins": pins,
            "metadata": metadata,
            "roots": [client, cargo_home],
            "mode": {
                "public_packages": ["recognition", "rendering"],
                "packages": packages,
                "required_packages": if raster { raster_packages.as_slice() } else { &[] },
                "excluded_packages": if raster { &[] } else { raster_packages.as_slice() },
                "required_features": if raster { raster_features.as_slice() } else { &[] },
                "excluded_features": if raster { &[] } else { raster_features.as_slice() },
                "excluded_package_affixes": [],
            },
            "windows": false,
        });
        let resolution = admitted(&verification);
        assert_eq!(resolution["package_count"], json!(expected.len() + 1));
        assert_eq!(resolution["normal_dependencies"], json!(expected));
        assert!(resolution["graph_error"].is_null());
        assert!(resolution["binary"].is_null());
        if feature.is_empty() {
            verification["mode"]["packages"] = json!(["recognition", "rendering"]);
            rejected_identity(&verification, "Cargo metadata");
            verification["mode"]["packages"] = json!(packages);
        }
        verification["pins"]["git"]["recognition"] = json!(wrong_identity);
        rejected_identity(&verification, "Cargo metadata");
    }
}
