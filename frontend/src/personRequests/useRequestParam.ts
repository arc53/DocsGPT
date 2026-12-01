import { useCallback } from 'react';
import { useSearchParams } from 'react-router-dom';

import { REQUEST_PARAM } from './format';

/**
 * The request whose panel is open on this page, kept in the URL
 * (`?request=<id>`), so a notification, a toast or a reload opens it too.
 *
 * Returns:
 *   `requestId` (null when none is open), `openRequest(id)` and
 *   `closeRequest()`; both keep the page's other parameters.
 */
export function useRequestParam() {
  const [params, setParams] = useSearchParams();
  const requestId = params.get(REQUEST_PARAM) || null;

  const openRequest = useCallback(
    (id: string) =>
      setParams((current) => {
        const next = new URLSearchParams(current);
        next.set(REQUEST_PARAM, id);
        return next;
      }),
    [setParams],
  );

  const closeRequest = useCallback(
    () =>
      setParams(
        (current) => {
          const next = new URLSearchParams(current);
          next.delete(REQUEST_PARAM);
          return next;
        },
        { replace: true },
      ),
    [setParams],
  );

  return { requestId, openRequest, closeRequest };
}
