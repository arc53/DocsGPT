import type { Dispatch } from '@reduxjs/toolkit';

import userService from '../api/services/userService';
import { clearRoles, setToken } from '../preferences/preferenceSlice';
import { decodeJwtPayload, getJwtRemainingMs } from '../utils/jwtUtils';

export const OIDC_ATTEMPT_KEY = 'oidc_login_attempted';
const MAX_LEAD_MS = 15 * 60_000;
const MAX_RETRY_MS = 60_000;
const MAX_TIMER_DELAY_MS = 2 ** 31 - 1;

// AuthWrapper, Navigation and the account menu can mount and unmount
// independently. Keep one timer and one in-flight request per tab.
let active: {
  token: string;
  subscribers: number;
  stop: () => void;
} | null = null;

export function stopOidcRenewal() {
  active?.stop();
  active = null;
}

export function watchOidcSession(token: string, dispatch: Dispatch) {
  if (active?.token !== token) {
    stopOidcRenewal();
    active = { token, subscribers: 0, stop: startRenewal(token, dispatch) };
  }
  const subscription = active;
  subscription.subscribers++;
  return () => {
    subscription.subscribers--;
    if (active === subscription && !subscription.subscribers) stopOidcRenewal();
  };
}

function startRenewal(token: string, dispatch: Dispatch) {
  const claims = decodeJwtPayload(token);
  if (typeof claims?.exp !== 'number') return () => undefined;
  const expires = claims.exp * 1000;
  const issued =
    typeof claims.iat === 'number' ? claims.iat * 1000 : Date.now();
  // A freshly issued short session must not immediately trigger another login.
  const lead = Math.min(MAX_LEAD_MS, Math.max(0, expires - issued) / 4);
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;

  function stop() {
    controller.abort();
    clearTimeout(timer);
    window.removeEventListener('storage', onStorage);
  }

  function samePerson(next: string) {
    const other = decodeJwtPayload(next);
    return (
      !!other?.sub &&
      other.sub === claims?.sub &&
      other.oidc_sub === claims?.oidc_sub
    );
  }

  function replaceSession(next: string | null) {
    stop();
    dispatch(clearRoles());
    dispatch(setToken(next));
  }

  function endSession() {
    localStorage.removeItem('authToken');
    replaceSession(null); // useTokenAuth starts the fresh authorization flow.
  }

  // A storage event can arrive later than the network reply. Check before
  // every write, including after reading a response body or waiting for a lock.
  function stillCurrent() {
    if (controller.signal.aborted) return false;
    const stored = localStorage.getItem('authToken');
    if (stored !== token) {
      if (stored && !samePerson(stored)) {
        // Reset all of the previous account's data before changing identity.
        stop();
        window.location.reload();
      } else {
        // A different tab is already signing in or out. Offer a manual retry
        // while waiting for its result instead of starting another redirect.
        if (!stored) sessionStorage.setItem(OIDC_ATTEMPT_KEY, '1');
        replaceSession(stored);
      }
      return false;
    }
    if (Date.now() >= expires) {
      endSession();
      return false;
    }
    return true;
  }

  function onStorage(event: StorageEvent) {
    if (event.key === 'authToken' || event.key === null) stillCurrent();
  }

  function schedule(at: number) {
    clearTimeout(timer);
    const delay = Math.max(0, Math.ceil(at - Date.now()));
    timer = setTimeout(
      () => {
        if (!stillCurrent()) return;
        // Browsers truncate long timeouts. Wait the remainder when necessary.
        if (Date.now() < at) schedule(at);
        else void renew();
      },
      Math.min(MAX_TIMER_DELAY_MS, delay),
    );
  }

  function retry() {
    if (!stillCurrent()) return;
    const now = Date.now();
    // Leave time to retry a short session, without a tight loop near expiry.
    const delay = Math.min(MAX_RETRY_MS, Math.max(5000, (expires - now) / 2));
    schedule(Math.min(expires, now + delay));
  }

  async function refresh() {
    if (!stillCurrent()) return;
    const response = await userService.refreshOidcSession(
      token,
      controller.signal,
    );
    if (!stillCurrent()) return;
    if (response.status === 401) {
      endSession();
      return;
    }
    // The provider may not issue refresh tokens, or another tab just used
    // this one. Keep listening for a replacement until the actual expiry.
    if (response.status === 404) return;
    if (!response.ok) {
      retry();
      return;
    }
    const { token: next } = await response.json();
    if (!stillCurrent()) return;
    if (
      typeof next !== 'string' ||
      next === token ||
      (getJwtRemainingMs(next) ?? 0) <= 0
    ) {
      retry();
      return;
    }
    if (!samePerson(next)) {
      endSession();
      return;
    }
    localStorage.setItem('authToken', next);
    replaceSession(next);
  }

  async function renew() {
    // Also bounds a stalled network request or a wait behind another tab.
    schedule(expires);
    try {
      if (navigator.locks?.request) {
        await navigator.locks.request(
          'docsgpt-oidc-refresh',
          { signal: controller.signal },
          refresh,
        );
      } else {
        await refresh();
      }
    } catch {
      retry();
    }
  }

  window.addEventListener('storage', onStorage);
  if (stillCurrent()) schedule(expires - lead);
  return stop;
}
