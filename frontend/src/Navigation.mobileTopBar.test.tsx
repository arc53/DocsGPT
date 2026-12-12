import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

// The bar itself is covered by MobileTopBar.test.tsx: this checks what
// Navigation hands it.
const topBar = vi.hoisted(() => ({
  props: null as Record<string, unknown> | null,
}));
vi.mock('./navigation/MobileTopBar', () => ({
  default: (props: Record<string, unknown>) => {
    topBar.props = props;
    return null;
  },
}));

// Loaders and panels that reach the network or other slices.
vi.mock('./monitors/useMonitorsLoader', () => ({ default: () => undefined }));
vi.mock('./activity/useActivityLoader', () => ({ default: () => undefined }));
vi.mock('./notifications/useWaitingLoader', () => ({
  default: () => undefined,
}));
vi.mock('./navigation/useRecentAgents', () => ({ default: () => [] }));
vi.mock('./hooks/useTokenAuth', () => ({
  default: () => ({ showTokenModal: false, handleTokenSubmit: () => {} }),
}));
vi.mock('./activity/ActivityNavBadge', () => ({
  default: () => null,
  RAIL_STATUS_ID: 'rail-status',
}));
vi.mock('./teams/TeamSwitcher', () => ({ default: () => null }));
vi.mock('./navigation/SidebarTeamEntry', () => ({ default: () => null }));
vi.mock('./navigation/SectionNav', () => ({ default: () => null }));
vi.mock('./navigation/SectionRail', () => ({ default: () => null }));
vi.mock('./conversation/ConversationTile', () => ({ default: () => null }));
vi.mock('./modals/SearchConversationsModal', () => ({ default: () => null }));
vi.mock('./components/Help', () => ({ default: () => null }));
vi.mock('./upload/Upload', () => ({ default: () => null }));

import Navigation from './Navigation';
import conversationService from './api/services/conversationService';
import conversationReducer, {
  loadConversation,
  setConversation,
  setConversationId,
} from './conversation/conversationSlice';
import { TooltipProvider } from './components/ui/tooltip';
import { MOBILE_QUERY } from './hooks';
import { listenForInstallPrompt } from './hooks/useInstallPrompt';
import preferenceReducer, {
  setConversations,
} from './preferences/preferenceSlice';
import uploadReducer from './upload/uploadSlice';
import workspaceReducer from './workspace/workspaceSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const makeStore = () =>
  configureStore({
    reducer: {
      conversation: conversationReducer,
      preference: preferenceReducer,
      upload: uploadReducer,
      workspace: workspaceReducer,
    },
    middleware: (getDefault) => getDefault({ serializableCheck: false }),
  });

describe('Navigation on mobile', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    topBar.props = null;
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = (store: ReturnType<typeof makeStore>, navOpen = false) =>
    act(() => {
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter initialEntries={['/c/c9']}>
              <Navigation navOpen={navOpen} setNavOpen={() => {}} />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });

  describe('Android install action', () => {
    let stop: () => void;
    function listen(userAgent = 'Android', mobile = true, browser = true) {
      vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(userAgent);
      vi.spyOn(window, 'matchMedia').mockImplementation(
        (query) =>
          Object.assign(new EventTarget(), {
            matches:
              query === MOBILE_QUERY
                ? mobile
                : query === '(display-mode: browser)' && browser,
          }) as MediaQueryList,
      );
      stop = listenForInstallPrompt();
    }

    afterEach(() => {
      act(() => stop());
      vi.restoreAllMocks();
    });

    const button = () =>
      Array.from(container.querySelectorAll('button')).find(
        (el) => el.textContent === 'navigation.installApp',
      );
    function offer() {
      const { promise, resolve } = Promise.withResolvers<string>();
      const event = Object.assign(
        new Event('beforeinstallprompt', { cancelable: true }),
        { prompt: vi.fn(() => promise), userChoice: promise },
      );
      act(() => {
        window.dispatchEvent(event);
      });
      return { event, resolve };
    }

    it('captures an early offer and uses it once on tap, then waits for a new one', async () => {
      listen();
      const { event, resolve } = offer();
      render(makeStore(), true);
      expect(event.defaultPrevented).toBe(false);
      expect(event.prompt).not.toHaveBeenCalled();
      const install = button()!;
      expect(install.nextElementSibling?.textContent).toBe('settings.label');
      act(() => {
        install.click();
        install.click();
      });
      expect(event.prompt).toHaveBeenCalledTimes(1);
      expect(button()).toBeUndefined();
      await act(async () => resolve('dismissed'));
      expect(button()).toBeUndefined();
      offer();
      expect(button()).toBeDefined();
    });

    it('tracks browser-initiated dismissal and installation', async () => {
      listen();
      render(makeStore(), true);
      expect(button()).toBeUndefined();
      const { resolve } = offer();
      expect(button()).toBeDefined();
      await act(async () => resolve('dismissed'));
      expect(button()).toBeUndefined();
      offer();
      expect(button()).toBeDefined();
      act(() => {
        window.dispatchEvent(new Event('appinstalled'));
      });
      expect(button()).toBeUndefined();
    });

    it('discards a failed prompt without consuming the next offer', async () => {
      listen();
      render(makeStore(), true);
      const { event, resolve } = offer();
      event.prompt.mockRejectedValueOnce(new Error('expired'));
      await act(async () => button()!.click());
      expect(button()).toBeUndefined();
      offer();
      await act(async () => resolve('dismissed'));
      expect(button()).toBeDefined();
    });

    it.each([
      ['iPhone', true, true],
      ['Windows', true, true],
      ['Android', false, true],
      ['Android', true, false],
    ])(
      'leaves %s (mobile %s, browser %s) alone',
      (userAgent, mobile, browser) => {
        listen(userAgent, mobile, browser);
        render(makeStore(), true);
        const { event } = offer();
        expect(event.defaultPrevented).toBe(false);
        expect(button()).toBeUndefined();
      },
    );
  });

  // An old chat, opened from a link or search: not in the sidebar's page.
  it('gets the open chat and its stored name when the sidebar has not loaded it', async () => {
    vi.spyOn(conversationService, 'getConversation').mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [{ prompt: 'hi', response: 'hello' }],
        name: 'Quarterly freight review',
      }),
    } as Response);
    const store = makeStore();
    store.dispatch(
      setConversations({
        data: [{ id: 'c1', name: 'Newest chat' }],
        loading: false,
      }),
    );
    await store.dispatch(loadConversation({ id: 'c9', force: true }));

    render(store);

    expect(topBar.props?.conversationId).toBe('c9');
    expect(topBar.props?.title).toBe('Quarterly freight review');
  });

  it('prefers the sidebar row, which a rename updates', () => {
    const store = makeStore();
    store.dispatch(
      setConversations({
        data: [{ id: 'c9', name: 'Listed name' }],
        loading: false,
      }),
    );
    store.dispatch(setConversation([{ prompt: 'hi' }]));
    store.dispatch(setConversationId('c9'));

    render(store);

    expect(topBar.props?.conversationId).toBe('c9');
    expect(topBar.props?.title).toBe('Listed name');
  });
});
