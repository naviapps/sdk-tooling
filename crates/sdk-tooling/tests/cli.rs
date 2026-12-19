use std::{fs, process::Command};

#[test]
fn installed_cli_runs_declared_commands_without_a_tooling_checkout() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path().canonicalize().unwrap();
    let cli = || {
        let mut command = Command::new(env!("CARGO_BIN_EXE_sdk-tooling"));
        command.current_dir(&root);
        command
    };
    let manifest = root.join("sdk-tooling.toml");
    fs::write(
        &manifest,
        format!(
            "[distribution.{}]\ncommands = [['sdk-tooling', '--version']]\n",
            std::env::consts::OS
        ),
    )
    .unwrap();
    let plan = cli().args(["distribution", "plan"]).output().unwrap();
    assert!(plan.status.success(), "{plan:?}");
    assert!(String::from_utf8_lossy(&plan.stdout).contains("sdk-tooling"));
    let check = cli().args(["distribution", "check"]).output().unwrap();
    assert!(check.status.success(), "{check:?}");
    assert!(String::from_utf8_lossy(&check.stdout).contains("sdk-tooling 0.1.0"));
    for subcommand in ["quality", "rust-c-consumers"] {
        let outcome = cli().args([subcommand, "--help"]).output().unwrap();
        assert!(outcome.status.success(), "{subcommand}: {outcome:?}");
    }
    fs::write(&manifest, format!("[distribution.{}]\ncommands = [['sdk-tooling', '--invalid'], ['sdk-tooling', '--version']]\n", std::env::consts::OS)).unwrap();
    let failed = cli().args(["distribution", "check"]).output().unwrap();
    assert!(!failed.status.success());
    assert!(!String::from_utf8_lossy(&failed.stdout).contains("sdk-tooling 0.1.0"));
}
