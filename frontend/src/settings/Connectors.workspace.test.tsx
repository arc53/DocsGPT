import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // A name the string carries shows as `key(name)`, so who is named can be
    // checked; a pause reason shows as `key[reason]`.
    t: (key: string, opts?: Record<string, unknown>) =>
      opts?.connected !== undefined
        ? `${key}:${opts.connected}/${opts.formatted}`
        : opts && typeof opts.name === 'string'
          ? `${key}(${opts.name})`
          : opts && typeof opts.reason === 'string'
            ? `${key}[${opts.reason}]`
            : key,
  }),
}));

const connectors = vi.hoisted(() => ({
  getCatalog: vi.fn(),
  listConnections: vi.fn(),
  getConnection: vi.fn(),
  disconnect: vi.fn(),
}));
vi.mock('../api/services/connectorsService', () => ({ default: connectors }));
const users = vi.hoisted(() => ({
  updateToolStatus: vi.fn(),
  syncConnector: vi.fn(),
  syncSource: vi.fn(),
}));
vi.mock('../api/services/userService', () => ({ default: users }));
// The wizard is tested on its own; here only what it is opened with matters.
const launch = vi.hoisted(() => vi.fn());
vi.mock('../connectors/useConnectorLauncher', () => ({
  default: () => ({ launch, modals: null }),
}));

const customModels = vi.hoisted(() => ({
  listCustomModels: vi.fn(),
  deleteCustomModel: vi.fn(),
}));
vi.mock('../api/services/customModelsService', () => ({
  default: customModels,
}));
vi.mock('../api/services/modelService', () => ({
  default: { getModels: vi.fn(), transformModels: vi.fn(() => []) },
}));
vi.mock('../modals/CustomModelModal', () => ({ default: () => null }));

import connectorsReducer, { syncStarted } from '../connectors/connectorsSlice';
import type {
  Connection,
  ConnectionAction,
  ConnectorDefinition,
} from '../connectors/types';
import actionToastReducer from '../notifications/actionToastSlice';
import notificationsReducer, {
  sseEventReceived,
} from '../notifications/notificationsSlice';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import workspaceReducer, {
  PERSONAL_ROW,
  type WorkspaceRole,
} from '../workspace/workspaceSlice';
import Connectors from './Connectors';
import CustomModels from './CustomModels';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/** A token whose `sub` is `user`, as the app reads the reader's id. */
const tokenFor = (user: string) =>
  `h.${btoa(JSON.stringify({ sub: user })).replace(/=+$/, '')}.s`;

const workspaceState = (role?: WorkspaceRole) => ({
  current: role ? 't1' : 'personal',
  workspaces: role
    ? [
        PERSONAL_ROW,
        { id: 't1', kind: 'team' as const, name: 'Operations', role },
      ]
    : [PERSONAL_ROW],
  loaded: true,
  loading: false,
  epoch: 0,
  lastReason: null,
  latestRequestId: null,
});

const makeStore = (role?: WorkspaceRole, me = 'ana') =>
  configureStore({
    reducer: {
      connectors: connectorsReducer,
      actionToast: actionToastReducer,
      notifications: notificationsReducer,
      preference: (state = { token: tokenFor(me) }) => state,
      workspace: workspaceReducer,
    },
    preloadedState: { workspace: workspaceState(role) },
  });

const definition = (
  overrides: Partial<ConnectorDefinition>,
): ConnectorDefinition => ({
  key: 'google_drive',
  name: 'Google Drive',
  description: 'Sync files.',
  icon: 'drive',
  category: 'files',
  auth_kind: 'oauth',
  capabilities: ['sync'],
  credential_fields: [],
  setup_fields: [],
  sync_ingestor: 'google_drive',
  default_sync_frequency: 'weekly',
  tool_templates: [],
  setup: { tools: 'off', sync: 'ask' },
  mcp_url: null,
  publisher: 'built_in',
  docs_url: null,
  oauth_scopes: [],
  available: true,
  disabled: false,
  needs_setup: false,
  missing_settings: [],
  connected_count: 1,
  connection_count: 1,
  status: 'connected',
  state: 'connected',
  credential_policy: 'choose',
  ...overrides,
});

