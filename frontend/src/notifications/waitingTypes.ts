/**
 * What waits for the person across their workspaces
 * (`GET /api/activity/waiting_for_you`): the rows of the "Waiting for you"
 * toast and the workspace switcher's counts. Mirrors
 * `docsgpt/activity/waiting.py`.
 */

import type {
  PersonRequestKind,
  PersonRequestTrigger,
  RequestSource,
  WaitingWorkspace,
} from '../personRequests/types';

export type { WaitingWorkspace } from '../personRequests/types';

/** A request the person may answer (Ask a Person, or a tool call to approve). */
export type WaitingRequest = {
  kind: 'request';
  /** `request:<request id>`. */
  id: string;
  request_id: string;
  request_kind: PersonRequestKind;
  title: string | null;
  trigger?: PersonRequestTrigger | null;
  workspace: WaitingWorkspace;
  source?: RequestSource | null;
  /** Only when the person started the run: their chat shows the request. */
  conversation_id?: string | null;
  created_at?: string | null;
  deadline?: string | null;
};

/** A chat turn of the person's paused on a tool approval or on questions. */
export type WaitingTurn = {
  kind: 'approval' | 'question';
  /** `<kind>:<conversation id>`: one row per turn. */
  id: string;
  conversation_id: string;
  conversation_name?: string | null;
  agent_id?: string | null;
  agent_name?: string | null;
  workspace: WaitingWorkspace;
  /** An approval's tools waiting. */
  tools?: string[];
  created_at?: string | null;
  expires_at?: string | null;
};

export type WaitingItem = WaitingRequest | WaitingTurn;

/** `GET /api/activity/waiting_for_you`. */
export type WaitingList = {
  items: WaitingItem[];
  counts: NeedsYouCounts;
  /** How many wait past the rows listed (they stop at 50 of each kind). */
  more?: number;
};

/** One workspace's count: requests, paused chat turns, and both. */
export type WorkspaceWaitingCount = {
  requests: number;
  turns: number;
  total: number;
};

/**
 * The `counts` of `GET /api/activity/waiting_for_you`: by workspace id
 * (`personal` or a team id); a workspace with nothing waiting is absent.
 * Exact, where the rows stop at 50 of each kind.
 */
export type NeedsYouCounts = {
  workspaces: Record<string, WorkspaceWaitingCount>;
  total: number;
};
