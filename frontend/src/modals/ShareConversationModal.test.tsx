import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // The key, with the names a test looks for.
    t: (key: string, values?: { agent?: string; name?: string }) =>
      [key, values?.agent ?? values?.name].filter(Boolean).join(':'),
  }),
}));

const mocks = vi.hoisted(() => ({
  shareConversation: vi.fn(),
  getShareLinks: vi.fn(),
  revokeShareLink: vi.fn(),
}));
const copy = vi.hoisted(() => vi.fn());
vi.mock('copy-to-clipboard', () => ({ default: copy }));

vi.mock('react-redux', () => ({
  useSelector: (selector: (s: unknown) => unknown) => selector({}),
}));

vi.mock('../preferences/preferenceSlice', () => ({
  selectToken: () => null,
  selectPrompt: () => ({ id: 'default' }),
  selectSelectedDocs: () => null,
  selectSourceDocs: () => [
    { id: 'src-1', name: 'Handbook' },
    { id: 'src-2', name: 'Policies' },
  ],
}));

// A plain stand-in for the Radix select: an item is a button that picks itself.
const SelectCtx = React.createContext<(value: string) => void>(() => {});
vi.mock('../components/ui/select', () => ({
  Select: ({
    onValueChange,
    children,
  }: {
    onValueChange: (value: string) => void;
    children: React.ReactNode;
  }) => (
    <SelectCtx.Provider value={onValueChange}>{children}</SelectCtx.Provider>
  ),
  SelectTrigger: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  SelectValue: () => null,
  SelectContent: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  SelectItem: ({
    value,
    children,
  }: {
    value: string;
    children: React.ReactNode;
  }) => {
    const pick = React.useContext(SelectCtx);
    return (
      <button type="button" data-option={value} onClick={() => pick(value)}>
        {children}
      </button>
    );
  },
}));

vi.mock('../api/services/conversationService', () => ({ default: mocks }));

import { ShareConversationModal } from './ShareConversationModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const respond = (body: unknown, ok = true, status = ok ? 200 : 400) =>
  Promise.resolve({ ok, status, json: () => Promise.resolve(body) });

const shareInfo = (over: Record<string, unknown> = {}) => ({
  success: true,
  can_create: true,
  can_prompt: true,
  reason: null,
  who: null,
  links: [],
  ...over,
});

