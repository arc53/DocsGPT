import { configureStore } from '@reduxjs/toolkit';
import i18next from 'i18next';
import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import { ACTIONS } from '../components/ui/actions';
import type { MenuOption } from '../components/ui/dropdown-menu';

// The store's slices the page reads; each test sets the connections it needs.
const reduxState = {
  preference: { token: 'token' },
  // Personal.
  workspace: {
    current: 'personal',
    workspaces: [{ id: 'personal', kind: 'personal', name: 'Personal' }],
    loaded: true,
    loading: false,
    epoch: 0,
    lastReason: null,
    latestRequestId: null,
  },
  connectors: {
    enabled: true,
    catalog: [] as unknown[],
    connections: [] as unknown[],
    loaded: true,
    failed: false,
  },
};
const dispatch = vi.fn();
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => selector(reduxState),
  useDispatch: () => dispatch,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      const { interpolation: _i, ...rest } = opts ?? {};
      void _i;
      return Object.keys(rest).length ? `${key}:${JSON.stringify(rest)}` : key;
    },
  }),
}));

vi.mock('../hooks', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../hooks')>()),
  useLoaderState: (initial: boolean) => useState(initial),
}));

// The menu is a Radix dropdown; the tests only need its options.
vi.mock('../components/ui/dropdown-menu', () => ({
  ActionMenu: ({
    options,
  }: {
    options: { label: string; onClick: () => void }[];
  }) => (
    <div data-testid="menu">
      {options.map((o) => (
        <button key={o.label} type="button" onClick={o.onClick}>
          {o.label}
        </button>
      ))}
    </div>
  ),
}));

const toolConfigProps = vi.fn();
// ToolConfig seeds its form from `tool` once, on mount: count the mounts.
const toolConfigMounts = vi.hoisted(() => ({ count: 0 }));
vi.mock('./ToolConfig', async () => {
  const { useEffect } = await import('react');
  return {
    default: (props: { menuOptions: MenuOption[] }) => {
      toolConfigProps(props);
      useEffect(() => {
        toolConfigMounts.count += 1;
      }, []);
      return <div data-testid="tool-config" />;
    },
  };
});
vi.mock('./RemoteDeviceConfig', () => ({ default: () => null }));
type PickerProps = React.ComponentProps<
  typeof import('../modals/AddToolModal').default
>;
const addTool = vi.hoisted(() => ({
  props: null as null | PickerProps,
}));
vi.mock('../modals/AddToolModal', () => ({
  default: (props: PickerProps) => {
    addTool.props = props;
    return null;
  },
}));
type ConfirmationProps = React.ComponentProps<
  typeof import('../modals/ConfirmationModal').default
>;
const confirm = vi.hoisted(() => ({ props: null as ConfirmationProps | null }));
vi.mock('../modals/ConfirmationModal', () => ({
  default: (props: ConfirmationProps) => {
    confirm.props = props;
    return null;
  },
}));
const mcpModalProps = vi.fn();
vi.mock('../modals/MCPServerModal', () => ({
  default: (props: unknown) => {
    mcpModalProps(props);
    return null;
  },
}));
const shareModalProps = vi.fn();
vi.mock('../teams/ShareToTeamModal', () => ({
  default: (props: unknown) => {
    shareModalProps(props);
    return null;
  },
}));
const revokeDevice = vi.fn();
vi.mock('../api/services/devicesService', () => ({
  default: { revoke: (...args: unknown[]) => revokeDevice(...args) },
}));

const reconnect = vi.fn();
vi.mock('../connectors/SignInAgainNotice', () => ({
  useSignInAgain: () => ({ reconnect, modals: null }),
}));

const getUserTools = vi.fn();
const getAvailableTools = vi.fn();
const updateToolStatus = vi.fn();
const deleteTool = vi.fn();
const mcpStatuses = vi.hoisted(() => ({ value: {} as Record<string, string> }));
vi.mock('../api/services/userService', () => ({
  default: {
    getUserTools: (...args: unknown[]) => getUserTools(...args),
    getAvailableTools: (...args: unknown[]) => getAvailableTools(...args),
    getMCPAuthStatus: () =>
      Promise.resolve({
        json: () =>
          Promise.resolve({ success: true, statuses: mcpStatuses.value }),
      }),
    updateToolStatus: (...args: unknown[]) => updateToolStatus(...args),
    deleteTool: (...args: unknown[]) => deleteTool(...args),
  },
}));

import * as connectors from '../connectors/connectorsSlice';
import { toolListInvalidated } from '../modals/useCreateTool';
import { workspaceListenerMiddleware } from '../workspace/workspaceListener';
import Tools from './Tools';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const baseTool = {
  name: 'mcp_tool',
  displayName: 'Carrier Rates MCP',
  description: 'Live rates',
  config: { server_url: 'https://mcp.example.com/sse', auth_type: 'api_key' },
  actions: [],
};

const ownTool = {
  ...baseTool,
  id: 'own',
  displayName: 'own',
  status: true,
  in_chat: true,
  access: 'owner',
  allowed_actions: [
    'delete',
    'edit',
    'edit_credentials',
    'manage_settings',
    'share',
    'use',
    'use_in_own',
  ],
};
const editorTool = {
  ...baseTool,
  id: 'ed',
  displayName: 'ed',
  status: true,
  in_chat: false,
  ownership: 'team',
  team_access: 'editor',
  access: 'editor',
  allowed_actions: ['edit', 'edit_credentials', 'use', 'use_in_own'],
  shared_via: 'Logistics',
  owner_label: 'lena@example.com',
};
const viewerTool = {
  ...baseTool,
  id: 'vw',
  displayName: 'vw',
  status: true,
  in_chat: false,
  ownership: 'team',
  team_access: 'viewer',
  access: 'viewer',
  allowed_actions: ['use'],
};

const jsonResponse = (body: unknown, ok = true, status = 200) =>
  Promise.resolve({ ok, status, json: () => Promise.resolve(body) });

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname + location.search}</div>;
}

const renderTools = (root: Root, state?: { newApiTool: boolean }) =>
  act(async () => {
    root.render(
      <MemoryRouter initialEntries={[{ pathname: '/settings/tools', state }]}>
        <Routes>
          <Route path="/settings/tools" element={<Tools />} />
          <Route path="/settings/connectors" element={<Where />} />
        </Routes>
      </MemoryRouter>,
    );
  });

