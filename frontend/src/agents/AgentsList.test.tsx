import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, useLocation } from 'react-router-dom';

import type { Folder } from '../components/folders/types';
import type { Agent } from './types';

const dispatched = vi.hoisted(() => [] as unknown[]);
const state = vi.hoisted(() => ({
  preference: {
    token: null,
    selectedAgent: null,
    agents: [] as unknown[],
    sharedAgents: [] as unknown[],
  },
  // Personal: the page's workspace line and create buttons read it.
  workspace: {
    current: 'personal',
    workspaces: [{ id: 'personal', kind: 'personal', name: 'Personal' }],
    loaded: true,
    loading: false,
    epoch: 0,
    lastReason: null,
    latestRequestId: null,
  },
  folders: {
    tree: {
      items: [] as unknown[],
      loaded: true,
      loading: false,
      failed: false,
      latestRequestId: null,
      removedParents: {},
    },
  },
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: (s: unknown) => unknown) => selector(state),
  useDispatch: () => (action: unknown) => {
    dispatched.push(action);
    return Promise.resolve(action);
  },
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const search = vi.hoisted(() => ({ query: '', total: 0 }));
const sections = vi.hoisted(() => ({
  user: [] as unknown[],
  sharedWithYou: [] as unknown[],
  shared: [] as unknown[],
}));
vi.mock('./hooks/useAgentSearch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./hooks/useAgentSearch')>()),
  useAgentSearch: () => ({
    searchQuery: search.query,
    setSearchQuery: () => undefined,
    filteredAgentsBySection: sections,
    totalAgentsBySection: {
      user: search.total,
      sharedWithYou: sections.sharedWithYou.length,
      shared: 0,
    },
    hasAnyAgents: search.total > 0,
    hasFilteredResults:
      sections.user.length > 0 || sections.sharedWithYou.length > 0,
    isDataLoaded: {
      user: true,
      sharedWithYou: true,
      shared: true,
    },
  }),
}));
vi.mock('./hooks/useAgentsFetch', () => ({
  useAgentsFetch: () => ({
    isLoading: {
      user: false,
      sharedWithYou: false,
      shared: false,
    },
    refetchFolders: async () => undefined,
    refetchUserAgents: async () => undefined,
  }),
}));
vi.mock('../navigation/SectionShell', () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('../navigation/SectionPills', () => ({ default: () => null }));
vi.mock('../components/PageToolbar', () => ({ default: () => null }));
vi.mock('../modals/ImportAgentModal', () => ({ default: () => null }));
vi.mock('./components/AgentTypeModal', () => ({ default: () => null }));
vi.mock('./AgentCard', () => ({
  default: ({
    agent,
    section,
    folderLabel,
  }: {
    agent: Agent;
    section: string;
    folderLabel?: string;
  }) => (
    <div
      data-agent={agent.name}
      data-section={section}
      data-folder={folderLabel ?? ''}
    />
  ),
}));

import AgentsList from './AgentsList';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;
let location = '';

function LocationProbe() {
  const current = useLocation();
  location = current.pathname + current.search;
  return null;
}

const agent = (name: string, folder_id?: string, origin?: 'shared'): Agent =>
  ({ id: name, name, description: '', folder_id, origin }) as Agent;
const folder = (
  id: string,
  name: string,
  parent_id: string | null = null,
  counts: Partial<Folder> = {},
): Folder => ({
  id,
  name,
  parent_id,
  item_count: 0,
  folder_count: 0,
  ...counts,
});

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  dispatched.length = 0;
  search.query = '';
  search.total = 0;
  sections.user = [];
  sections.sharedWithYou = [];
  state.preference.agents = [];
  state.folders.tree.items = [];
  state.folders.tree.loaded = true;
  state.folders.tree.failed = false;
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const render = async (path: string) => {
  await act(async () =>
    root.render(
      <MemoryRouter initialEntries={[path]}>
        <AgentsList />
        <LocationProbe />
      </MemoryRouter>,
    ),
  );
};

const empties = () =>
  Array.from(
    container.querySelectorAll<HTMLElement>('[data-slot="empty-state"]'),
  );
const agentNames = () =>
  Array.from(container.querySelectorAll<HTMLElement>('[data-agent]')).map(
    (el) => el.dataset.agent,
  );
const tiles = () =>
  Array.from(container.querySelectorAll<HTMLElement>('[data-folder-tile]')).map(
    (el) => el.querySelector('[data-slot="card-title"]')?.textContent,
  );
const buttonLabels = () =>
  Array.from(container.querySelectorAll('button')).map((b) => b.textContent);

const expectTextOnlySm = (el: HTMLElement | undefined) => {
  expect(el?.dataset.size).toBe('sm');
  expect(el?.querySelector('svg')).toBeNull();
};

describe('AgentsList empties', () => {
  it('says no search results once, as a small text-only EmptyState', async () => {
    search.query = 'zzz';
    search.total = 3;
    await render('/agents/manage');
    const found = empties().filter((el) =>
      el.textContent?.includes('agents.noSearchResults'),
    );
    expect(found).toHaveLength(1);
    expectTextOnlySm(found[0]);
    expect(found[0].textContent).toContain('agents.tryDifferentSearch');
  });

  it('says no search results in a filtered view the same way', async () => {
    search.query = 'zzz';
    search.total = 3;
    await render('/agents/manage/mine');
    const found = empties().filter((el) =>
      el.textContent?.includes('agents.noSearchResults'),
    );
    expect(found).toHaveLength(1);
    expectTextOnlySm(found[0]);
  });

  it('offers New Agent in an empty section, with no stray margin', async () => {
    await render('/agents/manage');
    const empty = empties().find((el) =>
      el.textContent?.includes('agents.sections.user.emptyState'),
    );
    expect(empty?.dataset.size).toBe('sm');
    expect(
      empty?.querySelector('button[data-variant=outline] .lucide-plus'),
    ).toBeTruthy();
    const button = empty?.querySelector('button');
    expect(button?.textContent).toBe('agents.newAgent');
    expect(button?.className).not.toContain('ml-2');
  });

  it('offers New Agent in an empty filtered view', async () => {
    await render('/agents/manage/mine');
    const empty = empties().find((el) =>
      el.textContent?.includes('agents.sections.user.emptyState'),
    );
    expect(empty?.dataset.size).toBe('sm');
    expect(
      empty?.querySelector('button[data-variant=outline] .lucide-plus'),
    ).toBeTruthy();
    expect(empty?.querySelector('button')?.textContent).toBe('agents.newAgent');
  });

  it('keeps New folder, Import and a folder load error on an empty My agents', async () => {
    await render('/agents/manage/mine');
    expect(buttonLabels()).toEqual(
      expect.arrayContaining(['folders.newFolder', 'agents.importAgent']),
    );
    await act(async () => root.unmount());
    root = createRoot(container);
    state.folders.tree.loaded = false;
    state.folders.tree.failed = true;
    await render('/agents/manage/mine');
    const error = empties().find((el) =>
      el.textContent?.includes('folders.errors.loadFailed'),
    );
    expect(error?.textContent).toContain('retry');
  });
});

describe('AgentsList folders', () => {
  const setUp = () => {
    state.folders.tree.items = [
      folder('f1', 'Customer-facing', null, { item_count: 1, folder_count: 1 }),
      folder('f2', 'Internal ops', null, { item_count: 1 }),
      folder('f3', 'EU desk', 'f1'),
    ];
    const own = [agent('Loose'), agent('Support', 'f1'), agent('HR bot', 'f2')];
    const shared = [agent('Shared helper', 'f1', 'shared')];
    sections.user = own;
    sections.sharedWithYou = shared;
    search.total = own.length;
    state.preference.agents = [...own, ...shared];
  };

  it('shows top-level folders as tiles and only unfiled agents', async () => {
    setUp();
    await render('/agents/manage');
    expect(tiles()).toEqual(['Customer-facing', 'Internal ops']);
    // My agents keeps the loose one; Shared with you leaves out the one the
    // caller filed in a folder.
    expect(agentNames()).toEqual(['Loose']);
    expect(buttonLabels()).toEqual(
      expect.arrayContaining([
        'folders.newFolder',
        'agents.importAgent',
        'agents.newAgent',
      ]),
    );
  });

  it('opens a folder as its own place: crumbs, count line, nothing else', async () => {
    setUp();
    await render('/agents/manage?folder=f1');
    const crumbs = container.querySelector('nav[aria-label="breadcrumb"]');
    expect(crumbs?.textContent).toContain('folders.root.agent');
    expect(crumbs?.textContent).toContain('Customer-facing');
    expect(tiles()).toEqual(['EU desk']);
    // Own and shared agents filed here; no other section renders.
    expect(agentNames()).toEqual(['Support', 'Shared helper']);
    expect(container.textContent).not.toContain('workspace.page.sharedWithYou');
    expect(
      container.querySelector('button[aria-label="folders.menuLabel"]'),
    ).not.toBeNull();
  });

  it('allocates the remaining folder header width to the measured action bar', async () => {
    setUp();
    await render('/agents/manage?folder=f1');
    const row = container.querySelector('[data-slot="folder-crumb-row"]');
    expect(row?.querySelector('[data-slot="action-bar"]')).not.toBeNull();
    // An auto-sized second track locks the bar into its collapsed layout.
    expect(row?.className).toContain('_minmax(0,1fr)_auto]');
    expect(buttonLabels()).toEqual(
      expect.arrayContaining([
        'folders.newFolder',
        'agents.importAgent',
        'agents.newAgent',
      ]),
    );
  });

  it('keeps the whole trail for a link to a nested folder', async () => {
    setUp();
    await render('/agents/manage?folder=f3');
    const crumbs = container.querySelector('nav[aria-label="breadcrumb"]');
    expect(crumbs?.textContent).toContain('Customer-facing');
    expect(crumbs?.textContent).toContain('EU desk');
  });

  it('shows an empty folder with New agent', async () => {
    setUp();
    await render('/agents/manage?folder=f3');
    const empty = empties().find((el) =>
      el.textContent?.includes('folders.emptyTitle'),
    );
    expect(empty?.textContent).toContain('agents.folders.emptyHint');
    expect(empty?.querySelector('button')?.textContent).toBe('agents.newAgent');
  });

  it('searches flat: matching folders first, agents with their folder', async () => {
    setUp();
    search.query = 'desk';
    sections.user = [agent('Support', 'f1')];
    sections.sharedWithYou = [];
    await render('/agents/manage');
    expect(tiles()).toEqual(['EU desk']);
    const card = container.querySelector<HTMLElement>('[data-agent="Support"]');
    expect(card?.dataset.folder).toBe('Customer-facing');
  });

  it('sends an unknown folder back to the root with a toast', async () => {
    setUp();
    await render('/agents/manage?folder=gone');
    expect(location).toBe('/agents/manage');
    expect(
      dispatched.some(
        (action) =>
          (action as { type?: string }).type === 'actionToast/showActionToast',
      ),
    ).toBe(true);
  });

  it('shows a failed folder load with Retry', async () => {
    setUp();
    state.folders.tree.loaded = false;
    state.folders.tree.failed = true;
    state.folders.tree.items = [];
    await render('/agents/manage');
    const error = empties().find((el) =>
      el.textContent?.includes('folders.errors.loadFailed'),
    );
    expect(error?.textContent).toContain('retry');
  });
});
