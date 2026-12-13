import { ApiError } from '../api/services/apiError';
import devicesService, { type Device } from '../api/services/devicesService';
import { pythonStrip } from '../utils/pythonStrip';

export type DeviceChanges = Partial<
  Pick<Device, 'name' | 'approval_mode'> & { description: string }
>;

export type DeviceSave = {
  device: Device;
  changes: DeviceChanges;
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
 * Refresh a stale baseline for explicit retry. Even the very next revision
 * could be another editor's change after this tab lost a response.
 */
export async function saveDeviceChanges(
  { device, changes }: DeviceSave,
  getToken: () => string | null | undefined,
  onConflict: (current: Device, error: ApiError) => void,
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
    if (
      getToken() !== undefined &&
      validDevice(current, device.id) &&
      current.settings_revision !== undefined
    )
      onConflict(current, error);
    throw error;
  }
}
