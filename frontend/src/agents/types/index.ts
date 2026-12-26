import type { UnattendedApprovals } from '../unattendedApprovals';
import type { FolderRefDetail } from '../../components/folders/pickedFolders';
import type { SponsorAudience } from '../sponsorConsent';
import type { OutsideAccess } from '../../payer/types';
import type { AccessFields } from '../../utils/accessUtils';

export type ToolSummary = {
  id: string;
  name: string;
  display_name: string;
};

/** Why a sponsored item stopped running (`ResourceSponsor.reason`). */
export type ResourceSponsorReason =
  'sponsor_cannot_edit_agent' | 'sponsor_cannot_edit_resource';

/** A tool, source or prompt that runs with the editor's access who added it. */
export type ResourceSponsor = {
  /** `"<type>:<id>"`, the value `confirm_sponsor` takes. */
  key?: string;
  type: 'tool' | 'source' | 'prompt';
  id: string;
  /** The item's name, looked up whoever owns it. */
  name?: string | null;
  /** Null, with `label`, for someone the reader doesn't know. */
  user_id: string | null;
  /** The person's email when on file, else their user id. */
  label: string | null;
  state?: 'active' | 'inactive';
  /** Null while it runs; else whether the person lost the agent or the item. */
  reason?: ResourceSponsorReason | null;
  /** False once that person can no longer edit the agent, or own or edit the item. */
  active: boolean;
  /** The reader may take a stopped item over by confirming it on a save. */
  can_confirm?: boolean;
};

/**
 * Why an attached item doesn't run (`ResourceState.reason`).
 * `team_share_ended`: another team stopped sharing it with the agent's team,
 * or the reader left; `team_locked`: the team that shares it is locked.
 */
export type ResourceStateReason =
  | 'deleted'
  | 'owner_lost_access'
  | 'team_share_ended'
  | 'team_locked'
  | ResourceSponsorReason
  | 'connection_needs_reconnect'
  | 'connection_removed'
  | 'connector_disabled'
  // A team's account it uses is paused (whoever connected it left).
  | 'connection_paused';

/** Something to know about an item that runs (`ResourceState.note`). */
export type ResourceStateNote = 'per_user_account';

/**
 * A person the page names: their email when on file, else their user id.
 * Both are null for someone the reader doesn't know.
 */
export type ResourcePerson = { user_id: string | null; label: string | null };

/**
 * Whether an attached tool, source or prompt runs (`resource_states` on the
 * agent and workflow reads, for people who may edit them).
 */
export type ResourceState = {
  /** `"<type>:<id>"`, the value `confirm_sponsor` takes. */
  key: string;
  type: 'tool' | 'source' | 'prompt';
  id: string;
  /** Null when the reader may not see it. */
  name?: string | null;
  state: 'active' | 'stopped';
  /** Null while it runs. */
  reason: ResourceStateReason | null;
  /** `per_user_account`: it runs on each person's own account. */
  note?: ResourceStateNote | null;
  /** Who it ran with the access of, when someone else added it. */
  sponsor?: ResourcePerson | null;
  /** Someone other than the reader who can fix it, when the reader knows them. */
  contact?: ResourcePerson | null;
  /** Who can fix it (`resource_owner`), named or not. */
  contact_role?: 'resource_owner' | null;
  /**
   * The service of a connected tool, or of one a connection reason stopped.
   * `id` only when the reader may reconnect
   * it; the account's own name only for its owner.
   */
  connection?: {
    id: string | null;
    connector_key: string | null;
    name: string | null;
  } | null;
  /** The live sponsor a running item runs as; null for the owner. */
  runs_as?: ResourcePerson | null;
  /** A running connected tool's mode: the owner's account or each person's own. */
  credential_mode?: 'owner' | 'member' | null;
  /**
   * Whose saved credentials or owner-mode connection a running tool uses
   * (the tool's owner); both null when the reader may not see who.
   */
  account?: ResourcePerson | null;
  /** Its write actions on credentials its owner stored (the API write allowlist's). */
  owner_credential_writes?: string[];
  /** False when an admin turned off changes through its connector. */
  writes_allowed?: boolean;
  /** The reader may run it with their access by confirming on a save. */
  can_confirm?: boolean;
  /** The reader owns the connection that needs signing in again. */
  can_reconnect?: boolean;
};

