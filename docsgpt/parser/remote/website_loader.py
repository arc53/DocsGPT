"""The Website source: a list of pages and whole sites, minus skipped addresses.

A Website source stores what it fetches, not just one URL, so pages added or
removed by hand survive a sync:

- a ``page`` entry is fetched as written;
- a ``site`` entry is a start address plus its scope (page limit, a path to
  stay under, subdomains, how pages are found). "Automatic" reads the site's
  sitemap (robots.txt, then the well-known locations) and falls back to
  following links. The limit takes the sitemap's own order, after scope and
  skips are applied;
- ``WEB_MAX_PAGES`` caps the whole source: pages are fetched first, and sites
  share what is left, in their order;
- ``skip`` lists addresses a site's crawl must leave out: an exact page, or a
  section written as ``https://host/path/*``;
- ``respect_robots`` (off by default) makes a site's crawl leave out what the
  site's robots.txt disallows (``RobotsFilter``). A ``page`` entry is fetched
  whatever robots.txt says.

``remote_data`` holds this config; ``parse_website_config`` validates it.
"""

import json
import logging
import posixpath
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple, Union
from urllib.parse import SplitResult, urljoin, urlparse, urlsplit

import requests
import tldextract

from docsgpt.core.settings import settings
from docsgpt.parser.remote.base import (
    BaseRemote,
    dedupe_virtual_paths,
    spans_multiple_hosts,
    unreachable_for_now,
    url_to_virtual_path,
)
from docsgpt.parser.remote.crawler_loader import CrawlerLoader
from docsgpt.parser.remote.page_content import (
    MAX_PATH_SEGMENTS,
    MAX_URL_LENGTH,
    CredentialsInUrlError,
    DisallowedRedirectError,
    FetchBudget,
    RedirectError,
    ascii_host,
    bare_host,
    document_key,
    explicit_port,
    fetch_page,
    final_url,
    host_with_port,
    is_ambiguous_path,
    merge_requested_urls,
    normalized_path,
    page_key,
    within_url_limits,
)
from docsgpt.parser.remote.robots_txt import RobotsRules, parse_robots
from docsgpt.parser.remote.sitemap_loader import SITEMAP_SNIFF_BYTES, SitemapLoader, looks_like_sitemap
from docsgpt.parser.remote.web_loader import WebLoader
from docsgpt.parser.schema.base import Document

logger = logging.getLogger(__name__)

ENTRY_MODES = ("page", "site")
DISCOVERY_MODES = ("auto", "sitemap", "links")

# Write limits on a config, so one saved source can't make every listing,
# sync and settings view walk an unbounded list. Addresses are held to
# ``MAX_URL_LENGTH`` characters and ``MAX_PATH_SEGMENTS`` deep, as every
# fetch is (``within_url_limits``). Each site fans out into discovery
# fetches; skip rules grow one per removed page (a folder adds one section
# rule), so the cap leaves room for years of pruning.
MAX_SITE_ENTRIES = 20
MAX_SKIP_RULES = 1000

# Well-known sitemap locations, tried when robots.txt names none.
_WELL_KNOWN_SITEMAPS = ("/sitemap.xml", "/sitemap_index.xml")
_SITEMAP_LINE = re.compile(r"^\s*sitemap\s*:\s*(\S+)", re.IGNORECASE)
# Google reads the first 500 KiB of a robots.txt; past that is not a real one.
# It bounds the work of matching an address too: ``robots_txt`` keeps every rule.
_ROBOTS_MAX_BYTES = 512 * 1024
# robots.txt ``Sitemap:`` lines taken; each is a sitemap walk.
MAX_ROBOTS_SITEMAPS = 10
# Why a sync keeps the pages of a site whose robots.txt was out of reach.
ROBOTS_UNREAD = "robots.txt could not be read"
# Why a sync keeps the pages of a site that has no other left.
_LEADS_TO_DISALLOWED = "It redirects to an address robots.txt disallows"
# Why a sync keeps a page the load had no time left for.
_OUT_OF_TIME = "The load ran out of time"
# Most disallowed addresses one site's report tells apart: a sitemap can list
# millions, and each is held (as a hash) to count it once.
_MAX_ROBOTS_SKIPPED = 100_000

# Every fetch a load makes (pages that fail or aren't HTML, robots.txt,
# sitemaps) is charged to one budget per source, so dead or non-HTML hosts
# can't multiply the work by the number of sites. It allows each page of the
# cap two attempts, plus the discovery fetches of a few sites.
_FETCHES_PER_PAGE = 2
_DISCOVERY_FETCHES = 30


def fetch_budget_for(cap: int) -> int:
    """How many fetches one load of a source may make.

    Args:
        cap: The source's page cap (``WEB_MAX_PAGES``).

    Returns:
        The fetch budget.
    """
    return _FETCHES_PER_PAGE * int(cap) + _DISCOVERY_FETCHES


# A load also stops starting fetches after a time that grows with the cap:
# a fetch may take a minute, so a site answering just inside its timeout
# could otherwise hold a worker for hours. A 100-page source gets about 22
# minutes, inside the hour a broker waits before redelivering a task.
_SECONDS_PER_PAGE = 10
_DISCOVERY_SECONDS = 300


def load_deadline_for(cap: int) -> float:
    """How many seconds one load of a source may keep starting fetches.

    Args:
        cap: The source's page cap (``WEB_MAX_PAGES``).

    Returns:
        The seconds from the start of the load.
    """
    return float(_SECONDS_PER_PAGE * int(cap) + _DISCOVERY_SECONDS)


# The bundled public-suffix snapshot is enough to tell a registered domain;
# the default extractor would fetch the live list on first use. Its private
# part counts too: each github.io or vercel.app tenant is a domain of its own.
_domains = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)


def _registered_domain(host: str) -> str:
    """The registered domain of a host (``example.co.uk`` for ``docs.example.co.uk``); empty when it has none."""
    extracted = _domains(host)
    if not extracted.domain or not extracted.suffix:
        return ""
    return f"{extracted.domain}.{extracted.suffix}"


def _in_section(key: str, section: str) -> bool:
    """Whether a page key falls under a section rule's key (both ``page_key(..., keep_www=True)``).

    A section is the tree folder of the same name, so it holds the pages
    below its path; a path section's own page sits beside the folder and
    stays. A host section (``https://host/*``) also holds the host's root
    page, with or without a query. It names its host exactly:
    ``https://www.x.io/*`` covers the ``www.x.io`` folder, not ``x.io``.
    """
    if key.startswith(section + "/"):
        return True
    host_only = "/" not in section and "?" not in section
    return host_only and (key == section or key.startswith(section + "?"))


def _page_key_or_none(url: str) -> Optional[str]:
    """``page_key``, or ``None`` for an address that can't be parsed."""
    try:
        return page_key(url)
    except ValueError:
        return None


