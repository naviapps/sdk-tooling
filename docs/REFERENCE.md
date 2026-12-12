# SDK tooling reference

[Developer setup](../README.md#developer-bootstrap).

## Quality checks

### Run static checks

The shared driver selects Git
source and new files, excludes ignored output, vendored code, binary artifacts
and original notices, and rejects linked inputs. It never launches the product,
repairs an artifact or installs tools implicitly.
Directory exclusions preserve case and apply only to directories, so source
targets such as `Sources/Target` and extensionless tool files remain eligible.

```sh
mise run lint
mise run format
```

To run the Markdown, structured data and workflow gate:

```sh
mise exec python -- python3 -B -m sdk_tooling quality check --language data
```

Source CI runs the same checks for source and documentation changes.

### Source selection

Direct CI workspaces without Git metadata can supply `VM_RUNNER_SOURCE_FILES` and
`VM_RUNNER_SOURCE_FILES_SHA256` together. Set the path to an ordinary manifest
file at the workspace root. The SHA-256 binds the exact UTF-8 JSON bytes, bounded
to 16 MiB, with shape `{"version":1,"files":["sorted/relative/name.py"]}`.
Parent directory aliases resolving to that same workspace are accepted, including
macOS `/tmp` and `/private/tmp`; the manifest itself must not be a symlink.
The nonempty, sorted, unique POSIX list (at most 100,000 names) records CI's
captured tracked and unignored working files, including dirty edits. It applies the same directory and
linked-input policy as Git selection. Missing selected inputs, invalid metadata
or a mismatched hash fail without falling back to Git. The metadata file itself
is transport data and cannot be selected as source. Both variables absent retain
normal Git discovery, including skipped deleted files. Existing pinned consumers
must adopt a tooling revision with this support before using direct CI selection.

SDK fixtures can use `sdk_tooling.vm_environment` to read `VM_RUNNER_*` settings.
Use `artifacts_dir` and `source_manifest` for absolute paths, `source_files` for
the source inventory and digest, and `source_identity` for the captured commit
and workspace fingerprint. `set_value` replaces or removes a selected
`VM_RUNNER_*` value in a child environment.

The digest binds selection metadata, not source contents. Checks and formatting
read the current selected file bytes, so formatting and subsequent edits remain
possible. Files added after capture require a fresh direct-workspace invocation;
the selection is never expanded by a recursive scan. Source immutability and
producer acceptance remain the caller's separate checks.

### Language and tool policy

#### Python and Swift

Python uses Ruff's default error checks, import hygiene and mutable-default detection;
assigning a local lambda remains a style choice. Swift uses swift-format's official
defaults for layout and identifier style, plus SourceKit-independent bug checks
selected from SwiftLint's built-in rules, including unused parameters. SwiftLint
does not add metrics, TODO policy or encoding preferences.

An SDK can point its `.swiftlint.yml` at the [shared rules](../.swiftlint.yml)
or supply local rules. Direct SwiftLint commands and the quality check use the
configuration selected by the SDK. Keep `strict: true` in the SDK config because
SwiftLint reads strict mode from the local file. SwiftLint tries to fetch the
rules on each run and can use a cached copy when the server is unreachable.
A cold cache needs network access. Add `/.swiftlint/RemoteConfigCache/` to the
SDK's `.gitignore` to keep the cache out of Git. For a direct offline run, pass
`--config` with the path to the shared rules in a local SDK Tooling checkout.

Whole-program unused Swift declarations require separate clean-build analysis and
are not an incremental gate. The configured SwiftLint analyzer rules can inspect a
complete verbose compiler log:

```sh
swiftlint analyze --config .swiftlint.yml --compiler-log-path BUILD_LOG --reporter json
```

Use the same source, build configuration and Xcode as the log. Keep its referenced
response files and build products available until analysis finishes; the log alone
is not a self-contained input. A partial log only covers the compilation commands
it contains. Public SDK declarations are retained. Review dynamic/Objective-C/Codable
findings before deleting code; analyzer output is a review report, not evidence that
all configurations or external callers are covered.

#### Shell and workflows

For repositories with shell scripts, configure the shfmt Wasm plugin in dprint.
Bash syntax checks and ShellCheck validate the same scripts.

Jactionlint checks selected workflows and composite actions with its correctness
profile. It runs ShellCheck for inline shell and Ruff's `F` rules for inline
Python when the repository pins them for the current platform. The quality gate
passes the verified executable paths and the selected `.github/jactionlint.yaml`
(or `.yml`) for runner labels, including in Gitless snapshots. Undeclared or
out-of-scope integrations are disabled. A missing or mismatched tool fails the
check.

#### Markdown and structured data

Dprint formats owned Markdown, JSON, JSONC, TOML and YAML with version-pinned
Wasm plugins from the npm registry. The quality gate selects the checkout's
standard dprint configuration in dprint's search order. It accepts `dprint.json`
and `dprint.jsonc` at the root or in `.config/`, and their hidden forms at the
root. Declare fixture exclusions there to share policy with editors and direct
dprint commands.

#### Rust and managed code

Rust formatting stays with rustfmt; cargo-machete checks all owned Cargo projects
for unused dependencies without fetching packages or rewriting lockfiles. Its
Windows ARM64 developer CLI uses the upstream x64 binary under Windows emulation;
this is independent of native ARM64 SDK acceptance. Compiler warnings, Clippy and
managed build analyzers remain in their acceptance gates.

SDKs with C# include `--dotnet` for folder whitespace checks without restoring
packages. Managed acceptance opts into `verify_style` after its normal restore and
before building, packaging or running tests. It checks unused imports/private code
and non-public unused parameters in the selected project and its evaluated project
references, preserving build properties without another restore. Public APIs, native callbacks and dynamic entry points
are not inferred to be dead code from a missing local reference.

Pass literal property values to the managed helpers. They escape values for the
MSBuild command line. Use the compiler's own syntax for project options such as
C# `PathMap`.

## Shared source workflow

Reference `.github/workflows/check-sdk.yml@main` from the SDK repository's check
workflow to follow routine CI changes. Use a full commit SHA to select a specific
workflow revision. The SDK owns triggers, Make targets and acceptance fixtures.
The called workflow selects the checks and configures GitHub-hosted runners.
For a local source-only check, `uvx` can also select `@main` in the CLI's Git URL.
Keep the SDK's mise task on a specific Tooling commit for distribution.
Rebuild a retained native artifact when its recorded Tooling inputs change.

The default runs the same Swift tests and standalone consumer on macOS 26
and 27. Source checks run on macOS 27. Override `source-macos` to select 26 or
`source-target` to select an SDK-specific Make target.

Set `windows` to `rust` for x64 workspace tests, `bindings` to also test the
managed bindings declared in `[checks]`, or `managed` to install .NET for an
SDK-specific source check. Set `windows-fixture` to run the checkout's
`.github/check-windows.ps1` after shared checks. That fixture always runs in
`managed` mode. Use `platform` to select `all`, `macos`, or `windows`.

The optional `native-aot` input runs the SDK's manual win-x64 package check.
Declare the Rust, .NET and cbindgen pins in the SDK. The launcher provisions
cbindgen, and the SDK's `distribution.verify_windows` module prepares its
headers and runs the `--native-aot` acceptance.

## Distribution CLI

The examples below call `sdk-tooling` directly. See how to
[install a reviewed revision or run it with `uvx`](../README.md#use-a-pinned-revision).
The CLI reads `sdk-tooling.toml` from the SDK checkout. Declare the sections
the SDK needs under `[native]`, `[checks]` and `[distribution]`. Move separate
declarations and alternate distribution plans into those sections before
upgrading the producer pin.

```toml
[distribution.macos]
commands = [
  ["xcodebuild", "-version"],
  ["sdk-tooling", "xcframework", "--verify"],
  ["sdk-tooling", "swift-consumer", "--distribution"],
]

[distribution.windows]
commands = [["sdk-tooling", "python", "distribution/check_windows.py", "{temp}"]]

[distribution.nuget]
package_id = "Example.NativeSDK"
project = "bindings/dotnet/NativeSDK.csproj"
nuget_config = "build/NuGet.Config"
readme = "README.md"
license = "LICENSE"
```

Keep only the platforms and operations the SDK supports. The host tables are
`macos`, `windows`, and `linux`. Each command is an argument array executed
from the SDK root. `sdk-tooling` uses the selected CLI. `python` runs a checkout-owned
script or `-m` module with that CLI's interpreter and SDK Tooling available for import.
On macOS and Linux, the plan passes the selected CLI in `SDK_TOOLING` when the
environment leaves it unset. Make receives it directly or through wrapper tasks
such as `mise run`. An explicit Make argument can override it.
`{temp}` expands to a fresh directory shared by the commands in one check.
`{tooling}` expands to the selected CLI's package root.
Accepted arguments retain leading and trailing spaces.

```sh
sdk-tooling distribution plan --root /path/to/sdk
sdk-tooling distribution check --root /path/to/sdk
sdk-tooling distribution pack-nuget --root /path/to/sdk --runtime osx-arm64 --result package-names.txt
```

`plan` prints the distribution configuration as JSON. `check` executes the
current host's commands.
Review the checkout before executing commands from it and provision its native
toolchains on the host. These commands can run from a local checkout with any
remote or without a Git remote.

`pack-nuget` packs the selected runtimes. A local plan for packaging alone can
declare just `[distribution.nuget]`. Select the managed project and package
inputs under [NuGet package publication](#nuget-package-publication).

SDKs with custom or dependent packages can set `pack = "distribution/pack_nuget.py"`
to run their own packer. With `--result`, the packer writes the verified filename
to a new UTF-8 file in an existing directory. Custom packers list the primary
package filename first, followed by any dependency filenames on separate lines.
Local and hosted checks require distinct `.nupkg` filenames usable on every
supported platform. Use `sdk-tooling nuget-consumer PACKAGE.nupkg` from the SDK
root to exercise its configured consumer.
For native frameworks, use `sdk-tooling xcframework` to build,
`sdk-tooling xcframework --ensure` to reuse verified local frameworks or build
them when needed, and `sdk-tooling xcframework-archive --output PATH` to archive
the results.

For example, after checkout and toolchain setup, a GitHub Actions job can invoke
the same host check. Set `SDK_TOOLING_REVISION` to a reviewed full commit SHA:

```yaml
- name: Verify distribution
  run: |
    uvx --from "git+https://github.com/naviapps/sdk-tooling.git@$SDK_TOOLING_REVISION" \
      sdk-tooling distribution check
```

## Hosted distribution

Start from the [workflow command](../README.md#sdk-distribution). The dispatcher
selects SDKs in the workflow repository's account. An SDK in another account can
use the local CLI in its own workflow or pin a Tooling fork in that account.
Declare the producer revision in the SDK's `sdk-tooling.toml`:

```toml
[tooling]
revision = "<full lowercase SDK Tooling commit SHA>"
```

The dispatcher checks out the requested SDK commit from `main`, selects the
producer revision from the workflow repository, and runs the SDK's
[distribution commands](#distribution-cli). Earlier producers can keep their
exact `[tasks.sdk-tooling]` pin in `mise.toml`.

After host setup, the dispatcher compares the pinned CLI's plan with the plan
it approved, then runs `distribution check --platform` for that host. macOS and Linux use
the SDK's mise environment when configured and pass the pinned CLI to Make in `SDK_TOOLING`.
Windows uses the x64 .NET SDK selected by `global.json` when present.

When updating the SDK Tooling pin, remove `--driver-prepares-headers` from
Windows commands. The selected SDK driver owns any header preparation.

The SDK receives its own commit in `GITHUB_SHA`. The dispatcher clears inherited
checkout credentials and VM Runner source settings. The Windows fixture launcher
sets `DOTNET_BIN` and `VM_RUNNER_ARTIFACTS_DIR` for the installed SDK and
temporary output. Reproduce a previous run with both its dispatcher revision and
its producer pin.

Manual distribution checks on `main` can reuse the Windows x64 cbindgen
executable for matching Rust and cbindgen pins. The dispatcher validates its
architecture and version before saving it, then runs the SDK's build and tests
in the fresh checkout. Older tooling revisions install the generator for that
run.

A `[distribution.linux]` plan runs on a GitHub-hosted Ubuntu runner. Its job
runs independently of the macOS and Windows package builds, which allows a
Linux check alongside the combined NuGet plan.

### Framework and NuGet artifacts

For macOS SDKs with `[native]`, the workflow checks the committed inputs,
regenerates the XCFrameworks, and runs the Swift tests and standalone SwiftPM
consumer against the regenerated binaries. It uploads
[framework ZIPs and receipts](#archive-regenerated-xcframeworks). SwiftPM path
targets still load their artifacts from the SDK checkout.

For a source-only SDK, include `["sdk-tooling", "xcframework", "--ensure"]`
in the macOS plan after installing both Darwin Rust targets and fetching locked
dependencies. Later binding checks use that build. The hosted workflow reuses it
for the standalone Swift check and verifies it again when archiving.
Set `prepare-native: true` in the SDK source workflow and provide a
`make prepare-native` target so both Swift toolchains build the local framework
before resolving the package.

When a plan builds separate Windows NuGet packages, it can export the accepted
packages and receipts. Download them from the successful run with
`gh run download RUN_ID --repo naviapps/sdk-tooling --pattern '*-nuget-windows-*'`.
Workflow artifacts are retained for seven days.

A combined NuGet check requires both platform plans, `global.json`, `[native]`,
a packer under `[distribution.nuget]`, and
[consumer fixtures in `[checks.nuget]`](#installed-nuget-consumers).
The Windows plan exports `sdk-windows` and the workflow restores its tree under
`.native-build/windows` on macOS. The packer accepts repeated `--runtime` values
and reports its primary package filename to `--result`, followed by any
dependency package filenames separated by LF. Keep those packages and their
`.nupkg.json` receipts under `.native-build/packages`, covering `osx-arm64`,
`osx-x64` and `win-x64`.

The workflow checks the same package set on macOS ARM64, Rosetta x64 and
Windows x64, with optional [Windows on Arm coverage](../README.md#windows-on-arm).
For a transient failure in one Windows NuGet consumer, rerun that job from the
original workflow run. It downloads the combined package by the macOS job's
artifact ID and checks the digest of its package and receipt set again. This
digest covers the receipt even when the SDK delivers one package. This works
while the artifact is available. Packaged desktop fixtures such as MSIX
installation run in the Windows producer. Rerunning the producer also reruns
its dependent jobs.
Start a new distribution run when the inputs change or the original run
lacks the Windows host you need. See [GitHub's job rerun guide].

A downloaded combined artifact has its primary package at the root and
dependencies under `dependencies/`. Place them in one local feed.
When the Windows plan exports a separate adapter under `sdk-nuget-companions`,
use the adapter and combined core from the same successful run. The
[package consumer](#installed-nuget-consumers) verifies the supplied archives
and the workflow rechecks package and receipt bytes after execution.

[GitHub's job rerun guide]: https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs#re-running-a-specific-job-in-a-workflow

## Native artifacts and provenance

### macOS builder specifications

Declare each product in `sdk-tooling.toml`:

```toml
[[native.artifacts]]
id = "sdk"
symbol_prefix = "example_"
minimum_macos = "26.0"
```

Run `sdk-tooling xcframework` to build or add `--verify` to check the retained
output. Use `--product <id>` for one declaration. Multi-product SDKs also declare
their FFI paths, receipt filenames and shared retained notice inputs.

SDK-owned native specifications describe the shared `ffi.FfiProduct`.
Cargo manifests and module maps supply package, library and module names.
`xcframework.XcframeworkBuilder` uses the declaration to build the macOS
artifact. The SDK selects its C symbol prefix, minimum macOS version and
component receipt. Set the framework's [bundle identifier] in the FFI crate's
`Cargo.toml`:

```toml
[package.metadata.xcframework]
bundle-identifier = "org.example.sdk.native"
```

The producer records the identifier in the signed framework and its receipt.
When adopting a new producer pin for an existing SDK, copy the identifier
from its framework receipt to keep the existing identity. Use the original
producer pin to verify and archive its existing build.

[bundle identifier]: https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleidentifier

SDKs with several native libraries declare a shared
`notice_packages` union so one library never prunes another library's notices.
The builder checks locked dependencies/notices, native CPU/OS/export contracts and
local anonymous signatures. It stages and verifies complete output before replacing the previous
artifact directory and rolls back failed publication. A per-checkout lock excludes
concurrent publishers without locking independent SDKs. A lock acquisition failure
reports the lock path and preserves filesystem errors such as I/O failures.

An application-owned Rust library can use the same builder with an explicit FFI
path, `specification` script and scoped `notice_directory` such as
`ThirdParty/ProductCore`. Only that notice tree contributes to its receipt and
framework; unrelated application notices remain untouched. Cargo package versions
may be declared in the FFI manifest or inherited from the workspace. Registry and
Rust-runtime retention accept the same optional notice directory and reject
parent paths or symlinked ancestors.

See [recover previous artifacts](#recover-previous-artifacts) if rollback fails.

### Generated C headers and module maps

Pin `cargo:cbindgen` in the SDK's `mise.toml` and declare the Swift module in the
FFI crate's `Cargo.toml`:

```toml
[package.metadata.c-bindings]
module = "CExample"
generated = true
```

Ignore the exact generated source-side header and module map files. The
XCFramework build and C fixtures generate these inputs before use.
`c-headers check` compares freshly generated portable headers and module maps
with the bundled copies and prepares the ignored files for C compilation.
`xcframework --verify` performs the same comparison before checking the
framework and receipt.
Run `mise run sdk-tooling -- c-headers generate` to prepare the declarations
without rebuilding the framework. Add `--product ID` to select one product
from `[native]`.

The command uses the FFI crate's `cbindgen.toml` and `src/lib.rs`. For a
configuration with `parse_deps = true` under `[parse]`, it selects the named
Cargo crate using locked dependency metadata. Set `only_target_dependencies =
true` at the top level of `cbindgen.toml` to limit dependency resolution to
`TARGET`, or to the Cargo host when `TARGET` is unset. Keep the default when the
header needs types from dependencies on multiple platforms. A product with
`symbol_prefix = "example_"` produces
`include/example.h`. A separate `cbindgen-windows.toml` processes
`src/windows.rs` into `include/windows/example_windows.h`. The C module map
references the portable header. Set `umbrella = false` to emit a direct header
declaration.

Keep ABI versions, types and safety contracts with the Rust exports. SDK-owned
C or native packaging scripts that bypass the shared commands call
`sdk_tooling.c_headers.prepare_generated(root)` before reading their inputs.
The hosted Windows launcher provisions cbindgen from the SDK's exact pin for
these native checks. Consumers load the retained SwiftPM XCFramework and use
its bundled declarations.

### Production source receipts

A unified manifest contributes a digest of its parsed `[native]` section to
the build inputs. Changes to fixtures or distribution commands are outside this
digest. Native production sources, dependencies, generator code and artifact
bytes retain their independent provenance checks.

The macOS and Windows producers record Cargo `compiler-artifact` messages in
`cargoBuild`, grouped by requested target triple. Each entry identifies its
verified package, Cargo target kind and name, host or target compilation, and
enabled features. Build scripts and procedural macros compile on the host.
Different feature sets for the same package stay separate. Paths and Cargo's
cache freshness flag are omitted so the record describes the same build on
another checkout. The selected linked library must appear in the build output.
The `dependencies` section separately records the locked dependency graph and
source bytes. Verification checks each recorded package and feature against that
graph. It does not rerun the compilation to reproduce the recorded feature sets.

Each public ABI getter has a version macro in its C header. The producer links
a small C caller to the selected library and checks the returned version against
that header. macOS runs the caller for the host architecture and inspects both
slices of the universal framework. Windows runs it for the DLL's target
architecture, including x64 emulation on ARM64. The receipt records the expected
versions and the architecture that ran the caller.

The macOS producer uses its pinned Rust compiler to build the dependency-rule
reader. It reads the first Make rule from every selected target's compiler
output in one invocation. The receipt records the reader's source hash and the
selected production paths.
Changes to a separate test-only Rust file do not invalidate an accepted framework;
editing a production module, its module declarations, manifests, notices or build
code does.
Inline tests share their production file's fingerprint. Selected native dependencies'
local build-script package trees remain conservative because scripts can inspect
directory inputs; unrelated workspace packages do not add their source trees.
Schema-3 receipts record validated relative roots and directory inventories,
including empty directories. Verification rescans their files and directories
without running Rust or Cargo, rejecting additions, removals and edits. Input trees reject symlinks,
repository-root/output overlap and custom build scripts outside their package root.
Older receipts require a rebuild with the pinned tooling. The full source and
selected directory inventories are also checked across each build. A new tooling
revision alone does not invalidate native output when its actual build modules
are unchanged. Production and build-tool hashes remain recorded separately from
the tooling revision so a test/package-driver update need not rebuild frameworks.

### Archive regenerated XCFrameworks

The macOS distribution workflow uses the CLI to archive verified framework
outputs and their receipts. Each ZIP includes the named XCFramework at its root
and retains its internal framework symlinks and executable permissions.
`xcframeworks.json` records the SDK revision and the size and SHA-256 digest of
each ZIP and receipt. Download the verification output from the completed run:

```sh
gh run download RUN_ID --repo naviapps/sdk-tooling --pattern '*-xcframeworks-*'
```

Build, verify, and archive with the same SDK Tooling revision. Commit retained
notice inputs, including the registry notice inventory, before the release
build. Give the archive command a new destination outside the SDK checkout:

```sh
sdk-tooling xcframework-archive --output /absolute/path/to/archives
```

### Upstream notices

The native builder stores the original license/notice bodies verbatim in each
framework's `Resources/ThirdPartyNotices.txt`. Original `ThirdParty/` files remain
in the SDK and supply managed packages. For the selected normal/build graph,
registry verification streams member digests from each locked archive and matches
them against Cargo's unpacked sources. Retention copies selected notice bytes
after matching those digests. It prunes generated registry notice directories
whose files match the hashes in `registry-notices.json`.
The default graph includes both macOS targets and Windows x64. Explicit Windows
builds select the Windows target from the build, including on ARM64 hosts.
Use the tooling pinned by an older SDK revision to verify its historical index.
Manual upstream notices stay in place.

If a selected registry crate's archive omits license bodies, check the upstream
commit named by the archive's `.cargo_vcs_info.json`. Retain its original notices.
If that commit declares the license but omits the body, retain the declaration
and obtain the original body from a separately pinned, authoritative source.
Record that source and immutable revision in the SDK's documentation.
Add `registry-upstream-notices.json` to the product's notice directory and put
the files under its `RegistryUpstream/` subdirectory. The index maps each exact
crate name and version to its Cargo source, lock checksum, archive Git SHA, and
relative paths with SHA-256 hashes:

```json
{
  "example-1.2.3": {
    "source": "registry+https://github.com/rust-lang/crates.io-index",
    "checksum": "<Cargo.lock checksum>",
    "gitSha": "<archive git.sha1>",
    "files": {
      "example/LICENSE": "<SHA-256 of the original bytes>"
    }
  }
}
```

Verify each original against its recorded source before retaining it. `gitSha`
identifies the archive's Git commit regardless of where the body was retained
from. The builder checks the lock, the checksum-verified archive's Git metadata,
and the exact ordinary files locally. Multiple rows may reference the same
retained file. Delete stale rows and their unreferenced files when the dependency
graph changes. The retained originals ship in native and managed packages, and
the index remains a build input. A crate with an archived notice uses that notice.

Before the first native build, retain the notices from a verified public
release tree or prepared source manifest matching `rust-toolchain.toml`:

```sh
sdk-tooling retain-rust-notices --source /absolute/path/to/verified-rust-source
```

Use `--product ID` when the manifest declares multiple products. The command
uses that product's notice directory and preserves previously retained bytes.
For a Rust compiler distribution archive, verify the archive checksum first.
Place its `version`, `git-commit-hash`, `COPYRIGHT`, `LICENSE-APACHE`,
`LICENSE-MIT` and `COPYRIGHT-library.html` in the selected source directory.
The library notice is in the archive's `rustc/share/doc/rust` directory.
Normal native builds validate the retained `ThirdParty/Rust/provenance.json` and
four notice files without installed Rust documentation or downloading Rust source.

### Windows builds and inspection

The native Windows verifier and `windows.inspect_pe` read PE metadata directly
from the DLL. They check the target CPU, ordered public C names, and the complete
export address table. A named alias may share an ordinal, and unused ordinal slots
may be zero. Each populated slot must have an approved public name. Forwarded
exports and delay imports fail verification. The native verifier rejects the
separately installed VC/UCRT runtime dependencies. SDKs can supply a narrower
import policy to the portable verifier.

Windows builds use a shared `FfiProduct` and `windows.build_library` for native
MSVC compilation. Native selection verifies that the developer shell puts
the chosen toolchain's `cl.exe` and `link.exe` first on its search path and that
their PE machine matches the worker architecture. Multi-library SDKs select separate
`output_root` paths under their `.native-build` directory. The lock remains per checkout. SDK callbacks
supply source-policy fingerprints, portable PE/import inspection and extra package
layout. Shared code checks compiler pins, static CRT flags, source/dependency drift,
owned output membership and transactional publication. Receipts use
`native-build.json` and record the backend. Windows runtime acceptance is a
separate check. `verify_artifact` always rechecks retained bytes and
source/tool policy; the caller supplies `inspect` for PE inspection and
`environment` for dependency-source verification. It never executes Windows code.
SDKs still own native input/rendering fixtures. See
[recover previous artifacts](#recover-previous-artifacts) if rollback fails.

SDKs with one native Windows x64 product can use
`windows_delivery.X64Acceptance` for the host toolchain, locked Rust checks,
receipt-verified DLL staging and C fixture execution. The SDK selects its
fixtures, managed build properties and package acceptance rules.

When an SDK builds a native package for a pinned dependency, pass the trusted
HTTPS repository URL and full lowercase Git commit SHA from the dependency's
build configuration to `adapters.pinned_tooling(checkout, repository_url=url, revision=sha)`.
The helper creates a new checkout and loads its modules in a separate Python
package. Use the same revision to verify the receipt on each build host.

Windows receipts use schema 2; macOS framework receipts use schema 3.

For a local x64 build on Windows 11 ARM64, install ARM64 Python, the SDK-pinned
ARM64 Rust toolchain with the `x86_64-pc-windows-msvc` target, Visual Studio C++
components for both ARM64 and x64, and the Windows SDK. The SDK's Windows driver
builds x64 binaries and runs x64 managed consumers under emulation.

Select ARM64-hosted MSVC for the x64 target with
`windows.native_msvc_environment("arm64", target_architecture="x64")`.
The helper selects the matching Visual Studio components and checks that
the compiler and linker are ARM64 executables from `HostARM64/x64`. It verifies
the first VC and Windows SDK libraries on `LIB` against the selected x64
directories and sets the target-specific Cargo linker and C compiler paths.
For an SDK build that also needs .NET, set `DOTNET_BIN` to the absolute path
of the installed x64 .NET 10 executable. The default Microsoft installer path
on ARM64 is `C:\Program Files\dotnet\x64\dotnet.exe`.
[Microsoft .NET installation paths](https://learn.microsoft.com/en-us/dotnet/core/install/windows#path-differences)

Use `windows.native_environment("arm64", target_architecture="x64")`.
The helper validates the executable's PE machine and SDK version and selects the
corresponding .NET root for child processes. Pass the resulting environment and
tools to `windows.build_library(..., architecture="x64", native_host="arm64")`.
The builder rechecks the selected ARM64 host and its x64 MSVC environment,
requires the pinned ARM64 Rust compiler and installed x64 standard library, and
records their host and target triples in `toolchain`. Runtime acceptance remains
the SDK's responsibility. SDK entry points use the host architecture by default.

For hosted Windows checks, the SDK's tooling loader verifies the pinned checkout
and calls `hosted_windows` with the SDK's acceptance command. The launcher gives
the command the verified tooling checkout and revision, the .NET executable on
`PATH`, and an evidence directory under `RUNNER_TEMP`. The workflow selects the
Python, Rust and .NET versions, and the SDK's command verifies the architecture
and artifacts.

Local Windows runs can use the same distribution plan without `RUNNER_TEMP`.
Set `DOTNET_BIN` to the absolute path of the x64 .NET executable when it is
outside `PATH`. The launcher disposes of its temporary outputs after the check.
An existing VM Runner job can retain evidence in its `VM_RUNNER_ARTIFACTS_DIR`.

The launcher makes the pinned cbindgen available on `PATH` for SDKs that
generate C headers. The acceptance driver prepares its headers with its chosen
target environment before building or checking the native artifacts.

### NuGet package publication

`nuget.pack_native` builds receipt-checked NuGet packages with the standard
MSBuild Pack target. The project owns package metadata and layout. The packer
compares its emitted dependency requirements to the evaluated project.

For a single native product, the producer selects these files relative to its
checkout. The package ID must match the evaluated MSBuild project. The project
packs the selected readme and license at `README.md` and `LICENSE` respectively.
Consumer tests are configured separately.

```toml
[distribution.nuget]
package_id = "Example.Core"
project = "src/Managed/Bridge.csproj"
nuget_config = "build/NuGet.Config"
readme = "docs/package.md"
license = "COPYING"
```

The packer includes retained files from the native product's notice directory
under `licenses/`. Set `notice_prefix` to select a different archive directory.
Select one or more of `osx-arm64`, `osx-x64` and `win-x64`, or set
`require_all = true` to require all three. With `verify_headers = true`, the
packer checks retained macOS declarations before generation and uses the
prepared Windows declarations for Windows-only packaging. Both switches default
to false. The receipt records the producer manifest, `mise.toml` when present,
and the verified native and managed inputs.

A driver can call `nuget.pack_declared(root, runtimes)` and optionally supply a
verified product from that checkout as `native=`. Independent fixtures can
call `nuget.pack_native` with their selected files. Hosted checks still read
`native = true` plans and execute the producer's pinned tooling revision.
When updating that revision, replace `native = true` with the five fields above.
Drivers that previously imported `native_package_project` or
`native_package_files` can select those same paths from the producer declaration.

Custom entry points can use `nuget.pack_native_cli(pack)` to share runtime
arguments and exclusive result-file writing. The callback takes the selected
runtimes and returns the package path. Set `require_all=True` for a combined-only
package or `package_sources=True` when the callback accepts `sources`.
Set `multiple=True` when the callback returns an ordered package set with the
primary package first. The multi-package entry point requires `--result`.
`nuget.publish_package_set` stages archives and their original receipts in the
destination feed, checks the selected runtime list and digests, and restores
the previous files if publication fails.
`nuget.native_package_product` prepares declarations and selects the Windows
inputs or XCFramework for a single-product SDK.
Use `distribution pack-nuget --package-source PATH` to resolve dependencies from
an explicit feed with a fresh staging cache. Repeat the option for each feed.
The packer rejects input changes before publication.
The `managedInputs` receipt includes checkout-local MSBuild, NuGet and Roslyn
directory settings. The packer discovers standard settings for the managed
project and analyzer settings for explicitly listed linked C# source files.
Declare custom imports and other additional inputs in `input_files`.
MSBuild writes new packages with a fixed ZIP timestamp. Identical native and
managed inputs under the same packaging toolchain can reproduce the unsigned
archive bytes. Separately rebuilding native inputs can change identifiers,
debug metadata or signatures.
The Windows builder uses MSVC `/Brepro` for the final DLL link. Debug databases
can still vary by checkout path, so keep each PDB with its own native build
receipt.
The native producer lock covers receipt capture and verification. Staging checks
the library digest from that receipt. On macOS the packer extracts the selected
runtime's slice from the staged universal library, ad-hoc signs the standalone
dylib and verifies its architecture and signature.
The package receipt records both the verified native source digest and the digest
of each delivered member, and the package audit checks those delivered bytes.
Repository and project URLs in the package use HTTP or HTTPS without credentials,
query strings, or fragments. Pass
`forbidden_nuspec_elements` to `nuget.audit_package` for a package-specific
metadata restriction.
When one SDK builds multiple Windows products, its packer can select the
product's accepted output directory with `windows_output_root` and the exact
verified inventory with `windows_source_inputs`.
The packer stages the package and its JSON receipt before replacing the accepted pair.
See [consumer verification](#consumer-verification) for independent package and runtime checks.

### Recover previous artifacts

An XCFramework build replaces only the selected bundle and its build receipt.
Other products under `Artifacts` remain in place. An unsuccessful replacement
restores the previous accepted outputs. If rollback also fails, the error
identifies a retained rollback directory beside the destination. The build's
temporary staging cleanup preserves that directory.

Stop publishers for the affected output and resolve the reported filesystem
error. Recover the framework bundle and its matching build receipt, a Windows
native output directory with its build receipt, or a NuGet package with its
matching `.nupkg.json` receipt. Verify the recovered
outputs against the SDK revision that produced them. For NuGet, check the archive
digest against its receipt. Remove the rollback directory after verification.

## Consumer verification

Declare each SDK's fixture inputs in `[checks]` in `sdk-tooling.toml`. Run SDK-owned scripts
with `sdk-tooling python SCRIPT` or modules with `sdk-tooling python -m MODULE`.

### Contributor workflows

The shared source workflow runs [Markdown formatting and local link checks](../.github/workflows/check-docs.yml)
alongside source checks on pushes and pull requests. A manual run uses its selected
platform checks. NuGet distribution verification checks the packaged README.
Use a distinct concurrency group for each push so each pushed revision completes
its checks. Pull request runs can supersede each other.

Run the relevant checks locally while iterating. For shared changes, verify the
affected SDKs with the updated Tooling checkout before pushing the related
commits together. Use distribution checks for changes to package contents,
packaging or installation.

The [shared source workflow](#shared-source-workflow) calls the
[Swift matrix](../.github/workflows/check-swift.yml) and the
[Windows x64 check step](../.github/actions/test-rust-windows/action.yml).

### C ABI and .NET project checks

For Windows contributor checks, `test-windows-bindings` builds the SDK's
workspace `cdylib` packages for `x86_64-pc-windows-msvc`. It reads the DLL paths
from Cargo's compiler artifact messages and stages those DLLs beside each
.NET fixture in its temporary output directory. It runs the x64 apphost when
the build produces one, or uses the selected x64 .NET to run the assembly.
Declare the packages and projects in `sdk-tooling.toml`:

```toml
[checks.windows_bindings]
packages = ["example-ffi"]
projects = ["bindings/dotnet/tests/Example.Tests/Example.Tests.csproj"]
```

If `projects` is omitted, the command uses `[bindings].dotnet_project`. Optional
`arguments` are passed to each fixture. On a prepared Windows host, run
`sdk-tooling test-windows-bindings` with a tooling revision that provides the
command. These source fixtures run independently of
the release package and native build receipts.

`c_compiler` invokes Clang or MSVC for C callers. `dotnet` runs, builds and
packs managed projects. `artifacts.stage_native` stages verified native bytes.
`check-binding c` and `check-binding dotnet` run the SDK's C ABI and managed
project fixtures. Use `sdk-tooling check-binding c --help` or
`sdk-tooling check-binding dotnet --help` to see their runtime options before
setting up an SDK. The `[checks.bindings]` section selects the fixture inputs.
The managed check runs the built assembly selected by the fixture project, including
a custom assembly name. On macOS it supports a custom output directory inside the
checkout.
Both Windows managed and NuGet consumers check the Windows host and
Python executable with `IsWow64Process2` and the Python PE machine, then require
matching .NET 10 before restoring packages. Set `DOTNET_BIN` to the matching
executable if several architectures are installed. On macOS, the managed check
gets its library from `framework` in `[checks.rust_c.c]`. On Windows, it builds the
fixture in a disposable output directory with the normal framework and runtime
subdirectories, then stages the selected DLL beside the assembly.

For local macOS checks, `DOTNET_BIN` can be an executable on `PATH` or a path
relative to the directory where you run SDK Tooling, such as `./tools/dotnet`.
SDK-owned Python fixtures can call `sdk_tooling.check_options.macos_dotnet_rid`
with the selected .NET executable, the SDK's working directory and environment.
It queries the SDK's `osx-arm64` or `osx-x64` identifier through MSBuild evaluation
from that working directory, which preserves SDK selection through `global.json`.

The standalone managed and NuGet fixtures also accept
`--windows-architecture x64` on Windows ARM64. Select the x64 .NET 10 executable
by absolute path with `DOTNET_BIN`, for example
`C:\vm-runner\tools\dotnet-x64\dotnet.exe` on a worker provisioned with both SDKs.
The tooling checks the executable's PE machine and SDK before restoring,
then uses the `win-x64` runtime for dependency resolution. The managed fixture
checks its staged DLL before building and runs the copy through the selected
x64 .NET executable. For an accepted x64 DLL in another directory, use
`--native-root`. The NuGet fixture uses its fresh local package feed and cache.
Each fixture reports successful execution under emulation after it exits.

The standalone Windows C fixture selects verified native MSVC tools and checks
the staged SDK DLL and linked fixture executable match the selected architecture.
It launches the fixture with the DLL beside it. The default target matches the
native host. To run an x64 DLL on native ARM64 Windows, pass
`--windows-architecture x64` and select an accepted x64 DLL with `--library`.
Keep the MSVC import library beside the DLL. This uses ARM64-hosted MSVC and
reports successful execution under x64 emulation.
The SDK selects its default fixtures and native acceptance policy.

### Installed NuGet consumers

Declare the package ID and at least one independent C# consumer source file
in `sdk-tooling.toml`.

```toml
[checks.nuget]
package_id = "Example.Bindings"
fixtures = ["fixtures/consumers/dotnet/Program.cs"]
```

`sdk-tooling nuget-consumer PACKAGE.nupkg` checks all fixture paths before
running each fixture against a private temporary feed. Package IDs are compared
without regard to ASCII letter case.
The restored packages must match the supplied archives by SHA-256.
These consumer projects ignore parent-directory MSBuild and central package
settings and discard inherited restore sources and caches.
They also ignore inherited .NET startup hooks and runtime lookup overrides.
Every archive passed with `--dependency` must appear in the restored graph.
The command preserves the .NET SDK selected in the invoking checkout. Python
callers of `sdk_tooling.nuget.run_isolated_consumer` can provide `sdk_root` to
preserve SDK selection when staging the consumer under a separate directory.

See [NuGet packing and recovery](#nuget-package-publication).

### External SwiftPM consumers

Run `mise run sdk-tooling -- swift-consumer` from the SDK checkout. The `[checks.swift]`
section declares `inputs`, `executable` or `executables`, and
an optional `fixture` path that defaults to `fixtures/consumers/swift`. Include
every required target path, native artifact, resource and retained notice in
`inputs`. The fixture's `Package.swift` selects products from the staged SDK at
`../sdk`. The fixture owns its platform requirements and API assertions.

```toml
[checks.swift]
inputs = ["Package.swift", "Sources", "Tests", "LICENSE"]
executable = "ExampleConsumer"
```

Relative framework symlinks are retained. Links outside the staged tree fail.
Developer tools, Rust crates and generated output roots are excluded, along with
recursive `.git`, `.build`, `.native-build`, `.swiftpm` and `__pycache__` directories.

The shared gate runs Xcode's Swift with complete concurrency checking and treats
warnings as errors by default. `--build-system swiftbuild` selects Swift Build.
`--allow-warnings` omits the global warning flag when it conflicts with a dependency's
compiler flags. The gate also uses a system-only PATH, isolated SwiftPM
config/security/cache, module cache, temporary and scratch directories, and no
inherited compiler or native-loader overrides. It preserves the caller's `HOME`
and existing `CFFIXED_USER_HOME` so Xcode-managed developer components stay outside
the disposable consumer tree.

The contributor check runs the declared executables with the fixture manifest
and `Sources`. Select full dependency verification with `--distribution` or set
`verify_dependencies = true` in `[checks.swift]`. Full verification builds the entire
fixture, rejects resolved dependencies outside the fresh install, and enforces
the SDK's `Package.resolved` at the consumer root when present. It retains SDK and
fixture `.swiftpm/configuration/mirrors.json` files and rejects conflicting policy.
`--mirror-config` and `--git-config` also select full verification with an
explicit policy file. Full verification can use the job's `GIT_CONFIG_GLOBAL`
for dependency URL rewrites. With no such policy, full verification can stage a
shallow local mirror from the SDK's SwiftPM repository cache when its version tag
matches the locked commit. The consumer still builds with its own checkout,
lockfile, and cache. SwiftPM handles dependencies that have no usable local tag.
Both checks remove their temporary state when done.

### Installed Rust and C consumers

`rust-c-consumers` runs independent Git Rust and copied-framework C fixtures from
the SDK's `[checks.rust_c]` declaration. SDKs select their canonical repository, public Rust
packages, framework and header. The Rust fixture owns
`fixtures/consumers/rust/Cargo.toml.in` and `src/`.
The C fixture owns `fixtures/consumers/c/main.c`. Both receive an absolute empty
directory for runtime data unless the C caller supplies fixture-specific arguments.
Their code owns the public API assertions.

The producer must be a clean committed SDK tree, including no untracked files.
`--revision` defaults to that HEAD; an explicit revision must equal HEAD.

With mise-managed tools, start producer verification from the SDK root with
`mise exec --` before the SDK's check command, for example
`mise exec -- make test-installed-consumers`. This keeps the selected Rust tools
on `PATH` when the check enters the external Cargo client's directory. Installing
or using the SDK does not require this check or mise.

#### Git and registry Rust packages

The Rust gate makes a complete local mirror of the exact committed SDK, resolves
the ordinary Git dependency through a job-private file rewrite and checks its
revision in both a fresh consumer lock and Cargo metadata. Public registry
resolution may use the network; execution is locked and offline. A shallow
checkout requires a complete explicit `--git-source` repository or bundle.
An SDK that uses additional Git packages lists their names in
`rust_git_dependencies` and pins their canonical URLs and full revisions in
the Cargo workspace. In the fixture manifest, repeat the URL and supply the
full revision or use `rev = "@GIT_REVISION_example-sdk@"` for the `example-sdk`
dependency. Tooling fills the token from the declared workspace pin.
Packages from the same repository share a mirror and must use the same URL
and revision. Use canonical HTTPS URLs for the SDK and its dependencies.
They may point to different hosts and include a nondefault port or nested
repository path. Pass `--git-dependency-source HTTPS_URL=PATH` once per
repository, using its exact URL and a complete checkout, mirror, or bundle.
For example, `--git-dependency-source https://git.example.org/group/library=/tmp/library.git`.
When upgrading an SDK's tooling pin, expand its existing local source arguments
to this URL-to-path form.

A host can instead supply an absolute Git configuration file in `GIT_CONFIG_GLOBAL`.
Each dependency URL must have one exact `insteadOf` entry pointing to a local
repository by `file:///` URI. Its HEAD must match the declared revision. The
verifier reads those entries with includes disabled and gives Cargo its own
configuration containing only the freshly verified mirrors. Hosts that deliver
bundles check their transport checksums before preparing those repositories.

On Windows, if the consumer reports a long checkout path, use short writable
`TEMP` and `TMP` paths. The verifier creates its own Cargo home in temporary
storage. A separate `cargo fetch` uses `CARGO_HOME`, which may also need a short
writable path.

The fresh, file-only Git configuration contains the declared mirrors. The lock
and metadata accept Git packages only from the exact declared SDK revisions,
including workspace crates from those revisions.

The Rust consumer compiles the package identity verifier from the selected
tooling checkout with the pinned Rust compiler before creating the fresh Cargo
home. The verifier uses the Rust standard library. The launcher retains the
client's lock and metadata and checks its package manifest paths. The SDK's
fixture still owns its API and feature assertions.

For a client that needs one public registry library, declare its exact version
and explicit features through `rust_registry_dependencies` and use the same entry
in the fixture manifest. Cargo's own lock and metadata must record the selected
version from crates.io. This uses the same fresh client cache, initial fetch and
locked offline execution as the other Rust fixtures.

Omit the C framework and header for a Rust-only check. A feature fixture may
declare `rust_modes` as named pairs of enabled client features and required SDK
packages. The gate prepares one mirror, cache and lockfile, then verifies and
runs each mode with locked offline Cargo commands. The SDK's `rust_mode_check`
owns feature-specific assertions on the selected target's metadata. Optional packages
remain pinned in the common lockfile; metadata and assertion results are retained
separately for each mode.

On a native Windows worker, pass `--windows-architecture arm64` or
`--windows-architecture x64` to the SDK's installed consumer command to run the
same external Cargo fixture. This selects only the Rust consumer by default.
Prepare native Python, the SDK-pinned native Rust compiler, and Visual Studio
C++ tools with the Windows SDK. On Windows ARM64, `--windows-architecture x64`
uses ARM64-hosted MSVC and the pinned x64 Rust standard library. Cargo resolves
metadata for x64 and produces the fixture executable. The Rust verifier selects
the root package's `default-run` target or its sole binary and identifies the
unique matching Cargo build artifact. The launcher checks the executable's path
and PE machine before running it. The report records the Rust host and target
triples and adds the execution mode after the fixture passes.

#### Copied macOS C framework

The macOS C gate validates the retained native receipt and copies the selected
framework and notices. It compiles at the minimum macOS version recorded in both
the receipt and framework, then checks the compiler's dependency trace for the
copied header and absence of producer checkout paths. The installed payload must
stay intact through compilation and execution. The gate uses the copied binary.
On a clean checkout, generated macOS declarations can be verified against their
bundled copies without cbindgen when the retained receipt records matching input
and output digests.
SDKs with distinct framework receipts can select one tracked C source with
`c_fixture` and one tracked JSON receipt under `Artifacts` with `c_receipt`.
These are SDK-relative paths and must resolve inside their declared roots.
The defaults are `fixtures/consumers/c/main.c` and `Artifacts/native-build.json`.

#### Retained evidence

Choose a fresh `--evidence` path outside the SDK. The report and selected Rust
sidecars refuse existing files or links. Once opened, the report records failures.
Rust sidecars are written after verifying the lock file and dependency identities.
Each resolved Rust feature mode records whether its graph checks and runtime
execution completed, even if a later mode fails. C-only runs do not write Rust
sidecars. Temporary SDK and client state is removed.

A receipt or cached test success does not establish execution on another platform.
These gates do not test remote publication, feed reachability or private Git authentication.
