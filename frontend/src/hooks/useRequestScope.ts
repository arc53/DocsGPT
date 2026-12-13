import { useLayoutEffect, useRef, useState } from 'react';
import { useSelector, useStore } from 'react-redux';

import { selectToken } from '../preferences/preferenceSlice';
import type { RootState } from '../store';
import { readerIdFromToken } from '../utils/personLabel';

export const principalOf = (token: string | null) => {
  const readerId = readerIdFromToken(token);
  return readerId ? `user:${readerId}` : token && `token:${token}`;
};

/**
 * Key a form by the account and resource that own its draft. A renewal
 * keeps it open. A replacement form invalidates even a late callback after
 * switching away and back. On plain navigation, accepted work can continue
 * with the same account's live token (null with auth off, undefined if stale).
 */
export function useRequestScope(resource?: string) {
  const token = useSelector(selectToken);
  const store = useStore<RootState>();
  // A token without a subject only identifies that session. Use a generation
  // as the React key so it never contains the token itself.
  const principal = principalOf(token);
  const [scope, setScope] = useState({ principal, resource, version: 0 });
  if (scope.principal !== principal || scope.resource !== resource) {
    setScope({ principal, resource, version: scope.version + 1 });
  }

  // After navigation the form no longer receives changes from useSelector.
  const currentScope = useRef(scope);
  useLayoutEffect(() => {
    currentScope.current = scope;
  }, [scope]);
  const getToken = () => {
    const latest = selectToken(store.getState());
    if (currentScope.current === scope && principalOf(latest) === principal)
      return latest;
  };
  return { version: scope.version, token, getToken };
}
