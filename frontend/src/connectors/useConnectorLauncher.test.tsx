import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';
import type { McpSaved } from '../modals/MCPServerModal';

// The wizard is tested on its own; here only what it is opened with matters.
const wizardProps = vi.hoisted(() => ({
  onSynced: undefined as ((ids: string[]) => void) | undefined,
}));
vi.mock('./ConnectWizard', () => ({
  default: ({
    mode,
    connectionId,
    mcpTransport,
    purpose,
    owner,
    onSynced,
    onClose,
  }: {
    mode: string;
    connectionId?: string;
    mcpTransport?: string;
    purpose?: string;
    owner?: string;
    onSynced?: (ids: string[]) => void;
    onClose: (connected?: boolean, toolIds?: string[]) => void;
  }) => {
    wizardProps.onSynced = onSynced;
    return (
      <div
        data-testid="wizard"
        data-transport={mcpTransport}
        data-purpose={purpose ?? ''}
        data-owner={owner ?? ''}
      >
        <span data-testid="wizard-state">{`${mode}:${connectionId ?? ''}`}</span>
        <button
          type="button"
          data-close="connected"
          onClick={() => onClose(true)}
        />
        <button
          type="button"
          data-close="cancel"
          onClick={() => onClose(false)}
        />
        <button
          type="button"
          data-close="tools"
          onClick={() => onClose(true, ['tool-a', 'tool-b'])}
        />
        {/* A wizard from before the `connected` argument. */}
        <button type="button" data-close="bare" onClick={() => onClose()} />
      </div>
    );
  },
}));
// The MCP server form, as a stub that saves on demand.
type McpSavedStub = (toolId?: string, saved?: McpSaved) => void;
const mcpForm = vi.hoisted(() => ({
  onServerSaved: null as null | McpSavedStub,
  server: undefined as Record<string, unknown> | undefined,
}));
vi.mock('../modals/MCPServerModal', () => ({
  default: (props: {
    onServerSaved: McpSavedStub;
    server?: Record<string, unknown>;
  }) => {
    mcpForm.onServerSaved = props.onServerSaved;
    mcpForm.server = props.server;
    return <div data-testid="mcp-form" />;
  },
}));

import connectorsService from '../api/services/connectorsService';
import connectorsReducer from './connectorsSlice';
import type { ConnectorDefinition } from './types';
import useConnectorLauncher, {
  type LaunchOptions,
} from './useConnectorLauncher';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const LINEAR = {
  key: 'mcp:linear',
  name: 'Linear',
  auth_kind: 'mcp_oauth',
  mcp_url: 'https://mcp.linear.app/mcp',
  sync_ingestor: 'linear',
} as unknown as ConnectorDefinition;

const DRAWIO = {
  key: 'mcp:drawio',
  name: 'draw.io',
  auth_kind: 'mcp',
  mcp_url: 'https://mcp.draw.io/mcp',
  publisher: 'preset',
  sync_ingestor: null,
} as unknown as ConnectorDefinition;

const EXCALIDRAW = {
  ...DRAWIO,
  key: 'mcp:excalidraw',
  name: 'Excalidraw',
  mcp_url: 'https://mcp.excalidraw.com/mcp',
} as unknown as ConnectorDefinition;

const DRIVE = {
  key: 'google_drive',
  name: 'Google Drive',
  auth_kind: 'oauth',
  mcp_url: null,
  sync_ingestor: 'google_drive',
} as unknown as ConnectorDefinition;

let launchRef: ((c: ConnectorDefinition, o?: LaunchOptions) => void) | null =
  null;

const onConnected = vi.fn();
const onCancel = vi.fn();
const onSynced = vi.fn();
const onNavigate = vi.fn();

function Harness() {
  const { launch, modals } = useConnectorLauncher({
    onConnected,
    onCancel,
    onSynced,
    onNavigate,
  });
  launchRef = launch;
  return <>{modals}</>;
}

