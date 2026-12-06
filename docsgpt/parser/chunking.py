import re
from typing import List, Optional, Tuple
import logging
from docsgpt.parser.chunk_locators import merge_small_sections, position_chunks
from docsgpt.parser.chunking_creator import ChunkerCreator
from docsgpt.parser.schema.base import Document
from docsgpt.parser.tokenization import get_token_counter, split_to_token_limit

logger = logging.getLogger(__name__)

# Smallest share of ``max_tokens`` a chunk must keep for body text when the
# header is duplicated onto every chunk. A header that leaves less than this
# makes each chunk mostly repeated header and multiplies the chunk count -- at
# a budget of 32 out of 1250 a document splits into 39x more chunks than it
# needs -- so duplication is dropped rather than honoured.
_MIN_BODY_BUDGET_RATIO = 0.25


class Chunker:
    """Classic token-window chunker (registered as ``classic_chunk``).

    Strategy dispatch lives in ``ChunkerCreator``; this class is one
    registered implementation. The ``chunking_strategy`` arg is retained for
    backward-compatible construction and is not used for dispatch here.

    ``chunk_overlap`` tokens of a split document's text are repeated at the
    start of each chunk after its first, at most half of ``max_tokens`` so a
    split always moves on.
    """

    def __init__(
        self,
        chunking_strategy: str = "classic_chunk",
        max_tokens: int = 2000,
        min_tokens: int = 150,
        duplicate_headers: bool = False,
        chunk_overlap: int = 0,
    ):
        self.chunking_strategy = chunking_strategy
        # A budget below 1 would ask for a chunk per token; the strategy
        # chunkers clamp the same way.
        self.max_tokens = max(1, int(max_tokens))
        self.min_tokens = min_tokens
        self.duplicate_headers = duplicate_headers
        self.chunk_overlap = max(0, min(int(chunk_overlap or 0), self.max_tokens // 2))
        # Counted in the embedding model's tokenizer, not cl100k: ``max_tokens``
        # is compared against a limit the embedding server enforces in its own
        # units, so counting in any other unit is a guess.
        self.counter = get_token_counter()

    def separate_header_and_body(self, text: str) -> Tuple[str, str]:
        header_pattern = r"^(.*?\n){3}"
        match = re.match(header_pattern, text)
        if match:
            header = match.group(0)
            body = text[len(header):]
        else:
            header, body = "", text  # No header, treat entire text as body
        return header, body



    def split_document(self, doc: Document) -> List[Document]:
        """Split one oversized document into ``max_tokens``-sized chunks.

        Pieces are sliced out of the original text rather than decoded back
        from token ids. WordPiece tokenizers normalise as they decode --
        all-mpnet-base-v2 lowercases -- so a decode round-trip would rewrite
        every stored document.
        """
        header, body = self.separate_header_and_body(doc.text)
        header_tokens = self.counter.count(header) if header else 0

        if header and header_tokens >= self.max_tokens:
            # The header alone fills the budget, so no cut of the body can keep
            # a chunk within it and duplicating it would leave a one-token body
            # budget -- a chunk per body token. It is only the first three
            # lines, not something worth preserving at that cost, so it goes
            # back to being ordinary text and the document splits evenly.
            logger.warning(
                "Header of %s is %d token(s), at or over the %d-token chunk "
                "budget; treating it as body text.",
                doc.doc_id,
                header_tokens,
                self.max_tokens,
            )
            body = f"{header}{body}"
            header, header_tokens = "", 0

        # A chunk carrying the header has that much less room for body text.
        with_header_budget = max(1, self.max_tokens - header_tokens)
        duplicate_headers = self.duplicate_headers
        if duplicate_headers and with_header_budget < self.max_tokens * _MIN_BODY_BUDGET_RATIO:
            logger.warning(
                "Header of %s leaves only %d of %d tokens for body text; "
                "carrying it on the first chunk only.",
                doc.doc_id,
                with_header_budget,
                self.max_tokens,
            )
            duplicate_headers = False

        # Each chunk after the first starts with up to ``chunk_overlap`` tokens
        # of the text before it, so its own piece has that much less room.
        overlap = self.chunk_overlap
        if duplicate_headers:
            # The header and the overlap together must leave the same share for
            # new text the header alone must, or each chunk adds a token or two
            # of it: the overlap gives way, the header (checked above) stays.
            min_body = int(self.max_tokens * _MIN_BODY_BUDGET_RATIO)
            overlap = max(0, min(overlap, with_header_budget - min_body))
        rest_budget = max(1, (with_header_budget if duplicate_headers else self.max_tokens) - overlap)
        try:
            body_pieces = split_to_token_limit(
                self.counter, body, rest_budget, first_max_tokens=with_header_budget,
            )
        except ValueError:
            if header:
                # The header leaves fewer tokens than a single body character
                # needs (an emoji is up to four). As when the header fills the
                # budget, it goes back to being ordinary text.
                logger.warning(
                    "Header of %s leaves %d token(s), too few for a body character; "
                    "treating it as body text.",
                    doc.doc_id,
                    with_header_budget,
                )
                body = f"{header}{body}"
                header = ""
            try:
                body_pieces = split_to_token_limit(
                    self.counter, body, max(1, self.max_tokens - overlap), first_max_tokens=self.max_tokens,
                )
            except ValueError:
                # The room the overlap leaves is too small for a character that
                # fits ``max_tokens``: this document's chunks carry no overlap.
                logger.warning(
                    "Overlap of %d token(s) leaves too little room for a character of %s; "
                    "splitting it without overlap.",
                    overlap,
                    doc.doc_id,
                )
                overlap = 0
                body_pieces = split_to_token_limit(self.counter, body, self.max_tokens)

        if not body_pieces and header:
            # Nothing but a header: the loop below only ever emits the header
            # attached to a body piece, so without this the document is dropped
            # from the index entirely.
            body_pieces = [""]

        # (text, its range in the document's text, or None when it is not one range).
        chunks: List[Tuple[str, Optional[Tuple[int, int]]]] = []
        body_start = len(header)
        piece_start = 0
        for part_index, piece in enumerate(body_pieces):
            piece_end = piece_start + len(piece)
            lead = self._overlap_start(body, piece_start, overlap) if part_index else piece_start
            own = body[lead:piece_end]
            include_header = bool(header) and (duplicate_headers or part_index == 0)
            chunk_text = f"{header}{own}" if include_header else own
            if part_index == 0 and include_header:
                span: Optional[Tuple[int, int]] = (0, body_start + piece_end)
            else:
                span = (body_start + lead, body_start + piece_end)
            joined = include_header or lead < piece_start
            if joined and self.counter.count(chunk_text) > self.max_tokens:
                # Tokens merge differently across the header/body (or overlap)
                # seam (cl100k counts " . \r\n" + "\n\n\n" as 4, not 3), so a
                # joined chunk can land a token or two over budget: cut it again.
                chunks.extend(
                    (text, None) for text in split_to_token_limit(self.counter, chunk_text, self.max_tokens)
                )
            else:
                chunks.append((chunk_text, span))
            piece_start = piece_end

        split_docs = []
        for part_index, (chunk_text, span) in enumerate(chunks):
            split_docs.append(
                Document(
                    text=chunk_text,
                    doc_id=f"{doc.doc_id}-{part_index}",
                    embedding=doc.embedding,
                    extra_info={
                        **(doc.extra_info or {}),
                        "token_count": self.counter.count(chunk_text),
                    },
                    layout={"span": span} if span is not None else None,
                )
            )
        return split_docs

    def _overlap_start(self, body: str, piece_start: int, overlap: int) -> int:
        """Where a chunk's overlap begins: the longest run before ``piece_start`` of at most ``overlap`` tokens.

        Args:
            body: The document's body text.
            piece_start: Where the chunk's own piece starts.
            overlap: The overlap budget in tokens.

        Returns:
            The start of the overlap, ``piece_start`` for none.
        """
        if overlap <= 0 or piece_start <= 0:
            return piece_start
        # The overlap lies within the shortest run back from ``piece_start``
        # that holds more than ``overlap`` tokens: find one by doubling, so a
        # chunk deep in a long document never tokenizes the text before it.
        low, width = 0, overlap
        while width < piece_start:
            if self.counter.count(body[piece_start - width:piece_start]) > overlap:
                low = piece_start - width
                break
            width *= 2
        high = piece_start
        while low < high:
            middle = (low + high) // 2
            if self.counter.count(body[middle:piece_start]) <= overlap:
                high = middle
            else:
                low = middle + 1
        return low

    def classic_chunk(self, documents: List[Document]) -> List[Document]:
        processed_docs = []
        i = 0
        while i < len(documents):
            doc = documents[i]
            token_count = self.counter.count(doc.text)

            if self.min_tokens <= token_count <= self.max_tokens:
                doc.extra_info = doc.extra_info or {}
                doc.extra_info["token_count"] = token_count
                processed_docs.append(doc)
                i += 1
            elif token_count < self.min_tokens:

                doc.extra_info = doc.extra_info or {}
                doc.extra_info["token_count"] = token_count
                processed_docs.append(doc)
                i += 1
            else:
                # Split large documents
                processed_docs.extend(self.split_document(doc))
                i += 1
        return processed_docs

    def chunk(
        self,
        documents: List[Document]
    ) -> List[Document]:
        """Chunk parsed documents, giving each chunk its place in its document.

        Small neighbouring heading sections of one file are merged first (D19);
        each chunk gets ``ordinal``, its character range and ``loc``
        (``docsgpt.parser.chunk_locators``), and no file-level metadata (D20).
        """
        documents = merge_small_sections(
            documents, self.counter.count, self.min_tokens, self.max_tokens, Document,
        )
        return position_chunks(documents, lambda doc: self.classic_chunk([doc]), Document)


ChunkerCreator.register("classic_chunk", Chunker)
