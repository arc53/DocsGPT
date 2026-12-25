import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const i18n = vi.hoisted(() => ({ language: 'en' }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (
      key: string,
      opts?: {
        services?: string;
        account?: string;
        address?: string;
        size?: number | string;
        audioSize?: number | string;
        files?: string;
        repo?: string;
      },
    ) =>
      opts?.repo
        ? `${key}(${opts.repo})`
        : opts?.services
          ? `${key}(${opts.services})`
          : opts?.account
            ? `${key}(${opts.account})`
            : opts?.address
              ? `${key}(${opts.address})`
              : opts?.audioSize !== undefined
                ? `${key}(${opts.size} MB, audio ${opts.audioSize} MB)`
                : opts?.size !== undefined &&
                    (key === 'modals.uploadDoc.dropzoneHint' ||
                      key === 'modals.uploadDoc.filesRejected')
                  ? `${key}(${opts.size} MB${opts.files ? `: ${opts.files}` : ''})`
                  : key,
    i18n,
  }),
}));

const connectorsState = vi.hoisted(() => ({
  catalog: [] as Record<string, unknown>[],
  connections: [] as Record<string, unknown>[],
  enabled: true,
  // The current workspace; none reads as Personal.
  workspace: undefined as
    undefined | { current: string; workspaces?: Record<string, unknown>[] },
  // Each team's connections and catalog (`owner=team`), by team id.
  teams: {} as Record<
    string,
    {
      catalog: Record<string, unknown>[];
      connections: Record<string, unknown>[];
    }
  >,
}));

vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => {
    const state = {
      preference: { token: null, selectedDocs: [] },
      connectors: {
        catalog: connectorsState.catalog,
        connections: connectorsState.connections,
        enabled: connectorsState.enabled,
        loaded: true,
        failed: false,
        teams: Object.fromEntries(
          Object.entries(connectorsState.teams).map(([id, entry]) => [
            id,
            { ...entry, loaded: true, failed: false },
          ]),
        ),
      },
      workspace: connectorsState.workspace
        ? { workspaces: [], ...connectorsState.workspace }
        : undefined,
    };
    try {
      return selector(state);
    } catch {
      return null;
    }
  },
  useDispatch: () => fakeStore.dispatch,
  useStore: () => fakeStore,
}));

// Just enough of the Redux store for Upload's ingest tracking: the upload
// tasks and recent notification events it watches, and a way to notify it.
const fakeStore = vi.hoisted(() => {
  const listeners = new Set<() => void>();
  const state = {
    upload: { tasks: [] as Record<string, unknown>[] },
    notifications: { recentEvents: [] as Record<string, unknown>[] },
    preference: {
      selectedDocs: [] as { id: string }[],
      sourceDocs: null as { id: string }[] | null,
    },
  };
  // Runs thunks and applies the chat selection and the knowledge list;
  // every other action is ignored.
  const dispatch = (
    action:
      | { type?: string; payload?: unknown }
      | ((d: unknown, g: unknown) => unknown),
  ): unknown => {
    if (typeof action === 'function') return action(dispatch, () => state);
    if (action?.type === 'preference/setSelectedDocs')
      state.preference.selectedDocs = action.payload as { id: string }[];
    if (action?.type === 'preference/setSourceDocs')
      state.preference.sourceDocs = action.payload as { id: string }[];
    return action;
  };
  return {
    state,
    getState: () => state,
    dispatch,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    notify: () => listeners.forEach((listener) => listener()),
    reset: () => {
      listeners.clear();
      state.upload.tasks = [];
      state.notifications.recentEvents = [];
      state.preference.selectedDocs = [];
      state.preference.sourceDocs = null;
    },
  };
});

const getDocs = vi.hoisted(() => vi.fn());
vi.mock('../preferences/preferenceApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../preferences/preferenceApi')>()),
  getDocs,
}));

// The admin's defaults for new sources (GET /api/sources/defaults).
const sourceDefaults = vi.hoisted(() =>
  vi.fn(() => Promise.resolve({ ok: false, json: async () => ({}) })),
);
// What /api/config answers (the website page limits, the upload cap), and
// a gate that holds the answer back while set.
const appConfig = vi.hoisted(() => ({
  value: {} as Record<string, unknown>,
  held: null as Promise<void> | null,
}));
// POST /api/create_wiki.
const createWiki = vi.hoisted(() => vi.fn());
vi.mock('../api/services/userService', () => ({
  default: {
    getConfig: () =>
      (appConfig.held ?? Promise.resolve()).then(() => ({
        json: () => Promise.resolve(appConfig.value),
      })),
    getSourceDefaults: () => sourceDefaults(),
    createWiki: (...args: unknown[]) => createWiki(...args),
  },
}));

const launch = vi.hoisted(() => vi.fn());
// What Upload asked the launcher to report back (B5).
type LauncherOptions = {
  onConnected?: () => void;
  onCancel?: () => void;
  onSynced?: (sourceIds: string[]) => void;
  onNavigate?: (to: string) => void;
  folderId?: string | null;
};
const launcher = vi.hoisted(() => ({
  options: undefined as LauncherOptions | undefined,
}));
vi.mock('../connectors/useConnectorLauncher', () => ({
  default: (options?: LauncherOptions) => {
    launcher.options = options;
    return { launch, modals: null };
  },
}));

import Upload from './Upload';
import { setRequestWorkspace } from '../workspace/requestWorkspace';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/**
 * Stubs XMLHttpRequest and records each request sent: its URL, form and
 * headers.
 * With `refusal`, every request is answered 400 with that body.
 */
function stubXhr(
  refusal?: string,
): { url: string; body: FormData; headers: Record<string, string> }[] {
  const sent: {
    url: string;
    body: FormData;
    headers: Record<string, string>;
  }[] = [];
  class FakeXhr {
    upload = { addEventListener() {} };
    url = '';
    headers: Record<string, string> = {};
    status = 0;
    statusText = '';
    responseText = '';
    onload: (() => void) | null = null;
    addEventListener() {}
    open(_method: string, url: string) {
      this.url = url;
    }
    setRequestHeader(name: string, value: string) {
      this.headers[name] = value;
    }
    send(body: FormData) {
      sent.push({ url: this.url, body, headers: this.headers });
      if (refusal === undefined) return;
      this.status = 400;
      this.statusText = 'BAD REQUEST';
      this.responseText = refusal;
      this.onload?.();
    }
  }
  vi.stubGlobal('XMLHttpRequest', FakeXhr);
  return sent;
}

/** Types into a field the way React hears it. */
const typeInto = async (input: HTMLInputElement, value: string) => {
  const setter = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    'value',
  )!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
};

const trainButton = () =>
  Array.from(document.body.querySelectorAll<HTMLButtonElement>('button')).find(
    (b) => b.textContent === 'modals.uploadDoc.train',
  )!;

const nameInput = () =>
  document.body.querySelector<HTMLInputElement>('input[type="text"]')!;
const urlInput = () =>
  document.body.querySelector<HTMLInputElement>('input[type="url"]')!;

afterEach(() => vi.unstubAllGlobals());

