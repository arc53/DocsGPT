"""Additional chunking strategies registered with ``ChunkerCreator``.

Each strategy honours ``max_tokens`` / ``min_tokens`` and reuses the classic
``Chunker``'s tiktoken encoding for token counting, so token budgets stay
consistent across strategies. Selecting a strategy is ingest-time only;
changing it requires a re-ingest (D8). Registered keys: ``recursive``,
``markdown``, ``parent_child``, ``semantic``.
"""

from __future__ import annotations

import logging
import re
from typing import List, Optional, Sequence, Set, Tuple

from docsgpt.parser.chunk_locators import merge_small_sections, position_chunks
from docsgpt.parser.chunking import Chunker
from docsgpt.parser.chunking_creator import ChunkerCreator
from docsgpt.parser.file.markdown_parser import MarkdownParser
from docsgpt.parser.limits import MAX_CHUNK_TOKENS, SEMANTIC_EMBED_BATCH_SIZE
from docsgpt.parser.schema.base import Document
from docsgpt.parser.tokenization import get_token_counter, split_to_token_limit

logger = logging.getLogger(__name__)

#: A piece of a document's text, with where it starts in that text.
Fragment = Tuple[int, str]


def _with_starts(pieces: Sequence[str], start: int) -> List[Fragment]:
    """Consecutive cuts of a text from ``start`` on, each with where it starts."""
    fragments: List[Fragment] = []
    for piece in pieces:
        fragments.append((start, piece))
        start += len(piece)
    return fragments


def _range_in_document(fragments: Sequence[Fragment], start: int, end: int) -> Tuple[int, int]:
    """Where characters ``start`` to ``end`` of the fragments' joined text sit in their document.

    Fragments need not be consecutive (blank ones between them were left
    out), so the range runs from the document position of the first character
    to that of the last, across whatever was left out between them.

    Args:
        fragments: Non-empty fragments, in document order.
        start: The first character, in the joined text.
        end: Past the last character, in the joined text (more than ``start``).

    Returns:
        ``(start, end)`` in the document.
    """
    found_start: Optional[int] = None
    offset = 0
    for fragment_start, fragment in fragments:
        if found_start is None and start < offset + len(fragment):
            found_start = fragment_start + start - offset
        if end <= offset + len(fragment):
            return found_start, fragment_start + end - offset
        offset += len(fragment)
    raise ValueError("range past the end of the fragments")


