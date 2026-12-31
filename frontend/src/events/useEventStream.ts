import { useEffect } from 'react';
import { useDispatch, useSelector, useStore } from 'react-redux';

import { reportAccountRefusal } from '../api/accountRefusal';
import { clearAuthToken } from '../hooks/oidcRenewal';
import {
  selectLastEventId,
  sseHealthChanged,
  sseLastEventIdAdvanced,
  sseLastEventIdReset,
} from '../notifications/notificationsSlice';
import { selectToken, setToken } from '../preferences/preferenceSlice';
import type { AppDispatch, RootState } from '../store';

import { connectEventStream } from './eventStreamClient';
import { dispatchSSEEvent } from './dispatchEvent';

/**
 * Open the SSE connection for the current token and keep it alive for
 * the lifetime of the host component. Recreates the connection on
 * token change (login / refresh).
 *
 * The ``lastEventId`` cursor is read lazily from the slice on each
 * connect attempt via ``store.getState()`` — capturing it at mount time
 * would silently re-replay the entire 24h backlog on token rotation,
 * since the slice's id advances during the previous connection's
 * lifetime but a snapshot ref would still hold the value seen at
 * first mount.
 */
export function useEventStream(): void {
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const store = useStore<RootState>();

  useEffect(() => {
    // Connect even when token is null. Self-hosted dev installs run
    // with ``AUTH_TYPE`` unset, where ``handle_auth`` maps every
    // request to ``{"sub": "local"}`` regardless of headers — gating
    // the connection on a populated token would silently disable push
    // notifications for the most common configuration. When auth IS
    // required and token is null, the backend will 401 and the
    // health state will flip to ``unhealthy`` via the response check
    // inside ``connectEventStream``.
    const conn = connectEventStream({
      token,
      getLastEventId: () => selectLastEventId(store.getState()),
      onEvent: (envelope) => dispatchSSEEvent(envelope, dispatch),
      // Advance the slice cursor for every id-bearing frame. Each tab
      // owns an independent SSE connection and Redux store, so every
      // active tab tracks its own replay cursor.
      onLastEventId: (id) => dispatch(sseLastEventIdAdvanced(id)),
      // Server emitted ``id:`` with an empty value — WHATWG cursor reset.
      // Mirror the slice so the next reconnect doesn't resend a stale id.
      onLastEventIdReset: () => dispatch(sseLastEventIdReset()),
      onHealthChange: (health) => dispatch(sseHealthChanged(health)),
      // SSE 401 loop bail-out. Clear the stored token AND dispatch
      // ``setToken(null)`` so ``useAuth`` regenerates a fresh
      // ``session_jwt`` in-session; the Redux change also flips this
      // hook's ``[token]`` dep, tearing down and respawning the
      // connection with the new token. Without the dispatch a
      // ``session_jwt`` user is stuck until a hard reload.
      onAuthFailure: () => {
        // A late 401 belongs only to the token used for this connection.
        if (selectToken(store.getState()) !== token) return;
        try {
          const stored = localStorage.getItem('authToken');
          if (stored && stored !== token) {
            // Another tab may have switched users before its storage event
            // reached us. Start with the new account's data from scratch.
            window.location.reload();
            return;
          }
          clearAuthToken(token);
        } catch {
          // localStorage unavailable (private mode, etc.) — nothing to do.
        }
        console.error(
          '[useEventStream] giving up after repeated 401s on /api/events',
        );
        dispatch(setToken(null));
      },
      onForbidden: (error) => {
        // As above: a refusal belongs only to this connection's token.
        if (selectToken(store.getState()) !== token) return;
        reportAccountRefusal(403, error);
      },
      // The non-401 error budget is spent: the client keeps retrying, once
      // a minute and at once when the tab wakes. Observable in devtools.
      onErrorBudgetSpent: () => {
        console.warn(
          '[useEventStream] SSE connection keeps failing; retrying every minute',
        );
      },
    });

    return () => {
      conn.close();
    };
  }, [token, dispatch, store]);
}
