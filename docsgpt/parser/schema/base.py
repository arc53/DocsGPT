"""Base schema for readers."""
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from docsgpt.parser.schema.schema import BaseDocument
from docsgpt.vectorstore.document_class import Document as VectorDocument


@dataclass
class Document(BaseDocument):
    """Generic interface for a data document.

    This document connects to data sources.

    Attributes:
        parse: The parse record of the file the document was read from
            (``docsgpt.parser.parse_record``), shared by its parsed documents
            and the chunks cut from them, so a document's catalog row can
            carry it. Held in memory only: it is never chunk metadata.
        layout: Where the document sits in its file's parsed text, and what
            the parse knows about positions in it
            (``docsgpt.parser.chunk_locators.Layout``). A chunker reads it;
            nothing stores it.
    """

    parse: Optional[Dict[str, Any]] = field(default=None, repr=False, compare=False)
    layout: Optional[Any] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Post init."""
        if self.text is None:
            raise ValueError("text field not set.")

    @classmethod
    def get_type(cls) -> str:
        """Get Document type."""
        return "Document"

    def to_vector_format(self) -> VectorDocument:
        """Convert struct to the page_content/metadata shape vector stores take.

        The parser's own ``doc_id`` (a loader's item id, a chunker's
        ``<id>-<part>``) is a parse-time handle and stays behind: a chunk's
        ``doc_id`` is the document id its metadata was stamped with, derived
        from the source and the document's key
        (``docsgpt.storage.db.document_identity.stamp_chunk_metadata``), and
        nothing here may overwrite it. A loader that knows the provider's id
        hands it to the document's key instead (``FileEntry.id``, a remote
        loader's ``*_key``).

        The parse record rides along as an attribute (``parse``), for the
        document's catalog row; it is not metadata, so no store keeps it.
        """
        metadata = self.extra_info or {}
        vector = VectorDocument(page_content=self.text, metadata=metadata)
        vector.parse = self.parse
        return vector

    @classmethod
    def from_vector_format(cls, doc: VectorDocument) -> "Document":
        """Convert struct from the vector-store document shape."""
        return cls(text=doc.page_content, extra_info=doc.metadata)