class SiteScope:
    """Which addresses a whole-site entry may reach."""

    def __init__(
        self,
        start_url: str,
        path_prefix: str = "",
        include_subdomains: bool = False,
        skip: Iterable[str] = (),
    ):
        """
        Args:
            start_url: The entry's start address; its host (and its port,
                when it names one other than the scheme's) is the site.
            path_prefix: Only paths under this one (``/docs/``); empty for all.
            include_subdomains: Also accept other hosts of the same registered
                domain (``docs.example.co.uk`` for ``example.co.uk``).
            skip: Exact page URLs, or sections written ``https://host/path/*``.
                A page rule ignores ``www.`` as ``page_key`` does; a section
                matches its host exactly (see ``_in_section``).
        """
        start = urlsplit(start_url)
        self.host = bare_host(start.hostname)
        # Another port is another server: a site is its host and port.
        try:
            self.port = explicit_port(start)
        except ValueError:
            self.port = None
        self.domain = _registered_domain(self.host)
        self.include_subdomains = include_subdomains
        # Spelled as page keys spell paths, so ``/Café`` and ``/Caf%C3%A9`` are one prefix.
        prefix = normalized_path("/" + (path_prefix or "").strip().strip("/")).strip("/")
        self.path_prefix = "/" + prefix if prefix else ""
        self.skip_pages = set()
        self.skip_sections = []
        for rule in skip:
            rule = (rule or "").strip()
            try:
                if rule.endswith("*"):
                    self.skip_sections.append(page_key(rule[:-1], keep_www=True))
                elif rule:
                    self.skip_pages.add(page_key(rule))
            except ValueError:
                logger.warning(f"Ignoring unparseable skip rule {rule!r}")

    def _host_ok(self, host: str) -> bool:
        """Whether a bare host is the site, or a subdomain of it when those are on."""
        if host == self.host:
            return True
        return bool(self.include_subdomains and self.domain and _registered_domain(host) == self.domain)

    def accepts(self, url: str) -> bool:
        """Whether a crawl or sitemap of this site should take ``url``.

        Args:
            url: A candidate page URL.

        Returns:
            True when it is on the site, under the path, and not skipped.
            Never for a path servers could read as another one (an encoded
            ``/`` or ``\\``, or a dot segment; see ``is_ambiguous_path``):
            ``/docs/..%2Fadmin`` may be served from outside ``/docs``.
            Paths and rules are compared in one percent-encoding.
        """
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not self._host_ok(bare_host(parsed.hostname)):
                return False
            if explicit_port(parsed) != self.port:
                return False
            if is_ambiguous_path(parsed.path):
                return False
            if self.path_prefix:
                path = normalized_path(parsed.path) or "/"
                if path.rstrip("/") != self.path_prefix and not path.startswith(self.path_prefix + "/"):
                    return False
            if not self.skip_pages and not self.skip_sections:
                return True
            if page_key(url) in self.skip_pages:
                return False
            section_key = page_key(url, keep_www=True)
        except ValueError:
            return False
        return not any(_in_section(section_key, section) for section in self.skip_sections)


def _fetch(
    url: str, max_bytes: int, budget: Optional[FetchBudget] = None, failed: Optional[List[str]] = None,
) -> Optional[requests.Response]:
    """GET at most ``max_bytes`` of ``url`` for discovery, charged to ``budget``.

    Args:
        url: The address to fetch.
        max_bytes: The most of the body to read.
        budget: The load's fetch budget; the fetch costs one.
        failed: Collects ``url`` when it could not be fetched this time (a
            spent budget, or ``unreachable_for_now``), as opposed to found
            missing.

    Returns:
        The response, or ``None`` on a spent budget, a blocked address (the
        pinned fetch refuses it), a network error, a redirect that can't be
        followed or an error status.
    """
    if budget is not None and not budget.take():
        logger.debug(f"Sitemap discovery: fetch budget spent before {url}")
        if failed is not None:
            failed.append(url)
        return None
    try:
        response = fetch_page(url, max_bytes, timeout=15, budget=budget)
        response.raise_for_status()
        return response
    except Exception as e:  # noqa: BLE001 - discovery is best effort
        logger.debug(f"Sitemap discovery: {url} unavailable ({e})")
        if failed is not None and unreachable_for_now(e):
            failed.append(url)
        return None


def is_sitemap_url(url: str) -> bool:
    """Whether an address names a sitemap file (``.xml`` or ``.xml.gz``).

    Args:
        url: A start address.

    Returns:
        True when its path ends in ``.xml`` or ``.xml.gz``.
    """
    path = urlparse(url).path.lower()
    return path.endswith(".xml") or path.endswith(".xml.gz")


def _robots_sitemaps(response: requests.Response, robots_url: str) -> List[str]:
    """The ``Sitemap:`` addresses of a fetched robots.txt, at most ``MAX_ROBOTS_SITEMAPS``."""
    # A relative line (``Sitemap: /sitemap.xml``) is on the host that
    # served the robots.txt, after any redirect.
    base = final_url(response, robots_url)
    listed: List[str] = []
    for line in (response.text or "").splitlines():
        match = _SITEMAP_LINE.match(line)
        if not match:
            continue
        try:
            sitemap = urljoin(base, match.group(1))
        except ValueError:
            continue
        if sitemap not in listed:
            listed.append(sitemap)
            if len(listed) >= MAX_ROBOTS_SITEMAPS:
                break
    return listed


@dataclass(frozen=True)
class RobotsFile:
    """What one origin's robots.txt says.

    Attributes:
        rules: Its rules; ``None`` when it could not be read for now, so nothing on the origin may be fetched.
        sitemaps: Its ``Sitemap:`` addresses.
    """

    rules: Optional[RobotsRules]
    sitemaps: Tuple[str, ...] = ()


class RobotsFiles:
    """The robots.txt of each origin (scheme, host and port) one load meets, each fetched once."""

    def __init__(self, budget: FetchBudget):
        """
        Args:
            budget: The load's fetch budget; each file costs one fetch.
        """
        self.budget = budget
        self._files: Dict[str, RobotsFile] = {}

    @staticmethod
    def _origin(url: str) -> str:
        """The origin of an address. Raises ``ValueError`` when it cannot be parsed."""
        parts = urlsplit(url)
        return f"{parts.scheme}://{host_with_port(parts, ascii_host(parts.hostname))}"

    def known(self, url: str) -> Optional[RobotsFile]:
        """The robots.txt that covers ``url`` when this load has asked for it, else ``None``.

        Args:
            url: An address.

        Raises:
            ValueError: If the address cannot be parsed.
        """
        return self._files.get(self._origin(url))

    def of(self, url: str) -> RobotsFile:
        """The robots.txt that covers ``url``, fetched on the first use of its origin.

        Args:
            url: An address.

        Raises:
            ValueError: If the address cannot be parsed.
        """
        origin = self._origin(url)
        if origin not in self._files:
            self._files[origin] = self._fetch(f"{origin}/robots.txt")
        return self._files[origin]

    def disallows(self, url: str) -> bool:
        """Whether the robots.txt that covers ``url`` was read and rules it out.

        Args:
            url: An address; the robots.txt of its host is fetched if the
                load has not yet, as far as its budget and deadline allow.

        Returns:
            False too when the file could not be read, or the address can't be parsed.
        """
        try:
            rules = self.of(url).rules
            return rules is not None and not rules.allows(url)
        except ValueError:
            return False

    def _fetch(self, robots_url: str) -> RobotsFile:
        """Fetch one robots.txt. It rules out nothing when the site has none, or refuses it (401, 403).

        Only a failure that may pass (``unreachable_for_now``), or a spent
        budget, leaves it unread. A redirect that can't be followed is none:
        the site would wait for it on every sync.
        """
        if not self.budget.take():
            return RobotsFile(None)
        try:
            response = fetch_page(robots_url, _ROBOTS_MAX_BYTES, timeout=15, budget=self.budget)
            response.raise_for_status()
        except Exception as e:  # noqa: BLE001 - any failure is an answer here
            logger.info(f"{robots_url} unavailable ({e})")
            misdirected = isinstance(e, (RedirectError, CredentialsInUrlError)) and not self.budget.spent()
            return RobotsFile(None if unreachable_for_now(e) and not misdirected else RobotsRules([]))
        body = response.content if isinstance(response.content, bytes) else b""
        if len(body) >= _ROBOTS_MAX_BYTES:
            # Cut at the cap, maybe inside a line: ``Disallow: /a`` cut to
            # ``Disallow: /`` would rule out the whole site.
            body = body[:max(body.rfind(b"\n"), body.rfind(b"\r"), 0)]
        return RobotsFile(
            parse_robots(body.decode("utf-8", errors="replace")), tuple(_robots_sitemaps(response, robots_url)),
        )


