/**
 * Requests a run makes of a person (Ask a Person, and tool approvals with
 * nobody in the chat). Mirrors `docsgpt/person_requests/serialize.py`
 * (`GET /api/person_requests/<id>`) and `notices.event_payload` (the
 * `request.*` events). The code name is `person_request`; people read
 * "request".
 */

import type {
  AskMode,
  AskPersonFieldType,
  AskRole,
} from '../agents/types/workflow';

/** `step`: an Ask a Person step of a workflow; `tool`: a tool call to approve. */
export type PersonRequestKind = 'step' | 'tool';

export type PersonRequestStatus = 'open' | 'answered' | 'expired' | 'cancelled';

/** What started the run: the app (a chat), a schedule, a webhook or an API key. */
export type PersonRequestTrigger = 'app' | 'schedule' | 'webhook' | 'api';

/** A person as the API names them: their email when on file, else their id. */
export type PersonRef = { user_id: string; label: string };

/** Where a request comes from: a workflow's step or an agent's tool call. */
export type RequestSource = {
  kind: 'workflow' | 'agent';
  name: string;
  agent_id: string | null;
  workflow_id: string | null;
};

/**
 * Where a request or a waiting row lives: a team, or Personal (`id` null,
 * `name` "Personal").
 */
export type WaitingWorkspace = { id: string | null; name: string };

/** One answer the request offers: a button, and the run's way out. */
export type RequestAnswerOption = { label: string; sourceHandle: string };

/**
 * The answer chosen. `is_first`: it is the request's first answer, the one
 * the app draws as positive (answers are free labels).
 */
export type ChosenAnswer = {
  id: string;
  label: string | null;
  is_first?: boolean;
};

export type RequestFieldType = AskPersonFieldType;

/** A detail the person fills in; `default` is already rendered text. */
export type RequestField = {
  key: string;
  label: string;
  type: RequestFieldType;
  default?: string | number | null;
  options?: string[];
};

/** What a tool request shows; a step request leaves it empty. */
export type RequestDetails = {
  tool?: string;
  action?: string;
  arguments?: unknown;
  /** The arguments could not be checked for secrets, so none are kept. */
  arguments_withheld?: boolean;
  [key: string]: unknown;
};

/** The rule as applied: who was asked (`asked` names them). */
export type RequestAsk = {
  mode: AskMode | null;
  role?: AskRole | null;
};

/** One request as the caller sees it (`GET /api/person_requests/<id>`). */
export type PersonRequest = {
  id: string;
  kind: PersonRequestKind;
  status: PersonRequestStatus;
  title: string;
  message: string;
  answers: RequestAnswerOption[];
  fields: RequestField[];
  details: RequestDetails;
  workspace: WaitingWorkspace;
  source: RequestSource;
  asked: PersonRef[];
  ask?: RequestAsk;
  starter: PersonRef | null;
  trigger: PersonRequestTrigger;
  deadline: string;
  created_at: string;
  closed_at: string | null;
  answer: ChosenAnswer | null;
  answered_by: PersonRef | null;
  answered_at: string | null;
  comment: string | null;
  field_values: Record<string, unknown> | null;
  you: {
    asked: boolean;
    is_starter: boolean;
    can_answer: boolean;
    can_cancel: boolean;
  };
  /** The starter's only. */
  workflow_run_id?: string | null;
  conversation_id?: string | null;
};

/** A run's open request, as Now's Running row carries it (`waiting_for`). */
export type WaitingFor = {
  request_id: string;
  request_kind: PersonRequestKind;
  title: string | null;
  mode: AskMode | null;
  role: AskRole | null;
  /** The first five asked, by id. */
  asked: PersonRef[];
  /** Everyone asked. */
  count: number;
  deadline: string | null;
  /** The caller may answer it: it is in their Needs you too. */
  you_can_answer: boolean;
  /**
   * The caller may open it (asked, or its starter). False on a team's
   * webhook run an Admin sees without being asked.
   */
  you_can_view?: boolean;
};

/** The `request.*` events (`docsgpt/person_requests/notices.py`). */
export const REQUEST_EVENTS = [
  'request.created',
  'request.answered',
  'request.expired',
  'request.cancelled',
] as const;

export type RequestEventType = (typeof REQUEST_EVENTS)[number];

/** A `request.*` event's payload, per recipient. */
export type RequestEventPayload = {
  request_id: string;
  kind: PersonRequestKind;
  title: string;
  status: PersonRequestStatus;
  deadline: string;
  created_at: string;
  closed_at: string | null;
  workspace: WaitingWorkspace;
  source: RequestSource;
  starter: PersonRef | null;
  trigger: PersonRequestTrigger;
  answered_by: PersonRef | null;
  answer: ChosenAnswer | null;
  url: string;
  you_are_asked: boolean;
  /** The starter's copy only. */
  workflow_run_id?: string | null;
  conversation_id?: string | null;
};

/** The error codes of the answer, cancel and read routes (CONTRACT §12). */
export type RequestErrorCode =
  | 'unauthorized'
  | 'not_found'
  | 'not_allowed'
  | 'not_starter'
  | 'bad_request'
  | 'bad_answer'
  | 'bad_field_values'
  | 'comment_too_long'
  | 'already_answered'
  | 'expired'
  | 'cancelled'
  | 'internal_error';

/** The body of an answer: the chosen handle, a comment, the filled-in details. */
export type AnswerBody = {
  answer: string;
  comment?: string;
  field_values?: Record<string, string>;
};
