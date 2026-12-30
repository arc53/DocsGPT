import type { SourceOcr } from '../settings/ocrUsage';
import type { OcrLanguageWarning } from '../utils/ocrLanguageWarning';
import type {
  SourceIngestLimit,
  SourceOcrSkipped,
  SourceS3Skipped,
} from '../settings/sourceStatus';
import type { SourceKindFilter } from '../settings/sourceKinds';
import type { ResourceUsage } from '../settings/types';

export type ActiveState = 'ACTIVE' | 'INACTIVE';

export type User = {
  avatar: string;
};

// Per-source RAG behavior contract, mirroring the backend SourceConfig
// (application/storage/db/source_config.py). All fields are optional; absent
// keys fall back to the backend defaults documented inline.
export type ChunkingStrategy =
  'classic_chunk' | 'recursive' | 'markdown' | 'parent_child' | 'semantic';

export type RetrievalExposure = 'prefetch' | 'agentic_tool';

// Ingest-time chunking knobs (bake-time; changing them requires a re-ingest).
export type SourceChunkingConfig = {
  strategy?: ChunkingStrategy; // default 'classic_chunk'
  max_tokens?: number; // default 1250
  min_tokens?: number; // default 150
  chunk_overlap?: number; // default 0
  duplicate_headers?: boolean; // default false
};

// LLM screening, a map-reduce candidate filter (off unless set).
export type SourcePrescreenConfig = {
  candidate_k?: number; // default 40, must be >= chunks
  model?: string | null; // null → reuse the request model
  batch_size?: number; // default 10
  max_keep?: number; // default 8, <= candidate_k
};

// A source's relevance: its chunks scored by the relevance model, the most
// relevant first. Never set together with `prescreen`.
export type SourceRerankerConfig = {
  type?: 'decision';
  min_relevance?: number | null; // null or 0 → reorder only; > 0 → also drop below it
  candidate_k?: number | null; // 1..100; null → 20
};

// Where the graph walk starts: matching entities, or matching relationships
// ("A streams_to B"), which can reach an entity the question never names.
export type GraphSeedStrategy = 'entities' | 'relationships';

// Query-time graph retrieval knobs (graphrag only; live, no re-ingest).
export type SourceGraphRetrievalConfig = {
  seed_strategy?: GraphSeedStrategy; // default 'entities'
  passage_nodes?: boolean; // default true
  blend_vector?: boolean; // default true
};

// What turns a follow-up question into a search: the chat's model rewrites it,
// or the previous question is added to it (no model call).
export type RephraseWith = 'model' | 'previous_question';

// Query-time retrieval knobs (live; no re-ingest needed).
export type SourceRetrievalConfig = {
  retriever?: string; // default 'classic' (only option for now)
  exposure?: RetrievalExposure; // default 'prefetch'
  chunks?: number; // top-k, default 6
  score_threshold?: number | null; // default null
  rephrase_query?: boolean; // default true
  rephrase_with?: RephraseWith; // default 'model'; read only while rephrase_query is on
  show_links?: boolean; // default true; synced sources link each file in its service
  prescreen?: SourcePrescreenConfig | null; // null = off
  reranker?: SourceRerankerConfig | null; // null = relevance off
  graph?: SourceGraphRetrievalConfig; // graphrag retriever only
};

// Ingest-time GraphRAG extraction knobs (only used when kind === 'graphrag').
export type SourceGraphConfig = {
  extraction_model?: string | null; // null → instance default model
  max_chunks?: number | null; // null → GRAPHRAG_MAX_CHUNKS_FOR_EXTRACTION
};

/**
 * How a source's files are read. `ocr: 'off'` leaves scanned pages and
 * images out (text layers only); `auto` reads them when the deployment has
 * OCR on.
 */
export type SourceParsingConfig = {
  ocr?: 'auto' | 'off';
};

export type SourceConfig = {
  kind?: string; // default 'classic'
  chunking?: SourceChunkingConfig;
  retrieval?: SourceRetrievalConfig;
  graph?: SourceGraphConfig;
  parsing?: SourceParsingConfig;
};