describe('Tools', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    reduxState.connectors.enabled = true;
    getAvailableTools.mockReset();
    reduxState.connectors.catalog = [];
    reduxState.connectors.connections = [];
    mcpStatuses.value = {};
    dispatch.mockReset();
    getUserTools.mockReset();
    updateToolStatus.mockReset();
    toolConfigProps.mockReset();
    mcpModalProps.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async (tools: unknown[]) => {
    getUserTools.mockImplementation(() => jsonResponse({ tools }));
    await renderTools(root);
  };

  it("names visuals in the reader's language, with a switch and no menu", async () => {
    const t = vi
      .spyOn(i18next, 't')
      .mockImplementation(((key: string) => key) as never);
    await render([
      {
        id: 'visuals',
        name: 'show_visual',
        displayName: 'Visuals',
        description: 'Shows charts',
        default: true,
        builtin: true,
        status: true,
        in_chat: true,
      },
    ]);
    expect(container.querySelector('h3')?.textContent).toBe(
      'settings.tools.visuals.name',
    );
    expect(container.textContent).toContain(
      'settings.tools.visuals.description',
    );
    expect(
      container.querySelector('[role="switch"]')?.getAttribute('aria-label'),
    ).toContain('"toolName":"settings.tools.visuals.name"');
    expect(container.querySelector('[data-testid="menu"]')).toBeNull();
    t.mockRestore();
  });

  it('does not request or offer connections when the backend disables them', async () => {
    reduxState.connectors.enabled = false;
    const reload = vi.spyOn(connectors, 'reloadConnectors');
    await render([]);
    expect(container.textContent).toContain('settings.tools.addTool');
    expect(container.textContent).not.toContain(
      'settings.tools.connectService',
    );
    expect(reload).not.toHaveBeenCalled();
    reload.mockRestore();
  });

  it('cancels a loading OpenAPI launch and ignores its late template', async () => {
    getUserTools.mockImplementation(() => jsonResponse({ tools: [] }));
    let finish!: (body: unknown) => void;
    getAvailableTools.mockResolvedValueOnce({
      ok: true,
      json: () => new Promise((resolve) => (finish = resolve)),
    });
    await renderTools(root, { newApiTool: true });
    const cancel = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent === 'settings.tools.cancel',
    )!;
    await act(async () => cancel.click());
    expect(getAvailableTools.mock.calls[0][1].aborted).toBe(true);
    await act(async () => finish({ data: [template] }));
    expect(container.textContent).toContain('settings.tools.noToolsYet');
    expect(toolConfigProps).not.toHaveBeenCalled();
  });

  const template = {
    name: 'api_tool',
    displayName: 'API',
    description: 'Custom API',
    configRequirements: {},
    actions: [],
    group: 'custom',
  };

  it.each(['fetch', 'body'])(
    'retries a stalled OpenAPI %s and opens one draft',
    async (stage) => {
      vi.useFakeTimers();
      try {
        getUserTools.mockImplementation(() => jsonResponse({ tools: [] }));
        const stall = () => new Promise(() => {});
        getAvailableTools.mockImplementationOnce(() =>
          stage === 'fetch'
            ? stall()
            : Promise.resolve({ ok: true, json: stall }),
        );
        getAvailableTools.mockImplementation(() =>
          jsonResponse({ data: [template] }),
        );
        toolConfigMounts.count = 0;
        await renderTools(root, { newApiTool: true });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(30_000);
        });
        expect(getAvailableTools.mock.calls[0][1].aborted).toBe(true);
        const retry = Array.from(container.querySelectorAll('button')).find(
          (button) => button.textContent === 'retry',
        )!;
        await act(async () => retry.click());
        expect(getAvailableTools).toHaveBeenCalledTimes(2);
        expect(toolConfigMounts.count).toBe(1);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it('lets the user cancel a failed OpenAPI launch and return to Tools', async () => {
    getUserTools.mockImplementation(() => jsonResponse({ tools: [] }));
    getAvailableTools.mockRejectedValueOnce(new Error('offline'));
    await renderTools(root, { newApiTool: true });
    const cancel = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent === 'settings.tools.cancel',
    )!;
    await act(async () => cancel.click());
    expect(container.textContent).toContain('settings.tools.noToolsYet');
    expect(getAvailableTools).toHaveBeenCalledOnce();
    expect(toolConfigProps).not.toHaveBeenCalled();
  });

  it.each(['offline', 'missing', 'malformed', 'http'])(
    'keeps the OpenAPI launch available for retry on %s and opens one draft',
    async (failure) => {
      getUserTools.mockImplementation(() => jsonResponse({ tools: [] }));
      if (failure === 'offline')
        getAvailableTools.mockRejectedValueOnce(new Error('offline'));
      else
        getAvailableTools.mockImplementationOnce(() =>
          jsonResponse(
            {
              data:
                failure === 'missing'
                  ? []
                  : [
                      {
                        ...template,
                        actions: failure === 'malformed' ? null : [],
                      },
                    ],
            },
            failure !== 'http',
            503,
          ),
        );
      getAvailableTools.mockImplementation(() =>
        jsonResponse({ data: [null, template] }),
      );
      toolConfigMounts.count = 0;
      await renderTools(root, { newApiTool: true });
      expect(toolConfigMounts.count).toBe(0);
      const alert = container.querySelector('[role="alert"]');
      expect(alert?.textContent).toContain('settings.tools.openApiLoadFailed');
      const retry = Array.from(alert!.querySelectorAll('button')).find(
        (b) => b.textContent === 'retry',
      )!;
      await act(async () => retry.click());
      expect(getAvailableTools).toHaveBeenCalledTimes(2);
      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(toolConfigMounts.count).toBe(1);
      expect(toolConfigProps.mock.lastCall![0].tool).toMatchObject({
        name: 'api_tool',
        id: '',
      });
    },
  );

  describe('a tool made from Add tool', () => {
    it('refreshes a remounted list only for a late create in this workspace', async () => {
      const store = configureStore({
        reducer: () => ({}),
        middleware: (defaults) =>
          defaults().prepend(workspaceListenerMiddleware.middleware),
      });
      await render([]);
      await act(async () => root.render(null));
      await render([]);
      const calls = getUserTools.mock.calls.length;
      getUserTools.mockImplementation(() => jsonResponse({ tools: [ownTool] }));
      await act(async () => {
        store.dispatch(toolListInvalidated('other'));
      });
      expect(getUserTools).toHaveBeenCalledTimes(calls);
      await act(async () => {
        store.dispatch(toolListInvalidated('personal'));
      });
      expect(getUserTools).toHaveBeenCalledTimes(calls + 1);
      expect(card('own')).toBeDefined();
      expect(toolConfigProps).not.toHaveBeenCalled();
    });

    it.each(['stale list', 'failure'])(
      'ignores an older reload after two dismissed creates (%s)',
      async (outcome) => {
        const first = { ...ownTool, id: 'a', displayName: 'First' };
        const second = { ...ownTool, id: 'b', displayName: 'Second' };
        await render([]);
        let finish!: (response: unknown) => void;
        getUserTools.mockImplementationOnce(
          () => new Promise((resolve) => (finish = resolve)),
        );
        getUserTools.mockImplementationOnce(() =>
          jsonResponse({ tools: [first, second] }),
        );
        await act(async () => addTool.props!.onBuiltInCreated!('a', true));
        await act(async () => addTool.props!.onBuiltInCreated!('b', true));
        expect(card('Second')).toBeDefined();
        await act(async () =>
          finish(await jsonResponse({ tools: [first] }, outcome !== 'failure')),
        );
        expect(card('First')).toBeDefined();
        expect(card('Second')).toBeDefined();
        expect(toolConfigProps).not.toHaveBeenCalled();
      },
    );

    it.each(['built-in', 'connection'])(
      'reloads the list and opens a lone new %s tool',
      async (kind) => {
        await render([ownTool]);
        const fresh = { ...ownTool, id: 'fresh', displayName: 'Fresh' };
        getUserTools.mockImplementation(() =>
          jsonResponse({ tools: [ownTool, fresh] }),
        );
        const calls = getUserTools.mock.calls.length;
        await act(async () =>
          kind === 'built-in'
            ? addTool.props!.onBuiltInCreated!('fresh', false)
            : addTool.props!.onToolsCreated(['fresh']),
        );
        expect(getUserTools.mock.calls.length).toBeGreaterThan(calls);
        expect(toolConfigProps).toHaveBeenLastCalledWith(
          expect.objectContaining({
            tool: expect.objectContaining({ id: 'fresh' }),
          }),
        );
      },
    );

    it('only reloads after a run that made several, or none', async () => {
      await render([ownTool]);
      const calls = getUserTools.mock.calls.length;
      await act(async () => addTool.props!.onToolsCreated(['a', 'b']));
      await act(async () => addTool.props!.onToolsCreated([]));
      expect(getUserTools.mock.calls.length).toBe(calls + 2);
      expect(toolConfigProps).not.toHaveBeenCalled();
    });
  });

  const card = (name: string) =>
    Array.from(container.querySelectorAll<HTMLElement>('[data-slot="card"]'))
      .filter((c) => c.querySelector('[data-testid="menu"]'))
      .find(
        (c) =>
          c.querySelector('[data-slot="card-title"]')?.textContent === name,
      )!;
  const menuLabels = (id: string) =>
    Array.from(card(id).querySelectorAll('[data-testid="menu"] button')).map(
      (b) => b.textContent,
    );
  const switchOf = (id: string) =>
    card(id).querySelector<HTMLButtonElement>('[role="switch"]')!;

  // The tooltip hangs on a wrapper: as the Switch's own trigger it would
  // overwrite the data-state the track's colour reads.
  it('keeps the switch state for its colour under the tooltip', async () => {
    await render([ownTool, editorTool, viewerTool]);
    for (const id of ['own', 'ed']) {
      const toggle = switchOf(id);
      expect(toggle.dataset.state).toBe(
        toggle.getAttribute('aria-checked') === 'true'
          ? 'checked'
          : 'unchecked',
      );
    }
  });

  // A safety net: 48 per page, so a usual list never splits.
  it('pages past 48 tools, and a search starts on page 1', async () => {
    const many = Array.from({ length: 50 }, (_, i) => ({
      ...ownTool,
      id: `t${i}`,
      displayName: `tool ${i}`,
    }));
    await render(many);
    const cards = () =>
      container.querySelectorAll('[data-slot="card"] [data-testid="menu"]');
    expect(cards()).toHaveLength(48);
    const pager = container.querySelector('[data-slot="pagination-full"]')!;
    expect(pager.textContent).toContain('settings.tools.pageRange');
    await act(async () =>
      pager
        .querySelector<HTMLButtonElement>(
          '[aria-label=\'pagination.goToPage:{"page":2}\']',
        )!
        .click(),
    );
    expect(cards()).toHaveLength(2);
    const input =
      container.querySelector<HTMLInputElement>('#tool-search-input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, 'tool');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(cards()).toHaveLength(48);
  });

  it('draws no pager for 48 tools or fewer', async () => {
    await render([ownTool, editorTool, viewerTool]);
    expect(container.querySelector('[data-slot="pagination"]')).toBeNull();
  });

  it('shows Edit, Reconnect, Share and Delete to the owner', async () => {
    await render([ownTool]);
    expect(menuLabels('own')).toEqual([
      'settings.tools.edit',
      'settings.tools.reconnect',
      'settings.tools.shareWithTeam',
      'settings.tools.delete',
    ]);
  });

  it('names the device and affected agents, allows cancel and retries a refused revoke', async () => {
    deleteTool.mockReset();
    revokeDevice
      .mockResolvedValueOnce({ success: false })
      .mockResolvedValueOnce({ success: true });
    await render([
      {
        ...ownTool,
        name: 'remote_device',
        displayName: 'Laptop',
        config: { device_id: 'dev-1' },
        used_by: { agents: [], others: 2 },
      },
    ]);
    expect(menuLabels('Laptop')).not.toContain('settings.tools.delete');
    const open = async () => {
      const item = Array.from(
        card('Laptop').querySelectorAll<HTMLButtonElement>(
          '[data-testid="menu"] button',
        ),
      ).find((button) => button.textContent === 'settings.devices.revoke');
      expect(item).toBeDefined();
      await act(async () => item!.click());
    };
    await open();
    expect(confirm.props).toMatchObject({
      modalState: 'ACTIVE',
      message: 'settings.devices.revokeWarning:{"name":"Laptop"}',
      description: 'settings.devices.revokeConsequence',
      submitLabel: 'settings.devices.revoke',
      variant: 'destructive',
    });
    expect(confirm.props!.children).toContain(
      'settings.usage.agents:{"count":2,"formatted":"2"}',
    );
    await act(async () => confirm.props!.setModalState('INACTIVE'));
    expect(revokeDevice).not.toHaveBeenCalled();
    await open();
    const calls = getUserTools.mock.calls.length;
    await expect(confirm.props!.handleSubmit()).rejects.toThrow();
    expect(getUserTools.mock.calls.length).toBe(calls);
    expect(confirm.props!.modalState).toBe('ACTIVE');
    await act(async () => {
      await confirm.props!.handleSubmit();
    });
    expect(getUserTools.mock.calls.length).toBeGreaterThan(calls);
    expect(revokeDevice).toHaveBeenCalledTimes(2);
    expect(revokeDevice).toHaveBeenCalledWith('dev-1', 'token');
    expect(deleteTool).not.toHaveBeenCalled();
  });

  it('keeps Delete on a tool without a paired device id', async () => {
    await render([{ ...ownTool, name: 'remote_device', config: {} }]);
    expect(menuLabels('own')).toContain('settings.tools.delete');
  });

  // ConfirmationModal stays pending on the returned promise and keeps a
  // failure in the dialog.
  const confirmDelete = async () => {
    await act(async () => {
      Array.from(
        card('own').querySelectorAll<HTMLButtonElement>(
          '[data-testid="menu"] button',
        ),
      )
        .find((b) => b.textContent === 'settings.tools.delete')!
        .click();
    });
    expect(confirm.props!.modalState).toBe('ACTIVE');
    let result: void | Promise<unknown>;
    await act(async () => {
      result = confirm.props!.handleSubmit();
      if (result) result.catch(() => undefined);
    });
    expect(result!).toBeInstanceOf(Promise);
    return result!;
  };

  it('keeps a refused delete in the dialog, not a toast', async () => {
    deleteTool.mockResolvedValue({ ok: false, status: 403 });
    await render([ownTool]);
    await expect(confirmDelete()).rejects.toThrow();
    expect(confirm.props!.error).toBe('settings.tools.deleteFailed');
    expect(dispatch).not.toHaveBeenCalledWith(
      expect.objectContaining({ type: 'actionToast/showActionToast' }),
    );
  });

  it('returns the delete promise and reloads the tools on success', async () => {
    deleteTool.mockResolvedValue({ ok: true });
    await render([ownTool]);
    const calls = getUserTools.mock.calls.length;
    await expect(confirmDelete()).resolves.toBeUndefined();
    expect(deleteTool).toHaveBeenCalledWith({ id: 'own' }, 'token');
    expect(getUserTools.mock.calls.length).toBeGreaterThan(calls);
  });

  it('shows Edit and Reconnect to an editor', async () => {
    await render([editorTool]);
    expect(menuLabels('ed')).toEqual([
      'settings.tools.edit',
      'settings.tools.reconnect',
    ]);
  });

  it("hides Reconnect from an editor of an OAuth server (the sign-in is the owner's)", async () => {
    const oauthConfig = { ...baseTool.config, auth_type: 'oauth' };
    await render([
      { ...editorTool, config: oauthConfig },
      { ...ownTool, config: oauthConfig },
    ]);
    expect(menuLabels('ed')).toEqual(['settings.tools.edit']);
    expect(menuLabels('own')).toContain('settings.tools.reconnect');
  });

  it('shows only View to a viewer, which opens the config read-only', async () => {
    await render([viewerTool]);
    expect(menuLabels('vw')).toEqual(['settings.tools.view']);
    await act(async () => {
      (
        card('vw').querySelector('[data-testid="menu"] button') as HTMLElement
      ).click();
    });
    expect(container.querySelector('[data-testid="tool-config"]')).not.toBe(
      null,
    );
  });

  const openTool = async (id: string) => {
    await act(async () => {
      (
        card(id).querySelector('[data-testid="menu"] button') as HTMLElement
      ).click();
    });
  };
  const detailMenu = (): MenuOption[] =>
    toolConfigProps.mock.calls.at(-1)![0].menuOptions;

  // A viewer has nothing to do from the open tool's ⋯: no empty menu.
  it("draws no ⋯ on an open tool the caller can't act on", async () => {
    await render([viewerTool]);
    await openTool('vw');
    expect(container.querySelector('[data-testid="tool-config"]')).not.toBe(
      null,
    );
    expect(detailMenu()).toEqual([]);
  });

  // The editor seeds its form from the tool once: after a reconnect it
  // opens again on the saved server, so a Save can't send the old one back.
  it('opens the editor again on the reconnected tool', async () => {
    await render([ownTool]);
    await openTool('own');
    const mounts = toolConfigMounts.count;
    expect(detailMenu()[0].icon).toBe(ACTIONS.reconnect.icon);
    expect(detailMenu().map(({ label }) => label)).toEqual([
      'settings.tools.reconnect',
      'settings.tools.shareWithTeam',
      'settings.tools.delete',
    ]);
    await act(async () => {
      detailMenu()[0].onClick(new Event('select'));
    });
    const moved = {
      ...ownTool,
      config: { ...ownTool.config, server_url: 'https://new.example.com/sse' },
    };
    getUserTools.mockImplementation(() => jsonResponse({ tools: [moved] }));
    const { onServerSaved } = mcpModalProps.mock.calls.at(-1)![0] as {
      onServerSaved: () => void;
    };
    await act(async () => onServerSaved());
    const last = toolConfigProps.mock.calls.at(-1)![0] as {
      tool: { config: { server_url: string } };
    };
    expect(last.tool.config.server_url).toBe('https://new.example.com/sse');
    expect(toolConfigMounts.count).toBeGreaterThan(mounts);
  });

  it('refreshes the reconnected editor once when a dismissed create overtakes the reload', async () => {
    await render([ownTool]);
    await openTool('own');
    const mounts = toolConfigMounts.count;
    await act(async () => {
      detailMenu()[0].onClick(new Event('select'));
    });
    let finishReconnect!: (response: unknown) => void;
    getUserTools.mockImplementationOnce(
      () => new Promise((resolve) => (finishReconnect = resolve)),
    );
    await act(async () => mcpModalProps.mock.calls.at(-1)![0].onServerSaved());

    const moved = {
      ...ownTool,
      config: { ...ownTool.config, server_url: 'https://new.example.com/sse' },
    };
    const added = { ...ownTool, id: 'added' };
    getUserTools.mockImplementation(() =>
      jsonResponse({ tools: [moved, added] }),
    );
    await act(async () => addTool.props!.onBuiltInCreated!('added', true));
    expect(toolConfigProps.mock.calls.at(-1)![0].tool).toEqual(moved);
    expect(toolConfigMounts.count).toBe(mounts + 1);

    // Neither the late response nor a later list refresh can reset new edits.
    await act(async () =>
      finishReconnect(await jsonResponse({ tools: [ownTool] })),
    );
    await act(async () => addTool.props!.getUserTools());
    expect(toolConfigProps.mock.calls.at(-1)![0].tool).toEqual(moved);
    expect(toolConfigMounts.count).toBe(mounts + 1);
  });

  it.each(['before', 'after'])(
    'handles a dismissed create that starts a reload %s the reconnect reload fails',
    async (when) => {
      await render([ownTool]);
      await openTool('own');
      const mounts = toolConfigMounts.count;
      await act(async () => {
        detailMenu()[0].onClick(new Event('select'));
      });
      let failReconnect!: (error: Error) => void;
      getUserTools.mockImplementationOnce(
        () => new Promise((_, reject) => (failReconnect = reject)),
      );
      await act(async () => mcpModalProps.mock.lastCall![0].onServerSaved());

      let finishReload!: (response: unknown) => void;
      getUserTools.mockImplementationOnce(
        () => new Promise((resolve) => (finishReload = resolve)),
      );
      const reload = () =>
        act(async () => addTool.props!.onBuiltInCreated!('added', true));
      if (when === 'before') await reload();
      await act(async () => failReconnect(new Error('offline')));
      if (when === 'after') await reload();

      const moved = { ...ownTool, displayName: 'Reconnected' };
      await act(async () =>
        finishReload(
          await jsonResponse({ tools: [moved, { ...ownTool, id: 'added' }] }),
        ),
      );
      // Only a reload already in flight takes over the remount. After a
      // failure the editor can have new edits that a remount would lose.
      expect(toolConfigMounts.count).toBe(mounts + (when === 'before' ? 1 : 0));
      expect(toolConfigProps.mock.lastCall![0].tool).toEqual(
        when === 'before' ? moved : ownTool,
      );
    },
  );

  // Another tool opened while the reload ran keeps its editor (and edits).
  it('leaves another open tool mounted when a reconnect reloads', async () => {
    await render([ownTool, editorTool]);
    await act(async () => {
      Array.from(
        card('ed').querySelectorAll<HTMLButtonElement>(
          '[data-testid="menu"] button',
        ),
      )
        .find((b) => b.textContent === 'settings.tools.reconnect')!
        .click();
    });
    await openTool('own');
    const mounts = toolConfigMounts.count;
    const { onServerSaved } = mcpModalProps.mock.calls.at(-1)![0] as {
      onServerSaved: () => void;
    };
    await act(async () => onServerSaved());
    expect(toolConfigMounts.count).toBe(mounts);
  });

  it('passes the saved transport, owner and role to the Reconnect modal', async () => {
    await render([
      {
        ...editorTool,
        config: { ...editorTool.config, transport_type: 'sse' },
      },
    ]);
    const reconnect = Array.from(
      card('ed').querySelectorAll<HTMLButtonElement>(
        '[data-testid="menu"] button',
      ),
    ).find((b) => b.textContent === 'settings.tools.reconnect')!;
    await act(async () => reconnect.click());
    const last = mcpModalProps.mock.calls.at(-1)![0] as {
      server: Record<string, unknown>;
    };
    expect(last.server).toMatchObject({
      id: 'ed',
      displayName: 'ed',
      transport_type: 'sse',
      access: 'editor',
      owner_label: 'lena@example.com',
    });
  });

  // The caller's own "In my chats" switch stays on the tile, named for
  // screen readers only: the tile shows no label text beside it.
  it('keeps the In my chats switch, bound to in_chat, without its label text', async () => {
    await render([ownTool, editorTool]);
    const sw = switchOf('ed');
    expect(sw.getAttribute('aria-checked')).toBe('false');
    expect(switchOf('own').getAttribute('aria-checked')).toBe('true');
    expect(sw.getAttribute('aria-label')).toBe(
      'settings.tools.useInMyChatsAria:{"toolName":"ed"}',
    );
    expect(card('ed').querySelector(`label[for="${sw.id}"]`)).toBeNull();
    expect(container.textContent).not.toContain('settings.tools.inMyChats');
  });

  // The tool can't be in the caller's chats at all (the composer picker
  // hides it too), so there is no state to show: no switch, no bare grey one.
  it('hides the switch for a shared tool without use_in_own', async () => {
    await render([viewerTool]);
    expect(card('vw').querySelector('[role="switch"]')).toBeNull();
  });

  it('reverts the switch and shows an error toast when the update fails', async () => {
    await render([editorTool]);
    updateToolStatus.mockImplementation(() =>
      jsonResponse({ success: false, message: 'Forbidden' }, false, 403),
    );
    await act(async () => switchOf('ed').click());
    expect(updateToolStatus).toHaveBeenCalledWith(
      { id: 'ed', status: true },
      'token',
    );
    expect(switchOf('ed').getAttribute('aria-checked')).toBe('false');
    expect(dispatch).toHaveBeenCalledWith(
      expect.objectContaining({
        payload: expect.objectContaining({ variant: 'destructive' }),
      }),
    );
  });

  it('keeps the new value when the update succeeds', async () => {
    await render([editorTool]);
    // Mounting loads the connectors; only a toast would come after it.
    dispatch.mockClear();
    updateToolStatus.mockImplementation(() => jsonResponse({ success: true }));
    await act(async () => switchOf('ed').click());
    expect(switchOf('ed').getAttribute('aria-checked')).toBe('true');
    expect(dispatch).not.toHaveBeenCalled();
  });

  it('shows the role on a shared tile in its meta line, not as a pill', async () => {
    await render([ownTool, editorTool, viewerTool]);
    const role = (id: string) =>
      card(id).querySelector<HTMLElement>(
        '[data-slot="card-footer"] [data-testid="role-meta"]',
      );
    expect(role('own')).toBeNull();
    expect(role('ed')?.textContent).toBe('teamAccess.editor');
    expect(role('vw')?.textContent).toBe('teamAccess.viewer');
  });

  // "Configured" is not a health check: only a real state gets a badge.
  it('badges a custom MCP server only when it is connected or needs reconnecting', async () => {
    mcpStatuses.value = {
      own: 'configured',
      ed: 'needs_auth',
      vw: 'connected',
    };
    await render([ownTool, editorTool, viewerTool]);
    const state = (id: string) =>
      card(id).querySelector<HTMLElement>('[data-status-level]');
    expect(state('own')).toBeNull();
    expect(state('ed')?.textContent).toBe(
      'settings.connectors.status.needsReconnecting',
    );
    expect(state('ed')?.dataset.statusLevel).toBe('warning');
    expect(state('vw')?.textContent).toBe(
      'settings.connectors.status.connected',
    );
    expect(state('vw')?.dataset.statusLevel).toBe('success');
  });

  it('keeps names as typed and drops the fixed tile height', async () => {
    await render([{ ...ownTool, displayName: 'ntfy' }]);
    const tile = card('ntfy');
    expect(tile.className).not.toMatch(/\bh-52\b/);
    expect(
      tile.querySelector('[data-slot="card-title"]')!.className,
    ).not.toContain('capitalize');
    expect(
      tile
        .querySelector('[data-slot="card-description"]')!
        .hasAttribute('title'),
    ).toBe(false);
  });

  it('says there are no tools yet and offers both ways to add one', async () => {
    await render([]);
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('settings.tools.noToolsYet');
    const actions = Array.from(
      empty.querySelectorAll<HTMLButtonElement>('button'),
    );
    expect(actions.map((b) => b.textContent)).toEqual([
      'settings.tools.addTool',
      'settings.tools.connectService',
    ]);
    await act(async () => actions[1].click());
    expect(container.querySelector('[data-testid="where"]')?.textContent).toBe(
      '/settings/connectors?capability=tools',
    );
  });

  it('shows a small no-match line for a search with no results', async () => {
    await render([ownTool]);
    const input =
      container.querySelector<HTMLInputElement>('#tool-search-input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, 'zzz');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const empty = container.querySelector<HTMLElement>(
      '[data-slot="empty-state"]',
    )!;
    expect(empty.dataset.size).toBe('xs');
    expect(empty.querySelector('img')).toBeNull();
    expect(empty.textContent).toContain('settings.tools.noToolsFound');
  });
});

