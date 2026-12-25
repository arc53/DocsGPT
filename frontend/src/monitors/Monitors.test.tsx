import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

const service = vi.hoisted(() => ({
  list: vi.fn(),
  act: vi.fn(),
  revealSecret: vi.fn(),
  setSecret: vi.fn(),
  setExposure: vi.fn(),
}));
vi.mock('@/api/services/monitorsService', () => ({ default: service }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values?.interval ? `${key}:${values.interval}` : key,
  }),
}));

import { TooltipProvider } from '@/components/ui/tooltip';

import Monitors from './Monitors';
import reducer from './monitorsSlice';
import {
  chooseSecret,
  modalAction,
  openMonitorMenu,
  sampleMonitor,
} from './testing';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const makeStore = () =>
  configureStore({
    reducer: { monitors: reducer, preference: () => ({ token: 'tok' }) },
  });

describe('Monitors page', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    service.list.mockReset();
    service.revealSecret.mockReset();
    service.setSecret.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async () => {
    await act(async () => {
      root.render(
        <Provider store={makeStore()}>
          <TooltipProvider>
            <MemoryRouter>
              <Monitors />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
    await act(async () => {
      await Promise.resolve();
    });
  };

  const webhookLink = (overrides: Record<string, unknown> = {}) => ({
    id: 'l-1',
    kind: 'webhook' as const,
    state: 'live' as const,
    signature: 'github',
    expires_at: '2999-01-01T00:00:00Z',
    hit_count: 0,
    max_hits: 1000,
    last_hit_at: null,
    revoked: false,
    decided: false,
    has_secret: true,
    ...overrides,
  });
  it("reveals a live signed link's secret, as the chat card does", async () => {
    service.revealSecret.mockResolvedValue({ state: 'ok', secret: 's3cret' });
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'hook',
        source_type: 'webhook',
        interval: null,
        links: [webhookLink()],
      }),
    ]);
    await render();
    expect(
      container.querySelectorAll('button[aria-label="monitors.menu"]'),
    ).toHaveLength(2);
    expect(container.querySelector('tbody a')?.getAttribute('href')).toBe(
      '/c/c-1',
    );
    await chooseSecret(container, 'revealSecret');
    expect(service.revealSecret).toHaveBeenCalledWith('hook', 'tok');
    expect(
      container.querySelector('[data-testid="monitor-link-secret"]')
        ?.textContent,
    ).toBe('s3cret');
    // This page has no example command; the note says what applies here.
    expect(
      container.querySelector('[data-testid="monitor-secret-note"]')
        ?.textContent,
    ).toBe('monitors.linkCard.secretNoteSettings');
    await chooseSecret(container, 'hideSecret');
    expect(container.textContent).not.toContain('s3cret');
  });

  it('offers Set signing secret for a Stripe link still waiting for it', async () => {
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'stripe',
        source_type: 'webhook',
        interval: null,
        links: [webhookLink({ signature: 'stripe', has_secret: false })],
      }),
      sampleMonitor({
        monitor_id: 'set',
        source_type: 'webhook',
        interval: null,
        links: [webhookLink({ signature: 'slack', has_secret: true })],
      }),
    ]);
    await render();
    const first = await openMonitorMenu(container);
    expect(first.map((item) => item.textContent)).toEqual([
      'monitors.openConversation',
      'monitors.linkCard.setSecret',
      'monitors.pause',
      'monitors.cancel',
    ]);
    await act(async () => {
      first[1].click();
    });
    await modalAction('cancelSecret');
    // Only the one still waiting says calls are refused.
    expect(
      container.textContent?.split('monitors.linkCard.senderSecretNote').length,
    ).toBe(3);
    // Nothing to reveal or show until the secret is set: only the Slack link offers them.
    const second = await openMonitorMenu(container, 1);
    expect(second.map((item) => item.textContent)).toEqual([
      'monitors.openConversation',
      'monitors.linkCard.setSecret',
      'monitors.linkCard.revealSecret',
      'monitors.linkCard.exposeSecret',
      'monitors.pause',
      'monitors.cancel',
    ]);
  });

  it('stacks the set-secret field full width on a narrow screen', async () => {
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'stripe',
        source_type: 'webhook',
        interval: null,
        links: [webhookLink({ signature: 'stripe', has_secret: false })],
      }),
    ]);
    await render();
    await chooseSecret(container, 'setSecret', 1);
    const input = document.querySelector<HTMLInputElement>(
      '[role="dialog"] input[type="password"]',
    )!;
    expect(input.className).toContain('w-full');
    expect(input.closest('form')?.id).toBeTruthy();
    await modalAction('cancelSecret');
    expect(document.querySelector('input[type="password"]')).toBeNull();
    expect(service.setSecret).not.toHaveBeenCalled();
  });

  it('shows a secret to the assistant only after the owner confirms the warning', async () => {
    service.setExposure.mockResolvedValue(true);
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'hook',
        source_type: 'webhook',
        interval: null,
        links: [webhookLink()],
      }),
    ]);
    await render();
    await chooseSecret(container, 'exposeSecret');
    expect(document.body.textContent).toContain(
      'monitors.linkCard.exposeTitle',
    );
    expect(document.body.textContent).toContain(
      'monitors.linkCard.exposeDescription',
    );
    expect(service.setExposure).not.toHaveBeenCalled();
    expect(
      document.querySelector(
        '[data-testid="monitor-expose-confirm"][data-level="warning"]',
      )?.textContent,
    ).toContain('monitors.linkCard.exposeWarning');
    await modalAction('exposeConfirm');
    expect(service.setExposure).toHaveBeenCalledWith('hook', true, 'tok');
    expect(
      container.querySelector('[data-testid="monitor-secret-exposed"]'),
    ).not.toBeNull();
    await chooseSecret(container, 'unexposeSecret', 1);
    expect(service.setExposure).toHaveBeenLastCalledWith('hook', false, 'tok');
  });

  it('offers nothing for an unsigned, ended or finished link', async () => {
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'unsigned',
        source_type: 'webhook',
        links: [webhookLink({ signature: 'none' })],
      }),
      sampleMonitor({
        monitor_id: 'expired',
        source_type: 'webhook',
        links: [webhookLink({ state: 'expired' })],
      }),
      sampleMonitor({
        monitor_id: 'done',
        source_type: 'webhook',
        status: 'cancelled',
        links: [webhookLink()],
      }),
      sampleMonitor(),
    ]);
    await render();
    expect(
      container.querySelectorAll('[data-testid="monitor-secret-exposed"]'),
    ).toHaveLength(0);
    for (const index of [0, 1, 2, 3]) {
      const items = await openMonitorMenu(container, index);
      expect(items.map((item) => item.textContent)).not.toContain(
        'monitors.linkCard.revealSecret',
      );
      await act(async () => {
        items[0].dispatchEvent(
          new KeyboardEvent('keydown', { bubbles: true, key: 'Escape' }),
        );
      });
    }
  });

  it('lists what is watched, how often, wakes left, live ones first', async () => {
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'done',
        description: 'Old one',
        status: 'completed',
      }),
      sampleMonitor({
        monitor_id: 'hook',
        description: 'CI finished',
        source_type: 'webhook',
        interval: null,
        target: null,
        status: 'paused',
        paused_reason: 'paused by the user',
      }),
      sampleMonitor(),
    ]);
    await render();
    expect(service.list).toHaveBeenCalledWith('tok');
    const rows = Array.from(container.querySelectorAll('tbody tr'));
    expect(rows.map((r) => r.getAttribute('data-status'))).toEqual([
      'paused',
      'active',
      'completed',
    ]);
    const text = container.textContent ?? '';
    expect(text).toContain('ACMEB below $90');
    expect(text).toContain('monitors.every:15m');
    expect(text).toContain('monitors.onEvent');
    expect(text).toContain('monitors.source.webhook');
    expect(text).toContain('https://shop.example.com');
    expect(text).toContain('1 / 1');
    expect(text).toContain('monitors.pausedBecause');
  });

  it('uses the same localized pause level on table and phone, including unknown pauses', async () => {
    service.list.mockResolvedValue(
      ['user', 'budget', 'errors', null].map((paused_kind, i) =>
        sampleMonitor({
          monitor_id: String(i),
          status: 'paused',
          paused_kind,
          paused_reason: 'legacy',
        }),
      ),
    );
    await render();
    for (const selector of ['tbody tr', 'li']) {
      const rows = Array.from(container.querySelectorAll(selector));
      expect(
        rows.map((row) =>
          row
            .querySelector('[data-status-level]')
            ?.getAttribute('data-status-level'),
        ),
      ).toEqual(['neutral', 'warning', 'danger', 'danger']);
      expect(
        rows.map(
          (row) =>
            row.querySelector('[data-testid="monitor-status-line"]')
              ?.textContent,
        ),
      ).toEqual([
        'monitors.paused.user',
        'monitors.paused.budget',
        'monitors.paused.errors',
        'monitors.pausedBecause',
      ]);
    }
  });

  it('says why a monitor ended, and shows a problem only when there is one', async () => {
    service.list.mockResolvedValue([
      sampleMonitor({
        monitor_id: 'decided',
        status: 'completed',
        paused_reason: 'decided',
        last_error: null,
      }),
      sampleMonitor({
        monitor_id: 'odd',
        status: 'cancelled',
        paused_reason: 'something new',
        last_error: null,
      }),
      sampleMonitor({ monitor_id: 'broken', last_error: 'HTTP 404' }),
    ]);
    await render();
    const lines = Array.from(
      container.querySelectorAll('tbody [data-testid="monitor-status-line"]'),
    ).map((p) => p.textContent);
    expect(lines).toEqual([
      'monitors.finished.decided',
      'monitors.endedBecause',
    ]);
    const errors = container.querySelectorAll(
      'tbody [data-testid="monitor-last-error"]',
    );
    expect(errors).toHaveLength(1);
  });

  it("shows the expiry in the reader's locale with its time zone", async () => {
    service.list.mockResolvedValue([
      sampleMonitor({ expires_at: '2026-10-20T09:44:00Z' }),
    ]);
    await render();
    const expected = new Intl.DateTimeFormat(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
      timeZoneName: 'short',
    }).format(new Date('2026-10-20T09:44:00Z'));
    expect(container.querySelector('tbody')?.textContent).toContain(expected);
  });

  it('shows the empty state', async () => {
    service.list.mockResolvedValue([]);
    await render();
    expect(container.textContent).toContain('monitors.empty');
  });

  it('shows a retry when loading fails', async () => {
    service.list.mockRejectedValue(new Error('down'));
    await render();
    expect(container.textContent).toContain('monitors.loadError');
    service.list.mockResolvedValue([sampleMonitor()]);
    const retry = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    );
    await act(async () => retry?.click());
    expect(service.list).toHaveBeenCalledTimes(2);
  });

  it('returns keyboard focus to the signed webhook menu after cancellation', async () => {
    const monitor = sampleMonitor({
      source_type: 'webhook',
      links: [webhookLink()],
    });
    service.list.mockResolvedValue([monitor]);
    service.act.mockResolvedValue({
      ...monitor,
      status: 'cancelled',
      links: [],
    });
    await render();
    const menu = await openMonitorMenu(container);
    await act(async () =>
      menu.find((item) => item.textContent === 'monitors.cancel')!.click(),
    );
    const submit = Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button'),
    ).find((b) => b.textContent === 'monitors.cancel')!;
    vi.useFakeTimers();
    try {
      await act(async () => submit.click());
      await act(async () => vi.advanceTimersByTimeAsync(0));
      expect(document.activeElement).toBe(
        container.querySelector('tbody button[aria-label="monitors.menu"]'),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  // Cancel stops the monitor; the row stays, so it is not a delete glyph.
  it('gives Cancel monitor the stop glyph, not a trash can', async () => {
    service.list.mockResolvedValue([sampleMonitor()]);
    await render();
    const trigger = container.querySelector<HTMLButtonElement>(
      'button[aria-label="monitors.menu"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
    });
    const cancel = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((item) => item.textContent === 'monitors.cancel')!;
    const icon = cancel.querySelector('svg')!;
    expect(icon.classList).toContain('lucide-circle-stop');
    expect(icon.classList).not.toContain('lucide-trash-2');
  });
});
