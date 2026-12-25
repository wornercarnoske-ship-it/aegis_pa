from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from aegis_pa.runtime.deadline import DeadlineClient, DeadlineExceeded

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 768

# Worker-process global state (isolated from FastAPI asyncio GIL)
_WORKER_SESS: Any = None
_WORKER_TOK: Any = None
_WORKER_SNAPSHOT: str = ""


def _resolve_granite_snapshot(cache_dir: str) -> Path | None:
    root = Path(cache_dir) / "models--ibm-granite--granite-embedding-311m-multilingual-r2" / "snapshots"
    if not root.is_dir():
        return None
    for snap in sorted(root.iterdir(), reverse=True):
        onnx_file = snap / "onnx" / "model_quint8_avx2.onnx"
        tok_file = snap / "tokenizer.json"
        if onnx_file.is_file() and tok_file.is_file():
            return snap
    return None


def _worker_embed_onnx(snapshot_str: str, texts: list[str]) -> list[list[float]]:
    """Runs inside a dedicated ProcessPoolExecutor worker so ONNX CPU work never blocks asyncio."""
    global _WORKER_SESS, _WORKER_TOK, _WORKER_SNAPSHOT
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    if _WORKER_SESS is None or _WORKER_SNAPSHOT != snapshot_str:
        snap = Path(snapshot_str)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        _WORKER_SESS = ort.InferenceSession(
            str(snap / "onnx" / "model_quint8_avx2.onnx"),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        _WORKER_TOK = Tokenizer.from_file(str(snap / "tokenizer.json"))
        _WORKER_TOK.enable_truncation(max_length=512)
        _WORKER_TOK.enable_padding(pad_id=0, pad_token="<pad>")
        _WORKER_SNAPSHOT = snapshot_str

    encoded = _WORKER_TOK.encode_batch(texts)
    ids = np.array([e.ids for e in encoded], dtype=np.int64)
    mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
    feed = {"input_ids": ids, "attention_mask": mask}
    out = _WORKER_SESS.run(None, feed)[0]
    # Granite ModernBERT uses CLS pooling + L2 normalization
    vecs = out[:, 0, :].astype(np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    vecs = vecs / norms
    return vecs.tolist()


def _deterministic_ngram_embed(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Zero-dependency multilingual char-ngram fallback embedding for offline unit tests."""
    vec = [0.0] * dim
    normed = re.sub(r"\s+", " ", text.lower()).strip()
    if not normed:
        return vec
    tokens: list[str] = []
    # Word tokens + CJK bigrams/unigrams for robust cross-lingual overlap
    for w in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", normed):
        if re.match(r"^[a-z0-9_]+$", w):
            tokens.append(w)
            if len(w) >= 4:
                for i in range(len(w) - 2):
                    tokens.append(w[i : i + 3])
        else:
            for i in range(len(w)):
                tokens.append(w[i])
                if i + 1 < len(w):
                    tokens.append(w[i : i + 2])
    for tok in tokens:
        h = int(hashlib.blake2b(tok.encode("utf-8"), digest_size=4).hexdigest(), 16)
        idx = h % dim
        sign = 1.0 if (h & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


class LocalEmbeddingService:
    """Stateless-ready embedding service (Remote HTTP microservice -> ProcessPool ONNX -> ngram fallback)."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        enable_onnx: bool = True,
        remote_url: str = "",
        remote_api_key: str = "",
        remote_model: str = "ibm-granite/granite-embedding-311m-multilingual-r2",
    ) -> None:
        self.remote_url = remote_url.rstrip("/")
        self.remote_api_key = remote_api_key
        self.remote_model = remote_model
        self._http_client: httpx.AsyncClient | None = (
            DeadlineClient(timeout=10.0, trust_env=False) if self.remote_url else None
        )
        self.snapshot = _resolve_granite_snapshot(str(cache_dir)) if (cache_dir and enable_onnx and not self.remote_url) else None
        self._pool: ProcessPoolExecutor | None = ProcessPoolExecutor(max_workers=1) if self.snapshot else None
        if self.remote_url:
            self.backend_name = "remote-embeddings-http"
        elif self.snapshot:
            self.backend_name = "granite-embedding-311m-onnx"
        else:
            self.backend_name = "deterministic-ngram-fallback"

    @property
    def space(self) -> str:
        return self.backend_name + (":" + self.remote_model if self.remote_url else "")

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return (await self.embed_with_space(texts))[1]

    async def embed_with_space(self, texts: list[str]) -> tuple[str, list[list[float]]]:
        """Keep the actual encoder attached to the batch even during fallback."""
        if not texts:
            return self.backend_name, []
        if self._http_client is not None and self.remote_url:
            try:
                hdrs = {"Content-Type": "application/json"}
                if self.remote_api_key:
                    hdrs["Authorization"] = f"Bearer {self.remote_api_key}"
                resp = await self._http_client.post(
                    f"{self.remote_url}/embeddings",
                    json={"model": self.remote_model, "input": texts},
                    headers=hdrs,
                )
                resp.raise_for_status()
                items = resp.json().get("data") or []
                items.sort(key=lambda x: int(x.get("index", 0)))
                if len(items) == len(texts):
                    return self.space, [list(map(float, item["embedding"])) for item in items]
            except DeadlineExceeded:
                raise
            except Exception as exc:
                logger.warning("Remote embeddings service failed, falling back to local: %s", exc)

        if self._pool is not None and self.snapshot is not None:
            loop = asyncio.get_running_loop()
            try:
                return self.backend_name, await loop.run_in_executor(
                    self._pool, _worker_embed_onnx, str(self.snapshot), texts
                )
            except DeadlineExceeded:
                raise
            except Exception as exc:
                logger.warning("ONNX embedding worker failed, falling back to ngram: %s", exc)
        return "deterministic-ngram-fallback", [_deterministic_ngram_embed(t) for t in texts]

    async def embed_one(self, text: str) -> list[float]:
        res = await self.embed_batch([text])
        return res[0] if res else [0.0] * EMBEDDING_DIM

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        if self._http_client is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._http_client.aclose())
            except RuntimeError:
                pass
            self._http_client = None
