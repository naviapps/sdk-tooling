use super::*;

#[test]
fn data_paths_exclude_release_history_and_respect_the_callers_scope() {
    let files = [
        "CHANGELOG.md",
        "Notes/history-extra.json",
        "README.md",
        "Guide.docc/usage.md",
        "abc-changelog.md",
        "fixtures/example.yaml",
        "package.jsonc",
        "package.toml",
        "script.py",
        "workflows/build.yml",
    ]
    .map(str::to_owned);

    assert_eq!(
        data_paths(&files, |_| true),
        [
            "README.md",
            "Guide.docc/usage.md",
            "abc-changelog.md",
            "fixtures/example.yaml",
            "package.jsonc",
            "package.toml",
            "workflows/build.yml",
        ]
    );
    assert_eq!(
        data_paths(&files, |path| !path.starts_with("fixtures")),
        [
            "README.md",
            "Guide.docc/usage.md",
            "abc-changelog.md",
            "package.jsonc",
            "package.toml",
            "workflows/build.yml",
        ]
    );
}

#[test]
fn sdk_prefers_the_first_selected_dprint_configuration() {
    let root = tempfile::tempdir().unwrap();
    fs::write(root.path().join("dprint.json"), "{}").unwrap();
    let files = [".config/dprint.json", ".dprint.json", "dprint.jsonc"].map(str::to_owned);
    assert_eq!(
        selected_policy(&files, &DPRINT_CONFIGS),
        Some(Path::new("dprint.jsonc"))
    );
    assert_eq!(selected_policy(&files[2..], &DPRINT_CONFIGS[2..]), None);
}

#[test]
fn dprint_arguments_keep_selected_names_literal() {
    assert_eq!(
        dprint_file_argument("!group/[name]*?{a,b}.md").unwrap(),
        "./!group/[[]name[]][*][?][{]a,b[}].md"
    );
    assert_eq!(
        dprint_file_argument("tools/new 日本語.md").unwrap(),
        "./tools/new 日本語.md"
    );
    assert!(dprint_file_argument(r"looks\like/a-directory.md").is_err());
}

#[test]
fn embedded_policy_is_available_for_the_child_and_removed_afterwards() {
    let path = {
        let configuration = Configuration::bundled("dprint.json", DPRINT_POLICY).unwrap();
        assert_eq!(fs::read(configuration.path()).unwrap(), DPRINT_POLICY);
        configuration.path().to_owned()
    };
    assert!(!path.exists());
}

#[test]
fn sdk_workflows_use_selected_workflows_and_composite_actions() {
    let files = [
        ".github/actions/build/action.yaml",
        ".github/actions/build/metadata.yaml",
        ".github/workflows/.ci.yml",
        ".github/workflows/nested/test.yml",
        ".github/workflows/readme.md",
        ".github/workflowsets/wrong.yml",
    ]
    .map(str::to_owned);
    assert_eq!(
        sdk_workflow_paths(&files),
        [
            ".github/actions/build/action.yaml",
            ".github/workflows/.ci.yml",
            ".github/workflows/nested/test.yml",
        ]
    );
    assert_eq!(
        file_arguments(&["-tool.py", "tools/new 日本語.py"]).collect::<Vec<_>>(),
        ["./-tool.py", "./tools/new 日本語.py"]
    );
}

#[test]
fn app_workflows_are_direct_nonhidden_files_ordered_by_extension() {
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    assert!(app_workflow_paths(root).unwrap().is_empty());

    let workflows = root.join(".github/workflows");
    fs::create_dir_all(workflows.join("nested")).unwrap();
    for name in [
        "z.yml",
        "a.yml",
        "extra file.yaml",
        ".ignored.yml",
        "README.md",
        "nested/test.yml",
    ] {
        fs::write(workflows.join(name), "").unwrap();
    }

    assert_eq!(
        app_workflow_paths(root).unwrap(),
        [
            PathBuf::from(".github/workflows/a.yml"),
            PathBuf::from(".github/workflows/z.yml"),
            PathBuf::from(".github/workflows/extra file.yaml"),
        ]
    );
}

#[test]
fn app_workflow_check_fails_before_resolving_tools_when_there_are_no_definitions() {
    let directory = tempfile::tempdir().unwrap();
    let mut tools = Tools::new(directory.path(), crate::ToolSource::Mise);
    let error = check_workflows(
        directory.path(),
        &[],
        WorkflowLinter::Actionlint,
        &mut tools,
    )
    .unwrap_err();
    assert_eq!(error.to_string(), "No workflow files found.");
}

#[cfg(unix)]
#[test]
fn failed_child_status_is_reported() {
    let directory = tempfile::tempdir().unwrap();
    let error = run(
        directory.path(),
        Command::new("/bin/sh").args(["-c", "exit 7"]),
    )
    .unwrap_err();
    assert!(error.to_string().contains("exit status: 7"), "{error}");
}
