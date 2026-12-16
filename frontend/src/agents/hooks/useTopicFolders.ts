import { useEffect, useState } from 'react';

import userService from '../../api/services/userService';
import type { TopicFolder } from '../types';

type Read = {
  agentId: string;
  token: string | null;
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
 * active editor and keep them while a save disables the controls.
 */
export function useTopicFolders(
  agentId: string | undefined,
  token: string | null,
  active: boolean,
) {
  const [read, setRead] = useState<Read | null>(null);
  const loaded =
    read && read.agentId === agentId && read.token === token ? read : null;
  useEffect(() => {
    if (!active || !agentId || loaded) return;
    let cancelled = false;
    loadFolders(agentId, token)
      .then((folders) => {
        if (!cancelled) setRead({ agentId, token, folders });
      })
      .catch(() => {
        if (!cancelled) setRead({ agentId, token, folders: null });
      });
    return () => {
      cancelled = true;
    };
  }, [active, agentId, token, loaded]);

  return {
    folders: loaded?.folders ?? null,
    loading: active && !!agentId && !loaded,
    failed: loaded?.folders === null,
    retry: () => setRead(null),
  };
}
