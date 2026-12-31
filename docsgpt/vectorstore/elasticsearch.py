import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from docsgpt.core.optional_deps import require
from docsgpt.vectorstore.base import BaseVectorStore
from docsgpt.core.settings import settings
from docsgpt.vectorstore.document_class import Document


class ElasticsearchStore(BaseVectorStore):
    tier = "basic"
    _es_connection = None  # Class attribute to hold the Elasticsearch connection

    def __init__(self, source_id, embeddings_key, index_name=settings.ELASTIC_INDEX):
        super().__init__()
        self.source_id = source_id.replace("docsgpt/indexes/", "").rstrip("/")
        self.embeddings_key = embeddings_key
        self.index_name = index_name
        
        if ElasticsearchStore._es_connection is None:
            connection_params = {}
            if settings.ELASTIC_URL:
                connection_params["hosts"] = [settings.ELASTIC_URL]
                connection_params["basic_auth"] = (settings.ELASTIC_USERNAME, settings.ELASTIC_PASSWORD)
            elif settings.ELASTIC_CLOUD_ID:
                connection_params["cloud_id"] = settings.ELASTIC_CLOUD_ID
                connection_params["basic_auth"] = (settings.ELASTIC_USERNAME, settings.ELASTIC_PASSWORD)
            else:
                raise ValueError("Please provide either elasticsearch_url or cloud_id.")

            elasticsearch = require("elasticsearch", "VECTOR_STORE=elasticsearch")
            ElasticsearchStore._es_connection = elasticsearch.Elasticsearch(**connection_params)
            
        self.docsearch = ElasticsearchStore._es_connection

    def connect_to_elasticsearch(
        *,
        es_url = None,
        cloud_id = None,
        api_key = None,
        username = None,
        password = None,
    ):
        elasticsearch = require("elasticsearch", "VECTOR_STORE=elasticsearch")

        if es_url and cloud_id:
            raise ValueError(
                "Both es_url and cloud_id are defined. Please provide only one."
            )

        connection_params = {}

        if es_url:
            connection_params["hosts"] = [es_url]
        elif cloud_id:
            connection_params["cloud_id"] = cloud_id
        else:
            raise ValueError("Please provide either elasticsearch_url or cloud_id.")

        if api_key:
            connection_params["api_key"] = api_key
        elif username and password:
            connection_params["basic_auth"] = (username, password)

        es_client = elasticsearch.Elasticsearch(
            **connection_params,
        )
        try:
            es_client.info()
        except Exception as e:
            raise e

        return es_client

    # Elasticsearch's own ``_score`` for the ``cosine`` similarity, not a cosine
    # value: shown with its own label, and no similarity threshold applies.
    score_kind = "native"

    def search_with_scores(self, question, k=2, *args, query_vector=None, **kwargs):
        """Plain kNN over the ``vector`` field, filtered to this source.

        ``num_candidates`` is at least ``k`` (Elasticsearch rejects fewer) and
        at least 100. A ``score_threshold`` in ``kwargs`` is not applied: the
        score is Elasticsearch's own, not a cosine similarity.

        Args:
            question: The query.
            k: How many chunks to return.
            query_vector: Precomputed embedding of ``question``; when given the
                store skips embedding the query itself.

        Returns:
            ``(Document, _score)`` pairs, best first.
        """
        vector = query_vector
        if vector is None:
            embeddings = self._get_embeddings(settings.EMBEDDINGS_NAME, self.embeddings_key)
            vector = embeddings.embed_query(question)
        knn = {
            "filter": [{"match": {"metadata.source_id.keyword": self.source_id}}],
            "field": "vector",
            "k": k,
            "num_candidates": max(k, 100),
            "query_vector": vector,
        }
        resp = self.docsearch.search(index=self.index_name, knn=knn, size=k)
        results = []
        for hit in resp["hits"]["hits"]:
            source = hit["_source"]
            score = hit.get("_score")
            results.append(
                (
                    Document(page_content=source["text"], metadata=source["metadata"]),
                    None if score is None else float(score),
                )
            )
        return results

    def _create_index_if_not_exists(
            self, index_name, dims_length
        ):

        if self._es_connection.indices.exists(index=index_name):
            print(f"Index {index_name} already exists.")

        else:

            indexSettings = self.index(
                dims_length=dims_length,
            )
            self._es_connection.indices.create(index=index_name, **indexSettings)

    def index(
            self,
            dims_length,
        ):
        return {
            "mappings": {
                "properties": {
                    "vector": {
                        "type": "dense_vector",
                        "dims": dims_length,
                        "index": True,
                        "similarity": "cosine",
                    },
                }
            }
        }

    def add_texts(
        self,
        texts,
        metadatas = None,
        ids = None,
        refresh_indices = True,
        create_index_if_not_exists = True,
        bulk_kwargs = None,
        **kwargs,
        ):
        
        bulk_kwargs = bulk_kwargs or {}
        import uuid
        embeddings = []
        ids = ids or [str(uuid.uuid4()) for _ in texts]
        requests = []
        embeddings = self._get_embeddings(settings.EMBEDDINGS_NAME, self.embeddings_key)

        vectors = embeddings.embed_documents(list(texts))

        dims_length = len(vectors[0])

        if create_index_if_not_exists:
            self._create_index_if_not_exists(
                index_name=self.index_name, dims_length=dims_length
            )

        for i, (text, vector) in enumerate(zip(texts, vectors)):
            # Stamped last: the search and chunk filters read it, so metadata
            # can't file a chunk under another source.
            metadata = {**(metadatas[i] if metadatas else {}), "source_id": self.source_id}

            requests.append(
                {
                    "_op_type": "index",
                    "_index": self.index_name,
                    "text": text,
                    "vector": vector,
                    "metadata": metadata,
                    "_id": ids[i],
                }
            )


        if len(requests) > 0:
            from elasticsearch.helpers import BulkIndexError, bulk
            try:
                success, failed = bulk(
                    self._es_connection,
                    requests,
                    stats_only=True,
                    refresh=refresh_indices,
                    **bulk_kwargs,
                )
                return ids
            except BulkIndexError as e:
                print(f"Error adding texts: {e}")
                firstError = e.errors[0].get("index", {}).get("error", {})
                print(f"First error reason: {firstError.get('reason')}")
                raise e

        else:
            return []

    def delete_index(self):
        """Delete every chunk of this source; a search or scan right after no longer finds them."""
        if not self._es_connection.indices.exists(index=self.index_name):
            return
        self._es_connection.delete_by_query(
            index=self.index_name,
            query={"match": {"metadata.source_id.keyword": self.source_id}},
            refresh=True,
        )

    def _source_filter(self) -> Dict[str, Any]:
        """Term query matching this source's chunks."""
        return {"term": {"metadata.source_id.keyword": self.source_id}}

    def count_chunks(self) -> int:
        """Count this source's chunks in the refreshed index."""
        if not self._es_connection.indices.exists(index=self.index_name):
            return 0
        result = self._es_connection.count(index=self.index_name, query=self._source_filter())
        if result.get("_shards", {}).get("failed"):
            raise RuntimeError("Could not count chunks on all Elasticsearch shards")
        return int(result["count"])

    def _scan_chunks(self) -> List[Dict[str, Any]]:
        """Every chunk of this source, through a scroll; a client error raises.

        Returns:
            ``{"doc_id", "text", "metadata"}`` per chunk; none before the index exists.
        """
        if not self._es_connection.indices.exists(index=self.index_name):
            return []
        from elasticsearch.helpers import scan

        hits = scan(
            self._es_connection,
            index=self.index_name,
            query={"query": self._source_filter()},
            _source=["text", "metadata"],
        )
        return [
            {
                "doc_id": str(hit["_id"]),
                "text": hit.get("_source", {}).get("text") or "",
                "metadata": hit.get("_source", {}).get("metadata") or {},
            }
            for hit in hits
        ]

    def add_chunk(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        """Embed and index one chunk under this source, returning its id."""
        return self.add_texts([text], [dict(metadata or {})])[0]

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> List[Tuple[str, str]]:
        """Remove the parent window from this source's documents in one ``update_by_query``, without embedding.

        The base fallback would re-embed each sibling with the current model
        under a new id; the update keeps the stored vector and the id.

        Args:
            chunk_ids: Ids of the chunks to clear; other sources' are left alone.

        Returns:
            ``(id, id)`` for each id given: the ids don't change.

        Raises:
            RuntimeError: The update timed out or reported failures.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return []
        result = self._es_connection.update_by_query(
            index=self.index_name,
            query={"bool": {"filter": [self._source_filter(), {"ids": {"values": ids}}]}},
            script={"lang": "painless", "source": "ctx._source.metadata.remove('parent_text')"},
            refresh=True,
        )
        if result.get("timed_out") or result.get("failures"):
            raise RuntimeError("Elasticsearch parent metadata update was incomplete")
        return [(chunk_id, chunk_id) for chunk_id in ids]

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete several of this source's chunks in one ``delete_by_query``.

        The index holds every source, so the delete is filtered on this
        source's id too: another source's chunk is not touched.

        Args:
            chunk_ids: Ids to delete; other sources' and missing ids are skipped.

        Returns:
            How many were deleted; 0 when the client failed (logged).
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids))
        if not ids:
            return 0
        try:
            result = self._es_connection.delete_by_query(
                index=self.index_name,
                query={"bool": {"filter": [self._source_filter(), {"ids": {"values": ids}}]}},
                refresh=True,
            )
            return int(result.get("deleted") or 0)
        except Exception as e:
            logging.error("Error deleting chunks: %s", e, exc_info=True)
            return 0
