import { describe, it, expect } from 'vitest';
import { monitorStatus } from './monitorStatus';

describe('monitorStatus', () => {
  it.each([
    ['user', 'neutral'],
    ['errors', 'danger'],
    ['breaker', 'danger'],
    ['revoked', 'danger'],
    ['unreachable', 'danger'],
    ['budget', 'warning'],
  ])(
    'classifies %s pauses by code and supplies a translation key',
    (kind, level) => {
      expect(monitorStatus('paused', kind)).toEqual({
        level,
        reasonKey: 'monitors.paused.' + kind,
      });
    },
  );
  it.each([null, undefined, 'unknown', 'constructor'])(
    'retains legacy detail for %s',
    (kind) => {
      expect(monitorStatus('paused', kind)).toEqual({ level: 'danger' });
    },
  );
  it.each([
    ['active', 'success'],
    ['completed', 'neutral'],
    ['cancelled', 'neutral'],
    ['pending', 'progress'],
    ['decided', 'success'],
    ['ended', 'neutral'],
  ] as const)('ignores stale pause metadata for %s', (status, level) => {
    expect(monitorStatus(status, 'errors')).toEqual({ level });
  });
});