class _BaseStrategyChunker:
    """Shared token helpers for strategy chunkers.

    Mirrors the classic ``Chunker`` constructor so the worker can build any
    strategy with the same kwargs. ``chunking_strategy`` is accepted for
    construction compatibility and not used for dispatch (dispatch lives in
    ``ChunkerCreator``).
    """

    def __init__(
        self,
        chunking_strategy: str = "classic_chunk",
        max_tokens: int = 2000,
        min_tokens: int = 150,
        duplicate_headers: bool = False,
        chunk_overlap: int = 0,
    ):
        """Initialise chunker base settings.

        Args:
            chunking_strategy: Strategy name (for construction compatibility).
            max_tokens: Maximum tokens allowed per chunk.
            min_tokens: Minimum tokens allowed per chunk for merging.
            duplicate_headers: Whether to duplicate section headers across chunks.
            chunk_overlap: Number of tokens to overlap across adjacent chunks.
        """
        self.chunking_strategy = chunking_strategy
        self.max_tokens = max(1, int(max_tokens))
        self.min_tokens = max(0, int(min_tokens))
        self.chunk_overlap = (
            max(0, min(int(chunk_overlap), self.max_tokens - 1))
            if self.max_tokens > 1
            else 0
        )
        self.duplicate_headers = duplicate_headers
        # Same unit as the embedding server counts in; see
        # ``docsgpt.parser.tokenization``.
        self.counter = get_token_counter()

    def _token_count(self, text: str) -> int:
        return self.counter.count(text)

    def _split_by_tokens(self, text: str) -> List[str]:
        """Split ``text`` into pieces no larger than ``max_tokens`` tokens."""
        return split_to_token_limit(self.counter, text, self.max_tokens)

    def _emit(
        self, base: Document, part_index: int, text: str, span: Optional[Tuple[int, int]] = None,
    ) -> Document:
        """Build a child Document carrying token_count and inherited info.

        Args:
            base: The parsed document the chunk was cut from.
            part_index: The chunk's place among the document's chunks.
            text: The chunk's text.
            span: Where the chunk was cut from in ``base.text``, when the
                chunker knows (``position_chunks`` then uses it rather than
                looking the text up).

        Returns:
            The chunk.
        """
        return Document(
            text=text,
            doc_id=f"{base.doc_id}-{part_index}" if base.doc_id else None,
            embedding=base.embedding,
            extra_info={
                **(base.extra_info or {}),
                "token_count": self._token_count(text),
            },
            layout={"span": span} if span is not None else None,
        )

    def chunk(self, documents: List[Document]) -> List[Document]:
        """Chunk parsed documents, giving each chunk its place in its document.

        Small neighbouring heading sections of one file are merged first (D19);
        each chunk gets ``ordinal``, its character range and ``loc``
        (``docsgpt.parser.chunk_locators``), and no file-level metadata (D20).
        Without ``chunk_overlap`` a chunk is placed after the end of the one
        before it, so a repeated passage keeps its own range.

        Args:
            documents: Parsed documents.

        Returns:
            Their chunks, in order.
        """
        documents = merge_small_sections(
            documents, self.counter.count, self.min_tokens, self.max_tokens, Document,
        )
        return position_chunks(
            documents, lambda doc: self._split([doc]), Document, overlapping=self.chunk_overlap > 0,
        )

    def _split(self, documents: List[Document]) -> List[Document]:
        """Cut documents into chunks, the strategy's own way."""
        raise NotImplementedError

    def _merge_to_min(self, pieces: List[str], joiner: str) -> List[str]:
        """Accumulate pieces up to ``max_tokens``, flushing past ``min_tokens``."""
        merged: List[str] = []
        buffer = ""
        for piece in pieces:
            candidate = f"{buffer}{joiner}{piece}" if buffer else piece
            if self._token_count(candidate) <= self.max_tokens:
                buffer = candidate
            else:
                if buffer:
                    merged.append(buffer)
                buffer = piece
            if buffer and self._token_count(buffer) >= self.min_tokens:
                merged.append(buffer)
                buffer = ""
        if buffer:
            merged.append(buffer)
        return merged


