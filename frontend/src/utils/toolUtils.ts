import i18next from 'i18next';

import { type AccessFields, can, isOwner } from './accessUtils';

type ToolLabelSource = {
  customName?: string | null;
  displayName?: string | null;
  display_name?: string | null;
  name?: string | null;
};

const isNonEmptyString = (value: unknown): value is string =>
  typeof value === 'string' && value.trim().length > 0;

/**
 * Visuals: charts and calculators the model shows inside an answer. The one
 * built-in tool named in the reader's language; the server names the rest.
 */
export const SHOW_VISUAL = 'show_visual';

export function getToolDisplayName(tool: ToolLabelSource): string {
  if (tool.name === SHOW_VISUAL)
    return i18next.t('settings.tools.visuals.name');
  if (isNonEmptyString(tool.customName)) return tool.customName.trim();
  if (isNonEmptyString(tool.displayName)) return tool.displayName.trim();
  if (isNonEmptyString(tool.display_name)) return tool.display_name.trim();
  if (isNonEmptyString(tool.name)) return tool.name.trim();
  return '';
}

export const getToolDescription = (tool: {
  name?: string | null;
  description?: string | null;
}): string | undefined =>
  tool.name === SHOW_VISUAL
    ? i18next.t('settings.tools.visuals.description')
    : tool.description || undefined;

/**
 * Tools the server attaches to a turn by itself, never something a user turns
 * on or off: `check_job` comes with every turn that can hand calls off to a
 * background job. A server that still lists one (an operator's
 * `DEFAULT_CHAT_TOOLS`) must not make it look optional.
 */
const SERVER_ATTACHED_TOOLS = new Set(['check_job']);

export const isServerAttachedTool = (tool: { name?: string | null }): boolean =>
  SERVER_ATTACHED_TOOLS.has(tool.name ?? '');

// Chat-popup visibility rule: show defaults (so users can toggle the
// agentless chat tools on/off) plus any non-builtin user_tools row. Hide
// pure builtins (agent-only) and server-attached tools. Dual-registered
// tools like ``scheduler`` carry BOTH flags and stay visible via the
// ``default`` branch.
export const isChatToolVisible = (tool: {
  default?: boolean;
  builtin?: boolean;
  name?: string | null;
}): boolean =>
  !isServerAttachedTool(tool) && (Boolean(tool.default) || !tool.builtin);

// Classic agent picker visibility rule: hide ``workflow_only`` builtins
// (e.g. ``read_document``) so they surface only in the workflow-node picker,
// and server-attached tools. Everything else stays visible.
export const isClassicAgentToolVisible = (tool: {
  workflow_only?: boolean;
  name?: string | null;
}): boolean => !tool.workflow_only && !isServerAttachedTool(tool);

/**
 * Whether a tool is on in the caller's own agentless chats (the "In my chats"
 * switch). The server sends `in_chat` for every row: the owner's `status`, or
 * a grantee's personal preference. Older payloads only carry `status`.
 */
export const toolInChat = (tool: {
  status?: boolean;
  in_chat?: boolean;
}): boolean => Boolean(tool.in_chat ?? tool.status);

/**
 * Whether the caller may add a tool to their own agents and chats: always
 * for their own tools, and for a shared one only with `use_in_own`.
 */
export const canAddToolToOwn = (tool: AccessFields): boolean =>
  isOwner(tool) || can(tool, 'use_in_own');

/** Mirrors holds_owner_rights. A personal share can also have ownership "team". */
export const canFixToolValues = (tool: AccessFields): boolean =>
  isOwner(tool) ||
  ((tool.origin === 'team' || tool.workspace?.kind === 'team') &&
    can(tool, 'edit_credentials'));

/**
 * A team-shared MCP server that signs in with OAuth. Its connection (URL,
 * auth, sign-in) is the owner's alone, since the tokens are the owner's
 * account; the backend refuses any change from anyone else.
 */
export const isSharedOAuthMcp = (
  tool: AccessFields & { name?: string; config?: unknown },
): boolean =>
  tool.name === 'mcp_tool' &&
  !isOwner(tool) &&
  (tool.config as { auth_type?: string } | undefined)?.auth_type === 'oauth';

// Composer Tools picker: the chat-popup rule, minus shared tools the caller
// can't turn on for their own chats.
export const isChatPickerToolVisible = (
  tool: AccessFields & {
    default?: boolean;
    builtin?: boolean;
    name?: string | null;
  },
): boolean => isChatToolVisible(tool) && canAddToolToOwn(tool);

// Classic agent picker: the classic rule, minus shared tools the caller
// can't add to their own agents (`use_in_own` off).
export const isAgentPickerToolVisible = (
  tool: AccessFields & { workflow_only?: boolean; name?: string | null },
): boolean => isClassicAgentToolVisible(tool) && canAddToolToOwn(tool);

// Workflow agent-node picker: like the classic one but `workflow_only`
// builtins (e.g. ``read_document``) stay, since they belong here. A step's
// output is data for the next step, so it has no visuals.
export const isWorkflowNodeToolVisible = (
  tool: AccessFields & { name?: string | null; workflow_only?: boolean },
): boolean =>
  !isServerAttachedTool(tool) &&
  tool.name !== SHOW_VISUAL &&
  canAddToolToOwn(tool);
