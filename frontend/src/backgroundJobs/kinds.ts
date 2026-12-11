/**
 * What woke the agent, and how the app names it. Plain helpers with no
 * imports, so the conversation slice can use them without a cycle.
 */

/**
 * What can wake the agent (`message_metadata.wake.source`); each has its own
 * row label. Mirrors `WAKE_SOURCES` in `docsgpt/background/wake.py`: the
 * monitor notices (a monitor that paused itself, or expired without firing)
 * wake the agent like any other event.
 */
export const WAKE_SOURCES = [
  'job',
  'lost',
  'monitor',
  'trigger',
  'approval',
  'continuation',
  'monitor_paused',
  'monitor_expired',
] as const;

/**
 * `notify_user` kinds with their own heading: every wake source (a
 * continuation notifies with the source of the event that woke it),
 * `schedule` (a one-time scheduled run that answered in its conversation),
 * `schedule_paused` / `schedule_failed` (a recurring schedule that paused
 * itself, or started failing: its name as the title, the last error as the
 * body), `insights_digest` (an agent's weekly Insights summary to its
 * editors: the agent's name as the title, new and changing topics and the
 * top docs gaps as the body; `docs_gaps` is its older form) and `payer_left` (a team's admins:
 * a member who left or lost the role pays for schedules or outside access
 * that are now paused), `source_paused` / `source_partial` /
 * `source_ocr_skipped` (a source's owner, once each time its sync pauses
 * itself, it first becomes partly indexed, or OCR is first skipped on it in
 * a quota period: the source's name as the title, why and what to do as the
 * body), `tool_approval` and `question` (a chat turn that
 * paused for the user: a tool call to approve, or the assistant's
 * questions), `request` (a run asks the user: Ask a Person, or a tool call
 * to approve with nobody in the chat), `request_answered` and
 * `request_expired` (the starter of a run with no chat: the request it made
 * was answered, or nobody answered in time; it opens the request) and
 * `workflow_stopped` (the starter: the run could not go on after the
 * answer). Others read generically. Mirrors `docsgpt/notifications/kinds.py`.
 */
export const NOTIFICATION_KINDS = [
  ...WAKE_SOURCES,
  'schedule',
  'schedule_paused',
  'schedule_failed',
  'docs_gaps',
  'insights_digest',
  'payer_left',
  'source_paused',
  'source_partial',
  'source_ocr_skipped',
  'tool_approval',
  'question',
  'request',
  'request_answered',
  'request_expired',
  'workflow_stopped',
] as const;

/**
 * Kinds of something that waits for the user: a chat turn paused on a tool
 * approval or on questions, and a request a run made of them. The "Waiting
 * for you" toast (`WaitingToast`) lists them all, so their
 * `notification.created` only marks the chat unread, shows a system
 * notification and refreshes what waits; it draws no toast of its own.
 */
export const KINDS_WITH_OWN_TOAST: readonly string[] = [
  'tool_approval',
  'question',
  'request',
];

/**
 * Whether an event is a notice of something waiting for the user (a
 * `notification.created` of a {@link KINDS_WITH_OWN_TOAST} kind): a question
 * arrives only this way.
 */
export function isWaitingNotice(event: {
  type: string;
  payload?: unknown;
}): boolean {
  if (event.type !== 'notification.created') return false;
  const kind = (event.payload as { kind?: unknown } | undefined)?.kind;
  return typeof kind === 'string' && KINDS_WITH_OWN_TOAST.includes(kind);
}

const isIn = (list: readonly string[], value: unknown): value is string =>
  typeof value === 'string' && list.includes(value);

/** Whether a `notification.created` kind has its own heading. */
export function isKnownNotificationKind(kind: unknown): kind is string {
  return isIn(NOTIFICATION_KINDS, kind);
}

/** The toast heading for a `notification.created` kind. */
export function notificationHeadingKey(kind: unknown): string {
  return isKnownNotificationKind(kind)
    ? `backgroundJobs.notify.title.${kind}`
    : 'backgroundJobs.notify.title.default';
}