class RecursiveChunker(_BaseStrategyChunker):
    """Split on a separator hierarchy, capping at ``max_tokens``.

    Tries paragraph, line, sentence, and word boundaries before falling back to a
    hard token split, and merges adjacent fragments while their combined size
    stays under ``max_tokens`` respecting ``chunk_overlap`` so semantic context
    survives chunk boundaries.
    """

    _SEPARATORS = ["\n\n", "\n", ". ", " "]

    def _recursive_split(self, text: str, sep_idx: int, start: int = 0) -> List[Fragment]:
        """Split text recursively using the separator hierarchy.

        Every cut is lossless; blank fragments are left out.

        Args:
            text: Input string to split.
            sep_idx: Current index in ``_SEPARATORS`` to split on.
            start: Where ``text`` starts in the document.

        Returns:
            ``(start, fragment)`` per fragment within target size limits, in order.
        """
        target_size = (
            max(1, self.chunk_overlap)
            if self.chunk_overlap > 0
            else self.max_tokens
        )
        if self._token_count(text) <= target_size:
            return [(start, text)] if text.strip() else []
        if sep_idx >= len(self._SEPARATORS):
            if self._token_count(text) <= self.max_tokens:
                return [(start, text)] if text.strip() else []
            pieces = split_to_token_limit(self.counter, text, self.max_tokens)
            return [fragment for fragment in _with_starts(pieces, start) if fragment[1].strip()]
        sep = self._SEPARATORS[sep_idx]
        parts = text.split(sep)
        out: List[Fragment] = []
        for i, part in enumerate(parts):
            piece = part + sep if i < len(parts) - 1 else part
            piece_start, start = start, start + len(piece)
            if not piece.strip():
                continue
            if self._token_count(piece) <= target_size:
                out.append((piece_start, piece))
            else:
                out.extend(self._recursive_split(piece, sep_idx + 1, piece_start))
        return out

    def _merge_fragments(self, fragments: List[str]) -> List[str]:
        """Merge fragments into chunks respecting max_tokens and chunk_overlap.

        Args:
            fragments: List of smaller string fragments to combine.

        Returns:
            List of chunk strings bounded by ``max_tokens`` with overlap.
        """
        chunks = ("".join(fragments[i:j]) for i, j in self._merge_windows(fragments))
        return [chunk for chunk in chunks if chunk.strip()]

    def _merge_windows(self, fragments: List[str]) -> List[Tuple[int, int]]:
        """Which fragments each chunk joins (see :meth:`_merge_fragments`).

        Args:
            fragments: List of smaller string fragments to combine.

        Returns:
            ``(i, j)`` per chunk: it is ``fragments[i:j]`` joined.
        """
        if not fragments:
            return []

        frag_tokens = [self._token_count(f) for f in fragments]
        windows: List[Tuple[int, int]] = []
        i = 0
        n = len(fragments)

        while i < n:
            j = i
            current_tokens = 0
            while j < n:
                if current_tokens + frag_tokens[j] <= self.max_tokens:
                    current_tokens += frag_tokens[j]
                    j += 1
                else:
                    break

            if j == i:
                j = i + 1
            windows.append((i, j))

            if j >= n:
                break

            if self.chunk_overlap > 0:
                budget = min(self.chunk_overlap, self.max_tokens - frag_tokens[j])
                overlap_tokens = 0
                next_i = j
                if budget > 0:
                    for k in range(j - 1, i, -1):
                        cand = overlap_tokens + frag_tokens[k]
                        if cand <= budget:
                            overlap_tokens = cand
                            next_i = k
                        else:
                            break
                i = max(i + 1, next_i)
            else:
                i = j

        return windows

    def _chunks(self, fragments: List[Fragment]) -> List[Tuple[Tuple[int, int], str]]:
        """Merge fragments into chunks, each with its range in the document.

        A merged chunk whose own token count exceeds ``max_tokens`` is cut
        again: merging adds up fragment counts, but tokens can merge
        differently across a seam (cl100k counts ``" . \\r\\n"`` +
        ``"\\n\\n\\n"`` as 4, not 3), so a joined chunk can land a token or
        two over budget.

        Blank fragments are left out of the split, so a chunk that crosses one
        is not a cut of the document: its range spans what was left out and is
        longer than its text. Every other chunk's range is exactly its text.

        Args:
            fragments: :meth:`_recursive_split` of the document.

        Returns:
            ``(range, text)`` per chunk, in order.
        """
        texts = [text for _, text in fragments]
        chunks: List[Tuple[Tuple[int, int], str]] = []
        for i, j in self._merge_windows(texts):
            window, text = fragments[i:j], "".join(texts[i:j])
            if not text.strip():
                continue
            if self._token_count(text) <= self.max_tokens:
                chunks.append((_range_in_document(window, 0, len(text)), text))
                continue
            start = 0
            for piece in split_to_token_limit(self.counter, text, self.max_tokens):
                end = start + len(piece)
                if piece.strip():
                    chunks.append((_range_in_document(window, start, end), piece))
                start = end
        return chunks

    def _split(self, documents: List[Document]) -> List[Document]:
        """Split documents into chunks using recursive splitting with token overlap.

        Args:
            documents: List of input Document instances to chunk.

        Returns:
            List of chunked Document instances.
        """
        processed: List[Document] = []
        for doc in documents:
            if not doc.text or not doc.text.strip():
                continue
            if self._token_count(doc.text) <= self.max_tokens:
                processed.append(self._emit(doc, 0, doc.text, (0, len(doc.text))))
                continue
            fragments = self._recursive_split(doc.text, 0)
            for idx, (span, text) in enumerate(self._chunks(fragments)):
                processed.append(self._emit(doc, idx, text, span))
        return processed


