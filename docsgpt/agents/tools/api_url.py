"""URL templates shared by API action import and execution."""

from collections.abc import Iterator


def iter_url_placeholders(url: str) -> Iterator[str]:
    """Read nonempty placeholder names in a single forward scan.

    Args:
        url: The complete action URL, including any server placeholders.

    Yields:
        Names in request order, from each opening brace to the next closing
        brace. An unfinished placeholder ends the scan.
    """
    start = 0
    while (opening := url.find("{", start)) != -1:
        closing = url.find("}", opening + 1)
        if closing == -1:
            return
        if closing > opening + 1:
            yield url[opening + 1 : closing]
        start = closing + 1
