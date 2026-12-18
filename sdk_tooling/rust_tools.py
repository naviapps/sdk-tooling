"""Select the Rust compiler and invoke standalone native build tools."""

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

C_HEADER_SOURCE = Path("crates/c_header.rs")
PE_HEADER_SOURCE = Path("crates/pe_header.rs")


def select_build_rustc(root, env, *, compiler=None):
    """Pin build subprocesses to one absolute compiler launcher for this SDK."""
    root = Path(root).absolute()
    command = os.fspath(compiler or env.get("RUSTC") or env.get("CARGO_BUILD_RUSTC") or "rustc")
    path = Path(command)
    if command == path.name:
        candidates = (
            root / directory / path for directory in env.get("PATH", os.defpath).split(os.pathsep)
        )
    else:
        candidates = (root / path,)
    for candidate in candidates:
        if selected := shutil.which(str(candidate)):
            # Keep the launcher name; a rustup proxy may be a symlink to rustup.
            env["RUSTC"] = selected
            env.pop("CARGO_BUILD_RUSTC", None)
            return selected
    raise ValueError("Select the pinned native Rust compiler before building")


def compile_arguments(executable, *, rustc="rustc", target=None, linker=None):
    """Compile a standalone Rust tool from source bytes supplied on stdin."""
    command = [rustc, "--edition=2024", "--crate-name", executable.stem.replace("-", "_")]
    if target:
        command += ["--target", target, "-Ctarget-feature=+crt-static"]
    if linker is not None:
        command.append(f"-Clinker={linker}")
    return [*command, "-o", executable, "-"]


def pe_inspection_request(
    executable, library, machine, expected_exports, *, require_static_crt=False
):
    """Build the PE inspector command and its NUL-terminated export request."""
    names = tuple(expected_exports)
    if any("\0" in name for name in names):
        raise ValueError("DLL exports differ from the public C header")
    request = b"".join(name.encode() + b"\0" for name in names)
    command = [executable, Path(library).absolute(), f"{machine:x}"]
    if require_static_crt:
        command.append("--require-static-crt")
    return command, request


class StandaloneTool:
    """Compile a Rust helper once and bind each request to its checked bytes."""

    def __init__(
        self,
        source,
        executable,
        *,
        label,
        cwd,
        env,
        rustc="rustc",
        target=None,
        digest=None,
        validate_executable=None,
        checked_sources=(),
    ):
        self._source = source
        self._executable = executable
        self._label = label
        self._cwd = cwd
        self._env = env
        self._compile = compile_arguments(executable, rustc=rustc, target=target)
        self._source_sha256 = digest
        self._executable_sha256 = None
        self._validate_executable = validate_executable
        self._checked_sources = checked_sources

    @staticmethod
    def _ordinary_file(path, label):
        if not path.is_file() or path.resolve(strict=True) != path:
            raise ValueError(f"Expected an ordinary {label} file")
        return path

    def _digest(self, path, label):
        with self._ordinary_file(path, label).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def prepare(self):
        if self._executable_sha256 is not None:
            return
        source = self._source
        if isinstance(source, Path):
            source = self._ordinary_file(source, f"{self._label} source").read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        if self._source_sha256 is not None and digest != self._source_sha256:
            raise ValueError(f"The {self._label} differs from its build input")
        subprocess.run(
            self._compile, input=source, cwd=self._cwd, env=self._env, check=True, timeout=120
        )
        executable_digest = self._digest(self._executable, f"compiled {self._label}")
        if self._validate_executable is not None:
            self._validate_executable(self._executable)
        self._source_sha256 = digest
        self._executable_sha256 = executable_digest
        self.verify_unchanged()

    def verify_unchanged(self):
        """Recheck the checked source and executable after compilation."""
        if isinstance(self._source, Path) and (
            self._digest(self._source, f"{self._label} source") != self._source_sha256
        ):
            raise ValueError(f"The {self._label} source changed during inspection")
        if any(
            self._digest(path, "inspection source") != sha for path, sha in self._checked_sources
        ):
            raise ValueError(f"The {self._label} source changed during inspection")
        if self._digest(self._executable, f"compiled {self._label}") != self._executable_sha256:
            raise ValueError(f"The compiled {self._label} changed during inspection")

    def run(self, *arguments, input_bytes=None, env=None):
        if self._executable_sha256 is None:
            self.prepare()
        else:
            self.verify_unchanged()
        result = subprocess.run(
            [self._executable, *arguments],
            input=input_bytes,
            capture_output=True,
            cwd=self._cwd,
            env=self._env if env is None else env,
            check=False,
            timeout=120,
        )
        self.verify_unchanged()
        return result


