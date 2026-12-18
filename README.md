# SDK tooling

Developer tools for native SDK build, packaging and consumer verification.
The CLI uses standard-library Python. Rust helpers select Cargo dependency
graphs, verify registry snapshots and compiler provenance, and inspect macOS
framework libraries and Windows DLLs.
Consumers can use the prepared SDK packages directly.

## Documentation

- [Check and format source][quality checks]
- [Configure distribution and find its artifacts][hosted distribution]
- [Build and verify SDK packages on Windows on Arm](#windows-on-arm)
- [Verify installed Rust consumers][consumer verification]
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
Python and Rust and tests both command paths without third-party Python dependencies.

The [CI workflow][checks workflow] also runs these tests on standard
macOS ARM64 and Windows x64 runners.

After changing a workflow's action dependencies, regenerate its
`actions.lock` with `gh actions-lock` and review the resolved commits.
Run `gh actions-lock --verify` to check it.

Use `mise run clean` in this tooling checkout. For an SDK checkout, follow its
contributor guide for local build outputs. Finish local builds and tests before
cleaning. The cleaner preserves native build recovery directories and acquires
native publisher locks before removing output.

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
[distribution workflow][distribution workflow] for an SDK revision on `main`
with its producer pinned in `sdk-tooling.toml`.

```sh
gh workflow run check-sdk-distribution.yml --repo naviapps/sdk-tooling \
  --field sdk=configuration-storage --field "revision=$(git rev-parse HEAD)"
```

See [hosted distribution][hosted distribution] for the plan,
runtime checks and downloadable artifacts.

## SDK checkouts

Follow the SDK's contributor setup from its checkout. Use full Xcode on macOS
and fetch locked Cargo dependencies before running offline Rust checks.

```sh
mise trust mise.toml
mise install
mise run check
```

`mise.toml` pins the CLI and check tools. `rust-toolchain.toml` pins the Rust
toolchain. Select the targets required by the SDK's distribution plan. Use the
same Xcode for formatting and compilation. The [shared source workflow] runs
the SDK's source and consumer checks on GitHub-hosted runners.

### Shared macOS frameworks

Use the installed CLI from the same environment as the cache consumer, before
entering the SDK's mise environment. Set the same absolute private cache
directory and SDK package name for both checkouts.

```sh
SDK_MACOS_FRAMEWORK_CACHE=/absolute/path/to/private-cache \
  sdk-tooling prepare-macos-source /path/to/sdk \
  --package example-sdk --revision FULL_SDK_COMMIT
```

The command selects the checkout's pinned producer and verifies the framework
on each reuse. A cold checkout with matching tools and settings can reuse the
published framework and receipt. Use `--product <id>` to prepare one declared
macOS product. Reuse requires the same product selection.

### Windows on Arm

For local x64 builds on Windows 11 ARM64, follow the [shared Windows setup]
and run the `mise run sdk-tooling -- python` command documented by the SDK.
Run the declared Windows plan on its required fixture with
`sdk-tooling distribution check`.

## SDK repository layout

Use the language conventions for Swift targets, Rust package tests and optional
web bindings. Keep installed consumers in `fixtures/consumers` and live platform
checks in `fixtures/acceptance`. Declare SDK-specific packaging and verification
in `[distribution]`.

Ignore generated output including `.native-build`, `Artifacts` and `target`.
Preserve active native build locks during cleanup. `ThirdParty` retains originals
absent from locked Cargo archives and any SDK-specific notice inputs. SDK Tooling
ships [shared Rust release snapshots](sdk_tooling/rust-notices/) for pinned runtime notices.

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
