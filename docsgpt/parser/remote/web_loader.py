"""Page entries: each address fetched as one page."""

import logging
from typing import Dict, List, Optional, Set, Union

from docsgpt.core.url_validation import SSRFError, validate_url
from docsgpt.parser.remote.base import (
    BaseRemote,
    dedupe_virtual_paths,
    fetch_failure,
    spans_multiple_hosts,
)
from docsgpt.parser.remote.page_content import (
    NOT_MODIFIED,
    FetchBudget,
    conditional_headers,
    document_key,
    fetch_page,
    final_url,
    merge_requested_urls,
    note_requested_url,
    note_where_it_led,
    page_document,
    page_key,
    within_url_limits,
)
from docsgpt.parser.schema.base import Document


class WebLoader(BaseRemote):
    """Fetches each address it is given as one page."""

    def __init__(self, keep_links: bool = False, budget: Optional[FetchBudget] = None):
        """
        Args:
            keep_links: Keep the URL of links inside sentences in page text.
            budget: Fetches the whole load may still make; ``None`` for no cap.
        """
        self.keep_links = keep_links
        self.budget = budget
        # ``{url: reason}`` of the addresses that could not be fetched (not
        # those that answered 404 or 410): a sync keeps their indexed chunks.
        self.fetch_failed: Dict[str, str] = {}
        # The addresses that answered 404 or 410: gone, whatever else failed.
        self.gone: Set[str] = set()
        self.not_modified: Set[str] = set()
        # The addresses that answered with no text, and where those and the ones that
        # failed redirected (``BaseRemote.undecided``, ``BaseRemote.redirect_targets``).
        self.undecided: Set[str] = set()
        self.redirect_targets: Set[str] = set()
        # Where each address leads, when its fetch told (``BaseRemote.led_to``).
        self.led_to: Dict[str, Set[str]] = {}

    def load_data(self, inputs: Union[str, List[str]]) -> List[Document]:
        """Fetch each address as one page.

        Args:
            inputs: A URL or a list of them.

        Returns:
            One document per page that loaded, its ``source`` the address a
            redirect led to and ``requested_urls`` the other addresses asked
            for that led to it (``note_requested_url``); addresses that land
            on one page are one document. A blocked address, a failed fetch
            or a response with no text is skipped. A page that answers
            ``304 Not Modified`` to its validators (``previous``) is left out
            and named in ``not_modified``.
        """
        self.not_modified = set()
        urls = inputs
        if isinstance(urls, str):
            urls = [urls]
        valid_urls = []
        for url in urls:
            if not within_url_limits(url):
                # A stored entry from before the write limits: a folder per segment.
                logging.warning(f"Skipping an address too long or too deep to fetch: {url[:200]}")
                continue
            try:
                valid_urls.append(validate_url(url))
            except (SSRFError, ValueError) as e:
                # ValueError: a host the idna codec refuses; the other pages still load.
                logging.warning(
                    f"Skipping URL due to SSRF validation failure: {url} - {e}"
                )
                # A host that doesn't resolve now may resolve on the next sync.
                self.fetch_failed[url] = fetch_failure(e) or "unreachable"
        include_host = spans_multiple_hosts(valid_urls)
        documents = []
        # The document of each page, by page_key: addresses that redirect to
        # one page are one document listing them all.
        by_key = {}
        for position, url in enumerate(valid_urls):
            if self.budget is not None and not self.budget.take():
                logging.warning(f"Fetch budget spent; not fetching {url}")
                # Not fetched is not gone: a sync keeps what these pages have indexed.
                for left in valid_urls[position:]:
                    self.fetch_failed[left] = "The load's fetch budget ran out"
                break
            # Every address a redirect of this one led to, noted before it is requested.
            hops: List[str] = []
            try:
                # Asked for only if it changed since its last fetch, when that sent a validator (D22).
                held = document_key(url)
                headers = conditional_headers(self.previous_validators(held))
                response = fetch_page(
                    url, timeout=30, budget=self.budget, check_hop=hops.append,
                    **({"headers": headers} if headers else {}),
                )
                if response.status_code == NOT_MODIFIED and headers is not None and held:
                    self.not_modified.add(held)
                    note_where_it_led(self.led_to, url, (), loaded=True)
                    continue
                response.raise_for_status()
                page_url = final_url(response, url)
                if not within_url_limits(page_url):
                    logging.warning(f"Skipping {url}: it redirects to an address too long or too deep to store")
                    continue
                document = page_document(
                    response.content,
                    response.headers.get("Content-Type"),
                    # Stored under the address it redirected to.
                    page_url,
                    include_host=include_host,
                    keep_links=self.keep_links,
                    # Each address was asked for: JSON there is wanted text.
                    explicit=True,
                    headers=response.headers,
                )
                note_where_it_led(self.led_to, url, [*hops, page_url], loaded=document is not None)
                if document is not None:
                    # The worker matches the tree entry by any address that led to it.
                    note_requested_url(document, url)
                    try:
                        key = page_key(page_url)
                    except ValueError:
                        key = page_url
                    if key in by_key:
                        merge_requested_urls(by_key[key], document)
                        continue
                    by_key[key] = document
                    documents.append(document)
                else:
                    self.undecided.add(url)
                    self._note_targets(url, [*hops, page_url])
            except Exception as e:
                logging.error(f"Error processing URL {url}: {e}", exc_info=True)
                note_where_it_led(self.led_to, url, hops, e)
                reason = fetch_failure(e)
                if reason:
                    self.fetch_failed[url] = reason
                    # The page it leads to was not read either.
                    self._note_targets(url, hops)
                else:
                    self.gone.add(url)
                continue
        return dedupe_virtual_paths(documents)

    def _note_targets(self, url: str, targets: List[str]) -> None:
        """Record in ``undecided`` the addresses ``url`` redirected to, when no page came of it.

        Args:
            url: The address asked for.
            targets: Where it led, in order.
        """
        found = set(targets) - {url}
        self.undecided |= found
        self.redirect_targets |= found
