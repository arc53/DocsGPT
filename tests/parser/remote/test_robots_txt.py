"""Tests for the robots.txt matcher (RFC 9309)."""

import time

import pytest

from docsgpt.parser.remote.robots_txt import parse_robots

pytestmark = pytest.mark.unit


def allowed(text: str, path: str) -> bool:
    return parse_robots(text).allows(f"https://x.io{path}")


def any_agent(*lines: str) -> str:
    return "\n".join(["User-agent: *", *lines])


class TestPaths:
    @pytest.mark.parametrize("path, expected", [
        ("/private", False), ("/private/a", False), ("/privateer", False), ("/public", True), ("/a/private", True),
        ("/Private", True), ("/", True), ("", True),
    ])
    def test_a_rule_covers_everything_that_starts_with_its_path(self, path, expected):
        assert allowed(any_agent("Disallow: /private"), path) is expected

    @pytest.mark.parametrize("rule, path, expected", [
        ("/*.pdf", "/a/b.pdf", False),
        ("/*.pdf", "/a/b.pdf?x=1", False),
        ("/*.pdf$", "/a/b.pdf", False),
        ("/*.pdf$", "/a/b.pdf?x=1", True),
        ("/*.pdf$", "/a.pdf/b.pdf", False),
        ("*.pdf", "/a/b.pdf", False),
        ("/a/*/c", "/a/b/c/d", False),
        ("/a/*/c", "/a/c", True),
        ("/a**b", "/axxb", False),
        ("/*ab*ab$", "/ab", True),
        ("/*ab*ab$", "/abab", False),
        ("/a*$", "/abc", False),
        ("/*?", "/a?x=1", False),
        ("/*?", "/a", True),
        ("/*?", "/a?", False),
        ("/a$", "/a", False),
        ("/a$", "/a/", True),
        ("/a$b", "/a$b", False),
        ("/a$b", "/a", True),
        ("/$", "", False),
        ("/$", "/a", True),
    ])
    def test_star_stands_for_any_characters_and_a_final_dollar_for_the_end(self, rule, path, expected):
        assert allowed(any_agent(f"Disallow: {rule}"), path) is expected

    @pytest.mark.parametrize("lines, path, expected", [
        (("Disallow: /docs", "Allow: /docs/public"), "/docs/public/a", True),
        (("Disallow: /docs", "Allow: /docs/public"), "/docs/a", False),
        (("Allow: /docs", "Disallow: /docs/private"), "/docs/private/a", False),
        (("Disallow: /a", "Allow: /a"), "/a", True),
        (("Allow: /a", "Disallow: /a"), "/a", True),
        (("Disallow: /*.php", "Allow: /page"), "/page.php", False),
        (("Disallow: /*.ph", "Allow: /page"), "/page.php", True),
        (("Disallow: /*b", "Allow: /*c"), "/bc", True),
        (("Allow: /$", "Disallow: /"), "/", True),
        (("Allow: /$", "Disallow: /"), "/a", False),
        (("Disallow: /a$", "Allow: /a"), "/a", False),
        (("Disallow: /*", "Allow: /ok"), "/ok", True),
    ])
    def test_the_longest_rule_wins_and_allow_wins_a_tie(self, lines, path, expected):
        assert allowed(any_agent(*lines), path) is expected

    @pytest.mark.parametrize("rule, path, expected", [
        ("/café", "/caf%C3%A9", False),
        ("/caf%c3%a9", "/café", False),
        ("/%7Ea", "/~a", False),
        ("/a%2Fb", "/a/b", True),
        ("/a%2Ab", "/a*b", False),
        ("/a%2Ab", "/axb", True),
        ("/a%24", "/a$", False),
        ("/a%24", "/a", True),
    ])
    def test_paths_are_compared_in_one_percent_encoding(self, rule, path, expected):
        assert allowed(any_agent(f"Disallow: {rule}"), path) is expected

    @pytest.mark.parametrize("rule", ["", "private", "https://x.io/private"])
    def test_a_rule_that_is_no_path_disallows_nothing(self, rule):
        assert allowed(any_agent(f"Disallow: {rule}"), "/private")

    def test_a_fragment_is_no_part_of_the_address(self):
        assert allowed(any_agent("Disallow: /*b"), "/a#b")


