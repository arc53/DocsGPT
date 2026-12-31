"""Connection settings for each vector store backend."""

from __future__ import annotations

from typing import Optional

from pydantic import Field, field_validator

from docsgpt.core.db_uri import normalize_pgvector_connection_string
from docsgpt.core.paths import home_dir
from docsgpt.core.settings._shared import SettingsGroup


class VectorStoreSettings(SettingsGroup):
    """Per-backend connection details; only the backend named by VECTOR_STORE is read."""

    MONGO_URI: Optional[str] = Field(
        default=None,
        description=(
            "Only consulted when VECTOR_STORE=mongodb or when running scripts/db/backfill.py; user data lives "
            "in Postgres."
        ),
    )

    # Elasticsearch.
    ELASTIC_CLOUD_ID: Optional[str] = Field(default=None, description="Elastic Cloud id.")
    ELASTIC_USERNAME: Optional[str] = Field(default=None, description="Elasticsearch username.")
    ELASTIC_PASSWORD: Optional[str] = Field(default=None, description="Elasticsearch password.")
    ELASTIC_URL: Optional[str] = Field(default=None, description="Elasticsearch URL.")
    ELASTIC_INDEX: str = Field(default="docsgpt", description="Elasticsearch index name.")

    # Qdrant.
    QDRANT_COLLECTION_NAME: str = Field(default="docsgpt", description="Qdrant collection name.")
    QDRANT_LOCATION: Optional[str] = Field(default=None, description="Qdrant location (':memory:' or a URL).")
    QDRANT_URL: Optional[str] = Field(default=None, description="Qdrant server URL.")
    QDRANT_PORT: int = Field(default=6333, description="Qdrant REST port.")
    QDRANT_GRPC_PORT: int = Field(default=6334, description="Qdrant gRPC port.")
    QDRANT_PREFER_GRPC: bool = Field(default=False, description="Use gRPC instead of REST where possible.")
    QDRANT_HTTPS: Optional[bool] = Field(default=None, description="Use HTTPS for the Qdrant connection.")
    QDRANT_API_KEY: Optional[str] = Field(default=None, description="Qdrant API key.")
    QDRANT_PREFIX: Optional[str] = Field(default=None, description="URL prefix for a Qdrant behind a proxy.")
    QDRANT_TIMEOUT: Optional[float] = Field(default=None, description="Qdrant request timeout in seconds.")
    QDRANT_HOST: Optional[str] = Field(default=None, description="Qdrant host (alternative to QDRANT_URL).")
    QDRANT_PATH: Optional[str] = Field(default=None, description="Path for an embedded on-disk Qdrant.")
    QDRANT_DISTANCE_FUNC: str = Field(default="Cosine", description="Qdrant distance function.")

    # PGVector.
    PGVECTOR_CONNECTION_STRING: Optional[str] = Field(
        default=None,
        description=(
            "pgvector connection string. postgres://, postgresql:// and postgresql+psycopg:// are all accepted "
            "and normalized internally for psycopg.connect(). Unset falls back to POSTGRES_URI."
        ),
    )
    PGVECTOR_POOL_MAX_SIZE: int = Field(
        default=8, ge=0, description="Per-process connection pool size; 0 uses one direct connection per store."
    )
    PGVECTOR_IVFFLAT_PROBES: Optional[int] = Field(
        default=None,
        description="IVFFlat probes; unset derives sqrt(lists) from the index. Higher means better recall, more scan.",
    )
    PGVECTOR_HELPER_POOL_MAX_SIZE: int = Field(
        default=4,
        ge=0,
        description=(
            "Per-process connections of a second pool that lets one hybrid search run its reads side by side "
            "(the vector search beside the keyword ranking, the excerpt read beside the selection). A search "
            "that finds none free runs them one after another. With pooling on, the two pools of one process "
            "hold at most PGVECTOR_POOL_MAX_SIZE + PGVECTOR_HELPER_POOL_MAX_SIZE connections per vectors "
            "database (8 + 4 by default); with PGVECTOR_POOL_MAX_SIZE = 0 each store opens its own connection "
            "and no helper is used. 0 turns the side-by-side reads off."
        ),
    )
    PGVECTOR_HELPER_POOL_MIN_SIZE: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Connections the helper pool keeps open. Unset: all of PGVECTOR_HELPER_POOL_MAX_SIZE in a process "
            "that serves searches (the API, opened at its first search), so concurrent searches find them "
            "ready, and none in a Celery worker, which opens them on demand."
        ),
    )
    PGVECTOR_DENSE_SIDE_TABLE: bool = Field(
        default=True,
        description=(
            "Rank chunks inside a search's top documents through the half-precision copy of their vectors "
            "(documents_dense_v1), re-ranked exactly; false reads the full vectors as before. The copy is kept "
            "either way."
        ),
    )
    PGVECTOR_SOURCE_INDEX_MIN_ROWS: int = Field(
        default=0,
        ge=0,
        description=(
            "Chunks from which a source gets its own HNSW index, built by the index-lexical sweep and dropped "
            "when the source falls under half of this. That source's vector search then becomes approximate "
            "nearest-neighbour search, faster on a large source but no longer exact. It needs the database's "
            "hnsw.iterative_scan = strict_order (or hnsw.ef_search at least 80); docsgpt doctor checks. 0 (the "
            "default) builds and drops none: a source searches exactly unless an index made earlier is still "
            "there, so to return to exact search after using it, drop the per-source indexes "
            "(documents_embedding_hnsw_src_<hash>) first. Nothing is built while the table has an index over every source."
        ),
    )
    PGVECTOR_SOURCE_INDEX_BUILD_MEMORY_MB: int = Field(
        default=512,
        ge=0,
        description=(
            "Most maintenance_work_mem, in MB, a per-source HNSW build asks for: what the source's rows need, up "
            "to this, never less than the server's own setting. 0 leaves the server's setting alone."
        ),
    )

    OCEANBASE_URI: Optional[str] = Field(
        default=None, description="MySQL-mode OceanBase URI, including the database and direct or proxy port."
    )

    OCEANBASE_TABLE_NAME: str = Field(
        default="docsgpt_oceanbase_chunks", description="Shared chunk table in the OceanBase database."
    )

    # Milvus.
    MILVUS_COLLECTION_NAME: str = Field(default="docsgpt", description="Milvus collection name.")
    MILVUS_URI: Optional[str] = Field(
        default_factory=lambda: str(home_dir() / "milvus_local.db"),
        description=(
            "Milvus server URI. The default is a milvus-lite (embedded) database file under the data home, "
            "like the other local stores."
        ),
    )
    MILVUS_TOKEN: str = Field(default="", description="Milvus auth token.")

    @field_validator("PGVECTOR_CONNECTION_STRING", mode="before")
    @classmethod
    def _normalize_pgvector_connection_string(cls, v):
        return normalize_pgvector_connection_string(v)
