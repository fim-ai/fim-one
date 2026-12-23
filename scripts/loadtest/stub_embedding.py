"""A local stand-in for an OpenAI-compatible ``/v1/embeddings`` endpoint.

Used only by the load test, so knowledge-base ingestion and retrieval can run
without a model. Each text becomes a deterministic hashed bag-of-characters
vector (character bigrams), L2-normalised, of ``--dim`` floats. The time this
server takes is part of what the retrieve endpoint measures; a real embedding
model's latency is not.

    python scripts/loadtest/stub_embedding.py --port 18299 --dim 1024
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIM = 1024


def embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    s = text or " "
    for i in range(len(s) - 1 if len(s) > 1 else 1):
        h = int.from_bytes(hashlib.blake2b(s[i : i + 2].encode(), digest_size=8).digest(), "little")
        vec[h % DIM] += 1.0 if (h >> 32) & 1 else -1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:  # quiet
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        inputs = body.get("input", [])
        if isinstance(inputs, str):
            inputs = [inputs]
        data = [
            {"object": "embedding", "index": i, "embedding": embed(t)} for i, t in enumerate(inputs)
        ]
        out = json.dumps(
            {"object": "list", "data": data, "model": body.get("model", "stub"),
             "usage": {"prompt_tokens": 0, "total_tokens": 0}}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def main() -> None:
    global DIM
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18299)
    p.add_argument("--dim", type=int, default=1024)
    a = p.parse_args()
    DIM = a.dim
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
