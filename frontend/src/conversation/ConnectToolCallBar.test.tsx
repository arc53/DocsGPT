import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    i18n: { language: 'en' },
    t: (key: string, opts?: { name?: string; owner?: string }) =>
      [key, opts?.name, opts?.owner].filter(Boolean).join(':'),
  }),
}));

vi.mock('../api/services/connectorsService', () => ({
  default: {
    getCatalog: vi.fn().mockResolvedValue({ success: true, connectors: [] }),
    listConnections: vi
      .fn()
      .mockResolvedValue({ success: true, connections: [] }),
    getAdminsTold: (...args: unknown[]) => tellService.getAdminsTold(...args),
    tellAdmins: (...args: unknown[]) => tellService.tellAdmins(...args),
  },
}));
const tellService = vi.hoisted(() => ({
  getAdminsTold: vi.fn(),
  tellAdmins: vi.fn(),
}));

const launch = vi.fn();
const launcherOptions = vi.hoisted(() => ({
  current: {} as { onConnected?: () => void },
}));
vi.mock('../connectors/useConnectorLauncher', () => ({
  default: (options: { onConnected?: () => void } = {}) => {
    launcherOptions.current = options;
    return { launch, modals: null };
  },
}));

import connectorsReducer from '../connectors/connectorsSlice';
import ConnectToolCallBar from './ConnectToolCallBar';
import type { ToolCallsType } from './types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const call = (status: string): ToolCallsType => ({
  tool_name: 'mcp_tool',
  action_name: 'search_pages',
  call_id: 'call-1',
  arguments: {},
  status: 'awaiting_approval',
  connection_required: {
    connector_key: 'mcp:notion',
    connector_name: 'Notion',
    status,
  },
});

