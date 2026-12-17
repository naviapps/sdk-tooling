//! Generate native C declarations from a repository's FFI crates.

mod output;
#[path = "../../pinned_tools.rs"]
mod pinned_tools;
mod render;

use clap::{Args, Parser, Subcommand};
use render::{Renderer, module_map};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

type Error = Box<dyn std::error::Error>;

#[derive(Parser)]
#[command(about = "Generate and check native C declarations")]
struct Arguments {
    #[command(subcommand)]
    command: Operation,
}

#[derive(Subcommand)]
enum Operation {
    /// Publish declarations for the products in the JSON input array.
    Stage {
        #[command(flatten)]
        context: Context,
        /// Compare the bundled declarations before publishing files.
        #[arg(long)]
        verify: bool,
    },
    /// Read one product from JSON and return the portable declarations as JSON.
    Render {
        #[command(flatten)]
        context: Context,
    },
}

#[derive(Args)]
struct Context {
    #[arg(long)]
    root: PathBuf,
    /// Use a caller-selected executable, or resolve the pinned cbindgen from PATH.
    #[arg(long)]
    cbindgen: Option<PathBuf>,
}

impl Context {
    fn executable(&self, root: &Path) -> Result<PathBuf, Error> {
        if let Some(executable) = &self.cbindgen {
            return Ok(std::path::absolute(executable)?);
        }
        let pins = pinned_tools::read_pins(root)?;
        pinned_tools::resolve(root, &pins, "cbindgen", "cargo:cbindgen")
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Product {
    ffi: String,
    package: String,
    module: String,
    prefix: String,
    umbrella: bool,
}

impl Product {
    fn validate(&self) -> Result<(), Error> {
        if self.ffi.split('/').any(|part| {
            matches!(part, "" | "." | "..")
                || part.contains(['\\', ':'])
                || part.chars().any(char::is_control)
        }) {
            return Err(format!("FFI crate must use an SDK-relative path: {}", self.ffi).into());
        }
        if !identifier(&self.module) || !identifier(&self.prefix) || self.prefix == "_" {
            return Err("A C module name and C symbol prefix are required".into());
        }
        if !self
            .package
            .as_bytes()
            .first()
            .is_some_and(|byte| byte.is_ascii_alphanumeric() || *byte == b'_')
            || !self
                .package
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
        {
            return Err(format!("Invalid Cargo package name: {}", self.package).into());
        }
        Ok(())
    }

    fn header_name(&self) -> String {
        format!(
            "{}.h",
            self.prefix.strip_suffix('_').unwrap_or(&self.prefix)
        )
    }

    fn portable(&self, root: &Path, renderer: &mut Renderer<'_>) -> Result<Declarations, Error> {
        let ffi = root.join(&self.ffi);
        let header = renderer.header(
            &ffi.join("cbindgen.toml"),
            &ffi.join("src/lib.rs"),
            &self.package,
        )?;
        Ok(Declarations {
            header: String::from_utf8(header)?,
            module_map: String::from_utf8(module_map(
                &self.module,
                &self.header_name(),
                self.umbrella,
            ))?,
        })
    }
}

#[derive(Serialize)]
struct Declarations {
    header: String,
    module_map: String,
}

/// Runs the standalone command-line tool.
pub fn run() -> ExitCode {
    match execute(Arguments::parse()) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("sdk-c-declarations: {error}");
            ExitCode::FAILURE
        }
    }
}

fn execute(arguments: Arguments) -> Result<(), Error> {
    match arguments.command {
        Operation::Stage { context, verify } => {
            let products = serde_json::from_reader(io::stdin().lock())?;
            stage(&context, products, verify)
        }
        Operation::Render { context } => {
            let product: Product = serde_json::from_reader(io::stdin().lock())?;
            product.validate()?;
            let root = context.root.canonicalize()?;
            let executable = context.executable(&root)?;
            let declarations = product.portable(&root, &mut Renderer::new(&root, &executable))?;
            let mut output = io::stdout().lock();
            serde_json::to_writer(&mut output, &declarations)?;
            output.write_all(b"\n")?;
            Ok(())
        }
    }
}

fn stage(context: &Context, products: Vec<Product>, verify: bool) -> Result<(), Error> {
    let root = context.root.canonicalize()?;
    let mut crates = BTreeSet::new();
    let mut modules = BTreeSet::new();
    for product in &products {
        product.validate()?;
        if !crates.insert(path_key(&product.ffi)) {
            return Err(format!(
                "C header generation requires distinct FFI crates: {}",
                product.ffi
            )
            .into());
        }
        if !modules.insert(path_key(&product.module)) {
            return Err(format!(
                "C header generation requires distinct modules: {}",
                product.module
            )
            .into());
        }
    }
    let executable = context.executable(&root)?;
    let mut renderer = Renderer::new(&root, &executable);
    let mut outputs = BTreeMap::new();
    let mut bundled = BTreeMap::new();
    for product in products {
        let ffi = root.join(&product.ffi);
        let header_name = product.header_name();
        let declarations = product.portable(&root, &mut renderer)?;
        let header = declarations.header.into_bytes();
        let module_map = declarations.module_map.into_bytes();
        if verify {
            let bundle = root
                .join("Artifacts")
                .join(format!("{}.xcframework", product.module))
                .join("macos-arm64_x86_64")
                .join(format!("{}.framework", product.module))
                .join("Versions/A");
            bundled.insert(bundle.join("Headers").join(&header_name), header.clone());
            bundled.insert(bundle.join("Modules/module.modulemap"), module_map.clone());
        }
        outputs.insert(ffi.join("include").join(header_name), header);
        outputs.insert(ffi.join("module.modulemap"), module_map);
        let windows_config = ffi.join("cbindgen-windows.toml");
        match windows_config.symlink_metadata() {
            Ok(_) => {
                let data = renderer.header(
                    &windows_config,
                    &ffi.join("src/windows.rs"),
                    &product.package,
                )?;
                outputs.insert(
                    ffi.join("include/windows")
                        .join(format!("{}windows.h", product.prefix)),
                    data,
                );
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
    }
    if verify {
        output::verify_bundled(&root, &bundled)?;
    }
    output::publish(&root, &outputs)
}

fn identifier(name: &str) -> bool {
    let mut bytes = name.bytes();
    bytes
        .next()
        .is_some_and(|byte| byte.is_ascii_alphabetic() || byte == b'_')
        && bytes.all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
}

fn path_key(name: &str) -> String {
    if cfg!(windows) {
        name.to_lowercase()
    } else {
        name.to_owned()
    }
}
