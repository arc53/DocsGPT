import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const api = vi.hoisted(() => ({
  getAvailableTools: vi.fn(),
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
      token: { type: 'string', label: 'Token', required: true },
    },
    actions: [],
    group: 'built_in',
  },
]);
vi.mock('../api/services/userService', () => ({
  default: {
    getAvailableTools: api.getAvailableTools,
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
  onPaired: null as null | ((deviceId: string, name: string) => void),
}));
vi.mock('../settings/PairDeviceModal', () => ({
  default: (props: { onPaired?: (deviceId: string, name: string) => void }) => {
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

import connectorsReducer from '../connectors/connectorsSlice';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import AddToolModal from './AddToolModal';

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
  current: null as null | { getState: () => unknown },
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
  ) => {
    server.team = team;
    setRequestWorkspace(team ? 't1' : 'personal', 0);
    const store = configureStore({
      reducer: {
        connectors: connectorsReducer,
        preference: (state = { token: null }) => state,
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

  const retry = () =>
    document.body.querySelector<HTMLButtonElement>('[role="alert"] button')!;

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

    beforeEach(() => {
      api.createTool.mockReset().mockResolvedValue(ok({ id: 'tool-new' }));
      api.getUserTools.mockReset();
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
        '[role="dialog"] input:not([placeholder="Brave"])',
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

    const typeInto = (input: HTMLInputElement, text: string) => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, text);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    };

    describe.each(['Memory', 'Brave'])('creation of %s', (name) => {
      it.each(['http', 'missing id', 'blank id', 'rejected'])(
        'retains the input after %s and reports one id on retry',
        async (failure) => {
          const onToolsCreated = vi.fn();
          const getUserTools = vi.fn();
          const setModalState = await render({ onToolsCreated, getUserTools });
          const configured = name === 'Brave';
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
          const submit = () =>
            configured
              ? Array.from(document.body.querySelectorAll('button')).find(
                  (b) => b.textContent === 'modals.configTool.addButton',
                )!
              : tile(name);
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
            else if (failure === 'http')
              reply({ ...ok({ id: 'invalid' }), ok: false, status: 500 });
            else reply(ok(failure === 'missing id' ? {} : { id: '  ' }));
          });
          expect(onToolsCreated).not.toHaveBeenCalled();
          expect(getUserTools).not.toHaveBeenCalled();
          expect(setModalState).not.toHaveBeenCalled();
          expect(
            document.body.querySelector('[role="alert"]')?.textContent,
          ).toContain('settings.tools.team.addFailed');
          if (configured) expect(title().value).toBe('My search');
          await act(async () => submit().click());
          expect(api.createTool).toHaveBeenCalledTimes(2);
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
      act(() => onNavigate.mock.calls[0][1].beforeLeave());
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
