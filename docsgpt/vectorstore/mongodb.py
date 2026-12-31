import logging
from functools import cached_property
from typing import Any, Dict, Iterable, List, Optional, Tuple

from docsgpt.core.optional_deps import require
from docsgpt.core.settings import settings
from docsgpt.vectorstore.base import BaseVectorStore, InvalidChunkMetadataError
from docsgpt.vectorstore.document_class import Document


def _lazy_import_pymongo():
    """Lazy import of pymongo (the ``mongodb`` extra), raising the install hint when it is absent."""
    return require("pymongo", "VECTOR_STORE=mongodb")


class MongoDBVectorStore(BaseVectorStore):
    tier = "basic"

    def __init__(
        self,
        source_id: str = "",
        embeddings_key: Optional[str] = None,
        collection: str = "documents",
        index_name: str = "vector_search_index",
        text_key: str = "text",
        embedding_key: str = "embedding",
        database: str = "docsgpt",
    ):
        self._index_name = index_name
        self._text_key = text_key
        self._embedding_key = embedding_key
        self._embeddings_key = embeddings_key
        self._mongo_uri = settings.MONGO_URI
        self._database_name = database
        self._collection_name = collection
        self._source_id = source_id.replace("docsgpt/indexes/", "").rstrip("/")
        self._embedding = self._get_embeddings(settings.EMBEDDINGS_NAME, embeddings_key)

    @cached_property
    def _client(self):
        pymongo = _lazy_import_pymongo()
        return pymongo.MongoClient(self._mongo_uri)

    @cached_property
    def _database(self):
        return self._client[self._database_name]

    @cached_property
    def _collection(self):
        return self._database[self._collection_name]

    # Atlas' ``vectorSearchScore``, (1 + cos) / 2 for a cosine index: a native
    # score, shown with its own label; no similarity threshold is applied to it.
    score_kind = "native"

    def search_with_scores(
        self, question, k=2, *args, score_threshold=None, query_vector=None, **kwargs
    ):
        """Search via Atlas ``$vectorSearch``, pairing each hit with its ``vectorSearchScore``.

        ``score_threshold`` is accepted and not applied: the score is Atlas'
        own scale, not a cosine similarity. ``query_vector`` skips the
        per-store query embedding when the caller already has one.
        """
        if query_vector is None:
            query_vector = self._embedding.embed_query(question)

        pipeline = [
            {
                "$vectorSearch": {
                    "queryVector": query_vector,
                    "path": self._embedding_key,
                    "limit": k,
                    "numCandidates": k * 10,
                    "index": self._index_name,
                    "filter": {"source_id": {"$eq": self._source_id}},
                }
            },
            {"$addFields": {"_score": {"$meta": "vectorSearchScore"}}},
        ]

        cursor = self._collection.aggregate(pipeline)

        results = []
        for doc in cursor:
            text = doc[self._text_key]
            doc.pop("_id")
            doc.pop(self._text_key)
            doc.pop(self._embedding_key)
            score = doc.pop("_score", None)
            metadata = doc
            results.append(
                (Document(text, metadata), None if score is None else float(score))
            )
        return results

    def _insert_texts(self, texts, metadatas):
        if not texts:
            return []
        embeddings = self._embedding.embed_documents(texts)

        to_insert = [self._chunk_document(t, embedding, m) for t, m, embedding in zip(texts, metadatas, embeddings)]

        insert_result = self._collection.insert_many(to_insert)
        return insert_result.inserted_ids

    def add_texts(
        self,
        texts,
        metadatas=None,
        ids=None,
        refresh_indices=True,
        create_index_if_not_exists=True,
        bulk_kwargs=None,
        **kwargs,
    ):

        # dims = self._embedding.client[1].word_embedding_dimension
        # # check if index exists
        # if create_index_if_not_exists:
        #     # check if index exists
        #     info = self._collection.index_information()
        #     if self._index_name not in info:
        #         index_mongo = {
        #         "fields": [{
        #             "type": "vector",
        #             "path": self._embedding_key,
        #             "numDimensions": dims,
        #             "similarity": "cosine",
        #         },
        #         {
        #             "type": "filter",
        #             "path": "store"
        #         }]
        #         }
        #         self._collection.create_index(self._index_name, index_mongo)

        batch_size = 100
        if metadatas:
            # Checked up front, so a bad key late in a large ingest writes nothing.
            metadatas = list(metadatas)
            for metadata in metadatas:
                self._check_metadata(metadata)
        _metadatas = metadatas or ({} for _ in texts)
        texts_batch = []
        metadatas_batch = []
        result_ids = []
        for i, (text, metadata) in enumerate(zip(texts, _metadatas)):
            texts_batch.append(text)
            metadatas_batch.append(metadata)
            if (i + 1) % batch_size == 0:
                result_ids.extend(self._insert_texts(texts_batch, metadatas_batch))
                texts_batch = []
                metadatas_batch = []
        if texts_batch:
            result_ids.extend(self._insert_texts(texts_batch, metadatas_batch))
        return result_ids

    def delete_index(self, *args, **kwargs):
        self._collection.delete_many({"source_id": self._source_id})

    def count_chunks(self) -> int:
        """Count the source's documents without reading their embeddings."""
        return self._collection.count_documents({"source_id": self._source_id})

    def _scan_chunks(self):
        """Every chunk of this source, one with no text included; a store error raises.

        A chunk with no text is listed too (its text as ``""``): removing a
        page finds its chunks through this list, and one left out would
        never be deleted. ``source_id`` stays in the metadata, as search
        returns it.
        """
        chunks = []
        cursor = self._collection.find({"source_id": self._source_id})
        for doc in cursor:
            doc_id = str(doc.get("_id"))
            text = doc.get(self._text_key) or ""
            metadata = {
                k: v
                for k, v in doc.items()
                if k not in ["_id", self._text_key, self._embedding_key]
            }
            chunks.append({"doc_id": doc_id, "text": text, "metadata": metadata})

        return chunks

    def add_chunk(self, text, metadata=None):
        metadata = metadata or {}
        self._check_metadata(metadata)
        embeddings = self._embedding.embed_documents([text])
        if not embeddings:
            raise ValueError("Could not generate embedding for chunk")

        result = self._collection.insert_one(self._chunk_document(text, embeddings[0], metadata))
        return str(result.inserted_id)

    def _check_metadata(self, metadata: Optional[Dict[str, Any]]) -> None:
        """Refuse metadata a chunk document can't hold as top-level fields.

        Metadata is stored as the document's own fields, so a key Mongo reads
        as a path (``.``) or an operator (leading ``$``) can't be stored as
        given, and ``_id``, the text and the embedding fields belong to the
        chunk. ``source_id`` is accepted only as this source's own id, which
        is what :meth:`get_chunks` lists; caller metadata (``POST
        /api/add_chunk`` passes it through) can't file a chunk under another
        source.

        Args:
            metadata: One chunk's metadata.

        Raises:
            InvalidChunkMetadataError: For the first key it refuses.
        """
        for key, value in (metadata or {}).items():
            if not isinstance(key, str) or not key or "." in key or key.startswith("$"):
                raise InvalidChunkMetadataError(
                    f"Metadata key {key!r} is not allowed: keys must be non-empty, "
                    "contain no '.' and not start with '$'"
                )
            if key in ("_id", self._text_key, self._embedding_key):
                raise InvalidChunkMetadataError(f"Metadata key {key!r} is reserved")
            if key == "source_id" and str(value).replace("docsgpt/indexes/", "").rstrip("/") != self._source_id:
                raise InvalidChunkMetadataError("Metadata 'source_id' names another source")

    def _chunk_document(self, text: str, embedding: List[float], metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """The document stored for one chunk: its metadata as top-level fields, then the reserved fields.

        The metadata has passed :meth:`_check_metadata`; ``_id``, the text,
        the embedding and ``source_id`` are still set after it and dropped
        from it, so nothing in it can replace them.

        Args:
            text: The chunk's text.
            embedding: Its vector.
            metadata: Its metadata.

        Returns:
            The document to insert.
        """
        reserved = {"_id", self._text_key, self._embedding_key, "source_id"}
        return {
            **{k: v for k, v in (metadata or {}).items() if k not in reserved},
            self._text_key: text,
            self._embedding_key: embedding,
            "source_id": self._source_id,
        }

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> List[Tuple[str, str]]:
        """Unset the parent window on this source's listed chunks, without embedding them again.

        The base fallback would re-embed each sibling with the current model
        under a new id; an ``$unset`` keeps the stored vector and the id.

        Args:
            chunk_ids: Ids of the chunks to clear; other sources' are left alone.

        Returns:
            ``(id, id)`` for each id given: the ids don't change.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return []
        from bson.objectid import ObjectId

        self._collection.update_many(
            {"_id": {"$in": [ObjectId(chunk_id) for chunk_id in ids]}, "source_id": self._source_id},
            {"$unset": {"parent_text": ""}},
        )
        return [(chunk_id, chunk_id) for chunk_id in ids]

    def delete_chunks(self, chunk_ids) -> int:
        """Delete several of this source's chunks in one ``delete_many``.

        Args:
            chunk_ids: Ids to delete; other sources' and missing ids are skipped.

        Returns:
            int: How many were deleted; 0 when the delete failed (logged).
        """
        try:
            from bson.objectid import ObjectId

            object_ids = [ObjectId(chunk_id) for chunk_id in dict.fromkeys(str(c) for c in chunk_ids)]
            if not object_ids:
                return 0
            result = self._collection.delete_many({"_id": {"$in": object_ids}, "source_id": self._source_id})
            return result.deleted_count
        except Exception as e:
            logging.error(f"Error deleting chunks: {e}", exc_info=True)
            return 0
