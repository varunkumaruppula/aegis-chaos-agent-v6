"""The start-up check for model files: nothing loads a model unless its signature checks out first.

ops/signed_models.py can sign and check a model file. Until this module, nothing called it before a model was
loaded, so a swapped file on disk would have been used without a word. Now every way of loading a model goes
through `checked()`:

- exam/inprocess.Local (the experiments) checks before llama.cpp opens the file;
- tools/serve_model.py (the model server the agent talks to) checks before it starts serving;
- exam/finetune.Scorer checks the Hugging Face weights folder and any trained adapter.

After the model is loaded, `still_same()` checks the file was not swapped while it was being checked
(same device, inode, size and change time). A file that fails either check raises ModelNotTrusted.

Where the files and signatures are can be changed with AEGIS_MODEL_DIR, AEGIS_MODEL_SIGNATURES and
AEGIS_MODEL_PUBLIC_KEY (the tests use these). The private key is never in the repo.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ops.signed_models import ModelNotTrusted, verify

ROOT = Path(__file__).resolve().parents[1]

# The model names used everywhere in the project, and the file each one is.
FILES = {
    "qwen2.5-0.5b-instruct-q8": "qwen2.5-0.5b-q8.gguf",
    "qwen2.5-1.5b-instruct-q6": "qwen2.5-1.5b-q6.gguf",
    "qwen3-4b-instruct": "qwen3-4b.gguf",
    "phi-3-mini-4k-instruct-q4": "Phi-3-mini-4k-instruct-q4.gguf",
    "smollm2-1.7b-instruct-q4": "smollm2-1.7b-instruct-q4_k_m.gguf",
}

# Candidates: models being measured, not yet approved. They are never signed and never served; an experiment may
# load one only if the file is exactly the publisher's (its SHA-256 as published with the download).
CANDIDATE_SHA256 = {
    "phi-3-mini-4k-instruct-q4": "8a83c7fb9049a9b2e92266fa7ad04933bb53aa1e85136b7b30f1b8000ff2edef",  # microsoft/Phi-3-mini-4k-instruct-gguf
    "smollm2-1.7b-instruct-q4": "decd2598bc2c8ed08c19adc3c8fdd461ee19ed5708679d1c54ef54a5a30d4f33",  # HuggingFaceTB/SmolLM2-1.7B-Instruct-GGUF
}


def model_dir() -> Path:
    return Path(os.environ.get("AEGIS_MODEL_DIR", "/home/claude/dl/models"))


def signature_dir() -> Path:
    return Path(os.environ.get("AEGIS_MODEL_SIGNATURES", ROOT / "results" / "model_signatures"))


def public_key() -> Path:
    return Path(os.environ.get("AEGIS_MODEL_PUBLIC_KEY", signature_dir() / "public_key.pem"))


def path_of(name: str) -> Path:
    if name not in FILES:
        raise ModelNotTrusted(f"{name}: not a known model name")
    return model_dir() / FILES[name]


def _stamp(path: Path) -> tuple:
    """What changes when a file is replaced or rewritten. For a folder, the same for every file inside it."""
    paths = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
    return tuple((str(p), (s := p.stat()).st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for p in paths)


@dataclass(frozen=True)
class TrustedFile:
    path: Path
    signature: Path
    stamp: tuple

    def still_same(self) -> None:
        """Call after loading: refuses a file that was swapped or touched between the check and the load."""
        if _stamp(self.path) != self.stamp:
            raise ModelNotTrusted(f"{self.path}: changed on disk after its signature was checked")


def checked(model: str | Path, *, signature: Path | None = None) -> TrustedFile:
    """A model name ('qwen2.5-1.5b-instruct-q6') or a path. Raises ModelNotTrusted unless the signature is good."""
    path = path_of(model) if isinstance(model, str) and model in FILES else Path(model)
    if not path.exists():
        raise ModelNotTrusted(f"{path}: no such model file")
    signature = signature or signature_dir() / f"{path.name}.sig"
    if not signature.exists():
        raise ModelNotTrusted(f"{path}: no signature at {signature}; sign it after it passes the exam")
    stamp = _stamp(path)
    verify(path, signature, public_key())
    return TrustedFile(path, signature, stamp)


def checked_candidate(name: str) -> TrustedFile:
    """For measuring a model that is not approved yet: the exact file its publisher published, nothing more."""
    import hashlib
    if name not in CANDIDATE_SHA256:
        raise ModelNotTrusted(f"{name}: not a pinned candidate")
    path = path_of(name)
    if not path.exists():
        raise ModelNotTrusted(f"{path}: no such model file")
    stamp = _stamp(path)
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 22), b""):
            digest.update(block)
    if digest.hexdigest() != CANDIDATE_SHA256[name]:
        raise ModelNotTrusted(f"{path}: not the publisher's file (SHA-256 differs)")
    return TrustedFile(path, Path("(publisher checksum)"), stamp)
