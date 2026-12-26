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

from docsgpt.vectorstore.document_class import Document, LeanDocument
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


class LeanFakeLexicalStore(FakeLexicalStore):
    """The fake with pgvector's read-late API: lean hits, reads by id, narrow excerpt reads and helper siblings.

    Its rankings are the parent's; only what each hit carries changes, as in
    ``PGVectorStore``. ``siblings`` is how many helper connections are free
    (each ``try_sibling`` takes one until it is closed); ``lean_rows`` makes
    ``excerpt_chunks`` return position-only rows, as the layout read does.
    """

    _executor = None

    #: Main-pool connections the fakes hold now, and the most they held at once (``reset_pool``).
    in_use = 0
    peak = 0
    taken = 0

    @classmethod
    def reset_pool(cls) -> None:
        cls.in_use = cls.peak = cls.taken = 0

    def __init__(self, chunks: Sequence[tuple], ready: bool = True, siblings: int = 4, lean_rows: bool = True):
        super().__init__(chunks, ready=ready)
        self.free = siblings
        self.lean_rows = lean_rows
        self.closed = 0
        self.taken = 0
        self.by_id_reads: List[List[str]] = []
        self.threads: List[str] = []
        self.parent: Optional["LeanFakeLexicalStore"] = None
        self.holding = False

    # -- lean hits --
    @staticmethod
    def _lean(pair, mode) -> tuple:
        doc, score = pair
        if mode == "key":
            metadata = {"doc_id": document_key(doc.metadata)}
        else:
            metadata = {key: value for key, value in doc.metadata.items() if key != "parent_text"}
        return LeanDocument(page_content="", metadata=metadata, doc_id=doc.doc_id), score

    def _note_thread(self):
        import threading

        (self.parent or self).threads.append(threading.current_thread().name)
        self._acquire()

    def _acquire(self) -> None:
        """A read takes a main-pool connection until ``close`` (a sibling's is a helper connection)."""
        if self.parent is None and not self.holding:
            self.holding = True
            LeanFakeLexicalStore.taken += 1
            LeanFakeLexicalStore.in_use += 1
            LeanFakeLexicalStore.peak = max(LeanFakeLexicalStore.peak, LeanFakeLexicalStore.in_use)

    def lexical_rank(self, weights, select, k, avg_length, doc_keys=None, doc_ids=None, lean=None):
        self._note_thread()
        hits = super().lexical_rank(weights, select, k, avg_length, doc_keys=doc_keys, doc_ids=doc_ids)
        return [self._lean(hit, lean) for hit in hits] if lean else hits

    def lexical_dense(self, query_vector, k, doc_keys, doc_ids=None, lean=False):
        self._note_thread()
        hits = super().lexical_dense(query_vector, k, doc_keys, doc_ids=doc_ids)
        return [self._lean(hit, "key") for hit in hits] if lean else hits

    def search_with_scores(self, question, k=2, query_vector=None, doc_ids=None, lean=False, **kwargs):
        self._note_thread()
        hits = super().search_with_scores(question, k, query_vector=query_vector, doc_ids=doc_ids)
        return [self._lean(hit, "meta") for hit in hits] if lean else hits

    def lexical_status(self) -> LexicalStatus:
        self._acquire()
        return super().lexical_status()

    def chunks_of_documents(self, doc_keys, limit=5000) -> List[Dict[str, Any]]:
        self._acquire()
        return super().chunks_of_documents(doc_keys, limit)

    def chunks_by_ids(self, ids) -> Dict[str, Document]:
        self._acquire()
        wanted = [str(chunk_id) for chunk_id in ids]
        (self.parent or self).by_id_reads.append(wanted)
        return {row["doc_id"]: self._doc(row) for row in self.rows if row["doc_id"] in set(wanted)}

    def metadata_by_ids(self, ids) -> Dict[str, Dict[str, Any]]:
        self._acquire()
        wanted = {str(chunk_id) for chunk_id in ids}
        return {
            row["doc_id"]: {key: value for key, value in row["metadata"].items() if key != "parent_text"}
            for row in self.rows if row["doc_id"] in wanted
        }

    # -- narrow excerpt reads --
    def excerpt_chunks(self, doc_keys, keep, limit=5000) -> List[Dict[str, Any]]:
        self._acquire()
        wanted = set(keep)
        out = []
        for row in self.chunks_of_documents(doc_keys, limit):
            key = document_key(row["metadata"])
            if key not in wanted:
                continue
            if self.lean_rows:
                metadata = {"doc_id": key, **{
                    field: row["metadata"][field] for field in ("ordinal", "char_start", "char_end")
                    if isinstance(row["metadata"].get(field), int) and not isinstance(row["metadata"].get(field), bool)
                }}
                out.append({"doc_id": row["doc_id"], "text": row["text"], "metadata": metadata, "_lean": True})
            else:
                metadata = {k: v for k, v in row["metadata"].items() if k != "parent_text"}
                out.append({"doc_id": row["doc_id"], "text": row["text"], "metadata": metadata})
        return out

    def document_first_chunks(self, doc_keys, limit=5000) -> Dict[str, Dict[str, Any]]:
        self._acquire()
        found: Dict[str, Dict[str, Any]] = {}
        for row in self.chunks_of_documents(doc_keys, limit):
            found.setdefault(document_key(row["metadata"]), {
                "metadata": {k: v for k, v in row["metadata"].items() if k != "parent_text"},
            })
        return found

    # -- helper siblings --
    def try_sibling(self):
        root = self.parent or self
        if root.free <= 0:
            return None
        root.free -= 1
        root.taken += 1
        sibling = LeanFakeLexicalStore.__new__(LeanFakeLexicalStore)
        sibling.__dict__.update(self.__dict__)
        sibling.parent = root
        sibling.closed = 0
        sibling.holding = False
        return sibling

    def helper_executor(self):
        from concurrent.futures import ThreadPoolExecutor

        if LeanFakeLexicalStore._executor is None:
            LeanFakeLexicalStore._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fake-helper")
        return LeanFakeLexicalStore._executor

    def close(self) -> None:
        self.closed += 1
        if self.parent is not None and self.closed == 1:
            self.parent.free += 1
        if self.holding:
            self.holding = False
            LeanFakeLexicalStore.in_use -= 1


def chunk(text: str, doc: str, title: Optional[str] = None, **extra) -> tuple:
    """A ``(text, metadata)`` chunk of document ``doc`` titled ``title`` (default: ``doc``)."""
    return text, {"doc_id": doc, "title": title or doc, "source": f"{doc}.pdf", **extra}
