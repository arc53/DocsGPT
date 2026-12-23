import { configureStore } from '@reduxjs/toolkit';
import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { BrowserRouter, useLocation } from 'react-router-dom';

const service = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getMe: vi.fn(),
  getNewToken: vi.fn(),
  exchangeOidcCode: vi.fn(),
  refreshOidcSession: vi.fn(),
}));
vi.mock('../api/services/userService', () => ({ default: service }));
vi.mock('../backgroundJobs/webPush', () => ({
  // Hold the logout navigation while checking for late renewal writes.
  forgetPushSubscription: () => new Promise(() => undefined),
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
  service.getNewToken.mockReset();
  service.getConfig.mockReset().mockResolvedValue({
    ok: true,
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

const start = async (current: string | null, stored = current, mounts = 1) => {
  // Each document starts with a fresh router and module-level renewal state.
  act(() => root.render(null));
  vi.resetModules();
  const { prefSlice } = await import('../preferences/preferenceSlice');
  const { default: useTokenAuth } = await import('./useTokenAuth');
  function Auth() {
    auth = useTokenAuth();
    return useLocation().hash;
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
          <BrowserRouter>
            {Array.from({ length: mounts }, (_, i) => (
              <Auth key={i} />
            ))}
          </BrowserRouter>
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
    const renewed = token('alice', now());
    const store = await start(token('alice'), renewed);
    expect(reload).not.toHaveBeenCalled();
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
    expect(store.getState().preference.token).toBe(renewed);
  });

  it('only renews the stored session when both are already due', async () => {
    const other = token('alice', now() - 3600);
    const store = await start(token('alice'), other);
    expect(store.getState().preference.token).toBe(other);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    expect(service.refreshOidcSession).toHaveBeenCalledWith(
      other,
      expect.any(AbortSignal),
    );
  });
});

describe('loading the authentication mode', () => {
  it.each(['503', 'offline', 'missing mode', 'unknown mode'])(
    'keeps a deep link on a retry screen when config returns %s',
    async (failure) => {
      const redirect = replace();
      vi.spyOn(console, 'error').mockImplementation(() => undefined);
      const page = '/settings/access?tab=users#help';
      window.history.replaceState(null, '', page);
      if (failure === 'offline') {
        service.getConfig.mockRejectedValue(new Error('offline'));
      } else {
        service.getConfig.mockResolvedValue({
          ok: failure !== '503',
          status: failure === '503' ? 503 : 200,
          json: async () =>
            failure === 'unknown mode' ? { auth_type: 'unknown' } : {},
        });
      }
      const store = await start(null);
      expect(service.getMe).not.toHaveBeenCalled();
      expect(store.getState().preference.rolesResolved).toBe(false);
      expect(auth.authType).toBeNull();
      expect(auth.authConfigFailed).toBe(true);
      expect(auth.isAuthLoading).toBe(true);
      expect(auth.oidcFailed).toBe(false);
      expect(redirect).not.toHaveBeenCalled();
      expect(sessionStorage.getItem('oidc_return_to')).toBeNull();

      // Retry reloads the same page, including the query and fragment.
      service.getConfig.mockResolvedValue({
        ok: true,
        json: async () => ({ auth_type: 'oidc' }),
      });
      await start(null);
      expect(auth.authConfigFailed).toBe(false);
      expect(redirect).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem('oidc_return_to')).toBe(page);
      expect(service.getMe).not.toHaveBeenCalled();
    },
  );

  it('leaves a stored token untouched while the auth mode is unknown', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    service.getConfig.mockResolvedValue({ ok: false, status: 503 });
    const current = token('alice');
    await start(current);
    expect(auth.authConfigFailed).toBe(true);
    expect(service.getMe).not.toHaveBeenCalled();
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
    expect(localStorage.getItem('authToken')).toBe(current);
  });

  it.each([null, 'none'])(
    'loads anonymous roles once the server confirms no auth with %s',
    async (authType) => {
      service.getConfig.mockResolvedValue({
        ok: true,
        json: async () => ({ auth_type: authType }),
      });
      await start(null);
      expect(auth.authType).toBe('none');
      expect(auth.authConfigFailed).toBe(false);
      expect(auth.isAuthLoading).toBe(false);
      expect(service.getMe).toHaveBeenCalledExactlyOnceWith(null);
    },
  );

  it('waits for a shared token after config confirms simple JWT auth', async () => {
    service.getConfig.mockResolvedValue({
      ok: true,
      json: async () => ({ auth_type: 'simple_jwt' }),
    });
    await start(null);
    expect(auth.showTokenModal).toBe(true);
    expect(service.getMe).not.toHaveBeenCalled();
    await act(async () => auth.handleTokenSubmit('shared'));
    expect(service.getMe).toHaveBeenCalledExactlyOnceWith('shared');
  });

  it('uses a generated token after config confirms session JWT auth', async () => {
    service.getConfig.mockResolvedValue({
      ok: true,
      json: async () => ({ auth_type: 'session_jwt' }),
    });
    service.getNewToken.mockResolvedValue(renewedResponse('session'));
    await start(null);
    expect(service.getNewToken).toHaveBeenCalledTimes(1);
    expect(service.getMe).toHaveBeenCalledExactlyOnceWith('session');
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

  it('finishes sign-in in place when only the original fragment changes', async () => {
    const redirect = replace();
    window.history.replaceState(null, '', '/#help');
    await start(null);
    expect(sessionStorage.getItem('oidc_return_to')).toBe('/#help');

    window.history.replaceState(null, '', '/#oidc_code=one-time');
    const fresh = token('alice', now(), 3600);
    service.exchangeOidcCode.mockResolvedValue(renewedResponse(fresh));
    const store = await start(null);
    expect(store.getState().preference.token).toBe(fresh);
    expect(auth.isAuthLoading).toBe(false);
    expect(service.getMe).toHaveBeenCalledExactlyOnceWith(fresh);
    expect(window.location.hash).toBe('#help');
    expect(container.textContent).toBe('#help');
    expect(sessionStorage.getItem('oidc_return_to')).toBeNull();
    expect(sessionStorage.getItem('oidc_login_attempted')).toBeNull();
    expect(redirect).toHaveBeenCalledTimes(1); // Only the initial sign-in.
  });

  it('finishes a same-document return even if Redux already has the token', async () => {
    const redirect = replace();
    sessionStorage.setItem('oidc_return_to', '/app?workspace=42#help');
    window.history.replaceState(null, '', '/app?workspace=42#oidc_code=once');
    const fresh = token('alice', now(), 3600);
    service.exchangeOidcCode.mockResolvedValue(renewedResponse(fresh));
    await start(fresh);
    expect(auth.isAuthLoading).toBe(false);
    expect(window.location.hash).toBe('#help');
    expect(container.textContent).toBe('#help');
    expect(service.getMe).toHaveBeenCalledExactlyOnceWith(fresh);
    expect(redirect).not.toHaveBeenCalled();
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

  it.each(['offline', '503'])(
    'keeps the callback on a retry screen if configuration is %s',
    async (failure) => {
      const redirect = replace();
      vi.spyOn(console, 'error').mockImplementation(() => undefined);
      sessionStorage.setItem('oidc_login_attempted', '1');
      sessionStorage.setItem('oidc_return_to', '/agents/abc#details');
      window.history.replaceState(null, '', '/#oidc_code=unused');
      if (failure === 'offline')
        service.getConfig.mockRejectedValue(new Error('offline'));
      else
        service.getConfig.mockResolvedValue({
          ok: false,
          status: 503,
          json: async () => ({ error: 'unavailable' }),
        });
      await start(null);
      expect(auth.oidcFailed).toBe(true);
      expect(auth.oidcErrorCode).toBe('auth_unavailable');
      expect(window.location.hash).toBe('');
      expect(service.exchangeOidcCode).not.toHaveBeenCalled();
      expect(service.getMe).not.toHaveBeenCalled();
      expect(redirect).not.toHaveBeenCalled();
      act(() => auth.retryOidcLogin());
      expect(redirect).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem('oidc_return_to')).toBe(
        '/agents/abc#details',
      );
    },
  );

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

const storeInOtherTab = (value: string | null) => {
  if (value) localStorage.setItem('authToken', value);
  else localStorage.removeItem('authToken');
  window.dispatchEvent(
    new StorageEvent('storage', { key: 'authToken', newValue: value }),
  );
};

const renewedResponse = (next: string) => ({
  ok: true,
  json: async () => ({ token: next }),
});

describe('OIDC renewal timing', () => {
  it.each(['/#help', '/settings/access?tab=users#help'])(
    'does not repeat sign-in at %s when the browser is 16 seconds ahead of a 20-second handoff',
    async (page) => {
      const redirect = replace();
      sessionStorage.setItem('oidc_login_attempted', '1');
      sessionStorage.setItem('oidc_return_to', page);
      window.history.replaceState(null, '', '/#oidc_code=one-time');
      const fresh = token('alice', now() - 16, 4);
      service.exchangeOidcCode.mockResolvedValue(renewedResponse(fresh));
      service.refreshOidcSession.mockResolvedValue({ ok: false, status: 401 });
      await start(null);
      if (page.startsWith('/settings')) {
        expect(redirect).toHaveBeenCalledExactlyOnceWith(page);
        redirect.mockClear();
        window.history.replaceState(null, '', page);
        await start(fresh, fresh, 3);
      }
      expect(service.refreshOidcSession).not.toHaveBeenCalled();
      expect(auth.token).toBe(fresh);
      await advance(2999);
      expect(service.refreshOidcSession).not.toHaveBeenCalled();
      await advance(1);
      expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
      expect(redirect).not.toHaveBeenCalled();
      expect(auth.token).toBeNull();
      expect(auth.oidcFailed).toBe(true);
      expect(localStorage.getItem('authToken')).toBeNull();
      act(() => auth.retryOidcLogin());
      expect(redirect).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem('oidc_return_to')).toBe(page);
    },
  );

  it('keeps an expiring handoff from bouncing straight back to login on a slow return', async () => {
    const redirect = replace();
    const page = '/settings/access';
    sessionStorage.setItem('oidc_return_to', page);
    window.history.replaceState(null, '', '/#oidc_code=one-time');
    const fresh = token('alice', now() - 16, 4);
    service.exchangeOidcCode.mockResolvedValue(renewedResponse(fresh));
    await start(null);
    await advance(6000);
    window.history.replaceState(null, '', page);
    await start(fresh);
    expect(redirect).toHaveBeenCalledExactlyOnceWith(page);
    expect(auth.oidcFailed).toBe(true);
    expect(auth.token).toBeNull();
    expect(service.getMe).not.toHaveBeenCalled();
  });

  it('retries a 503 halfway through the last five seconds of a short session', async () => {
    const redirect = replace();
    const current = token('alice', now(), 20);
    const next = token('alice', now(), 3600);
    service.refreshOidcSession
      .mockResolvedValueOnce({ ok: false, status: 503 })
      .mockResolvedValueOnce(renewedResponse(next));
    const store = await start(current);
    await advance(17_499);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    expect(store.getState().preference.token).toBe(current);
    await advance(1);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
    expect(store.getState().preference.token).toBe(next);
    expect(redirect).not.toHaveBeenCalled();
  });

  it('spaces out successful short renewals even with the browser clock ahead', async () => {
    const current = token('alice', now(), 20);
    service.refreshOidcSession.mockImplementation(async () =>
      renewedResponse(token('alice', now() - 16, 4)),
    );
    await start(current);
    await advance(15_000);
    await advance(2999);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
  });

  it('makes one final retry even if the first 503 arrives just before expiry', async () => {
    const redirect = replace();
    const first = Promise.withResolvers<unknown>();
    service.refreshOidcSession.mockReturnValueOnce(first.promise);
    await start(token('alice', now(), 20));
    await advance(19_600);
    await act(async () => first.resolve({ ok: false, status: 503 }));
    await advance(399);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
    expect(redirect).not.toHaveBeenCalled();
    await advance(1);
    expect(redirect).toHaveBeenCalledTimes(1);
  });

  it.each([300, 20])(
    'waits for most of a fresh %i-second session before a 401 starts a new sign-in',
    async (lifetime) => {
      const redirect = replace();
      const page = '/agents/abc?workspace=42#details';
      window.history.replaceState(null, '', page);
      const current = token('alice', now(), lifetime);
      service.refreshOidcSession.mockResolvedValue({ ok: false, status: 401 });
      const store = await start(current, current, 3);
      expect(redirect).not.toHaveBeenCalled();
      await advance(lifetime * 750 - 1);
      expect(service.refreshOidcSession).not.toHaveBeenCalled();
      expect(store.getState().preference.token).toBe(current);
      await advance(1);
      expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
      expect(redirect).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem('oidc_return_to')).toBe(page);
      expect(localStorage.getItem('authToken')).toBeNull();
      expect(store.getState().preference.token).toBeNull();
      expect(store.getState().preference.rolesResolved).toBe(false);
    },
  );

  it('does not immediately repeat a fallback after the next short sign-in', async () => {
    const redirect = replace();
    const page = '/settings/access';
    window.history.replaceState(null, '', page);
    service.refreshOidcSession.mockResolvedValue({ ok: false, status: 401 });
    await start(token('alice', now(), 300));
    await advance(225_000);
    expect(redirect).toHaveBeenCalledTimes(1);

    // A new document at the callback, then the original page after the redirect.
    const fresh = token('alice', now(), 300);
    window.history.replaceState(null, '', '/#oidc_code=next');
    service.exchangeOidcCode.mockResolvedValue(renewedResponse(fresh));
    await start(null);
    expect(redirect).toHaveBeenLastCalledWith(page);
    window.history.replaceState(null, '', page);
    await start(fresh);
    await advance(220_000);
    expect(redirect).toHaveBeenCalledTimes(2);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    await advance(5000);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
    expect(redirect).toHaveBeenCalledTimes(3);
  });

  it('renews a long session fifteen minutes before expiry and schedules the replacement', async () => {
    const current = token('alice', now(), 28_800);
    service.refreshOidcSession.mockImplementation(async () =>
      renewedResponse(token('alice', now(), 300)),
    );
    const store = await start(current, current, 3);
    await advance(27_899_999);
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
    await advance(1);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    expect(store.getState().preference.token).toBe(token('alice', now(), 300));
    await advance(225_000);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
    expect(service.getMe).toHaveBeenCalledTimes(3);
  });

  it.each(['offline', 'unavailable', 'malformed'])(
    'keeps the session through a temporary %s response and retries before expiry',
    async (failure) => {
      const redirect = replace();
      const current = token('alice', now(), 120);
      if (failure === 'offline')
        service.refreshOidcSession.mockRejectedValueOnce(new Error('network'));
      else if (failure === 'malformed')
        service.refreshOidcSession.mockResolvedValueOnce({
          ok: true,
          json: async () => ({}),
        });
      else
        service.refreshOidcSession.mockResolvedValueOnce({
          ok: false,
          status: 503,
        });
      const next = token('alice', now(), 3600);
      service.refreshOidcSession.mockResolvedValueOnce(renewedResponse(next));
      const store = await start(current);
      await advance(90_000);
      expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
      expect(localStorage.getItem('authToken')).toBe(current);
      expect(store.getState().preference.token).toBe(current);
      await advance(25_000);
      expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
      expect(store.getState().preference.token).toBe(next);
      expect(redirect).not.toHaveBeenCalled();
    },
  );

  it.each(['no refresh token', 'persistent outage', 'stalled request'])(
    'falls back at actual expiry after %s',
    async (cause) => {
      const redirect = replace();
      if (cause === 'no refresh token')
        service.refreshOidcSession.mockResolvedValue({
          ok: false,
          status: 404,
        });
      if (cause === 'stalled request')
        service.refreshOidcSession.mockReturnValue(
          new Promise(() => undefined),
        );
      const current = token('alice', now(), 60);
      await start(current);
      await advance(59_999);
      expect(redirect).not.toHaveBeenCalled();
      expect(localStorage.getItem('authToken')).toBe(current);
      await advance(1);
      expect(redirect).toHaveBeenCalledTimes(1);
      expect(localStorage.getItem('authToken')).toBeNull();
      if (cause !== 'persistent outage')
        expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    },
  );

  it('cancels a retry when the last subscriber unmounts', async () => {
    await start(token('alice'));
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
    act(() => root.render(null));
    await advance(60_000);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
  });

  it('refuses a changed provider subject in a successful renewal', async () => {
    const redirect = replace();
    service.refreshOidcSession.mockResolvedValue(
      renewedResponse(token('alice', now(), 300, 'other')),
    );
    const store = await start(token('alice'));
    expect(localStorage.getItem('authToken')).toBeNull();
    expect(store.getState().preference.token).toBeNull();
    expect(redirect).toHaveBeenCalledTimes(1);
  });

  it('rechecks a long timeout without renewing weeks early', async () => {
    await start(token('alice', now(), 60 * 86400));
    await advance(2 ** 31 - 1);
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
  });
});

describe('concurrent OIDC tabs', () => {
  it('shares the short handoff timing with a tab that adopts the new token', async () => {
    const redirect = replace();
    const store = await start(token('alice', now(), 3600));
    const { storeOidcSession } = await import('./oidcRenewal');
    const fresh = token('alice', now() - 16, 4);
    storeOidcSession(fresh);
    await act(async () => storeInOtherTab(fresh));
    expect(store.getState().preference.token).toBe(fresh);
    await advance(2999);
    expect(service.refreshOidcSession).not.toHaveBeenCalled();
    await advance(1000);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
    expect(redirect).not.toHaveBeenCalled();
    await advance(1);
    expect(store.getState().preference.token).toBeNull();
    expect(auth.oidcFailed).toBe(true);
    expect(redirect).not.toHaveBeenCalled();
  });

  it('resets the previous account at the original fragment when another tab signs in', async () => {
    const redirect = replace();
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    sessionStorage.setItem('oidc_return_to', '/#help');
    window.history.replaceState(null, '', '/#oidc_error=auth_unavailable');
    await start(null);
    expect(auth.oidcFailed).toBe(true);
    await act(async () => storeInOtherTab(token('bob', now(), 300)));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(window.location.hash).toBe('#help');
    expect(redirect).not.toHaveBeenCalled();
  });

  it('adopts a storage event even after losing the refresh token race with a 404', async () => {
    service.refreshOidcSession.mockResolvedValue({ ok: false, status: 404 });
    const store = await start(token('alice'));
    const fresh = token('alice', now(), 300);
    await act(async () => storeInOtherTab(fresh));
    expect(store.getState().preference.token).toBe(fresh);
    await advance(225_000);
    expect(service.refreshOidcSession).toHaveBeenCalledTimes(2);
  });

  it.each([200, 401, 404, 503])(
    'a late HTTP %i cannot replace or erase the winning session',
    async (status) => {
      const redirect = replace();
      const request = Promise.withResolvers<unknown>();
      service.refreshOidcSession.mockReturnValue(request.promise);
      const current = token('alice');
      const store = await start(current);
      expect(service.refreshOidcSession).toHaveBeenCalledTimes(1);
      const winning = token('alice', now(), 3600);
      // The storage event might not have arrived yet, so check the value again.
      localStorage.setItem('authToken', winning);
      await act(async () =>
        request.resolve(
          status === 200
            ? renewedResponse(token('alice', now(), 4000))
            : { ok: false, status },
        ),
      );
      expect(store.getState().preference.token).toBe(winning);
      expect(localStorage.getItem('authToken')).toBe(winning);
      expect(redirect).not.toHaveBeenCalled();
    },
  );

  it('does not revive a session after another tab has started sign-in or logout', async () => {
    const redirect = replace();
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    const request = Promise.withResolvers<unknown>();
    service.refreshOidcSession.mockReturnValue(request.promise);
    const current = token('alice');
    const store = await start(current);
    await act(async () => storeInOtherTab(null));
    await act(async () =>
      request.resolve(renewedResponse(token('alice', now(), 300))),
    );
    expect(store.getState().preference.token).toBeNull();
    expect(localStorage.getItem('authToken')).toBeNull();
    expect(redirect).not.toHaveBeenCalled();
    expect(auth.oidcFailed).toBe(true);
    await act(async () => storeInOtherTab(token('bob', now(), 300)));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('aborts a pending refresh when signing out in this tab', async () => {
    const request = Promise.withResolvers<unknown>();
    service.refreshOidcSession.mockReturnValue(request.promise);
    await start(token('alice'));
    const signal = service.refreshOidcSession.mock.calls[0][1];
    act(() => auth.logout());
    expect(signal.aborted).toBe(true);
    await act(async () =>
      request.resolve(renewedResponse(token('alice', now(), 300))),
    );
    expect(localStorage.getItem('authToken')).toBeNull();
  });

  it('resets the app if the provider subject changes under the same local account', async () => {
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    const original = token('alice', now(), 300, 'idp-sub-1');
    const store = await start(original);
    await act(async () =>
      storeInOtherTab(token('alice', now(), 300, 'idp-sub-2')),
    );
    expect(reload).toHaveBeenCalledTimes(1);
    expect(store.getState().preference.token).toBe(original);
  });

  it('checks for the other tab’s session after acquiring the browser lock', async () => {
    const fresh = token('alice', now(), 3600);
    const request = vi.fn(
      async (_key: string, _options: unknown, run: () => Promise<void>) => {
        localStorage.setItem('authToken', fresh);
        await run();
      },
    );
    const locks = Object.getOwnPropertyDescriptor(navigator, 'locks');
    Object.defineProperty(navigator, 'locks', {
      configurable: true,
      value: { request },
    });
    try {
      const store = await start(token('alice'));
      expect(request).toHaveBeenCalledTimes(1);
      expect(service.refreshOidcSession).not.toHaveBeenCalled();
      expect(store.getState().preference.token).toBe(fresh);
    } finally {
      if (locks) Object.defineProperty(navigator, 'locks', locks);
      else Reflect.deleteProperty(navigator, 'locks');
    }
  });
});