describe('ConnectToolCallBar', () => {
  let root: Root;
  let container: HTMLDivElement;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (
    toolCall: ToolCallsType,
    onToolAction = vi.fn(),
    connectors?: Record<string, unknown>,
  ) => {
    const store = configureStore({
      reducer: {
        connectors: connectorsReducer,
        preference: (state = { token: null }) => state,
      },
      preloadedState: connectors
        ? {
            connectors: {
              enabled: true,
              loaded: true,
              failed: false,
              catalog: [],
              connections: [],
              ...connectors,
            },
            preference: { token: null },
          }
        : undefined,
    } as Parameters<typeof configureStore>[0]);
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter initialEntries={['/c/1']}>
            <Routes>
              <Route
                path="/c/1"
                element={
                  <ConnectToolCallBar
                    toolCall={toolCall}
                    onToolAction={onToolAction}
                  />
                }
              />
              <Route path="/settings/connectors" element={<div>DRAWER</div>} />
            </Routes>
          </MemoryRouter>
        </Provider>,
      );
    });
    return onToolAction;
  };

  const button = (text: string) =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === text,
    )!;

  it('shows the server deadline on a Connect card', async () => {
    const expires_at = '2027-03-11T14:32:00Z';
    await render({ ...call('missing'), expires_at });
    expect(container.querySelector('time')?.dateTime).toBe(expires_at);
  });

  it('shows a held Skip with Undo instead of its actions', async () => {
    await render({
      ...call('missing'),
      local_decision: { decision: 'denied' },
    });
    expect(container.textContent).toContain(
      'conversation.toolApproval.state.denied',
    );
    expect(button('conversation.toolApproval.undo')).toBeDefined();
    expect(button('conversation.toolApproval.skip')).toBeUndefined();
  });

  it('a cancelled connect does not offer Continue', async () => {
    await render(call('missing'), vi.fn(), { catalog: [] });
    // The launcher reports every close, cancelled or not.
    await act(async () => launcherOptions.current.onConnected?.());
    expect(button('conversation.toolApproval.continue')).toBeUndefined();
  });

  it('offers Continue once an account for the service is connected', async () => {
    await render(call('missing'), vi.fn(), {
      connections: [
        { id: 'c9', connector_key: 'mcp:notion', status: 'connected' },
      ],
    });
    expect(button('conversation.toolApproval.continue')).toBeDefined();
  });

  it('names the service it needs', async () => {
    await render(call('missing'));
    expect(container.textContent).toContain(
      'conversation.toolApproval.connectTitle:Notion',
    );
    expect(button('conversation.toolApproval.connect:Notion')).toBeDefined();
  });

  it('skipping denies the pending call', async () => {
    const onToolAction = await render(call('missing'));
    await act(async () => button('conversation.toolApproval.skip').click());
    expect(onToolAction).toHaveBeenCalledWith('call-1', 'denied');
  });

  const TELEGRAM = {
    key: 'telegram',
    name: 'Telegram',
    icon: 'tool_telegram',
    auth_kind: 'api_key',
  };
  const ownCall = (status: string): ToolCallsType => ({
    ...call(status),
    connection_required: {
      connector_key: 'telegram',
      connector_name: 'Telegram',
      status,
      connection_id: 'conn-1',
      owner_account: false,
    },
  });

  it('reconnects your own account right here', async () => {
    launch.mockClear();
    await render(ownCall('reconnect_needed'), vi.fn(), {
      catalog: [TELEGRAM],
      connections: [{ id: 'conn-1', status: 'reconnect_needed' }],
    });
    await act(async () =>
      button('settings.connectors.status.reconnect').click(),
    );
    expect(launch).toHaveBeenCalledWith(TELEGRAM, {
      mode: 'reconnect',
      connectionId: 'conn-1',
    });
    expect(document.body.textContent).not.toContain('DRAWER');
  });

  it('offers Continue once the connection works again', async () => {
    await render(ownCall('reconnect_needed'), vi.fn(), {
      catalog: [TELEGRAM],
      connections: [{ id: 'conn-1', status: 'connected' }],
    });
    expect(button('conversation.toolApproval.continue')).toBeDefined();
  });

  it('an account that needs signing in again is healed from its drawer', async () => {
    await render(call('reconnect_needed'));
    await act(async () =>
      button('settings.connectors.status.reconnect').click(),
    );
    expect(document.body.textContent).toContain('DRAWER');
  });

  it('asks you to sign in again, not to connect, for a reconnect', async () => {
    await render(ownCall('reconnect_needed'), vi.fn(), {
      catalog: [TELEGRAM],
      connections: [{ id: 'conn-1', status: 'reconnect_needed' }],
    });
    expect(container.textContent).toContain(
      'settings.connectors.health.pickerNotice:Telegram',
    );
    expect(container.textContent).not.toContain(
      'conversation.toolApproval.connectTitle',
    );
    expect(button('settings.connectors.status.reconnect')).toBeDefined();
    expect(
      button('conversation.toolApproval.connect:Telegram'),
    ).toBeUndefined();
  });

  it('names the call and its state in the shared card header', async () => {
    await render(call('missing'));
    expect(container.textContent).toContain(
      'conversation.toolApproval.title:Notion',
    );
    expect(container.textContent).toContain(
      'conversation.toolApproval.state.notConnected',
    );
  });

  it('says the service is connected once it is', async () => {
    await render(call('missing'), vi.fn(), {
      connections: [
        { id: 'c9', connector_key: 'mcp:notion', status: 'connected' },
      ],
    });
    expect(container.textContent).toContain(
      'conversation.toolApproval.connectedTitle:Notion',
    );
    expect(container.textContent).toContain(
      'settings.connectors.status.connected',
    );
  });

  it('never says "your this service account" without a name', async () => {
    await render({
      ...call('missing'),
      connection_required: {
        connector_key: null,
        connector_name: null,
        status: 'missing',
      },
    });
    expect(container.textContent).toContain(
      'conversation.toolApproval.connectTitleGeneric',
    );
    expect(button('settings.connectors.status.connect')).toBeDefined();
  });

  const ownerCall = (owner_name?: string): ToolCallsType => ({
    ...call('reconnect_needed'),
    tool_name: 'github',
    action_name: 'create_issue',
    connection_required: {
      connector_key: 'github',
      connector_name: 'GitHub',
      status: 'reconnect_needed',
      owner_account: true,
      ...(owner_name ? { owner_name } : {}),
    },
  });

  it("asks for the owner on the owner's broken account, Skip only", async () => {
    await render(ownerCall('lena@example.com'), vi.fn(), {
      // Even with an account of your own, the call runs on the owner's.
      connections: [{ id: 'c9', connector_key: 'github', status: 'connected' }],
    });
    expect(container.textContent).toContain(
      'conversation.toolApproval.ownerReconnect:GitHub:lena@example.com',
    );
    const labels = Array.from(container.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    expect(labels).toEqual(['conversation.toolApproval.skip']);
  });

  it('falls back to generic owner copy without the owner name', async () => {
    await render(ownerCall());
    expect(container.textContent).toContain(
      'conversation.toolApproval.ownerReconnectGeneric',
    );
    expect(button('conversation.toolApproval.skip')).toBeDefined();
    expect(button('settings.connectors.status.reconnect')).toBeUndefined();
  });
  const teamCall = (admins_told_at: string | null = null): ToolCallsType => ({
    ...call('reconnect_needed'),
    tool_name: 'google_drive',
    action_name: 'search_files',
    connection_required: {
      connector_key: 'google_drive',
      connector_name: 'Google Drive',
      status: 'reconnect_needed',
      owner_account: true,
      owner_name: 'Team Customer Support',
      team_connection_id: 'team-drive',
      admins_told_at,
    },
  });

  it("lets a member tell the Admins about the team's broken account, once", async () => {
    tellService.getAdminsTold
      .mockReset()
      .mockResolvedValue({ success: true, told_at: null });
    tellService.tellAdmins.mockReset().mockResolvedValue({
      success: true,
      told: true,
      told_at: '2026-11-29T09:12:00+00:00',
    });
    await render(teamCall());
    expect(tellService.getAdminsTold).toHaveBeenCalledWith('team-drive', null);
    const labels = Array.from(container.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    expect(labels).toEqual([
      'conversation.toolApproval.skip',
      'conversation.toolApproval.tellAdmins',
    ]);
    await act(async () =>
      button('conversation.toolApproval.tellAdmins').click(),
    );
    expect(tellService.tellAdmins).toHaveBeenCalledWith('team-drive', null);
    expect(container.textContent).toContain(
      'conversation.toolApproval.adminsTold',
    );
    expect(button('conversation.toolApproval.tellAdmins')).toBeUndefined();
  });

  it('says when the Admins were told, also after a reload', async () => {
    // The card was saved before anyone told them; the server knows better.
    tellService.getAdminsTold.mockReset().mockResolvedValue({
      success: true,
      told_at: '2026-11-29T09:12:00+00:00',
    });
    await render(teamCall());
    expect(container.textContent).toContain(
      'conversation.toolApproval.adminsTold',
    );
    expect(button('conversation.toolApproval.tellAdmins')).toBeUndefined();
  });

  it('shows the time the card was saved with until the server answers', async () => {
    tellService.getAdminsTold
      .mockReset()
      .mockReturnValue(new Promise(() => undefined));
    // An hour ago: a saved tell holds for a day.
    await render(teamCall(new Date(Date.now() - 3_600_000).toISOString()));
    expect(container.textContent).toContain(
      'conversation.toolApproval.adminsTold',
    );
  });

  it('keeps Tell the Admins when telling them failed', async () => {
    tellService.getAdminsTold
      .mockReset()
      .mockResolvedValue({ success: true, told_at: null });
    tellService.tellAdmins.mockReset().mockResolvedValue({ success: false });
    await render(teamCall());
    await act(async () =>
      button('conversation.toolApproval.tellAdmins').click(),
    );
    expect(button('conversation.toolApproval.tellAdmins')).toBeDefined();
    expect(container.textContent).not.toContain(
      'conversation.toolApproval.adminsTold',
    );
  });
});
