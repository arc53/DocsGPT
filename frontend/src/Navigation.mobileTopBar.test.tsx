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

describe('Navigation: the phone top bar', () => {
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

  const render = (store: ReturnType<typeof makeStore>) =>
    act(() => {
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter initialEntries={['/c/c9']}>
              <Navigation navOpen={false} setNavOpen={() => {}} />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });

  it('keeps the closed sidebar out of the tab order', () => {
    const store = makeStore();
    store.dispatch(setConversations({ data: [], loading: false }));
    render(store);
    const sidebar = container.querySelector('#app-sidebar');
    expect(sidebar?.hasAttribute('inert')).toBe(true);
    expect(
      sidebar?.querySelector('a[href="/c/new"] svg.lucide-square-pen'),
    ).not.toBeNull();
    const links = sidebar!.querySelectorAll<HTMLAnchorElement>(
      'a[target="_blank"][href^="https://"]',
    );
    expect(links.length).toBeGreaterThanOrEqual(3);
    for (const link of links) {
      expect(link.getAttribute('aria-label')).toBeTruthy();
      expect(link.getAttribute('aria-description')).toBe(
        'conversation.opensInNewTab',
      );
      expect(link.dataset.shape).toBe('pill');
    }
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
