"""Archive verified native frameworks from a committed SDK build."""

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import cargo_tools
from .artifacts import build_lock, file_sha256, write_json
from .c_headers import prepare_generated
from .git_context import INSPECTION_OPTIONS, checkout_status, inspection_environment
from .macos_framework import framework_members
from .xcframework import (
    _framework_placement,
    framework_inspector,
    framework_receipt_sessions,
    xcframeworks,
)

INDEX = "xcframeworks.json"


def _check_source(root, expected):
    revision, dirty = checkout_status(root, isolated=True)
    if not re.fullmatch(r"[0-9a-f]{40}", revision or "") or expected not in (None, revision):
        raise ValueError("Archive requires the exact committed SDK revision")
    if dirty:
        raise ValueError("The SDK checkout must be clean before archiving")
    return revision


def _can_reuse_cargo_target(root):
    relative = "target/sdk-tooling"
    directory = root / relative
    if (
        any(
            path.is_symlink() or path.is_junction() or (path.exists() and not path.is_dir())
            for path in (directory.parent, directory)
        )
        or directory.resolve() != directory
    ):
        return False
    command = ["git", *INSPECTION_OPTIONS]
    options = {"cwd": root, "env": inspection_environment()}
    ignored = subprocess.run(
        [*command, "check-ignore", "--quiet", "--", relative + "/"], check=False, **options
    )
    if ignored.returncode == 1:
        return False
    ignored.check_returncode()
    return not subprocess.check_output([*command, "ls-files", "-z", "--", relative], **options)


def _write_archive(root, bundle, output, *, target_directory):
    members = [
        {"name": name, "mode": mode, "link": list(link) if link is not None else None}
        for _, name, mode, link in framework_members(bundle)
    ]
    arguments = [bundle, output]
    process = {"input": json.dumps(members).encode(), "capture_output": True}
    if _can_reuse_cargo_target(root):
        result = cargo_tools.run(root, "xcframework-archive", arguments, **process)
    else:
        cargo = shutil.which("cargo")
        if cargo is None:
            raise ValueError("Put the SDK's pinned Cargo on PATH")
        result = subprocess.run(
            [
                Path(cargo).absolute(),
                "run",
                "--quiet",
                "--locked",
                "--target",
                "host-tuple",
                "--target-dir",
                target_directory,
                "--manifest-path",
                cargo_tools.manifest_path("xcframework-archive"),
                "--",
                *arguments,
            ],
            cwd=root,
            check=False,
            **process,
        )
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(message or "XCFramework archive writer failed")
    return json.loads(result.stdout)


def _require_unchanged(product, receipt, placement):
    if (
        _framework_placement(product.artifact) != placement
        or product.receipt.resolve(strict=True) != product.receipt
        or product.receipt.read_bytes() != receipt
    ):
        raise ValueError(f"Native artifact changed during archive: {product.module}")


def _archive_product(product, receipt, record, stage, *, inspector, receipt_session):
    archive = stage / (product.artifact.name + ".zip")
    placement = _framework_placement(product.artifact)

    def capture_outputs():
        prefix = product.artifact.parent.relative_to(product.root)
        members = _write_archive(
            product.root, product.artifact, archive, target_directory=stage.parent / "target"
        )
        inventory = {(prefix / name).as_posix(): digest for name, digest in members.items()}
        _require_unchanged(product, receipt, placement)
        return inventory

    product._verify_receipt(
        record,
        inspector=inspector,
        receipt_session=receipt_session,
        capture_outputs=capture_outputs,
    )
    staged_receipt = stage / product.receipt.name
    with staged_receipt.open("xb") as target:
        target.write(receipt)

    def metadata(path):
        return {"file": path.name, "bytes": path.stat().st_size, "sha256": file_sha256(path)}

    return metadata(archive) | {"receipt": metadata(staged_receipt)}, placement


def archive_xcframeworks(root, output, *, revision=None):
    """Archive native products only after verification against their SDK source."""
    root = Path(root).resolve(strict=True)
    output = Path(output)
    output = output.parent.resolve() / output.name
    if output.is_relative_to(root) or output.exists() or output.is_symlink():
        raise ValueError("Archive output must be a new directory outside the SDK checkout")
    with build_lock(root / ".native-build"):
        revision = _check_source(root, revision)
        prepare_generated(root, verify=True)
        products = tuple(xcframeworks(root).values())
        names = {INDEX.casefold()}
        receipts = []
        for product in products:
            if (
                not product.artifact.is_dir()
                or product.artifact.is_symlink()
                or not product.receipt.is_file()
                or product.receipt.is_symlink()
                or product.artifact.parent.is_symlink()
            ):
                raise ValueError("Expected ordinary generated frameworks and receipts in Artifacts")
            for name in (product.artifact.name + ".zip", product.receipt.name):
                if name.casefold() in names:
                    raise ValueError("Duplicate or aliased native archive output: " + name)
                names.add(name.casefold())
            raw = product.receipt.read_bytes()
            receipts.append((raw, json.loads(raw.decode("utf-8"))))
        with tempfile.TemporaryDirectory(dir=output.parent, prefix="sdk-framework-") as temporary:
            stage = Path(temporary) / "archive"
            stage.mkdir()
            artifacts = {}
            snapshots = []
            with (
                framework_inspector(cwd=root) as inspector,
                framework_receipt_sessions() as receipt_session,
            ):
                for product, (receipt, record) in zip(products, receipts, strict=True):
                    metadata, placement = _archive_product(
                        product,
                        receipt,
                        record,
                        stage,
                        inspector=inspector,
                        receipt_session=receipt_session,
                    )
                    artifacts[product.module] = metadata
                    snapshots.append((product, receipt, placement))
            write_json(stage / INDEX, {"schema": 1, "revision": revision, "artifacts": artifacts})
            _check_source(root, revision)
            for product, receipt, placement in snapshots:
                _require_unchanged(product, receipt, placement)
            if output.exists() or output.is_symlink():
                raise ValueError("Archive output already exists")
            stage.rename(output)
    return output / INDEX


def archive_command(args, *, root):
    print(archive_xcframeworks(root, args.output, revision=args.revision))