describe('useConnectorLauncher', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(async () => {
    onConnected.mockReset();
    onCancel.mockReset();
    vi.spyOn(connectorsService, 'getCatalog').mockResolvedValue({
      success: true,
      connectors: [],
    });
    vi.spyOn(connectorsService, 'listConnections').mockResolvedValue({
      success: true,
      connections: [],
    });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const store = configureStore({
      reducer: {
        connectors: connectorsReducer,
        preference: (state = { token: null }) => state,
      },
    });
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter>
            <Harness />
          </MemoryRouter>
        </Provider>,
      );
    });
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  });

  const wizard = () =>
    container.querySelector('[data-testid="wizard-state"]')?.textContent;

  it('opens an MCP preset that syncs straight at picking what to sync', async () => {
    await act(async () =>
      launchRef!(LINEAR, { mode: 'sync', connectionId: 'c1' }),
    );
    expect(wizard()).toBe('sync:c1');
  });

  it('opens an MCP preset at signing in to connect or reconnect', async () => {
    await act(async () => launchRef!(LINEAR));
    expect(wizard()).toBe('connect:');
    await act(async () =>
      launchRef!(LINEAR, {
        mode: 'reconnect',
        connectionId: 'c1',
        mcpServer: { id: 'tool-1', transport_type: 'http' },
      }),
    );
    expect(wizard()).toBe('reconnect:c1');
    expect(
      document
        .querySelector('[data-testid="wizard"]')
        ?.getAttribute('data-transport'),
    ).toBe('http');
  });

  it.each([DRAWIO, EXCALIDRAW])(
    'opens the no-auth $name preset in the wizard',
    async (connector) => {
      await act(async () => launchRef!(connector));
      expect(wizard()).toBe('connect:');
    },
  );

  const purpose = () =>
    container
      .querySelector('[data-testid="wizard"]')
      ?.getAttribute('data-purpose');

  it("tells the wizard to connect for the team only when asked, so a team's chat still connects the person's own", async () => {
    const owner = () =>
      container
        .querySelector('[data-testid="wizard"]')
        ?.getAttribute('data-owner');
    await act(async () => launchRef!(DRIVE));
    expect(owner()).toBe('');
    await act(async () => launchRef!(DRIVE, { owner: 'team' }));
    expect(owner()).toBe('team');
    await act(async () =>
      launchRef!(LINEAR, {
        mode: 'reconnect',
        connectionId: 'c1',
        owner: 'team',
      }),
    );
    expect(owner()).toBe('team');
  });

  it('tells the wizard it was opened for Knowledge', async () => {
    await act(async () => launchRef!(LINEAR, { purpose: 'knowledge' }));
    expect(purpose()).toBe('knowledge');
    await act(async () => launchRef!(DRIVE, { purpose: 'knowledge' }));
    expect(wizard()).toBe('connect:');
    expect(purpose()).toBe('knowledge');
  });

  it('passes the sources a sync started on to its opener', async () => {
    await act(async () => launchRef!(DRIVE, { purpose: 'knowledge' }));
    wizardProps.onSynced!(['src-1']);
    expect(onSynced).toHaveBeenCalledWith(['src-1']);
  });

  it('leaves a plain connect without a purpose', async () => {
    await act(async () => launchRef!(DRIVE));
    expect(purpose()).toBe('');
  });

  const closeWith = async (how: 'connected' | 'cancel' | 'bare' | 'tools') =>
    act(async () =>
      container
        .querySelector<HTMLButtonElement>(`[data-close="${how}"]`)!
        .click(),
    );

  it('reports a connect when the wizard closes having connected', async () => {
    await act(async () => launchRef!(DRIVE, { purpose: 'knowledge' }));
    await closeWith('connected');
    expect(wizard()).toBeUndefined();
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(onCancel).not.toHaveBeenCalled();
    // The connections list is read again either way.
    expect(connectorsService.listConnections).toHaveBeenCalled();
  });

  it('reports a cancel, not a connect, when nothing was connected', async () => {
    await act(async () => launchRef!(DRIVE, { purpose: 'knowledge' }));
    await closeWith('cancel');
    expect(wizard()).toBeUndefined();
    expect(onConnected).not.toHaveBeenCalled();
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(connectorsService.listConnections).toHaveBeenCalled();
  });

  it('treats a close without the argument as a cancel', async () => {
    await act(async () => launchRef!(DRIVE));
    await closeWith('bare');
    expect(onConnected).not.toHaveBeenCalled();
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('hands its opener the tools the run set up', async () => {
    await act(async () => launchRef!(DRIVE));
    await closeWith('tools');
    expect(onConnected).toHaveBeenCalledWith(['tool-a', 'tool-b']);
  });

  it("hands its opener a saved MCP server's tool", async () => {
    const CUSTOM_MCP = {
      key: 'custom_mcp',
      name: 'MCP server',
      auth_kind: 'mcp',
      mcp_url: null,
      publisher: 'custom',
      sync_ingestor: null,
    } as unknown as ConnectorDefinition;
    await act(async () => launchRef!(CUSTOM_MCP));
    expect(container.querySelector('[data-testid="mcp-form"]')).not.toBeNull();
    // No connection to show a summary for: the run ends on the save.
    await act(async () => mcpForm.onServerSaved!('mcp-1'));
    expect(onConnected).toHaveBeenCalledWith(['mcp-1']);
  });

  it.each(['create', 'update'] as const)(
    'uses the connection named by a personal %s and reports only newly created tools',
    async (personalAction) => {
      const custom = {
        ...DRAWIO,
        key: 'custom_mcp',
        mcp_url: null,
        publisher: 'custom',
      } as ConnectorDefinition;
      await act(async () => launchRef!(custom));
      await act(async () =>
        mcpForm.onServerSaved!('chosen', {
          connectionId: 'specific',
          personalAction,
        }),
      );
      expect(wizard()).toBe('done:specific');
      expect(
        container.querySelector<HTMLElement>('[data-testid="wizard"]')?.dataset
          .owner,
      ).toBe('');
      await closeWith('connected');
      expect(onConnected).toHaveBeenCalledWith(
        personalAction === 'create' ? ['chosen'] : [],
      );
    },
  );

  it('opens the API tool editor through its opener', async () => {
    const OPENAPI = {
      key: 'custom_openapi',
      name: 'OpenAPI',
      auth_kind: 'none',
      mcp_url: null,
      publisher: 'custom',
      sync_ingestor: null,
    } as unknown as ConnectorDefinition;
    await act(async () => launchRef!(OPENAPI));
    expect(onNavigate).toHaveBeenCalledWith('/settings/tools', {
      state: { newApiTool: true },
    });
  });

  it('hands its opener no tool after an MCP server signs in again', async () => {
    const CUSTOM_MCP = {
      key: 'custom_mcp',
      name: 'MCP server',
      auth_kind: 'mcp',
      mcp_url: null,
      publisher: 'custom',
      sync_ingestor: null,
    } as unknown as ConnectorDefinition;
    await act(async () =>
      launchRef!(CUSTOM_MCP, {
        mode: 'reconnect',
        mcpServer: { id: 'mcp-old' },
      }),
    );
    await act(async () => mcpForm.onServerSaved!('mcp-old'));
    expect(onConnected).toHaveBeenCalledWith([]);
  });

  it('summarizes the reconnected personal account even when a sibling is newer', async () => {
    const custom = {
      ...DRAWIO,
      key: 'custom_mcp',
      mcp_url: null,
      publisher: 'custom',
    } as ConnectorDefinition;
    const server_url = 'https://example.com/mcp';
    vi.mocked(connectorsService.listConnections).mockResolvedValue({
      success: true,
      connections: [
        {
          id: 'newer',
          connector_key: custom.key,
          server_url,
          updated_at: '2026-12-01',
        },
        {
          id: 'older-account',
          connector_key: custom.key,
          server_url,
          updated_at: '2026-10-01',
        },
      ],
    });
    await act(async () =>
      launchRef!(custom, {
        mode: 'reconnect',
        mcpServer: { id: 'saved-tool', server_url },
      }),
    );
    await act(async () =>
      mcpForm.onServerSaved!('saved-tool', {
        connectionId: 'older-account',
        personalAction: 'update',
      }),
    );
    expect(wizard()).toBe('done:older-account');
    expect(
      container.querySelector<HTMLElement>('[data-testid="wizard"]')?.dataset
        .owner,
    ).toBe('');
    await closeWith('connected');
    expect(onConnected).toHaveBeenCalledWith([]);
  });
  it("reconnects a team's custom sign-in server by its connection, not by the tool", async () => {
    const CUSTOM_MCP = {
      key: 'custom_mcp',
      name: 'MCP server',
      auth_kind: 'mcp_oauth',
      mcp_url: null,
      publisher: 'custom',
      sync_ingestor: null,
    } as unknown as ConnectorDefinition;
    const mcpServer = {
      id: 'tool-1',
      displayName: 'Ops MCP',
      server_url: 'https://mcp.example.com/mcp',
      transport_type: 'sse' as const,
      auth_type: 'oauth',
    };
    await act(async () =>
      launchRef!(CUSTOM_MCP, {
        mode: 'reconnect',
        connectionId: 'conn-team',
        mcpServer,
        owner: 'team',
      }),
    );
    // The server signs the team in again only when named this way; a tool
    // id would be the caller's own save, refused to an Admin.
    expect(mcpForm.server).toEqual({
      displayName: 'Ops MCP',
      server_url: 'https://mcp.example.com/mcp',
      transport_type: 'sse',
      auth_type: 'oauth',
      owner: 'team',
      connection_id: 'conn-team',
    });
    await act(async () =>
      mcpForm.onServerSaved!('tool-1', { connectionId: 'conn-team' }),
    );
    expect(wizard()).toBe('done:conn-team');

    // The person's own server reconnects by its tool, as before.
    await act(async () =>
      launchRef!(CUSTOM_MCP, {
        mode: 'reconnect',
        connectionId: 'conn-mine',
        mcpServer,
      }),
    );
    expect(mcpForm.server).toEqual(mcpServer);
  });

  it("ends a team's MCP save on the connection it names, never on the caller's own", async () => {
    const CUSTOM_MCP = {
      key: 'custom_mcp',
      name: 'MCP server',
      auth_kind: 'mcp',
      mcp_url: null,
      publisher: 'custom',
      sync_ingestor: null,
    } as unknown as ConnectorDefinition;
    // The caller's own newest sign-in to a custom server.
    vi.mocked(connectorsService.listConnections).mockResolvedValue({
      success: true,
      connections: [
        { id: 'mine', connector_key: 'custom_mcp', updated_at: '2026-11-17' },
      ],
    });
    await act(async () => launchRef!(CUSTOM_MCP));
    vi.mocked(connectorsService.listConnections).mockClear();
    await act(async () =>
      mcpForm.onServerSaved!('mcp-team', { connectionId: 'conn-team' }),
    );
    expect(wizard()).toBe('done:conn-team');
    // The summary names the new account: the lists are read again for it.
    expect(connectorsService.listConnections).toHaveBeenCalled();

    // A tool on each person's own sign-in has no connection: the run ends.
    await act(async () => launchRef!(CUSTOM_MCP));
    await act(async () =>
      mcpForm.onServerSaved!('mcp-each', { connectionId: null }),
    );
    expect(wizard()).toBeUndefined();
    expect(onConnected).toHaveBeenCalledWith(['mcp-each']);
  });
});