describe('Tools page connections', () => {
  let container: HTMLDivElement;
  let root: Root;

  const TOOLS = [
    {
      id: 'tg',
      name: 'telegram',
      displayName: 'Telegram · Alerts bot',
      customName: 'Telegram · Alerts bot',
      description: 'Send messages',
      status: true,
      config: {},
      actions: [],
      connection_id: 'conn-1',
    },
    {
      id: 'api',
      name: 'api_tool',
      displayName: 'API Tool',
      customName: 'My API',
      description: 'Calls an API',
      status: true,
      config: {},
      actions: [],
      connection_id: null,
    },
    {
      id: 'lin',
      name: 'mcp_tool',
      displayName: 'Linear',
      customName: '',
      description: 'MCP Server: https://mcp.linear.app/mcp',
      status: true,
      config: {},
      actions: [],
      connection_id: 'conn-2',
    },
  ];

  beforeEach(() => {
    reduxState.connectors.catalog = [
      {
        key: 'telegram',
        name: 'Telegram',
        description: 'Send messages to a chat.',
        publisher: 'built_in',
        available: true,
        capabilities: ['write'],
      },
      {
        key: 'mcp:linear',
        name: 'Linear',
        description: 'Issues and projects.',
        publisher: 'preset',
        available: true,
        capabilities: ['write'],
      },
    ];
    reduxState.connectors.connections = [
      {
        id: 'conn-1',
        connector_key: 'telegram',
        name: 'Telegram',
        icon: 'tool_telegram',
        status: 'connected',
        account_label: '…abcd',
        account_name: 'Alerts bot',
      },
      {
        id: 'conn-2',
        connector_key: 'mcp:linear',
        name: 'Linear',
        icon: 'linear',
        status: 'reconnect_needed',
        account_label: 'Linear',
      },
    ];
    dispatch.mockReset();
    getUserTools.mockReset();
    getUserTools.mockImplementation(() => jsonResponse({ tools: TOOLS }));
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const card = (title: string) =>
    Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="card-title"]'),
    )
      .find((h) => h.textContent === title)!
      .closest<HTMLElement>('[data-slot="card"]')!;
  const menuItem = (title: string, label: string) =>
    Array.from(
      card(title).querySelectorAll<HTMLButtonElement>(
        '[data-testid="menu"] button',
      ),
    ).find((b) => b.textContent === label);

  // A connected tool is managed on the Connectors page; its card keeps
  // what acts on the tool itself.
  it('gives the owner of a connected tool Manage in Connectors first, then Move to folder, Share and Delete', async () => {
    await renderTools(root);
    expect(
      Array.from(
        card('Telegram').querySelectorAll('[data-testid="menu"] button'),
      ).map((b) => b.textContent),
    ).toEqual([
      'settings.tools.manageInConnectors',
      'folders.moveToFolder',
      'settings.tools.shareWithTeam',
      'settings.tools.delete',
    ]);
    await act(async () =>
      menuItem('Telegram', 'settings.tools.manageInConnectors')!.click(),
    );
    expect(container.querySelector('[data-testid="where"]')?.textContent).toBe(
      '/settings/connectors?connector=telegram&connection=conn-1',
    );
  });

  it("offers no Manage in Connectors on a teammate's connected tool", async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          {
            ...TOOLS[0],
            customName: 'Telegram (shared)',
            connection_id: 'owner-conn',
            access: 'editor',
            ownership: 'team',
            allowed_actions: ['edit', 'use', 'use_in_own'],
          },
        ],
      }),
    );
    await renderTools(root);
    expect(
      menuItem('Telegram (shared)', 'settings.tools.manageInConnectors'),
    ).toBeUndefined();
  });

  it('groups the tools like the pickers: included, added, each service, custom', async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          ...TOOLS,
          {
            id: 'mem',
            name: 'memory',
            displayName: 'Memory',
            customName: '',
            description: 'Remembers',
            status: true,
            config: {},
            actions: [],
            default: true,
          },
          {
            id: 'mine',
            name: 'memory',
            displayName: 'Memory',
            customName: 'Account memory',
            description: 'Remembers accounts',
            status: true,
            config: {},
            actions: [],
          },
        ],
      }),
    );
    await renderTools(root);
    // The heading's title, without the count after it.
    const titleOf = (h: Element) =>
      Array.from(h.childNodes)
        .filter(
          (n) => !(n instanceof HTMLElement && n.dataset.slot === 'count'),
        )
        .map((n) => n.textContent)
        .join('');
    const headers = Array.from(
      container.querySelectorAll('[data-slot="section-header"] h2'),
    );
    expect(headers.map(titleOf)).toEqual([
      'settings.tools.groupIncluded',
      'settings.tools.groupAdded',
      'Telegram',
      'Linear',
      'agents.form.toolsPopup.groupCustom',
    ]);
    // Every section says how many tools it holds.
    headers.forEach((h) =>
      expect(h.querySelector('[data-slot="count"]')?.textContent).toMatch(
        /^\d+$/,
      ),
    );
    const section = (title: string) =>
      Array.from(container.querySelectorAll('section')).find(
        (s) => titleOf(s.querySelector('h2')!) === title,
      )!;
    expect(section('Telegram').textContent).toContain('Alerts bot');
    // The kind track splits the tools the same way, with counts.
    const kinds = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[aria-label="settings.tools.kindFilterLabel"] [data-slot="toggle-group-item"]',
      ),
    );
    expect(kinds.map((k) => k.firstChild?.textContent)).toEqual([
      'settings.tools.filters.all',
      'settings.tools.groupIncluded',
      'settings.tools.groupAdded',
      'settings.tools.groupServices',
      'agents.form.toolsPopup.groupCustom',
    ]);
    await act(async () => kinds[4].click());
    expect(
      Array.from(
        container.querySelectorAll('[data-slot="section-header"] h2'),
      ).map(titleOf),
    ).toEqual(['agents.form.toolsPopup.groupCustom']);
    await act(async () => kinds[0].click());
    expect(section('agents.form.toolsPopup.groupCustom').textContent).toContain(
      'My API',
    );
    // The default copy sits under Included, which says what the old
    // "Default" badge said; the one the user added sits under Added.
    expect(section('settings.tools.groupIncluded').textContent).toContain(
      'Memory',
    );
    expect(section('settings.tools.groupAdded').textContent).toContain(
      'Account memory',
    );
    expect(
      section('settings.tools.groupIncluded').querySelector(
        '[data-slot="badge"]',
      ),
    ).toBeNull();
    expect(container.textContent).not.toContain('settings.tools.defaultBadge');
  });

  it("draws a connected tool with its service's logo, not again in the footer", async () => {
    await renderTools(root);
    const header = card('Linear').querySelector('[data-slot="card-header"]')!;
    // The service logo is decorative (the name is beside it); the generic
    // MCP tool icon would carry an accessible name.
    expect(header.querySelector('svg')).not.toBeNull();
    expect(header.querySelector('[role="img"]')).toBeNull();
    expect(
      card('My API').querySelector('[data-slot="card-header"] [role="img"]'),
    ).not.toBeNull();
    // The footer's account item has the generic account icon, never the
    // service's logo a second time.
    const icons = Array.from(
      card('Telegram').querySelectorAll('[data-slot="card-footer"] svg'),
    ).map((svg) => svg.getAttribute('class') ?? '');
    expect(icons).toEqual([expect.stringContaining('lucide-user-round')]);
  });

  it('shows each connected account as its own tool, the account on its footer', async () => {
    await renderTools(root);
    const telegram = card('Telegram');
    // Which account this card is, then where it is used, beside its own
    // switch, and the catalog's plain description.
    const footer = telegram.querySelector('[data-slot="card-footer"]')!;
    // In the reader's chats is the switch's to say, not the meta line's.
    expect(footer.textContent).toBe('Alerts bot');
    expect(footer.querySelector('[role="switch"]')).not.toBeNull();
    expect(telegram.textContent).toContain(
      'settings.connectors.descriptions.telegram',
    );
  });

  it('names an account by its login, not as a key ending', async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          ...TOOLS,
          {
            id: 'gh',
            name: 'mcp_tool',
            displayName: 'GitHub',
            customName: '',
            description: '',
            status: true,
            config: {},
            actions: [],
            connection_id: 'conn-gh',
          },
        ],
      }),
    );
    reduxState.connectors.connections = [
      ...reduxState.connectors.connections,
      {
        id: 'conn-gh',
        connector_key: 'github',
        name: 'GitHub',
        icon: 'github',
        status: 'connected',
        auth_kind: 'api_key',
        account_label: 'dartpain',
      },
    ];
    await renderTools(root);
    const footer = card('GitHub').querySelector('[data-slot="card-footer"]')!;
    expect(footer.textContent).toBe('dartpain');
  });

  it('says a connected tool needs reconnecting, with no raw MCP reconnect', async () => {
    await renderTools(root);
    const badge = card('Linear').querySelector<HTMLElement>(
      '[data-slot="badge"]',
    )!;
    expect(badge.textContent).toBe(
      'settings.connectors.status.needsReconnecting',
    );
    expect(badge.dataset.statusLevel).toBe('warning');
    expect(card('Linear').textContent).not.toContain(
      'settings.connectors.health.signInAgain',
    );
    expect(card('Linear').textContent).not.toContain('MCP Server:');
    expect(menuItem('Linear', 'settings.tools.reconnect')).toBeUndefined();
  });

  // The owner signs in again right from the card; an MCP preset re-signs
  // its existing tool.
  it('offers the owner Reconnect on a connected tool that needs it', async () => {
    reconnect.mockClear();
    await renderTools(root);
    expect(
      menuItem('Telegram', 'settings.connectors.status.reconnect'),
    ).toBeUndefined();
    await act(async () =>
      menuItem('Linear', 'settings.connectors.status.reconnect')!.click(),
    );
    expect(reconnect).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'conn-2', connector_key: 'mcp:linear' }),
      'lin',
    );
  });

  it("offers no Sign in again on a teammate's connected tool", async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          {
            ...TOOLS[2],
            customName: 'Linear (shared)',
            connection_id: 'owner-conn',
            access: 'editor',
            ownership: 'team',
            allowed_actions: ['edit', 'use', 'use_in_own'],
          },
        ],
      }),
    );
    await renderTools(root);
    expect(
      menuItem('Linear (shared)', 'settings.connectors.status.reconnect'),
    ).toBeUndefined();
  });

  it('keeps Edit for a tool that is not from a connection', async () => {
    await renderTools(root);
    expect(menuItem('My API', 'settings.tools.edit')).toBeDefined();
    expect(card('My API').querySelector('[role="switch"]')).not.toBeNull();
  });

  it("gives a viewer of a teammate's connected tool View", async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          {
            ...TOOLS[0],
            customName: 'Telegram (shared)',
            connection_id: 'owner-conn',
            access: 'viewer',
            ownership: 'team',
            team_access: 'viewer',
            allowed_actions: ['use', 'use_in_own'],
          },
        ],
      }),
    );
    await renderTools(root);
    expect(menuItem('Telegram (shared)', 'settings.tools.view')).toBeDefined();
    expect(
      menuItem('Telegram (shared)', 'settings.tools.reconnect'),
    ).toBeUndefined();
  });

  // The connections load after the tools; the owner must not see the raw
  // MCP Reconnect for a connected tool in between.
  it("offers no Reconnect for the owner's connected MCP tool before connections load", async () => {
    reduxState.connectors.connections = [];
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          {
            ...TOOLS[2],
            customName: 'Linear (mine)',
            config: { auth_type: 'bearer' },
            access: 'owner',
          },
        ],
      }),
    );
    await renderTools(root);
    expect(
      menuItem('Linear (mine)', 'settings.tools.reconnect'),
    ).toBeUndefined();
    // Nor the tool editor: the owner manages it on the Connectors page.
    expect(menuItem('Linear (mine)', 'settings.tools.edit')).toBeUndefined();
  });

  it("shows an editor who may share the owner's account, locked, with the write confirmation", async () => {
    shareModalProps.mockReset();
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          {
            ...TOOLS[0],
            customName: 'Telegram (shared)',
            connection_id: 'owner-conn',
            credential_mode: 'owner',
            actions: [{ name: 'send', access: 'write' }],
            access: 'editor',
            ownership: 'team',
            team_access: 'editor',
            allowed_actions: ['edit', 'share', 'use', 'use_in_own'],
          },
        ],
      }),
    );
    await renderTools(root);
    await act(async () =>
      menuItem('Telegram (shared)', 'settings.tools.shareWithTeam')!.click(),
    );
    const props = shareModalProps.mock.calls.at(-1)?.[0] as {
      credentials?: Record<string, unknown>;
    };
    expect(props.credentials).toMatchObject({
      toolId: 'tg',
      connectorName: 'Telegram',
      mode: 'owner',
      hasWrites: true,
      readOnly: true,
    });
  });

  it("offers no Reconnect for a teammate's connected MCP tool", async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({
        tools: [
          {
            ...TOOLS[2],
            customName: 'Linear (shared)',
            connection_id: 'owner-conn',
            config: { auth_type: 'bearer' },
            access: 'editor',
            ownership: 'team',
            allowed_actions: ['edit', 'edit_credentials', 'use', 'use_in_own'],
          },
        ],
      }),
    );
    await renderTools(root);
    expect(
      menuItem('Linear (shared)', 'settings.tools.reconnect'),
    ).toBeUndefined();
    expect(menuItem('Linear (shared)', 'settings.tools.edit')).toBeDefined();
  });

  it('shows a failed load as an error with Retry, not "no tools yet"', async () => {
    getUserTools.mockImplementation(() =>
      jsonResponse({ success: false }, false, 500),
    );
    await renderTools(root);
    const state = container.querySelector<HTMLElement>(
      '[data-slot="empty-state"][data-tone="destructive"]',
    )!;
    expect(state).not.toBeNull();
    expect(state.textContent).toContain('settings.tools.loadError');
    expect(container.textContent).not.toContain('settings.tools.noToolsYet');
    getUserTools.mockImplementation(() => jsonResponse({ tools: [ownTool] }));
    const retry = Array.from(state.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(
      container.querySelector(
        '[data-slot="empty-state"][data-tone="destructive"]',
      ),
    ).toBeNull();
    expect(card('own')).toBeDefined();
  });
});

