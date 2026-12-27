import { describe, expect, it } from 'vitest';

import {
  describeBudget,
  fmtUsd,
  formToPolicy,
  isEmptyForm,
  policyToForm,
  sourceLabel,
  usagePercent,
  type QuotaPolicy,
} from './quotaUtils';

const policy = (fields: Partial<QuotaPolicy>): QuotaPolicy => ({
  scope: 'user',
  subject_id: 'u1',
  bucket: 'all',
  token_limit: null,
  token_unlimited: false,
  cost_limit_usd: null,
  cost_unlimited: false,
  enabled: true,
  ...fields,
});

describe('policyToForm', () => {
  it('starts a missing policy as inherit', () => {
    const form = policyToForm(null);
    expect(form.tokenMode).toBe('inherit');
    expect(form.costMode).toBe('inherit');
    expect(isEmptyForm(form)).toBe(true);
  });

  it('keeps zero as a limit, not as inherit', () => {
    const form = policyToForm(policy({ token_limit: 0, cost_unlimited: true }));
    expect(form.tokenMode).toBe('limit');
    expect(form.tokenLimit).toBe('0');
    expect(form.costMode).toBe('unlimited');
  });

  // String(1e-8) is "1e-8"; the field shows the amount as it would be typed.
  it.each([
    [0.00005, '0.00005'],
    [0.00003, '0.00003'],
    [0.00000001, '0.00000001'],
    [0.0000003, '0.0000003'],
    [1234567.12345678, '1234567.12345678'],
    [2.5, '2.5'],
    [25, '25'],
    [0, '0'],
  ])('writes a cost limit of %f in full', (limit, shown) => {
    expect(policyToForm(policy({ cost_limit_usd: limit })).costLimit).toBe(
      shown,
    );
  });
});

describe('formToPolicy', () => {
  const base = policyToForm(null);

  it('round-trips limits and trims the note', () => {
    const result = formToPolicy({
      ...base,
      tokenMode: 'limit',
      tokenLimit: ' 5000 ',
      costMode: 'limit',
      costLimit: '2.5',
      note: '  trial  ',
    });
    expect(result).toEqual({
      ok: true,
      policy: {
        bucket: 'all',
        enabled: true,
        token_limit: 5000,
        token_unlimited: false,
        cost_limit_usd: 2.5,
        cost_unlimited: false,
        note: 'trial',
      },
    });
  });

  it.each([
    ['0.00005', 0.00005],
    ['0.00003', 0.00003],
    ['0.00000001', 0.00000001],
    ['1e-8', 0.00000001],
  ])('sends a cost limit of %s as typed', (costLimit, sent) => {
    const result = formToPolicy({ ...base, costMode: 'limit', costLimit });
    expect(result.ok && result.policy.cost_limit_usd).toBe(sent);
  });

  it('keeps a disabled policy disabled', () => {
    const form = { ...base, tokenMode: 'limit' as const, tokenLimit: '10' };
    const stored = policy({ enabled: false });
    const result = formToPolicy(form, stored);
    expect(result.ok && result.policy.enabled).toBe(false);
  });

  it('writes the bucket it is given, all when none', () => {
    const form = { ...base, tokenMode: 'limit' as const, tokenLimit: '10' };
    const direct = formToPolicy(form, null, 'direct');
    const agent = formToPolicy(form, null, 'agent');
    expect(direct.ok && direct.policy.bucket).toBe('direct');
    expect(agent.ok && agent.policy.bucket).toBe('agent');
    expect(formToPolicy(form).ok && formToPolicy(form)).toMatchObject({
      policy: { bucket: 'all' },
    });
  });

  it('sends unlimited without a limit', () => {
    const result = formToPolicy({
      ...base,
      tokenMode: 'unlimited',
      tokenLimit: '99',
    });
    expect(result.ok && result.policy.token_limit).toBeNull();
    expect(result.ok && result.policy.token_unlimited).toBe(true);
  });

  it.each(['', '1.5', '-1', 'abc', '1e3'])(
    'rejects token limit %j',
    (tokenLimit) => {
      expect(formToPolicy({ ...base, tokenMode: 'limit', tokenLimit }).ok).toBe(
        false,
      );
    },
  );

  it.each(['', '-0.01', 'abc', 'Infinity'])(
    'rejects cost limit %j',
    (costLimit) => {
      expect(formToPolicy({ ...base, costMode: 'limit', costLimit }).ok).toBe(
        false,
      );
    },
  );
});

describe('usagePercent', () => {
  it('handles unlimited, zero and overshoot', () => {
    expect(usagePercent(50, null)).toBe(0);
    expect(usagePercent(0, 0)).toBe(100);
    expect(usagePercent(25, 100)).toBe(25);
    expect(usagePercent(500, 100)).toBe(100);
  });
});

describe('labels', () => {
  it('describes budgets', () => {
    expect(describeBudget(null, true, 'tokens')).toBe('Unlimited');
    expect(describeBudget(null, false, 'cost')).toBe('—');
    expect(describeBudget(1000, false, 'tokens')).toContain('tokens');
  });

  it.each([
    [0.00005, '$0.00005'],
    [0.00003, '$0.00003'],
    [0.00000001, '$0.00000001'],
    [0.00012345, '$0.00012345'],
    [0.0123, '$0.0123'],
    [0.5, '$0.50'],
    [25, '$25.00'],
    [0, '$0.00'],
    [null, '$0.00'],
  ])('shows a cost of %s without rounding it to nothing', (value, shown) => {
    expect(fmtUsd(value)).toBe(shown);
  });

  it('describes a limit under a cent in full', () => {
    expect(describeBudget(0.00005, false, 'cost')).toBe('$0.00005');
  });

  it('names the layer a limit came from', () => {
    expect(sourceLabel({ limit: null, used: 0 })).toBe('No limit set');
    expect(sourceLabel({ limit: 1, used: 0, source: 'team' }, 'Eng')).toBe(
      'Team: Eng',
    );
    expect(sourceLabel({ limit: 1, used: 0, source: 'default' })).toBe(
      'Plan default',
    );
  });
});
