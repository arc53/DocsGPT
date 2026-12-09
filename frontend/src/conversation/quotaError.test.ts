import { describe, expect, it } from 'vitest';

import {
  agentLimitErrorMessage,
  isAgentLimitError,
  isQuotaError,
  quotaErrorMessage,
} from './quotaError';

const t = ((key: string, values: Record<string, string>) =>
  `${key}|${values.used}|${values.limit}|${values.resetsAt}`) as any;

describe('isQuotaError', () => {
  it('matches only the quota error code', () => {
    expect(isQuotaError({ error_code: 'quota-exceeded' })).toBe(true);
    expect(isQuotaError({ message: 'Exceeding usage limit' })).toBe(false);
    expect(isQuotaError(null)).toBe(false);
    expect(isQuotaError('quota-exceeded')).toBe(false);
  });
});

describe('quotaErrorMessage', () => {
  it('formats token budgets as numbers', () => {
    const message = quotaErrorMessage(
      {
        dimension: 'tokens',
        usage: 1200000,
        limit: 1000000,
        resets_at: '2026-10-01T00:00:00+00:00',
      },
      t,
      'en-US',
    );
    const [key, used, limit, resetsAt] = message.split('|');
    expect(key).toBe('conversation.quotaExceeded.tokens');
    expect([used, limit]).toEqual(['1,200,000', '1,000,000']);
    // Dates are en-GB everywhere, whatever the UI language.
    expect(resetsAt).toMatch(/^\d{2}\/\d{2}\/\d{4}, \d{2}:\d{2}$/);
  });

  it('formats cost budgets as dollars', () => {
    const message = quotaErrorMessage(
      { dimension: 'cost', usage: 5.25, limit: 5 },
      t,
      'en-US',
    );
    expect(message).toBe('conversation.quotaExceeded.cost|$5.25|$5.00|');
  });

  it('names amounts under a cent instead of $0.00', () => {
    const message = quotaErrorMessage(
      { dimension: 'cost', usage: 0.00006, limit: 0.00005 },
      t,
      'en-US',
    );
    expect(message).toBe('conversation.quotaExceeded.cost|$0.00006|$0.00005|');
  });

  it('tolerates a malformed reset time', () => {
    const message = quotaErrorMessage(
      { dimension: 'tokens', usage: 1, limit: 1, resets_at: 'soon' },
      t,
      'en-US',
    );
    expect(message.endsWith('|')).toBe(true);
  });

  it('formats with the UI language tag', () => {
    const message = quotaErrorMessage(
      { dimension: 'tokens', usage: 1234, limit: 1000 },
      t,
      'zh-TW',
    );
    expect(message).toBe('conversation.quotaExceeded.tokens|1,234|1,000|');
  });
});

describe('isAgentLimitError', () => {
  it("matches only the agent's own limit", () => {
    expect(isAgentLimitError({ error_code: 'agent-limit-exceeded' })).toBe(
      true,
    );
    expect(isAgentLimitError({ error_code: 'quota-exceeded' })).toBe(false);
    expect(isAgentLimitError(null)).toBe(false);
    // The user's own quota is not the agent's.
    expect(isQuotaError({ error_code: 'agent-limit-exceeded' })).toBe(false);
  });
});

describe('agentLimitErrorMessage', () => {
  const tLimit = ((key: string, values: Record<string, string | number>) =>
    `${key}|${values.used}|${values.limit}|${values.hours}`) as never;

  it('names the tokens used, the limit and the window', () => {
    const message = agentLimitErrorMessage(
      {
        error_code: 'agent-limit-exceeded',
        dimension: 'tokens',
        usage: 120500,
        limit: 100000,
        window_hours: 24,
      },
      tLimit,
      'en-US',
    );
    expect(message).toBe('conversation.agentLimit.tokens|120,500|100,000|24');
  });

  it('counts requests for a request limit', () => {
    const message = agentLimitErrorMessage(
      {
        error_code: 'agent-limit-exceeded',
        dimension: 'requests',
        usage: 50,
        limit: 50,
      },
      tLimit,
      'en-US',
    );
    expect(message).toBe('conversation.agentLimit.requests|50|50|24');
  });
});
