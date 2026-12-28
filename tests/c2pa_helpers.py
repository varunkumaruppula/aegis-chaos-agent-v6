"""Makes test photos with and without Content Credentials (C2PA), signed by a throwaway test certificate."""
from __future__ import annotations

import datetime
import io
import json

import c2pa
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from PIL import Image, ImageDraw


def _cert(subject: str, issuer_key, issuer_name, key, *, ca: bool) -> x509.Certificate:
    now = datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Aegis test only")])
    b = (x509.CertificateBuilder().subject_name(name).issuer_name(issuer_name or name).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=30))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if ca:
        b = b.add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
    else:
        b = (b.add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
             .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False))
    return b.sign(issuer_key, hashes.SHA256())


def photo(seed: int = 1, size: int = 256) -> bytes:
    """A picture of a 'broken parcel': shapes placed by the seed, so different seeds give different photos."""
    img = Image.new("RGB", (size, size), (235, 225, 205))
    d = ImageDraw.Draw(img)
    for i in range(6):
        x, y = (seed * 37 + i * 53) % (size - 60), (seed * 91 + i * 29) % (size - 60)
        d.rectangle([x, y, x + 40 + (seed * i) % 30, y + 30 + (seed + i) % 40], fill=((seed * 50 + i * 40) % 255, 90, 60))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def recompressed(jpeg: bytes, scale: float = 0.8, quality: int = 60) -> bytes:
    with Image.open(io.BytesIO(jpeg)) as img:
        small = img.resize((int(img.width * scale), int(img.height * scale)))
        buf = io.BytesIO()
        small.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def with_challenge(jpeg: bytes, nonce: str, question_id: str) -> bytes:
    """A photo taken through our camera page: its Content Credentials carry the fresh-photo challenge."""
    return with_content_credentials(jpeg, extra=[{"label": "com.aegis.challenge",
                                                  "data": {"nonce": nonce, "question_id": question_id}}])


def with_content_credentials(jpeg: bytes, extra: list[dict] | None = None) -> bytes:
    ca_key, ee_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = _cert("Aegis test camera CA", ca_key, None, ca_key, ca=True)
    ee = _cert("Aegis test camera", ca_key, ca.subject, ee_key, ca=False)
    chain = ee.public_bytes(serialization.Encoding.PEM) + ca.public_bytes(serialization.Encoding.PEM)
    key_pem = ee_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption())
    signer = c2pa.Signer.from_info(c2pa.C2paSignerInfo(alg=b"es256", sign_cert=chain, private_key=key_pem, ta_url=None))
    manifest = {"claim_generator": "aegis-test/1.0", "title": "parcel.jpg", "format": "image/jpeg",
                "assertions": [{"label": "c2pa.actions", "data": {"actions": [{
                    "action": "c2pa.created",
                    "digitalSourceType": "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture"}]}},
                               *(extra or [])]}
    out = io.BytesIO()
    c2pa.Builder(json.dumps(manifest)).sign(signer, "image/jpeg", io.BytesIO(jpeg), out)
    return out.getvalue()


def edited_after_signing(signed: bytes) -> bytes:
    b = bytearray(signed)
    b[-200] ^= 0xFF
    return bytes(b)
