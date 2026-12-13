import { ApiError } from '../api/services/apiError';
import devicesService, { type Device } from '../api/services/devicesService';
import { pythonStrip } from '../utils/pythonStrip';

export type DeviceChanges = Partial<
  Pick<Device, 'name' | 'approval_mode'> & { description: string }
>;

export type DeviceSave = {
  device: Device;
  changes: DeviceChanges;
  reversingFull: boolean;
};

function validDevice(next: Device, id: string): boolean {
  return (
    next?.id === id &&
    typeof next.name === 'string' &&
    (next.approval_mode === 'ask' || next.approval_mode === 'full')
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
 * Refresh a stale baseline for explicit retry. Only a queued return to Ask
 * after an uncertain Full can retry automatically, once, and only if that
 * won't replace someone else's text edits.
 */
export async function saveDeviceChanges(
  { device, changes, reversingFull }: DeviceSave,
  getToken: () => string | null | undefined,
  onConflict: (current: Device) => void,
): Promise<Device> {
  const token = getToken();
  if (token === undefined) throw new Error('Stale device save');
  try {
    return await patchDevice(device, changes, token);
  } catch (error) {
    if (
      !(error instanceof ApiError) ||
      error.status !== 409 ||
      error.code !== 'device_revision_conflict'
    )
      throw error;
    const readToken = getToken();
    if (readToken === undefined) throw error;
    const current = await devicesService.get(device.id, readToken);
    const retryToken = getToken();
    if (
      retryToken === undefined ||
      !validDevice(current, device.id) ||
      current.settings_revision === undefined
    )
      throw error;
    onConflict(current);
    if (
      !reversingFull ||
      changes.approval_mode !== 'ask' ||
      current.approval_mode !== 'full' ||
      device.settings_revision === undefined ||
      current.settings_revision !== device.settings_revision + 1 ||
      (changes.name !== undefined && current.name !== device.name) ||
      (changes.description !== undefined &&
        current.description !== device.description)
    )
      throw error;
    return patchDevice(current, changes, retryToken);
  }
}
