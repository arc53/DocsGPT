"""Which connector a retrieved chunk came from, for "From Google Drive" citations.

Only the connector's key and display name are attached, never the account
behind the connection, so shared conversations show the same attribution
without revealing whose connection synced it. The document's own author is
another matter: a Google Drive file's owner and a SharePoint file's creator
are its author, and their display name stays on the chunk's labels, so a
citation shows it to anyone who sees the answer, a shared conversation
included. A chunk also carries its document's link
(``url``: a synced file's in its service, a crawled page's address) while its
source's ``retrieval.show_links`` is on, whether or not the source still has a
connection: the link is read from the chunk, not the connection. While it is
off the chunk carries no address at all: a chunk whose ``source`` is its
address (a web page, a GitHub file, a Reddit post, a Linear issue) carries its
document's path there instead (:func:`linkless_source`). This decision is
made when the chunk is retrieved. A saved citation, including one in a
paused turn, keeps the labels it was given.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import text

from docsgpt.retriever.labels import (
    UNTITLED,
    WITHHELD_FIELDS_KEY,
    display_title,
    document_path,
    file_label,
    location_text,
)
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.session import db_readonly
from docsgpt.storage.db.source_config import SourceConfig

logger = logging.getLogger(__name__)


def connector_labels(source_ids: list[str]) -> dict[str, dict]:
    """``{source_id: {"show_links", "connector_key"?, "connector_name"?}}`` for every source found.

    ``show_links`` is each source's own switch (``retrieval.show_links``); the
    connector's key and name are added for a source synced from a connection.
    Never raises: attribution is decoration, and a lookup failure must not
    break an answer.
    """
    return connector_labels_and_names(source_ids, names_on_failure=False)[0]


def connector_labels_and_names(
    source_ids: list[str], names_on_failure: bool = True,
) -> tuple[dict[str, dict], dict[str, str]]:
    """:func:`connector_labels` and :func:`source_names` of the same sources, read in one query.

    Never raises; when the lookup fails the labels are empty and the names are
    read on their own (:func:`source_names`).

    Args:
        source_ids: The sources.
        names_on_failure: Read the names on their own when the lookup fails.

    Returns:
        tuple: ``(labels, names)``, as the two functions return them.
    """
    from docsgpt.connectors import service

    ids = [str(i) for i in source_ids if i and looks_like_uuid(str(i))]
    if not ids:
        return {}, {}
    try:
        with db_readonly() as conn:
            rows = conn.execute(
                text(
                    "SELECT s.id AS source_id, s.name AS source_name, s.config AS source_config, cs.* FROM sources s "
                    "LEFT JOIN connector_sessions cs ON cs.id = s.connection_id "
                    "WHERE s.id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": ids},
            ).fetchall()
    except Exception:
        logger.warning("connector attribution lookup failed", exc_info=True)
        # The names still help the model match a source; their own query never raises.
        return {}, source_names(ids) if names_on_failure else {}
    labels, names = {}, {}
    for row in rows:
        data = dict(row._mapping)
        name = data.pop("source_name", None)
        if name:
            names[str(data["source_id"])] = name
        found = {"show_links": SourceConfig.parse(data.get("source_config")).retrieval.show_links}
        if data.get("id") is not None:
            public = service.serialize_connection({**data, "id": data["id"]})
            found = {"connector_key": public["connector_key"], "connector_name": public["name"], **found}
        labels[str(data["source_id"])] = found
    return labels, names


def source_names(source_ids: list[str]) -> dict[str, str]:
    """``{source_id: name}`` for every source, uploaded or synced.

    The model is told which knowledge a chunk came from, so a question that
    names a source ("Summarize test-1") can be matched to its chunks, whose
    own labels are file names. Never raises, like :func:`connector_labels`.
    """
    ids = [str(i) for i in source_ids if i and looks_like_uuid(str(i))]
    if not ids:
        return {}
    try:
        with db_readonly() as conn:
            rows = conn.execute(
                text("SELECT id, name FROM sources WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": ids},
            ).fetchall()
    except Exception:
        logger.warning("source name lookup failed", exc_info=True)
        return {}
    return {str(row.id): row.name for row in rows if row.name}


# Chunk keys only the model sees. ``source_name`` (what the owner called the
# knowledge) is not secret; it is prompt-only metadata the client does not
# use, so it is left out of what leaves the server, as are the document's path
# in its source (D54; the client names a passage's document by its id), the
# graph relationships GraphRAG shows the model beside a chunk and the list of
# fields a retrieval control kept out of the prompt.
PROMPT_ONLY_KEYS = frozenset({"source_name", "path", "graph_relations", WITHHELD_FIELDS_KEY})


class GuardedCitationText(str):
    """A citation snippet independently screened for the retrieval stage."""


def client_sources(docs: Any) -> Any:
    """Retrieved chunks as they may leave the server: in a stream, a response or a stored turn.

    Args:
        docs: The chunks a retrieval or an agent produced.

    Returns:
        A new list of copies without :data:`PROMPT_ONLY_KEYS` or
        ``matched_text`` and internal guarded-citation metadata. A chunk's
        ``loc`` (the parts its location is worded from) is kept only while it
        words the ``location`` the copy carries, so a location a screen left
        out or changed is never sent in parts beside it. A non-empty
        ``matched_text`` becomes client-facing text only when contained in the
        current document. A ``GuardedCitationText`` was screened separately
        and can safely serve as a citation even after its parent was redacted.
        The caller's chunks keep their original text for the prompt. A file
        list (``labels.is_file_list``) is left out. Anything but a list is
        returned as is.
    """
    if not isinstance(docs, list):
        return docs
    from docsgpt.retriever.labels import is_file_list

    client_docs = []
    for doc in docs:
        if not isinstance(doc, dict):
            client_docs.append(doc)
            continue
        # A file list (the hybrid retriever's answer to a list question) is no source to show or cite.
        if is_file_list(doc):
            continue
        matched = doc.get("matched_text")
        guarded_citation = doc.get("_guarded_citation_text")
        client_doc = {
            key: value
            for key, value in doc.items()
            if key not in PROMPT_ONLY_KEYS and key not in {"matched_text", "_guarded_citation_text"}
        }
        if "loc" in client_doc and (
            not isinstance(client_doc["loc"], dict) or location_text(client_doc["loc"]) != client_doc.get("location")
        ):
            del client_doc["loc"]
        current_text = doc.get("text")
        if isinstance(guarded_citation, GuardedCitationText):
            client_doc["text"] = str(guarded_citation)
        elif isinstance(matched, str) and matched and isinstance(current_text, str) and matched in current_text:
            client_doc["text"] = matched
        client_docs.append(client_doc)
    return client_docs


def web_link(value: Any) -> Optional[str]:
    """Recognize HTTP(S) addresses regardless of scheme case, like the app and widget.

    Args:
        value: A chunk metadata field.

    Returns:
        The address with its original case, or None for a non-web value.
    """
    if isinstance(value, str):
        # NULs disappear from the wire and from persisted messages.
        address = value.replace("\x00", "").strip()
        if address.lower().startswith(("https://", "http://")):
            return address
    return None


def chunk_link(metadata: Optional[dict]) -> Optional[str]:
    """A chunk's link: its ``url``, else (a page crawled before chunks carried one) a web ``source``.

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: An http(s) address, or ``None``.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    return web_link(metadata.get("url")) or web_link(metadata.get("source"))


