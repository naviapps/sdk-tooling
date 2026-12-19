//! Assemble macOS frameworks and inspect Mach-O images, C headers and compiler inputs.

use std::{
    collections::BTreeSet,
    env,
    ffi::{OsStr, OsString},
    fs,
    io::{self, Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
    process::{Command, ExitCode},
};

#[path = "../../c_header.rs"]
mod c_header;

use c_header::CHeader;

/// Source compiled for the `macos-inspector` role in the native tooling bundle.
#[cfg(feature = "source-bytes")]
pub const INSPECTOR_SOURCE: &[u8] = include_bytes!("lib.rs");

/// Source compiled for the `c-header` role in the native tooling bundle.
#[cfg(feature = "source-bytes")]
pub const C_HEADER_SOURCE: &[u8] = include_bytes!("../../c_header.rs");

const ARM64: u32 = 0x0100_000c;
const X86_64: u32 = 0x0100_0007;
const FAT32: u32 = 0xcafe_babe;
const FAT64: u32 = 0xcafe_babf;
const MH32: u32 = 0xfeed_face;
const MH64: u32 = 0xfeed_facf;
const MH_DYLIB: u32 = 6;
const MH_NLIST_OUTOFSYNC_WITH_DYLDINFO: u32 = 0x0400_0000;
const PLATFORM_MACOS: u32 = 1;
const LC_SYMTAB: u32 = 0x2;
const LC_LOAD_DYLIB: u32 = 0xc;
const LC_ID_DYLIB: u32 = 0xd;
const LC_LOAD_WEAK_DYLIB: u32 = 0x8000_0018;
const LC_REEXPORT_DYLIB: u32 = 0x8000_001f;
const LC_LAZY_LOAD_DYLIB: u32 = 0x20;
const LC_LOAD_UPWARD_DYLIB: u32 = 0x8000_0023;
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
    Order::Little.word(data, offset)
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

#[derive(Clone, Copy, PartialEq)]
enum Order {
    Big,
    Little,
}

impl Order {
    fn word(self, data: &[u8], offset: usize) -> Result<u32, &'static str> {
        let bytes = block(data, offset, 4)?.try_into().unwrap();
        Ok(match self {
            Self::Big => u32::from_be_bytes(bytes),
            Self::Little => u32::from_le_bytes(bytes),
        })
    }
}

type ReadResult<T> = Result<T, Box<dyn std::error::Error>>;

struct Slice {
    cpu: u32,
    subtype: u32,
    offset: u64,
    size: u64,
    reserved: u32,
}

fn universal(
    reader: &mut (impl Read + Seek),
    magic: u32,
    required_count: Option<u32>,
) -> ReadResult<Option<Vec<Slice>>> {
    let entry_size = match magic {
        FAT32 => 20,
        FAT64 => 32,
        _ if matches!(magic.swap_bytes(), FAT32 | FAT64) => {
            return Err("Invalid byte order for a universal Mach-O header".into());
        }
        _ => return Ok(None),
    };
    let mut count = [0; 4];
    reader.read_exact(&mut count)?;
    let count = u32::from_be_bytes(count);
    if required_count.is_some_and(|required| required != count) {
        return Err("Expected exactly arm64 and x86_64 Mach-O slices".into());
    }
    let table_end = 8 + u64::from(count) * entry_size as u64;
    let length = reader.seek(SeekFrom::End(0))?;
    if count == 0 || table_end > length {
        return Err("Invalid universal Mach-O slice table".into());
    }
    reader.seek(SeekFrom::Start(8))?;
    let mut architectures = BTreeSet::new();
    let mut slices = Vec::new();
    for _ in 0..count {
        let mut entry = [0; 32];
        reader.read_exact(&mut entry[..entry_size])?;
        let word = |offset| Order::Big.word(&entry, offset);
        let cpu = word(0)?;
        let subtype = word(4)?;
        let (offset, size, alignment, reserved) = if magic == FAT64 {
            (
                u64::from_be_bytes(entry[8..16].try_into().unwrap()),
                u64::from_be_bytes(entry[16..24].try_into().unwrap()),
                word(24)?,
                word(28)?,
            )
        } else {
            (u64::from(word(8)?), u64::from(word(12)?), word(16)?, 0)
        };
        if offset < table_end
            || size < 4
            || offset.checked_add(size).is_none_or(|end| end > length)
            || alignment > offset.trailing_zeros()
        {
            return Err("Invalid universal Mach-O slice range or alignment".into());
        }
        if !architectures.insert((cpu, subtype & 0x00ff_ffff)) {
            return Err("Duplicate universal Mach-O architecture".into());
        }
        slices.push(Slice {
            cpu,
            subtype,
            offset,
            size,
            reserved,
        });
    }
    slices.sort_unstable_by_key(|slice| slice.offset);
    if slices
        .windows(2)
        .any(|pair| pair[0].offset + pair[0].size > pair[1].offset)
    {
        return Err("Overlapping universal Mach-O slices".into());
    }
    Ok(Some(slices))
}