class MarkdownChunker(_BaseStrategyChunker):
    """Split on markdown heading boundaries, then token-cap oversized sections.

    Each ``^#{1,6}\\s`` heading outside a fenced code block starts a new
    section; sections over ``max_tokens`` are further split by token window
    so no chunk exceeds the cap.
    """

    _HEADING = re.compile(r"^#{1,6}\s", re.MULTILINE)

    @staticmethod
    def _fenced_line_starts(text: str) -> Set[int]:
        """Offsets of the lines that sit inside a fenced code block.

        Args:
            text: The markdown text being split into sections.

        Returns:
            The start offset of every line after an open fence, up to and including its closing fence.
        """
        starts: Set[int] = set()
        open_fence: Optional[str] = None
        offset = 0
        for line in text.split("\n"):
            if open_fence is not None:
                starts.add(offset)
            open_fence = MarkdownParser._next_fence_state(line, open_fence)
            offset += len(line) + 1
        return starts

    def _sections(self, text: str) -> List[Tuple[int, str]]:
        """The heading sections of ``text`` that are not blank, each with where it starts."""
        # A "#" line inside a fenced code block is code (a shell comment, say), not a heading.
        code_lines = self._fenced_line_starts(text)
        boundaries = [m.start() for m in self._HEADING.finditer(text) if m.start() not in code_lines]
        if not boundaries:
            return [(0, text)] if text.strip() else []
        if boundaries[0] != 0:
            boundaries = [0] + boundaries
        sections = []
        for i, start in enumerate(boundaries):
            end = boundaries[i + 1] if i + 1 < len(boundaries) else len(text)
            section = text[start:end]
            if section.strip():
                sections.append((start, section))
        return sections

    def _split(self, documents: List[Document]) -> List[Document]:
        """Cut each document at its headings, and a section over ``max_tokens`` by tokens.

        Sections and their token pieces are cuts of the text, so each chunk
        carries its exact range: looking the text up would place a repeated
        passage on an earlier copy.
        """
        processed: List[Document] = []
        for doc in documents:
            part_index = 0
            for start, section in self._sections(doc.text):
                if self._token_count(section) <= self.max_tokens:
                    processed.append(self._emit(doc, part_index, section, (start, start + len(section))))
                    part_index += 1
                else:
                    for piece in self._split_by_tokens(section):
                        piece_start, start = start, start + len(piece)
                        if not piece.strip():
                            continue
                        processed.append(self._emit(doc, part_index, piece, (piece_start, start)))
                        part_index += 1
        return processed


