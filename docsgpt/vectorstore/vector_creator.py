from typing import FrozenSet, Optional

from docsgpt.vectorstore.faiss import FaissStore
from docsgpt.vectorstore.elasticsearch import ElasticsearchStore
from docsgpt.vectorstore.milvus import MilvusStore
from docsgpt.vectorstore.mongodb import MongoDBVectorStore
from docsgpt.vectorstore.qdrant import QdrantStore
from docsgpt.vectorstore.pgvector import PGVectorStore


class VectorCreator:
    vectorstores = {
        "faiss": FaissStore,
        "elasticsearch": ElasticsearchStore,
        "mongodb": MongoDBVectorStore,
        "qdrant": QdrantStore,
        "milvus": MilvusStore,
        "pgvector": PGVectorStore
    }

    @classmethod
    def supports_chunk_edits(cls, type: str) -> bool:
        """Whether the ``VECTOR_STORE`` named ``type`` can edit single chunks; False when unknown. Loads no store."""
        vectorstore_class = cls.vectorstores.get((type or "").lower())
        return bool(vectorstore_class and vectorstore_class.supports_chunk_edits())

    @classmethod
    def supports_staged_rebuild(cls, type: str) -> bool:
        """Whether the ``VECTOR_STORE`` named ``type`` can swap a staged rebuild in at once; False when unknown."""
        vectorstore_class = cls.vectorstores.get((type or "").lower())
        return bool(vectorstore_class and vectorstore_class.supports_staged_rebuild())

    @classmethod
    def store_class(cls, type: str) -> type:
        """The store class of the ``VECTOR_STORE`` named ``type``.

        Raises:
            ValueError: No store has that name.
        """
        vectorstore_class = cls.vectorstores.get((type or "").lower())
        if not vectorstore_class:
            raise ValueError(f"No vectorstore class found for type {type}")
        return vectorstore_class

    @classmethod
    def capabilities(cls, type: str) -> FrozenSet[str]:
        """The capabilities of the ``VECTOR_STORE`` named ``type`` (``base.CAPABILITIES``); none when unknown."""
        vectorstore_class = cls.vectorstores.get((type or "").lower())
        return vectorstore_class.capabilities() if vectorstore_class else frozenset()

    @classmethod
    def tier(cls, type: str) -> Optional[str]:
        """The tier of the ``VECTOR_STORE`` named ``type`` (``base.STORE_TIERS``), or None when unknown."""
        vectorstore_class = cls.vectorstores.get((type or "").lower())
        return vectorstore_class.tier if vectorstore_class else None

    @classmethod
    def create_vectorstore(cls, type, *args, **kwargs):
        vectorstore_class = cls.vectorstores.get(type.lower())
        if not vectorstore_class:
            raise ValueError(f"No vectorstore class found for type {type}")
        return vectorstore_class(*args, **kwargs)
