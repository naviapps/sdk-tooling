"""Shared Rust C ABI product metadata, dependencies and build input provenance."""

import json
import os
import re
import subprocess
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from . import c_abi, cargo_tools, registry_notices, rust_tools
from .artifacts import files, hashes
from .c_compiler import compile_c
from .cargo import (
    REGISTRY_NOTICE_INDEX,
    REGISTRY_UPSTREAM_DIRECTORY,
    REGISTRY_UPSTREAM_INDEX,
    CargoDependencies,
    _notice_environment,
    notice_root,
)
from .cargo_build import CargoBuildReceipt
from .git_context import REPOSITORY_VARIABLES_SOURCE
from .manifest import (
    MANIFEST,
    NATIVE_SECTION_INPUT,
    c_binding_settings,
    macos_module,
    native_section_sha256,
)

DARWIN_TARGETS = ("aarch64-apple-darwin", "x86_64-apple-darwin")
WINDOWS_X64_TARGET = "x86_64-pc-windows-msvc"
NOTICE_TARGETS = (*DARWIN_TARGETS, WINDOWS_X64_TARGET)
CARGO_BUILD_RECEIPT = Path("crates/cargo-consumer-identity/src/bin/sdk-cargo-build-receipt.rs")


class RustCompiler(NamedTuple):
    banner: str
    version: str
    revision: str
    sysroot: Path
    report: str


@contextmanager
def cargo_build_receipt(*, cwd, env=None, target=None, expected_sha256=None):
    source = cargo_tools.source_root() / CARGO_BUILD_RECEIPT
    env = dict(os.environ if env is None else env)
    executable = "sdk-cargo-build-receipt.exe" if os.name == "nt" else "sdk-cargo-build-receipt"
    with tempfile.TemporaryDirectory(prefix="sdk-cargo-build-receipt-") as temporary:
        tool = rust_tools.StandaloneTool(
            source,
            Path(temporary).resolve() / executable,
            label="Cargo build receipt verifier",
            cwd=cwd,
            env=env,
            rustc=env.get("RUSTC", "rustc"),
            target=target,
            digest=expected_sha256,
        )
        yield CargoBuildReceipt(tool.run, verify_tool=tool.verify_unchanged)


def tool_input_hashes(*platform_sources):
    """Record shared build inputs and only the relevant platform implementation."""
    package = Path(__file__).resolve().parent
    rust_root = cargo_tools.source_root(package=package)
    rust_sources = (rust_root / CARGO_BUILD_RECEIPT, rust_root / REPOSITORY_VARIABLES_SOURCE)
    shared_sources = (
        Path(__file__),
        package / "artifacts.py",
        package / "c_abi.py",
        package / "c_compiler.py",
        package / "c_headers.py",
        package / "cargo.py",
        package / "cargo_build.py",
        package / "cargo_tools.py",
        package / "git_context.py",
        package / "manifest.py",
        package / "native_plan.py",
        package / "registry_notices.py",
        package / "registry_sources.py",
        package / "runtime_notices.py",
    )
    return (
        hashes([*shared_sources, *platform_sources], package)
        | hashes(rust_sources, rust_root)
        | cargo_tools.registry_inputs(package=package)
        | cargo_tools.runtime_notice_inputs(package=package)
        | cargo_tools.c_declaration_inputs(package=package)
    )


