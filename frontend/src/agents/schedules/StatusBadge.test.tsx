import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it } from 'vitest';

import i18n from '../../locale/i18n';

import { formatStatusLabel } from './scheduleStatusLevel';
import ScheduleStatusBadge, {
  type ScheduleStatusBadgeStatus,
} from './StatusBadge';

type Case = {
  status: ScheduleStatusBadgeStatus;
  label: string;
  variant: string;
};

const CASES: Case[] = [
  // Schedule statuses
  {
    status: 'active',
    label: 'Active',
    variant: 'success',
  },
  {
    status: 'paused',
    label: 'Paused',
    variant: 'neutral',
  },
  {
    status: 'completed',
    label: 'Completed',
    variant: 'success',
  },
  {
    status: 'cancelled',
    label: 'Cancelled',
    variant: 'neutral',
  },
  // Run statuses
  {
    status: 'success',
    label: 'Success',
    variant: 'success',
  },
  {
    status: 'failed',
    label: 'Failed',
    variant: 'destructive',
  },
  {
    status: 'skipped',
    label: 'Skipped',
    variant: 'warning',
  },
  {
    status: 'running',
    label: 'Running',
    variant: 'info',
  },
  {
    status: 'pending',
    label: 'Pending',
    variant: 'info',
  },
  {
    status: 'timeout',
    label: 'Timed out',
    variant: 'destructive',
  },
];

describe('ScheduleStatusBadge', () => {
  it.each(CASES)(
    'renders $status with label "$label" as a $variant badge',
    ({ status, label, variant }) => {
      const html = renderToStaticMarkup(
        <ScheduleStatusBadge status={status} />,
      );
      expect(html).toContain(label);

      expect(html).toContain('data-slot="badge"');
      expect(html).toContain(`data-variant="${variant}"`);
    },
  );

  it('uses the same timeout label in History', () => {
    const html = renderToStaticMarkup(
      <ScheduleStatusBadge status="timeout" context={{ history: true }} />,
    );
    expect(html).toContain('>Timed out<');
  });

  it('passes through an extra className', () => {
    const html = renderToStaticMarkup(
      <ScheduleStatusBadge status="active" className="ml-2" />,
    );
    expect(html).toContain('ml-2');
  });
});

describe('formatStatusLabel', () => {
  it('capitalizes a single-word status', () => {
    expect(formatStatusLabel('active')).toBe('Active');
  });

  it('replaces underscores with spaces', () => {
    expect(formatStatusLabel('auth_expired')).toBe('Auth expired');
  });
});

it.each([
  [1, 'Paused after 1 failure'],
  [7, 'Paused after 7 failures'],
] as const)('uses the reported failure count %i', (count, label) => {
  const html = renderToStaticMarkup(
    <ScheduleStatusBadge
      status="paused"
      context={{ autopaused: true, consecutive_failure_count: count }}
    />,
  );
  expect(html).toContain(label);
  expect(html).toContain('data-status-level="danger"');
});

describe('ScheduleStatusBadge locale', () => {
  afterEach(async () => {
    await i18n.changeLanguage('en');
  });

  it('reads its label from the locale files', async () => {
    await i18n.changeLanguage('de');
    const html = renderToStaticMarkup(<ScheduleStatusBadge status="failed" />);
    expect(html).toContain('Fehlgeschlagen');
  });
});
