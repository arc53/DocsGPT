import { createAction } from '@reduxjs/toolkit';
import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch } from 'react-redux';

import userService from '../api/services/userService';
import { loadFolders } from '../components/folders/foldersSlice';
import { showActionToast } from '../notifications/actionToastSlice';
import type { AppDispatch } from '../store';
import {
  idempotencyFingerprint,
  newIdempotencyKey,
} from '../utils/idempotency';
import { captureWorkspace } from '../workspace/requestWorkspace';
import type { AvailableToolType } from './types';

/** A picker that has left the page can no longer refresh its opener directly. */
export const toolListInvalidated = createAction<string>(
  'tools/listInvalidated',
);

type Options = {
  dialog: 'picker' | 'configuration' | null;
  getToken: () => string | null | undefined;
  folderId?: string | null;
  onCreated: (id: string, dismissed: boolean) => void;
  onRecovered: () => void;
};

type Attempt = {
  key: string;
  fingerprint: Promise<string>;
  filed: boolean;
  startedAt: number;
};
type Result =
  { id: string; earlier?: boolean } | 'refused' | 'unconfirmed' | 'review';
type Notice = {
  message: string;
  variant: 'warning' | 'destructive';
  reviewTool?: string;
};

// Leave an hour of margin before the server can recycle a 24-hour receipt.
const RETRY_WINDOW_MS = 23 * 60 * 60 * 1000;

// Bound both the response and reading its body. A timeout cannot tell us
// whether the server committed, so it follows the same path as a lost reply.
async function withDeadline<T>(run: (signal: AbortSignal) => Promise<T>) {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 30_000);
  try {
    return await Promise.race([
      run(controller.signal),
      new Promise<undefined>((resolve) =>
        controller.signal.addEventListener('abort', () => resolve(undefined)),
      ),
    ]);
  } catch {
    return undefined;
  } finally {
    window.clearTimeout(timeout);
  }
}

/** Only an explicit null receipt permits another POST under the same key.
 * An older backend may list several tools with the very same name.
 */
async function reconcile(token: string | null, idempotencyKey: string) {
  return withDeadline(async (signal) => {
    const response = await userService.getUserTools(token, {
      idempotencyKey,
      signal,
    });
    const body = response.ok ? await response.json() : null;
    if (!Array.isArray(body?.tools)) return;
    const id = body.created_tool_id;
    if (id === null) return null;
    if (
      typeof id === 'string' &&
      id.trim() &&
      body.tools.some((tool: { id?: string }) => tool?.id === id)
    ) {
      return { id };
    }
  });
}

/** Quick add and the form share a per-tool guard. Dismissing a dialog
 * leaves its request running without locking the next dialog.
 */
export default function useCreateTool({
  dialog,
  getToken,
  folderId,
  onCreated,
  onRecovered,
}: Options) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const [pending, setPending] = useState<string[]>([]);
  const [notice, setNotice] = useState<Notice | null>(null);
  const inFlight = useRef(new Set<string>());
  const unconfirmed = useRef(new Map<string, Attempt>());
  const foreground = useRef<string | null>(null);
  const mounted = useRef(false);
  const latestOnRecovered = useRef(onRecovered);

  // A receipt lookup can outlive the token captured by the opener's reload.
  useLayoutEffect(() => {
    latestOnRecovered.current = onRecovered;
  }, [onRecovered]);

  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useLayoutEffect(() => {
    foreground.current = null;
    setNotice(null);
  }, [dialog]);

  const create = async (
    tool: AvailableToolType,
    close: () => void,
    config: Record<string, unknown> = {},
    customName?: string,
  ) => {
    const name = tool.name;
    // A double activation can reach here before React disables the tile.
    if (!dialog || inFlight.current.has(name)) return;
    const workspace = captureWorkspace();
    const currentToken = () => (workspace.isCurrent() ? getToken() : undefined);
    const prior = unconfirmed.current.get(name);
    const idempotencyKey = prior?.key ?? newIdempotencyKey();
    const body = {
      name,
      displayName: tool.displayName,
      description: tool.description,
      config,
      customName,
      actions: tool.actions,
      status: true,
      ...(folderId && { folder_id: folderId }),
    };
    // Keep only a digest of the submission, including its destination. A
    // dismissed form may contain credentials that should die with the form.
    const fingerprint = idempotencyFingerprint(
      JSON.stringify([idempotencyKey, body]),
    );
    const attempt = prior ?? {
      key: idempotencyKey,
      fingerprint,
      filed: !!folderId,
      startedAt: Date.now(),
    };
    inFlight.current.add(name);
    foreground.current = name;
    setPending([...inFlight.current]);
    setNotice(null);

    const check = () => {
      const token = currentToken();
      if (token !== undefined) return reconcile(token, idempotencyKey);
    };

    const submit = async (): Promise<Result> => {
      if (prior) {
        const previous = await check();
        const changed = (await prior.fingerprint) !== (await fingerprint);
        if (previous) return { ...previous, earlier: changed };
        // A null receipt can mean the first POST is still committing or its
        // receipt expired. Check age after the lookup in case the tab slept.
        const age = Date.now() - prior.startedAt;
        if (changed || age < 0 || age >= RETRY_WINDOW_MS) return 'review';
        if (previous !== null) return 'unconfirmed';
      }
      const token = currentToken();
      if (token === undefined) return 'unconfirmed';
      const result = await withDeadline<Result>(async (signal) => {
        const response = await userService.createTool(body, token, {
          idempotencyKey,
          signal,
        });
        if (response.ok) {
          const id = (await response.json())?.id;
          if (typeof id === 'string' && id.trim()) return { id };
        } else if (
          response.status >= 400 &&
          response.status < 500 &&
          response.status !== 408 &&
          response.status !== 409
        ) {
          return 'refused';
        }
        return 'unconfirmed';
      });
      if (result && result !== 'unconfirmed') return result;
      return (await check()) ?? 'unconfirmed';
    };

    const result = await submit();
    inFlight.current.delete(name);
    if (mounted.current) setPending([...inFlight.current]);
    const token = currentToken();
    if (token === undefined) return;
    if (result === 'unconfirmed' || result === 'review')
      unconfirmed.current.set(name, attempt);
    else unconfirmed.current.delete(name);

    const dismissed = !mounted.current || foreground.current !== name;
    const notify = (notice: Notice) => {
      if (dismissed)
        dispatch(
          showActionToast({ variant: notice.variant, message: notice.message }),
        );
      else setNotice(notice);
    };
    if (typeof result === 'object') {
      // The tree is shared across pages and caches counts until a filing.
      if (attempt.filed) void dispatch(loadFolders({ token, force: true }));
      if (!mounted.current) dispatch(toolListInvalidated(workspace.id));
      if (result.earlier) {
        if (mounted.current) latestOnRecovered.current();
        notify({ variant: 'warning', message: t('settings.tools.addEarlier') });
        return;
      }
      if (!dismissed) close();
      if (mounted.current) onCreated(result.id, dismissed);
      return;
    }
    notify({
      variant: result === 'review' ? 'warning' : 'destructive',
      message:
        result === 'refused'
          ? t('settings.tools.team.addFailed')
          : t('settings.tools.addUnconfirmed'),
      reviewTool: result === 'review' ? name : undefined,
    });
  };

  const confirmChecked = () => {
    if (notice?.reviewTool) unconfirmed.current.delete(notice.reviewTool);
    setNotice(null);
  };

  return { create, pending, notice, confirmChecked };
}