class ParentChildChunker(_BaseStrategyChunker):
    """Emit small child chunks for embedding with a larger parent window.

    The document is first split into parent windows of ``max_tokens`` tokens;
    each window is then split into children of ``min_tokens`` (a sane floor of
    50) tokens. Each child stashes its parent window text in
    ``extra_info["parent_text"]`` so retrieval can expand to the parent later.
    The child text is what gets embedded; ``parent_text`` rides through
    ``Document.to_vector_format`` into vector-store metadata.
    """

    def _child_size(self) -> int:
        size = self.min_tokens if self.min_tokens > 0 else 50
        return min(size, self.max_tokens)

    def _split(self, documents: List[Document]) -> List[Document]:
        processed: List[Document] = []
        child_size = self._child_size()
        for doc in documents:
            part_index = 0
            # Parents and children are consecutive, lossless cuts of the text,
            # so each child's range is known exactly: searching the text for it
            # finds an earlier copy of a repeated passage instead.
            parent_start = 0
            for parent_index, parent_text in enumerate(self._split_by_tokens(doc.text)):
                child_start = parent_start
                parent_start += len(parent_text)
                if not parent_text.strip():
                    continue
                for child_text in split_to_token_limit(
                    self.counter, parent_text, child_size
                ):
                    span = (child_start, child_start + len(child_text))
                    child_start = span[1]
                    if not child_text.strip():
                        continue
                    child = Document(
                        text=child_text,
                        doc_id=(
                            f"{doc.doc_id}-{part_index}" if doc.doc_id else None
                        ),
                        embedding=doc.embedding,
                        extra_info={
                            **(doc.extra_info or {}),
                            "token_count": self.counter.count(child_text),
                            "parent_text": parent_text,
                        },
                        layout={"parent": parent_index, "span": span},
                    )
                    processed.append(child)
                    part_index += 1
        return processed


