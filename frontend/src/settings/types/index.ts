import type { WorkflowProgress } from '../../activity/types';
import { ConfigRequirements } from '../../modals/types';
import type { Access, AccessFields } from '../../utils/accessUtils';

/**
 * A chunk's prompt-injection review state (`get_chunks`): the sha256 of its
 * text (what a review is keyed by), the cached score (null before it was
 * scored), `high` (p ≥ 0.9), `suspected` (p ≥ 0.5) or null, and whether the
 * source's owner marked it safe.
 */
export type ChunkInjection = {
  content_hash: string;
  p: number | null;
  level: 'high' | 'suspected' | null;
  allowed: boolean;
};

export type ChunkType = {
  doc_id: string;
  text: string;
  /** Null while the operator has the prompt-injection model off. */
  injection?: ChunkInjection | null;
  /**
   * The chunk's allowlisted metadata (`get_chunks`): its document's identity
   * (`doc_id`, `path`, `filename`, `title`, `url`, the older `source` /
   * `file_path`), its place (`loc`, `ordinal`), the document's dates and
   * `author`, `chunk_origin` and `token_count`. Values are strings for most
   * backends, but numbers survive the round trip on the JSON-typed ones, so
   * consumers must handle both; read the facts through `chunkUtils`.
   */
  metadata: {
    title?: string;
    source?: string;
    token_count?: number | string;
    loc?: ChunkLoc;
    [key: string]: unknown;
  };
};

/**
 * Where a chunk sits in its document (`metadata.loc`): pages, a heading path,
 * a time range in seconds, a sheet and its rows. Any part may be missing,
 * and a store may hand numbers back as strings.
 */
export type ChunkLoc = {
  page_start?: number | string;
  page_end?: number | string;
  heading_path?: unknown[];
  t_start?: number | string;
  t_end?: number | string;
  sheet?: string;
  row_start?: number | string;
  row_end?: number | string;
};

export type LogEventType =
  'chat' | 'schedule' | 'webhook' | 'workflow' | 'system' | 'search' | 'graph';

/** Counts rolled up from a trace's spans; every field may be absent. */
export type TraceCounts = {
  llm_calls?: number;
  tool_calls?: number;
  retrieval_calls?: number;
  retrieval_ms?: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
  errors?: number;
};

/** The id a Logs row's traces are looked up by. */
export type TraceRef = {
  field: 'id' | 'request_id' | 'message_id' | 'activity_id' | 'workflow_run_id';
  value: string;
};

/** Trace summary attached to a Logs row (merged over its rounds). */
export type LogTraceSummary = {
  ref: TraceRef;
  count: number;
  duration_ms: number;
  status?: string;
  started_at?: string;
  summary: TraceCounts;
};

export type TraceSpanKind =
  | 'agent'
  | 'llm'
  | 'tool'
  | 'retrieval'
  | 'search'
  | 'embedding'
  | 'rerank'
  | 'guardrail'
  | 'decision'
  | 'step';

export type TraceSpan = {
  id: string;
  parent_id: string | null;
  kind: TraceSpanKind | string;
  name: string;
  status: string;
  offset_ms: number;
  duration_ms: number;
  attributes: Record<string, unknown>;
  preview?: Record<string, unknown>;
  error?: string;
};

export type Trace = {
  id: string;
  request_id?: string | null;
  message_id?: string | null;
  source: string;
  name?: string | null;
  status: string;
  started_at: string;
  duration_ms: number;
  span_count: number;
  dropped_spans: number;
  summary: TraceCounts;
  spans: TraceSpan[];
  otel_trace_id?: string | null;
};