class FfiProduct:
    def __init__(
        self,
        root,
        ffi="crates/ffi",
        *,
        symbol_prefix,
        notice_packages=None,
        notice_directory="ThirdParty",
        specification=MANIFEST,
    ):
        self.root = Path(root).resolve()
        self.ffi = self.root / ffi
        if not self.ffi.resolve().is_relative_to(self.root):
            raise ValueError("FFI source must be inside its SDK")
        self.manifest = tomllib.loads((self.ffi / "Cargo.toml").read_text())
        self.package = self.manifest["package"]["name"]
        self.notice_packages = tuple(notice_packages or [self.package])
        self.notice_root = notice_root(self.root, notice_directory)
        self.specification = self.root / specification
        if not self.specification.resolve().is_relative_to(self.root):
            raise ValueError("Native specification must be inside its repository")
        self.library = self.manifest.get("lib", {}).get("name", self.package.replace("-", "_"))
        if not re.fullmatch(r"[A-Za-z_]\w*", symbol_prefix):
            raise ValueError("A C identifier prefix is required")
        self.symbol_prefix = symbol_prefix
        self.binding_settings = c_binding_settings(self.ffi, self.manifest["package"])
        self.generated_bindings = (
            c_abi.GeneratedBindings(
                self.ffi,
                macos_module(self.ffi, self.binding_settings),
                symbol_prefix,
                umbrella=self.binding_settings.get("umbrella", True),
            )
            if self.binding_settings.get("generated")
            else None
        )
        self.module_map = (
            self.generated_bindings.module_map
            if self.generated_bindings
            else self.ffi / "module.modulemap"
        )
        self.compiler = tomllib.loads((self.root / "rust-toolchain.toml").read_text())["toolchain"][
            "channel"
        ]

    @property
    def version(self):
        version = self.manifest["package"]["version"]
        if isinstance(version, dict) and version.get("workspace") is True:
            version = tomllib.loads((self.root / "Cargo.toml").read_text())["workspace"]["package"][
                "version"
            ]
        if not isinstance(version, str) or not version:
            raise ValueError("The FFI package must declare or inherit its Cargo version")
        return version

    def _read_module_map(self):
        if not self.generated_bindings:
            return self.module_map.read_bytes()
        data = c_abi.ordinary_file(self.module_map).read_bytes()
        if data != self.generated_bindings.module_map_contents:
            raise ValueError("The generated XCFramework module map differs from its declaration")
        return data

    @property
    def headers(self):
        if self.generated_bindings:
            self._read_module_map()
            return [c_abi.ordinary_file(self.generated_bindings.header)]
        root = self.ffi / "include"
        names = re.findall(r'\bheader\s+"([^"\n]+)"', self.module_map.read_text())
        if not names:
            raise ValueError("The C module map must declare its public headers")
        paths = [root / name for name in names]
        if any(not p.resolve().is_relative_to(root.resolve()) or not p.is_file() for p in paths):
            raise ValueError("Public headers must be files inside the SDK include directory")
        return paths

    def abi_headers(self, *, windows=False):
        if not windows:
            return self.headers
        if self.generated_bindings:
            headers = self.headers
            if self.generated_bindings.windows_header is not None:
                headers.append(c_abi.ordinary_file(self.generated_bindings.windows_header))
            return headers
        return sorted((self.ffi / "include").rglob("*.h"))

    def compile_abi_probe(
        self, output, *, compiler, libraries, env, abi_versions, windows=False, flags=()
    ):
        """Link a C caller against the named artifact and compile its ABI assertions."""
        include = self.ffi / "include"
        lines = ["#include <inttypes.h>", "#include <stdio.h>"]
        for header in self.abi_headers(windows=windows):
            name = header.relative_to(include).as_posix()
            if any(character in name for character in ('"', "\\", "\r", "\n")):
                raise ValueError("Invalid public ABI header name")
            lines.append(f'#include "{name}"')
        lines += ["", "int main(void) {"]
        for index, (getter, expected) in enumerate(abi_versions.items()):
            macro = getter.upper()
            # The one legacy consumer supplies its independently pinned value and a
            # historical header without the macro. All current SDKs require it above.
            lines += [
                f"#ifdef {macro}",
                f'_Static_assert({macro} == {expected}u, "Unexpected ABI macro: {macro}");',
                "#endif",
                f"    uint32_t (*get_abi_{index})(void) = &{getter};",
                f"    uint32_t abi_{index} = get_abi_{index}();",
                f"    if (abi_{index} != {expected}u) {{",
                f'        fprintf(stderr, "{getter}: expected {expected}, found %" PRIu32 "\\n", abi_{index});',
                "        return 1;",
                "    }",
            ]
        lines += ["    return 0;", "}"]
        source = output.with_suffix(".c")
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return compile_c(
            source,
            output=output,
            compiler=compiler,
            include_dirs=[include],
            libraries=libraries,
            style="msvc" if windows else "clang",
            cwd=output.parent,
            env=env,
            flags=flags,
        )

    def run_abi_probe(self, executable, env):
        try:
            subprocess.run(
                [str(executable)], cwd=executable.parent, env=env, check=True, timeout=30
            )
        except subprocess.CalledProcessError as error:
            raise ValueError(f"Native ABI runtime probe failed for {self.library}") from error

    def hashes(self, paths, relative_to=None):
        return hashes(paths, relative_to or self.root)

    def _mandatory_sources(self):
        paths = [self.root / name for name in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")]
        paths += list((self.root / "crates").rglob("Cargo.toml"))
        paths += list((self.root / "crates").rglob("build.rs"))
        paths += self.headers + [self.module_map]
        paths += [p for p in files(self.notice_root) if p.name != ".DS_Store"]
        license_path = self.root / "LICENSE"
        if license_path.is_file():
            paths.append(license_path)
        if self.specification != self.root / MANIFEST and self.specification.is_file():
            paths.append(self.specification)
        return paths

    def _source_hashes(self, paths):
        inputs = hashes(paths, self.root)
        if self.specification == self.root / MANIFEST:
            # The other sections do not contribute to native artifact generation.
            if NATIVE_SECTION_INPUT in inputs:
                raise ValueError(
                    f"Native source path collides with the manifest input: {NATIVE_SECTION_INPUT}"
                )
            inputs[NATIVE_SECTION_INPUT] = native_section_sha256(self.root)
        return inputs

    def capture_runtime_notices(self, env, *, offline=False):
        """Verify the selected compiler and freeze its original runtime notices."""
        relative = self.notice_root.relative_to(self.root).as_posix()
        result = cargo_tools.run(
            self.root,
            "rust-runtime",
            [relative, env["RUSTC"]],
            env=_notice_environment(env, offline=offline),
            capture_output=True,
        )
        if result.returncode:
            message = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(message or "Rust runtime notice verification failed")
        captured = json.loads(result.stdout)
        compiler = captured["compiler"]
        compiler["sysroot"] = Path(compiler["sysroot"])
        files = {name: bytes.fromhex(data) for name, data in captured["files"].items()}
        return files, RustCompiler(**compiler)

    def capture_registry(self, graph, notice_graph=None, *, env, offline=False, script_roots=False):
        """Verify registry sources and any selected notices in one Rust invocation."""
        directory = (
            self.notice_root.relative_to(self.root).as_posix() if notice_graph is not None else None
        )
        return registry_notices.snapshot(
            graph,
            env=_notice_environment(env, offline=offline),
            notice_graph=notice_graph,
            notice_directory=directory,
            script_roots=script_roots,
        )

    def capture_notices(self, registry_snapshot, runtime_files):
        """Freeze source originals and already verified registry notices for distribution."""
        relative = self.notice_root.relative_to(self.root).as_posix()
        generated, retained = registry_snapshot.files, registry_snapshot.retained
        reserved = {PurePosixPath(name).parts[0].casefold() for name in generated}
        originals = {f"{relative}/Rust/{name}": data for name, data in runtime_files.items()}
        originals.update({f"{relative}/{name}": data for name, data in retained.items()})
        for path in files(self.notice_root):
            if path.name == ".DS_Store":
                continue
            name = path.relative_to(self.notice_root)
            label = f"{relative}/{name.as_posix()}"
            if label in originals:
                continue
            if name.parts[0] in (REGISTRY_UPSTREAM_DIRECTORY, REGISTRY_UPSTREAM_INDEX):
                raise ValueError("Registry upstream notice paths changed during capture")
            if name.parts[0].casefold() in reserved:
                raise ValueError("Move generated Cargo notices out of the source notice directory")
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Expected an ordinary notice file: {path}")
            originals[label] = path.read_bytes()
        license_path = self.root / "LICENSE"
        if license_path.is_symlink():
            raise ValueError("Expected an ordinary SDK LICENSE")
        if license_path.is_file():
            originals["LICENSE"] = license_path.read_bytes()
        return originals | {f"{relative}/{name}": data for name, data in generated.items()}

    def notices(self, snapshot):
        """Render the combined framework notice in source path order."""
        relative = self.notice_root.relative_to(self.root).as_posix()
        omitted = {
            f"{relative}/Rust/provenance.json",
            f"{relative}/{REGISTRY_NOTICE_INDEX}",
            f"{relative}/{REGISTRY_UPSTREAM_INDEX}",
        }
        names = sorted(snapshot.keys() - omitted - {"LICENSE"}, key=PurePosixPath)
        if "LICENSE" in snapshot:
            names.insert(0, "LICENSE")
        return b"\n\n".join(f"===== {name} =====\n".encode() + snapshot[name] for name in names)

    def build_sources(self, *, windows=True):
        # Capture the conservative input tree for build-time drift checks and
        # Windows receipts. XCFramework receipts use recorded production inputs.
        paths = self._mandatory_sources()
        if windows and self.generated_bindings and self.generated_bindings.windows_header:
            paths.append(c_abi.ordinary_file(self.generated_bindings.windows_header))
        return self._source_hashes(
            paths + [p for p in files(self.root / "crates") if p.name != ".DS_Store"]
        )

    def prepare_dependencies(
        self,
        env,
        *,
        targets,
        windows_target=WINDOWS_X64_TARGET,
        notice_env=None,
        offline=False,
        script_roots=False,
    ):
        """Resolve and verify build and notice sources from the same Cargo metadata."""
        return CargoDependencies.prepare_native(
            self.root,
            env,
            [self.package],
            targets,
            notices=(
                self.notice_packages,
                (*DARWIN_TARGETS, windows_target),
                self.notice_root.relative_to(self.root).as_posix(),
            ),
            helper_env=notice_env,
            offline=offline,
            script_roots=script_roots,
        )

    def dependency_provenance(self, env, *, targets, notice_env=None):
        """Resolve fresh dependency provenance without changing compiler flags."""
        graph, registry = CargoDependencies.prepare_native(
            self.root, env, [self.package], targets, helper_env=notice_env, offline=True
        )
        return graph.provenance(registry_snapshot=registry)
