"""An in-memory store with the ``lexical_index`` API, for the hybrid ranking tests.

Its keyword ranking is plain BM25 with exact term counts, the reference the
pgvector store's SQL approximates (``tests/vectorstore/test_pgvector_lexical_live.py``
compares the two).
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

from docsgpt.vectorstore.document_class import Document
from docsgpt.vectorstore.lexical import (
    MAX_POSITIONS,
    LexicalStatus,
    chunk_names,
    document_key,
    name_tokens,
    tokenize,
)

DIM = 64


def embed(text: str) -> List[float]:
    """A deterministic bag-of-words vector: each term hashed into one of ``DIM`` slots, unit length."""
    vector = [0.0] * DIM
    for term in tokenize(text):
        vector[int(hashlib.md5(term.encode()).hexdigest(), 16) % DIM] += 1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class _Embedding:
    calls = 0

    def embed_query(self, text: str) -> List[float]:
        _Embedding.calls += 1
        return embed(text)


class FakeLexicalStore:
    """Chunks in memory, with the index API of ``PGVectorStore``."""

    def __init__(self, chunks: Sequence[tuple], ready: bool = True):
        """Args: chunks as ``(text, metadata)``; their row ids are their positions, from 1."""
        self.rows = [
            {"doc_id": str(index), "text": text, "metadata": dict(metadata)}
            for index, (text, metadata) in enumerate(chunks, start=1)
        ]
        self.terms = {
            row["doc_id"]: Counter(name_tokens(*chunk_names(row["metadata"])) + tokenize(row["text"]))
            for row in self.rows
        }
        self.vectors = {row["doc_id"]: embed(row["text"]) for row in self.rows}
        self.ready = ready
        self._embedding = _Embedding()
        self.calls: List[str] = []

    def capabilities(self):
        return frozenset({"lexical_index", "filtered_search"})

    def _doc(self, row) -> Document:
        return Document(page_content=row["text"], metadata=row["metadata"], doc_id=row["doc_id"])

    def lexical_status(self) -> LexicalStatus:
        lengths = [sum(counts.values()) for counts in self.terms.values()]
        indexed = len(self.rows) if self.ready else len(self.rows) - 1
        return LexicalStatus(len(self.rows), indexed, sum(lengths) / max(len(lengths), 1))

    def lexical_df(self, terms, chunks) -> Dict[str, int]:
        self.calls.append("df")
        return {term: sum(1 for counts in self.terms.values() if counts.get(term)) for term in terms}

    def _in_scope(self, row, doc_keys, doc_ids) -> bool:
        if doc_keys is not None and document_key(row["metadata"]) not in set(doc_keys):
            return False
        if doc_ids is not None and row["metadata"].get("doc_id") not in set(doc_ids):
            return False
        return True

    def lexical_rank(self, weights, select, k, avg_length, doc_keys=None, doc_ids=None):
        self.calls.append("rank")
        avg = max(avg_length, 1.0)
        out = []
        for row in self.rows:
            counts = self.terms[row["doc_id"]]
            if not self._in_scope(row, doc_keys, doc_ids) or not any(counts.get(term) for term in select):
                continue
            length = sum(counts.values())
            score = 0.0
            for term, weight in weights.items():
                tf = min(counts.get(term, 0), MAX_POSITIONS)
                if tf:
                    score += weight * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))
            out.append((self._doc(row), score))
        out.sort(key=lambda pair: (-pair[1], int(pair[0].doc_id)))
        return out[:k]

    def lexical_dense(self, query_vector, k, doc_keys, doc_ids=None):
        self.calls.append("dense_within")
        scored = [
            (self._doc(row), cosine(query_vector, self.vectors[row["doc_id"]]))
            for row in self.rows if self._in_scope(row, doc_keys, doc_ids)
        ]
        scored.sort(key=lambda pair: (-pair[1], int(pair[0].doc_id)))
        return scored[:k]

    def search_with_scores(self, question, k=2, query_vector=None, doc_ids=None, **kwargs):
        self.calls.append("dense")
        vector = query_vector if query_vector is not None else embed(question)
        scored = [
            (self._doc(row), cosine(vector, self.vectors[row["doc_id"]]))
            for row in self.rows if self._in_scope(row, None, doc_ids)
        ]
        scored.sort(key=lambda pair: (-pair[1], int(pair[0].doc_id)))
        return scored[:k]

    def search(self, question, k=2, **kwargs):
        return [doc for doc, _ in self.search_with_scores(question, k, **kwargs)]

    def keyword_search(self, question, k=10, doc_ids=None):
        self.calls.append("keyword")
        return []

    def chunks_of_documents(self, doc_keys, limit=5000) -> List[Dict[str, Any]]:
        wanted = set(doc_keys)
        return [dict(row) for row in self.rows if document_key(row["metadata"]) in wanted][:limit]

    def close(self) -> None:
        pass


def chunk(text: str, doc: str, title: Optional[str] = None, **extra) -> tuple:
    """A ``(text, metadata)`` chunk of document ``doc`` titled ``title`` (default: ``doc``)."""
    return text, {"doc_id": doc, "title": title or doc, "source": f"{doc}.pdf", **extra}