describe('ShareConversationModal', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    mocks.getShareLinks.mockReturnValue(respond(shareInfo()));
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    Object.values(mocks).forEach((mock) => mock.mockReset());
    copy.mockReset();
    document.body.innerHTML = '';
  });

  const create = async () => {
    await act(async () => {
      root.render(
        <ShareConversationModal close={() => undefined} conversationId="c1" />,
      );
    });
    const button = Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === 'modals.shareConv.create',
    )!;
    await act(async () => button.click());
  };

  it('shows why the server refused the link', async () => {
    mocks.shareConversation.mockReturnValue(
      respond(
        { success: false, message: 'A promptable link can’t use “Handbook”.' },
        false,
      ),
    );
    await create();
    expect(document.body.textContent).toContain(
      'A promptable link can’t use “Handbook”.',
    );
  });

  it("says a locked team's chats can't be shared, in the app's words", async () => {
    mocks.shareConversation.mockReturnValue(
      respond(
        {
          success: false,
          error: 'team_locked',
          message: "This team is locked: its chats can't be shared outside it.",
        },
        false,
      ),
    );
    await create();
    expect(document.body.textContent).toContain(
      'settings.teams.errors.teamLocked',
    );
    expect(document.body.textContent).not.toContain('its chats can');
  });

  const render = async () => {
    await act(async () => {
      root.render(
        <ShareConversationModal close={() => undefined} conversationId="c1" />,
      );
    });
  };
  const buttonByText = (text: string) =>
    Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === text,
    )!;
  const allowPrompting = async () => {
    const toggle =
      document.querySelector<HTMLButtonElement>('[role="switch"]')!;
    await act(async () => toggle.click());
  };
  const chunksInput = () =>
    Array.from(document.querySelectorAll<HTMLInputElement>('input')).find(
      (input) => input.type === 'number',
    );
  const typeChunks = async (value: string) => {
    const input = chunksInput()!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setter.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };
  const sent = () =>
    mocks.shareConversation.mock.calls.at(-1)![1] as Record<string, unknown>;

  it('asks for a chunk count only for a link that can be prompted, and sends it', async () => {
    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-1' }),
    );
    await render();
    expect(chunksInput()).toBeUndefined();
    await allowPrompting();
    const input = chunksInput()!;
    expect(input.value).toBe('6');
    expect(input.min).toBe('1');
    expect(input.max).toBe('500');
    expect(document.body.textContent).toContain('modals.shareConv.chunks');
    expect(document.body.textContent).toContain('modals.shareConv.chunksHint');
    await typeChunks('12');
    await act(async () => buttonByText('modals.shareConv.create').click());
    expect(mocks.shareConversation.mock.calls.at(-1)![0]).toBe(true);
    expect(sent()).toMatchObject({ chunks: 12 });
  });

  const blurChunks = async () => {
    const input = chunksInput()!;
    await act(async () => {
      input.focus();
      input.blur();
    });
  };

  it('holds the chunk count to 1 to 500 once the field is left', async () => {
    await render();
    await allowPrompting();
    await typeChunks('9000');
    expect(chunksInput()!.value).toBe('9000');
    await blurChunks();
    expect(chunksInput()!.value).toBe('500');
    await typeChunks('0');
    await blurChunks();
    expect(chunksInput()!.value).toBe('1');
  });

  it('sends a held count even when the field is not left first', async () => {
    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-1' }),
    );
    await render();
    await allowPrompting();
    await typeChunks('9000');
    await act(async () => buttonByText('modals.shareConv.create').click());
    expect(sent()).toMatchObject({ chunks: 500 });
    expect(chunksInput()!.value).toBe('500');
  });

  it('lets the field be cleared and retyped', async () => {
    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-1' }),
    );
    await render();
    await allowPrompting();
    await typeChunks('');
    expect(chunksInput()!.value).toBe('');
    await typeChunks('2');
    expect(chunksInput()!.value).toBe('2');
    await typeChunks('20');
    expect(chunksInput()!.value).toBe('20');
    await act(async () => buttonByText('modals.shareConv.create').click());
    expect(sent()).toMatchObject({ chunks: 20 });
  });

  it('puts back the last count when the field is left empty', async () => {
    await render();
    await allowPrompting();
    await typeChunks('');
    await blurChunks();
    expect(chunksInput()!.value).toBe('6');
  });

  it('sends no chunk count for a read-only link', async () => {
    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-1' }),
    );
    await create();
    expect(sent()).not.toHaveProperty('chunks');
  });

  it('drops a made link when its source or chunk count changes', async () => {
    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-1' }),
    );
    await render();
    await allowPrompting();
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-option="src-1"]')!
        .click(),
    );
    await act(async () => buttonByText('modals.shareConv.create').click());
    expect(sent()).toMatchObject({ source: 'src-1', chunks: 6 });
    expect(document.body.textContent).toContain('/share/share-1');
    // Another source: the link shown would not be the one made for it.
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-option="src-2"]')!
        .click(),
    );
    expect(document.body.textContent).not.toContain('/share/share-1');
    expect(buttonByText('modals.shareConv.create')).toBeDefined();

    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-2' }),
    );
    await act(async () => buttonByText('modals.shareConv.create').click());
    expect(sent()).toMatchObject({ source: 'src-2' });
    expect(document.body.textContent).toContain('/share/share-2');
    // Clearing the field and typing the same count back keeps the link.
    await typeChunks('');
    await typeChunks('6');
    expect(document.body.textContent).toContain('/share/share-2');
    await typeChunks('8');
    expect(document.body.textContent).not.toContain('/share/share-2');
    expect(buttonByText('modals.shareConv.create')).toBeDefined();
  });

  it('drops a link that lands after its chunk count changed', async () => {
    let answer: (body: unknown) => void = () => undefined;
    mocks.shareConversation.mockReturnValue(
      new Promise((resolve) => {
        answer = (body) => resolve({ ok: true, json: () => body });
      }),
    );
    await render();
    await allowPrompting();
    await act(async () => buttonByText('modals.shareConv.create').click());
    expect(sent()).toMatchObject({ chunks: 6 });
    await typeChunks('8');
    await act(async () => answer({ success: true, identifier: 'share-1' }));
    expect(document.body.textContent).not.toContain('/share/share-1');
    expect(buttonByText('modals.saveKey.copy')).toBeUndefined();
    expect(buttonByText('modals.shareConv.create')).toBeDefined();
  });

  it('shows the link once it is created', async () => {
    mocks.shareConversation.mockReturnValue(
      respond({ success: true, identifier: 'share-1' }),
    );
    await create();
    expect(document.body.textContent).toContain('/share/share-1');
  });

  describe('active links', () => {
    const L = 'modals.shareConv.links';
    const R = 'modals.shareConv.revoke';
    const readOnly = (identifier: string, over = {}) => ({
      identifier,
      is_promptable: false,
      first_n_queries: 4,
      created_at: '2026-12-03T10:00:00+00:00',
      agent: null,
      other_links: [],
      ...over,
    });
    const agent = { id: 'a1', name: 'Pricing', agent_type: 'classic' };
    const promptable = (identifier: string, over = {}) =>
      readOnly(identifier, {
        is_promptable: true,
        agent,
        other_links: [
          {
            conversation_name: 'Carrier scorecard',
            created_at: '2026-12-14T10:00:00+00:00',
          },
        ],
        ...over,
      });
    const listed = (links: unknown[], over = {}) =>
      mocks.getShareLinks.mockReturnValue(
        respond(shareInfo({ links, ...over })),
      );
    const open = async (close: () => void = () => undefined) => {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <ShareConversationModal close={close} conversationId="c1" />
          </MemoryRouter>,
        );
      });
    };
    const dialog = () =>
      document.querySelectorAll<HTMLElement>('[role="dialog"]')[0];
    const confirm = () =>
      document.querySelectorAll<HTMLElement>('[role="dialog"]')[1];
    const rows = () =>
      Array.from(
        dialog().querySelectorAll<HTMLElement>('[data-slot="list-row"]'),
      );
    const menu = (index: number) =>
      dialog().querySelectorAll<HTMLButtonElement>(
        `button[aria-label="${L}.actions"]`,
      )[index];
    const menuItems = () =>
      Array.from(document.querySelectorAll<HTMLElement>('[role="menuitem"]'));
    const pick = async (index: number, item: string) => {
      await act(async () => {
        menu(index).dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
        );
      });
      await act(async () =>
        menuItems()
          .find((el) => el.textContent === item)!
          .click(),
      );
    };
    const submitRevoke = async () => {
      await act(async () =>
        Array.from(confirm().querySelectorAll('button'))
          .find((b) => b.textContent === `${L}.revoke`)!
          .click(),
      );
    };
    const createButton = () => buttonByText('modals.shareConv.create');
    const toggle = () =>
      document.querySelector<HTMLButtonElement>('[role="switch"]')!;

    it('lists the links on open, as the server orders them', async () => {
      listed([promptable('p1'), readOnly('r1')]);
      await open();
      expect(mocks.getShareLinks).toHaveBeenCalledWith('c1', null);
      expect(rows()).toHaveLength(2);
      expect(rows()[0].textContent).toContain(`${L}.promptable`);
      expect(rows()[0].textContent).toContain(`${L}.agent:Pricing`);
      expect(rows()[1].textContent).toContain(`${L}.readOnly`);
      expect(rows()[1].textContent).toContain('03/12/2026');
      expect(rows()[1].textContent).not.toContain(`${L}.agent`);
    });

    it('draws bars while it loads and says when there are none', async () => {
      let answer: (value: unknown) => void = () => undefined;
      mocks.getShareLinks.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      await open();
      expect(document.querySelector('[data-slot="skeleton"]')).not.toBeNull();
      expect(document.body.textContent).not.toContain(`${L}.empty`);
      await act(async () => answer(await respond(shareInfo())));
      expect(document.querySelector('[data-slot="skeleton"]')).toBeNull();
      expect(document.body.textContent).toContain(`${L}.empty`);
      expect(document.body.textContent).toContain(`${L}.emptyHint`);
    });

    it('offers a retry when the links do not load', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => undefined);
      mocks.getShareLinks.mockReturnValue(respond({ success: false }, false));
      await open();
      expect(document.body.textContent).toContain(`${L}.loadError`);
      expect(document.body.textContent).not.toContain(`${L}.empty`);
      listed([readOnly('r1')]);
      await act(async () => buttonByText('retry').click());
      expect(rows()).toHaveLength(1);
      expect(document.body.textContent).not.toContain(`${L}.loadError`);
    });

    it('shows three of more than five, and all of them on a step', async () => {
      listed(['1', '2', '3', '4', '5', '6'].map((id) => readOnly(id)));
      await open();
      expect(rows()).toHaveLength(3);
      await act(async () =>
        buttonByText('settings.teams.share.showAll').click(),
      );
      expect(rows()).toHaveLength(6);
      expect(createButton()).toBeUndefined();
      await act(async () =>
        document
          .querySelector<HTMLButtonElement>('[aria-label="sidePanel.back"]')!
          .click(),
      );
      expect(rows()).toHaveLength(3);
    });

    it('holds Copy link then Revoke in the row menu', async () => {
      listed([readOnly('r1')]);
      await open();
      await act(async () => {
        menu(0).dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
        );
      });
      expect(menuItems().map((el) => el.textContent)).toEqual([
        `${L}.copyLink`,
        `${L}.revoke`,
      ]);
      expect(menuItems()[1].getAttribute('data-variant')).toBe('destructive');
    });

    it('ticks the copied row for two seconds and says so', async () => {
      vi.useFakeTimers();
      try {
        copy.mockResolvedValue(true);
        listed([readOnly('r1'), readOnly('r2')]);
        await open();
        await pick(1, `${L}.copyLink`);
        expect(copy).toHaveBeenCalledWith(`${window.location.origin}/share/r2`);
        expect(menu(1).hasAttribute('data-confirmed')).toBe(true);
        expect(menu(0).hasAttribute('data-confirmed')).toBe(false);
        expect(menu(1).getAttribute('aria-label')).toBe(`${L}.actions`);
        const live = () =>
          rows()[1].querySelector('[aria-live="polite"]')!.textContent;
        expect(live()).toBe('conversation.copied');
        await act(async () => {
          vi.advanceTimersByTime(2000);
        });
        expect(menu(1).hasAttribute('data-confirmed')).toBe(false);
        expect(live()).toBe('');
      } finally {
        vi.useRealTimers();
      }
    });

    it('does not tick when the copy failed', async () => {
      copy.mockResolvedValue(false);
      listed([readOnly('r1')]);
      await open();
      await pick(0, `${L}.copyLink`);
      expect(menu(0).hasAttribute('data-confirmed')).toBe(false);
    });

    it('asks before revoking a read-only link, and drops its row after', async () => {
      let answer: (value: unknown) => void = () => undefined;
      mocks.revokeShareLink.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      listed([readOnly('r1'), readOnly('r2')]);
      await open();
      await pick(0, `${L}.revoke`);
      expect(mocks.revokeShareLink).not.toHaveBeenCalled();
      expect(confirm().textContent).toContain(`${R}.title`);
      expect(confirm().textContent).toContain(`${R}.consequence`);
      expect(confirm().textContent).toContain('/share/r1');
      expect(confirm().textContent).not.toContain(`${R}.keyTitle`);
      await submitRevoke();
      expect(mocks.revokeShareLink).toHaveBeenCalledWith('r1', null);
      expect(rows()).toHaveLength(2);
      // The list read that follows still has it: it doesn't come back.
      await act(async () => answer(await respond({ success: true })));
      expect(rows()).toHaveLength(1);
      expect(confirm()).toBeUndefined();
      expect(document.body.textContent).not.toContain(`${R}.revokedKey`);
    });

    it('warns that a promptable link leaves its key working', async () => {
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([promptable('p1')]);
      const close = vi.fn();
      await open(close);
      await pick(0, `${L}.revoke`);
      expect(confirm().textContent).toContain(`${R}.keyTitle`);
      expect(confirm().textContent).toContain(`${R}.keyWarning:Pricing`);
      expect(confirm().textContent).toContain(`${R}.others`);
      expect(confirm().textContent).toContain('Carrier scorecard');
      await submitRevoke();
      expect(document.body.textContent).toContain(`${R}.revokedKey:Pricing`);
      const link = Array.from(document.querySelectorAll('a')).find(
        (a) => a.textContent === `${R}.openAgent`,
      )!;
      expect(link.getAttribute('href')).toBe('/agents/manage/edit/a1');
      await act(async () => link.click());
      expect(close).toHaveBeenCalled();
    });

    it('leaves the other links out when the agent has none', async () => {
      listed([promptable('p1', { other_links: [] })]);
      await open();
      await pick(0, `${L}.revoke`);
      expect(confirm().textContent).toContain(`${R}.keyTitle`);
      expect(confirm().textContent).not.toContain(`${R}.others`);
    });

    it('says nothing about a key when the link names no agent of theirs', async () => {
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([promptable('p1', { agent: null, other_links: [] })]);
      await open();
      await pick(0, `${L}.revoke`);
      expect(confirm().textContent).not.toContain(`${R}.keyTitle`);
      await submitRevoke();
      expect(document.body.textContent).not.toContain(`${R}.revokedKey`);
    });

    it('drops the row of a link that was already revoked', async () => {
      mocks.revokeShareLink.mockReturnValue(
        respond({ success: false, error: 'not_found' }, false, 404),
      );
      listed([readOnly('r1')]);
      await open();
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      expect(confirm()).toBeUndefined();
      expect(rows()).toHaveLength(0);
    });

    it('keeps the row and the confirm when the revoke fails', async () => {
      mocks.revokeShareLink.mockReturnValue(
        respond({ success: false }, false, 500),
      );
      listed([readOnly('r1')]);
      await open();
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      expect(confirm().textContent).toContain(`${R}.error`);
      expect(rows()).toHaveLength(1);
    });

    it('takes a revoked address off the dialog', async () => {
      mocks.shareConversation.mockReturnValue(
        respond({ success: true, identifier: 'r1' }),
      );
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([readOnly('r1')]);
      await open();
      await act(async () => createButton().click());
      expect(buttonByText('modals.saveKey.copy')).toBeDefined();
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      expect(dialog().textContent).not.toContain('/share/r1');
      expect(createButton()).toBeDefined();
    });

    it('does not show a created link that was revoked meanwhile', async () => {
      let answer: (value: unknown) => void = () => undefined;
      mocks.shareConversation.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([readOnly('r1')]);
      await open();
      await act(async () => createButton().click());
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      await act(async () =>
        answer(await respond({ success: true, identifier: 'r1' })),
      );
      expect(dialog().textContent).not.toContain('/share/r1');
      expect(
        Array.from(document.querySelectorAll('button')).some(
          (b) => b.textContent === 'modals.saveKey.copy',
        ),
      ).toBe(false);
    });

    it('takes off an address that Create showed while its revoke was pending', async () => {
      let created: (value: unknown) => void = () => undefined;
      let revoked: (value: unknown) => void = () => undefined;
      mocks.shareConversation.mockReturnValue(
        new Promise((resolve) => {
          created = resolve;
        }),
      );
      mocks.revokeShareLink.mockReturnValue(
        new Promise((resolve) => {
          revoked = resolve;
        }),
      );
      listed([readOnly('r1')]);
      await open();
      await act(async () => createButton().click());
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      await act(async () =>
        created(await respond({ success: true, identifier: 'r1' })),
      );
      await act(async () => revoked(await respond({ success: true })));
      expect(rows()).toHaveLength(0);
      expect(dialog().textContent).not.toContain('/share/r1');
      expect(buttonByText('modals.saveKey.copy')).toBeUndefined();
      expect(createButton()).toBeDefined();
    });

    it('keeps the created address when another link is revoked', async () => {
      mocks.shareConversation.mockReturnValue(
        respond({ success: true, identifier: 'r1' }),
      );
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([readOnly('r1'), readOnly('r2')]);
      await open();
      await act(async () => createButton().click());
      await pick(1, `${L}.revoke`);
      await submitRevoke();
      expect(rows()).toHaveLength(1);
      expect(dialog().textContent).toContain('/share/r1');
      expect(buttonByText('modals.saveKey.copy')).toBeDefined();
    });

    it('keeps both links out after two quick revokes and a list read from before', async () => {
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([readOnly('r1'), readOnly('r2'), readOnly('r3')]);
      await open();
      const reads: ((value: unknown) => void)[] = [];
      mocks.getShareLinks.mockImplementation(
        () => new Promise((resolve) => reads.push(resolve)),
      );
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      expect(mocks.revokeShareLink.mock.calls.map(([id]) => id)).toEqual([
        'r1',
        'r2',
      ]);
      const before = shareInfo({
        links: [readOnly('r1'), readOnly('r2'), readOnly('r3')],
      });
      for (const read of reads)
        await act(async () => read(await respond(before)));
      expect(rows()).toHaveLength(1);
      await pick(0, `${L}.copyLink`);
      expect(copy).toHaveBeenCalledWith(`${window.location.origin}/share/r3`);
    });

    it('stays on the form for a link created after the full list ran empty', async () => {
      listed(['1', '2', '3', '4', '5', '6'].map((id) => readOnly(id)));
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      await open();
      await act(async () =>
        buttonByText('settings.teams.share.showAll').click(),
      );
      // The other five were revoked in another tab.
      listed([]);
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      expect(createButton()).toBeDefined();
      mocks.shareConversation.mockReturnValue(
        respond({ success: true, identifier: 'new' }),
      );
      listed([readOnly('new')]);
      await act(async () => createButton().click());
      expect(dialog().textContent).toContain('/share/new');
      expect(buttonByText('modals.saveKey.copy')).toBeDefined();
    });

    it('puts a new link first after Create', async () => {
      mocks.shareConversation.mockReturnValue(
        respond({ success: true, identifier: 'new' }),
      );
      listed([readOnly('old')]);
      await open();
      listed([readOnly('new', { first_n_queries: 9 }), readOnly('old')]);
      await act(async () => createButton().click());
      expect(rows()).toHaveLength(2);
      copy.mockResolvedValue(true);
      await pick(0, `${L}.copyLink`);
      expect(copy).toHaveBeenCalledWith(`${window.location.origin}/share/new`);
    });

    it('lists a link that lands after its settings changed', async () => {
      let answer: (value: unknown) => void = () => undefined;
      mocks.shareConversation.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      await open();
      await act(async () => createButton().click());
      await allowPrompting();
      listed([readOnly('late')]);
      await act(async () =>
        answer(await respond({ success: true, identifier: 'late' })),
      );
      expect(rows()).toHaveLength(1);
      expect(dialog().textContent).not.toContain('/share/late');
    });

    it.each([
      ['admins', 'modals.shareConv.rights.teamRoleAdmins'],
      ['admins and editors', 'modals.shareConv.rights.teamRoleEditors'],
    ])('explains a role that may not share (%s)', async (who, note) => {
      mocks.revokeShareLink.mockReturnValue(respond({ success: true }));
      listed([readOnly('r1')], {
        can_create: false,
        can_prompt: false,
        reason: 'workspace_role_required',
        who,
      });
      await open();
      expect(document.querySelector('[role="note"]')!.textContent).toBe(note);
      expect(createButton().disabled).toBe(true);
      expect(toggle().disabled).toBe(true);
      await pick(0, `${L}.revoke`);
      await submitRevoke();
      expect(rows()).toHaveLength(0);
    });

    it('explains a locked team in its own words', async () => {
      listed([], {
        can_create: false,
        can_prompt: false,
        reason: 'team_locked',
      });
      await open();
      expect(document.querySelector('[role="note"]')!.textContent).toBe(
        'settings.teams.errors.teamLocked',
      );
      expect(createButton().disabled).toBe(true);
    });

    it('turns off only the switch in a team chat that may be shared', async () => {
      mocks.shareConversation.mockReturnValue(
        respond({ success: true, identifier: 'r1' }),
      );
      listed([], { can_prompt: false });
      await open();
      expect(document.querySelector('[role="note"]')).toBeNull();
      expect(document.body.textContent).toContain(
        'modals.shareConv.rights.teamReadOnly',
      );
      expect(toggle().disabled).toBe(true);
      expect(createButton().disabled).toBe(false);
    });

    it('makes a read-only link when the switch was on before the rights came', async () => {
      let answer: (value: unknown) => void = () => undefined;
      mocks.getShareLinks.mockReturnValueOnce(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      mocks.shareConversation.mockReturnValue(
        respond({ success: true, identifier: 'r1' }),
      );
      await open();
      await allowPrompting();
      await act(async () =>
        answer(await respond(shareInfo({ can_prompt: false }))),
      );
      expect(toggle().getAttribute('aria-checked')).toBe('false');
      await act(async () => createButton().click());
      expect(mocks.shareConversation.mock.calls[0][0]).toBe(false);
    });

    it('shows someone who does not own the chat the note and no list', async () => {
      listed([], {
        can_create: false,
        can_prompt: false,
        reason: 'not_owner',
      });
      await open();
      expect(document.querySelector('[role="note"]')!.textContent).toBe(
        'modals.shareConv.rights.ownerOnly',
      );
      expect(createButton().disabled).toBe(true);
      expect(toggle().disabled).toBe(true);
      expect(document.body.textContent).not.toContain(`${L}.title`);
      expect(document.body.textContent).not.toContain(`${L}.empty`);
    });
  });
});
