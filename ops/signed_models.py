"""Signed model files (OpenSSF model-signing): the agent starts only with the exact model and prompt it was
tested with.

A model file swapped on disk (a different, or a poisoned, model) or a changed prompt would change every
decision without changing any code. So the model file and the prompt are signed after they pass the exam, and
the agent checks the signature before it starts. Signing here uses a local elliptic-curve key (the
library's own key-based mode); Sigstore's keyless mode works the same way but needs an online identity.

    python -m ops.signed_models sign   <model file> <signature out> <private key pem>
    python -m ops.signed_models verify <model file> <signature>     <public key pem>
"""
from __future__ import annotations

import sys
from pathlib import Path

import model_signing


class ModelNotTrusted(RuntimeError):
    pass


def sign(model: Path, signature: Path, private_key: Path) -> None:
    model_signing.signing.Config().use_elliptic_key_signer(private_key=private_key).sign(model, signature)


def verify(model: Path, signature: Path, public_key: Path) -> None:
    try:
        model_signing.verifying.Config().use_elliptic_key_verifier(public_key=public_key).verify(model, signature)
    except Exception as exc:  # noqa: BLE001  (the library raises several kinds; all mean "do not trust")
        raise ModelNotTrusted(f"{model}: {exc}") from exc


if __name__ == "__main__":
    action, model, sig, key = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
    (sign if action == "sign" else verify)(model, sig, key)
    print(f"{action}: ok")
