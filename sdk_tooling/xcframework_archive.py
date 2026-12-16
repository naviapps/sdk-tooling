"""Archive verified native frameworks from a committed SDK build."""

import json
import re
import stat
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .artifacts import build_lock, copy_sha256, file_sha256, write_json
from .c_headers import prepare_generated
from .git_context import checkout_status
from .macos_framework import framework_link_sha256, framework_members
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


def _write_archive(bundle, output):
    inventory = {}
    with ZipFile(output, "x") as archive:
        for member, member_name, mode, link in framework_members(bundle):
            info = ZipInfo(member_name + ("/" if stat.S_ISDIR(mode) else ""))
            info.create_system = 3
            info.external_attr = mode << 16
            if stat.S_ISDIR(mode):
                info.external_attr |= 0x10
                archive.writestr(info, b"")
            elif link is not None:
                archive.writestr(info, link)
                inventory[member] = framework_link_sha256(link)
            else:
                info.compress_type = ZIP_DEFLATED
                info.compress_level = 9
                with member.open("rb") as source, archive.open(info, "w") as destination:
                    inventory[member] = copy_sha256(source, destination)
    return inventory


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
        inventory = {
            path.relative_to(product.root).as_posix(): digest
            for path, digest in _write_archive(product.artifact, archive).items()
        }
        _require_unchanged(product, receipt, placement)
        return inventory

    product._verify_receipt(
        record,
        inspect_native=True,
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
