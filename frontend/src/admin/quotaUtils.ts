// Pure helpers behind the quota editor and usage bars.

export type BudgetMode = 'inherit' | 'limit' | 'unlimited';

export type QuotaPolicy = {
  scope: 'instance' | 'team' | 'user';
  subject_id: string | null;
  bucket: string;
  token_limit: number | null;
  token_unlimited: boolean;
  cost_limit_usd: number | null;
  cost_unlimited: boolean;
  enabled: boolean;
  note?: string | null;
  updated_by?: string | null;
  updated_at?: string | null;
};

/** The traffic a policy covers; ``all`` counts every request. */
export type QuotaBucket = 'all' | 'direct' | 'agent';

export const QUOTA_BUCKETS: { value: QuotaBucket; label: string }[] = [
  { value: 'all', label: 'All traffic' },
  { value: 'direct', label: 'Direct traffic' },
  { value: 'agent', label: 'Agent traffic' },
];

/** How the buckets combine, as the server checks them (``QuotaService.check``). */
export const BUCKET_COMBINE_HINT =
  'Every request counts toward All traffic and toward its own bucket: Direct is usage without an agent (such as chat and graph extraction) and all OCR, even OCR during an agent run; Agent is the rest of what runs through an agent, so an Agent limit does not count OCR. A request must fit both, but OCR is checked against the run that sends it: Agent and All when an agent run sends it inline, otherwise Direct and All.';

export const bucketLabel = (bucket: QuotaBucket): string =>
  QUOTA_BUCKETS.find((b) => b.value === bucket)?.label ?? bucket;

export type Budget = {
  limit: number | null;
  used: number;
  source?: string | null;
  source_id?: string | null;
};

export type BucketStatus = {
  bucket: string;
  tokens: Budget;
  cost: Budget;
  resets_at: string;
};

export type QuotaForm = {
  tokenMode: BudgetMode;
  tokenLimit: string;
  costMode: BudgetMode;
  costLimit: string;
  note: string;
};

/** Decimal places a USD amount is stored to: a call's cost, and a cost limit. */
export const COST_DECIMALS = 8;

/**
 * A cost limit as it would be typed: `0.00000001`, where `String` gives
 * `1e-8`.
 */
function plainAmount(value: number): string {
  const fixed = value.toFixed(COST_DECIMALS);
  return fixed.replace(/\.?0+$/, '');
}

/**
 * Fraction digits for a USD amount: two, or all that are stored for an
 * amount under a cent, which two would show as $0.00.
 */
export function usdFractionDigits(value?: number | null): number {
  const amount = Math.abs(value ?? 0);
  return amount > 0 && amount < 0.01 ? COST_DECIMALS : 2;
}

const mode = (limit: number | null, unlimited: boolean): BudgetMode => {
  if (unlimited) return 'unlimited';
  return limit === null || limit === undefined ? 'inherit' : 'limit';
};

export function policyToForm(policy?: QuotaPolicy | null): QuotaForm {
  return {
    tokenMode: policy
      ? mode(policy.token_limit, policy.token_unlimited)
      : 'inherit',
    tokenLimit: policy?.token_limit != null ? String(policy.token_limit) : '',
    costMode: policy
      ? mode(policy.cost_limit_usd, policy.cost_unlimited)
      : 'inherit',
    costLimit:
      policy?.cost_limit_usd != null ? plainAmount(policy.cost_limit_usd) : '',
    note: policy?.note ?? '',
  };
}

export type FormResult =
  { ok: true; policy: Record<string, unknown> } | { ok: false; error: string };

// An empty form (both budgets inherited) is not a policy: the caller deletes instead.
export function isEmptyForm(form: QuotaForm): boolean {
  return form.tokenMode === 'inherit' && form.costMode === 'inherit';
}

// ``existing`` carries the stored ``enabled`` flag through an edit: the form has
// no control for it, and a body without it would switch the policy back on.
export function formToPolicy(
  form: QuotaForm,
  existing?: QuotaPolicy | null,
  bucket: QuotaBucket = 'all',
): FormResult {
  const policy: Record<string, unknown> = {
    bucket,
    enabled: existing?.enabled ?? true,
    token_limit: null,
    token_unlimited: form.tokenMode === 'unlimited',
    cost_limit_usd: null,
    cost_unlimited: form.costMode === 'unlimited',
    note: form.note.trim() || null,
  };
  if (form.tokenMode === 'limit') {
    const raw = form.tokenLimit.trim();
    if (!/^\d+$/.test(raw))
      return { ok: false, error: 'Token limit must be a whole number.' };
    const tokens = Number(raw);
    if (!Number.isSafeInteger(tokens))
      return { ok: false, error: 'Token limit is too large.' };
    policy.token_limit = tokens;
  }
  if (form.costMode === 'limit') {
    const raw = form.costLimit.trim();
    const cost = Number(raw);
    if (raw === '' || !Number.isFinite(cost) || cost < 0)
      return { ok: false, error: 'Cost limit must be a number, 0 or more.' };
    policy.cost_limit_usd = cost;
  }
  return { ok: true, policy };
}

export function usagePercent(used: number, limit: number | null): number {
  if (limit === null || limit === undefined) return 0;
  if (limit <= 0) return 100;
  return Math.min(100, Math.max(0, (used / limit) * 100));
}

export function fmtUsd(value?: number | null): string {
  return new Intl.NumberFormat(undefined, {
    style: 'currency',
    currency: 'USD',
    maximumFractionDigits: Math.max(
      usdFractionDigits(value),
      value != null && value < 1 ? 4 : 2,
    ),
  }).format(value ?? 0);
}

export function describeBudget(
  limit: number | null,
  unlimited: boolean,
  kind: 'tokens' | 'cost',
): string {
  if (unlimited) return 'Unlimited';
  if (limit === null || limit === undefined) return '—';
  return kind === 'cost'
    ? fmtUsd(limit)
    : `${new Intl.NumberFormat().format(limit)} tokens`;
}

export function sourceLabel(budget: Budget, teamName?: string): string {
  if (!budget.source) return 'No limit set';
  if (budget.source === 'user') return 'User override';
  if (budget.source === 'team')
    return teamName ? `Team: ${teamName}` : 'Team allowance';
  if (budget.source === 'instance') return 'Instance default';
  return 'Plan default';
}