struct Header {
    order: Order,
    width: usize,
    cpu: u32,
    subtype: u32,
    kind: u32,
    count: u32,
    commands_size: usize,
    flags: u32,
}

fn thin_encoding(magic: u32) -> Option<(Order, usize)> {
    match magic {
        MH32 => Some((Order::Big, 4)),
        MH64 => Some((Order::Big, 8)),
        magic if magic == MH32.swap_bytes() => Some((Order::Little, 4)),
        magic if magic == MH64.swap_bytes() => Some((Order::Little, 8)),
        _ => None,
    }
}

impl Header {
    fn parse(data: &[u8]) -> Result<Self, &'static str> {
        let (order, width) = thin_encoding(Order::Big.word(data, 0)?)
            .ok_or("Expected a Mach-O image in every slice")?;
        block(data, 0, 24 + width)?;
        let word = |offset| order.word(data, offset);
        Ok(Self {
            order,
            width,
            cpu: word(4)?,
            subtype: word(8)?,
            kind: word(12)?,
            count: word(16)?,
            commands_size: word(20)? as usize,
            flags: word(24)?,
        })
    }

    fn size(&self) -> usize {
        24 + self.width
    }

    fn commands<'a>(
        &self,
        mut data: &'a [u8],
        mut visit: impl FnMut(u32, &'a [u8]) -> Result<(), &'static str>,
    ) -> Result<(), &'static str> {
        for _ in 0..self.count {
            let kind = self.order.word(data, 0)?;
            let size = self.order.word(data, 4)? as usize;
            if size < 8 || !size.is_multiple_of(self.width) {
                return Err("Invalid Mach-O load command size");
            }
            let (command, rest) = data
                .split_at_checked(size)
                .ok_or("Truncated Mach-O load command")?;
            visit(kind, command)?;
            data = rest;
        }
        if !data.is_empty() {
            return Err("Mach-O load command count differs from its size");
        }
        Ok(())
    }

    fn dylib_name<'a>(&self, command: &'a [u8]) -> Result<&'a [u8], &'static str> {
        let offset = self.order.word(command, 8)? as usize;
        if offset < 24 {
            return Err("Invalid Mach-O library name offset");
        }
        terminated(command, offset)
    }
}

fn dylib_loads(
    header: &Header,
    commands: &[u8],
    dependencies: &mut BTreeSet<Vec<u8>>,
) -> Result<(), &'static str> {
    header.commands(commands, |kind, command| {
        if matches!(
            kind,
            LC_ID_DYLIB
                | LC_LOAD_DYLIB
                | LC_LOAD_WEAK_DYLIB
                | LC_REEXPORT_DYLIB
                | LC_LAZY_LOAD_DYLIB
                | LC_LOAD_UPWARD_DYLIB
        ) {
            let name = header.dylib_name(command)?;
            if name.is_empty() {
                return Err("Invalid Mach-O library name");
            }
            if kind != LC_ID_DYLIB {
                dependencies.insert(name.to_vec());
            }
        }
        Ok(())
    })
}

fn read_thin(
    reader: &mut (impl Read + Seek),
    offset: u64,
    length: u64,
) -> ReadResult<(Header, Vec<u8>)> {
    let mut bytes = [0; 32];
    let size = length.min(bytes.len() as u64) as usize;
    reader.seek(SeekFrom::Start(offset))?;
    reader.read_exact(&mut bytes[..size])?;
    let header = Header::parse(&bytes[..size])?;
    if header.size() as u64 + header.commands_size as u64 > length {
        return Err("Truncated Mach-O load commands".into());
    }
    let commands = read_range(
        reader,
        offset + header.size() as u64,
        header.commands_size as u64,
        "Truncated Mach-O load commands",
    )?;
    Ok((header, commands))
}

fn read_range(
    reader: &mut (impl Read + Seek),
    offset: u64,
    size: u64,
    truncated: &'static str,
) -> ReadResult<Vec<u8>> {
    reader.seek(SeekFrom::Start(offset))?;
    let mut data = Vec::new();
    reader.take(size).read_to_end(&mut data)?;
    if data.len() as u64 != size {
        return Err(truncated.into());
    }
    Ok(data)
}

