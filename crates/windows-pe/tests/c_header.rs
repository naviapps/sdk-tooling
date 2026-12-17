use std::{
    env, fs,
    io::{ErrorKind, Write},
    path::PathBuf,
    process::{self, Command, Output, Stdio},
    sync::atomic::{AtomicUsize, Ordering},
};

static NEXT: AtomicUsize = AtomicUsize::new(0);

fn place(image: &mut [u8], offset: usize, bytes: &[u8]) {
    image[offset..offset + bytes.len()].copy_from_slice(bytes);
}

struct Fixture(PathBuf);

impl Fixture {
    fn new(machine: u16, exports: &[&str], import: &[u8]) -> Self {
        let mut image = [0; 2048];
        place(&mut image, 0, b"MZ");
        place(&mut image, 0x3c, &0x80_u32.to_le_bytes());
        place(&mut image, 0x80, b"PE\0\0");
        place(&mut image, 0x84, &machine.to_le_bytes());
        place(&mut image, 0x86, &1_u16.to_le_bytes()); // One section.
        place(&mut image, 0x94, &128_u16.to_le_bytes()); // Optional header.
        place(&mut image, 0x96, &0x2000_u16.to_le_bytes()); // DLL.
        place(&mut image, 0x98, &0x20b_u16.to_le_bytes()); // PE32+.
        for (offset, value) in [
            (0x104, 2),      // Directory count.
            (0x108, 0x1000), // Export directory.
            (0x10c, 0x100),
            (0x110, 0x1200), // Import directory.
            (0x114, 40),
            (0x124, 0x1000), // Section RVA.
            (0x128, 0x600),  // Section size.
            (0x12c, 0x200),  // Section file offset.
            (0x214, exports.len() as u32),
            (0x218, exports.len() as u32),
            (0x21c, 0x1100), // Export addresses.
            (0x220, 0x1120), // Export names.
            (0x224, 0x1140), // Export ordinals.
            (0x40c, 0x1280), // Import name.
        ] {
            place(&mut image, offset, &value.to_le_bytes());
        }
        for (i, name) in exports.iter().enumerate() {
            let name_offset = 0x350 + i * 0x40;
            place(&mut image, 0x300 + i * 4, &0x1400_u32.to_le_bytes());
            place(
                &mut image,
                0x320 + i * 4,
                &(name_offset as u32 + 0xe00).to_le_bytes(),
            );
            place(&mut image, 0x340 + i * 2, &(i as u16).to_le_bytes());
            place(&mut image, name_offset, name.as_bytes());
        }
        place(&mut image, 0x480, import);
        loop {
            let directory = env::temp_dir().join(format!(
                "sdk-windows-pe-{}-{}",
                process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            match fs::create_dir(&directory) {
                Ok(()) => {
                    let fixture = Self(directory);
                    fs::write(fixture.0.join("fixture.dll"), image).unwrap();
                    return fixture;
                }
                Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("Could not create an isolated PE fixture: {error}"),
            }
        }
    }

    fn inspect(&self, machine: &str, header: &[u8]) -> Output {
        let mut inspector = Command::new(env!("CARGO_BIN_EXE_sdk-windows-pe"))
            .arg("--inspect-c-header")
            .arg(self.0.join("fixture.dll"))
            .args([machine, "fixture_", "--require-static-crt"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        inspector.stdin.take().unwrap().write_all(header).unwrap();
        inspector.wait_with_output().unwrap()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn verifies_sorted_exports_and_imports_with_an_optional_windows_abi() {
    let fixture = Fixture::new(
        0xaa64,
        &["fixture_abi_version", "fixture_windows_abi_version"],
        b"KERNEL32.dll",
    );
    let output = fixture.inspect(
        "aa64",
        b"#define FIXTURE_WINDOWS_ABI_VERSION 3U\n\
          uint32_t fixture_windows_abi_version(void);\n\
          #define FIXTURE_ABI_VERSION 17u\n\
          uint32_t fixture_abi_version /**/ (void);\n",
    );
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(
        output.stdout,
        b"17\x003\0fixture_abi_version\0fixture_windows_abi_version\0\0kernel32.dll\0"
    );

    let fixture = Fixture::new(0x8664, &["fixture_abi_version"], b"KERNEL32.dll");
    let output = fixture.inspect(
        "8664",
        b"#define FIXTURE_ABI_VERSION 2u\n\
          #define FIXTURE_WINDOWS_ABI_VERSION 0\n\
          // uint32_t fixture_windows_abi_version(void);\n\
          uint32_t fixture_abi_version(void);\n",
    );
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(output.stdout, b"2\0\0fixture_abi_version\0\0kernel32.dll\0");
}

#[test]
fn verifies_only_windows_visible_declarations_from_portable_and_companion_headers() {
    let headers = br#"
#ifndef FIXTURE_H
#define FIXTURE_H
#ifdef __cplusplus
extern "C" {
#endif
#if defined(__APPLE__)
#define FIXTURE_ABI_VERSION 99
void fixture_macos_open(void);
#ifdef _WIN32
void fixture_macos_nested(void);
#endif
#elif defined(_WIN32)
#define FIXTURE_ABI_VERSION 17u
uint32_t fixture_abi_version(void);
#else
void fixture_other_open(void);
#endif
#ifdef __cplusplus
}
#endif
#endif

#ifndef FIXTURE_WINDOWS_H
#define FIXTURE_WINDOWS_H
#ifdef _WIN32
#define FIXTURE_WINDOWS_ABI_VERSION 3u
// void fixture_commented_out(void);
uint32_t fixture_windows_abi_version(void);
#endif
#endif
"#;
    let fixture = Fixture::new(
        0x8664,
        &["fixture_abi_version", "fixture_windows_abi_version"],
        b"KERNEL32.dll",
    );
    let output = fixture.inspect("8664", headers);
    assert!(output.status.success(), "{output:?}");
    assert_eq!(
        output.stdout,
        b"17\x003\0fixture_abi_version\0fixture_windows_abi_version\0\0kernel32.dll\0"
    );

    let fixture = Fixture::new(
        0x8664,
        &["fixture_abi_version", "fixture_macos_open"],
        b"KERNEL32.dll",
    );
    let output = fixture.inspect("8664", headers);
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty());
    assert_eq!(
        String::from_utf8(output.stderr).unwrap().trim(),
        "DLL exports differ from the public C header"
    );
}

#[test]
fn rejects_bad_header_contracts_and_invalid_images_without_output() {
    let fixture = Fixture::new(0x8664, &["fixture_abi_version"], b"VCRUNTIME140.dll");
    let portable = "uint32_t fixture_abi_version(void);\n";
    let valid = format!("{portable}#define FIXTURE_ABI_VERSION 2u\n");
    for (machine, header, diagnostic) in [
        (
            "8664",
            b"#define FIXTURE_ABI_VERSION 2u\n".to_vec(),
            "Declare the public C function fixture_abi_version",
        ),
        (
            "8664",
            format!("{portable}#define FIXTURE_ABI_VERSION 0u\n").into_bytes(),
            "Declare one positive uint32 ABI version in FIXTURE_ABI_VERSION",
        ),
        (
            "8664",
            format!("{valid}uint32_t fixture_windows_abi_version(void);\n#define FIXTURE_WINDOWS_ABI_VERSION 0\n").into_bytes(),
            "Declare one positive uint32 ABI version in FIXTURE_WINDOWS_ABI_VERSION",
        ),
        (
            "8664",
            format!("{valid}uint32_t fixture_extra(void);\n").into_bytes(),
            "DLL exports differ from the public C header",
        ),
        ("aa64", valid.as_bytes().to_vec(), "Expected a target-native 64-bit DLL"),
        (
            "8664",
            valid.into_bytes(),
            "Native DLL requires a separately installed VC/UCRT runtime",
        ),
    ] {
        let output = fixture.inspect(machine, &header);
        assert_eq!(output.status.code(), Some(2), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert_eq!(String::from_utf8(output.stderr).unwrap().trim(), diagnostic);
    }
}
