"""The remote adapter of the document contract (``docsgpt/storage/db/document_identity.py``).

A remote loader (website, crawler, sitemap and URL pages, GitHub, S3,
Reddit, Linear) knows each document's upstream identity but not the source
it is loaded for. So it names the document's key and back-link in the
document's ``extra_info`` (:func:`remote_identity`), and the worker, once it
knows the source, stamps the rest before chunking
(:func:`stamp_remote_documents`):

* ``path`` is where the document sits in the source's file tree: the
  loader's ``file_path``, else its ``key`` (an S3 object key), the same value
  a sync keys the file by (``legacy_path_key``);
* ``filename`` is that path's last part;
* ``title`` is the loader's (a page's ``<title>``, a post's or issue's
  title), else the file name.

``source`` keeps whatever the loader put there (a page or blob address, an
``s3://`` address). Upstream facts (versions, dates, authors) are not part
of the identity and are captured separately.
"""

from __future__ import annotations

import hashlib
import posixpath
from typing import Any, Callable, Dict, Iterable

from docsgpt.storage.db.document_identity import stamp_chunk_metadata


def remote_identity(make_key: Callable[..., str], *parts: Any, url: Any = None) -> Dict[str, str]:
    """The identity fields a remote loader puts in a document's ``extra_info``.

    Args:
        make_key: The origin's key function (``url_key``, ``github_key``, ...).
        *parts: What the key is made of.
        url: The document's back-link, if it has one.

    Returns:
        ``{"doc_key", "url"?}``, or ``{}`` when no key can be made from
        ``parts`` (the document then stays without identity, as legacy).
    """
    try:
        doc_key = make_key(*parts)
    except ValueError:
        return {}
    fields = {"doc_key": doc_key}
    if isinstance(url, str) and url.strip():
        fields["url"] = url.strip()
    return fields


def stamp_remote_documents(documents: Iterable[Any], source_id: Any) -> Dict[str, str]:
    """Stamp the identity of a remote load's documents, once their tree paths are final, before chunking.

    A document whose loader named no ``doc_key`` is left as it is.

    Args:
        documents: Loaded documents (``extra_info`` holding :func:`remote_identity`'s fields).
        source_id: The source they are loaded for (never a staging id).

    Returns:
        ``{doc_key: sha256}`` of each document's text as loaded (the texts of
        documents sharing a key joined by newlines), for the catalog rows.
    """
    from docsgpt.vectorstore.base import legacy_path_key

    texts: Dict[str, list] = {}
    for document in documents:
        metadata = getattr(document, "extra_info", None)
        doc_key = metadata.get("doc_key") if isinstance(metadata, dict) else None
        if not isinstance(doc_key, str) or not doc_key:
            continue
        path = legacy_path_key({key: metadata.get(key) for key in ("file_path", "key")})
        filename = posixpath.basename(path) if path else None
        title = metadata.get("title")
        if not isinstance(title, str) or not title.strip():
            title = filename
        stamp_chunk_metadata(
            metadata, source_id, doc_key, path=path, filename=filename, title=title, url=metadata.get("url"),
        )
        texts.setdefault(doc_key, []).append(str(getattr(document, "text", "") or ""))
    return {key: hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest() for key, parts in texts.items()}
