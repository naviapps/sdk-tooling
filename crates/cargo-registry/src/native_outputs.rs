use crate::{Result, hash_file, is_link, regular_file_matches};
use serde::Serialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    path::Path,
};

#[derive(Default, Serialize)]
pub struct NativeOutputs {
    pub(crate) files: BTreeMap<String, String>,
    pub(crate) links: BTreeSet<String>,
}

/// Inventory native files while leaving the caller to preserve its literal link spelling.
pub fn native_output_inventory(directory: &Path) -> Result<NativeOutputs> {
    let metadata = directory.symlink_metadata()?;
    if !metadata.is_dir() || is_link(&metadata) {
        return Err("Expected an ordinary native output directory".into());
    }
    let mut inventory = NativeOutputs::default();
    collect(&directory.canonicalize()?, "", &mut inventory)?;
    Ok(inventory)
}

fn collect(directory: &Path, prefix: &str, inventory: &mut NativeOutputs) -> Result<()> {
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_str().ok_or("Expected a UTF-8 native output name")?;
        let path = entry.path();
        let relative = format!("{prefix}{name}");
        let metadata = path.symlink_metadata()?;
        if metadata.is_symlink() {
            inventory.links.insert(relative);
        } else if is_link(&metadata) {
            return Err("Unexpected reparse point in native outputs".into());
        } else if metadata.is_dir() {
            collect(&path, &format!("{relative}/"), inventory)?;
        } else if metadata.is_file() && regular_file_matches(&path, &path)? {
            let digest = hex::encode(hash_file(File::open(&path)?)?.1);
            inventory.files.insert(relative, digest);
        } else {
            return Err("Expected an ordinary native output file".into());
        }
    }
    Ok(())
}
