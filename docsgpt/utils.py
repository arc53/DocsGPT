import base64
import hashlib
import hmac
import io
import logging
import os
import re
import unicodedata
import uuid
from pathlib import Path, PurePosixPath
from typing import List, Optional

import tiktoken
from flask import jsonify, make_response
from werkzeug.utils import secure_filename

from docsgpt.core.model_utils import cap_context_window, get_token_limit

from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)


_encoding = None

# cl100k_base ships with the package; tiktoken would download it on first use.
_CL100K_BASE_FILE = Path(__file__).resolve().parent / "core" / "encodings" / "cl100k_base.tiktoken"
_CL100K_BASE_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
# Pattern and special tokens exactly as tiktoken_ext.openai_public defines cl100k_base.
_CL100K_BASE_PAT_STR = (
    r"""'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s"""
)
_CL100K_BASE_SPECIAL_TOKENS = {
    "<|endoftext|>": 100257,
    "<|fim_prefix|>": 100258,
    "<|fim_middle|>": 100259,
    "<|fim_suffix|>": 100260,
    "<|endofprompt|>": 100276,
}


def _load_cl100k_base() -> tiktoken.Encoding:
    """Build cl100k_base from the packaged ranks file."""
    data = _CL100K_BASE_FILE.read_bytes()
    if hashlib.sha256(data).hexdigest() != _CL100K_BASE_SHA256:
        raise ValueError(f"{_CL100K_BASE_FILE} does not match the cl100k_base checksum")
    ranks = {
        base64.b64decode(token): int(rank)
        for token, rank in (line.split() for line in data.splitlines() if line)
    }
    return tiktoken.Encoding(
        name="cl100k_base",
        pat_str=_CL100K_BASE_PAT_STR,
        mergeable_ranks=ranks,
        special_tokens=_CL100K_BASE_SPECIAL_TOKENS,
    )


def get_encoding() -> tiktoken.Encoding:
    """The cl100k_base encoding, loaded once per process."""
    global _encoding
    if _encoding is None:
        _encoding = _load_cl100k_base()
    return _encoding


def get_gpt_model() -> str:
    """Get GPT model based on provider"""
    model_map = {
        "openai": "gpt-4o-mini",
        "anthropic": "claude-2",
        "groq": "llama3-8b-8192",
        "novita": "deepseek/deepseek-r1",
    }
    return settings.LLM_NAME or model_map.get(settings.LLM_PROVIDER, "")


def safe_filename(filename):
    """Create safe filename, preserving extension. Handles non-Latin characters."""
    if not filename:
        return str(uuid.uuid4())
    _, extension = os.path.splitext(filename)

    safe_name = secure_filename(filename)

    # If secure_filename returns just the extension or an empty string

    if not safe_name or safe_name == extension.lstrip("."):
        return f"{str(uuid.uuid4())}{extension}"
    return safe_name


_DISPLAY_NAME_RESERVED = re.compile(r'[<>:"|?*]')
_DISPLAY_NAME_EXTENSION = re.compile(r"^\.[^\s.]{1,16}$")
_DISPLAY_NAME_MAX_BYTES = 200


def _clean_display_part(part: str) -> str:
    """Drop control and reserved characters from one filename part and collapse its whitespace."""
    part = "".join(" " if unicodedata.category(c).startswith("C") else c for c in part)
    part = _DISPLAY_NAME_RESERVED.sub("", part)
    return " ".join(part.split())


