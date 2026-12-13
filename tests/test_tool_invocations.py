"""Inject C compiler commands and verify their exact arguments."""

from pathlib import Path

from sdk_tooling import c_compiler
from tests.command_fixtures import CommandTestCase


class ToolInvocationTests(CommandTestCase):
    def test_clang_preserves_standard_literal_paths_and_link_flags(self):
        source = self.file("source with spaces/caller $(literal).c")
        library = self.file("Framework Name.framework/Native")
        output = self.root / "work/abi"
        c_compiler.compile_c(
            source,
            output=output,
            compiler=("xcrun", "clang"),
            env=self.env,
            cwd=self.root,
            include_dirs=(source.parent,),
            libraries=(library,),
            standard="c17",
            flags=("-fsanitize=address", "-Wl,-rpath," + str(library.parent)),
            runner=self.run_command,
        )
        argv, options = self.calls[0]
        self.assertEqual(argv[:2], ["xcrun", "clang"])
        self.assertIn("-std=c17", argv)
        self.assertIn("-Werror", argv)
        self.assertIn(str(source), argv)
        self.assertIn(str(library), argv)
        self.assertIn("-fsanitize=address", argv)
        self.assertEqual(argv[argv.index("-o") + 1], str(output))
        self.assertEqual(options["env"], self.env)

    def test_msvc_uses_utf8_and_retains_c11_import_library_and_caller_flags(self):
        source = self.file("caller.c")
        library = self.file("native.dll.lib")
        output = self.root / "work/abi.exe"
        c_compiler.compile_c(
            source,
            output=output,
            compiler=("cl.exe",),
            env=self.env,
            cwd=self.root,
            include_dirs=(source.parent,),
            libraries=(library,),
            standard="c11",
            style="msvc",
            flags=("/MT", "/D_CRT_SECURE_NO_WARNINGS"),
            runner=self.run_command,
        )
        argv, _ = self.calls[0]
        for value in (
            "/utf-8",
            "/std:c11",
            "/W4",
            "/WX",
            "/MT",
            "/D_CRT_SECURE_NO_WARNINGS",
            str(library),
            "/Fe:" + str(output),
            "/Fo:" + str(output.with_suffix(".obj")),
        ):
            self.assertIn(value, argv)

    def test_relative_compiler_output_is_owned_by_command_working_directory(self):
        c_compiler.compile_c(
            "caller.c",
            output="out/abi",
            compiler=("clang",),
            env=self.env,
            cwd=self.root,
            runner=self.run_command,
        )
        argv, _ = self.calls[0]
        self.assertEqual(
            Path(argv[argv.index("-o") + 1]).resolve(), (self.root / "out/abi").resolve()
        )
        self.assertTrue((self.root / "out").is_dir())

    def test_compiler_style_and_shell_strings_are_rejected_before_execution(self):
        for compiler, style in ((("clang",), "unknown"), ("xcrun clang", "clang")):
            with self.subTest(compiler=compiler, style=style), self.assertRaises(ValueError):
                c_compiler.compile_c(
                    "owned.c",
                    output=self.root / "out/abi",
                    compiler=compiler,
                    style=style,
                    env=self.env,
                    cwd=self.root,
                    runner=self.run_command,
                )
        self.assertFalse(self.calls)
        self.assertFalse((self.root / "out").exists())
