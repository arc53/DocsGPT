/**
 * What waits for the person across their workspaces: the rows of the
 * "Waiting for you" toast (`GET /api/activity/waiting_for_you`) and the
 * workspace switcher's counts (`GET /api/activity/needs_you_counts`).
 * Mirrors `docsgpt/activity/waiting.py`.
 */

import type {
  PersonRequestKind,
  PersonRequestTrigger,
  RequestSource,
} from '../personRequests/types';

/** Where a row lives: a team, or Personal (`id` null, `name` "Personal"). */
export type WaitingWorkspace = { id: string | null; name: string };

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
export type WaitingList = { items: WaitingItem[] };

/** One workspace's count: requests, paused chat turns, and both. */
export type WorkspaceWaitingCount = {
  requests: number;
  turns: number;
  total: number;
};

/**
 * `GET /api/activity/needs_you_counts`: by workspace id (`personal` or a
 * team id); a workspace with nothing waiting is absent.
 */
export type NeedsYouCounts = {
  workspaces: Record<string, WorkspaceWaitingCount>;
  total: number;
};
