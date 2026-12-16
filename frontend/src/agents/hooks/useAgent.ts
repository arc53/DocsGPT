import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
} from 'react';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import { selectToken } from '../../preferences/preferenceSlice';
import type { Agent } from '../types';

/**
 * The agent record `AgentRouteGuard` fetched to let the page open, so the
 * page doesn't read it a second time; null when the guard decided from the
 * agent list (whose records may lack the config) or fetched nothing.
 */
export const GuardedAgentContext = createContext<Agent | null>(null);

type AgentState = { id?: string; agent?: Agent; error: boolean };

/**
 * The agent an agent page shows, read once (GET /api/get_agent), or taken
 * from the route guard that has just read it.
 *
 * Args:
 *   agentId: The agent's id from the route.
 *
 * Returns:
 *   `agent` once read (the last one stays while `reload` reads it again),
 *   `error` when the read failed (DESIGN › Load errors), `reload`,
 *   `refresh` to keep the record on a transient failure after a save, and
 *   `setAgent` to show a change before the server's copy comes back.
 */
export function useAgent(agentId: string | undefined) {
  const token = useSelector(selectToken);
  const guarded = useContext(GuardedAgentContext);
  const seed = guarded && guarded.id === agentId ? guarded : undefined;
  const [state, setState] = useState<AgentState>({ error: false });
  const [request, setRequest] = useState<{
    keepFor?: { agentId?: string; token: string | null };
  }>();
  // Read only once asked to reload when the guard handed the record over.
  const useSeed = Boolean(seed) && !request;

  useEffect(() => {
    if (!agentId || useSeed) return;
    const controller = new AbortController();
    const background =
      request?.keepFor?.agentId === agentId && request.keepFor.token === token;
    setState((prev) =>
      prev.id === agentId ? { ...prev, error: false } : { error: false },
    );
    // The throttled client shares initial GETs. Give explicit reloads their
    // own signal so they cannot reuse a read started before the latest save.
    const read = request
      ? userService.getAgent(agentId, token, controller.signal)
      : userService.getAgent(agentId, token);
    read
      .then((response) => {
        if (!response.ok) throw response;
        return response.json();
      })
      .then((record: Agent) => {
        if (!controller.signal.aborted)
          setState({ id: agentId, agent: record, error: false });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        // A temporary outage after a save shouldn't dismiss its confirmation.
        // A refusal or a deleted agent still replaces the page with an error.
        setState((prev) => {
          const retained = prev.id === agentId ? prev.agent : undefined;
          if (background && retained && (!error?.status || error.status >= 500))
            return prev;
          return {
            id: agentId,
            agent: [401, 403, 404].includes(error?.status)
              ? undefined
              : retained,
            error: true,
          };
        });
      });
    return () => controller.abort();
  }, [agentId, token, request, useSeed]);

  const current = state.id === agentId ? state : undefined;
  // The guard's record until this hook has read one of its own.
  const agent = current?.agent ?? (current?.error ? undefined : seed);
  const reload = useCallback(() => setRequest({}), []);
  const refresh = useCallback(
    () => setRequest({ keepFor: { agentId, token } }),
    [agentId, token],
  );
  const setAgent = useCallback(
    (update: (prev: Agent) => Agent) =>
      setState((prev) => {
        const base = (prev.id === agentId ? prev.agent : undefined) ?? seed;
        return base ? { id: agentId, agent: update(base), error: false } : prev;
      }),
    [agentId, seed],
  );
  return { agent, error: current?.error ?? false, reload, refresh, setAgent };
}
