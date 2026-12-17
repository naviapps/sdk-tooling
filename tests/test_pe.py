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
    @classmethod
    def setUpClass(cls):
        cls.inspect_fixture = cls.enterClassContext(sdk.pe_inspector())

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
            return type(self).inspect_fixture(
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
        for file in ("source", "shared C header source", "shared PE header source", "executable"):
            for during_scan in (False, True):
                with self.subTest(file=file, during_scan=during_scan):
                    self._check_inspector_drift(file, during_scan)

    def _check_inspector_drift(self, file, during_scan):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "windows-pe/src/lib.rs"
            source.parent.mkdir(parents=True)
            source.write_bytes(
                b'#[path = "../../c_header.rs"]\nmod c_header;\n'
                b'#[path = "../../pe_header.rs"]\nmod pe_header;\nfn main() {}\n'
            )
            c_header = root / "c_header.rs"
            c_header.write_bytes(b"fn c_header_fixture() {}\n")
            pe_header = root / "pe_header.rs"
            pe_header.write_bytes(b"fn pe_header_fixture() {}\n")
            paths = {
                "source": source,
                "shared C header source": c_header,
                "shared PE header source": pe_header,
            }

            def run(command, **options):
                if "-o" in command:
                    self.assertIn(c_header.read_bytes(), options["input"])
                    self.assertIn(pe_header.read_bytes(), options["input"])
                    executable = command[command.index("-o") + 1]
                    executable.write_bytes(b"compiled tool")
                    paths["executable"] = executable
                    return subprocess.CompletedProcess(command, 0)
                if during_scan and launch.call_count == 3:
                    paths[file].write_bytes(b"changed")
                return subprocess.CompletedProcess(command, 0, b"kernel32.dll\0", b"")

            with (
                patch.object(sdk, "PE_INSPECTOR", source),
                patch.object(rust_tools, "C_HEADER_SOURCE", c_header),
                patch.object(rust_tools, "PE_HEADER_SOURCE", pe_header),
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

    def test_import_allowlist_requires_exact_system_dll_names(self):
        self.assertEqual(
            self.inspect(fixture(imported=b"bcryptprimitives.dll"))["imports"],
            ["bcryptprimitives.dll"],
        )
        for imported in (b"bcryptprimitives-extra.dll", b"surprise.dll", b"VCRUNTIME140.dll"):
            with (
                self.subTest(imported=imported),
                self.assertRaisesRegex(ValueError, "Unexpected runtime dependency"),
            ):
                self.inspect(fixture(imported=imported))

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
        names = [b"pgr_abi_version", b"pgr_windows_abi_version"]
        exports = [(name, index) for index, name in enumerate(names)]

        def image(machine=0xAA64, imported=b"KERNEL32.dll"):
            data = fixture(machine, imported)
            export_table(data, exports, [0x1400, 0x1420])
            return data

        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary) / "fixture.dll"
            header = Path(temporary) / "ffi.h"
            header.write_bytes(b"#define PGR_ABI_VERSION 17u\nuint32_t pgr_abi_version(void);")
            extension = Path(temporary) / "ffi_windows.h"
            extension.write_bytes(
                b"#define PGR_WINDOWS_ABI_VERSION 3U\nuint32_t pgr_windows_abi_version(void);\n"
            )
            scan = type(self).inspect_fixture

            with patch.object(sdk.subprocess, "check_output", side_effect=AssertionError):

                def verify(*, require_static_crt=True):
                    return scan.inspect_c_header(
                        library,
                        0xAA64,
                        (header, extension),
                        "pgr_",
                        require_static_crt=require_static_crt,
                    )

                library.write_bytes(image())
                inspection = {
                    "machine": "0xaa64",
                    "exports": [name.decode("ascii") for name in names],
                    "imports": ["kernel32.dll"],
                }
                versions = {"pgr_abi_version": 17, "pgr_windows_abi_version": 3}
                self.assertEqual(verify(), sdk.PEContract(inspection, versions))
                extension.write_bytes(extension.read_bytes().replace(b"3U", b"4U"))
                self.assertEqual(verify().abi_versions, versions | {"pgr_windows_abi_version": 4})

                ordinal_only = image()
                export_table(ordinal_only, exports, [0x1400, 0x1420, 0x1440])
                for data, diagnostic in (
                    (image(0x8664), "target-native"),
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
                        library.write_bytes(image(imported=imported))
                        self.assertEqual(
                            verify(require_static_crt=False).inspection["imports"],
                            [imported.decode("ascii").lower()],
                        )
                        with self.assertRaisesRegex(ValueError, "VC/UCRT runtime"):
                            verify()


if __name__ == "__main__":
    unittest.main()
