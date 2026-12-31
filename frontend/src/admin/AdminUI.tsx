import type { VariantProps } from 'class-variance-authority';

import { EmptyState } from '@/components/ui/empty-state';
import type { badgeVariants } from '../components/ui/badge';
import {
  EMPTY_VALUE,
  formatDateOnly,
  formatRelative,
  formatTimestamp,
} from '../utils/dateTimeUtils';

/** A failed admin fetch: a red message with a Retry that re-runs the fetch. */
export function LoadError({
  message = 'Failed to load.',
  onRetry,
}: {
  message?: string;
  onRetry: () => void;
}) {
  return (
    <EmptyState
      tone="destructive"
      size="sm"
      illustration="none"
      title={message}
      onRetry={onRetry}
    />
  );
}

/** The email on file, or null when there is none. */
function emailOf(email?: string | null): string | null {
  return email?.trim() || null;
}

/** How a confirm or a dialog title names a user: the email, else the id. */
export function userName(userId: string, email?: string | null): string {
  return emailOf(email) ?? userId;
}

/**
 * A user in an admin table: the label (the server's name for the account:
 * the email, or "Team <name>" for a team's own account), else the email on
 * file, over the full user id; or the id alone. Admins filter and set
 * quotas by the id, so it is never cut.
 */
export function UserIdentity({
  userId,
  email,
  label,
}: {
  userId: string;
  email?: string | null;
  label?: string | null;
}) {
  const mail = emailOf(label) ?? emailOf(email);
  if (!mail) {
    return <span className="font-mono text-xs wrap-anywhere">{userId}</span>;
  }
  return (
    <span className="flex min-w-0 flex-col">
      <span className="wrap-anywhere">{mail}</span>
      <span className="text-muted-foreground font-mono text-xs wrap-anywhere">
        {userId}
      </span>
    </span>
  );
}

// Audit-feed pills render as Badge; these helpers pick its variant.
type Tone = NonNullable<VariantProps<typeof badgeVariants>['variant']>;

/** Date and time, or the em dash: the app's shared `formatTimestamp`. */
export const fmtDate = formatTimestamp;

export function fmtDateShort(value?: string | null): string {
  return value ? formatDateOnly(value) : EMPTY_VALUE;
}

/** "3 minutes ago" in the UI language; `never` when there is no value. */
export function fmtRelative(value?: string | null): string {
  if (!value) return 'never';
  return formatRelative(value) ?? String(value);
}

export function fmtNumber(n?: number | null): string {
  return new Intl.NumberFormat().format(n ?? 0);
}

/**
 * USD, with enough precision that a fraction of a cent is not rendered as $0.
 * An instance on a cheap model can run whole days under a dollar, and "$0"
 * next to a cost quota reads as "nothing is being counted".
 */
export function fmtUsd(n?: number | null): string {
  const value = n ?? 0;
  const digits = value !== 0 && Math.abs(value) < 0.01 ? 4 : 2;
  return new Intl.NumberFormat(undefined, {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: digits,
  }).format(value);
}

/** Milliseconds as ms or s, or an em dash when nothing was measured. */
export function fmtMs(n?: number | null): string {
  if (n === null || n === undefined) return EMPTY_VALUE;
  return n < 1000 ? `${Math.round(n)}ms` : `${(n / 1000).toFixed(1)}s`;
}

