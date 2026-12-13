import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) =>
      key === 'settings.connectors.custom.custom_mcp'
        ? 'Serveur MCP'
        : key === 'settings.connectors.custom.custom_openapi'
          ? 'OpenAPI / REST'
          : key,
  }),
}));

const api = vi.hoisted(() => ({
  getAvailableTools: vi.fn(),
  getFolders: vi.fn(),
  getCatalog: vi.fn(),
  listConnections: vi.fn(),
  createTool: vi.fn(),
  getUserTools: vi.fn(),
  createMemberTool: vi.fn(),
}));
const BUILT_INS = vi.hoisted(() => [
  {
    name: 'memory',
    displayName: 'Memory',
    description: 'Remembers',
    configRequirements: {},
    actions: [],
    group: 'built_in',
  },
  {
    name: 'brave',
    displayName: 'Brave',
    description: 'Searches',
    configRequirements: {
      token: { type: 'string', label: 'Token', required: true, secret: true },
    },
    actions: [],
    group: 'built_in',
  },
]);
vi.mock('../api/services/userService', () => ({
  default: {
    getAvailableTools: api.getAvailableTools,
    getFolders: api.getFolders,
    createTool: (...a: unknown[]) => api.createTool(...a),
    getUserTools: (...a: unknown[]) => api.getUserTools(...a),
  },
}));

vi.mock('../api/services/connectorsService', () => ({
  default: {
    getCatalog: api.getCatalog,
    listConnections: api.listConnections,
    createMemberTool: (...a: unknown[]) => api.createMemberTool(...a),
  },
}));

const launch = vi.hoisted(() => vi.fn());
const launcher = vi.hoisted(() => ({
  options: null as null | {
    onConnected?: (toolIds: string[]) => void;
    onNavigate?: (to: string) => void;
  },
}));
vi.mock('../connectors/useConnectorLauncher', () => ({
  default: (options: NonNullable<typeof launcher.options>) => {
    launcher.options = options;
    return { launch, modals: null };
  },
}));
// The pairing dialog, as a stub that pairs on demand.
const pairing = vi.hoisted(() => ({
  open: false,
  onPaired: null as null | ((deviceId: string, name: string) => void),
}));
vi.mock('../settings/PairDeviceModal', () => ({
  default: (props: {
    modalState: string;
    onPaired?: (deviceId: string, name: string) => void;
  }) => {
    pairing.open = props.modalState === 'ACTIVE';
    pairing.onPaired = props.onPaired ?? null;
    return null;
  },
}));

// The drawer is tested on its own; here only what it is opened with.
const drawerProps = vi.hoisted(() => vi.fn());
vi.mock('../connectors/ConnectionDrawer', () => ({
  default: (props: {
    connector: { key: string } | null;
    onClose: () => void;
    onToolsCreated?: (ids: string[]) => void;
  }) => {
    drawerProps(props);
    return props.connector ? (
      <div data-testid="drawer">{props.connector.key}</div>
    ) : null;
  },
}));

import connectorsReducer, {
  setConnectorsEnabled,
} from '../connectors/connectorsSlice';
import actionToastReducer from '../notifications/actionToastSlice';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import AddToolModal from './AddToolModal';
import { toolListInvalidated } from './useCreateTool';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const entry = (overrides: Record<string, unknown>) => ({
  description: '',
  category: 'dev',
  publisher: 'built_in',
  capabilities: ['read', 'write'],
  available: true,
  connection_count: 0,
  connected_count: 0,
  state: 'available',
  ...overrides,
});

const lastStore = vi.hoisted(() => ({
  current: null as null | {
    getState: () => unknown;
    dispatch: (action: { type: string; token: string | null }) => unknown;
  },
}));
type Team = { role: string; catalog: unknown[]; connections?: unknown[] };
const server = vi.hoisted(() => ({
  team: undefined as Team | undefined,
  catalog: [] as unknown[],
  connections: [] as unknown[],
  // Service tools `/api/available_tools` lists (a team's, with `member_only`).
  tools: [] as unknown[],
}));

