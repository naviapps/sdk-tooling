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

To run the Markdown, structured data and workflow gate from this checkout:

```sh
mise exec -- cargo run --locked -p sdk-quality -- check --language data
```

Source CI uses the same Rust driver. Existing distribution plans can call
`sdk-tooling quality`. That command builds the same driver from the pinned
producer sources with Cargo and reuses the build under `target/sdk-tooling`.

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

The quality gate uses the [shared SwiftLint rules](../.swiftlint.yml) included in
its pinned SDK Tooling revision. A checkout can supply its own `.swiftlint.yml`
when it needs different rules. To run SwiftLint directly with the shared rules,
pass `--config` with the path to the rules in the matching SDK Tooling checkout.

Whole-program unused Swift declarations require separate clean-build analysis and
are not an incremental gate. The configured SwiftLint analyzer rules can inspect a
complete verbose compiler log:

```sh
swiftlint analyze --config /path/to/sdk-tooling/.swiftlint.yml --compiler-log-path BUILD_LOG --reporter json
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
Wasm plugins from the npm registry. The quality gate uses the [shared dprint
rules](../.dprint.json) included in its pinned SDK Tooling revision. An SDK can
override them with `dprint.json` or `dprint.jsonc` at the root or in `.config/`,
or their hidden forms at the root. Tools that run dprint directly can point to
the matching SDK Tooling checkout's config.

#### Rust checks

Rust formatting stays with rustfmt. Cargo Machete checks owned Cargo projects
for unused dependencies without fetching packages or rewriting lockfiles.
On Windows ARM64 it uses the upstream x64 binary under emulation.
Clippy and workspace tests run in the SDK's acceptance gates.

## Shared source workflow

Reference `.github/workflows/check-sdk.yml` by its full SDK Tooling commit SHA.
For native SDKs, update that reference and the producer CLI pin in
`sdk-tooling.toml` independently. The SDK owns triggers, tasks and
acceptance fixtures. The called workflow selects the checks and configures
GitHub-hosted runners.
With `prepare-native: true`, the SDK's `check-bindings` runs lint with the
producer's Markdown policy and the documentation job checks links.
The default documentation job also checks formatting, using the policy at its
own workflow commit when the checkout has no override.
Rebuild retained native artifacts when their recorded Tooling inputs change.

This workflow runs `mise run check-source` on macOS 27, or macOS 26 when selected
by `source-macos`. Rust SDKs can run that task with Cargo alone.
With `prepare-native: true`, provide a `check-bindings` task that depends on
`prepare-native`. With `swift: true`, provide `test` for the package's strict
Swift tests and `test-consumer` for its standalone Swift client. Both supported
macOS runners run these tests. On each runner, the workflow runs
`prepare-native` once and invokes the tasks that use the framework with
`--skip-deps` after successful preparation. The workflow reports independent
source, binding, and Swift failures.

Set `windows` to `rust` to run x64 workspace tests. Use `platform` to select
`all`, `macos`, or `windows`.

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
```

Keep only the platforms and operations the SDK supports. The host tables are
`macos`, `windows`, and `linux`. Each command is an argument array executed
from the SDK root. `sdk-tooling` uses the selected CLI. `python` runs a checkout-owned
script or `-m` module with that CLI's interpreter and SDK Tooling available for import.
`{temp}` expands to a fresh directory shared by the commands in one check.
`{tooling}` expands to the selected CLI's package root.
Accepted arguments retain leading and trailing spaces.

```sh
sdk-tooling distribution plan --root /path/to/sdk
sdk-tooling distribution check --root /path/to/sdk
```

`plan` prints the distribution configuration as JSON. `check` executes the
current host's commands.
Review the checkout before executing commands from it and provision its native
toolchains on the host. These commands can run from a local checkout with any
remote or without a Git remote.

For native frameworks, use `sdk-tooling xcframework` to build,
`sdk-tooling xcframework --ensure` to reuse verified local frameworks or build
them when needed, and `sdk-tooling xcframework-archive --output PATH` to archive
the results.

