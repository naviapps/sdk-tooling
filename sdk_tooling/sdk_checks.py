"""Run consumer checks from an SDK-owned description."""

import json
import re
import sys
import tomllib
from pathlib import Path

from .artifacts import canonical_relative
from .consumers import rust_c, rust_git, swiftpm
from .manifest import read_section


def _table(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a TOML table")
    return value


def _section(root, name):
    config = read_section(root, "checks")
    return _table(config.get(name), f"[{name}]")


def _string(value, label):
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        raise ValueError(f"{label} must be a nonempty string")
    return value


def _strings(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array of strings")
    return tuple(_string(item, label) for item in value)


def _boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label} must be a boolean")
    return value


def _relative(value, label):
    value = _string(value, label)
    if canonical_relative(value) is None:
        raise ValueError(f"{label} must be a canonical relative path")
    return value


def _inside(root, value, label):
    path = root / _relative(value, label)
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"{label} escapes the SDK checkout")
    return path


def swift_command(args, *, root):
    if sys.platform != "darwin":
        raise ValueError("Swift native consumer acceptance requires macOS")
    root = Path(root).resolve(strict=True)
    config = _section(root, "swift")
    inputs = tuple(
        _relative(path, "swift.inputs") for path in _strings(config.get("inputs"), "swift.inputs")
    )
    fixture = _inside(root, config.get("fixture", "fixtures/consumers/swift"), "swift.fixture")
    if ("executable" in config) == ("executables" in config):
        raise ValueError("Declare swift.executable or swift.executables")
    verify_dependencies = _boolean(
        config.get("verify_dependencies", False), "swift.verify_dependencies"
    )
    swiftpm.run_swift_consumer(
        root=root,
        inputs=inputs,
        fixture=fixture,
        executables=_strings(
            config.get("executables", [config.get("executable")]), "swift executable names"
        ),
        verify_dependencies=verify_dependencies or args.distribution,
        git_config=args.git_config,
        mirror_config=args.mirror_config,
        build_system=args.build_system or config.get("build_system"),
        warnings_as_errors=not args.allow_warnings,
    )


def _c_fixture(config):
    if "c" not in config:
        return {}
    c = _table(config["c"], "[rust_c.c]")
    options = {
        key: _relative(c[key], "rust_c.c." + key)
        for key in ("framework", "header", "c_fixture", "c_receipt")
        if key in c
    }
    for key in ("framework", "header"):
        if key not in options:
            raise ValueError(f"rust_c.c.{key} is required")

    if "options" in c:
        report = _table(c["options"], "[rust_c.c.options]")

        def file_arguments(client, owned):
            options_file = client / "file-options.json"
            payload = {
                key: value.replace("{owned}", str(owned)) if isinstance(value, str) else value
                for key, value in report.items()
            }
            options_file.write_text(json.dumps(payload), encoding="utf-8")
            return (options_file,)

        options["c_arguments"] = file_arguments
    return options


def _git_dependencies(root, config):
    names = _strings(config.get("rust_git_dependencies", []), "rust_c.rust_git_dependencies")
    if not names:
        return {}
    workspace = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]
    return {name: workspace["dependencies"][name] for name in names}


def _registry_dependencies(root, config):
    table = _table(
        config.get("rust_registry_dependencies", {}), "rust_c.rust_registry_dependencies"
    )
    if not table:
        return {}
    lock = tomllib.loads((root / "Cargo.lock").read_text(encoding="utf-8"))
    dependencies = {}
    for name, features in table.items():
        (entry,) = (
            row
            for row in lock["package"]
            if row["name"] == name and row.get("source") == rust_git.PUBLIC_REGISTRY
        )
        dependencies[name] = {
            "version": "=" + entry["version"],
            "features": list(_strings(features, "registry dependency features")),
        }
    return dependencies


def _package_features(config, label):
    return tuple(
        (_string(package, label), feature)
        for package, features in _table(config, label).items()
        for feature in _strings(features, label)
    )


