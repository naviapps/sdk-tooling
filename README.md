# SDK tooling

Developer tools for native SDK build, packaging and consumer verification.
The CLI uses standard-library Python with Rust helpers for compiler provenance.
SwiftPM and NuGet consumers install the SDK's distributed artifacts directly.

## Documentation

- [Check and format source][quality checks]
- [Configure distribution and find its artifacts][hosted distribution]
- [Build and verify SDK packages on Windows on Arm](#windows-on-arm)
- [Verify installed SwiftPM, NuGet, Rust and C consumers][consumer verification]
- [Recover artifacts after a failed replacement][artifact recovery]

## Use a pinned revision

Install uv. SDK Tooling requires Python 3.13 or newer and has no third-party
Python runtime dependencies. Replace `FULL_COMMIT_SHA` with a reviewed Tooling
commit. Use `uvx` for a one-off command from the SDK checkout.

```sh
uvx --from "git+https://github.com/naviapps/sdk-tooling.git@FULL_COMMIT_SHA" sdk-tooling --help
```

Install that revision to run the reference's `sdk-tooling` commands directly.

```sh
uv tool install "git+https://github.com/naviapps/sdk-tooling.git@FULL_COMMIT_SHA"
```

If the tool directory is missing from `PATH`, run `uv tool update-shell` and
open a new terminal. Verify the installation with `sdk-tooling --help`.

The CLI reads `sdk-tooling.toml` in the working directory. To try it in a
new directory, save this file as `sdk-tooling.toml`:

```toml
[distribution.macos]
commands = [["python", "check.py"]]

[distribution.windows]
commands = [["python", "check.py"]]

[distribution.linux]
commands = [["python", "check.py"]]
```

Save a check next to it as `check.py`:

```python
print("SDK check ran")
```

```sh
sdk-tooling distribution plan
sdk-tooling distribution check
```

Replace the example commands with your SDK's checks. Add
[native products][native products] and [consumer checks][consumer verification]
for the packages you ship. `distribution check` runs the current host's
[declared commands][distribution CLI] in the working directory.

## Developer bootstrap

Clone the [SDK Tooling repository](https://github.com/naviapps/sdk-tooling) with
Git. Install mise and a Rust linker for your host, such as the Xcode command-line
tools on macOS or Visual Studio C++ tools and the Windows SDK. Review `mise.toml`
before trusting it, then run from the clone root:

```sh
mise trust mise.toml
mise install
mise run check
```

`mise install` may download the pinned tools. `mise run check` selects the pinned
Python and Rust and tests both command paths without pip dependencies or .NET.
To exercise the managed formatter and clean NuGet consumers with the .NET SDK
pinned in `global.json`, run:

```sh
mise run test:dotnet
```

The [CI workflow][checks workflow] also runs these tests on standard
macOS ARM64 and Windows x64 runners.

After changing a workflow's action dependencies, regenerate its
`actions.lock` with `gh actions-lock` and review the resolved commits.
Run `gh actions-lock --verify` to check it.

Run `make clean` in an SDK checkout to remove the local build outputs listed
in its Makefile. In this tooling checkout, use `mise run clean`. Finish local
builds and tests before cleaning. The cleaner preserves native build recovery
directories and acquires native publisher locks before removing output.

## SDK distribution

From an SDK checkout with the pinned mise task, inspect and run its distribution
plan locally:

```sh
mise run sdk-tooling -- distribution plan
mise run sdk-tooling -- distribution check
```

The check runs the SDK's plan for the current platform. See the SDK's setup guide
for its native toolchain requirements.

Maintainers with write access to the Tooling repository can run the
[distribution workflow][distribution workflow] for an SDK revision on `main`:

```sh
gh workflow run check-sdk-distribution.yml --repo naviapps/sdk-tooling \
  --field sdk=configuration-storage --field "revision=$(git rev-parse HEAD)"
```

See [hosted distribution][hosted distribution] for the plan,
runtime checks and downloadable artifacts.

## SDK checkouts

Follow the SDK's contributor setup. On macOS, select full Xcode and install the
pinned tools from the SDK checkout:

```sh
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
mise trust mise.toml
mise install
```

Adjust `DEVELOPER_DIR` for your installation. Formatting and compilation use the
same Xcode. For Rust SDKs, follow that SDK's instructions to fetch the locked
Cargo dependencies before running its offline checks.
Run `mise exec -- make check` to keep the selected tools on `PATH` for Make and
its external consumers.
The SDK's `make check` uses the pinned shared CLI for quality and standalone
consumer checks. Use the SDK's language test commands for a focused test run.
The [shared source workflow][shared source workflow] runs the
same source and consumer checks on GitHub-hosted runners.

SDKs that declare `[native]` use the pinned CLI from `mise.toml` for local
distribution checks and SDK-owned Python fixtures. A prepared VM can use a
checksummed source bundle and local Git mirror supplied by its host.

### Tool ownership

| Scope               | Tools and version authority                                                                                                                                                                                                                                 |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Repository checks   | `mise.toml` selects Python, formatters and linters. `global.json` pins .NET where applicable. `uv` runs the pinned CLI.                                                                                                                                     |
| Rust producers      | `rust-toolchain.toml` selects Rust, rustfmt and Clippy. Install only the standard-library targets needed by the job: both Darwin targets for universal frameworks, the appropriate MSVC target for Windows, or the WebAssembly target for browser bindings. |
| macOS SDKs          | Select full Xcode for Swift, SwiftPM, swift-format, Clang, `xcodebuild` and Mach-O inspection. Use the macOS signing tools for framework checks. Do not install separate copies of these tools through mise.                                                |
| Native Windows SDKs | Use Python and Rust for the host architecture, Visual Studio C++ tools with the Windows SDK, and the x64 .NET SDK pinned in `global.json` for x64 SDKs.                                                                                                     |
| Optional jobs       | Web bindings and release packaging have separate prerequisites. Windows DLLs are built and exercised on Windows.                                                                                                                                            |

### Windows on Arm

For local x64 builds on Windows 11 ARM64, follow the [shared Windows setup]
and run the `mise run sdk-tooling -- python` command documented by the SDK.
Run the declared Windows plan on its required fixture with
`sdk-tooling distribution check`.

For Native AOT checks, install the same pinned .NET SDK version for ARM64.
Set `DOTNET_ROOT_ARM64` to its installation directory if it is outside the
standard Windows location. Tooling uses the ARM64 compiler to publish and test
a `win-x64` executable. Ordinary managed checks use the x64 .NET SDK.

For a combined NuGet package in hosted CI, add `--field windows-on-arm=true`
to the [distribution command](#sdk-distribution) to test the same `win-x64`
package on a Windows ARM64 runner.

## SDK repository layout

Keep each language's build conventions and place tests with their owning interface:

- `Sources/<Target>` and `Tests/<TargetTests>` contain Swift targets and tests.
  Document API contracts on the public declarations and link usage guides from the SDK README.
- `crates/<role>` contains independent Rust packages. Each package owns its
  `src`, `tests`, `examples` and `benches`; C ABI callers live in the FFI package's
  `tests/c` directory.
- `bindings/dotnet/src/<Project>` and `bindings/dotnet/tests/<Project>` contain
  managed implementations and their tests. Document API details in C# XML
  comments. Use the .NET guide for package installation and runnable examples.
  A guide included in NuGet should link to repository resources by absolute URL.
- Optional `bindings/web` contains the independent browser adapter and its tests.
- `fixtures/consumers/<language>` contains independent package and public interface
  consumers. The verification driver can generate a .NET project from the
  consumer source here. Each consumer selects its inputs explicitly.
- `fixtures/acceptance/{macos,windows,browser}` contains disposable hosts that
  exercise real OS or browser behavior.
- `distribution` contains SDK-specific packaging and verification code and tests
  for that code. The SDK selects the commands in `[distribution]`.
- `Artifacts` contains consumer-required native binaries and provenance;
  `ThirdParty` retains original upstream notices. These are distributed inputs.
- `docs` contains cross-language guides. Reusable build mechanisms stay in this
  repository, and VM lifecycle and isolation stay in `vm-runner`.

In this repository, `sdk_tooling` is the installed Python package, `crates`
contains its Rust helpers, and `ci` contains the
GitHub distribution dispatcher and its source checkout entry point.

Do not add empty directories for unsupported languages or split small modules
merely to match a larger SDK. Keep generated output such as `.native-build`,
`target`, `bin` and `obj` ignored. In particular, a live build lock is generated
runtime state, not a tracked source file; never unlink an active lock when cleaning
or changing its tracking status.

## Ownership boundaries

SDKs own their APIs, dependency discovery, fixtures and acceptance policy.
VM Runner owns host settings, credentials, source delivery, isolation and
cleanup. Hosts own product policy, provider calls and release authorization.

## License

SDK Tooling is available under the [MIT License](LICENSE).

[quality checks]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#quality-checks
[hosted distribution]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#hosted-distribution
[consumer verification]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#consumer-verification
[artifact recovery]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#recover-previous-artifacts
[native products]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#macos-builder-specifications
[distribution CLI]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#distribution-cli
[checks workflow]: https://github.com/naviapps/sdk-tooling/blob/main/.github/workflows/check.yml
[distribution workflow]: https://github.com/naviapps/sdk-tooling/blob/main/.github/workflows/check-sdk-distribution.yml
[shared source workflow]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#shared-source-workflow
[shared Windows setup]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#windows-builds-and-inspection
