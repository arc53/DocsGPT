import type { AskMode, AskPersonWait } from './types/workflow';
import {
  ASK_MODES,
  type AskPersonWorkspace,
  DEFAULT_WAIT,
  WAIT_OPTIONS,
} from './workflow/askPersonConfig';

/** Most people the setting may name (`guardrails.config.MAX_UNATTENDED_PEOPLE`). */
export const MAX_UNATTENDED_PEOPLE = 50;

/** Why the setting can't be saved, as an `errors.*` key of the row. */
export type UnattendedApprovalsProblem = 'noPeople' | 'tooManyPeople';

/**
 * Who a run with nobody in the chat asks to approve a tool call: whoever set
 * the schedule (else the team's Admins), the team's Admins, or named people.
 */
export type UnattendedAskMode = AskMode;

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
 * What keeps the setting from saving, as the server checks it
 * (`unattended_approvals.scope_errors` and the setting's model): Specific
 * people naming nobody, or more than {@link MAX_UNATTENDED_PEOPLE}. Only
 * while the form shows the choice: an agent type the setting does not apply
 * to, and Personal (its owner is asked), are not checked.
 *
 * Args:
 *   raw: `config.unattended_approvals` as the form holds it.
 *   agentType: The agent's type.
 *   workspace: Where the agent lives.
 */
export function unattendedApprovalsProblem(
  raw: unknown,
  agentType: string | null | undefined,
  workspace: AskPersonWorkspace,
): UnattendedApprovalsProblem | null {
  if (!offersUnattendedApprovals(agentType) || workspace.personal) return null;
  const setting = normalizeUnattendedApprovals(raw);
  if (setting.mode !== 'ask' || setting.ask.mode !== 'people') return null;
  if (setting.ask.people.length === 0) return 'noPeople';
  if (setting.ask.people.length > MAX_UNATTENDED_PEOPLE) return 'tooManyPeople';
  return null;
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
      mode: ASK_MODES.includes(ask.mode as UnattendedAskMode)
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

/**
 * The agent config a save sends. In Personal the setting asks the agent's
 * owner, the only choice the backend takes there (`scope_errors`): a setting
 * left asking roles or people (an agent imported or moved from a team) would
 * otherwise refuse every save, with its choice hidden in Personal. And unless
 * the setting asks named people (asking, Specific people, an agent type it
 * applies to, a team), the people the form still holds are dropped: hidden,
 * they would still be checked, and more than {@link MAX_UNATTENDED_PEOPLE}
 * refuses the save. The node's twin is `askPersonConfigToSave`.
 *
 * Args:
 *   config: The agent config as the form holds it.
 *   agentType: The agent's type.
 *   workspace: Where the agent lives.
 *
 * Returns:
 *   The config, its `unattended_approvals.ask.mode` `starter` in Personal and
 *   its `ask.people` empty unless they are asked; the same object when
 *   nothing changes.
 */
export function unattendedApprovalsConfigToSave<
  T extends { unattended_approvals?: UnattendedApprovals | null },
>(
  config: T,
  agentType: string | null | undefined,
  workspace: AskPersonWorkspace,
): T {
  const setting = config.unattended_approvals;
  if (!setting?.ask) return config;
  const asksPeople =
    !workspace.personal &&
    offersUnattendedApprovals(agentType) &&
    setting.mode === 'ask' &&
    setting.ask.mode === 'people';
  const mode = workspace.personal ? 'starter' : setting.ask.mode;
  const forget = !asksPeople && (setting.ask.people?.length ?? 0) > 0;
  if (mode === setting.ask.mode && !forget) return config;
  return {
    ...config,
    unattended_approvals: {
      ...setting,
      ask: { ...setting.ask, mode, ...(forget ? { people: [] } : {}) },
    },
  };
}
