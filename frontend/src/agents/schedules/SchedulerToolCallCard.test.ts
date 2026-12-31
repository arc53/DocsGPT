import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

import '../../locale/i18n';

import SchedulerToolCallCard, {
  extractToolError,
  type SchedulerToolCallCardProps,
} from './SchedulerToolCallCard';

// The store the card reads: the token and the schedules it knows.
const mockState = vi.hoisted(() => ({
  value: {
    preference: { token: null },
    schedules: { byAgent: {}, all: null },
  } as Record<string, unknown> & {
    schedules: {
      byAgent: Record<string, unknown[]>;
      all: unknown[] | null;
      cancelledIds?: Record<string, boolean>;
    };
  },
}));
vi.mock('react-redux', () => ({
  useDispatch: () => vi.fn(),
  useSelector: (selector: (state: unknown) => unknown) =>
    selector(mockState.value),
}));

const render = (props: SchedulerToolCallCardProps) =>
  renderToStaticMarkup(createElement(SchedulerToolCallCard, props));

// Regression for the iter-6 issue where ``cancel_scheduled_task`` returning
// a plain ``"Error: …"`` string still rendered "Scheduled task cancelled."
// The fix is to extract the error message so the card can branch on it.
describe('extractToolError', () => {
  it('returns the message for an Error: prefixed string', () => {
    expect(
      extractToolError('Error: scheduled task not found or already terminal.'),
    ).toBe('scheduled task not found or already terminal.');
  });

  it('trims leading whitespace before the prefix', () => {
    expect(extractToolError('  Error: foo  ')).toBe('foo');
  });

  it('returns null for JSON success payloads', () => {
    expect(
      extractToolError(JSON.stringify({ task_id: 'x', status: 'cancelled' })),
    ).toBeNull();
  });

  it('returns null for plain non-error strings', () => {
    expect(extractToolError('done')).toBeNull();
  });

  it('returns null for object results', () => {
    expect(extractToolError({ task_id: 'x' })).toBeNull();
  });

  it('returns null for undefined / null', () => {
    expect(extractToolError(undefined)).toBeNull();
    expect(extractToolError(null)).toBeNull();
  });
});

