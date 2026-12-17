//! Verify the exports and runtime dependencies of a PE32+ DLL without loading it.

use std::{
    collections::{BTreeSet, HashSet},
    env,
    error::Error,
    ffi::OsStr,
    fs,
    io::{self, Read, Seek, SeekFrom, Write},
    process::ExitCode,
    str,
};

#[path = "../../c_header.rs"]
mod c_header;

use c_header::CHeader;

type Parsed<T> = Result<T, &'static str>;
type ReadResult<T> = Result<T, Box<dyn Error>>;

const BAD_RVA: &str = "PE RVA is outside initialized section data";

fn field<const N: usize>(data: &[u8], offset: u64) -> Parsed<[u8; N]> {
    usize::try_from(offset)
        .ok()
        .and_then(|offset| data.get(offset..))
        .and_then(|tail| tail.first_chunk().copied())
        .ok_or("Truncated PE metadata")
}

fn word(data: &[u8], offset: u64) -> Parsed<u16> {
    field(data, offset).map(u16::from_le_bytes)
}

fn dword(data: &[u8], offset: u64) -> Parsed<u64> {
    // Widen before adding other fields, offsets or table indices.
    field(data, offset).map(u32::from_le_bytes).map(u64::from)
}

fn read_metadata(reader: &mut impl Read, bytes: &mut [u8]) -> ReadResult<()> {
    match reader.read_exact(bytes) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => {
            Err("Truncated PE metadata".into())
        }
        Err(error) => Err(error.into()),
    }
}

fn read_at<const N: usize>(reader: &mut (impl Read + Seek), offset: u64) -> ReadResult<[u8; N]> {
    let mut bytes = [0; N];
    reader.seek(SeekFrom::Start(offset))?;
    read_metadata(reader, &mut bytes)?;
    Ok(bytes)
}

fn pe_offset(dos: &[u8; 64]) -> Parsed<u64> {
    if !dos.starts_with(b"MZ") {
        return Err("Missing DOS signature");
    }
    let offset = dword(dos, 0x3c)?;
    if offset < dos.len() as u64 {
        return Err("Invalid PE header offset");
    }
    Ok(offset)
}

fn coff_header(pe: u64, header: &[u8; 6]) -> Parsed<ExecutableHeader> {
    if !header.starts_with(b"PE\0\0") {
        return Err("Missing PE signature");
    }
    Ok(ExecutableHeader {
        machine: word(header, 4)?,
        optional_header_offset: pe + 24,
    })
}

/// The COFF machine and the location where the optional header would begin.
pub struct ExecutableHeader {
    pub machine: u16,
    pub optional_header_offset: u64,
}

/// Read the PE signature and machine without reading or requiring the optional header.
/// The reader must start at the beginning of the image.
pub fn executable_header(mut reader: impl Read + Seek) -> io::Result<ExecutableHeader> {
    let invalid = |error| io::Error::new(io::ErrorKind::InvalidData, error);
    let mut dos = [0; 64];
    reader.read_exact(&mut dos)?;
    let pe = pe_offset(&dos).map_err(invalid)?;
    reader.seek(SeekFrom::Start(pe))?;
    let mut header = [0; 6];
    reader.read_exact(&mut header)?;
    coff_header(pe, &header).map_err(invalid)
}

/// Read the raw COFF machine from the beginning of a PE image.
pub fn executable_machine(reader: impl Read + Seek) -> io::Result<u16> {
    executable_header(reader).map(|header| header.machine)
}

struct Section {
    virtual_address: u64,
    raw_size: u64,
    raw_offset: u64,
}

struct Image<R> {
    reader: R,
    length: u64,
    sections: Vec<Section>,
}

impl<R: Read + Seek> Image<R> {
    fn rva(&self, address: u64, len: u64) -> Parsed<(u64, u64)> {
        let address_space = (u64::from(u32::MAX) + 1)
            .checked_sub(address)
            .ok_or(BAD_RVA)?;
        for section in &self.sections {
            let Some(delta) = address.checked_sub(section.virtual_address) else {
                continue;
            };
            let offset = section.raw_offset + delta;
            let available = section
                .raw_size
                .saturating_sub(delta)
                .min(address_space)
                .min(self.length.saturating_sub(offset));
            if available >= len {
                return Ok((offset, available));
            }
        }
        Err(BAD_RVA)
    }

    fn read_rva<const N: usize>(&mut self, address: u64) -> ReadResult<[u8; N]> {
        let (offset, _) = self.rva(address, N as u64)?;
        read_at(&mut self.reader, offset)
    }