def display_filename(filename: Optional[str], fallback: str = "file") -> str:
    """Make a filename safe to show and to use as one path component, keeping its script.

    ``safe_filename`` drops every non-ASCII character, so a Cyrillic or CJK name
    comes back as a random UUID. This keeps the name readable: it removes any
    directory part, control characters, the characters Windows rejects
    (``<>:"|?*``) and leading or trailing dots and spaces, NFC-normalizes the
    text, and caps it at 200 UTF-8 bytes. It never returns a value containing a
    slash or starting with a dot.

    Args:
        filename: The name to clean; may be None.
        fallback: The stem used when nothing readable is left.

    Returns:
        The cleaned name, with the original extension when it had a valid one.
    """
    name = unicodedata.normalize("NFC", str(filename or ""))
    name = re.split(r"[/\\]", name)[-1]
    # The "x" keeps splitext from reading a bare ".docx" as a hidden stem.
    extension = os.path.splitext("x" + name)[1]
    stem = name[: len(name) - len(extension)] if extension else name
    extension = _clean_display_part(extension)
    if not _DISPLAY_NAME_EXTENSION.match(extension):
        extension = ""
    stem = _clean_display_part(stem).strip(". ")
    budget = _DISPLAY_NAME_MAX_BYTES - len(extension.encode("utf-8"))
    stem = stem.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip(". ")
    return f"{stem or fallback}{extension}"


