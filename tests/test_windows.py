import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sdk_tooling import (
    rust_tools,
    windows,
    windows_delivery,
    windows_msvc,
    workspaces,
)
from sdk_tooling.artifacts import file_sha256, files, hashes, publish, stage_native
from sdk_tooling.ffi import CARGO_BUILD_RECEIPT, RustCompiler
from sdk_tooling.registry_notices import RegistrySnapshot
from sdk_tooling.windows import (
    MSVC_TARGETS,
    build_library,
    host_architecture,
    native_msvc_environment,
    probe_abi,
    tool_inputs,
    verify_artifact,
)
from tests.cargo_build_fixtures import FIXTURE_UNIT, fixture_dependencies
from tests.filesystem_fixtures import write_pe

FIXTURE_COMPILER_REVISION = "a" * 40
FIXTURE_ABI_VERSIONS = {"fixture_abi_version": 1}
FIXTURE_BUILD_REGISTRY = ("fixture", "1.0.0", "registry+example", "/build/cache/Cargo.toml")
FIXTURE_NOTICE_REGISTRY = ("notice", "1.0.0", "registry+example", "/notice/cache/Cargo.toml")


def fixture_contract(_library):
    return windows.PEContract({"exports": ["fixture_run"]}, FIXTURE_ABI_VERSIONS)


def compiler_report(host):
    return (
        "rustc 1.99.1 fixture\n"
        f"commit-hash: {FIXTURE_COMPILER_REVISION}\n"
        f"host: {host}\n"
        "release: 1.99.1\n"
        "LLVM version: 22.1.0\n"
    )


def x64_msvc_fixture(root):
    tools = root / "bin/HostARM64/x64"
    tools.mkdir(parents=True)
    for name in ("cl.exe", "link.exe"):
        write_pe(tools / name, 0xAA64)
    sdk = root / "Windows SDK"
    version = "10.0.26100.0"
    msvc_lib = root / "lib/x64"
    ucrt = sdk / "Lib" / version / "ucrt/x64"
    kernel = sdk / "Lib" / version / "um/x64"
    for folder, names in (
        (msvc_lib, ("libcmt.lib", "libvcruntime.lib")),
        (ucrt, ("libucrt.lib",)),
        (kernel, ("kernel32.lib",)),
    ):
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).touch()
    return {
        "VSCMD_ARG_HOST_ARCH": "arm64",
        "VSCMD_ARG_TGT_ARCH": "x64",
        "VCTOOLSINSTALLDIR": str(root),
        "PATH": str(tools),
        "WINDOWSSDKDIR": str(sdk),
        "WINDOWSSDKVERSION": version + "\\",
        "LIB": ";".join(map(str, (msvc_lib, ucrt, kernel))),
    }, tools


