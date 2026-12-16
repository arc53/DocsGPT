import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts && 'count' in opts ? `${key}:${opts.count}` : key,
  }),
}));

const view = vi.hoisted(() => ({
  unwrap: vi.fn(() => Promise.resolve()),
  dispatch: vi.fn(),
  list: [] as unknown[],
  error: null as string | null,
  errorAgentId: 'a1',
  confirm: null as null | {
    modalState: string;
    handleSubmit: () => void | Promise<unknown>;
  },
}));
view.dispatch.mockImplementation(() => ({ unwrap: view.unwrap }));

const schedules = [
  {
    id: 's1',
    agent_id: 'a1',
    trigger_type: 'recurring',
    name: 'Weekly digest',
    instruction: 'Summarise.',
    status: 'active',
    cron: '0 9 * * 1',
    timezone: 'Europe/Berlin',
    next_run_at: '2099-09-28T07:00:00Z',
    consecutive_failure_count: 0,
  },
  {
    id: 's2',
    agent_id: 'a1',
    trigger_type: 'recurring',
    name: 'Daily queue',
    instruction: 'Check.',
    status: 'paused',
    cron: '30 8 * * 1-5',
    timezone: 'Europe/Berlin',
    consecutive_failure_count: 2,
  },
];

vi.mock('react-redux', () => ({
  useSelector: (selector: (s: unknown) => unknown) =>
    selector({
      preference: { token: 't' },
      schedules: {
        byAgent: { a1: view.list },
        runsBySchedule: {},
        loadsByAgent: {
          [view.errorAgentId]: { requestId: 'load', error: view.error },
        },
      },
    }),
  useDispatch: () => view.dispatch,
}));
vi.mock('../../api/services/userService', () => ({
  default: {
    getAgent: () =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({ id: 'a1', name: 'Carrier FAQ', tools: [] }),
      }),
    getUserTools: () =>
      Promise.resolve({ ok: true, json: () => Promise.resolve({ tools: [] }) }),
  },
}));
vi.mock('../../api/services/schedulesService', () => ({
  default: {
    statsForAgent: () =>
      Promise.resolve({
        days: 30,
        runs: 14,
        failed: 3,
        tokens: 48230,
        latest_failure: {
          scheduled_for: '2026-09-14T09:00:00Z',
          status: 'timeout',
          error_type: 'timeout',
        },
      }),
  },
}));
vi.mock('./ScheduleRow', () => ({
  default: ({
    schedule,
    onDelete,
  }: {
    schedule: { id: string };
    onDelete: (schedule: unknown) => void;
  }) => (
    <div data-testid={`row-${schedule.id}`}>
      <button
        type="button"
        data-testid={`delete-${schedule.id}`}
        onClick={() => onDelete(schedule)}
      />
    </div>
  ),
}));
vi.mock('./ScheduleFormModal', () => ({ default: () => null }));
vi.mock('./RunDetailDrawer', () => ({ default: () => null }));
vi.mock('../../modals/ConfirmationModal', () => ({
  default: (props: {
    modalState: string;
    handleSubmit: () => void | Promise<unknown>;
  }) => {
    view.confirm = props;
    return null;
  },
}));
vi.mock('../../navigation/SectionPageHeader', () => ({
  CurrentSectionHeader: () => <h1>Schedules</h1>,
}));
vi.mock('../../navigation/SectionPills', () => ({ default: () => null }));

import SchedulesView from './SchedulesView';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const schedulePage = () => (
  <MemoryRouter initialEntries={['/agents/manage/schedules/a1']}>
    <Routes>
      <Route
        path="/agents/manage/schedules/:agentId"
        element={<SchedulesView />}
      />
    </Routes>
  </MemoryRouter>
);