export type LogData = {
  id: string;
  event_type?: LogEventType;
  action: string;
  level: 'info' | 'error' | 'warning';
  user: string;
  question: string;
  timestamp: string;
  // chat events (user_logs)
  response?: string;
  sources?: Record<string, any>[];
  tool_calls?: Record<string, any>[];
  agent_id?: string;
  attachments?: string[];
  request_id?: string;
  message_id?: string;
  /** The request's passthrough values (an embedding page's user id, say). */
  passthrough?: Record<string, string | number | boolean | null> | null;
  /** The answer's rating, read from its message. */
  feedback?: { text: string; timestamp?: string } | null;
  // system + webhook events (stack_logs)
  endpoint?: string;
  stacks?: Record<string, any>[];
  activity_id?: string;
  // search + graph events (request_traces)
  source?: string;
  duration_ms?: number;
  // Present when the row has a stored execution trace.
  trace?: LogTraceSummary;
  // workflow events (workflow_runs)
  workflow_name?: string;
  result?: Record<string, any>;
  steps?: Record<string, any>[];
  // schedule events (schedule_runs)
  status?: string;
  trigger_source?: string;
  schedule_name?: string;
  instruction?: string;
  output?: string;
  error?: string;
  error_type?: string;
  prompt_tokens?: number;
  generated_tokens?: number;
  conversation_id?: string;
  scheduled_for?: string;
  started_at?: string;
  finished_at?: string;
  // A run still going: listed at its start time until its finished row
  // replaces it (answers, scheduled, workflow and webhook runs).
  running?: boolean;
  // A workflow run stopped at an Ask a Person step until someone answers: not
  // finished, but not work going on (no clock, no reload while it waits).
  waiting?: boolean;
  /**
   * A chat row's conversation labels that clear the filter threshold:
   * `docs_gap`, `not_answered`, `frustrated`, `asks_human`,
   * `negative_reaction`, `negative_sentiment`, `tag:<id>`.
   */
  labels?: string[];
  /** A running answer: who asked (`api`, `shared` or the owner's own `chat`). */
  origin?: 'api' | 'shared' | 'chat';
  workflow_progress?: WorkflowProgress | null;
};

export type ParameterGroupType = {
  type: 'object';
  required?: string[];
  properties: {
    [key: string]: {
      type: 'string' | 'integer' | 'number' | 'boolean' | 'array' | 'object';
      description: string;
      value: string | number | boolean | unknown[] | Record<string, unknown>;
      filled_by_llm: boolean;
      // A list names required children of an object, not the object itself.
      required?: boolean | string[];
      items?: Record<string, unknown>;
      properties?: Record<string, unknown>;
      additionalProperties?: boolean | Record<string, unknown>;
      // A credential the imported spec requires. `required` follows the
      // "Filled by" switch; this keeps what the spec asked for.
      spec_required?: boolean;
      // A saved secret header / query value: the server sends `value: ""`
      // and this flag; an empty value on save keeps the stored one.
      has_value?: boolean;
      // Input only. The original key of a masked secret renamed in this draft.
      renamed_from?: string;
    };
  };
};

/**
 * Which agents use a tool, prompt or source (`used_by` on the Workspace
 * lists). An agent uses it when running the agent would reach it.
 */
export type ResourceUsage = {
  /**
   * The agents the caller can open. `can_edit`: they may open its editor
   * (the agent action `view`); otherwise they can only use it. `status`:
   * `draft` or `published` (missing from an older server).
   */
  agents: {
    id: string;
    name: string;
    agent_type?: string;
    can_edit?: boolean;
    status?: string;
  }[];
  /**
   * Agents the caller can't open that use it (a teammate's), counted only
   * for the caller's own resources; 0 otherwise.
   */
  others: number;
  /**
   * How many of `others` are workflows (missing from an older server, which
   * reads as none).
   */
  others_workflows?: number;
};

