"""Restore and run an external .NET project from the delivered NuGet packages."""

import argparse
import hashlib
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase

from .. import nuget
from ..adapters import tooling_command
from ..check_options import add_windows_architecture_argument, select_dotnet_host
from ..dotnet import subprocess_environment

_ASCII_ID_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)


def command(*arguments, root=None):
    return tooling_command("nuget-consumer", *arguments, root=root)


def add_arguments(parser):
    parser.add_argument("package", type=Path, help="Local SDK .nupkg to install")
    parser.add_argument(
        "--dependency", action="append", default=[], type=Path, help="Required local feed package"
    )
    add_windows_architecture_argument(parser)


def check_nuget(*, package_id, fixture, work_parent, argv=None, args=None):
    if args is None:
        parser = argparse.ArgumentParser(description=__doc__)
        add_arguments(parser)
        args = parser.parse_args(argv)
    elif argv is not None:
        raise ValueError("Supply either parsed NuGet consumer arguments or argv")
    prepare_consumer(package_id=package_id, work_parent=work_parent, args=args)(fixture)


def prepare_consumer(*, package_id, work_parent, args):
    """Admit the package and select a host once for independent fixture runs."""
    package, *dependencies = (
        path.resolve(strict=True) for path in [args.package, *args.dependency]
    )
    with package.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            specifications = [name for name in archive.namelist() if name.endswith(".nuspec")]
            if len(specifications) != 1:
                raise ValueError("A consumer package must contain one nuspec")
            metadata = ET.fromstring(archive.read(specifications[0]))
    metadata = next(
        (element for element in metadata if element.tag.rsplit("}", 1)[-1] == "metadata"), None
    )
    values = (
        {}
        if metadata is None
        else {element.tag.rsplit("}", 1)[-1]: element.text for element in metadata}
    )
    archive_id = (values.get("id") or "").translate(_ASCII_ID_CASE)
    version = values.get("version")
    if not archive_id or archive_id != package_id.translate(_ASCII_ID_CASE) or not version:
        raise ValueError("Package identity/version does not match this SDK consumer")
    env = subprocess_environment()
    env["DOTNET_CLI_UI_LANGUAGE"] = "en"
    dotnet, architecture, emulated = select_dotnet_host(env, args.windows_architecture)
    expected = {path: nuget.file_sha256(path) for path in dependencies} | {package: digest}
    sdk_root = Path.cwd()
    runtime = f"win-{architecture}" if args.windows_architecture is not None else None

    def run(fixture):
        nuget.run_isolated_consumer(
            dotnet,
            packages=[package, *dependencies],
            expected_package_hashes=expected,
            require_all_packages=True,
            references={package_id: version},
            source=Path(fixture).read_text(encoding="utf-8"),
            work_parent=work_parent,
            env=env,
            sdk_root=sdk_root,
            runtime=runtime,
            properties={
                "Nullable": "enable",
                "TreatWarningsAsErrors": "true",
                "UseSharedCompilation": "false",
            },
        )
        if emulated:
            print("Windows x64 NuGet fixture passed under emulation on ARM64.")
        else:
            print("Fresh NuGet consumer fixture passed.")

    return run
