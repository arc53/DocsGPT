import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

const state = {
  sharedConversation: {
    queries: [],
    title: 'Shared chat',
    date: '',
    apiKey: null,
    status: 'idle',
  },
  preference: { token: null },
  upload: { attachments: [] },
  workspace: { current: 'personal' },
};

vi.mock('react-redux', () => ({
  useSelector: (selector: (s: typeof state) => unknown) => selector(state),
  useDispatch: () => vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
const getSharedConversation = vi.hoisted(() => vi.fn());
vi.mock('../api/services/conversationService', () => ({
  default: { getSharedConversation },
}));
vi.mock('../components/MessageInput', () => ({ default: () => null }));
vi.mock('./ConversationMessages', async () => {
  const { useContext } = await import('react');
  const { ShareTokenContext } = await import('./visualPage');
  return {
    default: () => <output>{useContext(ShareTokenContext)}</output>,
  };
});

import { SharedConversation } from './SharedConversation';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('SharedConversation', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    getSharedConversation.mockReset();
    getSharedConversation.mockReturnValue(new Promise(() => {}));
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it('asks search engines not to index the share', () => {
    act(() => {
      root.render(
        <MemoryRouter initialEntries={['/share/abc']}>
          <Routes>
            <Route path="/share/:identifier" element={<SharedConversation />} />
          </Routes>
        </MemoryRouter>,
      );
    });
    expect(
      document.head.querySelector<HTMLMetaElement>('meta[name="robots"]')
        ?.content,
    ).toBe('noindex, nofollow');
  });
});

describe('SharedConversation page', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    getSharedConversation.mockReset();
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  });

  const answer = (status: number, body: unknown = {}) =>
    Promise.resolve({
      ok: status < 400,
      status,
      json: () => Promise.resolve(body),
    });
  const loaded = () =>
    answer(200, {
      success: true,
      queries: [],
      title: 'Shared chat',
      timestamp: '2026-12-16T09:42:00+00:00',
    });
  const open = async () => {
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={['/share/abc']}>
          <Routes>
            <Route path="/share/:identifier" element={<SharedConversation />} />
            <Route path="/pagenotfound" element={<p>not found page</p>} />
          </Routes>
        </MemoryRouter>,
      );
    });
  };
  const retry = () =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    );

  it('opens the visuals of the chat with its own link', async () => {
    getSharedConversation.mockReturnValue(loaded());
    await open();
    expect(container.querySelector('output')?.textContent).toBe('abc');
  });

  it('titles the chat with the Title role', async () => {
    getSharedConversation.mockReturnValue(loaded());
    await open();
    const title = container.querySelector('h1')!;
    expect(title.textContent).toBe('Shared chat');
    for (const name of ['text-xl', 'leading-tight', 'font-semibold'])
      expect(title.classList.contains(name)).toBe(true);
    expect(title.className).not.toContain('text-4xl');
  });

  it('ends a read-only chat with a link to the app', async () => {
    getSharedConversation.mockReturnValue(loaded());
    await open();
    const link = Array.from(container.querySelectorAll('a')).find(
      (a) => a.textContent === 'sharedConv.button',
    )!;
    expect(link.getAttribute('href')).toBe('/');
    expect(link.getAttribute('data-place')).toBe('chrome');
  });

  it.each([
    ['a rejected request', () => Promise.reject(new Error('offline'))],
    ['a gateway error', () => answer(502)],
    [
      'an answer that is not JSON',
      () =>
        Promise.resolve({
          ok: true,
          status: 200,
          json: () => Promise.reject(new SyntaxError('<html>')),
        }),
    ],
  ])(
    'shows the load error after %s, and Retry reads again',
    async (_, fail) => {
      getSharedConversation.mockImplementation(fail);
      await open();
      expect(container.querySelector('[role="alert"]')).not.toBeNull();
      expect(container.querySelectorAll('h1')).toHaveLength(1);
      expect(container.querySelector('h1')!.textContent).toBe(
        'sharedConv.loadError',
      );
      expect(container.textContent).toContain('sharedConv.loadErrorHint');
      expect(container.textContent).not.toContain('sharedConv.button');

      getSharedConversation.mockImplementation(loaded);
      await act(async () => retry()!.click());
      expect(getSharedConversation).toHaveBeenCalledTimes(2);
      expect(getSharedConversation).toHaveBeenLastCalledWith('abc', null);
      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(container.querySelector('h1')!.textContent).toBe('Shared chat');
    },
  );

  it.each([404, 400])('leaves for the general 404 on %s', async (status) => {
    getSharedConversation.mockReturnValue(answer(status));
    await open();
    expect(container.textContent).toBe('not found page');
  });
});