/// Read the dylib dependencies of each slice, leaving dependency names as bytes.
/// A non-Mach-O file returns `None`; a malformed Mach-O file returns an error.
/// The reader must start at the beginning of the image.
pub fn dylib_dependencies(mut reader: impl Read + Seek) -> ReadResult<Option<BTreeSet<Vec<u8>>>> {
    let mut magic = [0; 4];
    match reader.read_exact(&mut magic) {
        Ok(()) => {}
        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(error) => return Err(error.into()),
    }
    let mut dependencies = BTreeSet::new();
    let magic = u32::from_be_bytes(magic);
    if let Some(slices) = universal(&mut reader, magic, None)? {
        for slice in slices {
            let (header, commands) = read_thin(&mut reader, slice.offset, slice.size)?;
            if header.cpu != slice.cpu || (header.subtype ^ slice.subtype) & 0x00ff_ffff != 0 {
                return Err("Mach-O slice header differs from its declared architecture".into());
            }
            dylib_loads(&header, &commands, &mut dependencies)?;
        }
    } else if thin_encoding(magic).is_some() {
        let length = reader.seek(SeekFrom::End(0))?;
        let (header, commands) = read_thin(&mut reader, 0, length)?;
        dylib_loads(&header, &commands, &mut dependencies)?;
    } else {
        return Ok(None);
    }
    Ok(Some(dependencies))
}

fn deployment_version(version: &str) -> Option<u32> {
    let (major, minor) = version.split_once('.')?;
    let (major, minor) = (major.parse::<u16>().ok()?, minor.parse::<u8>().ok()?);
    if format!("{major}.{minor}") != version {
        return None;
    }
    Some((u32::from(major) << 16) | (u32::from(minor) << 8))
}

fn read_symbol_tables(
    reader: &mut (impl Read + Seek),
    slice: &Slice,
    symtab: &[u8],
    commands_end: u64,
) -> ReadResult<(Vec<u8>, Vec<u8>)> {
    if symtab.len() != 24 {
        return Err("Invalid Mach-O symbol table command".into());
    }
    let symbols = u64::from(word(symtab, 8)?);
    let symbols_size = u64::from(word(symtab, 12)?) * 16;
    let strings = u64::from(word(symtab, 16)?);
    let strings_size = u64::from(word(symtab, 20)?);
    let symbols_end = symbols + symbols_size;
    let strings_end = strings + strings_size;
    let truncated = "Truncated Mach-O range";
    if symbols_end > slice.size || strings_end > slice.size {
        return Err(truncated.into());
    }
    if symbols < commands_end
        || strings < commands_end
        || (symbols < strings_end && strings < symbols_end)
    {
        return Err("Overlapping Mach-O symbol, string or command ranges".into());
    }
    let entries = read_range(reader, slice.offset + symbols, symbols_size, truncated)?;
    let names = read_range(reader, slice.offset + strings, strings_size, truncated)?;
    Ok((entries, names))
}

fn export_names<'a>(entries: &[u8], names: &'a [u8]) -> Result<BTreeSet<&'a [u8]>, &'static str> {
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
    reader: &mut (impl Read + Seek),
    slice: &Slice,
    minimum: u32,
    install_name: &[u8],
    expected: &BTreeSet<&[u8]>,
) -> Result<(), String> {
    let (header, commands) =
        read_thin(reader, slice.offset, slice.size).map_err(|error| error.to_string())?;
    if header.width != 8
        || header.order != Order::Little
        || header.cpu != slice.cpu
        || header.subtype != slice.subtype
        || header.kind != MH_DYLIB
    {
        return Err("Expected a 64-bit Mach-O dylib matching its slice architecture".into());
    }
    // The symbol table alone is authoritative for SDK-built images. Reject an
    // image that directs symbol tools to supplement nlist with dyld data.
    if header.flags & MH_NLIST_OUTOFSYNC_WITH_DYLDINFO != 0 {
        return Err("Mach-O symbols are out of sync with dyld metadata".into());
    }
    let commands_end = header.size() as u64 + commands.len() as u64;
    let (mut platform, mut id, mut symbols) = (None, None, None);
    header.commands(&commands, |kind, command| {
        let field = match kind {
            LC_BUILD_VERSION => &mut platform,
            LC_ID_DYLIB => &mut id,
            LC_SYMTAB => &mut symbols,
            LC_VERSION_MIN_MACOSX
            | LC_VERSION_MIN_IPHONEOS
            | LC_VERSION_MIN_TVOS
            | LC_VERSION_MIN_WATCHOS => {
                return Err("Expected a single modern Mach-O build version command");
            }
            _ => return Ok(()),
        };
        if field.replace(command).is_some() {
            return Err("Duplicate Mach-O platform, install name or symbol table command");
        }
        Ok(())
    })?;
    let platform = platform.ok_or("Missing Mach-O build version")?;
    let tool_count = word(platform, 20)? as usize;
    if (platform.len() - 24) / 8 != tool_count {
        return Err("Invalid Mach-O build version command size".into());
    }
    if word(platform, 8)? != PLATFORM_MACOS || word(platform, 12)? != minimum {
        return Err("Native platform/minimum OS differs from the required macOS version".into());
    }
    let id = id.ok_or("Missing Mach-O install name")?;
    if header.dylib_name(id)? != install_name {
        return Err("Native framework install name differs".into());
    }
    let (entries, names) = read_symbol_tables(
        reader,
        slice,
        symbols.ok_or("Missing Mach-O symbol table")?,
        commands_end,
    )
    .map_err(|error| error.to_string())?;
    let actual = export_names(&entries, &names)?;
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

fn inspect(
    mut reader: impl Read + Seek,
    minimum: u32,
    install: &[u8],
    exports: &BTreeSet<&[u8]>,
) -> Result<(), String> {
    let mut magic = [0; 4];
    reader
        .read_exact(&mut magic)
        .map_err(|error| error.to_string())?;
    let slices = universal(&mut reader, u32::from_be_bytes(magic), Some(2))
        .map_err(|error| error.to_string())?
        .ok_or("Expected a universal Mach-O library")?;
    for slice in &slices {
        let name = architecture(slice.cpu, slice.subtype)?;
        if slice.reserved != 0 {
            return Err("Unexpected reserved field in universal Mach-O slice".into());
        }
        inspect_slice(&mut reader, slice, minimum, install, exports)
            .map_err(|error| format!("{name}: {error}"))?;
    }
    // The metadata need not reach the end of a slice. Check its extent again
    // in case the file was truncated after reading the universal header.
    let required_length = slices.last().map_or(0, |slice| slice.offset + slice.size);
    if reader
        .seek(SeekFrom::End(0))
        .map_err(|error| error.to_string())?
        < required_length
    {
        return Err("Truncated Mach-O range".into());
    }
    Ok(())
}

fn minimum_macos(version: &OsStr) -> Result<u32, &'static str> {
    version
        .to_str()
        .and_then(deployment_version)
        .ok_or("The minimum macOS version must have major.minor form")
}

