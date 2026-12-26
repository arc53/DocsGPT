import { useCallback, useEffect, useRef, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { selectRecentEvents } from '../notifications/notificationsSlice';
import { selectToken } from '../preferences/preferenceSlice';
import { suggestsSse } from './connectionErrors';
import type { McpTransport } from './types';

export type McpOAuthConfig = {
  server_url: string;
  transport_type?: McpTransport;
  auth_type: 'oauth';
  oauth_scopes: string[];
  timeout: number;
  redirect_uri: string;
};

/**
 * Whose sign-in it is: `owner: 'team'` signs in for the current team (its
 * Admins), `connection_id` the team's connection being reconnected.
 */
export type McpOAuthOwner = { owner?: 'team'; connection_id?: string };

/**
 * What the sign-in tests: whose it is, and `id`, the saved tool being signed
 * in again, so the server can test with the settings it keeps for it.
 */
export type McpOAuthTarget = McpOAuthOwner & {
  id?: string;
  on_duplicate?: 'create' | 'update';
};

/** A tool the server listed once signed in. */
export type McpOAuthTool = { name: string; description?: string };

/**
 * The server's answer to the test that refused it, for wording a refusal by
 * its code (a team's sign-in it already holds, say).
 */
export type McpOAuthRefusal = {
  body: Record<string, unknown>;
  status?: number;
};

type Handlers = {
  /** Signed in: `taskId` is the OAuth task to save with (null when the
   * server already had a valid sign-in), `tools` what the server listed,
   * `message` the server's own words when no new sign-in was needed. */
  onDone: (result: {
    taskId: string | null;
    tools?: McpOAuthTool[];
    message?: string;
  }) => void;
  /** `refusal` is set when the test itself was refused, not the sign-in.
   * `trySse`: the server advises choosing the SSE transport. */
  onError: (
    message: string,
    refusal?: McpOAuthRefusal,
    trySse?: boolean,
  ) => void;
};

const toolsOf = (value: unknown): McpOAuthTool[] | undefined =>
  Array.isArray(value) ? (value as McpOAuthTool[]) : undefined;

/**
 * Sign in to an MCP server over OAuth from a click. The pop-up opens blank
 * inside the click (so the browser allows it) and follows the worker's
 * `mcp.oauth.*` events: pointed at the provider on `awaiting_redirect`,
 * closed on `completed` or `failed`. Only those events end the wait (or
 * `cancel`, the wizard's Cancel button): a pop-up that reads as closed may
 * still be signing in, because a provider page sending
 * Cross-Origin-Opener-Policy (Sentry, Stripe) cuts it off from this tab and
 * `closed` turns true. So `closed` never cancels anything; `cancel`, and
 * starting again, tell the server to stop the attempt, which frees the
 * worker for the next sign-in instead of leaving it waiting for a callback.
 * `blockedUrl` is set when the browser blocked the pop-up anyway, so the
 * caller can offer the link (`openBlocked` opens it from a click and keeps
 * the window, so it closes when the sign-in ends). `awaiting` is true once
 * the server has queued the sign-in and waits for the provider.
 */
export default function useMcpOAuth() {
  const token = useSelector(selectToken);
  const events = useSelector(selectRecentEvents);
  const [taskId, setTaskId] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [blockedUrl, setBlockedUrl] = useState<string | null>(null);
  const popupRef = useRef<Window | null>(null);
  const handlersRef = useRef<Handlers | null>(null);
  const handledRef = useRef<Set<string>>(new Set());
  // The running sign-in's task, read by `cancel` and `start`.
  const taskIdRef = useRef<string | null>(null);

  const closePopup = () => {
    if (popupRef.current && !popupRef.current.closed) popupRef.current.close();
    popupRef.current = null;
  };

  const finish = useCallback(() => {
    closePopup();
    taskIdRef.current = null;
    setTaskId(null);
    setPending(false);
    handlersRef.current = null;
  }, []);

  useEffect(() => finish, [finish]);

  // Best effort: a sign-in the server can't cancel still ends on its timeout.
  const stopOnServer = useCallback(
    (id: string) => {
      userService.cancelMCPOAuth(id, token).catch(() => undefined);
    },
    [token],
  );

  const cancel = useCallback(() => {
    if (taskIdRef.current) stopOnServer(taskIdRef.current);
    finish();
  }, [finish, stopOnServer]);

  const start = useCallback(
    async (
      config: McpOAuthConfig,
      handlers: Handlers,
      target: McpOAuthTarget = {},
    ) => {
      // Starting again abandons the previous attempt.
      if (taskIdRef.current) stopOnServer(taskIdRef.current);
      taskIdRef.current = null;
      setTaskId(null);
      handlersRef.current = handlers;
      handledRef.current = new Set();
      setBlockedUrl(null);
      setPending(true);
      closePopup();
      popupRef.current = window.open(
        'about:blank',
        'mcpOAuth',
        'width=600,height=700',
      );
      try {
        const response = await userService.testMCPConnection(
          { config, ...target },
          token,
        );
        const result = await response.json();
        // Cancelled (or started again) while the server answered: stop the
        // sign-in it just queued.
        if (handlersRef.current !== handlers) {
          if (result.requires_oauth && result.task_id)
            stopOnServer(result.task_id);
          return;
        }
        if (result.requires_oauth && result.task_id) {
          taskIdRef.current = result.task_id;
          setTaskId(result.task_id);
          return;
        }
        const done = handlersRef.current;
        finish();
        if (result.success)
          done?.onDone({
            taskId: null,
            tools: toolsOf(result.tools),
            message: result.message,
          });
        else
          done?.onError(
            result.message || result.error || '',
            { body: result, status: response.status },
            suggestsSse(result),
          );
      } catch {
        if (handlersRef.current !== handlers) return;
        finish();
        handlers.onError('');
      }
    },
    [token, finish, stopOnServer],
  );

  useEffect(() => {
    if (!taskId) return;
    // Newest first in the slice; walk oldest first so a redirect buffered
    // before its completion still opens the provider.
    for (let i = events.length - 1; i >= 0; i--) {
      const event = events[i];
      if (event.scope?.id !== taskId || !event.id) continue;
      if (handledRef.current.has(event.id)) continue;
      handledRef.current.add(event.id);
      const payload = (event.payload ?? {}) as Record<string, unknown>;
      if (event.type === 'mcp.oauth.awaiting_redirect') {
        const url = payload.authorization_url as string | undefined;
        if (!url) continue;
        if (popupRef.current && !popupRef.current.closed) {
          popupRef.current.location.href = url;
        } else {
          popupRef.current = window.open(
            url,
            'mcpOAuth',
            'width=600,height=700',
          );
          if (!popupRef.current) setBlockedUrl(url);
        }
      } else if (event.type === 'mcp.oauth.completed') {
        const done = handlersRef.current;
        const id = taskId;
        finish();
        done?.onDone({ taskId: id, tools: toolsOf(payload.tools) });
        return;
      } else if (event.type === 'mcp.oauth.failed') {
        const done = handlersRef.current;
        finish();
        done?.onError(
          String(payload.error ?? ''),
          undefined,
          suggestsSse(payload),
        );
        return;
      }
    }
  }, [events, taskId, finish]);

  // The blocked link, opened from the caller's click: a window opened there
  // is allowed, and kept so the sign-in's end closes it.
  const openBlocked = useCallback(() => {
    if (!blockedUrl) return;
    const popup = window.open(blockedUrl, 'mcpOAuth', 'width=600,height=700');
    if (popup) popupRef.current = popup;
  }, [blockedUrl]);

  return {
    start,
    cancel,
    pending,
    awaiting: taskId !== null,
    blockedUrl,
    openBlocked,
  };
}
