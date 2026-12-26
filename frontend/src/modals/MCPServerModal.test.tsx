import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

const { events } = vi.hoisted(() => ({ events: { recent: [] as unknown[] } }));
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      notifications: { recentEvents: events.recent },
      preference: {},
    }),
  useDispatch: () => vi.fn(),
}));
vi.mock('../preferences/preferenceSlice', () => ({
  selectToken: () => 'token',
}));
vi.mock('../notifications/notificationsSlice', () => ({
  selectRecentEvents: (state: { notifications: { recentEvents: unknown[] } }) =>
    state.notifications.recentEvents,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts || typeof opts !== 'object') return key;
      const { defaultValue: _d, interpolation: _i, ...rest } = opts;
      void _d;
      void _i;
      return Object.keys(rest).length ? `${key}:${JSON.stringify(rest)}` : key;
    },
  }),
}));

const testMCPConnection = vi.fn();
const saveMCPServer = vi.fn();
const cancelMCPOAuth = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    testMCPConnection: (...args: unknown[]) => testMCPConnection(...args),
    saveMCPServer: (...args: unknown[]) => saveMCPServer(...args),
    cancelMCPOAuth: (...args: unknown[]) => cancelMCPOAuth(...args),
  },
}));

import MCPServerModal from './MCPServerModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const server = {
  id: 'tool-1',
  displayName: 'Carrier Rates MCP',
  server_url: 'https://mcp.dana-tools.dev/sse',
  transport_type: undefined as string | undefined,
  auth_type: 'api_key',
  timeout: 30,
  oauth_scopes: '',
  has_encrypted_credentials: true,
  access: 'owner',
  owner_label: null as string | null,
};

const json = (body: unknown, ok = true, status = 200) =>
  Promise.resolve({ ok, status, json: () => Promise.resolve(body) });

