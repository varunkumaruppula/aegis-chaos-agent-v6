"""Photo checks (idea 20): the same picture sent for different claims, and where a picture came from.

1. A perceptual hash (pHash: the 8x8 lowest frequencies of a 32x32 grey copy, by DCT) stays almost the same
   when a photo is resized, recompressed or slightly brightened. A new photo within 10 bits of one already sent
   for a different ticket is flagged: the same picture of a broken parcel, used twice.
2. Provenance: if the photo carries a C2PA manifest (Content Credentials), it is read and checked with the
   official c2pa library. "valid" means the signed record of how the picture was made is intact; "invalid" means
   the picture was changed after it was signed. Most phone photos today carry none: "none" is normal and is not
   held against the customer. The signer's certificate is not on a trust list here, so "valid" says the record
   is intact, not who made it.
"""
from __future__ import annotations

import io
import json

import numpy as np
from PIL import Image
from psycopg_pool import AsyncConnectionPool

MATCH_BITS = 10


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n)
    m = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / (2 * n))
    m[0] *= 1 / np.sqrt(2)
    return m * np.sqrt(2 / n)


_D32 = _dct_matrix(32)


def phash(image_bytes: bytes) -> int:
    with Image.open(io.BytesIO(image_bytes)) as img:
        grey = np.asarray(img.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
    low = (_D32 @ grey @ _D32.T)[:8, :8].flatten()
    bits = low > np.median(low[1:])
    return int("".join("1" if b else "0" for b in bits), 2)


def distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


CHALLENGE_LABEL = "com.aegis.challenge"  # the assertion our camera page adds when we ask for a fresh photo


def challenge_in(image_bytes: bytes, mime: str = "image/jpeg") -> dict | None:
    """The fresh-photo challenge inside the photo's Content Credentials, only if the signed record is intact.
    A code in an edited or unsigned photo counts for nothing."""
    try:
        import c2pa
        store = json.loads(c2pa.Reader(mime, io.BytesIO(image_bytes)).json())
    except Exception:  # noqa: BLE001  (no manifest, bad data or no library: no challenge)
        return None
    if store.get("validation_state") != "Valid":
        return None
    active = store.get("manifests", {}).get(store.get("active_manifest"), {})
    return next((a.get("data") for a in active.get("assertions", []) if a.get("label") == CHALLENGE_LABEL), None)


def provenance(image_bytes: bytes, mime: str = "image/jpeg") -> str:
    """'valid', 'invalid' or 'none'."""
    try:
        import c2pa
    except ImportError:
        return "unchecked"
    try:
        store = json.loads(c2pa.Reader(mime, io.BytesIO(image_bytes)).json())
    except Exception:  # noqa: BLE001  (the library raises its own error types for 'no manifest' and bad data)
        return "none"
    return "valid" if store.get("validation_state") == "Valid" else "invalid"


async def check_photo(pool: AsyncConnectionPool, *, photo_id: str, ticket_id: str, customer_ref: str,
                      image_bytes: bytes, mime: str = "image/jpeg") -> dict:
    """Stores the photo's fingerprint (never the photo) and reports earlier near-copies from other tickets."""
    h = phash(image_bytes)
    prov = provenance(image_bytes, mime)
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT photo_id, ticket_id, customer_ref, phash_hex FROM agent.photo_hashes "
                                         "WHERE ticket_id <> %s", (ticket_id,))).fetchall()
        reused = [{"photo_id": r[0], "ticket_id": r[1], "same_customer": r[2] == customer_ref,
                   "bits_apart": distance(h, int(r[3], 16))} for r in rows if distance(h, int(r[3], 16)) <= MATCH_BITS]
        flagged = bool(reused) or prov == "invalid"
        await conn.execute("INSERT INTO agent.photo_hashes (photo_id, ticket_id, customer_ref, phash_hex, provenance, "
                           "flagged) VALUES (%s, %s, %s, %s, %s, %s)",
                           (photo_id, ticket_id, customer_ref, f"{h:016x}", prov, flagged))
        await conn.commit()
    return {"phash": f"{h:016x}", "provenance": prov, "reused_from": reused, "needs_a_person": flagged}


async def ticket_has_flagged_photo(conn, ticket_id: str) -> bool:
    """The agent asks this before deciding: a reused or edited photo stops the automatic path (idea 20)."""
    row = await (await conn.execute("SELECT bool_or(flagged) FROM agent.photo_hashes WHERE ticket_id = %s",
                                    (ticket_id,))).fetchone()
    return bool(row and row[0])
