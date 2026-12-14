//! Inspect compiler inputs and the native contract of a universal macOS framework library.

use std::{
    collections::BTreeSet,
    env,
    ffi::OsString,
    fs,
    io::{self, Read, Write},
    path::Path,
    process::ExitCode,
};

const ARM64: u32 = 0x0100_000c;
const X86_64: u32 = 0x0100_0007;
const MH_MAGIC_64: u32 = 0xfeed_facf;
const MH_DYLIB: u32 = 6;
const MH_NLIST_OUTOFSYNC_WITH_DYLDINFO: u32 = 0x0400_0000;
const PLATFORM_MACOS: u32 = 1;
const LC_SYMTAB: u32 = 0x2;
const LC_ID_DYLIB: u32 = 0xd;
const LC_VERSION_MIN_MACOSX: u32 = 0x24;
const LC_VERSION_MIN_IPHONEOS: u32 = 0x25;
const LC_VERSION_MIN_TVOS: u32 = 0x2f;
const LC_VERSION_MIN_WATCHOS: u32 = 0x30;
const LC_BUILD_VERSION: u32 = 0x32;
const N_STAB: u8 = 0xe0;
const N_TYPE: u8 = 0x0e;
const N_EXT: u8 = 1;

fn block(data: &[u8], start: usize, size: usize) -> Result<&[u8], &'static str> {
    let end = start.checked_add(size).ok_or("Mach-O range overflow")?;
    data.get(start..end).ok_or("Truncated Mach-O range")
}

fn word(data: &[u8], offset: usize) -> Result<u32, &'static str> {
    Ok(u32::from_le_bytes(
        block(data, offset, 4)?.try_into().unwrap(),
    ))
}

fn be_word(data: &[u8], offset: usize) -> Result<u32, &'static str> {
    Ok(u32::from_be_bytes(
        block(data, offset, 4)?.try_into().unwrap(),
    ))
}

fn be_wide(data: &[u8], offset: usize) -> Result<usize, &'static str> {
    usize::try_from(u64::from_be_bytes(
        block(data, offset, 8)?.try_into().unwrap(),
    ))
    .map_err(|_| "Mach-O range overflow")
}

fn terminated(data: &[u8], start: usize) -> Result<&[u8], &'static str> {
    let bytes = data
        .get(start..)
        .ok_or("Mach-O string offset outside its table")?;
    let end = bytes
        .iter()
        .position(|&byte| byte == 0)
        .ok_or("Unterminated Mach-O string")?;
    Ok(&bytes[..end])
}

fn architecture(cpu: u32, subtype: u32) -> Result<&'static str, &'static str> {
    match (cpu, subtype & 0x00ff_ffff) {
        (ARM64, 0) => Ok("arm64"),
        (X86_64, 3) => Ok("x86_64"),
        _ => Err("Expected exactly arm64 and x86_64 Mach-O slices"),
    }
}

struct Slice<'a> {
    name: &'static str,
    cpu: u32,
    subtype: u32,
    offset: usize,
    data: &'a [u8],
}

