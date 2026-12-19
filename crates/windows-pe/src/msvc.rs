//! Select the native Visual Studio host tools and their target SDK environment.

use std::{
    collections::BTreeMap,
    ffi::{OsStr, OsString},
    fs::{self, File},
    path::{Path, PathBuf},
    process::Command,
};

pub type Environment = BTreeMap<OsString, OsString>;
type Result<T> = std::result::Result<T, String>;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Architecture {
    Arm64,
    X64,
}

impl Architecture {
    pub const fn name(self) -> &'static str {
        match self {
            Self::Arm64 => "arm64",
            Self::X64 => "x64",
        }
    }

    pub const fn target(self) -> &'static str {
        match self {
            Self::Arm64 => "aarch64-pc-windows-msvc",
            Self::X64 => "x86_64-pc-windows-msvc",
        }
    }

    pub const fn machine(self) -> u16 {
        match self {
            Self::Arm64 => 0xaa64,
            Self::X64 => 0x8664,
        }
    }

    const fn component(self) -> &'static str {
        match self {
            Self::Arm64 => "Microsoft.VisualStudio.Component.VC.Tools.ARM64",
            Self::X64 => "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
        }
    }

    #[cfg(windows)]
    fn from_machine(machine: u16) -> Option<Self> {
        [Self::Arm64, Self::X64]
            .into_iter()
            .find(|architecture| architecture.machine() == machine)
    }
}

fn require(condition: bool, message: impl Into<String>) -> Result<()> {
    if condition {
        Ok(())
    } else {
        Err(message.into())
    }
}

fn io_error(error: std::io::Error) -> String {
    error.to_string()
}

fn read_machine(path: &Path) -> Result<u16> {
    crate::executable_machine(File::open(path).map_err(io_error)?).map_err(io_error)
}

/// Require the running executable to match the physical 64-bit Windows host.
pub fn host_architecture() -> Result<Architecture> {
    #[cfg(windows)]
    {
        use windows_sys::Win32::System::Threading::{GetCurrentProcess, IsWow64Process2};
        let mut process = 0;
        let mut native = 0;
        // SAFETY: current-process pseudo-handle and writable machine words.
        if unsafe { IsWow64Process2(GetCurrentProcess(), &mut process, &mut native) } == 0 {
            return Err(io_error(std::io::Error::last_os_error()));
        }
        let architecture =
            Architecture::from_machine(native).ok_or("Use a native ARM64 or x64 Windows worker")?;
        require(
            usize::BITS == 64
                && process == 0
                && read_machine(&std::env::current_exe().map_err(io_error)?)? == native,
            "Use a native 64-bit Windows worker",
        )?;
        Ok(architecture)
    }
    #[cfg(not(windows))]
    Err("Use a native 64-bit Windows worker".into())
}

/// Preserve the command only in the callback's receipt; confidential developer
/// environment output must not be written to a collected log.
pub struct Selection {
    pub environment: Environment,
    pub tools: BTreeMap<String, PathBuf>,
    pub libraries: BTreeMap<String, PathBuf>,
}

fn variable<'a>(environment: &'a Environment, name: &str) -> &'a OsStr {
    environment
        .get(OsStr::new(name))
        .map(OsString::as_os_str)
        .unwrap_or_default()
}

fn name_matches(environment: &Environment, name: &str, value: Architecture) -> bool {
    variable(environment, name).eq_ignore_ascii_case(value.name())
}

fn check_architectures(
    environment: &Environment,
    host: Architecture,
    target: Architecture,
) -> Result<()> {
    require(
        name_matches(environment, "VSCMD_ARG_HOST_ARCH", host)
            && name_matches(environment, "VSCMD_ARG_TGT_ARCH", target),
        "MSVC host/target architecture differs from the selected worker",
    )
}

fn parse_developer_environment(output: &[u8]) -> Result<Environment> {
    let (words, remainder) = output.as_chunks::<2>();
    require(remainder.is_empty(), "Invalid UTF-16 developer environment")?;
    let words = words
        .iter()
        .map(|word| u16::from_le_bytes(*word))
        .collect::<Vec<_>>();
    let text = String::from_utf16(&words).map_err(|_| "Invalid UTF-16 developer environment")?;
    Ok(text
        .trim_start_matches('\u{feff}')
        .lines()
        .filter_map(|line| {
            let (key, value) = line.split_once('=')?;
            (!key.is_empty()).then(|| {
                (
                    OsString::from(key.to_ascii_uppercase()),
                    OsString::from(value),
                )
            })
        })
        .collect())
}

