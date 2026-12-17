use serde_json::{Value, json};
use std::ffi::OsString;
use std::fs;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Output, Stdio};
use std::{env, fs::OpenOptions};

const PORTABLE: &str = "void fixture_run(void);\n";
const WINDOWS: &str = "void fixture_windows_run(void);\n";
const TEST_ROOT: &str = "SDK_DECLARATIONS_TEST_ROOT";
const FILTERED_TARGET: &str = "x86_64-pc-windows-msvc";

fn main() {
    if let Some(root) = env::var_os(TEST_ROOT) {
        let arguments: Vec<_> = env::args_os().skip(1).collect();
        let root = Path::new(&root);
        if arguments.first().is_some_and(|first| first == "metadata") {
            fake_metadata(root, &arguments);
        } else {
            fake_cbindgen(root, &arguments);
        }
        return;
    }
    stages_validated_declarations_as_one_batch();
}

fn fake_metadata(root: &Path, arguments: &[OsString]) {
    assert_eq!(
        &arguments[..5],
        [
            "metadata",
            "--locked",
            "--all-features",
            "--format-version",
            "1"
        ]
    );
    let selection = match &arguments[5..] {
        [] => "all",
        [flag, target] if flag == "--filter-platform" && target == FILTERED_TARGET => {
            FILTERED_TARGET
        }
        other => panic!("unexpected metadata arguments: {other:?}"),
    };
    writeln!(
        OpenOptions::new()
            .create(true)
            .append(true)
            .open(root.join("metadata.log"))
            .unwrap(),
        "{selection}",
    )
    .unwrap();
    println!("{}", json!({ "selection": selection }));
}

fn fake_cbindgen(root: &Path, arguments: &[OsString]) {
    if arguments == ["--version"] {
        println!("cbindgen 0.29.10");
        return;
    }
    assert_eq!(arguments[0], "--config");
    let config = Path::new(&arguments[1]);
    let name = config.parent().unwrap().file_name().unwrap();
    if name == "beta" && root.join("fail").is_file() {
        std::process::exit(7);
    }
    if config.file_name().unwrap() == "cbindgen-windows.toml" {
        assert_eq!(arguments.len(), 3);
        assert_eq!(Path::new(&arguments[2]).file_name().unwrap(), "windows.rs");
        print!("{}", WINDOWS.replace('\n', "\r\n"));
        return;
    }
    assert_eq!(arguments[2], "--crate");
    assert_eq!(arguments[3], name);
    assert_eq!(arguments[4], "--metadata");
    let snapshot: Value = serde_json::from_slice(&fs::read(&arguments[5]).unwrap()).unwrap();
    assert_eq!(
        snapshot["selection"],
        if name == "gamma" {
            FILTERED_TARGET
        } else {
            "all"
        }
    );
    print!("{PORTABLE}");
}