fn universal(data: &[u8]) -> Result<[Slice<'_>; 2], &'static str> {
    let entry_size = match be_word(data, 0)? {
        0xcafe_babe => 20,
        0xcafe_babf => 32,
        _ => return Err("Expected a universal Mach-O library"),
    };
    if be_word(data, 4)? != 2 {
        return Err("Expected exactly arm64 and x86_64 Mach-O slices");
    }
    let header_size = 8 + 2 * entry_size;
    let read_entry = |start| {
        let entry = block(data, start, entry_size)?;
        let cpu = be_word(entry, 0)?;
        let subtype = be_word(entry, 4)?;
        let name = architecture(cpu, subtype)?;
        let (offset, size, alignment) = if entry_size == 20 {
            (
                be_word(entry, 8)? as usize,
                be_word(entry, 12)? as usize,
                be_word(entry, 16)?,
            )
        } else {
            if be_word(entry, 28)? != 0 {
                return Err("Unexpected reserved field in universal Mach-O slice");
            }
            (be_wide(entry, 8)?, be_wide(entry, 16)?, be_word(entry, 24)?)
        };
        if offset < header_size || size < 32 || alignment > offset.trailing_zeros() {
            return Err("Invalid universal Mach-O slice range or alignment");
        }
        Ok(Slice {
            name,
            cpu,
            subtype,
            offset,
            data: block(data, offset, size)?,
        })
    };
    let first = read_entry(8)?;
    let second = read_entry(8 + entry_size)?;
    if first.cpu == second.cpu {
        return Err("Expected exactly arm64 and x86_64 Mach-O slices");
    }
    if first.offset < second.offset + second.data.len()
        && second.offset < first.offset + first.data.len()
    {
        return Err("Overlapping universal Mach-O slices");
    }
    Ok([first, second])
}

fn deployment_version(version: &str) -> Option<u32> {
    let (major, minor) = version.split_once('.')?;
    let (major, minor) = (major.parse::<u16>().ok()?, minor.parse::<u8>().ok()?);
    if format!("{major}.{minor}") != version {
        return None;
    }
    Some((u32::from(major) << 16) | (u32::from(minor) << 8))
}

fn export_names<'a>(
    data: &'a [u8],
    symtab: &[u8],
    commands_end: usize,
) -> Result<BTreeSet<&'a [u8]>, &'static str> {
    if symtab.len() != 24 {
        return Err("Invalid Mach-O symbol table command");
    }
    let symbols = word(symtab, 8)? as usize;
    let count = word(symtab, 12)? as usize;
    let strings = word(symtab, 16)? as usize;
    let size = word(symtab, 20)? as usize;
    let entries = block(
        data,
        symbols,
        count
            .checked_mul(16)
            .ok_or("Mach-O symbol table overflow")?,
    )?;
    let names = block(data, strings, size)?;
    if symbols < commands_end
        || strings < commands_end
        || (symbols < strings + size && strings < symbols + entries.len())
    {
        return Err("Overlapping Mach-O symbol, string or command ranges");
    }
    let mut exports = BTreeSet::new();
    for symbol in entries.as_chunks::<16>().0 {
        let kind = symbol[4];
        // Match defined external nlist entries: ignore local and STAB symbols
        // and undefined externals with no common allocation.
        if kind & N_STAB != 0
            || kind & N_EXT == 0
            || (kind & N_TYPE == 0 && symbol[8..].iter().all(|&byte| byte == 0))
        {
            continue;
        }
        let name = terminated(names, word(symbol, 0)? as usize)?;
        if name.is_empty() || !exports.insert(name) {
            return Err("Empty or duplicate Mach-O export");
        }
    }
    Ok(exports)
}

fn inspect_slice(
    slice: &Slice<'_>,
    minimum: u32,
    install_name: &[u8],
    expected: &BTreeSet<&[u8]>,
) -> Result<(), String> {
    let data = slice.data;
    if word(data, 0)? != MH_MAGIC_64
        || word(data, 4)? != slice.cpu
        || word(data, 8)? != slice.subtype
        || word(data, 12)? != MH_DYLIB
    {
        return Err("Expected a 64-bit Mach-O dylib matching its slice architecture".into());
    }
    // The symbol table alone is authoritative for SDK-built images. Reject an
    // image that directs symbol tools to supplement nlist with dyld data.
    if word(data, 24)? & MH_NLIST_OUTOFSYNC_WITH_DYLDINFO != 0 {
        return Err("Mach-O symbols are out of sync with dyld metadata".into());
    }
    let count = word(data, 16)?;
    let mut commands = block(data, 32, word(data, 20)? as usize)?;
    let commands_end = 32 + commands.len();
    let (mut platform, mut id, mut symbols) = (None, None, None);
    for _ in 0..count {
        let kind = word(commands, 0)?;
        let size = word(commands, 4)? as usize;
        if size < 8 || !size.is_multiple_of(8) {
            return Err("Invalid Mach-O load command size".into());
        }
        let (command, rest) = commands
            .split_at_checked(size)
            .ok_or("Truncated Mach-O load command")?;
        commands = rest;
        let field = match kind {
            LC_BUILD_VERSION => &mut platform,
            LC_ID_DYLIB => &mut id,
            LC_SYMTAB => &mut symbols,
            LC_VERSION_MIN_MACOSX
            | LC_VERSION_MIN_IPHONEOS
            | LC_VERSION_MIN_TVOS
            | LC_VERSION_MIN_WATCHOS => {
                return Err("Expected a single modern Mach-O build version command".into());
            }
            _ => continue,
        };
        if field.replace(command).is_some() {
            return Err("Duplicate Mach-O platform, install name or symbol table command".into());
        }
    }
    if !commands.is_empty() {
        return Err("Mach-O load command count differs from its size".into());
    }
    let platform = platform.ok_or("Missing Mach-O build version")?;
    let tool_count = word(platform, 20)? as usize;
    if (platform.len() - 24) / 8 != tool_count {
        return Err("Invalid Mach-O build version command size".into());
    }
    if word(platform, 8)? != PLATFORM_MACOS || word(platform, 12)? != minimum {
        return Err("Native platform/minimum OS differs from the required macOS version".into());
    }
    let id = id.ok_or("Missing Mach-O install name")?;
    let name_offset = word(id, 8)? as usize;
    if name_offset < 24 || terminated(id, name_offset)? != install_name {
        return Err("Native framework install name differs".into());
    }
    let actual = export_names(
        data,
        symbols.ok_or("Missing Mach-O symbol table")?,
        commands_end,
    )?;
    if &actual != expected {
        let differences: Vec<_> = actual
            .symmetric_difference(expected)
            .map(|symbol| String::from_utf8_lossy(symbol))
            .collect();
        return Err(format!(
            "Native exports differ from the C header: {differences:?}"
        ));
    }
    Ok(())
}