export type Agent = {
  id?: string;
  name: string;
  slug?: string;
  description: string;
  /** Up to four questions shown under the agent's card on a new chat. */
  starters?: string[];
  image: string;
  source: string;
  sources?: string[];
  chunks: string;
  retriever: string;
  prompt_id: string;
  tools: string[];
  tool_details?: ToolSummary[];
  agent_type: string;
  status: string;
  key?: string;
  incoming_webhook_token?: string;
  pinned?: boolean;
  shared?: boolean;
  shared_token?: string;
  shared_metadata?: any;
  // Whether the current user owns this agent ('user') or only has access to
  // it because a team shared it with them ('team'). Owner-only actions (e.g.
  // sharing with a team) are gated on 'user'.
  ownership?: 'user' | 'team';
  team_access?: 'viewer' | 'editor' | null;
  /** The caller's role and the actions it allows (see `utils/accessUtils`). */
  access?: AccessFields['access'];
  allowed_actions?: AccessFields['allowed_actions'];
  /** Where it lives, how it reached this list, and who added it. */
  workspace?: AccessFields['workspace'];
  origin?: AccessFields['origin'];
  created_by?: AccessFields['created_by'];
  /** Another team's agent shared with this team: the team it comes from. */
  shared_from?: AccessFields['shared_from'];
  // Owner-agnostic display names resolved server-side (GET /api/get_agent) so a
  // team member viewing a shared agent sees the owner's prompt/source names
  // instead of a blank prompt / "External KB" (the client can only resolve
  // names for resources the caller themselves owns).
  prompt_name?: string | null;
  source_details?: { id: string; name: string | null }[];
  /** Whole knowledge folders on the agent, read live on every answer. */
  folders?: string[];
  /**
   * Those folders named and counted (GET /api/get_agent): a teammate's
   * carries `owner_id` and `owner_name`, a stopped one `stopped` and its
   * `reason`.
   */
  folder_details?: FolderRefDetail[];
  // Resources the owner can't use that run as the editor who attached them
  // (GET /api/get_agent, callers who may view the config).
  resource_sponsors?: ResourceSponsor[];
  // Whether each attached tool, source and prompt runs, and why not
  // (GET /api/get_agent, callers who may edit the agent).
  resource_states?: ResourceState[];
  // Who reaches the agent's resources, sent when the caller may take one
  // over, so the take-over confirmation can say who it extends to.
  sponsor_audience?: SponsorAudience;
  /** Its owner's account is deactivated, so its key, link, webhook and schedules stop. */
  owner_inactive?: boolean;
  /**
   * Its key, public link and webhook: which are on, who pays, why they are
   * paused (GET /api/get_agent, callers who manage access details).
   */
  outside_access?: OutsideAccess;
  created_at?: string;
  updated_at?: string;
  last_used_at?: string;
  json_schema?: object;
  limited_token_mode?: boolean;
  token_limit?: number;
  limited_request_mode?: boolean;
  request_limit?: number;
  models?: string[];
  default_model_id?: string;
  /** The caller's own folder for the agent (folders are personal). */
  folder_id?: string;
  workflow?: string;
  allow_system_prompt_override?: boolean;
  config?: AgentConfig;
};

export type GuardrailStage =
  'input' | 'retrieval' | 'tool_result' | 'output' | 'attachment';

export type GuardrailAction = 'flag' | 'redact' | 'block';

export type GuardrailMode = 'monitor_only' | 'scan_all';

export type GuardrailControl = {
  check: string;
  stage: GuardrailStage;
  action: GuardrailAction;
  enabled: boolean;
  settings: Record<string, any>;
};

export type GuardrailsConfig = {
  enabled: boolean;
  mode: GuardrailMode;
  fail_open: boolean;
  timeout_ms: number;
  block_message: string;
  controls: GuardrailControl[];
};

/**
 * One of the owner's topics. One that doesn't overlap is an option of the
 * question each user message is sorted by, next to the agent's source
 * folders; one that overlaps is checked on whole conversations, and several
 * can apply. The id keeps an overlapping topic's history across renames.
 */
export type AnalyticsTopic = {
  id: string;
  name: string;
  description: string;
  overlap: boolean;
};

/** A folder of the agent's sources: a default topic that doesn't overlap. */
export type TopicFolder = { name: string; description: string };