describe('Tools usage', () => {
  let container: HTMLDivElement;
  let root: Root;

  const usageTool = (
    id: string,
    overrides: Record<string, unknown> = {},
  ): Record<string, unknown> => ({
    id,
    name: 'api_tool',
    displayName: id,
    customName: '',
    description: 'Calls an API',
    status: false,
    in_chat: false,
    config: {},
    actions: [],
    access: 'owner',
    allowed_actions: ['delete', 'edit', 'share', 'use', 'use_in_own'],
    ...overrides,
  });

  const TOOLS = [
    usageTool('agented', {
      used_by: {
        agents: [
          { id: 'a1', name: 'Rates desk', can_edit: true },
          {
            id: 'a2',
            name: 'Renewals',
            agent_type: 'workflow',
            can_edit: true,
          },
          // A teammate's agent the reader only uses: no editor for them.
          { id: 'a3', name: 'Support', can_edit: false },
        ],
        others: 2,
      },
      in_chat: true,
      status: true,
    }),
    usageTool('chatted', { in_chat: true, status: true }),
    usageTool('elsewhere', { used_by: { agents: [], others: 1 } }),
    usageTool('idle', { used_by: { agents: [], others: 0 } }),
    // An older server sends no used_by: unknown, so it counts as unused.
    usageTool('old'),
  ];

  beforeEach(() => {
    reduxState.connectors.catalog = [];
    reduxState.connectors.connections = [];
    dispatch.mockReset();
    getUserTools.mockReset();
    getUserTools.mockImplementation(() => jsonResponse({ tools: TOOLS }));
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const renderAt = (entry = '/settings/tools') =>
    act(async () => {
      root.render(
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route
              path="/settings/tools"
              element={
                <>
                  <Tools />
                  <Where />
                </>
              }
            />
            <Route path="/agents/*" element={<Where />} />
          </Routes>
        </MemoryRouter>,
      );
    });

  const titles = () =>
    Array.from(container.querySelectorAll('[data-slot="card-title"]')).map(
      (title) => title.textContent,
    );
  const card = (title: string) =>
    Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="card-title"]'),
    )
      .find((h) => h.textContent === title)!
      .closest<HTMLElement>('[data-slot="card"]')!;

  it('puts usage in a pill Select that reads Any use', async () => {
    await renderAt();
    const trigger = container.querySelector<HTMLElement>(
      '[data-slot="select-trigger"][aria-label="settings.usage.filterLabel"]',
    )!;
    expect(trigger.getAttribute('data-shape')).toBe('pill');
    expect(trigger.textContent).toBe('settings.usage.filters.all');
  });

  it('reads the usage from the address and ANDs it with the search', async () => {
    await renderAt('/settings/tools?usage=inUse');
    expect(titles()).toEqual(['agented', 'chatted', 'elsewhere']);
    const input =
      container.querySelector<HTMLInputElement>('#tool-search-input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, 'el');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(titles()).toEqual(['elsewhere']);
  });

  const search = (value: string) =>
    act(async () => {
      const input =
        container.querySelector<HTMLInputElement>('#tool-search-input')!;
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  const usageTrigger = () =>
    container.querySelector<HTMLElement>(
      '[data-slot="select-trigger"][aria-label="settings.usage.filterLabel"]',
    );

  // The counts are what the list would show: with the search applied, a
  // pill never promises tools the list then can't find.
  it('counts the usage filter with the search applied', async () => {
    await renderAt('/settings/tools?usage=inUse');
    expect(usageTrigger()!.textContent).toBe('settings.usage.filters.inUse3');
    await search('el');
    expect(usageTrigger()!.textContent).toBe('settings.usage.filters.inUse1');
  });

  // Under a filter the active search empties, the select stays so the
  // filter can still be seen and changed.
  it('keeps a picked usage filter while the search matches nothing', async () => {
    await renderAt('/settings/tools?usage=unused');
    await search('nothing like it');
    expect(usageTrigger()).not.toBeNull();
  });

  // Turning In my chats on makes an unused tool in use; the tile stays put
  // under Unused until the filter changes, so it never vanishes mid-click.
  it('keeps a switched tile under its usage filter until the filter changes', async () => {
    updateToolStatus.mockImplementation(() => jsonResponse({ success: true }));
    await renderAt('/settings/tools?usage=unused');
    expect(titles()).toEqual(['idle', 'old']);
    await act(async () =>
      card('idle').querySelector<HTMLElement>('[role="switch"]')!.click(),
    );
    expect(titles()).toEqual(['idle', 'old']);
    expect(
      card('idle')
        .querySelector('[role="switch"]')!
        .getAttribute('aria-checked'),
    ).toBe('true');
    expect(usageTrigger()!.textContent).toBe('settings.usage.filters.unused2');
    // A new search is a new filter: the tile settles where it belongs.
    await search('i');
    expect(titles()).toEqual([]);
    // Back on the first filter, the held usage is gone for good.
    await search('');
    expect(titles()).toEqual(['old']);
    expect(usageTrigger()!.textContent).toBe('settings.usage.filters.unused1');
  });

  it('says on each card which agents use it; the switch says chats', async () => {
    await renderAt();
    const footer = (title: string) =>
      card(title).querySelector('[data-slot="card-footer"]')?.textContent ?? '';
    // Its workflow is named apart from the other agents.
    expect(footer('agented')).toContain(
      'settings.usage.agentsAndWorkflowsShort',
    );
    expect(footer('agented')).toContain(
      'settings.usage.agentsShort:{\\"count\\":4,\\"formatted\\":\\"4\\"}',
    );
    expect(footer('agented')).toContain(
      'settings.usage.workflowsShort:{\\"count\\":1,\\"formatted\\":\\"1\\"}',
    );
    expect(footer('chatted')).not.toContain('settings.usage.agents');
    expect(footer('elsewhere')).toContain(
      'settings.usage.agentsShort:{"count":1,"formatted":"1"}',
    );
    expect(footer('idle')).not.toContain('settings.usage.agents');
    for (const title of ['agented', 'chatted', 'idle'])
      expect(footer(title)).not.toContain('settings.usage.inChats');
  });

  // The editor for an agent the reader may edit; otherwise its chat, so a
  // viewer is never bounced back to the agent list.
  it('lists the agents in a popover, each a link to the agent', async () => {
    await renderAt();
    const trigger = Array.from(
      card('agented').querySelectorAll<HTMLButtonElement>('button'),
    ).find((b) => b.textContent?.startsWith('settings.usage.agents'))!;
    await act(async () => trigger.click());
    const content = document.querySelector('[data-slot="popover-content"]')!;
    const links = Array.from(content.querySelectorAll('a')).map((a) => [
      a.textContent,
      a.getAttribute('href'),
    ]);
    expect(links).toEqual([
      ['Rates desk', '/agents/manage/edit/a1'],
      ['Renewals', '/agents/manage/workflow/edit/a2'],
      ['Support', '/agents/a3/c/new'],
    ]);
    // A long name truncates in the popover's width, its full value in title.
    const link = content.querySelector('a')!;
    expect(link.className).toContain('min-w-0');
    expect(link.className).toContain('shrink');
    expect(link.getAttribute('title')).toBe('Rates desk');
    expect(link.querySelector('.truncate')?.textContent).toBe('Rates desk');
    expect(content.textContent).toContain(
      'settings.usage.others:{"count":2,"formatted":"2"}',
    );
    // An agent nobody can list here is counted, not a link.
    const elsewhere = card('elsewhere').querySelector(
      '[data-slot="card-footer"]',
    )!;
    expect(
      Array.from(elsewhere.querySelectorAll('button')).some((b) =>
        b.textContent?.startsWith('settings.usage.agents'),
      ),
    ).toBe(false);
  });

  it('names the usage in the delete confirmation', async () => {
    await renderAt();
    const del = (title: string) =>
      Array.from(
        card(title).querySelectorAll<HTMLButtonElement>(
          '[data-testid="menu"] button',
        ),
      ).find((b) => b.textContent === 'settings.tools.delete')!;
    await act(async () => del('agented').click());
    // The workflow is named apart, as the tile names it; the verb counts
    // every use.
    const tr = (key: string, opts: Record<string, unknown>) =>
      `${key}:${JSON.stringify(opts)}`;
    expect(confirm.props?.description).toBe(
      tr('settings.tools.deleteUsedBy', {
        count: 5,
        usage: tr('settings.usage.agentsAndWorkflowsShort', {
          agents: tr('settings.usage.agentsShort', {
            count: 4,
            formatted: '4',
          }),
          workflows: tr('settings.usage.workflowsShort', {
            count: 1,
            formatted: '1',
          }),
        }),
      }),
    );
    await act(async () => del('idle').click());
    expect(confirm.props?.description).toBe('settings.tools.deleteConsequence');
  });
});
