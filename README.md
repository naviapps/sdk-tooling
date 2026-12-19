# SDK tooling

Developer tools for Rust SDK source checks, distribution and consumer verification,
with reusable native build and inspection helpers for applications.
The native Rust CLI checks distribution plans, Cargo dependency graphs,
registry notices, and installed Rust consumers. Rust libraries and helpers
also support compiler provenance, macOS frameworks, Windows DLL inspection and
Sparkle release verification.
SDK consumers can depend on their Cargo packages directly.

## Documentation

- [Check and format source][quality checks]
- [Configure distribution and find its artifacts][hosted distribution]
- [Build and verify SDK packages on Windows on Arm](#windows-on-arm)
- [Verify installed Rust consumers][consumer verification]
- [Build and inspect application-owned native artifacts][native helpers]

## Use a pinned revision

Install the Rust toolchain declared by the selected Tooling revision. Replace
`FULL_COMMIT_SHA` with a reviewed Tooling commit. Install the native CLI with
Cargo from Git:

```sh
cargo install --locked --git https://github.com/naviapps/sdk-tooling.git --rev FULL_COMMIT_SHA sdk-tooling
```

Put Cargo's bin directory on `PATH`. Verify the installation with
`sdk-tooling --help`.

The CLI reads `sdk-tooling.toml` in the working directory. To try it in a
new directory, save this file as `sdk-tooling.toml`:

```toml
[distribution.macos]
commands = [["cargo", "--version"]]

[distribution.windows]
commands = [["cargo", "--version"]]

[distribution.linux]
commands = [["cargo", "--version"]]
```

```sh
sdk-tooling distribution plan
sdk-tooling distribution check
```

Replace the example commands with your SDK's checks. Add
[consumer checks][consumer verification] for the packages you ship.
`distribution check` runs the current host's [declared commands][distribution CLI]
in the working directory.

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
Rust compiler and verifies the workspace.

The [CI workflow][checks workflow] also runs these tests on standard
macOS ARM64 and Windows x64 runners.

After changing a workflow's action dependencies, regenerate its
`actions.lock` with `gh actions-lock` and review the resolved commits.
Run `gh actions-lock --verify` to check it.

Use `mise run clean` in this tooling checkout. For an SDK checkout, follow its
contributor guide for local build outputs. `sdk-tooling clean target` removes
a declared build tree ignored by a tracked `.gitignore`. Finish local builds
and tests before cleaning. The cleaner preserves native build recovery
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
[distribution workflow][distribution workflow] for an SDK revision on `main`
with its producer pinned in `sdk-tooling.toml`.

```sh
gh workflow run check-sdk-distribution.yml --repo naviapps/sdk-tooling \
  --field sdk=configuration-storage --field "revision=$(git rev-parse HEAD)"
```

See [hosted distribution][hosted distribution] for the plan,
runtime checks and downloadable artifacts.

## SDK checkouts

Use the SDK's contributor setup and pinned tools. Select the targets required
by its distribution plan and fetch locked Cargo dependencies for offline checks.
The [shared source workflow] runs the SDK's checks on GitHub-hosted runners.

### Windows on Arm

For local x64 builds on Windows 11 ARM64, follow the [shared Windows setup]
and the SDK's documented fixture command. Run its declared Windows plan with
`sdk-tooling distribution check`.

## SDK repository layout

Follow Cargo workspace and package conventions. Keep installed consumers
in `fixtures/consumers` and live platform checks in `fixtures/acceptance`.
Declare SDK-specific packaging and verification in `[distribution]`.

Ignore generated output including `.native-build` and `target`.
Preserve active native build locks during cleanup. `ThirdParty` retains originals
absent from locked Cargo archives and any SDK-specific notice inputs. SDK Tooling
ships [shared Rust release snapshots](resources/rust-notices/) for pinned runtime notices.

## Ownership boundaries

SDKs own their APIs, dependency discovery, fixtures and acceptance policy.
VM Runner owns host settings, credentials, source delivery, isolation and
cleanup. Hosts own product policy, provider calls and release authorization.

## License

SDK Tooling is available under the [MIT License](LICENSE).

[quality checks]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#quality-checks
[hosted distribution]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#hosted-distribution
[consumer verification]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#consumer-verification
[native helpers]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#native-artifacts-and-provenance
[distribution CLI]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#distribution-cli
[checks workflow]: https://github.com/naviapps/sdk-tooling/blob/main/.github/workflows/check.yml
[distribution workflow]: https://github.com/naviapps/sdk-tooling/blob/main/.github/workflows/check-sdk-distribution.yml
[shared source workflow]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#shared-source-workflow
[shared Windows setup]: https://github.com/naviapps/sdk-tooling/blob/main/docs/REFERENCE.md#windows-builds-and-inspection
