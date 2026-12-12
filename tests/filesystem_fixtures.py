import os
import struct


def write_pe(path, machine):
    """Create the minimal PE header used by machine-only probes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ" + bytes(0x3A) + struct.pack("<I4sH", 0x40, b"PE\0\0", machine))


def symlink_or_skip(test, path, target, *, target_is_directory=False):
    try:
        path.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            test.skipTest("Windows symlink privilege unavailable (WinError 1314)")
        raise
