import { ACTIONS } from '@/components/ui/actions';
import { ModalActions } from '@/components/ui/modal';
import { useEffect, useState } from 'react';
import { useSelector } from 'react-redux';

import adminService, { type QuotaScope } from '../api/services/adminService';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Input } from '../components/ui/input';
import { Progress } from '../components/ui/progress';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import ConfirmationModal from '../modals/ConfirmationModal';
import { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import { fmtNumber } from './AdminUI';
import {
  BUCKET_COMBINE_HINT,
  QUOTA_BUCKETS,
  fmtUsd,
  formToPolicy,
  isEmptyForm,
  policyToForm,
  usagePercent,
  type Budget,
  type BudgetMode,
  type QuotaBucket,
  type QuotaForm,
  type QuotaPolicy,
} from './quotaUtils';

const MODES: { value: BudgetMode; label: string }[] = [
  { value: 'inherit', label: 'Not set here' },
  { value: 'limit', label: 'Limit' },
  { value: 'unlimited', label: 'Unlimited' },
];

export function UsageBar({
  label,
  budget,
  kind,
  caption,
}: {
  label: string;
  budget: Budget;
  kind: 'tokens' | 'cost';
  caption?: string;
}) {
  const fmt = (n: number) => (kind === 'cost' ? fmtUsd(n) : fmtNumber(n));
  const percent = usagePercent(budget.used, budget.limit);
  const tone =
    percent >= 100 ? 'destructive' : percent >= 80 ? 'warning' : 'default';
  return (
    <div>
      <div className="flex items-baseline justify-between gap-3 text-sm">
        <span className="text-muted-foreground">{label}</span>
        <span className="tabular-nums">
          {fmt(budget.used)}
          {budget.limit === null ? ' · no limit' : ` of ${fmt(budget.limit)}`}
        </span>
      </div>
      {budget.limit !== null ? (
        <Progress
          className="mt-1"
          size="sm"
          variant={tone}
          value={percent}
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(percent)}
        />
      ) : null}
      {caption ? (
        <p className="text-muted-foreground mt-1 text-xs">{caption}</p>
      ) : null}
    </div>
  );
}

/**
 * Picks the quota bucket (All, Direct or Agent traffic) a view shows and
 * edits, with the line on how the buckets combine under it.
 *
 * Args:
 *   value: The picked bucket.
 *   onChange: Called with the newly picked bucket.
 *   fill: Span the row, for a picker that is a form field (the user's modal).
 *   counts: The number of stored policies per bucket, shown on each item.
 *   disabled: Hold the picked bucket, while a write to it is pending.
 */
export function BucketPicker({
  value,
  onChange,
  fill = false,
  counts,
  disabled = false,
}: {
  value: QuotaBucket;
  onChange: (bucket: QuotaBucket) => void;
  fill?: boolean;
  counts?: Partial<Record<QuotaBucket, number>>;
  disabled?: boolean;
}) {
  return (
    <div className="flex flex-col gap-2">
      <ToggleGroup
        type="single"
        fill={fill}
        value={value}
        onValueChange={(next) => next && onChange(next as QuotaBucket)}
        disabled={disabled}
        aria-label="Quota bucket"
      >
        {QUOTA_BUCKETS.map((bucket) => (
          <ToggleGroupItem
            key={bucket.value}
            value={bucket.value}
            count={counts?.[bucket.value]}
          >
            {bucket.label}
          </ToggleGroupItem>
        ))}
      </ToggleGroup>
      <p className="text-muted-foreground text-xs">{BUCKET_COMBINE_HINT}</p>
    </div>
  );
}