describe('MCPServerModal', () => {
  let container: HTMLDivElement;
  let root: Root;
  const onServerSaved = vi.fn();

  beforeEach(() => {
    testMCPConnection.mockReset();
    saveMCPServer.mockReset();
    onServerSaved.mockReset();
    cancelMCPOAuth.mockReset().mockResolvedValue({});
    events.recent = [];
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    vi.restoreAllMocks();
  });

  const renderServer = async (shown: typeof server) => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <MCPServerModal
            modalState="ACTIVE"
            setModalState={() => {}}
            server={shown}
            onServerSaved={onServerSaved}
          />
        </MemoryRouter>,
      );
    });
  };
  const render = (overrides: Partial<typeof server> = {}) =>
    renderServer({ ...server, ...overrides });

  const text = () => document.body.textContent ?? '';
  const button = (label: string) =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button'),
    ).find((b) => b.textContent === label)!;
  const typeInto = async (input: HTMLInputElement, value: string) => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set?.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };
  const urlInput = () =>
    document.body.querySelector<HTMLInputElement>(
      'input[placeholder="https://example.com/mcp"]',
    )!;

  describe('adding a matching personal server', () => {
    const adding = {
      ...server,
      id: '',
      auth_type: 'none',
      has_encrypted_credentials: false,
    };
    const match = {
      id: 'saved-1',
      display_name: 'Earlier rates',
      server_url: server.server_url,
    };
    const conflict = (matches = [match]) =>
      json({ success: false, code: 'mcp_server_exists', matches }, false, 409);
    const click = async (label: string) =>
      act(async () => button(`settings.tools.mcp.${label}`).click());
    const testAndSave = async () => {
      testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
      await renderServer(adding);
      await click('test');
      await click('save');
    };

    it('shows the name and address, then creates separately without an id', async () => {
      saveMCPServer
        .mockReturnValueOnce(conflict())
        .mockReturnValueOnce(
          json({ success: true, id: 'new', connection_id: 'fresh' }),
        );
      await testAndSave();
      expect(text()).toContain(match.display_name);
      expect(text()).toContain(match.server_url);
      expect(saveMCPServer).toHaveBeenCalledTimes(1);
      await click('duplicate.create');
      const [initial, chosen] = saveMCPServer.mock.calls;
      expect(chosen[0]).toEqual({ ...initial[0], on_duplicate: 'create' });
      expect(chosen[0]).not.toHaveProperty('id');
      expect(onServerSaved).toHaveBeenCalledWith('new', {
        connectionId: 'fresh',
        personalAction: 'create',
      });
    });

    it('requires the exact target even when the matches share a name', async () => {
      saveMCPServer
        .mockReturnValueOnce(conflict([match, { ...match, id: 'saved-2' }]))
        .mockReturnValueOnce(json({ success: true, id: 'saved-2' }));
      await testAndSave();
      const update = button('settings.tools.mcp.duplicate.update');
      expect(update.disabled).toBe(true);
      expect(text()).toContain('saved-1');
      expect(text()).toContain('saved-2');
      const radios =
        document.querySelectorAll<HTMLButtonElement>('[role="radio"]');
      await act(async () => radios[1].click());
      await click('duplicate.update');
      const payload = saveMCPServer.mock.calls[1][0];
      expect(payload).toMatchObject({ id: 'saved-2', on_duplicate: 'update' });
      expect(payload).not.toHaveProperty('status');
      expect(onServerSaved).toHaveBeenCalledWith('saved-2', {
        connectionId: null,
        personalAction: 'update',
      });
    });

    it('cancels without saving a choice and keeps the form as entered', async () => {
      saveMCPServer.mockReturnValue(conflict());
      await testAndSave();
      expect(text()).toContain(match.display_name);
      await act(async () => button('cancel').click());
      expect(text()).not.toContain(match.display_name);
      expect(urlInput().value).toBe(match.server_url);
      expect(saveMCPServer).toHaveBeenCalledTimes(1);
      await click('save');
      expect(saveMCPServer.mock.calls[1][0]).not.toHaveProperty('on_duplicate');
    });

    it.each(['none', 'oauth'])(
      'keeps Test from superseding a pending %s save and allows retry on failure',
      async (auth_type) => {
        vi.spyOn(window, 'open').mockReturnValue(null);
        testMCPConnection.mockReturnValue(json({ success: true }));
        let finish!: (result: unknown) => void;
        saveMCPServer.mockReturnValueOnce(
          new Promise((resolve) => {
            finish = resolve;
          }),
        );
        await renderServer({ ...adding, auth_type });
        await click('test');
        await click('save');
        expect(saveMCPServer).toHaveBeenCalledTimes(1);
        expect(button('settings.tools.mcp.test').disabled).toBe(true);
        await click('test');
        expect(testMCPConnection).toHaveBeenCalledTimes(1);

        await act(async () =>
          finish(await json({ success: false }, false, 500)),
        );
        expect(button('settings.tools.mcp.test').disabled).toBe(false);
        expect(button('settings.tools.mcp.save').disabled).toBe(false);
        await click('test');
        expect(testMCPConnection).toHaveBeenCalledTimes(2);
      },
    );

    it.each(['cancel', 'switch'])(
      'ignores a save finishing after %s and allows testing another server',
      async (action) => {
        let finish!: (result: unknown) => void;
        saveMCPServer.mockReturnValueOnce(
          new Promise((resolve) => {
            finish = resolve;
          }),
        );
        await testAndSave();
        if (action === 'cancel') await click('cancel');
        await renderServer({
          ...adding,
          server_url: 'https://next.example/mcp',
        });
        await click('test');
        await act(async () => finish(await json({ success: true, id: 'old' })));
        expect(onServerSaved).not.toHaveBeenCalled();
        expect(urlInput().value).toBe('https://next.example/mcp');
        expect(button('settings.tools.mcp.save').disabled).toBe(false);
      },
    );

    it('discards a late save conflict after a newer address has been tested', async () => {
      let resolve!: (result: unknown) => void;
      saveMCPServer.mockReturnValueOnce(
        new Promise((done) => {
          resolve = done;
        }),
      );
      await testAndSave();
      await typeInto(urlInput(), 'https://other.example/mcp');
      expect(button('settings.tools.mcp.save').disabled).toBe(true);
      await click('test');
      await act(async () => resolve(await conflict()));
      expect(text()).not.toContain('settings.tools.mcp.duplicate.title');
      expect(text()).not.toContain('settings.tools.mcp.errors.saveFailed');
      expect(button('settings.tools.mcp.save').disabled).toBe(false);
    });

    it('ignores an older test that answers after the newly opened form', async () => {
      let resolve!: (result: unknown) => void;
      testMCPConnection
        .mockReturnValueOnce(
          new Promise((done) => {
            resolve = done;
          }),
        )
        .mockReturnValueOnce(json({ success: true, message: 'Latest result' }));
      await renderServer(adding);
      await click('test');
      await click('cancel');
      await renderServer({ ...adding, server_url: 'https://next.example/mcp' });
      await click('test');
      await act(async () =>
        resolve(await json({ success: false, message: 'Old result' })),
      );
      expect(text()).toContain('Latest result');
      expect(text()).not.toContain('Old result');
      expect(button('settings.tools.mcp.save').disabled).toBe(false);
    });

    it('asks before OAuth and carries the selected id from Test to Save only for that address', async () => {
      vi.spyOn(window, 'open').mockReturnValue(null);
      testMCPConnection
        .mockReturnValueOnce(conflict())
        .mockReturnValueOnce(json({ success: true }))
        .mockReturnValueOnce(json({ success: true }));
      saveMCPServer.mockReturnValue(json({ success: false }, false, 400));
      await renderServer({ ...adding, auth_type: 'oauth' });
      await click('test');
      expect(text()).toContain(match.display_name);
      expect(saveMCPServer).not.toHaveBeenCalled();
      await click('duplicate.update');
      await click('save');
      const selection = { id: match.id, on_duplicate: 'update' };
      expect(testMCPConnection.mock.calls[1][0]).toMatchObject(selection);
      expect(saveMCPServer.mock.calls[0][0]).toMatchObject(selection);
      await typeInto(urlInput(), 'https://next.example/mcp');
      await click('test');
      await click('save');
      expect(testMCPConnection.mock.calls[2][0]).not.toHaveProperty('id');
      expect(saveMCPServer.mock.calls[1][0]).not.toHaveProperty('on_duplicate');
    });

    it('can dismiss the OAuth choice before any second request', async () => {
      vi.spyOn(window, 'open').mockReturnValue(null);
      testMCPConnection.mockReturnValueOnce(conflict());
      await renderServer({ ...adding, auth_type: 'oauth' });
      await click('test');
      expect(text()).toContain('settings.tools.mcp.duplicate.title');
      await act(async () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      expect(text()).not.toContain('settings.tools.mcp.duplicate.title');
      expect(urlInput().value).toBe(match.server_url);
      expect(testMCPConnection).toHaveBeenCalledTimes(1);
      expect(saveMCPServer).not.toHaveBeenCalled();
    });

    it('ignores a cancelled OAuth conflict that arrives after the next test', async () => {
      vi.spyOn(window, 'open').mockReturnValue(null);
      let resolve!: (result: unknown) => void;
      testMCPConnection
        .mockReturnValueOnce(
          new Promise((done) => {
            resolve = done;
          }),
        )
        .mockReturnValueOnce(
          json({ success: true, message: 'Current sign-in' }),
        );
      await renderServer({ ...adding, auth_type: 'oauth' });
      await click('test');
      await typeInto(urlInput(), 'https://next.example/mcp');
      await click('test');
      await act(async () => resolve(await conflict()));
      expect(text()).toContain('Current sign-in');
      expect(text()).not.toContain('settings.tools.mcp.duplicate.title');
      expect(saveMCPServer).not.toHaveBeenCalled();
    });

    it('starts a fresh OAuth test if another tab saved the address after Test', async () => {
      vi.spyOn(window, 'open').mockReturnValue(null);
      testMCPConnection
        .mockReturnValueOnce(json({ success: true }))
        .mockReturnValueOnce(json({ requires_oauth: true, task_id: 'fresh' }));
      saveMCPServer.mockReturnValueOnce(conflict());
      await renderServer({ ...adding, auth_type: 'oauth' });
      await click('test');
      await click('save');
      await click('duplicate.create');
      expect(testMCPConnection.mock.calls[1][0]).toMatchObject({
        on_duplicate: 'create',
        config: { oauth_task_id: '' },
      });
      expect(button('settings.tools.mcp.save').disabled).toBe(true);
      expect(saveMCPServer).toHaveBeenCalledTimes(1);
      await click('cancel');
      expect(cancelMCPOAuth).toHaveBeenCalledWith('fresh', 'token');
    });

    it('rejects matches that do not belong to the submitted address', async () => {
      saveMCPServer.mockReturnValueOnce(
        conflict([{ ...match, server_url: 'https://other.example/mcp' }]),
      );
      await testAndSave();
      expect(text()).not.toContain(match.display_name);
      expect(saveMCPServer).toHaveBeenCalledTimes(1);
      expect(onServerSaved).not.toHaveBeenCalled();
    });
  });

  it('tells an editor whose tool it is and that their entry replaces it for everyone', async () => {
    await render({ access: 'editor', owner_label: 'Lena Fischer' });
    expect(text()).toContain(
      'settings.tools.mcp.sharedByEditor:{"owner":"Lena Fischer"}',
    );
    // Informative, not announced: an info Alert with role="note".
    const note = Array.from(
      document.body.querySelectorAll<HTMLElement>('[data-slot="alert"]'),
    ).find((a) =>
      a.textContent?.includes('settings.tools.mcp.sharedCredentialsNotice'),
    );
    expect(note?.getAttribute('role')).toBe('note');
    expect(note?.dataset.variant).toBe('info');
  });

  it('masks the API key and bearer token fields', async () => {
    await render();
    const key = document.body.querySelector<HTMLInputElement>(
      'input[placeholder="settings.tools.mcp.placeholders.apiKey"]',
    );
    expect(key?.type).toBe('password');
    expect(key?.value).toBe('');
  });

  it('falls back to "a teammate" without an owner label', async () => {
    await render({ access: 'editor', owner_label: null });
    expect(text()).toContain(
      'settings.tools.mcp.sharedByEditor:{"owner":"settings.tools.mcp.aTeammate"}',
    );
  });

  it("shows no sharing notices on the caller's own tool", async () => {
    await render();
    expect(text()).not.toContain('settings.tools.mcp.sharedByEditor');
    expect(text()).not.toContain('settings.tools.mcp.sharedCredentialsNotice');
  });

  it('hints that a saved key is kept when left empty', async () => {
    await render();
    expect(text()).toContain('settings.tools.mcp.savedKeyHint');
  });

  it('tests with the saved key while the server is unchanged', async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    await render();
    await act(async () => button('settings.tools.mcp.test').click());
    expect(testMCPConnection).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'tool-1' }),
      'token',
    );
  });

  it.each(['none', 'oauth'])(
    'returns the saved account for an explicit %s reconnect',
    async (auth_type) => {
      vi.spyOn(window, 'open').mockReturnValue(null);
      testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
      saveMCPServer.mockReturnValue(
        json({
          success: true,
          id: server.id,
          connection_id: 'older-account',
        }),
      );
      await render({ auth_type, has_encrypted_credentials: false });
      await act(async () => button('settings.tools.mcp.test').click());
      await act(async () => button('settings.tools.mcp.save').click());
      expect(saveMCPServer.mock.calls[0][0]).not.toHaveProperty('on_duplicate');
      expect(onServerSaved).toHaveBeenCalledWith(server.id, {
        connectionId: 'older-account',
        personalAction: 'update',
      });
    },
  );

  it('warns and requires a new key when the server host changes', async () => {
    await render({ access: 'editor', owner_label: 'Lena' });
    await typeInto(urlInput(), 'https://evil.example.com/sse');
    expect(text()).toContain(
      'settings.tools.mcp.serverChangedNotice:{"credential":"settings.tools.mcp.credentialNames.apiKey"}',
    );
    expect(text()).not.toContain('settings.tools.mcp.savedKeyHint');
    await act(async () => button('settings.tools.mcp.test').click());
    expect(testMCPConnection).not.toHaveBeenCalled();
    expect(text()).toContain('settings.tools.mcp.errors.apiKeyRequired');
  });

  it.each([
    ['a downgrade to http', 'http://mcp.dana-tools.dev/sse'],
    ['another port', 'https://mcp.dana-tools.dev:8443/sse'],
  ])('clears the saved key for %s', async (_label, url) => {
    await render();
    await typeInto(urlInput(), url);
    expect(text()).toContain('settings.tools.mcp.serverChangedNotice');
  });

  it('keeps the saved key when only the default port is spelled out', async () => {
    await render();
    await typeInto(urlInput(), 'https://mcp.dana-tools.dev:443/v2/sse');
    expect(text()).not.toContain('settings.tools.mcp.serverChangedNotice');
  });

  it('keeps the saved key for a path-only change on the same host', async () => {
    await render();
    await typeInto(urlInput(), 'https://mcp.dana-tools.dev/v2/sse');
    expect(text()).not.toContain('settings.tools.mcp.serverChangedNotice');
  });

  it("shows the server's save error in the error Alert", async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    saveMCPServer.mockReturnValue(
      json({ success: false, message: 'Invalid server URL' }, false, 400),
    );
    await render();
    await act(async () => button('settings.tools.mcp.test').click());
    await act(async () => button('settings.tools.mcp.save').click());
    expect(text()).toContain('Invalid server URL');
  });

  it('keeps a shared OAuth server read-only for an editor', async () => {
    await render({
      access: 'editor',
      owner_label: 'Lena',
      auth_type: 'oauth',
      has_encrypted_credentials: false,
    });
    expect(text()).toContain('settings.tools.mcp.sharedOAuthOwnerOnly');
    expect(urlInput().disabled).toBe(true);
    expect(button('settings.tools.mcp.transports.auto').disabled).toBe(true);
    expect(button('settings.tools.mcp.test')).toBeUndefined();
    const save = button('settings.tools.mcp.save');
    expect(save.disabled).toBe(true);
    await act(async () => save.click());
    expect(saveMCPServer).not.toHaveBeenCalled();
  });

  it('keeps OAuth reconnect for the owner', async () => {
    await render({ auth_type: 'oauth', has_encrypted_credentials: false });
    expect(urlInput().disabled).toBe(false);
    // The footer's Quiet extra, with Test's glyph.
    const test = button('settings.tools.mcp.test');
    expect(test.dataset.variant).toBe('ghost');
    expect(test.querySelector('svg.lucide-plug-zap')).not.toBeNull();
    expect(text()).not.toContain('settings.tools.mcp.sharedOAuthOwnerOnly');
  });

  const alerts = () =>
    Array.from(
      document.body.querySelectorAll<HTMLElement>('[data-slot="alert"]'),
    );
  const alertWith = (key: string) =>
    alerts().find((a) => a.textContent?.includes(key));
  const advancedToggle = () =>
    button('settings.tools.mcp.advanced') as HTMLButtonElement | undefined;
  const timeoutInput = () =>
    document.body.querySelector<HTMLInputElement>('input[type="number"]');

  it.each(['auto', 'http', 'sse'])(
    'opens, tests and saves the %s transport',
    async (transport) => {
      testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
      saveMCPServer.mockReturnValue(json({ success: true, id: server.id }));
      await render({
        transport_type: transport === 'auto' ? undefined : transport,
      });
      await act(async () => advancedToggle()!.click());
      expect(
        button(`settings.tools.mcp.transports.${transport}`),
      ).toBeDefined();
      await act(async () => button('settings.tools.mcp.test').click());
      await act(async () => button('settings.tools.mcp.save').click());
      for (const api of [testMCPConnection, saveMCPServer]) {
        expect(api.mock.calls[0][0]).toMatchObject({
          id: server.id,
          config: { server_url: server.server_url, transport_type: transport },
        });
        // The saved header name can be encrypted with the key. The default
        // for new servers must not replace it during a transport change.
        expect(api.mock.calls[0][0].config).not.toHaveProperty(
          'api_key_header',
        );
      }
    },
  );

  it('allows replacing the saved key header when reconnecting', async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    saveMCPServer.mockReturnValue(json({ success: true, id: server.id }));
    await render({ transport_type: 'sse' });
    const header = document.body.querySelector<HTMLInputElement>(
      'input[placeholder="settings.tools.mcp.placeholders.savedHeader"]',
    );
    expect(header).not.toBeNull();
    await typeInto(header!, 'X-Workspace-Key');
    await act(async () => button('settings.tools.mcp.test').click());
    await act(async () => button('settings.tools.mcp.save').click());
    for (const api of [testMCPConnection, saveMCPServer]) {
      expect(api.mock.calls[0][0].config).toMatchObject({
        transport_type: 'sse',
        api_key_header: 'X-Workspace-Key',
      });
    }
  });

  it.each([
    ['a server that may need SSE', 'auto', 'try_sse_transport', true],
    ['no advice from the server', 'auto', undefined, false],
    ['an unknown hint', 'auto', 'something_else', false],
  ])(
    'words the hint of a failed test: %s',
    async (_name, transport, hint, shown) => {
      testMCPConnection.mockReturnValue(
        json({ success: false, message: 'Connection test failed', hint }),
      );
      await render({ transport_type: transport });
      await act(async () => button('settings.tools.mcp.test').click());
      const failed = alertWith('Connection test failed')!;
      expect(failed.dataset.variant).toBe('destructive');
      expect(failed.textContent?.includes('settings.tools.mcp.sseHint')).toBe(
        shown,
      );
      // It names the option as the picker labels it.
      if (shown)
        expect(failed.textContent).toContain(
          'settings.tools.mcp.transports.sse',
        );
    },
  );

  it('words the hint of a failed save until another transport is picked', async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    saveMCPServer.mockReturnValue(
      json(
        {
          success: false,
          error: 'Failed to save MCP server',
          hint: 'try_sse_transport',
        },
        false,
        500,
      ),
    );
    await render();
    await act(async () => button('settings.tools.mcp.test').click());
    await act(async () => button('settings.tools.mcp.save').click());
    expect(
      alertWith('settings.tools.mcp.errors.saveFailed')?.textContent,
    ).toContain('settings.tools.mcp.sseHint');
    await act(async () => advancedToggle()!.click());
    await act(async () => {
      button('settings.tools.mcp.transports.auto').dispatchEvent(
        new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }),
      );
    });
    await act(async () =>
      document.querySelectorAll<HTMLElement>('[role="option"]')[2].click(),
    );
    expect(text()).not.toContain('settings.tools.mcp.sseHint');
  });

  it('words the hint of a sign-in that ended without a connection', async () => {
    testMCPConnection.mockReturnValue(
      json({ requires_oauth: true, task_id: 'task-1' }),
    );
    vi.spyOn(window, 'open').mockReturnValue(null);
    // One object: a new one reopens the form and clears the result.
    const shown = {
      ...server,
      auth_type: 'oauth',
      has_encrypted_credentials: false,
    };
    await renderServer(shown);
    await act(async () => button('settings.tools.mcp.test').click());
    events.recent = [
      {
        id: 'evt-1',
        type: 'mcp.oauth.failed',
        scope: { id: 'task-1' },
        payload: { error: 'OAuth failed: 501', hint: 'try_sse_transport' },
      },
    ];
    await renderServer(shown);
    expect(alertWith('OAuth failed: 501')?.textContent).toContain(
      'settings.tools.mcp.sseHint',
    );
  });

  it('requires a new test after changing the transport', async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    await render({ transport_type: 'sse' });
    await act(async () => button('settings.tools.mcp.test').click());
    expect(button('settings.tools.mcp.save').disabled).toBe(false);
    await act(async () => advancedToggle()!.click());
    await act(async () => {
      button('settings.tools.mcp.transports.sse').dispatchEvent(
        new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }),
      );
    });
    const options = Array.from(
      document.querySelectorAll<HTMLElement>('[role="option"]'),
    );
    expect(options.map((el) => el.textContent)).toEqual([
      'settings.tools.mcp.transports.auto',
      'settings.tools.mcp.transports.http',
      'settings.tools.mcp.transports.sse',
    ]);
    await act(async () => options[0].click());
    expect(button('settings.tools.mcp.save').disabled).toBe(true);
    await act(async () => button('settings.tools.mcp.test').click());
    expect(testMCPConnection.mock.calls[1][0].config.transport_type).toBe(
      'auto',
    );
  });

  it('labels the Advanced toggle with a real key, above the fields it reveals', async () => {
    await render();
    expect(text()).not.toContain('modals.uploadDoc');
    const toggle = advancedToggle();
    expect(toggle).toBeDefined();
    expect(toggle!.getAttribute('aria-expanded')).toBe('false');
    // Folded: the fields wait in a closed, inert Collapsible.
    const body = document.getElementById(
      toggle!.getAttribute('aria-controls')!,
    )!;
    expect(body.dataset.state).toBe('closed');
    expect(body.hasAttribute('inert')).toBe(true);
    expect(body.contains(timeoutInput())).toBe(true);
    const chevron = toggle!.querySelector('svg');
    expect(chevron?.getAttribute('class')).not.toContain('rotate-90');

    await act(async () => toggle!.click());
    expect(toggle!.getAttribute('aria-expanded')).toBe('true');
    expect(body.dataset.state).toBe('open');
    expect(chevron?.getAttribute('class')).toContain('rotate-90');
    const input = timeoutInput()!;
    // The toggle comes first, then the fields it opened.
    expect(
      toggle!.compareDocumentPosition(input) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("doesn't repeat the server name label as its placeholder", async () => {
    await render();
    const nameInput = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input'),
    ).find((i) => i.value === 'Carrier Rates MCP')!;
    expect(nameInput.getAttribute('placeholder')).not.toBe(
      'settings.tools.mcp.serverName',
    );
  });

  it('says Save needs a successful test until one passes', async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    await render();
    expect(button('settings.tools.mcp.save').disabled).toBe(true);
    expect(text()).toContain('settings.tools.mcp.testBeforeSave');
    await act(async () => button('settings.tools.mcp.test').click());
    expect(button('settings.tools.mcp.save').disabled).toBe(false);
    expect(text()).not.toContain('settings.tools.mcp.testBeforeSave');
  });

  it('lists discovered tools as ListRows under a counted heading', async () => {
    testMCPConnection.mockReturnValue(
      json({
        success: true,
        message: 'Connected',
        tools: [
          { name: 'get_rates', description: 'Carrier rates by lane' },
          { name: 'book_load' },
        ],
      }),
    );
    await render();
    await act(async () => button('settings.tools.mcp.test').click());
    expect(text()).toContain(
      'settings.tools.mcp.discoveredTools:{"count":2,"formatted":"2"}',
    );
    const rows = document.body.querySelectorAll(
      '[data-slot="list-rows"] [data-slot="list-row"]',
    );
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('get_rates');
    expect(rows[0].textContent).toContain('Carrier rates by lane');
    expect(alertWith('Connected')?.dataset.variant).toBe('success');
  });

  it('puts the save error at the top of the body', async () => {
    testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
    saveMCPServer.mockReturnValue(
      json({ success: false, message: 'Invalid server URL' }, false, 400),
    );
    await render();
    await act(async () => button('settings.tools.mcp.test').click());
    await act(async () => button('settings.tools.mcp.save').click());
    const error = alertWith('Invalid server URL')!;
    expect(error.dataset.variant).toBe('destructive');
    expect(error.parentElement?.firstElementChild).toBe(error);
  });

  it('shows the OAuth wait as info and a blocked popup as a warning', async () => {
    testMCPConnection.mockReturnValue(
      json({ requires_oauth: true, task_id: 'task-1' }),
    );
    vi.spyOn(window, 'open').mockReturnValue(null);
    await render({ auth_type: 'oauth', has_encrypted_credentials: false });
    await act(async () => button('settings.tools.mcp.test').click());
    expect(
      alertWith('settings.tools.mcp.oauthInProgress')?.dataset.variant,
    ).toBe('info');

    events.recent = [
      {
        id: 'evt-1',
        type: 'mcp.oauth.awaiting_redirect',
        scope: { id: 'task-1' },
        payload: { authorization_url: 'https://auth.example.com/authorize' },
      },
    ];
    await render({ auth_type: 'oauth', has_encrypted_credentials: false });
    const blocked = alertWith('settings.tools.mcp.oauthPopupBlocked')!;
    expect(blocked.dataset.variant).toBe('warning');
    expect(blocked.textContent).toContain('settings.tools.mcp.openAuthPage');
  });

  it('opens the sign-in window inside the click and points it at the provider later', async () => {
    let answer: (value: unknown) => void = () => undefined;
    testMCPConnection.mockReturnValue(
      new Promise((resolve) => (answer = resolve)),
    );
    const popup = { closed: false, close: vi.fn(), location: { href: '' } };
    const open = vi
      .spyOn(window, 'open')
      .mockReturnValue(popup as unknown as Window);
    await render({ auth_type: 'oauth', has_encrypted_credentials: false });
    act(() => button('settings.tools.mcp.test').click());
    // Opened before the server answered: still the click's own gesture.
    expect(open).toHaveBeenCalledTimes(1);
    expect(open.mock.calls[0][0]).toBe('about:blank');

    await act(async () =>
      answer({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({ requires_oauth: true, task_id: 'task-1' }),
      }),
    );
    events.recent = [
      {
        id: 'evt-1',
        type: 'mcp.oauth.awaiting_redirect',
        scope: { id: 'task-1' },
        payload: { authorization_url: 'https://auth.example.com/authorize' },
      },
    ];
    await render({ auth_type: 'oauth', has_encrypted_credentials: false });
    expect(popup.location.href).toBe('https://auth.example.com/authorize');
    expect(open).toHaveBeenCalledTimes(1);
  });

  it('signs a saved server in again by its id, lists its tools and saves with the finished sign-in', async () => {
    testMCPConnection.mockReturnValue(
      json({ requires_oauth: true, task_id: 'task-1' }),
    );
    saveMCPServer.mockReturnValue(json({ success: true, id: 'tool-1' }));
    const popup = { closed: false, close: vi.fn(), location: { href: '' } };
    vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    // The same server on every render: a new one would reset the form.
    const shown = {
      ...server,
      auth_type: 'oauth',
      transport_type: 'sse',
      has_encrypted_credentials: false,
    };
    await renderServer(shown);
    await act(async () => button('settings.tools.mcp.test').click());
    expect(testMCPConnection.mock.calls[0][0]).toMatchObject({
      id: 'tool-1',
      config: { transport_type: 'sse' },
    });
    events.recent = [
      {
        id: 'evt-2',
        type: 'mcp.oauth.completed',
        scope: { id: 'task-1' },
        payload: { tools: [{ name: 'get_rates' }], tools_count: 1 },
      },
    ];
    await renderServer(shown);
    expect(popup.close).toHaveBeenCalled();
    expect(
      alertWith('settings.tools.mcp.oauthCompleted')?.dataset.variant,
    ).toBe('success');
    expect(text()).toContain('get_rates');
    await act(async () => button('settings.tools.mcp.save').click());
    expect(saveMCPServer.mock.calls[0][0]).toMatchObject({
      id: 'tool-1',
      config: { oauth_task_id: 'task-1', transport_type: 'sse' },
    });
  });

  it('opens a blocked sign-in from its link and closes that window when the sign-in ends', async () => {
    testMCPConnection.mockReturnValue(
      json({ requires_oauth: true, task_id: 'task-1' }),
    );
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    const shown = {
      ...server,
      auth_type: 'oauth',
      has_encrypted_credentials: false,
    };
    await renderServer(shown);
    await act(async () => button('settings.tools.mcp.test').click());
    events.recent = [
      {
        id: 'evt-1',
        type: 'mcp.oauth.awaiting_redirect',
        scope: { id: 'task-1' },
        payload: { authorization_url: 'https://auth.example.com/authorize' },
      },
    ];
    await renderServer(shown);
    const popup = { closed: false, close: vi.fn(), location: { href: '' } };
    open.mockReturnValue(popup as unknown as Window);
    const link = alertWith(
      'settings.tools.mcp.oauthPopupBlocked',
    )!.querySelector('a')!;
    await act(async () => link.click());
    expect(open).toHaveBeenLastCalledWith(
      'https://auth.example.com/authorize',
      expect.any(String),
      expect.any(String),
    );
    events.recent = [
      {
        id: 'evt-2',
        type: 'mcp.oauth.completed',
        scope: { id: 'task-1' },
        payload: {},
      },
      ...events.recent,
    ];
    await renderServer(shown);
    expect(popup.close).toHaveBeenCalled();
  });

  it('stops the sign-in on the server when the form is cancelled', async () => {
    testMCPConnection.mockReturnValue(
      json({ requires_oauth: true, task_id: 'task-1' }),
    );
    vi.spyOn(window, 'open').mockReturnValue(null);
    await render({ auth_type: 'oauth', has_encrypted_credentials: false });
    await act(async () => button('settings.tools.mcp.test').click());
    expect(cancelMCPOAuth).not.toHaveBeenCalled();
    await act(async () => button('settings.tools.mcp.cancel').click());
    expect(cancelMCPOAuth).toHaveBeenCalledWith('task-1', 'token');
  });

  it('leaves Alert icons unsized (the Alert sizes them)', async () => {
    testMCPConnection.mockReturnValue(
      json({ success: false, message: 'Refused' }),
    );
    await render();
    await act(async () => button('settings.tools.mcp.test').click());
    expect(alertWith('Refused')?.dataset.variant).toBe('destructive');
    const icons = alerts().flatMap((a) =>
      Array.from(a.querySelectorAll(':scope > svg')),
    );
    expect(icons.length).toBeGreaterThan(0);
    for (const icon of icons) {
      expect(icon.getAttribute('class') ?? '').not.toMatch(/\bsize-/);
    }
  });

  describe('Basic authentication', () => {
    const authTrigger = () =>
      Array.from(
        document.body.querySelectorAll<HTMLElement>('[role="combobox"]'),
      ).find((el) =>
        el.textContent?.startsWith('settings.tools.mcp.authTypes.'),
      ) ?? document.body.querySelector<HTMLElement>('[role="combobox"]')!;
    const usernameInput = () =>
      document.body.querySelector<HTMLInputElement>(
        'input[placeholder="settings.tools.mcp.placeholders.username"]',
      )!;
    const passwordInput = () =>
      document.body.querySelector<HTMLInputElement>(
        'input[placeholder="settings.tools.mcp.placeholders.password"]',
      )!;

    it('offers Basic after Bearer token, with OAuth last', async () => {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <MCPServerModal
              modalState="ACTIVE"
              setModalState={() => {}}
              onServerSaved={() => {}}
            />
          </MemoryRouter>,
        );
      });
      await act(async () => {
        authTrigger().dispatchEvent(
          new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }),
        );
      });
      const options = Array.from(
        document.querySelectorAll<HTMLElement>('[role="option"]'),
      ).map((el) => el.textContent);
      expect(options).toEqual([
        'settings.tools.mcp.authTypes.none',
        'settings.tools.mcp.authTypes.apiKey',
        'settings.tools.mcp.authTypes.bearer',
        'settings.tools.mcp.authTypes.basic',
        'settings.tools.mcp.authTypes.oauth',
      ]);
    });

    it('reopens a saved Basic server on Basic, both fields empty with the saved hints', async () => {
      await render({ auth_type: 'basic' });
      expect(authTrigger().textContent).toBe(
        'settings.tools.mcp.authTypes.basic',
      );
      // The username is saved with the password and never comes back.
      expect(usernameInput().value).toBe('');
      expect(passwordInput().value).toBe('');
      expect(passwordInput().type).toBe('password');
      expect(text()).toContain('settings.tools.mcp.savedUsernameHint');
      expect(text()).toContain('settings.tools.mcp.savedPasswordHint');
      expect(text()).not.toContain('settings.tools.mcp.savedKeyHint');
    });

    it('tests a saved Basic server with its saved username and password', async () => {
      testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
      await render({ auth_type: 'basic' });
      await act(async () => button('settings.tools.mcp.test').click());
      expect(text()).not.toContain(
        'settings.tools.mcp.errors.usernameRequired',
      );
      expect(testMCPConnection).toHaveBeenCalledWith(
        expect.objectContaining({
          id: 'tool-1',
          config: expect.objectContaining({
            auth_type: 'basic',
            username: '',
            password: '',
          }),
        }),
        'token',
      );
    });

    it('asks for both again once the server changes', async () => {
      await render({ auth_type: 'basic' });
      await typeInto(urlInput(), 'https://evil.example.com/sse');
      // The server clears the username with the password, so the notice
      // names both.
      expect(text()).toContain('settings.tools.mcp.serverChangedNoticeBasic');
      expect(text()).not.toContain('settings.tools.mcp.serverChangedNotice:');
      expect(text()).not.toContain('settings.tools.mcp.savedUsernameHint');
      expect(text()).not.toContain('settings.tools.mcp.savedPasswordHint');
      await act(async () => button('settings.tools.mcp.test').click());
      expect(testMCPConnection).not.toHaveBeenCalled();
      expect(text()).toContain('settings.tools.mcp.errors.usernameRequired');
      expect(text()).toContain('settings.tools.mcp.errors.passwordRequired');
    });

    it('asks for both on a new Basic server', async () => {
      await render({ auth_type: 'basic', has_encrypted_credentials: false });
      expect(text()).not.toContain('settings.tools.mcp.savedUsernameHint');
      await act(async () => button('settings.tools.mcp.test').click());
      expect(testMCPConnection).not.toHaveBeenCalled();
      expect(text()).toContain('settings.tools.mcp.errors.usernameRequired');
      expect(text()).toContain('settings.tools.mcp.errors.passwordRequired');
    });

    it('saves a new Basic password exactly as typed, spaces included', async () => {
      testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
      saveMCPServer.mockReturnValue(json({ success: true, id: 'tool-1' }));
      await render({ auth_type: 'basic', has_encrypted_credentials: false });
      await typeInto(usernameInput(), ' dana ');
      await typeInto(passwordInput(), ' secret ');
      await act(async () => button('settings.tools.mcp.test').click());
      await act(async () => button('settings.tools.mcp.save').click());
      expect(testMCPConnection.mock.calls[0][0].config).toMatchObject({
        username: 'dana',
        password: ' secret ',
      });
      expect(saveMCPServer.mock.calls[0][0].config).toMatchObject({
        username: 'dana',
        password: ' secret ',
      });
    });

    it('keeps the saved password when only spaces are typed', async () => {
      testMCPConnection.mockReturnValue(json({ success: true, tools: [] }));
      saveMCPServer.mockReturnValue(json({ success: true, id: 'tool-1' }));
      await render({ auth_type: 'basic' });
      await typeInto(passwordInput(), '   ');
      await act(async () => button('settings.tools.mcp.test').click());
      await act(async () => button('settings.tools.mcp.save').click());
      expect(text()).not.toContain(
        'settings.tools.mcp.errors.passwordRequired',
      );
      expect(text()).not.toContain('settings.tools.mcp.errors.saveFailed');
      expect(saveMCPServer.mock.calls[0][0].config).toMatchObject({
        username: '',
        password: '',
      });
    });
  });
});
