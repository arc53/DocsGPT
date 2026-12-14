import { createInstance } from 'i18next';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import en from '../locale/en.json';
import { formatTimestamp } from '../utils/dateTimeUtils';
import DeviceAuditList from './DeviceAuditList';

const i18n = createInstance();
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: i18n.t.bind(i18n) }),
}));

const listAudit = vi.hoisted(() => vi.fn());
vi.mock('../api/services/devicesService', () => ({
  default: { listAudit: (...a: unknown[]) => listAudit(...a) },
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const entry = (id: number) => ({
  id,
  command: `ls ${id}`,
  decision: 'dispatched',
  approval_mode: 'ask',
  exit_code: 0,
  duration_ms: 38,
  created_at: '2026-09-30T09:00:00Z',
});
const page = Array.from({ length: 50 }, (_, i) => entry(100 - i));

describe('DeviceAuditList', () => {
  let container: HTMLDivElement;
  let root: Root;
  let reachEnd: () => void;

  beforeAll(async () => {
    await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  });

  beforeEach(() => {
    listAudit.mockReset();
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(cb: (entries: { isIntersecting: boolean }[]) => void) {
          reachEnd = () => cb([{ isIntersecting: true }]);
        }
        observe() {}
        disconnect() {}
      },
    );
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const render = async (deviceId = 'd1') => {
    await act(async () =>
      root.render(<DeviceAuditList deviceId={deviceId} token="t" />),
    );
  };

  it('asks for the newest 50 commands and caps them in a keyboard-accessible inner scroller', async () => {
    listAudit.mockResolvedValue({ entries: page });
    await render();
    expect(listAudit).toHaveBeenCalledWith('d1', 't', 50, 0);
    const scroller = container.querySelector<HTMLElement>('[role="region"]')!;
    expect(scroller.tabIndex).toBe(0);
    expect(scroller.getAttribute('aria-label')).toBe('Recent commands');
    expect(scroller.className).toContain('max-h-[45svh]');
    expect(scroller.className).toContain('scrollbar-overlay');
    expect(scroller.querySelectorAll('[data-slot="list-rows"]')).toHaveLength(
      1,
    );
    expect(scroller.querySelectorAll('[data-slot="list-row"]')).toHaveLength(
      50,
    );
    expect(
      scroller
        .closest('[data-slot="card"]')
        ?.nextElementSibling?.getAttribute('data-slot'),
    ).toBe('load-more-status');
  });

  it('says there is no activity yet', async () => {
    listAudit.mockResolvedValue({ entries: [] });
    await render();
    expect(container.textContent).toContain(en.settings.devices.auditEmpty);
  });

  it('a failed first load offers Try again instead of "no activity"', async () => {
    listAudit.mockRejectedValueOnce(new Error('down'));
    listAudit.mockResolvedValue({ entries: [entry(1)] });
    await render();
    expect(container.textContent).not.toContain(en.settings.devices.auditEmpty);
    const error = container.querySelector(
      '[role="alert"][data-variant="destructive"]',
    );
    expect(error?.textContent).toContain("Couldn't load recent commands.");
    const retry = error!.querySelector('button')!;
    expect(retry.textContent).toBe('Try again');
    expect(retry.dataset.variant).toBe('link');
    await act(async () => retry.click());
    expect(container.querySelectorAll('li')).toHaveLength(1);
  });

  it('keeps pages on later failures and resumes from the same offset', async () => {
    listAudit
      .mockResolvedValueOnce({ entries: page })
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValueOnce({ entries: [entry(50)] });
    await render();
    await act(async () => reachEnd());
    expect(container.querySelectorAll('li')).toHaveLength(50);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    const status = container.querySelector('[data-slot="load-more-status"]')!;
    expect(status.textContent).toContain(en.pagination.olderFailed);
    await act(async () => status.querySelector('button')!.click());
    expect(listAudit.mock.calls.slice(1)).toEqual([
      ['d1', 't', 50, 50],
      ['d1', 't', 50, 50],
    ]);
    expect(container.querySelectorAll('li')).toHaveLength(51);
    expect(container.querySelector('li:last-child code')?.textContent).toBe(
      'ls 50',
    );
  });

  it('ignores a late page after changing devices', async () => {
    let finish!: () => void;
    listAudit
      .mockResolvedValueOnce({ entries: page })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = () => resolve({ entries: [entry(50)] });
          }),
      )
      .mockResolvedValueOnce({ entries: [entry(1)] });
    await render();
    await act(async () => reachEnd());
    await render('d2');
    expect(listAudit).toHaveBeenLastCalledWith('d2', 't', 50, 0);
    await act(async () => finish());
    expect(container.querySelectorAll('li')).toHaveLength(1);
    expect(container.querySelector('code')?.textContent).toBe('ls 1');
  });

  it('keeps long, multiline commands and zero results, and never prints internal state or raw errors', async () => {
    const command = 'git status\n  ls ' + 'x'.repeat(500);
    listAudit.mockResolvedValue({
      entries: [
        { ...entry(4), command, duration_ms: 0 },
        {
          ...entry(3),
          command: null,
          exit_code: null,
          duration_ms: null,
          created_at: null,
        },
        {
          ...entry(2),
          decision: 'unknown',
          exit_code: 127,
          error: 'action denied by server',
        },
        { ...entry(1), approval_mode: 'full', error: 'DENIED' },
      ],
    });
    await render();
    const rows = container.querySelectorAll('li');
    expect(rows[0].querySelector('code')?.textContent).toBe(command);
    expect(rows[0].querySelector('code')?.className).toContain(
      'whitespace-pre-wrap',
    );
    expect(rows[0].textContent).toContain('Exit 0');
    expect(rows[0].textContent).toContain('0 ms');
    expect(rows[0].querySelector('time')?.textContent).toBe(
      formatTimestamp(entry(4).created_at),
    );
    expect(rows[1].querySelector('code')?.textContent).toBe('—');
    expect(rows[1].textContent).toContain('Exit —');
    expect(rows[1].textContent).toContain('Duration —');
    expect(rows[1].textContent?.match(/—/g)).toHaveLength(4);
    expect(rows[2].textContent).toContain('Exit 127');
    expect(rows[3].textContent).toContain('38 ms');
    expect(container.textContent).not.toMatch(
      /approved|denied|unknown|dispatched|full|ask|decision/i,
    );
  });

  it.each([
    { decision: 'dispatched', error: 'denied' },
    { decision: 'denied', error: null },
  ])(
    'reports only an explicit denial from $decision / $error',
    async (outcome) => {
      listAudit.mockResolvedValue({
        entries: [
          { ...entry(1), ...outcome, exit_code: null, duration_ms: null },
        ],
      });
      await render();
      expect(container.textContent).toContain('Denied');
      expect(container.textContent).toContain('Exit —');
      expect(container.textContent).not.toContain('dispatched');
    },
  );
});
