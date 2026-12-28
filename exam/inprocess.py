"""Runs a local GGUF model in this process (llama-cpp-python), one at a time, for the AI experiments.

Same library and same request as the llama.cpp server used by exam/record.py (chat template from the model file,
the JSON schema held to the menu while writing, temperature 0), so answers match the server's.
"""
from __future__ import annotations

import gc
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops.model_files import CANDIDATE_SHA256, FILES, checked, checked_candidate, path_of  # noqa: E402

MODELS = {name: str(path_of(name)) for name in FILES}


class Local:
    def __init__(self, name: str, n_ctx: int = 2048, logprobs: bool = False):
        """logprobs=True keeps every token's scores (n_ctx x vocabulary floats: about 1.2 GB at 2,048 tokens),
        which llama.cpp needs to report how sure the model was. A model not approved yet loads only as a pinned
        candidate (ops/model_files.py), for measuring; the model server never serves one."""
        self.name = name
        # refuses an unsigned, changed or swapped model file before it is opened
        trusted = checked_candidate(name) if name in CANDIDATE_SHA256 else checked(name)
        from llama_cpp import Llama
        self.llm = Llama(model_path=str(trusted.path), n_ctx=n_ctx, n_threads=2, verbose=False, seed=0,
                         logits_all=logprobs)
        trusted.still_same()

    def chat(self, body: dict) -> tuple[dict, float]:
        started = time.perf_counter()
        kwargs = {k: body[k] for k in ("messages", "temperature", "max_tokens", "response_format", "logprobs",
                                       "top_logprobs") if k in body}
        out = self.llm.create_chat_completion(**kwargs)
        return out, time.perf_counter() - started

    def write(self, system: str, user: str, max_tokens: int = 700, temperature: float = 0.7) -> str:
        out = self.llm.create_chat_completion(messages=[{"role": "system", "content": system},
                                                        {"role": "user", "content": user}],
                                              temperature=temperature, max_tokens=max_tokens)
        return out["choices"][0]["message"]["content"]

    def close(self) -> None:
        del self.llm
        gc.collect()