// Humanized event labels + semantic color tier, shared by the activity feed
// and the user-detail modal so the same event reads identically everywhere.
// Unknown names fall back to a title-cased form of the name itself, so an
// event added by a newer release is still legible here.
const EVENT_LABELS: Record<string, string> = {
  oidc_login: 'Login',
  oidc_login_denied: 'Login denied',
  oidc_refresh: 'Token refresh',
  backchannel_logout: 'Logout (SSO)',
  role_granted: 'Admin granted',
  role_revoked: 'Admin revoked',
  admin_user_deactivated: 'Deactivated',
  admin_user_activated: 'Activated',
  admin_sessions_revoked: 'Sessions revoked',
  scim_created: 'Provisioned',
  scim_deactivated: 'Deactivated (SCIM)',
  scim_reactivated: 'Activated (SCIM)',
  quota_policy_set: 'Quota set',
  quota_policy_deleted: 'Quota removed',
  connector_policy_set: 'Connector policy changed',
  source_defaults_set: 'Source defaults changed',
  agent_defaults_set: 'Agent defaults changed',
  model_defaults_set: 'Model defaults changed',
  visuals_set: 'Visuals changed',
  guardrails_settings_set: 'Guardrails changed',
  pat_created: 'Token created',
  pat_revoked: 'Token revoked',
  pat_regenerated: 'Token regenerated',
  'team.create': 'Team created',
  'team.delete': 'Team deleted',
  'team.member_add': 'Member added',
  // Older rows; the event is `team.member_role_changed` now.
  'team.member_role': 'Member role changed',
  'team.member_role_changed': 'Member role changed',
  'team.member_remove': 'Member removed',
  'team.share': 'Resource shared',
  'team.unshare': 'Resource unshared',
  'team.transfer_owner': 'Ownership transferred',
  'team.item_moved_in': 'Item moved into team',
  'team.item_moved_out': 'Item moved out of team',
  'team.folder_moved_in': 'Folder moved into team',
  'team.folder_moved_out': 'Folder moved out of team',
  'team.schedule_taken_over': 'Schedule taken over',
  'team.outside_access_taken_over': 'Outside access taken over',
  'team.chats_exported': 'Team chats exported',
  'team.outside_policy_changed': 'Outside policy changed',
  'team.item_shared_with_team': 'Item shared with another team',
  'team.item_unshared_from_team': 'Item unshared from another team',
  'team.connection_added': 'Team account connected',
  'team.connection_reconnected': 'Team account reconnected',
  'team.connection_disconnected': 'Team account disconnected',
  'team.connection_removed': 'Team account removed',
  'team.model_added': 'Team model added',
  'team.model_updated': 'Team model changed',
  'team.model_removed': 'Team model removed',
  'source.created': 'Source created',
  'source.deleted': 'Source deleted',
  'source.reingested': 'Source reingested',
  'source.updated': 'Source renamed or described',
  'source.wiki_page_created': 'Wiki page created',
  'source.wiki_page_edited': 'Wiki page edited',
  'source.wiki_page_renamed': 'Wiki page renamed',
  'source.wiki_page_deleted': 'Wiki page deleted',
  'source.wiki_page_restored': 'Wiki page restored',
  'agent.created': 'Agent created',
  'agent.updated': 'Agent updated',
  'agent.deleted': 'Agent deleted',
  'agent.key_regenerated': 'Agent key rotated',
  'agent.webhook_regenerated': 'Agent webhook URL reset',
  'agent.webhook_turned_off': 'Agent webhook turned off',
  'prompt.created': 'Prompt created',
  'prompt.updated': 'Prompt updated',
  'prompt.deleted': 'Prompt deleted',
  'conversation.deleted': 'Conversation deleted',
  'conversation.deleted_all': 'All conversations deleted',
  'device.run_command': 'Device command',
  'tool_call.approved': 'Tool call approved',
  'tool_call.denied': 'Tool call denied',
  'tool.action_permission_changed': 'Tool permission changed',
  'tool.created': 'Tool added',
  'tool.updated': 'Tool updated',
  'tool.config_changed': 'Tool settings changed',
  'tool.actions_changed': 'Tool actions changed',
  // Read as "switched on" or "switched off" when the row's detail says which.
  'tool.status_changed': 'Tool switched on or off',
  'tool.deleted': 'Tool deleted',
  'request.created': 'Request made',
  'request.answered': 'Request answered',
  'request.expired': 'Request expired',
  'request.cancelled': 'Request cancelled',
  'guardrail.input': 'Guardrail (input)',
  'guardrail.retrieval': 'Guardrail (retrieval)',
  'guardrail.tool_result': 'Guardrail (tool result)',
  'guardrail.output': 'Guardrail (output)',
  'guardrail.attachment': 'Guardrail (attachment)',
};

