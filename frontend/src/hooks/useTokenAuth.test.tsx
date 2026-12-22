import { configureStore } from '@reduxjs/toolkit';
import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

const service = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getMe: vi.fn(),
  exchangeOidcCode: vi.fn(),
  refreshOidcSession: vi.fn(),
}));
vi.mock('../api/services/userService', () => ({ default: service }));
vi.mock('../backgroundJobs/webPush', () => ({
  forgetPushSubscription: async () => undefined,
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/** A session token for `sub` that is due for renewal (five minutes left). */
const token = (sub: string, iat = 1, remaining = 300, oidcSub = sub) => {
  const payload = {
    sub,
    oidc_sub: oidcSub,
    iat,
    exp: Math.floor(Date.now() / 1000) + remaining,
  };
  return `h.${btoa(JSON.stringify(payload)).replace(/=+$/, '')}.s`;
};

let container: HTMLDivElement;
let root: Root;

const now = () => Math.floor(Date.now() / 1000);
const advance = async (ms: number) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};
const replace = () =>
  vi.spyOn(window.location, 'replace').mockImplementation(() => undefined);

beforeEach(() => {
  vi.useFakeTimers({ now: new Date('2026-12-21T12:00:00Z') });
  window.history.replaceState(null, '', '/');
  service.exchangeOidcCode.mockReset();
  service.getConfig.mockResolvedValue({
    json: async () => ({ auth_type: 'oidc' }),
  });
  service.getMe
    .mockReset()
    .mockResolvedValue({ ok: true, json: async () => ({}) });
  service.refreshOidcSession
    .mockReset()
    .mockResolvedValue({ ok: false, status: 503 });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  localStorage.clear();
  sessionStorage.clear();
  window.history.replaceState(null, '', '/');
  vi.useRealTimers();
  vi.restoreAllMocks();
});

let auth: ReturnType<typeof import('./useTokenAuth').default>;

const start = async (current: string | null, stored = current) => {
  // Renewal state is kept per module: each test starts with none.
  vi.resetModules();
  const { prefSlice } = await import('../preferences/preferenceSlice');
  const { default: useTokenAuth } = await import('./useTokenAuth');
  function Auth() {
    auth = useTokenAuth();
    return null;
  }
  const store = configureStore({ reducer: { preference: prefSlice.reducer } });
  store.dispatch(prefSlice.actions.setToken(current));
  // Another tab renewed, or signed in as someone else, since.
  if (stored) localStorage.setItem('authToken', stored);
  else localStorage.removeItem('authToken');
  await act(async () => {
    root.render(
      <Provider store={store}>
        <StrictMode>
          <Auth />
        </StrictMode>
      </Provider>,
    );
  });
  await advance(0);
  return store;
};

describe('renewing a session another tab already replaced', () => {
  it("reloads when the stored session is another person's, so nothing of the last one's stays", async () => {
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    const current = token('alice');
    const store = await start(current, token('bob'));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
    // Not taken over in place: the reload starts from the stored session.
    expect(store.getState().preference.token).toBe(current);
  });

  it("takes the same person's renewed session over in place", async () => {
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    const renewed = token('alice', 2);
    const store = await start(token('alice'), renewed);
    expect(reload).not.toHaveBeenCalled();
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
    expect(store.getState().preference.token).toBe(renewed);
  });
});

describe('OIDC sign-in and return navigation', () => {
  it('remembers the path, query and fragment for this tab', async () => {
    const redirect = replace();
    const page = '/agents/abc?workspace=42#details';
    window.history.replaceState(null, '', page);
    await start(null);
    expect(redirect).toHaveBeenCalledTimes(1);
    expect(redirect).toHaveBeenCalledWith(
      expect.stringMatching(/\/api\/auth\/oidc\/login$/),
    );
    expect(sessionStorage.getItem('oidc_return_to')).toBe(page);
  });

  it('exchanges the code once and returns to the original page exactly once', async () => {
    const redirect = replace();
    const page = '/agents/abc?workspace=42#details';
    sessionStorage.setItem('oidc_return_to', page);
    sessionStorage.setItem('oidc_login_attempted', '1');
    window.history.replaceState(null, '', '/#oidc_code=one-time');
    const fresh = token('alice', now(), 3600);
    service.exchangeOidcCode.mockResolvedValue({
      ok: true,
      json: async () => ({ token: fresh }),
    });
    await start(null);
    expect(service.exchangeOidcCode).toHaveBeenCalledTimes(1);
    expect(service.exchangeOidcCode).toHaveBeenCalledWith('one-time');
    expect(redirect).toHaveBeenCalledTimes(1);
    expect(redirect).toHaveBeenCalledWith(page);
    expect(localStorage.getItem('authToken')).toBe(fresh);
    expect(sessionStorage.getItem('oidc_return_to')).toBeNull();
    expect(sessionStorage.getItem('oidc_login_attempted')).toBeNull();
    expect(window.location.hash).toBe('');
  });

  it.each(['auth_unavailable', 'account_disabled', 'not_authorized'])(
    'keeps the return page across an explicit retry after %s',
    async (reason) => {
      const redirect = replace();
      const page = '/conversation/abc?param=test#reply';
      sessionStorage.setItem('oidc_return_to', page);
      sessionStorage.setItem('oidc_login_attempted', '1');
      window.history.replaceState(null, '', '/#oidc_error=' + reason);
      await start(null);
      expect(auth.oidcFailed).toBe(true);
      expect(auth.oidcErrorCode).toBe(reason);
      expect(window.location.hash).toBe('');
      expect(redirect).not.toHaveBeenCalled();
      act(() => auth.retryOidcLogin());
      expect(redirect).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem('oidc_return_to')).toBe(page);
    },
  );

  it.each([
    '//other.test/stolen',
    '/\\other.test/stolen',
    'https://other.test',
    '/#oidc_code=replay',
  ])('declines unsafe or recursive return target %s', async (page) => {
    const redirect = replace();
    sessionStorage.setItem('oidc_return_to', page);
    window.history.replaceState(null, '', '/#oidc_code=one-time');
    const fresh = token('alice', now(), 3600);
    service.exchangeOidcCode.mockResolvedValue({
      ok: true,
      json: async () => ({ token: fresh }),
    });
    const store = await start(null);
    expect(redirect).not.toHaveBeenCalled();
    expect(store.getState().preference.token).toBe(fresh);
    expect(window.location.hash).toBe('');
  });

  it('offers a manual retry on a temporary handoff failure without looping', async () => {
    const redirect = replace();
    sessionStorage.setItem('oidc_login_attempted', '1');
    sessionStorage.setItem('oidc_return_to', '/activity');
    window.history.replaceState(null, '', '/#oidc_code=one-time');
    service.exchangeOidcCode.mockResolvedValue({ ok: false, status: 503 });
    await start(null);
    expect(auth.oidcFailed).toBe(true);
    expect(auth.oidcErrorCode).toBe('auth_unavailable');
    expect(redirect).not.toHaveBeenCalled();
    expect(sessionStorage.getItem('oidc_return_to')).toBe('/activity');
  });

  it('does not start another automatic login for an already expired handoff', async () => {
    const redirect = replace();
    window.history.replaceState(null, '', '/#oidc_code=too-late');
    sessionStorage.setItem('oidc_login_attempted', '1');
    const expired = token('alice', now() - 600, -1);
    service.exchangeOidcCode.mockResolvedValue({
      ok: true,
      json: async () => ({ token: expired }),
    });
    await start(null);
    expect(redirect).not.toHaveBeenCalled();
    expect(auth.oidcFailed).toBe(true);
    expect(localStorage.getItem('authToken')).toBeNull();
  });
});
