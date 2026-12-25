"""OCR for scanned PDFs and images."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import AliasChoices, Field, field_validator

from docsgpt.core.settings._shared import SettingsGroup, normalize_choice


class OCRSettings(SettingsGroup):
    """Whether OCR runs, which stack performs it, and which engine it uses.

    OCR_ENABLED covers source ingestion, OCR_ATTACHMENTS_ENABLED chat attachments. Which stack performs
    it is OCR_BACKEND; which engine, OCR_ENGINE. The DOCLING_OCR_* names are the pre-2026-09 spellings
    and stay accepted as aliases.
    """

    OCR_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("OCR_ENABLED", "DOCLING_OCR_ENABLED"),
        description="OCR scanned PDFs and images during source ingestion.",
    )
    OCR_ATTACHMENTS_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("OCR_ATTACHMENTS_ENABLED", "DOCLING_OCR_ATTACHMENTS_ENABLED"),
        description="OCR scanned PDFs and images attached to a chat.",
    )
    OCR_BACKEND: Literal["auto", "docling", "native"] = Field(
        default="auto",
        description=(
            "Which stack runs OCR when it is on (OCR_ENGINE=deepseek always uses native). auto: docling when "
            "installed, otherwise native. docling: the "
            "layout-model pipeline (hybrid region OCR, reading order, table structure); needs the optional "
            "docling extra. native: pypdfium2/Pillow page rendering straight into tesseract or a DeepSeek-OCR "
            "endpoint (docsgpt/parser/file/ocr_parser.py); no ML models in the worker, tables come out as text "
            "lines under tesseract."
        ),
    )
    OCR_ENGINE: Literal["tesseract", "deepseek", "auto", "ocrmac", "rapidocr"] = Field(
        default="tesseract",
        description=(
            "OCR engine used when OCR is on. Benched 2026-08 on EN/ZH/table/degraded scans (docs page Sources/ocr has "
            "the menu). tesseract (recommended): best classic-engine accuracy (perfect EN word recall, 0.000 "
            "bilingual CER, 100% table cells), ~35 MB, CPU-only; needs the system binary and language packs, an "
            "optional install like every OCR dependency (build with INSTALL_TESSERACT=true, or apt/brew install "
            "tesseract-ocr for a local run); both backends. deepseek: DeepSeek-OCR on a local Ollama/vLLM server "
            "or a hosted API (OCR_DEEPSEEK_*); best table/CJK quality, the worker stays light (no layout models) "
            "but each page costs seconds on the model server; always runs on the native backend, whatever "
            "OCR_BACKEND says; docling never OCRs with it. auto: docling's pick, ocrmac on macOS "
            "(excellent), rapidocr on Linux (silently shreds some long text lines; avoid as a server default). "
            "ocrmac | rapidocr: force one of those. auto/ocrmac/rapidocr exist only inside docling; the native "
            "backend runs tesseract for them. Both backends report unavailable Tesseract languages and keep "
            "readable text without switching engines."
        ),
    )
    OCR_MODEL: Optional[str] = Field(
        default=None,
        description=(
            "Id of the model-catalog entry (kind: ocr) that prices OCR requests: its per-page or per-token rates "
            "are what each request is recorded as costing. Unset, the entry follows from OCR_ENGINE: for "
            "deepseek it is <OCR_DEEPSEEK_PROVIDER>/<model>, such as novita/deepseek/deepseek-ocr-2, and a local "
            "engine (tesseract, ocrmac, rapidocr) has none and costs nothing. Set it to price a custom endpoint, "
            "or to share one entry between providers; add entries in a MODELS_CONFIG_DIR YAML with provider: "
            "ocr. A hosted or custom endpoint whose entry is missing, or has no rate, is recorded at cost 0 and "
            "logged as a warning at startup."
        ),
    )
    OCR_LANGS: str = Field(
        default="eng",
        description=(
            'Tesseract languages to use at runtime, "+"-separated (e.g. "eng+chi_sim+deu"). Install the packs '
            "on the worker (TESSERACT_LANGS for local Docker builds). OCR uses only requested packs that load "
            "and warns about incomplete reads. Other engines keep their own language defaults."
        ),
    )
    OCR_DEEPSEEK_PROVIDER: Literal["ollama", "vllm", "novita", "deepinfra", "custom"] = Field(
        default="ollama",
        description=(
            "Where DeepSeek-OCR runs; each preset supplies the endpoint URL, model and concurrency. ollama: a local "
            "Ollama (deepseek-ocr:3b). vllm: a vLLM server on localhost:8000 (deepseek-ai/DeepSeek-OCR). novita: "
            "Novita's hosted API (deepseek/deepseek-ocr-2). deepinfra: DeepInfra's hosted API "
            "(deepseek-ai/DeepSeek-OCR). custom: no defaults; set OCR_DEEPSEEK_URL and OCR_DEEPSEEK_MODEL. The "
            "hosted presets need OCR_DEEPSEEK_API_KEY and send every scanned page to that provider."
        ),
    )
    OCR_DEEPSEEK_URL: Optional[str] = Field(
        default=None,
        description=(
            "Chat-completions URL of the DeepSeek-OCR endpoint. Unset uses the OCR_DEEPSEEK_PROVIDER preset's URL "
            "(Ollama's http://localhost:11434/v1/chat/completions by default); a value here always wins."
        ),
    )
    OCR_DEEPSEEK_MODEL: Optional[str] = Field(
        default=None,
        description="Model name at the DeepSeek-OCR endpoint. Unset uses the OCR_DEEPSEEK_PROVIDER preset's model.",
    )
    OCR_DEEPSEEK_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Bearer token sent to the DeepSeek-OCR endpoint. Required by the novita and deepinfra presets (novita "
            "falls back to NOVITA_API_KEY); local servers need none."
        ),
    )
    OCR_DEEPSEEK_CONCURRENCY: Optional[int] = Field(
        default=None,
        ge=1,
        le=32,
        description=(
            "Page requests in flight per file. Unset: 4 for the novita, deepinfra and vllm presets, 1 for ollama "
            "and custom, since a laptop-hosted model only slows down under parallel requests."
        ),
    )
    OCR_DEEPSEEK_MAX_RETRIES: int = Field(
        default=3,
        ge=0,
        le=10,
        description=(
            "Retries per page after a rate limit (429), a 5xx or a refused connection, with "
            "exponential backoff that honours Retry-After. Read timeouts are not retried."
        ),
    )
    OCR_DEEPSEEK_TIMEOUT: float = Field(
        default=300.0,
        description=(
            "Seconds allowed per page request to the DeepSeek endpoint. A 3B model on a laptop "
            "needs minutes; a vLLM GPU deployment or a hosted API, seconds."
        ),
    )
    OCR_DEEPSEEK_PROMPT: str = Field(
        default="Free OCR.",
        description=(
            "Instruction sent with every page image. 'Free OCR.' kept 94-100% of the words on real pages in "
            "testing and returns tables as Markdown; 'Convert the document to markdown.' lost most of a table "
            "page on Ollama, whose server strips the HTML cell tags that prompt produces. '<|grounding|>...' "
            "prompts add bounding boxes, which the output cleanup removes."
        ),
    )
    OCR_MAX_IN_FLIGHT: int = Field(
        default=8,
        ge=1,
        le=256,
        description=(
            "Most OCR page requests in flight to one OCR endpoint at once, across every worker process that "
            "shares the Redis at CACHE_REDIS_URL (per process without Redis). A rate limit (429) halves the "
            "allowed count and a run of clean responses raises it by one again, never above this cap. Size it "
            "from the deployment's quota: requests per minute x average seconds per page request / 60. "
            "OCR_DEEPSEEK_CONCURRENCY still caps the requests of one file beneath it."
        ),
    )
    OCR_RATE_LIMIT_MAX_WAIT: float = Field(
        default=300.0,
        ge=0,
        description=(
            "Seconds one OCR page request keeps retrying rate limits (429) before its file is deferred. Each wait "
            "honours Retry-After (seconds or an HTTP date) and retry-after-ms, with exponential backoff and "
            "jitter when the server sends neither, capped at 60 s per wait. 5xx responses and refused "
            "connections are retried OCR_DEEPSEEK_MAX_RETRIES times instead."
        ),
    )
    OCR_RATE_LIMIT_COOLDOWN: float = Field(
        default=60.0,
        ge=0,
        description=(
            "Seconds an ingest waits after reading every other file before it parses again, one at a time, the "
            "files whose OCR ran out of OCR_RATE_LIMIT_MAX_WAIT. Pages already recognised are kept, so only the "
            "missing ones are sent again. A file still rate limited then is listed as failed for now, and a "
            "connector sync tries it again later."
        ),
    )
    OCR_RENDER_DPI: int = Field(
        default=200,
        description=(
            "Native backend only: resolution at which pages without a text layer are rendered before OCR. 200 "
            "suits tesseract; clamped to 72-600."
        ),
    )
    OCR_MIN_CHARS_PER_PAGE: int = Field(
        default=20,
        ge=0,
        validation_alias=AliasChoices("OCR_MIN_CHARS_PER_PAGE", "DOCLING_OCR_MIN_CHARS_PER_PAGE"),
        description=(
            "Chars-per-page floor below which an OCR'd PDF/image parse is treated as an OCR dropout rather than "
            "as content (long-running docling workers were observed returning zero characters for every "
            "scanned page after a long scanned PDF, with no error). docling retries once on a fresh full-page-OCR "
            "converter; both backends then fail loudly instead of indexing an empty document. 0 disables the "
            "guard."
        ),
    )

    PARSE_CACHE_ENABLED: bool = Field(
        default=True,
        description=(
            "Keep the text parsed (and OCR'd) from each source file, keyed by the file's SHA-256 and the parser "
            "settings, and reuse it when the same user ingests the same bytes again: the same file in another "
            "source, a retried or fully re-run sync, a moved file, or a chunking change. Only complete parses are "
            "kept, and never across users. Cheap text formats (Markdown, JSON, CSV, HTML...) are not cached."
        ),
    )
    PARSE_CACHE_LOCK_WAIT: float = Field(
        default=900,
        ge=0,
        description=(
            "Seconds one parse of a file waits for another parse of the same bytes, by the same user, that is "
            "already running (two sources that share files, a sync running into a reingest), so the file is "
            "OCR'd once and the second reads the stored result. A reader that finds a file being parsed reads its "
            "other files first, and waits only for what is left. After the wait, or if the first parse stores "
            "nothing, it parses the file itself. Needs Redis and PARSE_CACHE_ENABLED; 0 turns the waiting off, and "
            "both parse."
        ),
    )
    PARSE_CACHE_TTL_DAYS: int = Field(
        default=90,
        ge=1,
        description="Days a cached parse is kept after it was last used; a daily beat task deletes older ones.",
    )

    @field_validator("OCR_BACKEND", "OCR_ENGINE", "OCR_DEEPSEEK_PROVIDER", mode="before")
    @classmethod
    def _normalize_ocr_choices(cls, v):
        return normalize_choice(v)

    @field_validator("OCR_DEEPSEEK_CONCURRENCY", mode="before")
    @classmethod
    def _unset_concurrency(cls, v):
        if isinstance(v, str) and v.strip().lower() in ("", "none"):
            return None
        return v