fn inspect_library_file(
    library: &Path,
    minimum: u32,
    install: &OsStr,
    exports: &BTreeSet<&[u8]>,
) -> Result<(), String> {
    let image =
        fs::File::open(library).map_err(|error| format!("Cannot read Mach-O library: {error}"))?;
    inspect(image, minimum, install.as_encoded_bytes(), exports)
}

fn inspect_c_header(
    library: &Path,
    header: impl Read,
    contract: FrameworkContract<'_>,
) -> Result<u32, String> {
    let minimum = minimum_macos(contract.minimum_macos)?;
    let prefix =
        c_header::identifier(contract.symbol_prefix).ok_or("A C identifier prefix is required")?;
    let text =
        io::read_to_string(header).map_err(|error| format!("Cannot read C header: {error}"))?;
    let header = CHeader::parse(&text, prefix, None);
    let version = header.version(contract.abi_macro)?;
    if header.functions.is_empty() {
        return Err("No public C functions match the SDK's declared prefix".into());
    }
    let names: Vec<_> = header
        .functions
        .iter()
        .map(|name| format!("_{name}"))
        .collect();
    let exports = names.iter().map(|name| name.as_bytes()).collect();
    inspect_library_file(library, minimum, contract.install_name, &exports)?;
    Ok(version)
}

/// Deployment, linkage and C ABI expectations for a universal macOS framework.
pub struct FrameworkContract<'a> {
    pub minimum_macos: &'a OsStr,
    pub install_name: &'a OsStr,
    pub symbol_prefix: &'a OsStr,
    pub abi_macro: &'a OsStr,
}

/// Verify a macOS framework library against its UTF-8 C header and return the header ABI.
/// The library must match the contract in both slices before `codesign` verifies the bundle.
pub fn inspect_signed_framework(
    library: &Path,
    framework: &Path,
    header: impl Read,
    contract: FrameworkContract<'_>,
    expected_abi: Option<u32>,
    environment: &std::collections::BTreeMap<OsString, OsString>,
) -> Result<u32, String> {
    inspect_signed_framework_matching(
        library,
        framework,
        header,
        contract,
        |version| expected_abi.is_none_or(|expected| expected == version),
        environment,
    )
}

fn inspect_signed_framework_matching(
    library: &Path,
    framework: &Path,
    header: impl Read,
    contract: FrameworkContract<'_>,
    abi_matches: impl FnOnce(u32) -> bool,
    environment: &std::collections::BTreeMap<OsString, OsString>,
) -> Result<u32, String> {
    let root = framework
        .canonicalize()
        .map_err(|error| error.to_string())?;
    let binary = library.canonicalize().map_err(|error| error.to_string())?;
    if !root.is_dir() || !binary.starts_with(&root) || !binary.is_file() {
        return Err("Native framework library escapes its bundle".into());
    }
    let version = inspect_c_header(&binary, header, contract)?;
    if !abi_matches(version) {
        return Err("Native ABI receipt differs from the public headers".into());
    }
    verify_framework_signature(&root, environment)?;
    Ok(version)
}