const DRIVE = definition({});
const S3 = definition({
  key: 's3',
  name: 'Amazon S3',
  auth_kind: 'api_key',
  connected_count: 0,
  connection_count: 0,
  status: null,
  state: 'available',
});
const CUSTOM = definition({
  key: 'custom_mcp',
  name: 'Custom MCP',
  auth_kind: 'mcp',
  publisher: 'custom',
  connected_count: 0,
  connection_count: 0,
  status: null,
  state: 'custom',
});

const ACTIONS: Record<WorkspaceRole, ConnectionAction[]> = {
  viewer: ['view'],
  editor: ['view', 'sync'],
  admin: ['view', 'sync', 'manage'],
  owner: ['view', 'sync', 'manage'],
};

/** The team's Drive account, as the caller with `role` reads it. */
const teamDrive = (
  role: WorkspaceRole,
  overrides: Partial<Connection> = {},
): Connection => ({
  id: 'conn-t1',
  connector_key: 'google_drive',
  name: 'Google Drive',
  display_name: null,
  icon: 'drive',
  account_label: 'drive@operations.io',
  auth_kind: 'oauth',
  status: 'connected',
  server_url: null,
  last_error: null,
  created_at: null,
  updated_at: null,
  last_used_at: null,
  source_count: 1,
  tool_count: 0,
  owner: 'team',
  team_id: 't1',
  connected_by: { user_id: 'lena', label: 'lena@operations.io' },
  paused_for: null,
  allowed_actions: ACTIONS[role],
  can_pick: false,
  ...overrides,
});

const detailOf = (connection: Connection) => ({
  ...connection,
  sources:
    connection.source_count === 0
      ? []
      : [
          {
            id: 'src-1',
            name: 'Handbook',
            type: 'connector:file',
            last_sync: null,
            sync_frequency: 'weekly',
            sync_state: 'active',
          },
        ],
  tools: [],
});