export type Doc = {
  id?: string;
  name: string;
  // The owner's note about what it holds (sources API); null when none.
  description?: string | null;
  // When its index was last built (ingest, sync or reingest); `date` is the
  // same value under its old name, kept one release. Read `lastSyncedAt`.
  date: string;
  last_synced_at?: string;
  // When it was added, and when its settings or content last changed.
  created_at?: string;
  updated_at?: string;
  // The embedding model its index was built with.
  model: string;
  // Whether that is the current embedding model (sources API); false means
  // its chunks can't be edited until a re-ingest.
  model_current?: boolean;
  // An existing index needs an operator-confirmed rebuild in another store.
  // `indexed` is 'unknown' while the server can't check it (storeUnchecked).
  vector_store_mismatch?: { indexed: string; configured: string } | null;
  // The index's size: tokens, chunks and UTF-8 bytes of chunk text (sources
  // API); null until the next ingest, sync or reingest counts them.
  tokens?: number | null;
  chunk_count?: number | null;
  byte_size?: number | null;
  type?: string;
  retriever?: string;
  syncFrequency?: string;
  isNested?: boolean;
  provider?: string;
  // Per-source RAG behavior config; absent on legacy rows (treated as defaults).
  config?: SourceConfig;
  // Derived server-side from ingest_chunk_progress (sources API).
  ingestStatus?: 'processing' | 'failed';
  // Whether the current user owns this source ('user') or only has access to
  // it via a team share ('team'). Owner-only actions are gated on 'user'.
  ownership?: 'user' | 'team';
  // Access level when shared via a team: 'viewer' (read-only) or 'editor'
  // (full write). Null/absent for sources the caller owns.
  team_access?: 'viewer' | 'editor' | null;
  // The connection a synced source comes from (Google Drive account, S3 keys).
  connectionId?: string | null;
  // A Website source's hosts and page count (also older link, crawler and
  // sitemap sources); null for every other kind.
  website?: { hosts: string[]; pages: number } | null;
  // How many files the source's tree holds; null for a flat source.
  files?: number | null;
  // No files: converting it to a wiki turns it into one in place rather
  // than copying it, which its editors may do (sources API).
  blank?: boolean;
  // Files a connector source's last sync couldn't read (download or parse);
  // left out of its index until a sync reads them (sources API).
  filesFailed?: number;
  // What the source's remote OCR was billed: its last ingest or sync, and
  // the current quota period (sources API); null when none was.
  ocr?: SourceOcr | null;
  // Partly indexed: the files that fit under its token limit (sources API);
  // null when everything fits.
  ingest_limit?: SourceIngestLimit | null;
  // Files waiting for OCR that may not run (sources API); null when none.
  ocr_skipped?: SourceOcrSkipped | null;
  // Objects skipped by the S3 download policy and the copies still searchable.
  s3_skipped?: SourceS3Skipped | null;
  ocr_language_warning?: OcrLanguageWarning | null;
  // The caller's role and what it allows (sources API); gate UI with
  // `can(doc, action)` from utils/accessUtils.
  access?: 'owner' | 'editor' | 'viewer' | null;
  allowed_actions?: string[];
  // Where it lives, how it reached this list (own, the team's, shared with
  // the caller, or shared with the team by another team) and who added it
  // (sources API).
  workspace?: { kind: 'personal' | 'team'; team_id?: string | null } | null;
  origin?: 'own' | 'team' | 'shared' | 'team_shared' | null;
  created_by?: { user_id?: string | null; label?: string | null } | null;
  // Another team's source shared with this team: the team it comes from.
  shared_from?: { team_id: string; name: string | null } | null;
  // The agents that use it (both lists; absent from an older backend).
  used_by?: ResourceUsage;
  // The caller's own filing: the source folder it is in (null: none) and that
  // folder's trail, top-level folder first (sources API).
  folder_id?: string | null;
  folder_path?: { id: string; name: string }[];
};

export type GetDocsResponse = {
  docs: Doc[];
  totalDocuments: number;
  totalPages: number;
  /** The page served: the one asked for, clamped to the last. */
  currentPage: number;
  nextCursor: string;
  /** Sources per kind, the search and usage filters applied (paginated list). */
  kindCounts?: Record<SourceKindFilter, number>;
  /** Sources per usage, the search and kind filters applied (paginated list). */
  usageCounts?: Record<UsageFilter, number>;
  /** With a `folder`: the sources in its whole subtree (the counts' scope). */
  subtreeTotal?: number;
};

/**
 * Where the paginated listing looks: a folder's sources (`root`: the ones in
 * no folder) with `direct`, or its whole subtree without it. Left out, every
 * source the caller can see.
 */
export type SourceListScope = { folder: string; direct: boolean };

/** The Knowledge page's usage filter, as `/api/sources/paginated` takes it. */
export type UsageFilter = 'all' | 'in_use' | 'unused';

export type Prompt = {
  name: string;
  id: string;
  type: string;
  // The caller's role and what it allows (prompts API); gate UI with
  // `can(prompt, action)` from utils/accessUtils. Absent on presets.
  access?: 'owner' | 'editor' | 'viewer' | null;
  allowed_actions?: string[];
  team_access?: 'viewer' | 'editor' | null;
  updated_at?: string | null;
  /** The start of its text, whitespace collapsed; none on a preset. */
  preview?: string;
  /** The agents that use it (`/api/get_prompts`). */
  used_by?: ResourceUsage | null;
  /** How it reached this list; `team_shared` is another team's prompt shared with this team. */
  origin?: 'own' | 'team' | 'shared' | 'team_shared' | null;
  /** `team_shared` prompts: the team it comes from. */
  shared_from?: { team_id: string; name: string | null } | null;
};

export type DocumentsProps = {
  paginatedDocuments: Doc[] | null;
  /** Return the request's promise: the confirm stays pending on it. */
  handleDeleteDocument: (
    index: number,
    document: Doc,
  ) => void | Promise<unknown>;
};
