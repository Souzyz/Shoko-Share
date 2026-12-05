"""Optional semantic retrieval inside the existing encrypted memory boundary.

An index is derived, versioned ciphertext. Only rows allowed for this query
are read/decrypted; missing vectors are built in small CPU batches locally.
No background sweep of private memories, plaintext vector store, model calls
to a cloud service or permanent decrypted cache. An unavailable model returns
None so the caller retains its existing lexical behavior honestly.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field

from asuna.core.memory.access import ALLOWED_SENSITIVITIES
from asuna.core.memory.envelope import MemoryEnvelopeCrypto, MemoryEnvelopeError
from asuna.core.memory.models import MemoryAccessContext, MemoryClass, Sensitivity
from asuna.core.memory.semantic_encoder import EncoderUnavailable, MemoryEncoder, Vector, normalized
from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.storage.repos.memories import MemoryRow
from asuna.storage.repos.memory_semantic import MemorySemanticRepo

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SemanticSearchResult:
    rows: tuple[MemoryRow, ...] = field(repr=False)
    scored_ids: frozenset[str] = field(repr=False)
    scanned: int
    indexed: int
    complete: bool


class MemorySemanticRetrieval:
    def __init__(self, repo: MemorySemanticRepo, crypto: FieldCrypto, encoder: MemoryEncoder,
                 *, min_score: float = .42, max_scanned: int = 512,
                 max_new_vectors: int = 32) -> None:
        if not math.isfinite(min_score) or not 0 <= min_score <= 1:
            raise ValueError("Invalid semantic threshold")
        if not 1 <= max_scanned <= 10000 or not 1 <= max_new_vectors <= 64:
            raise ValueError("Invalid semantic search bounds")
        self._repo, self._crypto, self._encoder = repo, crypto, encoder
        self._envelope = MemoryEnvelopeCrypto(crypto)
        self._threshold, self._scan_limit, self._new_limit = min_score, max_scanned, max_new_vectors

    @staticmethod
    def _binding(row: MemoryRow, model_id: str) -> dict:
        return dict(schema=1, field="memory_semantic", memory_id=row.id,
                    owner_id=row.owner_id, row_version=row.row_version,
                    memory_class=row.class_, sensitivity=row.sensitivity,
                    category=row.category_general, model_id=model_id,
                    source_sha256=hashlib.sha256(row.content_ciphertext).hexdigest())

    def _seal(self, row: MemoryRow, vector: Vector) -> bytes:
        vector = normalized(vector, self._encoder.dimensions)
        return self._crypto.encrypt(json.dumps(
            {**self._binding(row, self._encoder.model_id), "vector": vector},
            separators=(",", ":"), allow_nan=False).encode("utf-8"))

    def _open(self, row: MemoryRow, payload: bytes) -> Vector | None:
        try:
            data = json.loads(self._crypto.decrypt(payload))
            binding = self._binding(row, self._encoder.model_id)
            if any(data.get(key) != value for key, value in binding.items()):
                return None
            return normalized(data["vector"], self._encoder.dimensions)
        except (DecryptionError, ValueError, TypeError, KeyError, AttributeError):
            return None

    async def search(self, context: MemoryAccessContext, query: str,
                     *, limit: int = 24) -> SemanticSearchResult | None:
        """None means backend unavailable, empty rows means no sufficient match.

        Results carry the *same* source MemoryRow/version for the existing
        retrieval/envelope/provenance path. No synthesized memory is produced.
        """
        if not query.strip():
            return SemanticSearchResult((), frozenset(), 0, 0, True)
        allowed = ALLOWED_SENSITIVITIES[context.access_intent]
        category = None if context.requested_category is None else context.requested_category.value
        scores: list[tuple[float, MemoryRow]] = []
        scored: set[str] = set()
        scanned = indexed = 0
        complete = True
        cursor = ""
        try:
            query_vectors = await self._encoder.encode((query,))
            if len(query_vectors) != 1:
                raise EncoderUnavailable("Invalid query embedding batch")
            query_vector = normalized(query_vectors[0], self._encoder.dimensions)
            while scanned < self._scan_limit:
                page_limit = min(64, self._scan_limit - scanned)
                page = await self._repo.eligible_page(
                    context.owner_id, self._encoder.model_id,
                    sensitivities=tuple(item.value for item in allowed),
                    category=category, after_id=cursor, limit=page_limit)
                if not page:
                    break
                scanned += len(page)
                cursor = page[-1].memory.id
                vectors: list[tuple[MemoryRow, Vector]] = []
                missing: list[tuple[MemoryRow, str]] = []
                for item in page:
                    row = item.memory
                    # SQL is a candidate filter, never the authority.
                    if (row.owner_id != context.owner_id or row.status != "active"
                            or row.sensitivity not in tuple(s.value for s in allowed)
                            or (category is not None and row.category_general != category)):
                        continue
                    if item.payload is not None:
                        vector = self._open(row, item.payload)
                        if vector is not None:
                            vectors.append((row, vector))
                            continue
                    if indexed + len(missing) >= self._new_limit:
                        complete = False
                        continue
                    try:
                        memory = self._envelope.open(
                            row.content_ciphertext, expected_memory_id=row.id,
                            expected_owner=row.owner_id, expected_class=MemoryClass(row.class_),
                            expected_sensitivity=Sensitivity(row.sensitivity))
                    except (MemoryEnvelopeError, ValueError):
                        continue
                    missing.append((row, memory.content))
                if missing:
                    encoded = await self._encoder.encode(tuple(content for _, content in missing))
                    if len(encoded) != len(missing):
                        raise EncoderUnavailable("Invalid memory embedding batch")
                    for (row, _), vector in zip(missing, encoded, strict=True):
                        vector = normalized(vector, self._encoder.dimensions)
                        # Even a late encode whose CAS loses must not return
                        # via the lexical fallback with the old source row.
                        scored.add(row.id)
                        if await self._repo.put_if_current(row, self._encoder.model_id, self._seal(row, vector)):
                            vectors.append((row, vector))
                            indexed += 1
                for row, vector in vectors:
                    scored.add(row.id)
                    score = sum(a * b for a, b in zip(query_vector, vector, strict=True))
                    if score >= self._threshold:
                        scores.append((score, row))
                if len(page) < page_limit:
                    break
            else:
                complete = False  # conservative; at least one more page may exist
        except (EncoderUnavailable, ValueError):
            logger.info("Semantic memory unavailable; using lexical retrieval.")
            return None
        # Stable tie-breaker; no floating, wall-clock or randomized ranking.
        scores.sort(key=lambda item: (-round(item[0], 8), item[1].id))
        selected: list[MemoryRow] = []
        for _, row in scores:
            if await self._repo.still_current(row):
                selected.append(row)
            if len(selected) >= limit:
                break
        return SemanticSearchResult(tuple(selected), frozenset(scored), scanned, indexed, complete)