fn request(bytes: &[u8]) -> Result<BTreeSet<&[u8]>, &'static str> {
    let mut names = BTreeSet::new();
    let body = bytes
        .strip_suffix(&[0])
        .ok_or("Expected NUL-terminated Mach-O exports")?;
    for name in body.split(|&byte| byte == 0) {
        if name.is_empty() || !names.insert(name) {
            return Err("The framework requires distinct public exports");
        }
    }
    Ok(names)
}

fn inspect(
    image: &[u8],
    minimum: u32,
    install: &[u8],
    exports: &BTreeSet<&[u8]>,
) -> Result<(), String> {
    for slice in universal(image)? {
        inspect_slice(&slice, minimum, install, exports)
            .map_err(|error| format!("{}: {error}", slice.name))?;
    }
    Ok(())
}

fn inspect_library(arguments: &[OsString]) -> Result<(), String> {
    let [library, minimum, install] = arguments else {
        return Err("Usage: sdk-macos-inspector LIBRARY MINIMUM_MACOS INSTALL_NAME".into());
    };
    let minimum = minimum
        .to_str()
        .and_then(deployment_version)
        .ok_or("The minimum macOS version must have major.minor form")?;
    let mut bytes = Vec::new();
    io::stdin()
        .read_to_end(&mut bytes)
        .map_err(|error| error.to_string())?;
    let exports = request(&bytes)?;
    let image =
        fs::read(library).map_err(|error| format!("Cannot read Mach-O library: {error}"))?;
    inspect(&image, minimum, install.as_encoded_bytes(), &exports)
}

fn dependency_words(text: &str) -> Result<Vec<String>, &'static str> {
    // Rustc's Make rules use ASCII separators; Unicode whitespace can be part of a filename.
    let flattened = text.replace("\\\n", "");
    let first = flattened
        .lines()
        .find(|line| !line.is_empty() && !line.starts_with('#'))
        .unwrap_or_default();
    let (_, dependencies) = first
        .split_once(": ")
        .ok_or("Rust dependency information has no dependency rule")?;
    let mut words = Vec::new();
    let mut word = String::new();
    let mut characters = dependencies.chars().peekable();
    while let Some(character) = characters.next() {
        if character == '\\'
            && let Some(escaped @ (' ' | '\\' | '#' | '\t')) = characters.peek().copied()
        {
            word.push(escaped);
            characters.next();
        } else if matches!(character, ' ' | '\t') {
            if !word.is_empty() {
                words.push(word.replace("$$", "$"));
                word.clear();
            }
        } else {
            word.push(character);
        }
    }
    if !word.is_empty() {
        words.push(word.replace("$$", "$"));
    }
    if words.is_empty() {
        return Err("Rust dependency information contains no sources");
    }
    Ok(words)
}

fn read_rule(path: &Path) -> io::Result<String> {
    fs::read_to_string(path)
        .map(|text| text.replace("\r\n", "\n").replace('\r', "\n"))
        .map_err(|error| io::Error::new(error.kind(), format!("{}: {error}", path.display())))
}

fn write_sources(
    inputs: impl IntoIterator<Item = io::Result<String>>,
    mut output: impl Write,
) -> io::Result<ExitCode> {
    let mut words = Vec::new();
    for input in inputs {
        match dependency_words(&input?) {
            Ok(parsed) => words.extend(parsed),
            Err(message) => {
                eprintln!("{message}");
                return Ok(ExitCode::from(2));
            }
        }
    }
    output.write_all(words.join("\n").as_bytes())?;
    Ok(ExitCode::SUCCESS)
}

fn main() -> ExitCode {
    let arguments: Vec<_> = env::args_os().skip(1).collect();
    if let [mode, paths @ ..] = arguments.as_slice()
        && mode == "--dep-info"
    {
        return match write_sources(
            paths.iter().map(|path| read_rule(Path::new(path))),
            io::stdout(),
        ) {
            Ok(status) => status,
            Err(error) => {
                eprintln!("Error: {error:?}");
                ExitCode::FAILURE
            }
        };
    }
    match inspect_library(&arguments) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests;
