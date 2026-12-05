import importlib
from typing import FrozenSet, Optional, Type

from docsgpt.core.optional_deps import EXTRAS, is_available, missing_message
from docsgpt.vectorstore.base import BaseVectorStore


class VectorCreator:
    # ``VECTOR_STORE`` name -> "module:Class". A store is imported on first
    # use, so an install without a store's optional extra still imports this.
    vectorstores = {
        "faiss": "docsgpt.vectorstore.faiss:FaissStore",
        "elasticsearch": "docsgpt.vectorstore.elasticsearch:ElasticsearchStore",
        "mongodb": "docsgpt.vectorstore.mongodb:MongoDBVectorStore",
        "qdrant": "docsgpt.vectorstore.qdrant:QdrantStore",
        "milvus": "docsgpt.vectorstore.milvus:MilvusStore",
        "pgvector": "docsgpt.vectorstore.pgvector:PGVectorStore",
    }

    # Store -> the optional extra its client comes from (core stores have none).
    extras = {
        "elasticsearch": "elasticsearch",
        "mongodb": "mongodb",
        "milvus": "milvus",
    }

    @classmethod
    def _load(cls, type: str) -> Optional[Type[BaseVectorStore]]:
        """The store class for the ``VECTOR_STORE`` named ``type``, imported now; ``None`` when unknown.

        Importing a store module needs no client library, so this works
        without the store's extra installed.

        Args:
            type: The store name, any case.

        Returns:
            The class, or ``None`` for a name no store has.
        """
        path = cls.vectorstores.get((type or "").lower())
        if not path:
            return None
        module_name, _, class_name = path.partition(":")
        return getattr(importlib.import_module(module_name), class_name)

    @classmethod
    def supports_chunk_edits(cls, type: str) -> bool:
        """Whether the ``VECTOR_STORE`` named ``type`` can edit single chunks; False when unknown."""
        vectorstore_class = cls._load(type)
        return bool(vectorstore_class and vectorstore_class.supports_chunk_edits())

    @classmethod
    def supports_staged_rebuild(cls, type: str) -> bool:
        """Whether the ``VECTOR_STORE`` named ``type`` can swap a staged rebuild in at once; False when unknown."""
        vectorstore_class = cls._load(type)
        return bool(vectorstore_class and vectorstore_class.supports_staged_rebuild())

    @classmethod
    def store_class(cls, type: str) -> Type[BaseVectorStore]:
        """The store class of the ``VECTOR_STORE`` named ``type``, imported on first use (no client needed).

        Raises:
            ValueError: No store has that name.
        """
        vectorstore_class = cls._load(type)
        if not vectorstore_class:
            raise ValueError(f"No vectorstore class found for type {type}")
        return vectorstore_class

    @classmethod
    def capabilities(cls, type: str) -> FrozenSet[str]:
        """The capabilities of the ``VECTOR_STORE`` named ``type`` (``base.CAPABILITIES``); none when unknown."""
        vectorstore_class = cls._load(type)
        return vectorstore_class.capabilities() if vectorstore_class else frozenset()

    @classmethod
    def tier(cls, type: str) -> Optional[str]:
        """The tier of the ``VECTOR_STORE`` named ``type`` (``base.STORE_TIERS``), or None when unknown."""
        vectorstore_class = cls._load(type)
        return vectorstore_class.tier if vectorstore_class else None

    @classmethod
    def create_vectorstore(cls, type, *args, **kwargs):
        """Build the store named ``type``.

        Raises:
            ValueError: No store has that name.
            ImportError: The store's optional extra is not installed; the
                message names the install command.
        """
        name = (type or "").lower()
        vectorstore_class = cls.store_class(name)
        extra = cls.extras.get(name)
        for module in EXTRAS.get(extra, ()) if extra else ():
            if not is_available(module):
                raise ImportError(missing_message(module, f"VECTOR_STORE={name}"))
        return vectorstore_class(*args, **kwargs)