class TestGroups:
    def test_the_group_that_names_docsgpt_replaces_the_one_for_everyone(self):
        text = "User-agent: *\nDisallow: /\n\nUser-agent: docsgpt/1.0\nDisallow: /own\n"
        assert allowed(text, "/a") and not allowed(text, "/own")

    def test_a_group_with_no_paths_still_replaces_it(self):
        assert allowed("User-agent: DocsGPT\nDisallow:\n\nUser-agent: *\nDisallow: /\n", "/a")

    def test_other_crawlers_groups_do_not_count(self):
        text = "User-agent: Googlebot\nDisallow: /\n\nUser-agent: DocsGPTPlus\nDisallow: /\n"
        assert allowed(text, "/a")

    def test_a_group_may_name_several_crawlers(self):
        text = "User-agent: Googlebot\nUser-agent: DocsGPT\nDisallow: /a\n\nUser-agent: Bing\nDisallow: /b\n"
        assert not allowed(text, "/a") and allowed(text, "/b")

    def test_groups_for_the_same_crawler_are_read_as_one(self):
        text = "User-agent: *\nDisallow: /a\nUser-agent: Bing\nDisallow: /x\nUser-agent: *\nDisallow: /b\n"
        assert not allowed(text, "/a") and not allowed(text, "/b") and allowed(text, "/x")

    def test_other_lines_and_blank_ones_split_no_group(self):
        text = "User-agent: DocsGPT\nCrawl-delay: 5\n\nSitemap: https://x.io/s.xml\nUser-agent: Bing\nDisallow: /a\n"
        assert not allowed(text, "/a")

    def test_rules_before_any_group_are_ignored(self):
        assert allowed("Disallow: /\nUser-agent: *\nDisallow: /a\n", "/b")

    def test_spelling_is_read_leniently(self):
        text = "\ufeffUSER-AGENT : *   # everyone\r\ndisallow :/a # why\rDISALLOW:/b\n"
        assert not allowed(text, "/a") and not allowed(text, "/b") and allowed(text, "/c")

    @pytest.mark.parametrize("text", ["", "<!doctype html><html><body>Not found: /</body></html>", "\x00\x01:\x02"])
    def test_a_file_that_holds_no_rules_disallows_nothing(self, text):
        assert allowed(text, "/a")


class TestHostileFiles:
    """A robots.txt at the size cap must not slow the crawl down."""

    SIZE = 512 * 1024

    def _seconds_per_address(self, text: str, path: str) -> float:
        rules = parse_robots(text)
        times = []
        for _ in range(3):
            start = time.perf_counter()
            rules.allows(f"https://x.io{path}")
            times.append(time.perf_counter() - start)
        return min(times)

    @pytest.mark.parametrize("line, path", [
        # Backtracking bait: a regular expression of these never returns.
        ("Disallow: /" + "*a" * 900 + "b", "/" + "a" * 2000),
        ("Disallow: /" + "*" * 2000 + "b$", "/" + "a" * 2000),
        # Near misses all along the address.
        ("Disallow: /*" + "a" * 500 + "b" + "a" * 500, "/" + "a" * 2000),
        ("Disallow: /*b", "/" + "a" * 2000),
    ])
    def test_wildcards_take_bounded_time(self, line, path):
        text = any_agent(*[line] * (self.SIZE // len(line)))
        # Generous for a busy machine: a few milliseconds here.
        assert self._seconds_per_address(text, path) < 1

    def test_many_plain_rules_cost_no_scan(self):
        text = any_agent(*(f"Disallow: /{i:x}" for i in range(self.SIZE // 16)))
        assert self._seconds_per_address(text, "/" + "z" * 2000) < 0.1

    @pytest.mark.parametrize("kind, other", [("Disallow", "Allow"), ("Allow", "Disallow")])
    def test_a_rule_counts_whatever_comes_before_it_in_the_file(self, kind, other):
        # Leaving a Disallow out would fetch a page the site rules out, leaving an Allow out would lose one for good.
        filler = [f"{other}: /*" + "x" * 99_998, *(f"{other}: /*{i:x}q" for i in range(20_000))]
        text = any_agent(*filler, f"{other}: /", f"{kind}: /private*")
        assert len(text) < self.SIZE
        assert allowed(text, "/private/page") is (kind == "Allow")
        assert allowed(text, "/other") is (kind == "Disallow")
