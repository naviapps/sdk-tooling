"""Record packages and feature sets from a native Cargo build."""

import json
import subprocess
import sys
from itertools import islice
from pathlib import Path


def rustflags(env):
    """Read Cargo's flags without shell unquoting, honoring even empty encoded values."""
    encoded = env.get("CARGO_ENCODED_RUSTFLAGS")
    if encoded is None:
        return env.get("RUSTFLAGS", "").split()
    return encoded.split("\x1f") if encoded else []


def _package(package):
    return package["name"], package["version"], package.get("source") or "workspace"


_UNIT_FIELDS = ("name", "version", "source", "targetName", "compilation")


def _vector(values):
    if not isinstance(values, (list, tuple)):
        raise TypeError("Expected a list of Cargo build evidence fields")
    return [str(len(values)), *values]


def _read_vector(fields):
    count = int(next(fields))
    values = list(islice(fields, count))
    if len(values) != count:
        raise ValueError("Incomplete compiled unit fields")
    return values


class CargoBuildReceipt:
    """Project Cargo JSON into the pinned Rust compiler-evidence protocol."""

    def __init__(self, run, *, verify_tool=None):
        self._run = run
        self._verify_tool = verify_tool
        self._verified_request = None

    def _request(self, operation, fields):
        if any(not isinstance(field, str) or "\0" in field for field in fields):
            raise ValueError("Invalid Cargo build evidence field")
        request = "\0".join(fields).encode("utf-8")
        # Rust verification depends only on the complete request and helper bytes.
        can_reuse = operation == "verify" and self._verify_tool is not None
        if can_reuse and request == self._verified_request:
            self._verify_tool()
            return b""
        result = self._run(operation, input_bytes=request)
        if result.returncode == 2 and result.stderr and not result.stdout:
            raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
        if result.returncode or result.stderr or bool(result.stdout) != (operation == "record"):
            raise ValueError("Unexpected response from the Cargo build receipt verifier")
        if can_reuse:
            self._verified_request = request
        return result.stdout

    def record(self, package, target, target_directory, library, packages, artifacts):
        dependencies = [[item["id"], item["manifest_path"], *_package(item)] for item in packages]
        rows = [
            [
                artifact["package_id"],
                artifact["manifest_path"],
                artifact["target"]["name"],
                *_vector(artifact["target"]["kind"]),
                *_vector(artifact["target"]["crate_types"]),
                *_vector(artifact["filenames"]),
                *_vector(artifact["features"]),
            ]
            for artifact in artifacts
        ]
        output = self._request(
            "record",
            [
                package,
                target,
                str(target_directory),
                str(library),
                str(len(dependencies)),
                *(field for row in dependencies for field in row),
                str(len(rows)),
                *(field for row in rows for field in row),
            ],
        )
        try:
            fields = iter(output.decode("utf-8").split("\0"))
            units = []
            for _ in range(int(next(fields))):
                unit = {field: next(fields) for field in _UNIT_FIELDS}
                unit["kind"] = _read_vector(fields)
                unit["features"] = _read_vector(fields)
                units.append(unit)
            if next(fields, None) is not None:
                raise ValueError("Trailing compiled unit fields")
        except (ValueError, StopIteration):
            raise ValueError("Unexpected response from the Cargo build receipt verifier") from None
        return units

    def verify(self, build, dependencies, targets, package, library):
        if not isinstance(build, dict):
            raise ValueError("Cargo build receipt differs from the selected targets")
        try:
            known = [
                [
                    *_package(item),
                    str(len(item["features"])),
                    *(
                        field
                        for target, features in item["features"].items()
                        for field in (target, *_vector(features))
                    ),
                ]
                for item in dependencies["packages"]
            ]
            fields = [
                package,
                library,
                *_vector(targets),
                *_vector(list(build)),
                *_vector(dependencies["roots"]),
                *_vector(dependencies["targets"]),
                str(len(known)),
                *(field for row in known for field in row),
            ]
        except (AttributeError, KeyError, TypeError):
            raise ValueError(
                "Cargo build receipt requires verified dependency information"
            ) from None
        for units in build.values():
            if not isinstance(units, list):
                raise ValueError("Cargo build receipt has no compiled units")
            fields.append(str(len(units)))
            try:
                for unit in units:
                    if not isinstance(unit, dict) or set(unit) != {
                        *_UNIT_FIELDS,
                        "kind",
                        "features",
                    }:
                        raise TypeError("Invalid compiled unit fields")
                    fields.extend(unit[name] for name in _UNIT_FIELDS)
                    fields.extend(_vector(unit["kind"]))
                    fields.extend(_vector(unit["features"]))
            except TypeError:
                raise ValueError("Cargo build receipt has an invalid compiler artifact") from None
        self._request("verify", fields)


