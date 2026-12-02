import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import en from '../locale/en.json';

// Resolve keys against the English bundle, with the values put in, so
// assertions read as the UI does.
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    i18n: { language: 'en' },
    t: (key: string, options?: Record<string, unknown>) => {
      const lookup = (path: string) =>
        path
          .split('.')
          .reduce<unknown>(
            (node, part) => (node as Record<string, unknown>)?.[part],
            en,
          );
      const count = options?.count;
      const value =
        lookup(key) ??
        (typeof count === 'number'
          ? lookup(`${key}_${count === 1 ? 'one' : 'other'}`)
          : undefined);
      if (typeof value !== 'string') return key;
      return value.replace(/\{\{(\w+)\}\}/g, (_, name: string) =>
        String(options?.[name] ?? ''),
      );
    },
  }),
}));

vi.mock('../backgroundJobs/usePageVisible', () => ({
  usePageAttended: () => attention.attended,
}));
const attention = { attended: false };

import actionToastReducer from './actionToastSlice';
import useWorkspaceLanding from '../workspace/useWorkspaceLanding';
import workspaceReducer, {
  loadWorkspaces,
  switchWorkspace,
} from '../workspace/workspaceSlice';
import waitingReducer, { dismissKey, loadWaiting } from './waitingSlice';
import type { WaitingItem, WaitingTurn } from './waitingTypes';
import WaitingToast from './WaitingToast';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const SUPPORT = { id: 't1', name: 'Customer Support' };
const PERSONAL = { id: null, name: 'Personal' };

const refund: WaitingItem = {
  kind: 'request',
  id: 'request:r1',
  request_id: 'r1',
  request_kind: 'step',
  title: 'Approve refund over €500 for Nordhaven Logistics, order 4471',
  trigger: 'app',
  workspace: SUPPORT,
  source: {
    kind: 'workflow',
    name: 'Refund Desk',
    agent_id: 'a1',
    workflow_id: 'w1',
  },
  conversation_id: null,
  created_at: '2026-11-29T10:10:00+00:00',
  deadline: '2099-12-02T10:00:00+00:00',
};

const approval = (extra: Partial<WaitingTurn> = {}): WaitingTurn => ({
  kind: 'approval',
  id: 'approval:c1',
  conversation_id: 'c1',
  conversation_name: 'Vendor Due Diligence',
  workspace: SUPPORT,
  tools: ['gmail'],
  created_at: '2026-11-29T10:05:00+00:00',
  expires_at: '2099-11-29T10:35:00+00:00',
  ...extra,
});

const question: WaitingItem = {
  kind: 'question',
  id: 'question:c2',
  conversation_id: 'c2',
  conversation_name: 'Q4 carrier rates',
  workspace: PERSONAL,
  created_at: '2026-11-29T10:00:00+00:00',
  expires_at: '2099-11-29T10:30:00+00:00',
};

const makeStore = (current = 'personal') => {
  const store = configureStore({
    reducer: {
      waiting: waitingReducer,
      workspace: workspaceReducer,
      actionToast: actionToastReducer,
      preference: () => ({ token: null as string | null }),
    },
  });
  store.dispatch(
    loadWorkspaces.fulfilled(
      [
        { id: 'personal', kind: 'personal', name: 'Personal' },
        { id: 't1', kind: 'team', name: 'Customer Support', role: 'owner' },
      ],
      'w',
      { token: null },
    ),
  );
  // The fulfilled answer is applied only for the latest request.
  if (current !== 'personal') store.dispatch(switchWorkspace(current));
  return store;
};

const fill = (
  store: ReturnType<typeof makeStore>,
  items: WaitingItem[],
  more?: number,
) =>
  store.dispatch({
    type: loadWaiting.fulfilled.type,
    payload: { items, more },
    meta: { requestId: 'list' },
  });

function Location() {
  const location = useLocation();
  return (
    <span data-testid="location">{`${location.pathname}${location.search}`}</span>
  );
}

// The layout: it makes the switch a navigation asks for once the page renders.
function Layout() {
  useWorkspaceLanding();
  return (
    <>
      <WaitingToast />
      <Location />
    </>
  );
}

