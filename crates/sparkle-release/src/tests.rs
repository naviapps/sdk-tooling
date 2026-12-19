use super::*;
use ed25519_dalek::{Signer, SigningKey};

// RFC 8032 §7.1 test 2 signs the one-byte message "r".
const PUBLIC_KEY: &str = "PUAXw+hDiVqStwqnTRt+vJyYLM8uxJaMwM1V8Sr0Zgw=";
const SIGNATURE: &str =
    "kqAJqfDUyrhyDoILX2QlQKKye1QWUD+Ps3YiI+vbadoIWsHkPhWZbkWPNhPQ8R2MOHsurrQwKu6wDSkWErsMAA==";
const WRONG_DIGEST: &str = "d380130e372cd3c980076117a5f81044950bb72e73bfcc42144a02a45d6951d8";

fn enclosure(signature: impl Into<String>, length: usize) -> Enclosure {
    Enclosure {
        build: "42".into(),
        length: length as u64,
        signature: signature.into(),
    }
}

#[test]
fn signed_artifact_rejects_changed_bytes_and_invalid_metadata() {
    let release = enclosure(SIGNATURE, 1);
    let digest = Sha256::digest(b"r").into();
    let encoded = format_sha256(&digest);
    assert_eq!(
        release
            .verify_artifact(&b"r"[..], None, Some(PUBLIC_KEY))
            .unwrap(),
        digest
    );
    assert_eq!(
        release
            .verify_artifact(
                &b"r"[..],
                Some(&encoded),
                Some(&format!(" \n{PUBLIC_KEY}\t"))
            )
            .unwrap(),
        digest
    );
    assert!(matches!(
        release.verify_artifact(&b"r"[..], Some(WRONG_DIGEST), Some(PUBLIC_KEY)),
        Err(ArtifactError::Checksum)
    ));
    for key in ["not base64", "cg=="] {
        assert!(matches!(
            release.verify_artifact(&b"r"[..], Some(&encoded), Some(key)),
            Err(ArtifactError::PublicKey)
        ));
    }
    for signature in ["not base64", "cg=="] {
        assert!(matches!(
            enclosure(signature, 1).verify_artifact(&b"r"[..], Some(&encoded), Some(PUBLIC_KEY)),
            Err(ArtifactError::SignatureEncoding)
        ));
    }
    assert!(matches!(
        release.verify_artifact(&b"rr"[..], None, Some(PUBLIC_KEY)),
        Err(ArtifactError::Length)
    ));
    assert!(matches!(
        release.verify_artifact(&b"s"[..], None, Some(PUBLIC_KEY)),
        Err(ArtifactError::SignatureMismatch)
    ));
}

#[test]
fn artifact_digest_covers_every_chunk_and_signing_stops_at_the_declared_length() {
    let bytes = vec![0x73; 3 * 64 * 1024 + 1];
    let digest = Sha256::digest(&bytes).into();
    let encoded = format_sha256(&digest);
    let mut signed = Vec::new();
    assert_eq!(
        check_artifact(
            bytes.as_slice(),
            Some(&encoded),
            bytes.len() as u64,
            |chunk| {
                signed.extend_from_slice(chunk);
            }
        )
        .unwrap(),
        digest
    );
    assert_eq!(signed, bytes);

    let mut signed = Vec::new();
    assert!(matches!(
        check_artifact(bytes.as_slice(), Some(&encoded), 64 * 1024, |chunk| {
            signed.extend_from_slice(chunk);
        }),
        Err(ArtifactError::Length)
    ));
    assert_eq!(signed, bytes[..64 * 1024]);
    assert!(matches!(
        check_artifact(bytes.as_slice(), Some(WRONG_DIGEST), 64 * 1024, |_| {}),
        Err(ArtifactError::Checksum)
    ));
}

#[test]
fn streamed_artifact_keeps_strict_signature_checks_and_checksum_error_order() {
    let bytes = vec![0x73; 3 * 64 * 1024 + 1];
    let digest = format_sha256(&Sha256::digest(&bytes).into());
    let signing_key = SigningKey::from_bytes(&[7; 32]);
    let key = signing_key.verifying_key();
    let signature = signing_key.sign(&bytes);
    let weak_key = VerifyingKey::from_bytes(&[0; 32]).unwrap();
    for (candidate, signature, admitted) in [
        (key, signature, true),
        (weak_key, signature, false),
        (
            key,
            Signature::from_components([0; 32], *signature.s_bytes()),
            false,
        ),
        (
            key,
            Signature::from_components(*signature.r_bytes(), [0xff; 32]),
            false,
        ),
    ] {
        let release = enclosure(STANDARD.encode(signature.to_bytes()), bytes.len());
        let encoded_key = STANDARD.encode(candidate.to_bytes());
        assert_eq!(strict_verifier(&candidate, &signature).is_some(), admitted);
        let result = release.verify_artifact(bytes.as_slice(), Some(&digest), Some(&encoded_key));
        assert_eq!(
            result.is_ok(),
            candidate.verify_strict(&bytes, &signature).is_ok()
        );
        assert!(matches!(
            release.verify_artifact(bytes.as_slice(), Some(WRONG_DIGEST), Some(&encoded_key)),
            Err(ArtifactError::Checksum)
        ));
    }
}
