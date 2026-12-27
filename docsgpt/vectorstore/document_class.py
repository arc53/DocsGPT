from typing import Optional


class Document(str):
    """Class for storing a piece of text and associated metadata.

    ``doc_id`` is the chunk's id in its store (what ``get_chunks`` lists it
    under), on a search hit from a store that returns it; ``None`` otherwise.
    """

    def __new__(cls, page_content: str, metadata: dict, doc_id: Optional[str] = None):
        instance = super().__new__(cls, page_content)
        instance.page_content = page_content
        instance.metadata = metadata
        instance.doc_id = doc_id
        return instance


class LeanDocument(Document):
    """A search hit read without its text (and without ``parent_text``), read in full only once it is kept.

    Its ``metadata`` holds what ranking needs: the document key, and for a
    keyword hit its document's names. A store that returns such hits reads
    the full chunks with ``chunks_by_ids``.
    """
