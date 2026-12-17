"""Read committed SDK build declarations without running producer tools."""

import hashlib
import json
import os
import re
import tomllib
from pathlib import Path, PurePosixPath
from typing import NamedTuple

MANIFEST = "sdk-tooling.toml"
NATIVE_SECTION_INPUT = f"{MANIFEST}#native"
SECTIONS = {"tooling", "native", "checks", "distribution"}
DEFAULT_FFI = "crates/ffi"
DEFAULT_RECEIPT = "native-build.json"
FFI_OPTIONS = {"ffi", "symbol_prefix", "notice_packages", "notice_directory"}
PLATFORM_OPTIONS = {"minimum_macos", "receipt", "target_directory"}


def _ordinary_file(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Expected an ordinary {path.name} at {path.parent}")
    return path


def _read_toml(path):
    return tomllib.loads(_ordinary_file(path).read_text(encoding="utf-8"))


def read_section(root, name, *, required=True):
    path = Path(root).resolve(strict=True) / MANIFEST
    if not path.exists() and not path.is_symlink() and not required:
        return None
    return parse_section(_ordinary_file(path).read_text(encoding="utf-8"), name, required=required)


def parse_section(text, name, *, required=True):
    data = tomllib.loads(text)
    if unknown := data.keys() - SECTIONS:
        raise ValueError(f"Unknown {MANIFEST} section: {', '.join(sorted(unknown))}")
    if name not in data and not required:
        return None
    value = data.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"Declare [{name}] in {MANIFEST}")
    return value


def tooling_revision(root):
    """Read the producer's required immutable tooling revision."""
    settings = read_section(root, "tooling")
    revision = settings.get("revision")
    if (
        settings.keys() != {"revision"}
        or not isinstance(revision, str)
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
    ):
        raise ValueError("Declare only a full lowercase Git SHA in [tooling].revision")
    return revision


