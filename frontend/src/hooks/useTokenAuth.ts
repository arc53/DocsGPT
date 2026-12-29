import { useEffect, useRef, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';

import { baseURL } from '../api/client';
import endpoints from '../api/endpoints';
import userService from '../api/services/userService';
import { forgetPushSubscription } from '../backgroundJobs/webPush';
import {
  clearRoles,
  selectToken,
  setRoles,
  setToken,
} from '../preferences/preferenceSlice';
import { decodeJwtPayload, getJwtRemainingMs } from '../utils/jwtUtils';
import {
  clearAuthToken,
  OIDC_ATTEMPT_KEY,
  stopOidcRenewal,
  storeOidcSession,
  watchOidcSession,
} from './oidcRenewal';

const OIDC_RETURN_TO_KEY = 'oidc_return_to';
const OIDC_CALLBACK_HASH = /^#oidc_(code|error)=/;
// /api/config sends null for a local install without authentication.
const AUTH_MODES = [null, 'none', 'simple_jwt', 'session_jwt', 'oidc'];

// Module-level so the two hook instances (AuthWrapper + Navigation) and
// StrictMode's double-invoked effects share one exchange/redirect — the
// handoff code is single-use server-side, so a second POST would fail.
type OidcHandoff = { token: string } | { error: string };
let oidcExchangePromise: Promise<OidcHandoff> | null = null;
let oidcRedirectStarted = false;

// Dedupe the /api/user/me fetch across the two hook instances (AuthWrapper +
// Navigation) and StrictMode's double-invoked effects, keyed by the active
// token. A failed fetch clears the cache so a later run can retry; a successful
// one stays cached for that token.
let meFetchKey: string | null = null;
let meFetchPromise: Promise<string[] | null> | null = null;

export function fetchMeRoles(token: string | null): Promise<string[] | null> {
  const key = token ?? '__anon__';
  if (meFetchKey === key && meFetchPromise) return meFetchPromise;
  meFetchKey = key;
  const promise = (async () => {
    try {
      const response = await userService.getMe(token);
      if (!response.ok) return null;
      const data = await response.json();
      return Array.isArray(data.roles) ? data.roles : [];
    } catch {
      return null;
    }
  })();
  meFetchPromise = promise;
  promise.then((roles) => {
    if (roles === null && meFetchPromise === promise) {
      meFetchKey = null;
      meFetchPromise = null;
    }
  });
  return promise;
}

const claimString = (value: unknown): string | undefined =>
  typeof value === 'string' && value !== '' ? value : undefined;

function exchangeOidcCodeOnce(code: string): Promise<OidcHandoff> {
  if (!oidcExchangePromise) {
    oidcExchangePromise = (async () => {
      try {
        const response = await userService.exchangeOidcCode(code);
        if (!response.ok) {
          return {
            error: response.status >= 500 ? 'auth_unavailable' : 'auth_failed',
          };
        }
        const { token } = await response.json();
        if (typeof token !== 'string' || (getJwtRemainingMs(token) ?? 0) <= 0) {
          return { error: 'auth_failed' };
        }
        return { token };
      } catch {
        return { error: 'auth_unavailable' };
      }
    })();
  }
  return oidcExchangePromise;
}

function redirectToOidcLogin() {
  if (oidcRedirectStarted) return;
  sessionStorage.setItem(OIDC_ATTEMPT_KEY, '1');
  // A retry on the callback page must keep the original tab's destination.
  if (!sessionStorage.getItem(OIDC_RETURN_TO_KEY)) {
    const { pathname, search, hash } = window.location;
    sessionStorage.setItem(OIDC_RETURN_TO_KEY, pathname + search + hash);
  }
  oidcRedirectStarted = true;
  window.location.replace(`${baseURL}${endpoints.USER.OIDC_LOGIN}`);
}

/** Restore this tab's destination and report whether a new document will load. */
function restoreOidcReturnPath(): boolean {
  const path = sessionStorage.getItem(OIDC_RETURN_TO_KEY);
  sessionStorage.removeItem(OIDC_RETURN_TO_KEY);
  if (!path?.startsWith('/') || path.startsWith('//')) return false;
  let target: URL;
  try {
    // URL parsing also handles backslashes and other authority separators.
    target = new URL(path, window.location.origin);
  } catch {
    return false;
  }
  const { origin, pathname, search } = window.location;
  if (target.origin !== origin || OIDC_CALLBACK_HASH.test(target.hash))
    return false;
  if (target.pathname === pathname && target.search === search) {
    // A fragment change alone won't reload the app to pick up the new token.
    window.history.replaceState(window.history.state, '', target);
    return false;
  }
  window.location.replace(path);
  return true;
}

export default function useAuth() {
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const [authType, setAuthType] = useState<string | null>(null);
  const [authConfigFailed, setAuthConfigFailed] = useState(false);
  const [showTokenModal, setShowTokenModal] = useState(false);
  const [isAuthLoading, setIsAuthLoading] = useState(true);
  const [oidcFailed, setOidcFailed] = useState(false);
  const [oidcErrorCode, setOidcErrorCode] = useState<string | null>(null);
  const [oidcProviderName, setOidcProviderName] = useState<string | null>(null);
  const isGeneratingToken = useRef(false);

  const generateNewToken = async () => {
    if (isGeneratingToken.current) return;
    isGeneratingToken.current = true;
    try {
      const response = await userService.getNewToken();
      const { token: newToken } = await response.json();
      localStorage.setItem('authToken', newToken);
      dispatch(setToken(newToken));
      setIsAuthLoading(false);
      return newToken;
    } finally {
      // Reset so a subsequent ``setToken(null)`` (SSE 401 recovery)
      // can trigger another generation. Without this the in-flight
      // guard would latch true forever after the first call.
      isGeneratingToken.current = false;
    }
  };

  const stripUrlFragment = () => {
    const url = new URL(window.location.href);
    url.hash = '';
    window.history.replaceState(window.history.state, '', url);
  };

  const handleOidcAuth = async () => {
    const hash = window.location.hash;
    if (hash.startsWith('#oidc_code=')) {
      const code = hash.slice('#oidc_code='.length);
      const result = await exchangeOidcCodeOnce(code);
      if (window.location.hash !== hash) return;
      stripUrlFragment();
      if ('token' in result) {
        const newToken = result.token;
        storeOidcSession(newToken);
        setOidcErrorCode(null);
        sessionStorage.removeItem(OIDC_ATTEMPT_KEY);
        if (restoreOidcReturnPath()) return;
        // BrowserRouter won't observe replaceState on its own.
        window.dispatchEvent(
          new PopStateEvent('popstate', { state: window.history.state }),
        );
        dispatch(setToken(newToken));
        setIsAuthLoading(false);
        return;
      }
      setOidcErrorCode(result.error);
      setOidcFailed(true);
      setIsAuthLoading(false);
      return;
    }
    if (hash.startsWith('#oidc_error=')) {
      const errorCode = new URLSearchParams(hash.slice(1)).get('oidc_error');
      setOidcErrorCode(errorCode);
      stripUrlFragment();
      setOidcFailed(true);
      setIsAuthLoading(false);
      return;
    }
    if (!token || (getJwtRemainingMs(token) ?? 0) <= 0) {
      const stored = localStorage.getItem('authToken');
      if (stored && stored !== token) {
        // Another tab already signed in. Reset any data from our previous account.
        window.location.reload();
        return;
      }
      if (token) {
        clearAuthToken(token);
        dispatch(setToken(null));
      }
      if (oidcRedirectStarted) return; // navigation underway — keep spinner
      if (sessionStorage.getItem(OIDC_ATTEMPT_KEY)) {
        // Already round-tripped to the IdP once without obtaining a
        // session — show the retry screen instead of redirect-looping.
        setOidcFailed(true);
        setIsAuthLoading(false);
        return;
      }
      redirectToOidcLogin();
      return;
    }
    setIsAuthLoading(false);
  };

  useEffect(() => {
    // Re-fires when ``token`` flips to null mid-session (e.g.
    // ``useEventStream`` dispatches ``setToken(null)`` after repeated
    // SSE 401s) so ``session_jwt`` users get a fresh token without a
    // hard reload. ``authType`` short-circuits on subsequent runs.
    let cancelled = false;
    const initializeAuth = async () => {
      try {
        if (authType === null) {
          const configRes = await userService.getConfig();
          if (!configRes.ok)
            throw new Error('Unable to load auth configuration');
          const config = await configRes.json();
          if (cancelled) return;
          if (!AUTH_MODES.includes(config?.auth_type))
            throw new Error('Unknown authentication mode');
          setAuthConfigFailed(false);
          setAuthType(config.auth_type ?? 'none');
          setOidcProviderName(config.oidc?.provider_name ?? null);
          return; // the next effect owns the single-use callback
        }

        if (authType === 'oidc') {
          await handleOidcAuth();
        } else if (authType === 'session_jwt' && !token) {
          await generateNewToken();
        } else if (authType === 'simple_jwt' && !token) {
          setShowTokenModal(true);
          setIsAuthLoading(false);
        } else {
          setIsAuthLoading(false);
        }
      } catch (error) {
        if (cancelled) return;
        console.error('Auth initialization failed:', error);
        // An outage before the exchange must not open the app as an
        // anonymous user or save the single-use code as the return URL.
        if (OIDC_CALLBACK_HASH.test(window.location.hash)) {
          stripUrlFragment();
          setOidcErrorCode('auth_unavailable');
          setOidcFailed(true);
        } else if (authType === null) {
          // Keep /me and application data gated until we know the auth mode.
          setAuthConfigFailed(true);
          return;
        }
        setIsAuthLoading(false);
      }
    };
    initializeAuth();
    return () => {
      cancelled = true;
    };
  }, [token, authType]);

  useEffect(() => {
    if (authType !== 'oidc' || isAuthLoading) return;
    if (token && !oidcFailed) return watchOidcSession(token, dispatch);
    if (!oidcFailed || token) return;

    // Another tab may be completing a fresh login after it invalidated
    // our old session. Reload here so no earlier account's data survives.
    const resume = (event?: StorageEvent) => {
      if (event && event.key !== 'authToken' && event.key !== null) return;
      const stored = localStorage.getItem('authToken');
      if (!stored || (getJwtRemainingMs(stored) ?? 0) <= 0) return;
      sessionStorage.removeItem(OIDC_ATTEMPT_KEY);
      if (!restoreOidcReturnPath()) window.location.reload();
    };
    window.addEventListener('storage', resume);
    resume();
    return () => window.removeEventListener('storage', resume);
  }, [authType, token, isAuthLoading, oidcFailed, dispatch]);

  useEffect(() => {
    // Resolve RBAC roles from the server once auth has settled. Roles are
    // DB-authoritative and mode-agnostic — even no-auth ('local') can be admin
    // via LOCAL_MODE_ADMIN — so /me is fetched whenever we're authenticated (or
    // running token-less in no-auth mode), and cleared while a login is pending.
    if (isAuthLoading) return; // auth still resolving — leave roles unresolved
    if (authType === null || oidcFailed || showTokenModal) {
      dispatch(clearRoles());
      return;
    }
    // Token-required modes that don't have a token yet: stay unresolved.
    if (authType !== 'none' && !token) {
      dispatch(clearRoles());
      return;
    }
    let cancelled = false;
    fetchMeRoles(token).then((roles) => {
      if (!cancelled) dispatch(setRoles(roles ?? []));
    });
    return () => {
      cancelled = true;
    };
  }, [authType, token, isAuthLoading, oidcFailed, showTokenModal, dispatch]);

  const handleTokenSubmit = (enteredToken: string) => {
    localStorage.setItem('authToken', enteredToken);
    dispatch(setToken(enteredToken));
    setShowTokenModal(false);
  };

  const retryOidcLogin = () => {
    sessionStorage.removeItem(OIDC_ATTEMPT_KEY);
    setOidcErrorCode(null);
    setOidcFailed(false);
    setIsAuthLoading(true);
    redirectToOidcLogin();
  };

  const logout = () => {
    stopOidcRenewal();
    clearAuthToken();
    sessionStorage.removeItem(OIDC_ATTEMPT_KEY);
    sessionStorage.removeItem(OIDC_RETURN_TO_KEY);
    // Ends the IdP session too; the IdP redirects back to the app, which
    // then walks through a fresh login. This browser's Web Push
    // subscription goes first, so it stops getting this user's notifications.
    void forgetPushSubscription(token).finally(() => {
      window.location.href = `${baseURL}${endpoints.USER.OIDC_LOGOUT}`;
    });
  };

  const oidcClaims =
    authType === 'oidc' && token ? decodeJwtPayload(token) : null;
  const userEmail = claimString(oidcClaims?.email);
  const userName = claimString(oidcClaims?.name);
  const userPicture = claimString(oidcClaims?.picture);

  return {
    authType,
    authConfigFailed,
    showTokenModal,
    isAuthLoading:
      isAuthLoading || (authType === 'oidc' && !token && !oidcFailed),
    token,
    handleTokenSubmit,
    oidcFailed,
    oidcErrorCode,
    oidcProviderName,
    retryOidcLogin,
    logout,
    userEmail,
    userName,
    userPicture,
  };
}