class SemanticChunker(_BaseStrategyChunker):
    """Group adjacent sentences by embedding similarity into coherent chunks.

    Sentences are embedded in one batched call and split where the cosine
    distance between consecutive sentences crosses a high percentile, so
    chunk boundaries fall at topic shifts. Chunks are then token-capped at
    ``max_tokens`` and merged up to clear ``min_tokens``. Any failure (too
    few sentences, embedding error, degenerate distances) falls back to
    ``RecursiveChunker`` so ingest never crashes.
    """

    _SENTENCE = re.compile(r"(?<=[.!?])\s+")
    _PERCENTILE = 95.0

    def __init__(
        self,
        chunking_strategy: str = "classic_chunk",
        max_tokens: int = 2000,
        min_tokens: int = 150,
        duplicate_headers: bool = False,
        chunk_overlap: int = 0,
    ) -> None:
        """Build a semantic chunker with the embedding ceiling enforced."""
        super().__init__(
            chunking_strategy=chunking_strategy,
            max_tokens=min(int(max_tokens), MAX_CHUNK_TOKENS),
            min_tokens=min_tokens,
            duplicate_headers=duplicate_headers,
            chunk_overlap=chunk_overlap,
        )

    def _split_sentences(self, text: str) -> List[str]:
        sentences: List[str] = []
        cursor = 0
        for match in self._SENTENCE.finditer(text):
            sentences.append(text[cursor : match.end()])
            cursor = match.end()
        if cursor < len(text):
            sentences.append(text[cursor:])
        return [sentence for sentence in sentences if sentence]

    def _fallback(self, documents: List[Document]) -> List[Document]:
        recursive = RecursiveChunker(
            chunking_strategy=self.chunking_strategy,
            max_tokens=self.max_tokens,
            min_tokens=self.min_tokens,
            chunk_overlap=self.chunk_overlap,
            duplicate_headers=self.duplicate_headers,
        )
        recursive.counter = self.counter
        return recursive._split(documents)

    def _breakpoints(self, embeddings) -> set:
        """Indices after which a new chunk starts, from high-distance gaps."""
        import numpy as np

        matrix = np.asarray(embeddings, dtype=np.float64)
        if matrix.ndim != 2 or matrix.shape[0] < 2:
            return set()
        norms = np.linalg.norm(matrix, axis=1)
        norms[norms == 0] = 1.0
        unit = matrix / norms[:, None]
        sims = np.sum(unit[:-1] * unit[1:], axis=1)
        distances = 1.0 - sims
        if not np.all(np.isfinite(distances)):
            raise ValueError("non-finite semantic distances")
        if float(distances.max()) <= float(distances.min()):
            return set()
        threshold = np.percentile(distances, self._PERCENTILE)
        return {int(i) for i in np.where(distances >= threshold)[0]}

    def _group(self, sentences: List[str], breakpoints: set) -> List[str]:
        groups: List[str] = []
        current: List[str] = []
        for idx, sentence in enumerate(sentences):
            current.append(sentence)
            if idx in breakpoints:
                groups.append("".join(current))
                current = []
        if current:
            groups.append("".join(current))
        return groups

    def _enforce_tokens(self, groups: List[str]) -> List[str]:
        """Hard-split groups over ``max_tokens`` then merge to clear min."""
        capped: List[str] = []
        for group in groups:
            if self._token_count(group) <= self.max_tokens:
                capped.append(group)
            else:
                capped.extend(p for p in self._split_by_tokens(group) if p)
        return self._merge_to_min(capped, "")

    def _embedding_inputs(self, sentences: List[str]) -> List[str]:
        """Split sentences into inputs that are individually safe to embed."""
        limit = min(self.max_tokens, MAX_CHUNK_TOKENS)
        inputs: List[str] = []
        for sentence in sentences:
            if self._token_count(sentence) <= limit:
                inputs.append(sentence)
            else:
                inputs.extend(
                    piece
                    for piece in split_to_token_limit(self.counter, sentence, limit)
                    if piece
                )
        return inputs

    @staticmethod
    def _embed_in_batches(embeddings_client, inputs: List[str]):
        """Embed a bounded number of sentence inputs per provider call."""
        vectors = []
        for start in range(0, len(inputs), SEMANTIC_EMBED_BATCH_SIZE):
            batch = inputs[start : start + SEMANTIC_EMBED_BATCH_SIZE]
            batch_vectors = embeddings_client.embed_documents(batch)
            if len(batch_vectors) != len(batch):
                raise ValueError("embedding provider returned the wrong vector count")
            vectors.extend(batch_vectors)
        return vectors

    def _chunk_text(self, text: str) -> List[Tuple[Optional[Tuple[int, int]], str]]:
        """Cut ``text`` at its topic shifts.

        Sentences, their groups and the token pieces of a group are all cuts
        of the text, so each chunk's range is where the one before it ended.

        Args:
            text: The document's text.

        Returns:
            ``(range, text)`` per chunk that is not blank; no range when the
            chunks do not join back into ``text`` (never expected).

        Raises:
            ValueError: Too few sentences, or embeddings unfit to compare.
        """
        sentences = self._split_sentences(text)
        if len(sentences) < 2:
            raise ValueError("too few sentences for semantic chunking")
        from docsgpt.vectorstore.base import get_embeddings

        sentences = self._embedding_inputs(sentences)
        embeddings = self._embed_in_batches(get_embeddings(), sentences)
        breakpoints = self._breakpoints(embeddings)
        groups = self._enforce_tokens(self._group(sentences, breakpoints))
        exact = "".join(groups) == text
        chunks: List[Tuple[Optional[Tuple[int, int]], str]] = []
        start = 0
        for group in groups:
            end = start + len(group)
            if group.strip():
                chunks.append(((start, end) if exact else None, group))
            start = end
        return chunks

    def _split(self, documents: List[Document]) -> List[Document]:
        processed: List[Document] = []
        for doc in documents:
            try:
                chunks = self._chunk_text(doc.text)
            except Exception as exc:
                logger.warning(
                    "Semantic chunking failed (%s); falling back to recursive.",
                    exc,
                )
                processed.extend(self._fallback([doc]))
                continue
            for idx, (span, text) in enumerate(chunks):
                processed.append(self._emit(doc, idx, text, span))
        return processed


ChunkerCreator.register("recursive", RecursiveChunker)
ChunkerCreator.register("recursive_chunk", RecursiveChunker)
ChunkerCreator.register("markdown", MarkdownChunker)
ChunkerCreator.register("parent_child", ParentChildChunker)
ChunkerCreator.register("semantic", SemanticChunker)

# Reuse the classic Chunker reference so this module can be the single import
# that pulls every strategy into the registry.
__all__ = [
    "RecursiveChunker",
    "MarkdownChunker",
    "ParentChildChunker",
    "SemanticChunker",
    "Chunker",
]