fn stages_validated_declarations_as_one_batch() {
    let workspace = tempfile::Builder::new()
        .prefix("declarations test ")
        .tempdir()
        .unwrap();
    let root = workspace.path().canonicalize().unwrap();
    let tools = root.join("tool directory");
    fs::create_dir(&tools).unwrap();
    let executable = env::current_exe().unwrap();
    fs::copy(
        &executable,
        tools.join(format!("cargo{}", env::consts::EXE_SUFFIX)),
    )
    .unwrap();
    let cbindgen = tools.join(format!("cbindgen{}", env::consts::EXE_SUFFIX));
    let path = env::join_paths([&tools]).unwrap();

    let products: Vec<_> = [("alpha", "CAlpha"), ("beta", "CBeta"), ("gamma", "CGamma")]
        .into_iter()
        .map(|(name, module)| {
            let ffi = format!("crates/{name}");
            let mut config = String::from("language = \"C\"\n");
            if name == "gamma" {
                config.push_str("only_target_dependencies = true\n");
            }
            config.push_str("[parse]\nparse_deps = true\n");
            write(&root.join(&ffi).join("cbindgen.toml"), config);
            write(&root.join(&ffi).join("src/lib.rs"), "");
            json!({
                "ffi": ffi,
                "package": name,
                "module": module,
                "prefix": format!("{name}_"),
                "umbrella": name != "beta"
            })
        })
        .collect();
    write(
        &root.join("crates/alpha/cbindgen-windows.toml"),
        "language = \"C\"\n",
    );
    write(&root.join("crates/alpha/src/windows.rs"), "");

    let invoke =
        |operation: &str, input: &Value, verify: bool, cbindgen: Option<&Path>| -> Output {
            let mut command = Command::new(env!("CARGO_BIN_EXE_sdk-c-declarations"));
            command
                .arg(operation)
                .arg("--root")
                .arg(&root)
                .env("PATH", &path)
                .env("TARGET", FILTERED_TARGET)
                .env(TEST_ROOT, &root)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            if let Some(cbindgen) = cbindgen {
                command.arg("--cbindgen").arg(cbindgen);
            }
            if verify {
                command.arg("--verify");
            }
            let mut child = command.spawn().unwrap();
            serde_json::to_writer(child.stdin.take().unwrap(), input).unwrap();
            child.wait_with_output().unwrap()
        };
    let alpha_header = root.join("crates/alpha/include/alpha.h");
    let alpha_map = root.join("crates/alpha/module.modulemap");
    let map = "framework module CAlpha {\n  umbrella header \"alpha.h\"\n  export *\n}\n";
    let declarations: Value = serde_json::from_slice(&assert_success(invoke(
        "render",
        &products[0],
        false,
        Some(&executable),
    )))
    .unwrap();
    assert_eq!(
        declarations,
        json!({ "header": PORTABLE, "module_map": map })
    );
    assert!(!alpha_header.exists());
    assert!(!alpha_map.exists());
    assert_eq!(
        fs::read_to_string(root.join("metadata.log")).unwrap(),
        "all\n"
    );
    fs::remove_file(root.join("metadata.log")).unwrap();

    let batch = Value::Array(products);
    let manifest = root.join("mise.toml");
    write(&manifest, "[tools]\n\"cargo:cbindgen\" = \"0.29.1\"\n");
    let missing = invoke("stage", &batch, false, None);
    assert!(!missing.status.success());
    assert!(String::from_utf8_lossy(&missing.stderr).contains("Missing cbindgen"));
    fs::copy(&executable, cbindgen).unwrap();
    let wrong_version = invoke("stage", &batch, false, None);
    assert!(!wrong_version.status.success());
    assert!(
        String::from_utf8_lossy(&wrong_version.stderr).contains("cbindgen differs from mise.toml")
    );
    assert!(!alpha_header.exists());
    assert!(!root.join("metadata.log").exists());

    write(
        &manifest,
        "# 開発ツール\n[tools]\n\"cargo:cbindgen\" = { version = \"0.29.10\" }\n",
    );
    assert_success(invoke("stage", &batch, false, None));
    assert_eq!(
        fs::read_to_string(root.join("metadata.log")).unwrap(),
        format!("all\n{FILTERED_TARGET}\n")
    );
    assert_eq!(fs::read_to_string(&alpha_header).unwrap(), PORTABLE);
    assert_eq!(fs::read_to_string(&alpha_map).unwrap(), map);
    assert_eq!(
        fs::read_to_string(root.join("crates/alpha/include/windows/alpha_windows.h")).unwrap(),
        WINDOWS
    );
    assert!(
        fs::read_to_string(root.join("crates/beta/module.modulemap"))
            .unwrap()
            .contains("  header \"beta.h\"\n")
    );

    write(&alpha_header, "previous header\n");
    write(&root.join("fail"), "");
    let failed = invoke("stage", &batch, false, None);
    assert!(!failed.status.success());
    assert!(String::from_utf8_lossy(&failed.stderr).contains("cbindgen failed"));
    assert_eq!(
        fs::read_to_string(&alpha_header).unwrap(),
        "previous header\n"
    );
    fs::remove_file(root.join("fail")).unwrap();

    for (name, module) in [("alpha", "CAlpha"), ("beta", "CBeta"), ("gamma", "CGamma")] {
        let framework = root.join(format!(
            "Artifacts/{module}.xcframework/macos-arm64_x86_64/{module}.framework/Versions/A"
        ));
        write(&framework.join(format!("Headers/{name}.h")), PORTABLE);
        write(
            &framework.join("Modules/module.modulemap"),
            fs::read(root.join(format!("crates/{name}/module.modulemap"))).unwrap(),
        );
    }
    let installed_map = root.join("Artifacts/CAlpha.xcframework/macos-arm64_x86_64/CAlpha.framework/Versions/A/Modules/module.modulemap");
    write(&installed_map, "different module map\n");
    let mismatch = invoke("stage", &batch, true, None);
    assert!(!mismatch.status.success());
    assert!(String::from_utf8_lossy(&mismatch.stderr).contains("Modules/module.modulemap"));
    assert_eq!(
        fs::read_to_string(&alpha_header).unwrap(),
        "previous header\n"
    );
    write(&installed_map, map);
    assert_success(invoke("stage", &batch, true, None));
    assert_eq!(fs::read_to_string(&alpha_header).unwrap(), PORTABLE);
}

fn write(path: &Path, bytes: impl AsRef<[u8]>) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, bytes).unwrap();
}

fn assert_success(output: Output) -> Vec<u8> {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    output.stdout
}