fn verify_framework_signature(
    framework: &Path,
    environment: &std::collections::BTreeMap<OsString, OsString>,
) -> Result<(), String> {
    let result = Command::new("codesign")
        .args(["--verify", "--strict"])
        .arg(framework)
        .env_clear()
        .envs(environment)
        .output()
        .map_err(|error| format!("Cannot verify the native framework signature: {error}"))?;
    if !result.status.success() {
        return Err(format!(
            "Native framework signature verification failed ({}): {}",
            result.status,
            String::from_utf8_lossy(&result.stderr).trim()
        ));
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn run_framework_tool(
    command: &mut Command,
    environment: &std::collections::BTreeMap<OsString, OsString>,
) -> Result<(), String> {
    let program = command.get_program().to_string_lossy().into_owned();
    let result = command
        .env_clear()
        .envs(environment)
        .output()
        .map_err(|error| format!("Cannot run {program}: {error}"))?;
    if !result.status.success() {
        return Err(format!(
            "{program} failed ({}): {}{}",
            result.status,
            String::from_utf8_lossy(&result.stdout),
            String::from_utf8_lossy(&result.stderr)
        ));
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn write_framework_member(path: &Path, input: &mut impl Read) -> io::Result<()> {
    let mut length = [0; 8];
    input.read_exact(&mut length)?;
    let length = u64::from_le_bytes(length);
    let mut file = fs::File::create_new(path)?;
    if io::copy(&mut input.take(length), &mut file)? != length {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "Truncated framework member",
        ));
    }
    Ok(())
}

/// Assemble and sign a universal framework from verified caller-supplied slices.
/// Input contains the length-prefixed header, module map, plist and notice bytes.
#[cfg(target_os = "macos")]
pub fn assemble_xcframework(
    output: &Path,
    work: &Path,
    module: &OsStr,
    libraries: [&Path; 2],
    headers: &[&OsStr],
    mut input: impl Read,
    environment: &std::collections::BTreeMap<OsString, OsString>,
) -> Result<(), String> {
    use std::os::unix::fs::symlink;

    let module = c_header::identifier(module).ok_or("A C module name is required")?;
    for directory in [work, output.parent().unwrap_or(Path::new(""))] {
        if !directory.is_absolute()
            || !directory.is_dir()
            || !directory.canonicalize().is_ok_and(|path| path == directory)
        {
            return Err("XCFramework staging must use ordinary directories".into());
        }
    }
    match output.symlink_metadata() {
        Ok(_) => return Err("XCFramework staging must use a new output path".into()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(format!("Cannot check XCFramework output path: {error}")),
    }
    let headers = headers
        .iter()
        .map(|name| {
            name.to_str()
                .filter(|name| {
                    !name.contains('\\')
                        && name.split('/').all(|part| !matches!(part, "" | "." | ".."))
                })
                .ok_or("Framework header names must be canonical relative paths")
        })
        .collect::<Result<Vec<_>, _>>()?;

    let framework = work.join(format!("{module}.framework"));
    let version = framework.join("Versions/A");
    let library = version.join(module);
    let stage_files = || -> io::Result<()> {
        fs::create_dir(&framework)?;
        for component in ["Headers", "Modules", "Resources"] {
            fs::create_dir_all(version.join(component))?;
            symlink(
                Path::new("Versions/Current").join(component),
                framework.join(component),
            )?;
        }
        symlink("A", framework.join("Versions/Current"))?;
        symlink(
            Path::new("Versions/Current").join(module),
            framework.join(module),
        )?;

        for name in headers {
            let header = version.join("Headers").join(name);
            fs::create_dir_all(header.parent().expect("header has a parent"))?;
            write_framework_member(&header, &mut input)?;
        }
        for name in [
            "Modules/module.modulemap",
            "Resources/Info.plist",
            "Resources/ThirdPartyNotices.txt",
        ] {
            write_framework_member(&version.join(name), &mut input)?;
        }
        if input.read(&mut [0])? != 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Unexpected framework input bytes",
            ));
        }
        Ok(())
    };
    stage_files().map_err(|error| format!("Cannot stage framework: {error}"))?;

    run_framework_tool(
        Command::new("xcrun")
            .args(["lipo", "-create"])
            .args(libraries)
            .arg("-output")
            .arg(&library),
        environment,
    )?;
    run_framework_tool(
        Command::new("xcrun").args(["strip", "-S"]).arg(&library),
        environment,
    )?;
    run_framework_tool(
        Command::new("codesign")
            .args(["--force", "--sign", "-", "--timestamp=none"])
            .arg(&framework),
        environment,
    )?;
    run_framework_tool(
        Command::new("xcodebuild")
            .args(["-create-xcframework", "-framework"])
            .arg(framework)
            .arg("-output")
            .arg(output),
        environment,
    )
}