def standalone_tool_with_modules(source, executable, modules, **options):
    """Compile checked in-tree modules together in one stdin input."""
    checked_sources = []

    def snapshot(item):
        raw = (
            StandaloneTool._ordinary_file(item, "inspection source").read_bytes()
            if isinstance(item, Path)
            else item
        )
        sha = hashlib.sha256(raw).hexdigest()
        if isinstance(item, Path):
            checked_sources.append((item, sha))
        return raw, sha

    assembled, primary_sha = snapshot(source)
    digests = [primary_sha]
    for name, module_source in modules:
        declaration = f'#[path = "../../{name}.rs"]\nmod {name};'.encode()
        if assembled.count(declaration) != 1:
            raise ValueError(f"Expected one Rust {name} module declaration")
        raw, digest = snapshot(module_source)
        assembled = assembled.replace(declaration, f"mod {name} {{\n".encode() + raw + b"\n}", 1)
        digests.append(digest)
    return StandaloneTool(
        assembled, executable, checked_sources=checked_sources, **options
    ), digests


def c_header_tool(source, header_source, executable, **options):
    """Compile an inspector and its C header module."""
    return standalone_tool_with_modules(
        source, executable, (("c_header", header_source),), **options
    )


class _MacOSInspector:
    def __init__(self, run, source_sha256, header_sha256):
        self._run = run
        self._source_sha256 = source_sha256
        self._header_sha256 = header_sha256

    def _matches(self, expected_sha256, expected_header_sha256):
        return (
            expected_sha256 == self._source_sha256 and expected_header_sha256 == self._header_sha256
        )

    def assemble_xcframework(
        self,
        output,
        work,
        *,
        module,
        libraries,
        headers,
        module_map,
        plist,
        notices,
        expected_sha256,
        expected_header_sha256,
        env=None,
    ):
        """Stage and package the supplied member bytes with the checked native helper."""
        if not self._matches(expected_sha256, expected_header_sha256):
            raise ValueError("Mach-O inspector source differs from its framework assembly input")
        libraries = tuple(Path(path).absolute() for path in libraries)
        if len(libraries) != 2:
            raise ValueError("Provide the two macOS framework slices")
        members = (*headers.values(), module_map, plist, notices)
        request = b"".join(
            part for data in members for part in (struct.pack("<Q", len(data)), data)
        )
        result = self._run(
            "--assemble-xcframework",
            Path(output).absolute(),
            Path(work).absolute(),
            module,
            *libraries,
            *headers,
            input_bytes=request,
            env=env,
        )
        if result.returncode == 2 and result.stderr and not result.stdout:
            raise ValueError(os.fsdecode(result.stderr).strip())
        result.check_returncode()
        if result.stdout or result.stderr:
            raise ValueError("Unexpected response from the macOS framework assembler")

    def inspect_c_header(
        self,
        library,
        *,
        minimum_macos,
        install_name,
        header,
        symbol_prefix,
        abi_macro,
        expected_sha256,
        expected_header_sha256,
        signed_framework=None,
        expected_abi=None,
    ):
        if not self._matches(expected_sha256, expected_header_sha256):
            raise ValueError("Mach-O inspector source differs from the build receipt")
        arguments = [
            Path(library).absolute(),
            minimum_macos,
            install_name,
            symbol_prefix,
            abi_macro,
        ]
        if signed_framework is None:
            mode = "--inspect-c-header"
        else:
            mode = "--inspect-signed-framework"
            arguments.extend(
                (
                    Path(signed_framework).absolute(),
                    "" if expected_abi is None else str(expected_abi),
                )
            )
        result = self._run(mode, *arguments, input_bytes=header)
        if result.returncode == 2 and result.stderr and not result.stdout:
            raise ValueError(os.fsdecode(result.stderr).strip())
        if result.returncode or result.stderr:
            raise ValueError("Unexpected response from the Mach-O inspector")
        if not result.stdout.isdigit():
            raise ValueError("Unexpected C header contract from the Mach-O inspector")
        return int(result.stdout)

    def production_sources(
        self, paths, *, root, target_directory, required, expected_sha256, expected_header_sha256
    ):
        """Select repository-relative compiler sources across all native targets."""
        root = Path(root)
        output = self._read_dependencies(
            "--production-sources",
            root,
            target_directory,
            required,
            *paths,
            expected_sha256=expected_sha256,
            expected_header_sha256=expected_header_sha256,
        )
        return [root / os.fsdecode(path) for path in output.split(b"\0")]

    def build_script_inputs(
        self, roots, *, root, target_directory, expected_sha256, expected_header_sha256
    ):
        """Inventory the admitted build-script trees, including empty directories."""
        output = self._read_dependencies(
            "--build-script-inputs",
            root,
            target_directory,
            *roots,
            expected_sha256=expected_sha256,
            expected_header_sha256=expected_header_sha256,
        )
        files, directories = self._source_members(output, b"f", b"d")
        return sorted(Path(root) / name for name in files), sorted(
            name.as_posix() for name in directories
        )

    def native_inputs(
        self,
        paths,
        roots,
        *,
        root,
        target_directory,
        required,
        expected_sha256,
        expected_header_sha256,
    ):
        """Select compiler sources and build-script inputs in one inspection."""
        output = self._read_dependencies(
            "--native-inputs",
            root,
            target_directory,
            required,
            *paths,
            "--",
            *roots,
            expected_sha256=expected_sha256,
            expected_header_sha256=expected_header_sha256,
        )
        sources, files, directories = self._source_members(output, b"s", b"f", b"d")
        if not sources:
            raise ValueError("Native input inventory omits production sources")
        root = Path(root)
        return (
            [root / name for name in sources],
            sorted(root / name for name in files),
            sorted(name.as_posix() for name in directories),
        )

    @staticmethod
    def _source_members(output, *kinds):
        members = {kind: [] for kind in kinds}
        for entry in output.removesuffix(b"\0").split(b"\0"):
            kind, name = entry[:1], Path(os.fsdecode(entry[1:]))
            if kind not in members or not name.parts or name.is_absolute() or ".." in name.parts:
                raise ValueError("Unexpected response from the build-script input verifier")
            members[kind].append(name)
        return [members[kind] for kind in kinds]

    def verify_clang_dependencies(
        self, text, target, *, client, checkout, header, expected_sha256, expected_header_sha256
    ):
        output = self._read_dependencies(
            "--verify-clang-dependencies",
            target,
            client,
            checkout,
            header,
            expected_sha256=expected_sha256,
            expected_header_sha256=expected_header_sha256,
            input_bytes=text.encode(),
        )
        resolved = Path(os.fsdecode(output))
        if not resolved.is_absolute():
            raise ValueError("Unexpected response from the Clang dependency verifier")
        return resolved

    def _read_dependencies(
        self, *arguments, expected_sha256, expected_header_sha256, input_bytes=None
    ):
        if not self._matches(expected_sha256, expected_header_sha256):
            raise ValueError("The compiler dependency parser differs from its build input")
        result = self._run(*arguments, input_bytes=input_bytes)
        if result.returncode == 2:
            raise ValueError(result.stderr.decode().strip())
        if result.returncode == 1 and result.stderr and not result.stdout:
            raise OSError(result.stderr.decode().strip())
        result.check_returncode()
        return result.stdout


@contextmanager
def macho_inspector(source, header_source, *, cwd=None, env=None):
    """Compile the macOS helper once for assembly and inspection."""
    with tempfile.TemporaryDirectory(prefix="sdk-macos-inspector-") as temporary:
        directory = Path(temporary).resolve()
        name = "sdk-macos-inspector.exe" if os.name == "nt" else "sdk-macos-inspector"
        rustc = env.get("RUSTC", "rustc") if env is not None else "rustc"
        tool, digests = c_header_tool(
            source,
            header_source,
            directory / name,
            label="Mach-O inspector",
            cwd=cwd,
            env=env,
            rustc=rustc,
        )
        yield _MacOSInspector(tool.run, *digests)