describe('Connectors page in a team', () => {
  let container: HTMLDivElement;
  let root: Root;
  let store: ReturnType<typeof makeStore>;

  beforeEach(() => {
    Object.values(connectors).forEach((fn) => fn.mockReset());
    Object.values(customModels).forEach((fn) => fn.mockReset());
    launch.mockReset();
    connectors.getCatalog.mockResolvedValue({ success: true, connectors: [] });
    connectors.listConnections.mockResolvedValue({
      success: true,
      connections: [],
    });
    customModels.listCustomModels.mockResolvedValue([]);
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    setRequestWorkspace('personal', 0);
  });

  /** The team's lists answer with `connections` and the catalog. */
  const teamAnswers = (
    connections: Connection[],
    catalog: ConnectorDefinition[] = [DRIVE, S3, CUSTOM],
  ) => {
    connectors.getCatalog.mockImplementation(
      async (_token: unknown, options?: { owner?: string }) => ({
        success: true,
        connectors: options?.owner === 'team' ? catalog : [],
      }),
    );
    connectors.listConnections.mockImplementation(
      async (_token: unknown, options?: { owner?: string }) => ({
        success: true,
        connections: options?.owner === 'team' ? connections : [],
      }),
    );
    connectors.getConnection.mockImplementation(async (id: string) => {
      const row = connections.find((c) => c.id === id);
      return row
        ? { success: true, connection: detailOf(row) }
        : { success: false };
    });
  };

  const render = async (
    page: 'connectors' | 'models',
    role?: WorkspaceRole,
    me = 'ana',
  ) => {
    store = makeStore(role, me);
    setRequestWorkspace(role ? 't1' : 'personal', 0);
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter
            initialEntries={[
              page === 'connectors'
                ? '/settings/connectors'
                : '/settings/custom-models',
            ]}
          >
            {page === 'connectors' ? <Connectors /> : <CustomModels />}
          </MemoryRouter>
        </Provider>,
      );
    });
  };

  const text = () => document.body.textContent ?? '';
  const card = (key: string) =>
    container.querySelector<HTMLButtonElement>(
      `[data-testid="connector-card-${key}"]`,
    );
  const button = (label: string) =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button'),
    ).find((b) => b.textContent?.trim() === label);
  const openDrawer = async () => {
    await act(async () => card('google_drive')!.click());
  };
  const accountMenu = () =>
    document.body.querySelector<HTMLButtonElement>(
      '[aria-label="settings.connectors.detail.accountMenu"]',
    );
  const openMenu = async (label: string) => {
    const trigger = document.body.querySelector<HTMLButtonElement>(
      `[aria-label="${label}"]`,
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger.click();
    });
  };
  const menuLabels = () =>
    Array.from(
      document.body.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).map((el) => el.textContent);

  it("reads the team's list with owner=team and says the accounts are the team's, with no Personal-only notice", async () => {
    teamAnswers([teamDrive('viewer')]);
    await render('connectors', 'viewer');
    expect(connectors.listConnections).toHaveBeenCalledWith(expect.anything(), {
      owner: 'team',
      workspace: 't1',
    });
    expect(connectors.getCatalog).toHaveBeenCalledWith(expect.anything(), {
      owner: 'team',
      workspace: 't1',
    });
    expect(
      container.querySelector('[data-testid="personal-only-notice"]'),
    ).toBe(null);
    expect(container.querySelector('[data-slot="alert"]')).toBe(null);
    expect(text()).toContain('settings.connectors.team.notice');
    expect(card('google_drive')).not.toBe(null);
  });

  it('a Viewer sees only what the team connected: no catalog to connect, no custom connector', async () => {
    teamAnswers([teamDrive('viewer')]);
    await render('connectors', 'viewer');
    expect(card('google_drive')).not.toBe(null);
    expect(card('s3')).toBe(null);
    expect(button('settings.connectors.addCustom')).toBeUndefined();
  });

  it('an Editor gets no catalog to connect either', async () => {
    teamAnswers([teamDrive('editor')]);
    await render('connectors', 'editor');
    expect(card('s3')).toBe(null);
    expect(button('settings.connectors.addCustom')).toBeUndefined();
  });

  it('an Admin adds a custom server for the team', async () => {
    teamAnswers([teamDrive('admin')]);
    await render('connectors', 'admin');
    expect(button('settings.connectors.addCustom')).toBeDefined();
  });

  it('with nothing connected, a Viewer reads that an Admin can connect one', async () => {
    teamAnswers([], [S3]);
    await render('connectors', 'viewer');
    expect(card('s3')).toBe(null);
    expect(text()).toContain('settings.connectors.team.emptyMember');
  });

  it('counts neither a paused account nor an expired one as connected', async () => {
    teamAnswers(
      [
        teamDrive('viewer', { status: 'paused' }),
        teamDrive('viewer', { id: 'expired', status: 'reconnect_needed' }),
      ],
      [
        definition({
          state: 'paused',
          connection_count: 2,
          connected_count: 0,
        }),
      ],
    );
    await render('connectors', 'viewer');
    expect(card('google_drive')!.textContent).toContain(
      'settings.connectors.status.connectedOfTotal:0/2',
    );
  });

  it("a card names who connected the team's account", async () => {
    teamAnswers([teamDrive('viewer')]);
    await render('connectors', 'viewer');
    expect(card('google_drive')!.textContent).toContain(
      'settings.connectors.team.connectedBy(lena@operations.io)',
    );
  });

  it('a Viewer opens the account read-only: who connected it, why it is read-only, no account menu, no Sync now, no Sync more', async () => {
    teamAnswers([teamDrive('viewer')]);
    await render('connectors', 'viewer');
    await openDrawer();
    expect(text()).toContain(
      'settings.connectors.team.connectedBy(lena@operations.io)',
    );
    expect(text()).toContain('settings.connectors.team.adminOnly');
    expect(accountMenu()).toBe(null);
    expect(button('settings.connectors.detail.syncMore')).toBeUndefined();
    expect(button('settings.connectors.detail.connectAnother')).toBeUndefined();
    await openMenu('settings.connectors.detail.sourceMenu');
    expect(menuLabels()).not.toContain('settings.connectors.detail.syncNow');
    expect(menuLabels()).toContain('settings.connectors.openInKnowledge');
  });

  it.each(['viewer', 'editor'] as const)(
    'a %s inspects team actions without exposing credentials or parameter values',
    async (role) => {
      const team = teamDrive(role, { tool_count: 1 });
      teamAnswers([team]);
      connectors.getConnection.mockResolvedValue({
        success: true,
        connection: {
          ...detailOf(team),
          tools: [
            {
              id: 'tool-1',
              name: 'mcp_tool',
              display_name: 'Drive search',
              status: true,
              credential_mode: 'owner',
              actions: [
                {
                  name: 'find_file',
                  access: 'read',
                  permission: 'always',
                  description: 'Find a file by title.',
                  parameters: [
                    {
                      name: 'folder',
                      type: 'string',
                      fixed: true,
                      value: 'private-path',
                    },
                  ],
                },
              ],
            },
          ],
        },
      });
      await render('connectors', role);
      await openDrawer();
      const view = button('settings.connectors.permission.viewActions')!;
      await act(async () => view.click());
      expect(view.getAttribute('aria-expanded')).toBe('true');
      const panel = document.getElementById(
        view.getAttribute('aria-controls')!,
      )!;
      expect(panel.textContent).toContain('Find file');
      expect(panel.textContent).toContain('Find a file by title.');
      expect(document.body.innerHTML).not.toContain('private-path');
      expect(
        document.body.querySelector('[data-permission], [data-parameter]'),
      ).toBeNull();
      expect(button('settings.connectors.detail.refreshTools')).toBeUndefined();
    },
  );

  it('an Editor may Sync now but not manage the account', async () => {
    teamAnswers([teamDrive('editor')]);
    await render('connectors', 'editor');
    await openDrawer();
    expect(accountMenu()).toBe(null);
    await openMenu('settings.connectors.detail.sourceMenu');
    expect(menuLabels()).toContain('settings.connectors.detail.syncNow');
  });

  it('an Admin connects a catalog service for the team', async () => {
    teamAnswers([teamDrive('admin')]);
    await render('connectors', 'admin');
    expect(card('s3')).not.toBe(null);
    await act(async () => card('s3')!.click());
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({ key: 's3' }),
      expect.objectContaining({ owner: 'team' }),
    );
  });

  it("an Admin manages a teammate's account but can't browse it: account menu, no Sync more, a line naming who can", async () => {
    teamAnswers([teamDrive('admin')]);
    await render('connectors', 'admin');
    await openDrawer();
    expect(text()).not.toContain('settings.connectors.team.adminOnly');
    await openMenu('settings.connectors.detail.accountMenu');
    expect(menuLabels()).toEqual(
      expect.arrayContaining([
        'settings.connectors.detail.rename',
        'settings.connectors.detail.disconnect',
        'settings.connectors.detail.remove',
      ]),
    );
    expect(button('settings.connectors.detail.syncMore')).toBeUndefined();
    expect(text()).toContain(
      'settings.connectors.team.pickerOwnerOnly(lena@operations.io)',
    );
  });

  it('whoever connected it syncs more from it, for the team', async () => {
    teamAnswers([
      teamDrive('admin', {
        allowed_actions: ['view', 'sync', 'manage', 'pick'],
        can_pick: true,
      }),
    ]);
    await render('connectors', 'admin', 'lena');
    await openDrawer();
    expect(text()).toContain('settings.connectors.team.connectedByYou');
    await act(async () =>
      button('settings.connectors.detail.syncMore')!.click(),
    );
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({ key: 'google_drive' }),
      expect.objectContaining({
        mode: 'sync',
        connectionId: 'conn-t1',
        owner: 'team',
      }),
    );
  });

  describe('Knowledge before the first sync', () => {
    const empty = () =>
      document.body.querySelector('[data-slot="empty-state"]')?.textContent;
    const ownerHint =
      'settings.connectors.team.pickerOwnerOnly(lena@operations.io)';

    it('invites the person who can pick content and opens the selected team account', async () => {
      teamAnswers([teamDrive('admin', { source_count: 0, can_pick: true })]);
      await render('connectors', 'admin', 'lena');
      await openDrawer();
      expect(empty()).toContain('settings.connectors.detail.noSourcesHint');
      expect(text()).not.toContain(ownerHint);
      await act(async () => button('settings.connectors.syncContent')!.click());
      expect(launch).toHaveBeenCalledWith(
        expect.objectContaining({ key: 'google_drive' }),
        expect.objectContaining({
          mode: 'sync',
          owner: 'team',
          connectionId: 'conn-t1',
        }),
      );
    });

    it('tells another Admin who can pick once, in the empty state', async () => {
      teamAnswers([teamDrive('admin', { source_count: 0 })]);
      await render('connectors', 'admin');
      await openDrawer();
      expect(empty()).toContain(ownerHint);
      expect(text().split(ownerHint)).toHaveLength(2);
      expect(text()).not.toContain('settings.connectors.detail.noSourcesHint');
      expect(button('settings.connectors.syncContent')).toBeUndefined();
    });

    it.each([
      ['viewer', {}],
      ['editor', {}],
      ['admin', { connected_by: null }],
      [
        'admin',
        { connected_by: { user_id: 'ana', label: 'ana@operations.io' } },
      ],
      ['admin', { allowed_actions: undefined, can_pick: undefined }],
      ['admin', { status: 'paused' }],
      ['admin', { status: 'reconnect_needed', can_pick: true }],
    ] as const)(
      'leaves just the empty title for %s with %j',
      async (role, overrides) => {
        teamAnswers([teamDrive(role, { source_count: 0, ...overrides })]);
        await render('connectors', role);
        await openDrawer();
        expect(empty()).toBe('settings.connectors.detail.noSources');
        expect(text()).not.toContain(
          'settings.connectors.team.pickerOwnerOnly',
        );
        expect(button('settings.connectors.syncContent')).toBeUndefined();
      },
    );

    it('keeps owner guidance with pending and failed syncs only on their own account', async () => {
      const first = teamDrive('admin', {
        account_name: 'Team',
        source_count: 0,
      });
      const second = teamDrive('admin', {
        id: 'conn-t2',
        account_name: 'My drive',
        source_count: 0,
        connected_by: { user_id: 'ana', label: 'ana@operations.io' },
        can_pick: true,
      });
      teamAnswers([first, second]);
      await render('connectors', 'admin');
      await act(async () => {
        store.dispatch(
          syncStarted([
            {
              id: 'src-new',
              name: 'Contracts',
              connectionId: first.id,
              startedAt: new Date().toISOString(),
            },
          ]),
        );
      });
      await openDrawer();
      expect(empty()).toBeUndefined();
      expect(text()).toContain(ownerHint);
      expect(text()).toContain('settings.connectors.detail.indexing');
      await act(async () => button('My drive')!.click());
      expect(empty()).toContain('settings.connectors.detail.noSourcesHint');
      expect(text()).not.toContain(ownerHint);
      expect(text()).not.toContain('Contracts');
      await act(async () => {
        store.dispatch(
          sseEventReceived({
            id: 'ev-failed',
            type: 'source.ingest.failed',
            scope: { kind: 'source', id: 'src-new' },
            payload: {},
          }),
        );
      });
      expect(text()).not.toContain('settings.sources.ingestFailed');
      await act(async () => button('Team')!.click());
      expect(empty()).toBeUndefined();
      expect(text()).toContain('settings.sources.ingestFailed');
      expect(text()).toContain(ownerHint);
      expect(text()).not.toContain('settings.connectors.detail.noSourcesHint');
    });
  });

  it('a paused account says why; an Admin reconnects it for the team or disconnects it', async () => {
    const paused = teamDrive('admin', {
      status: 'paused',
      paused_for: { reason: 'payer_left', until: null, left_team: true },
    });
    teamAnswers([paused], [definition({ state: 'paused' })]);
    await render('connectors', 'admin');
    const pausedTag = card('google_drive')!.querySelector<HTMLElement>(
      '[data-status-level="warning"]',
    );
    expect(pausedTag?.textContent).toBe('settings.connectors.status.paused');
    // A hover hint inside the card button must not add another tab stop.
    expect(pausedTag?.hasAttribute('tabindex')).toBe(false);
    vi.useFakeTimers();
    try {
      await act(async () => {
        pausedTag!.dispatchEvent(
          new PointerEvent('pointermove', {
            bubbles: true,
            pointerType: 'mouse',
          }),
        );
        vi.advanceTimersByTime(500);
      });
      expect(
        document.querySelector('[data-slot="tooltip-content"]')?.textContent,
      ).toContain('settings.connectors.team.paused[');
    } finally {
      vi.useRealTimers();
    }
    await openDrawer();
    expect(text()).toContain('settings.connectors.team.paused[');
    expect(text()).toContain('settings.connectors.team.pausedHintAdmin');
    await openMenu('settings.connectors.detail.accountMenu');
    expect(menuLabels()).toContain('settings.connectors.detail.disconnect');
    const reconnect = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button'),
    ).filter(
      (b) => b.textContent?.trim() === 'settings.connectors.status.reconnect',
    );
    expect(reconnect.length).toBeGreaterThan(0);
    await act(async () => reconnect[0].click());
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({ key: 'google_drive' }),
      expect.objectContaining({
        mode: 'reconnect',
        connectionId: 'conn-t1',
        owner: 'team',
      }),
    );
  });

  it('a Viewer sees why it is paused, with no way to reconnect', async () => {
    const paused = teamDrive('viewer', {
      status: 'paused',
      paused_for: { reason: 'payer_left', until: null, left_team: true },
    });
    teamAnswers([paused], [definition({ state: 'paused' })]);
    await render('connectors', 'viewer');
    await openDrawer();
    expect(text()).toContain('settings.connectors.team.paused[');
    expect(text()).toContain('settings.connectors.team.pausedHintMember');
    expect(button('settings.connectors.status.reconnect')).toBeUndefined();
  });

  it('Connectors in Personal: the catalog as before, the caller’s own', async () => {
    await render('connectors');
    expect(connectors.getCatalog).toHaveBeenCalled();
    expect(connectors.listConnections).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ owner: 'team' }),
    );
    expect(text()).not.toContain('settings.connectors.team.notice');
  });

  const switchButton = () =>
    Array.from(container.querySelectorAll<HTMLButtonElement>('button')).find(
      (b) => b.textContent === 'settings.connectors.personalOnly.switch',
    );

  it("Custom models in a team: lists the team's models, with no Personal-only notice", async () => {
    await render('models', 'editor');
    expect(container.querySelector('[data-slot="alert"]')).toBe(null);
    expect(switchButton()).toBeUndefined();
    expect(customModels.listCustomModels).toHaveBeenCalledWith(
      expect.anything(),
      { owner: 'team', workspace: 't1' },
    );
    expect(text()).toContain('settings.customModels.team.notice');
  });

  it('Custom models in Personal: the list as before', async () => {
    await render('models');
    expect(switchButton()).toBeUndefined();
    expect(customModels.listCustomModels).toHaveBeenCalled();
  });
});
