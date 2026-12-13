import apiClient from '../client';
import endpoints from '../endpoints';
import { withDeadline } from '../withDeadline';
import { ApiError, readRefusal, requestFailed } from './apiError';

export type ApprovalMode = 'ask' | 'full';

export interface Device {
  id: string;
  name: string;
  hostname?: string | null;
  os?: string | null;
  arch?: string | null;
  cli_version?: string | null;
  approval_mode: ApprovalMode;
  /** Absent on older servers that do not support conditional updates. */
  settings_revision?: number;
  description?: string | null;
  status: 'active' | 'revoked';
  paired_at?: string | null;
  last_seen_at?: string | null;
  revoked_at?: string | null;
}

export interface PairingResponse {
  device_code: string;
  user_code: string;
  verification_uri?: string;
  expires_in: number;
  interval: number;
}

export interface PairingStatus {
  device_code: string;
  user_code?: string;
  status: 'pending' | 'redeemed' | 'cancelled' | 'expired';
  device_id?: string | null;
  device_name?: string | null;
}

export interface AuditEntry {
  id: number;
  device_id: string;
  invocation_id: string;
  command: string;
  working_dir?: string | null;
  approval_mode: string;
  decision: string;
  decision_reason?: string | null;
  error?: string | null;
  exit_code?: number | null;
  duration_ms?: number | null;
  issued_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  created_at: string;
}

/**
 * A non-2xx device API response; `code` is the server's `error` field, and
 * also its message (the server's own text is not shown).
 */
export class DevicesApiError extends ApiError {
  constructor(status: number, code?: string) {
    super(status, code || requestFailed(status), code);
    this.name = 'DevicesApiError';
  }
}

// A non-2xx status rejects, so callers never read a `{success: false, error}`
// body as a device, a pairing or a successful revoke.
const json = async (response: Response | unknown) => {
  const r = response as Response;
  if (!('json' in r) || typeof r.json !== 'function') return r as unknown;
  if (typeof r.ok === 'boolean' && !r.ok) {
    throw new DevicesApiError(r.status, (await readRefusal(r)).code);
  }
  return r.json();
};

// A refusal is known as soon as headers arrive. The deadline can still
// expire while reading its optional error code.
const requestDevice = (
  request: (signal: AbortSignal) => Promise<Response>,
): Promise<Device> => {
  let refusedStatus: number | undefined;
  return withDeadline(async (signal) => {
    const response = await request(signal);
    if (!signal.aborted && response.ok === false)
      refusedStatus = response.status;
    return (await json(response)) as Device;
  }).catch((error) => {
    if (error?.name === 'AbortError' && refusedStatus !== undefined)
      throw new DevicesApiError(refusedStatus);
    throw error;
  });
};

const devicesService = {
  list: async (token: string | null): Promise<{ devices: Device[] }> => {
    const r = await apiClient.get(endpoints.USER.DEVICES, token);
    return (await json(r)) as { devices: Device[] };
  },

  get: (id: string, token: string | null): Promise<Device> =>
    requestDevice((signal) =>
      apiClient.get(endpoints.USER.DEVICE(id), token, {}, signal),
    ),

  update: (
    id: string,
    payload: Partial<
      Pick<
        Device,
        'name' | 'description' | 'approval_mode' | 'settings_revision'
      >
    >,
    token: string | null,
  ): Promise<Device> =>
    requestDevice((signal) =>
      apiClient.patch(endpoints.USER.DEVICE(id), payload, token, {}, signal),
    ),

  revoke: async (
    id: string,
    token: string | null,
  ): Promise<{ success: boolean }> => {
    const r = await apiClient.delete(endpoints.USER.DEVICE(id), token);
    return (await json(r)) as { success: boolean };
  },

  startPairing: async (
    token: string | null,
    body?: {
      name?: string;
      description?: string;
      approval_mode?: ApprovalMode;
    },
  ): Promise<PairingResponse> => {
    const r = await apiClient.post(
      endpoints.USER.DEVICE_PAIRINGS,
      body ?? {},
      token,
    );
    return (await json(r)) as PairingResponse;
  },

  pollPairing: async (
    deviceCode: string,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<PairingStatus> => {
    const r = await apiClient.get(
      endpoints.USER.DEVICE_PAIRING(deviceCode),
      token,
      {},
      signal,
    );
    return (await json(r)) as PairingStatus;
  },

  cancelPairing: async (
    deviceCode: string,
    token: string | null,
  ): Promise<{ success: boolean }> => {
    const r = await apiClient.delete(
      endpoints.USER.DEVICE_PAIRING(deviceCode),
      token,
    );
    return (await json(r)) as { success: boolean };
  },

  addAutoApprovePattern: async (
    id: string,
    command: string,
    token: string | null,
  ): Promise<{ pattern: string }> => {
    const r = await apiClient.post(
      endpoints.USER.DEVICE_AUTO_APPROVE(id),
      { command },
      token,
    );
    return (await json(r)) as { pattern: string };
  },

  listAudit: async (
    id: string,
    token: string | null,
    limit = 100,
    offset = 0,
  ): Promise<{ entries: AuditEntry[] }> => {
    const r = await apiClient.get(
      endpoints.USER.DEVICE_AUDIT(id, limit, offset),
      token,
    );
    return (await json(r)) as { entries: AuditEntry[] };
  },
};

export default devicesService;