describe('Upload source-type tiles', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const close = vi.fn();
  // The Knowledge folder the dialog was opened in, if any.
  let folderId: string | undefined;
  beforeEach(() => {
    folderId = undefined;
  });
  const render = async (onBrowseConnectors?: () => void) => {
    await act(async () => {
      root.render(
        <Upload
          receivedFile={[]}
          setModalState={vi.fn()}
          isOnboarding={false}
          renderTab={null}
          close={close}
          onBrowseConnectors={onBrowseConnectors}
          folderId={folderId}
        />,
      );
    });
  };

  const tiles = () =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="option-card"]',
      ),
    );

  const openType = async (type: string) => {
    await render();
    const tile = tiles().find((el) =>
      el.textContent?.includes(`modals.uploadDoc.ingestors.${type}.label`),
    )!;
    await act(async () => tile.click());
  };

  it('renders each source type as a button tile with a lucide icon', async () => {
    await render();
    const found = tiles();
    expect(found.length).toBeGreaterThan(0);
    for (const tile of found) {
      expect(tile.tagName).toBe('BUTTON');
      expect(tile.getAttribute('type')).toBe('button');
    }
    const website = found.find((tile) =>
      tile.textContent?.includes('modals.uploadDoc.ingestors.website.label'),
    );
    expect(website).toBeDefined();
    expect(website!.querySelector('img')).toBeNull();
    expect(website!.querySelector('svg')?.getAttribute('class')).toContain(
      'lucide-globe',
    );
  });

  const dialogTitle = () =>
    document.body.querySelector('[data-slot="dialog-title"]');

  it('titles the first step in the modal header', async () => {
    await render();
    expect(dialogTitle()?.textContent).toBe('modals.uploadDoc.selectSource');
    expect(dialogTitle()?.closest('[data-slot="modal-header"]')).not.toBeNull();
    // No second, hand-drawn heading in the body.
    expect(document.body.querySelectorAll('h2')).toHaveLength(1);
    expect(backButton()).toBeUndefined();
  });

  it('selects the clicked source type', async () => {
    await openType('website');
    expect(tiles()).toHaveLength(0);
    expect(dialogTitle()?.textContent).toBe(
      'modals.uploadDoc.ingestors.website.heading',
    );
  });

  const backButton = () =>
    document.body.querySelector<HTMLButtonElement>(
      '[data-slot="modal-header"] button[aria-label="sidePanel.back"]',
    ) ?? undefined;

  it('goes back with the header Back arrow', async () => {
    await openType('website');
    const back = backButton()!;
    expect(back.getAttribute('data-variant')).toBe('ghost-muted');
    expect(back.querySelector('svg')?.getAttribute('class')).toContain(
      'lucide-arrow-left',
    );
    expect(document.body.textContent).not.toContain('modals.uploadDoc.back');
    await act(async () => back.click());
    expect(tiles().length).toBeGreaterThan(0);
  });

  const DRIVE = {
    key: 'google_drive',
    name: 'Google Drive',
    state: 'available',
    icon: 'drive',
    sync_ingestor: 'google_drive',
    capabilities: ['sync'],
    available: true,
    missing_settings: [],
  };

  // Like the Connectors page: connected services first, and a part (a
  // service's sync half) listed under its parent.
  const CATALOG = [
    DRIVE,
    { ...DRIVE, key: 'share_point', name: 'SharePoint' },
    {
      ...DRIVE,
      key: 'github',
      name: 'GitHub',
      icon: 'github',
      state: 'connected',
    },
    { ...DRIVE, key: 's3', name: 'Amazon S3', state: 'connected' },
    {
      key: 'mcp:atlassian',
      name: 'Atlassian',
      capabilities: ['read', 'write'],
      available: true,
      state: 'available',
    },
    {
      ...DRIVE,
      key: 'confluence',
      name: 'Confluence',
      part_of: 'mcp:atlassian',
    },
    { ...DRIVE, key: 'off', name: 'Needs setup', available: false },
    { key: 'telegram', name: 'Telegram', capabilities: ['write'] },
  ];

  const section = () =>
    Array.from(document.body.querySelectorAll('section')).find((el) =>
      el
        .querySelector('h3')
        ?.textContent?.includes('modals.uploadDoc.fromService'),
    );
  const serviceTiles = () =>
    Array.from(
      section()?.querySelectorAll<HTMLButtonElement>(
        '[data-slot="option-card"]',
      ) ?? [],
    );
  const serviceNames = () =>
    serviceTiles().map(
      (tile) => tile.querySelector('[data-slot="card-title"]')?.textContent,
    );
  const serviceTile = (name: string) =>
    serviceTiles().find(
      (t) => t.querySelector('[data-slot="card-title"]')?.textContent === name,
    )!;
  const statusLine = (name: string) =>
    serviceTile(name).querySelector('[data-status-level]')?.textContent;

  afterEach(() => {
    connectorsState.catalog = [];
    connectorsState.connections = [];
    connectorsState.enabled = true;
    connectorsState.workspace = undefined;
    connectorsState.teams = {};
  });

  // One view: what needs no account, then the services that sync, listed
  // directly (no "Connect your data" step).
  it('lists the no-account types, then the syncing services in one view', async () => {
    connectorsState.catalog = CATALOG;
    close.mockClear();
    await render();
    const noAccount = tiles()
      .filter((tile) => !section()?.contains(tile))
      .map((tile) => tile.textContent ?? '');
    expect(noAccount).toEqual([
      'modals.uploadDoc.ingestors.local_file.label',
      'modals.uploadDoc.ingestors.website.label',
      'modals.uploadDoc.ingestors.wiki.label',
    ]);
    expect(document.body.textContent).not.toContain('connectData');
    const header = section()!.querySelector('[data-slot="section-header"]');
    expect(header).not.toBeNull();
    // GitHub once, in the service section.
    expect(serviceNames()).toEqual([
      'GitHub',
      'Amazon S3',
      'Google Drive',
      'SharePoint',
      'Atlassian',
    ]);
    expect(close).not.toHaveBeenCalled();
  });

  it('draws the services as compact cards, logos in the tile colour', async () => {
    connectorsState.catalog = CATALOG;
    await render();
    const grid = serviceTile('Google Drive').parentElement!;
    expect(grid.className).toContain('md:grid-cols-3');
    const logo = serviceTile('Google Drive').querySelector(
      '[data-slot="option-card-icon"] svg',
    );
    // Same colour as the source-type glyphs: the icon square's.
    expect(logo?.getAttribute('class')).toContain('text-current');
    expect(logo?.getAttribute('class')).not.toContain('text-foreground');
    // No status, no line.
    expect(statusLine('Google Drive')).toBeUndefined();
  });

  it('says Connected, without the account, and syncs from the one account', async () => {
    connectorsState.catalog = CATALOG;
    connectorsState.connections = [
      {
        id: 'k1',
        connector_key: 's3',
        status: 'connected',
        account_label: 'bucket-reader',
      },
    ];
    launch.mockClear();
    await render();
    expect(statusLine('Amazon S3')).toBe(
      'settings.connectors.connectionStatus.connected',
    );
    expect(serviceTile('Amazon S3').textContent).not.toContain('bucket-reader');
    await act(async () => serviceTile('Amazon S3').click());
    expect(launch).toHaveBeenLastCalledWith(
      expect.objectContaining({ key: 's3' }),
      { mode: 'sync', connectionId: 'k1', purpose: 'knowledge' },
    );
  });

  // B9: with two accounts the wizard asks which one; none is picked here.
  it('leaves the account to the wizard when there are several', async () => {
    connectorsState.catalog = CATALOG;
    connectorsState.connections = [
      { id: 'k1', connector_key: 's3', status: 'connected' },
      { id: 'k2', connector_key: 's3', status: 'connected' },
    ];
    launch.mockClear();
    await render();
    expect(statusLine('Amazon S3')).toBe(
      'settings.connectors.connectionStatus.connected',
    );
    await act(async () => serviceTile('Amazon S3').click());
    expect(launch).toHaveBeenLastCalledWith(
      expect.objectContaining({ key: 's3' }),
      { mode: 'sync', purpose: 'knowledge' },
    );
  });

  // B10: an account that needs signing in again is repaired, not duplicated.
  it('reconnects a service whose only account needs signing in again', async () => {
    connectorsState.catalog = CATALOG;
    connectorsState.connections = [
      { id: 'd1', connector_key: 'google_drive', status: 'reconnect_needed' },
    ];
    launch.mockClear();
    await render();
    expect(statusLine('Google Drive')).toBe(
      'settings.connectors.status.needsReconnecting',
    );
    await act(async () => serviceTile('Google Drive').click());
    expect(launch).toHaveBeenLastCalledWith(
      expect.objectContaining({ key: 'google_drive' }),
      { mode: 'reconnect', connectionId: 'd1', purpose: 'knowledge' },
    );
  });

  it('connects a service with no account, for Knowledge', async () => {
    connectorsState.catalog = CATALOG;
    launch.mockClear();
    await render();
    await act(async () => serviceTile('Google Drive').click());
    expect(launch).toHaveBeenLastCalledWith(
      expect.objectContaining({ key: 'google_drive' }),
      { purpose: 'knowledge' },
    );
  });

  it('connects the sync part of a service listed under its parent', async () => {
    connectorsState.catalog = CATALOG;
    launch.mockClear();
    await render();
    await act(async () => serviceTile('Atlassian').click());
    expect(launch).toHaveBeenLastCalledWith(
      expect.objectContaining({ key: 'confluence' }),
      { purpose: 'knowledge' },
    );
  });

  // B5: the wizard steps in for this modal; cancelling it brings the modal
  // back where it was, and only a connect closes both.
  it('comes back when the wizard is cancelled, and closes on a connect', async () => {
    connectorsState.catalog = CATALOG;
    close.mockClear();
    await render();
    await act(async () => serviceTile('Google Drive').click());
    expect(section()).toBeUndefined();
    await act(async () => launcher.options?.onCancel?.());
    expect(close).not.toHaveBeenCalled();
    expect(serviceNames()).toContain('Google Drive');
    await act(async () => serviceTile('Google Drive').click());
    await act(async () => launcher.options?.onConnected?.());
    expect(close).toHaveBeenCalled();
  });

  // In a builder, a connect run's ways out (Open in Knowledge, Try it in
  // chat) go through its leave guard.
  it("hands a connect run the opener's way out", async () => {
    const onNavigate = vi.fn();
    await act(async () => {
      root.render(
        <Upload
          receivedFile={[]}
          setModalState={vi.fn()}
          isOnboarding={false}
          renderTab={null}
          close={close}
          onNavigate={onNavigate}
        />,
      );
    });
    expect(launcher.options?.onNavigate).toBe(onNavigate);
  });

  // Two rows at most: services with an account always, then the rest.
  it('shows at most six services, keeping every one with an account', async () => {
    const many = Array.from({ length: 9 }, (_, i) => ({
      ...DRIVE,
      key: `svc${i}`,
      name: `Service ${i}`,
    }));
    connectorsState.catalog = [
      ...many,
      { ...DRIVE, key: 'github', name: 'GitHub', icon: 'github' },
    ];
    await render();
    expect(serviceNames()).toEqual([
      'Service 0',
      'Service 1',
      'Service 2',
      'Service 3',
      'Service 4',
      'Service 5',
    ]);

    connectorsState.connections = [
      { id: 'a', connector_key: 'svc7', status: 'connected' },
      { id: 'b', connector_key: 'svc8', status: 'reconnect_needed' },
    ];
    await render();
    expect(serviceNames()).toEqual([
      'Service 0',
      'Service 1',
      'Service 2',
      'Service 3',
      'Service 7',
      'Service 8',
    ]);
  });

  const browseLink = () =>
    Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.connectors.browseAll',
    );

  it('browses all connectors under the services, only when the opener offers it', async () => {
    connectorsState.catalog = CATALOG;
    await render();
    expect(browseLink()).toBeUndefined();

    const browse = vi.fn();
    close.mockClear();
    await render(browse);
    const link = browseLink()!;
    expect(section()!.contains(link)).toBe(true);
    // A trailing link icon: 12px from Button's link size, not its own class.
    expect(link.className).toContain("[&_svg:not([class*='size-'])]:size-3");
    expect(link.querySelector('svg')?.getAttribute('class')).not.toContain(
      'size-',
    );
    await act(async () => link.click());
    expect(close).toHaveBeenCalled();
    expect(browse).toHaveBeenCalled();
  });

  // GitHub reads a public repository by URL with no account, so it stays
  // even where no connector can sync.
  it('keeps only GitHub, by URL, when no connector can sync', async () => {
    connectorsState.catalog = [
      { key: 'telegram', capabilities: ['write'], available: true },
      { ...DRIVE, available: false },
    ];
    await render();
    expect(serviceNames()).toEqual(['modals.uploadDoc.ingestors.github.label']);
  });

  it('keeps only GitHub, by URL, when connectors are off', async () => {
    connectorsState.catalog = [DRIVE];
    connectorsState.enabled = false;
    await render();
    expect(serviceNames()).toEqual(['modals.uploadDoc.ingestors.github.label']);
  });

  describe('in a team', () => {
    // The caller connected this Drive for the team: they pick from it.
    const TEAM_DRIVE = {
      id: 'team-d1',
      connector_key: 'google_drive',
      status: 'connected',
      owner: 'team',
      team_id: 't1',
      allowed_actions: ['view', 'sync', 'manage', 'pick'],
      can_pick: true,
    };
    // A teammate connected this one: the caller can't browse it.
    const TEAMMATE_SHAREPOINT = {
      id: 'team-sp1',
      connector_key: 'share_point',
      status: 'connected',
      owner: 'team',
      team_id: 't1',
      allowed_actions: ['view', 'sync', 'manage'],
      can_pick: false,
    };
    const inTeam = (
      role: 'owner' | 'admin' | 'editor' | 'viewer',
      connections: Record<string, unknown>[],
    ) => {
      connectorsState.catalog = CATALOG;
      // The caller's own accounts never sync a team's source.
      connectorsState.connections = [
        { id: 'own-s3', connector_key: 's3', status: 'connected' },
        { id: 'own-d1', connector_key: 'google_drive', status: 'connected' },
      ];
      connectorsState.workspace = {
        current: 't1',
        workspaces: [{ id: 't1', kind: 'team', name: 'Ops', role }],
      };
      connectorsState.teams = { t1: { catalog: CATALOG, connections } };
    };
    const connectForTeam = () =>
      Array.from(document.body.querySelectorAll('button')).find(
        (b) => b.textContent === 'settings.connectors.team.connectForTeam',
      );

    it('lists only the kinds the caller can pick from a team account, and syncs from that account', async () => {
      inTeam('admin', [TEAM_DRIVE, TEAMMATE_SHAREPOINT]);
      launch.mockClear();
      await render(vi.fn());
      // Never Amazon S3 (the caller's own) or SharePoint (a teammate's).
      expect(serviceNames()).toEqual([
        'Google Drive',
        'modals.uploadDoc.ingestors.github.label',
      ]);
      expect(statusLine('Google Drive')).toBe(
        'settings.connectors.connectionStatus.connected',
      );
      await act(async () => serviceTile('Google Drive').click());
      expect(launch).toHaveBeenLastCalledWith(
        expect.objectContaining({ key: 'google_drive' }),
        {
          mode: 'sync',
          connectionId: 'team-d1',
          purpose: 'knowledge',
          owner: 'team',
        },
      );
    });

    // The wizard asks among the team's accounts the caller picks from.
    it('leaves the team account to the wizard when the caller connected several', async () => {
      inTeam('admin', [
        TEAM_DRIVE,
        { ...TEAM_DRIVE, id: 'team-d2' },
        TEAMMATE_SHAREPOINT,
      ]);
      launch.mockClear();
      await render(vi.fn());
      await act(async () => serviceTile('Google Drive').click());
      expect(launch).toHaveBeenLastCalledWith(
        expect.objectContaining({ key: 'google_drive' }),
        { mode: 'sync', purpose: 'knowledge', owner: 'team' },
      );
    });

    it('repairs a team account the caller connected that needs signing in again', async () => {
      inTeam('admin', [{ ...TEAM_DRIVE, status: 'reconnect_needed' }]);
      launch.mockClear();
      await render(vi.fn());
      expect(statusLine('Google Drive')).toBe(
        'settings.connectors.status.needsReconnecting',
      );
      await act(async () => serviceTile('Google Drive').click());
      expect(launch).toHaveBeenLastCalledWith(
        expect.objectContaining({ key: 'google_drive' }),
        {
          mode: 'reconnect',
          connectionId: 'team-d1',
          purpose: 'knowledge',
          owner: 'team',
        },
      );
    });

    it('never offers to connect a service from here', async () => {
      inTeam('admin', []);
      await render(vi.fn());
      expect(serviceNames()).toEqual([
        'modals.uploadDoc.ingestors.github.label',
      ]);
      expect(browseLink()).toBeUndefined();
    });

    it('offers Editors only the team accounts they connected, with no way to connect one', async () => {
      inTeam('editor', [{ ...TEAM_DRIVE, can_pick: false }]);
      await render(vi.fn());
      expect(serviceNames()).toEqual([
        'modals.uploadDoc.ingestors.github.label',
      ]);
      expect(connectForTeam()).toBeUndefined();
      expect(browseLink()).toBeUndefined();
    });

    it.each(['viewer', 'editor'] as const)(
      'shows a %s no Connect for the team',
      async (role) => {
        inTeam(role, []);
        await render(vi.fn());
        expect(connectForTeam()).toBeUndefined();
      },
    );

    it.each(['admin', 'owner'] as const)(
      'leads an %s to Connectors to connect an account for the team',
      async (role) => {
        inTeam(role, []);
        close.mockClear();
        const browse = vi.fn();
        await render(browse);
        const link = connectForTeam()!;
        expect(section()!.contains(link)).toBe(true);
        await act(async () => link.click());
        expect(close).toHaveBeenCalled();
        expect(browse).toHaveBeenCalled();
      },
    );

    it('offers no Connect for the team where the opener has no way out', async () => {
      inTeam('admin', []);
      await render();
      expect(connectForTeam()).toBeUndefined();
    });

    it('lists no team account while connectors are off', async () => {
      inTeam('admin', [TEAM_DRIVE]);
      connectorsState.enabled = false;
      await render(vi.fn());
      expect(serviceNames()).toEqual([
        'modals.uploadDoc.ingestors.github.label',
      ]);
      expect(connectForTeam()).toBeUndefined();
    });
  });

  describe('GitHub', () => {
    const githubConnector = {
      key: 'github',
      name: 'GitHub',
      icon: 'github',
      sync_ingestor: 'github',
      auth_kind: 'api_key',
      capabilities: ['sync'],
      state: 'available',
      available: true,
      missing_settings: [],
    };
    const handOver = () =>
      Array.from(document.body.querySelectorAll('button')).find((b) =>
        b.textContent?.includes('modals.uploadDoc.github.'),
      );

    it('opens the repository URL form, with a way to private ones', async () => {
      launch.mockClear();
      connectorsState.catalog = [githubConnector];
      await render();
      expect(serviceNames()).toEqual(['GitHub']);
      await act(async () => serviceTile('GitHub').click());
      expect(launch).not.toHaveBeenCalled();
      // The repository URL form still works without an account.
      expect(document.body.textContent).toContain(
        'modals.uploadDoc.ingestors.github.heading',
      );
      expect(document.body.textContent).toContain(
        'modals.uploadDoc.github.privateHint',
      );
      await act(async () => handOver()!.click());
      expect(launch).toHaveBeenCalledWith(githubConnector, {
        purpose: 'knowledge',
      });
    });

    it('comes back to the form when Connect GitHub is cancelled', async () => {
      connectorsState.catalog = [githubConnector];
      close.mockClear();
      await render();
      await act(async () => serviceTile('GitHub').click());
      await act(async () => handOver()!.click());
      await act(async () => launcher.options?.onCancel?.());
      expect(close).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain(
        'modals.uploadDoc.ingestors.github.heading',
      );
    });

    it('goes straight to picking a repository with a connected account', async () => {
      launch.mockClear();
      connectorsState.catalog = [githubConnector];
      connectorsState.connections = [
        {
          id: 'gh-1',
          connector_key: 'github',
          status: 'connected',
          account_label: 'octocat',
        },
      ];
      await render();
      expect(statusLine('GitHub')).toBe(
        'settings.connectors.connectionStatus.connected',
      );
      await act(async () => serviceTile('GitHub').click());
      expect(launch).toHaveBeenCalledWith(githubConnector, {
        mode: 'sync',
        connectionId: 'gh-1',
        purpose: 'knowledge',
      });
    });

    it('offers no hand-over when GitHub connections are off', async () => {
      connectorsState.catalog = [];
      await render();
      await act(async () =>
        serviceTile('modals.uploadDoc.ingestors.github.label').click(),
      );
      expect(document.body.textContent).toContain(
        'modals.uploadDoc.ingestors.github.heading',
      );
      expect(handOver()).toBeUndefined();
    });

    it('offers no hand-over to a private repository in a team', async () => {
      connectorsState.catalog = [githubConnector];
      connectorsState.workspace = { current: 't1' };
      await render();
      await act(async () =>
        serviceTile('modals.uploadDoc.ingestors.github.label').click(),
      );
      expect(document.body.textContent).toContain(
        'modals.uploadDoc.ingestors.github.heading',
      );
      expect(handOver()).toBeUndefined();
    });
  });

  it('sends a page to the remote ingest as a website source', async () => {
    const sent = stubXhr();
    await openType('website');
    // The address names the source until a name is typed.
    await typeInto(urlInput(), 'docs.example.com/guide');
    expect(nameInput().value).toBe('docs.example.com');
    expect(trainButton().disabled).toBe(false);
    await act(async () => trainButton().click());
    expect(sent).toHaveLength(1);
    expect(sent[0].url).toContain('/api/remote');
    expect(sent[0].body.get('source')).toBe('website');
    expect(sent[0].body.get('name')).toBe('docs.example.com');
    expect(sent[0].body.get('sync_frequency')).toBe('never');
    expect(JSON.parse(String(sent[0].body.get('data')))).toEqual({
      entries: [{ url: 'https://docs.example.com/guide', mode: 'page' }],
      skip: [],
      keep_links: false,
      respect_robots: false,
    });
  });

  // Add knowledge inside a Knowledge folder files the new source there, by
  // any route: a remote ingest here, a sync through the launcher.
  it('files a source added inside a folder into it', async () => {
    folderId = 'fold-1';
    const sent = stubXhr();
    await openType('website');
    await typeInto(urlInput(), 'docs.example.com/guide');
    await act(async () => trainButton().click());
    expect(sent[0].body.get('folder_id')).toBe('fold-1');
    expect(launcher.options?.folderId).toBe('fold-1');
  });

  it('files a wiki made inside a folder into it', async () => {
    folderId = 'fold-1';
    createWiki.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, source_id: 'wiki-1' }),
    });
    await openType('wiki');
    await typeInto(nameInput(), 'Handbook');
    await act(async () => trainButton().click());
    expect(createWiki.mock.calls.at(-1)?.[0]).toMatchObject({
      name: 'Handbook',
      folder_id: 'fold-1',
    });
  });

  it('sends no folder from the root of Knowledge', async () => {
    const sent = stubXhr();
    await openType('website');
    await typeInto(urlInput(), 'docs.example.com/guide');
    await act(async () => trainButton().click());
    expect(sent[0].body.has('folder_id')).toBe(false);
  });

  // A remote ingest creates a source, so it goes to the workspace the
  // upload started in.
  it('sends the remote ingest to the current workspace', async () => {
    setRequestWorkspace('t1', 1);
    const sent = stubXhr();
    await openType('website');
    await typeInto(urlInput(), 'docs.example.com/guide');
    await act(async () => trainButton().click());
    expect(sent[0].headers['X-DocsGPT-Workspace']).toBe('t1');
    setRequestWorkspace('personal', 0);
  });

  it('sends a whole site with its scope, synced weekly by default', async () => {
    const sent = stubXhr();
    await openType('website');
    const wholeSite = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('[role="radio"]'),
    ).find((b) => b.textContent === 'modals.uploadDoc.website.mode.site')!;
    await act(async () => wholeSite.click());
    await typeInto(urlInput(), 'https://docs.example.com/Deploying/');
    // A whole site starts from one address: no "Add another page".
    expect(document.body.textContent).not.toContain(
      'modals.uploadDoc.website.addAnotherPage',
    );
    await act(async () => trainButton().click());
    expect(sent[0].body.get('sync_frequency')).toBe('weekly');
    expect(JSON.parse(String(sent[0].body.get('data')))).toEqual({
      entries: [
        {
          url: 'https://docs.example.com/Deploying/',
          mode: 'site',
          max_pages: 100,
          // "Stay under" follows an address that ends in a folder.
          path_prefix: '/Deploying/',
          include_subdomains: false,
          discovery: 'auto',
        },
      ],
      skip: [],
      keep_links: false,
      respect_robots: false,
    });
  });

  it("starts a new source from the admin's defaults", async () => {
    const sent = stubXhr();
    sourceDefaults.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        success: true,
        retrieval: {
          chunks: 4,
          reranker: { type: 'decision', min_relevance: 0.3, candidate_k: null },
        },
      }),
    });
    await openType('website');
    await typeInto(nameInput(), 'Docs site');
    await typeInto(urlInput(), 'https://docs.example.com');
    await act(async () => trainButton().click());
    const config = JSON.parse(String(sent[0].body.get('config')));
    expect(config.retrieval.chunks).toBe(4);
    expect(config.retrieval.reranker).toEqual({
      type: 'decision',
      min_relevance: 0.3,
      candidate_k: null,
    });
  });

  const openRetrieval = () =>
    act(async () =>
      Array.from(document.body.querySelectorAll('button'))
        .find(
          (b) => b.textContent === 'settings.sources.retrievalOptions.title',
        )!
        .click(),
    );
  const linksSwitch = () =>
    document.body.querySelector<HTMLButtonElement>('#retrieval-show-links');

  it('offers the file-link switch for a website, on, and sends it', async () => {
    const sent = stubXhr();
    await openType('website');
    await openRetrieval();
    expect(linksSwitch()!.getAttribute('aria-checked')).toBe('true');
    await act(async () => linksSwitch()!.click());
    await typeInto(nameInput(), 'Docs site');
    await typeInto(urlInput(), 'https://docs.example.com');
    await act(async () => trainButton().click());
    const config = JSON.parse(String(sent[0].body.get('config')));
    expect(config.retrieval.show_links).toBe(false);
  });

  it('offers no file-link switch for uploaded files', async () => {
    await openType('local_file');
    await openRetrieval();
    expect(linksSwitch()).toBeNull();
  });

  it('leaves the disabled Train button on the default variant', async () => {
    await openType('website');
    const train = trainButton();
    expect(train).toBeDefined();
    expect(train.disabled).toBe(true);
    expect(train.className).not.toContain('bg-gray-300');
    expect(train.className).toContain('bg-primary');
  });

  it('ends the wiki form like the others, with an outline content field and its hint', async () => {
    await openType('wiki');
    const footer = document.body.querySelector('[data-slot="modal-footer"]');
    const submit = Array.from(
      (footer ?? document.body).querySelectorAll('button'),
    ).find((b) => b.textContent === 'modals.uploadDoc.train');
    expect(submit).toBeDefined();
    expect(document.body.textContent).not.toContain('modals.uploadDoc.create');
    const content = document.body.querySelector('textarea')!;
    expect(content.getAttribute('data-variant')).toBe('default');
    expect(content.getAttribute('aria-required')).toBeNull();
    expect(document.body.textContent).toContain(
      'modals.uploadDoc.fields.initialContent',
    );
    const hint = document.getElementById(
      content.getAttribute('aria-describedby')!,
    );
    expect(hint?.textContent).toBe(
      'modals.uploadDoc.fields.initialContentHint',
    );
  });

  const typeContent = async (value: string) => {
    const textarea = document.body.querySelector('textarea')!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLTextAreaElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setter.call(textarea, value);
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });
    return textarea;
  };

  // The server refuses a page over 1,000,000 UTF-8 bytes, so the field
  // counts bytes, not characters.
  it('blocks a wiki whose first page is over 1 MB, and says so at the field', async () => {
    await openType('wiki');
    await typeInto(nameInput(), 'Handbook');
    const content = await typeContent('é'.repeat(500_001));
    expect(trainButton().disabled).toBe(true);
    expect(content.getAttribute('aria-invalid')).toBe('true');
    const error = document.body.querySelector('[role="alert"]');
    expect(error?.textContent).toBe(
      'modals.uploadDoc.fields.initialContentTooLarge',
    );
    await typeContent('é'.repeat(500_000));
    expect(trainButton().disabled).toBe(false);
    expect(content.getAttribute('aria-invalid')).toBeNull();
  });

  it("says a wiki's first page was too long when the server answers 413, JSON or not", async () => {
    createWiki.mockResolvedValue({
      ok: false,
      status: 413,
      json: async () => {
        throw new SyntaxError('Unexpected token <');
      },
    });
    const dispatch = vi.spyOn(fakeStore, 'dispatch');
    try {
      await openType('wiki');
      await typeInto(nameInput(), 'Handbook');
      await act(async () => trainButton().click());
      const failed = dispatch.mock.calls
        .map(
          ([action]) =>
            action as { payload?: { updates?: Record<string, unknown> } },
        )
        .find((action) => action.payload?.updates?.status === 'failed');
      expect(failed?.payload?.updates?.errorMessage).toBe(
        'modals.uploadDoc.fields.initialContentTooLarge',
      );
    } finally {
      dispatch.mockRestore();
    }
  });

  it('marks the name required without a native required (no browser tooltip)', async () => {
    await openType('wiki');
    const name = nameInput();
    expect(name.required).toBe(false);
    expect(name.getAttribute('aria-required')).toBe('true');
    expect(name.parentElement!.querySelector('label')!.textContent).toBe(
      'modals.uploadDoc.name*',
    );
  });

  it('keeps links in page text with the website fields, not under Chunking', async () => {
    const sent = stubXhr();
    await openType('website');
    const keepLinks = document.body.querySelector<HTMLButtonElement>(
      'button[id$="-keep-links"]',
    )!;
    expect(keepLinks).not.toBeNull();
    // In view without opening Advanced settings.
    expect(keepLinks.closest('[data-slot="collapsible"]')).toBeNull();
    const chunking = document.body.querySelector('#chunking-strategy')!;
    expect(chunking.closest('[data-slot="collapsible"]')).not.toBeNull();
    await act(async () => keepLinks.click());
    await typeInto(urlInput(), 'https://docs.example.com/guide');
    await act(async () => trainButton().click());
    expect(JSON.parse(String(sent[0].body.get('data'))).keep_links).toBe(true);
  });

  it('sends Respect robots.txt with a whole site only', async () => {
    const sent = stubXhr();
    await openType('website');
    const respect = () =>
      document.body.querySelector<HTMLButtonElement>(
        'button[id$="-respect-robots"]',
      );
    const pickMode = (mode: string) =>
      act(async () =>
        Array.from(document.body.querySelectorAll('button'))
          .find(
            (b) => b.textContent === `modals.uploadDoc.website.mode.${mode}`,
          )!
          .click(),
      );
    expect(respect()).toBeNull();
    await pickMode('site');
    expect(respect()!.getAttribute('aria-checked')).toBe('false');
    await act(async () => respect()!.click());
    await typeInto(urlInput(), 'https://docs.example.com/');
    await act(async () => trainButton().click());
    expect(JSON.parse(String(sent[0].body.get('data'))).respect_robots).toBe(
      true,
    );
  });

  it("names each address's remove button by its address", async () => {
    await openType('website');
    const addAnother = () =>
      Array.from(document.body.querySelectorAll('button')).find(
        (b) => b.textContent === 'modals.uploadDoc.website.addAnotherPage',
      )!;
    await act(async () => addAnother().click());
    await act(async () => addAnother().click());
    const inputs = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input[type="url"]'),
    );
    await typeInto(inputs[1], 'https://docs.example.com/b');
    const labels = Array.from(document.body.querySelectorAll('button')).map(
      (b) => b.getAttribute('aria-label'),
    );
    expect(labels).toContain(
      'modals.uploadDoc.website.removeAddress(docs.example.com/b)',
    );
    // An empty row has no address to name.
    expect(labels).toContain('modals.uploadDoc.website.removePage');
  });

  it('holds no more page addresses than the source can, and says so', async () => {
    appConfig.value = { web_default_pages: 2, web_max_pages: 2 };
    try {
      await openType('website');
      const addAnother = () =>
        Array.from(document.body.querySelectorAll('button')).find(
          (b) => b.textContent === 'modals.uploadDoc.website.addAnotherPage',
        )!;
      await act(async () => addAnother().click());
      await act(async () => addAnother().click());
      const inputs = Array.from(
        document.body.querySelectorAll<HTMLInputElement>('input[type="url"]'),
      );
      expect(inputs).toHaveLength(3);
      await typeInto(inputs[0], 'https://docs.example.com/a');
      await typeInto(inputs[1], 'https://docs.example.com/b');
      expect(trainButton().disabled).toBe(false);
      expect(document.body.textContent).not.toContain(
        'settings.sources.website.pageLimit',
      );

      await typeInto(inputs[2], 'https://docs.example.com/c');
      expect(trainButton().disabled).toBe(true);
      expect(
        document.body.querySelector('[role="alert"]')?.textContent,
      ).toContain('settings.sources.website.pageLimit');
    } finally {
      appConfig.value = {};
    }
  });

  it.each([
    [
      'the reason the server gives',
      JSON.stringify({ success: false, error: 'No pages to add' }),
      'No pages to add',
    ],
    [
      'its own words for a code it knows',
      JSON.stringify({
        success: false,
        code: 'site_limit',
        max_sites: 20,
        error: 'A source holds up to 20 sites',
      }),
      'settings.sources.website.siteLimit',
    ],
    [
      'its own words for a team connection refusal',
      JSON.stringify({
        success: false,
        error: 'connector_personal_only',
        code: 'connector_personal_only',
        message: "A team's source can only read through…",
      }),
      'settings.connectors.team.errors.personalOnly',
    ],
    [
      'its own words for a paused team account',
      JSON.stringify({
        success: false,
        error: 'connection_paused',
        code: 'connection_paused',
        message: 'paused',
        paused_for: { reason: 'payer_left', left_team: true },
      }),
      'settings.connectors.team.errors.paused',
    ],
    [
      'the numbers of a selection refused for its size',
      JSON.stringify({
        success: false,
        error: 'This selection has about 84M tokens of text (limit 20M)…',
        code: 'too_big_estimated',
        limit: 20_000_000,
        estimate: { files: 4048, bytes: 7_600_000_000, tokens: 84_100_000 },
      }),
      'modals.uploadDoc.progress.tooBigEstimated',
    ],
    [
      'the repository root for a path inside a GitHub repository',
      JSON.stringify({
        success: false,
        code: 'github_branch_or_folder',
        repo: 'acme/handbook',
        error: 'Only whole repositories can be added…',
      }),
      'modals.uploadDoc.github.branchOrFolder(acme/handbook)',
    ],
    [
      'a generic line otherwise',
      '<html>Bad Request</html>',
      'common.actionFailed',
    ],
  ])(
    'a refused ingest shows %s, never the status text',
    async (_, body, shown) => {
      stubXhr(body);
      const dispatch = vi.spyOn(fakeStore, 'dispatch');
      try {
        await openType('website');
        await typeInto(urlInput(), 'https://docs.example.com/guide');
        await act(async () => trainButton().click());
        const failed = dispatch.mock.calls
          .map(
            ([action]) =>
              action as { payload?: { updates?: Record<string, unknown> } },
          )
          .find((action) => action.payload?.updates?.status === 'failed');
        expect(failed?.payload?.updates?.errorMessage).toBe(shown);
      } finally {
        dispatch.mockRestore();
      }
    },
  );
});

