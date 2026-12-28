"""Starts the model server the agent talks to, but only for a model file whose signature checks out.

    python3 tools/serve_model.py qwen2.5-1.5b-instruct-q6 --port 8090
    python3 tools/serve_model.py qwen2.5-1.5b-instruct-q6 --check-only      # check the signature and stop

The server is llama-cpp-python's OpenAI-compatible server, started in this process, so the file that is checked
is the file that is served: after the model is loaded, the file is checked again for a swap (ops/model_files.py).
Exit code 3 means the model was not trusted and nothing was served. The server's own config-file switch
(CONFIG_FILE) is removed, because it could name a different model file than the one checked.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ops.model_files import FILES, checked  # noqa: E402
from ops.signed_models import ModelNotTrusted  # noqa: E402

NOT_TRUSTED = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("model", choices=sorted(FILES))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--n-ctx", type=int, default=2048)
    ap.add_argument("--logprobs", action="store_true", help="keep token scores, for 'how sure was it'")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args(argv)
    os.environ.pop("CONFIG_FILE", None)
    try:
        trusted = checked(args.model)
    except ModelNotTrusted as exc:
        print(f"NOT SERVING: {exc}", file=sys.stderr)
        return NOT_TRUSTED
    print(f"signature good: {trusted.path.name} ({trusted.signature.name})")
    if args.check_only:
        return 0
    import uvicorn
    from llama_cpp.server.app import create_app
    from llama_cpp.server.settings import ModelSettings, ServerSettings
    app = create_app(server_settings=ServerSettings(host=args.host, port=args.port),
                     model_settings=[ModelSettings(model=str(trusted.path), model_alias=args.model, n_ctx=args.n_ctx,
                                                   n_threads=2, seed=0, logits_all=args.logprobs, verbose=False)])
    try:
        trusted.still_same()  # the model is loaded now; refuse if the file changed while it was being checked
    except ModelNotTrusted as exc:
        print(f"NOT SERVING: {exc}", file=sys.stderr)
        return NOT_TRUSTED
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
