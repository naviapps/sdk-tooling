use crate::{
    DependencyGraph, Result, graph, read_workspace_lock, remote::require_remote_source,
    verify_retained,
};
use std::{collections::BTreeMap, path::Path};

/// Verify only the locked registry notices selected by the requested Cargo graph.
pub fn verify_selected_notices(
    lock_bytes: &[u8],
    input: &[u8],
    workspace_root: &Path,
) -> Result<()> {
    verify_notices(input, workspace_root, workspace_root, || Ok(lock_bytes))
}

pub fn verify_selected_notices_from_workspace(
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
) -> Result<()> {
    verify_notices(input, workspace_root, cwd, || {
        read_workspace_lock(workspace_root)
    })
}

/// Verify notices directly using the SDK's locked Cargo graph and host tools.
pub fn verify_registry_notices(
    root: &Path,
    packages: Vec<String>,
    targets: Vec<String>,
) -> Result<()> {
    let root = root.canonicalize()?;
    let cargo = std::env::split_paths(&std::env::var_os("PATH").ok_or("Select Cargo on PATH")?)
        .map(|directory| {
            root.join(directory)
                .join(if cfg!(windows) { "cargo.exe" } else { "cargo" })
        })
        .find(|path| path.is_file())
        .ok_or("Select Cargo on PATH")?;
    let mut environment = BTreeMap::new();
    for (key, value) in std::env::vars_os() {
        let key = key
            .into_string()
            .map_err(|_| "Expected a UTF-8 environment name")?;
        let upper = key.to_ascii_uppercase();
        if !["TOKEN", "PASSWORD", "SECRET"]
            .iter()
            .any(|word| upper.contains(word))
            && !matches!(
                upper.as_str(),
                "SSH_AUTH_SOCK" | "GIT_ASKPASS" | "SSH_ASKPASS"
            )
        {
            environment.insert(
                key,
                value
                    .into_string()
                    .map_err(|_| "Expected a UTF-8 environment value")?,
            );
        }
    }
    environment.extend([
        ("GIT_TERMINAL_PROMPT".into(), "0".into()),
        (
            "GIT_CONFIG_GLOBAL".into(),
            if cfg!(windows) { "nul" } else { "/dev/null" }.into(),
        ),
        ("GIT_CONFIG_NOSYSTEM".into(), "1".into()),
        ("CARGO_NET_OFFLINE".into(), "true".into()),
        ("RUSTUP_AUTO_INSTALL".into(), "0".into()),
    ]);
    let request = graph::Request::with_cargo(
        graph::CargoMetadata::with_environment(cargo, environment),
        graph::Selection {
            roots: packages.into_iter().collect(),
            targets: targets.into_iter().collect(),
        },
    );
    verify_notices_request(request, &root, &root, || read_workspace_lock(&root))
}

fn verify_notices<L: AsRef<[u8]>>(
    input: &[u8],
    workspace_root: &Path,
    cwd: &Path,
    read_lock: impl FnOnce() -> Result<L>,
) -> Result<()> {
    let request =
        serde_json::from_slice(input).map_err(|_| "Invalid Cargo notice selection request")?;
    verify_notices_request(request, workspace_root, cwd, read_lock)
}

fn verify_notices_request<L: AsRef<[u8]>>(
    request: graph::Request,
    workspace_root: &Path,
    cwd: &Path,
    read_lock: impl FnOnce() -> Result<L>,
) -> Result<()> {
    let [graph]: [DependencyGraph; 1] = graph::select(workspace_root, cwd, request)?
        .try_into()
        .map_err(|_| "Select one Cargo graph for notice verification")?;
    let lock_bytes = read_lock()?;
    let requests = graph
        .packages
        .iter()
        .filter_map(|package| {
            let source = package.source.as_deref()?;
            (source.starts_with("registry+") || source.starts_with("sparse+")).then(|| {
                require_remote_source(source)?;
                Ok(package.request(source))
            })
        })
        .collect::<Result<Vec<_>>>()?;
    verify_retained(lock_bytes.as_ref(), &requests, workspace_root)
}