fn inspect_command(arguments: &[OsString]) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    if arguments
        .first()
        .is_some_and(|mode| mode == "--assemble-xcframework")
    {
        let [_, output, work, module, arm64, x86_64, headers @ ..] = arguments else {
            return Err("Usage: sdk-macos-inspector --assemble-xcframework OUTPUT WORK MODULE ARM64 X86_64 [HEADER ...]".into());
        };
        let headers: Vec<_> = headers.iter().map(OsString::as_os_str).collect();
        return assemble_xcframework(
            Path::new(output),
            Path::new(work),
            module,
            [Path::new(arm64), Path::new(x86_64)],
            &headers,
            io::stdin().lock(),
            &env::vars_os().collect(),
        );
    }
    let version = match arguments {
        [mode, library, minimum, install, prefix, abi_macro] if mode == "--inspect-c-header" => {
            inspect_c_header(
                Path::new(library),
                io::stdin().lock(),
                FrameworkContract {
                    minimum_macos: minimum,
                    install_name: install,
                    symbol_prefix: prefix,
                    abi_macro,
                },
            )
        }
        [mode, library, minimum, install, prefix, abi_macro, framework, expected_abi]
            if mode == "--inspect-signed-framework" =>
        {
            inspect_signed_framework_matching(
                Path::new(library),
                Path::new(framework),
                io::stdin().lock(),
                FrameworkContract {
                    minimum_macos: minimum,
                    install_name: install,
                    symbol_prefix: prefix,
                    abi_macro,
                },
                |version| {
                    expected_abi.is_empty()
                        || expected_abi.to_str().and_then(|value| value.parse().ok()) == Some(version)
                },
                &env::vars_os().collect(),
            )
        }
        [mode, ..] if mode == "--inspect-c-header" => Err("Usage: sdk-macos-inspector --inspect-c-header LIBRARY MINIMUM_MACOS INSTALL_NAME PREFIX ABI_MACRO".into()),
        [mode, ..] if mode == "--inspect-signed-framework" => Err("Usage: sdk-macos-inspector --inspect-signed-framework LIBRARY MINIMUM_MACOS INSTALL_NAME PREFIX ABI_MACRO FRAMEWORK EXPECTED_ABI".into()),
        _ => Err("Expected --inspect-c-header, --inspect-signed-framework, --production-sources, --build-script-inputs, --native-inputs or --verify-clang-dependencies".into()),
    }?;
    write!(io::stdout(), "{version}").map_err(|error| error.to_string())
}

fn rust_dependencies(text: &str) -> Result<Vec<String>, &'static str> {
    let flattened = text.replace("\\\n", "");
    let first = flattened
        .lines()
        .find(|line| !line.is_empty() && !line.starts_with('#'))
        .unwrap_or_default();
    let (_, dependencies) = first
        .split_once(": ")
        .ok_or("Rust dependency information has no dependency rule")?;
    let words = dependency_words(dependencies);
    if words.is_empty() {
        return Err("Rust dependency information contains no sources");
    }
    Ok(words)
}

fn clang_dependencies(text: &str, target: &str) -> Result<Vec<String>, &'static str> {
    let flattened = text.replace("\\\n", " ");
    let (_, dependencies) = flattened
        .trim_end_matches('\n')
        .split_once(':')
        .filter(|(name, dependencies)| *name == target && !dependencies.contains('\n'))
        .ok_or("Expected one Clang dependency rule for the C consumer")?;
    Ok(dependency_words(dependencies))
}

fn dependency_words(dependencies: &str) -> Vec<String> {
    // Make rules use ASCII separators; Unicode whitespace can be part of a filename.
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
    words
}

fn read_rule(path: &Path) -> io::Result<String> {
    fs::read_to_string(path)
        .map(|text| text.replace("\r\n", "\n").replace('\r', "\n"))
        .map_err(|error| io::Error::new(error.kind(), format!("{}: {error}", path.display())))
}

enum SourceError {
    Read(io::Error),
    Invalid(&'static str),
}

impl From<io::Error> for SourceError {
    fn from(error: io::Error) -> Self {
        Self::Read(error)
    }
}

fn canonical_source_path(path: &Path) -> io::Result<PathBuf> {
    // A dep-info file can also mention absent generated or external paths.
    // Resolve their existing ancestors before checking the source boundary.
    match path.canonicalize() {
        Ok(path) => Ok(path),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            if let (Some(parent), Some(name)) = (path.parent(), path.file_name()) {
                Ok(canonical_source_path(parent)?.join(name))
            } else {
                Err(error)
            }
        }
        Err(error) => Err(error),
    }
}

