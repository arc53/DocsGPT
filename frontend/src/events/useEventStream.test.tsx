import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

import { onAccountDeactivated } from '../api/accountRefusal';
import { storeOidcSession } from '../hooks/oidcRenewal';
import { prefSlice } from '../preferences/preferenceSlice';
import { connectEventStream } from './eventStreamClient';
import { useEventStream } from './useEventStream';

vi.mock('./eventStreamClient', () => ({
  connectEventStream: vi.fn(() => ({ close: vi.fn() })),
}));
vi.mock('./dispatchEvent', () => ({ dispatchSSEEvent: vi.fn() }));
Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let root: Root;

function mount(token = 'original') {
  const store = configureStore({ reducer: { preference: prefSlice.reducer } });
  localStorage.setItem('authToken', token);
  store.dispatch(prefSlice.actions.setToken(token));
  function Stream() {
    useEventStream();
    return null;
  }
  root = createRoot(document.createElement('div'));
  act(() => {
    root.render(
      <Provider store={store}>
        <Stream />
      </Provider>,
    );
  });
  const { onAuthFailure, onForbidden } =
    vi.mocked(connectEventStream).mock.calls[0][0];
  return {
    store,
    fail: () => act(() => onAuthFailure?.()),
    forbid: (error: unknown) => act(() => onForbidden?.(error)),
  };
}

afterEach(() => {
  act(() => root.unmount());
  localStorage.clear();
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('event stream authentication failure', () => {
  it('clears the rejected token so sign-in can recover', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { store, fail } = mount();
    fail();
    expect(localStorage.getItem('authToken')).toBeNull();
    expect(store.getState().preference.token).toBeNull();
    expect(sessionStorage.getItem('oidc_login_attempted')).toBeNull();
  });

  it('guards against another redirect if the stream rejects a fresh OIDC handoff', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const exp = Math.floor(Date.now() / 1000) + 20;
    const fresh = `h.${btoa(JSON.stringify({ exp }))}.s`;
    storeOidcSession(fresh);
    const { store, fail } = mount(fresh);
    fail();
    expect(store.getState().preference.token).toBeNull();
    expect(sessionStorage.getItem('oidc_login_attempted')).toBe('1');
  });

  it('ignores a late 401 from a stream replaced in this tab', () => {
    const { store, fail } = mount();
    localStorage.setItem('authToken', 'renewed');
    act(() => {
      store.dispatch(prefSlice.actions.setToken('renewed'));
    });
    fail();
    expect(localStorage.getItem('authToken')).toBe('renewed');
    expect(store.getState().preference.token).toBe('renewed');
  });

  it('preserves the session from another tab before its storage event arrives', () => {
    const reload = vi
      .spyOn(window.location, 'reload')
      .mockImplementation(() => undefined);
    const { fail } = mount();
    localStorage.setItem('authToken', 'another-account');
    fail();
    expect(localStorage.getItem('authToken')).toBe('another-account');
    expect(reload).toHaveBeenCalledTimes(1);
  });
});

describe('event stream account refusal', () => {
  it('reports a deactivated account, but not for a replaced token', () => {
    const deactivated = vi.fn();
    const off = onAccountDeactivated(deactivated);
    const { store, forbid } = mount();
    forbid('insufficient_scope');
    expect(deactivated).not.toHaveBeenCalled();
    forbid('account_deactivated');
    expect(deactivated).toHaveBeenCalledTimes(1);

    act(() => {
      store.dispatch(prefSlice.actions.setToken('renewed'));
    });
    forbid('account_deactivated');
    expect(deactivated).toHaveBeenCalledTimes(1);
    off();
  });
});
