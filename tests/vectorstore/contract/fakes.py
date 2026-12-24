"""In-memory stand-ins for the clients of the basic stores whose servers can't run in a test.

Elasticsearch and MongoDB Atlas need a server (Atlas ``$vectorSearch`` has no
local mode), so the contract suite runs them against these fakes. Each one
answers only the calls its store makes, the way the server would: documents
kept as stored, filters by source, kNN ranked by cosine. A fake that accepted
anything would let a store claim what it fails, so they keep to the shapes
the stores send and raise on anything else.
"""

from __future__ import annotations

import copy
import itertools
import math
import sys
import types
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List


def cosine(a: List[float], b: List[float]) -> float:
    """Cosine similarity of two vectors (0 when either is zero)."""
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


class FakeElasticsearch:
    """The part of ``elasticsearch.Elasticsearch`` ``ElasticsearchStore`` uses, on one index."""

    def __init__(self) -> None:
        self.docs: Dict[str, Dict[str, Any]] = {}
        # Deleted without a refresh: a search or scan still finds them until the next one.
        self.unrefreshed: Dict[str, Dict[str, Any]] = {}
        self._indices: set = set()
        self.indices = types.SimpleNamespace(exists=self._exists, create=self._create)

    def _exists(self, index: str) -> bool:
        return index in self._indices

    def _create(self, index: str, **_settings: Any) -> None:
        self._indices.add(index)

    @staticmethod
    def _source_of(doc: Dict[str, Any]) -> Any:
        return (doc.get("metadata") or {}).get("source_id")

    def _matches(self, doc_id: str, doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
        """Whether a document matches the query shapes the store sends (match, term, ids, bool filter)."""
        if "bool" in query:
            return all(self._matches(doc_id, doc, clause) for clause in query["bool"]["filter"])
        if "ids" in query:
            return doc_id in set(query["ids"]["values"])
        for kind in ("match", "term"):
            if kind in query:
                [(field, value)] = query[kind].items()
                if field != "metadata.source_id.keyword":
                    raise AssertionError(f"unexpected {kind} field {field}")
                return self._source_of(doc) == value
        raise AssertionError(f"unexpected query {query}")

    def index_actions(self, actions: List[Dict[str, Any]]) -> int:
        """Store bulk ``index`` actions, as ``helpers.bulk`` would."""
        for action in actions:
            assert action["_op_type"] == "index"
            self._indices.add(action["_index"])
            self.docs[action["_id"]] = copy.deepcopy(
                {"text": action["text"], "vector": action["vector"], "metadata": action["metadata"]}
            )
        return len(actions)

    def scan(self, query: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
        """Every matching document as a hit, as ``helpers.scan`` would."""
        for doc_id, doc in [*self.docs.items(), *self.unrefreshed.items()]:
            if self._matches(doc_id, doc, query["query"]):
                yield {"_id": doc_id, "_source": copy.deepcopy({"text": doc["text"], "metadata": doc["metadata"]})}

    def search(self, index: str, knn: Dict[str, Any], size: int) -> Dict[str, Any]:
        """A filtered kNN search; the score is Elasticsearch's for ``cosine``, ``(1 + cos) / 2``."""
        assert knn["num_candidates"] >= knn["k"]
        candidates = [
            (doc_id, doc) for doc_id, doc in self.docs.items()
            if all(self._matches(doc_id, doc, clause) for clause in knn["filter"])
        ]
        ranked = sorted(candidates, key=lambda item: cosine(knn["query_vector"], item[1]["vector"]), reverse=True)
        hits = [
            {
                "_id": doc_id,
                "_score": (1 + cosine(knn["query_vector"], doc["vector"])) / 2,
                "_source": copy.deepcopy({"text": doc["text"], "metadata": doc["metadata"]}),
            }
            for doc_id, doc in ranked[: min(size, knn["k"])]
        ]
        return {"hits": {"hits": hits}}

    def delete_by_query(self, index: str, query: Dict[str, Any], refresh: Any = None) -> Dict[str, int]:
        doomed = [doc_id for doc_id, doc in self.docs.items() if self._matches(doc_id, doc, query)]
        for doc_id in doomed:
            self.unrefreshed[doc_id] = self.docs.pop(doc_id)
        if refresh:
            self.unrefreshed.clear()
        return {"deleted": len(doomed)}

    #: The one script the store runs through ``update_by_query``: dropping a chunk's parent window.
    REMOVE_PARENT = "ctx._source.metadata.remove('parent_text')"

    def update_by_query(
        self, index: str, query: Dict[str, Any], script: Dict[str, Any], refresh: Any = None,
    ) -> Dict[str, Any]:
        """Run the parent-window removal script on every matching document."""
        assert script == {"lang": "painless", "source": self.REMOVE_PARENT}, f"unexpected script {script}"
        matched = [doc for doc_id, doc in self.docs.items() if self._matches(doc_id, doc, query)]
        for doc in matched:
            (doc.get("metadata") or {}).pop("parent_text", None)
        return {"updated": len(matched), "timed_out": False, "failures": []}


@contextmanager
def elasticsearch_modules(client: FakeElasticsearch) -> Iterator[None]:
    """Install ``elasticsearch`` and ``elasticsearch.helpers`` modules whose helpers act on ``client``."""
    package = types.ModuleType("elasticsearch")
    helpers = types.ModuleType("elasticsearch.helpers")

    class BulkIndexError(Exception):
        errors: list = []

    def bulk(es: FakeElasticsearch, actions: List[Dict[str, Any]], **_kwargs: Any):
        return es.index_actions(list(actions)), 0

    def scan(es: FakeElasticsearch, index: str, query: Dict[str, Any], **_kwargs: Any):
        return es.scan(query)

    helpers.BulkIndexError, helpers.bulk, helpers.scan = BulkIndexError, bulk, scan
    package.helpers = helpers
    package.Elasticsearch = lambda **_kwargs: client
    saved = {name: sys.modules.get(name) for name in ("elasticsearch", "elasticsearch.helpers")}
    sys.modules["elasticsearch"], sys.modules["elasticsearch.helpers"] = package, helpers
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


class ObjectId(str):
    """``bson.objectid.ObjectId`` as the store uses it: 24 hex characters, compared as text."""

    _counter = itertools.count(1)

    def __new__(cls, value: Any = None):
        text = f"{next(cls._counter):024x}" if value is None else str(value)
        if len(text) != 24 or any(c not in "0123456789abcdef" for c in text):
            raise ValueError(f"{value!r} is not a valid ObjectId")
        return super().__new__(cls, text)


class FakeMongoCollection:
    """The part of a ``pymongo`` collection ``MongoDBVectorStore`` uses, with Atlas ``$vectorSearch``."""

    def __init__(self) -> None:
        self.docs: List[Dict[str, Any]] = []

    @staticmethod
    def _matches(doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
        for field, condition in query.items():
            if isinstance(condition, dict):
                [(op, value)] = condition.items()
                if op == "$in":
                    if doc.get(field) not in set(value):
                        return False
                elif op == "$eq":
                    if doc.get(field) != value:
                        return False
                else:
                    raise AssertionError(f"unexpected operator {op}")
            elif doc.get(field) != condition:
                return False
        return True

    def _insert(self, doc: Dict[str, Any]) -> ObjectId:
        for key in doc:
            # What the server refuses at the top level of a document.
            if "." in key or key.startswith("$"):
                raise ValueError(f"field name {key!r} is not allowed")
        stored = copy.deepcopy(doc)
        stored["_id"] = ObjectId()
        self.docs.append(stored)
        return stored["_id"]

    def insert_many(self, docs: List[Dict[str, Any]]):
        return types.SimpleNamespace(inserted_ids=[self._insert(doc) for doc in docs])

    def insert_one(self, doc: Dict[str, Any]):
        return types.SimpleNamespace(inserted_id=self._insert(doc))

    def find(self, query: Dict[str, Any]):
        return [copy.deepcopy(doc) for doc in self.docs if self._matches(doc, query)]

    def update_many(self, query: Dict[str, Any], update: Dict[str, Any]):
        """Apply an ``$unset``, the only update the store sends."""
        [(op, fields)] = update.items()
        assert op == "$unset", f"unexpected update operator {op}"
        matched = [doc for doc in self.docs if self._matches(doc, query)]
        for doc in matched:
            for field in fields:
                doc.pop(field, None)
        return types.SimpleNamespace(matched_count=len(matched), modified_count=len(matched))

    def delete_many(self, query: Dict[str, Any]):
        kept = [doc for doc in self.docs if not self._matches(doc, query)]
        deleted = len(self.docs) - len(kept)
        self.docs = kept
        return types.SimpleNamespace(deleted_count=deleted)

    def aggregate(self, pipeline: List[Dict[str, Any]]):
        """``$vectorSearch`` then ``$addFields`` of its score, Atlas' ``(1 + cos) / 2`` for a cosine index."""
        search = pipeline[0]["$vectorSearch"]
        assert pipeline[1] == {"$addFields": {"_score": {"$meta": "vectorSearchScore"}}}
        candidates = [doc for doc in self.docs if self._matches(doc, search["filter"])]
        ranked = sorted(
            candidates, key=lambda doc: cosine(search["queryVector"], doc[search["path"]]), reverse=True,
        )[: search["limit"]]
        return [
            {**copy.deepcopy(doc), "_score": (1 + cosine(search["queryVector"], doc[search["path"]])) / 2}
            for doc in ranked
        ]


@contextmanager
def bson_module() -> Iterator[None]:
    """Install a ``bson.objectid`` module with :class:`ObjectId`."""
    package, objectid = types.ModuleType("bson"), types.ModuleType("bson.objectid")
    objectid.ObjectId = ObjectId
    package.objectid = objectid
    saved = {name: sys.modules.get(name) for name in ("bson", "bson.objectid")}
    sys.modules["bson"], sys.modules["bson.objectid"] = package, objectid
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