class WindowsToolsTests(unittest.TestCase):
    def test_portable_artifact_check_rejects_changed_bytes_sources_and_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            sources = {"runtime.rs": "verified hash"}
            builder = SimpleNamespace(
                root=root,
                compiler="1.99.1",
                package="fixture-ffi",
                library="fixture",
                build_sources=lambda: sources,
            )
            destination = root / ".native-build/windows/win-arm64"
            destination.mkdir(parents=True)
            library = destination / "fixture.dll"
            library.write_bytes(b"retained DLL")
            receipt = dict(
                schema=2,
                target="aarch64-pc-windows-msvc",
                compiler="rustc 1.99.1 fixture",
                inputs=dict(sources),
                toolInputs=tool_inputs(),
                outputs=hashes(files(destination), destination),
                dependencies=fixture_dependencies("aarch64-pc-windows-msvc"),
                cargoBuild={"aarch64-pc-windows-msvc": [FIXTURE_UNIT]},
                inspection=fixture_contract(library).inspection,
                exports=["fixture_run"],
                abiVersions=FIXTURE_ABI_VERSIONS,
                abiProbeArchitecture="arm64",
            )

            def verify():
                return verify_artifact(builder, inspect=fixture_contract)

            (destination / "native-build.json").write_text(json.dumps(receipt))
            self.assertEqual(verify()[0], destination)
            for change, diagnostic in (
                ({"abiProbeArchitecture": "x64"}, "ABI receipt"),
                ({"abiVersions": {"fixture_abi_version": 2}}, "ABI receipt"),
                ({"exports": ["fixture_other"]}, "inspection differs"),
            ):
                with self.subTest(change=change):
                    (destination / "native-build.json").write_text(json.dumps(receipt | change))
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        verify()
            bad_unit = dict(FIXTURE_UNIT, compilation="host")
            wrong_compilation = dict(receipt, cargoBuild={receipt["target"]: [bad_unit]})
            (destination / "native-build.json").write_text(json.dumps(wrong_compilation))
            with self.assertRaisesRegex(ValueError, "ordered native build"):
                verify()
            (destination / "native-build.json").write_text(json.dumps(receipt))
            sources["runtime.rs"] = "changed source"
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify()
            sources.update(receipt["inputs"])
            library.write_bytes(b"changed DLL")
            with self.assertRaisesRegex(ValueError, "differs from its receipt"):
                verify()
            with self.assertRaisesRegex(ValueError, "explicitly"):
                verify_artifact(builder, "unknown")

    def test_rejects_non_native_worker_before_any_commands(self):
        with (
            patch("sdk_tooling.windows.sys.platform", "darwin"),
            patch.object(windows_msvc.subprocess, "check_output") as command,
        ):
            with self.assertRaisesRegex(ValueError, "target-native"):
                native_msvc_environment("arm64")
            command.assert_not_called()

    def test_native_host_checks_windows_machines_and_python_coff_header(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "python.exe"
            for process, native, image, expected in (
                (0, 0xAA64, 0xAA64, "arm64"),
                (0, 0x8664, 0x8664, "x64"),
                (0x8664, 0xAA64, 0x8664, None),
                (0, 0xAA64, 0x8664, None),
                (0, 0xAA64, 0xA641, None),
                (0, 0x014C, 0x014C, None),
            ):
                write_pe(executable, image)

                def query(handle, process_out, native_out):
                    self.assertEqual(handle, -1)
                    ctypes.cast(process_out, ctypes.POINTER(ctypes.c_ushort))[0] = process
                    ctypes.cast(native_out, ctypes.POINTER(ctypes.c_ushort))[0] = native
                    return 1

                kernel = Mock()
                kernel.GetCurrentProcess.return_value = -1
                kernel.IsWow64Process2.side_effect = query
                with (
                    self.subTest(process=process, native=native, image=image),
                    patch("sdk_tooling.windows.sys.platform", "win32"),
                    patch("sdk_tooling.windows.sys.executable", str(executable)),
                    patch.object(ctypes, "WinDLL", return_value=kernel, create=True) as load,
                ):
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, "target-native Windows worker"):
                            host_architecture()
                    else:
                        self.assertEqual(host_architecture(), expected)
                    kernel.IsWow64Process2.assert_called_once()
                    load.assert_called_once_with("kernel32", use_last_error=True)

    @contextmanager
    def mock_msvc(self, root, tools, *, arch="arm64", variables=None):
        developer = root / "Common7/Tools/VsDevCmd.bat"
        developer.parent.mkdir(parents=True, exist_ok=True)
        developer.touch()
        developer_shell = {
            "VSCMD_ARG_HOST_ARCH": arch,
            "VSCMD_ARG_TGT_ARCH": arch,
            "VCTOOLSINSTALLDIR": str(tools.parents[2]),
            "PATH": str(tools),
        }
        developer_shell.update(variables or {})

        def output(command, **options):
            if isinstance(command, str):
                self.assertEqual(options["encoding"], "utf-16-le")
                return "\n".join(f"{key}={value}" for key, value in developer_shell.items())
            self.assertEqual(options["encoding"], "utf-8-sig")
            return str(root)

        with (
            patch("sdk_tooling.windows.host_architecture", return_value=arch),
            patch.object(windows_msvc.subprocess, "check_output", side_effect=output) as command,
        ):
            yield command

    def msvc_environment(self, root):
        return {"PROGRAMFILES(X86)": str(root), "SYSTEMROOT": str(root / "Windows")}

    def msvc_tools(self, architecture):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tools = root / f"VC/Tools/MSVC/14.0/bin/Host{architecture.upper()}/{architecture}"
        tools.mkdir(parents=True)
        for name in ("cl.exe", "link.exe"):
            write_pe(tools / name, 0xAA64 if architecture == "arm64" else 0x8664)
        return root, tools

    def test_rejects_unverified_msvc_executables(self):
        for failure in (
            "missing compiler",
            "wrong linker machine",
            "compiler shadowed",
            "malformed compiler",
        ):
            root, tools = self.msvc_tools("arm64")
            variables = {}
            if failure == "missing compiler":
                (tools / "cl.exe").unlink()
            elif failure == "wrong linker machine":
                write_pe(tools / "link.exe", 0x8664)
            elif failure == "compiler shadowed":
                substitute = root / "cl.exe"
                write_pe(substitute, 0xAA64)
                variables["PATH"] = f"{substitute.parent};{tools}"
            else:
                (tools / "cl.exe").write_bytes(b"MZ")
            with (
                self.subTest(failure=failure),
                self.mock_msvc(root, tools, variables=variables) as command,
            ):
                with self.assertRaisesRegex(ValueError, r"cl\.exe|link\.exe"):
                    native_msvc_environment("arm64", self.msvc_environment(root))
                self.assertEqual(command.call_count, 2)

    def test_selects_native_linkers_without_artifact_build_flags(self):
        for arch, target in (
            ("arm64", "AARCH64_PC_WINDOWS_MSVC"),
            ("x64", "X86_64_PC_WINDOWS_MSVC"),
        ):
            root, expected = self.msvc_tools(arch)
            initial = self.msvc_environment(root) | {
                f"CC_{target}": "selected-by-caller.exe",
                f"CFLAGS_{target}": "/caller-flags",
            }
            with (
                self.subTest(arch=arch),
                self.mock_msvc(root, expected, arch=arch) as command,
            ):
                env, tools = native_msvc_environment(arch, initial)
            self.assertEqual(tools, expected)
            self.assertEqual(env[f"CARGO_TARGET_{target}_LINKER"], str(tools / "link.exe"))
            self.assertEqual(env[f"CC_{target}"], initial[f"CC_{target}"])
            self.assertEqual(env[f"CFLAGS_{target}"], initial[f"CFLAGS_{target}"])
            self.assertNotIn("CARGO_ENCODED_RUSTFLAGS", env)
            self.assertEqual(command.call_count, 2)
            self.assertIn("-utf8", command.call_args_list[0].args[0])
            script = command.call_args_list[1].args[0]
            self.assertIn(f'/d /u /s /c "call "{root / "Common7/Tools/VsDevCmd.bat"}"', script)

    def test_arm64_host_selects_x64_tools_and_first_libraries(self):
        for failure in (None, "wrong linker machine", "shadowed library"):
            root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            env, expected = x64_msvc_fixture(root / "VC/Tools/MSVC/14.0")
            shadow = expected.parents[2] / "lib/arm64"
            shadow.mkdir()
            if failure == "wrong linker machine":
                write_pe(expected / "link.exe", 0x8664)
            elif failure == "shadowed library":
                (shadow / "libcmt.lib").touch()
            env["LIB"] = str(shadow) + ";" + env["LIB"]
            initial = {
                **self.msvc_environment(root),
                "Cc_x86_64-pc-windows-msvc": "other-cl.exe",
                "CC_X86_64_PC_WINDOWS_MSVC": "other-cl.exe",
                "CFLAGS_X86_64-PC-WINDOWS-MSVC": "/literal-caller-flags",
                "CFLAGS_X86_64_PC_WINDOWS_MSVC": "/caller-flags",
            }
            with (
                self.subTest(failure=failure),
                self.mock_msvc(root, expected, variables=env) as command,
            ):
                if failure:
                    with self.assertRaisesRegex(ValueError, r"link\.exe|libcmt\.lib"):
                        native_msvc_environment("arm64", initial, target_architecture="x64")
                else:
                    env, tools = native_msvc_environment(
                        "arm64", initial, target_architecture="x64"
                    )
                    self.assertEqual(tools, expected)
                    self.assertEqual(
                        env["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"],
                        str(expected / "link.exe"),
                    )
                    self.assertNotIn("CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_LINKER", env)
                    self.assertEqual(env["CC_x86_64_pc_windows_msvc"], str(expected / "cl.exe"))
                    self.assertNotIn("CC_X86_64-PC-WINDOWS-MSVC", env)
                    self.assertNotIn("CC_X86_64_PC_WINDOWS_MSVC", env)
                    self.assertEqual(env["CFLAGS_X86_64-PC-WINDOWS-MSVC"], "/literal-caller-flags")
                    self.assertEqual(env["CFLAGS_X86_64_PC_WINDOWS_MSVC"], "/caller-flags")
                self.assertEqual(command.call_count, 2)
                discover = command.call_args_list[0].args[0]
                first_component = discover.index("-requires") + 1
                self.assertEqual(
                    discover[first_component : first_component + 2],
                    [
                        "Microsoft.VisualStudio.Component.VC.Tools.ARM64",
                        "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    ],
                )
                self.assertIn("-arch=x64 -host_arch=arm64", command.call_args_list[1].args[0])

    def test_cargo_target_replaces_only_the_explicit_settings_and_their_aliases(self):
        preserved = {
            "CC": "fallback-cl.exe",
            "TARGET_CFLAGS": "/fallback-flags",
            "CC_aarch64-pc-windows-msvc": "arm64-cl.exe",
            "CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_LINKER": "arm64-link.exe",
        }
        env = preserved | {
            "cArGo_TaRgEt_x86_64_pc_windows_msvc_LiNkEr": "inherited-link.exe",
            "CC_X86_64-PC-WINDOWS-MSVC": "inherited-cl.exe",
            "CC_X86_64_PC_WINDOWS_MSVC": "inherited-cl.exe",
            "CFlags_x86_64-pc-windows-msvc": "/MD",
            "CFLAGS_X86_64_PC_WINDOWS_MSVC": "/MD",
        }
        tools = {"cl.exe": Path("selected-cl.exe"), "link.exe": Path("selected-link.exe")}
        windows_msvc.configure_cargo_target(env, "x64", tools, use_compiler=True, cflags="/MT")
        self.assertEqual(
            env,
            preserved
            | {
                "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER": str(tools["link.exe"]),
                "CC_x86_64_pc_windows_msvc": str(tools["cl.exe"]),
                "CFLAGS_x86_64_pc_windows_msvc": "/MT",
            },
        )

    def test_rejects_unknown_msvc_target_before_discovery(self):
        with patch.object(windows_msvc.subprocess, "check_output") as command:
            with self.assertRaisesRegex(ValueError, "MSVC target"):
                native_msvc_environment("arm64", target_architecture="i686")
            command.assert_not_called()

    def test_environment_is_local_and_case_insensitive(self):
        root, expected = self.msvc_tools("arm64")
        initial = self.msvc_environment(root) | {
            "Path": "old",
            "RUSTFLAGS": '--cfg feature="fixture"',
        }
        with self.mock_msvc(root, expected):
            env, tools = native_msvc_environment("arm64", initial)
        self.assertEqual(initial["Path"], "old")
        self.assertNotIn("Path", env)
        self.assertEqual(env["PATH"], str(expected))
        self.assertEqual(env["RUSTFLAGS"], initial["RUSTFLAGS"])
        self.assertEqual(tools, expected)

    def test_rejects_a_developer_shell_with_the_wrong_host_or_target(self):
        root, tools = self.msvc_tools("arm64")
        for variable in ("VSCMD_ARG_HOST_ARCH", "VSCMD_ARG_TGT_ARCH"):
            with (
                self.subTest(variable=variable),
                self.mock_msvc(root, tools, variables={variable: "x64"}),
                self.assertRaisesRegex(ValueError, "MSVC host/target architecture differs"),
            ):
                native_msvc_environment("arm64", self.msvc_environment(root))

    def test_windows_tool_discovery_rejects_unsafe_paths(self):
        root, tools = self.msvc_tools("arm64")
        initial = self.msvc_environment(root)
        for variable, value in (
            ("PROGRAMFILES(X86)", "relative"),
            ("SYSTEMROOT", str(root / "%EXPANDED%")),
        ):
            with (
                self.subTest(variable=variable),
                self.mock_msvc(root, tools),
                self.assertRaisesRegex(ValueError, "absolute tool path"),
            ):
                native_msvc_environment("arm64", initial | {variable: value})
        with (
            self.mock_msvc(root, tools, variables={"PATH": f"relative;{tools}"}),
            self.assertRaisesRegex(ValueError, "absolute directories"),
        ):
            native_msvc_environment("arm64", initial)

    def test_windows_tool_discovery_requires_the_selected_installation(self):
        root, _ = self.msvc_tools("arm64")
        other, tools = self.msvc_tools("arm64")
        with (
            self.mock_msvc(root, tools),
            self.assertRaisesRegex(ValueError, "Visual Studio installation"),
        ):
            native_msvc_environment("arm64", self.msvc_environment(other))

    def test_resource_selection_proves_all_libraries_on_a_native_host(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        vc = root / "VC/Tools/MSVC/14.0"
        env, _ = x64_msvc_fixture(vc)
        tools = vc / "bin/HostX64/x64"
        for name in ("cl.exe", "link.exe"):
            write_pe(tools / name, 0x8664)
        version = env["WINDOWSSDKVERSION"].rstrip("\\")
        resources = Path(env["WINDOWSSDKDIR"]) / "bin" / version / "x64"
        resources.mkdir(parents=True)
        (resources / "rc.exe").touch()
        env.update(VSCMD_ARG_HOST_ARCH="x64", PATH=f"{tools};{resources}")
        selected, libraries = windows_msvc.verify_msvc_selection(
            env, root, "x64", "x64", include_resources=True
        )
        self.assertEqual(selected["rc.exe"], resources / "rc.exe")
        self.assertEqual(
            set(libraries), {"libcmt.lib", "libvcruntime.lib", "libucrt.lib", "kernel32.lib"}
        )
        with self.assertRaisesRegex(ValueError, "kernel32.lib"):
            windows_msvc.verify_msvc_selection(
                env | {"LIB": env["LIB"].rsplit(";", 1)[0]},
                root,
                "x64",
                "x64",
                include_resources=True,
            )


class WindowsPublicationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                windows,
                "output_inventory",
                side_effect=lambda _root, directory, *, env=None: hashes(
                    files(directory), directory
                ),
            )
        )

    def fixture(self, root):
        rustc = root / ("rustc.exe" if os.name == "nt" else "rustc")
        rustc.touch(mode=0o755)
        sysroot = root / "sysroot"
        sysroot.mkdir()
        (root / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n')
        library_notice = "COPYRIGHT-library.html"
        runtime = {
            name: f"Rust {name}\r\n".encode()
            for name in ("LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT", library_notice)
        }
        manifest = {
            "version": "1.99.1",
            "provenance": {
                "repository": "https://github.com/rust-lang/rust",
                "revision": FIXTURE_COMPILER_REVISION,
            },
            "files": {
                name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for name, data in runtime.items()
            },
        }
        runtime["provenance.json"] = json.dumps(manifest).encode()
        original = {
            "LICENSE": b"retained\n",
            "ThirdParty/notice.txt": b"original\r\nnotice",
            **{
                f"ThirdParty/Rust/{name}": data
                for name, data in runtime.items()
                if name != library_notice
            },
        }
        for name, content in original.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        graph, compiled_graph = Mock(), Mock()
        build_registry = RegistrySnapshot(
            "lock digest",
            "selection digest",
            {},
            (),
            {},
            {},
            {FIXTURE_BUILD_REGISTRY: "initial build cache"},
        )

        def prepare_dependencies(_env, *, targets, windows_target, notice_env, offline=False):
            self.assertEqual(targets, [windows_target])
            dependencies = fixture_dependencies(*targets)
            graph.configure_remaps.return_value = dependencies
            graph.provenance.return_value = dependencies
            return graph, replace(
                build_registry,
                cache_ids=build_registry.cache_ids
                | {FIXTURE_NOTICE_REGISTRY: "initial notice cache"},
            )

        def prepare_compiled_dependencies(_root, _env, _packages, targets, *, helper_env, offline):
            compiled_graph.provenance.return_value = fixture_dependencies(*targets)
            return compiled_graph, build_registry

        builder = SimpleNamespace(
            root=root,
            rustc=rustc,
            sysroot=sysroot,
            compiler="1.99.1",
            runtime_report=compiler_report(MSVC_TARGETS["arm64"]),
            package="fixture-ffi",
            library="fixture",
            ffi=root / "crates/ffi",
            notice_root=root / "ThirdParty",
            symbol_prefix="fixture_",
            prepare_dependencies=Mock(side_effect=prepare_dependencies),
            prepare_compiled_dependencies=Mock(side_effect=prepare_compiled_dependencies),
            graph=graph,
            capture_notices=Mock(
                return_value=original
                | {
                    f"ThirdParty/Rust/{library_notice}": runtime[library_notice],
                    "ThirdParty/fixture-1.0.0/original/LICENSE": b"upstream\r\nlicense\r\n",
                    "ThirdParty/registry-notices.json": b'[{"directory": "fixture-1.0.0"}]\n',
                }
            ),
            build_sources=lambda: {"runtime.rs": "first"},
            dependency_provenance=Mock(
                side_effect=lambda env, targets, **_: fixture_dependencies(*targets)
            ),
        )

        def capture_runtime(_environment, *, offline=False):
            return runtime, RustCompiler(
                "rustc 1.99.1 fixture",
                builder.compiler,
                FIXTURE_COMPILER_REVISION,
                builder.sysroot,
                builder.runtime_report,
            )

        builder.capture_runtime_notices = Mock(side_effect=capture_runtime)
        return builder

    def rustc_target_libdir(self, command, *, cwd, env, target_libdir, text):
        self.assertEqual(
            command, [env["RUSTC"], "--print", "target-libdir", "--target", MSVC_TARGETS["x64"]]
        )
        self.assertEqual(cwd, target_libdir.parent)
        self.assertNotIn("CARGO_BUILD_RUSTC", env)
        self.assertTrue(text)
        return str(target_libdir)

    def test_abi_probe_rejects_replaced_inputs_before_compiling(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        output = root / "win-x64"
        output.mkdir()
        library, imports = (output / name for name in ("fixture.dll", "fixture.dll.lib"))
        library.write_bytes(b"known DLL")
        imports.write_bytes(b"known imports")
        builder = Mock()

        def replace_before_stage(source, destination, **options):
            if source == imports:
                imports.write_bytes(b"replaced imports")
            return stage_native(source, destination, **options)

        with (
            patch("sdk_tooling.windows.stage_native", side_effect=replace_before_stage),
            self.assertRaisesRegex(
                ValueError, "Native staging changed the accepted artifact bytes"
            ),
        ):
            probe_abi(
                builder,
                library,
                imports,
                root / "msvc",
                {},
                "x64",
                expected_sha256=(file_sha256(library), file_sha256(imports)),
                abi_versions=FIXTURE_ABI_VERSIONS,
            )
        builder.compile_abi_probe.assert_not_called()
        builder.run_abi_probe.assert_not_called()
        self.assertEqual(list(root.iterdir()), [output])

    def test_abi_probe_rejects_changed_copy_before_execution(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        output = root / "win-x64"
        output.mkdir()
        library, imports = (output / name for name in ("fixture.dll", "fixture.dll.lib"))
        library.write_bytes(b"known DLL")
        imports.write_bytes(b"known imports")
        builder = Mock()

        def compile_probe(executable, **_):
            executable.with_name(library.name).write_bytes(b"replacement fixture")
            write_pe(executable, 0x8664)
            return executable

        builder.compile_abi_probe.side_effect = compile_probe
        with self.assertRaisesRegex(ValueError, "changed before the ABI probe ran"):
            probe_abi(
                builder,
                library,
                imports,
                root / "msvc",
                {},
                "x64",
                expected_sha256=(file_sha256(library), file_sha256(imports)),
                abi_versions=FIXTURE_ABI_VERSIONS,
            )
        builder.run_abi_probe.assert_not_called()
        self.assertEqual(list(root.iterdir()), [output])

    def test_abi_probe_runs_the_selected_machine_with_the_staged_dll(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        output = root / "win-x64"
        output.mkdir()
        library, imports = (output / name for name in ("fixture.dll", "fixture.dll.lib"))
        library.write_bytes(b"known DLL")
        imports.write_bytes(b"known import library")
        builder = Mock()

        def compile_probe(executable, *, libraries, **kwargs):
            self.assertEqual(libraries[0].read_bytes(), imports.read_bytes())
            self.assertEqual(libraries[0].parent, executable.parent)
            self.assertTrue(kwargs["windows"])
            self.assertEqual(kwargs["abi_versions"], FIXTURE_ABI_VERSIONS)
            write_pe(executable, 0x8664)
            return executable

        builder.compile_abi_probe.side_effect = compile_probe

        def execute(executable, _env):
            staged = executable.with_name(library.name)
            self.assertEqual(staged.read_bytes(), library.read_bytes())
            staged.write_bytes(b"changed after execution")

        builder.run_abi_probe.side_effect = execute
        original_remove = tempfile.TemporaryDirectory._rmtree
        locked = PermissionError("Windows still holds the ABI probe executable")
        locked.winerror = 5

        def remove_after_release(name, *, ignore_errors):
            if Path(name).name.startswith("abi-") and not wait.called:
                raise locked
            return original_remove(name, ignore_errors=ignore_errors)

        with (
            patch.object(tempfile.TemporaryDirectory, "_rmtree", side_effect=remove_after_release),
            patch.object(workspaces.time, "sleep") as wait,
            self.assertRaisesRegex(ValueError, "changed during the ABI probe"),
        ):
            probe_abi(
                builder,
                library,
                imports,
                root / "msvc",
                {},
                "x64",
                expected_sha256=(file_sha256(library), file_sha256(imports)),
                abi_versions=FIXTURE_ABI_VERSIONS,
            )
        wait.assert_called_once()
        self.assertEqual(library.read_bytes(), b"known DLL")
        self.assertEqual(list(root.iterdir()), [output])

    def compile(self, *, graph, target, library, env, rustc_args, receipt_tool):
        self.assertEqual(rustc_args, ("-Clink-arg=/Brepro",))
        out = Path(env["CARGO_TARGET_DIR"]) / target / "release"
        out.mkdir(parents=True, exist_ok=True)
        self.assertEqual(library, out / "fixture.dll")
        (out / "fixture.dll").write_bytes(b"DLL")
        (out / "fixture.dll.lib").write_bytes(b"import library")
        self.assertEqual(
            env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f"), ["-Ctarget-feature=+crt-static"]
        )
        return [FIXTURE_UNIT]

    def build(self, builder, *, environment=None, probe=None, **options):
        options.setdefault("inspect", fixture_contract)
        target = MSVC_TARGETS[options.get("architecture", "arm64")]
        builder.runtime_report = compiler_report(target)
        with (
            patch.object(windows, "sys", SimpleNamespace(platform="win32")),
            patch.object(
                windows.CargoDependencies, "prepare_native", builder.prepare_compiled_dependencies
            ),
            patch("sdk_tooling.windows.compile_units", side_effect=self.compile),
            patch("sdk_tooling.windows.cargo_build_receipt", return_value=nullcontext(Mock())),
            patch("sdk_tooling.windows.probe_abi", side_effect=probe),
        ):
            return build_library(
                builder, {"PATH": str(builder.root)} | (environment or {}), **options
            )

    def test_x64_acceptance_reuses_the_arm64_receipt_helper_and_rejects_tampering(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        fixture = root / "abi.c"
        fixture.touch()
        header = builder.ffi / "include/fixture.h"
        header.parent.mkdir(parents=True)
        header.write_bytes(b"int fixture_abi_version(void);\n")
        builder.abi_headers = lambda *, windows: [header]
        builder.build_sources = lambda: hashes([header], root)
        env, tools = x64_msvc_fixture(root / "VC")
        rustc = tools / builder.rustc.name
        rustc.touch(mode=0o755)
        std = root / "target-std"
        std.mkdir()
        (std / "libstd-fixture.rlib").touch()
        native = MSVC_TARGETS["arm64"]
        target = MSVC_TARGETS["x64"]
        builder.symbol_prefix = "fixture_"
        events = []
        inspections = []

        def msvc(host, environment, *, target_architecture="arm64"):
            self.assertEqual(host, "arm64")
            if target_architecture == "x64":
                return env.copy(), tools
            return environment | {"VSCMD_ARG_TGT_ARCH": "arm64", "LIB": "ARM64 libs"}, tools

        def compile(*, graph, target, library, env, rustc_args, receipt_tool):
            self.compile(
                graph=graph,
                target=target,
                library=library,
                env=env,
                rustc_args=rustc_args,
                receipt_tool=receipt_tool,
            )
            return receipt_tool.record(
                builder.package, target, env["CARGO_TARGET_DIR"], library, [], []
            )

        def run_helper(command, *, env, **_):
            if Path(command[0]) == rustc:
                executable = command[command.index("-o") + 1]
                if executable.stem == "sdk-windows-pe":
                    self.assertEqual(command[command.index("--target") + 1], target)
                    self.assertEqual(env["VSCMD_ARG_TGT_ARCH"], "x64")
                    write_pe(executable, 0x8664)
                else:
                    self.assertEqual(command[command.index("--target") + 1], native)
                    self.assertEqual(env["LIB"], "ARM64 libs")
                    executable.write_bytes(b"checked ARM64 helper")
                events.append((executable, "compile"))
                return subprocess.CompletedProcess(command, 0)
            executable, operation, *arguments = command
            events.append((executable, operation))
            if operation == "--inspect-c-header":
                self.assertEqual(env["VSCMD_ARG_TGT_ARCH"], "x64")
                self.assertEqual(arguments[1:3], ["8664", "fixture_"])
                self.assertEqual(_["input"], header.read_bytes())
                inspections.append(arguments[3:])
                return subprocess.CompletedProcess(
                    command, 0, b"1\0\0fixture_abi_version\0\0kernel32.dll\0", b""
                )
            self.assertEqual(env["LIB"], "ARM64 libs")
            output = json.dumps([FIXTURE_UNIT]).encode() if operation == "record" else b""
            return subprocess.CompletedProcess(command, 0, output, b"")

        def tamper(_candidate, _run):
            events[0][0].write_bytes(b"replaced helper")
            return {}

        def inspect_staged(_path):
            self.assertEqual(
                [operation for _, operation in events], ["compile", "record", "verify"]
            )
            return windows.PEContract({"exports": ["fixture_abi_version"]}, FIXTURE_ABI_VERSIONS)

        inspect = Mock(side_effect=inspect_staged)

        def accept(**options):
            return windows_delivery.accept_x64(
                root,
                c_fixture=fixture.name,
                inspect=inspect,
                **options,
            )

        with (
            patch.object(windows, "sys", SimpleNamespace(platform="win32")),
            patch.object(
                windows.CargoDependencies, "prepare_native", builder.prepare_compiled_dependencies
            ),
            patch.object(windows, "host_architecture", return_value="arm64"),
            patch.object(windows, "native_msvc_environment", side_effect=msvc) as select_msvc,
            patch.object(
                windows.subprocess,
                "check_output",
                side_effect=lambda command, **options: self.rustc_target_libdir(
                    command, target_libdir=std, **options
                ),
            ),
            patch.object(windows, "compile_units", side_effect=compile),
            patch.object(windows, "probe_abi") as probe,
            patch.object(rust_tools, "subprocess", SimpleNamespace(run=run_helper)),
            patch.object(windows_delivery, "subprocess"),
            patch.object(windows_delivery, "acceptance_source", return_value=("commit", "hash")),
            patch.object(windows_delivery, "_support_inventory", return_value=nullcontext(dict)),
            patch.object(windows_delivery, "ffi_product", return_value=builder),
            patch.object(windows_delivery.c_headers, "prepare_generated"),
            patch.object(windows_delivery, "_run_c_fixtures"),
        ):
            self.assertEqual(accept(), "arm64")
            executable = events[0][0]
            self.assertEqual(
                events, [(executable, step) for step in ("compile", "record", "verify")]
            )
            inspect.assert_called_once()
            staged = inspect.call_args.args[0]
            self.assertEqual(staged.name, "fixture.dll")
            self.assertTrue(staged.parent.parent.name.startswith("stage-"))
            self.assertFalse(executable.parent.exists())
            self.assertEqual(select_msvc.call_count, 2)

            events.clear()
            select_msvc.reset_mock()
            probe.reset_mock()
            imported = []

            def check_import(name, product):
                imported.append((product, name))
                return name == "kernel32.dll"

            self.assertEqual(
                windows_delivery.accept_x64_batch(
                    root,
                    [
                        windows_delivery.X64Acceptance(
                            product=product,
                            c_fixture=fixture.name,
                            allow_import=lambda name, product=product: check_import(name, product),
                        )
                        for product in ("recognition", "rendering")
                    ],
                ),
                "arm64",
            )
            self.assertEqual(select_msvc.call_count, 4)
            helper = next(path for path, _ in events if path.stem == "sdk-cargo-build-receipt")
            scanner = next(path for path, _ in events if path.stem == "sdk-windows-pe")
            self.assertEqual(
                [operation for path, operation in events if path == helper],
                ["compile", "record", "verify", "record", "verify"],
            )
            self.assertEqual(
                [operation for path, operation in events if path == scanner],
                ["compile", "--inspect-c-header", "--inspect-c-header"],
            )
            self.assertEqual(
                imported, [("recognition", "kernel32.dll"), ("rendering", "kernel32.dll")]
            )
            self.assertEqual(inspections, [["--require-static-crt"]] * 2)
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(
                [call.args[1].parent.parents[1].name for call in probe.call_args_list],
                ["recognition", "rendering"],
            )
            self.assertFalse(helper.parent.exists() or scanner.parent.exists())

            events.clear()
            select_msvc.reset_mock()
            with self.assertRaisesRegex(
                ValueError, "compiled Cargo build receipt verifier changed"
            ):
                accept(sdk_fixture=tamper)
            executable = events[0][0]
            self.assertEqual(
                events, [(executable, step) for step in ("compile", "record", "verify")]
            )
            self.assertFalse(executable.parent.exists())
            self.assertEqual(select_msvc.call_count, 2)

    def test_pe_inspection_and_probe_share_the_staged_package(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        inspection = {"exports": ["fixture_run"], "imports": ["kernel32.dll"]}
        abi_versions = FIXTURE_ABI_VERSIONS | {"fixture_windows_abi_version": 3}
        contract = windows.PEContract(inspection, abi_versions)
        events = []

        def arrange(stage, _):
            events.append("layout")
            (stage / "layout.txt").write_bytes(b"ready")

        def inspect(library):
            events.append("inspect")
            self.assertTrue(library.parent.parent.name.startswith("stage-"))
            self.assertEqual(library.with_name("layout.txt").read_bytes(), b"ready")
            return contract

        def probe(_, library, imports, tools, env, architecture, *, expected_sha256, abi_versions):
            events.append("probe")
            self.assertEqual(expected_sha256, (file_sha256(library), file_sha256(imports)))
            self.assertEqual(abi_versions, contract.abi_versions)

        built = self.build(builder, inspect=inspect, stage_extra=arrange, probe=probe)
        self.assertEqual(events, ["layout", "inspect", "probe"])
        reverify = Mock(return_value=contract)
        _, receipt = verify_artifact(builder, inspect=reverify)
        reverify.assert_called_once_with(built / "fixture.dll")
        self.assertEqual(receipt["inspection"], inspection)
        self.assertEqual(receipt["abiVersions"], abi_versions)

    def test_default_pe_verification_uses_the_staged_dll_and_public_headers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        include = builder.ffi / "include"
        include.mkdir(parents=True)
        header = include / "fixture.h"
        header.write_text("#define FIXTURE_ABI_VERSION 1u\nint fixture_run(void);\n")
        builder.abi_headers = Mock(return_value=[header])
        selected = root / "selected" / builder.rustc.name
        selected.parent.mkdir()
        selected.touch(mode=0o755)
        environment = {"CARGO_BUILD_RUSTC": str(selected)}

        contract = fixture_contract(None)
        scanner = Mock()
        scanner.inspect_c_header.return_value = contract
        with patch(
            "sdk_tooling.windows.pe_inspector", return_value=nullcontext(scanner)
        ) as open_inspector:
            built = self.build(builder, inspect=None, environment=environment)
            open_inspector.assert_called_once()
            scanner.inspect_c_header.assert_called_once()
            library = scanner.inspect_c_header.call_args.args[0]
            self.assertTrue(library.parent.parent.name.startswith("stage-"))
            self.assertEqual(library.name, "fixture.dll")
            scanner.inspect_c_header.assert_called_once_with(
                library, 0xAA64, [header], "fixture_", require_static_crt=True
            )
            builder.abi_headers.assert_called_once_with(windows=True)
            selected_environment = open_inspector.call_args.kwargs["env"]
            _, receipt = verify_artifact(builder)
        self.assertEqual(open_inspector.call_count, 2)
        self.assertEqual(scanner.inspect_c_header.call_count, 2)
        scanner.inspect_c_header.assert_called_with(
            built / "fixture.dll", 0xAA64, [header], "fixture_", require_static_crt=True
        )
        tools = receipt["toolInputs"]
        for invocation in open_inspector.call_args_list:
            self.assertEqual(invocation.kwargs["digest"], tools[windows.PE_INSPECTOR.as_posix()])
            self.assertEqual(
                invocation.kwargs["header_digest"], tools[rust_tools.C_HEADER_SOURCE.as_posix()]
            )
            self.assertEqual(
                invocation.kwargs["pe_header_digest"], tools[rust_tools.PE_HEADER_SOURCE.as_posix()]
            )
        for env in [
            selected_environment,
            builder.prepare_dependencies.call_args.args[0],
            *(call.args[0] for call in builder.capture_runtime_notices.call_args_list),
        ]:
            self.assertEqual(env["RUSTC"], str(selected))
            self.assertNotIn("CARGO_BUILD_RUSTC", env)
        self.assertEqual(environment, {"CARGO_BUILD_RUSTC": str(selected)})
        self.assertEqual(built.name, "win-arm64")
        self.assertEqual(receipt["inspection"], contract.inspection)

    def test_staged_images_are_bound_before_layout_and_inspection(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        built = self.build(builder)
        previous = hashes(files(built), built)

        for step, changed in (
            ("layout", "fixture.dll"),
            ("layout", "fixture.dll.lib"),
            ("inspection", "fixture.dll"),
            ("inspection", "fixture.dll.lib"),
        ):
            with self.subTest(step=step, changed=changed):

                def arrange(stage, _):
                    if step == "layout":
                        (stage / changed).write_bytes(b"replacement fixture")

                def inspect(library):
                    self.assertEqual(step, "inspection")
                    image = library.with_name(changed)
                    replacement = image.with_suffix(".replacement")
                    replacement.write_bytes(image.read_bytes())
                    replacement.replace(image)
                    return fixture_contract(library)

                probe = Mock()
                with self.assertRaisesRegex(
                    ValueError, "Staged Windows DLL or import library changed"
                ):
                    self.build(builder, inspect=inspect, stage_extra=arrange, probe=probe)
                probe.assert_not_called()
                self.assertEqual(hashes(files(built), built), previous)

    def test_probe_rejects_in_place_edits_made_during_pe_inspection(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        built = self.build(builder)
        previous = hashes(files(built), built)
        builder.compile_abi_probe, builder.run_abi_probe = Mock(), Mock()

        for changed in ("fixture.dll", "fixture.dll.lib"):
            with self.subTest(changed=changed):

                def inspect(library):
                    library.with_name(changed).write_bytes(b"changed in place")
                    return fixture_contract(library)

                with self.assertRaisesRegex(
                    ValueError, "Native staging changed the accepted artifact bytes"
                ):
                    self.build(builder, inspect=inspect, probe=probe_abi, tools=root / "msvc")
                builder.compile_abi_probe.assert_not_called()
                builder.run_abi_probe.assert_not_called()
                self.assertEqual(hashes(files(built), built), previous)

    def test_dll_build_preserves_encoded_flag_precedence_and_reuses_static_crt(self):
        with tempfile.TemporaryDirectory() as temporary:
            builder = self.fixture(Path(temporary).resolve())
            for encoded in ("", "-Ctarget-feature=+crt-static"):
                with self.subTest(encoded=encoded):
                    self.build(
                        builder,
                        environment={
                            "CARGO_ENCODED_RUSTFLAGS": encoded,
                            "RUSTFLAGS": "--unselected-plain-flags",
                        },
                    )

    def test_two_products_keep_independent_receipts_and_verify_dependency_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            builder = self.fixture(Path(temporary).resolve())
            target = MSVC_TARGETS["arm64"]
            parents = [
                builder.root / ".native-build/windows" / item for item in ("first", "second")
            ]
            for parent in parents:
                builder.dependency_provenance.reset_mock()
                result = self.build(builder, output_root=parent)
                self.assertEqual(result, parent / "win-arm64")
                self.assertEqual(
                    (result / "ThirdParty/notice.txt").read_bytes(), b"original\r\nnotice"
                )
                verify_artifact(builder, output_root=parent, inspect=fixture_contract)
                builder.dependency_provenance.assert_not_called()
                _, receipt = verify_artifact(
                    builder, output_root=parent, environment={}, inspect=fixture_contract
                )
                self.assertFalse(receipt["windowsRuntimeTested"])
                builder.dependency_provenance.assert_called_once_with(
                    {}, targets=[target], notice_env={}
                )
            builder.dependency_provenance.side_effect = None
            builder.dependency_provenance.return_value = {"source": "changed"}
            with self.assertRaisesRegex(ValueError, "dependency source"):
                verify_artifact(
                    builder, output_root=parents[0], environment={}, inspect=fixture_contract
                )

    def test_windows_artifact_contains_notice_snapshot_without_writing_source(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        graph = builder.graph
        sources = hashes([root / "LICENSE", *files(root / "ThirdParty")], root)
        target = MSVC_TARGETS["arm64"]
        result = self.build(builder)

        prepared, installed = builder.prepare_dependencies.call_args_list
        for call in (prepared, installed):
            self.assertEqual(call.kwargs["targets"], [target])
            self.assertEqual(call.kwargs["windows_target"], target)
        initial_runtime, installed_runtime = builder.capture_runtime_notices.call_args_list
        self.assertEqual(prepared.kwargs["notice_env"], initial_runtime.args[0])
        self.assertEqual(installed.kwargs["notice_env"], installed_runtime.args[0])
        self.assertNotIn("offline", prepared.kwargs)
        self.assertTrue(installed.kwargs["offline"])
        builder.prepare_compiled_dependencies.assert_called_once_with(
            root,
            prepared.args[0],
            [builder.package],
            [target],
            helper_env=initial_runtime.args[0],
            offline=True,
        )

        self.assertEqual(builder.capture_notices.call_count, 2)
        initial, recheck = builder.capture_notices.call_args_list
        self.assertIs(initial.args[0], graph.configure_remaps.call_args.kwargs["registry_snapshot"])
        self.assertEqual(builder.sysroot, graph.configure_remaps.call_args.kwargs["sysroot"])
        self.assertIs(recheck.args[0], graph.provenance.call_args.kwargs["registry_snapshot"])
        self.assertIsNot(initial.args[0], recheck.args[0])
        self.assertEqual(builder.capture_runtime_notices.call_count, 2)
        for call in builder.capture_runtime_notices.call_args_list:
            self.assertEqual(call.args[0]["CARGO_TARGET_DIR"], str(result.parent / "target"))
        self.assertEqual(
            builder.capture_runtime_notices.call_args_list[-1].kwargs, {"offline": True}
        )
        notices = builder.capture_notices.return_value
        for call in (initial, recheck):
            self.assertEqual(
                {f"ThirdParty/Rust/{name}": data for name, data in call.args[1].items()},
                {
                    name: data
                    for name, data in notices.items()
                    if name.startswith("ThirdParty/Rust/")
                },
            )
        self.assertEqual(hashes([root / "LICENSE", *files(root / "ThirdParty")], root), sources)
        installed = {
            path.relative_to(result).as_posix(): path.read_bytes()
            for path in [result / "LICENSE", *files(result / "ThirdParty")]
        }
        self.assertEqual(installed, notices)
        generated = result / "ThirdParty/fixture-1.0.0/original/LICENSE"
        generated.write_bytes(b"changed after build")
        with self.assertRaisesRegex(ValueError, "artifact differs from its receipt"):
            verify_artifact(builder)

    def test_publication_failure_restores_previous_artifact_and_extra_files_are_protected(self):
        with tempfile.TemporaryDirectory() as temporary:
            builder = self.fixture(Path(temporary).resolve())
            result = self.build(builder)
            original = hashes(files(result), result)
            for changed, diagnostic in (
                ("fixture.dll", "changed identity"),
                ("native-build.json", "receipt changed"),
                ("registry", "Registry source differs"),
                ("notice cache alias", "changed during Windows staging"),
            ):

                def publish_changed(stage, destination, verify):
                    def verify_changed():
                        if changed in {"registry", "notice cache alias"}:
                            prepare_dependencies = builder.prepare_dependencies

                            def prepare(*args, **kwargs):
                                if changed == "registry":
                                    raise ValueError(diagnostic)
                                graph, snapshot = prepare_dependencies(*args, **kwargs)
                                return graph, replace(
                                    snapshot,
                                    cache_ids=snapshot.cache_ids
                                    | {FIXTURE_NOTICE_REGISTRY: "different canonical cache"},
                                )

                            with patch.object(builder, "prepare_dependencies", side_effect=prepare):
                                verify()
                            return
                        path = destination / changed
                        if changed == "native-build.json":
                            with path.open("ab") as receipt:
                                receipt.write(b"\n")
                        else:
                            replacement = path.with_suffix(".replacement")
                            replacement.write_bytes(path.read_bytes())
                            replacement.replace(path)
                        verify()

                    publish(stage, destination, verify_changed)

                with (
                    self.subTest(changed=changed),
                    patch("sdk_tooling.windows.publish", side_effect=publish_changed),
                    self.assertRaisesRegex(ValueError, diagnostic),
                ):
                    self.build(builder)
                self.assertEqual(hashes(files(result), result), original)
            (result / "not-owned.txt").write_text("preserve")
            with self.assertRaisesRegex(ValueError, "outside its previous receipt"):
                self.build(builder)
            self.assertTrue((result / "not-owned.txt").exists())

    def test_changed_registry_before_staging_prevents_loading_the_candidate(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        result = self.build(builder)
        original = hashes(files(result), result)
        prepare_compiled = builder.prepare_compiled_dependencies.side_effect

        def prepare_changed(*args, **kwargs):
            graph, snapshot = prepare_compiled(*args, **kwargs)
            return graph, replace(
                snapshot, cache_ids={FIXTURE_BUILD_REGISTRY: "different canonical cache"}
            )

        builder.prepare_compiled_dependencies.side_effect = prepare_changed
        probe = Mock()
        with self.assertRaisesRegex(ValueError, "dependencies changed during the Windows build"):
            self.build(builder, probe=probe)
        probe.assert_not_called()
        self.assertEqual(hashes(files(result), result), original)

    def test_staging_input_change_cannot_replace_candidate(self):
        for what, diagnostic in (
            ("source", "sources changed during Windows staging"),
            ("dependency", "dependency source differs from its receipt"),
            ("compiler", "changed during Windows staging"),
            ("notice", "changed during Windows staging"),
        ):
            with self.subTest(what=what), tempfile.TemporaryDirectory() as temporary:
                builder = self.fixture(Path(temporary).resolve())
                result = self.build(builder)
                original = hashes(files(result), result)
                notices = builder.capture_notices.return_value

                def stage(_, selected_notices):
                    self.assertEqual(selected_notices, notices)
                    if what == "source":
                        builder.build_sources = lambda: {"runtime.rs": "changed"}
                    elif what == "dependency":
                        builder.graph.provenance.side_effect = lambda **_: {"source": "changed"}
                    elif what == "compiler":
                        replacement = builder.sysroot.with_name("replacement-sysroot")
                        shutil.copytree(builder.sysroot, replacement)
                        builder.sysroot = replacement
                    else:
                        builder.capture_notices.return_value = notices | {
                            "ThirdParty/fixture-1.0.0/original/LICENSE": b"changed notice"
                        }

                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.build(builder, stage_extra=stage)
                self.assertEqual(hashes(files(result), result), original)

    def test_build_requires_a_windows_worker_and_checkout_local_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            builder = self.fixture(Path(temporary).resolve())
            with (
                patch.object(windows, "sys", SimpleNamespace(platform="darwin")),
                self.assertRaisesRegex(ValueError, "native Windows worker"),
            ):
                build_library(builder, {})
            with self.assertRaisesRegex(ValueError, "native build directory"):
                self.build(builder, output_root=builder.root / "user-files")

    def test_arm64_host_builds_x64_with_the_checked_rust_compiler_and_target_std(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        builder = self.fixture(root)
        env, tools = x64_msvc_fixture(root / "VC")
        env["RUSTC"] = "inherited-rustc"
        env["CARGO_BUILD_RUSTC"] = "inherited-cargo-rustc"
        rustc = tools / builder.rustc.name
        rustc.touch(mode=0o755)
        std = root / "target-std"
        std.mkdir()
        arm64 = "aarch64-pc-windows-msvc"
        x64 = "x86_64-pc-windows-msvc"

        produced, reopened = Mock(), Mock()

        def select_native_environment(host, environment):
            self.assertEqual(host, "arm64")
            self.assertEqual(environment["VSCMD_ARG_TGT_ARCH"], "x64")
            return environment | {"VSCMD_ARG_TGT_ARCH": "arm64", "LIB": "native ARM64 libs"}, tools

        def compile(*, graph, target, library, env, rustc_args, receipt_tool):
            self.assertEqual(target, x64)
            self.assertEqual(Path(env["RUSTC"]), rustc)
            self.assertNotIn("CARGO_BUILD_RUSTC", env)
            self.assertEqual(env["RUSTUP_AUTO_INSTALL"], "0")
            self.assertEqual(
                env["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"], str(tools / "link.exe")
            )
            self.assertIs(receipt_tool, produced)
            return self.compile(
                graph=graph,
                target=target,
                library=library,
                env=env,
                rustc_args=rustc_args,
                receipt_tool=receipt_tool,
            )

        pinned = compiler_report(arm64)
        for host, report, target_installed, selected_tools, failure in (
            ("x64", pinned, False, tools, "ARM64"),
            ("arm64", pinned, False, root, "MSVC tools differ"),
            ("arm64", compiler_report(x64), False, tools, "pinned native Rust compiler"),
            ("arm64", pinned + f"host: {x64}\n", False, tools, "pinned native Rust compiler"),
            ("arm64", pinned, False, tools, "Rust standard library"),
            ("arm64", pinned, True, tools, None),
        ):
            builder.runtime_report = report
            if target_installed:
                (std / "libstd-fixture.rlib").touch()
            with (
                self.subTest(failure=failure),
                patch.object(windows, "sys", SimpleNamespace(platform="win32")),
                patch.object(
                    windows.CargoDependencies,
                    "prepare_native",
                    builder.prepare_compiled_dependencies,
                ),
                patch("sdk_tooling.windows.host_architecture", return_value=host),
                patch(
                    "sdk_tooling.windows.subprocess.check_output",
                    side_effect=lambda command, **options: self.rustc_target_libdir(
                        command, target_libdir=std, **options
                    ),
                ) as probe,
                patch("sdk_tooling.windows.compile_units", side_effect=compile) as run,
                patch("sdk_tooling.windows.probe_abi") as abi_probe,
                patch(
                    "sdk_tooling.windows.native_msvc_environment",
                    side_effect=select_native_environment,
                ) as native_msvc,
                patch(
                    "sdk_tooling.windows.cargo_build_receipt",
                    side_effect=[nullcontext(produced), nullcontext(reopened)],
                ) as evidence,
            ):
                builder.prepare_dependencies.reset_mock()
                builder.prepare_compiled_dependencies.reset_mock()
                builder.capture_runtime_notices.reset_mock()
                builder.capture_notices.reset_mock()

                def build():
                    return build_library(
                        builder,
                        env,
                        selected_tools,
                        "x64",
                        native_host="arm64",
                        inspect=fixture_contract,
                    )

                if failure:
                    with self.assertRaisesRegex(ValueError, failure):
                        build()
                    builder.prepare_dependencies.assert_not_called()
                    builder.prepare_compiled_dependencies.assert_not_called()
                    run.assert_not_called()
                    evidence.assert_not_called()
                    if host == "x64" or selected_tools != tools:
                        native_msvc.assert_not_called()
                        probe.assert_not_called()
                    else:
                        native_msvc.assert_called_once()
                else:
                    result = build()
                    self.assertEqual(result.name, "win-x64")
                    commands = [call.args[0] for call in probe.call_args_list]
                    for command in commands:
                        self.assertEqual(Path(command[0]), rustc)
                    self.assertEqual(
                        [command[1:] for command in commands],
                        [["--print", "target-libdir", "--target", x64]],
                    )
                    produced.verify.assert_called_with(
                        {x64: [FIXTURE_UNIT]},
                        fixture_dependencies(x64),
                        [x64],
                        "fixture-ffi",
                        "fixture",
                    )
                    first_verify, installed_verify = produced.verify.call_args_list
                    self.assertEqual(first_verify, installed_verify)
                    _, receipt = verify_artifact(
                        builder, "x64", environment=env, inspect=fixture_contract
                    )
                    self.assertEqual(receipt["compiler"], pinned)
                    reopened.verify.assert_called_once_with(
                        {x64: [FIXTURE_UNIT]},
                        fixture_dependencies(x64),
                        [x64],
                        "fixture-ffi",
                        "fixture",
                    )
                    self.assertEqual(native_msvc.call_count, 2)
                    for call in builder.capture_runtime_notices.call_args_list:
                        self.assertEqual(call.args[0]["LIB"], "native ARM64 libs")
                        self.assertEqual(Path(call.args[0]["RUSTC"]), rustc)
                    initial, recheck = builder.prepare_dependencies.call_args_list
                    compiled = builder.prepare_compiled_dependencies.call_args
                    for helper_env in (
                        initial.kwargs["notice_env"],
                        compiled.kwargs["helper_env"],
                        recheck.kwargs["notice_env"],
                    ):
                        self.assertEqual(helper_env["LIB"], "native ARM64 libs")
                        self.assertEqual(Path(helper_env["RUSTC"]), rustc)
                    self.assertNotIn("offline", initial.kwargs)
                    self.assertTrue(compiled.kwargs["offline"])
                    self.assertTrue(recheck.kwargs["offline"])
                    self.assertEqual(
                        builder.dependency_provenance.call_args.kwargs["notice_env"]["LIB"],
                        "native ARM64 libs",
                    )
                    for call in evidence.call_args_list:
                        self.assertEqual(call.kwargs["cwd"], root)
                        self.assertEqual(call.kwargs["target"], arm64)
                        self.assertEqual(call.kwargs["env"]["LIB"], "native ARM64 libs")
                        self.assertEqual(
                            call.kwargs["expected_sha256"],
                            receipt["toolInputs"][CARGO_BUILD_RECEIPT.as_posix()],
                        )
                    self.assertEqual(Path(evidence.call_args_list[0].kwargs["env"]["RUSTC"]), rustc)
                    self.assertEqual(
                        receipt["toolchain"], {"backend": "msvc", "host": arm64, "target": x64}
                    )
                    self.assertFalse(receipt["windowsRuntimeTested"])
                    self.assertEqual(receipt["abiProbeArchitecture"], "x64")
                    abi_probe.assert_called_once()


if __name__ == "__main__":
    unittest.main()
