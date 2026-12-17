import { chooseSecret, openMonitorMenu, modalAction } from './testing';
import { TooltipProvider } from '@/components/ui/tooltip';
import { sseEventReceived } from '@/notifications/notificationsSlice';
import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const service = vi.hoisted(() => ({
  revealSecret: vi.fn(),
  setSecret: vi.fn(),
  setExposure: vi.fn(),
}));
vi.mock('../api/services/monitorsService', () => ({ default: service }));

import MonitorLinkCard, {
  linkState,
  parseMonitorLink,
  type MonitorLink,
} from './MonitorLinkCard';
import monitorsReducer from './monitorsSlice';
import type { Monitor } from './types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const URL = 'https://docs.example.com/api/triggers/trg_abc';
const APPROVE = 'https://docs.example.com/approve/apv_xyz';

describe('parseMonitorLink', () => {
  it('reads a webhook link from the tool result', () => {
    const result = JSON.stringify({
      monitor_id: 'm-1',
      url: URL,
      signature: 'github',
      secret: 'hidden from you',
    });
    expect(parseMonitorLink(result)).toEqual({
      kind: 'webhook',
      monitorId: 'm-1',
      url: URL,
      signature: 'github',
    });
  });

  it('reads a result cut short by truncation', () => {
    const result = `{"monitor_id": "m-1", "status": "active", "url": "${URL}", "method": "POST", "signature": "standard_webhooks", "example_curl": "body=...`;
    expect(parseMonitorLink(result)).toEqual({
      kind: 'webhook',
      monitorId: 'm-1',
      url: URL,
      signature: 'standard_webhooks',
    });
  });

  it('reads an approval link with its question and expiry', () => {
    expect(
      parseMonitorLink(
        JSON.stringify({
          monitor_id: 'm-2',
          url: APPROVE,
          question: 'Publish the post?',
          options: ['approve', 'reject'],
          expires_at: '2026-10-09T12:00:00+00:00',
        }),
      ),
    ).toEqual({
      kind: 'approval',
      monitorId: 'm-2',
      url: APPROVE,
      signature: 'none',
      question: 'Publish the post?',
      expiresAt: '2026-10-09T12:00:00+00:00',
    });
  });

  it('ignores other monitor results and errors', () => {
    expect(
      parseMonitorLink(
        JSON.stringify({
          monitor_id: 'm-1',
          url: 'https://example.com/status',
        }),
      ),
    ).toBeNull();
    expect(
      parseMonitorLink(JSON.stringify({ monitor_id: 'm-1', baseline: {} })),
    ).toBeNull();
    expect(parseMonitorLink('{"error": "nope"}')).toBeNull();
    expect(parseMonitorLink(undefined)).toBeNull();
  });
});