def compiler_artifacts(command, *, root, env):
    """Yield the artifact messages from a successful Cargo build."""
    try:
        result = subprocess.run(command, cwd=root, env=env, stdout=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError as error:
        # Cargo normally renders diagnostics to stderr. Keep any compiler diagnostics
        # present in the captured JSON as well, without masking the original failure.
        for line in (error.stdout or b"").splitlines():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("reason") == "compiler-message":
                diagnostic = message.get("message")
                rendered = diagnostic.get("rendered") if isinstance(diagnostic, dict) else None
                if isinstance(rendered, str):
                    sys.stderr.write(rendered)
        raise
    yield from completed_artifacts(result.stdout)


def completed_artifacts(output):
    """Read Cargo artifact messages through the build completion record."""
    start = b"{" if isinstance(output, bytes) else "{"
    for line in output.splitlines():
        if not line.startswith(start):
            continue
        message = json.loads(line)
        if message.get("reason") == "build-finished":
            if message.get("success") is not True:
                raise ValueError("Cargo didn't report a successful native build")
            return
        if message.get("reason") == "compiler-artifact":
            yield message
    raise ValueError("Cargo didn't report a successful native build")


def compile_units(*, graph, target, library, env, rustc_args, receipt_tool):
    """Build the selected release library and record its compiler outputs."""
    (selected_package,) = graph.roots
    return _compile_units(
        root=graph.root,
        selected_package=selected_package,
        packages=graph.packages,
        target=target,
        library=library,
        env=env,
        rustc_args=rustc_args,
        receipt_tool=receipt_tool,
    )


def compile_darwin_slices(
    *,
    root,
    package,
    packages_by_target,
    library,
    install_name,
    minimum_macos,
    target_directory,
    env,
    receipt_tool,
):
    """Build and verify Darwin libraries in the order of the supplied Cargo package graphs."""
    target_directory = (Path(root) / target_directory).resolve()
    deployment = f"-Clink-arg=-mmacosx-version-min={minimum_macos}"
    flags = [flag for flag in rustflags(env) if flag != deployment]
    env = dict(
        env,
        MACOSX_DEPLOYMENT_TARGET=minimum_macos,
        CARGO_TARGET_DIR=str(target_directory),
        CARGO_ENCODED_RUSTFLAGS="\x1f".join([*flags, deployment]),
        CARGO_PROFILE_RELEASE_STRIP="none",
        ZERO_AR_DATE="1",
    )
    rustc_args = (
        f"-Clink-arg=-Wl,-install_name,{install_name}",
        "-Clink-arg=-Xlinker",
        "-Clink-arg=-oso_prefix",
        "-Clink-arg=-Xlinker",
        f"-Clink-arg={target_directory}/",
    )
    libraries, units = [], {}
    for target, packages in packages_by_target.items():
        path = target_directory / target / "release" / f"lib{library}.dylib"
        units[target] = _compile_units(
            root=root,
            selected_package=package,
            packages=packages,
            target=target,
            library=path,
            env=env,
            rustc_args=rustc_args,
            receipt_tool=receipt_tool,
        )
        libraries.append(path)
    return libraries, units


def _compile_units(
    *, root, selected_package, packages, target, library, env, rustc_args, receipt_tool
):
    command = [
        "cargo",
        "rustc",
        "--lib",
        "-p",
        selected_package,
        "--release",
        "--target",
        target,
        "--locked",
        "--offline",
        "--message-format=json-render-diagnostics",
        "--",
        *rustc_args,
    ]
    return receipt_tool.record(
        selected_package,
        target,
        env["CARGO_TARGET_DIR"],
        library,
        packages,
        compiler_artifacts(command, root=root, env=env),
    )


def verify_units(build, dependencies, targets, package, library, *, receipt_tool):
    """Verify portable receipt records against their declared native build scope."""
    receipt_tool.verify(build, dependencies, targets, package, library)
