"""Run the native macOS producer declared by a reviewed SDK checkout."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

_PRODUCER = ("mise", "run", "sdk-tooling", "--", "xcframework")
_TARGETS = ("aarch64-apple-darwin", "x86_64-apple-darwin")


class MacOSSourceCheckout:
    """Prepare or verify artifacts using the SDK's pinned producer and Rust release."""

    def __init__(self, root, *, environment, product=None):
        if product is not None and (
            not isinstance(product, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", product)
        ):
            raise ValueError("Native artifact IDs must be lowercase names")
        self.root = Path(root).resolve(strict=True)
        self.product = product
        mise = self.root / "mise.toml"
        tooling = self.root / "sdk-tooling.toml"
        toolchain = self.root / "rust-toolchain.toml"
        for path in (mise, tooling, toolchain):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Expected an ordinary {path.name} in {self.root}")
        config = tomllib.loads(tooling.read_text(encoding="utf-8")).get("tooling")
        revision = config.get("revision") if isinstance(config, dict) else None
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError(f"Pin the SDK Tooling revision in {tooling}")
        config = tomllib.loads(toolchain.read_text(encoding="utf-8")).get("toolchain")
        compiler = config.get("channel") if isinstance(config, dict) else None
        if not isinstance(compiler, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", compiler):
            raise ValueError(f"Pin the exact Rust release in {toolchain}")

        self.tooling_revision = revision
        self._compiler = compiler
        self._path = environment.get("PATH", os.defpath)
        self._offline = environment.get("CARGO_NET_OFFLINE", "").lower() == "true"
        self._environment = {
            name: value
            for name, value in environment.items()
            if not any(
                word in name.upper() for word in ("TOKEN", "PASSWORD", "SECRET", "PRIVATE_KEY")
            )
            and not name.upper().startswith(
                (
                    "PYTHON",
                    "APP_STORE_CONNECT_",
                    "DEVELOPER_ID_",
                    "NOTARY_",
                    "SIGNING_",
                    "SPARKLE_KEYCHAIN_",
                )
            )
            and name.upper()
            not in {"GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK", "UV_PYTHON", "VIRTUAL_ENV"}
        }
        self._environment.update(
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_TERMINAL_PROMPT="0",
            MISE_AUTO_INSTALL="0",
            MISE_DISABLE_TOOLS=",".join(
                filter(None, (environment.get("MISE_DISABLE_TOOLS"), "rust"))
            ),
            MISE_SKILLS_AUTO_SYNC="false",
            MISE_TRUSTED_CONFIG_PATHS=os.pathsep.join(
                filter(None, (environment.get("MISE_TRUSTED_CONFIG_PATHS"), str(mise)))
            ),
            RUSTUP_AUTO_INSTALL="0",
            RUSTUP_TOOLCHAIN=compiler,
        )
        if self._offline:
            self._environment["UV_OFFLINE"] = "true"

    def _run(self, *arguments, check=True, env=None, **options):
        return subprocess.run(
            arguments,
            cwd=self.root,
            env=self._environment if env is None else env,
            check=check,
            **options,
        )

    def _run_producer(self, mode, *, check=True, env=None):
        selection = () if self.product is None else ("--product", self.product)
        return self._run(*_PRODUCER, *selection, mode, check=check, env=env)

    def _select_compiler(self, *, check):
        self._environment["PATH"] = self._path
        selected = self._run(
            "rustup",
            "which",
            "--toolchain",
            self._compiler,
            "rustc",
            check=False,
            text=True,
            capture_output=True,
        )
        path = Path(selected.stdout.strip())
        if selected.returncode or not path.is_absolute() or not path.is_file():
            if check:
                raise ValueError(f"Rust {self._compiler} is unavailable for {self.root}")
            return False
        self._environment["PATH"] = os.pathsep.join(
            (str(path.resolve(strict=True).parent), self._path)
        )
        return True

    def verify(self, *, check=True, env=None):
        """Verify existing outputs and return false on a failed check when requested."""
        if env is None and not self._select_compiler(check=check):
            return False
        return self._run_producer("--verify", check=check, env=env).returncode == 0

    def selected_environment(self):
        """Inspect the installed producer toolchain without changing preparation state."""
        environment = self._environment.copy()
        try:
            if self._select_compiler(check=False):
                return self._environment.copy()
        finally:
            self._environment = environment

    def ensure(self, *, available):
        """Verify or build in one offline invocation; skip online setup for verified outputs."""
        if self._offline or not available or not self.verify(check=False):
            self.prepare()

    def _prepare_toolchain(self):
        selected = self._run(
            "rustup",
            "target",
            "list",
            "--installed",
            "--toolchain",
            self._compiler,
            check=False,
            text=True,
            capture_output=True,
        )
        if selected.returncode:
            self._run(
                "rustup",
                "toolchain",
                "install",
                self._compiler,
                "--profile",
                "minimal",
                "--no-self-update",
                "--target",
                ",".join(_TARGETS),
            )
            return
        installed = set(selected.stdout.splitlines())
        missing = [target for target in _TARGETS if target not in installed]
        if missing:
            self._run("rustup", "target", "add", "--toolchain", self._compiler, *missing)

    def prepare(self):
        """Prepare inputs when online and let the producer reuse or regenerate outputs."""
        if not self._offline:
            self._prepare_toolchain()
        self._select_compiler(check=True)
        if not self._offline:
            self._run("mise", "install", "python", "uv", "cargo:cbindgen")
            self._run("mise", "exec", "--", "cargo", "fetch", "--locked")
        self._run_producer("--ensure")