    fn name<'a>(&mut self, address: u64, buffer: &'a mut [u8; 4096]) -> ReadResult<&'a str> {
        let (offset, available) = self.rva(address, 1)?;
        let length = available.min(buffer.len() as u64) as usize;
        let bytes = &mut buffer[..length];
        self.reader.seek(SeekFrom::Start(offset))?;
        // Most imports and exports are short. Only read the rest of the checked
        // range when the terminator is outside the first block.
        let (head, tail) = bytes.split_at_mut(length.min(64));
        read_metadata(&mut self.reader, head)?;
        let end = match head.iter().position(|&byte| byte == 0) {
            Some(end) => end,
            None => {
                read_metadata(&mut self.reader, tail)?;
                head.len()
                    + tail
                        .iter()
                        .position(|&byte| byte == 0)
                        .ok_or("Unterminated PE name")?
            }
        };
        let name = &bytes[..end];
        if !name.is_ascii() {
            return Err("PE name must be ASCII".into());
        }
        Ok(str::from_utf8(name)?)
    }

    fn verify_exports(&mut self, rva: u64, size: u64, expected: &[&str]) -> ReadResult<()> {
        if rva == 0 || size < 40 {
            return Err("Missing export directory".into());
        }
        let directory = self.read_rva::<40>(rva)?;
        let functions_count = dword(&directory, 20)?;
        let names_count = dword(&directory, 24)?;
        let functions = dword(&directory, 28)?;
        let names = dword(&directory, 32)?;
        let ordinals = dword(&directory, 36)?;
        let max_count = self.length / 4;
        if names_count > max_count || functions_count > max_count {
            return Err("Invalid export count".into());
        }

        if names_count != expected.len() as u64 {
            return Err("DLL exports differ from the public C header".into());
        }
        let mut name_buffer = [0; 4096];
        for (index, &symbol) in expected.iter().enumerate() {
            let address = dword(&self.read_rva::<4>(names + index as u64 * 4)?, 0)?;
            if self.name(address, &mut name_buffer)? != symbol {
                return Err("DLL exports differ from the public C header".into());
            }
        }

        let mut named_ordinals = HashSet::new();
        for index in 0..names_count {
            let ordinal = u64::from(word(&self.read_rva::<2>(ordinals + index * 2)?, 0)?);
            if ordinal >= functions_count {
                return Err("Invalid export ordinal".into());
            }
            named_ordinals.insert(ordinal);
        }
        for ordinal in 0..functions_count {
            let address = dword(&self.read_rva::<4>(functions + ordinal * 4)?, 0)?;
            let named = named_ordinals.contains(&ordinal);
            if address == 0 {
                if named {
                    return Err("Named C export has no address".into());
                }
                continue;
            }
            if !named {
                return Err("Ordinal-only C exports are not allowed".into());
            }
            if (rva..rva + size).contains(&address) {
                return Err("Forwarded C exports are not allowed".into());
            }
            self.rva(address, 1)?;
        }
        Ok(())
    }

    fn imports(&mut self, rva: u64, size: u64) -> ReadResult<BTreeSet<String>> {
        if (rva == 0) != (size == 0) {
            return Err("Invalid import directory coverage".into());
        }
        let mut imports = BTreeSet::new();
        if rva == 0 {
            return Ok(imports);
        }
        let mut name_buffer = [0; 4096];
        for index in 0..size / 20 {
            let descriptor = self.read_rva::<20>(rva + index * 20)?;
            if descriptor == [0; 20] {
                return Ok(imports);
            }
            imports.insert(
                self.name(dword(&descriptor, 12)?, &mut name_buffer)?
                    .to_ascii_lowercase(),
            );
        }
        Err("Unterminated import directory".into())
    }
}

fn inspect(
    mut reader: impl Read + Seek,
    length: u64,
    machine: u16,
    expected: &[&str],
) -> ReadResult<BTreeSet<String>> {
    let pe = pe_offset(&read_at(&mut reader, 0)?)?;
    let coff = read_at::<24>(&mut reader, pe)?;
    let header = coff_header(pe, &field(&coff, 0)?)?;
    let section_count = u64::from(word(&coff, 6)?);
    let optional_size = u64::from(word(&coff, 20)?);
    let flags = word(&coff, 22)?;
    let optional = header.optional_header_offset;
    let table = optional + optional_size;
    if optional_size < 128 || table + section_count * 40 > length {
        return Err("Truncated PE headers".into());
    }
    let directories_header = read_at::<128>(&mut reader, optional)?;
    if header.machine != machine || flags & 0x2000 == 0 || word(&directories_header, 0)? != 0x20b {
        return Err("Expected a target-native 64-bit DLL".into());
    }
    let directories = dword(&directories_header, 108)?;
    if !(2..=(optional_size - 112) / 8).contains(&directories) {
        return Err("Invalid PE directory count".into());
    }
    if directories > 13 && read_at::<8>(&mut reader, optional + 112 + 13 * 8)? != [0; 8] {
        return Err("Delay-loaded dependencies are not allowed".into());
    }

    reader.seek(SeekFrom::Start(table))?;
    let mut sections = Vec::with_capacity(section_count as usize);
    for _ in 0..section_count {
        let mut entry = [0; 40];
        read_metadata(&mut reader, &mut entry)?;
        sections.push(Section {
            virtual_address: dword(&entry, 12)?,
            raw_size: dword(&entry, 16)?,
            raw_offset: dword(&entry, 20)?,
        });
    }
    let mut image = Image {
        reader,
        length,
        sections,
    };
    image.verify_exports(
        dword(&directories_header, 112)?,
        dword(&directories_header, 116)?,
        expected,
    )?;
    image.imports(
        dword(&directories_header, 120)?,
        dword(&directories_header, 124)?,
    )
}

