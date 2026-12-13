import { ApiError } from '../api/services/apiError';
import devicesService, { type Device } from '../api/services/devicesService';
import { pythonStrip } from '../utils/pythonStrip';

export type DeviceChanges = Partial<
  Pick<Device, 'name' | 'approval_mode'> & { description: string }
>;

export type DeviceSave = {
  device: Device;
  changes: DeviceChanges;
  conflict?: 'refresh' | 'confirm';
};

/** A refused revision stays refused even if the follow-up read fails. */
export class DeviceConflict extends Error {
  current?: Device;

  get stage(): 'refresh' | 'confirm' {
    return this.current ? 'confirm' : 'refresh';
  }
}

function validDevice(next: Device, id: string): boolean {
  return (
    next?.id === id &&
    typeof next.name === 'string' &&
    (next.approval_mode === 'ask' || next.approval_mode === 'full')
  );
}

/** A missing or already refused revision cannot authorize another write. */
export function isFreshRevision(current: Device, previous: Device): boolean {
  return (
    validDevice(current, previous.id) &&
    current.settings_revision !== undefined &&
    current.settings_revision >= 0 &&
    Number.isSafeInteger(current.settings_revision) &&
    current.settings_revision !== previous.settings_revision
  );
}

/** A successful PATCH must confirm this edit and advance the revision. */
async function patchDevice(
  device: Device,
  changes: DeviceChanges,
  token: string | null,
): Promise<Device> {
  const revision = device.settings_revision;
  const next = await devicesService.update(
    device.id,
    {
      ...changes,
      ...(revision !== undefined && { settings_revision: revision }),
    },
    token,
  );
  if (
    !validDevice(next, device.id) ||
    (revision !== undefined && next.settings_revision !== revision + 1) ||
    (changes.name !== undefined && next.name !== pythonStrip(changes.name)) ||
    (changes.description !== undefined &&
      (next.description ?? '') !== pythonStrip(changes.description)) ||
    (changes.approval_mode && next.approval_mode !== changes.approval_mode)
  )
    throw new Error('Unconfirmed device update');
  return next;
}

/**
 * Refresh a stale baseline for explicit retry. Even the very next revision
 * could be another editor's change after this tab lost a response.
 */
export async function saveDeviceChanges(
  { device, changes, conflict }: DeviceSave,
  getToken: () => string | null | undefined,
): Promise<Device> {
  if (conflict !== 'refresh') {
    const token = getToken();
    if (token === undefined) throw new Error('Stale device save');
    try {
      return await patchDevice(device, changes, token);
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 409) throw error;
      // A conditional PATCH can return a 409 whose body never arrives.
      const missingCode =
        error.code === undefined && device.settings_revision !== undefined;
      if (!missingCode && error.code !== 'device_revision_conflict')
        throw error;
    }
  }

  // Once the revision has been refused, retries only read until a fresh
  // snapshot is available. Leave the next write to a separate user action.
  const refusal = new DeviceConflict('Device settings changed');
  const readToken = getToken();
  if (readToken === undefined) throw refusal;
  const current = await devicesService
    .get(device.id, readToken)
    .catch(() => undefined);
  if (current && getToken() !== undefined && isFreshRevision(current, device))
    refusal.current = current;
  throw refusal;
}