def strip_null_bytes(value):
    """Recursively strip ``\\x00`` from string keys/values in ``value``.

    Postgres rejects NUL in both text and jsonb; one NUL-laden payload
    (e.g. a binary response mis-decoded to text) would otherwise raise
    ``DataError`` and lose the whole row. Shared by the message journal,
    conversation finalize, activity log, tool_call_attempts, and
    attachments write lanes.
    """
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, dict):
        return {
            (k.replace("\x00", "") if isinstance(k, str) and "\x00" in k else k):
            strip_null_bytes(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [strip_null_bytes(item) for item in value]
    if isinstance(value, tuple):
        return tuple(strip_null_bytes(item) for item in value)
    return value


def truncate_to_line_boundary(data: bytes) -> bytes:
    """Trim a head-truncated byte window back to its last line boundary.

    The trim is skipped when it would discard more than half the window — a
    file whose only newline sits near the start (or at byte 0) would otherwise
    collapse to a few bytes, which is far worse than a partial final line.
    Callers pass a window already read at their size cap, so the cut never
    grows the result.

    Args:
        data: The head window read from an oversized file.

    Returns:
        ``data`` up to and including its last newline, or ``data`` unchanged
        when no newline is far enough in to be worth cutting at.
    """
    cut = data.rfind(b"\n")
    if cut > len(data) // 2:
        return data[: cut + 1]
    return data


def num_tokens_from_string(string: str) -> int:
    encoding = get_encoding()
    if isinstance(string, str):
        # encode_ordinary: plain ``encode()`` raises ValueError on literal
        # special-token text like <|endoftext|>, which user documents
        # legitimately contain.
        num_tokens = len(encoding.encode_ordinary(string))
        return num_tokens
    else:
        return 0


def num_tokens_from_object_or_list(thing):
    if isinstance(thing, list):
        return sum([num_tokens_from_object_or_list(x) for x in thing])
    elif isinstance(thing, dict):
        return sum([num_tokens_from_object_or_list(x) for x in thing.values()])
    elif isinstance(thing, str):
        return num_tokens_from_string(thing)
    else:
        return 0


def count_tokens_docs(docs: List) -> int:
    """Count the cl100k tokens of a list of documents, one document at a time.

    Args:
        docs: Documents with a ``page_content`` string.

    Returns:
        The summed token count.
    """
    # Function-local: docsgpt.parser.tokenization imports this module.
    from docsgpt.parser.tokenization import count_tokens_windowed

    return sum(count_tokens_windowed(doc.page_content) for doc in docs)


def calculate_doc_token_budget(
    model_id: str = "gpt-4o",
    user_id: str | None = None,
    context_window_limit: int | None = None,
) -> int:
    """Tokens retrieved documents may take: the window less the reserved tokens.

    Args:
        model_id: The model the request runs on.
        user_id: BYOM-resolution scope.
        context_window_limit: The agent's context limit, which lowers the
            window when set.

    Returns:
        The budget in tokens, at least 1,000.
    """
    total_context = cap_context_window(get_token_limit(model_id, user_id=user_id), context_window_limit)
    reserved = sum(settings.RESERVED_TOKENS.values())
    doc_budget = total_context - reserved
    return max(doc_budget, 1000)


def get_missing_fields(data, required_fields):
    """Check for missing required fields. Returns list of missing field names."""
    return [field for field in required_fields if field not in data]


def check_required_fields(data, required_fields):
    """Validate required fields. Returns Flask 400 response if validation fails, None otherwise."""
    missing_fields = get_missing_fields(data, required_fields)
    if missing_fields:
        return make_response(
            jsonify(
                {
                    "success": False,
                    "message": f"Missing required fields: {', '.join(missing_fields)}",
                }
            ),
            400,
        )
    return None


def get_field_validation_errors(data, required_fields):
    """Check for missing and empty fields. Returns dict with 'missing_fields' and 'empty_fields', or None."""
    missing_fields = []
    empty_fields = []

    for field in required_fields:
        if field not in data:
            missing_fields.append(field)
        elif not data[field]:
            empty_fields.append(field)
    if missing_fields or empty_fields:
        return {"missing_fields": missing_fields, "empty_fields": empty_fields}
    return None


def validate_required_fields(data, required_fields):
    """Validate required fields (must exist and be non-empty). Returns Flask 400 response if validation fails, None otherwise."""
    errors_dict = get_field_validation_errors(data, required_fields)
    if errors_dict:
        errors = []
        if errors_dict["missing_fields"]:
            errors.append(
                f"Missing required fields: {', '.join(errors_dict['missing_fields'])}"
            )
        if errors_dict["empty_fields"]:
            errors.append(
                f"Empty values in required fields: {', '.join(errors_dict['empty_fields'])}"
            )
        return make_response(
            jsonify({"success": False, "message": " | ".join(errors)}), 400
        )
    return None


def get_hash(data):
    return hashlib.md5(data.encode(), usedforsecurity=False).hexdigest()


def limit_chat_history(
    history, max_token_limit=None, model_id=None, user_id=None
):
    """Limit chat history to fit within token limit."""
    model_token_limit = get_token_limit(model_id, user_id=user_id)
    max_token_limit = (
        max_token_limit
        if max_token_limit and max_token_limit < model_token_limit
        else model_token_limit
    )

    if not history:
        return []
    trimmed_history = []
    tokens_current_history = 0

    for message in reversed(history):
        tokens_batch = 0
        if "prompt" in message and "response" in message:
            tokens_batch += num_tokens_from_string(message["prompt"])
            tokens_batch += num_tokens_from_string(message["response"])
        if "tool_calls" in message:
            for tool_call in message["tool_calls"]:
                tool_call_string = f"Tool: {tool_call.get('tool_name')} | Action: {tool_call.get('action_name')} | Args: {tool_call.get('arguments')} | Response: {tool_call.get('result')}"
                tokens_batch += num_tokens_from_string(tool_call_string)
        if tokens_current_history + tokens_batch < max_token_limit:
            tokens_current_history += tokens_batch
            trimmed_history.insert(0, message)
        else:
            break
    return trimmed_history


def validate_function_name(function_name):
    """Validate function name matches allowed pattern (alphanumeric, underscore, hyphen)."""
    if not re.match(r"^[a-zA-Z0-9_-]+$", function_name):
        return False
    return True


# Extension -> (accepted Pillow formats, MIME type). JPEG entries also accept
# MPO because Pillow reports multi-picture JPEGs (e.g. iPhone portrait photos,
# Samsung motion photos) as MPO.
AGENT_IMAGE_FORMATS = {
    ".gif": (("GIF",), "image/gif"),
    ".jpeg": (("JPEG", "MPO"), "image/jpeg"),
    ".jpg": (("JPEG", "MPO"), "image/jpeg"),
    ".png": (("PNG",), "image/png"),
    ".webp": (("WEBP",), "image/webp"),
}


def is_external_image_url(image_path: object) -> bool:
    """Return whether an image value is an externally hosted HTTP(S) URL."""
    return isinstance(image_path, str) and image_path.startswith(("http://", "https://"))


def safe_user_storage_component(user_id: object) -> str:
    """Return a deterministic, traversal-safe directory component for a user ID."""
    raw_user_id = str(user_id or "")
    component = secure_filename(raw_user_id)[:80] or "user"
    digest = hashlib.sha256(raw_user_id.encode("utf-8")).hexdigest()[:16]
    return f"{component}-{digest}"


def get_agent_image_content_type(image_path: object) -> str | None:
    """Return an allow-listed raster MIME type for an internal image path."""
    if not isinstance(image_path, str):
        return None
    policy = AGENT_IMAGE_FORMATS.get(PurePosixPath(image_path).suffix.lower())
    return policy[1] if policy else None


def is_safe_agent_image_path(image_path: object, user_id: object) -> bool:
    """Validate that a path is an agent avatar under its owner's upload directory."""
    if not isinstance(image_path, str) or not image_path or not user_id:
        return False
    if is_external_image_url(image_path) or "\\" in image_path or "\x00" in image_path:
        return False

    candidate = PurePosixPath(image_path)
    upload_root = PurePosixPath(str(settings.UPLOAD_FOLDER).rstrip("/"))
    # An absolute UPLOAD_FOLDER yields absolute stored paths, so the two must
    # agree; mismatched anchors mean the path did not come from this root. The
    # exact parent match below is what actually contains the path.
    if candidate.is_absolute() != upload_root.is_absolute() or ".." in candidate.parts:
        return False
    if get_agent_image_content_type(image_path) is None:
        return False

    owner_components = {safe_user_storage_component(user_id)}
    raw_user_id = str(user_id)
    raw_owner = PurePosixPath(raw_user_id)
    if (
        len(raw_owner.parts) == 1
        and raw_user_id not in {"", ".", ".."}
        and "\\" not in raw_user_id
        and "\x00" not in raw_user_id
    ):
        # Compatibility for avatars written before user IDs were sanitized.
        owner_components.add(raw_user_id)

    for owner_component in owner_components:
        expected_parent = upload_root / owner_component / "attachments"
        if candidate.parent == expected_parent and candidate.name:
            return True
    return False


def generate_agent_image_capability(
    agent_id: object, image_path: object, user_id: object
) -> str:
    """Create an HMAC capability for one agent's current internal image."""
    secret = settings.JWT_SECRET_KEY
    if not isinstance(secret, str) or not secret:
        return ""
    try:
        canonical_agent_id = str(uuid.UUID(str(agent_id)))
    except (TypeError, ValueError, AttributeError):
        return ""
    if not isinstance(image_path, str) or not user_id:
        return ""
    payload = (
        f"docsgpt-agent-image-v1\0{canonical_agent_id}\0{user_id}\0{image_path}"
    ).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_agent_image_capability(
    capability: object, agent_id: object, image_path: object, user_id: object
) -> bool:
    """Verify an agent image capability without timing-leaky string comparison."""
    if not isinstance(capability, str) or not re.fullmatch(r"[0-9a-f]{64}", capability):
        return False
    expected = generate_agent_image_capability(agent_id, image_path, user_id)
    return bool(expected) and hmac.compare_digest(capability, expected)


def generate_image_url(image_path, agent_id=None, user_id=None):
    """Return an external URL or an opaque capability URL for an agent image.

    Internal storage paths are never included in the returned URL. Invalid or
    unscoped paths fail closed so a poisoned database row cannot become a file
    read capability.
    """
    if isinstance(image_path, str) and (
        image_path.startswith("http://") or image_path.startswith("https://")
    ):
        return image_path
    if not is_safe_agent_image_path(image_path, user_id):
        return ""
    capability = generate_agent_image_capability(agent_id, image_path, user_id)
    if not capability:
        return ""
    canonical_agent_id = str(uuid.UUID(str(agent_id)))
    base_url = settings.API_URL.rstrip("/")
    return f"{base_url}/api/images/{canonical_agent_id}/{capability}"


def calculate_compression_threshold(
    model_id: str,
    threshold_percentage: float = 0.8,
    user_id: str | None = None,
) -> int:
    """
    Calculate token threshold for triggering compression.

    Args:
        model_id: Model identifier
        threshold_percentage: Percentage of context window (default 80%)
        user_id: When set, BYOM custom-model records (UUID-keyed) resolve
            for context-window lookup.

    Returns:
        Token count threshold
    """
    total_context = get_token_limit(model_id, user_id=user_id)
    threshold = int(total_context * threshold_percentage)
    return threshold


def _page_dpis(pdf_bytes: bytes, first_page: int, last_page: int, dpi: int, max_side: int) -> List[tuple]:
    """``(page, dpi)`` for each page in range, lowered where the page would exceed ``max_side`` px.

    Args:
        pdf_bytes: The PDF.
        first_page: First 1-based page.
        last_page: Last 1-based page (cut at the page count).
        dpi: The resolution pages are rendered at.
        max_side: Longest side allowed, in pixels.

    Returns:
        One entry per existing page in range, in order.
    """
    import pypdfium2

    pdf = pypdfium2.PdfDocument(pdf_bytes)
    try:
        pages = []
        for number in range(first_page, min(last_page, len(pdf)) + 1):
            page = pdf[number - 1]
            try:
                width, height = page.get_size()
            finally:
                page.close()
            longest_inches = max(width, height, 1.0) / 72.0
            pages.append((number, max(min(dpi, int(max_side / longest_inches)), 1)))
        return pages
    finally:
        pdf.close()


def convert_pdf_to_images(
    file_path: str,
    storage=None,
    max_pages: int = 20,
    dpi: int = 150,
    image_format: str = "PNG",
    first_page: int = 1,
    max_side: Optional[int] = None,
) -> List[dict]:
    """
    Convert PDF pages to images for LLMs that support images but not PDFs.

    This enables "synthetic PDF support" by converting each PDF page to an image
    that can be sent to vision-capable LLMs like Claude.

    Args:
        file_path: Path to the PDF file (can be storage path)
        storage: Optional storage instance for retrieving files
        max_pages: Maximum number of pages to convert (default 20 to avoid context overflow)
        dpi: Resolution for rendering (default 150 for balance of quality/size)
        image_format: Output format (PNG recommended for quality)
        first_page: 1-based page to start at; ``max_pages`` pages are rendered from it
        max_side: Longest side of a rendered page in pixels; a page that
            would be larger at ``dpi`` (a poster, a drawing) is rendered at
            the lower resolution that fits. None renders every page at ``dpi``.

    Returns:
        List of dicts with keys:
        - 'data': base64-encoded image data
        - 'mime_type': MIME type (e.g., 'image/png')
        - 'page': Page number (1-indexed)

    Raises:
        ImportError: If pdf2image is not installed
        FileNotFoundError: If file doesn't exist
        Exception: If conversion fails
    """
    try:
        from pdf2image import convert_from_path, convert_from_bytes
    except ImportError:
        raise ImportError(
            "pdf2image is required for PDF-to-image conversion. "
            "Install it with: pip install pdf2image\n"
            "Also ensure poppler-utils is installed on your system."
        )

    images_data = []
    mime_type = f"image/{image_format.lower()}"
    first_page = max(int(first_page or 1), 1)
    last_page = first_page + max(int(max_pages), 1) - 1

    try:
        if max_side:
            if storage and hasattr(storage, "get_file"):
                with storage.get_file(file_path) as pdf_file:
                    pdf_bytes = pdf_file.read()
            else:
                with open(file_path, "rb") as pdf_file:
                    pdf_bytes = pdf_file.read()
            pil_images = []
            for page, page_dpi in _page_dpis(pdf_bytes, first_page, last_page, dpi, int(max_side)):
                rendered = convert_from_bytes(
                    pdf_bytes, dpi=page_dpi, fmt=image_format.lower(), first_page=page, last_page=page
                )
                for image in rendered:
                    # Rounding in the renderer can overshoot by a pixel.
                    image.thumbnail((int(max_side), int(max_side)))
                pil_images.extend(rendered)
        # Get PDF content either from storage or direct file path
        elif storage and hasattr(storage, "get_file"):
            with storage.get_file(file_path) as pdf_file:
                pdf_bytes = pdf_file.read()
                pil_images = convert_from_bytes(
                    pdf_bytes,
                    dpi=dpi,
                    fmt=image_format.lower(),
                    first_page=first_page,
                    last_page=last_page,
                )
        else:
            pil_images = convert_from_path(
                file_path,
                dpi=dpi,
                fmt=image_format.lower(),
                first_page=first_page,
                last_page=last_page,
            )

        for page_num, pil_image in enumerate(pil_images, start=first_page):
            # Convert PIL image to base64
            buffer = io.BytesIO()
            pil_image.save(buffer, format=image_format)
            buffer.seek(0)
            base64_data = base64.b64encode(buffer.read()).decode("utf-8")

            images_data.append({
                "data": base64_data,
                "mime_type": mime_type,
                "page": page_num,
            })

        return images_data

    except FileNotFoundError:
        logger.error(f"PDF file not found: {file_path}")
        raise
    except Exception as e:
        logger.error(f"Error converting PDF to images: {e}", exc_info=True)
        raise


# Symbols (emoji, arrows, skin-tone modifiers), enclosing marks (keycaps),
# format and private-use characters (zero-width joiners, tags) and
# variation selectors.
_UNSPOKEN_CATEGORIES = frozenset({"So", "Sk", "Me", "Cc", "Cf", "Co", "Cs", "Cn"})


def _is_unspoken_char(ch: str) -> bool:
    if ch.isascii():
        return not (ch.isprintable() or ch in "\n\r\t")
    if ch == "\u200c":  # zero-width non-joiner is part of Persian spelling
        return False
    if "\ufe00" <= ch <= "\ufe0f" or "\U000e0100" <= ch <= "\U000e01ef":
        return True
    return unicodedata.category(ch) in _UNSPOKEN_CATEGORIES


# Markup the TTS cleaner strips. A "<...>" is only treated as a tag when it is
# a common HTML element, a closing tag, an opener whose closing tag is in the
# text, has attributes, or self-closes, so prose such as List<int>,
# <your-api-key> or "a <= b" is kept. Single-letter names other than a, b, i
# and u are left alone because they are usually generic type parameters.
_HTML_TAGS = frozenset(
    """a abbr audio b blockquote br center cite code dd del details div dl dt em
    figcaption figure h1 h2 h3 h4 h5 h6 hr i iframe img ins kbd li ol p picture
    pre script small source span strong style sub summary sup svg table tbody td
    tfoot th thead tr u ul video""".split()
)
_TAG_RE = re.compile(r"<(/?)([A-Za-z][\w.:-]*)((?:\s[^<>]*?)?)(/?)>")
_CLOSING_TAG_RE = re.compile(r"</([A-Za-z][\w.:-]*)\s*>")
_ATTRIBUTE_RE = re.compile(r"\s[\w:.-]+\s*=")
_UNDERSCORE_OR_NEWLINE_RE = re.compile(r"[_\n]")
_WORD_CHAR_RE = re.compile(r"\w")


def _strip_html_comments(text: str) -> str:
    """Replace each complete ``<!-- ... -->`` with a space; one pass, so linear."""
    parts, position = [], 0
    while (start := text.find("<!--", position)) != -1:
        end = text.find("-->", start + 4)
        if end == -1:
            break
        parts.append(text[position:start])
        parts.append(" ")
        position = end + 3
    parts.append(text[position:])
    return "".join(parts)


def _strip_underscore_emphasis(text: str) -> str:
    """Remove ``_italic_`` markers, keeping underscores inside words; one pass, so linear.

    Gives the same result as ``re.sub(r"(?<!\\w)_(.*?)_(?!\\w)", r"\\1", text)``,
    without rescanning the rest of the line from every opener that has no closer.
    """
    dropped, opener = [], None
    for match in _UNDERSCORE_OR_NEWLINE_RE.finditer(text):
        position = match.start()
        if text[position] == "\n":
            opener = None
        elif opener is not None and not _WORD_CHAR_RE.match(text, position + 1):
            dropped += [opener, position]
            opener = None
        elif opener is None and (position == 0 or not _WORD_CHAR_RE.match(text, position - 1)):
            opener = position
    if not dropped:
        return text
    parts, start = [], 0
    for position in dropped:
        parts.append(text[start:position])
        start = position + 1
    parts.append(text[start:])
    return "".join(parts)


def _strip_markup(text: str) -> str:
    closed = {name.lower() for name in _CLOSING_TAG_RE.findall(text)}

    def replace(match: re.Match) -> str:
        closing, name, attributes, self_closing = match.groups()
        name = name.lower()
        if (
            closing
            or self_closing
            or name in _HTML_TAGS
            or name in closed
            or _ATTRIBUTE_RE.match(attributes)
        ):
            return " "
        return match.group(0)

    return _TAG_RE.sub(replace, text)


def clean_text_for_tts(text: str) -> str:
    """
    clean text for Text-to-Speech processing.
    """
    # Handle code blocks and links. Bracket patterns stop at the next opener,
    # so malformed markdown is cleaned in linear time.

    text = re.sub(r"```mermaid[\s\S]*?```", " flowchart, ", text)  ## ```mermaid...```
    text = re.sub(r"```[\s\S]*?```", " code block, ", text)  ## ```code```
    text = re.sub(r"!\[([^\[\]]*)\]\([^()]+\)", "", text)  ## ![alt](url)
    text = re.sub(r"\[([^\[\]]+)\]\([^()]+\)", r"\1", text)  ## [text](url)

    # Remove markdown formatting

    text = re.sub(r"`([^`]+)`", r"\1", text)  ## `code`
    text = _strip_html_comments(text)  ## <!-- comments -->
    text = _strip_markup(text)  ## <html> and <Jsx> tags
    text = re.sub(r"\{([^{}]*)\}", r" \1 ", text)  ## {text}
    text = re.sub(r"[{}]", " ", text)  ## unmatched {}
    text = re.sub(r"\[([^\[\]]+)\]", r" \1 ", text)  ## [text]
    text = re.sub(r"[\[\]]", " ", text)  ## unmatched []
    text = re.sub(r"(\*\*|__)(.*?)\1", r"\2", text)  ## **bold** __bold__
    text = re.sub(r"\*(.*?)\*", r"\1", text)  ## *italic*
    # An underscore inside a word (snake_case, MAX_TOKENS) is not emphasis.
    text = _strip_underscore_emphasis(text)  ## _italic_
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)  ## # headers
    text = re.sub(r"^>\s+", "", text, flags=re.MULTILINE)  ## > blockquotes
    text = re.sub(r"^[ \t]*[-\*\+]\s+", "", text, flags=re.MULTILINE)  ## - * + lists
    text = re.sub(r"^[ \t]*\d+\.\s+", "", text, flags=re.MULTILINE)  ## 1. numbered lists
    text = re.sub(
        r"^[\*\-_]{3,}\s*$", "", text, flags=re.MULTILINE
    )  ## --- *** ___ rules

    # Remove emojis and symbols; keep letters of every script

    text = "".join(ch for ch in text if not _is_unspoken_char(ch))

    # Replace special sequences

    text = re.sub(r"-->", ", ", text)  ## -->
    text = re.sub(r"<--", ", ", text)  ## <--
    text = re.sub(r"=>", ", ", text)  ## =>
    text = re.sub(r"::", " ", text)  ## ::

    # Normalize whitespace

    text = re.sub(r"\s+", " ", text)
    text = text.strip()

    return text
