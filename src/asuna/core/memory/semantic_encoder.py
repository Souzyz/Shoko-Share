"""Lazy, CPU-only sentence encoder. Local files only; never downloads a model."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
from pathlib import Path
from typing import Protocol, Sequence


class EncoderUnavailable(RuntimeError):
    """Local embedding backend missing or invalid; no content in the error."""


Vector = tuple[float, ...]


def normalized(values: Sequence[float], dimensions: int) -> Vector:
    if len(values) != dimensions or dimensions < 1:
        raise ValueError("Invalid embedding dimensions")
    try:
        vector = tuple(float(value) for value in values)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Invalid embedding values") from None
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("Non-finite embedding")
    norm = math.sqrt(sum(value * value for value in vector))
    if not math.isfinite(norm) or norm <= 1e-12:
        raise ValueError("Invalid embedding norm")
    return tuple(value / norm for value in vector)


class MemoryEncoder(Protocol):
    model_id: str
    dimensions: int

    async def encode(self, texts: Sequence[str]) -> tuple[Vector, ...]: ...


class LocalOnnxMemoryEncoder:
    """MiniLM mean pooling. Manifest pins assets; max length is 128 tokens.

    Only weights/tokenizer live on disk. Inputs and vectors are transient, no
    prompts in logs/cache. Cancellation discards a running CPU job's result;
    the bounded native inference itself cannot be preempted by asyncio.
    """
    dimensions = 384

    def __init__(self, directory: Path, *, threads: int = 2) -> None:
        self._directory = directory
        self._threads = max(1, min(threads, 2))
        self._lock = threading.Lock()
        self._session = None
        self._tokenizer = None
        # Fixed identity includes tokenizer, pooling, truncation and asset hashes.
        # Reading a tiny manifest is allowed at construction; weights stay lazy.
        try:
            self._manifest_bytes = (directory / "manifest.json").read_bytes()
            self._manifest = json.loads(self._manifest_bytes)
            if self._manifest["dimensions"] != self.dimensions:
                raise ValueError
            self.model_id = "minilm-mean128-v1:" + hashlib.sha256(self._manifest_bytes).hexdigest()
        except (OSError, ValueError, KeyError, TypeError):
            raise EncoderUnavailable("Local memory model manifest unavailable") from None

    def _load(self) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        for name in ("model.onnx", "tokenizer.json"):
            path = self._directory / name
            expected = self._manifest["sha256"][name]
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise ValueError("Model asset mismatch")
        options = ort.SessionOptions()
        options.intra_op_num_threads = self._threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        session = ort.InferenceSession(str(self._directory / "model.onnx"),
                                      sess_options=options, providers=["CPUExecutionProvider"])
        tokenizer = Tokenizer.from_file(str(self._directory / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=128)
        pad_id = tokenizer.token_to_id("<pad>")
        if pad_id is None:
            raise ValueError("Model padding token missing")
        tokenizer.enable_padding(pad_id=pad_id, pad_token="<pad>")
        self._session, self._tokenizer = session, tokenizer

    def _encode(self, texts: tuple[str, ...]) -> tuple[Vector, ...]:
        import numpy as np

        with self._lock:
            if self._session is None:
                self._load()
            encodings = self._tokenizer.encode_batch(list(texts))
            inputs = {
                "input_ids": np.array([item.ids for item in encodings], dtype=np.int64),
                "attention_mask": np.array([item.attention_mask for item in encodings], dtype=np.int64),
                "token_type_ids": np.array([item.type_ids for item in encodings], dtype=np.int64),
            }
            names = {item.name for item in self._session.get_inputs()}
            output = self._session.run(None, {key: value for key, value in inputs.items() if key in names})[0]
            mask = inputs["attention_mask"][..., None]
            if output.ndim != 3 or output.shape[-1] != self.dimensions:
                raise ValueError("Unexpected model output")
            pooled = (output * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1)
            return tuple(normalized(row, self.dimensions) for row in pooled)

    async def encode(self, texts: Sequence[str]) -> tuple[Vector, ...]:
        batch = tuple(texts)
        if not batch:
            return ()
        if len(batch) > 64 or any(len(text) > 4000 for text in batch):
            raise EncoderUnavailable("Memory embedding input exceeds bounded batch")
        try:
            return await asyncio.to_thread(self._encode, batch)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise EncoderUnavailable("Local memory encoder unavailable") from None
