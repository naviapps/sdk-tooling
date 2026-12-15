//! Verify the exports and runtime dependencies of a PE32+ DLL without loading it.

use std::{
    collections::{BTreeSet, HashSet},
    env,
    error::Error,
    fs,
    io::{self, Read, Seek, SeekFrom, Write},
    process::ExitCode,
    str,
};

type Parsed<T> = Result<T, &'static str>;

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

struct Image<'a> {
    data: &'a [u8],
    sections: Vec<Section>,
}

impl<'a> Image<'a> {
    fn rva(&self, address: u64, len: u64) -> Parsed<&'a [u8]> {
        let address_space = (u64::from(u32::MAX) + 1)
            .checked_sub(address)
            .ok_or(BAD_RVA)?;
        for section in &self.sections {
            let Some(delta) = address.checked_sub(section.virtual_address) else {
                continue;
            };
            let available = section.raw_size.saturating_sub(delta).min(address_space);
            if available < len {
                continue;
            }
            let Some(tail) = usize::try_from(section.raw_offset + delta)
                .ok()
                .and_then(|offset| self.data.get(offset..))
            else {
                continue;
            };
            if tail.len() as u64 >= len {
                return Ok(&tail[..available.min(tail.len() as u64) as usize]);
            }
        }
        Err(BAD_RVA)
    }

    fn name(&self, address: u64) -> Parsed<&'a str> {
        let bytes = self.rva(address, 1)?;
        let end = bytes
            .iter()
            .take(4096)
            .position(|&byte| byte == 0)
            .ok_or("Unterminated PE name")?;
        let name = &bytes[..end];
        if !name.is_ascii() {
            return Err("PE name must be ASCII");
        }
        str::from_utf8(name).map_err(|_| "PE name must be ASCII")
    }

    fn verify_exports(&self, rva: u64, size: u64, expected: &[&str]) -> Parsed<()> {
        if rva == 0 || size < 40 {
            return Err("Missing export directory");
        }
        let directory = self.rva(rva, 40)?;
        let functions_count = dword(directory, 20)?;
        let names_count = dword(directory, 24)?;
        let functions = dword(directory, 28)?;
        let names = dword(directory, 32)?;
        let ordinals = dword(directory, 36)?;
        let max_count = self.data.len() as u64 / 4;
        if names_count > max_count || functions_count > max_count {
            return Err("Invalid export count");
        }

        let named = (0..names_count)
            .map(|index| self.name(dword(self.rva(names + index * 4, 4)?, 0)?))
            .collect::<Parsed<Vec<_>>>()?;
        if named != expected {
            return Err("DLL exports differ from the public C header");
        }

        let mut named_ordinals = HashSet::new();
        for index in 0..names_count {
            let ordinal = u64::from(word(self.rva(ordinals + index * 2, 2)?, 0)?);
            if ordinal >= functions_count {
                return Err("Invalid export ordinal");
            }
            named_ordinals.insert(ordinal);
        }
        for ordinal in 0..functions_count {
            let address = dword(self.rva(functions + ordinal * 4, 4)?, 0)?;
            let named = named_ordinals.contains(&ordinal);
            if address == 0 {
                if named {
                    return Err("Named C export has no address");
                }
                continue;
            }
            if !named {
                return Err("Ordinal-only C exports are not allowed");
            }
            if (rva..rva + size).contains(&address) {
                return Err("Forwarded C exports are not allowed");
            }
            self.rva(address, 1)?;
        }
        Ok(())
    }

    fn imports(&self, rva: u64, size: u64) -> Parsed<BTreeSet<String>> {
        if (rva == 0) != (size == 0) {
            return Err("Invalid import directory coverage");
        }
        let mut imports = BTreeSet::new();
        if rva == 0 {
            return Ok(imports);
        }
        for index in 0..size / 20 {
            let descriptor = self.rva(rva + index * 20, 20)?;
            if descriptor[..20].iter().all(|&byte| byte == 0) {
                return Ok(imports);
            }
            imports.insert(self.name(dword(descriptor, 12)?)?.to_ascii_lowercase());
        }
        Err("Unterminated import directory")
    }
}