/** `agents.config.analytics`: whether and how the agent's conversations are labelled. */
export type AnalyticsConfig = {
  enabled: boolean;
  topics: AnalyticsTopic[];
  /** Source folders left out of the topic question. */
  hidden_folders: string[];
  /** The owner's weekly in-app docs-gap notification. */
  digest: boolean;
};

/** `agents.config.memory`: what the agent does with its Memory tool by itself. */
export type MemoryConfig = {
  /** Review each finished answer in the background and save what matters. */
  update_after_conversation: boolean;
  /** Save what matters from messages a summary is about to replace. */
  save_before_compression: boolean;
  /** Offer the Memory tool's search to the model. */
  search: boolean;
};

export type AgentConfig = {
  guardrails?: GuardrailsConfig;
  /**
   * What a scheduled, webhook or API run does at a tool call that needs
   * approval: absent or `deny` refuses it; `ask` asks in Activity and waits.
   */
  unattended_approvals?: UnattendedApprovals | null;
  /** `tool_id:action` writes on the owner's accounts API-key callers may run. */
  api_write_allowlist?: string[];
  analytics?: AnalyticsConfig;
  memory?: MemoryConfig;
  /** While on, the agent's API key works only from `allowed_origins`. */
  restrict_origins?: boolean;
  /** Origins (`https://example.com`) that may call the agent with its key. */
  allowed_origins?: string[];
  /**
   * Most tokens of history, documents and tool results one request fills,
   * below the model's window; null or absent uses the whole window.
   */
  context_window_limit?: number | null;
  /**
   * Most tokens of earlier messages one request replays word for word;
   * past it, older messages are summarized. Below `context_window_limit`;
   * null or absent summarizes only near the window.
   */
  history_token_limit?: number | null;
  /**
   * Tool-call rounds one turn may run before it answers without tools
   * (1–200); null or absent keeps the instance's MAX_TOOL_ITERATIONS.
   */
  max_tool_rounds?: number | null;
  /**
   * Seconds one turn's tool loop may run before it answers without tools
   * (0–86,400, 0 none); null or absent keeps AGENT_TURN_DEADLINE_SECONDS.
   */
  turn_deadline_seconds?: number | null;
  /**
   * Knowledge searches one turn may run (0–1,000, 0 no limit); null or
   * absent keeps the instance's INTERNAL_SEARCH_MAX_CALLS.
   */
  max_search_calls?: number | null;
};

export type GuardrailCheckInfo = {
  name: string;
  label: string;
  description: string;
  stages: GuardrailStage[];
  supports_redaction: boolean;
  latency_hint_ms: number;
  remote: boolean;
  /**
   * Scores each retrieved document on its own, so `block` at `retrieval`
   * withholds only the flagged one. Every check does so with attached files.
   */
  item_level?: boolean;
  available: boolean;
};

export type GuardrailCatalog = {
  enabled: boolean;
  checks: GuardrailCheckInfo[];
  stages: GuardrailStage[];
  modes: GuardrailMode[];
  actions_by_stage: Partial<Record<GuardrailStage, GuardrailAction[]>>;
  default_block_message: string;
  pii_entities: string[];
  default_pii_entities: string[];
  floor: GuardrailsConfig | null;
};

export * from './schedule';
export * from './workflow';

export type GuardrailEvent = {
  id: string;
  agent_id: string | null;
  message_id: string | null;
  request_id: string | null;
  stage: GuardrailStage;
  check_name: string;
  detector_type: string;
  action: GuardrailAction;
  outcome: 'triggered' | 'not_evaluated';
  category: string | null;
  score: number | null;
  match_count: number;
  detail: string | null;
  /**
   * The item an item-level verdict is about: `chunk:<source_id>:<doc_id>:<chunk_key>`
   * for a retrieved document (`chunk:<source_id>:<chunk_key>` for a chunk with
   * no document id), `attachment:<id>` for an attached file.
   */
  item_ref?: string | null;
  created_at: string;
};

export type GuardrailSummary = {
  breakdown: {
    check_name: string;
    stage: GuardrailStage;
    action: GuardrailAction;
    outcome: string;
    category: string | null;
    total: number;
  }[];
  totals: {
    blocked: number;
    flagged: number;
    redacted: number;
    not_evaluated: number;
  };
};