describe('SchedulerToolCallCard', () => {
  const scheduled = {
    task_id: 't1',
    resolved_run_at: '2099-09-27T09:00:00Z',
    instruction: 'Send the weekly report',
  };

  it('renders a scheduled task on a Card with an icon, time and cancel pill', () => {
    const html = render({
      actionName: 'schedule_task',
      result: scheduled,
      isLive: true,
    });
    expect(html).toContain('data-slot="card"');
    expect(html).not.toContain('rounded-2xl border p-4');
    expect(html).toContain('lucide-calendar-clock');
    expect(html).toContain('>Scheduled task<');
    expect(html).not.toContain('⏰');
    expect(html).toContain('text-muted-foreground text-xs');
    // Instruction: muted, indented under the title, no quotes or italic.
    expect(html).toContain('Send the weekly report');
    expect(html).not.toContain('“');
    expect(html).not.toContain('italic');
    expect(html).toContain('pl-7');
    expect(html).toContain('data-variant="ghost-destructive"');
    expect(html).toContain('>Active<');
    expect(html).toContain('>Cancel<');
    expect(html).not.toContain('mt-2');
  });

  it('keeps a task created live when the answer finishes, then rechecks on replay', async () => {
    const container = document.createElement('div');
    const root = createRoot(container);
    const show = (props: Partial<SchedulerToolCallCardProps>) =>
      act(async () =>
        root.render(
          createElement(SchedulerToolCallCard, {
            actionName: 'schedule_task',
            ...props,
          }),
        ),
      );
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    try {
      await show({ status: 'pending', isLive: true });
      expect(container.textContent).toContain('Scheduling…');
      const finished = {
        status: 'completed',
        result: scheduled,
        isLive: false,
      };
      await show(finished);
      expect(container.textContent).toContain('Active');
      await act(async () => root.render(null));
      await show(finished);
      expect(container.textContent).not.toContain('Active');
      expect(container.textContent).toContain('Cancel');
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });

  it('leaves a future replay unlabelled until its current state is known', () => {
    const html = render({
      actionName: 'schedule_task',
      result: JSON.stringify(scheduled),
      status: 'completed',
      isLive: false,
    });
    expect(html).not.toContain('>Active<');
    expect(html).toContain('>Cancel<');
  });

  it('drops the cancel pill once the run time has passed', () => {
    const html = render({
      actionName: 'schedule_task',
      result: { ...scheduled, resolved_run_at: '2020-01-01T09:00:00Z' },
    });
    expect(html).toContain('>Scheduled task<');
    expect(html).not.toContain('>Active<');
    expect(html).not.toContain('>Cancel<');
  });

  // The schedule's own status, once the store has it, decides: a run that
  // beat or the worker delayed is still pending and still cancellable.
  describe('with the schedule in the store', () => {
    const withSchedule = (status: string, where: 'agent' | 'all') => {
      const schedule = { id: 't1', agent_id: 'a1', status };
      mockState.value.schedules =
        where === 'agent'
          ? { byAgent: { a1: [schedule] }, all: null }
          : { byAgent: {}, all: [schedule] };
    };
    afterEach(() => {
      mockState.value.schedules = { byAgent: {}, all: null };
    });

    it('remembers a confirmed cancellation after its list entry is removed', () => {
      mockState.value.schedules.cancelledIds = { t1: true };
      const html = render({
        actionName: 'schedule_task',
        result: scheduled,
        status: 'completed',
        isLive: false,
      });
      expect(html).toContain('>Cancelled<');
      expect(html).not.toContain('>Active<');
      expect(html).not.toContain('>Cancel<');
    });

    it('keeps Cancel on an overdue task that has not run', () => {
      withSchedule('active', 'agent');
      const html = render({
        actionName: 'schedule_task',
        result: { ...scheduled, resolved_run_at: '2020-01-01T09:00:00Z' },
        agentId: 'a1',
      });
      expect(html).toContain('>Cancel<');
    });

    it('drops Cancel once the task has run, before its time passes', () => {
      withSchedule('completed', 'agent');
      const html = render({
        actionName: 'schedule_task',
        result: scheduled,
        agentId: 'a1',
      });
      expect(html).not.toContain('>Cancel<');
    });

    it("reads an agentless chat's task from the cross-agent list", () => {
      withSchedule('active', 'all');
      const html = render({
        actionName: 'schedule_task',
        result: { ...scheduled, resolved_run_at: '2020-01-01T09:00:00Z' },
      });
      expect(html).toContain('>Cancel<');
    });
  });

  it('keeps the task icon beside a pending tag', () => {
    const html = render({
      actionName: 'schedule_task',
      result: scheduled,
      status: 'pending',
    });
    expect(html).toContain('data-status-level="progress"');
    expect(html).toContain('lucide-calendar-clock');
    expect(html).toContain('Scheduling…');
  });

  it('puts the scheduling error on its own line under a title-only heading', () => {
    const html = render({
      actionName: 'schedule_task',
      result: { error: 'bad time' },
    });
    expect(html).toContain('lucide-circle-alert');
    expect(html).toContain('>Scheduling failed<');
    expect(html).toContain('>bad time<');
  });

  it('puts the cancel error on its own line under a title-only heading', () => {
    const html = render({
      actionName: 'cancel_scheduled_task',
      result: 'Error: not found',
    });
    expect(html).toContain('lucide-circle-alert');
    expect(html).toContain('>Cancel failed<');
    expect(html).toContain('data-slot="alert"');
    expect(html).toContain('>not found<');
  });

  it('renders a successful cancel with the cancelled calendar icon', () => {
    const html = render({
      actionName: 'cancel_scheduled_task',
      result: { task_id: 't1', status: 'cancelled' },
    });
    expect(html).toContain('lucide-calendar-x-2');
    expect(html).toContain('>Cancelled<');
    expect(html).toContain('data-status-level="neutral"');
  });

  it.each(['{"tasks": [', 'Result withheld', {}, { tasks: [null] }])(
    'never reports an unreadable list as empty (%j)',
    (result) => {
      const html = render({
        actionName: 'list_scheduled_tasks',
        status: 'completed',
        result,
      });
      expect(html).not.toContain('0 pending scheduled tasks');
      expect(html).toContain('data-slot="alert"');
    },
  );

  it('reports zero for an actual empty task list', () => {
    expect(
      render({ actionName: 'list_scheduled_tasks', result: { tasks: [] } }),
    ).toContain('0 pending scheduled tasks');
  });

  it('lists pending tasks on a Card', () => {
    const html = render({
      actionName: 'list_scheduled_tasks',
      result: { tasks: [scheduled] },
    });
    expect(html).toContain('data-slot="card"');
    expect(html).toContain('1 pending scheduled task');
    expect(html).toContain('Send the weekly report');
    expect(html).not.toContain('mt-2');
  });

  it.each(['schedule_task', 'cancel_scheduled_task', 'list_scheduled_tasks'])(
    'reports an executor failure for %s even without an Error prefix',
    (actionName) => {
      const result = 'Tool call arguments must be a JSON object, got list.';
      const html = render({ actionName, status: 'error', result });
      expect(html).toContain('data-slot="alert"');
      expect(html).toContain(result);
      expect(html).not.toContain('data-slot="badge"');
      expect(html).not.toContain('pending scheduled tasks');
    },
  );

  it('shows a replayed error even without a result', () => {
    const html = render({
      actionName: 'schedule_task',
      status: 'error',
      error: 'Unavailable',
    });
    expect(html).toContain('>Scheduling failed<');
    expect(html).toContain('>Unavailable<');
  });

  it.each(['schedule_task', 'cancel_scheduled_task'])(
    'does not treat a denied %s as a success',
    (actionName) => {
      const html = render({
        actionName,
        status: 'denied',
        result: 'The user denied the tool call.',
      });
      expect(html).toContain('>Denied<');
      expect(html).not.toContain('>Active<');
      expect(html).not.toContain('>Cancelled<');
    },
  );

  it.each(['schedule_task', 'cancel_scheduled_task'])(
    'shows no success for %s without a task result',
    (actionName) => {
      const html = render({ actionName, status: 'completed' });
      expect(html).not.toContain('>Active<');
      expect(html).not.toContain('>Cancelled<');
    },
  );

  it('drops the progress tag if the answer stops', () => {
    const html = render({
      actionName: 'schedule_task',
      status: 'pending',
      isLive: false,
    });
    expect(html).toContain('>Stopped<');
    expect(html).not.toContain('data-status-level="progress"');
  });

  it('reads a cancelled task from the stored JSON result', () => {
    const html = render({
      actionName: 'cancel_scheduled_task',
      status: 'completed',
      result: JSON.stringify({ task_id: 't1', status: 'cancelled' }),
    });
    expect(html).toContain('>Cancelled<');
  });
});
