"""Uploads, document parsing and the size caps that keep one file from taking a worker down."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import NoDecode

from docsgpt.core.settings._shared import EnvList, SettingsGroup, normalize_choice

# Folders a connector listing never walks into: dependency trees, build output and caches.
_EXCLUDED_DIRS = [
    "node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", "vendor", "Pods", ".cache",
]
# Files a connector listing leaves out: video, audio, archives (never unpacked from a connector),
# executables and disk images, by MIME family, MIME type or extension.
_EXCLUDED_TYPES = [
    "video/*", "audio/*",
    # No .ts or .mts: they are TypeScript too.
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".wmv", ".flv", ".m4v", ".3gp", ".3g2", ".mpg", ".mpeg",
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".oga", ".opus", ".m4a", ".wma", ".aiff",
    "application/zip", "application/x-zip-compressed", "application/x-tar", "application/gzip", "application/x-gzip",
    "application/x-bzip2", "application/x-xz", "application/x-7z-compressed", "application/vnd.rar",
    "application/x-rar-compressed",
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar",
    "application/x-msdownload", "application/x-msdos-program", "application/x-executable",
    "application/x-sharedlib", "application/x-mach-binary", "application/vnd.microsoft.portable-executable",
    "application/vnd.android.package-archive", "application/java-archive",
    ".exe", ".dll", ".so", ".dylib", ".msi", ".bin", ".apk", ".deb", ".rpm", ".jar", ".class", ".o", ".pyc",
    "application/x-apple-diskimage", "application/x-iso9660-image",
    ".iso", ".dmg", ".img", ".vmdk", ".vhd", ".vhdx", ".qcow2",
]


class IngestionSettings(SettingsGroup):
    """Upload limits, the parser engine, and per-format byte caps for ingestion and attachments."""

    UPLOAD_FOLDER: str = Field(default="inputs", description="Directory under the data home for uploaded sources.")
    UPLOAD_MAX_REQUEST_BYTES: int = Field(
        default=256 * 1024 * 1024,
        gt=0,
        description="Cap on an upload request body; applied by Flask before multipart parsing.",
    )
    UPLOAD_MAX_FILE_BYTES: int = Field(
        default=100 * 1024 * 1024, gt=0, description="Cap on a single uploaded file; also enforced while copying."
    )
    PARSE_SPEC_MAX_BYTES: int = Field(
        default=10 * 1024 * 1024, gt=0, description="Cap on an OpenAPI/tool spec file accepted for parsing."
    )
    # ZIP limits apply cumulatively across nested archives in one extraction.
    UPLOAD_MAX_ARCHIVE_BYTES: int = Field(
        default=250 * 1024 * 1024, gt=0, description="Cap on total bytes extracted from one uploaded archive."
    )
    UPLOAD_MAX_ARCHIVE_FILES: int = Field(
        default=10_000, gt=0, description="Cap on files extracted from one uploaded archive."
    )
    UPLOAD_MAX_ARCHIVE_RATIO: int = Field(
        default=1000, gt=0, description="Maximum decompressed-to-compressed ratio before an archive is rejected."
    )
    UPLOAD_MAX_ARCHIVE_DEPTH: int = Field(
        default=3, ge=0, description="Maximum nesting depth of archives inside archives."
    )
    # A zip attached to a chat is unpacked into one attachment per member.
    ATTACHMENT_ARCHIVE_MAX_MEMBERS: int = Field(
        default=200,
        gt=0,
        description="Files unpacked from one zip attachment (nested archives included); the rest are skipped.",
    )
    ATTACHMENT_ARCHIVE_MAX_ENTRIES: int = Field(
        default=5000,
        gt=0,
        description=(
            "Entries looked at in one zip attachment, nested archives and skipped members included; the rest "
            "are skipped unread. Bounds the work a zip of many tiny or unsupported entries can cause, "
            "separately from the file limit."
        ),
    )
    ATTACHMENT_ARCHIVE_MAX_BYTES: int = Field(
        default=200 * 1024 * 1024,
        gt=0,
        description="Total uncompressed bytes unpacked from one zip attachment; members past it are skipped.",
    )
    ATTACHMENT_ARCHIVE_MAX_DEPTH: int = Field(
        default=2,
        ge=1,
        description="Archive levels unpacked from a zip attachment (2 = a zip inside the zip); deeper ones are skipped.",
    )
    ATTACHMENT_ARCHIVE_MAX_RATIO: int = Field(
        default=100,
        gt=0,
        description="Uncompressed-to-compressed ratio above which a zip attachment is rejected as a zip bomb.",
    )
    ATTACHMENT_ARCHIVE_PARALLELISM: int = Field(
        default=4,
        gt=0,
        description=(
            "Members of one zip attachment parsed at the same time, each as its own worker task; the next "
            "member is queued as one finishes, so a large zip never floods the queue ahead of other uploads."
        ),
    )
    ATTACHMENT_ARCHIVE_MEMBER_TIMEOUT: int = Field(
        default=5400,
        gt=0,
        description=(
            "Seconds a zip attachment's member may stay unparsed after it is queued (queue wait included) "
            "before the reconciler marks it failed, so a lost task never leaves the zip processing forever. "
            "A member whose task is running (its lease heartbeat is live) is never failed. Keep it above "
            "CELERY_VISIBILITY_TIMEOUT, after which the broker redelivers a task whose worker died."
        ),
    )
    PARSE_PDF_AS_IMAGE: bool = Field(default=False, description="Render PDF pages to images before parsing.")
    PARSE_IMAGE_REMOTE: bool = Field(default=False, description="Send images to a remote parser.")
    DOC_PARSER_ENGINE: Literal["anydoc", "docling"] = Field(
        default="anydoc",
        description=(
            'Document parser for source ingestion, chat attachments and the read_document tool. "anydoc" '
            "(default): firecrawl-anydoc, a Rust converter with no ML models; milliseconds per file, ~100 MB "
            'peak RSS. "docling": the layout/table-model pipeline (optional install; needed for '
            "read_document's structured output and the docling OCR backend). Files anydoc cannot convert "
            "(scanned PDFs, malformed input) fall back to docling when it is installed, otherwise to the native "
            "OCR parsers (OCR on) or the legacy parsers. Rollback to the previous behaviour is this one variable."
        ),
    )
    DOCLING_PIPELINE_QUEUE_MAX_SIZE: int = Field(
        default=2,
        description=(
            "Pages docling's threaded pipeline buffers in flight; the library default (100) drives worker RSS "
            "to ~3 GB on a mid-size PDF."
        ),
    )
    DOCLING_COMPILE_TORCH_MODELS: bool = Field(
        default=False, description="Let docling torch.compile its models (slower start, faster pages)."
    )
    DOCLING_TABULAR_MAX_BYTES: int = Field(
        default=2_000_000, description="Largest CSV/XLSX docling will parse, in bytes."
    )
    DOCLING_MARKUP_MAX_BYTES: int = Field(
        default=8_000_000, description="Largest HTML/XML docling will parse, in bytes."
    )
    MARKUP_MAX_BYTES: int = Field(
        default=8_000_000,
        ge=0,
        description=(
            "HTML/XHTML larger than this (bytes) are head-truncated before the markdownify parser runs (the "
            "anydoc engine's HTML path). The tree that path builds costs ~50x the input (30 MB of HTML measured "
            "at 1.6 GB RSS) and the upload cap is 100 MB, so the gate is what keeps one upload from taking the "
            "ingest worker down. 0 disables it."
        ),
    )
    WEB_DEFAULT_PAGES: int = Field(
        default=100,
        ge=1,
        description=(
            "Page limit a whole-site Website source gets when it names none: the crawl or sitemap stops after "
            "this many pages."
        ),
    )
    WEB_MAX_PAGES: int = Field(
        default=100,
        ge=1,
        description=(
            "Most pages one Website source may hold, across all its pages and sites: pages added by address count "
            "first, sites share what is left, and Add pages refuses to go past it. A site's own page limit is "
            "clamped to it. Each page is a fetch plus embedding, so this bounds how long one ingest or sync can run."
        ),
    )
    PDF_TRUST_CHECK: bool = Field(
        default=True,
        description=(
            "Trust-check anydoc's PDF output (docsgpt/parser/file/pdf_trust.py): flag composite (Type0) fonts "
            "without a ToUnicode map, and CJK-declaring PDFs whose extracted text has almost no CJK, the two "
            "classes where anydoc drops text silently. A flagged file re-parses on the docling fallback when "
            "docling is installed; otherwise the anydoc output is kept and the findings go to the document's "
            "parse record (source_documents.parse warnings), or for a chat attachment to its row's "
            "metadata.parse_warnings. ~30 ms per scanned MB."
        ),
    )
    ANYDOC_TABLEIZE: bool = Field(
        default=False,
        description=(
            "Rewrite dot-leader / whitespace-aligned table runs in anydoc's PDF markdown into GFM tables "
            "(docsgpt/parser/file/tableize.py). Off by default: it rewrites content on a heuristic (>=3 uniform "
            "label+numbers lines) validated only on a small corpus so far."
        ),
    )
    ATTACHMENT_PDF_TEXT_FAST_PATH: bool = Field(
        default=True,
        description=(
            "Read PDF attachments via their embedded text layer (pypdfium2) instead of docling, falling back to "
            "docling when there is no text layer. Attachments go into a prompt, so docling's structural "
            "markdown earns far less than the tens of seconds per file it costs; source ingestion is "
            "unaffected because chunking and retrieval do depend on that structure."
        ),
    )
    ATTACHMENT_PDF_TEXT_MIN_MEDIAN_CHARS: int = Field(
        default=32,
        description=(
            "Median chars per sampled page below which a PDF attachment is treated as a scan and handed to "
            "docling. Measured on real uploads: scans at 0-17 chars/page, text-layer documents at 433-6834."
        ),
    )
    ATTACHMENT_TEXT_MAX_BYTES: int = Field(default=5_000_000, description="Cap on extracted attachment text.")
    ATTACHMENT_FULL_TEXT_MAX_BYTES: int = Field(
        default=8_000_000,
        ge=0,
        description=(
            "An attachment's stored text is cut at 100k tokens for the prompt; when it is, the worker also keeps "
            "up to this many bytes of the whole extracted text next to the original file, so the attachments "
            "tool can search and read past the cut. The tool never loads a larger side copy. 0 keeps none."
        ),
    )
    AGENT_IMAGE_MAX_BYTES: int = Field(default=5_000_000, description="Cap on an image passed to an agent.")
    AGENT_IMAGE_MAX_PIXELS: int = Field(
        default=16_777_216, description="Cap on the pixel count of an image passed to an agent."
    )
    GITHUB_INGEST_MAX_FILE_BYTES: int = Field(
        default=1048576, ge=0, description="Skip GitHub repo blobs larger than this (0 = no cap)."
    )
    GITHUB_INGEST_MAX_WORKERS: int = Field(default=8, ge=1, description="Parallel file fetches per GitHub repo ingest.")
    GITHUB_INGEST_MAX_ARCHIVE_BYTES: int = Field(
        default=536_870_912,
        ge=0,
        description=(
            "Largest repository tarball a GitHub ingest downloads (one API request for the whole repo); "
            "a bigger one falls back to per-file requests. 0 = always per-file."
        ),
    )

    INGEST_QUEUE: str = Field(
        default="ingest",
        description=(
            "Celery queue for whole-source jobs (upload, remote and connector ingest, re-ingest, scheduled sync, "
            "graph build, wiki conversion). A worker started without -Q consumes it; run a separate -Q ingest "
            "worker so a long ingest cannot hold the slots that beat tasks and attachments need. The shipped "
            "Compose and Kubernetes worker commands name `ingest` in -Q: if you change this, put the new name in "
            "every worker's explicit -Q list, or nothing runs ingests."
        ),
    )

    SYNC_MAX_PER_TICK: int = Field(
        default=20,
        ge=0,
        description=(
            "Most scheduled source syncs queued by one run of the scheduler, which runs every five minutes. "
            "Each source syncs at its own time of its day, week or 30 days, so a run normally finds only a few "
            "due; the cap matters after beat was down or when many sources fall due together, and the rest then "
            "wait for the next run, the longest overdue first. 0 queues every due source."
        ),
    )
    SYNC_PAUSE_AFTER_FAILURES: int = Field(
        default=3,
        ge=0,
        description=(
            "Failed syncs in a row after which a source's scheduled sync is paused, for failures that might "
            "have passed (a provider outage, a timeout). A failure that would repeat pauses at the first one: a "
            "source over a size cap (too_many_files, too_many_tokens, too_big_estimated, nothing_fits), or one "
            "whose files all need OCR that may not run. A paused source keeps answering from its last index; "
            "its owner is notified once, and Sync now, a changed selection or a raised cap resumes it. 0 never "
            "pauses for failures that might pass."
        ),
    )
    INGEST_MAX_FILES: int = Field(
        default=10_000,
        ge=0,
        description=(
            "Most files one source ingest or sync may hold. Checked once the files are listed (a GitHub repo's "
            "tree, an S3 prefix, a connector's listing before it downloads, an upload's extracted files) and "
            "again after loading, before anything is embedded; a source over it fails with reason "
            "too_many_files, and a request creating a connector source over it is refused. The default is the "
            "same number as UPLOAD_MAX_ARCHIVE_FILES's, but the two are separate: raise both to let a bigger zip "
            "through. 0 disables."
        ),
    )
    INGEST_MAX_TOKENS: int = Field(
        default=20_000_000,
        ge=0,
        description=(
            "Most tokens of chunked text one source ingest or sync may embed, counted after parsing and before "
            "any embedding; a source over it fails with reason too_many_tokens. A connector selection is also "
            "sized from its listing before anything is downloaded, and refused when the estimate is clearly "
            "over this cap (INGEST_PREFLIGHT_MARGIN). 20 million tokens is about 80 MB of plain text, several "
            "hours of embedding on a CPU model. 0 disables."
        ),
    )
    INGEST_EXCLUDE_DIRS: Annotated[list[str], NoDecode, EnvList(none_is_empty=True)] = Field(
        default=_EXCLUDED_DIRS,
        description=(
            "Folder names a connector source (Google Drive, SharePoint/OneDrive) never reads, as a JSON list or "
            "comma-separated names: dependency trees, build output and caches. A folder inside the selection "
            "whose name is on the list is skipped whole when the selection is listed, so nothing in it is "
            "listed, downloaded or indexed; the ingest counts it under excluded_dir. Names match exactly, "
            "case included, and a folder picked by itself is always read. none (or []) reads every folder; an "
            "empty value keeps the default."
        ),
    )
    INGEST_EXCLUDE_TYPES: Annotated[list[str], NoDecode, EnvList(none_is_empty=True)] = Field(
        default=_EXCLUDED_TYPES,
        description=(
            "File types a connector source leaves out, as a JSON list or comma-separated "
            "entries: a MIME family (video/*), a MIME type (application/zip) or an extension (.exe). The default "
            "covers video, audio, archives (a connector never unpacks one), executables and disk images. A "
            "matching file is counted under excluded_type. S3 checks the extension before downloading and the "
            "MIME type on the response, except for types S3 clients often guess wrongly: .ts stored as "
            "video/mp2t, and .docx, .xlsx or .pptx stored as application/zip, are read even when the MIME type "
            "is on the list. To leave those files out, list the extension. A skipped S3 replacement leaves its "
            "previous copy searchable. none (or "
            "[]) leaves the choice to each connector's own list of readable types; an empty value keeps the "
            "default."
        ),
    )
    INGEST_MAX_FILE_BYTES: int = Field(
        default=50 * 1024 * 1024,
        ge=0,
        description=(
            "Largest file a connector source downloads, in bytes. A file listed over the limit is skipped "
            "before download and counted under file_too_big. S3 also checks the response length and the bytes "
            "read, even without a listed size. A skipped S3 replacement leaves its previous copy searchable. "
            "A Confluence page or native Google Doc, Sheet or Slides export has no listed download size and "
            "is not filtered by size. Uploads have their own cap, UPLOAD_MAX_FILE_BYTES. 0 disables."
        ),
    )
    INGEST_PREFLIGHT_MARGIN: float = Field(
        default=1.5,
        ge=1.0,
        description=(
            "How far over INGEST_MAX_TOKENS a connector selection's estimated size must be before it is refused "
            "unread, as a multiple of the cap. The estimate is made from the listed file sizes, before anything "
            "is downloaded, so it is rough: a selection estimated under the cap times this goes through, and "
            "the exact count made while parsing decides it. A selection over it fails with reason "
            "too_big_estimated: a new source is refused by the request, a sync that would rebuild the whole "
            "index fails before its download."
        ),
    )
    INGEST_PREFLIGHT_TIMEOUT: int = Field(
        default=20,
        ge=0,
        description=(
            "Seconds a request that creates a connector source aims to spend listing the selection to estimate "
            "its size before the ingest is queued. It is not a hard limit: the time is checked between the "
            "listing's requests, and a request already sent to the provider is given up to the same time "
            "again (30 seconds for Confluence), so the request can take about twice this. A listing that runs "
            "out of time or fails is not held against the request, and neither is one that finds four other "
            "listings already running in the API process: the ingest is queued, and the worker makes the same "
            "check after its own listing, before it downloads. 0 skips the check in the request."
        ),
    )
    INGEST_MAX_CONCURRENT_PER_USER: int = Field(
        default=3,
        ge=0,
        description=(
            "Whole-source ingests (upload, remote, connector, re-ingest, sync) one user may run at the same time. "
            "A task over it goes back on the queue for about 30 seconds without starting, so the other worker "
            "slots stay free for other users. Each running task holds a slot lease in Redis that it renews while "
            "it runs; a killed worker's slot frees itself within two minutes. 0 disables."
        ),
    )

    INGEST_RESUME_MAX_ATTEMPTS: int = Field(
        default=3,
        ge=0,
        description=(
            "Times the reconciler queues an ingest again after a restart or crash killed it mid-embed. The new "
            "task resumes from the last embedded chunk when the files still chunk the same way. Past this many "
            "the ingest is marked failed. 0 turns resuming off."
        ),
    )

    INGEST_ORPHAN_TTL_HOURS: int = Field(
        default=72,
        ge=0,
        description=(
            "Hours after its last progress that an ingest which ended without a source (failed, stalled past its "
            "resumes, or stopped before the source was saved) has its vectors deleted by the hourly "
            "cleanup-orphaned-ingests task. 0 keeps them."
        ),
    )

    # read_document parsing on a dedicated Celery queue (backend parser).
    DOCUMENT_PARSE_QUEUE: str = Field(default="parsing", description="Celery queue the parse_document task is routed to.")
    DOCUMENT_PARSE_TIMEOUT: int = Field(
        default=120, description="Seconds the read_document tool awaits the enqueued parse before degrading."
    )
    DOCUMENT_PARSE_TIMEOUT_PER_MB: int = Field(
        default=60,
        description=(
            "Extra seconds of parse window per MiB of input. The base timeout is a FLOOR: the window grows with "
            "document size because OCR cost scales with pages. Without this a large scan is silently dropped at "
            "the base window."
        ),
    )
    DOCUMENT_PARSE_TIMEOUT_MAX: int = Field(
        default=900, description="Absolute ceiling on the size-scaled parse window, in seconds."
    )
    DOCUMENT_PARSE_MAX_BYTES: int = Field(
        default=0, ge=0, description="Cap on a parsed document's bytes (0 = reuse SANDBOX_MAX_INPUT_BYTES)."
    )
    DOCUMENT_MAX_DECOMPRESSED_BYTES: int = Field(
        default=300 * 1024 * 1024, description="Cap on bytes decompressed from an archive handed to read_document."
    )
    DOCUMENT_MAX_ARCHIVE_ENTRIES: int = Field(
        default=10000, description="Cap on entries in an archive handed to read_document."
    )

    @field_validator("DOC_PARSER_ENGINE", mode="before")
    @classmethod
    def _normalize_parser_engine(cls, v):
        return normalize_choice(v)
