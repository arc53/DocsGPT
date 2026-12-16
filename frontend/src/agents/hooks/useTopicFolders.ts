import { useCallback, useEffect, useState } from 'react';

import userService from '../../api/services/userService';
import type { TopicFolder } from '../types';

type Read = {
  agentId: string;
  token: string | null;
  updatedAt?: string;
  folders: TopicFolder[] | null;
};

async function loadFolders(
  agentId: string,
  token: string | null,
): Promise<TopicFolder[]> {
  const response = await userService.getTopicFolders(agentId, token);
  if (!response.ok) throw new Error('topic folders');
  const body = await response.json();
  if (!body?.success || !Array.isArray(body.folders)) {
    throw new Error('topic folders');
  }
  return body.folders;
}

/**
 * A saved agent's source folders, largest first. Read them only for an
 * active editor and keep them while a save disables the controls. Pass the
 * agent's updated time when a panel stays open across saves.
 */
export function useTopicFolders(
  agentId: string | undefined,
  token: string | null,
  active: boolean,
  updatedAt?: string,
) {
  const [read, setRead] = useState<Read | null>(null);
  const retry = useCallback(() => setRead(null), []);
  const loaded =
    read &&
    read.agentId === agentId &&
    read.token === token &&
    read.updatedAt === updatedAt
      ? read
      : null;
  useEffect(() => {
    if (!active || !agentId || loaded) return;
    let cancelled = false;
    loadFolders(agentId, token)
      .then((folders) => {
        if (!cancelled) setRead({ agentId, token, updatedAt, folders });
      })
      .catch(() => {
        if (!cancelled) setRead({ agentId, token, updatedAt, folders: null });
      });
    return () => {
      cancelled = true;
    };
  }, [active, agentId, token, updatedAt, loaded]);

  return {
    folders: loaded?.folders ?? null,
    loading: active && !!agentId && !loaded,
    failed: loaded?.folders === null,
    retry,
  };
}