// A service connected from Connect your data syncs its content like an upload
// ingests: the Knowledge list is re-read once the synced source is ingested.
describe('Upload connected-service sync', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    fakeStore.reset();
    getDocs.mockReset();
    getDocs.mockResolvedValue([{ id: 'src-1', name: 'Espresso One docs' }]);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    fakeStore.reset();
  });

  const render = async (onSuccessfulUpload: (id?: string) => void) => {
    await act(async () => {
      root.render(
        <Upload
          receivedFile={[]}
          setModalState={vi.fn()}
          isOnboarding={false}
          renderTab={null}
          close={vi.fn()}
          onSuccessfulUpload={onSuccessfulUpload}
        />,
      );
    });
  };

  it('refreshes the Knowledge list once a synced source finishes ingesting', async () => {
    const onSuccessfulUpload = vi.fn();
    await render(onSuccessfulUpload);
    expect(launcher.options?.onSynced).toBeTypeOf('function');
    await act(async () => launcher.options!.onSynced!(['src-1']));
    // Still ingesting: nothing to show yet.
    fakeStore.state.upload.tasks = [
      { id: 'src-1', sourceId: 'src-1', status: 'training', progress: 40 },
    ];
    await act(async () => fakeStore.notify());
    expect(getDocs).not.toHaveBeenCalled();
    fakeStore.state.upload.tasks = [
      { id: 'src-1', sourceId: 'src-1', status: 'completed', progress: 100 },
    ];
    await act(async () => fakeStore.notify());
    expect(getDocs).toHaveBeenCalledTimes(1);
    expect(onSuccessfulUpload).toHaveBeenCalledWith('src-1');
  });

  it('refreshes when the completion arrived before any progress', async () => {
    const onSuccessfulUpload = vi.fn();
    await render(onSuccessfulUpload);
    // The slice makes no task from a lone completion event.
    fakeStore.state.notifications.recentEvents = [
      { type: 'source.ingest.completed', scope: { id: 'src-1' } },
    ];
    await act(async () => launcher.options!.onSynced!(['src-1']));
    expect(getDocs).toHaveBeenCalledTimes(1);
    expect(onSuccessfulUpload).toHaveBeenCalledWith('src-1');
  });

  const complete = async (ids: string[]) => {
    fakeStore.state.upload.tasks = ids.map((id) => ({
      id,
      sourceId: id,
      status: 'completed',
      progress: 100,
    }));
    await act(async () => fakeStore.notify());
  };

  it('selects every source one sync started, as each finishes', async () => {
    getDocs.mockResolvedValue([
      { id: 'src-1', name: 'Handbook' },
      { id: 'src-2', name: 'FAQ' },
    ]);
    await render(vi.fn());
    await act(async () => launcher.options!.onSynced!(['src-1', 'src-2']));
    await complete(['src-1']);
    await complete(['src-1', 'src-2']);
    expect(fakeStore.state.preference.selectedDocs.map((d) => d.id)).toEqual([
      'src-1',
      'src-2',
    ]);
  });

  it('still replaces a single earlier selection with the new source', async () => {
    fakeStore.state.preference.selectedDocs = [{ id: 'old' }];
    await render(vi.fn());
    await act(async () => launcher.options!.onSynced!(['src-1']));
    await complete(['src-1']);
    expect(fakeStore.state.preference.selectedDocs.map((d) => d.id)).toEqual([
      'src-1',
    ]);
  });

  it('applies no list or selection read for a workspace the app has left', async () => {
    let answer: ((docs: unknown) => void) | null = null;
    getDocs.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    setRequestWorkspace('t1', 1);
    try {
      await render(vi.fn());
      await act(async () => launcher.options!.onSynced!(['src-1']));
      await complete(['src-1']);
      await vi.waitFor(() => expect(answer).not.toBeNull());
      setRequestWorkspace('t2', 2);
      await act(async () => answer!([{ id: 'src-1', name: 'Handbook' }]));
      expect(fakeStore.state.preference.sourceDocs).toBeNull();
      expect(fakeStore.state.preference.selectedDocs).toEqual([]);
    } finally {
      setRequestWorkspace('personal', 0);
    }
  });

  it('does not refresh for a sync that failed', async () => {
    const onSuccessfulUpload = vi.fn();
    await render(onSuccessfulUpload);
    await act(async () => launcher.options!.onSynced!(['src-1']));
    fakeStore.state.upload.tasks = [
      { id: 'src-1', sourceId: 'src-1', status: 'failed', progress: 0 },
    ];
    await act(async () => fakeStore.notify());
    expect(getDocs).not.toHaveBeenCalled();
    expect(onSuccessfulUpload).not.toHaveBeenCalled();
  });
});

