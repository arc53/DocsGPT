import { configureStore } from '@reduxjs/toolkit';
import { createInstance } from 'i18next';
import { act, type ComponentProps } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

import apiClient from '../api/client';
import { ApiError } from '../api/services/apiError';
import en from '../locale/en.json';
import DeviceSaveToast from '../notifications/DeviceSaveToast';
import preference, { setToken } from '../preferences/preferenceSlice';

const i18n = createInstance();
const auth = { token: 'token' as string | null };
const sessionToken = (sub: string, generation: number) =>
  `header.${btoa(JSON.stringify({ sub, generation }))}.signature`;

vi.mock('react-i18next', () => ({
  Trans: ({ i18nKey }: { i18nKey: string }) => i18nKey,
  useTranslation: () => ({
    t: (
      key: string,
      opts?: { time?: string; name?: string; status?: string },
    ) =>
      opts?.name
        ? `${key}(${opts.name})`
        : opts?.time
          ? `${opts.status} · ${key}(${opts.time})`
          : i18n.t(key, opts),
  }),
}));

vi.mock('../hooks', () => ({
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

const copy = vi.hoisted(() => vi.fn());
vi.mock('copy-to-clipboard', () => ({ default: copy }));
// Keep the real modal while capturing its props for direct handler checks.
const confirmProps: { current: Record<string, unknown> | null } = {
  current: null,
};
vi.mock('../modals/ConfirmationModal', async (importOriginal) => {
  const { default: ConfirmationModal } =
    await importOriginal<typeof import('../modals/ConfirmationModal')>();
  return {
    default: (props: ComponentProps<typeof ConfirmationModal>) => {
      confirmProps.current = props;
      return <ConfirmationModal {...props} />;
    },
  };
});

const getDevice = vi.fn();
const revokeDevice = vi.fn();
const updateDevice = vi.fn();
const listAudit = vi.fn();
vi.mock('../api/services/devicesService', () => ({
  default: {
    get: (...args: unknown[]) => getDevice(...args),
    revoke: (...args: unknown[]) => revokeDevice(...args),
    update: (...args: unknown[]) => updateDevice(...args),
    listAudit: (...args: unknown[]) => listAudit(...args),
  },
}));

import type { Device } from '../api/services/devicesService';
import type { UserToolType } from './types';
import deviceSaves from './deviceSavesSlice';
import RemoteDeviceConfig from './RemoteDeviceConfig';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const goBack = vi.fn();

const makeStore = () =>
  configureStore({ reducer: { preference, deviceSaves } });
let store: ReturnType<typeof makeStore>;

const page = (selectedTool: UserToolType | null) => {
  store.dispatch(setToken(auth.token));
  return (
    <Provider store={store}>
      <MemoryRouter>
        {selectedTool && (
          <RemoteDeviceConfig tool={selectedTool} handleGoBack={goBack} />
        )}
        <DeviceSaveToast />
      </MemoryRouter>
    </Provider>
  );
};

const tool = {
  id: 'tool-1',
  name: 'remote_device',
  displayName: 'Remote device',
  config: { device_id: 'dev-1' },
} as unknown as UserToolType;

const nextTool = {
  ...tool,
  id: 'tool-2',
  config: { device_id: 'dev-2' },
};

const device = (overrides: Partial<Device>): Device => ({
  id: 'dev-1',
  name: 'Laptop',
  approval_mode: 'ask',
  status: 'active',
  last_seen_at: null,
  ...overrides,
});

const deferredDevice = <T = Device,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
};

describe('RemoteDeviceConfig', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeAll(async () => {
    const { cliVersion } = en.settings.devices;
    await i18n.init({
      lng: 'en',
      resources: {
        en: { translation: { settings: { devices: { cliVersion } } } },
      },
    });
  });

  beforeEach(() => {
    getDevice.mockReset();
    revokeDevice.mockReset();
    updateDevice.mockReset();
    listAudit.mockReset().mockResolvedValue({ entries: [] });
    copy.mockReset().mockResolvedValue(true);
    goBack.mockReset();
    auth.token = 'token';
    store = makeStore();
    confirmProps.current = null;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const renderTool = async (selectedTool: UserToolType = tool) => {
    await act(async () => {
      root.render(page(selectedTool));
    });
  };

  const render = async (d: Device) => {
    getDevice.mockResolvedValue(d);
    await renderTool();
  };

  const statusTags = () =>
    Array.from(container.querySelectorAll<HTMLElement>('[data-status-level]'));

  it('separates the editable fields from saved connection facts and a copyable device ID', async () => {
    await render(device({ approval_mode: 'full' }));
    const cards = container.querySelectorAll(
      '[data-slot="card"][data-variant="subtle"][data-padding="lg"]',
    );
    expect(cards).toHaveLength(2);
    const [settings, connection] = cards;
    expect(settings.textContent).toContain('settings.devices.identity');
    expect(settings.textContent).toContain('settings.devices.access');
    expect(settings.querySelector('[data-status-level]')).toBeNull();
    expect(settings.querySelector('[role="alert"]')?.textContent).toBe(
      'settings.devices.fullAccessWarning',
    );
    expect(nameInput().getAttribute('aria-required')).toBe('true');
    const description = settings.querySelector(
      'input[placeholder="settings.devices.descriptionPlaceholder"]',
    )!;
    expect(
      document.getElementById(description.getAttribute('aria-describedby')!)
        ?.textContent,
    ).toBe('settings.devices.descriptionHint');
    expect(connection.textContent).toContain('settings.devices.offlineHint');
    expect(connection.textContent).toContain('settings.devices.auditTitle');
    expect(
      connection.querySelector('[data-status-level="warning"]')?.textContent,
    ).toBe('settings.devices.approvalFull');
    expect(connection.querySelector('dl code')?.textContent).toBe('dev-1');
    const copyButton = connection.querySelector<HTMLButtonElement>(
      'button[aria-label="conversation.copy"]',
    )!;
    await act(async () => copyButton.click());
    expect(copy).toHaveBeenCalledWith('dev-1');
  });

  it('renders the CLI version as plain text without HTML entities', async () => {
    await render(device({ cli_version: 'dev/build&test' }));
    expect(container.querySelector('dl')?.textContent).toContain(
      'CLI dev/build&test',
    );
  });

  it('shows an online device as a success tag', async () => {
    await render(device({ last_seen_at: new Date().toISOString() }));
    const pill = statusTags().find((el) =>
      el.textContent?.includes('settings.devices.online'),
    );
    expect(pill?.dataset.statusLevel).toBe('success');
  });

  it('says when an offline device was last seen with the shared relative time', async () => {
    const fiveMinutesAgo = new Date(Date.now() - 5 * 60_000).toISOString();
    await render(device({ last_seen_at: fiveMinutesAgo }));
    const pill = statusTags().find((el) =>
      el.textContent?.includes('settings.devices.offline'),
    )!;
    expect(pill.textContent).toContain('settings.devices.seen(5 minutes ago)');
  });

  it('shows the em dash for a device never seen', async () => {
    await render(device({}));
    const lastSeen = Array.from(container.querySelectorAll('dt')).find(
      (el) => el.textContent === 'settings.devices.lastSeenLabel',
    )!;
    expect(lastSeen.nextElementSibling?.textContent).toBe('—');
  });

  it('shows an offline device as a neutral tag', async () => {
    await render(device({}));
    const pill = statusTags().find((el) =>
      el.textContent?.includes('settings.devices.offline'),
    );
    expect(pill?.dataset.statusLevel).toBe('neutral');
  });

  it('marks full approval with a warning tag and alert', async () => {
    await render(device({ approval_mode: 'full' }));
    const pill = statusTags().find((el) =>
      el.textContent?.includes('settings.devices.approvalFull'),
    );
    expect(pill?.dataset.statusLevel).toBe('warning');

    const warning = Array.from(
      container.querySelectorAll<HTMLElement>('[role="alert"]'),
    ).find((el) =>
      el.textContent?.includes('settings.devices.fullAccessWarning'),
    );
    expect(warning?.dataset.variant).toBe('warning');
    expect(warning?.querySelector('svg')).not.toBeNull();
  });

  const selectMode = async (mode: 'ask' | 'full') => {
    const trigger = container.querySelector<HTMLElement>('[role="combobox"]')!;
    const pressEnter = async (element: HTMLElement) => {
      await act(async () => {
        element.dispatchEvent(
          new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }),
        );
      });
    };
    await pressEnter(trigger);
    const label =
      mode === 'ask'
        ? 'settings.devices.approvalAsk'
        : 'settings.devices.approvalFull';
    const item = Array.from(
      document.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((el) => el.textContent === label)!;
    await pressEnter(item);
    expect(trigger.textContent).toBe(label);
  };
  const checkModes = (saved: 'ask' | 'full', draft: 'ask' | 'full') => {
    expect(
      statusTags().some(
        (el) => el.textContent === 'settings.devices.approvalFull',
      ),
    ).toBe(saved === 'full');
    const warnings = container.querySelectorAll(
      '[role="alert"][data-variant="warning"]',
    );
    expect(warnings).toHaveLength(draft === 'full' ? 1 : 0);
    expect(
      container.textContent?.includes(
        'settings.devices.approvalAskDescription',
      ),
    ).toBe(draft === 'ask');
    expect(container.textContent).not.toContain(
      'settings.devices.approvalFullDescription',
    );
  };

  it.each([
    ['ask', 'full'],
    ['full', 'ask'],
  ] as const)(
    'shows %s until the server confirms %s after failure and retry',
    async (saved, draft) => {
      const pending = deferredDevice();
      updateDevice
        .mockReturnValueOnce(pending.promise)
        .mockResolvedValueOnce(device({ approval_mode: draft }));
      await render(device({ approval_mode: saved }));
      await selectMode(draft);
      checkModes(saved, draft);
      await clickSave();
      expect(updateDevice).toHaveBeenCalledWith(
        'dev-1',
        { approval_mode: draft },
        'token',
      );
      checkModes(saved, draft);
      await act(async () => pending.reject(new Error('down')));
      expect(
        container.querySelector('[role="alert"][data-variant="destructive"]')
          ?.textContent,
      ).toContain('common.actionFailed');
      checkModes(saved, draft);
      await clickSave();
      checkModes(draft, draft);
      expect(status()).toBeUndefined();
    },
  );

  it.each([
    ['ask', 'full'],
    ['full', 'ask'],
  ] as const)(
    'retains the queued %s draft when an earlier %s change completes',
    async (initial, first) => {
      const pending = deferredDevice();
      const queued = deferredDevice();
      updateDevice
        .mockReturnValueOnce(pending.promise)
        .mockReturnValueOnce(queued.promise);
      await render(device({ approval_mode: initial }));
      await selectMode(first);
      await clickSave();
      await selectMode(initial);
      expect(status()).toBe('settings.tools.unsavedChanges');
      await clickCrumb();
      await act(async () =>
        dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
      );
      expect(updateDevice).toHaveBeenCalledOnce();
      await act(async () => pending.resolve(device({ approval_mode: first })));
      expect(updateDevice).toHaveBeenLastCalledWith(
        'dev-1',
        { approval_mode: initial },
        'token',
      );
      checkModes(first, initial);
      await act(async () => queued.resolve(device({ approval_mode: initial })));
      checkModes(initial, initial);
      expect(goBack).toHaveBeenCalledOnce();
    },
  );

  it('retains edits made during an in-flight save even without a queued save', async () => {
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await render(device({}));
    await selectMode('full');
    await clickSave();
    await selectMode('ask');
    await rename('New draft');
    await act(async () => pending.resolve(device({ approval_mode: 'full' })));
    checkModes('full', 'ask');
    expect(nameInput().value).toBe('New draft');
    expect(status()).toBe('settings.tools.unsavedChanges');
  });

  it('reloads a clean device after renewal and preserves subsequent edits', async () => {
    auth.token = sessionToken('alice', 1);
    await render(device({}));
    auth.token = sessionToken('alice', 2);
    getDevice.mockResolvedValueOnce(device({ approval_mode: 'full' }));
    await renderTool();
    expect(getDevice).toHaveBeenLastCalledWith('dev-1', auth.token);
    checkModes('full', 'full');

    await selectMode('ask');
    auth.token = sessionToken('alice', 3);
    await renderTool();
    expect(getDevice).toHaveBeenCalledTimes(2);
    checkModes('full', 'ask');
  });

  it('keeps a save and later edits through a renewal for the same user', async () => {
    auth.token = sessionToken('alice', 1);
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await render(device({}));
    await selectMode('full');
    await clickSave();
    await rename('Later draft');

    auth.token = sessionToken('alice', 2);
    await renderTool();
    await act(async () => pending.resolve(device({ approval_mode: 'full' })));
    checkModes('full', 'full');
    expect(nameInput().value).toBe('Later draft');
    expect(status()).toBe('settings.tools.unsavedChanges');
    expect(getDevice).toHaveBeenCalledOnce();

    updateDevice.mockResolvedValueOnce(
      device({ name: 'Later draft', approval_mode: 'full' }),
    );
    await clickSave();
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Later draft' },
      auth.token,
    );
    expect(status()).toBeUndefined();
  });

  const queueAskWhileSavingFull = async (
    editedName?: string,
    initial = device({}),
  ) => {
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await render(initial);
    await selectMode('full');
    await clickSave();
    await selectMode('ask');
    if (editedName) await rename(editedName);
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    expect(updateDevice).toHaveBeenCalledOnce();
    return pending;
  };

  it.each([undefined, 'Desk machine'])(
    'saves the queued reversal after Back with a name edit of %s',
    async (editedName) => {
      const pending = await queueAskWhileSavingFull(editedName);
      let stored = device({ approval_mode: 'full' });
      updateDevice.mockImplementationOnce(async (_, patch) => {
        stored = { ...stored, ...patch };
        return stored;
      });
      await act(async () => root.render(null));
      await act(async () => pending.resolve(stored));

      expect(updateDevice.mock.calls).toEqual([
        ['dev-1', { approval_mode: 'full' }, 'token'],
        [
          'dev-1',
          { approval_mode: 'ask', ...(editedName && { name: editedName }) },
          'token',
        ],
      ]);
      expect(stored.approval_mode).toBe('ask');
      expect(stored.name).toBe(editedName ?? 'Laptop');
      expect(goBack).not.toHaveBeenCalled();
    },
  );

  it('drops the queued save if the account changes after navigation', async () => {
    const pending = await queueAskWhileSavingFull('Desk machine');
    await act(async () => root.render(null));
    auth.token = sessionToken('bob', 1);
    store.dispatch(setToken(auth.token));
    await act(async () => pending.resolve(device({ approval_mode: 'full' })));
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(goBack).not.toHaveBeenCalled();
  });

  it('waits for the previous editor’s queued Full change before reopening the same device', async () => {
    const ask = deferredDevice();
    const full = deferredDevice();
    updateDevice
      .mockReturnValueOnce(ask.promise)
      .mockReturnValueOnce(full.promise);
    await render(device({ approval_mode: 'full' }));
    await selectMode('ask');
    await clickSave();
    await selectMode('full');
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    await act(async () => root.render(page(null)));
    await act(async () => ask.resolve(device({})));
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'full' },
      'token',
    );
    await render(device({}));
    expect(getDevice).toHaveBeenCalledOnce();
    expect(container.querySelector('input')).toBeNull();
    const saved = device({ approval_mode: 'full' });
    getDevice.mockResolvedValueOnce(saved);
    await act(async () => full.resolve(saved));
    expect(getDevice).toHaveBeenCalledTimes(2);
    checkModes('full', 'full');
    expect(goBack).not.toHaveBeenCalled();
  });

  it('does not resume an old queue when the account switches away and back', async () => {
    const pending = await queueAskWhileSavingFull();
    await act(async () => root.render(page(null)));
    store.dispatch(setToken(sessionToken('other', 1)));
    store.dispatch(setToken(auth.token));
    await render(device({}));
    expect(getDevice).toHaveBeenCalledTimes(2);
    await act(async () => pending.resolve(device({ approval_mode: 'full' })));
    expect(updateDevice).toHaveBeenCalledOnce();
  });

  const saveToast = () =>
    container.querySelector<HTMLElement>('[data-slot="toast"]');
  const failAfterBack = async () => {
    auth.token = sessionToken('alice', 1);
    const pending = await queueAskWhileSavingFull('Desk');
    updateDevice.mockRejectedValueOnce(new ApiError(403, 'Denied'));
    await act(async () => root.render(page(null)));
    await act(async () =>
      pending.resolve(device({ approval_mode: 'full', settings_revision: 1 })),
    );
    expect(saveToast()?.textContent).toContain(
      'settings.devices.saveError(Laptop)',
    );
    expect(saveToast()?.textContent).toContain('settings.devices.approvalAsk');
    expect(saveToast()?.textContent).not.toContain(
      'settings.devices.confirmAsk',
    );
    expect(dialogButton(saveToast()!, 'retry')).toBeDefined();
  };

  it('retries a failed reversal after Back in place with the renewed token', async () => {
    await failAfterBack();
    auth.token = sessionToken('alice', 2);
    await act(async () => root.render(page(null)));
    const retry = () =>
      saveToast()!.querySelector<HTMLButtonElement>(
        '[data-slot="toast-footer"] button',
      )!;
    updateDevice.mockRejectedValueOnce(new ApiError(403, 'Denied'));
    await act(async () => retry().click());
    expect(retry().disabled).toBe(false);
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await act(async () => retry().click());
    expect(retry().disabled).toBe(true);
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Desk', approval_mode: 'ask', settings_revision: 1 },
      auth.token,
    );
    await act(async () =>
      pending.resolve(device({ name: 'Desk', settings_revision: 2 })),
    );
    expect(saveToast()).toBeNull();
    expect(goBack).not.toHaveBeenCalled();
  });

  it('clears a failed save on account change', async () => {
    await failAfterBack();
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await act(async () =>
      saveToast()!
        .querySelector<HTMLButtonElement>('[data-slot="toast-footer"] button')!
        .click(),
    );
    auth.token = sessionToken('bob', 1);
    await act(async () => root.render(page(null)));
    expect(saveToast()).toBeNull();
    await act(async () => pending.reject(new ApiError(403, 'Denied')));
    expect(saveToast()).toBeNull();
    expect(store.getState().deviceSaves.byDevice).toEqual({});
  });

  it('lets the user dismiss a failed save without retrying it', async () => {
    await failAfterBack();
    await act(async () =>
      saveToast()!
        .querySelector<HTMLButtonElement>(
          '[aria-label="notifications.dismiss"]',
        )!
        .click(),
    );
    expect(saveToast()).toBeNull();
    expect(updateDevice).toHaveBeenCalledTimes(2);
    expect(store.getState().deviceSaves.byDevice).toEqual({});
  });

  it('restores a failed save into the reopened editor for review and retry', async () => {
    await failAfterBack();
    await render(device({ approval_mode: 'full', settings_revision: 1 }));
    expect(saveToast()).toBeNull();
    expect(nameInput().value).toBe('Desk');
    checkModes('full', 'ask');
    expect(container.textContent).toContain('common.actionFailed');
    updateDevice.mockResolvedValueOnce(
      device({ name: 'Desk', settings_revision: 2 }),
    );
    await clickSave();
    checkModes('ask', 'ask');
    expect(status()).toBeUndefined();
  });

  it('confirms Ask even when the response to a committed Full change is lost', async () => {
    const pending = await queueAskWhileSavingFull();
    const dialog = saveDialog()!;
    let stored = device({ approval_mode: 'full' });
    const queued = deferredDevice();
    updateDevice.mockReturnValueOnce(queued.promise);
    await act(async () => pending.reject(new TypeError('Connection lost')));
    expect(updateDevice.mock.calls).toEqual([
      ['dev-1', { approval_mode: 'full' }, 'token'],
      ['dev-1', { approval_mode: 'ask' }, 'token'],
    ]);
    expect(saveDialog()).toBe(dialog);
    expect(goBack).not.toHaveBeenCalled();

    await act(async () => queued.reject(new ApiError(403, 'Denied')));
    expect(saveDialog()).toBe(dialog);
    expect(saveToast()).toBeNull();
    expect(dialog.querySelector('[role="alert"]')?.textContent).toContain(
      'common.actionFailed',
    );
    expect(goBack).not.toHaveBeenCalled();
    expect(stored.approval_mode).toBe('full');
    checkModes('ask', 'ask');

    updateDevice.mockImplementationOnce(async (_, patch) => {
      stored = { ...stored, ...patch };
      return stored;
    });
    await act(async () =>
      dialogButton(dialog, 'components.unsavedChanges.save').click(),
    );
    expect(stored.approval_mode).toBe('ask');
    expect(saveDialog()).toBeUndefined();
    expect(goBack).toHaveBeenCalledOnce();
  });

  const conflict = () =>
    new ApiError(409, 'Conflict', 'device_revision_conflict');

  it('warns inline before replacing a conflicting Full and clears the warning after save', async () => {
    await render(device({ approval_mode: 'full', settings_revision: 1 }));
    await selectMode('ask');
    updateDevice.mockRejectedValueOnce(conflict());
    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 2 }),
    );
    await clickSave();
    checkModes('full', 'ask');
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      'settings.devices.confirmAsk',
    );
    expect(updateDevice).toHaveBeenCalledOnce();
    updateDevice.mockResolvedValueOnce(device({ settings_revision: 3 }));
    await clickSave();
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'ask', settings_revision: 2 },
      'token',
    );
    expect(container.querySelector('[role="alert"]')).toBeNull();
    checkModes('ask', 'ask');
  });

  it('keeps the conflict warning inline after cancelling the leave dialog', async () => {
    const pending = await queueAskWhileSavingFull(
      undefined,
      device({ settings_revision: 0 }),
    );
    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 1 }),
    );
    await act(async () => pending.reject(conflict()));
    await act(async () => dialogButton(saveDialog()!, 'cancel').click());
    expect(saveDialog()).toBeUndefined();
    expect(container.textContent).toContain('settings.devices.confirmAsk');
    updateDevice.mockRejectedValueOnce(new ApiError(403, 'Denied'));
    await clickSave();
    expect(container.textContent).toContain('common.actionFailed');
    expect(container.textContent).not.toContain('settings.devices.confirmAsk');
  });

  it('warns before the first dialog Save if an inline conflict arrives while the dialog is open', async () => {
    await render(device({ approval_mode: 'full', settings_revision: 1 }));
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await selectMode('ask');
    await clickSave();
    await clickCrumb();
    const dialog = saveDialog()!;
    expect(dialog.querySelector('[role="alert"]')).toBeNull();
    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 2 }),
    );
    await act(async () => pending.reject(conflict()));
    expect(dialog.querySelector('[role="alert"]')?.textContent).toBe(
      'settings.devices.confirmAsk',
    );
    expect(updateDevice).toHaveBeenCalledOnce();
    updateDevice.mockResolvedValueOnce(device({ settings_revision: 3 }));
    await act(async () =>
      dialogButton(dialog, 'components.unsavedChanges.save').click(),
    );
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'ask', settings_revision: 2 },
      'token',
    );
    expect(goBack).toHaveBeenCalledOnce();
  });

  it('holds the queued reversal when the conflict read times out and retries only the read', async () => {
    const pending = await queueAskWhileSavingFull(
      'Desk',
      device({ settings_revision: 0 }),
    );
    const read = deferredDevice();
    getDevice.mockReturnValueOnce(read.promise);
    await act(async () => pending.reject(conflict()));
    expect(getDevice).toHaveBeenCalledTimes(2);
    await act(async () =>
      read.reject(new DOMException('Timeout', 'AbortError')),
    );
    expect(updateDevice).toHaveBeenCalledOnce();
    const dialog = saveDialog()!;
    expect(dialog.textContent).toContain('settings.devices.refreshConflict');
    expect(nameInput().value).toBe('Desk');
    expect(goBack).not.toHaveBeenCalled();

    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 2 }),
    );
    await act(async () => dialogButton(dialog, 'retry').click());
    expect(getDevice).toHaveBeenCalledTimes(3);
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(dialog.textContent).toContain('settings.devices.confirmAsk');
    checkModes('full', 'ask');
    expect(goBack).not.toHaveBeenCalled();

    updateDevice.mockResolvedValueOnce(
      device({ name: 'Desk', settings_revision: 3 }),
    );
    await act(async () =>
      dialogButton(dialog, 'components.unsavedChanges.save').click(),
    );
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Desk', approval_mode: 'ask', settings_revision: 2 },
      'token',
    );
    expect(goBack).toHaveBeenCalledOnce();
  });

  it('keeps an inline draft through failed and incomplete conflict reads', async () => {
    await render(device({ settings_revision: 0 }));
    await rename('Desk');
    updateDevice.mockRejectedValueOnce(conflict());
    getDevice
      .mockRejectedValueOnce(new TypeError('offline'))
      .mockResolvedValueOnce(device({}))
      .mockResolvedValueOnce(device({ settings_revision: 0 }))
      .mockResolvedValueOnce(
        device({ approval_mode: 'full', settings_revision: 1 }),
      );
    await clickSave();
    for (let attempt = 0; attempt < 3; attempt++) {
      expect(container.textContent).toContain(
        'settings.devices.refreshConflict',
      );
      await act(async () => dialogButton(actions(), 'retry').click());
      expect(updateDevice).toHaveBeenCalledOnce();
      expect(nameInput().value).toBe('Desk');
    }
    checkModes('full', 'full');
    expect(container.textContent).not.toContain(
      'settings.devices.refreshConflict',
    );
    updateDevice.mockResolvedValueOnce(
      device({ name: 'Desk', approval_mode: 'full', settings_revision: 2 }),
    );
    await clickSave();
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Desk', settings_revision: 1 },
      'token',
    );
  });

  it('retries a failed conflict read after navigation before sending the draft', async () => {
    const pending = await queueAskWhileSavingFull(
      undefined,
      device({ settings_revision: 0 }),
    );
    await act(async () => root.render(page(null)));
    getDevice.mockRejectedValueOnce(new TypeError('offline'));
    // The 409 headers arrived, but its error body timed out.
    await act(async () => pending.reject(new ApiError(409, 'Conflict')));
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(saveToast()?.textContent).toContain(
      'settings.devices.refreshConflict',
    );
    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 1 }),
    );
    await act(async () => dialogButton(saveToast()!, 'retry').click());
    expect(getDevice).toHaveBeenCalledTimes(3);
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(saveToast()?.textContent).not.toContain(
      'settings.devices.refreshConflict',
    );
    expect(saveToast()?.textContent).toContain('settings.devices.confirmAsk');
    expect(
      dialogButton(saveToast()!, 'settings.devices.switchToAsk'),
    ).toBeDefined();
  });

  it('keeps a failed conflict read pending when reopening without a revision', async () => {
    const pending = await queueAskWhileSavingFull(
      'Desk',
      device({ settings_revision: 0 }),
    );
    await act(async () => root.render(page(null)));
    getDevice.mockRejectedValueOnce(new TypeError('offline'));
    await act(async () => pending.reject(conflict()));
    await render(device({}));
    expect(saveToast()).toBeNull();
    expect(nameInput().value).toBe('Desk');
    expect(container.textContent).toContain('settings.devices.refreshConflict');
    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 1 }),
    );
    await act(async () => dialogButton(actions(), 'retry').click());
    expect(updateDevice).toHaveBeenCalledOnce();
    checkModes('full', 'ask');
    expect(nameInput().value).toBe('Desk');
    expect(container.textContent).toContain('settings.devices.confirmAsk');
  });

  it('retries a queued Ask after Back without undoing a concurrent rename', async () => {
    const pending = await queueAskWhileSavingFull(
      undefined,
      device({ settings_revision: 0 }),
    );
    await act(async () => root.render(page(null)));
    const latest = device({
      name: 'Renamed elsewhere',
      approval_mode: 'full',
      settings_revision: 1,
    });
    getDevice.mockResolvedValueOnce(latest);
    await act(async () => pending.reject(conflict()));
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(saveToast()?.textContent).toContain('settings.devices.confirmAsk');
    expect(dialogButton(saveToast()!, 'retry')).toBeUndefined();

    updateDevice.mockResolvedValueOnce({
      ...latest,
      approval_mode: 'ask',
      settings_revision: 2,
    });
    await act(async () =>
      dialogButton(saveToast()!, 'settings.devices.switchToAsk').click(),
    );
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'ask', settings_revision: 1 },
      'token',
    );
    expect(saveToast()).toBeNull();
  });

  it('asks for confirmation if a toast retry discovers a conflicting Full', async () => {
    await failAfterBack();
    updateDevice.mockRejectedValueOnce(conflict());
    getDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 2 }),
    );
    await act(async () => dialogButton(saveToast()!, 'retry').click());
    expect(saveToast()?.textContent).toContain('settings.devices.confirmAsk');
    expect(updateDevice).toHaveBeenCalledTimes(3);
    await render(device({ approval_mode: 'full', settings_revision: 2 }));
    expect(saveToast()).toBeNull();
    expect(container.textContent).toContain('settings.devices.confirmAsk');
    checkModes('full', 'ask');
    expect(nameInput().value).toBe('Desk');
  });

  it('keeps ordinary Retry when the refreshed device already uses Ask', async () => {
    await failAfterBack();
    updateDevice.mockRejectedValueOnce(conflict());
    getDevice.mockResolvedValueOnce(device({ settings_revision: 2 }));
    await act(async () => dialogButton(saveToast()!, 'retry').click());
    expect(saveToast()?.textContent).not.toContain(
      'settings.devices.confirmAsk',
    );
    expect(dialogButton(saveToast()!, 'retry')).toBeDefined();
  });

  it('releases a stalled PATCH and keeps the reversal of an unconfirmed edit savable', async () => {
    const { default: service } = await vi.importActual<
      typeof import('../api/services/devicesService')
    >('../api/services/devicesService');
    const patch = vi
      .spyOn(apiClient, 'patch')
      .mockReturnValueOnce(new Promise(() => {}));
    updateDevice.mockImplementationOnce(service.update);
    await render(device({}));
    await selectMode('full');
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      await clickSave();
      await selectMode('ask');
      const signal = patch.mock.calls[0][4];
      expect(signal?.aborted).toBe(false);
      await act(async () => vi.advanceTimersByTimeAsync(30_000));
      expect(signal?.aborted).toBe(true);
      expect(store.getState().deviceSaves.byDevice).toEqual({});
      expect(saveButton().disabled).toBe(false);
      updateDevice.mockResolvedValueOnce(device({}));
      await clickSave();
      expect(updateDevice).toHaveBeenLastCalledWith(
        'dev-1',
        { approval_mode: 'ask' },
        'token',
      );
    } finally {
      vi.useRealTimers();
      patch.mockRestore();
    }
  });

  it('unlocks a failed save toast when reading the conflict response stalls', async () => {
    await failAfterBack();
    const { default: service } = await vi.importActual<
      typeof import('../api/services/devicesService')
    >('../api/services/devicesService');
    const get = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      ok: true,
      json: () => new Promise(() => {}),
    });
    getDevice.mockImplementationOnce(service.get);
    updateDevice.mockRejectedValueOnce(conflict());
    const dismiss = () =>
      saveToast()!.querySelector<HTMLButtonElement>(
        '[aria-label="notifications.dismiss"]',
      )!;
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      await act(async () =>
        saveToast()!
          .querySelector<HTMLButtonElement>(
            '[data-slot="toast-footer"] button',
          )!
          .click(),
      );
      expect(dismiss().disabled).toBe(true);
      const signal = get.mock.calls[0][3];
      expect(signal?.aborted).toBe(false);
      await act(async () => vi.advanceTimersByTimeAsync(30_000));
      expect(signal?.aborted).toBe(true);
      expect(dismiss().disabled).toBe(false);
      await act(async () => dismiss().click());
      expect(store.getState().deviceSaves.byDevice).toEqual({});
    } finally {
      vi.useRealTimers();
      get.mockRestore();
    }
  });

  it.each(['lost response', 'revision conflict'])(
    'waits for confirmation before replacing a conflicting Full after a %s',
    async (failure) => {
      const pending = await queueAskWhileSavingFull(
        undefined,
        device({ settings_revision: 0 }),
      );
      getDevice.mockResolvedValueOnce(
        device({ approval_mode: 'full', settings_revision: 1 }),
      );
      const lost = failure === 'lost response';
      if (lost) updateDevice.mockRejectedValueOnce(conflict());
      await act(async () =>
        pending.reject(lost ? new TypeError('Connection lost') : conflict()),
      );
      expect(updateDevice).toHaveBeenCalledTimes(lost ? 2 : 1);
      if (lost)
        expect(updateDevice).toHaveBeenLastCalledWith(
          'dev-1',
          { approval_mode: 'ask', settings_revision: 0 },
          'token',
        );
      checkModes('full', 'ask');
      expect(goBack).not.toHaveBeenCalled();
      const dialog = saveDialog()!;
      expect(dialog.querySelector('[role="alert"]')?.textContent).toContain(
        'settings.devices.confirmAsk',
      );

      updateDevice.mockResolvedValueOnce(device({ settings_revision: 2 }));
      await act(async () =>
        dialogButton(dialog, 'components.unsavedChanges.save').click(),
      );
      expect(updateDevice).toHaveBeenLastCalledWith(
        'dev-1',
        { approval_mode: 'ask', settings_revision: 1 },
        'token',
      );
      expect(goBack).toHaveBeenCalledOnce();
      checkModes('ask', 'ask');
    },
  );

  it('keeps a conflicted Full draft for an explicit retry against the latest device', async () => {
    await render(device({ settings_revision: 2 }));
    await selectMode('full');
    const other = device({ name: 'New name', settings_revision: 3 });
    getDevice.mockResolvedValueOnce(other);
    updateDevice.mockRejectedValueOnce(conflict());
    await clickSave();
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(nameInput().value).toBe('New name');
    checkModes('ask', 'full');
    expect(container.textContent).toContain('common.actionFailed');
    updateDevice.mockResolvedValueOnce({
      ...other,
      approval_mode: 'full',
      settings_revision: 4,
    });
    await clickSave();
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'full', settings_revision: 3 },
      'token',
    );
    checkModes('full', 'full');
    expect(status()).toBeUndefined();
  });

  it('does not confirm an update without a new settings revision', async () => {
    await render(device({ settings_revision: 2 }));
    await selectMode('full');
    updateDevice.mockResolvedValueOnce(
      device({ approval_mode: 'full', settings_revision: 2 }),
    );
    await clickSave();
    checkModes('ask', 'full');
    expect(container.textContent).toContain('common.actionFailed');
  });

  it('keeps reversed edits savable after an uncertain result without a queued save', async () => {
    const pending = deferredDevice();
    updateDevice.mockReturnValueOnce(pending.promise);
    await render(device({}));
    await selectMode('full');
    await rename('Desk machine');
    await clickSave();
    await selectMode('ask');
    await typeInto(nameInput(), 'Laptop');
    await act(async () => pending.reject(new ApiError(502, 'Bad gateway')));
    expect(status()).toBe('settings.tools.unsavedChanges');
    expect(saveButton().disabled).toBe(false);
    updateDevice.mockResolvedValueOnce(device({}));
    await clickSave();
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'ask', name: 'Laptop' },
      'token',
    );
    expect(status()).toBeUndefined();
  });

  it('only sends the changed name after Full was definitively refused', async () => {
    const pending = await queueAskWhileSavingFull('Desk machine');
    updateDevice.mockResolvedValueOnce(device({ name: 'Desk machine' }));
    await act(async () => pending.reject(new ApiError(400, 'Refused')));
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Desk machine' },
      'token',
    );
    checkModes('ask', 'ask');
    expect(goBack).toHaveBeenCalledOnce();
  });

  it.each([
    ['the wrong device', device({ id: 'dev-2', name: 'Desk machine' })],
    [
      'the previous mode',
      device({ approval_mode: 'full', name: 'Desk machine' }),
    ],
    ['a missing rename', device({})],
  ] as const)(
    'keeps the draft and leave dialog if the response contains %s',
    async (_, response) => {
      const pending = await queueAskWhileSavingFull('Desk machine');
      updateDevice.mockResolvedValueOnce(response);
      await act(async () => pending.resolve(device({ approval_mode: 'full' })));
      expect(goBack).not.toHaveBeenCalled();
      expect(
        saveDialog()?.querySelector('[role="alert"]')?.textContent,
      ).toContain('common.actionFailed');
      expect(nameInput().value).toBe('Desk machine');
      checkModes('full', 'ask');
    },
  );

  it.each([
    ['\uFEFFDesk', '\uFEFFDesk'],
    [' \u0085Desk\u001f ', 'Desk'],
  ])(
    'accepts the API normalization of %j for both text fields',
    async (draft, saved) => {
      await render(device({}));
      await rename(draft);
      await typeInto(container.querySelectorAll('input')[1], draft);
      updateDevice.mockResolvedValueOnce(
        device({ name: saved, description: saved }),
      );
      await clickCrumb();
      await act(async () =>
        dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
      );
      expect(updateDevice).toHaveBeenCalledWith(
        'dev-1',
        { name: draft, description: draft },
        'token',
      );
      expect(goBack).toHaveBeenCalledOnce();
      expect(status()).toBeUndefined();
    },
  );

  it('treats a name stripped to nothing by the API as blank', async () => {
    await render(device({}));
    await rename('\u0085\u001f');
    expect(saveButton().disabled).toBe(true);
    await clickCrumb();
    expect(saveDialog()).toBeUndefined();
    expect(leaveDialog()).toBeDefined();
  });

  it('keeps a queued mode change and saves it with the renewed token', async () => {
    auth.token = sessionToken('alice', 1);
    const pending = await queueAskWhileSavingFull();
    updateDevice.mockResolvedValueOnce(device({ approval_mode: 'ask' }));
    auth.token = sessionToken('alice', 2);
    await renderTool();
    await act(async () => pending.resolve(device({ approval_mode: 'full' })));

    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { approval_mode: 'ask' },
      auth.token,
    );
    checkModes('ask', 'ask');
    expect(goBack).toHaveBeenCalledOnce();
  });

  it.each([
    ['a user switch', sessionToken('alice', 1), sessionToken('bob', 1)],
    ['a change of opaque token', 'opaque-a', 'opaque-b'],
    ['sign-out', 'opaque-a', null],
  ] as const)(
    'discards pending and queued saves after %s on the same device',
    async (_, original, next) => {
      auth.token = original;
      const pending = await queueAskWhileSavingFull();
      updateDevice.mockResolvedValueOnce(device({ name: 'New draft' }));

      auth.token = next;
      getDevice.mockResolvedValueOnce(device({ name: 'New session' }));
      await renderTool();
      expect(getDevice).toHaveBeenLastCalledWith('dev-1', next);
      await typeInto(nameInput(), 'New draft');
      await act(async () => pending.resolve(device({ approval_mode: 'full' })));
      expect(updateDevice).toHaveBeenCalledOnce();
      expect(goBack).not.toHaveBeenCalled();
      expect(title()).toBe('New session');
      expect(nameInput().value).toBe('New draft');
      checkModes('ask', 'ask');
    },
  );

  it('does not send a queued save to a newly selected device', async () => {
    const running = deferredDevice();
    updateDevice
      .mockReturnValueOnce(running.promise)
      .mockResolvedValueOnce(
        device({ id: 'dev-2', name: 'Tablet', approval_mode: 'full' }),
      );
    await render(device({}));
    await rename('First');
    await clickSave();
    await typeInto(nameInput(), 'Second');
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    getDevice.mockResolvedValueOnce(device({ id: 'dev-2', name: 'Tablet' }));
    await renderTool(nextTool);
    await selectMode('full');

    await act(async () => running.resolve(device({ name: 'First' })));
    expect(updateDevice).toHaveBeenCalledOnce();
    expect(goBack).not.toHaveBeenCalled();
    expect(title()).toBe('Tablet');
    checkModes('ask', 'full');

    await clickSave();
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-2',
      { approval_mode: 'full' },
      'token',
    );
    checkModes('full', 'full');
  });

  it.each(['success', 'failure'])(
    'ignores a stale save %s after selecting another device',
    async (outcome) => {
      const pending = deferredDevice();
      updateDevice.mockReturnValueOnce(pending.promise);
      await render(device({}));
      await selectMode('full');
      await clickSave();
      getDevice.mockResolvedValueOnce(device({ id: 'dev-2', name: 'Tablet' }));
      await renderTool(nextTool);
      await act(async () => {
        if (outcome === 'success')
          pending.resolve(device({ approval_mode: 'full' }));
        else pending.reject(new Error('down'));
      });
      expect(title()).toBe('Tablet');
      expect(container.querySelector('[role="alert"]')).toBeNull();
      checkModes('ask', 'ask');
    },
  );

  // Revoke is the device's ⋯ at the end of the crumb row, after Save: no
  // danger-zone card.
  it("puts Revoke in the device's menu after Save", async () => {
    await render(device({}));
    expect(container.querySelector('[data-slot="card"][data-tone]')).toBeNull();
    const menu = actions().querySelector<HTMLButtonElement>(
      'button[aria-label="settings.tools.toolActions"]',
    )!;
    expect(menu.dataset.size).toBe('icon');
    expect(actions().lastElementChild).toBe(menu);
    expect(saveButton().dataset.size).toBe('field');
    expect(saveButton().querySelector('svg')).toBeNull();
    await act(async () => {
      menu.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
    });
    const revoke = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((item) => item.textContent === 'settings.devices.revoke')!;
    expect(revoke.dataset.variant).toBe('destructive');
    await act(async () => revoke.click());
    expect(confirmProps.current).toMatchObject({
      modalState: 'ACTIVE',
      message: 'settings.devices.revokeWarning(Laptop)',
      description: 'settings.devices.revokeConsequence',
      submitLabel: 'settings.devices.revoke',
    });
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    await act(async () => dialogButton(dialog, 'cancel').click());
    expect(confirmProps.current!.modalState).toBe('INACTIVE');
    expect(revokeDevice).not.toHaveBeenCalled();
  });

  it('opens Recent activity with a link toggle under its header, no frame', async () => {
    await render(device({}));
    const toggle = Array.from(
      container.querySelectorAll<HTMLButtonElement>('button'),
    ).find((el) => el.textContent === 'settings.devices.auditShow')!;
    expect(toggle).toBeDefined();
    expect(toggle.dataset.variant).toBe('link');
    expect(toggle.dataset.size).toBe('sm');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    const body = container.querySelector<HTMLElement>(
      `#${CSS.escape(toggle.getAttribute('aria-controls')!)}`,
    )!;
    expect(body.dataset.slot).toBe('collapsible');
    expect(body.dataset.state).toBe('closed');
    const section = toggle.closest('section')!;
    expect(section.querySelector('.rounded-xl.border')).toBeNull();
    expect(section.querySelector('h2')?.textContent).toBe(
      'settings.devices.auditTitle',
    );
    expect(listAudit).not.toHaveBeenCalled();
    await act(async () => toggle.click());
    expect(listAudit).toHaveBeenCalledWith('dev-1', 'token', 50, 0);
    expect(toggle.textContent).toBe('settings.devices.auditHide');
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(body.dataset.state).toBe('open');
    await act(async () => toggle.click());
    await act(async () => toggle.click());
    expect(listAudit).toHaveBeenCalledOnce();
    getDevice.mockResolvedValueOnce(device({ id: 'dev-2', name: 'Tablet' }));
    await renderTool(nextTool);
    expect(listAudit).toHaveBeenCalledOnce();
    expect(container.textContent).toContain('settings.devices.auditShow');
  });

  it('a failed revoke rejects so the confirm stays open on the device', async () => {
    revokeDevice.mockRejectedValue(new Error('Request failed (500)'));
    await render(device({}));
    const submit = confirmProps.current!.handleSubmit as () => unknown;
    let result: unknown;
    await act(async () => {
      result = submit();
      await (result as Promise<unknown>).catch(() => undefined);
    });
    await expect(result as Promise<unknown>).rejects.toThrow();
    expect(revokeDevice).toHaveBeenCalledWith('dev-1', 'token');
    expect(goBack).not.toHaveBeenCalled();
  });

  it('a successful revoke resolves and goes back to the list', async () => {
    revokeDevice.mockResolvedValue(undefined);
    await render(device({}));
    const submit = confirmProps.current!.handleSubmit as () => unknown;
    await act(async () => {
      await submit();
    });
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  const openRevoke = async () => {
    const menu = actions().querySelector<HTMLButtonElement>(
      'button[aria-label="settings.tools.toolActions"]',
    )!;
    await act(async () => {
      menu.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
    });
    const revoke = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((item) => item.textContent === 'settings.devices.revoke')!;
    await act(async () => revoke.click());

    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog).not.toBeNull();
    return { dialog, submit: dialogButton(dialog, 'settings.devices.revoke') };
  };

  it.each(['idle', 'pending'])(
    'keeps the %s Revoke confirmation through token renewal and displays a failure',
    async (state) => {
      auth.token = sessionToken('alice', 1);
      const pending = deferredDevice<{ success: boolean }>();
      revokeDevice.mockReturnValueOnce(pending.promise);
      await render(device({}));
      const { dialog, submit } = await openRevoke();
      if (state === 'pending') await act(async () => submit.click());

      auth.token = sessionToken('alice', 2);
      await renderTool();
      expect(getDevice).toHaveBeenCalledOnce();
      expect(document.querySelector('[role="dialog"]')).toBe(dialog);
      if (state === 'idle') await act(async () => submit.click());
      expect(submit.disabled).toBe(true);
      expect(revokeDevice).toHaveBeenCalledWith(
        'dev-1',
        sessionToken('alice', state === 'idle' ? 2 : 1),
      );
      await act(async () => pending.reject(new Error('Refused')));
      expect(dialog.querySelector('[role="alert"]')?.textContent).toContain(
        'common.actionFailed',
      );
      expect(goBack).not.toHaveBeenCalled();
      revokeDevice.mockResolvedValueOnce({ success: true });
      await act(async () => submit.click());
      expect(revokeDevice).toHaveBeenLastCalledWith('dev-1', auth.token);
      expect(goBack).toHaveBeenCalledOnce();
    },
  );

  it.each(['account', 'device'])(
    'discards a pending Revoke after a change of %s',
    async (change) => {
      const pending = deferredDevice<{ success: boolean }>();
      revokeDevice.mockReturnValueOnce(pending.promise);
      await render(device({}));
      const { submit } = await openRevoke();
      await act(async () => submit.click());
      if (change === 'account') auth.token = sessionToken('bob', 1);
      await renderTool(change === 'device' ? nextTool : tool);
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      await act(async () => pending.resolve({ success: true }));
      expect(goBack).not.toHaveBeenCalled();
    },
  );

  it('a failed revoke keeps the real confirmation dialog open with an error', async () => {
    revokeDevice
      .mockResolvedValueOnce({ success: false })
      .mockResolvedValueOnce({ success: true });
    await render(device({}));
    const { dialog, submit } = await openRevoke();
    await act(async () => submit.click());

    expect(revokeDevice).toHaveBeenCalledWith('dev-1', 'token');
    expect(document.querySelector('[role="dialog"]')).toBe(dialog);
    expect(dialog.getAttribute('data-state')).toBe('open');
    expect(dialog.querySelector('[role="alert"]')?.textContent).toContain(
      'common.actionFailed',
    );
    expect(goBack).not.toHaveBeenCalled();
    await act(async () => submit.click());
    expect(revokeDevice).toHaveBeenCalledTimes(2);
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  const typeInto = async (input: HTMLInputElement, value: string) => {
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setValue.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };

  const rename = async (value: string) => {
    const input = Array.from(container.querySelectorAll('input')).find(
      (el) => el.value === 'Laptop',
    )!;
    await typeInto(input, value);
    return input;
  };

  // Use only visible parts of the bar. Its inert copies measure available space.
  const toolbar = () =>
    container.querySelector<HTMLElement>(
      '[data-slot="action-bar"][data-place="chrome"]',
    )!;
  const actions = () =>
    toolbar().querySelector<HTMLElement>('[data-slot="action-bar-items"]')!;
  const start = () =>
    toolbar().querySelector<HTMLElement>('[data-slot="action-bar-start"]')!;
  const saveButton = () =>
    Array.from(actions().querySelectorAll('button')).find(
      (el) => el.textContent === 'settings.tools.save',
    )!;
  const clickSave = async () => {
    await act(async () => saveButton().click());
  };
  const title = () =>
    start().querySelector('[data-slot="action-bar-title"]')?.textContent;
  const status = () =>
    actions().querySelector('[data-slot="action-bar-status"]')?.textContent;
  const clickCrumb = async () => {
    const crumb = start().querySelector('button')!;
    expect(crumb.textContent).toBe('settings.tools.label');
    await act(async () => crumb.click());
  };

  it('keeps the saved name in the bar and marks the draft until a save succeeds', async () => {
    await render(device({}));
    expect(
      start().querySelector(':scope > svg[aria-hidden="true"]'),
    ).not.toBeNull();
    expect(status()).toBeUndefined();
    await rename('Desk machine');
    expect(title()).toBe('Laptop');
    expect(status()).toBe('settings.tools.unsavedChanges');
    updateDevice
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValueOnce(device({ name: 'Desk machine' }));
    await clickSave();
    expect(title()).toBe('Laptop');
    expect(status()).toBe('settings.tools.unsavedChanges');
    await clickSave();
    expect(title()).toBe('Desk machine');
    expect(status()).toBeUndefined();
  });

  it('lets a viewer inspect a device without Save or an empty menu', async () => {
    getDevice.mockResolvedValue(device({}));
    await renderTool({ ...tool, access: 'viewer', allowed_actions: ['use'] });
    expect(actions().querySelector('button')).toBeNull();
    expect(nameInput().disabled).toBe(true);
    expect(
      container.querySelector<HTMLButtonElement>('[role="combobox"]')?.disabled,
    ).toBe(true);
    expect(container.querySelector('[role="note"]')?.textContent).toBe(
      'common.viewOnlyNotice',
    );
    await clickCrumb();
    expect(goBack).toHaveBeenCalledOnce();
  });

  const leaveDialog = () =>
    Array.from(document.querySelectorAll<HTMLElement>('[role="dialog"]')).find(
      (el) => el.textContent?.includes('components.unsavedChanges.leaveTitle'),
    );

  it('the crumb goes back at once with nothing unsaved', async () => {
    await render(device({}));
    await clickCrumb();
    expect(goBack).toHaveBeenCalledTimes(1);
    expect(leaveDialog()).toBeUndefined();
  });

  const saveDialog = () =>
    Array.from(document.querySelectorAll<HTMLElement>('[role="dialog"]')).find(
      (el) => el.textContent?.includes('components.unsavedChanges.saveTitle'),
    );

  const dialogButton = (dialog: HTMLElement, label: string) =>
    Array.from(dialog.querySelectorAll('button')).find(
      (el) => el.textContent === label,
    )!;

  it('the crumb offers to save an unsaved edit before leaving', async () => {
    await render(device({}));
    await rename('Renamed');
    await clickCrumb();
    expect(goBack).not.toHaveBeenCalled();
    expect(leaveDialog()).toBeUndefined();
    const dialog = saveDialog()!;
    expect(dialog).toBeDefined();
    expect(dialog.textContent).toContain(
      'components.unsavedChanges.saveDescriptionNamed',
    );
    expect(
      Array.from(dialog.querySelectorAll('button'))
        .map((el) => el.textContent)
        .filter((label) =>
          [
            'components.unsavedChanges.dontSave',
            'cancel',
            'components.unsavedChanges.save',
          ].includes(label ?? ''),
        ),
    ).toHaveLength(3);
  });

  it("Don't save on the leave prompt goes back without saving", async () => {
    await render(device({}));
    await rename('Renamed');
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.dontSave').click(),
    );
    expect(updateDevice).not.toHaveBeenCalled();
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  it('Save on the leave prompt saves the edit, then goes back', async () => {
    updateDevice.mockResolvedValue(device({ name: 'Renamed' }));
    await render(device({}));
    await rename('Renamed');
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    expect(updateDevice).toHaveBeenCalledWith(
      'dev-1',
      { name: 'Renamed' },
      'token',
    );
    expect(goBack).toHaveBeenCalledTimes(1);
    expect(saveDialog()).toBeUndefined();
  });

  it('a failed save on the leave prompt keeps it open with the error', async () => {
    updateDevice.mockRejectedValue(new Error('auth'));
    await render(device({}));
    const input = await rename('Renamed');
    await clickCrumb();
    const dialog = saveDialog()!;
    await act(async () =>
      dialogButton(dialog, 'components.unsavedChanges.save').click(),
    );
    expect(updateDevice).toHaveBeenCalledTimes(1);
    expect(goBack).not.toHaveBeenCalled();
    expect(saveDialog()).toBe(dialog);
    expect(dialog.getAttribute('data-state')).toBe('open');
    expect(dialog.querySelector('[role="alert"]')?.textContent).toContain(
      'common.actionFailed',
    );
    expect(input.value).toBe('Renamed');
  });

  // The inline Save is running: the leave prompt's Save waits for it, then
  // saves what the form holds, so the older edit can't land last.
  const nameInput = () => container.querySelector('input')!;

  it('Save on the leave prompt waits for a running save, then saves the newer edit', async () => {
    const running = deferredDevice();
    updateDevice
      .mockReturnValueOnce(running.promise)
      .mockResolvedValueOnce(device({ name: 'Second' }));
    await render(device({}));
    await rename('First');
    await clickSave();
    await typeInto(nameInput(), 'Second');
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    expect(updateDevice).toHaveBeenCalledTimes(1);
    expect(goBack).not.toHaveBeenCalled();

    await act(async () => running.resolve(device({ name: 'First' })));
    expect(updateDevice).toHaveBeenCalledTimes(2);
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Second' },
      'token',
    );
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  // The waiting save compares with what the first one stored, not with the
  // device as it loaded: a name put back to the loaded one is still sent.
  it('a waiting save sends what differs from the device the running save stored', async () => {
    const running = deferredDevice();
    updateDevice
      .mockReturnValueOnce(running.promise)
      .mockResolvedValueOnce(device({ description: 'On my desk' }));
    await render(device({}));
    await rename('First');
    await clickSave();
    await typeInto(nameInput(), 'Laptop');
    await typeInto(
      container.querySelector<HTMLInputElement>(
        'input[placeholder="settings.devices.descriptionPlaceholder"]',
      )!,
      'On my desk',
    );
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    await act(async () => running.resolve(device({ name: 'First' })));
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Laptop', description: 'On my desk' },
      'token',
    );
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  it('a failed running save does not stop the leave prompt from saving', async () => {
    const running = deferredDevice();
    updateDevice
      .mockReturnValueOnce(running.promise)
      .mockResolvedValueOnce(device({ name: 'Second' }));
    await render(device({}));
    await rename('First');
    await clickSave();
    await typeInto(nameInput(), 'Second');
    await clickCrumb();
    await act(async () =>
      dialogButton(saveDialog()!, 'components.unsavedChanges.save').click(),
    );
    await act(async () => running.reject(new Error('down')));
    expect(updateDevice).toHaveBeenCalledTimes(2);
    expect(updateDevice).toHaveBeenLastCalledWith(
      'dev-1',
      { name: 'Second' },
      'token',
    );
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  it('Cancel on the leave prompt stays on the device with the edit', async () => {
    await render(device({}));
    const input = await rename('Renamed');
    await clickCrumb();
    await act(async () => dialogButton(saveDialog()!, 'cancel').click());
    expect(goBack).not.toHaveBeenCalled();
    expect(saveDialog()).toBeUndefined();
    expect(input.value).toBe('Renamed');
  });

  it('asks the browser before a reload drops an unsaved edit', async () => {
    await render(device({}));
    const before = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(before);
    expect(before.defaultPrevented).toBe(false);
    await rename('Renamed');
    const after = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(after);
    expect(after.defaultPrevented).toBe(true);
  });

  // A blank name can't be saved, but the edits made with it are still unsaved.
  it('asks before leaving an edit whose name was cleared', async () => {
    await render(device({}));
    const description = container.querySelector<HTMLInputElement>(
      'input[placeholder="settings.devices.descriptionPlaceholder"]',
    )!;
    await typeInto(description, 'On my desk');
    await rename('');
    expect(saveButton().disabled).toBe(true);

    const reload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(reload);
    expect(reload.defaultPrevented).toBe(true);
    await clickCrumb();
    expect(goBack).not.toHaveBeenCalled();
    expect(saveDialog()).toBeUndefined();
    const dialog = leaveDialog()!;
    expect(dialog).toBeDefined();
    expect(dialog.textContent).toContain(
      'components.unsavedChanges.leaveDescription',
    );
    expect(description.value).toBe('On my desk');
    await act(async () =>
      dialogButton(dialog, 'components.unsavedChanges.leave').click(),
    );
    expect(updateDevice).not.toHaveBeenCalled();
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  it('a failed save keeps the device and the edit, and shows an error', async () => {
    updateDevice.mockRejectedValue(new Error('auth'));
    await render(device({}));
    const input = await rename('Renamed');
    await clickSave();

    expect(updateDevice).toHaveBeenCalledWith(
      'dev-1',
      { name: 'Renamed' },
      'token',
    );
    const alert = Array.from(
      container.querySelectorAll<HTMLElement>('[role="alert"]'),
    ).find((el) => el.textContent?.includes('common.actionFailed'));
    expect(alert).toBeDefined();
    expect(title()).toBe('Laptop');
    expect(input.value).toBe('Renamed');
  });

  it('a successful save clears a previous error and shows the saved device', async () => {
    updateDevice
      .mockRejectedValueOnce(new Error('auth'))
      .mockResolvedValueOnce(device({ name: 'Renamed' }));
    await render(device({}));
    await rename('Renamed');
    await clickSave();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'common.actionFailed',
    );
    await clickSave();

    expect(updateDevice).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(title()).toBe('Renamed');
  });

  it('loading another device clears the previous device save error', async () => {
    updateDevice.mockRejectedValueOnce(new Error('auth'));
    await render(device({}));
    await rename('Renamed');
    await clickSave();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'common.actionFailed',
    );

    getDevice.mockResolvedValueOnce(
      device({ id: 'dev-2', name: 'Workstation' }),
    );
    await renderTool(nextTool);

    expect(title()).toBe('Workstation');
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it.each(['success', 'failure'] as const)(
    'ignores a stale load %s after the selected device has loaded',
    async (outcome) => {
      const previousRequest = deferredDevice();
      const currentRequest = deferredDevice();
      getDevice
        .mockReturnValueOnce(previousRequest.promise)
        .mockReturnValueOnce(currentRequest.promise);
      await renderTool();
      await renderTool(nextTool);
      await act(async () => {
        currentRequest.resolve(device({ id: 'dev-2', name: 'Workstation' }));
      });
      expect(title()).toBe('Workstation');

      await act(async () => {
        if (outcome === 'success') {
          previousRequest.resolve(device({}));
        } else {
          previousRequest.reject(new Error('Request failed (503)'));
        }
      });

      expect(getDevice).toHaveBeenNthCalledWith(1, 'dev-1', 'token');
      expect(getDevice).toHaveBeenNthCalledWith(2, 'dev-2', 'token');
      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(title()).toBe('Workstation');
    },
  );

  it.each(['success', 'failure'] as const)(
    'a stale load %s does not finish the selected device loading state',
    async (outcome) => {
      const previousRequest = deferredDevice();
      const currentRequest = deferredDevice();
      getDevice
        .mockReturnValueOnce(previousRequest.promise)
        .mockReturnValueOnce(currentRequest.promise);
      await renderTool();
      await renderTool(nextTool);
      await act(async () => {
        if (outcome === 'success') {
          previousRequest.resolve(device({}));
        } else {
          previousRequest.reject(new Error('Request failed (503)'));
        }
      });

      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(container.querySelector('input')).toBeNull();
      expect(container.textContent).not.toContain('Laptop');
      await act(async () => {
        currentRequest.resolve(device({ id: 'dev-2', name: 'Workstation' }));
      });

      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(title()).toBe('Workstation');
    },
  );

  it('a failed load shows a retryable error, and Retry loads the device', async () => {
    getDevice
      .mockRejectedValueOnce(new Error('Request failed (503)'))
      .mockResolvedValueOnce(device({}));
    await act(async () => {
      root.render(page(tool));
    });

    const loadError = () =>
      container.querySelector<HTMLElement>(
        '[data-slot="empty-state"][data-tone="destructive"]',
      );
    expect(loadError()?.textContent).toContain('settings.devices.loadError');
    expect(title()).toBe('Remote device');
    expect(actions().querySelector('button')).toBeNull();
    expect(container.querySelector('input')).toBeNull();

    const retry = Array.from(loadError()!.querySelectorAll('button')).find(
      (el) => el.textContent === 'retry',
    )!;
    await act(async () => retry.click());

    expect(getDevice).toHaveBeenCalledTimes(2);
    expect(loadError()).toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(title()).toBe('Laptop');
    expect(
      Array.from(container.querySelectorAll('input')).some(
        (el) => el.value === 'Laptop',
      ),
    ).toBe(true);
  });

  // A new session loads the device again. A failed load must not revive
  // a previous session's draft or guard navigation on its behalf.
  it('the crumb goes back from a failed reload, whatever was being edited', async () => {
    await render(device({}));
    await rename('Renamed');
    getDevice.mockRejectedValueOnce(new Error('Request failed (503)'));
    auth.token = 'new-session';
    await renderTool();

    expect(getDevice).toHaveBeenLastCalledWith('dev-1', 'new-session');
    expect(
      container.querySelector(
        '[data-slot="empty-state"][data-tone="destructive"]',
      ),
    ).not.toBeNull();
    const reload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(reload);
    expect(reload.defaultPrevented).toBe(false);
    await clickCrumb();
    expect(goBack).toHaveBeenCalledTimes(1);
    expect(leaveDialog()).toBeUndefined();
  });

  it('a failed load for another device hides stale settings until Retry succeeds', async () => {
    await render(device({}));
    expect(title()).toBe('Laptop');
    const retryRequest = deferredDevice();
    getDevice
      .mockRejectedValueOnce(new Error('Request failed (503)'))
      .mockReturnValueOnce(retryRequest.promise);
    await act(async () => {
      root.render(page(nextTool));
    });

    const loadError = container.querySelector<HTMLElement>(
      '[data-slot="empty-state"][data-tone="destructive"]',
    );
    expect(loadError?.textContent).toContain('settings.devices.loadError');
    expect(container.querySelector('input')).toBeNull();
    expect(container.textContent).not.toContain('Laptop');
    const retry = Array.from(loadError!.querySelectorAll('button')).find(
      (button) => button.textContent === 'retry',
    )!;
    await act(async () => retry.click());

    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.querySelector('input')).toBeNull();
    expect(container.textContent).not.toContain('Laptop');
    await act(async () => {
      retryRequest.resolve(device({ id: 'dev-2', name: 'Workstation' }));
    });

    expect(getDevice).toHaveBeenNthCalledWith(2, 'dev-2', 'token');
    expect(getDevice).toHaveBeenNthCalledWith(3, 'dev-2', 'token');
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(title()).toBe('Workstation');
  });
});
