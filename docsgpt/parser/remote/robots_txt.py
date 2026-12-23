"""robots.txt rules, read as RFC 9309 says, for Website sources that respect them.

The standard library's ``urllib.robotparser`` takes the first rule that
matches and reads ``*`` and ``$`` in a path as plain characters, so it gets
common files wrong. Here the longest matching rule decides, an ``Allow`` wins
a tie, ``*`` stands for any characters and a final ``$`` for the end.

The file is untrusted: rules are matched without regular expressions, a rule
without ``*`` costs a set of dictionary lookups however many there are, and the
rules with one are capped (``MAX_WILDCARD_CHARS``).
"""

import logging
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from docsgpt.parser.remote.page_content import normalize_percent_encoding

logger = logging.getLogger(__name__)

# The product token a robots.txt names DocsGPT by.
ROBOTS_AGENT = "DocsGPT"

# Characters of rules with a ``*`` kept in all, in file order. Each is checked
# against every address, so this bounds the work per address; real files hold a
# few hundred such rules of a few dozen characters.
MAX_WILDCARD_CHARS = 100_000

# Only these end a line: ``str.splitlines`` also splits at form feeds and more.
_LINE_END = re.compile(r"\r\n|\r|\n")
_PRODUCT_TOKEN = re.compile(r"[A-Za-z_-]+")


def _spelled(text: str) -> str:
    """A path in one percent-encoding, a literal ``*`` or ``$`` written encoded, as a rule has to write it."""
    return normalize_percent_encoding(text).replace("*", "%2A").replace("$", "%24")


def _target(url: str) -> str:
    """What rules are matched against: the address's path and query, ``/`` when it has none.

    Raises:
        ValueError: If the address cannot be parsed.
    """
    address = url.partition("#")[0]
    parts = urlsplit(address)
    query = f"?{parts.query}" if parts.query or address.endswith("?") else ""
    return _spelled((parts.path or "/") + query)


class _WildcardRule:
    """A rule with a ``*`` in its path."""

    __slots__ = ("length", "allow", "head", "middle", "tail")

    def __init__(self, pattern: str, anchored: bool, length: int, allow: bool):
        """
        Args:
            pattern: The path, normalised, without its final ``$``.
            anchored: Whether it ended in ``$``.
            length: The rule's length, which decides between rules that match.
            allow: Whether it is an ``Allow``.
        """
        head, *middle = pattern.split("*")
        self.head = head
        # What an anchored rule must end with; ``None`` when anything may follow.
        self.tail: Optional[str] = middle.pop() if anchored else None
        self.middle: Tuple[str, ...] = tuple(part for part in middle if part)
        self.length = length
        self.allow = allow

    def matches(self, target: str) -> bool:
        """Whether the rule covers ``target``: each part is searched for once, after the one before it."""
        if not target.startswith(self.head):
            return False
        position = len(self.head)
        for part in self.middle:
            found = target.find(part, position)
            if found < 0:
                return False
            position = found + len(part)
        if self.tail is None:
            return True
        return len(target) - len(self.tail) >= position and target.endswith(self.tail)


class RobotsRules:
    """The rules of one robots.txt that apply to one crawler."""

    def __init__(self, rules: List[Tuple[str, bool]]):
        """
        Args:
            rules: ``(path, allow)`` of each rule, as written. A path that starts
                with neither ``/`` nor ``*`` (an empty one included) matches nothing.
        """
        # ``{path: allow}`` of the rules without a ``*``: those covering
        # everything below their path, and those ending in ``$``.
        self._prefixes: Dict[str, bool] = {}
        self._exact: Dict[str, bool] = {}
        self._wildcards: List[_WildcardRule] = []
        room = MAX_WILDCARD_CHARS
        dropped = 0
        for path, allow in rules:
            if not path.startswith(("/", "*")):
                continue
            anchored = path.endswith("$")
            pattern = normalize_percent_encoding(path[:-1] if anchored else path).replace("$", "%24")
            if "*" not in pattern:
                known = self._exact if anchored else self._prefixes
                # An Allow wins over a Disallow of the same path.
                known[pattern] = allow or known.get(pattern, False)
                continue
            length = len(pattern) + anchored
            if length > room:
                dropped += 1
                continue
            room -= length
            self._wildcards.append(_WildcardRule(pattern, anchored, length, allow))
        if dropped:
            logger.warning(f"Ignoring {dropped} robots.txt rules with wildcards past {MAX_WILDCARD_CHARS} characters")
        # The first that matches decides: longest first, an Allow before a Disallow.
        self._wildcards.sort(key=lambda rule: (-rule.length, not rule.allow))
        self._prefix_lengths = sorted({len(prefix) for prefix in self._prefixes}, reverse=True)

    def allows(self, url: str) -> bool:
        """Whether the crawler may fetch an address.

        Args:
            url: The address; only its path and query count.

        Returns:
            What the longest rule that matches says, True when none does.

        Raises:
            ValueError: If the address cannot be parsed.
        """
        if not self._prefixes and not self._exact and not self._wildcards:
            return True
        target = _target(url)
        # (length, allow) of the best rule so far; True sorts last, so an Allow wins a tie.
        best = (-1, True)
        if target in self._exact:
            best = (len(target) + 1, self._exact[target])
        for length in self._prefix_lengths:
            if length < best[0]:
                break
            if length <= len(target) and target[:length] in self._prefixes:
                best = max(best, (length, self._prefixes[target[:length]]))
                break
        for rule in self._wildcards:
            if rule.length < best[0]:
                break
            if rule.matches(target):
                best = max(best, (rule.length, rule.allow))
                break
        return best[1]


def parse_robots(text: str, agent: str = ROBOTS_AGENT) -> RobotsRules:
    """The rules a robots.txt has for a crawler.

    Groups that name the crawler are read as one, whatever their place in the
    file; the ``*`` groups count only when none does. A line that is not a
    ``User-agent``, ``Allow`` or ``Disallow`` is skipped and splits no group,
    so an HTML page served in the file's place holds no rules.

    Args:
        text: The file.
        agent: The crawler's product token, compared without regard to case.

    Returns:
        The rules.
    """
    own: List[Tuple[str, bool]] = []
    others: List[Tuple[str, bool]] = []
    named = False
    # Whether the group being read names the crawler, and whether it names ``*``.
    is_own = is_any = False
    in_rules = False
    for line in _LINE_END.split(text.removeprefix("\ufeff")):
        key, colon, value = line.partition("#")[0].partition(":")
        if not colon:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                is_own = is_any = in_rules = False
            if value.split(None, 1)[:1] == ["*"]:
                is_any = True
                continue
            # ``DocsGPT/1.0`` names the token before the slash.
            token = _PRODUCT_TOKEN.match(value)
            if token and token.group(0).lower() == agent.lower():
                is_own = named = True
        elif key in ("allow", "disallow"):
            in_rules = True
            rule = (value, key == "allow")
            if is_own:
                own.append(rule)
            if is_any:
                others.append(rule)
    return RobotsRules(own if named else others)