describe('MonitorLinkCard', () => {
  let container: HTMLDivElement;
  let root: Root;
  const makeStore = (monitors: Monitor[] = []) =>
    configureStore({
      reducer: {
        preference: () => ({ token: 'tok' }),
        monitors: monitorsReducer,
      },
      preloadedState: {
        monitors: {
          ...monitorsReducer(undefined, { type: 'init' }),
          loaded: true,
          byId: Object.fromEntries(monitors.map((m) => [m.monitor_id, m])),
          order: monitors.map((m) => m.monitor_id),
        },
      },
    });
  let store = makeStore();

  beforeEach(() => {
    service.revealSecret.mockReset();
    service.setSecret.mockReset();
    service.setExposure.mockReset();
    store = makeStore();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (signature: string, link: Partial<MonitorLink> = {}) => {
    await act(async () =>
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MonitorLinkCard
              link={{
                kind: 'webhook',
                monitorId: 'm-1',
                url: URL,
                signature,
                ...link,
              }}
            />
          </TooltipProvider>
        </Provider>,
      ),
    );
  };
  const badge = () =>
    container.querySelector('[data-testid="monitor-link-state"]')?.textContent;

  it('shows a real pause in chat and offers secret actions in its menu', async () => {
    store = makeStore([monitor({ status: 'paused', paused_kind: 'budget' })]);
    await render('github');
    expect(badge()).toBe('monitors.status.paused');
    expect(
      container.querySelector('[data-status-level="warning"]'),
    ).not.toBeNull();
    expect(container.textContent).toContain('monitors.paused.budget');
    expect(
      container.querySelector('button[aria-haspopup="menu"]'),
    ).not.toBeNull();
  });

  it('reveals the secret on request, and hides it again', async () => {
    service.revealSecret.mockResolvedValue({ state: 'ok', secret: 's3cret' });
    await render('github');
    expect(container.textContent).toContain(URL);
    expect(container.textContent).not.toContain('s3cret');
    await chooseSecret(container, 'revealSecret');
    expect(service.revealSecret).toHaveBeenCalledWith('m-1', 'tok');
    expect(
      container.querySelector('[data-testid="monitor-link-secret"]')
        ?.textContent,
    ).toBe('s3cret');
    expect(container.textContent).toContain('monitors.linkCard.secretNote');
    await chooseSecret(container, 'hideSecret');
    expect(container.textContent).not.toContain('s3cret');
  });

  it.each([
    ['limited', 'warning', 'revealLimited'],
    ['missing', 'info', 'revealMissing'],
    ['error', 'danger', 'revealFailed'],
  ])(
    'reports %s reveal errors and permits retry',
    async (state, level, key) => {
      service.revealSecret
        .mockResolvedValueOnce({ state })
        .mockResolvedValueOnce({ state: 'ok', secret: 'test-value' });
      await render('hmac_sha256');
      await chooseSecret(container, 'revealSecret');
      expect(container.querySelector('[role="alert"]')?.textContent).toBe(
        'monitors.linkCard.' + key,
      );
      expect(
        container.querySelector('[role="alert"]')?.getAttribute('data-level'),
      ).toBe(level);
      await chooseSecret(container, 'revealSecret');
      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(
        container.querySelector('[data-testid="monitor-link-secret"]')
          ?.textContent,
      ).toBe('test-value');
    },
  );

  it('does not expose a secret when the warning is cancelled', async () => {
    await render('github');
    await chooseSecret(container, 'exposeSecret');
    await modalAction('cancelSecret');
    expect(service.setExposure).not.toHaveBeenCalled();
  });

  it('announces an exposure failure and permits retry', async () => {
    service.setExposure.mockResolvedValueOnce(false).mockResolvedValue(true);
    await render('github');
    await chooseSecret(container, 'exposeSecret');
    await modalAction('exposeConfirm');
    expect(
      container.querySelector('[role="alert"][data-level="danger"]')
        ?.textContent,
    ).toBe('monitors.linkCard.exposeFailed');
    await chooseSecret(container, 'exposeSecret');
    await modalAction('exposeConfirm');
    expect(
      container.querySelector('[data-testid="monitor-secret-exposed"]'),
    ).not.toBeNull();
  });

  it('can hide a secret exposed before opening the card', async () => {
    service.setExposure.mockResolvedValue(true);
    store = makeStore([
      monitor({
        links: [
          {
            id: 'webhook',
            kind: 'webhook',
            signature: 'github',
            secret_exposed: true,
            has_secret: true,
            expires_at: null,
            hit_count: 0,
            max_hits: 10,
            last_hit_at: null,
            revoked: false,
            decided: false,
          },
        ],
      }),
    ]);
    await render('github');
    await chooseSecret(container, 'unexposeSecret');
    expect(service.setExposure).toHaveBeenLastCalledWith('m-1', false, 'tok');
  });

  it('drops revealed text on a live ending', async () => {
    service.revealSecret.mockResolvedValue({
      state: 'ok',
      secret: 'test-value',
    });
    await render('github');
    await chooseSecret(container, 'revealSecret');
    expect(JSON.stringify(store.getState())).not.toContain('test-value');
    act(() => {
      store.dispatch(
        sseEventReceived({
          type: 'monitor.updated',
          payload: {
            monitor_id: 'm-1',
            status: 'cancelled',
            wakes_left: 0,
            conversation_id: 'c1',
            last_checked_at: null,
          },
        }),
      );
    });
    expect(container.textContent).not.toContain('test-value');
    expect(badge()).toBe('monitors.linkCard.state.ended');
  });

  it('lets the owner paste the secret Stripe created, and never shows it unasked', async () => {
    service.setSecret.mockResolvedValue({ state: 'saved' });
    await render('stripe');
    expect(container.textContent).toContain(
      'monitors.linkCard.senderSecretNote',
    );
    // No secret yet, so nothing to reveal.
    expect(
      (await openMonitorMenu(container)).map((item) => item.textContent),
    ).toEqual(['monitors.linkCard.setSecret']);
    await act(async () =>
      document.querySelector<HTMLElement>('[role="menuitem"]')!.click(),
    );
    const input = document.querySelector(
      'input[type="password"]',
    ) as HTMLInputElement;
    expect(input).not.toBeNull();
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setValue.call(input, '  whsec_from_stripe_123456  ');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await modalAction('saveSecret');
    expect(service.setSecret).toHaveBeenCalledWith(
      'm-1',
      'whsec_from_stripe_123456',
      'tok',
    );
    expect(document.querySelector('input[type="password"]')).toBeNull();
    expect(container.querySelector('[role="status"]')?.textContent).toBe(
      'monitors.linkCard.secretSaved',
    );
    expect(container.textContent).not.toContain('whsec_from_stripe');
    // Saved: now it can be revealed.
    expect(
      (await openMonitorMenu(container)).map((item) => item.textContent),
    ).toContain('monitors.linkCard.revealSecret');
  });

  it('says why a pasted secret was refused', async () => {
    service.setSecret.mockResolvedValue({
      state: 'invalid',
      message: 'a Stripe endpoint signing secret starts with whsec_',
    });
    await render('slack');
    await chooseSecret(container, 'setSecret');
    const input = document.querySelector(
      'input[type="password"]',
    ) as HTMLInputElement;
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setValue.call(input, 'nope');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await modalAction('saveSecret');
    expect(
      document.querySelector(
        '[role="dialog"] [role="alert"][data-level="danger"]',
      )?.textContent,
    ).toBe('monitors.linkCard.setSecretInvalid');
    expect(document.querySelector('input[type="password"]')).not.toBeNull();
  });

  it('offers no set for a secret DocsGPT created', async () => {
    await render('github');
    expect(
      (await openMonitorMenu(container)).map((item) => item.textContent),
    ).not.toContain('monitors.linkCard.setSecret');
    expect(container.textContent).not.toContain(
      'monitors.linkCard.senderSecretNote',
    );
  });

  it('offers no reveal for an unsigned link', async () => {
    await render('none');
    expect(container.querySelector('button[aria-haspopup="menu"]')).toBeNull();
    expect(container.textContent).toContain(URL);
  });

  it('no longer offers the secret once the monitor has finished', async () => {
    store = makeStore([
      monitor({ status: 'completed', paused_reason: 'expired' }),
    ]);
    await render('github');
    expect(container.querySelector('button[aria-haspopup="menu"]')).toBeNull();
    expect(badge()).toBe('monitors.linkCard.state.ended');
  });

  it('shows an approval link: question, copy, expiry and that it waits', async () => {
    await render('none', {
      kind: 'approval',
      monitorId: 'm-2',
      url: APPROVE,
      question: 'Publish the post?',
      expiresAt: '2999-10-09T12:00:00Z',
    });
    expect(container.textContent).toContain('monitors.linkCard.approvalTitle');
    expect(container.textContent).toContain('Publish the post?');
    expect(container.textContent).toContain(APPROVE);
    expect(container.textContent).toContain('monitors.linkCard.expires');
    expect(badge()).toBe('monitors.linkCard.state.pending');
    expect(container.querySelector('button[aria-haspopup="menu"]')).toBeNull();
  });

  it('says when the approval was decided', async () => {
    store = makeStore([
      monitor({
        monitor_id: 'm-2',
        status: 'completed',
        paused_reason: 'decided',
      }),
    ]);
    await render('none', { kind: 'approval', monitorId: 'm-2', url: APPROVE });
    expect(badge()).toBe('monitors.linkCard.state.decided');
    expect(container.textContent).not.toContain('monitors.linkCard.expires');
  });
});

describe('linkState', () => {
  it('reads the monitor, or the expiry when the store lacks it', () => {
    const now = Date.parse('2026-10-06T12:00:00Z');
    expect(linkState('webhook', undefined, now)).toBe('active');
    expect(linkState('approval', undefined, now)).toBe('pending');
    expect(linkState('approval', undefined, now, '2026-10-06T11:00:00Z')).toBe(
      'ended',
    );
    expect(linkState('webhook', monitor({ status: 'paused' }), now)).toBe(
      'paused',
    );
    expect(linkState('approval', monitor({ status: 'cancelled' }), now)).toBe(
      'ended',
    );
  });
});

function monitor(overrides: Partial<Monitor> = {}): Monitor {
  return {
    monitor_id: 'm-1',
    description: 'Deploy hook',
    status: 'active',
    source_type: 'webhook',
    watching: '',
    target: null,
    interval: null,
    interval_seconds: null,
    conversation_id: 'c1',
    agent_id: null,
    created_at: null,
    expires_at: null,
    next_check_at: null,
    last_checked_at: null,
    last_changed_at: null,
    last_woken_at: null,
    check_count: 0,
    wake_count: 0,
    max_wakes: 1,
    wakes_left: 1,
    last_error: null,
    paused_reason: null,
    approval_required: false,
    ...overrides,
  };
}