fn command_path(path: &Path) -> Result<&Path> {
    require(
        path.is_absolute()
            && !path
                .as_os_str()
                .to_string_lossy()
                .contains(['"', '%', '!', '\r', '\n', '\0']),
        "MSVC requires an absolute tool path without command expansion or quotes",
    )?;
    Ok(path)
}

fn first_developer_file(search: &OsStr, file: &str) -> Result<PathBuf> {
    let search = search
        .to_str()
        .ok_or("Invalid Unicode developer search path")?;
    let directories = search
        .split(';')
        .filter_map(|item| {
            let item = item.trim().trim_matches('"');
            (!item.is_empty()).then(|| Path::new(item))
        })
        .collect::<Vec<_>>();
    require(
        directories.iter().all(|directory| directory.is_absolute()),
        "MSVC developer search paths must use absolute directories",
    )?;
    directories
        .into_iter()
        .map(|directory| directory.join(file))
        .find(|path| path.is_file())
        .ok_or_else(|| format!("Cannot find {file} in the MSVC developer path"))
}

fn canonical(path: &Path) -> Result<PathBuf> {
    fs::canonicalize(path).map_err(|error| format!("Cannot resolve {}: {error}", path.display()))
}

fn select_file(search: &OsStr, directory: &Path, name: &str) -> Result<PathBuf> {
    let selected = first_developer_file(search, name)?;
    let expected = directory.join(name);
    require(
        canonical(&selected)? == canonical(&expected)?,
        format!("Require {name} from {}", directory.display()),
    )?;
    Ok(selected)
}

fn verify_selection(
    environment: Environment,
    installation: &Path,
    host: Architecture,
    target: Architecture,
    include_resources: bool,
) -> Result<Selection> {
    check_architectures(&environment, host, target)?;
    let vc = Path::new(variable(&environment, "VCTOOLSINSTALLDIR"));
    require(
        vc.is_absolute()
            && canonical(vc)?.starts_with(canonical(&installation.join("VC/Tools/MSVC"))?),
        "MSVC developer shell did not select tools from the Visual Studio installation",
    )?;
    let compiler = vc
        .join("bin")
        .join(format!("Host{}", host.name().to_ascii_uppercase()))
        .join(target.name());
    let search = variable(&environment, "PATH");
    let mut tools = BTreeMap::new();
    for name in ["cl.exe", "link.exe"] {
        let selected = select_file(search, &compiler, name)?;
        require(
            read_machine(&selected)? == host.machine(),
            format!("Require {}-hosted {} {name}", host.name(), target.name()),
        )?;
        tools.insert(name.into(), selected);
    }
    let mut libraries = BTreeMap::new();
    if host != target || include_resources {
        let sdk = Path::new(variable(&environment, "WINDOWSSDKDIR"));
        let version = variable(&environment, "WINDOWSSDKVERSION")
            .to_str()
            .ok_or("Invalid Windows SDK version")?
            .trim_end_matches(['\\', '/']);
        let parts: Vec<_> = version.split('.').collect();
        require(
            sdk.is_absolute()
                && parts.len() == 4
                && parts
                    .iter()
                    .all(|part| !part.is_empty() && part.bytes().all(|byte| byte.is_ascii_digit())),
            "MSVC developer shell did not select a Windows SDK version",
        )?;
        let sdk_lib = sdk.join("Lib").join(version);
        for (name, directory) in [
            ("libcmt.lib", vc.join("lib").join(target.name())),
            ("libvcruntime.lib", vc.join("lib").join(target.name())),
            ("libucrt.lib", sdk_lib.join("ucrt").join(target.name())),
            ("kernel32.lib", sdk_lib.join("um").join(target.name())),
        ] {
            let selected = select_file(variable(&environment, "LIB"), &directory, name)?;
            libraries.insert(name.into(), selected);
        }
        if include_resources {
            let selected = first_developer_file(search, "rc.exe")?;
            let expected = sdk.join("bin").join(version);
            require(
                canonical(&selected)?.starts_with(canonical(&expected)?),
                format!("Require rc.exe under {}", expected.display()),
            )?;
            tools.insert("rc.exe".into(), selected);
        }
    }
    Ok(Selection {
        environment,
        tools,
        libraries,
    })
}

