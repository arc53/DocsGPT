import type { PayloadAction } from '@reduxjs/toolkit';
import { useEffect } from 'react';
import { useDispatch } from 'react-redux';

import { useDeadlineClock } from '../hooks/useDeadlineClock';
import type { Query, Status } from './conversationModels';
import { lastShownIndex } from './shownQueries';
import { needsDecision, pauseExpired } from './toolPause';

/** Wake once for the saved deadline of the open turn, including after a reload. */
export function useToolPauseExpiry(
  queries: Query[],
  status: Status,
  expire: (now: number) => PayloadAction<number>,
) {
  const dispatch = useDispatch();
  const calls = queries[lastShownIndex(queries)]?.tool_calls;
  const now = useDeadlineClock(
    calls?.filter(needsDecision).map((call) => call.expires_at) ?? [],
  );
  const overdue = status !== 'loading' && pauseExpired(calls, now);
  useEffect(() => {
    if (overdue) dispatch(expire(now));
  }, [overdue, now, dispatch, expire]);
}
