"""Deterministic pattern checks: PII, secrets, denylist, URLs."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Pattern, Tuple
from urllib.parse import urlsplit

from docsgpt.guardrails.base import GuardrailCheck, ScanContext
from docsgpt.guardrails.types import CheckOutcome, Span, Stage

_ALL_TEXT_STAGES = {
    Stage.INPUT,
    Stage.RETRIEVAL,
    Stage.OUTPUT,
    Stage.TOOL_RESULT,
    Stage.ATTACHMENT,
}


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for char in reversed(digits):
        value = ord(char) - 48
        if alt:
            value *= 2
            if value > 9:
                value -= 9
        total += value
        alt = not alt
    return total % 10 == 0


# Each country's IBAN length in the ISO 13616 registry (SWIFT IBAN Registry, release 99, December 2024).
_IBAN_LENGTHS: Dict[str, int] = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22, "BI": 27,
    "BR": 29, "BY": 28, "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DJ": 27, "DK": 18, "DO": 28,
    "EE": 20, "EG": 29, "ES": 24, "FI": 18, "FK": 18, "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23,
    "GL": 18, "GR": 27, "GT": 28, "HN": 28, "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IQ": 23, "IS": 26,
    "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28, "LC": 32, "LI": 21, "LT": 20, "LU": 20, "LV": 21,
    "LY": 25, "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MN": 20, "MR": 27, "MT": 31, "MU": 30, "NI": 28,
    "NL": 18, "NO": 15, "OM": 23, "PK": 24, "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22,
    "RU": 33, "SA": 24, "SC": 31, "SD": 18, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "SO": 23, "ST": 25,
    "SV": 28, "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20, "YE": 30,
}


def _iban_valid(compact: str) -> bool:
    """Whether ``compact`` (an IBAN without spaces) has an IBAN's length and passes its mod-97 check (ISO 13616).

    A country in the registry needs its exact length; any other country code
    (one that uses IBANs outside the registry) needs 15 to 34 characters.
    """
    length = _IBAN_LENGTHS.get(compact[:2])
    if length is not None:
        if len(compact) != length:
            return False
    elif not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(char, 36)) for char in rearranged)) % 97 == 1


def _iban_spans(pattern: Pattern[str], text: str) -> List[Tuple[int, int]]:
    """``(start, end)`` of each IBAN in ``text``: a ``pattern`` match with its country's length that passes mod 97.

    A printed IBAN's last group can be a full four characters, so a match may
    have taken a capitalised word or the next IBAN after it as more groups: on
    a failed check its trailing groups are dropped one by one, and the search
    goes on from where the IBAN found ends, or one character on when none is.
    The country's length keeps a span from ending inside the next IBAN's header
    when that longer span happens to pass mod 97 too.
    """
    spans: List[Tuple[int, int]] = []
    pos = 0
    while (match := pattern.search(text, pos)) is not None:
        candidate = match.group(0)
        while not _iban_valid(candidate.replace(" ", "")) and " " in candidate:
            candidate = candidate.rsplit(" ", 1)[0]
        if _iban_valid(candidate.replace(" ", "")):
            spans.append((match.start(), match.start() + len(candidate)))
            pos = match.start() + len(candidate)
        else:
            pos = match.start() + 1
    return spans


PII_PATTERNS: Dict[str, Pattern[str]] = {
    # 64 is the longest local part (RFC 5321); without a limit, a long run such as base64url takes quadratic time.
    "EMAIL": re.compile(r"\b[\w.%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "PHONE": re.compile(
        r"(?<![\w-])(?:\+?\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?![\w-])"
    ),
    "US_SSN": re.compile(r"(?<!\d)(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?!\d)"),
    "CREDIT_CARD": re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"),
    "IPV4": re.compile(
        r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
        r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\d.])"
    ),
    # Unbroken, or printed in groups of four with single spaces (the last group shorter);
    # a candidate counts only when it has its country's length and passes mod 97 (``_iban_spans``).
    "IBAN": re.compile(r"\b[A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}(?: [A-Z0-9]{1,4})?)\b"),
}

DEFAULT_PII_ENTITIES = ["EMAIL", "PHONE", "US_SSN", "CREDIT_CARD"]

SECRET_PATTERNS: Dict[str, Pattern[str]] = {
    "AWS_ACCESS_KEY": re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"),
    "GITHUB_TOKEN": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    "OPENAI_KEY": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    "ANTHROPIC_KEY": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    "SLACK_TOKEN": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "GOOGLE_API_KEY": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    # Spans the whole armored block, not just the header: redacting the BEGIN
    # line alone would release the key material. Falls back to the header when
    # the block is unterminated or longer than the cap.
    "PRIVATE_KEY": re.compile(
        r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
        r"(?:[\s\S]{0,8192}?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----)?"
    ),
    "JWT": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    "GENERIC_SECRET": re.compile(
        r"(?i)\b(?:api[_-]?key|secret|passwd|password|token)\b\s*[:=]\s*"
        r"[\"']?([A-Za-z0-9_\-/+]{16,})[\"']?"
    ),
}


class PIICheck(GuardrailCheck):
    name = "pii"
    label = "Personal information"
    description = (
        "Detects emails, phone numbers, national IDs, card numbers and IPs by pattern. "
        "Pattern matching is reliable for structured identifiers; it does not find names."
    )
    supported_stages = _ALL_TEXT_STAGES
    supports_redaction = True
    latency_hint_ms = 2
    max_match_chars = 256

    @classmethod
    def validate_settings(cls, settings: Dict[str, Any]) -> Dict[str, Any]:
        entities = settings.get("entities") or DEFAULT_PII_ENTITIES
        if not isinstance(entities, list) or not entities:
            raise ValueError("entities must be a non-empty list")
        unknown = [e for e in entities if e not in PII_PATTERNS]
        if unknown:
            raise ValueError(f"unknown PII entities: {', '.join(map(str, unknown))}")
        return {"entities": list(dict.fromkeys(entities))}

    def scan(self, text: str, stage: Stage, context: ScanContext) -> CheckOutcome:
        entities = self.settings.get("entities") or DEFAULT_PII_ENTITIES
        spans: List[Span] = []
        categories: List[str] = []
        for entity in entities:
            pattern = PII_PATTERNS.get(entity)
            if pattern is None:
                continue
            if entity == "IBAN":
                found = _iban_spans(pattern, text)
            else:
                found = []
                for match in pattern.finditer(text):
                    if entity == "CREDIT_CARD":
                        digits = re.sub(r"\D", "", match.group(0))
                        if not (13 <= len(digits) <= 19) or not _luhn(digits):
                            continue
                    found.append((match.start(), match.end()))
            for start, end in found:
                spans.append(Span(start, end, entity))
                if entity not in categories:
                    categories.append(entity)
        if not spans:
            return CheckOutcome.clean()
        return CheckOutcome.hit(
            categories=categories,
            spans=spans,
            detail=f"{len(spans)} match(es): {', '.join(categories)}",
        )


class SecretsCheck(GuardrailCheck):
    name = "secrets"
    label = "Credentials and secrets"
    description = "Detects API keys, access tokens and private keys by known formats."
    supported_stages = _ALL_TEXT_STAGES
    supports_redaction = True
    latency_hint_ms = 2
    # Must cover the longest match PRIVATE_KEY can produce, or the streaming
    # guard would release the tail of a PEM block before scanning it.
    max_match_chars = 8192

    def scan(self, text: str, stage: Stage, context: ScanContext) -> CheckOutcome:
        spans: List[Span] = []
        categories: List[str] = []
        for label, pattern in SECRET_PATTERNS.items():
            for match in pattern.finditer(text):
                # Group 1 exists only on the generic assignment pattern, where
                # the value is the secret and the key name is not.
                start, end = (
                    (match.start(1), match.end(1))
                    if pattern.groups and match.group(1)
                    else (match.start(), match.end())
                )
                spans.append(Span(start, end, label, replacement="[REDACTED]"))
                if label not in categories:
                    categories.append(label)
        if not spans:
            return CheckOutcome.clean()
        return CheckOutcome.hit(
            categories=categories,
            spans=spans,
            detail=f"{len(spans)} secret-like value(s): {', '.join(categories)}",
        )


class DenylistCheck(GuardrailCheck):
    name = "denylist"
    label = "Banned terms"
    description = "Blocks or masks a list of terms. Whole-word by default."
    supported_stages = _ALL_TEXT_STAGES
    supports_redaction = True
    latency_hint_ms = 1

    @classmethod
    def validate_settings(cls, settings: Dict[str, Any]) -> Dict[str, Any]:
        terms = settings.get("terms") or []
        if not isinstance(terms, list) or not terms:
            raise ValueError("terms must be a non-empty list")
        cleaned = [str(t).strip() for t in terms if str(t).strip()]
        if not cleaned:
            raise ValueError("terms must contain at least one non-empty value")
        if len(cleaned) > 500:
            raise ValueError("at most 500 terms")
        for term in cleaned:
            if len(term) > 128:
                raise ValueError("each term must be <= 128 characters")
        match_type = str(settings.get("match", "word")).lower()
        if match_type not in ("word", "substring"):
            raise ValueError("match must be 'word' or 'substring'")
        return {
            "terms": list(dict.fromkeys(cleaned)),
            "match": match_type,
            "case_sensitive": bool(settings.get("case_sensitive", False)),
        }

    @classmethod
    def window_for(cls, settings: Optional[Dict[str, Any]] = None) -> int:
        terms = (settings or {}).get("terms") or []
        longest = max((len(str(t)) for t in terms), default=0)
        return max(cls.max_match_chars, longest + 2)

    def _compiled(self) -> Optional[Pattern[str]]:
        terms = self.settings.get("terms") or []
        if not terms:
            return None
        alternation = "|".join(re.escape(t) for t in terms)
        if self.settings.get("match", "word") == "word":
            alternation = rf"(?<!\w)(?:{alternation})(?!\w)"
        flags = 0 if self.settings.get("case_sensitive") else re.IGNORECASE
        return re.compile(alternation, flags)

    def scan(self, text: str, stage: Stage, context: ScanContext) -> CheckOutcome:
        pattern = self._compiled()
        if pattern is None:
            return CheckOutcome.clean()
        spans = [
            Span(m.start(), m.end(), "BANNED_TERM", replacement="***")
            for m in pattern.finditer(text)
        ]
        if not spans:
            return CheckOutcome.clean()
        return CheckOutcome.hit(
            categories=["BANNED_TERM"],
            spans=spans,
            detail=f"{len(spans)} banned term match(es)",
        )


class URLCheck(GuardrailCheck):
    name = "url"
    label = "Link policy"
    description = "Flags links whose host is outside the allowed list, or on the blocked list."
    supported_stages = _ALL_TEXT_STAGES
    supports_redaction = True
    latency_hint_ms = 2
    max_match_chars = 2048

    # Matches the whole URL; the host is taken from the parsed authority rather
    # than from a capture group, so ``https://allowed.com@evil.tld`` cannot pass
    # its userinfo off as the host.
    _URL = re.compile(r"\bhttps?://[^\s<>\"')]+", re.IGNORECASE)

    @classmethod
    def validate_settings(cls, settings: Dict[str, Any]) -> Dict[str, Any]:
        allow = settings.get("allow_hosts") or []
        block = settings.get("block_hosts") or []
        for name, value in (("allow_hosts", allow), ("block_hosts", block)):
            if not isinstance(value, list):
                raise ValueError(f"{name} must be a list")
            if len(value) > 200:
                raise ValueError(f"{name} accepts at most 200 hosts")
        if not allow and not block:
            raise ValueError("provide allow_hosts or block_hosts")
        return {
            "allow_hosts": [str(h).strip().lower().lstrip(".") for h in allow if str(h).strip()],
            "block_hosts": [str(h).strip().lower().lstrip(".") for h in block if str(h).strip()],
        }

    @staticmethod
    def _host_matches(host: str, entry: str) -> bool:
        return host == entry or host.endswith("." + entry)

    @staticmethod
    def _host_of(url: str) -> Optional[str]:
        """The authority's host, or None when the URL will not parse."""
        try:
            return urlsplit(url).hostname
        except ValueError:
            return None

    def scan(self, text: str, stage: Stage, context: ScanContext) -> CheckOutcome:
        allow = self.settings.get("allow_hosts") or []
        block = self.settings.get("block_hosts") or []
        spans: List[Span] = []
        for match in self._URL.finditer(text):
            host = self._host_of(match.group(0))
            if host is None:
                # A URL we cannot resolve is one we cannot vouch for.
                spans.append(
                    Span(match.start(), match.end(), "URL", replacement="<url redacted>")
                )
                continue
            denied = any(self._host_matches(host, b) for b in block)
            if not denied and allow:
                denied = not any(self._host_matches(host, a) for a in allow)
            if denied:
                spans.append(
                    Span(match.start(), match.end(), "URL", replacement="<url redacted>")
                )
        if not spans:
            return CheckOutcome.clean()
        return CheckOutcome.hit(
            categories=["URL"], spans=spans, detail=f"{len(spans)} disallowed link(s)"
        )