def _rust_modes(config, packages):
    if "rust_modes" not in config and "rust_excluded_package_affixes" not in config:
        return None
    modes = _table(config.get("rust_modes"), "rust_c.rust_modes")
    affixes = config.get("rust_excluded_package_affixes", [])
    if not isinstance(affixes, list) or any(
        not isinstance(rule, dict) or rule.keys() != {"prefix", "suffix"} for rule in affixes
    ):
        raise ValueError("rust_c.rust_excluded_package_affixes needs prefix/suffix tables")
    exclusions = tuple(
        (_string(rule["prefix"], "package prefix"), _string(rule["suffix"], "package suffix"))
        for rule in affixes
    )
    public = set(packages)
    result = {}
    for name, mode in modes.items():
        label = f"rust_c.rust_modes.{name}"
        mode = _table(mode, label)
        if mode.keys() - {
            "features",
            "packages",
            "required_packages",
            "excluded_packages",
            "required_features",
            "excluded_features",
        }:
            raise ValueError(f"Unknown field in [{label}]")
        features = _strings(mode.get("features", []), f"{label}.features")
        active = _strings(mode.get("packages"), f"{label}.packages")
        required = _strings(mode.get("required_packages", []), f"{label}.required_packages")
        if (
            not re.fullmatch(r"[a-z][a-z0-9-]*", name)
            or any(not re.fullmatch(r"[A-Za-z0-9_+.-]+", feature) for feature in features)
            or not active
            or set(active) - public
            or len(set(active)) != len(active)
        ):
            raise ValueError(f"[{label}] must name valid features and select public SDK packages")
        if public.intersection(required):
            raise ValueError(f"Declare public SDK packages in {label}.packages")
        result[name] = rust_git.ConsumerMode(
            features=features,
            packages=active,
            required_packages=required,
            excluded_packages=_strings(
                mode.get("excluded_packages", []), f"{label}.excluded_packages"
            ),
            required_features=_package_features(
                mode.get("required_features", {}), f"{label}.required_features"
            ),
            excluded_features=_package_features(
                mode.get("excluded_features", {}), f"{label}.excluded_features"
            ),
            excluded_package_affixes=exclusions,
        )
    if not result or {package for mode in result.values() for package in mode.packages} != public:
        raise ValueError("Rust modes must cover the public SDK packages")
    return result


def rust_c_command(args, *, root):
    root = Path(root).resolve(strict=True)
    config = _section(root, "rust_c")
    packages = _strings(config.get("rust_packages"), "rust_c.rust_packages")
    inherited_notice = None
    if "rust_inherited_notice" in config:
        notice = _table(config["rust_inherited_notice"], "rust_c.rust_inherited_notice")
        if notice.keys() != {"package", "directory"}:
            raise ValueError("rust_c.rust_inherited_notice requires a package and directory")
        inherited_notice = (
            _string(notice["package"], "rust_c.rust_inherited_notice.package"),
            _relative(notice["directory"], "rust_c.rust_inherited_notice.directory"),
        )
    rust_c.check_installed(
        root=root,
        git_url=_string(config.get("git_url"), "rust_c.git_url"),
        rust_packages=packages,
        rust_modes=_rust_modes(config, packages),
        rust_git_dependencies=_git_dependencies(root, config),
        rust_registry_dependencies=_registry_dependencies(root, config),
        rust_inherited_notice=inherited_notice,
        args=args,
        **_c_fixture(config),
    )


def add_commands(commands):
    swift = commands.add_parser("swift-consumer", help="Check the SDK's external Swift package")
    swift.add_argument("--distribution", action="store_true", help="Verify the dependency graph")
    swift.add_argument("--git-config", type=Path, help="Explicit job-private Git configuration")
    swift.add_argument("--mirror-config", type=Path, help="Explicit SwiftPM mirrors.json")
    swift.add_argument(
        "--build-system", choices=swiftpm.SWIFT_BUILD_SYSTEMS, help="SwiftPM build system"
    )
    swift.add_argument("--allow-warnings", action="store_true", help="Allow Swift warnings")
    swift.set_defaults(handler=swift_command)
    rust_c_cli = commands.add_parser(
        "rust-c-consumers", help="Check Rust from Git and C against a copied framework"
    )
    rust_c.add_arguments(rust_c_cli)
    rust_c_cli.set_defaults(handler=rust_c_command)
