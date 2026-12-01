import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const service = vi.hoisted(() => ({
  getAdminsTold: vi.fn(),
  tellAdmins: vi.fn(),
}));
vi.mock('../api/services/connectorsService', () => ({ default: service }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import TellAdmins from './TellAdmins';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('TellAdmins', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    service.getAdminsTold.mockReset().mockResolvedValue({ success: true });
    service.tellAdmins.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = () =>
    act(async () =>
      root.render(
        <Provider
          store={configureStore({
            reducer: { preference: () => ({ token: 'tok' }) },
          })}
        >
          <TellAdmins connectionId="k1" />
        </Provider>,
      ),
    );
  const link = () => container.querySelector('button') as HTMLButtonElement;

  it('says so when the Admins could not be told, and keeps the link', async () => {
    service.tellAdmins.mockRejectedValue(new Error('offline'));
    await render();
    await act(async () => link().click());
    expect(container.querySelector('[role="alert"]')!.textContent).toBe(
      'conversation.toolApproval.tellAdminsFailed',
    );
    expect(link().disabled).toBe(false);

    service.tellAdmins.mockResolvedValue({ success: false });
    await act(async () => link().click());
    expect(container.querySelector('[role="alert"]')).not.toBeNull();
  });

  it('gives the link back once the tell no longer holds, without a reload', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      service.getAdminsTold.mockResolvedValue({
        success: true,
        told_at: new Date(Date.now() - 86_340_000).toISOString(),
        told_until: new Date(Date.now() + 60_000).toISOString(),
      });
      await render();
      expect(container.querySelector('[role="status"]')).not.toBeNull();
      expect(container.querySelector('button')).toBeNull();
      await act(async () => vi.advanceTimersByTime(61_000));
      expect(container.querySelector('[role="status"]')).toBeNull();
      expect(link().textContent).toBe('conversation.toolApproval.tellAdmins');
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    [
      'fails',
      () => service.getAdminsTold.mockRejectedValue(new Error('offline')),
    ],
    [
      'is refused',
      () => service.getAdminsTold.mockResolvedValue({ success: false }),
    ],
  ])(
    'gives the link back for a saved tell from days ago when the read %s',
    async (_, failRead) => {
      failRead();
      await act(async () =>
        root.render(
          <Provider
            store={configureStore({
              reducer: { preference: () => ({ token: 'tok' }) },
            })}
          >
            <TellAdmins
              connectionId="k1"
              toldAt={new Date(Date.now() - 3 * 86_400_000).toISOString()}
            />
          </Provider>,
        ),
      );
      expect(container.querySelector('[role="status"]')).toBeNull();
      expect(link().textContent).toBe('conversation.toolApproval.tellAdmins');
    },
  );

  it('announces that the Admins were told', async () => {
    service.tellAdmins.mockResolvedValue({
      success: true,
      told_at: new Date().toISOString(),
    });
    await render();
    await act(async () => link().click());
    expect(container.querySelector('[role="status"]')!.textContent).toBe(
      'conversation.toolApproval.adminsTold',
    );
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });
});
