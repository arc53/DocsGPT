import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { Provider } from 'react-redux';
import { BrowserRouter } from 'react-router-dom';

import apiClient from './api/client';
import userService from './api/services/userService';
import App from './App';
import { EventStreamProvider } from './events/EventStreamProvider';
import useDataInitializer from './hooks/useDataInitializer';
import en from './locale/en.json';
import { prefSlice } from './preferences/preferenceSlice';

// The auth guard runs before any of these pages or the app shell can mount.
const skipPage = vi.hoisted(() => () => ({ default: () => null }));
vi.mock('./admin', skipPage);
vi.mock('./agents', skipPage);
vi.mock('./agents/SharedAgentGate', skipPage);
vi.mock('./activity', skipPage);
vi.mock('./Navigation', skipPage);
vi.mock('./components/ActionButtons', skipPage);
vi.mock('./conversation/Conversation', skipPage);
vi.mock('./conversation/SharedConversation', () => ({
  SharedConversation: () => null,
}));
vi.mock('./settings', skipPage);
vi.mock('./settings/Teams', skipPage);
vi.mock('./hooks/useDataInitializer', () => ({ default: vi.fn() }));
vi.mock('./events/EventStreamProvider', () => ({
  EventStreamProvider: vi.fn(() => null),
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

it('offers a page retry instead of opening a deep link before the auth mode is known', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  vi.spyOn(userService, 'getConfig').mockResolvedValue({
    ok: false,
    status: 503,
  });
  const getMe = vi.spyOn(userService, 'getMe').mockResolvedValue({ ok: false });
  const reload = vi
    .spyOn(window.location, 'reload')
    .mockImplementation(() => undefined);
  const page = '/settings/access?tab=users#help';
  window.history.replaceState(null, '', page);
  const store = configureStore({ reducer: { preference: prefSlice.reducer } });
  const container = document.createElement('div');
  const root = createRoot(container);
  try {
    await act(async () =>
      root.render(
        <Provider store={store}>
          <BrowserRouter>
            <App />
          </BrowserRouter>
        </Provider>,
      ),
    );
    const alert = container.querySelector('[role="alert"]');
    expect(alert?.querySelector('h1')?.textContent).toBe(
      en.auth.configLoadError,
    );
    expect(getMe).not.toHaveBeenCalled();
    expect(useDataInitializer).toHaveBeenCalledWith(true, null);
    expect(
      vi.mocked(useDataInitializer).mock.calls.every(([blocked]) => blocked),
    ).toBe(true);
    expect(EventStreamProvider).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
    const retry = alert?.querySelector('button');
    expect(retry?.textContent).toBe(en.retry);
    act(() => retry?.click());
    expect(reload).toHaveBeenCalledTimes(1);
    expect(window.location.href).toBe(window.location.origin + page);
  } finally {
    act(() => root.unmount());
    window.history.replaceState(null, '', '/');
    localStorage.clear();
    vi.restoreAllMocks();
  }
});

describe('an account deactivated mid-session', () => {
  const open = async (authType: string) => {
    vi.spyOn(userService, 'getConfig').mockResolvedValue({
      ok: true,
      json: async () => ({ auth_type: authType }),
    });
    vi.spyOn(userService, 'getMe').mockResolvedValue({ ok: false });
    window.history.replaceState(null, '', '/');
    const payload = btoa(
      JSON.stringify({ sub: 'alice', exp: Date.now() / 1000 + 3600 }),
    );
    localStorage.setItem('authToken', `h.${payload}.s`);
    const store = configureStore({
      reducer: { preference: prefSlice.reducer },
      preloadedState: {
        preference: {
          ...prefSlice.getInitialState(),
          token: `h.${payload}.s`,
        },
      },
    });
    const container = document.createElement('div');
    const root = createRoot(container);
    await act(async () =>
      root.render(
        <Provider store={store}>
          <BrowserRouter>
            <App />
          </BrowserRouter>
        </Provider>,
      ),
    );
    return { container, close: () => act(() => root.unmount()) };
  };

  const answer = async (body: object) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify(body), { status: 403 })),
    );
    await act(async () => {
      await apiClient.get('/api/anything', 'token');
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  };

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it('replaces the app with the reason and a retry', async () => {
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    const { container, close } = await open('simple_jwt');
    await answer({ error: 'workspace_role_required' });
    expect(container.textContent).not.toContain(en.auth.accountDisabled);
    await answer({ error: 'account_deactivated' });
    const alert = container.querySelector('[role="alert"]');
    expect(alert?.querySelector('h1')?.textContent).toBe(
      en.auth.accountDisabled,
    );
    act(() => alert?.querySelector('button')?.click());
    expect(reload).toHaveBeenCalledTimes(1);
    close();
  });

  it('offers to sign in again with SSO', async () => {
    const { container, close } = await open('oidc');
    expect(container.querySelector('[data-testid="oidc-signin"]')).toBeNull();
    await answer({ error: 'account_deactivated' });
    expect(container.textContent).toContain(en.auth.accountDisabled);
    expect(
      container.querySelector('[data-testid="oidc-signin"]'),
    ).not.toBeNull();
    close();
  });
});
