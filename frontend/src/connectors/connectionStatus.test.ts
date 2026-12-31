import type { TFunction } from 'i18next';
import { connectionStatus, serviceStatus } from './connectionStatus';

const t = ((key: string) => key) as TFunction;

it.each([
  ['connected', 'success'],
  ['paused', 'warning'],
  ['pending', 'warning'],
  ['error', 'warning'],
  ['reconnect_needed', 'warning'],
  ['disconnected', 'neutral'],
] as const)(
  'labels %s consistently across connection views',
  (state, level) => {
    const status = connectionStatus(t, state);
    expect(status.level).toBe(level);
    expect(status.label).toBe(
      'settings.connectors.' +
        (['error', 'reconnect_needed'].includes(state)
          ? 'status.needsReconnecting'
          : 'connectionStatus.' + state),
    );
  },
);

it('keeps service setup neutral and omits stateless entries', () => {
  for (const state of ['needs_setup', 'disabled'] as const)
    expect(serviceStatus(t, state)?.level).toBe('neutral');
  expect(serviceStatus(t, 'available')).toBeUndefined();
  expect(serviceStatus(t, 'custom')).toBeUndefined();
  expect(serviceStatus(t, 'reconnect')).toEqual(
    connectionStatus(t, 'reconnect_needed'),
  );
});