class RobotsFilter:
    """One site's scope with the robots.txt rules of its hosts on top, and what they left out."""

    def __init__(self, scope: SiteScope, files: RobotsFiles):
        """
        Args:
            scope: The site entry's scope.
            files: The load's robots.txt files.
        """
        self._scope = scope
        self._files = files
        # The disallowed addresses met, by the hash of their ``page_key``.
        self._skipped: Set[int] = set()
        # Whether an address was left out since this was last cleared: how a
        # site's load tells which step of it robots.txt explains.
        self.blocked = False
        # Whether a host's robots.txt could not be read, so its pages were left alone.
        self.unread = False
        # Whether the load ran out of time while addresses were checked.
        self.cut_short = False

    @property
    def skipped(self) -> int:
        """How many distinct addresses robots.txt left out."""
        return len(self._skipped)

    def permits(self, url: str, count: bool = True) -> bool:
        """Whether robots.txt lets ``url`` be fetched, whatever the scope says.

        Reads the robots.txt of the address's host on its first use. False
        too for a host whose robots.txt could not be read (``unread``), and
        once the load's deadline has passed (``cut_short``): nothing is fetched
        then, and a sitemap may still list millions of addresses to check.

        Args:
            url: The address.
            count: Count it in ``skipped`` when it is disallowed, and note in
                ``unread`` a robots.txt that could not be read. Off for an
                address outside the site: neither says anything of its pages.

        Returns:
            False when the address must not be fetched.
        """
        if not within_url_limits(url):
            return False
        deadline = self._files.budget.deadline
        if deadline is not None and time.monotonic() >= deadline:
            self.cut_short = True
            return False
        try:
            rules = self._files.of(url).rules
            if rules is None:
                self.unread = self.unread or count
                return False
            if rules.allows(url):
                return True
            if count:
                self.blocked = True
                if len(self._skipped) < _MAX_ROBOTS_SKIPPED:
                    self._skipped.add(hash(page_key(url)))
        except ValueError:
            # An address that can't be parsed is not fetched either way.
            return False
        return False

    def accepts(self, url: str) -> bool:
        """Whether the site's crawl or sitemap may take ``url``: in scope, and ``permits`` says so."""
        return self._scope.accepts(url) and self.permits(url)

    def accepts_link(self, url: str) -> bool:
        """``accepts``, taking an address on a host whose robots.txt has not been asked for yet.

        A page may link to more hosts than the crawl will reach; each would cost a fetch.
        """
        if not self._scope.accepts(url):
            return False
        return self._files.known(url) is None or self.permits(url)

    def check_hop(self, url: str) -> None:
        """Refuse a redirect of one of the site's pages to ``url`` unless robots.txt lets it be fetched.

        Asked before anything is requested (``fetch_page``), of every address
        on the way, on whatever host. The scope is checked where the page
        lands: a redirect may pass through another host and come back.

        Raises:
            DisallowedRedirectError: Its robots.txt disallows it.
            RedirectError: That can't be told now, as its robots.txt could not
                be read or the load ran out of time: the page failed this
                time, and a sync keeps what it has indexed.
        """
        if self.permits(url, count=self._scope.accepts(url)):
            return
        if self._files.disallows(url):
            raise DisallowedRedirectError(f"it redirects to {url}, which robots.txt disallows")
        raise RedirectError(f"It redirects to {url}: {_OUT_OF_TIME if self.cut_short else ROBOTS_UNREAD}")

    def rejects(self, url: str) -> bool:
        """Whether an address ``accepts`` turned down is out for good: out of scope, or disallowed by rules read.

        ``accepts`` also answers False when it can't tell: the load ran out
        of time, or a robots.txt could not be read. That removes no page.
        Asks for no robots.txt itself.
        """
        if not within_url_limits(url) or not self._scope.accepts(url):
            return True
        known = self._files.known(url)
        return known is not None and known.rules is not None and not known.rules.allows(url)

    def may_hold(self, url: str) -> bool:
        """Whether an indexed page may still belong to the site: in scope, and not disallowed as far as is known."""
        if not self._scope.accepts(url):
            return False
        known = self._files.known(url)
        return known is None or known.rules is None or known.rules.allows(url)

    def is_unread(self, url: str) -> bool:
        """Whether ``url`` is in scope on a host whose robots.txt could not be read."""
        if not self._scope.accepts(url):
            return False
        known = self._files.known(url)
        return known is not None and known.rules is None


@dataclass(frozen=True)
class UnreadRobotsScope:
    """An ``incomplete_scopes`` entry that says why its pages were not fetched.

    Attributes:
        accepts: Whether an address is one of the pages left alone.
        reason: What a sync records for them.
    """

    accepts: Callable[[str], bool]
    reason: str = ROBOTS_UNREAD

    def __call__(self, url: str) -> bool:
        """Whether ``url`` is one of the pages left alone."""
        return self.accepts(url)


@dataclass
class UnchangedPages:
    """The pages of one site entry that answered ``304 Not Modified``, and what the site may reach.

    Attributes:
        keys: Their ``doc_key``.
        scope: The entry's scope.
        guard: The scope with robots.txt on top, when the source respects it.
        report: The entry's report.
        capped: Whether a limit left something of the site's sitemaps unread.
        turned_down: The pages found, on being fetched again, to lead where
            the site may not go, each with whether robots.txt alone is why.
    """

    keys: Set[str]
    scope: SiteScope
    guard: Optional[RobotsFilter] = None
    report: Dict[str, Any] = field(default_factory=dict)
    capped: bool = False
    turned_down: Dict[str, bool] = field(default_factory=dict)

    def accepts(self, url: str) -> bool:
        """Whether the site may fetch ``url``."""
        return (self.guard or self.scope).accepts(url)

    def rejects(self, url: str) -> bool:
        """Whether the site may not fetch ``url``, as opposed to not being able to tell now."""
        return self.guard.rejects(url) if self.guard is not None else not self.scope.accepts(url)

    def may_hold(self, url: str) -> bool:
        """Whether an indexed page may still belong to the site."""
        return self.guard.may_hold(url) if self.guard is not None else self.scope.accepts(url)


