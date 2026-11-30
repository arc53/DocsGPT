import { useEffect, useRef } from 'react';
import { useDispatch, useSelector } from 'react-redux';

import { usePageVisible } from '../backgroundJobs/usePageVisible';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import { loadNeedsYouCounts, loadWaiting, resetWaiting } from './waitingSlice';

/**
 * Keeps what waits for the person loaded for the whole app: the "Waiting
 * for you" toast's rows and the workspace switcher's counts, across every
 * workspace (a switch keeps them). Loads per token and each time the tab
 * comes back into view, which also catches a pause that ran out unseen;
 * `waitingListenerMiddleware` refetches after the events that change them,
 * and when the workspace list says a team was left or a role changed (it
 * reloads on `team.membership_changed`, see `workspaceListener`).
 * A new token clears what the last one loaded first.
 */
export default function useWaitingLoader(): void {
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const visible = usePageVisible();
  const loadedFor = useRef(token);

  useEffect(() => {
    if (loadedFor.current === token) return;
    loadedFor.current = token;
    dispatch(resetWaiting());
  }, [dispatch, token]);

  useEffect(() => {
    if (!visible) return;
    void dispatch(loadWaiting());
    void dispatch(loadNeedsYouCounts());
  }, [dispatch, token, visible]);
}