/**
 * The system row's label for a woken turn's source. The rest of a workflow
 * run after its request (`person_request`) reads by how the request ended.
 *
 * Args:
 *   source: The wake's source.
 *   status: The first event's status (`answered`, `expired`…).
 */
export function wakeLabelKey(source: string, status?: string): string {
  if (source === 'person_request')
    return status === 'expired'
      ? 'backgroundJobs.wake.person_request_expired'
      : 'backgroundJobs.wake.person_request';
  return isIn(WAKE_SOURCES, source)
    ? `backgroundJobs.wake.${source}`
    : 'backgroundJobs.wake.default';
}

// The model needs the job id in the event title; the user does not.
const JOB_ID_SUFFIX = /\s*\(job [0-9a-fA-F-]{8,}\)/g;

/** A title as the user reads it: `run_code finished (job 5f0c…)` gives `run_code finished`. */
export function userTitle(title: string | undefined | null): string {
  return (title ?? '').replace(JOB_ID_SUFFIX, '').replace(/\s+/g, ' ').trim();
}

/**
 * A system notification's title and body for a `notification.created`
 * payload, worded like the server's Web Push (`kinds.push_text`): a known
 * kind leads with its heading and moves the title into the body.
 */
export function notificationText(
  payload: { kind?: string; title?: string; body?: string },
  t: (key: string) => string,
): { title: string; body: string } {
  const title = userTitle(payload.title);
  const body = (payload.body ?? '').trim();
  if (!isKnownNotificationKind(payload.kind)) {
    return { title: title || t('backgroundJobs.notify.fallbackTitle'), body };
  }
  const heading = t(notificationHeadingKey(payload.kind));
  return {
    title: heading,
    body: title && body ? `${title}: ${body}` : title || body,
  };
}

/** One event that woke the agent, as a person reads it (never the model's text). */
export type WakeEvent = { label?: string; status?: string; detail?: string };

/** What woke the agent for a continuation turn (`message_metadata.wake`). */
export type WakeInfo = { source: string; count: number; events?: WakeEvent[] };

const readEvent = (entry: unknown): WakeEvent => {
  const out: WakeEvent = {};
  if (!entry || typeof entry !== 'object') return out;
  for (const key of ['label', 'status', 'detail'] as const) {
    const value = (entry as Record<string, unknown>)[key];
    if (typeof value === 'string' && value) out[key] = value;
  }
  return out;
};

const EVENT_HEADER = /^\[Background event[^\]]*\]\s*/;

/** Read `message_metadata` for a woken turn; null for an ordinary user message. */
export function wakeFromMetadata(metadata: unknown): WakeInfo | null {
  if (!metadata || typeof metadata !== 'object') return null;
  const meta = metadata as {
    wake?: { source?: unknown };
    wakes?: unknown[];
    continuation?: unknown;
  };
  if (!meta.wake && meta.continuation !== true) return null;
  const source =
    typeof meta.wake?.source === 'string' ? meta.wake.source : 'event';
  const count = Array.isArray(meta.wakes) ? Math.max(1, meta.wakes.length) : 1;
  const entries = Array.isArray(meta.wakes) ? meta.wakes : [meta.wake];
  const events = entries.map(readEvent);
  return events.some((e) => Object.keys(e).length)
    ? { source, count, events }
    : { source, count };
}

// The model-facing title of a job's wake: `code_executor.run_code finished`.
const TOOL_ACTION_TITLE = /^[\w-]+\.([\w-]+)(?:\s.*)?$/;

/**
 * A title fit for the event row: a `tool.action ...` title (older messages,
 * written for the model) becomes the action in words ("Run code").
 */
export function humanTitle(title: string): string {
  const match = TOOL_ACTION_TITLE.exec(title.trim());
  if (!match) return title;
  const words = match[1].replace(/_/g, ' ').trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/**
 * The event's one-line title from the stored prompt:
 * `[Background event - …] monitor: BTC below $50k` gives `BTC below $50k`.
 */
export function wakeTitle(prompt: string): string {
  const first = (prompt.split('\n', 1)[0] ?? '').replace(EVENT_HEADER, '');
  const colon = first.indexOf(':');
  return userTitle(colon >= 0 ? first.slice(colon + 1) : first);
}