def native_section_sha256(root):
    """Hash the canonical build declaration independently of check settings."""
    section = read_section(root, "native")
    canonical = json.dumps(section, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _relative_path(value):
    if not isinstance(value, str) or re.search(r'[\\:<>"|?*\x00-\x1f]', value):
        return None
    path = PurePosixPath(value)
    return path if path.parts and not path.is_absolute() else None


def sdk_relative_path(root, path, label):
    relative = _relative_path(path)
    if (
        relative is None
        or relative.as_posix() != path
        or ".." in relative.parts
        or not (root / relative).resolve().is_relative_to(root)
    ):
        raise ValueError(f"Native {label} must be a canonical path inside the SDK")
    return path


def product_options(root=None, *, required=True):
    root = Path(root or Path.cwd()).resolve(strict=True)
    config = read_section(root, "native", required=required)
    if config is None:
        return root, {}
    if set(config) != {"artifacts"} or not isinstance(config["artifacts"], list):
        raise ValueError(f"Declare [[native.artifacts]] in {MANIFEST}")
    products = {}
    for artifact in config["artifacts"]:
        if not isinstance(artifact, dict) or set(artifact) - (
            FFI_OPTIONS | PLATFORM_OPTIONS | {"id"}
        ):
            raise ValueError("Unknown native artifact setting")
        name = artifact.get("id")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError("Native artifact IDs must be lowercase names")
        if name in products:
            raise ValueError("Duplicate native artifact ID: " + name)
        options = {key: value for key, value in artifact.items() if key != "id"}
        if "symbol_prefix" not in options:
            raise ValueError("Native artifacts require a C symbol prefix")
        for key in options.keys() & FFI_OPTIONS:
            value = options[key]
            if key == "notice_packages":
                if (
                    not isinstance(value, list)
                    or not value
                    or any(not isinstance(package, str) or not package for package in value)
                    or len(set(value)) != len(value)
                ):
                    raise ValueError("Native notice packages must be distinct Cargo package names")
            elif not isinstance(value, str) or not value:
                raise ValueError(f"Native {key} must be a nonempty string")
            elif key in {"ffi", "notice_directory"}:
                sdk_relative_path(root, value, key)
        products[name] = options
    if not products:
        raise ValueError("Declare at least one native artifact")
    return root, products


def select_product(products, kind):
    if kind is not None:
        if not isinstance(kind, str) or kind not in products:
            raise ValueError(f"Unknown native artifact: {kind}")
        return products[kind]
    if len(products) != 1:
        raise ValueError("Select one of the native artifacts: " + ", ".join(products))
    return next(iter(products.values()))


def c_binding_settings(ffi, package):
    settings = package.get("metadata", {}).get("c-bindings", {})
    if (
        not isinstance(settings, dict)
        or set(settings) - {"module", "umbrella", "generated"}
        or any(
            not isinstance(settings.get(flag, False), bool) for flag in ("umbrella", "generated")
        )
    ):
        raise ValueError(f"Invalid Cargo package.metadata.c-bindings in {ffi}")
    return settings


def c_bindings(ffi):
    package = _read_toml(ffi / "Cargo.toml")["package"]
    return package["name"], c_binding_settings(ffi, package)


def macos_module(ffi, settings):
    module = settings.get("module")
    if not isinstance(module, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", module):
        raise ValueError(
            f"Declare a Swift module name in {ffi}/Cargo.toml package.metadata.c-bindings"
        )
    return module


def receipt_filename(receipt):
    path = _relative_path(receipt)
    if path is None or path.name != receipt or not receipt.endswith(".json"):
        raise ValueError("A receipt filename is required")
    return receipt


class MacOSArtifact(NamedTuple):
    module: str
    receipt: str
    ffi: str
    source_paths: tuple[str, ...]

    @property
    def bundle(self):
        return self.module + ".xcframework"


def _cargo_source_path(root, base, value):
    relative = _relative_path(value)
    if relative is None:
        raise ValueError(f"Cargo source must be relative to its declaring manifest: {value!r}")
    path = base / relative
    normalized = Path(os.path.abspath(path))
    if not normalized.is_relative_to(root) or path.resolve() != normalized:
        raise ValueError(f"Cargo source must be inside the SDK without links: {path}")
    return normalized


def _library_source(root, base, cargo):
    path = _cargo_source_path(root, base, cargo.get("lib", {}).get("path", "src/lib.rs"))
    return _ordinary_file(path).relative_to(root).as_posix()


def _macos_source_paths(root, ffi, cargo, workspace_dependencies):
    sources = {_library_source(root, ffi, cargo)}
    for name, dependency in cargo.get("dependencies", {}).items():
        if not isinstance(dependency, dict) or dependency.get("optional", False):
            continue
        base = ffi
        if dependency.get("workspace", False):
            if name not in workspace_dependencies:
                raise ValueError(f"Missing workspace dependency {name} in {root / 'Cargo.toml'}")
            dependency = workspace_dependencies[name]
            base = root
        if isinstance(dependency, dict) and "path" in dependency:
            directory = _cargo_source_path(root, base, dependency["path"])
            sources.add(_library_source(root, directory, _read_toml(directory / "Cargo.toml")))
    return tuple(sorted(sources))


def macos_artifacts(root, *, product=None):
    """Resolve declarations and required source paths from an unpacked SDK tree."""
    root, products = product_options(root)
    workspace = _read_toml(root / "Cargo.toml").get("workspace", {})
    artifacts = {}
    for name, options in products.items():
        if not isinstance(options.get("minimum_macos"), str) or not re.fullmatch(
            r"\d+\.\d+", options["minimum_macos"]
        ):
            raise ValueError(
                "XCFramework artifacts require a minimum macOS version in major.minor form"
            )
        relative = options.get("ffi", DEFAULT_FFI)
        ffi = root / relative
        cargo = _read_toml(ffi / "Cargo.toml")
        module = macos_module(ffi, c_binding_settings(ffi, cargo["package"]))
        artifacts[name] = MacOSArtifact(
            module,
            receipt_filename(options.get("receipt", DEFAULT_RECEIPT)),
            relative,
            _macos_source_paths(root, ffi, cargo, workspace.get("dependencies", {})),
        )
    for key in ("module", "receipt"):
        names = {getattr(artifact, key).casefold() for artifact in artifacts.values()}
        if len(names) != len(artifacts):
            raise ValueError(f"Native artifacts must have distinct {key} values")
    if product is not None:
        return (select_product(artifacts, product),)
    return tuple(artifacts.values())
