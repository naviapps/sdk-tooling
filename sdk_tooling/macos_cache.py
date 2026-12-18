"""Share verified native product snapshots between owned macOS SDK checkouts."""

import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import artifacts, macos_cache_key, macos_framework, macos_source, manifest

CACHE_DIRECTORY_ENV = "SDK_MACOS_FRAMEWORK_CACHE"
# Preserve the cache fingerprint independently of the standalone source catalog.
_KEY_INPUTS = {
    "macos-cache-key": macos_cache_key,
    "macos-framework": macos_framework,
    "macos-source": macos_source,
    "manifest": manifest,
}


def private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"Expected an owned directory without shared write access: {path}")


class MacOSFrameworkCache:
    """Cache only a clean pinned checkout's producer-verified artifacts."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self._tooling_inputs = {
            name: artifacts.file_sha256(Path(module.__file__))
            for name, module in _KEY_INPUTS.items()
        }

    @contextmanager
    def _slot(self, package):
        if not self.directory.is_absolute() or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", package):
            raise ValueError("Expected an absolute cache path and simple SDK name")
        # macOS temporary paths can have an aliased parent (/tmp or /var).
        # Resolve the parent without accepting a linked cache directory.
        directory = self.directory.parent.resolve() / self.directory.name
        private_directory(directory, create=True)
        lock = directory / f".{package}-lock"
        private_directory(lock, create=True)
        with artifacts.build_lock(lock):
            yield directory / package

    def _copy(self, source, destination, products):
        private_directory(source)
        destination.mkdir(mode=0o700)
        for bundle, receipt in products:
            bundle_path = source / bundle
            receipt_path = source / receipt
            private_directory(bundle_path)
            if not stat.S_ISREG(receipt_path.lstat().st_mode):
                raise ValueError("Expected a regular framework receipt")
            for _ in macos_framework.framework_members(bundle_path):
                pass
            shutil.copytree(bundle_path, destination / bundle, symlinks=True)
            shutil.copy2(receipt_path, destination / receipt)

    def restore(self, package, key, destination, products):
        if os.path.lexists(destination):
            return False
        try:
            with self._slot(package) as slot:
                private_directory(slot)
                marker = slot / "key"
                info = marker.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size != len(key)
                    or marker.read_bytes() != key.encode("ascii")
                ):
                    return False
                with tempfile.TemporaryDirectory(
                    prefix=".restore-frameworks-", dir=destination.parent
                ) as temp:
                    staged = Path(temp) / "Artifacts"
                    self._copy(slot / "Artifacts", staged, products)
                    if os.path.lexists(destination):
                        return False
                    staged.rename(destination)
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def publish(self, package, key, source, products):
        with self._slot(package) as slot:
            if os.path.lexists(slot):
                private_directory(slot)
            # One staging directory per SDK bounds leftovers after interruption.
            staging = slot.with_name(f".{slot.name}-pending")
            if os.path.lexists(staging):
                private_directory(staging)
                shutil.rmtree(staging)
            staging.mkdir(mode=0o700)
            try:
                staged = staging / "snapshot"
                staged.mkdir(mode=0o700)
                self._copy(source, staged / "Artifacts", products)
                (staged / "key").write_bytes(key.encode("ascii"))
                artifacts.publish(staged, slot, lambda: private_directory(slot))
            finally:
                shutil.rmtree(staging)

    def prepare(self, producer, package, revision, products, *, verify_source):
        """Restore into a cold checkout or build and publish. False means use the usual path."""
        destination = producer.root / "Artifacts"
        if (
            os.path.lexists(destination)
            or not self.directory.is_absolute()
            or self.directory.resolve().is_relative_to(producer.root)
            or not verify_source()
        ):
            return False
        key = macos_cache_key.build_key(producer, revision, self._tooling_inputs)
        if key is None:
            return False

        if self.restore(package, key, destination, products):
            if producer.verify(check=False) and verify_source():
                print(f"Reused verified pinned SDK frameworks: {package}", flush=True)
                return True
            shutil.rmtree(destination)

        producer.ensure(available=False)
        if (
            verify_source()
            and macos_cache_key.build_key(producer, revision, self._tooling_inputs) == key
        ):
            try:
                self.publish(package, key, destination, products)
            except (OSError, RuntimeError, ValueError):
                print(f"Could not retain pinned SDK frameworks: {package}", flush=True)
        return True
