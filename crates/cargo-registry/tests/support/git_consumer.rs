use std::{
    env,
    ffi::OsStr,
    fs,
    path::{Path, PathBuf},
    process::Command,
};

pub fn init(path: &Path) -> PathBuf {
    fs::create_dir(path).unwrap();
    git(
        path,
        ["init", "--quiet", "--object-format=sha1", "--template="],
    );
    PathBuf::from(git(path, ["rev-parse", "--show-toplevel"]))
}

pub fn git(root: &Path, args: impl IntoIterator<Item = impl AsRef<OsStr>>) -> String {
    let null = if cfg!(windows) { "nul" } else { "/dev/null" };
    let mut command = Command::new("git");
    for (name, _) in env::vars_os() {
        if name
            .to_string_lossy()
            .to_ascii_uppercase()
            .starts_with("GIT_")
        {
            command.env_remove(name);
        }
    }
    let output = command
        .current_dir(root)
        .env("GIT_CONFIG_GLOBAL", null)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .args([
            "-c",
            &format!("core.hooksPath={null}"),
            "-c",
            "core.longpaths=true",
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=SDK Tooling Fixture",
            "-c",
            "user.email=fixture@example.invalid",
        ])
        .args(args)
        .output()
        .unwrap();
    assert!(output.status.success(), "{command:?}: {output:?}");
    String::from_utf8(output.stdout)
        .unwrap()
        .trim_end()
        .to_owned()
}

pub fn write(root: &Path, relative: &str, data: &[u8]) {
    let path = root.join(relative);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, data).unwrap();
}

pub fn commit(root: &Path) {
    git(root, ["add", "--all"]);
    git(root, ["commit", "--quiet", "-m", "Fixture"]);
}

pub fn head(root: &Path) -> String {
    git(root, ["rev-parse", "HEAD"])
}