function makeFile(name: string, type: string, bytes = 10): File {
  return new File([new Uint8Array(bytes)], name, { type });
}

const MB = 1024 * 1024;

/** The file, reporting `bytes` as its size without holding them. */
function sized(file: File, bytes: number): File {
  Object.defineProperty(file, 'size', { value: bytes });
  return file;
}

describe('Upload local file step', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const openLocalFile = async (folderId?: string) => {
    await act(async () => {
      root.render(
        <Upload
          receivedFile={[]}
          setModalState={vi.fn()}
          isOnboarding={false}
          renderTab={null}
          close={vi.fn()}
          folderId={folderId}
        />,
      );
    });
    const tile = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="option-card"]',
      ),
    ).find((el) =>
      el.textContent?.includes('modals.uploadDoc.ingestors.local_file.label'),
    )!;
    await act(async () => tile.click());
  };

  const pick = async (files: File[]) => {
    const input = document.body.querySelector(
      '[data-slot="dropzone"] input[type="file"]',
    );
    if (!input) throw new Error('no dropzone input');
    Object.defineProperty(input, 'files', { value: files, configurable: true });
    await act(async () => {
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    // react-dropzone resolves the selected files asynchronously.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  };

  it('renders the file field as a default-size Dropzone', async () => {
    await openLocalFile();
    const zone = document.body.querySelector('[data-slot="dropzone"]');
    expect(zone).not.toBeNull();
    expect(zone!.getAttribute('data-size')).toBe('default');
    expect(zone!.textContent).toContain('modals.uploadDoc.dropzoneText');
    expect(zone!.textContent).toContain('modals.uploadDoc.dropzoneHint');
    // The server's caps, or its defaults until /api/config answers.
    expect(zone!.textContent).toContain(
      'modals.uploadDoc.dropzoneHintAudioCap(100 MB, audio 50 MB)',
    );
    expect(document.body.textContent).not.toContain('modals.uploadDoc.choose');
    expect(document.body.textContent).not.toContain(
      'modals.uploadDoc.selectedFiles',
    );
    // No list until something is picked.
    expect(document.body.querySelector('[data-slot="list-rows"]')).toBeNull();
  });

  it('shows the create form of the retrieval options: no filtering rows', async () => {
    await openLocalFile();
    expect(document.body.querySelector('#retrieval-prescreen')).toBeNull();
    expect(document.body.querySelector('#chunking-strategy')).not.toBeNull();
    expect(document.body.textContent).toContain(
      'settings.sources.retrievalOptions.createHint',
    );
  });

  it('lists picked files as rows with their size and fills the name', async () => {
    await openLocalFile();
    await pick([
      makeFile('rates.pdf', 'application/pdf', 2048),
      makeFile('notes.md', 'text/x-markdown', 10),
    ]);
    const rows = Array.from(
      document.body.querySelectorAll('[data-slot="list-row"]'),
    );
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('rates.pdf');
    expect(rows[0].textContent).toContain('2 KB');
    expect(rows[1].textContent).toContain('notes.md');
    const card = rows[0].closest('[data-slot="card"]');
    expect(card).not.toBeNull();
    expect(card!.getAttribute('data-variant')).toBe('outline');
    const textInputs = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input[type="text"]'),
    );
    expect(textInputs.some((el) => el.value === 'rates.pdf')).toBe(true);
    expect(trainButton().disabled).toBe(false);
  });

  it('adds a new pick to the list, once per path, keeping the first name', async () => {
    await openLocalFile();
    await pick([makeFile('a.pdf', 'application/pdf')]);
    await pick([
      makeFile('b.pdf', 'application/pdf'),
      makeFile('a.pdf', 'application/pdf', 4096),
    ]);
    const rows = Array.from(
      document.body.querySelectorAll('[data-slot="list-row"]'),
    );
    expect(rows).toHaveLength(2);
    // The second pick of a.pdf replaces the first, in its place.
    expect(rows[0].textContent).toContain('a.pdf');
    expect(rows[0].textContent).toContain('4 KB');
    expect(rows[1].textContent).toContain('b.pdf');
    // The name stays the first pick's.
    const names = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input[type="text"]'),
    ).map((el) => el.value);
    expect(names).toContain('a.pdf');
    expect(names).not.toContain('b.pdf');
  });

  const removeButtons = () =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="list-row"] button',
      ),
    );

  it('removes a picked file with the remove button on its row', async () => {
    await openLocalFile();
    await pick([
      makeFile('a.pdf', 'application/pdf'),
      makeFile('b.pdf', 'application/pdf'),
    ]);
    const buttons = removeButtons();
    expect(buttons).toHaveLength(2);
    expect(buttons[0].getAttribute('aria-label')).toBe(
      'modals.uploadDoc.removeFile',
    );
    expect(buttons[0].getAttribute('data-variant')).toBe('ghost-destructive');
    expect(buttons[0].getAttribute('type')).toBe('button');
    await act(async () => buttons[0].click());
    const rows = Array.from(
      document.body.querySelectorAll('[data-slot="list-row"]'),
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('b.pdf');
    // The name keeps what the pick filled in.
    const textInputs = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input[type="text"]'),
    );
    expect(textInputs.some((el) => el.value === 'a.pdf')).toBe(true);
    // Removing the last file leaves nothing to add.
    await act(async () => removeButtons()[0].click());
    expect(document.body.querySelector('[data-slot="list-rows"]')).toBeNull();
    expect(trainButton().disabled).toBe(true);
  });

  /**
   * Drops a folder on the dropzone the way a browser does: one directory
   * entry whose reader yields its files (react-dropzone's file-selector walks
   * it and gives each file a `path`).
   */
  const dropFolder = async (
    name: string,
    files: File[],
    // Holds each file's read until it settles, like a slow folder.
    held?: Promise<void>,
  ) => {
    const fileEntry = (file: File) => ({
      isFile: true,
      isDirectory: false,
      name: file.name,
      fullPath: `/${name}/${file.name}`,
      file: (resolve: (f: File) => void) =>
        held ? held.then(() => resolve(file)) : resolve(file),
    });
    let read = false;
    const directory = {
      isFile: false,
      isDirectory: true,
      name,
      fullPath: `/${name}`,
      createReader: () => ({
        // The first read yields the files, the next one says it is done.
        readEntries: (resolve: (batch: unknown[]) => void) => {
          const batch = read ? [] : files.map(fileEntry);
          read = true;
          resolve(batch);
        },
      }),
    };
    const item = {
      kind: 'file',
      type: '',
      getAsFile: () => null,
      webkitGetAsEntry: () => directory,
    };
    const zone = document.body.querySelector('[data-slot="dropzone"]')!;
    const drop = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(drop, 'dataTransfer', {
      value: { types: ['Files'], items: [item], files: [] },
    });
    await act(async () => {
      zone.dispatchEvent(drop);
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  };

  it('lists a folder dropped on the dropzone by path, named after the folder', async () => {
    await openLocalFile();
    await dropFolder('Handbook', [
      makeFile('setup.md', 'text/markdown'),
      makeFile('intro.pdf', 'application/pdf'),
    ]);
    const rows = Array.from(
      document.body.querySelectorAll('[data-slot="list-row"]'),
    ).map((row) => row.textContent);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toContain('Handbook/setup.md');
    expect(rows[1]).toContain('Handbook/intro.pdf');
    const textInputs = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input[type="text"]'),
    );
    expect(textInputs.some((el) => el.value === 'Handbook')).toBe(true);
  });

  it('reports files that are too large or of an unsupported type', async () => {
    await openLocalFile();
    const big = makeFile('huge.pdf', 'application/pdf');
    Object.defineProperty(big, 'size', { value: 101 * MB });
    await pick([
      big,
      makeFile('setup.exe', 'application/x-msdownload'),
      makeFile('ok.pdf', 'application/pdf'),
    ]);
    const rows = document.body.querySelectorAll('[data-slot="list-row"]');
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('ok.pdf');
    const zone = document.body.querySelector('[data-slot="dropzone"]')!;
    expect(zone.parentElement!.querySelector('p')?.textContent).toBe(
      'modals.uploadDoc.filesRejected(100 MB: huge.pdf and setup.exe)',
    );
    // A clean drop clears the message.
    await pick([makeFile('next.pdf', 'application/pdf')]);
    expect(zone.parentElement!.querySelector('p')).toBeNull();
  });

  /** A file as the folder picker gives it, with its path inside the folder. */
  const inFolder = (path: string, type = '', bytes = 10) => {
    const file = makeFile(path.split('/').pop()!, type, bytes);
    Object.defineProperty(file, 'webkitRelativePath', { value: path });
    return file;
  };

  const pickFolder = async (files: File[]) => {
    const input = document.body.querySelector<HTMLInputElement>(
      '[data-testid="folder-input"]',
    );
    if (!input) throw new Error('no folder input');
    Object.defineProperty(input, 'files', { value: files, configurable: true });
    await act(async () => {
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
  };

  describe("the server's upload cap", () => {
    afterEach(() => {
      appConfig.value = {};
      appConfig.held = null;
      i18n.language = 'en';
    });

    const rejected = () =>
      document.body
        .querySelector('[data-slot="dropzone"]')!
        .parentElement!.querySelector('p')?.textContent;
    const listed = () =>
      Array.from(document.body.querySelectorAll('[data-slot="list-row"]')).map(
        (row) => row.textContent,
      );

    it('takes a file over 25 MB that the default cap allows', async () => {
      await openLocalFile();
      await pick([
        sized(makeFile('telemetry.zip', 'application/zip'), 64 * MB),
      ]);
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('telemetry.zip');
      expect(rejected()).toBeUndefined();
    });

    it("says and applies an operator's lower cap", async () => {
      appConfig.value = { upload_max_file_bytes: 20 * MB };
      await openLocalFile();
      const zone = document.body.querySelector('[data-slot="dropzone"]')!;
      expect(zone.textContent).toContain(
        'modals.uploadDoc.dropzoneHint(20 MB)',
      );
      await pick([
        sized(makeFile('scans.zip', 'application/zip'), 21 * MB),
        sized(makeFile('rates.pdf', 'application/pdf'), 19 * MB),
      ]);
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('rates.pdf');
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(20 MB: scans.zip)',
      );
    });

    it('checks a folder against the cap too', async () => {
      appConfig.value = { upload_max_file_bytes: 20 * MB };
      await openLocalFile();
      await pickFolder([
        sized(inFolder('Handbook/huge.pdf', 'application/pdf'), 21 * MB),
        inFolder('Handbook/ok.md', 'text/markdown'),
      ]);
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('Handbook/ok.md');
    });

    // Files picked on the default caps, before /api/config answers with
    // lower ones: those now over the cap leave the list, from either picker.
    it('turns away files picked before a lower cap arrived', async () => {
      const sent = stubXhr();
      let answer: () => void = () => undefined;
      appConfig.held = new Promise((resolve) => {
        answer = resolve;
      });
      appConfig.value = { upload_max_file_bytes: 20 * MB };
      await openLocalFile();
      await pick([
        sized(makeFile('report.pdf', 'application/pdf'), 70 * MB),
        sized(makeFile('small.pdf', 'application/pdf'), 1 * MB),
      ]);
      await pickFolder([
        sized(inFolder('Handbook/scans.pdf', 'application/pdf'), 70 * MB),
      ]);
      expect(listed()).toHaveLength(3);
      expect(rejected()).toBeUndefined();
      await act(async () => answer());
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('small.pdf');
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(20 MB: report.pdf and Handbook/scans.pdf)',
      );
      await act(async () => trainButton().click());
      expect(sent).toHaveLength(1);
      expect(
        sent[0].body.getAll('file').map((entry) => (entry as File).name),
      ).toEqual(['small.pdf']);
    });

    // A folder drop still being read when the lower cap arrives finishes on
    // the drop's old cap and the list it started from: its files over the
    // new cap, and any it brings back, leave the list and are named once.
    it('turns away files a slow folder drop adds after a lower cap arrived', async () => {
      let answer: () => void = () => undefined;
      appConfig.held = new Promise((resolve) => {
        answer = resolve;
      });
      appConfig.value = { upload_max_file_bytes: 20 * MB };
      await openLocalFile();
      await pick([sized(makeFile('report.pdf', 'application/pdf'), 70 * MB)]);
      let finishDrop: () => void = () => undefined;
      await dropFolder(
        'Handbook',
        [
          sized(makeFile('huge.pdf', 'application/pdf'), 70 * MB),
          makeFile('ok.md', 'text/markdown'),
        ],
        new Promise((resolve) => {
          finishDrop = resolve;
        }),
      );
      await act(async () => answer());
      expect(listed()).toHaveLength(0);
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(20 MB: report.pdf)',
      );
      await act(async () => finishDrop());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('Handbook/ok.md');
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(20 MB: report.pdf and Handbook/huge.pdf)',
      );
    });

    it('names a file once when a slow drop refuses it and brings it back', async () => {
      let answer: () => void = () => undefined;
      appConfig.held = new Promise((resolve) => {
        answer = resolve;
      });
      appConfig.value = { upload_max_file_bytes: 20 * MB };
      await openLocalFile();
      await pickFolder([
        sized(inFolder('Handbook/huge.pdf', 'application/pdf'), 70 * MB),
      ]);
      let finishDrop: () => void = () => undefined;
      // The drop's own copy is over even the default cap, so the drop refuses
      // it, and it starts from the list that still held the earlier pick.
      await dropFolder(
        'Handbook',
        [sized(makeFile('huge.pdf', 'application/pdf'), 150 * MB)],
        new Promise((resolve) => {
          finishDrop = resolve;
        }),
      );
      await act(async () => answer());
      await act(async () => finishDrop());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(listed()).toHaveLength(0);
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(20 MB: Handbook/huge.pdf)',
      );
    });

    it('checks the bytes, not the size it shows in whole megabytes', async () => {
      // 1.4 MB reads "1 MB"; a 1.2 MB file is still under the cap.
      appConfig.value = { upload_max_file_bytes: Math.round(1.4 * MB) };
      await openLocalFile();
      expect(
        document.body.querySelector('[data-slot="dropzone"]')!.textContent,
      ).toContain('modals.uploadDoc.dropzoneHint(1 MB)');
      await pick([
        sized(makeFile('small.pdf', 'application/pdf'), Math.round(1.2 * MB)),
        sized(makeFile('large.pdf', 'application/pdf'), Math.round(1.5 * MB)),
      ]);
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('small.pdf');
    });

    it('shows a cap just under a whole megabyte rounded down', async () => {
      // 30 MB less the form's multipart allowance: a 30 MB file is refused,
      // so the hint and the refusal must not say 30 MB.
      appConfig.value = { upload_max_file_bytes: 30 * MB - 64 * 1024 };
      await openLocalFile();
      expect(
        document.body.querySelector('[data-slot="dropzone"]')!.textContent,
      ).toContain('modals.uploadDoc.dropzoneHint(29 MB)');
      await pick([sized(makeFile('scans.pdf', 'application/pdf'), 30 * MB)]);
      expect(listed()).toHaveLength(0);
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(29 MB: scans.pdf)',
      );
    });

    it('shows a cap under one megabyte to a tenth, rounded down', async () => {
      appConfig.value = { upload_max_file_bytes: 1 * MB - 64 * 1024 };
      await openLocalFile();
      expect(
        document.body.querySelector('[data-slot="dropzone"]')!.textContent,
      ).toContain('modals.uploadDoc.dropzoneHint(0.9 MB)');
    });

    it('formats a fractional cap and the rejected file list in German', async () => {
      i18n.language = 'de';
      const cap = 960 * 1024;
      appConfig.value = { upload_max_file_bytes: cap };
      await openLocalFile();
      expect(
        document.body.querySelector('[data-slot="dropzone"]')!.textContent,
      ).toContain('modals.uploadDoc.dropzoneHint(0,9 MB)');
      await pick([
        sized(makeFile('ok.pdf', 'application/pdf'), cap),
        sized(makeFile('a.pdf', 'application/pdf'), cap + 1),
        sized(makeFile('b.pdf', 'application/pdf'), MB),
      ]);
      expect(listed()).toHaveLength(1);
      expect(listed()[0]).toContain('ok.pdf');
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(0,9 MB: a.pdf und b.pdf)',
      );
    });

    it('groups large file and audio caps in German', async () => {
      i18n.language = 'de';
      appConfig.value = {
        upload_max_file_bytes: 2048 * MB,
        upload_max_audio_bytes: 1024 * MB,
      };
      await openLocalFile();
      expect(
        document.body.querySelector('[data-slot="dropzone"]')!.textContent,
      ).toContain(
        'modals.uploadDoc.dropzoneHintAudioCap(2.048 MB, audio 1.024 MB)',
      );
      await pick([sized(makeFile('call.wav', 'audio/wav'), 1024 * MB + 1)]);
      expect(rejected()).toBe(
        'modals.uploadDoc.filesRejected(1.024 MB: call.wav)',
      );
    });

    describe('the audio cap', () => {
      it('turns away only the audio file over it, by its own cap', async () => {
        await openLocalFile();
        await pick([
          sized(makeFile('call.mp3', 'audio/mpeg'), 70 * MB),
          sized(makeFile('notes.m4a', 'audio/mp4'), 40 * MB),
          sized(makeFile('report.pdf', 'application/pdf'), 70 * MB),
          sized(makeFile('huge.pdf', 'application/pdf'), 101 * MB),
        ]);
        expect(listed()).toHaveLength(2);
        expect(listed()[0]).toContain('notes.m4a');
        expect(listed()[1]).toContain('report.pdf');
        // Each refusal names the cap that turned the file away.
        const lines = Array.from(
          document.body
            .querySelector('[data-slot="dropzone"]')!
            .parentElement!.querySelectorAll('p > span'),
        ).map((line) => line.textContent);
        expect(lines).toEqual([
          'modals.uploadDoc.filesRejected(100 MB: huge.pdf)',
          'modals.uploadDoc.filesRejected(50 MB: call.mp3)',
        ]);
      });

      it("says and applies the server's audio cap", async () => {
        appConfig.value = {
          upload_max_file_bytes: 100 * MB,
          upload_max_audio_bytes: 20 * MB,
        };
        await openLocalFile();
        expect(
          document.body.querySelector('[data-slot="dropzone"]')!.textContent,
        ).toContain(
          'modals.uploadDoc.dropzoneHintAudioCap(100 MB, audio 20 MB)',
        );
        await pick([sized(makeFile('call.wav', 'audio/wav'), 21 * MB)]);
        expect(listed()).toHaveLength(0);
        expect(rejected()).toBe(
          'modals.uploadDoc.filesRejected(20 MB: call.wav)',
        );
      });

      it('checks a folder against the audio cap too', async () => {
        await openLocalFile();
        await pickFolder([
          sized(inFolder('Calls/monday.ogg', 'audio/ogg'), 51 * MB),
          sized(inFolder('Calls/tuesday.ogg', 'audio/ogg'), 49 * MB),
        ]);
        expect(listed()).toHaveLength(1);
        expect(listed()[0]).toContain('Calls/tuesday.ogg');
        expect(rejected()).toBe(
          'modals.uploadDoc.filesRejected(50 MB: Calls/monday.ogg)',
        );
      });

      it('holds audio to the file cap alone when the audio cap is not lower', async () => {
        // STT_MAX_FILE_SIZE_MB at 0, or above the file cap.
        appConfig.value = {
          upload_max_file_bytes: 100 * MB,
          upload_max_audio_bytes: 100 * MB,
        };
        await openLocalFile();
        const zone = document.body.querySelector('[data-slot="dropzone"]')!;
        expect(zone.textContent).toContain(
          'modals.uploadDoc.dropzoneHint(100 MB)',
        );
        await pick([
          sized(makeFile('call.mp3', 'audio/mpeg'), 70 * MB),
          sized(makeFile('long.mp3', 'audio/mpeg'), 101 * MB),
        ]);
        expect(listed()).toHaveLength(1);
        expect(listed()[0]).toContain('call.mp3');
        expect(rejected()).toBe(
          'modals.uploadDoc.filesRejected(100 MB: long.mp3)',
        );
      });
    });
  });

  it('offers a folder picker under the dropzone', async () => {
    await openLocalFile();
    const input = document.body.querySelector<HTMLInputElement>(
      '[data-testid="folder-input"]',
    )!;
    expect(input.webkitdirectory).toBe(true);
    const button = Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent === 'modals.uploadDoc.selectFolder',
    )!;
    expect(button.getAttribute('type')).toBe('button');
    // A link right under the field, part of it rather than a second step.
    expect(button.getAttribute('data-variant')).toBe('link');
    expect(button.querySelector('svg')).toBeNull();
    const click = vi.spyOn(input, 'click').mockImplementation(() => undefined);
    await act(async () => button.click());
    expect(click).toHaveBeenCalledTimes(1);
  });

  it('lists a picked folder by path, named after the folder', async () => {
    await openLocalFile();
    await pickFolder([
      inFolder('Handbook/guide/setup.md', 'text/markdown'),
      inFolder('Handbook/intro.pdf', 'application/pdf'),
      inFolder('Handbook/tool.exe'),
      inFolder('Handbook/.git/HEAD'),
    ]);
    const rows = Array.from(
      document.body.querySelectorAll('[data-slot="list-row"]'),
    ).map((row) => row.textContent);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toContain('Handbook/guide/setup.md');
    expect(rows[1]).toContain('Handbook/intro.pdf');
    const textInputs = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input[type="text"]'),
    );
    expect(textInputs.some((el) => el.value === 'Handbook')).toBe(true);
    // The unsupported file is reported; the hidden one is left out quietly.
    const zone = document.body.querySelector('[data-slot="dropzone"]')!;
    expect(zone.parentElement!.querySelector('p')?.textContent).toBe(
      'modals.uploadDoc.filesRejected(100 MB: Handbook/tool.exe)',
    );
  });

  it('turns away folder files over the size limit', async () => {
    await openLocalFile();
    await pickFolder([
      sized(inFolder('Handbook/huge.pdf', 'application/pdf'), 101 * MB),
      inFolder('Handbook/ok.md', 'text/markdown'),
    ]);
    const rows = document.body.querySelectorAll('[data-slot="list-row"]');
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('Handbook/ok.md');
  });

  it('uploads each file under its path inside the folder', async () => {
    const sent = stubXhr();
    await openLocalFile();
    await pickFolder([
      inFolder('Handbook/guide/setup.md', 'text/markdown'),
      inFolder('Handbook/intro.pdf', 'application/pdf'),
    ]);
    await act(async () => trainButton().click());
    expect(sent).toHaveLength(1);
    const names = sent[0].body
      .getAll('file')
      .map((entry) => (entry as File).name);
    expect(names).toEqual(['Handbook/guide/setup.md', 'Handbook/intro.pdf']);
    expect(sent[0].body.get('name')).toBe('Handbook');
  });

  it('uploads to the workspace the upload started in', async () => {
    setRequestWorkspace('t1', 1);
    const sent = stubXhr();
    await openLocalFile();
    await pickFolder([inFolder('Handbook/intro.pdf', 'application/pdf')]);
    await act(async () => trainButton().click());
    expect(sent[0].url).toContain('/api/upload');
    expect(sent[0].headers['X-DocsGPT-Workspace']).toBe('t1');
    expect(sent[0].headers.Authorization).toBe('Bearer null');
    setRequestWorkspace('personal', 0);
  });

  it('uploads into the folder it was opened in', async () => {
    const sent = stubXhr();
    await openLocalFile('fold-1');
    await pickFolder([inFolder('Handbook/intro.pdf', 'application/pdf')]);
    await act(async () => trainButton().click());
    expect(sent[0].body.get('folder_id')).toBe('fold-1');
  });
});