To collect the receipt digests from `xcframework --ensure`, set
`SDK_TOOLING_XCFRAMEWORK_RECEIPTS` to an absolute, unused path in a private
temporary directory. On success the command creates a JSON report with owner-only
permissions, `schema` set to `1`, and a `receipts` object mapping each selected
receipt's filename to the lowercase SHA-256 of the bytes it verified.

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
[distribution commands](#distribution-cli).

After host setup, the dispatcher compares the pinned CLI's plan with the plan
it approved, then runs `distribution check --platform` for that host.
macOS and Linux use the SDK's mise environment when configured.

The SDK receives its own commit in `GITHUB_SHA`. The dispatcher clears inherited
checkout credentials and VM Runner source settings. The Windows fixture launcher
sets `VM_RUNNER_ARTIFACTS_DIR` for the SDK to record its results. Reproduce an
earlier run with the dispatcher revision and producer pin recorded by that run.

Manual distribution checks on `main` can reuse the Windows x64 cbindgen
executable for matching Rust and cbindgen pins. The dispatcher validates its
architecture and version before saving it, then runs the SDK's build and tests
in the fresh checkout. Older tooling revisions install the generator for that
run.

A `[distribution.linux]` plan runs on a GitHub-hosted Ubuntu runner independently
of the macOS and Windows jobs.

### Native artifacts

For macOS SDKs with `[native]`, the workflow checks the committed inputs,
prepares the XCFrameworks, and runs the Swift tests and standalone SwiftPM
consumer against the resulting binaries. It uploads
[framework ZIPs and receipts](#archive-regenerated-xcframeworks). SwiftPM path
targets still load their artifacts from the SDK checkout.

Commit the SDK sources and keep generated frameworks outside Git. The macOS
plan prepares its frameworks, for example with
`["sdk-tooling", "xcframework", "--ensure"]`.
Declare any required setup commands in the plan, including
`["rustup", "target", "add", "aarch64-apple-darwin", "x86_64-apple-darwin"]`
and `["cargo", "fetch", "--locked"]` as needed. A Windows plan
can start with `["rustup", "install", "--no-self-update"]` to prepare the
checkout's pinned toolchain. The standalone Swift check uses the frameworks
from the macOS plan, and archiving verifies the generated outputs and receipts.
Set `prepare-native: true` in the SDK source workflow. Provide
`mise run prepare-native` to generate the local framework and declare it as a
dependency of Swift and C checks that use the framework. If Swift needs other
local packages or frameworks, prepare those in the macOS plan. The hosted
workflow uses the committed `mise.toml` to run `mise run --skip-deps test` after
the plan and framework build.

The Windows plan can retain SDK-owned evidence in `VM_RUNNER_ARTIFACTS_DIR`.
Download the Windows evidence from the successful run with
`gh run download RUN_ID --repo naviapps/sdk-tooling --pattern '*-windows-native-*'`.
Workflow artifacts are retained for seven days.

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

`macos_source.MacOSSourceCheckout` runs the pinned producer of a reviewed SDK
checkout. A host selects and verifies the checkout before calling it.
Pass `product="example"` to build or verify the declared `example` product. Use the
same selection with `manifest.macos_artifacts(root, product="example")` to read its bundle,
receipt and source paths. Omitting the product selects all declarations.
`verify()` uses the installed Rust release and existing tools.
`prepare()` installs the pinned Rust release with both Darwin targets, installs
the SDK's Python, uv and cbindgen, fetches locked Cargo dependencies and asks the
producer to ensure the frameworks. With `CARGO_NET_OFFLINE=true`, it attempts
the same producer from the existing tools and caches, with uv offline and
toolchain and tool installation disabled. The host supplies the subprocess
environment. The helper excludes publication and signing credentials and
inherited Python overrides. Trust for the checkout's mise config is scoped to
the subprocesses.

SDK-owned native specifications describe the shared `ffi.FfiProduct`.
Cargo manifests supply package and library names.
`package.metadata.c-bindings.module` supplies the framework's module name.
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

SDKs with several native libraries can declare a shared
`notice_packages` union to include the same registry notices in each library.
The builder checks locked dependencies/notices, native CPU/OS/export contracts and
local anonymous signatures. It stages and verifies complete output before replacing the previous
artifact directory and rolls back failed publication. A per-checkout lock excludes
concurrent publishers without locking independent SDKs. A lock acquisition failure
reports the lock path and preserves filesystem errors such as I/O failures.

An application-owned Rust library can use the same builder with an explicit FFI
path, `specification` script and scoped `notice_directory` such as
`ThirdParty/ProductCore`. Only that notice tree contributes to its receipt and
framework; unrelated application notices remain untouched. Cargo package versions
may be declared in the FFI manifest or inherited from the workspace. Registry
notice selection and Rust runtime validation share the optional notice directory
and reject parent paths or symlinked ancestors.

Applications with product-owned receipts can use the standalone native helpers
from a pinned SDK Tooling revision. The [native source catalog](../sdk_tooling/native-sources.json)
maps stable roles to source paths in that revision. Each Python source loads
independently with the standard library. The `cargo-build-receipt`, `macos-inspector`
and `windows-pe` roles supply Rust helpers for the caller to compile, with the
`c-header` and `pe-header` roles supplying their shared modules.
The `rust-copyright`, `rust-license-apache` and `rust-license-mit` roles supply
original notice bytes from the [runtime catalog][runtime snapshots]. Check these
bytes against the provenance for the application's pinned Rust release.
Consumers can select these files from a Git
source archive and verify a SHA-256 over the selected contents before use.
File moves update the catalog while the role names and their callable interfaces
stay stable.

Use `select_build_rustc(root, env)` from the `rust-tools` role before compiling.
It returns the selected absolute compiler launcher, sets `RUSTC` and removes
`CARGO_BUILD_RUSTC` in the supplied environment. Paths relative to the checkout
are resolved against `root`. An explicit `compiler` overrides the environment.

`cached_metadata(root, env)` from `registry-sources` returns a reader for one
operation. It resolves locked, offline Cargo metadata once per target. Open a
new reader when rechecking the dependency graph before publication.

`compile_darwin_slices` from the `cargo-build` role takes the selected Cargo package descriptors per
target, library stem, install name, deployment version and build environment.
It builds offline, admits the expected dylibs from Cargo's compiler-artifact
messages and returns the library paths in target order and the recorded Cargo
units per target. Callers provide their own dependency provenance and remaps.
Compile the verified `cargo-build-receipt` source with `StandaloneTool` from
`rust-tools`, then pass `CargoBuildReceipt(tool.run)` from `cargo-build` as
`receipt_tool`. The Rust helper admits compiled units, emits the portable JSON
records, and validates them for both native producers. The Python adapter reads
Cargo's message stream and supplies the artifact and dependency evidence.

Use the `c-abi` role to render cbindgen output and module declarations. The
caller supplies the selected cbindgen executable and any locked Cargo metadata
needed for dependency parsing.

Pass the two dylib paths, relative header names and bytes, the module map and
notice bytes to `create_xcframework`. It stages a versioned framework and signs
it ad hoc before running Xcode's XCFramework packager. Before publication, open
`macho_inspector(source, header_source, cwd=checkout, env=environment)` from the
`rust-tools` role with the verified `macos-inspector` and `c-header` source bytes.
The context compiles the inspector once. Its `inspect_c_header` method takes the
library path, `minimum_macos`, `install_name`, `header` bytes, `symbol_prefix`,
`abi_macro` and the source digests `expected_sha256` and `expected_header_sha256`.
It checks both slices against the C declarations and returns the Mach-O export
names and ABI version. SDK builds use `production_sources` on the same inspector
before assembly. It reads both compiler rules, resolves repository-local
sources, excludes the target directory and requires the declared FFI source in
the result. The same inspector verifies local build-script roots against the
metadata and output paths and inventories their files and directories for the
producer receipt.
Use `verify_signature` from the `macos-framework` role to check the packaged
framework's signature.
Use `framework_inventory(bundle, relative_to=receipt_root)` to record and verify
SHA-256 digests of regular files and literal in-bundle symlinks. It checks the
same member paths and modes as the ZIP writer. The caller owns its input
provenance, receipt and final publication.

For an SDK producer's receipt, use `verify_framework_snapshot` from the same
role to check the declared product, required input digests and full bundle
inventory. It returns the decoded record for `verify_framework_source_snapshot`,
which hashes the record's tracked inputs and checks that the required source
paths are present. Supply the paths from the intended revision and pass its
unpacked checkout as the source root. These checks require no compiler or
producer execution.

Use `macos_artifacts(root)` from the `manifest` role
to locate frameworks and receipts in a captured checkout with explicit Cargo
module declarations. It reads the committed SDK and Cargo manifests without
invoking Git, Cargo, or Xcode. Its required source paths include the FFI crate's
library and direct, unconditional local library dependencies.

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

The locked Rust generator checks the cbindgen found on `PATH` against the
`cargo:cbindgen` pin in the SDK's `mise.toml` and reuses its own Cargo build under
`target/sdk-tooling`. It renders all requested declarations
before writing any changes and leaves matching files untouched.

The command uses the FFI crate's `cbindgen.toml` and `src/lib.rs`. For a
configuration with `parse_deps = true` under `[parse]`, it selects the named
Cargo crate using one locked metadata snapshot per selected platform. Set `only_target_dependencies =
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

The macOS producer uses its pinned Rust compiler to build the inspector. It reads
the first Make rule from every selected target's compiler output in one
invocation. The receipt records the inspector's source hash and the selected
production paths.
Changes to a separate test-only Rust file do not invalidate an accepted framework;
editing a production module, its module declarations, manifests, notices or build
code does.
Inline tests share their production file's fingerprint. Selected native dependencies'
local build-script package trees remain conservative because scripts can inspect
directory inputs; unrelated workspace packages do not add their source trees.
Schema-3 receipts record validated relative roots and directory inventories,
including empty directories. Verification uses the inspector to rescan their
files and directories without invoking Cargo. It rejects additions, removals and
edits. Input trees reject symlinks, repository root and output overlap, and custom
build scripts outside their package root.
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

Build, verify, and archive with the same SDK Tooling revision. Commit source and
retained notice inputs. Ignore generated declarations, frameworks, and receipts.
The archive command checks the clean checkout before preparing generated
declarations and again before publishing. Use a new destination outside the SDK checkout.
Hosted distribution runs the archive with the producer that accepts the SDK's
`[tooling]` declaration and matches its distribution plan. The archive checks
generated declarations against the bundled copies.

```sh
sdk-tooling xcframework-archive --output /absolute/path/to/archives
```

### Upstream notices

The native builder stores the original license and notice bodies verbatim in each
framework's `Resources/ThirdPartyNotices.txt`. Windows packages carry the individual
originals and their generated `registry-notices.json` index. The host
`sdk-cargo-registry` helper checks each selected archive against `Cargo.lock` and
verifies the unpacked source tree. When a dependency contributes to both build
inputs and distribution notices, each capture verifies it once. Build receipts
use the verified member hashes, and notice staging uses the captured original
bytes. Both producers capture these inputs before compilation and again
offline before publication. The Windows producer also verifies build inputs
before opening the staged library for the ABI probe.

The helper is built with the pinned Rust release in `target/sdk-tooling`.
The first invocation may fetch the helper's locked dependencies when Cargo is
online. Offline builds require the SDK and helper dependencies in the Cargo cache.
Receipts bind the shipped bytes and helper inputs. Artifact verification uses those
hashes. An explicitly requested live Windows dependency check verifies the
local registry again. Verifying a prepared artifact from its receipt alone
requires no registry helper.

Rust package producers can pin
[`sdk-cargo-registry`](../crates/cargo-registry/Cargo.toml) and call `verify()` with
the original lockfile bytes and the selected Cargo metadata identities and
manifest paths. It checks the compressed archives and unpacked source trees,
then returns owned copies of the root notices and any declared license file from
the same verified archives. Use `verify_with_notice_scope()` with
`NoticeScope::IncludeNested` to include vendor and other nested notices.
`verify_with_retained_notices()` admits captured upstream inventories and original
files from separately verified Git commits. A producer selects the dependencies
actually built and rechecks shared inputs before publishing.

For a workspace's default-feature builds, `sdk-tooling registry-notices` checks
the locked normal and build dependency graphs for repeated `--package` and
`--target` arguments. It resolves Cargo metadata offline and verifies the
registry archive notices and required originals retained under `ThirdParty`.

The standalone [`registry_sources.py`](../sdk_tooling/registry_sources.py)
resolves target-specific graphs and supports exact lock lookup and local Git
inspection. Select the Windows target from the build, including on ARM64 hosts.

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

SDK Tooling ships [the original Rust runtime notices and their provenance][runtime snapshots]
for the stable releases in its catalog. A build selects the exact release from
`rust-toolchain.toml` when the product's `ThirdParty/Rust` directory is absent.
A local directory takes precedence and must provide a complete, valid snapshot.
Use an explicit verified public release tree or prepared source manifest for
a release that the catalog does not cover:

```sh
sdk-tooling retain-rust-notices --source /absolute/path/to/verified-rust-source
```

Use `--product ID` when the manifest declares multiple products. The command
uses that product's notice directory and preserves previously retained bytes.
For a Rust compiler distribution archive, verify the archive checksum first.
Place its `version`, `git-commit-hash`, `COPYRIGHT`, `LICENSE-APACHE`,
`LICENSE-MIT` and `COPYRIGHT-library.html` in the selected source directory.
The library notice is in the archive's `rustc/share/doc/rust` directory.
The catalog keeps the original bytes once in the pinned Tooling source and wheel.
Rust producers can use `sdk-rust-runtime` to read the pinned originals and
verify the installed library notice against the selected `rustc`. The returned
compiler identity preserves the normalized verbose report and the reported
sysroot for build path remapping and native receipts. Consumers that already
hold authenticated original bytes can pass them to `read_retained_manifest`
with their repository-relative provenance path. Verify captured library
notice bytes with `verify_library_notice` without invoking the compiler.
For a local snapshot, retain the three originals and `ThirdParty/Rust/provenance.json`.
During packaging, the builder reads `COPYRIGHT-library.html` from the
selected compiler's `share/doc/rust` directory and verifies its version, commit,
size and SHA-256 against the retained provenance. The `rustc` component provides
this file in a minimal toolchain. The native macOS and Windows producers run the
host `sdk-rust-runtime` helper with the SDK's pinned Rust release (1.99 or newer)
and locked Cargo dependencies before compiling the SDK. This first invocation
prepares the helper in `target/sdk-tooling` and fills the Cargo dependency cache
when network access is enabled. The notice recheck before publication uses Cargo
offline. A fully offline build needs the cached helper dependencies from an
earlier preparation. Receipts record the
helper sources, Cargo manifests and lockfile, and the embedded notice catalog.
Artifact verification uses the receipt without compiling the helper or
downloading Rust source.

Consumers with their own packaging workflow can reuse the standalone
`sdk_tooling/runtime_notices.py` module at a pinned revision to retain or
replay notice bytes. Use `source_manifest` to validate an explicit public
source before publication. During artifact replay, use `read_provenance`
and `verified_notice` to validate the recorded manifest and each original.
To read a local or bundled snapshot without invoking a compiler, use the
Rust library's `read_retained_in`.

[runtime snapshots]: ../sdk_tooling/rust-notices/

### Windows builds and inspection

The native Windows verifier and `windows.inspect_pe` use a Rust helper to read
PE metadata directly from the DLL. They check the target CPU, ordered public C names, and the complete
export address table. A named alias may share an ordinal, and unused ordinal slots
may be zero. Each populated slot must have an approved public name. Forwarded
exports and delay imports fail verification. The native verifier asks the Rust
helper to reject separately installed VC/UCRT runtime dependencies. SDKs can
set `require_static_crt=True` or supply their own `allow_import` policy to
`windows.inspect_pe`.

Drivers that inspect several times during one product's acceptance can open
`windows.pe_inspector` with the selected environment and target. It compiles the
inspector on the first request and checks its source and executable bytes before
and after every scan. Use `inspect_c_header` on that inspector to verify a DLL
against its declared headers. It returns a `PEContract` containing the inspection
and ABI versions. Use `windows.inspect_pe` when the caller already has explicit
export names.

Windows builds use a shared `FfiProduct` and `windows.build_library` for native
MSVC compilation. Native selection verifies that the developer shell puts
the chosen toolchain's `cl.exe` and `link.exe` first on its search path and that
their PE machine matches the worker architecture. Cross-target selection also
checks the first target libraries. An application can use the standalone
`sdk_tooling/windows_msvc.py` module from a pinned tooling revision. Its
resource-compiler option also verifies the target libraries and `rc.exe` for
native builds. Multi-library SDKs select separate
`output_root` paths under their `.native-build` directory. The lock remains per checkout. SDK callbacks
supply source-policy fingerprints, portable PE/import inspection and extra package
layout. Shared code checks compiler pins, static CRT flags, source/dependency drift,
owned output membership and transactional publication. It inspects the staged DLL
after arranging the package and matches the DLL and import library to the build
outputs before running the ABI probe. The PE inspector parses the C headers and
supplies the version macros to the single runtime ABI probe. Acceptance checks
the installed bytes and receipt against that publication before and after its
fixtures, reusing the same PE inspection. `native-build.json` records the
backend. Windows runtime acceptance
is a separate check. `verify_artifact` rechecks retained bytes, source/tool
policy and DLL metadata. Pass `inspect` for SDK-specific import rules and
`environment` for dependency-source verification.
SDKs still own native input/rendering fixtures. See
[recover previous artifacts](#recover-previous-artifacts) if rollback fails.

Single-library SDKs can use `sdk-tooling windows accept` to build an x64 DLL
with native MSVC, check the Rust workspace, and run independent C callers
against the staged headers, DLL and import library. The same command works in
the local checkout and in the hosted Windows distribution plan.

```toml
[checks.windows]
c_fixtures = ["crates/ffi/tests/c/abi.c"]
c_standard = "c11"

[distribution.windows]
commands = [
  ["rustup", "install", "--no-self-update"],
  ["sdk-tooling", "windows", "accept"],
]
```

Omit `c_fixtures` to use `[checks.bindings].abi_fixture`. The C standard defaults
to `c17`. Set `minimum_windows_build` when the SDK's fixture requires a newer
Windows API.

SDK-owned drivers can call `windows_delivery.accept_x64` to supply additional
options, such as `/MT` for a packaged fixture. Run a custom driver with
`sdk-tooling windows SCRIPT [ARGS ...]`.
`additional_c_fixtures` selects more C callers, each run in its own working
directory. `c_arguments` can supply arguments derived from each source file
and its working directory. `configure_environment` can select SDK-specific
build options after MSVC detection. `validate_dependencies` can verify locked
dependency sources in that environment after Cargo fetch and before building.

For a workspace with several native libraries, pass `X64Acceptance` selections
to `windows_delivery.accept_x64_batch`. The batch selects MSVC, fetches locked
dependencies, generates headers and initializes its native helpers once. Each
product retains its own C callers, SDK fixture, minimum Windows build, PE import
policy (`allow_import`) and acceptance receipt. The batch requires a static
CRT for each product. A product builds under
`.native-build/windows/<product>/win-x64` and exports under
`sdk-windows/<product>/win-x64` in the evidence directory. Drivers can supply
`source_inputs` for the source inventory and `stage_extra` to arrange published
headers and notices. An individual `accept_x64` call also accepts a declared
`product` and a custom `inspect` callback.
When the package has an `include/` directory, C callers use those headers after
verifying the bytes against the source hashes.

A callback can run desktop checks with a timeout and return extra receipt
fields. The helper verifies the inputs and artifact bytes around those checks.
A named receipt enables evidence export. SDKs can select build-only mode or
run the workspace checks in a separate step.

Custom x64 drivers can use `windows_delivery.locked_fetch_args` to select locked
dependencies, `stage_verified_library` to stage the DLL and MSVC import library,
and `export_native` to copy the verified inventory to an evidence directory.

Run `sdk-tooling windows-rust` from a clean SDK checkout or an exact source
capture on an owned Windows worker. The `[checks.windows_rust]` declaration in
`sdk-tooling.toml` gives the receipt `name`, Cargo `check` and `build` argument
arrays, and executable paths relative to Cargo's x64 target directory. The
gate fetches the locked graph and runs offline Clippy and tests. It builds
the selected fixtures in a fresh target directory and verifies their x64 binaries.

The gate stages a single executable in a directory of its own and runs it
without arguments. Set `static_crt = true` to add the static CRT flag to the
fixture build. Set `packaged_desktop = true` when the executable also implements
an MSIX lifecycle check. `--packaged-desktop` runs the same executable with
`--verify-msix` in a separate working directory with a 180-second timeout. This
requires a disposable GitHub-hosted Windows runner. The fixture owns installation,
verification and removal. The receipt records `fixtureExecutables` and, when
MSIX is declared, whether `packagedDesktop` ran.

Declare `controller` and `target` in the same build directory to run the controller
with the target executable as its argument. Set `desktop_report = true` when the
owned desktop is optional. In that mode, pass `--desktop` on an owned graphical
worker to run the controller with
the target executable and an evidence directory. The controller writes
`desktop/result.json` in the receipt directory. The gate requires
`"status": "passed"` and records the result and its SHA-256. With the optional
fixture skipped, the receipt records `desktopFixture` as null. Set
`allow_hosted_desktop = false` when `--desktop` requires an owned worker outside
GitHub Actions.

Declare `desktop_probes` when executables run independently. Map each relative
executable path to its literal arguments in execution order. Use the same build
directory for every path. The gate builds and runs these probes only with
`--desktop` on an owned interactive worker outside GitHub Actions. It records
the completed probe names and verified executable hashes.

Set `rust_consumer = true` to run an independent x64 Rust consumer at the
accepted revision. The gate retains its evidence and records the hashes under
`rustConsumer`. An owner can pass `--workspace-only` when checking a source
capture with its workspace fingerprint outside GitHub Actions. That mode
skips the independent consumer and retains the workspace and selected fixture
checks. Source captures in this mode of acceptance require the fingerprint.

Set `detached_source = true` to build from a shallow checkout of the exact clean
local SDK revision, then stage the checked executables in a clean directory. The
gate rechecks both checkouts before publishing. `git_dependencies` lists
packages declared in Cargo's `workspace.dependencies`. After the locked fetch,
the gate verifies their resolved x64 checkouts against the manifest and lockfile
and records the verified revisions under `gitSources`.

Set `input_packages` to record the workspace lockfile, manifest and toolchain
file, plus files under the selected input directories, excluding Cargo `target`
directories. `acceptance` records SDK-defined check descriptions.
`disable_incremental = true` sets `CARGO_INCREMENTAL=0`. The gate rechecks source,
support inputs and fixture hashes before publishing the named receipt.

Custom Rust drivers that need a separate staged checkout can use
`windows_rust_acceptance.RustAcceptance` directly. Its Cargo and fixture
methods accept an explicit `cwd`. Use `fixture_executable` and
`FixtureInventory` to validate and bind the built executables. Call
`verify_source` and `FixtureInventory.verify_unchanged` before publishing.

Run the [isolated CLI at the producer revision](../README.md#use-a-pinned-revision)
declared in the SDK's `sdk-tooling.toml` on each build host.

Windows receipts use schema 2; macOS framework receipts use schema 3.

For a local x64 build on Windows 11 ARM64, install ARM64 Python, the SDK-pinned
ARM64 Rust toolchain with the `x86_64-pc-windows-msvc` target, Visual Studio C++
components for both ARM64 and x64, and the Windows SDK. The SDK's Windows driver
builds x64 binaries and runs x64 native fixtures under emulation.

Select ARM64-hosted MSVC for the x64 target with
`windows.native_msvc_environment("arm64", target_architecture="x64")`.
The helper selects the matching Visual Studio components and checks that
the compiler and linker are ARM64 executables from `HostARM64/x64`. It verifies
the first VC and Windows SDK libraries on `LIB` against the selected x64
directories and sets the target-specific Cargo linker and C compiler paths.
Pass the resulting environment and
tools to `windows.build_library(..., architecture="x64", native_host="arm64")`.
The builder rechecks the selected ARM64 host and its x64 MSVC environment,
requires the pinned ARM64 Rust compiler and installed x64 standard library, and
records their host and target triples in `toolchain`. Runtime acceptance remains
the SDK's responsibility. SDK entry points use the host architecture by default.

For hosted Windows checks, the SDK's tooling loader verifies the pinned checkout
and calls `hosted_windows` with the SDK's acceptance command. The launcher gives
the command the verified tooling checkout and revision and an evidence directory
under `RUNNER_TEMP`. The workflow selects Python and Rust, and the SDK's command
verifies the architecture and artifacts.

Local Windows runs can use the same distribution plan without `RUNNER_TEMP`.
The launcher disposes of its temporary outputs after the check.
An existing VM Runner job can retain evidence in its `VM_RUNNER_ARTIFACTS_DIR`.

The launcher makes the pinned cbindgen available on `PATH` for SDKs that
generate C headers. The acceptance driver prepares its headers with its chosen
target environment before building or checking the native artifacts.

### Recover previous artifacts

An XCFramework build replaces only the selected bundle and its build receipt.
Other products under `Artifacts` remain in place. An unsuccessful replacement
restores the previous accepted outputs. If rollback also fails, the error
identifies a retained rollback directory beside the destination. The build's
temporary staging cleanup preserves that directory.

Stop publishers for the affected output and resolve the reported filesystem
error. Recover the framework bundle or Windows native output directory with its
matching build receipt. Verify the recovered outputs against the SDK revision
that produced them and remove the rollback directory.

## Consumer verification

Declare each SDK's fixture inputs in `[checks]` in `sdk-tooling.toml`. Run SDK-owned scripts
with `sdk-tooling python SCRIPT` or modules with `sdk-tooling python -m MODULE`.

### Contributor workflows

The shared source workflow runs [local documentation link checks](../.github/workflows/check-docs.yml)
alongside source checks on pushes and pull requests. For native SDKs, the
source runner checks Markdown formatting in `check-bindings`. A manual run
uses its selected platform checks.
Use a distinct concurrency group for each push so each pushed revision completes
its checks. Pull request runs can supersede each other.

Hosts can pin `sdk-quality` as a Git dependency and call `sdk_quality::run`
from their development command. The Rust policy selects the tool resolver,
workflow linter, and the repository's data include rules.

Run the relevant checks locally while iterating. For shared changes, verify the
affected SDKs with the updated Tooling checkout before pushing the related
commits together. Use distribution checks for changes to package contents,
packaging or installation.

The [shared source workflow](#shared-source-workflow) calls the
[macOS source and binding checks](../.github/workflows/check-swift.yml) and the
[Windows x64 check step](../.github/actions/test-rust-windows/action.yml).

### C ABI checks

On macOS, use `sdk-tooling check-binding c` to compile and execute the fixture
named by `[checks.bindings].abi_fixture`. The default framework comes from
`[checks.rust_c.c].framework`. Pass `--library` to check another accepted library.
Clang defaults to C11. Set `[checks.bindings].macos_c_standard = "c17"` for a
fixture that requires C17. Set `macos_address_sanitizer = true` in the same table
to compile and run the fixture with AddressSanitizer.

SDKs with fixtures for each native product can run `sdk-tooling check-binding c --xcframework`
after `sdk-tooling xcframework --ensure`. For each `[[native.artifacts]]` entry,
Clang syntax-checks `tests/c/layout.c` with C11 and warnings as errors. It then
compiles and runs `tests/c/ownership.c` with AddressSanitizer against that
product's universal macOS framework. Both fixture paths are relative to the
product's `ffi` directory. The command uses `Artifacts` in the SDK checkout by
default. Set `ARTIFACTS` to use a different artifact directory.

After `sdk-tooling c-headers generate`, run `sdk-tooling check-binding c --windows-layout`
to syntax-check each product's `tests/c/layout.c` with host Clang for the
freestanding `x86_64-pc-windows-msvc` target. The command skips the checks when
Clang is unavailable.

On Windows, run `sdk-tooling windows accept` or the SDK's declared Windows
fixture. The x64 acceptance gate uses verified MSVC tools and runs C fixtures
with the receipt-verified DLL, import library and headers. ARM64 hosts execute
these x64 fixtures under emulation. The SDK selects its fixtures and acceptance
policy.
Native x64 delivery clears the inherited Cargo runner for the x64 MSVC target
before applying SDK-specific build options, so a launcher runner is not used
for the hosted or local Windows checks.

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
packages, framework and header. The Rust fixture owns `fixtures/consumers/rust/src/`.
Tooling creates the independent Cargo workspace and appends its dependency table.
Fixtures with custom features, binary targets, or package metadata can supply an
optional `Cargo.toml.in` in the same directory. It declares the fixture package
and its workspace, features and targets. Remove dependency tables and revision
tokens from existing templates when adopting this version of SDK Tooling.
The C fixture owns `fixtures/consumers/c/main.c`. Both receive an absolute empty
directory for runtime data unless the C caller supplies fixture-specific arguments.
Their code owns the public API assertions.

The producer must be a clean committed SDK tree, including no untracked files.
`--revision` defaults to that HEAD; an explicit revision must equal HEAD.

With mise-managed tools, start producer verification from the SDK root. Use the
SDK's `mise run check-distribution` task or run the pinned `rust-c-consumers`
command in the mise environment. This keeps the selected Rust tools on `PATH`
when the check enters the external Cargo client's directory. Installing or
using the SDK does not require this check or mise.

#### Git and registry Rust packages

The Rust gate makes a complete local mirror of the exact committed SDK, resolves
the ordinary Git dependency through a job-private file rewrite and checks its
revision in both a fresh consumer lock and Cargo metadata. Public registry
resolution may use the network; execution is locked and offline. A shallow
checkout requires a complete explicit `--git-source` repository or bundle.
An SDK that uses additional Git packages lists their names in
`rust_git_dependencies` and pins their canonical URLs and full revisions in
the Cargo workspace. Tooling uses those pins in the fixture manifest.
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

Use `--git-dependencies-from-lock` after fetching the producer's locked dependencies
to find their Git checkouts in the current Cargo cache. Tooling verifies the locked
package identities and checkout revisions offline before building the independent
fixture with a fresh Cargo home. Explicit source arguments and VM Runner's captured
mirrors take precedence.

An SDK that retains a notice directory from one of those same Git packages can
declare `rust_inherited_notice = {package = "support-crate", directory = "ThirdParty/Example"}`
under `[checks.rust_c]`. The Rust gate checks the retained files against the same
directory in the dependency's verified Git mirror. Both sides must contain the
same tree with a nonempty `LICENSE`.

On Windows, if the consumer reports a long checkout path, use short writable
`TEMP` and `TMP` paths. The verifier creates its own Cargo home in temporary
storage. A separate `cargo fetch` uses `CARGO_HOME`, which may also need a short
writable path.

The fresh, file-only Git configuration contains the declared mirrors. The lock
and metadata accept Git packages only from the exact declared SDK revisions,
including workspace crates from those revisions.

The Rust consumer compiles the package identity verifier from the selected
tooling checkout with the pinned Rust compiler before creating the fresh Cargo
home. The verifier uses the Rust standard library to generate the dependency
table, check resolved identities and confirm package manifests are inside the
client or its cache. On Windows it selects the executable reported by Cargo and
checks its path and PE machine against the selected target. The launcher runs
the verified executable and retains the client's lock and metadata. The SDK
fixture owns its API and feature assertions.

For a client that needs one public registry library, declare its exact version
and explicit features through `rust_registry_dependencies`. Cargo's lock and
metadata must record the selected version from crates.io. This uses the same
fresh client cache, initial fetch and locked offline execution as the other Rust
fixtures.

Omit the C framework and header for a Rust-only check. Use
`[checks.rust_c.rust_modes.<name>]` to declare each fixture feature selection.
Set `features` to the enabled fixture features (empty by default) and `packages`
to the exact subset of `rust_packages` expected in the normal dependency graph.
Declare additional `required_packages` or `excluded_packages` by name and
`required_features` or `excluded_features` as tables of package names to feature
lists. `rust_excluded_package_affixes` in `[checks.rust_c]` applies to all modes.
Each entry excludes any package matching both its `prefix` and `suffix`.

The gate prepares one mirror, cache and lockfile, then verifies and runs each
mode with locked offline Cargo commands and `--no-default-features`. The Rust
verifier walks normal dependencies for the selected target and checks declarations
against the active graph. Optional packages remain pinned in the common lockfile.
With `--evidence`, the gate retains metadata, normal dependency names and runtime
output separately for each mode.

On a native Windows worker, pass `--windows-architecture arm64` or
`--windows-architecture x64` to the SDK's installed consumer command to run the
same external Cargo fixture. This selects only the Rust consumer by default.
Prepare native Python, the SDK-pinned native Rust compiler, and Visual Studio
C++ tools with the Windows SDK. On Windows ARM64, `--windows-architecture x64`
uses ARM64-hosted MSVC and the pinned x64 Rust standard library. Cargo resolves
metadata for x64 and produces the fixture executable. The Rust verifier selects
the root package's `default-run` target or its sole binary and identifies the
unique matching Cargo build artifact. It checks the executable's path and PE
machine before the launcher runs it. The report records the Rust host and target
triples and adds the execution mode after the fixture passes.

#### Copied macOS C framework

Prepare the SDK's declared XCFramework before running the macOS C gate. The gate
verifies the selected product's generated receipt and declarations, then checks
the copied framework's bytes, Mach-O slices, signature and ABI. It compiles at
the minimum macOS version recorded in the framework and receipt. The Rust
inspector resolves the Clang dependency trace, requires the copied header and
rejects unavailable dependencies or paths within the producer checkout. The
installed payload must stay intact through compilation and execution.
SDKs can select a tracked C source with `c_fixture` and the selected product's
generated JSON receipt under `Artifacts` with `c_receipt`. These paths are
relative to the SDK.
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