export type UserToolType = {
  id: string;
  name: string;
  displayName: string;
  customName?: string;
  description: string;
  status: boolean;
  // True for built-in default chat tools — managed via the opt-out list,
  // not a user_tools row; not deletable. ``scheduler`` is dual-registered
  // (both ``default`` and ``builtin``).
  default?: boolean;
  // True for agent-selectable builtins (e.g. ``scheduler``) — hidden
  // from the Add-Tool modal; surfaced to the agent picker. May coexist
  // with ``default`` for dual-registered tools.
  builtin?: boolean;
  // True for builtins shown only in the workflow-node tool picker
  // (e.g. ``read_document``) — hidden from the classic agent picker.
  workflow_only?: boolean;
  // Whether the current user owns this tool ('user') or only has access to
  // it via a team share ('team'). Owner-only actions are gated on 'user'.
  ownership?: 'user' | 'team';
  // Access level when shared via a team: 'viewer' (use) or 'editor' (edit
  // actions; secrets stay owner-only). Null/absent for tools the caller owns.
  team_access?: 'viewer' | 'editor' | null;
  // The connection whose account or credentials the tool runs with.
  connection_id?: string | null;
  // Whether team members use the owner's account or their own.
  credential_mode?: 'owner' | 'member';
  // The service a team tool on each person's own account (no connection)
  // signs in to; it groups the tool with that service.
  connector_key?: string | null;
  // Caller's role and what it may do (`utils/accessUtils` `can`).
  access?: Access | null;
  allowed_actions?: string[];
  // Whether the tool joins the caller's own agentless chats: the owner's
  // `status`, or a grantee's personal preference (default off).
  in_chat?: boolean;
  // A team through which a shared tool reaches the caller.
  shared_via?: string | null;
  // The owner's email or name, when the server can resolve it.
  owner_label?: string | null;
  // How it reached this list; `team_shared` with `shared_from` is another
  // team's tool shared with this team.
  origin?: AccessFields['origin'];
  shared_from?: AccessFields['shared_from'];
  // The agents that use it. An older server leaves it out: unknown, read
  // as used by none.
  used_by?: ResourceUsage;
  config: {
    [key: string]: any;
  };
  configRequirements?: ConfigRequirements;
  actions: {
    name: string;
    description: string;
    parameters: {
      properties: {
        [key: string]: {
          type: string;
          description: string;
          filled_by_llm: boolean;
          value: string;
          required?: boolean;
        };
      };
      additionalProperties: boolean;
      required: string[];
      type: string;
    };
    active: boolean;
    require_approval?: boolean;
    // Read or write, set on tools that come from a connection.
    access?: 'read' | 'write';
    // An MCP action's description score, while Admin › Guardrails warns on them.
    injection?: { p: number; scorer: string } | null;
  }[];
};

export type APIActionType = {
  name: string;
  url: string;
  description: string;
  method: 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH' | 'HEAD' | 'OPTIONS';
  query_params: ParameterGroupType;
  headers: ParameterGroupType;
  body: ParameterGroupType;
  active: boolean;
  require_approval?: boolean;
  body_content_type?:
    | 'application/json'
    | 'application/x-www-form-urlencoded'
    | 'multipart/form-data'
    | 'text/plain'
    | 'application/xml'
    | 'application/octet-stream';
  body_encoding_rules?: {
    [key: string]: {
      contentType?: string;
      style?: 'form' | 'spaceDelimited' | 'pipeDelimited' | 'deepObject';
      explode?: boolean;
    };
  };
};

export type APIToolType = {
  id: string;
  name: string;
  displayName: string;
  customName?: string;
  description: string;
  status: boolean;
  config: { actions: { [key: string]: APIActionType } };
  configRequirements?: ConfigRequirements;
  access?: Access | null;
  allowed_actions?: string[];
  ownership?: 'user' | 'team';
  team_access?: 'viewer' | 'editor' | null;
};

/** One option of an insights label: its expected count and rate with a 95% range. */
export type InsightOption = {
  expected: number;
  rate: number;
  low: number;
  high: number;
};

export type InsightTier = 'dashboard' | 'estimated' | 'experimental';

/** A label's totals over the window: `n` is what each rate is a share of. */
export type InsightLabelTotals = {
  tier: InsightTier;
  n: number;
  options: Record<string, InsightOption>;
  /**
   * `answer_status` only: its `n` and rates are over requests (labelled
   * turns less their "not a request" mass, `n_requests`), out of `n_turns`.
   */
  n_requests?: number;
  n_turns?: number;
};

/** One time bucket of the insights series: expected counts per option. */
export type InsightSeriesBucket = {
  /** The bucket's key in `bucket_unit`; a week's first day in the window. */
  bucket: string;
  /** A week's last day in the window. */
  bucket_end?: string;
  labels: Record<string, { n: number; options: Record<string, number> }>;
};

/** The series' unit: the filter's own, or one step coarser while its buckets hold few answers. */
export type InsightBucketUnit = 'minute' | 'hour' | 'day' | 'week';