fn input_root(root: &Path, name: &OsStr) -> Result<PathBuf, SourceError> {
    let invalid =
        SourceError::Invalid("Build-script input root must be a canonical relative directory");
    let name_bytes = name.as_encoded_bytes();
    if name_bytes.iter().any(|byte| matches!(byte, b'\\' | b':'))
        || name_bytes
            .split(|&byte| byte == b'/')
            .any(|part| matches!(part, b"" | b"." | b".."))
    {
        return Err(invalid);
    }
    let mut path = root.to_path_buf();
    for part in Path::new(name).components() {
        path.push(part);
        let metadata = fs::symlink_metadata(&path).map_err(|_| {
            SourceError::Invalid("Build-script input root must be an existing directory")
        })?;
        if metadata.is_symlink() {
            return Err(SourceError::Invalid(
                "Build-script input root contains a symlink",
            ));
        }
        if !metadata.is_dir() {
            return Err(SourceError::Invalid(
                "Build-script input root must be an existing directory",
            ));
        }
    }
    Ok(path)
}

#[cfg(unix)]
fn directory_ancestry(path: &Path) -> io::Result<Vec<Option<(u64, u64)>>> {
    use std::os::unix::fs::MetadataExt;

    path.ancestors()
        .map(|ancestor| match fs::metadata(ancestor) {
            Ok(metadata) => Ok(Some((metadata.dev(), metadata.ino()))),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(error),
        })
        .collect()
}

