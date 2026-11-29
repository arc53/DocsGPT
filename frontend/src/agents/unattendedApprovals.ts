import type { AskPersonWait } from './types/workflow';
import { DEFAULT_WAIT, WAIT_OPTIONS } from './workflow/askPersonConfig';

/**
 * Who a run with nobody in the chat asks to approve a tool call: whoever set
 * the schedule (else the team's Admins), the team's Admins, or named people.
 */
export type UnattendedAskMode = 'starter' | 'roles' | 'people';

/**
 * `config.unattended_approvals`: what a scheduled, webhook or API run does at
 * a tool call that needs approval. Absent (or `deny`) refuses it, as before;
 * `ask` makes a request in Activity and the run waits up to `wait`.
 */
export type UnattendedApprovals = {
  mode: 'deny' | 'ask';
  ask: { mode: UnattendedAskMode; role: 'admin'; people: string[] };
  wait: AskPersonWait;
};

export const UNATTENDED_ASK_MODES: UnattendedAskMode[] = [
  'starter',
  'roles',
  'people',
];

/** Agent types whose run can stop at a tool call and go on later; the others keep denying. */
const ASKING_AGENT_TYPES = new Set(['', 'classic', 'react', 'agentic']);

/**
 * Whether the setting applies to an agent of this type.
 *
 * Args:
 *   agentType: The agent's type; empty is classic.
 */
export function offersUnattendedApprovals(
  agentType: string | null | undefined,
): boolean {
  return ASKING_AGENT_TYPES.has((agentType ?? '').trim().toLowerCase());
}

/**
 * The stored setting read into the shape the form edits: deny when absent,
 * unknown values replaced by the defaults.
 *
 * Args:
 *   raw: `config.unattended_approvals` as the API returned it.
 */
export function normalizeUnattendedApprovals(
  raw: unknown,
): UnattendedApprovals {
  const data = (raw && typeof raw === 'object' ? raw : {}) as Record<
    string,
    unknown
  >;
  const ask = (
    data.ask && typeof data.ask === 'object' ? data.ask : {}
  ) as Record<string, unknown>;
  return {
    mode: data.mode === 'ask' ? 'ask' : 'deny',
    ask: {
      mode: UNATTENDED_ASK_MODES.includes(ask.mode as UnattendedAskMode)
        ? (ask.mode as UnattendedAskMode)
        : 'starter',
      role: 'admin',
      people: Array.isArray(ask.people) ? ask.people.map(String) : [],
    },
    wait: WAIT_OPTIONS.includes(data.wait as AskPersonWait)
      ? (data.wait as AskPersonWait)
      : DEFAULT_WAIT,
  };
}
