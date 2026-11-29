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