/** POST /api/get_conversation_insights. */
export type ConversationInsights = {
  success: boolean;
  /** The server switch is on and, on an agent's page, the agent's analytics too. */
  enabled: boolean;
  /** The server switch alone. */
  available: boolean;
  coverage: {
    turns: number;
    labelled_turns: number;
    replies: number;
    labelled_replies: number;
    conversations: number;
    labelled_conversations: number;
    /** Unlabelled answers inside the labelling window: the sweep still labels them. */
    unlabelled_recent_turns: number;
    /** Unlabelled answers older than the labelling window: never labelled without a backfill. */
    unlabelled_older_turns: number;
    /**
     * Answers whose labelling failed for good, in neither unlabelled count:
     * not retried until the model or its questions change. Absent from an
     * older server, which reads as none.
     */
    failed_turns?: number;
  };
  /** How many days back the sweep labels (`ANALYTICS_BACKFILL_DAYS`). */
  backfill_days: number;
  /** The labelling window's start, as an ISO time. */
  labelling_from: string;
  /** Message counts by language code, plus `other`. */
  languages: Record<string, number>;
  /** Labels whose share of weaker languages is high enough to say so. */
  language_warnings: string[];
  /** On an agent's page: the options of its topic question (none under two). */
  one_pick: string[];
  /** On an agent's page: its topics that can overlap; totals under `tag:<id>`. */
  overlapping: { id: string; name: string }[];
  totals: Record<string, InsightLabelTotals>;
  /**
   * Answer status, reaction and sentiment over the period of the same length
   * before the window; null once that period starts before the labels the
   * server keeps (`retention_days`), so there is no change to show. Absent
   * from an older server.
   */
  previous?: Record<string, InsightLabelTotals> | null;
  /**
   * How many days labels are kept (`ANALYTICS_RETENTION_DAYS`): no window
   * longer than this is offered. Absent from an older server.
   */
  retention_days?: number;
  /** Absent from an older server, whose series is in the filter's own unit. */
  bucket_unit?: InsightBucketUnit;
  series: InsightSeriesBucket[];
};

export type DocsGapsGroup = 'page' | 'source' | 'topic';

export type DocsGapExample = {
  message_id: string;
  conversation_id: string;
  /** The question's first 200 characters. */
  prompt: string;
  p: number;
  timestamp: string;
};

/** One group of POST /api/get_docs_gaps: expected gaps and the share of its questions. */
export type DocsGapRow = {
  key: string | null;
  name: string | null;
  /** By page: the source the page came from; null otherwise or when unknown. */
  source: string | null;
  expected_gaps: number;
  turns: number;
  rate: number;
  low: number;
  high: number;
  /**
   * Expected gaps in the period of the same length before; null once that
   * period starts before the labels the server keeps (`retention_days`).
   */
  previous_expected: number | null;
  examples: DocsGapExample[];
};

/** Where a topic's questions went this week against the weeks before. */
export type TopicTrendKind = 'rising' | 'falling' | 'steady';

/** A discovered topic's state: first seen this week, or its trend. */
export type DiscoveredTopicStatus = 'new' | TopicTrendKind;

/** One topic of GET /api/analytics/discovered_topics. */
export type DiscoveredTopic = {
  id: string;
  /** Null until the drafting model named it; the examples stand in. */
  name: string | null;
  description: string;
  /** The questions closest to its centre, distinct. */
  examples: string[];
  status: DiscoveredTopicStatus;
  /** Questions in the last 7 days. */
  questions: number;
  /** The weeks before, newest first. */
  history: number[];
  /** Against the mean of `history`, as a fraction; null without one. */
  change: number | null;
  /** Share of its answers not fully given; null under 10 analyzed answers. */
  not_answered: number | null;
  first_seen: string | null;
  /** The owner's topic it became, once promoted. */
  promoted_topic_id: string | null;
};

/** One of the agent's own topics in GET /api/analytics/discovered_topics. */
export type OwnerTopicTrend = {
  questions: number;
  history: number[];
  change: number | null;
  trend: TopicTrendKind;
};

/** Why an agent has no discovered topics to show. */
export type DiscoveredTopicsReason = 'disabled' | 'no_pgvector' | 'agent_off';

/** GET /api/analytics/discovered_topics. */
export type DiscoveredTopics = {
  reason: DiscoveredTopicsReason | null;
  grouped_at: string | null;
  weeks: number;
  week: { questions: number; unassigned: number };
  topics: DiscoveredTopic[];
  /** The agent's own topics (and folders) by name. */
  owner_topics: Record<string, OwnerTopicTrend>;
};

/** GET /api/analytics/topics: one of an agent's topics and the Logs `label` that filters by it. */
export type AgentTopic = {
  /** `topic:<name>` for one that doesn't overlap, `tag:<id>` for one that can. */
  label: string;
  name: string;
  overlap: boolean;
};