/**
 * How an audit event reads. A team model added by copying a person's own
 * (`detail.copied`) says so, and a tool switch says which way it went
 * (`detail.status`).
 *
 * Args:
 *   event: The event name.
 *   detail: The row's metadata, when the caller has it.
 *
 * Returns:
 *   The label.
 */
export function eventLabel(
  event: string,
  detail?: Record<string, unknown> | null,
): string {
  if (event === 'team.model_added' && detail?.copied === true)
    return 'Team model copied from Personal';
  if (event === 'tool.status_changed' && typeof detail?.status === 'boolean')
    return detail.status ? 'Tool switched on' : 'Tool switched off';
  const known = EVENT_LABELS[event];
  if (known) return known;
  // "source.reingested" -> "Source reingested"
  return event.replace(/[._]/g, ' ').replace(/^\w/, (c) => c.toUpperCase());
}

// Events that describe something being taken away or refused.
const DANGER_EVENTS = new Set([
  'oidc_login_denied',
  'admin_user_deactivated',
  'scim_deactivated',
  'source.deleted',
  'agent.deleted',
  'prompt.deleted',
  'tool.deleted',
  'conversation.deleted',
  'conversation.deleted_all',
  'team.delete',
]);

const WARNING_EVENTS = new Set([
  'role_revoked',
  'admin_sessions_revoked',
  'pat_revoked',
  'agent.key_regenerated',
  'agent.webhook_regenerated',
  'agent.webhook_turned_off',
  'quota_policy_deleted',
  'team.member_remove',
  'team.unshare',
  'team.item_unshared_from_team',
  'team.connection_disconnected',
  'team.connection_removed',
  'team.model_removed',
]);

export function eventTone(event: string): Tone {
  if (DANGER_EVENTS.has(event)) return 'destructive';
  if (event === 'role_granted') return 'default';
  if (WARNING_EVENTS.has(event)) return 'warning';
  return 'neutral';
}

// Category facet colors. Mirrors docsgpt/audit_events.py.
const CATEGORY_TONES: Record<string, Tone> = {
  identity: 'outline',
  access: 'default',
  config: 'warning',
  data: 'success',
  device: 'warning',
  safety: 'destructive',
  other: 'neutral',
};

export function categoryTone(category: string): Tone {
  return CATEGORY_TONES[category] ?? 'neutral';
}

// Device answers and guardrail triggers are event categories.
// Activity renders Not evaluated separately as a failure status.
// A device command reads dispatched until the device answers (old rows, or a
// device that never did), so it must not look like an approval.
const OUTCOME_TONES: Record<string, Tone> = {
  triggered: 'destructive',
  accepted: 'success',
  denied: 'destructive',
  auto_approved: 'info',
  dispatched: 'neutral',
};

export function outcomeTone(outcome: string): Tone {
  return OUTCOME_TONES[outcome] ?? 'neutral';
}

const OUTCOME_LABELS: Record<string, string> = {
  triggered: 'Triggered',
  not_evaluated: 'Not evaluated',
  dispatched: 'Dispatched',
  accepted: 'Approved',
  denied: 'Denied',
  auto_approved: 'Auto-approved',
};

export function outcomeLabel(outcome: string): string {
  return (
    OUTCOME_LABELS[outcome] ??
    outcome.replace(/[._]/g, ' ').replace(/^\w/, (c) => c.toUpperCase())
  );
}

// 127.0.0.1 / ::1 are noise in dev — collapse to a muted "local" chip so real
// external IPs stand out in the audit feed.
export function isLoopback(ip?: string | null): boolean {
  return ip === '127.0.0.1' || ip === '::1' || ip === 'localhost';
}