fn overlaps_output(path: &Path, outputs: &[PathBuf]) -> io::Result<bool> {
    let path = path.canonicalize()?;
    if outputs
        .iter()
        .any(|output| path.starts_with(output) || output.starts_with(&path))
    {
        return Ok(true);
    }
    #[cfg(unix)]
    {
        // Filesystems can preserve different case spellings for one directory.
        // Compare existing ancestors even if the output does not exist yet.
        let sources = directory_ancestry(&path)?;
        for output in outputs {
            let outputs = directory_ancestry(output)?;
            if sources[0].is_some() && outputs.contains(&sources[0])
                || outputs[0].is_some() && sources.contains(&outputs[0])
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

fn write_build_script_inputs(
    root: &Path,
    target: &Path,
    roots: &[OsString],
    mut output: impl Write,
) -> Result<(), SourceError> {
    let root = root.canonicalize()?;
    let outputs = [
        Path::new(".git"),
        Path::new("Artifacts"),
        Path::new("target"),
        Path::new(".native-build"),
        target,
    ]
    .into_iter()
    .map(|path| canonical_source_path(&root.join(path)))
    .collect::<io::Result<Vec<_>>>()?;
    let mut pending = Vec::new();
    for name in roots {
        let path = input_root(&root, name)?;
        if overlaps_output(&path, &outputs)? {
            return Err(SourceError::Invalid(
                "Build-script input root overlaps repository metadata or output",
            ));
        }
        pending.push(path);
    }
    let mut files = BTreeSet::new();
    let mut directories = BTreeSet::new();
    while let Some(path) = pending.pop() {
        let relative = path
            .strip_prefix(&root)
            .expect("paths below the source root");
        let metadata = fs::symlink_metadata(&path)?;
        if metadata.is_symlink() {
            return Err(SourceError::Invalid(
                "Build-script input tree contains a symlink",
            ));
        }
        if metadata.is_dir() {
            if directories.insert(relative.to_path_buf()) {
                for entry in fs::read_dir(&path)? {
                    pending.push(entry?.path());
                }
            }
        } else if !metadata.is_file() {
            return Err(SourceError::Invalid(
                "Build-script input tree contains a non-regular file",
            ));
        } else if path.file_name() != Some(OsStr::new(".DS_Store")) {
            files.insert(relative.to_path_buf());
        }
    }
    write_input_members(b"f", files, &mut output)?;
    write_input_members(b"d", directories, &mut output)?;
    Ok(())
}

fn write_input_members(
    kind: &[u8],
    paths: BTreeSet<PathBuf>,
    mut output: impl Write,
) -> io::Result<()> {
    for path in paths {
        output.write_all(kind)?;
        output.write_all(path.as_os_str().as_encoded_bytes())?;
        output.write_all(b"\0")?;
    }
    Ok(())
}

fn production_sources(
    root: &Path,
    target: &Path,
    required: &Path,
    rules: &[OsString],
) -> Result<BTreeSet<PathBuf>, SourceError> {
    if rules.is_empty() {
        return Err(SourceError::Invalid(
            "Production dependency information requires rules",
        ));
    }
    let root = root.canonicalize()?;
    let target = canonical_source_path(&root.join(target))?;
    let mut selected = BTreeSet::new();
    for rule in rules {
        let text = read_rule(&root.join(rule))?;
        for word in rust_dependencies(&text).map_err(SourceError::Invalid)? {
            let path = canonical_source_path(&root.join(word))?;
            if let Ok(relative) = path.strip_prefix(&root)
                && !path.starts_with(&target)
            {
                selected.insert(relative.to_path_buf());
            }
        }
    }
    if !selected.contains(required) {
        return Err(SourceError::Invalid(
            "Production dependency information omits the FFI root",
        ));
    }
    Ok(selected)
}

fn write_production_sources(
    root: &Path,
    target: &Path,
    required: &Path,
    rules: &[OsString],
    mut output: impl Write,
) -> Result<(), SourceError> {
    let mut paths = production_sources(root, target, required, rules)?
        .into_iter()
        .peekable();
    while let Some(path) = paths.next() {
        output.write_all(path.as_os_str().as_encoded_bytes())?;
        if paths.peek().is_some() {
            output.write_all(b"\0")?;
        }
    }
    Ok(())
}

fn write_native_inputs(
    root: &Path,
    target: &Path,
    required: &Path,
    inputs: &[OsString],
    mut output: impl Write,
) -> Result<(), SourceError> {
    let separator =
        inputs
            .iter()
            .position(|argument| argument == "--")
            .ok_or(SourceError::Invalid(
                "Separate production dependency rules and build-script roots with --",
            ))?;
    let (rules, roots) = inputs.split_at(separator);
    let sources = production_sources(root, target, required, rules)?;
    // Emit a complete inventory only after both selectors have succeeded.
    let mut scripts = Vec::new();
    if !roots[1..].is_empty() {
        write_build_script_inputs(root, target, &roots[1..], &mut scripts)?;
    }
    write_input_members(b"s", sources, &mut output)?;
    output.write_all(&scripts)?;
    Ok(())
}

fn verify_clang_sources(
    target: &str,
    client: &Path,
    checkout: &Path,
    header: &Path,
) -> Result<(), SourceError> {
    const INVALID_HEADER: SourceError = SourceError::Invalid(
        "The C compiler must consume only the installed SDK header, not SDK sources",
    );
    let text = io::read_to_string(io::stdin())?;
    let sources = clang_dependencies(&text, target).map_err(SourceError::Invalid)?;
    let checkout = checkout.canonicalize()?;
    let required = header.canonicalize()?;
    let mut found = false;
    for source in sources {
        let path = client.join(source);
        let resolved = path.canonicalize().map_err(|error| {
            io::Error::new(error.kind(), format!("{}: {error}", path.display()))
        })?;
        if resolved.starts_with(&checkout) {
            return Err(INVALID_HEADER);
        }
        found |= resolved == required;
    }
    if !found {
        return Err(INVALID_HEADER);
    }
    io::stdout().write_all(required.as_os_str().as_encoded_bytes())?;
    Ok(())
}

/// Entrypoint for Cargo and standalone `rustc` builds of this source.
pub fn main() -> ExitCode {
    let arguments: Vec<_> = env::args_os().skip(1).collect();
    let dependencies = match arguments.as_slice() {
        [mode, target, client, checkout, header] if mode == "--verify-clang-dependencies" => {
            verify_clang_sources(
                target.to_str().unwrap_or_default(),
                Path::new(client),
                Path::new(checkout),
                Path::new(header),
            )
        }
        [mode, root, target, required, rules @ ..] if mode == "--production-sources" => {
            write_production_sources(
                Path::new(root),
                Path::new(target),
                Path::new(required),
                rules,
                io::stdout().lock(),
            )
        }
        [mode, root, target, roots @ ..] if mode == "--build-script-inputs" => {
            write_build_script_inputs(
                Path::new(root),
                Path::new(target),
                roots,
                io::stdout().lock(),
            )
        }
        [mode, root, target, required, inputs @ ..] if mode == "--native-inputs" => {
            write_native_inputs(
                Path::new(root),
                Path::new(target),
                Path::new(required),
                inputs,
                io::stdout().lock(),
            )
        }
        _ => {
            return match inspect_command(&arguments) {
                Ok(()) => ExitCode::SUCCESS,
                Err(error) => {
                    eprintln!("{error}");
                    ExitCode::from(2)
                }
            };
        }
    };
    match dependencies {
        Ok(()) => ExitCode::SUCCESS,
        Err(SourceError::Invalid(message)) => {
            eprintln!("{message}");
            ExitCode::from(2)
        }
        Err(SourceError::Read(error)) => {
            eprintln!("Error: {error:?}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests;
