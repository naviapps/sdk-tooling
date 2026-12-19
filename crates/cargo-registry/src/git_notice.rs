use crate::{
    Result,
    git_build::{check_blob, inventory, tree_name, tree_records},
    git_checkout,
    workspace::input_file,
};
use std::{collections::BTreeSet, fs, path::Path};

/// Verify the producer's retained notice tree against the admitted upstream
/// commit. The upstream can be a bare Git mirror with a different HEAD.
pub fn verify_inherited_notice(
    root: &Path,
    revision: &str,
    upstream: &Path,
    upstream_revision: &str,
    directory: &str,
) -> Result<()> {
    let mismatch = "The inherited Git notice tree differs from the pinned dependency";
    let relative = Path::new(directory);
    if tree_name(relative)? != directory {
        return Err("Unsafe relative Git source path".into());
    }
    if !git_checkout::is_commit_id(upstream_revision) {
        return Err("Git dependency requires a full immutable commit SHA".into());
    }
    let notice = root.join(relative);
    if !notice.is_dir() {
        return Err("The inherited Git notice directory is missing".into());
    }
    let repository = git_checkout::checkout_root(&notice, revision)?;
    if repository.canonicalize()? != root.canonicalize()? {
        return Err(
            "The inherited Git notice directory must belong to the producer checkout".into(),
        );
    }
    git_checkout::check_clean(&repository)?;

    let listing = git_checkout::notice_tree(&repository, revision, directory)?;
    let entries = notice_entries(&listing, directory)?;
    let mut paths = BTreeSet::new();
    inventory(&repository, relative, &[".git"], &mut paths)?;
    let license = format!("{directory}/LICENSE");
    let mut license_present = false;
    let mut blobs = Vec::new();
    for &(metadata, name) in &entries {
        let path = Path::new(name);
        if tree_name(path)? != name {
            return Err("Unsafe relative Git source path".into());
        }
        let mut fields = metadata.split(' ');
        let [mode, kind, oid, extra] = std::array::from_fn(|_| fields.next());
        if kind == Some("tree") {
            continue;
        }
        let (Some("100644" | "100755"), Some("blob"), Some(oid), None) = (mode, kind, oid, extra)
        else {
            return Err("Selected Git source contains unsupported links or submodules".into());
        };
        let file = input_file(&repository, path, true)?
            .ok_or("Selected Git source must be a regular file")?;
        let bytes = fs::read(file)?;
        check_blob(&bytes, oid)?;
        paths.remove(name);
        license_present |= name == license && !bytes.is_empty();
        blobs.push((oid, bytes));
    }
    if !paths.is_empty() {
        return Err("Git source includes uncommitted build inputs".into());
    }
    if !license_present {
        return Err("The inherited Git notice directory requires a nonempty LICENSE".into());
    }

    let upstream_listing = git_checkout::notice_tree(upstream, upstream_revision, directory)?;
    if entries != notice_entries(&upstream_listing, directory)? {
        return Err(mismatch.into());
    }
    // Send object IDs so filenames never need to be escaped in the batch protocol.
    let mut input = Vec::new();
    for (oid, _) in &blobs {
        input.extend(oid.as_bytes());
        input.push(b'\n');
    }
    let output = git_checkout::cat_notice_blobs(upstream, input)?;
    if !matches_notice_batch(&output, &blobs) {
        return Err(mismatch.into());
    }
    Ok(())
}

fn notice_entries<'a>(tree: &'a [u8], directory: &str) -> Result<Vec<(&'a str, &'a str)>> {
    let prefix = format!("{directory}/");
    tree_records(tree)
        .filter(|entry| {
            entry.as_ref().map_or(true, |(_, name)| {
                *name == directory || name.starts_with(&prefix)
            })
        })
        .collect()
}

fn matches_notice_batch(mut output: &[u8], blobs: &[(&str, Vec<u8>)]) -> bool {
    for (oid, bytes) in blobs {
        let header = format!("{oid} blob {}\n", bytes.len());
        let Some(remaining) = output
            .strip_prefix(header.as_bytes())
            .and_then(|output| output.strip_prefix(bytes.as_slice()))
            .and_then(|output| output.strip_prefix(b"\n"))
        else {
            return false;
        };
        output = remaining;
    }
    output.is_empty()
}

#[cfg(test)]
mod tests {
    use super::matches_notice_batch;

    #[test]
    fn requires_exact_framing_and_no_extra_batch_bytes() {
        let blobs = [
            ("first", b"a\n\0\xff".to_vec()),
            ("second", b"b\r\n".to_vec()),
        ];
        let response = b"first blob 4\na\n\0\xff\nsecond blob 3\nb\r\n\n";
        assert!(matches_notice_batch(response, &blobs));
        assert!(!matches_notice_batch(
            &response[..response.len() - 1],
            &blobs
        ));
        assert!(!matches_notice_batch(
            &response.as_slice().repeat(2),
            &blobs
        ));
    }
}
