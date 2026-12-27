"""Sources module."""

from .chunks import sources_chunks_ns
from .retrieval_test import sources_search_ns
from .routes import sources_ns
from .upload import sources_upload_ns
from . import from_attachments  # noqa: F401  (registers its route on sources_upload_ns)
from . import website  # noqa: F401  (registers its routes on sources_ns)
from . import details  # noqa: F401  (registers PATCH /api/sources/<id> on sources_ns)
from . import documents  # noqa: F401  (registers GET /api/sources/<id>/documents on sources_ns)
from . import s3  # noqa: F401  (registers the skipped S3 files and retained-copy removal on sources_ns)

__all__ = [
    "sources_ns",
    "sources_chunks_ns",
    "sources_search_ns",
    "sources_upload_ns",
]
