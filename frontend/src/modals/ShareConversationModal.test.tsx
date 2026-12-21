import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const mocks = vi.hoisted(() => ({ shareConversation: vi.fn() }));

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

const respond = (body: unknown, ok = true) =>
  Promise.resolve({ ok, json: () => Promise.resolve(body) });

describe('ShareConversationModal', () => {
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
    mocks.shareConversation.mockReset();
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
});
