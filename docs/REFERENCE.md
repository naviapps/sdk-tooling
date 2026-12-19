# SDK tooling reference

[Developer setup](../README.md#developer-bootstrap).

## Quality checks

Run `sdk-tooling quality check` in the SDK root with the repository's pinned
mise tools. Use `quality format` to format owned sources and
`--language data` to select Markdown, JSON, TOML, YAML and workflow checks.
Rust formatting belongs to rustfmt, dependency checks to Cargo Machete, and
runtime verification to the SDK's own Clippy and workspace tests. When the
current source-check task already checks Rust formatting, use
`quality check --skip-rust-format` to run the remaining checks.

The Rust quality driver selects tracked and unignored source files, rejects
linked inputs and skips generated output, vendored files and original notices.
It supports shell checks with ShellCheck, workflow checks with Jactionlint,
structured data with dprint and optional Python and Swift source checks when
those languages and their tools are declared by the caller. The embedded
[dprint defaults](../.dprint.json) and [SwiftLint defaults](../.swiftlint.yml)
can be overridden by a checkout's own configuration.

### Source selection

A direct VM workspace without Git metadata can supply `VM_RUNNER_SOURCE_FILES`
and `VM_RUNNER_SOURCE_FILES_SHA256`. The ordinary file at the workspace root
contains UTF-8 JSON up to 16 MiB with shape
`{"version":1,"files":["sorted/relative/name.rs"]}`. The nonempty sorted,
unique POSIX list contains at most 100,000 captured tracked and unignored files.
Root aliases resolving to the same workspace are accepted. Missing files,
invalid metadata and hash mismatches fail explicitly. The digest authenticates
selection metadata. Each check reads the current selected file bytes, and new
files require a fresh capture. With both environment variables absent, the
normal Git selection applies.

## Shared source workflow

Pin [check-sdk.yml](../.github/workflows/check-sdk.yml) by a full SDK Tooling
commit. The SDK owns its triggers and `mise run check-source`. The reusable
workflow runs source checks on macOS 27 by default and x64 workspace tests on
Windows. Set `platform` to `all`, `macos` or `windows`; set `macos-versions`
to a JSON array containing `"26"` and/or `"27"` to request the supported
macOS runners. Pushes and pull requests also run documentation checks.

## Distribution CLI

Declare the exact Tooling commit, distribution commands and consumer checks
in `sdk-tooling.toml` at the SDK root. Example:

```toml
[tooling]
revision = "FULL_40_CHARACTER_COMMIT_SHA"

[distribution.macos]
commands = [
  ["cargo", "fetch", "--locked"],
  ["cargo", "test", "--workspace", "--locked", "--offline"],
  ["sdk-tooling", "rust-consumers"],
]
```

`distribution plan` prints the validated plan. `distribution check` runs the
current host's commands in order, stops on failure and removes its temporary
workspace. Each command is a literal argv array. `{temp}` expands to that
workspace, and `sdk-tooling` runs the same native executable. The remaining
commands are resolved on the caller's PATH. Use `--platform` to require a
particular host and `--root` to select the SDK checkout.

Install the CLI with `cargo install --locked --git` and its exact revision, or
use the SDK's pinned mise task. It is self-contained and can run without the
Tooling source checkout. Fetch the SDK's locked dependencies before checks
that use `--offline`.

## Hosted distribution

The [distribution workflow](../.github/workflows/check-sdk-distribution.yml)
accepts a repository name and its full commit SHA on `main`, or a batch of up
to 64 unique SDK revisions. One planner admits each exact clean checkout,
reads its producer pin, and dispatches the declared platforms as independent
jobs. A worker builds the locked native CLI from that producer revision and
verifies that it reads the same plan before running it. When the producer pin
equals the dispatcher revision, both use the same checkout and Cargo build
directory. The dispatcher removes credentials and unrelated Git and VM settings
from child environments.

```sh
gh workflow run check-sdk-distribution.yml --repo naviapps/sdk-tooling \
  --field sdk=configuration-storage --field "revision=$(git rev-parse HEAD)"
```

For a batch, set only the `requests` input to a JSON array with `sdk` and
`revision` for every requested SDK. Each revision must be a full lowercase
commit SHA on that SDK's `main` branch. The run reports every SDK and platform.

```sh
gh workflow run check-sdk-distribution.yml --repo naviapps/sdk-tooling \
  --field 'requests=[
    {"sdk":"configuration-storage","revision":"CONFIGURATION_STORAGE_FULL_SHA"},
    {"sdk":"preset-documents","revision":"PRESET_DOCUMENTS_FULL_SHA"}
  ]'
```

Windows jobs upload `RUNNER_TEMP/sdk-acceptance` when present. Desktop checks
need an explicitly authorized interactive worker unless the selected fixture
permits hosted execution. For a local distribution check, run the SDK's pinned
native CLI on the selected host.

## Native artifacts and provenance

Applications own their native product, ABI, build selection, receipts and
publication. A caller can pin the Rust crates directly. The
[native source catalog](../resources/native-sources.json) identifies the small
set of exact source and provenance inputs used by application receipts. Bundle
sources from a reviewed immutable Git revision when the product needs replayable
artifact verification. Use Cargo dependencies for normal linked Rust code.

### macOS assembly and inspection

The [`sdk-macos-inspector`](../crates/macos-inspector/Cargo.toml) library exposes
`assemble_xcframework` and `inspect_signed_framework`. Assembly uses the
application's verified arm64 and x86_64 dylibs and typed `FrameworkMembers`
containing named header, module map, plist and notice bytes. It creates a versioned framework,
combines and strips the slices, signs it ad hoc and packages it with Xcode. Pass
the explicit child process environment. Signed-framework inspection verifies
both slice's deployment version, install name, C exports and expected ABI
before checking the bundle signature. The product retains its own input and
artifact inventory and verifies that the staged and published bytes agree.

The `cargo-build-receipt` catalog role supplies the Cargo compiler-artifact
verifier source. Keep the exact selected Cargo graph, compiler identity and
build flags in the product receipt. The `sdk-cargo-consumer-identity` crate
parses Cargo messages with `completed_artifacts`, recording typed `Unit`
values with `record` from the expected `BuildPackage` identities. Its CLI
uses `record_request` and `verify_request`. Enable its `source-bytes` feature
to compare `RECEIPT_SOURCE` with the retained catalog input before linking
its implementation to a product-owned verifier.

### Generated C declarations

[`sdk-c-declarations`](../crates/c-declarations/Cargo.toml) exposes
`render_declarations` with `Product`, the root, an optional explicit cbindgen
path and the selected environment. A product declares its Cargo package, FFI
crate path, module, C symbol prefix and umbrella-header policy. Tooling resolves
and checks the pinned generator, then returns the UTF-8 header and module map.
The generator CLI accepts caller-acquired locked metadata through `--metadata`,
which lets Tooling control the subprocess environment and reuse one metadata
result across products.
The standalone Rust CLI also accepts a `render` JSON request or a `stage` array
for publication as a batch. Preserve exact generated ABI semantics and regenerate
headers from Rust when changing the ABI.

### Sparkle release verification

The [`sparkle-release`](../crates/sparkle-release/Cargo.toml) library verifies
Sparkle appcasts, candidate build numbers, SHA-256 manifests and Ed25519 artifact
signatures. It originated in the [Homebrew tap](https://github.com/naviapps/homebrew-tap)
and retains its [original license](../crates/sparkle-release/LICENSE). Release
consumers pin the crate by full Git revision and supply the expected version,
artifact URL, checksums and trusted public key. Hosts own publication, credential
handling and release authorization.

### Upstream notices

[`sdk-cargo-registry`](../crates/cargo-registry/Cargo.toml) verifies selected locked
Cargo archive checksums, unpacked sources and the original notice files. Call
`verify` with the lockfile bytes and selected Cargo metadata identities, or
`verify_with_notice_scope` using `NoticeScope::IncludeNested` for nested vendor
notices. `verify_with_retained_notices` verifies separately retained originals.
The library's `consumer-checks` feature enables independent Git consumer and
Windows acceptance checks. The `sdk-tooling` CLI enables this feature. Notice
verification requires neither the feature nor its MSVC inspection dependencies.
The `acquire_locked_graph` API acquires default-feature normal and build
dependency graphs from locked offline Cargo metadata with a caller-selected
environment. It returns typed package identities, paths and target features.
`select_locked_graph_from_metadata` admits equivalent existing metadata against
the same lock snapshot. The native `registry-notices` command verifies registry
archives for the selected graph using repeated `--package` and `--target`
arguments.

When an exact crate archive omits an upstream license body, retain the original
from its declared Git commit or a separately pinned authoritative source.
Record its provenance in the SDK documentation. Place the original files in
`RegistryUpstream/` within the product notice directory and add
`registry-upstream-notices.json`:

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

Remove stale rows and unreferenced files when the selected dependency graph
changes. A crate with an archived notice uses that notice. Native products
can also use the verified Git source and compiler remap inputs returned by the
Rust registry library, and must recheck those inputs before publication.

The [Rust runtime snapshots](../resources/rust-notices/) retain the original
release licenses and provenance. [`sdk-rust-runtime`](../crates/rust-runtime/Cargo.toml)
verifies the selected release's compiler report, sysroot and
`COPYRIGHT-library.html`. A product's retained `ThirdParty/Rust` directory
must contain a complete valid snapshot. If absent, Tooling selects a bundled
release using `rust-toolchain.toml`. A release outside the bundled catalog
requires an explicitly verified source tree or release archive:

```sh
cargo run --locked --manifest-path /path/to/sdk-tooling/crates/rust-runtime/Cargo.toml -- \
  retain ThirdParty /absolute/path/to/verified-rust-source
```

Keep `version`, `git-commit-hash`, `COPYRIGHT`, `LICENSE-APACHE`, `LICENSE-MIT`
and `COPYRIGHT-library.html` in the prepared source directory. The last file
comes from the compiler archive's `rustc/share/doc/rust` directory. Verify
its archive checksum before use. The tool publishes provenance after the
originals and accepts the same verified bytes on retry. `read_retained_in`,
`read_bundled_manifest` and `verify_library_notice` support offline replay.

### Windows builds and inspection

[`sdk-windows-pe`](../crates/windows-pe/Cargo.toml) reads PE machine and DLL export
and import metadata without loading the file. The optional `msvc` feature
selects a native Windows host, discovers Visual Studio, checks the host and
target linker/compiler, verifies selected libraries and sets Cargo's linker
and optional compiler flags. Owned Windows ARM64 workers need the native Rust
compiler, both ARM64 and x64 Visual Studio C++ components and the x64 Rust
target; x64 product fixtures can run under Windows emulation on ARM64.

`windows-rust` accepts SDK policy from `[checks.windows_rust]` and runs the
locked fetch, offline Clippy/tests and fixture builds with verified x64 MSVC.
Within one acceptance, checks and fixture builds share a fresh Cargo target
directory when build settings match. Fixture executables must come from the
explicit build, and static CRT or differently configured builds remain isolated.
Declare `name`, Cargo `check` and `build` argument arrays, and one of:

- `executable` for a single owned program, optionally `packaged_desktop = true`
  for `--packaged-desktop` MSIX verification on a disposable hosted worker.
- `controller` and `target` in one directory, optionally `desktop_report = true`
  for `--desktop` to run the controller and require `desktop/result.json`
  with `status = passed`.
- `desktop_probes` mapping relative executable paths in one build directory to
  literal argv arrays. These run in declaration order with `--desktop` only
  on an owned interactive worker outside GitHub Actions.

Optional `static_crt`, `disable_incremental`, `detached_source`,
`allow_hosted_desktop`, `rust_consumer`, `input_packages`, `git_dependencies`
and `acceptance` control the selected build and receipt. A detached source uses
a shallow clean checkout of the exact committed SDK. `git_dependencies`
selects workspace pins verified against locked Cargo metadata.
`rust_consumer = true` runs the independent x64 consumer; `--workspace-only`
permits skipping it only for an owned captured source with its fingerprint
outside hosted Actions. The native checker records the linked Tooling executable
hash, source and fixture hashes, checked architecture and receipts. It rechecks
those inputs before evidence publication.

Evidence is written under `RUNNER_TEMP/sdk-acceptance`, the controller-selected
`VM_RUNNER_ARTIFACTS_DIR` or the SDK's `.native-build` directory. Each attempt
gets its own directory.

## Consumer verification

### Installed Rust consumers

`rust-consumers` creates an independent Git consumer from a clean committed
SDK and runs its public API fixture in `fixtures/consumers/rust/src/`.
The SDK declares canonical `git_url` and `rust_packages` in `[checks.rust_consumers]`.
An optional `Cargo.toml.in` provides fixture package, workspace, features and
binary targets; Tooling supplies the dependency table. The fixture receives an
absolute empty runtime-data directory. `--revision` defaults to clean HEAD and
must match it if specified.

Use the SDK's pinned mise task to keep the correct Rust tools on PATH. On a
native Windows worker use `--windows-architecture arm64` or `x64`; Tooling
checks the Rust compiler and target stdlib, then selects the correct native
MSVC tools and matches the Cargo build messages and PE executable machine.
The SDK fixture owns its API and behavior assertions.

#### Git and registry Rust packages

The native consumer prepares complete local Git mirrors for the exact producer
and its selected `rust_git_dependencies` from Cargo workspace pins. Use
`--git-source PATH`, repeated `--git-dependency-source HTTPS_URL=PATH`,
`--git-dependencies-from-lock` after fetching locked dependencies, or the VM
Runner's delivered exact local mirrors. It verifies the revision, tree, lockfile,
Cargo metadata and manifest paths from the job-private client and Cargo cache.
The client uses an isolated file-only Git rewrite and a fresh Cargo home.

Declare `rust_registry_dependencies` as a table of package names and feature
arrays. The verifier uses the exact version from the producer's Cargo.lock and
requires the crates.io source in the independent client's resolution. Add
`rust_inherited_notice = {package = "support-crate", directory = "ThirdParty/Example"}`
when the SDK retains notices from a selected Git dependency. Both trees must
match verified contents and include a nonempty LICENSE.

Declare modes under `[checks.rust_consumers.rust_modes.<name>]` with `features`, the
expected public `packages`, optional `required_packages`, `excluded_packages`,
`required_features` and `excluded_features`. `rust_excluded_package_affixes`
entries contain a prefix and suffix, excluding packages matching both.
Each mode uses the same mirror, cache and lock, with locked offline Cargo
commands and `--no-default-features`. The Rust verifier checks the selected
normal dependency graph and runs that mode's fixture.

#### Retained evidence

Choose a new `--evidence` path outside the SDK. The report, lock and metadata
sidecars refuse existing paths or links. The native consumer retains verified
metadata and lock before running the fixture, records each completed mode and
retains failure details even when a subsequent mode fails. Disposable client
files are removed. The SDK's native worker and distribution jobs provide the
platform-specific runtime evidence.