fn requires_external_crt(name: &str) -> bool {
    ["vcruntime", "ucrtbase", "api-ms-win-crt"]
        .iter()
        .any(|prefix| name.contains(prefix))
        || name.match_indices("msvcp").any(|(index, prefix)| {
            name.as_bytes()
                .get(index + prefix.len())
                .is_some_and(u8::is_ascii_digit)
        })
}

fn parse_machine(value: &OsStr) -> Parsed<u16> {
    let value = value.to_str().ok_or("Invalid PE machine")?;
    u16::from_str_radix(value.strip_prefix("0x").unwrap_or(value), 16)
        .map_err(|_| "Invalid PE machine")
}

fn inspect_file(
    file: &OsStr,
    machine: u16,
    expected: &[&str],
    static_crt: bool,
) -> ReadResult<BTreeSet<String>> {
    let file = fs::File::open(file)?;
    let before = file.metadata()?;
    let imports = inspect(&file, before.len(), machine, expected)?;
    let after = file.metadata()?;
    if before.len() != after.len() || before.modified()? != after.modified()? {
        return Err("DLL changed during PE inspection".into());
    }
    if static_crt && imports.iter().any(|name| requires_external_crt(name)) {
        return Err("Native DLL requires a separately installed VC/UCRT runtime".into());
    }
    Ok(imports)
}

fn inspect_named_exports(
    file: &OsStr,
    machine: u16,
    static_crt: bool,
) -> ReadResult<BTreeSet<String>> {
    let mut symbols = Vec::new();
    io::stdin().read_to_end(&mut symbols)?;
    let symbols = str::from_utf8(&symbols)?;
    let mut expected = if symbols.is_empty() {
        Vec::new()
    } else {
        symbols
            .strip_suffix('\0')
            .ok_or("Expected NUL-terminated export names")?
            .split('\0')
            .collect()
    };
    expected.sort_unstable();

    inspect_file(file, machine, &expected, static_crt)
}

fn inspect_c_header(
    file: &OsStr,
    machine: u16,
    prefix: &OsStr,
    static_crt: bool,
    output: &mut impl Write,
) -> ReadResult<BTreeSet<String>> {
    let prefix = c_header::identifier(prefix).ok_or("A C identifier prefix is required")?;
    let text = io::read_to_string(io::stdin())
        .map_err(|error| format!("Cannot read C header: {error}"))?;
    let header = CHeader::parse(
        &text,
        prefix,
        Some(|name| match name {
            b"_WIN32" => Some(true),
            b"__APPLE__" => Some(false),
            _ => None,
        }),
    );
    let portable = format!("{prefix}abi_version");
    if !header.functions.contains(portable.as_str()) {
        return Err(format!("Declare the public C function {portable}").into());
    }
    let portable_version = header.version(OsStr::new(&portable.to_ascii_uppercase()))?;
    let windows = format!("{prefix}windows_abi_version");
    let windows_version = if header.functions.contains(windows.as_str()) {
        Some(header.version(OsStr::new(&windows.to_ascii_uppercase()))?)
    } else {
        None
    };
    let exports: Vec<_> = header.functions.into_iter().collect();
    let imports = inspect_file(file, machine, &exports, static_crt)?;

    // The version fields precede the exports, followed by an empty field and the imports.
    write!(output, "{portable_version}\0")?;
    if let Some(version) = windows_version {
        write!(output, "{version}")?;
    }
    output.write_all(b"\0")?;
    for name in exports {
        write!(output, "{name}\0")?;
    }
    output.write_all(b"\0")?;
    Ok(imports)
}