fn developer_command(
    cmd: &Path,
    developer: &Path,
    host: Architecture,
    target: Architecture,
    environment: &Environment,
) -> Command {
    // cmd.exe interprets forward slashes as switches, including inside paths
    // passed to CALL. PathBuf can retain them after joining a multi-part string.
    let developer: PathBuf = developer.components().collect();
    let script = format!(
        "call \"{}\" -no_logo -arch={} -host_arch={} && set",
        developer.display(),
        target.name(),
        host.name()
    );
    let mut command = Command::new(cmd);
    command
        .args(["/d", "/u", "/s", "/c"])
        .env_clear()
        .envs(environment);
    // cmd.exe's /s /c requires its own quoting for embedded batch paths.
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.raw_arg(format!("\"{script}\""));
    }
    #[cfg(not(windows))]
    command.arg(script);
    command
}

/// Discover and verify Visual Studio for a specific host and target.
/// The caller controls process timeouts and the private capture's handling.
pub fn select_environment(
    host: Architecture,
    target: Architecture,
    mut environment: Environment,
    include_resources: bool,
    mut capture: impl FnMut(&str, &mut Command, bool) -> Result<Vec<u8>>,
) -> Result<Selection> {
    environment = environment
        .into_iter()
        .map(|(key, value)| (key.to_ascii_uppercase(), value))
        .collect();
    environment.insert("VSLANG".into(), "1033".into());
    let program_files = command_path(Path::new(variable(&environment, "PROGRAMFILES(X86)")))?;
    let vswhere = program_files
        .join("Microsoft Visual Studio")
        .join("Installer")
        .join("vswhere.exe");
    let mut command = Command::new(vswhere);
    command.args([
        "-utf8",
        "-latest",
        "-products",
        "*",
        "-requires",
        host.component(),
    ]);
    if target != host {
        command.arg(target.component());
    }
    command
        .args(["-property", "installationPath"])
        .env_clear()
        .envs(&environment);
    let installation = capture("01-vswhere", &mut command, false)?;
    let installation = std::str::from_utf8(&installation)
        .map_err(|_| "Invalid UTF-8 Visual Studio path")?
        .trim_start_matches('\u{feff}')
        .trim();
    require(
        !installation.is_empty(),
        format!(
            "Install Visual Studio C++ tools for host {} and target {}",
            host.name(),
            target.name()
        ),
    )?;
    let installation = command_path(Path::new(installation))?;
    let developer = installation
        .join("Common7")
        .join("Tools")
        .join("VsDevCmd.bat");
    require(
        developer.is_file(),
        "Visual Studio developer environment is missing",
    )?;
    let cmd = command_path(Path::new(variable(&environment, "SYSTEMROOT")))?
        .join("System32")
        .join("cmd.exe");
    let mut command = developer_command(&cmd, &developer, host, target, &environment);
    let output = capture("02-msvc-environment", &mut command, true).map_err(|error| {
        format!(
            "Cannot initialize {}-hosted {} MSVC using {}: {error}",
            host.name(),
            target.name(),
            developer.display(),
        )
    })?;
    environment.extend(parse_developer_environment(&output)?);
    verify_selection(environment, installation, host, target, include_resources)
}