describe('WaitingToast', () => {
  let container: HTMLDivElement;
  let root: Root;
  let store: ReturnType<typeof makeStore>;

  beforeEach(() => {
    localStorage.clear();
    attention.attended = false;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    store = makeStore();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const renderAt = async (path: string) => {
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter key={path} initialEntries={[path]}>
            <Routes>
              <Route path="*" element={<Layout />} />
            </Routes>
          </MemoryRouter>
        </Provider>,
      );
    });
  };

  const load = (items: WaitingItem[], more?: number) => {
    store.dispatch({
      type: loadWaiting.pending.type,
      meta: { requestId: 'list' },
    });
    fill(store, items, more);
  };

  const rows = () =>
    Array.from(container.querySelectorAll('[data-slot="toast-item"]'));
  const location = () =>
    container.querySelector('[data-testid="location"]')?.textContent;
  const review = (row: Element) =>
    act(async () => {
      (row.querySelector('button') as HTMLButtonElement).click();
    });

  it('lists everything waiting in one warning card, newest first', async () => {
    load([question, approval(), refund]);
    await renderAt('/');
    expect(container.querySelectorAll('[data-slot="toast"]')).toHaveLength(1);
    expect(
      container
        .querySelector('[data-slot="toast-header"]')
        ?.getAttribute('data-variant'),
    ).toBe('warning');
    expect(
      container.querySelector('[data-slot="toast-title"]')?.textContent,
    ).toBe('Waiting for you');
    expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
      'request',
      'approval',
      'question',
    ]);
    const [request, tool, ask] = rows();
    // Title, then "{workspace} · {source}".
    expect(request.textContent).toContain(refund.title);
    expect(request.textContent).toContain('Customer Support · Refund Desk');
    expect(tool.textContent).toContain('Approve gmail');
    expect(tool.textContent).toContain(
      'Customer Support · Vendor Due Diligence',
    );
    expect(ask.textContent).toContain('Waiting for your answer');
    expect(ask.textContent).toContain('Personal · Q4 carrier rates');
  });

  it('wraps a long title instead of cutting it', async () => {
    load([refund]);
    await renderAt('/');
    const label = container.querySelector(
      '[data-slot="toast-item"] .text-sm',
    ) as HTMLElement;
    expect(label.className).toContain('break-words');
    expect(label.className).not.toContain('truncate');
  });

  it('names each row for a screen reader and reaches Review by keyboard', async () => {
    load([refund, approval(), question]);
    await renderAt('/');
    const labels = Array.from(
      container.querySelectorAll('[data-slot="toast-status"]'),
    ).map((status) => status.getAttribute('aria-label'));
    expect(labels).toEqual(['Request', 'Approval', 'Question']);
    for (const row of rows()) {
      const button = row.querySelector('button') as HTMLButtonElement;
      expect(button.textContent).toBe('Review');
      expect(button.tabIndex).toBe(0);
      // "Review", described by the row's title.
      const described = container.querySelector(
        `[id="${button.getAttribute('aria-describedby')}"]`,
      );
      expect(described?.textContent).toBeTruthy();
      expect(row.textContent).toContain(described?.textContent ?? '');
    }
  });

  it('says how many more wait than it lists, and links to Activity', async () => {
    load([refund, question], 3);
    await renderAt('/');
    const more = container.querySelector(
      '[data-slot="toast-footer"] a',
    ) as HTMLAnchorElement;
    expect(more.textContent).toBe('+3 more in Activity');
    expect(more.getAttribute('href')).toBe('/activity');
    await act(async () => more.click());
    expect(location()).toBe('/activity');
  });

  it('groups the digits of a large more count', async () => {
    load([refund, question], 1234);
    await renderAt('/');
    expect(
      container.querySelector('[data-slot="toast-footer"] a')!.textContent,
    ).toBe('+1,234 more in Activity');
  });

  it('has no more line when it lists everything', async () => {
    load([refund, question], 0);
    await renderAt('/');
    expect(container.querySelector('[data-slot="toast-footer"]')).toBeNull();
  });

  it('draws nothing while nothing waits', async () => {
    load([]);
    await renderAt('/');
    expect(container.querySelector('[data-slot="toast"]')).toBeNull();
  });

  it('leaves out a row whose time ran out', async () => {
    load([
      { ...refund, deadline: '2020-01-01T00:00:00+00:00' },
      approval({ expires_at: '2020-01-01T00:00:00+00:00' }),
      question,
    ]);
    await renderAt('/');
    expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
      'question',
    ]);
  });

  it('drops a row when its time runs out while the card is shown', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      load([
        { ...refund, deadline: new Date(Date.now() + 60_000).toISOString() },
        question,
      ]);
      await renderAt('/');
      expect(rows()).toHaveLength(2);
      await act(async () => vi.advanceTimersByTime(61_000));
      expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
        'question',
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps out of the way of the chat and the request's panel on screen", async () => {
    load([refund, approval(), question]);
    await renderAt('/c/c1');
    expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
      'request',
      'question',
    ]);
    await renderAt('/activity?request=r1');
    expect(rows().map((row) => row.getAttribute('data-kind'))).toContain(
      'approval',
    );
    expect(rows().map((row) => row.getAttribute('data-kind'))).not.toContain(
      'request',
    );
  });

  it('drops a chat row once the chat is opened and looked at', async () => {
    attention.attended = true;
    load([approval(), question]);
    await renderAt('/c/c1');
    await renderAt('/');
    expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
      'question',
    ]);
  });

  it('closes the rows shown, and they stay closed after a reload', async () => {
    load([refund, approval()]);
    await renderAt('/');
    await act(async () => {
      (
        container.querySelector(
          'button[aria-label="Dismiss"]',
        ) as HTMLButtonElement
      ).click();
    });
    expect(container.querySelector('[data-slot="toast"]')).toBeNull();
    const keys = store.getState().waiting.dismissed.map((entry) => entry.id);
    expect(keys).toEqual([dismissKey(refund), dismissKey(approval())]);
    // A reload: the list loads again; what was closed stays closed, a new
    // pause of the same chat shows.
    await act(async () => root.unmount());
    root = createRoot(container);
    store = makeStore();
    load([refund, approval({ created_at: '2026-11-29T12:00:00+00:00' })]);
    await renderAt('/');
    expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
      'approval',
    ]);
  });

  it('shows a closed row again a day later, without a reload', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      load([refund]);
      await renderAt('/');
      await act(async () => {
        (
          container.querySelector(
            'button[aria-label="Dismiss"]',
          ) as HTMLButtonElement
        ).click();
      });
      expect(rows()).toHaveLength(0);
      await act(async () => vi.advanceTimersByTime(23 * 60 * 60 * 1000));
      expect(rows()).toHaveLength(0);
      await act(async () => vi.advanceTimersByTime(60 * 60 * 1000 + 1000));
      expect(rows().map((row) => row.getAttribute('data-kind'))).toEqual([
        'request',
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('Review opens a request of the open workspace in its panel', async () => {
    store = makeStore('t1');
    load([refund]);
    await renderAt('/');
    await review(rows()[0]);
    expect(location()).toBe('/activity?request=r1');
    expect(store.getState().workspace.current).toBe('t1');
    expect(store.getState().actionToast.current).toBeNull();
    // The panel is open: the row keeps out of its way, and stays waiting.
    expect(rows()).toHaveLength(0);
    expect(store.getState().waiting.items).toHaveLength(1);
  });

  it("Review switches to the request's workspace, then its panel is open there", async () => {
    load([refund]);
    await renderAt('/agents/manage/edit/a9');
    expect(store.getState().workspace.current).toBe('personal');
    await review(rows()[0]);
    // The switch follows the navigation, and a link switch keeps the page.
    expect(store.getState().workspace.current).toBe('t1');
    expect(location()).toBe('/activity?request=r1');
    expect(store.getState().actionToast.current?.message).toBe(
      'Switched to Customer Support',
    );
  });

  it("Review opens a chat's approval in its workspace and drops the row", async () => {
    load([approval(), question]);
    await renderAt('/activity');
    const row = rows().find((r) => r.getAttribute('data-kind') === 'approval');
    await review(row as Element);
    expect(store.getState().workspace.current).toBe('t1');
    expect(location()).toBe('/c/c1');
    expect(store.getState().waiting.dismissed.map((d) => d.id)).toEqual([
      dismissKey(approval()),
    ]);
  });

  it('Review opens a Personal question without switching when in Personal', async () => {
    load([question]);
    await renderAt('/');
    await review(rows()[0]);
    expect(store.getState().workspace.current).toBe('personal');
    expect(location()).toBe('/c/c2');
  });
});
