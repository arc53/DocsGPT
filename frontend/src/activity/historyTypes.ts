/** Activity › History rows (`GET /api/activity/history`, docsgpt/activity/history.py). */

import type {
  ChosenAnswer,
  PersonRef,
  PersonRequestKind,
  PersonRequestTrigger,
  RequestSource,
} from '../personRequests/types';

export type HistoryKind =
  | 'schedule'
  | 'webhook'
  | 'workflow'
  | 'job'
  | 'monitor'
  | 'request'
  | 'memory';

/**
 * A run's; `answered` is a request's. `expired` is a request's, or a run's
 * that ended because its request expired; `cancelled` likewise. `denied` is a
 * scheduled run's that could not finish after a person denied one of its tool
 * calls. `waiting` is a webhook run's while it waits for an answer (not a
 * filter).
 */
export type HistoryStatus =
  | 'success'
  | 'failed'
  | 'timeout'
  | 'skipped'
  | 'cancelled'
  | 'answered'
  | 'expired'
  | 'denied'
  | 'waiting';

/** What a request row shows beyond the common columns. */
export type HistoryRequest = {
  id: string;
  kind: PersonRequestKind;
  /** What started the run (the row's own `trigger` is the request's kind). */
  trigger: PersonRequestTrigger;
  answer: ChosenAnswer | null;
  answered_by: PersonRef | null;
  comment: string | null;
  source: RequestSource;
  starter: PersonRef | null;
  deadline: string;
  created_at: string;
  you: { asked: boolean; is_starter: boolean };
};

/** One memory file an automatic update created or changed. */
export type MemoryChange = {
  path: string;
  action: 'created' | 'updated';
  /** The start of what it saved; null once the file no longer says it. */
  text: string | null;
};

export type HistoryRun = {
  kind: HistoryKind;
  id: string;
  title: string | null;
  agent_id: string | null;
  agent_name: string | null;
  conversation_id: string | null;
  conversation_name: string | null;
  trigger: string | null;
  status: HistoryStatus;
  /** Only a waiting run can have a live answer for the reader. */
  you_can_answer?: boolean;
  at: string;
  duration_ms: number | null;
  tokens: number | null;
  schedule_id: string | null;
  trace_id: string | null;
  workflow_run_id: string | null;
  error_type: string | null;
  error: string | null;
  /** A workflow or webhook run: how long it waited for answers in all. */
  waited_ms?: number | null;
  /** A request row's details; null on a run. */
  request?: HistoryRequest | null;
  /** What a memory row saved; null on any other. */
  memory_changes?: MemoryChange[] | null;
};

export type HistoryPage = { runs: HistoryRun[]; has_more: boolean };

export type HistoryQuery = {
  kind?: HistoryKind;
  status?: HistoryStatus;
  q?: string;
  days?: number;
  limit?: number;
  offset?: number;
};
