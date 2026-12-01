import { useCallback, useEffect, useRef, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';

import personRequestsService, {
  PersonRequestError,
} from '../api/services/personRequestsService';
import type { SSEEvent } from '../notifications/notificationsSlice';
import { loadWaiting, waitingSettled } from '../notifications/waitingSlice';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch, RootState } from '../store';
import { SAID_BY_STATE } from './format';
import {
  REQUEST_EVENTS,
  type PersonRequest,
  type RequestErrorCode,
} from './types';

/** `missing`: 404, the request isn't there or isn't the caller's to see. */
export type RequestLoad = 'loading' | 'ready' | 'missing' | 'error';

/** Why an answer or a cancel did not go through. */
export type RequestRefusal = {
  /** A server code, or `network` when no answer came back. */
  code: RequestErrorCode | 'network';
  /** `bad_field_values`: the server's messages, one per field. */
  fieldErrors: string[];
};

const REQUEST_EVENT_TYPES: ReadonlySet<string> = new Set(REQUEST_EVENTS);

/**
 * The newest `request.*` event about one request, or null. The ring holds
 * the newest first, and the event object is the store's own, so a selector
 * returning it re-renders only when another one lands.
 *
 * Args:
 *   events: The recent events (`selectRecentEvents`).
 *   id: The request id.
 */
export function latestRequestEvent(
  events: SSEEvent[],
  id: string | null,
): SSEEvent | null {
  if (!id) return null;
  for (const event of events) {
    if (!REQUEST_EVENT_TYPES.has(event.type)) continue;
    const payload = event.payload as { request_id?: string } | undefined;
    if (payload?.request_id === id) return event;
  }
  return null;
}

/** How many answers and cancels landed for one request, the last one acted on. */
type SettledCount = { id: string | null; count: number };

const settledFor = (settled: SettledCount, id: string): number =>
  settled.id === id ? settled.count : 0;

const refusalOf = (error: unknown): RequestRefusal =>
  error instanceof PersonRequestError
    ? { code: error.errorCode, fieldErrors: error.fieldErrors }
    : { code: 'network', fieldErrors: [] };

/**
 * One request, loaded for the caller and kept current: it reloads when a
 * `request.*` event about it arrives (someone answered, it expired, it was
 * cancelled). A reload that fails keeps what was shown and sets
 * `refreshFailed`, so the view can say it may be out of date. `answer` and
 * `cancel` return null when they went through, else why not; a refusal that
 * carries the request (a late answer: who answered first) moves it to that
 * state. What they return always shows, and a read that went out before it
 * can't undo it. Once it is closed (settled here, or a refusal says it
 * already was) its "Waiting for you" row goes and the list refetches.
 *
 * Args:
 *   id: The request id; null loads nothing.
 */
export function usePersonRequest(id: string | null) {
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const [state, setState] = useState<{
    id: string | null;
    request: PersonRequest | null;
    load: RequestLoad;
    /** The last read failed; `request` is what an earlier one read. */
    refreshFailed: boolean;
  }>({ id: null, request: null, load: 'loading', refreshFailed: false });
  const [pending, setPending] = useState<string | null>(null);
  // Each read is a generation: one for an older id or read is dropped.
  const generation = useRef(0);
  // Answers and cancels that landed, per request: a read that went out
  // before one did is dropped, since what it read may predate it.
  const settledCount = useRef<SettledCount>({ id: null, count: 0 });

  const reload = useCallback(async () => {
    if (!id) return;
    const gen = ++generation.current;
    const settledBefore = settledFor(settledCount.current, id);
    const current = () =>
      gen === generation.current &&
      settledFor(settledCount.current, id) === settledBefore;
    setState((shown) =>
      shown.id === id
        ? shown
        : { id, request: null, load: 'loading', refreshFailed: false },
    );
    try {
      const request = await personRequestsService.get(id, token);
      if (current())
        setState({ id, request, load: 'ready', refreshFailed: false });
    } catch (error) {
      if (!current()) return;
      const missing =
        error instanceof PersonRequestError &&
        (error.status === 404 || error.status === 403);
      setState((shown) => {
        // A failed reload keeps what was shown, and says so.
        const kept = shown.id === id && !missing ? shown.request : null;
        return {
          id,
          request: kept,
          load: kept ? 'ready' : missing ? 'missing' : 'error',
          refreshFailed: Boolean(kept),
        };
      });
    }
  }, [id, token]);

  useEffect(() => {
    void reload();
  }, [reload]);

  // An event about it moves it on; the one already there when it opened
  // is what the first load read. One that says the status already loaded
  // (the event of the reader's own answer) changes nothing; `request.created`
  // reads again all the same, a retry after a failed first load.
  const latest = useSelector((root: RootState) =>
    latestRequestEvent(root.notifications?.recentEvents ?? [], id),
  );
  const seen = useRef<{ id: string | null; event: SSEEvent | null }>({
    id,
    event: latest,
  });
  const loadedStatus = useRef<string | null>(null);
  useEffect(() => {
    loadedStatus.current =
      state.id === id && state.request ? state.request.status : null;
  }, [id, state]);
  useEffect(() => {
    if (seen.current.id !== id) {
      seen.current = { id, event: latest };
      return;
    }
    if (latest && latest !== seen.current.event) {
      seen.current.event = latest;
      const status = (latest.payload as { status?: string } | undefined)
        ?.status;
      if (
        latest.type !== 'request.created' &&
        status &&
        status === loadedStatus.current
      )
        return;
      void reload();
    }
  }, [id, latest, reload]);

  const settle = useCallback(
    async (
      action: string,
      work: () => Promise<PersonRequest>,
    ): Promise<RequestRefusal | null> => {
      if (!id) return null;
      setPending(action);
      // What it returns shows, and a read still out can no longer undo it.
      const show = (request: PersonRequest) => {
        settledCount.current = {
          id,
          count: settledFor(settledCount.current, id) + 1,
        };
        setState((shown) =>
          shown.id === id
            ? { id, request, load: 'ready', refreshFailed: false }
            : shown,
        );
      };
      // It no longer waits: its "Waiting for you" row goes now, not when the
      // event arrives (it may not, with the stream down), and the list
      // refetches. The `settled` mark keeps a fetch in flight from bringing
      // the row back.
      const closed = () => {
        dispatch(waitingSettled([`request:${id}`]));
        void dispatch(loadWaiting());
      };
      try {
        show(await work());
        closed();
        return null;
      } catch (error) {
        const refusal = refusalOf(error);
        if (SAID_BY_STATE.has(refusal.code)) closed();
        if (error instanceof PersonRequestError && error.request)
          show(error.request);
        return refusal;
      } finally {
        setPending(null);
      }
    },
    [dispatch, id],
  );

  const answer = useCallback(
    (handle: string, comment: string, fieldValues: Record<string, string>) =>
      settle(handle, () =>
        personRequestsService.answer(
          id as string,
          { answer: handle, comment, field_values: fieldValues },
          token,
        ),
      ),
    [id, settle, token],
  );

  const cancel = useCallback(
    () =>
      settle('cancel', () => personRequestsService.cancel(id as string, token)),
    [id, settle, token],
  );

  const current = state.id === id ? state : null;
  return {
    request: current?.request ?? null,
    load: current?.load ?? ('loading' as RequestLoad),
    /** The last read failed: `request` is shown as an earlier one read it. */
    refreshFailed: current?.refreshFailed ?? false,
    /** The answer handle (or `cancel`) on its way, else null. */
    pending,
    reload,
    answer,
    cancel,
  };
}
