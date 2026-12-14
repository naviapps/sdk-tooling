"""Portable receipts and synthetic PE checks; no Windows binary is executed."""

import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import rust_tools
from sdk_tooling import windows as sdk


def fixture(machine=0x8664, imported=b"KERNEL32.dll", exported=b"pgr_test"):
    data = bytearray(4096)

    def put(fmt, at, *values):
        struct.pack_into(fmt, data, at, *values)

    data[:2] = b"MZ"
    put("<I", 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    put("<HHIIIHH", 0x84, machine, 1, 0, 0, 0, 240, 0x2000)
    opt = 0x98
    put("<H", opt, 0x20B)
    put("<I", opt + 108, 16)
    put("<IIII", opt + 112, 0x1000, 0x100, 0x1200, 40)
    put("<8sIIII", opt + 240, b".rdata", 0xE00, 0x1000, 0xE00, 0x200)
    export_table(data, [(exported, 0)], [0x1400])
    put("<IIIII", 0x400, 0, 0, 0, 0x1280, 0)
    data[0x480 : 0x480 + len(imported) + 1] = imported + b"\0"
    return data


def export_table(data, names, addresses):
    struct.pack_into("<IIIII", data, 0x214, len(addresses), len(names), 0x1100, 0x1110, 0x1120)
    for index, address in enumerate(addresses):
        struct.pack_into("<I", data, 0x300 + index * 4, address)
    for index, (name, ordinal) in enumerate(names):
        start = 0x330 + index * 32
        struct.pack_into("<I", data, 0x310 + index * 4, start + 0xE00)
        struct.pack_into("<H", data, 0x320 + index * 2, ordinal)
        data[start : start + len(name) + 1] = name + b"\0"


class PEInspection(unittest.TestCase):
    def test_shared_invocation_preserves_target_linker_and_binary_exports(self):
        executable = Path("kiseki-pe-inspector.exe")
        linker = Path.cwd() / "MSVC tools" / "link.exe"
        self.assertEqual(
            rust_tools.compile_arguments(
                executable, target="x86_64-pc-windows-msvc", linker=linker
            ),
            [
                "rustc",
                "--edition=2024",
                "--crate-name",
                "kiseki_pe_inspector",
                "--target",
                "x86_64-pc-windows-msvc",
                "-Ctarget-feature=+crt-static",
                f"-Clinker={linker}",
                "-o",
                executable,
                "-",
            ],
        )
        library = Path("metadata fixture.dll")
        args, request = rust_tools.pe_inspection_request(
            executable, library, 0x8664, ["core_z", "core_a"]
        )
        self.assertEqual(args, [executable, library.absolute(), "8664"])
        self.assertEqual(request, b"core_z\0core_a\0")
        with self.assertRaisesRegex(ValueError, "C header"):
            rust_tools.pe_inspection_request(executable, library, 0x8664, ["core_\0extra"])

    def inspect(self, data, machine=0x8664, symbols=("pgr_test",)):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metadata-fixture.dll"
            path.write_bytes(data)
            return sdk.inspect_pe(
                path,
                machine,
                set(symbols),
                allow_import=lambda name: name in {"kernel32.dll", "bcryptprimitives.dll"},
            )

    def test_one_compilation_inspects_two_independent_images(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(sdk.subprocess, "run", wraps=sdk.subprocess.run) as run,
        ):
            library = Path(directory) / "worker-x64.dll"
            library.write_bytes(fixture(exported=b"pgr_first"))
            other = library.with_name("worker-arm64.dll")
            other.write_bytes(fixture(0xAA64, b"bcryptprimitives.dll", b"pgr_second"))

            with sdk.pe_inspector() as inspect:
                with self.assertRaisesRegex(ValueError, "public C header"):
                    inspect(library, 0x8664, ["pgr_\0invalid"])
                run.assert_not_called()
                self.assertEqual(
                    inspect(library, 0x8664, ["pgr_first"]),
                    {"machine": "0x8664", "exports": ["pgr_first"], "imports": ["kernel32.dll"]},
                )
                self.assertEqual(
                    inspect(other, 0xAA64, ["pgr_second"]),
                    {
                        "machine": "0xaa64",
                        "exports": ["pgr_second"],
                        "imports": ["bcryptprimitives.dll"],
                    },
                )

            self.assertEqual(run.call_count, 3)
            compile_command, first_scan, second_scan = (call.args[0] for call in run.call_args_list)
            executable = compile_command[compile_command.index("-o") + 1]
            self.assertEqual(first_scan, [executable, library.absolute(), "8664"])
            self.assertEqual(second_scan, [executable, other.absolute(), "aa64"])
            self.assertFalse(executable.exists())

    def test_pe_inspector_rejects_drift_before_or_during_a_later_scan(self):
        for file in ("source", "executable"):
            for during_scan in (False, True):
                with self.subTest(file=file, during_scan=during_scan):
                    self._check_inspector_drift(file, during_scan)

    def _check_inspector_drift(self, file, during_scan):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "pe.rs"
            source.write_bytes(b"original source")
            paths = {"source": source}

            def run(command, **options):
                if "-o" in command:
                    executable = command[command.index("-o") + 1]
                    executable.write_bytes(b"compiled tool")
                    paths["executable"] = executable
                    return subprocess.CompletedProcess(command, 0)
                if during_scan and launch.call_count == 3:
                    paths[file].write_bytes(b"changed")
                return subprocess.CompletedProcess(command, 0, b"kernel32.dll\0", b"")

            with (
                patch.object(sdk, "PE_INSPECTOR", source),
                patch.object(sdk.subprocess, "run", side_effect=run) as launch,
                sdk.pe_inspector() as inspect,
            ):
                library = root / "metadata.dll"
                inspect(library, 0x8664, ["pgr_test"])
                if not during_scan:
                    paths[file].write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "inspector.*changed during inspection"):
                    inspect(library, 0x8664, ["pgr_test"])
                self.assertEqual(launch.call_count, 3 if during_scan else 2)

    def test_wrong_architecture_export_and_runtime_dependency_are_rejected(self):
        for data in (
            fixture(0xAA64),
            fixture(exported=b"private_symbol"),
            fixture(imported=b"VCRUNTIME140.dll"),
            fixture(imported=b"surprise.dll"),
        ):
            with self.assertRaises(ValueError):
                self.inspect(data)

    def test_windows_system_rng_is_distinct_from_an_external_runtime(self):
        self.assertEqual(
            self.inspect(fixture(imported=b"bcryptprimitives.dll"))["imports"],
            ["bcryptprimitives.dll"],
        )
        with self.assertRaises(ValueError):
            self.inspect(fixture(imported=b"bcryptprimitives-extra.dll"))

    def test_truncation_and_bad_rvas_do_not_pass(self):
        for size in (0, 2, 64, 200, 600):
            with self.assertRaises(ValueError):
                self.inspect(fixture()[:size])
        data = fixture()
        struct.pack_into("<I", data, 0x310, 0xFFFFFF00)
        with self.assertRaises(ValueError):
            self.inspect(data)

    def test_forwarded_exports_are_rejected(self):
        data = fixture()
        struct.pack_into("<I", data, 0x300, 0x1040)
        with self.assertRaises(ValueError):
            self.inspect(data)

    def test_distinct_named_exports_cannot_hide_an_ordinal_only_export(self):
        data = fixture()
        names = [(b"pgr_alias", 0), (b"pgr_test", 0)]
        export_table(data, names, [0x1400, 0x1420])
        with self.assertRaisesRegex(ValueError, "Ordinal-only"):
            self.inspect(data, symbols=("pgr_alias", "pgr_test"))

    def test_named_aliases_and_unused_ordinal_slots_are_valid(self):
        for names, addresses in (
            ([(b"pgr_alias", 0), (b"pgr_test", 0)], [0x1400]),
            ([(b"pgr_alias", 0), (b"pgr_test", 2)], [0x1400, 0, 0x1420]),
        ):
            with self.subTest(names=names):
                data = fixture()
                export_table(data, names, addresses)
                symbols = ("pgr_alias", "pgr_test")
                self.assertEqual(self.inspect(data, symbols=symbols)["exports"], list(symbols))

    def test_named_exports_must_be_distinct_ordered_and_have_an_address(self):
        for names, addresses, symbols, message in (
            ([(b"pgr_test", 0), (b"pgr_test", 1)], [0x1400, 0x1420], ("pgr_test",), "C header"),
            (
                [(b"pgr_test", 0), (b"pgr_alias", 1)],
                [0x1400, 0x1420],
                ("pgr_alias", "pgr_test"),
                "C header",
            ),
            ([(b"pgr_test", 0)], [0], ("pgr_test",), "no address"),
            ([(b"pgr_test", 1)], [0x1400], ("pgr_test",), "Invalid export ordinal"),
        ):
            with self.subTest(names=names, addresses=addresses):
                data = fixture()
                export_table(data, names, addresses)
                with self.assertRaisesRegex(ValueError, message):
                    self.inspect(data, symbols=symbols)

    def test_directory_size_and_import_coverage_are_checked_before_inspection(self):
        for offset, value, diagnostic in (
            (0x98 + 108, 17, "directory count"),
            (0x98 + 112 + 4, 0, "Missing export directory"),
            (0x98 + 112 + 8, 0, "Invalid import directory coverage"),
            (0x98 + 112 + 13 * 8, 0x1200, "Delay-loaded"),
        ):
            with self.subTest(offset=offset):
                data = fixture()
                struct.pack_into("<I", data, offset, value)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.inspect(data)
        data = fixture()
        struct.pack_into("<II", data, 0x98 + 112 + 8, 0, 0)
        self.assertEqual(self.inspect(data)["imports"], [])

    def test_native_verifier_uses_the_dll_bytes_and_preserves_static_crt_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary) / "fixture.dll"
            header = Path(temporary) / "ffi.h"
            header.write_text("void pgr_test(void);", encoding="utf-8")

            with (
                patch.object(sdk.subprocess, "check_output", side_effect=AssertionError),
                sdk.pe_inspector() as scan,
            ):

                def verify():
                    return sdk.verify_library(str(library), [header], "pgr_", inspector=scan)

                library.write_bytes(fixture(0xAA64))
                self.assertEqual(verify(), {"pgr_test"})
                ordinal_only = fixture(0xAA64)
                export_table(ordinal_only, [(b"pgr_test", 0)], [0x1400, 0x1420])
                for data, diagnostic in (
                    (fixture(), "target-native"),
                    (fixture(0xAA64, exported=b"foreign"), "C header"),
                    (ordinal_only, "Ordinal-only"),
                ):
                    with self.subTest(diagnostic=diagnostic):
                        library.write_bytes(data)
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            verify()
                for imported in (
                    b"VCRUNTIME140.dll",
                    b"MSVCP140.dll",
                    b"UCRTBASE.dll",
                    b"api-ms-win-crt-runtime-l1-1-0.dll",
                ):
                    with self.subTest(imported=imported):
                        library.write_bytes(fixture(0xAA64, imported=imported))
                        self.assertEqual(
                            scan(library, 0xAA64, ["pgr_test"])["imports"],
                            [imported.decode("ascii").lower()],
                        )
                        with self.assertRaisesRegex(ValueError, "VC/UCRT runtime"):
                            verify()


if __name__ == "__main__":
    unittest.main()