def discover_sitemaps(
    start_url: str, budget: Optional[FetchBudget] = None, failed: Optional[List[str]] = None,
    robots: Optional[RobotsFiles] = None,
) -> List[str]:
    """Find a site's sitemaps: robots.txt ``Sitemap:`` lines, else the well-known locations.

    Args:
        start_url: Any address on the site.
        budget: The load's fetch budget; each discovery fetch costs one.
        failed: Collects the addresses discovery could not fetch this time
            (a timeout, a 5xx), apart from those found missing: when any
            is listed, the sitemaps found (or none) may not be all the
            site has.
        robots: The load's robots.txt files, when it respects them: the one
            already read is used instead of fetching it again.

    Returns:
        Sitemap URLs to walk, in order, at most ``MAX_ROBOTS_SITEMAPS``;
        empty when the site has none, or none could be found.
    """
    parsed = urlparse(start_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    robots_url = origin + "/robots.txt"
    if robots is not None:
        listed = list(robots.of(start_url).sitemaps)
    else:
        response = _fetch(robots_url, _ROBOTS_MAX_BYTES, budget, failed)
        listed = _robots_sitemaps(response, robots_url) if response is not None else []
    if listed:
        return listed
    for path in _WELL_KNOWN_SITEMAPS:
        # Only the head is sniffed; the sitemap walk fetches it in full.
        response = _fetch(origin + path, SITEMAP_SNIFF_BYTES, budget, failed)
        # A soft 404 answers every path with the app's HTML shell.
        content = response.content if response is not None and isinstance(response.content, bytes) else b""
        if looks_like_sitemap(content):
            return [final_url(response, origin + path)]
    return []


def _clamp_pages(requested: Optional[int]) -> int:
    """A site's page limit: its own, else ``WEB_DEFAULT_PAGES``, kept within 1..``WEB_MAX_PAGES``."""
    limit = int(requested) if requested else int(settings.WEB_DEFAULT_PAGES)
    return max(1, min(limit, int(settings.WEB_MAX_PAGES)))


# ``host:port`` at the start of an address: ``urlsplit`` reads ``y.io:8080/c``
# as scheme ``y.io``. A dotted host, or localhost, is never a scheme people
# use, so it is taken as a host; ``tel:911`` or ``mailto:x`` stay schemes.
# The part before the first dot excludes dots, so a run of them can't backtrack.
_HOST_PORT = re.compile(r"^(?:[^:/?#@\s.]*\.[^:/?#@\s]*|localhost):\d+(?:[/?#]|$)", re.IGNORECASE)


def _has_scheme(url: str) -> bool:
    """Whether a stripped address names its scheme (``https://``, ``mailto:``), not ``host:port``.

    Raises:
        ValueError: If the address cannot be parsed.
    """
    return bool(urlsplit(url).scheme) and not _HOST_PORT.match(url)


def is_web_address(url: str) -> bool:
    """Whether ``url`` names a fetchable http(s) address, as the loaders would dial it.

    A missing scheme is taken as ``http://``, as ``validate_url`` does;
    ``host:port/path`` counts as missing one. No DNS lookup: the SSRF check
    runs at fetch time.

    Args:
        url: An address as the user wrote it.

    Returns:
        True when it parses, is http or https, and names a host (and a valid
        port, when it has one). False for an address with a control
        character anywhere, whitespace or a backslash in its host part, a
        host label that is empty or longer than DNS allows, or
        ``user:password@`` credentials: the fetch would send them, and the
        page's stored address would keep them.
    """
    if _CONTROL_CHARACTER.search(url):
        return False
    parts = _web_parts(url)
    if parts is None:
        return False
    if "@" in parts.netloc or "\\" in parts.netloc or any(ch.isspace() for ch in parts.netloc):
        return False
    return _labels_ok(parts.hostname)


def _web_parts(url: str) -> Optional[SplitResult]:
    """The ``urlsplit`` of an http(s) address with a host and a valid port (``http://`` if unnamed), else ``None``.

    The check a stored config's addresses get: one ``is_web_address`` now
    refuses still reads, and its fetch is refused on its own.
    """
    try:
        candidate = url if _has_scheme(url) else "http://" + url
        parts = urlsplit(candidate)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a port out of range
    except ValueError:
        return None
    return parts if parts.scheme in ("http", "https") and host else None


# C0 controls and DEL: a URL never carries them as written.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
# The longest DNS label, in its ASCII (punycode) form.
_MAX_LABEL_LENGTH = 63


def _labels_ok(host: str) -> bool:
    """Whether a host's labels can be dialed: none empty (one trailing root dot allowed), none past 63 as ASCII."""
    if ":" in host:
        return True  # IPv6, from inside brackets
    labels = host.split(".")
    if labels[-1] == "" and len(labels) > 1:
        labels.pop()
    for label in labels:
        if not label:
            return False
        ascii_length = len(label) if label.isascii() else len("xn--") + len(label.encode("punycode"))
        if ascii_length > _MAX_LABEL_LENGTH:
            return False
    return True


class WebsiteConfigError(ValueError):
    """A Website config ``parse_website_config`` refuses.

    The message is English, for logs; ``code`` and ``details`` let the API
    hand the UI something to word itself.

    Attributes:
        code: ``site_limit``, ``skip_limit``, ``url_too_long``,
            ``page_limit``, ``invalid_address`` or ``invalid_config``.
        details: The refusal's numbers: ``max_sites``, ``max_skip``,
            ``max_length``, ``max_pages``, or the offending ``url``; empty
            for ``invalid_config``.
    """

    def __init__(self, message: str, code: str = "invalid_config", details: Optional[Dict[str, Any]] = None):
        """
        Args:
            message: The English message.
            code: The refusal's code.
            details: Its numbers or the offending value.
        """
        super().__init__(message)
        self.code = code
        self.details: Dict[str, Any] = dict(details or {})


def _with_scheme(url: str) -> str:
    """A stripped ``url`` with ``https://`` in front when written without a scheme (``example.com/docs``)."""
    try:
        return url if _has_scheme(url) else "https://" + url
    except ValueError:
        return url


def _entry_url(value: Any, label: str, enforce_limits: bool) -> str:
    """The stripped address of an entry field, with a scheme, or ``WebsiteConfigError`` when it isn't one.

    A write (``enforce_limits``) takes only an ``is_web_address`` at most
    ``MAX_URL_LENGTH`` long and ``MAX_PATH_SEGMENTS`` deep; a stored config
    read back only needs addresses that parse (``_web_parts``). A NUL is
    refused either way: PostgreSQL can't store one in JSONB.
    """
    url = value.strip()
    readable = is_web_address(url) if enforce_limits else "\x00" not in url and _web_parts(url) is not None
    if not readable:
        # The value is echoed back to the client: kept to a URL's length.
        raise WebsiteConfigError(
            f"{label} {url[:200]!r} is not a web address", "invalid_address", {"url": url[:MAX_URL_LENGTH]},
        )
    if enforce_limits and len(url) > MAX_URL_LENGTH:
        raise WebsiteConfigError(
            f"{label} is longer than {MAX_URL_LENGTH} characters", "url_too_long", {"max_length": MAX_URL_LENGTH},
        )
    if enforce_limits and not within_url_limits(_with_scheme(url)):
        raise WebsiteConfigError(
            f"{label} {url[:200]!r} is nested more than {MAX_PATH_SEGMENTS} folders deep",
            "invalid_address",
            {"url": url},
        )
    return _with_scheme(url)


def parse_website_config(
    raw: Union[str, Dict[str, Any], None], enforce_page_cap: bool = True,
) -> Dict[str, Any]:
    """Validate a Website source's config (as stored in ``remote_data``).

    Args:
        raw: The config, as a dict or its JSON.
        enforce_page_cap: Apply the write limits: ``WEB_MAX_PAGES`` on the
            entries (a site's ``max_pages`` is cut to it), ``MAX_SITE_ENTRIES``,
            ``MAX_SKIP_RULES`` and ``MAX_URL_LENGTH`` (addresses, skip rules
            and ``path_prefix``); page entries that are one page by
            ``page_key`` are cut to the first. Writes keep it on. Reading a
            stored config turns it off, so a lowered cap or a config that
            grew past a limit still lists and syncs.
            Every entry URL must parse either way, and hold no NUL. Control
            characters in a skip rule or ``path_prefix`` are refused on a
            write (``invalid_address`` and ``invalid_config``); a read drops
            the rule and strips them from the path.

    Returns:
        ``{"entries": [...], "skip": [...], "keep_links": bool,
        "respect_robots": bool}`` with every entry's fields filled in. An address or skip rule written without a
        scheme (``example.com/docs``) gets ``https://``, so its host parses.

    Raises:
        WebsiteConfigError: A ``ValueError`` with a ``code``: the config is
            malformed or has no entries (``invalid_config``), an entry URL
            isn't a web address (``invalid_address``), or, with
            ``enforce_page_cap``, a limit is passed (``page_limit``,
            ``site_limit``, ``skip_limit``, ``url_too_long``).
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise WebsiteConfigError(f"Website config is not JSON: {e}") from e
    if not isinstance(raw, dict):
        raise WebsiteConfigError("Website config must be an object")
    items = raw.get("entries") or []
    if not isinstance(items, list):
        raise WebsiteConfigError("Website entries must be a list")
    entries = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str) or not item["url"].strip():
            raise WebsiteConfigError("Each website entry needs a url")
        mode = item.get("mode") or "page"
        if mode not in ENTRY_MODES:
            raise WebsiteConfigError(f"Unknown website entry mode {mode!r}")
        entry = {"url": _entry_url(item["url"], "Address", enforce_page_cap), "mode": mode}
        if mode == "site":
            discovery = item.get("discovery") or "auto"
            if discovery not in DISCOVERY_MODES:
                raise WebsiteConfigError(f"Unknown page discovery {discovery!r}")
            max_pages = item.get("max_pages")
            if max_pages is not None and (
                not isinstance(max_pages, int) or isinstance(max_pages, bool) or max_pages < 1
            ):
                raise WebsiteConfigError("max_pages must be a positive whole number")
            if enforce_page_cap and max_pages is not None:
                # Cut, not refused: a site saved before the cap was lowered
                # still saves (the source settings can't edit its limit).
                max_pages = min(max_pages, int(settings.WEB_MAX_PAGES))
            sitemap_url = item.get("sitemap_url")
            if isinstance(sitemap_url, str) and sitemap_url.strip():
                sitemap_url = _entry_url(sitemap_url, "Sitemap address", enforce_page_cap)
            else:
                sitemap_url = None
            path_prefix = str(item.get("path_prefix") or "")
            if _CONTROL_CHARACTER.search(path_prefix):
                if enforce_page_cap:
                    raise WebsiteConfigError("Path has control characters in it")
                path_prefix = _CONTROL_CHARACTER.sub("", path_prefix)
            if enforce_page_cap and len(path_prefix) > MAX_URL_LENGTH:
                raise WebsiteConfigError(
                    f"Path is longer than {MAX_URL_LENGTH} characters", "url_too_long", {"max_length": MAX_URL_LENGTH},
                )
            entry.update({
                "max_pages": max_pages,
                "path_prefix": path_prefix,
                "include_subdomains": bool(item.get("include_subdomains")),
                "discovery": discovery,
                "sitemap_url": sitemap_url,
            })
        entries.append(entry)
    if not entries:
        raise WebsiteConfigError("A website source needs at least one page or site")
    rules = raw.get("skip") or []
    skip = [_with_scheme(r.strip()) for r in rules if isinstance(r, str) and r.strip()] if isinstance(rules, list) else []
    # A rule with a control character matches no address a crawl meets, and
    # one with a NUL can't be stored: refused on a write, dropped on a read.
    bad_rule = next((rule for rule in skip if _CONTROL_CHARACTER.search(rule)), None)
    if bad_rule is not None and enforce_page_cap:
        raise WebsiteConfigError(
            f"Skip rule {bad_rule[:200]!r} is not a web address", "invalid_address", {"url": bad_rule[:MAX_URL_LENGTH]},
        )
    if bad_rule is not None:
        skip = [rule for rule in skip if not _CONTROL_CHARACTER.search(rule)]
    if enforce_page_cap:
        # Variants of one page (``/new``, ``/new/``, ``www.``, a fragment)
        # are one entry: the first is kept.
        page_keys = set()
        unique = []
        for entry in entries:
            if entry["mode"] == "page":
                key = page_key(entry["url"])
                if key in page_keys:
                    continue
                page_keys.add(key)
            unique.append(entry)
        entries = unique
        cap = int(settings.WEB_MAX_PAGES)
        # A site brings at least one page, so it counts toward the cap too.
        if len(entries) > cap:
            raise WebsiteConfigError(f"A website source holds up to {cap} pages", "page_limit", {"max_pages": cap})
        if sum(1 for entry in entries if entry["mode"] == "site") > MAX_SITE_ENTRIES:
            raise WebsiteConfigError(
                f"A website source holds up to {MAX_SITE_ENTRIES} sites", "site_limit", {"max_sites": MAX_SITE_ENTRIES},
            )
        if len(skip) > MAX_SKIP_RULES:
            raise WebsiteConfigError(
                f"A website source holds up to {MAX_SKIP_RULES} skip rules", "skip_limit", {"max_skip": MAX_SKIP_RULES},
            )
        if any(len(rule.removesuffix("*")) > MAX_URL_LENGTH for rule in skip):
            raise WebsiteConfigError(
                f"A skip rule is longer than {MAX_URL_LENGTH} characters", "url_too_long", {"max_length": MAX_URL_LENGTH},
            )
    return {
        "entries": entries,
        "skip": skip,
        "keep_links": bool(raw.get("keep_links")),
        "respect_robots": bool(raw.get("respect_robots")),
    }


def _entry_settings(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """A site entry's settings, which tell its report from that of another crawl of the same address."""
    return {
        key: entry.get(key) for key in ("path_prefix", "include_subdomains", "discovery", "sitemap_url", "max_pages")
    }


class WebsiteLoader(BaseRemote):
    """Load a Website source's pages and sites into documents."""

    def __init__(self) -> None:
        """Start with an empty report."""
        # What the last load did: its page count, per site (its address and
        # settings, as one address may be crawled twice) how pages were found,
        # whether the page limit cut it short and how many addresses robots.txt
        # left out, and whether the limit left anything out at all.
        # Read by the worker for its notice.
        self.report: Dict[str, Any] = {}
        # ``{url: reason}`` of the pages the last load could not fetch (not
        # those that answered 404 or 410), and ``accepts`` of each site entry
        # whose pages could not all be listed (discovery or a sitemap failed
        # to fetch, a crawled page failed for now, the fetch budget or the deadline ran
        # out, robots.txt disallows the start page of a crawl, or the site
        # loaded nothing for no known reason): a sync keeps the indexed chunks of those pages, and
        # of every page of those sites it did not load, except the pages
        # robots.txt disallows themselves (``disallows``).
        self.fetch_failed: Dict[str, str] = {}
        self.incomplete_scopes: List[Callable[[str], bool]] = []
        # The addresses that answered 404 or 410: gone even within such a site.
        self.gone: Set[str] = set()
        # The pages a load of nothing says nothing about (``BaseRemote.undecided``): a page entry left
        # without an answer, whatever kept it from one, a site's page with no text, and where they redirected
        # (a page entry's targets also in ``redirect_targets``).
        self.undecided: Set[str] = set()
        self.redirect_targets: Set[str] = set()
        # Where each address asked for leads, when a fetch of it told (``BaseRemote.led_to``).
        self.led_to: Dict[str, Set[str]] = {}
        # True after a load of nothing that robots.txt wholly explains, but for
        # the pages in ``undecided``: a sync takes it at its word. ``None`` after any other.
        self.listing_complete: Optional[bool] = None
        # What ``disallows`` answers from: the load's robots.txt files (``None``
        # when they are not respected, or no site is listed), the pages the
        # load holds, and the page entries whose address it got no answer for.
        self._robots: Optional[RobotsFiles] = None
        self._loaded: Set[str] = set()
        self._unanswered: Set[str] = set()

    def disallows(self, url: str, aliases: Iterable[str] = ()) -> bool:
        """Whether the last load left an indexed page out because the site's robots.txt disallows the page itself.

        A sync removes such a page whatever else it would keep it for: a site
        not listed whole, an old address of it that failed, a load of nothing.

        Args:
            url: The page's own address.
            aliases: The other addresses that led to it.

        Returns:
            False when the source does not respect robots.txt, the file of the
            page's host could not be read, the load holds the page, or a page
            entry the load got no answer for leads to it (those are fetched
            whatever robots.txt says).
        """
        if self._robots is None:
            return False
        own = _page_key_or_none(url)
        if own is None or own in self._loaded:
            return False
        if self._unanswered and self._unanswered & {own, *map(_page_key_or_none, aliases)}:
            return False
        return self._robots.disallows(url)

    def load_data(self, inputs: Union[str, Dict[str, Any]]) -> List[Document]:
        """Fetch every entry, drop duplicates, and name pages for the file tree.

        Args:
            inputs: The Website config (see ``parse_website_config``).

        Returns:
            One document per page: the pages first, then each site's, in entry
            order. ``WEB_MAX_PAGES`` caps the total, pages kept unchanged (D22)
            included, so sites get what the pages leave; page entries past it
            (a stored config read after the cap was lowered) are left out in
            entry order, and ``report`` says so. Every fetch, discovery included, is charged to one
            budget (``fetch_budget_for``), so failed or non-HTML fetches can't
            multiply across sites; no fetch starts after the load's deadline
            (``load_deadline_for``), and what is left then is reported like
            pages past the limit. Each document's ``requested_urls`` lists
            the other addresses that led to its page (``note_requested_url``):
            entries or links that redirect to a page already loaded are
            merged into its document instead of dropped. A page that answered
            ``304 Not Modified`` but must move (a host added or removed changes
            the naming, ``_named_otherwise``) is fetched whole: a page entry
            as written, a site's page as its site would (``_move_site_page``).
        """
        self.fetch_failed, self.incomplete_scopes, self.gone, self.undecided = {}, [], set(), set()
        self.redirect_targets, self.led_to = set(), {}
        self.listing_complete = None
        self._robots, self._loaded, self._unanswered = None, set(), set()
        # Pages a page entry or a sitemap listed that answered ``304 Not Modified`` (D22). A crawl
        # fetches every page: it needs the links of each.
        self.not_modified = set()
        # A stored config: the write limits don't apply, the fetch budget does.
        config = parse_website_config(inputs, enforce_page_cap=False)
        keep_links = config["keep_links"]
        cap = int(settings.WEB_MAX_PAGES)
        fetches = FetchBudget(fetch_budget_for(cap), deadline=time.monotonic() + load_deadline_for(cap))
        robots = RobotsFiles(fetches) if config["respect_robots"] else None
        if any(entry["mode"] == "site" for entry in config["entries"]):
            self._robots = robots
        documents: List[Document] = []
        # The document of each page, by page_key.
        seen: Dict[str, Document] = {}
        site_reports = []
        # The unchanged pages the page entries name, and those of each site.
        listed_unchanged: Set[str] = set()
        site_unchanged: List[UnchangedPages] = []

        # Page entries the cap left out (a stored config past a lowered cap),
        # and those left when the load ran out of time.
        pages_cut = 0
        pages_late = 0

        entries = sorted(config["entries"], key=lambda entry: entry["mode"] != "page")
        for entry in entries:
            report = None
            unchanged_before = len(self.not_modified)
            if entry["mode"] == "page":
                try:
                    key = page_key(entry["url"])
                except ValueError:
                    logger.warning(f"Skipping unparseable page {entry['url']!r}")
                    continue
                if key in seen:
                    continue
                if self._page_count(seen) >= cap:
                    pages_cut += 1
                    continue
                if fetches.deadline is not None and time.monotonic() >= fetches.deadline:
                    pages_late += 1
                    # Out of time is not gone: a sync keeps what the page has indexed.
                    self.fetch_failed[entry["url"]] = _OUT_OF_TIME
                    continue
                page_loader = WebLoader(keep_links=keep_links, budget=fetches)
                page_loader.previous = self.previous
                docs = page_loader.load_data([entry["url"]])
                self.fetch_failed.update(page_loader.fetch_failed)
                self.gone.update(page_loader.gone)
                self.undecided.update(page_loader.undecided)
                self.redirect_targets.update(page_loader.redirect_targets)
                self._note_led_to(page_loader.led_to)
                self.not_modified.update(page_loader.not_modified)
                listed_unchanged.update(page_loader.not_modified)
            else:
                out_of_fetches = fetches.spent()
                pages_left = 0 if out_of_fetches else min(cap - self._page_count(seen), fetches.remaining)
                if pages_left < 1:
                    site_reports.append({
                        **_entry_settings(entry), "url": entry["url"], "found_with": None, "pages": 0,
                        "limit_reached": True, "robots_skipped": 0,
                    })
                    if out_of_fetches:
                        # Not read at all, so none of its pages is gone; the page cap is no failure.
                        self.incomplete_scopes.append(SiteScope(
                            entry["url"], entry.get("path_prefix", ""), entry.get("include_subdomains", False),
                            config["skip"],
                        ).accepts)
                    continue
                unchanged_sites = len(site_unchanged)
                docs, report = self._load_site(
                    entry, config["skip"], keep_links, pages_left, fetches, self.fetch_failed, self.incomplete_scopes,
                    self.gone, previous=self.previous, not_modified=self.not_modified, robots=robots,
                    unchanged=site_unchanged, undecided=self.undecided, note_led_to=self._note_led_to,
                )
                report = {**_entry_settings(entry), **report}
                for pages in site_unchanged[unchanged_sites:]:
                    pages.report = report
                site_reports.append(report)
            added = 0
            for doc in docs:
                doc.extra_info.setdefault("requested_urls", [])
                key = page_key(doc.extra_info["source"])
                if key in seen:
                    # The page again (an entry or link that redirects to it):
                    # one document, listing every address that led to it.
                    merge_requested_urls(seen[key], doc)
                    continue
                seen[key] = doc
                documents.append(doc)
                added += 1
            # A page found unchanged is one of the entry's pages too, kept as indexed.
            added += len(self.not_modified) - unchanged_before
            if report is not None:
                # A page already loaded (by a page entry or an earlier site)
                # isn't this site's.
                report["pages"] = added

        if pages_cut:
            logger.info(f"Website load: {pages_cut} page entries left out at the {cap}-page cap")
        if pages_late:
            logger.warning(f"Website load: {pages_late} page entries left out when the load ran out of time")
        # Name pages after the whole load, so one host stays path-only and
        # several hosts get a folder each.
        # The pages kept unchanged count: naming them otherwise would move every other page.
        include_host = spans_multiple_hosts([d.extra_info["source"] for d in documents] + sorted(self.not_modified))
        moved = self._named_otherwise(include_host)
        if moved:
            # A host added or removed moves every page in or out of a host folder: a page
            # kept unchanged would stay where it is, so it is fetched whole to move too.
            page_loader = WebLoader(keep_links=keep_links, budget=fetches)
            docs = page_loader.load_data([key for key in moved if key in listed_unchanged])
            for key in moved:
                if key not in listed_unchanged:
                    docs += self._move_site_page(
                        key, [pages for pages in site_unchanged if key in pages.keys], keep_links, fetches,
                    )
            # Only a page that came back, or answered gone, leaves the pages kept
            # unchanged: one whose fetch failed stays as indexed, at its old path.
            answered = set(page_loader.gone)
            for doc in docs:
                answered.update(
                    document_key(address)
                    for address in [doc.extra_info["source"], *doc.extra_info.get("requested_urls", [])]
                )
            self.not_modified.difference_update(key for key in moved if key in answered)
            self.fetch_failed.update(page_loader.fetch_failed)
            self.gone.update(page_loader.gone)
            self.undecided.update(page_loader.undecided)
            self.redirect_targets.update(page_loader.redirect_targets)
            self._note_led_to(page_loader.led_to)
            for doc in docs:
                doc.extra_info.setdefault("requested_urls", [])
                key = page_key(doc.extra_info["source"])
                if key in seen:
                    merge_requested_urls(seen[key], doc)
                    continue
                seen[key] = doc
                documents.append(doc)
        if _LEADS_TO_DISALLOWED in self.fetch_failed.values():
            # A page entry follows its redirects whatever robots.txt says: a page it loaded is not kept as it was.
            led = {
                _page_key_or_none(address) for doc in documents
                for address in [doc.extra_info["source"], *doc.extra_info["requested_urls"]]
            }
            self.fetch_failed = {
                url: reason for url, reason in self.fetch_failed.items()
                if reason != _LEADS_TO_DISALLOWED or _page_key_or_none(url) not in led
            }
        for doc in documents:
            doc.extra_info["file_path"] = url_to_virtual_path(doc.extra_info["source"], include_host)
        self.report = {
            "pages": len(documents),
            "sites": site_reports,
            # Whether the page limit left anything out: a page entry past the
            # cap or the load's deadline, or a site cut short.
            "limit_reached": bool(pages_cut or pages_late) or any(site["limit_reached"] for site in site_reports),
        }
        if self._robots is not None or not documents:
            unchanged = {_page_key_or_none(address) for address in self.not_modified}
            self._loaded = set(seen) | unchanged
            answered = {
                _page_key_or_none(address)
                for address in [*self.gone, *(a for doc in documents for a in doc.extra_info["requested_urls"])]
            }
            self._unanswered = {
                _page_key_or_none(entry["url"]) for entry in entries if entry["mode"] == "page"
            } - self._loaded - answered - {None}
            asked = {
                entry["url"] for entry in entries
                if entry["mode"] == "page" and _page_key_or_none(entry["url"]) in self._unanswered
            }
            self.undecided |= asked
            # Another entry may redirect to one that is asked for itself.
            self.redirect_targets -= asked
        if self._robots is not None and not (
            documents or self.not_modified or self.incomplete_scopes or self._unanswered
        ):
            # Each site that loads nothing for another reason is in ``incomplete_scopes``.
            self.listing_complete = True
        # A page kept unchanged keeps the path it is indexed at: a fetched page never takes it.
        fetched = {document_key(doc.extra_info["source"]) for doc in documents}
        reserved = {
            path for doc_key, path in self.held_paths.items() if doc_key in self.not_modified and doc_key not in fetched
        }
        return dedupe_virtual_paths(documents, reserved)

    def _note_led_to(self, led_to: Mapping[str, Set[str]]) -> None:
        """Add where a page, sitemap or crawl loader found its addresses to lead to the load's ``led_to``."""
        for url, targets in led_to.items():
            self.led_to.setdefault(url, set()).update(targets)

    def _move_site_page(
        self, key: str, sites: List[UnchangedPages], keep_links: bool, fetches: FetchBudget,
    ) -> List[Document]:
        """Fetch whole a site's page that answered ``304 Not Modified`` but must move, as its site would.

        It is no page entry: the scope and robots.txt of the site that listed
        it cover it and wherever it now redirects. A page that leads where no
        site of its may go is left out, as if the sitemap had just listed it;
        one that can't be fetched now stays as indexed, and so does one that a
        site of its could not be asked about (the load ran out of time). So do
        the pages robots.txt alone turned away when they were all the site
        had: nothing disallows them themselves. The site was listed whole all the same.

        Args:
            key: The page's ``doc_key``.
            sites: The sites that listed it.
            keep_links: Keep the URL of links inside sentences.
            fetches: The load's fetch budget.

        Returns:
            The page's document, if it loaded.
        """
        docs: List[Document] = []
        dropped = False
        disallowed = True
        for site in sites:
            if not site.accepts(key):
                if not site.rejects(key):
                    # Not asked is not turned down, whatever the sites before it said.
                    self.fetch_failed[key] = _OUT_OF_TIME if site.guard.cut_short else ROBOTS_UNREAD
                    dropped = False
                    break
                continue
            loader = SitemapLoader(
                accept=site.accepts, keep_links=keep_links, budget=fetches,
                check_hop=site.guard.check_hop if site.guard is not None else None,
                rejects=site.rejects,
            )
            docs = loader.load_pages([key])
            if site.guard is not None:
                site.report["robots_skipped"] = site.guard.skipped
            self.fetch_failed.update(loader.fetch_failed)
            self.undecided.update(loader.undecided)
            self._note_led_to(loader.led_to)
            if loader.gone:
                self.gone.update(loader.gone)
                self.not_modified.discard(key)
            # Another site that lists the page may reach further.
            dropped = bool(loader.dropped)
            disallowed = disallowed and bool(loader.disallowed)
            if not dropped:
                break
        if dropped:
            self.not_modified.discard(key)
            # Counted by the first site that listed it.
            first = sites[0]
            first.report["pages"] = max(0, first.report["pages"] - 1)
            first.turned_down[key] = disallowed
            # The site is left with no page (``_load_site``).
            if not first.report["pages"] and all(first.turned_down.values()) and not first.capped:
                self.fetch_failed.update(dict.fromkeys(first.turned_down, _LEADS_TO_DISALLOWED))
            elif not first.report["pages"]:
                # No proof that its pages are gone.
                self.incomplete_scopes.append(first.may_hold)
        return docs

    def _named_otherwise(self, include_host: bool) -> List[str]:
        """The pages kept unchanged (D22) indexed in the folder the other naming gives them, by key.

        A page is named by its path while the source spans one host, under its
        host's folder once it spans more (``url_to_virtual_path``). A path with
        an empty segment (``a//b.md``, from before the naming dropped them) moves
        too. A path that matches neither naming (an address spelled otherwise)
        is left where it is.

        Args:
            include_host: Whether the pages are named under their host now.
        """
        moved = []
        for doc_key in sorted(self.not_modified):
            held = self.held_paths.get(doc_key)
            if not held:
                continue
            folder = posixpath.dirname(held)
            if "" in held.split("/") or (
                folder == posixpath.dirname(url_to_virtual_path(doc_key, not include_host))
                and folder != posixpath.dirname(url_to_virtual_path(doc_key, include_host))
            ):
                moved.append(doc_key)
        return moved

    def _page_count(self, loaded: Mapping[str, Any]) -> int:
        """The pages the load holds so far: those it fetched and those kept unchanged (D22), each once.

        A page kept on ``304 Not Modified`` stays in the source, so it counts
        toward ``WEB_MAX_PAGES`` like a fetched one.

        Args:
            loaded: The fetched pages' documents, by ``page_key``.

        Returns:
            How many distinct pages that is.
        """
        held = set()
        for doc_key in self.not_modified:
            try:
                held.add(page_key(doc_key))
            except ValueError:
                held.add(doc_key)
        return len(held | set(loaded))

    @staticmethod
    def _load_site(
        entry: Dict[str, Any], skip: List[str], keep_links: bool, budget: int, fetches: FetchBudget,
        fetch_failed: Optional[Dict[str, str]] = None,
        incomplete_scopes: Optional[List[Callable[[str], bool]]] = None,
        gone: Optional[Set[str]] = None,
        previous: Optional[Mapping[str, Mapping[str, Any]]] = None,
        not_modified: Optional[Set[str]] = None,
        robots: Optional[RobotsFiles] = None,
        unchanged: Optional[List[UnchangedPages]] = None,
        undecided: Optional[Set[str]] = None,
        note_led_to: Optional[Callable[[Mapping[str, Set[str]]], None]] = None,
    ) -> Tuple[List[Document], Dict[str, Any]]:
        """Load one whole-site entry through its sitemap, else by following links.

        Args:
            entry: A ``site`` entry from ``parse_website_config``.
            skip: The source's skip rules.
            keep_links: Keep the URL of links inside sentences.
            budget: The most pages the source has left; lowers the entry's limit.
            fetches: The load's fetch budget, charged for discovery and pages.
            fetch_failed: Collects ``{url: reason}`` of the pages whose fetch failed.
            incomplete_scopes: Collects the entry's ``accepts`` when its pages
                could not all be listed: sitemap discovery could not fetch
                robots.txt or a well-known sitemap, a sitemap failed to fetch
                or was read only in part (a crawl that follows doesn't make
                up for it: a page only the sitemap lists may be there), a
                crawled page failed for a reason that may pass (its links
                were never followed; ``unreachable_for_now``), the
                fetch budget or the load's deadline ran out (not the page
                limit), robots.txt disallows the start page of a crawl (so
                no page can be found, allowed or not), or nothing loaded
                at all for a reason other than robots.txt, or with pages left
                past a limit. A disallowed page
                in a sitemap or behind a link is no such reason: what the
                rest leads to is the site; nor is a page that redirects to
                one, which is kept through ``fetch_failed`` when the site
                loads no other. A page of the
                site the load left out may then still be there, unless
                robots.txt disallows it. A site whose robots.txt
                could not be read is collected with that as its ``reason``
                (``UnreadRobotsScope``).
            gone: Collects the pages that answered 404 or 410.
            previous: What the index holds of each page, so a sitemap's pages
                are asked for only if they changed (D22); a crawl fetches all.
            not_modified: Collects the ``doc_key`` of the pages that answered
                ``304 Not Modified``.
            robots: The load's robots.txt files, when the source respects them:
                the site's crawl and sitemaps then leave out what they
                disallow, and nothing is fetched while the start address's
                robots.txt can't be read.
            unchanged: Collects the same pages with the entry's scope and
                robots.txt rules, for a page that must be fetched again.
            undecided: Collects the pages that answered with no text.
            note_led_to: Given where the addresses fetched lead (``BaseRemote.led_to``).

        Returns:
            The pages, and a report: the start URL, ``found_with`` (``sitemap``,
            ``links`` or ``None``), the page count, ``limit_reached`` and
            ``robots_skipped``, how many addresses robots.txt left out.
        """
        url = entry["url"]
        limit = max(1, min(_clamp_pages(entry.get("max_pages")), budget))
        scope = SiteScope(url, entry.get("path_prefix", ""), entry.get("include_subdomains", False), skip)
        discovery = entry.get("discovery", "auto")
        pasted_sitemap = is_sitemap_url(url)
        guard = RobotsFilter(scope, robots) if robots is not None else None
        accepts = guard.accepts if guard is not None else scope.accepts
        if robots is not None and robots.of(url).rules is None:
            if incomplete_scopes is not None:
                incomplete_scopes.append(UnreadRobotsScope(scope.accepts))
            return [], {
                "url": url, "found_with": None, "pages": 0, "limit_reached": False, "robots_skipped": 0,
            }
        if guard is not None and not pasted_sitemap:
            # The start address is one of the site's: counted when disallowed, though no list names it.
            accepts(url)
            guard.blocked = False

        docs: List[Document] = []
        found_with = None
        limit_reached = False
        failed: Dict[str, str] = {}
        # Addresses sitemap discovery could not fetch this time.
        undiscovered: List[str] = []
        if entry.get("sitemap_url"):
            sitemaps = [entry["sitemap_url"]]
        elif pasted_sitemap:
            sitemaps = [url]
        elif discovery in ("auto", "sitemap"):
            sitemaps = discover_sitemaps(url, fetches, undiscovered, robots)
        else:
            sitemaps = []
        incomplete = bool(undiscovered)
        # Whether the sitemap's pages were found, unchanged since their last fetch (D22).
        sitemap_unchanged = False
        # Whether robots.txt is why nothing loads: the listing is whole, and holds no page it allows.
        ruled_out = False
        # The pages that lead to a disallowed address, not disallowed themselves.
        turned_away: Set[str] = set()
        # Whether a limit left something of the site unread.
        capped = False
        if sitemaps:
            loader = SitemapLoader(
                limit=limit, accept=accepts, keep_links=keep_links, budget=fetches,
                check_hop=guard.check_hop if guard is not None else None,
                rejects=guard.rejects if guard is not None else None,
            )
            loader.previous = previous or {}
            urls = loader.collect_urls(sitemaps)
            if urls:
                docs = loader.load_pages(urls)
                sitemap_unchanged = bool(loader.not_modified)
                if not_modified is not None:
                    not_modified.update(loader.not_modified)
                if unchanged is not None and loader.not_modified:
                    unchanged.append(UnchangedPages(
                        set(loader.not_modified), scope, guard, capped=loader.limit_reached or loader.walk_capped,
                    ))
                found_with = "sitemap"
                limit_reached = loader.limit_reached
                failed.update(loader.fetch_failed)
                if gone is not None:
                    gone.update(loader.gone)
                if undecided is not None:
                    undecided.update(loader.undecided)
                if note_led_to is not None:
                    note_led_to(loader.led_to)
                if len(loader.disallowed) == len(urls):
                    # Every page it lists leads to a disallowed address: read whole, as with one it lists.
                    ruled_out = not loader.listing_failed
                    turned_away.update(loader.disallowed)
            elif guard is not None:
                ruled_out = guard.blocked and not loader.listing_failed
            capped = loader.limit_reached or loader.walk_capped
            incomplete = incomplete or loader.listing_failed
        crawls = not docs and not sitemap_unchanged and discovery != "sitemap" and not pasted_sitemap
        # A start page outside the scope is fetched for its links, but never one robots.txt disallows.
        if crawls and guard is not None and not guard.permits(url):
            # Nothing can be found from here: no proof the pages robots.txt allows are gone,
            # unless a sitemap was read and lists none.
            incomplete = incomplete or not ruled_out
        elif crawls:
            if guard is not None:
                guard.blocked = False
            loader = CrawlerLoader(
                accepts, limit=limit, keep_links=keep_links, budget=fetches,
                accept_link=guard.accepts_link if guard is not None else None,
                check_hop=guard.check_hop if guard is not None else None,
            )
            docs = loader.load_data(url)
            found_with = "links" if docs else None
            limit_reached = loader.limit_reached
            failed.update(loader.fetch_failed)
            if gone is not None:
                gone.update(loader.gone)
            if undecided is not None:
                undecided.update(loader.undecided)
            if note_led_to is not None:
                note_led_to(loader.led_to)
            capped = capped or loader.limit_reached
            # Pages the crawl reaches are updated, but it can't confirm a
            # page gone that only a sitemap it could not read would list, nor
            # one it ran out of fetches or time before reaching, nor one only
            # a page that failed for now links to. A refused page (401, 403)
            # is kept by its ``fetch_failed`` entry and holds back no other.
            incomplete = incomplete or loader.transient_failure or loader.cut_short
            turned_away.update(loader.disallowed)
            if (
                guard is not None and (guard.blocked or loader.disallowed)
                and not loader.start_dropped and not loader.gone
            ):
                ruled_out = True
        if limit_reached and fetches.spent():
            # Stopped at a limit with no fetches left: the limit came from the
            # fetches left (``budget`` is at most ``fetches.remaining``), not
            # only the page cap, so the pages past it are not known to be gone.
            incomplete = True
        if guard is not None and (guard.unread or guard.cut_short):
            incomplete = True
        if not docs and not sitemap_unchanged and not incomplete and not failed and (not ruled_out or capped):
            # Nothing loaded and nothing reported why, or not for the pages a limit left out:
            # no proof the site's pages are gone.
            logger.warning(f"Website site entry {url} loaded no page and reported no failure; keeping its pages")
            incomplete = True
        if fetch_failed is not None:
            fetch_failed.update(failed)
            if not docs and not sitemap_unchanged and ruled_out:
                # All the site has left, and no robots.txt disallows them: kept as indexed.
                fetch_failed.update(dict.fromkeys(turned_away, _LEADS_TO_DISALLOWED))
        if incomplete_scopes is not None and (incomplete or (not docs and not sitemap_unchanged and failed)):
            if guard is not None and guard.unread:
                # First, as the reason that fits the pages of those hosts.
                incomplete_scopes.append(UnreadRobotsScope(guard.is_unread))
            incomplete_scopes.append(guard.may_hold if guard is not None else scope.accepts)
        return docs, {
            "url": url, "found_with": found_with, "pages": len(docs), "limit_reached": limit_reached,
            "robots_skipped": guard.skipped if guard is not None else 0,
        }
