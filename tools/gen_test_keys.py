"""Writes the PUBLIC keys that the witness and the bank pin, and the vault's code measurement for the key service.

The seeds below are fixed demo values for the local test stack only (they are in docker-compose.yml and
tests/conftest.py too). A real deployment makes its own, keeps them in a secret store, and never commits them.
Run after any change to the vault's code:  python tools/gen_test_keys.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trust.attest import measure
from trust.pq import HybridSigner

ROOT = Path(__file__).resolve().parents[1]
TEST_SEEDS = {  # demo values, test stack only
    "AEGIS_ED25519_SEED_HEX": "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20",
    "AEGIS_MLDSA_SEED_HEX": "2122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f40",
    "VAULT_ED25519_SEED_HEX": "4142434445464748494a4b4c4d4e4f505152535455565758595a5b5c5d5e5f60",
    "VAULT_MLDSA_SEED_HEX": "6162636465666768696a6b6c6d6e6f707172737475767778797a7b7c7d7e7f80",
}


def main() -> None:
    log = HybridSigner(bytes.fromhex(TEST_SEEDS["AEGIS_ED25519_SEED_HEX"]), bytes.fromhex(TEST_SEEDS["AEGIS_MLDSA_SEED_HEX"]))
    vault = HybridSigner(bytes.fromhex(TEST_SEEDS["VAULT_ED25519_SEED_HEX"]), bytes.fromhex(TEST_SEEDS["VAULT_MLDSA_SEED_HEX"]))
    out = ROOT / "tools" / "test_keys"
    out.mkdir(exist_ok=True)
    (out / "log_pubkeys.txt").write_text("# origin public-keys (pinned by the witness)\n"
                                         f"aegis-audit-log {log.public_keys().encode()}\n")
    (out / "vault_pubkeys.txt").write_text("# key-id public-keys (pinned by the bank's administrator)\n"
                                           f"vault-1 {vault.public_keys().encode()}\n")
    (ROOT / ".env").write_text(f"# The vault code the key service may release keys to (python tools/gen_test_keys.py)\n"
                               f"VAULT_MEASUREMENT={measure(ROOT)}\n")
    print("measurement", measure(ROOT))


if __name__ == "__main__":
    main()
