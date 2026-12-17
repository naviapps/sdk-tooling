//! Read the PE signature and COFF machine without the optional header.

use std::io::{self, Read, Seek, SeekFrom};

pub(crate) const PE_COFF_HEADER_LEN: usize = 24;

pub(crate) fn pe_offset(dos: &[u8; 64]) -> Result<u64, &'static str> {
    if !dos.starts_with(b"MZ") {
        return Err("Missing DOS signature");
    }
    let offset = u32::from_le_bytes(dos[0x3c..].try_into().unwrap());
    if offset < dos.len() as u32 {
        return Err("Invalid PE header offset");
    }
    Ok(u64::from(offset))
}

pub(crate) fn coff_machine(header: &[u8; 6]) -> Result<u16, &'static str> {
    if !header.starts_with(b"PE\0\0") {
        return Err("Missing PE signature");
    }
    Ok(u16::from_le_bytes([header[4], header[5]]))
}

pub(crate) fn read_executable_header(mut reader: impl Read + Seek) -> io::Result<(u64, u16)> {
    let invalid = |error| io::Error::new(io::ErrorKind::InvalidData, error);
    let mut dos = [0; 64];
    reader.read_exact(&mut dos)?;
    let pe = pe_offset(&dos).map_err(invalid)?;
    reader.seek(SeekFrom::Start(pe))?;
    let mut header = [0; 6];
    reader.read_exact(&mut header)?;
    let machine = coff_machine(&header).map_err(invalid)?;
    Ok((pe + PE_COFF_HEADER_LEN as u64, machine))
}