describe('AddToolModal', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    launch.mockClear();
    api.getAvailableTools.mockReset().mockImplementation(async () => ({
      ok: true,
      json: async () => ({ data: [...BUILT_INS, ...server.tools] }),
    }));
    api.getCatalog
      .mockReset()
      .mockImplementation(
        async (_token: unknown, options?: { owner?: string }) => ({
          success: true,
          connectors:
            options?.owner === 'team' ? server.team?.catalog : server.catalog,
        }),
      );
    api.listConnections
      .mockReset()
      .mockImplementation(
        async (_token: unknown, options?: { owner?: string }) => ({
          success: true,
          connections:
            options?.owner === 'team'
              ? (server.team?.connections ?? [])
              : server.connections,
        }),
      );
    server.tools = [];
    server.connections = [];
    api.createMemberTool.mockReset();
    server.catalog = [
      entry({
        key: 'mcp:notion',
        name: 'Notion',
        icon: 'notion',
        publisher: 'preset',
      }),
      entry({
        key: 'telegram',
        name: 'Telegram',
        icon: 'tool_telegram',
        connection_count: 1,
        connected_count: 1,
        state: 'connected',
      }),
      entry({
        key: 'google_drive',
        name: 'Google Drive',
        icon: 'drive',
        capabilities: ['sync'],
      }),
      entry({
        key: 'custom_mcp',
        name: 'MCP server',
        icon: 'mcp',
        publisher: 'custom',
        state: 'custom',
      }),
      entry({
        key: 'custom_openapi',
        name: 'OpenAPI / REST',
        icon: 'api',
        publisher: 'custom',
        state: 'custom',
      }),
    ];
    drawerProps.mockClear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    setRequestWorkspace('personal', 0);
  });

  const render = async (
    props: Partial<React.ComponentProps<typeof AddToolModal>> = {},
    team?: Team,
    token: string | null = null,
    connectorsEnabled = true,
  ) => {
    server.team = team;
    setRequestWorkspace(team ? 't1' : 'personal', 0);
    const store = configureStore({
      reducer: {
        lastInvalidation: (state = '', action: { type: string }) =>
          toolListInvalidated.match(action) ? action.payload : state,
        connectors: connectorsReducer,
        actionToast: actionToastReducer,
        preference: (
          state = { token },
          action: { type: string; token: string | null },
        ) => (action.type === 'session' ? { token: action.token } : state),
        // A team workspace for the team cases; a switch is recorded.
        ...(team && {
          workspace: (
            state = {
              current: 't1',
              workspaces: [
                { id: 'personal', kind: 'personal', name: 'Personal' },
                { id: 't1', kind: 'team', name: 'Ops', role: team.role },
              ],
            },
            action: { type: string; payload?: { id: string } },
          ) =>
            action.type === 'workspace/switched'
              ? { ...state, current: action.payload!.id }
              : state,
        }),
      },
    } as Parameters<typeof configureStore>[0]);
    lastStore.current = store;
    store.dispatch(setConnectorsEnabled(connectorsEnabled));
    const setModalState = vi.fn();
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter initialEntries={['/settings/tools']}>
            <Routes>
              <Route
                path="/settings/tools"
                element={
                  <AddToolModal
                    message=""
                    modalState="ACTIVE"
                    setModalState={setModalState}
                    getUserTools={vi.fn()}
                    onToolsCreated={vi.fn()}
                    {...props}
                  />
                }
              />
              <Route path="/settings/connectors" element={<div>DRAWER</div>} />
            </Routes>
          </MemoryRouter>
        </Provider>,
      );
    });
    return setModalState;
  };

  const service = (key: string) =>
    document.body.querySelector<HTMLButtonElement>(
      `[data-testid="add-tool-service-${key}"]`,
    );

  const typeInto = (input: HTMLInputElement, text: string) => {
    Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!.call(input, text);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  };

  const search = () =>
    document.body.querySelector<HTMLInputElement>('input[type="search"]')!;
  const filter = async (value: string) =>
    act(async () => typeInto(search(), value));
  const titles = () =>
    Array.from(
      document.body.querySelectorAll('[data-slot="card-title"]'),
      (title) => title.textContent,
    );

  it('searches only visible names across groups and retains a labelled search and Browse all at zero matches', async () => {
    await render();
    expect(document.body.querySelectorAll('input[type="search"]')).toHaveLength(
      1,
    );
    expect(search().getAttribute('aria-label')).toBe(
      'settings.tools.searchPlaceholder',
    );
    const all = titles();
    await filter('  sErVeUr  ');
    expect(titles()).toEqual(['Serveur MCP']);
    expect(document.body.textContent).not.toContain(
      'settings.tools.groupService',
    );
    expect(document.body.textContent).not.toContain(
      'settings.tools.groupBuiltIn',
    );
    expect(document.body.textContent).toContain(
      'agents.form.toolsPopup.groupCustom',
    );
    await filter('remembers');
    expect(titles()).toHaveLength(0);
    expect(document.body.textContent).toContain('settings.tools.noToolsFound');
    expect(
      document.body.querySelector('a[href="/settings/connectors"]'),
    ).not.toBeNull();
    expect(search().value).toBe('remembers');
    await filter('   ');
    expect(titles()).toEqual(all);
    await filter('brav');
    expect(titles()).toEqual(['Brave']);
    await filter('');
    expect(titles()).toEqual(all);
  });

  it.each([
    ['serveur', 'custom_mcp'],
    ['rest', 'custom_openapi'],
  ])(
    'launches %s through its unfiltered custom definition',
    async (query, key) => {
      const onNavigate = vi.fn();
      const setModalState = await render({ onNavigate });
      await filter(query);
      expect(titles()).toHaveLength(1);
      await act(async () =>
        document.body
          .querySelector<HTMLButtonElement>(
            `[data-testid="add-tool-custom-${key}"]`,
          )!
          .click(),
      );
      expect(launch).toHaveBeenCalledWith(expect.objectContaining({ key }));
      expect(launcher.options!.onNavigate).toBe(onNavigate);
      expect(setModalState).toHaveBeenCalledWith('INACTIVE');
    },
  );

  it('clears the search on external dismissal and reopening', async () => {
    await render();
    await filter('mem');
    expect(titles()).toEqual(['Memory']);
    await render({ modalState: 'INACTIVE' });
    await render();
    expect(search().value).toBe('');
    expect(service('telegram')).not.toBeNull();
  });

  it('uses the complete catalog to find the parent of a filtered service', async () => {
    server.catalog.push(
      entry({
        key: 'atlassian',
        name: 'Jira',
        part_of: 'confluence',
        state: 'connected',
        connection_count: 1,
        connected_count: 1,
      }),
      entry({ key: 'confluence', name: 'Confluence', capabilities: ['sync'] }),
    );
    const setModalState = await render();
    await filter('jira');
    expect(titles()).toEqual(['Jira']);
    await act(async () => service('atlassian')!.click());
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
    expect(
      document.body.querySelector('[data-testid="drawer"]')!.textContent,
    ).toBe('confluence');
    expect(drawerProps.mock.calls.at(-1)![0].parts).toEqual([
      expect.objectContaining({ key: 'atlassian' }),
    ]);
  });

  it('keeps the query while retrying unavailable groups and waits for all lists before claiming no matches', async () => {
    api.getAvailableTools.mockRejectedValueOnce(new Error('offline'));
    api.listConnections.mockResolvedValueOnce({ success: false });
    await render();
    await filter('mem');
    expect(document.body.textContent).not.toContain(
      'settings.tools.noToolsFound',
    );
    expect(document.body.querySelectorAll('[role="alert"]')).toHaveLength(2);
    await act(async () => retry().click());
    expect(search().value).toBe('mem');
    expect(document.body.textContent).not.toContain(
      'settings.tools.noToolsFound',
    );
    await act(async () => retry().click());
    expect(search().value).toBe('mem');
    expect(titles()).toEqual(['Memory']);
  });

  it('does not announce no matches while the service catalog is loading', async () => {
    let finish!: (value: unknown) => void;
    api.getCatalog.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    await render();
    await filter('telegram');
    expect(document.body.textContent).not.toContain(
      'settings.tools.noToolsFound',
    );
    await act(async () =>
      finish({ success: true, connectors: server.catalog }),
    );
    expect(titles()).toEqual(['Telegram']);
  });

  const retry = () =>
    document.body.querySelector<HTMLButtonElement>('[role="alert"] button')!;

  it('keeps valid built-ins when another tool has broken metadata', async () => {
    server.tools = [
      null,
      { ...BUILT_INS[0], name: 'bad-config', configRequirements: null },
      { ...BUILT_INS[0], name: 'bad-field', configRequirements: { key: null } },
      {
        ...BUILT_INS[0],
        name: 'bad-label',
        configRequirements: { key: { type: 'string', label: { text: 'Key' } } },
      },
      {
        ...BUILT_INS[0],
        name: 'no-label',
        displayName: 'No label',
        configRequirements: { key: { type: 'string' } },
      },
      { ...BUILT_INS[0], name: 'bad-actions', actions: null },
    ];
    await render();
    expect(titles().filter((title) => title === 'Memory')).toHaveLength(1);
    expect(titles()).toContain('No label');
    expect(titles()).toContain('Brave');
    expect(document.body.querySelector('[role="alert"]')).toBeNull();
    await filter('unknown');
    expect(document.body.textContent).toContain('settings.tools.noToolsFound');
  });

  it.each([false, true])(
    'skips disabled connectors and still searches built-ins (team %s)',
    async (inTeam) => {
      const team = inTeam
        ? { role: 'admin', catalog: server.catalog }
        : undefined;
      api.getCatalog.mockRejectedValue(new Error('no connector endpoints'));
      api.getAvailableTools.mockRejectedValueOnce(new Error('temporary'));
      await render({}, team, null, false);
      expect(api.getCatalog).not.toHaveBeenCalled();
      expect(api.listConnections).not.toHaveBeenCalled();
      expect(
        document.body.querySelector('a[href="/settings/connectors"]'),
      ).toBeNull();
      expect(document.body.querySelectorAll('[role="alert"]')).toHaveLength(1);
      await act(async () => retry().click());
      expect(titles()).toEqual(['Memory', 'Brave']);
      await filter('telegram');
      expect(document.body.textContent).toContain(
        'settings.tools.noToolsFound',
      );
      expect(document.body.querySelector('[role="alert"]')).toBeNull();
      expect(api.getCatalog).not.toHaveBeenCalled();
    },
  );

  it.each(['http', 'missing', 'malformed', 'rejected'])(
    'lets the built-in list recover from a %s response while services remain usable',
    async (failure) => {
      if (failure === 'rejected')
        api.getAvailableTools.mockRejectedValueOnce(new Error('offline'));
      else
        api.getAvailableTools.mockResolvedValueOnce({
          ok: failure !== 'http',
          json: async () => ({
            data:
              failure === 'missing'
                ? undefined
                : failure === 'malformed'
                  ? [null]
                  : BUILT_INS,
          }),
        });
      await render();
      expect(service('telegram')).not.toBeNull();
      expect(document.body.textContent).not.toContain('Memory');
      expect(document.body.textContent).toContain(
        'settings.tools.availableLoadFailed',
      );
      await act(async () => retry().click());
      expect(document.body.textContent).toContain('Memory');
      expect(document.body.querySelector('[role="alert"]')).toBeNull();
      expect(api.getCatalog).toHaveBeenCalledTimes(1);
    },
  );

  it('accepts a successful empty built-in list', async () => {
    api.getAvailableTools.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ data: [] }),
    });
    await render();
    expect(service('telegram')).not.toBeNull();
    expect(document.body.textContent).not.toContain(
      'settings.tools.groupBuiltIn',
    );
    expect(document.body.querySelector('[role="alert"]')).toBeNull();
  });

  it.each(['refused', 'malformed'])(
    'retries a %s connector list without reloading available tools',
    async (failure) => {
      api.listConnections.mockResolvedValueOnce(
        failure === 'refused'
          ? { success: false }
          : { success: true, connections: 'unexpected' },
      );
      await render();
      expect(document.body.textContent).toContain('Memory');
      expect(document.body.textContent).toContain(
        'settings.connectors.loadFailed',
      );
      expect(service('telegram')).toBeNull();
      await act(async () => retry().click());
      expect(service('telegram')).not.toBeNull();
      expect(api.getAvailableTools).toHaveBeenCalledTimes(1);
      expect(document.body.querySelector('[role="alert"]')).toBeNull();
    },
  );

  it.each(['close', 'switch'])(
    'ignores a late built-in list after %s',
    async (change) => {
      let finish!: (value: unknown) => void;
      api.getAvailableTools.mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      await render();
      if (change === 'close') await render({ modalState: 'INACTIVE' });
      await render(
        {},
        change === 'switch' ? { role: 'editor', catalog: [] } : undefined,
      );
      expect(document.body.textContent).toContain('Memory');
      await act(async () =>
        finish({ ok: true, json: async () => ({ data: [] }) }),
      );
      expect(document.body.textContent).toContain('Memory');
    },
  );

  it('lists services, presets included, before built-in tools', async () => {
    await render();
    const text = document.body.textContent ?? '';
    const services = text.indexOf('settings.tools.groupService');
    expect(services).toBeGreaterThan(-1);
    expect(services).toBeLessThan(text.indexOf('settings.tools.groupBuiltIn'));
    expect(service('mcp:notion')).not.toBeNull();
    // Sync-only and custom connectors are not tools here.
    expect(service('google_drive')).toBeNull();
    expect(service('custom_mcp')).toBeNull();
  });

  it('connects a service that is not connected yet', async () => {
    await render();
    await act(async () => service('mcp:notion')!.click());
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({ key: 'mcp:notion' }),
    );
  });

  it('opens a connected service to manage its tools over the Tools page', async () => {
    const setModalState = await render();
    await act(async () => service('telegram')!.click());
    expect(launch).not.toHaveBeenCalled();
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
    expect(document.body.textContent).not.toContain('DRAWER');
    expect(
      document.body.querySelector('[data-testid="drawer"]')?.textContent,
    ).toBe('telegram');
  });

  it('draws a service as one tile: state first, the account in the footer', async () => {
    await render();
    const connected = service('telegram')!;
    const badges = Array.from(
      connected.querySelectorAll<HTMLElement>('[data-slot="badge"]'),
    );
    expect(badges[0].textContent).toBe('settings.connectors.status.connected');
    expect(badges[0].dataset.statusLevel).toBe('success');
    expect(connected.dataset.variant).toBe('outline');
    expect(connected.className).not.toMatch(/\bh-44\b/);
    const available = service('mcp:notion')!;
    // Available: no state pill and no account; the meta line says only
    // what the service can do.
    expect(available.querySelector('[data-slot="badge"]')).toBeNull();
    expect(
      available.querySelector('[data-slot="card-footer"]')!.textContent,
    ).not.toContain('settings.connectors.status');
  });

  it('lists the custom kinds last and launches them in place', async () => {
    await render();
    const text = document.body.textContent ?? '';
    expect(text.indexOf('agents.form.toolsPopup.groupCustom')).toBeGreaterThan(
      text.indexOf('settings.tools.groupBuiltIn'),
    );
    const custom = (key: string) =>
      document.body.querySelector<HTMLButtonElement>(
        `[data-testid="add-tool-custom-${key}"]`,
      )!;
    expect(custom('custom_openapi')).not.toBeNull();
    // Nothing to be connected: no state, no cue.
    expect(
      custom('custom_mcp').querySelector('[data-slot="badge"]'),
    ).toBeNull();
    await act(async () => custom('custom_mcp').click());
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({ key: 'custom_mcp' }),
    );
  });

  it('has no footer, the X closes it, and the Browse all link ends the body', async () => {
    await render();
    const dialog = document.body.querySelector('[role="dialog"]')!;
    const buttons = Array.from(dialog.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    expect(buttons).not.toContain('settings.connectors.addCustom');
    // A picker: its tiles do the work, so no lone Cancel under them.
    expect(buttons).not.toContain('cancel');
    expect(dialog.querySelector('[data-slot="modal-footer"]')).toBeNull();
    expect(dialog.querySelector('button[aria-label="close"]')).not.toBeNull();
    const link = Array.from(dialog.querySelectorAll('a')).find(
      (a) => a.textContent === 'settings.connectors.browseAll',
    )!;
    expect(link.getAttribute('href')).toBe('/settings/connectors');
    // A trailing link icon: 12px from Button's link size, not its own class.
    expect(link.className).toContain("[&_svg:not([class*='size-'])]:size-3");
    expect(link.querySelector('svg')!.getAttribute('class')).not.toContain(
      'size-',
    );
    expect(dialog.textContent).not.toContain('settings.tools.browseConnectors');
  });

  it('keeps tool names as typed', async () => {
    await render();
    const titles = Array.from(
      document.body.querySelectorAll('[data-slot="card-title"]'),
    );
    expect(titles.length).toBeGreaterThan(0);
    for (const title of titles)
      expect(title.className).not.toContain('capitalize');
  });

  describe('the tools it made, for a builder', () => {
    const ok = (body: unknown) => ({
      ok: true,
      status: 200,
      json: async () => body,
    });
    const tile = (title: string) =>
      Array.from(
        document.body.querySelectorAll<HTMLElement>('[data-slot="card"]'),
      ).find((card) => card.textContent?.includes(title))!;

    // Web Crypto can finish on another tick, outside React's act queue.
    const retryCreate = async (button: HTMLElement) => {
      const digest = vi.spyOn(globalThis.crypto.subtle, 'digest');
      try {
        await act(async () => {
          button.click();
          await Promise.all(digest.mock.results.map((result) => result.value));
        });
      } finally {
        digest.mockRestore();
      }
    };

    beforeEach(() => {
      api.createTool.mockReset().mockResolvedValue(ok({ id: 'tool-new' }));
      api.getUserTools.mockReset().mockResolvedValue(
        ok({
          tools: [],
          created_tool_id: null,
        }),
      );
    });

    it('reports a built-in made with no setup', async () => {
      const onToolsCreated = vi.fn();
      const getUserTools = vi.fn();
      await render({ onToolsCreated, getUserTools });
      await act(async () => tile('Memory').click());
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-new']);
      // The builder reloads to put it on; no second reload.
      expect(getUserTools).not.toHaveBeenCalled();
    });

    it('reports a built-in made after its setup', async () => {
      const onToolsCreated = vi.fn();
      await render({ onToolsCreated });
      await act(async () => tile('Brave').click());
      const field = document.body.querySelector<HTMLInputElement>(
        '[role="dialog"] input[placeholder=""]',
      )!;
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!;
      await act(async () => {
        setter.call(field, 'secret');
        field.dispatchEvent(new Event('input', { bubbles: true }));
      });
      const add = Array.from(
        document.body.querySelectorAll<HTMLButtonElement>('button'),
      ).find((b) => b.textContent === 'modals.configTool.addButton')!;
      await act(async () => add.click());
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-new']);
    });

    const deferCreate = () => {
      let resolve!: (response: unknown) => void;
      api.createTool.mockReturnValueOnce(
        new Promise((finish) => {
          resolve = finish;
        }),
      );
      return (body: unknown) => act(async () => resolve(ok(body)));
    };

    it.each(['success', 'failure'])(
      'announces quick add progress and keeps search and other tools usable until %s',
      async (outcome) => {
        const finish = deferCreate();
        await render();
        await act(async () => tile('Memory').click());
        const status = () =>
          document.body.querySelector(
            '[data-slot="modal-header"] [role="status"]',
          );
        expect(status()?.textContent).toBe('settings.tools.adding');
        expect(status()?.closest('[inert]')).toBeNull();
        expect(search().closest('[inert]')).toBeNull();
        expect(tile('Memory').hasAttribute('disabled')).toBe(true);
        expect(tile('Brave').hasAttribute('disabled')).toBe(false);
        await filter('brav');
        expect(titles()).toEqual(['Brave']);
        await finish(outcome === 'success' ? { id: 'tool-new' } : {});
        expect(status()).toBeNull();
        expect(search().closest('[inert]')).toBeNull();
      },
    );

    const tokenFor = (sub: string, version = 1) =>
      `header.${btoa(JSON.stringify({ sub, version }))}.signature`;

    it('keeps a password on renewal and discards all configuration on sign-out before the next account', async () => {
      const input = (selector: string) =>
        document.body.querySelector<HTMLInputElement>(selector)!;
      const secret = () => input('input[type="password"]');
      const title = () => input('input[placeholder="Brave"]');
      const add = () =>
        Array.from(document.body.querySelectorAll('button')).find(
          (b) => b.textContent === 'modals.configTool.addButton',
        )!;
      await render({}, undefined, tokenFor('a'));
      await act(async () => tile('Brave').click());
      await act(async () => {
        typeInto(title(), 'Private');
        typeInto(secret(), 'a-secret');
      });
      await render({}, undefined, tokenFor('a', 2));
      expect(title().value).toBe('Private');
      expect(secret().value).toBe('a-secret');
      const finish = deferCreate();
      await act(async () => add().click());
      expect(api.createTool.mock.calls[0][1]).toBe(tokenFor('a', 2));
      await render({}, undefined, null);
      expect(secret()).toBeNull();
      await render({}, undefined, tokenFor('b'));
      await act(async () => tile('Brave').click());
      expect(title().value).toBe('');
      expect(secret().value).toBe('');
      await act(async () => typeInto(secret(), 'b-secret'));
      await act(async () => add().click());
      expect(api.createTool.mock.calls[1][0]).toMatchObject({
        customName: '',
        config: { token: 'b-secret' },
      });
      expect(api.createTool.mock.calls[1][1]).toBe(tokenFor('b'));
      await finish({ id: 'stale' });
    });

    it('never retries a POST until the list can reconcile it, including on an older backend', async () => {
      api.createTool.mockResolvedValueOnce(ok({}));
      api.getUserTools
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce(
          ok({ tools: [{ id: 'older', name: 'memory' }] }),
        );
      const onToolsCreated = vi.fn();
      await render({ onToolsCreated });
      await act(async () => tile('Memory').click());
      expect(document.body.textContent).toContain(
        'settings.tools.addUnconfirmed',
      );
      await act(async () => tile('Memory').click());
      expect(api.getUserTools).toHaveBeenCalledTimes(2);
      expect(onToolsCreated).not.toHaveBeenCalled();
      expect(api.createTool).toHaveBeenCalledTimes(1);
    });

    it.each(['renewal', 'sign-out'])(
      'checks the live account after navigation and %s',
      async (change) => {
        const finish = deferCreate();
        await render({}, undefined, tokenFor('a'));
        const store = lastStore.current!;
        await act(async () => tile('Memory').click());
        await act(async () => root.render(null));
        const renewed = tokenFor('a', 2);
        store.dispatch({
          type: 'session',
          token: change === 'renewal' ? renewed : null,
        });
        await finish({});
        if (change === 'renewal') {
          expect(api.getUserTools).toHaveBeenCalledExactlyOnceWith(
            renewed,
            expect.anything(),
          );
          expect(store.getState()).toMatchObject({
            actionToast: { current: { variant: 'destructive' } },
          });
        } else {
          expect(api.getUserTools).not.toHaveBeenCalled();
          expect(store.getState()).toMatchObject({
            actionToast: { current: null },
          });
        }
      },
    );

    describe.each(['Memory', 'Brave'])('creation of %s', (name) => {
      const configured = name === 'Brave';
      const submit = () =>
        configured
          ? Array.from(document.body.querySelectorAll('button')).find(
              (b) => b.textContent === 'modals.configTool.addButton',
            )!
          : tile(name);
      const openForm = async () => {
        if (!configured) return;
        await act(async () => tile(name).click());
        await act(async () =>
          typeInto(
            document.body.querySelector<HTMLInputElement>(
              'input[placeholder=""]',
            )!,
            'credential',
          ),
        );
      };

      const dismiss = async () => {
        await act(async () => {
          document.dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
          );
        });
        await render({ modalState: 'INACTIVE' });
      };

      it('keeps the original request through a same-user token refresh', async () => {
        const finish = deferCreate();
        const onToolsCreated = vi.fn();
        await render({ onToolsCreated }, undefined, tokenFor('reader'));
        await openForm();
        await act(async () => submit().click());
        await render({ onToolsCreated }, undefined, tokenFor('reader', 2));
        await act(async () => submit().click());
        expect(api.createTool).toHaveBeenCalledTimes(1);
        await finish({ id: 'renewed' });
        expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['renewed']);
      });

      it('delivers once to the original opener without closing a reopened dialog', async () => {
        const finish = deferCreate();
        const onToolsCreated = vi.fn();
        const setModalState = await render({ onToolsCreated });
        await openForm();
        await act(async () => submit().click());
        setModalState.mockClear();
        await dismiss();
        if (!configured) expect(setModalState).toHaveBeenCalledWith('INACTIVE');
        setModalState.mockClear();
        const nextCreated = vi.fn();
        const closeNext = await render({ onToolsCreated: nextCreated });
        await act(async () => tile(name).click());
        expect(api.createTool).toHaveBeenCalledTimes(1);
        await finish({ id: 'original' });
        expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['original']);
        expect(setModalState).not.toHaveBeenCalled();
        expect(closeNext).not.toHaveBeenCalled();
        expect(nextCreated).not.toHaveBeenCalled();
        await openForm();
        await act(async () => submit().click());
        expect(nextCreated).toHaveBeenCalledExactlyOnceWith(['tool-new']);
      });

      it.each(['success', 'failure'])(
        'handles a late %s after Escape without changing the new picker',
        async (outcome) => {
          const onToolsCreated = vi.fn();
          const onBuiltInCreated = vi.fn();
          const finish = deferCreate();
          await render({ onToolsCreated, onBuiltInCreated });
          await openForm();
          const original = lastStore.current!;
          await act(async () => submit().click());
          await dismiss();
          await render({ onToolsCreated, onBuiltInCreated });
          await finish(outcome === 'success' ? { id: 'background' } : {});
          if (outcome === 'success') {
            expect(onBuiltInCreated).toHaveBeenCalledExactlyOnceWith(
              'background',
              true,
            );
          } else {
            expect(onBuiltInCreated).not.toHaveBeenCalled();
            expect(original.getState()).toMatchObject({
              actionToast: { current: { variant: 'destructive' } },
            });
          }
          expect(onToolsCreated).not.toHaveBeenCalled();
          expect(document.body.querySelector('[role=alert]')).toBeNull();
        },
      );

      it('keeps a touch close button and files in the original folder even if the page unmounts', async () => {
        api.getFolders.mockReset().mockResolvedValue(ok({ folders: [] }));
        const finish = deferCreate();
        const onToolsCreated = vi.fn();
        const close = await render({ onToolsCreated, folderId: 'original' });
        await openForm();
        close.mockClear();
        await act(async () => submit().click());
        expect(api.createTool.mock.calls[0][0]).toMatchObject({
          folder_id: 'original',
        });
        const button = configured
          ? Array.from(document.body.querySelectorAll('button')).find(
              (b) => b.textContent === 'modals.configTool.closeButton',
            )
          : document.body.querySelector<HTMLButtonElement>(
              'button[aria-label="close"]',
            );
        expect(button?.disabled).toBe(false);
        await act(async () => button!.click());
        if (configured)
          expect(
            document.body.querySelector('input[type="password"]'),
          ).toBeNull();
        else expect(close).toHaveBeenCalledWith('INACTIVE');
        await act(async () => root.render(null));
        await finish({ id: 'filed' });
        expect(api.getFolders).toHaveBeenCalledExactlyOnceWith(null);
        expect(lastStore.current!.getState()).toMatchObject({
          lastInvalidation: 'personal',
        });
        expect(onToolsCreated).not.toHaveBeenCalled();
        expect(api.createTool).toHaveBeenCalledTimes(1);
      });

      it.each(['truncated', 'timeout'])(
        'reconciles a committed %s POST by key without inserting twice',
        async (failure) => {
          const onToolsCreated = vi.fn();
          const token = tokenFor('a');
          await render({ onToolsCreated }, undefined, token);
          await openForm();
          api.createTool.mockImplementationOnce(async () =>
            failure === 'timeout'
              ? new Promise(() => {})
              : {
                  ok: true,
                  status: 201,
                  json: async () => {
                    throw new Error('truncated');
                  },
                },
          );
          api.getUserTools.mockResolvedValueOnce(
            ok({
              tools: [
                { name: name.toLowerCase(), id: 'old' },
                { name: name.toLowerCase(), id: 'mine' },
              ],
              created_tool_id: 'mine',
            }),
          );
          vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
          try {
            await act(async () => submit().click());
            await act(async () => vi.advanceTimersByTimeAsync(30_000));
            expect(api.createTool).toHaveBeenCalledTimes(1);
            const key = api.createTool.mock.calls[0][2].idempotencyKey;
            expect(key).toBeTruthy();
            expect(api.getUserTools).toHaveBeenCalledExactlyOnceWith(
              token,
              expect.objectContaining({ idempotencyKey: key }),
            );
            expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['mine']);
          } finally {
            vi.useRealTimers();
          }
        },
      );

      it.each([
        ['switching users', tokenFor('reader'), tokenFor('other')],
        ['signing out', tokenFor('reader'), null],
        ['changing opaque tokens', 'first', 'second'],
        ['changing empty subjects', tokenFor(''), tokenFor('', 2)],
        ['changing token kind', tokenFor('reader'), 'reader'],
      ])('ignores a response after %s', async (_change, from, to) => {
        const finish = deferCreate();
        const onToolsCreated = vi.fn();
        await render({ onToolsCreated }, undefined, from);
        await openForm();
        await act(async () => submit().click());
        await render({ onToolsCreated }, undefined, to);
        await finish({ id: 'stale' });
        expect(onToolsCreated).not.toHaveBeenCalled();
      });

      it.each(['refused', 'http', 'missing id', 'blank id', 'rejected'])(
        'retains the input after %s and reports one id on retry',
        async (failure) => {
          const onToolsCreated = vi.fn();
          const getUserTools = vi.fn();
          const setModalState = await render({ onToolsCreated, getUserTools });
          await filter(name.toLowerCase());
          const title = () =>
            document.body.querySelector<HTMLInputElement>(
              '[placeholder="Brave"]',
            )!;
          if (configured) {
            await act(async () => tile(name).click());
            await act(async () => {
              typeInto(title(), 'My search');
              typeInto(
                document.body.querySelector<HTMLInputElement>(
                  'input[placeholder=""]',
                )!,
                'credential',
              );
            });
          }
          setModalState.mockClear();
          let reply!: (result: unknown) => void;
          let reject!: (error: Error) => void;
          api.createTool.mockReturnValueOnce(
            new Promise((resolve, fail) => {
              reply = resolve;
              reject = fail;
            }),
          );
          const first = submit();
          await act(async () => {
            first.click();
            first.click();
          });
          expect(api.createTool).toHaveBeenCalledTimes(1);
          await act(async () => {
            if (failure === 'rejected') reject(new Error('offline'));
            else if (failure === 'http' || failure === 'refused')
              reply({
                ...ok({ id: 'invalid' }),
                ok: false,
                status: failure === 'refused' ? 400 : 500,
              });
            else reply(ok(failure === 'missing id' ? {} : { id: '  ' }));
          });
          expect(onToolsCreated).not.toHaveBeenCalled();
          expect(getUserTools).not.toHaveBeenCalled();
          expect(setModalState).not.toHaveBeenCalled();
          expect(
            document.body.querySelector('[role="alert"]')?.textContent,
          ).toContain(
            failure === 'refused'
              ? 'settings.tools.team.addFailed'
              : 'settings.tools.addUnconfirmed',
          );
          expect(api.getUserTools).toHaveBeenCalledTimes(
            failure === 'refused' ? 0 : 1,
          );
          if (configured) expect(title().value).toBe('My search');
          else expect(search().value).toBe('memory');
          await retryCreate(submit());
          expect(api.createTool).toHaveBeenCalledTimes(2);
          if (failure !== 'refused') {
            expect(api.createTool.mock.calls[1][2].idempotencyKey).toBe(
              api.createTool.mock.calls[0][2].idempotencyKey,
            );
          }
          if (configured) {
            expect(api.createTool.mock.calls[1][0]).toMatchObject({
              customName: 'My search',
              config: { token: 'credential' },
            });
            expect(title()).toBeNull();
          } else expect(setModalState).toHaveBeenCalledWith('INACTIVE');
          expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['tool-new']);
        },
      );
    });

    it.each(['unchanged', 'name', 'credential'])(
      'reconciles a configured tool after a lost response and %s input',
      async (change) => {
        const onToolsCreated = vi.fn();
        const getUserTools = vi.fn();
        await render({ onToolsCreated, getUserTools });
        api.createTool.mockRejectedValueOnce(new Error('lost reply'));
        api.getUserTools
          .mockRejectedValueOnce(new Error('offline'))
          .mockResolvedValueOnce(
            ok({ tools: [{ id: 'earlier' }], created_tool_id: 'earlier' }),
          );
        await act(async () => tile('Brave').click());
        const title = () =>
          document.body.querySelector<HTMLInputElement>(
            '[placeholder="Brave"]',
          )!;
        const secret = () =>
          document.body.querySelector<HTMLInputElement>(
            'input[type=password]',
          )!;
        const add = () =>
          Array.from(document.body.querySelectorAll('button')).find(
            (b) => b.textContent === 'modals.configTool.addButton',
          )!;
        await act(async () => {
          typeInto(title(), 'First');
          typeInto(secret(), 'original');
        });
        await act(async () => add().click());
        await act(async () => {
          if (change === 'name') typeInto(title(), 'Second');
          if (change === 'credential') typeInto(secret(), 'replacement');
        });
        await retryCreate(add());
        expect(api.createTool).toHaveBeenCalledTimes(1);
        if (change === 'unchanged') {
          expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['earlier']);
          expect(title()).toBeNull();
          return;
        }
        expect(onToolsCreated).not.toHaveBeenCalled();
        expect(getUserTools).toHaveBeenCalledTimes(1);
        expect(document.body.textContent).toContain(
          'settings.tools.addEarlier',
        );
        expect(title().value).toBe(change === 'name' ? 'Second' : 'First');
        expect(secret().value).toBe(
          change === 'credential' ? 'replacement' : 'original',
        );
        await act(async () => add().click());
        expect(api.createTool.mock.calls[1][2].idempotencyKey).not.toBe(
          api.createTool.mock.calls[0][2].idempotencyKey,
        );
        expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['tool-new']);
      },
    );

    it('reloads with the renewed token when a receipt arrives after an edit', async () => {
      const reload = vi.fn();
      const onToolsCreated = vi.fn();
      const renderWithToken = (token: string) =>
        render(
          { getUserTools: () => reload(token), onToolsCreated },
          undefined,
          token,
        );
      const receipt = Promise.withResolvers<unknown>();
      api.createTool.mockRejectedValueOnce(new Error('lost reply'));
      api.getUserTools
        .mockRejectedValueOnce(new Error('offline'))
        .mockReturnValueOnce(receipt.promise);
      await renderWithToken(tokenFor('a'));
      await act(async () => tile('Brave').click());
      const secret = () =>
        document.body.querySelector<HTMLInputElement>('input[type=password]')!;
      const add = () =>
        Array.from(document.body.querySelectorAll('button')).find(
          (b) => b.textContent === 'modals.configTool.addButton',
        )!;
      await act(async () => typeInto(secret(), 'original'));
      await act(async () => add().click());
      await act(async () => typeInto(secret(), 'replacement'));
      await retryCreate(add());
      expect(api.getUserTools).toHaveBeenCalledTimes(2);

      const renewed = tokenFor('a', 2);
      await renderWithToken(renewed);
      await act(async () =>
        receipt.resolve(
          ok({ tools: [{ id: 'earlier' }], created_tool_id: 'earlier' }),
        ),
      );
      expect(reload).toHaveBeenCalledExactlyOnceWith(renewed);
      expect(onToolsCreated).not.toHaveBeenCalled();
      expect(api.createTool).toHaveBeenCalledTimes(1);
      expect(secret().value).toBe('replacement');
    });

    it.each(['earlier', null])(
      'keeps a new destination separate when the first folder has receipt %s',
      async (receipt) => {
        const onBuiltInCreated = vi.fn();
        api.getFolders.mockReset().mockResolvedValue(ok({ folders: [] }));
        await render({ folderId: 'original', onBuiltInCreated });
        api.createTool.mockRejectedValueOnce(new Error('lost reply'));
        api.getUserTools
          .mockRejectedValueOnce(new Error('offline'))
          .mockResolvedValueOnce(
            ok({ tools: [{ id: 'earlier' }], created_tool_id: receipt }),
          );
        await act(async () => tile('Memory').click());
        await render({ modalState: 'INACTIVE', folderId: 'original' });
        const close = await render({ folderId: null, onBuiltInCreated });
        await retryCreate(tile('Memory'));
        expect(close).not.toHaveBeenCalled();
        expect(onBuiltInCreated).not.toHaveBeenCalled();
        expect(api.createTool).toHaveBeenCalledTimes(1);
        if (receipt) {
          expect(api.getFolders).toHaveBeenCalledTimes(1);
          expect(document.body.textContent).toContain(
            'settings.tools.addEarlier',
          );
        } else {
          expect(document.body.textContent).toContain(
            'settings.tools.addChecked',
          );
          await act(async () => retry().click());
        }
        await act(async () => tile('Memory').click());
        expect(api.createTool.mock.calls[1][0]).not.toHaveProperty('folder_id');
        expect(api.createTool.mock.calls[1][2].idempotencyKey).not.toBe(
          api.createTool.mock.calls[0][2].idempotencyKey,
        );
        expect(onBuiltInCreated).toHaveBeenCalledExactlyOnceWith(
          'tool-new',
          false,
        );
      },
    );

    it('stops retrying after the original receipt window even if a later retry failed', async () => {
      const onToolsCreated = vi.fn();
      await render({ onToolsCreated });
      api.createTool
        .mockRejectedValueOnce(new Error('offline'))
        .mockRejectedValueOnce(new Error('lost reply'));
      api.getUserTools
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce(ok({ tools: [], created_tool_id: null }))
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce(
          ok({
            tools: [{ id: 'earlier', name: 'memory' }],
            created_tool_id: null,
          }),
        );
      vi.useFakeTimers({ toFake: ['Date'] });
      try {
        const start = Date.now();
        const hour = 60 * 60 * 1000;
        const submit = () => retryCreate(tile('Memory'));
        await submit();
        vi.setSystemTime(start + 4 * hour);
        await submit();
        expect(api.createTool).toHaveBeenCalledTimes(2);
        const key = api.createTool.mock.calls[0][2].idempotencyKey;
        expect(api.createTool.mock.calls[1][2].idempotencyKey).toBe(key);
        vi.setSystemTime(start + 25 * hour);
        await submit();
        expect(api.createTool).toHaveBeenCalledTimes(2);
        expect(onToolsCreated).not.toHaveBeenCalled();
        expect(document.body.textContent).toContain(
          'settings.tools.addChecked',
        );
        await act(async () => retry().click());
        expect(api.createTool).toHaveBeenCalledTimes(2);
        await submit();
        expect(api.createTool.mock.calls[2][2].idempotencyKey).not.toBe(key);
        expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['tool-new']);
      } finally {
        vi.useRealTimers();
      }
    });

    it('does not deliver a late id to another workspace', async () => {
      const onToolsCreated = vi.fn();
      let reply!: (result: unknown) => void;
      api.createTool.mockReturnValueOnce(
        new Promise((resolve) => {
          reply = resolve;
        }),
      );
      await render({ onToolsCreated });
      await act(async () => tile('Memory').click());
      await render({ onToolsCreated }, { role: 'editor', catalog: [] });
      await act(async () => reply(ok({ id: 'stale' })));
      expect(onToolsCreated).not.toHaveBeenCalled();
      await act(async () => tile('Memory').click());
      expect(onToolsCreated).toHaveBeenCalledExactlyOnceWith(['tool-new']);
    });

    it('reports the tools a connect set up', async () => {
      const onToolsCreated = vi.fn();
      await render({ onToolsCreated });
      launcher.options!.onConnected!(['tool-a', 'tool-b']);
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-a', 'tool-b']);
    });

    it("reports a paired device's tool", async () => {
      server.tools.push({
        ...BUILT_INS[0],
        name: 'remote_device',
        displayName: 'Remote Device',
      });
      api.getUserTools.mockResolvedValue(
        ok({
          tools: [
            { id: 'other', name: 'remote_device', config: { device_id: 'x' } },
            {
              id: 'tool-dev',
              name: 'remote_device',
              config: { device_id: 'dev-1' },
            },
          ],
        }),
      );
      const onToolsCreated = vi.fn();
      await render({ onToolsCreated });
      await filter('remote');
      expect(titles()).toEqual(['Remote Device']);
      await act(async () => tile('Remote Device').click());
      expect(pairing.open).toBe(true);
      expect(api.createTool).not.toHaveBeenCalled();
      await act(async () => pairing.onPaired!('dev-1', 'Laptop'));
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-dev']);
    });

    it('leaves through the builder from Browse all and a connect run', async () => {
      const onNavigate = vi.fn();
      await render({ onNavigate });
      expect(launcher.options!.onNavigate).toBe(onNavigate);
      const link = Array.from(document.body.querySelectorAll('a')).find(
        (a) => a.textContent === 'settings.connectors.browseAll',
      )!;
      await act(async () => link.click());
      expect(onNavigate).toHaveBeenCalledWith('/settings/connectors');
      expect(document.body.textContent).not.toContain('DRAWER');
    });

    it("reports the tools a connected service's drawer added, once it closes", async () => {
      const onToolsCreated = vi.fn();
      const getUserTools = vi.fn();
      await render({ onToolsCreated, getUserTools });
      await act(async () => service('telegram')!.click());
      const props = drawerProps.mock.calls.at(-1)![0] as {
        onClose: () => void;
        onToolsCreated: (ids: string[]) => void;
      };
      act(() => props.onToolsCreated(['tool-a']));
      expect(onToolsCreated).not.toHaveBeenCalled();
      await act(async () => props.onClose());
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-a']);
      expect(getUserTools).not.toHaveBeenCalled();
      // Closed with nothing added: a plain reload.
      await act(async () => service('telegram')!.click());
      const again = drawerProps.mock.calls.at(-1)![0] as {
        onClose: () => void;
      };
      await act(async () => again.onClose());
      expect(getUserTools).toHaveBeenCalledTimes(1);
    });

    // A reconnect or Sync more leaves the drawer without closing it: what
    // its Add tools made goes on then, not with a later drawer's close.
    it("reports the drawer's tools before a connect run it starts", async () => {
      const onToolsCreated = vi.fn();
      await render({ onToolsCreated });
      await act(async () => service('telegram')!.click());
      const props = drawerProps.mock.calls.at(-1)![0] as {
        onToolsCreated: (ids: string[]) => void;
        onConnect: (connector: { key: string }, options?: object) => void;
      };
      act(() => props.onToolsCreated(['tool-a']));
      await act(async () => props.onConnect({ key: 'telegram' }));
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-a']);
      expect(launch).toHaveBeenCalled();

      await act(async () => service('telegram')!.click());
      const again = drawerProps.mock.calls.at(-1)![0] as {
        onClose: () => void;
      };
      await act(async () => again.onClose());
      expect(onToolsCreated).toHaveBeenCalledTimes(1);
    });
  });
  describe('in a team', () => {
    const teamCatalog = () => [
      entry({
        key: 'github',
        name: 'GitHub',
        icon: 'github',
        connection_count: 1,
        connected_count: 1,
        state: 'connected',
      }),
      entry({
        key: 'mcp:notion',
        name: 'Notion',
        icon: 'notion',
        publisher: 'preset',
      }),
      entry({
        key: 'google_drive',
        name: 'Google Drive',
        icon: 'drive',
        capabilities: ['sync'],
      }),
    ];
    const option = (id: string) =>
      document.body.querySelector<HTMLButtonElement>(
        `[data-testid="team-service-${id}"]`,
      );
    const buttonNamed = (label: string) =>
      Array.from(
        document.body.querySelectorAll<HTMLButtonElement>('button'),
      ).find((b) => b.textContent === label);
    const browseAll = () =>
      Array.from(document.body.querySelectorAll('a')).find(
        (a) => a.textContent === 'settings.connectors.browseAll',
      );

    beforeEach(() => {
      server.tools = [
        {
          name: 'github',
          displayName: 'GitHub',
          description: 'Code',
          configRequirements: {},
          actions: [],
          group: 'service',
          connector_key: 'github',
          member_only: false,
        },
      ];
      api.createMemberTool.mockResolvedValue({ success: true, id: 'tool-m' });
    });

    it.each([1, 2])(
      'never uses %i personal accounts while team details are missing',
      async (count) => {
        server.connections = Array.from({ length: count }, (_, i) => ({
          id: String(i),
          connector_key: 'github',
          status: 'connected',
          account_label: 'Personal work',
        }));
        await render({}, { role: 'admin', catalog: teamCatalog() });
        expect(service('github')!.textContent).not.toContain('Personal work');
        expect(service('github')!.textContent).not.toContain(
          'settings.connectors.status.connectedCount',
        );
      },
    );

    it("shows only the team's matching raw service account, even with a part", async () => {
      server.connections = [
        {
          connector_key: 'github',
          status: 'connected',
          account_label: 'Personal work',
        },
      ];
      await render(
        {},
        {
          role: 'admin',
          catalog: [
            ...teamCatalog(),
            entry({ key: 'other', part_of: 'github', name: 'Other' }),
          ],
          connections: [
            {
              connector_key: 'github',
              status: 'connected',
              owner: 'team',
              account_name: 'Team work',
              connected_by: { user_id: 'lee', label: 'Lee' },
            },
            {
              connector_key: 'other',
              status: 'connected',
              account_name: 'Part',
            },
          ],
        },
      );
      const tile = service('github')!;
      expect(tile.textContent).toContain('Team work');
      expect(tile.textContent).toContain(
        'settings.connectors.team.connectedBy',
      );
      expect(tile.textContent).not.toContain('Personal work');
    });

    it('keeps a paused team account eligible for team management', async () => {
      const catalog = teamCatalog();
      catalog[1] = {
        ...catalog[1],
        connection_count: 2,
        connected_count: 0,
        state: 'paused',
      };
      await render({}, { role: 'admin', catalog });
      expect(service('mcp:notion')!.textContent).toContain(
        'settings.connectors.status.connectedOfTotal',
      );
      await act(async () => service('mcp:notion')!.click());
      expect(option('team-account')!.textContent).toContain(
        'settings.tools.team.teamAccount',
      );
    });

    it('can retry only the team catalog, keeping custom and built-in choices', async () => {
      api.getCatalog
        .mockResolvedValueOnce({ success: true, connectors: server.catalog })
        .mockRejectedValueOnce(new Error('offline'));
      await render({}, { role: 'admin', catalog: teamCatalog() });
      expect(service('github')).toBeNull();
      expect(document.body.textContent).toContain(
        'settings.connectors.loadFailed',
      );
      expect(document.body.textContent).toContain('Memory');
      expect(
        document.body.querySelector(
          '[data-testid="add-tool-custom-custom_mcp"]',
        ),
      ).not.toBeNull();
      await act(async () => retry().click());
      expect(service('github')).not.toBeNull();
      expect(api.getCatalog).toHaveBeenCalledTimes(3);
      expect(api.getAvailableTools).toHaveBeenCalledTimes(1);
    });

    it("lists the team's services to an Editor and adds one on each person's own account", async () => {
      const onToolsCreated = vi.fn();
      await render(
        { onToolsCreated },
        { role: 'editor', catalog: teamCatalog() },
      );
      expect(service('github')).not.toBeNull();
      expect(service('google_drive')).toBeNull();
      await act(async () => service('github')!.click());
      // Never a connect run: a personal account would not reach the team.
      expect(launch).not.toHaveBeenCalled();
      // The team's account is an Admin's to point to.
      expect(option('team-account')).toBeNull();
      await act(async () => option('each-person')!.click());
      expect(api.createMemberTool).toHaveBeenCalledWith(
        { connector_key: 'github' },
        null,
      );
      expect(onToolsCreated).toHaveBeenCalledWith(['tool-m']);
      expect(option('each-person')).toBeNull();
    });

    it('respects the unfiltered member_only flag for a matched team service', async () => {
      server.tools = [
        {
          ...BUILT_INS[0],
          displayName: 'Code search',
          group: 'service',
          connector_key: 'github',
          member_only: true,
        },
      ];
      await render({}, { role: 'admin', catalog: teamCatalog() });
      await filter('github');
      expect(titles()).toEqual(['GitHub']);
      await act(async () => service('github')!.click());
      expect(option('team-account')!.textContent).toContain(
        'settings.tools.team.connectForTeam',
      );
    });

    it('opens the service dialog with no footer, the X closing it', async () => {
      await render({}, { role: 'editor', catalog: teamCatalog() });
      await act(async () => service('github')!.click());
      const dialog = Array.from(
        document.body.querySelectorAll('[role="dialog"]'),
      ).find((d) =>
        d.textContent?.includes('settings.tools.team.serviceTitle'),
      )!;
      expect(dialog.querySelector('[data-slot="modal-footer"]')).toBeNull();
      expect(buttonNamed('cancel')).toBeUndefined();
      const x = dialog.querySelector<HTMLButtonElement>(
        'button[aria-label="close"]',
      )!;
      await act(async () => x.click());
      expect(option('each-person')).toBeNull();
    });

    it('offers a Viewer no services', async () => {
      await render({}, { role: 'viewer', catalog: teamCatalog() });
      await filter('github');
      expect(document.body.textContent).toContain(
        'settings.tools.noToolsFound',
      );
      expect(browseAll()).toBeUndefined();
      expect(service('github')).toBeNull();
      expect(service('mcp:notion')).toBeNull();
    });

    it("points an Admin to the team's account when the team holds one", async () => {
      const onNavigate = vi.fn();
      await render({ onNavigate }, { role: 'admin', catalog: teamCatalog() });
      await act(async () => service('github')!.click());
      expect(option('each-person')).not.toBeNull();
      const account = option('team-account')!;
      expect(account.textContent).toContain('settings.tools.team.teamAccount');
      await act(async () => account.click());
      expect(onNavigate).toHaveBeenCalledWith(
        '/settings/connectors?connector=github',
      );
      expect(api.createMemberTool).not.toHaveBeenCalled();
    });

    it('offers an Admin to connect one for the team when it holds none', async () => {
      // An MCP preset has no tool in the list: its card says it.
      await render({}, { role: 'owner', catalog: teamCatalog() });
      await act(async () => service('mcp:notion')!.click());
      expect(option('team-account')!.textContent).toContain(
        'settings.tools.team.connectForTeam',
      );
    });

    it('offers to connect in Personal when the adder has no account of their own', async () => {
      api.createMemberTool.mockResolvedValue({
        success: false,
        error: 'connect_personal_first',
        connector_key: 'github',
        message: 'Connect your own account to this service first',
      });
      const onNavigate = vi.fn();
      const onToolsCreated = vi.fn();
      await render(
        { onNavigate, onToolsCreated },
        { role: 'editor', catalog: teamCatalog() },
      );
      await act(async () => service('github')!.click());
      await act(async () => option('each-person')!.click());
      expect(onToolsCreated).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain(
        'settings.connectors.team.errors.connectPersonalFirst',
      );
      await act(async () =>
        buttonNamed('settings.tools.team.connectInPersonal')!.click(),
      );
      expect(onNavigate).toHaveBeenCalledWith(
        '/settings/connectors?connector=github',
        expect.objectContaining({ beforeLeave: expect.any(Function) }),
      );
      // Personal holds the person's own accounts: leaving switches there.
      await act(async () => onNavigate.mock.calls[0][1].beforeLeave());
      expect(
        (lastStore.current!.getState() as { workspace: { current: string } })
          .workspace.current,
      ).toBe('personal');
    });

    it('says when an admin made the service run on one shared account', async () => {
      api.createMemberTool.mockResolvedValue({
        success: false,
        error: 'member_mode_not_allowed',
        code: 'member_mode_not_allowed',
      });
      await render({}, { role: 'editor', catalog: teamCatalog() });
      await act(async () => service('github')!.click());
      await act(async () => option('each-person')!.click());
      expect(document.body.textContent).toContain(
        'settings.connectors.team.errors.memberModeNotAllowed',
      );
      expect(buttonNamed('settings.tools.team.connectInPersonal')).toBe(
        undefined,
      );
    });

    it('links Browse all for an Admin only', async () => {
      await render({}, { role: 'editor', catalog: teamCatalog() });
      expect(browseAll()).toBeUndefined();
      await act(async () => root.unmount());
      root = createRoot(container);
      await render({}, { role: 'admin', catalog: teamCatalog() });
      expect(browseAll()).toBeDefined();
    });
  });
});
