"""Read locked Cargo metadata and run the Rust Git source inspector."""

import subprocess
from contextlib import nullcontext

from . import cargo_tools
from .workspaces import temporary_workspace

PackageIdentity = tuple[str, str, str | None]


def package_identity(package) -> PackageIdentity:
    return package["name"], package["version"], package.get("source")


def offline_command(arguments, root, env, *, operation):
    try:
        return subprocess.check_output(
            arguments, cwd=root, env=env, stderr=subprocess.PIPE, timeout=120
        )
    except subprocess.TimeoutExpired:
        failure = "timed out"
    except subprocess.CalledProcessError as error:
        failure = f"exited with status {error.returncode}"
    except OSError:
        failure = "could not start or communicate with the subprocess"
    except subprocess.SubprocessError:
        failure = "subprocess failed"
    # Only the fixed operation label is safe to retain from this inspection.
    raise RuntimeError(
        f"Offline Cargo dependency inspection failed ({operation}): {failure}"
    ) from None


def locked_metadata_output(root, target, env):
    """Run Cargo's locked offline metadata command for an explicit target."""
    command = [
        "cargo",
        "metadata",
        "--locked",
        "--offline",
        "--format-version",
        "1",
        "--filter-platform",
        target,
    ]
    return offline_command(command, root, env, operation="Cargo metadata")


def run_git_inspection(root, arguments, *, env, target, target_dir, input_bytes=b""):
    """Run inspection without writing build products to the producer checkout."""
    workspace = (
        temporary_workspace(None, prefix="sdk-cargo-git-")
        if target_dir is None
        else nullcontext(target_dir)
    )
    with workspace as build:
        result = cargo_tools.run(
            root,
            "cargo-registry",
            arguments,
            env=env,
            target=target,
            target_dir=build,
            input=input_bytes,
            capture_output=True,
        )
    if result.returncode:
        # Cargo's own diagnostics may include private arguments or configuration.
        lines = result.stderr.decode(errors="replace").splitlines()
        prefix = "Registry notices: "
        if lines and lines[-1].startswith(prefix):
            message = lines[-1].removeprefix(prefix)
            if message in (
                "Selected dependency has no exact Cargo.lock identity",
                "Cargo resolved a different workspace root",
            ):
                raise RuntimeError(message)
            raise ValueError(message)
        raise RuntimeError("Cargo Git source inspection failed")
    return result.stdout