fn run() -> ReadResult<()> {
    let arguments: Vec<_> = env::args_os().skip(1).collect();
    let (arguments, static_crt) = match arguments.as_slice() {
        [arguments @ .., flag] if flag == "--require-static-crt" => (arguments, true),
        arguments => (arguments, false),
    };
    let mut output = io::stdout().lock();
    let imports = match arguments {
        [mode, file, machine, prefix] if mode == "--inspect-c-header" => inspect_c_header(
            file,
            parse_machine(machine)?,
            prefix,
            static_crt,
            &mut output,
        )?,
        [mode, ..] if mode == "--inspect-c-header" => {
            return Err("Usage: sdk-windows-pe --inspect-c-header FILE MACHINE_HEX PREFIX [--require-static-crt]".into());
        }
        [file, machine] => inspect_named_exports(file, parse_machine(machine)?, static_crt)?,
        _ => return Err("Usage: sdk-windows-pe FILE MACHINE_HEX [--require-static-crt]".into()),
    };
    for name in imports {
        write!(output, "{name}\0")?;
    }
    output.flush()?;
    Ok(())
}

/// Run the DLL inspection CLI from Cargo or from this standalone source.
pub fn main() -> ExitCode {
    if let Err(error) = run() {
        eprintln!("{error}");
        return if error.is::<io::Error>() {
            ExitCode::FAILURE
        } else {
            ExitCode::from(2)
        };
    }
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;

    fn header_image(machine: u16) -> Vec<u8> {
        let mut image = vec![0; 256];
        image[..2].copy_from_slice(b"MZ");
        image[0x3c..0x40].copy_from_slice(&128_u32.to_le_bytes());
        image[128..132].copy_from_slice(b"PE\0\0");
        image[132..134].copy_from_slice(&machine.to_le_bytes());
        image
    }

    #[test]
    fn reads_only_the_pe_machine_header() -> io::Result<()> {
        for machine in [0x8664, 0xaa64] {
            let mut reader = io::Cursor::new(header_image(machine));
            let header = executable_header(&mut reader)?;
            assert_eq!(header.machine, machine);
            assert_eq!(header.optional_header_offset, 152);
            assert_eq!(reader.position(), 134);
        }
        Ok(())
    }

    #[test]
    fn rejects_truncated_or_unrecognized_pe_headers() {
        let image = header_image(0x8664);
        for length in [63, 128, 133] {
            assert_eq!(
                executable_machine(io::Cursor::new(&image[..length]))
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::UnexpectedEof,
            );
        }
        for (position, value) in [(0, b'N'), (0x3c, 63), (128, b'N')] {
            let mut invalid = image.clone();
            invalid[position] = value;
            assert_eq!(
                executable_machine(io::Cursor::new(invalid))
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::InvalidData,
            );
        }
    }

    #[test]
    fn names_cannot_read_through_the_end_of_their_section() {
        let mut image = Image {
            reader: io::Cursor::new(b"abcd\0"),
            length: 5,
            sections: vec![Section {
                virtual_address: 0x1000,
                raw_offset: 0,
                raw_size: 4,
            }],
        };
        assert_eq!(
            image.name(0x1000, &mut [0; 4096]).unwrap_err().to_string(),
            "Unterminated PE name"
        );
    }

    #[test]
    fn short_names_read_only_the_first_block_and_long_names_can_use_the_rest() {
        let mut bytes = [b'a'; 4096];
        bytes[9] = 0;
        let mut image = Image {
            reader: io::Cursor::new(bytes),
            length: bytes.len() as u64,
            sections: vec![Section {
                virtual_address: 0x1000,
                raw_offset: 0,
                raw_size: bytes.len() as u64,
            }],
        };
        let mut buffer = [0; 4096];
        assert_eq!(image.name(0x1000, &mut buffer).unwrap(), "aaaaaaaaa");
        assert_eq!(image.reader.position(), 64);

        image.reader.get_mut()[9] = b'a';
        image.reader.get_mut()[4095] = 0;
        assert_eq!(image.name(0x1000, &mut buffer).unwrap().len(), 4095);
    }

    #[test]
    fn rva_reads_cannot_cross_the_32_bit_address_space() {
        let mut image = Image {
            reader: io::Cursor::new([1, 2, 3, 4]),
            length: 4,
            sections: vec![Section {
                virtual_address: u64::from(u32::MAX) - 1,
                raw_offset: 0,
                raw_size: 4,
            }],
        };
        let address = u64::from(u32::MAX) - 1;
        assert_eq!(image.read_rva::<2>(address).unwrap(), [1, 2]);
        assert_eq!(image.rva(address, 4), Err(BAD_RVA));
        assert_eq!(image.rva(address + 2, 1), Err(BAD_RVA));
    }

    #[test]
    fn rva_reads_cannot_cross_the_end_of_the_file() {
        let mut image = Image {
            reader: io::Cursor::new([1, 2, 3, 4]),
            length: 4,
            sections: vec![Section {
                virtual_address: 0x1000,
                raw_size: 8,
                raw_offset: 2,
            }],
        };
        assert_eq!(image.read_rva::<2>(0x1000).unwrap(), [3, 4]);
        assert_eq!(image.rva(0x1000, 3), Err(BAD_RVA));
        assert_eq!(image.rva(0x1002, 1), Err(BAD_RVA));
    }
}
