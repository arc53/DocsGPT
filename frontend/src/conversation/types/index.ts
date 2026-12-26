import type { QuestionAction } from '../questionCall';
import type { McpCallToolResult } from '../../api/services/mcpAppsService';

export type ToolCallsType = {
  tool_name: string;
  action_name: string;
  call_id: string;
  arguments: Record<string, any>;
  // What the call sends once fixed values replace what the model asked for;
  // absent when they are the same. The chat shows this.
  sent_arguments?: Record<string, any>;
  result?: Record<string, any>;
  error?: string;
  /** The saved pause deadline, in UTC. Older streams may omit it. */
  expires_at?: string;
  /** Set on a refused call (``tool_not_allowed``, ``connection_required``). */
  error_type?: string;
  /**
   * Client only: each approval or answer waits for the rest of its turn.
   * One resume settles all of the cards together.
   */
  local_decision?:
    | { decision: 'answered'; action: QuestionAction; sent?: boolean }
    | {
        decision: 'approved' | 'denied';
        comment?: string;
        /** Sent with the turn's other decisions; the request is still open. */
        sent?: boolean;
        /**
         * Approve, don't ask again: the device learns the command once it
         * completes, so an undone or refused one leaves nothing behind.
         */
        sticky?: boolean;
      };
  /**
   * A call its turn waited on that never ran: the user started a new message
   * instead of answering it, or the request expired. Its status is ``denied``.
   */
  not_run?: 'moved_on' | 'expired';
  status?:
    | 'pending'
    | 'completed'
    | 'success'
    | 'error'
    | 'awaiting_approval'
    | 'awaiting_answer'
    | 'skipped'
    | 'denied'
    | 'requires_client_execution';
  /**
   * An `ask_user` call paused on `awaiting_answer`: the model's lead-in line
   * and its questions, normalized. Once answered they are its `arguments`.
   */
  message?: string | null;
  questions?: unknown;
  artifact_id?: string;
  // Every artifact this call produced, with display names. A single call can
  // write several files (``run_code``), and ``artifact_id`` names only the
  // first — the rest had no way into the UI without this.
  // ``ref`` is the model-facing handle (``A1``) — stable per conversation, so
  // a ref the model typed cannot be resolved by position within one turn.
  artifacts?: {
    id: string;
    filename?: string | null;
    ref?: string | null;
    /** The artifact's title, when its tool named it (the artifact tool). */
    title?: string | null;
    /** The version this call produced. */
    version?: number | null;
  }[];
  // Remote-device tool calls carry the device id so the approval UI can
  // offer a "don't ask again" sticky-pattern action without a lookup.
  device_id?: string;
  /** Link secret references approving this call fills in (`{{link_secret:REF}}` ids). */
  secret_refs?: string[];
  /** `{ref: the monitor's description}`, to name each link on the approval card. */
  secret_ref_labels?: Record<string, string>;
  // A connection-backed tool whose account needs signing in pauses on a
  // Connect card instead of an approval. Never carries an account or secret.
  connection_required?: {
    connector_key: string | null;
    connector_name: string | null;
    status: 'missing' | 'reconnect_needed' | 'disconnected' | 'error' | string;
    /** The caller's own connection, reconnected in place. */
    connection_id?: string;
    /** The tool runs on its owner's account, not the caller's. */
    owner_account?: boolean;
    /** How to name that owner (their email); absent when unknown. */
    owner_name?: string;
    /**
     * A team's account, which only its Admins can reconnect: the card's
     * "Tell the Admins" names it.
     */
    team_connection_id?: string;
    /** When a member last told them, while that holds (a day). */
    admins_told_at?: string | null;
  };
  // Which connection a tool call used (or, paused for approval, will use),
  // for the connector's logo and name on its chip and approval card (never
  // an account or a secret).
  connector_key?: string | null;
  connector_name?: string | null;
  access?: 'read' | 'write' | null;
  // Set when the call became a background job; the chat shows a job card.
  job_id?: string;
  // The job's final status, patched onto the saved call when the job ends.
  job_status?: string;
  /** When the job behind a handed-off call started and finished (patched on when it ends). */
  job_started_at?: string;
  job_finished_at?: string;
  /** What the job's card says beyond its status (patched on when it ends; absent on older calls). */
  job_notices?: { code: string; pid?: number }[];
  /**
   * The MCP App view the call renders inline (`docsgpt/agents/mcp_apps.py`):
   * its `ui://` resource, the tool row to read it through, and the call's full
   * `CallToolResult`, which the view is handed. `result` is on the live call
   * only; a saved one reads it back from `/api/mcp_apps/result`.
   */
  ui?: {
    resource_uri: string;
    tool_id: string;
    result?: McpCallToolResult;
  };
  /** The visual a completed call drew; its page is read by this id. */
  visual?: { id: string; title: string };
  /**
   * What a finished ``run_code`` call read, printed and failed with. Absent
   * on calls saved before it existed and when a guardrail held the output.
   */
  run?: { files: string[]; output: string; error?: string };
};

/** The arguments to show for a call: what it sends, not what the model asked. */
export const shownArguments = (toolCall: ToolCallsType): Record<string, any> =>
  toolCall.sent_arguments ?? toolCall.arguments ?? {};

const CODE_TOOLS = new Set(['run_tool_script', 'code_executor']);

/** The code a call ran, to show as code instead of JSON. */
export const scriptCode = (toolCall: ToolCallsType): string | null => {
  const code = shownArguments(toolCall).code;
  return CODE_TOOLS.has(toolCall.tool_name) && typeof code === 'string'
    ? code
    : null;
};