/// Configure the linker and optionally C compiler flags for the selected target.
pub fn configure_cargo_target(
    selection: &mut Selection,
    target: Architecture,
    use_compiler: bool,
    cflags: Option<&str>,
) {
    let triple = target.target();
    let suffix = triple.replace('-', "_");
    let mut values = vec![(
        format!("CARGO_TARGET_{}_LINKER", suffix.to_ascii_uppercase()),
        selection.tools["link.exe"].clone().into_os_string(),
    )];
    if use_compiler {
        values.push((
            format!("CC_{suffix}"),
            selection.tools["cl.exe"].clone().into_os_string(),
        ));
    }
    if let Some(flags) = cflags {
        values.push((format!("CFLAGS_{suffix}"), flags.into()));
    }
    selection.environment.retain(|key, _| {
        !values.iter().any(|(name, _)| {
            key.eq_ignore_ascii_case(name)
                || key.eq_ignore_ascii_case(name.replace(&suffix, triple))
        })
    });
    selection
        .environment
        .extend(values.into_iter().map(|(name, value)| (name.into(), value)));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn developer_output_preserves_values_and_rejects_wrong_architecture() {
        let output =
            "VSCMD_ARG_HOST_ARCH=ARM64\r\nVSCMD_ARG_TGT_ARCH=x64\r\nSecret=A=B\r\n=C:=hidden\r\n"
                .encode_utf16()
                .flat_map(u16::to_le_bytes)
                .collect::<Vec<_>>();
        let env = parse_developer_environment(&output).unwrap();
        assert_eq!(variable(&env, "SECRET"), "A=B");
        assert!(check_architectures(&env, Architecture::Arm64, Architecture::X64).is_ok());
        assert!(check_architectures(&env, Architecture::X64, Architecture::X64).is_err());
        assert!(parse_developer_environment(&output[..output.len() - 1]).is_err());
    }

    #[test]
    fn selects_arm64_hosted_x64_tools_and_checks_first_libraries() {
        use std::{env, time::SystemTime};

        struct Fixture(PathBuf);
        impl Drop for Fixture {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let fixture = Fixture(env::temp_dir().join(format!(
            "sdk-msvc-{}-{}",
            std::process::id(),
            SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).unwrap().as_nanos(),
        )));
        fs::create_dir(&fixture.0).unwrap();
        let root = fixture.0.canonicalize().unwrap();
        let installation = root.join("Visual Studio");
        let vc = installation.join("VC/Tools/MSVC/14.50");
        let sdk = root.join("WindowsSDK");
        let version = "10.0.26100.0";
        let compiler = vc.join("bin/HostARM64/x64");
        let resources = sdk.join("bin").join(version).join("arm64");
        let native_lib = vc.join("lib/x64");
        let ucrt = sdk.join("Lib").join(version).join("ucrt/x64");
        let kernel = sdk.join("Lib").join(version).join("um/x64");
        let dev = installation.join("Common7/Tools");
        for path in [&compiler, &resources, &native_lib, &ucrt, &kernel, &dev] {
            fs::create_dir_all(path).unwrap();
        }
        let image = |architecture: Architecture| {
            let mut bytes = [0_u8; 0x80 + 24];
            bytes[..2].copy_from_slice(b"MZ");
            bytes[0x3c..0x40].copy_from_slice(&0x80_u32.to_le_bytes());
            bytes[0x80..0x84].copy_from_slice(b"PE\0\0");
            bytes[0x84..0x86].copy_from_slice(&architecture.machine().to_le_bytes());
            bytes
        };
        for name in ["cl.exe", "link.exe"] {
            fs::write(compiler.join(name), image(Architecture::Arm64)).unwrap();
        }
        fs::write(resources.join("rc.exe"), image(Architecture::X64)).unwrap();
        for (directory, names) in [
            (&native_lib, &["libcmt.lib", "libvcruntime.lib"][..]),
            (&ucrt, &["libucrt.lib"][..]),
            (&kernel, &["kernel32.lib"][..]),
            (&dev, &["VsDevCmd.bat"][..]),
        ] {
            for name in names {
                fs::write(directory.join(name), b"fixture").unwrap();
            }
        }
        let output = format!(
            "VSCMD_ARG_HOST_ARCH=arm64\r\nVSCMD_ARG_TGT_ARCH=x64\r\nVCTOOLSINSTALLDIR={}\r\nWINDOWSSDKDIR={}\r\nWINDOWSSDKVERSION={version}\r\nPATH={};{}\r\nLIB={};{};{}\r\n",
            vc.display(),
            sdk.display(),
            compiler.display(),
            resources.display(),
            native_lib.display(),
            ucrt.display(),
            kernel.display(),
        );
        let env = [
            ("PROGRAMFILES(X86)".into(), root.clone().into_os_string()),
            ("SYSTEMROOT".into(), root.clone().into_os_string()),
        ]
        .into();
        let mut steps = Vec::new();
        let mut capture = |name: &str, command: &mut Command, private: bool| {
            steps.push((name.to_owned(), private));
            if !private {
                let args: Vec<_> = command.get_args().collect();
                assert!(args.contains(&OsStr::new(Architecture::Arm64.component())));
                assert!(args.contains(&OsStr::new(Architecture::X64.component())));
                Ok(installation.to_string_lossy().as_bytes().to_vec())
            } else {
                Ok(output.encode_utf16().flat_map(u16::to_le_bytes).collect())
            }
        };
        let selection = select_environment(
            Architecture::Arm64,
            Architecture::X64,
            env,
            true,
            &mut capture,
        )
        .unwrap();
        assert_eq!(
            steps,
            [
                ("01-vswhere".into(), false),
                ("02-msvc-environment".into(), true)
            ]
        );
        assert_eq!(selection.tools["cl.exe"], compiler.join("cl.exe"));
        assert_eq!(selection.tools["rc.exe"], resources.join("rc.exe"));
        assert_eq!(selection.libraries["libucrt.lib"], ucrt.join("libucrt.lib"));
        let mut environment = selection.environment;
        let wrong = root.join("wrong");
        fs::create_dir(&wrong).unwrap();
        fs::write(wrong.join("kernel32.lib"), b"wrong").unwrap();
        let lib = variable(&environment, "LIB").to_string_lossy();
        let wrong_lib = format!("{};{lib}", wrong.display());
        environment.insert("LIB".into(), wrong_lib.into());
        assert!(
            verify_selection(
                environment,
                &installation,
                Architecture::Arm64,
                Architecture::X64,
                true
            )
            .err()
            .unwrap()
            .contains("kernel32.lib")
        );
    }

    #[cfg(windows)]
    #[test]
    fn launches_a_batch_file_with_spaces_using_the_real_developer_command() {
        use std::{env, time::SystemTime};

        struct Fixture(PathBuf);
        impl Drop for Fixture {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let root = env::temp_dir().join(format!(
            "sdk msvc {} {}",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .unwrap()
                .as_nanos(),
        ));
        fs::create_dir(&root).unwrap();
        let fixture = Fixture(root);
        let developer = fixture.0.join("Common7/Tools/VsDevCmd.bat");
        fs::create_dir_all(developer.parent().unwrap()).unwrap();
        fs::write(&developer, b"@echo off\r\nset \"SDK_MSVC_FIXTURE=%*\"\r\n").unwrap();
        let environment = env::vars_os()
            .map(|(name, value)| (name.to_ascii_uppercase(), value))
            .collect();
        let cmd = Path::new(variable(&environment, "SYSTEMROOT"))
            .join("System32")
            .join("cmd.exe");
        let output = developer_command(
            &cmd,
            &developer,
            Architecture::Arm64,
            Architecture::X64,
            &environment,
        )
        .output()
        .unwrap();
        assert!(
            output.status.success(),
            "fixture developer command failed: {}",
            output.status
        );
        let developer_environment = parse_developer_environment(&output.stdout).unwrap();
        assert!(
            variable(&developer_environment, "SDK_MSVC_FIXTURE")
                == "-no_logo -arch=x64 -host_arch=arm64"
        );
    }

    // The hosted native source check has an actual Visual Studio installation.
    // Verify the complete selection before SDK distribution consumes this API.
    #[cfg(windows)]
    #[test]
    fn selects_the_real_msvc_environment_on_a_native_host() {
        let Ok(host) = host_architecture() else {
            return;
        };
        let selected = select_environment(
            host,
            host,
            std::env::vars_os().collect(),
            false,
            |step, command, _private| {
                let output = command.output().map_err(io_error)?;
                if !output.status.success() {
                    return Err(format!("{step} failed: {}", output.status));
                }
                Ok(output.stdout)
            },
        )
        .unwrap();
        assert_eq!(
            read_machine(&selected.tools["cl.exe"]).unwrap(),
            host.machine()
        );
        assert_eq!(
            read_machine(&selected.tools["link.exe"]).unwrap(),
            host.machine()
        );
    }

    #[test]
    fn cargo_target_replaces_case_and_triple_aliases() {
        let mut selection = Selection {
            environment: [(
                OsString::from("cc_X86_64-PC-WINDOWS-MSVC"),
                OsString::from("stale"),
            )]
            .into(),
            tools: [
                ("link.exe".into(), PathBuf::from("link")),
                ("cl.exe".into(), PathBuf::from("cl")),
            ]
            .into(),
            libraries: BTreeMap::new(),
        };
        configure_cargo_target(&mut selection, Architecture::X64, true, Some("/MT"));
        assert_eq!(selection.environment.len(), 3);
        assert_eq!(
            variable(&selection.environment, "CC_x86_64_pc_windows_msvc"),
            "cl"
        );
    }
}
