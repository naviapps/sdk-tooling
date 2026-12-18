"""Assemble and inspect macOS frameworks from caller-supplied build products."""

import hashlib
import json
import os
import plistlib
import stat
import subprocess
import unicodedata
from pathlib import Path

ARCHITECTURES = {"arm64", "x86_64"}
FRAMEWORK_RECEIPT_SCHEMA = 3


def framework_members(bundle):
    """Yield validated paths, ZIP names, modes, and literal symlink bytes."""
    for path, name, info, link in _framework_members(bundle):
        yield path, name, info.st_mode, link


def _framework_members(bundle):
    bundle = Path(bundle).absolute()
    if not bundle.is_dir() or bundle.resolve(strict=True) != bundle:
        raise ValueError(f"Expected an ordinary XCFramework directory: {bundle}")
    pending, seen = [bundle], set()
    while pending:
        path = pending.pop()
        name = path.relative_to(bundle.parent).as_posix()
        key = unicodedata.normalize("NFC", name).casefold()
        if (
            key in seen
            or path.name.endswith((".", " "))
            or any(char in path.name for char in ("\\", ":"))
            or any(ord(char) < 32 for char in path.name)
        ):
            raise ValueError(f"Invalid or aliased framework input: {name!r}")
        seen.add(key)
        info = path.lstat()
        mode = info.st_mode
        if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
            raise ValueError(f"Unexpected framework permissions: {name!r}")
        link = None
        if stat.S_ISDIR(mode):
            pending.extend(sorted(path.iterdir(), reverse=True))
        elif stat.S_ISLNK(mode):
            target = os.readlink(path)
            if Path(target).is_absolute():
                raise ValueError(f"Framework link escapes its bundle: {name!r}")
            try:
                resolved = (path.parent / target).resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise ValueError(f"Cannot resolve framework link: {name!r}") from error
            if not resolved.is_relative_to(bundle):
                raise ValueError(f"Framework link escapes its bundle: {name!r}")
            link = os.fsencode(target)
        elif not stat.S_ISREG(mode):
            raise ValueError(f"Unexpected framework input: {name!r}")
        yield path, name, info, link


def framework_link_sha256(link):
    return hashlib.sha256(b"symlink:" + link).hexdigest()


def framework_inventory(bundle, *, relative_to):
    """Hash file bytes and literal links with keys relative to the caller's receipt root."""
    return _member_inventory(_framework_members(bundle), relative_to=relative_to)


def _member_inventory(members, *, relative_to):
    relative_to = Path(relative_to).absolute()
    inventory = {}
    for path, _, info, link in members:
        name = path.relative_to(relative_to).as_posix()
        if link is not None:
            inventory[name] = framework_link_sha256(link)
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as stream:
                inventory[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return inventory


class FrameworkSnapshot:
    """Capture validated framework members for identity checks and receipt hashing."""

    def __init__(self, bundle):
        self._bundle = Path(bundle).absolute()
        self._members = tuple(_framework_members(self._bundle))

    def placement(self, *, allow_bundle_rename=False):
        placement = {}
        for path, name, info, _ in self._members:
            # A rename can change the bundle's ctime. Descendant ctime catches
            # extended-attribute changes; mtime also detects edits on Windows.
            change_time = None if allow_bundle_rename and path == self._bundle else info.st_ctime_ns
            placement[name] = (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                change_time,
            )
        return placement

    def inventory(self, *, relative_to, excluding=None):
        members = self._members
        if excluding is not None:
            members = (member for member in members if not member[0].is_relative_to(excluding))
        return _member_inventory(members, relative_to=relative_to)


def framework_receipt_configuration(record):
    """Return the build configuration from a current producer receipt."""
    configuration = record.get("configuration") if isinstance(record, dict) else None
    if isinstance(configuration, dict) and record.get("schema") == FRAMEWORK_RECEIPT_SCHEMA:
        return configuration
    return None


def framework_outputs_match(record, bundle, *, relative_to):
    """Compare every file and symlink in the bundle to its recorded digest."""
    return record.get("outputs") == framework_inventory(bundle, relative_to=relative_to)


def verify_framework_snapshot(receipt, bundle, *, relative_to, module, ffi, expected_inputs):
    """Verify a prepared SDK framework against its receipt and declared source inputs."""
    record = json.loads(Path(receipt).read_bytes())
    configuration = framework_receipt_configuration(record)
    if (
        configuration is None
        or configuration.get("module") != module
        or configuration.get("ffi") != ffi
        or not framework_outputs_match(record, bundle, relative_to=relative_to)
    ):
        raise ValueError("Framework bytes differ from the producer receipt")
    inputs = record.get("inputs")
    if not isinstance(inputs, dict) or any(
        inputs.get(path) != digest for path, digest in expected_inputs.items()
    ):
        raise ValueError("Framework source inputs differ from the declared build inputs")
    return record


def verify_framework_source_snapshot(record, *, root, source_paths, tracked_paths):
    """Check a receipt against the tracked source tree selected by its caller."""
    root = Path(root)
    inputs = record.get("inputs")
    production = record.get("productionSources", [])
    if (
        not isinstance(inputs, dict)
        or not isinstance(production, list)
        or not all(isinstance(name, str) for name in production)
    ):
        raise ValueError("Invalid framework source inputs in the producer receipt")
    tracked_inputs = inputs.keys() & tracked_paths
    required = {"Cargo.lock", "Cargo.toml", "rust-toolchain.toml", *source_paths, *production}
    # Generated inputs and the native manifest projection have no tracked path.
    if not required <= tracked_inputs or any(
        hashlib.sha256((root / name).read_bytes()).hexdigest() != inputs[name]
        for name in tracked_inputs
    ):
        raise ValueError("Framework source inputs differ from the tracked source tree")


def framework_install_name(module):
    return f"@rpath/{module}.framework/Versions/A/{module}"


def verify_signature(framework, *, env=None):
    subprocess.run(["codesign", "--verify", "--strict", str(framework)], env=env, check=True)


def create_xcframework(
    output,
    work,
    *,
    module,
    bundle_identifier,
    version,
    minimum_macos,
    libraries,
    headers,
    module_map,
    notices,
    assemble,
    env=None,
):
    """Create an XCFramework using the caller's verified native assembler."""
    return assemble(
        output,
        work,
        module=module,
        libraries=libraries,
        headers=headers,
        module_map=module_map,
        plist=plistlib.dumps(
            dict(
                CFBundleIdentifier=bundle_identifier,
                CFBundleName=module,
                CFBundleExecutable=module,
                CFBundlePackageType="FMWK",
                CFBundleVersion=version,
                CFBundleShortVersionString=version,
                MinimumOSVersion=minimum_macos,
            )
        ),
        notices=notices,
        env=env,
    )
