/**
 * The request a chat turn stopped at, as the chat keeps it: the stream's
 * `person_request` event while the turn is live, the message's
 * `metadata.person_request` on a reload or a tail (CONTRACT §11.3–11.4).
 * Outside callers (a share, a public link, a preview) get only its status,
 * title and deadline; a run started in the app adds what the card draws.
 * Plain helpers with no React, so the conversation slice can use them.
 */
import type { AskMode, AskRole } from '../agents/types/workflow';
import type {
  ChosenAnswer,
  PersonRef,
  PersonRequest,
  PersonRequestStatus,
  RequestAnswerOption,
  RequestField,
  WaitingWorkspace,
} from './types';

/** Why a run ended at its Ask a Person step instead of going on (§11.7). */
export type RunEndedReason =
  | 'request_expired'
  | 'request_cancelled'
  | 'payer_left'
  | 'payer_out_of_allowance'
  | 'resume_failed';

/** Who the step asks, as configured and as applied (`ask` of the view). */
export type ChatRequestAsk = {
  mode?: AskMode | null;
  role?: AskRole | null;
  people?: string[];
  configured_mode?: string | null;
};

/** The request on a chat message. Only `status` and `title` are always there. */
export type ChatRequestView = {
  id?: string;
  status: PersonRequestStatus;
  title: string;
  deadline: string | null;
  /** The card's fields: a run started in the app only. */
  kind?: string;
  message?: string;
  answers?: RequestAnswerOption[];
  fields?: RequestField[];
  created_at?: string | null;
  node_id?: string | null;
  workflow_run_id?: string | null;
  ask?: ChatRequestAsk;
  asked?: PersonRef[];
  workspace?: WaitingWorkspace;
  /** The person chatting is among those asked: the card has the answers. */
  you_are_asked?: boolean;
  /** Written once it is settled (`resume_run`). */
  closed_at?: string | null;
  answer?: ChosenAnswer | null;
  answered_by?: PersonRef | null;
  answered_at?: string | null;
  comment?: string | null;
  /** The new message the rest of the run went on in. */
  continued_in?: string | null;
  /** The run ended at the step instead. */
  run_ended?: {
    failed_reason: RunEndedReason | string;
    error?: string;
    error_code?: string;
  } | null;
};

const STATUSES: ReadonlySet<string> = new Set([
  'open',
  'answered',
  'expired',
  'cancelled',
]);

const isObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

const text = (value: unknown): string | undefined =>
  typeof value === 'string' ? value : undefined;

const person = (value: unknown): PersonRef | null => {
  if (!isObject(value) || typeof value.user_id !== 'string') return null;
  return {
    user_id: value.user_id,
    label: text(value.label) || value.user_id,
  };
};

/**
 * Read a request off the stream or a message's metadata; null when it isn't
 * one. Unknown keys are dropped; a missing status reads as open.
 *
 * Args:
 *   raw: The event's `request`, or `metadata.person_request`.
 */
export function readChatRequest(raw: unknown): ChatRequestView | null {
  if (!isObject(raw)) return null;
  const status = STATUSES.has(String(raw.status))
    ? (raw.status as PersonRequestStatus)
    : 'open';
  const view: ChatRequestView = {
    status,
    title: text(raw.title) ?? '',
    deadline: text(raw.deadline) ?? null,
  };
  if (typeof raw.id === 'string' && raw.id) view.id = raw.id;
  if (typeof raw.you_are_asked === 'boolean')
    view.you_are_asked = raw.you_are_asked;
  for (const key of [
    'kind',
    'message',
    'created_at',
    'node_id',
    'workflow_run_id',
    'closed_at',
    'answered_at',
    'comment',
    'continued_in',
  ] as const) {
    const value = text(raw[key]);
    if (value !== undefined) view[key] = value;
  }
  if (Array.isArray(raw.answers)) {
    view.answers = raw.answers
      .filter(isObject)
      .map((answer) => ({
        label: text(answer.label) ?? '',
        sourceHandle: text(answer.sourceHandle) ?? '',
      }))
      .filter((answer) => answer.sourceHandle);
  }
  if (Array.isArray(raw.fields)) {
    view.fields = raw.fields
      .filter(isObject)
      .filter((field) => typeof field.key === 'string' && field.key)
      .map((field) => field as unknown as RequestField);
  }
  if (Array.isArray(raw.asked)) {
    view.asked = raw.asked
      .map(person)
      .filter((entry): entry is PersonRef => entry !== null);
  }
  if (isObject(raw.ask)) view.ask = raw.ask as ChatRequestAsk;
  if (isObject(raw.workspace)) {
    view.workspace = {
      id: text(raw.workspace.id) ?? null,
      name: text(raw.workspace.name) ?? '',
    };
  }
  if ('answer' in raw) {
    view.answer = isObject(raw.answer)
      ? {
          id: text(raw.answer.id) ?? '',
          label: text(raw.answer.label) ?? null,
          ...(typeof raw.answer.is_first === 'boolean'
            ? { is_first: raw.answer.is_first }
            : {}),
        }
      : null;
  }
  if ('answered_by' in raw) view.answered_by = person(raw.answered_by);
  if (isObject(raw.run_ended)) {
    const error = text(raw.run_ended.error);
    const code = text(raw.run_ended.error_code);
    view.run_ended = {
      failed_reason: text(raw.run_ended.failed_reason) ?? '',
      ...(error ? { error } : {}),
      ...(code ? { error_code: code } : {}),
    };
  }
  return view;
}

/**
 * Whether the view is the card's (a run started in the app), not the
 * minimal one an outside caller gets.
 *
 * Args:
 *   view: The request on the message.
 */
export function isCardView(view: ChatRequestView | null | undefined): boolean {
  return Boolean(view?.id) && typeof view?.you_are_asked === 'boolean';
}

/**
 * Whether a request is still waiting for its answer: open, and not past its
 * deadline (the sweep that expires it runs once a minute).
 *
 * Args:
 *   view: The request.
 *   now: The clock, in ms.
 */
export function isWaiting(
  view: Pick<ChatRequestView, 'status' | 'deadline'> | null | undefined,
  now: number = Date.now(),
): boolean {
  if (!view || view.status !== 'open') return false;
  const deadline = view.deadline ? Date.parse(view.deadline) : NaN;
  return Number.isNaN(deadline) || deadline > now;
}

/**
 * The chat's view brought up to date by the request's detail: the detail
 * (the authority) wins for what it carries; what only the chat's record
 * knows (`run_ended`, `continued_in`, `you_are_asked`) stays.
 *
 * Args:
 *   view: The request on the message.
 *   detail: `GET /api/person_requests/<id>`, when loaded.
 */
export function mergeDetail(
  view: ChatRequestView,
  detail: PersonRequest | null,
): ChatRequestView {
  if (!detail || (view.id && detail.id !== view.id)) return view;
  return {
    ...view,
    status: detail.status,
    title: detail.title || view.title,
    deadline: detail.deadline ?? view.deadline,
    message: detail.message ?? view.message,
    answers: detail.answers ?? view.answers,
    fields: detail.fields ?? view.fields,
    asked: detail.asked ?? view.asked,
    workspace: detail.workspace ?? view.workspace,
    ask: detail.ask ? { ...view.ask, ...detail.ask } : view.ask,
    closed_at: detail.closed_at,
    answer: detail.answer,
    answered_by: detail.answered_by,
    answered_at: detail.answered_at,
    comment: detail.comment,
    you_are_asked: detail.you?.asked ?? view.you_are_asked,
  };
}
