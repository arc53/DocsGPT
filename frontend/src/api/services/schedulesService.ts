import apiClient from '../client';
import endpoints from '../endpoints';
import { ApiError } from './apiError';
import type {
  ScheduleCreatePayload,
  ScheduleListResponse,
  ScheduleResponse,
  ScheduleRunListResponse,
  ScheduleRunResponse,
  ScheduleStats,
  ScheduleUpdatePayload,
  UserScheduleListResponse,
} from '../../agents/types/schedule';

const json = async (response: Response | unknown) => {
  const r = response as Response;
  if (!('json' in r) || typeof r.json !== 'function') return r as unknown;
  return r.json();
};

/**
 * A refused schedule call: the server's `error` code (`schedule_too_frequent`,
 * say) and its whole answer ride along with the message.
 */
export class ScheduleApiError extends ApiError {
  constructor(...args: ConstructorParameters<typeof ApiError>) {
    super(...args);
    this.name = 'ScheduleApiError';
  }
}

const jsonOrUndefined = async (response: Response | unknown) => {
  try {
    return (await json(response)) as
      { message?: string; error?: unknown } | undefined;
  } catch {
    // A proxy's HTML error page (a 502, say) is not JSON.
    return undefined;
  }
};

/**
 * Return a schedule response body or reject with the server's message (and
 * its `error` code, when it sent one) on HTTP errors. A non-JSON body leaves
 * the message empty so callers can show their own fallback text instead of a
 * JSON parse error.
 */
const bodyOrThrow = async (response: Response | unknown) => {
  const r = response as Response;
  if (r && r.ok === false) {
    const body = await jsonOrUndefined(r);
    throw new ScheduleApiError(
      r.status,
      body?.message || '',
      typeof body?.error === 'string' ? body.error : undefined,
      body && typeof body === 'object'
        ? (body as Record<string, unknown>)
        : undefined,
    );
  }
  const body = await jsonOrUndefined(r);
  if (body === undefined) throw new Error('');
  return body;
};

const schedulesService = {
  /** The caller's own schedules across every agent, agentless ones included. */
  listAll: async (token: string | null): Promise<UserScheduleListResponse> => {
    const r = await apiClient.get(endpoints.USER.USER_SCHEDULES, token);
    if (!(r as Response).ok) {
      throw new Error(`Schedules failed: ${(r as Response).status}`);
    }
    return (await json(r)) as UserScheduleListResponse;
  },

  listForAgent: async (
    agentId: string,
    token: string | null,
  ): Promise<ScheduleListResponse> => {
    const r = await apiClient.get(
      endpoints.USER.AGENT_SCHEDULES(agentId),
      token,
    );
    return (await bodyOrThrow(r)) as ScheduleListResponse;
  },

  statsForAgent: async (
    agentId: string,
    token: string | null,
    days = 30,
  ): Promise<ScheduleStats> => {
    const r = await apiClient.get(
      endpoints.USER.AGENT_SCHEDULE_STATS(agentId, days),
      token,
    );
    // The error body ({success: false, message}) is not stats: reject so the
    // caller shows "—" instead of empty totals.
    if (!(r as Response).ok) {
      throw new Error(`Schedule stats failed: ${(r as Response).status}`);
    }
    return (await json(r)) as ScheduleStats;
  },

  create: async (
    agentId: string,
    payload: ScheduleCreatePayload,
    token: string | null,
  ): Promise<ScheduleResponse> => {
    const r = await apiClient.post(
      endpoints.USER.AGENT_SCHEDULES(agentId),
      payload,
      token,
    );
    return (await bodyOrThrow(r)) as ScheduleResponse;
  },

  get: async (id: string, token: string | null): Promise<ScheduleResponse> => {
    const r = await apiClient.get(endpoints.USER.SCHEDULE(id), token);
    return (await bodyOrThrow(r)) as ScheduleResponse;
  },

  update: async (
    id: string,
    payload: ScheduleUpdatePayload,
    token: string | null,
  ): Promise<ScheduleResponse> => {
    const r = await apiClient.put(endpoints.USER.SCHEDULE(id), payload, token);
    return (await bodyOrThrow(r)) as ScheduleResponse;
  },

  setPaused: async (
    id: string,
    action: 'pause' | 'resume',
    token: string | null,
  ): Promise<ScheduleResponse> => {
    const r = await apiClient.patch(
      endpoints.USER.SCHEDULE(id),
      { action },
      token,
    );
    return (await bodyOrThrow(r)) as ScheduleResponse;
  },

  remove: async (
    id: string,
    token: string | null,
  ): Promise<{ success: boolean }> => {
    const r = await apiClient.delete(endpoints.USER.SCHEDULE(id), token);
    return (await json(r)) as { success: boolean };
  },

  runNow: async (
    id: string,
    token: string | null,
  ): Promise<ScheduleRunResponse> => {
    const r = await apiClient.post(
      endpoints.USER.SCHEDULE_RUN_NOW(id),
      {},
      token,
    );
    return (await bodyOrThrow(r)) as ScheduleRunResponse;
  },

  listRuns: async (
    id: string,
    limit: number | undefined,
    offset: number | undefined,
    token: string | null,
  ): Promise<ScheduleRunListResponse> => {
    const r = await apiClient.get(
      endpoints.USER.SCHEDULE_RUNS(id, limit, offset),
      token,
    );
    return (await bodyOrThrow(r)) as ScheduleRunListResponse;
  },

  getRun: async (
    id: string,
    runId: string,
    token: string | null,
  ): Promise<ScheduleRunResponse> => {
    const r = await apiClient.get(
      endpoints.USER.SCHEDULE_RUN(id, runId),
      token,
    );
    return (await bodyOrThrow(r)) as ScheduleRunResponse;
  },
};

export default schedulesService;