fn inspect(data: &[u8], machine: u16, expected: &[&str]) -> Parsed<BTreeSet<String>> {
    let pe = pe_offset(&field(data, 0)?)?;
    let header = coff_header(pe, &field(data, pe)?)?;
    let section_count = u64::from(word(data, pe + 6)?);
    let optional_size = u64::from(word(data, pe + 20)?);
    let flags = word(data, pe + 22)?;
    let optional = header.optional_header_offset;
    let table = optional + optional_size;
    if optional_size < 128 || table + section_count * 40 > data.len() as u64 {
        return Err("Truncated PE headers");
    }
    if header.machine != machine || flags & 0x2000 == 0 || word(data, optional)? != 0x20b {
        return Err("Expected a target-native 64-bit DLL");
    }
    let directories = dword(data, optional + 108)?;
    if !(2..=(optional_size - 112) / 8).contains(&directories) {
        return Err("Invalid PE directory count");
    }
    if directories > 13 && field::<8>(data, optional + 112 + 13 * 8)? != [0; 8] {
        return Err("Delay-loaded dependencies are not allowed");
    }

    let sections = (0..section_count)
        .map(|index| {
            let at = table + index * 40;
            Ok(Section {
                virtual_address: dword(data, at + 12)?,
                raw_size: dword(data, at + 16)?,
                raw_offset: dword(data, at + 20)?,
            })
        })
        .collect::<Parsed<_>>()?;
    let image = Image { data, sections };
    image.verify_exports(
        dword(data, optional + 112)?,
        dword(data, optional + 116)?,
        expected,
    )?;
    image.imports(dword(data, optional + 120)?, dword(data, optional + 124)?)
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

fn run() -> Result<(), Box<dyn Error>> {
    let arguments: Vec<_> = env::args_os().skip(1).collect();
    let (file, machine, static_crt) = match arguments.as_slice() {
        [file, machine] => (file, machine, false),
        [file, machine, flag] if flag == "--require-static-crt" => (file, machine, true),
        _ => return Err("Usage: sdk-windows-pe FILE MACHINE_HEX [--require-static-crt]".into()),
    };
    let machine = machine.to_str().ok_or("Invalid PE machine")?;
    let machine = u16::from_str_radix(machine.strip_prefix("0x").unwrap_or(machine), 16)
        .map_err(|_| "Invalid PE machine")?;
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

    let imports = inspect(&fs::read(file)?, machine, &expected)?;
    if static_crt && imports.iter().any(|name| requires_external_crt(name)) {
        return Err("Native DLL requires a separately installed VC/UCRT runtime".into());
    }
    let mut output = io::stdout().lock();
    for name in imports {
        output.write_all(name.as_bytes())?;
        output.write_all(b"\0")?;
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
        let image = Image {
            data: b"abcd\0",
            sections: vec![Section {
                virtual_address: 0x1000,
                raw_offset: 0,
                raw_size: 4,
            }],
        };
        assert_eq!(image.name(0x1000), Err("Unterminated PE name"));
    }

    #[test]
    fn rva_reads_cannot_cross_the_32_bit_address_space() {
        let image = Image {
            data: &[1, 2, 3, 4],
            sections: vec![Section {
                virtual_address: u64::from(u32::MAX) - 1,
                raw_offset: 0,
                raw_size: 4,
            }],
        };
        let address = u64::from(u32::MAX) - 1;
        assert_eq!(image.rva(address, 2), Ok(&[1, 2][..]));
        assert_eq!(image.rva(address, 4), Err(BAD_RVA));
        assert_eq!(image.rva(address + 2, 1), Err(BAD_RVA));
    }
}