def _replacement_title(metadata: dict) -> Optional[str]:
    """Choose a label for a page whose title is its address.

    Args:
        metadata: The chunk's original metadata.

    Returns:
        The file name or the usual untitled label for a URL, otherwise None.
    """
    if web_link(display_title(metadata)):
        return file_label(metadata) or UNTITLED
    return None


def linkless_source(metadata: Optional[dict]) -> Optional[str]:
    """What a chunk's ``source`` becomes while its source hides links, or ``None`` when it needs no change.

    A web page's, GitHub file's, Reddit post's or Linear issue's ``source`` is
    its address. In its place goes its document's path in the source
    (:func:`~docsgpt.retriever.labels.document_path`), the name the knowledge
    tree and the citation reader give it; a page stored before chunks carried
    a path gets its title, or the file name when the title is a URL.
    Any other ``source`` (a file path, an ``s3://`` key, a source id) is
    no link and is kept.

    The swap is made where a retriever labels the chunk, so every copy of it
    (the prompt, the search tools' hits, the stream, the stored and the paused
    turn) carries the same ``source`` and its citation number holds
    (``agents.citations``).

    Args:
        metadata: The chunk's metadata.

    Returns:
        str | None: The path or title, or ``None`` when ``source`` is not an address.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    if not web_link(metadata.get("source")):
        return None
    return document_path(metadata) or _replacement_title(metadata) or display_title(metadata)


class ConnectorLabelCache:
    """Per-search memo so each source is looked up once."""

    def __init__(self) -> None:
        self._labels: dict[str, dict] = {}

    def _found(self, source_id: Any) -> dict:
        """The cached lookup of ``source_id``, made now when it is missing."""
        key = str(source_id)
        if key not in self._labels:
            self._look_up([key])
        return self._labels[key]

    def _look_up(self, keys: list[str]) -> None:
        """Fetch the labels and names of ``keys`` in one query and cache them."""
        labels, names = connector_labels_and_names(keys)
        for key in keys:
            found = dict(labels.get(key, {}))
            if names.get(key):
                found["source_name"] = names[key]
            self._labels[key] = found

    def prefetch(self, source_ids: list[Any]) -> None:
        """Look up every source a retrieval is about to label, in one batch.

        Without it each source costs two queries when its first chunk is
        labelled. Sources already cached are skipped; :meth:`for_source`
        remains the fallback for any this misses. Never raises.

        Args:
            source_ids: The sources whose chunks are about to be labelled.
        """
        keys = list(dict.fromkeys(str(i) for i in source_ids or () if i and str(i) not in self._labels))
        if not keys:
            return
        try:
            self._look_up(keys)
        except Exception:
            logger.warning("source label prefetch failed", exc_info=True)

    def for_source(self, source_id: Optional[str], metadata: Optional[dict] = None) -> dict:
        """The labels of a chunk from ``source_id``: its source's name, the connector, and its link when shown.

        The link is the chunk's own (:func:`chunk_link`), shown while the
        source's ``show_links`` is on, for any source. While it is off (or the
        source could not be looked up) there is no ``url``, and addresses in
        ``source`` and ``title`` are replaced. Raw metadata, including legacy
        ``link``, stays out of the retriever's allowlisted labels.

        Args:
            source_id: The store the chunk was retrieved from.
            metadata: The chunk's original metadata.

        Returns:
            Labels to merge over the chunk's own when generating a citation.
        """
        found = self._found(source_id) if source_id else {}
        labels = {k: v for k, v in found.items() if k != "show_links"}
        if found.get("show_links"):
            url = chunk_link(metadata)
            if url:
                labels["url"] = url
        elif isinstance(metadata, dict):
            source = linkless_source(metadata)
            if source:
                labels["source"] = source
            # The model also sees the title, and a missing filename repeats it.
            title = _replacement_title(metadata)
            if title:
                labels["title"] = labels["filename"] = title
        return labels