describe('SchedulesView', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(async () => {
    view.list = schedules;
    view.error = null;
    view.errorAgentId = 'a1';
    view.dispatch.mockClear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
      root.render(schedulePage());
    });
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  // ConfirmationModal stays pending on the returned promise and keeps a
  // failure in the dialog.
  const confirmDelete = async () => {
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-testid="delete-s1"]')!
        .click(),
    );
    expect(view.confirm!.modalState).toBe('ACTIVE');
    const result = view.confirm!.handleSubmit();
    if (result) result.catch(() => undefined);
    expect(result).toBeInstanceOf(Promise);
    return result as Promise<unknown>;
  };

  it('returns the delete promise to the confirm', async () => {
    view.unwrap.mockResolvedValueOnce(undefined);
    await expect(confirmDelete()).resolves.toBeUndefined();
  });

  it('rejects a failed delete so the confirm keeps it open', async () => {
    view.unwrap.mockRejectedValueOnce(new Error('nope'));
    await expect(confirmDelete()).rejects.toThrow();
  });

  it('puts New schedule in the agent toolbar, with no second heading', async () => {
    const toolbar = container.querySelector('[data-slot="page-toolbar"]')!;
    expect(toolbar.textContent).toContain('Carrier FAQ');
    const create = Array.from(toolbar.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('agents.schedules.newRecurring'),
    )!;
    expect(create.dataset.variant).toBe('default');
    expect(create.dataset.size).toBe('field');
    expect(create.dataset.shape).toBe('pill');
    expect(create.querySelector('svg')).toBeNull();
    const all = toolbar.querySelector<HTMLAnchorElement>(
      'a[href="/activity/schedules"]',
    );
    expect(all?.dataset.variant).toBe('link');
    expect(all?.dataset.size).toBe('inline');
    expect(all?.querySelector('.lucide-arrow-right')).not.toBeNull();
    expect(container.querySelectorAll('h1, h2')).toHaveLength(1);
  });

  it('shows the stat row as StatCards, failures in the destructive tone', async () => {
    const tiles = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="card"]'),
    );
    expect(tiles).toHaveLength(4);
    expect(container.textContent).toContain('agents.schedules.stats.active');
    expect(container.textContent).toContain('14');
    const failed = tiles.find((c) =>
      c.textContent?.includes('agents.schedules.stats.failed'),
    )!;
    expect(failed.dataset.tone).toBe('destructive');
    expect(failed.textContent).toContain('3');
  });

  it('counts a schedule paused for its payer as paused, not active', async () => {
    view.list = [
      { ...schedules[0], next_run_at: '2099-09-20T07:00:00Z' },
      {
        ...schedules[0],
        id: 's3',
        next_run_at: '2099-09-21T07:00:00Z',
        paused_for: { reason: 'payer_left' },
      },
    ];
    await act(async () => root.render(schedulePage()));
    const active = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="card"]'),
    ).find((c) => c.textContent?.includes('agents.schedules.stats.active'))!;
    expect(active.textContent).toContain('1');
    expect(active.textContent).toContain('agents.schedules.stats.paused:1');
  });

  it('switches Recurring and One-time with underline tabs', async () => {
    const tabs = Array.from(container.querySelectorAll('[role="tab"]'));
    expect(tabs.map((t) => t.textContent)).toEqual([
      'agents.schedules.recurring2',
      'agents.schedules.oneTime0',
    ]);
    expect(container.querySelector('[data-testid="row-s1"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="row-s2"]')).not.toBeNull();
  });

  it('shows an empty tab as an EmptyState with New schedule', async () => {
    const oneTime = Array.from(
      container.querySelectorAll<HTMLElement>('[role="tab"]'),
    )[1];
    await act(async () => {
      oneTime.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
      oneTime.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      oneTime.click();
    });
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('agents.schedules.noOneTime');
    expect(empty.querySelector('button svg')).toBeNull();
    expect(empty.querySelector('button')?.textContent).toContain(
      'agents.schedules.newRecurring',
    );
  });

  it('shows a failed first load with Retry instead of saying there are no schedules', async () => {
    view.list = [];
    view.error = 'failed to load schedules';
    await act(async () => root.render(schedulePage()));

    expect(container.textContent).toContain('agents.schedules.loadFailed');
    expect(container.textContent).not.toContain('agents.schedules.noRecurring');
    const retry = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent === 'retry',
    );
    expect(retry).toBeDefined();
    const calls = view.dispatch.mock.calls.length;
    await act(async () => retry!.click());
    expect(view.dispatch).toHaveBeenCalledTimes(calls + 1);
  });

  it('shows a reload error without hiding cached schedules', async () => {
    view.error = 'access denied';
    await act(async () => root.render(schedulePage()));

    expect(container.textContent).toContain('agents.schedules.loadFailed');
    expect(container.querySelector('[data-testid="row-s1"]')).not.toBeNull();
  });

  it('does not hide this agent tabs when another agent request fails late', async () => {
    view.list = [];
    view.errorAgentId = 'a2';
    view.error = 'access denied';
    await act(async () => root.render(schedulePage()));

    expect(container.textContent).not.toContain('agents.schedules.loadFailed');
    expect(container.querySelectorAll('[role="tab"]')).toHaveLength(2);
    expect(container.textContent).toContain('agents.schedules.noRecurring');
  });
});