function BudgetField({
  label,
  hint,
  mode,
  value,
  step,
  onMode,
  onValue,
}: {
  label: string;
  hint: string;
  mode: BudgetMode;
  value: string;
  step: string;
  onMode: (mode: BudgetMode) => void;
  onValue: (value: string) => void;
}) {
  return (
    <div>
      <p className="text-foreground text-sm font-medium">{label}</p>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <Select value={mode} onValueChange={(v) => onMode(v as BudgetMode)}>
          <SelectTrigger className="w-40" aria-label={`${label} mode`}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {MODES.map((m) => (
              <SelectItem key={m.value} value={m.value}>
                {m.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {mode === 'limit' ? (
          <Input
            type="number"
            min="0"
            step={step}
            inputMode="decimal"
            value={value}
            aria-label={label}
            placeholder={hint}
            onChange={(e) => onValue(e.target.value)}
            className="min-w-24 flex-1"
          />
        ) : null}
      </div>
    </div>
  );
}

/**
 * Edits the policy of one subject in one bucket (``all`` unless given).
 * Saving a form with neither budget set removes the policy, since a policy
 * without an opinion is not stored. A change of bucket or subject loads its
 * stored policy. Callers can check `dirty` before switching.
 */
export default function useQuotaEditor({
  open,
  onCancel,
  scope,
  subjectId,
  bucket = 'all',
  policy,
  inheritHint,
  onSaved,
}: {
  open: boolean;
  onCancel: () => void;
  scope: QuotaScope;
  subjectId: string | null;
  bucket?: QuotaBucket;
  policy: QuotaPolicy | null;
  inheritHint: string;
  onSaved: () => void;
}) {
  const token = useSelector(selectToken);
  const [form, setForm] = useState<QuotaForm>(() => policyToForm(policy));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmState, setConfirmState] = useState<ActiveState>('INACTIVE');

  useEffect(() => {
    setForm(policyToForm(policy));
    setError(null);
    setConfirmState('INACTIVE');
  }, [open, policy, scope, subjectId, bucket]);

  const patch = (fields: Partial<QuotaForm>) =>
    setForm((prev) => ({ ...prev, ...fields }));

  const submit = async (request: () => Promise<Response>) => {
    setBusy(true);
    setError(null);
    try {
      const res = await request();
      const json = await res.json().catch(() => ({}));
      if (res.ok && json.success !== false) onSaved();
      else setError(json.message || 'Could not save the quota.');
    } catch {
      setError('Could not save the quota.');
    } finally {
      setBusy(false);
    }
  };

  // The confirm waits on this promise. `submit` settles it either way and
  // turns a failure into the inline Alert, so the dialog closes and shows it.
  const remove = () =>
    submit(() => adminService.deleteQuota(scope, subjectId, bucket, token));

  const save = () => {
    if (isEmptyForm(form)) {
      if (policy) setConfirmState('ACTIVE');
      return;
    }
    const result = formToPolicy(form, policy, bucket);
    if (!result.ok) {
      setError(result.error);
      return;
    }
    submit(() => adminService.setQuota(scope, subjectId, result.policy, token));
  };

  const footer = (
    <ModalActions
      cancelLabel="Cancel"
      onCancel={onCancel}
      cancelProps={{ disabled: busy }}
      submitLabel="Save"
      onSubmit={save}
      pending={busy}
      disabled={isEmptyForm(form) && !policy}
      extra={
        policy
          ? {
              kind: 'action',
              label: 'Remove',
              destructive: true,
              icon: ACTIONS.remove.icon,
              disabled: busy,
              onClick: () => setConfirmState('ACTIVE'),
            }
          : undefined
      }
    />
  );
  const body = (
    <div className="flex flex-col gap-4">
      <p className="text-muted-foreground text-xs">{inheritHint}</p>
      {policy && !policy.enabled ? (
        <Alert variant="warning">
          <AlertDescription>
            This policy is disabled and is not enforced. Saving keeps it
            disabled.
          </AlertDescription>
        </Alert>
      ) : null}
      <BudgetField
        label="Tokens"
        hint="e.g. 2000000"
        step="1"
        mode={form.tokenMode}
        value={form.tokenLimit}
        onMode={(tokenMode) => patch({ tokenMode })}
        onValue={(tokenLimit) => patch({ tokenLimit })}
      />
      <BudgetField
        label="Cost (USD)"
        hint="e.g. 25"
        step="any"
        mode={form.costMode}
        value={form.costLimit}
        onMode={(costMode) => patch({ costMode })}
        onValue={(costLimit) => patch({ costLimit })}
      />
      <div>
        <p className="text-foreground text-sm font-medium">Note</p>
        <Input
          value={form.note}
          maxLength={500}
          aria-label="Note"
          placeholder="Optional, visible to admins only"
          onChange={(e) => patch({ note: e.target.value })}
          className="mt-1"
        />
      </div>
      {error ? (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      ) : null}
      <ConfirmationModal
        message="Remove this quota?"
        description="Every budget set here goes back to “Not set here”. You can set them again at any time."
        modalState={confirmState}
        setModalState={setConfirmState}
        submitLabel="Remove"
        variant="destructive"
        handleSubmit={remove}
      />
    </div>
  );
  const dirty = JSON.stringify(form) !== JSON.stringify(policyToForm(policy));
  return { body, footer, busy, dirty };
}
