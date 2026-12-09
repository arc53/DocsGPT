import { useCallback, useEffect, useRef, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import { selectToken } from '../../preferences/preferenceSlice';
import type { DiscoveredTopics } from '../types';

export type DiscoveredTopicsState = {
  status: 'idle' | 'loading' | 'error' | 'ready';
  data: DiscoveredTopics | null;
};

/**
 * An agent's discovered topics and the trend of its own topics, read once
 * per agent (they change weekly, not with the page's window) and again when
 * `refreshKey` changes (the agent was saved: its analytics may have been
 * turned on). Another agent's rows are dropped at once, never shown while
 * the new ones load. Nothing is asked without an agent. `markPromoted`
 * records a promotion on screen without asking again.
 */
export function useDiscoveredTopics(agentId?: string, refreshKey?: string) {
  const token = useSelector(selectToken);
  const [state, setState] = useState<DiscoveredTopicsState>({
    status: agentId ? 'loading' : 'idle',
    data: null,
  });
  const [reloadKey, setReloadKey] = useState(0);
  const requestId = useRef(0);
  const loadedFor = useRef<string | undefined>(undefined);

  useEffect(() => {
    const id = ++requestId.current;
    if (!agentId) {
      loadedFor.current = undefined;
      setState({ status: 'idle', data: null });
      return;
    }
    const sameAgent = loadedFor.current === agentId;
    loadedFor.current = agentId;
    setState((prev) => ({
      status: 'loading',
      data: sameAgent ? prev.data : null,
    }));
    userService
      .getDiscoveredTopics(agentId, token)
      .then(async (response) => {
        if (!response.ok) throw new Error('discovered topics');
        const body = await response.json();
        if (!body?.success) throw new Error('discovered topics');
        if (id === requestId.current)
          setState({
            status: 'ready',
            data: {
              reason: body.reason ?? null,
              grouped_at: body.grouped_at ?? null,
              weeks: body.weeks ?? 0,
              week: body.week ?? { questions: 0, unassigned: 0 },
              topics: body.topics ?? [],
              owner_topics: body.owner_topics ?? {},
            },
          });
      })
      .catch(() => {
        if (id === requestId.current) setState({ status: 'error', data: null });
      });
  }, [agentId, token, reloadKey, refreshKey]);

  const reload = useCallback(() => setReloadKey((key) => key + 1), []);
  const markPromoted = useCallback((topicId: string, ownerTopicId: string) => {
    setState((prev) =>
      prev.data
        ? {
            ...prev,
            data: {
              ...prev.data,
              topics: prev.data.topics.map((topic) =>
                topic.id === topicId
                  ? { ...topic, promoted_topic_id: ownerTopicId }
                  : topic,
              ),
            },
          }
        : prev,
    );
  }, []);

  return { ...state, reload, markPromoted };
}
