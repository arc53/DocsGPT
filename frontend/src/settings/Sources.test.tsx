import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';

const {
  dispatch,
  follow,
  service,
  view,
  connectors,
  uploadProps,
  reconnect,
  knowledge,
  configModal,
  viewProps,
  changeModals,
  folderState,
  mounts,
  translate,
} = vi.hoisted(() => ({
  // Every t() call with its options (the mocked t returns the key alone).
  translate: vi.fn(),
  // Counts view mounts: each view instance carries its number.
  mounts: { count: 0 },
  // The workspace's folder tree (`folders.tree`); undefined is unloaded.
  folderState: {
    items: undefined as unknown[] | undefined,
    // The last load failed, with none before it.
    failed: false,
  },
  // The callbacks Convert to wiki and Enable GraphRAG were given.
  changeModals: {
    onConverted: null as null | (() => void),
    onEnabled: null as null | (() => void),
  },
  // The last props Source settings was given (its onSaved patches the card).
  configModal: {
    props: null as null | {
      modalState: string;
      onSaved: (
        patch: Record<string, unknown>,
        source: { id?: string },
      ) => void;
      onReingest: (
        source: { id?: string },
        options?: { removeManual?: boolean; storeRebuild?: string },
      ) => void;
      syncing?: boolean;
      document?: { id?: string } | null;
    },
  },
  // The last props each view was given.
  viewProps: {} as Record<string, Record<string, unknown>>,
  // The app-wide knowledge list (`preference.sourceDocs`); null is unloaded.
  knowledge: { docs: undefined as unknown },
  reconnect: vi.fn(),
  uploadProps: vi.fn(),
  connectors: {
    connections: [] as Record<string, unknown>[],
    // Syncs this session started (connectorsSlice.startedSyncs).
    startedSyncs: [] as Record<string, unknown>[],
    // The recent notification events (notifications.recentEvents).
    events: [] as Record<string, unknown>[],
  },
  // The heavy children: each view reports the canEdit and the citation
  // link it was given, and its Back leaves it.
  view:
    (testId: string) =>
    (props: {
      canEdit?: boolean;
      linkedChunk?: { id?: string; search: string };
      initialPath?: string;
      handleGoBack?: () => void;
      onBackToDocuments?: () => void;
      headerAction?: React.ReactNode;
      headerMenu?: React.ReactNode;
    }) => {
      const {
        canEdit,
        linkedChunk,
        initialPath,
        handleGoBack,
        onBackToDocuments,
        headerAction,
        headerMenu,
      } = props;
      viewProps[testId] = props;
      const [mount] = useState(() => ++mounts.count);
      return (
        <div
          data-testid={testId}
          data-mount={mount}
          data-can-edit={String(canEdit)}
          data-linked={
            linkedChunk ? `${linkedChunk.id}|${linkedChunk.search}` : ''
          }
          data-initial-path={initialPath ?? ''}
        >
          <button type="button" onClick={handleGoBack ?? onBackToDocuments}>
            VIEW BACK
          </button>
          <div data-testid="view-actions">
            {headerAction}
            {headerMenu}
          </div>
        </div>
      );
    },
  // Runs thunks, as the real store does; actions are only recorded.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- any action
  dispatch: vi.fn(function run(action: any): any {
    return typeof action === 'function' ? action(run, () => ({})) : action;
  }),
  service: {
    getConfig: vi.fn(),
    manageSync: vi.fn(),
    syncSource: vi.fn(),
    syncConnector: vi.fn(),
    reingestSource: vi.fn(),
    getDirectoryStructure: vi.fn(),
    // Where a linked source lives; none found by default.
    getSourceWorkspace: vi.fn(async () => ({ ok: false, status: 404 })),
  },
  // The follow into a linked source's workspace; resolves to whether the
  // app switched.
  follow: vi.fn(async (_workspace: unknown) => false),
}));

vi.mock('../conversation/followWorkspace', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../conversation/followWorkspace')>()),
  followItemWorkspace: (workspace: unknown) => () => follow(workspace),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: unknown) => {
      translate(key, options);
      return key;
    },
  }),
}));

vi.mock('react-redux', () => ({
  useDispatch: () => dispatch,
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      preference: { token: null, sourceDocs: knowledge.docs },
      upload: { tasks: [] },
      graphBuild: { builds: {} },
      connectors: {
        connections: connectors.connections,
        loaded: true,
        startedSyncs: connectors.startedSyncs,
      },
      notifications: { recentEvents: connectors.events },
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
      folders: folderState.items
        ? {
            tree: {
              items: folderState.items,
              loaded: !folderState.failed,
              loading: false,
              failed: folderState.failed,
              latestRequestId: null,
              removedParents: {},
            },
          }
        : undefined,
    }),
}));

vi.mock('../hooks', () => ({
  useDebouncedValue: (value: unknown) => value,
  useLoaderState: (initial: boolean) => useState(initial),
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

vi.mock('../api/services/userService', () => ({ default: service }));
vi.mock('../api/services/modelService', () => ({
  default: {
    getModels: vi.fn(async () => Response.json({ models: [] })),
    transformModels: vi.fn(() => []),
  },
}));
vi.mock('../preferences/preferenceApi', () => ({
  getDocs: vi.fn(async () => []),
  // null is a failed load; a page resolves with the docs.
  getDocsWithPagination: vi.fn(async () => ({
    docs: [],
    totalDocuments: 1,
    totalPages: 1,
    currentPage: 1,
    nextCursor: '',
  })),
}));

// The chunk view also shows the folder crumbs it was handed (see
// SourceFolderTrail), each a button that runs its crumb.
vi.mock('../components/Chunks', async () => {
  const { useSourceFolderTrail } =
    await import('../components/tree/folderTrail');
  const Base = view('chunks');
  return {
    default: (props: Parameters<typeof Base>[0]) => {
      const trail = useSourceFolderTrail();
      return (
        <>
          {Base(props)}
          <nav data-testid="folder-trail">
            {trail.map((crumb) => (
              <button key={crumb.label} type="button" onClick={crumb.onSelect}>
                {crumb.label}
              </button>
            ))}
          </nav>
        </>
      );
    },
  };
});
vi.mock('../components/FileTree', () => ({ default: view('file-tree') }));
vi.mock('../components/ConnectorTree', () => ({
  default: view('connector-tree'),
}));
vi.mock('../components/WebsiteTree', () => ({
  default: view('website-tree'),
}));
vi.mock('../components/WikiViewer', () => ({ default: view('wiki') }));
vi.mock('../components/graph/GraphSourceView', () => ({
  default: view('graph'),
}));
vi.mock('./SourceConfigModal', () => ({
  default: (props: NonNullable<typeof configModal.props>) => {
    configModal.props = props;
    return null;
  },
}));
vi.mock('./TestRetrievalModal', () => ({ default: () => null }));
vi.mock('./ConvertToWikiModal', () => ({
  default: (props: { onConverted: () => void }) => {
    changeModals.onConverted = props.onConverted;
    return null;
  },
}));
vi.mock('./WikiSettingsModal', () => ({
  default: ({ document }: { document: { name: string } }) => (
    <div data-testid="wiki-settings">{document.name}</div>
  ),
}));
vi.mock('./EnableGraphRAGModal', () => ({
  default: (props: { onEnabled: () => void }) => {
    changeModals.onEnabled = props.onEnabled;
    return null;
  },
}));
vi.mock('../teams/ShareToTeamModal', () => ({ default: () => null }));
vi.mock('../connectors/SignInAgainNotice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../connectors/SignInAgainNotice')>()),
  useSignInAgain: () => ({ reconnect, modals: null }),
}));
vi.mock('../upload/Upload', () => ({
  default: (props: unknown) => {
    uploadProps(props);
    return null;
  },
}));

import { syncForgotten } from '../connectors/connectorsSlice';
import type { Doc } from '../models/misc';
import { getDocs, getDocsWithPagination } from '../preferences/preferenceApi';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import Sources from './Sources';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const OWNER = ['delete', 'edit', 'manage_settings', 'reconnect', 'share'];
const EDITOR = ['edit', 'use', 'view_config'];
const VIEWER = ['use', 'view_config'];

const doc = (fields: Partial<Doc> = {}): Doc => ({
  id: 'src-1',
  name: 'Contracts',
  date: '',
  model: '',
  ...fields,
});

/** The URL: its path and its search, apart. */
function Where() {
  const location = useLocation();
  return (
    <>
      <div data-testid="path">{location.pathname}</div>
      <div data-testid="where">{location.search}</div>
    </>
  );
}

/** Renders the page at `entry` over the `listed` cards. */
const mount = (
  root: Root,
  listed: Doc[],
  {
    entry = '/settings/sources',
    onDelete = vi.fn(),
  }: {
    entry?: string;
    onDelete?: (index: number, doc: Doc) => void | Promise<unknown>;
  } = {},
) =>
  act(async () => {
    root.render(
      <MemoryRouter initialEntries={[entry]}>
        <Sources paginatedDocuments={listed} handleDeleteDocument={onDelete} />
        <Where />
      </MemoryRouter>,
    );
  });

/**
 * Makes the mocked store apply the knowledge list read back, as the real
 * slice does, and run thunks.
 */
const applyKnowledge = () => {
  const apply = (action: unknown): unknown => {
    if (typeof action === 'function') return action(apply, () => ({}));
    const { type, payload } = action as { type?: string; payload?: unknown };
    if (type === 'preference/setSourceDocs') knowledge.docs = payload;
    return action;
  };
  dispatch.mockImplementation(apply);
};

/** Opens the menu behind a trigger; returns its item labels. */
const openMenu = async (testId: string) => {
  const trigger = document.querySelector<HTMLButtonElement>(
    `[data-testid="${testId}"]`,
  )!;
  await act(async () => {
    trigger.dispatchEvent(
      new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
    );
    trigger.click();
  });
  return Array.from(
    document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
  ).map((el) => el.textContent);
};

/** Types into the page's search box. */
const typeSearch = async (value: string) => {
  const input = document.querySelector<HTMLInputElement>(
    '#document-search-input',
  )!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
};

/** The caller's one connection (`conn-1`), in `status`. */
const withConnection = (
  status: string,
  fields: Record<string, unknown> = {},
) => {
  connectors.connections = [
    {
      id: 'conn-1',
      connector_key: 'google_drive',
      name: 'Google Drive',
      icon: 'drive',
      status,
      account_label: 'alex@example.com',
      ...fields,
    },
  ];
};

describe('Sources access', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    dispatch.mockReset();
    Object.values(service).forEach((fn) => fn.mockReset());
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    connectors.connections = [];
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    connectors.connections = [];
  });

  const render = (document: Doc) => mount(root, [document]);

  const menuItems = () => openMenu('menu-button-src-1');

  const menuIcon = (label: string) =>
    Array.from(document.querySelectorAll<HTMLElement>('[role="menuitem"]'))
      .find((el) => el.textContent === label)
      ?.querySelector('svg')
      ?.getAttribute('class') ?? '';

  const clickItem = async (label: string) => {
    const item = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === label)!;
    await act(async () => item.click());
  };

  const toasts = () =>
    dispatch.mock.calls
      .map(([action]) => action)
      .filter((action) => action?.type === 'actionToast/showActionToast');

  // The real ConfirmationModal: pending on the delete's promise, and a
  // rejection keeps the dialog open with its message.
  it('keeps a failed delete in the confirm dialog with its message', async () => {
    const handleDeleteDocument = vi.fn(() =>
      Promise.reject(new Error('settings.sources.errors.forbidden')),
    );
    await mount(
      root,
      [doc({ access: 'owner', allowed_actions: [...OWNER, 'use'] })],
      { onDelete: handleDeleteDocument },
    );
    await menuItems();
    await clickItem('settings.sources.delete');
    // The confirm copy: the question as the title, the consequence below.
    expect(
      document.querySelector('[role="dialog"] [data-slot="dialog-description"]')
        ?.textContent,
    ).toBe('settings.sources.deleteConsequence');
    const submit = Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button'),
    ).find((b) => b.textContent === 'settings.sources.delete')!;
    expect(submit.getAttribute('data-variant')).toBe('destructive');
    await act(async () => submit.click());
    expect(handleDeleteDocument).toHaveBeenCalled();
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog).not.toBeNull();
    expect(dialog!.textContent).toContain('settings.sources.errors.forbidden');
  });

  const DETAILS = 'settings.sources.details.action';
  const VIEW = 'settings.sources.view';
  const TEST = 'settings.sources.testRetrieval.action';
  const CONVERT = 'settings.sources.wiki.convert.action';
  const SHARE = 'settings.sources.shareWithTeam';
  const DELETE = 'settings.sources.delete';
  const EDIT_CONFIG = 'settings.sources.editConfig';
  const VIEW_CONFIG = 'settings.sources.viewConfig';
  const FULL = [DETAILS, VIEW, EDIT_CONFIG, TEST, CONVERT, SHARE, DELETE];

  // `eye`: whether the config item carries the Eye icon, as every View
  // label does.
  it.each<[string, Partial<Doc>, string[], boolean | null]>([
    [
      'owner',
      { access: 'owner', allowed_actions: [...OWNER, 'use', 'view_config'] },
      FULL,
      false,
    ],
    // Converting copies the source into a new one of the owner's, which an
    // editor of a shared source could not open: no Convert for them.
    [
      'editor: edits but cannot share, delete or convert',
      {
        access: 'editor',
        ownership: 'team',
        team_access: 'editor',
        allowed_actions: EDITOR,
      },
      [DETAILS, VIEW, EDIT_CONFIG, TEST],
      false,
    ],
    // A blank source is turned into a wiki in place, not copied, which its
    // editors may do.
    [
      'editor of a blank source: converts it in place',
      {
        access: 'editor',
        ownership: 'team',
        team_access: 'editor',
        allowed_actions: EDITOR,
        blank: true,
      },
      [DETAILS, VIEW, EDIT_CONFIG, TEST, CONVERT],
      false,
    ],
    [
      'editor with editors_can_share / editors_can_delete',
      {
        access: 'editor',
        ownership: 'team',
        allowed_actions: [...EDITOR, 'share', 'delete'],
      },
      [DETAILS, VIEW, EDIT_CONFIG, TEST, SHARE, DELETE],
      false,
    ],
    [
      "a team's editor converts the team's source",
      {
        access: 'editor',
        origin: 'team',
        workspace: { kind: 'team', team_id: 't-1' },
        allowed_actions: EDITOR,
      },
      [DETAILS, VIEW, EDIT_CONFIG, TEST, CONVERT, SHARE],
      false,
    ],
    [
      'viewer: View config and Test retrieval only',
      {
        access: 'viewer',
        ownership: 'team',
        team_access: 'viewer',
        allowed_actions: VIEWER,
      },
      [DETAILS, VIEW, VIEW_CONFIG, TEST],
      true,
    ],
    [
      'viewer without view_config: no config item',
      { access: 'viewer', ownership: 'team', allowed_actions: ['use'] },
      [DETAILS, VIEW, TEST],
      null,
    ],
    // No access fields: the caller's own, filed like any.
    [
      'no access fields',
      {},
      [
        DETAILS,
        VIEW,
        EDIT_CONFIG,
        TEST,
        CONVERT,
        SHARE,
        'folders.moveToFolder',
        DELETE,
      ],
      false,
    ],
  ])('the card menu of %s', async (_, fields, expected, eye) => {
    await render(doc(fields));
    expect(await menuItems()).toEqual(expected);
    expect(menuIcon(TEST)).toContain('lucide-search-check');
    if (eye !== null)
      expect(
        menuIcon(eye ? VIEW_CONFIG : EDIT_CONFIG).includes('lucide-eye'),
      ).toBe(eye);
  });

  const detailsPanel = () =>
    document.querySelector<HTMLElement>('[role="dialog"]');

  it('Details shows the dates, the index and an older model, and the pencil opens Source settings', async () => {
    await render(
      doc({
        access: 'editor',
        allowed_actions: EDITOR,
        created_at: '2026-09-08T07:23:00Z',
        last_synced_at: '2026-09-08T07:23:00Z',
        updated_at: '2026-09-08T07:23:00Z',
        model: 'huggingface_sentence-transformers/all-mpnet-base-v2',
        model_current: false,
        tokens: 41280,
        chunk_count: null,
        byte_size: null,
      }),
    );
    await menuItems();
    await clickItem(DETAILS);
    const panel = detailsPanel()!;
    expect(panel.querySelector('h2')?.textContent).toBe('Contracts');
    expect(
      Array.from(panel.querySelectorAll('dt')).map((dt) => dt.textContent),
    ).toEqual([
      'settings.sources.details.added',
      'settings.sources.details.indexed',
      'settings.sources.details.changed',
      'settings.sources.tokens',
      'settings.sources.chunks',
      'settings.sources.details.indexedText',
      'settings.sources.details.model',
    ]);
    expect(panel.textContent).toContain('all-mpnet-base-v2');
    expect(panel.textContent).toContain('settings.sources.details.olderModel');
    expect(panel.textContent).toContain('settings.sources.details.notCounted');
    // Counts not known yet keep their rows, as a dash.
    const dd = Array.from(panel.querySelectorAll('dd')).map(
      (el) => el.textContent,
    );
    expect(dd[4]).toBe('—');
    expect(dd[5]).toBe('—');
    expect(panel.textContent).toContain(
      'settings.sources.details.noDescription',
    );

    const pencil = panel.querySelector<HTMLButtonElement>(
      'button[aria-label="settings.sources.editConfig"]',
    )!;
    await act(async () => pencil.click());
    expect(configModal.props?.modalState).toBe('ACTIVE');
    expect(configModal.props?.document?.id).toBe('src-1');
  });

  it('a viewer reads the details with no pencil and no Add one', async () => {
    await render(
      doc({
        access: 'viewer',
        ownership: 'team',
        allowed_actions: VIEWER,
        description: 'Carrier contracts, signed copies only.',
        model_current: true,
      }),
    );
    await menuItems();
    await clickItem(DETAILS);
    const panel = detailsPanel()!;
    expect(panel.textContent).toContain(
      'Carrier contracts, signed copies only.',
    );
    expect(panel.textContent).not.toContain('olderModel');
    expect(
      panel.querySelector('button[aria-label="settings.sources.editConfig"]'),
    ).toBeNull();
  });

  // A wiki is never re-ingested: its next page edit re-embeds every page.
  it('Details of a wiki on an older model says a page edit re-embeds it, not to re-ingest', async () => {
    await render(
      doc({
        type: 'wiki',
        access: 'owner',
        allowed_actions: OWNER,
        model: 'huggingface_sentence-transformers/all-mpnet-base-v2',
        model_current: false,
      }),
    );
    await menuItems();
    await clickItem(DETAILS);
    const panel = detailsPanel()!;
    expect(panel.textContent).toContain(
      'settings.sources.details.olderModelWiki',
    );
    expect(panel.textContent).not.toMatch(/olderModel(?!Wiki)/);
  });

  // The connection is managed on the Connectors page; a synced source's
  // menu keeps only what acts on the source itself.
  it('a synced source has no Manage connection item', async () => {
    withConnection('connected');
    await render(
      doc({
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
        connectionId: 'conn-1',
      } as Partial<Doc>),
    );
    const items = await menuItems();
    expect(items).not.toContain('settings.connectors.manageConnection');
    expect(items).toContain('settings.sources.editConfig');
    expect(items).toContain('settings.sources.delete');
  });

  // A source whose connection needs signing in again says so on its tile
  // and signs in again from there, without opening the source.
  it('reconnects a paused synced source from its tile', async () => {
    withConnection('reconnect_needed');
    reconnect.mockClear();
    await render(doc({ connectionId: 'conn-1' } as Partial<Doc>));
    // The state is a warning Badge, not a control.
    const badge = Array.from(
      container.querySelectorAll('[data-slot="badge"]'),
    ).find(
      (b) => b.textContent === 'settings.connectors.status.needsReconnecting',
    )!;
    expect(badge.getAttribute('data-variant')).toBe('warning');
    expect(badge.hasAttribute('tabindex')).toBe(false);
    expect(container.textContent).not.toContain(
      'settings.connectors.detail.paused',
    );
    const button = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.connectors.status.reconnect',
    )!;
    expect(button).toBeDefined();
    // A sibling of the card's own button, never inside it.
    expect(button.closest('[role="button"]')).toBeNull();
    expect(button.parentElement!.closest('button')).toBeNull();
    await act(async () => button.click());
    expect(reconnect).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'conn-1', connector_key: 'google_drive' }),
    );
    // Only the reconnect: the source view stays closed.
    expect(container.querySelector('[data-testid="chunks"]')).toBeNull();
  });

  // The same rule as Tools and the nav dot: an expired or failing sign-in.
  it.each([
    ['error', true],
    ['disconnected', false],
    ['connected', false],
  ])('status %s offers Reconnect: %s', async (status, shown) => {
    withConnection(status);
    await render(doc({ connectionId: 'conn-1' } as Partial<Doc>));
    expect(
      Array.from(container.querySelectorAll('button')).some(
        (b) => b.textContent === 'settings.connectors.status.reconnect',
      ),
    ).toBe(shown);
  });

  // DESIGN "A clickable card that holds a link": the card opens through a
  // stretched button; the menu and Reconnect are its siblings.
  it('opens the source through a stretched button, controls beside it', async () => {
    withConnection('reconnect_needed');
    await render(doc({ connectionId: 'conn-1' } as Partial<Doc>));
    expect(container.querySelector('[role="button"]')).toBeNull();
    const open = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Contracts"]',
    )!;
    expect(open).not.toBeNull();
    expect(open.querySelector('button, a, [tabindex]')).toBeNull();
    const menu = container.querySelector<HTMLElement>(
      '[data-testid="menu-button-src-1"]',
    )!;
    expect(open.contains(menu)).toBe(false);
    const card = open.closest('[data-slot="card"]')!;
    // Names the connection from the Knowledge namespace.
    expect(card.textContent).toContain('settings.sources.viaConnection');
    expect(card.textContent).not.toContain('settings.tools.viaConnection');
    // The ⋯ opens its menu and leaves the source closed; the card opens it.
    expect(await menuItems()).toContain('settings.sources.view');
    expect(container.querySelector('[data-testid="chunks"]')).toBeNull();
    await act(async () => open.click());
    expect(container.querySelector('[data-testid="chunks"]')).not.toBeNull();
  });

  it('counts the files of a synced source on its card', async () => {
    withConnection('connected');
    await render(doc({ connectionId: 'conn-1', files: 12 } as Partial<Doc>));
    const card = container.querySelector('[data-slot="card"]')!;
    expect(card.textContent).toContain('settings.sources.viaConnectionFiles');
  });

  // Leaving Knowledge loses nothing, so its Add knowledge may browse the
  // whole Connectors page; the other openers keep the list in the dialog.
  it('lets Add knowledge browse the syncing connectors from Knowledge', async () => {
    await render(doc());
    uploadProps.mockClear();
    const add = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.sources.addSource',
    )!;
    await act(async () => add.click());
    const props = uploadProps.mock.calls.at(-1)![0] as {
      onBrowseConnectors?: () => void;
    };
    await act(async () => props.onBrowseConnectors!());
    expect(container.querySelector('[data-testid="path"]')?.textContent).toBe(
      '/settings/connectors',
    );
    expect(container.querySelector('[data-testid="where"]')?.textContent).toBe(
      '?capability=sync',
    );
  });

  // A synced wiki: its Settings is Wiki settings, the owner's alone, and it
  // never syncs.
  it.each([
    ['owner', 'owner', [...OWNER, 'use'], true],
    ['editor', 'editor', EDITOR, false],
    ['viewer', 'viewer', VIEWER, false],
  ] as const)(
    "a wiki's Settings for its %s",
    async (_, access, allowed, settings) => {
      await render(
        doc({
          type: 'url',
          syncFrequency: 'weekly',
          config: { kind: 'wiki' },
          access,
          allowed_actions: [...allowed],
        }),
      );
      const items = await menuItems();
      expect(items).not.toContain('settings.sources.syncNow');
      // Labelled Settings, like every source's.
      expect(items.includes('settings.sources.editConfig')).toBe(settings);
      if (!settings) return;
      await clickItem('settings.sources.editConfig');
      expect(
        document.querySelector('[data-testid="wiki-settings"]')?.textContent,
      ).toBe('Contracts');
    },
  );

  it.each([
    ['editor', EDITOR, true],
    ['viewer', VIEWER, false],
  ] as const)(
    'sync and reingest are editor actions (%s)',
    async (access, allowed, shown) => {
      await render(
        doc({
          syncFrequency: 'daily',
          ingestStatus: 'failed',
          access,
          allowed_actions: [...allowed],
        }),
      );
      const items = await menuItems();
      expect(items.includes('settings.sources.reingest')).toBe(shown);
      expect(items.includes('settings.sources.syncNow')).toBe(shown);
      // The schedule lives in Settings, not as menu rows.
      expect(items).not.toContain('settings.sources.syncFrequency.option');
    },
  );

  // A 403 reads as "not allowed" whatever its body; another refusal says
  // why (the codes are syncRefusal's, see syncRefusal.test).
  it.each([
    [
      403,
      { success: false, message: 'Forbidden' },
      'settings.sources.errors.forbidden',
    ],
    [
      400,
      { success: false, code: 'wiki', error: 'English' },
      'settings.connectors.detail.syncRefusedWiki',
    ],
    [400, { success: false, message: 'Nothing to sync.' }, 'Nothing to sync.'],
  ])(
    'a Sync now refused with %i says why (%o)',
    async (status, body, message) => {
      service.syncSource.mockResolvedValue({
        ok: false,
        status,
        json: async () => body,
      });
      await render(doc({ syncFrequency: 'daily' }));
      await menuItems();
      await clickItem('settings.sources.syncNow');
      expect(toasts()).toEqual([
        expect.objectContaining({
          payload: { variant: 'destructive', message },
        }),
      ]);
    },
  );

  it('a successful Sync now says the sync started', async () => {
    service.syncConnector.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ success: true }),
    });
    await render(doc({ type: 'connector:file', syncFrequency: 'weekly' }));
    await menuItems();
    await clickItem('settings.sources.syncNow');
    expect(service.syncConnector).toHaveBeenCalledWith('src-1', null);
    expect(toasts()).toEqual([
      expect.objectContaining({
        payload: {
          variant: 'success',
          message: 'settings.sources.syncStarted',
        },
      }),
    ]);
  });

  it('a synced card: Sync now, one Settings, no schedule rows, Delete set apart', async () => {
    await render(
      doc({
        type: 's3',
        connectionId: 'conn-1',
        syncFrequency: 'weekly',
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    expect(await menuItems()).toEqual([
      'settings.sources.details.action',
      'settings.sources.view',
      'settings.sources.syncNow',
      'settings.sources.editConfig',
      'settings.sources.testRetrieval.action',
      'settings.sources.wiki.convert.action',
      'settings.sources.shareWithTeam',
      'settings.sources.delete',
    ]);
    const separator = document.querySelector(
      '[role="menu"] [role="separator"]',
    );
    expect(separator?.nextElementSibling?.textContent).toBe(
      'settings.sources.delete',
    );
  });

  it('a website card has one Settings item, not two', async () => {
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        syncFrequency: 'weekly',
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    const items = await menuItems();
    expect(items).not.toContain('settings.sources.website.settingsTitle');
    expect(
      items.filter((item) => item === 'settings.sources.editConfig'),
    ).toHaveLength(1);
  });

  it('a schedule saved in Settings updates the card, not the whole grid', async () => {
    const listed = doc({ type: 's3', syncFrequency: 'never' });
    await render(listed);
    await menuItems();
    await clickItem('settings.sources.editConfig');
    expect(configModal.props!.modalState).toBe('ACTIVE');
    vi.mocked(getDocsWithPagination).mockClear();
    dispatch.mockClear();
    await act(async () =>
      configModal.props!.onSaved(
        { syncFrequency: 'weekly' },
        configModal.props!.document!,
      ),
    );
    expect(getDocsWithPagination).not.toHaveBeenCalled();
    const patched = dispatch.mock.calls
      .map(([action]) => action)
      .find((action) => action?.type === 'preference/setPaginatedDocuments');
    expect(patched?.payload).toEqual([{ ...listed, syncFrequency: 'weekly' }]);
  });

  it('a scheduled card says how it stays current instead of its date', async () => {
    await render(
      doc({ type: 's3', syncFrequency: 'weekly', date: '2026-10-21' }),
    );
    expect(container.textContent).toContain('settings.sources.website.synced');
  });

  // The toast and the upload row's error: a 403 toasts as "not allowed";
  // a coded refusal is worded by syncRefusal (its codes: syncRefusal.test).
  it.each([
    [
      403,
      { success: false, message: 'Forbidden' },
      'settings.sources.errors.forbidden',
      'Forbidden',
    ],
    [
      409,
      { success: false, code: 'reconnect_needed', error: 'English' },
      'settings.connectors.detail.syncRefusedReconnect',
      'settings.connectors.detail.syncRefusedReconnect',
    ],
  ])(
    'a reingest refused with %i says why (%o)',
    async (status, body, toast, rowError) => {
      service.reingestSource.mockResolvedValue({
        ok: false,
        status,
        json: async () => body,
      });
      await render(doc({ ingestStatus: 'failed' }));
      await menuItems();
      await clickItem('settings.sources.reingest');
      expect(toasts().map((action) => action.payload.message)).toEqual([toast]);
      const failed = dispatch.mock.calls
        .map(([action]) => action)
        .find((action) => action?.payload?.updates?.status === 'failed');
      expect(failed?.payload.updates.errorMessage).toBe(rowError);
    },
  );

  // A reingest asked to remove the chunks added by hand can answer that some
  // are left: a warning in the app's words, with how many went when known,
  // whether the reingest was queued or not.
  it.each([
    [200, { success: true, task_id: 't1', manual_chunks_removed: 3 }, null],
    [
      200,
      {
        success: true,
        task_id: 't1',
        manual_chunks_removed: 3,
        manual_chunks_error: 'English',
      },
      'settings.sources.manualChunksSomeRemoved',
    ],
    [
      200,
      { success: true, task_id: 't1', manual_chunks_error: 'English' },
      'settings.sources.manualChunksNotAllRemoved',
    ],
    [
      200,
      {
        success: true,
        task_id: 't1',
        manual_chunks_removed: 0,
        manual_chunks_error: 'English',
      },
      'settings.sources.manualChunksNotAllRemoved',
    ],
    [
      400,
      {
        success: false,
        manual_chunks_removed: 3,
        manual_chunks_error: 'English',
      },
      'settings.sources.manualChunksSomeRemoved',
    ],
  ])(
    'a reingest that removes the chunks added by hand answering %i (%o) warns with %s',
    async (status, body, warning) => {
      service.reingestSource.mockResolvedValue({
        ok: status === 200,
        status,
        json: async () => body,
      });
      const listed = doc({ type: 's3' });
      await render(listed);
      await menuItems();
      await clickItem('settings.sources.editConfig');
      translate.mockClear();
      await act(async () =>
        configModal.props!.onReingest(configModal.props!.document!, {
          removeManual: true,
        }),
      );
      expect(service.reingestSource).toHaveBeenCalledWith(
        { source_id: 'src-1', remove_manual: true },
        null,
      );
      const warnings = toasts().filter(
        (action) => action.payload.variant === 'warning',
      );
      expect(warnings.map((action) => action.payload.message)).toEqual(
        warning ? [warning] : [],
      );
      expect(JSON.stringify(toasts())).not.toContain('English');
      if (warning === 'settings.sources.manualChunksSomeRemoved') {
        expect(translate).toHaveBeenCalledWith(
          warning,
          expect.objectContaining({ count: 3, formatted: '3' }),
        );
      }
      // A reingest that was not queued still fails its upload row.
      const failed = dispatch.mock.calls
        .map(([action]) => action)
        .find((action) => action?.payload?.updates?.status === 'failed');
      expect(failed?.payload.updates.errorMessage).toBe(
        status === 200 ? undefined : 'settings.sources.errors.reingest',
      );
    },
  );

  const openView = async (document: Doc) => {
    await render(document);
    await act(async () =>
      container.querySelector<HTMLElement>('[aria-label="Contracts"]')!.click(),
    );
  };

  const canEditOf = (testId: string) =>
    container
      .querySelector(`[data-testid="${testId}"]`)
      ?.getAttribute('data-can-edit');

  it.each([
    ['chunks', {}],
    ['file-tree', { isNested: true }],
    ['connector-tree', { isNested: true, type: 'connector:file' }],
    ['wiki', { type: 'wiki' }],
    ['graph', { config: { kind: 'graphrag' } }],
  ] as const)(
    'the %s view is read-only for a viewer',
    async (testId, fields) => {
      await openView(
        doc({ ...fields, access: 'viewer', allowed_actions: VIEWER }),
      );
      expect(canEditOf(testId)).toBe('false');
    },
  );

  const viewMenu = () => openMenu('source-view-menu');

  it('opens settings from a store warning, blocks ordinary sync and sends only the confirmed save', async () => {
    const change = { indexed: 'pgvector', configured: 'faiss' };
    const source = doc({
      type: 'connector:file',
      isNested: true,
      vector_store_mismatch: change,
    });
    await openView(source);
    expect(translate).toHaveBeenCalledWith(
      'settings.sources.storeChange.paused',
      expect.objectContaining(change),
    );
    expect(canEditOf('connector-tree')).toBe('false');
    expect(viewProps['connector-tree'].canSync).toBe(false);
    const warning = container.querySelector('[data-store-change]')!;
    expect(warning.textContent).toContain(
      'settings.sources.storeChange.instructions',
    );
    expect(warning.querySelector('a')?.getAttribute('href')).toContain(
      '#rebuild-a-source-after-changing-stores',
    );
    await act(async () => warning.querySelector('button')!.click());
    expect(configModal.props?.modalState).toBe('ACTIVE');
    expect(service.reingestSource).not.toHaveBeenCalled();
    service.reingestSource.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ success: true }),
    });
    await act(async () =>
      configModal.props!.onReingest(source, { storeRebuild: 'from-this-save' }),
    );
    expect(service.reingestSource).toHaveBeenCalledWith(
      { source_id: 'src-1', store_rebuild: 'from-this-save' },
      null,
    );
  });

  it.each([
    ['file-tree', 'editor', EDITOR, true],
    ['file-tree', 'viewer', VIEWER, false],
    ['graph', 'editor', EDITOR, true],
  ] as const)(
    'a store change leaves the %s of an %s only file deletes',
    async (testId, access, allowed_actions, canRemove) => {
      await openView(
        doc({
          isNested: true,
          access,
          allowed_actions,
          vector_store_mismatch: { indexed: 'qdrant', configured: 'pgvector' },
          ...(testId === 'graph' ? { config: { kind: 'graphrag' } } : {}),
        }),
      );
      expect(canEditOf(testId)).toBe('false');
      expect(viewProps[testId].canRemove).toBe(canRemove);
    },
  );

  it('offers no file delete while the store could not be checked', async () => {
    await openView(
      doc({
        isNested: true,
        access: 'editor',
        allowed_actions: EDITOR,
        vector_store_mismatch: { indexed: 'unknown', configured: 'pgvector' },
      }),
    );
    expect(canEditOf('file-tree')).toBe('false');
    expect(viewProps['file-tree'].canRemove).toBe(false);
  });

  it('shows a store that could not be checked as a paused sync, with no way to a rebuild', async () => {
    translate.mockClear();
    await openView(
      doc({
        type: 'connector:file',
        isNested: true,
        vector_store_mismatch: { indexed: 'unknown', configured: 'faiss' },
      }),
    );
    expect(viewProps['connector-tree'].canSync).toBe(false);
    const warning = container.querySelector('[data-store-change]')!;
    expect(warning.textContent).toContain(
      'settings.sources.storeChange.unchecked',
    );
    expect(warning.querySelector('button, a')).toBeNull();
    expect(translate).not.toHaveBeenCalledWith(
      'settings.sources.storeChange.paused',
      expect.anything(),
    );
  });

  it('the opened source has the card menu, less View and Test retrieval, last', async () => {
    await openView(
      doc({
        isNested: true,
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    const actions = container.querySelector('[data-testid="view-actions"]')!;
    expect(actions.firstElementChild?.textContent).toBe(
      'settings.sources.testRetrieval.action',
    );
    expect(actions.lastElementChild?.getAttribute('data-testid')).toBe(
      'source-view-menu',
    );
    expect(await viewMenu()).toEqual([
      'settings.sources.details.action',
      'settings.sources.editConfig',
      'settings.sources.wiki.convert.action',
      'settings.sources.shareWithTeam',
      'settings.sources.deleteSource',
    ]);
  });

  const WEBSITE_OWNER: Partial<Doc> = {
    isNested: true,
    website: { hosts: ['docs.x.io'], pages: 9 },
    syncFrequency: 'weekly',
    date: '2026-10-20T10:00:00Z',
    access: 'owner',
    allowed_actions: [...OWNER, 'use', 'view_config'],
  };
  // The views that wait for a website's sync: its page list, and the graph
  // view around it.
  const WEBSITE_VIEWS = [
    ['website-tree', WEBSITE_OWNER],
    [
      'graph',
      { ...WEBSITE_OWNER, config: { kind: 'graphrag' } as Doc['config'] },
    ],
  ] as const;

  const syncNowItem = () =>
    Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === 'settings.sources.syncNow')!;

  // Its menu keeps Sync now (Add pages is the primary).
  it.each(WEBSITE_VIEWS)(
    "the %s view's Sync now hands the view the sync, and is off until its wait ends",
    async (testId, fields) => {
      service.syncSource.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ success: true, task_id: 'task-s' }),
      });
      await openView(doc(fields));
      expect(viewProps[testId].sync).toBeFalsy();
      const before = Date.now();
      await viewMenu();
      await clickItem('settings.sources.syncNow');
      expect(service.syncSource).toHaveBeenCalledWith(
        { source_id: 'src-1' },
        null,
      );
      const sync = viewProps[testId].sync as {
        startedAt: number;
        taskId: string | null;
      };
      expect(sync.taskId).toBe('task-s');
      expect(sync.startedAt).toBeGreaterThanOrEqual(before);
      expect(sync.startedAt).toBeLessThanOrEqual(Date.now());
      // The toast still says it started.
      expect(toasts()).toEqual([
        expect.objectContaining({
          payload: expect.objectContaining({ variant: 'success' }),
        }),
      ]);

      // Settings, from the same view, says the same in its footer.
      await viewMenu();
      await clickItem('settings.sources.editConfig');
      expect(configModal.props!.syncing).toBe(true);
      await viewMenu();
      expect(syncNowItem().hasAttribute('data-disabled')).toBe(true);

      const onSyncSettled = viewProps[testId].onSyncSettled as (
        settled: unknown,
      ) => void;
      await act(async () => onSyncSettled(sync));
      expect(viewProps[testId].sync).toBeFalsy();
      expect(configModal.props!.syncing).toBe(false);
      // The menu is still open, and its Sync now is back.
      expect(syncNowItem().hasAttribute('data-disabled')).toBe(false);
    },
  );

  it.each(WEBSITE_VIEWS)(
    "the %s view's Sync now is off while the view reports a change in flight",
    async (testId, fields) => {
      await openView(doc(fields));
      const onBusyChange = viewProps[testId].onBusyChange as (
        busy: boolean,
      ) => void;
      expect(onBusyChange).toBeInstanceOf(Function);
      await act(async () => onBusyChange(true));
      await viewMenu();
      expect(syncNowItem().hasAttribute('data-disabled')).toBe(true);
      await clickItem('settings.sources.editConfig');
      expect(configModal.props!.syncing).toBe(true);

      await act(async () => onBusyChange(false));
      expect(configModal.props!.syncing).toBe(false);
      await viewMenu();
      expect(syncNowItem().hasAttribute('data-disabled')).toBe(false);
    },
  );

  it('a refused Sync now hands the tree nothing to wait on', async () => {
    service.syncSource.mockResolvedValue({
      ok: false,
      status: 400,
      json: async () => ({ success: false, message: 'Nothing to sync.' }),
    });
    await openView(doc(WEBSITE_OWNER));
    await viewMenu();
    await clickItem('settings.sources.syncNow');
    expect(viewProps['website-tree'].sync).toBeFalsy();
  });

  it('a finished page change reads the open website source again', async () => {
    await openView(doc(WEBSITE_OWNER));
    const fetchPage = vi.mocked(getDocsWithPagination);
    fetchPage.mockClear();
    vi.mocked(getDocs).mockResolvedValueOnce([
      doc({
        ...WEBSITE_OWNER,
        website: { hosts: ['docs.x.io', 'blog.x.io'], pages: 12 },
        date: '2026-10-23T09:00:00Z',
      }),
    ]);
    const onPagesChanged = viewProps['website-tree'].onPagesChanged as
      (() => void) | undefined;
    expect(onPagesChanged).toBeInstanceOf(Function);
    await act(async () => onPagesChanged!());
    // The card's page count and the byline's hosts and date follow.
    expect(fetchPage).toHaveBeenCalled();
    expect(viewProps['website-tree'].hosts).toEqual(['docs.x.io', 'blog.x.io']);
    expect(viewProps['website-tree'].syncedAt).toBe('2026-10-23T09:00:00Z');
  });

  it("Source settings saved on an open website view make its tree read the source's list again", async () => {
    await openView(doc(WEBSITE_OWNER));
    const before = viewProps['website-tree'].settingsVersion as number;
    await viewMenu();
    await clickItem('settings.sources.editConfig');
    await act(async () =>
      configModal.props!.onSaved(
        { syncFrequency: 'weekly' },
        configModal.props!.document!,
      ),
    );
    expect(viewProps['website-tree'].settingsVersion).toBe(before + 1);
  });

  it.each(['onConverted', 'onEnabled'] as const)(
    'an open source follows its own change (%s) from the knowledge list',
    async (callback) => {
      await openView(doc({ isNested: true, access: 'owner' }));
      // A source opened from a citation may be off this page: the
      // knowledge list carries its new state.
      vi.mocked(getDocs).mockResolvedValueOnce([
        doc({
          isNested: true,
          access: 'owner',
          config: { kind: 'graphrag' } as Doc['config'],
        }),
      ]);
      await act(async () => changeModals[callback]!());
      expect(getDocs).toHaveBeenCalled();
      expect(container.querySelector('[data-testid="graph"]')).not.toBeNull();
    },
  );

  it('a graph source whose connection was removed tells the view it cannot sync', async () => {
    await openView(
      doc({
        isNested: true,
        type: 'connector:file',
        connectionId: null,
        config: { kind: 'graphrag' } as Doc['config'],
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    expect(viewProps.graph.canSync).toBe(false);
  });

  it('a GraphRAG website source hands its pages to the graph view', async () => {
    const website = { hosts: ['docs.x.io'], pages: 9 };
    await openView(
      doc({
        isNested: true,
        config: { kind: 'graphrag' } as Doc['config'],
        website,
        syncFrequency: 'weekly',
        date: '2026-10-20T10:00:00Z',
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    expect(viewProps.graph).toEqual(
      expect.objectContaining({
        website,
        syncFrequency: 'weekly',
        syncedAt: '2026-10-20T10:00:00Z',
      }),
    );
  });

  it.each([
    ['an S3 source', { type: 's3', connectionId: 'conn-1' }],
    ['a scheduled GitHub source', { type: 'github', syncFrequency: 'weekly' }],
  ] as const)(
    '%s opens with the synced header, Sync now not repeated in its menu',
    async (_, fields) => {
      withConnection('connected', { name: 'Amazon S3', icon: 's3' });
      await openView(
        doc({
          ...fields,
          isNested: true,
          access: 'owner',
          allowed_actions: [...OWNER, 'use', 'view_config'],
        }),
      );
      expect(
        container.querySelector('[data-testid="connector-tree"]'),
      ).not.toBeNull();
      expect(container.querySelector('[data-testid="file-tree"]')).toBeNull();
      expect(viewProps['connector-tree'].sourceType).toBe(fields.type);
      if ('connectionId' in fields)
        expect(viewProps['connector-tree'].connection).toEqual(
          expect.objectContaining({ name: 'Amazon S3' }),
        );
      expect(await viewMenu()).not.toContain('settings.sources.syncNow');
    },
  );

  it('a flat synced source gets Sync now beside Test retrieval', async () => {
    await openView(
      doc({
        type: 'github',
        syncFrequency: 'weekly',
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    const labels = Array.from(
      container.querySelectorAll('[data-testid="view-actions"] > button'),
    ).map((b) => b.textContent);
    expect(labels).toEqual([
      'settings.sources.testRetrieval.action',
      'settings.sources.syncNow',
      '',
    ]);
  });

  it('an opened source says how many files its last sync could not read, and retries them', async () => {
    service.syncConnector.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ success: true }),
    });
    await openView(
      doc({
        type: 'connector:file',
        syncFrequency: 'weekly',
        filesFailed: 3,
        access: 'owner',
        allowed_actions: [...OWNER, 'use', 'view_config'],
      }),
    );
    const note = Array.from(container.querySelectorAll('[role="note"]')).find(
      (el) => el.textContent?.includes('settings.sources.filesFailed'),
    );
    expect(note).toBeTruthy();
    const retry = Array.from(note!.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.sources.retryFailedFiles',
    )!;
    await act(async () => {
      retry.click();
    });
    expect(service.syncConnector).toHaveBeenCalledWith('src-1', null);
  });

  it('a source whose files were all read shows no such note', async () => {
    await openView(
      doc({ type: 'connector:file', syncFrequency: 'weekly', filesFailed: 0 }),
    );
    expect(container.textContent).not.toContain('settings.sources.filesFailed');
  });

  it('an opened source shows what its OCR was billed this period', async () => {
    await openView(
      doc({
        type: 'connector:file',
        syncFrequency: 'weekly',
        ocr: {
          pages: 240,
          cost_usd: 0.96,
          last_run_at: '2026-11-27T13:02:00+00:00',
          period_start: '2026-11-01T00:00:00+00:00',
          period_pages: 1240,
          period_cost_usd: 4.96,
        },
      }),
    );
    expect(container.textContent).toContain('settings.sources.ocrUsage');
  });

  it('a source with no OCR billed this period shows no such line', async () => {
    await openView(
      doc({
        type: 'connector:file',
        syncFrequency: 'weekly',
        ocr: {
          pages: 240,
          cost_usd: 0.96,
          last_run_at: '2026-10-27T13:02:00+00:00',
          period_start: '2026-11-01T00:00:00+00:00',
          period_pages: 0,
          period_cost_usd: 0,
        },
      }),
    );
    expect(container.textContent).not.toContain('settings.sources.ocrUsage');
  });

  it('a source never billed OCR shows no such line', async () => {
    await openView(doc({ type: 'connector:file', syncFrequency: 'weekly' }));
    expect(container.textContent).not.toContain('settings.sources.ocrUsage');
  });

  it('Delete from the opened source returns to the list', async () => {
    const handleDeleteDocument = vi.fn(async () => undefined);
    const listed = doc({
      isNested: true,
      access: 'owner',
      allowed_actions: [...OWNER, 'use'],
    });
    await mount(root, [listed], { onDelete: handleDeleteDocument });
    await act(async () =>
      container.querySelector<HTMLElement>('[aria-label="Contracts"]')!.click(),
    );
    await viewMenu();
    await clickItem('settings.sources.deleteSource');
    const submit = Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button'),
    ).find((b) => b.textContent === 'settings.sources.delete')!;
    await act(async () => submit.click());
    expect(handleDeleteDocument).toHaveBeenCalledWith(0, listed);
    expect(container.querySelector('[data-testid="file-tree"]')).toBeNull();
    expect(container.querySelector('[aria-label="Contracts"]')).not.toBeNull();
  });

  it('the source view is editable for an editor', async () => {
    await openView(
      doc({ isNested: true, access: 'editor', allowed_actions: EDITOR }),
    );
    expect(canEditOf('file-tree')).toBe('true');
  });
});

describe('Sources paging', () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchPage = vi.mocked(getDocsWithPagination);

  beforeEach(() => {
    localStorage.clear();
    fetchPage.mockReset();
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    vi.unstubAllGlobals();
  });

  const render = (entry = '/settings/sources') =>
    mount(root, [doc()], { entry });

  const response = (currentPage: number, total = 86) => ({
    docs: [doc()],
    totalDocuments: total,
    totalPages: Math.ceil(total / 12),
    currentPage,
    nextCursor: '',
  });

  const where = () =>
    container.querySelector('[data-testid="where"]')!.textContent;

  const stubWidth = (desktop: boolean) =>
    vi.stubGlobal('matchMedia', () => ({ matches: desktop }));

  it('shows a failed load as an error with Retry, not "no sources"', async () => {
    fetchPage.mockResolvedValue(null);
    await render();
    const state = container.querySelector<HTMLElement>(
      '[data-slot="empty-state"][data-tone="destructive"]',
    )!;
    expect(state).not.toBeNull();
    expect(state.textContent).toContain('settings.sources.loadError');
    expect(
      container.querySelector('[data-testid="menu-button-src-1"]'),
    ).toBeNull();
    fetchPage.mockResolvedValue(response(1));
    const retry = Array.from(state.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(
      container.querySelector(
        '[data-slot="empty-state"][data-tone="destructive"]',
      ),
    ).toBeNull();
  });

  it('asks for 24 per page on desktop', async () => {
    stubWidth(true);
    fetchPage.mockResolvedValue(response(1));
    await render();
    expect(fetchPage.mock.calls[0][3]).toBe(24);
  });

  it('asks for 12 per page below desktop, starting on the page in the URL', async () => {
    stubWidth(false);
    fetchPage.mockResolvedValue(response(3));
    await render('/settings/sources?page=3');
    expect(fetchPage).toHaveBeenCalledTimes(1);
    const [, , page, rows] = fetchPage.mock.calls[0];
    expect(page).toBe(3);
    expect(rows).toBe(12);
    expect(where()).toBe('?page=3');
  });

  it('pages with the numbered pager and keeps the page in the URL', async () => {
    fetchPage.mockResolvedValue(response(1));
    await render();
    const pager = container.querySelector('[data-slot="pagination-full"]')!;
    expect(pager.textContent).toContain('settings.sources.pageRange');
    const page2 = pager.querySelector<HTMLButtonElement>(
      '[aria-label="pagination.goToPage"]:not([aria-current])',
    )!;
    fetchPage.mockResolvedValue(response(2));
    await act(async () => page2.click());
    expect(fetchPage.mock.lastCall![2]).toBe(2);
    expect(where()).toBe('?page=2');
  });

  // Deleting the last card on the last page: the server clamps the page.
  it('follows the page the server clamped to', async () => {
    fetchPage.mockResolvedValue(response(7, 84));
    await render('/settings/sources?page=8');
    expect(where()).toBe('?page=7');
  });

  // The last card on the last page: the page is fetched again after the
  // delete, so the server's clamp moves the grid back a page (not an empty
  // "no sources yet" while other sources exist).
  it('refetches after a delete and follows the clamped page', async () => {
    fetchPage.mockResolvedValue(response(8, 85));
    const handleDeleteDocument = vi.fn(async () => undefined);
    await mount(
      root,
      [doc({ access: 'owner', allowed_actions: [...OWNER, 'use'] })],
      { entry: '/settings/sources?page=8', onDelete: handleDeleteDocument },
    );
    await openMenu('menu-button-src-1');
    const item = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === 'settings.sources.delete')!;
    await act(async () => item.click());
    fetchPage.mockClear();
    fetchPage.mockResolvedValue(response(7, 84));
    const submit = Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button'),
    ).find((b) => b.textContent === 'settings.sources.delete')!;
    await act(async () => submit.click());
    expect(handleDeleteDocument).toHaveBeenCalled();
    expect(fetchPage).toHaveBeenCalled();
    expect(fetchPage.mock.calls[0][2]).toBe(8);
    expect(where()).toBe('?page=7');
  });

  it('uses the remembered page size', async () => {
    localStorage.setItem('DocsGPTPageSize:sources', '48');
    fetchPage.mockResolvedValue(response(1));
    await render();
    expect(fetchPage.mock.calls[0][3]).toBe(48);
  });

  it('a new search starts on page 1', async () => {
    fetchPage.mockResolvedValue(response(3));
    await render('/settings/sources?page=3');
    fetchPage.mockResolvedValue(response(1, 5));
    await typeSearch('tender');
    const [, , page, , search] = fetchPage.mock.lastCall!;
    expect(page).toBe(1);
    expect(search).toBe('tender');
    expect(where()).toBe('');
  });

  // "Connect a service" would open the same Add knowledge modal.
  it('offers one way in when there is no knowledge yet', async () => {
    fetchPage.mockResolvedValue(response(1, 0));
    await mount(root, []);
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('settings.sources.noData');
    expect(
      Array.from(empty.querySelectorAll('button')).map((b) => b.textContent),
    ).toEqual(['settings.sources.addSource']);
  });

  it('says no match in an unillustrated empty state, with no way in', async () => {
    fetchPage.mockResolvedValue(response(1, 0));
    await mount(root, []);
    await typeSearch('nothing');
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('settings.sources.noResults');
    expect(empty.querySelector('svg')).toBeNull();
    expect(empty.querySelector('button')).toBeNull();
  });
});

describe('Sources citation link', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    vi.mocked(getDocsWithPagination).mockResolvedValue({
      docs: [],
      totalDocuments: 1,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
    } as never);
    knowledge.docs = [];
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    knowledge.docs = undefined;
  });

  const render = (entry: string, listed: Doc[] = []) =>
    mount(root, listed, { entry });

  const viewOf = (testId: string) =>
    container.querySelector<HTMLElement>(`[data-testid="${testId}"]`);
  const where = () =>
    container.querySelector('[data-testid="where"]')?.textContent;

  it('opens the linked chunk of a source on the page, then drops the link from the URL', async () => {
    // A list on page 2 of 3, so the page stays in the URL.
    vi.mocked(getDocsWithPagination).mockResolvedValue({
      docs: [],
      totalDocuments: 30,
      totalPages: 3,
      currentPage: 2,
      nextCursor: '',
    } as never);
    await render(
      '/settings/knowledge?page=2&source=src-1&chunk=c7&q=Late%20pickup',
      [doc({ access: 'viewer', allowed_actions: VIEWER })],
    );
    const chunks = viewOf('chunks');
    expect(chunks?.dataset.linked).toBe('c7|Late pickup');
    // The source's own access, not a guess from the link.
    expect(chunks?.dataset.canEdit).toBe('false');
    expect(where()).toBe('?page=2');
  });

  it('finds a source off this page in the knowledge list, folders included', async () => {
    knowledge.docs = [
      { ...doc({ id: 'src-9', name: 'Handbook' }), isNested: true },
    ];
    await render(
      '/settings/knowledge?source=src-9&chunk=c1&q=Leave&path=hr%2Fleave.md',
    );
    const tree = viewOf('file-tree');
    expect(tree?.dataset.initialPath).toBe('hr/leave.md');
    expect(tree?.dataset.linked).toBe('c1|Leave');
  });

  // A link to another source while one is open swaps the source under the
  // view; a tree of its own keeps no read or state of the last one.
  it.each([
    ['file-tree', {}],
    ['connector-tree', { syncFrequency: 'daily' }],
  ] as const)(
    'a link to another folder source opens a new %s',
    async (testId, fields) => {
      knowledge.docs = [
        { ...doc({ id: 'src-8', name: 'A', ...fields }), isNested: true },
        { ...doc({ id: 'src-9', name: 'B', ...fields }), isNested: true },
      ];
      let go: (to: string) => void = () => undefined;
      const Go = () => {
        go = useNavigate();
        return null;
      };
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={['/settings/knowledge?source=src-8']}>
            <Sources paginatedDocuments={[]} handleDeleteDocument={vi.fn()} />
            <Go />
          </MemoryRouter>,
        );
      });
      const first = viewOf(testId)?.dataset.mount;
      expect(first).toBeDefined();
      await act(async () => go('/settings/knowledge?source=src-9'));
      expect(viewProps[testId].docId).toBe('src-9');
      expect(viewOf(testId)?.dataset.mount).not.toBe(first);
    },
  );

  // A backend from before the listings agreed on `isNested` says `is_nested`.
  it('reads the legacy folder flag of a source off this page', async () => {
    knowledge.docs = [
      { ...doc({ id: 'src-9', name: 'Handbook' }), is_nested: true } as Doc,
    ];
    await render(
      '/settings/knowledge?source=src-9&chunk=c1&q=Leave&path=hr%2Fleave.md',
    );
    expect(viewOf('file-tree')?.dataset.initialPath).toBe('hr/leave.md');
  });

  // The knowledge list (/api/sources) carries `website` and `files` too.
  it('opens a website source found only in the knowledge list in its page view', async () => {
    knowledge.docs = [
      {
        ...doc({ id: 'src-9', name: 'Docs site', type: 'website' }),
        isNested: true,
        website: { hosts: ['docs.x.io'], pages: 12 },
        files: 12,
      },
    ];
    await render(
      '/settings/knowledge?source=src-9&chunk=c1&q=Docker&path=Deploying%2FDocker.md',
    );
    const tree = viewOf('website-tree');
    expect(tree).not.toBeNull();
    expect(tree?.dataset.initialPath).toBe('Deploying/Docker.md');
    expect(tree?.dataset.linked).toBe('c1|Docker');
    expect(viewOf('file-tree')).toBeNull();
  });

  it('opens a wiki at the cited page', async () => {
    await render('/settings/knowledge?source=src-1&wikiPage=guide%2Fleave.md', [
      doc({ type: 'wiki' }),
    ]);
    expect(viewOf('wiki')?.dataset.initialPath).toBe('guide/leave.md');
  });

  it('opens a graph source on the cited chunk', async () => {
    await render('/settings/knowledge?source=src-1&chunk=c3&q=Nordhaven', [
      doc({ config: { kind: 'graphrag' } as Doc['config'] }),
    ]);
    expect(viewOf('graph')?.dataset.linked).toBe('c3|Nordhaven');
  });

  it('waits for the knowledge list before giving up on a source', async () => {
    knowledge.docs = null;
    await render('/settings/knowledge?source=src-9&chunk=c1&q=x');
    expect(where()).toBe('?source=src-9&chunk=c1&q=x');
    expect(viewOf('chunks')).toBeNull();
  });

  // A pasted or bookmarked link to a source of another workspace goes there
  // first; the source then opens from that workspace's lists.
  describe('a source not in this workspace', () => {
    beforeEach(() => {
      service.getSourceWorkspace.mockClear();
      follow.mockClear();
    });
    // Back to the defaults: no source found, no follow.
    afterEach(() => {
      service.getSourceWorkspace.mockImplementation(async () => ({
        ok: false,
        status: 404,
      }));
      follow.mockImplementation(async () => false);
    });
    const team = { kind: 'team', team_id: 't1' };

    it("follows it into the source's workspace and keeps the link", async () => {
      service.getSourceWorkspace.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ success: true, workspace: team }),
      } as never);
      follow.mockResolvedValue(true);
      await render('/settings/knowledge?source=src-t&chunk=c1&q=x');
      expect(service.getSourceWorkspace).toHaveBeenCalledWith('src-t', null);
      expect(follow).toHaveBeenCalledWith(team);
      expect(where()).toBe('?source=src-t&chunk=c1&q=x');
    });

    it('drops the link quietly when the caller cannot see it', async () => {
      service.getSourceWorkspace.mockResolvedValue({
        ok: false,
        status: 404,
      } as never);
      await render('/settings/knowledge?source=gone');
      expect(follow).not.toHaveBeenCalled();
      expect(where()).toBe('');
      expect(viewOf('chunks')).toBeNull();
    });

    it('drops the link quietly when the app cannot go there', async () => {
      service.getSourceWorkspace.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ success: true, workspace: team }),
      } as never);
      follow.mockResolvedValue(false);
      await render('/settings/knowledge?source=src-t');
      expect(follow).toHaveBeenCalledWith(team);
      expect(where()).toBe('');
    });

    it('asks once, so a source still missing after the follow drops the link', async () => {
      service.getSourceWorkspace.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ success: true, workspace: team }),
      } as never);
      follow.mockResolvedValue(true);
      await render('/settings/knowledge?source=src-t');
      expect(where()).toBe('?source=src-t');
      // The team's lists come back without it.
      knowledge.docs = [doc({ id: 'other' })];
      await render('/settings/knowledge?source=src-t');
      expect(service.getSourceWorkspace).toHaveBeenCalledTimes(1);
      expect(where()).toBe('');
    });
  });

  it('shows the list for a source the caller cannot see', async () => {
    await render('/settings/knowledge?source=gone&chunk=c1&q=x');
    expect(viewOf('chunks')).toBeNull();
    expect(where()).toBe('');
  });

  describe('a source whose first sync is still running', () => {
    const started = {
      id: 'src-new',
      name: 'Handbook',
      connectionId: 'conn-drive',
      // Just started, so the page still waits for its event.
      startedAt: new Date().toISOString(),
    };
    const ingest = (type: string) => ({
      id: `evt-${type}`,
      type,
      scope: { kind: 'source', id: 'src-new' },
    });

    beforeEach(() => {
      dispatch.mockReset();
      vi.mocked(getDocs).mockReset();
      vi.mocked(getDocs).mockResolvedValue([]);
      connectors.startedSyncs = [started];
      connectors.events = [];
    });

    afterEach(() => {
      connectors.startedSyncs = [];
      connectors.events = [];
    });

    it('keeps the link while it indexes, then opens the source once listed', async () => {
      applyKnowledge();
      await render('/settings/knowledge?source=src-new');
      // Not listed yet: the list shows and the link waits.
      expect(viewOf('file-tree')).toBeNull();
      expect(where()).toBe('?source=src-new');

      // The first ingest finishes: the knowledge list is read again, and
      // the source opens from it; the link is spent.
      const fresh = {
        ...doc({ id: 'src-new', name: 'Handbook' }),
        isNested: true,
      };
      vi.mocked(getDocs).mockResolvedValue([fresh] as never);
      connectors.events = [ingest('source.ingest.completed')];
      await render('/settings/knowledge?source=src-new');
      expect(getDocs).toHaveBeenCalledTimes(1);
      expect(viewOf('file-tree')).not.toBeNull();
      expect(where()).toBe('');
    });

    it('applies no list read for a workspace the app has left', async () => {
      applyKnowledge();
      let answer: ((docs: Doc[]) => void) | null = null;
      vi.mocked(getDocs).mockReturnValue(
        new Promise<Doc[]>((resolve) => (answer = resolve)),
      );
      knowledge.docs = [];
      connectors.events = [ingest('source.ingest.completed')];
      try {
        await render('/settings/knowledge?source=src-new');
        await vi.waitFor(() => expect(answer).not.toBeNull());
        // The user switches workspace while the list is out.
        setRequestWorkspace('t1', 1);
        await act(async () => answer!([doc({ id: 'src-new' })]));
        expect(knowledge.docs).toEqual([]);
      } finally {
        setRequestWorkspace('personal', 0);
      }
    });

    it('drops the link when the first sync fails', async () => {
      await render('/settings/knowledge?source=src-new');
      expect(where()).toBe('?source=src-new');
      connectors.events = [ingest('source.ingest.failed')];
      await render('/settings/knowledge?source=src-new');
      expect(where()).toBe('');
      expect(viewOf('file-tree')).toBeNull();
    });

    it('drops the link when the finished source still is not listed', async () => {
      connectors.events = [ingest('source.ingest.completed')];
      await render('/settings/knowledge?source=src-new');
      // Read again once; still missing, so the plain list stays.
      expect(getDocs).toHaveBeenCalledTimes(1);
      expect(where()).toBe('');
    });
  });

  describe('a sync still indexing shows on the list', () => {
    const START = '2026-10-23T10:00:00.000Z';
    const started = {
      id: 'src-new',
      name: 'Handbook',
      connectionId: 'conn-drive',
      startedAt: START,
    };
    const fresh = {
      ...doc({ id: 'src-new', name: 'Handbook' }),
      isNested: true,
    };
    const ingest = (type: string) => ({
      id: `evt-${type}`,
      type,
      scope: { kind: 'source', id: 'src-new' },
    });
    const cards = () =>
      Array.from(container.querySelectorAll<HTMLElement>('[data-slot="card"]'));
    const pendingCard = () =>
      cards().find((card) => card.textContent?.includes('Handbook'));
    // Lets the poll's promises settle inside act.
    const advance = async (ms: number) => {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
      await act(async () => undefined);
    };
    beforeEach(() => {
      vi.useFakeTimers({
        toFake: ['setTimeout', 'clearTimeout', 'Date'],
      });
      vi.setSystemTime(new Date(START));
      dispatch.mockReset();
      applyKnowledge();
      vi.mocked(getDocs).mockReset();
      vi.mocked(getDocs).mockResolvedValue([]);
      withConnection('connected', { id: 'conn-drive' });
      connectors.startedSyncs = [started];
      connectors.events = [];
    });

    afterEach(() => {
      connectors.connections = [];
      connectors.startedSyncs = [];
      connectors.events = [];
      vi.useRealTimers();
    });

    it('is the first card: Indexing…, its connection and start, no menu', async () => {
      await render('/settings/knowledge', [doc()]);
      const first = cards()[0];
      expect(first.textContent).toContain('Handbook');
      expect(first.textContent).toContain('settings.sources.ingestProcessing');
      expect(first.textContent).toContain('settings.sources.viaConnection');
      expect(first.textContent).toContain(
        'settings.connectors.detail.firstSyncStarted',
      );
      // Nothing to open or manage until the source exists.
      expect(first.querySelector('button')).toBeNull();
      expect(first.querySelector('[data-testid^="menu-button"]')).toBeNull();
      expect(cards()[1].textContent).toContain('Contracts');
    });

    it('shows on an empty list instead of the empty state', async () => {
      await render('/settings/knowledge');
      expect(pendingCard()).toBeDefined();
      expect(container.querySelector('[data-slot="empty-state"]')).toBeNull();
    });

    it('shows only on the first page', async () => {
      vi.mocked(getDocsWithPagination).mockResolvedValue({
        docs: [],
        totalDocuments: 30,
        totalPages: 3,
        currentPage: 2,
        nextCursor: '',
      } as never);
      await render('/settings/knowledge?page=2', [doc()]);
      expect(pendingCard()).toBeUndefined();
    });

    // Indexing needs no one: it leads the list, not Needs attention.
    it('leads the list outside Needs attention', async () => {
      await render('/settings/knowledge', [doc()]);
      expect(container.textContent).not.toContain(
        'settings.sources.needsAttention',
      );
      expect(pendingCard()).toBeDefined();
      await typeSearch('HAND');
      expect(pendingCard()).toBeDefined();
    });

    it('shows while its name matches the search', async () => {
      await render('/settings/knowledge', [doc()]);
      await typeSearch('HAND');
      expect(pendingCard()).toBeDefined();
      await typeSearch('tender');
      expect(pendingCard()).toBeUndefined();
    });

    it('shows every sync in flight, not only the linked one', async () => {
      connectors.startedSyncs = [
        started,
        { ...started, id: 'src-two', name: 'Price lists' },
      ];
      await render('/settings/knowledge');
      const names = cards().map((card) => card.textContent);
      // Newest first.
      expect(names[0]).toContain('Price lists');
      expect(names[1]).toContain('Handbook');
    });

    it('goes once the real source is listed', async () => {
      await render('/settings/knowledge', [fresh]);
      expect(cards()).toHaveLength(1);
      expect(cards()[0].textContent).not.toContain(
        'settings.sources.ingestProcessing',
      );
    });

    it('reads the lists again when its first sync finishes', async () => {
      connectors.events = [ingest('source.ingest.completed')];
      vi.mocked(getDocs).mockResolvedValue([fresh] as never);
      const pages = vi.mocked(getDocsWithPagination).mock.calls.length;
      await render('/settings/knowledge');
      expect(getDocs).toHaveBeenCalledTimes(1);
      // The mount's load, then the reload for the finished source.
      expect(vi.mocked(getDocsWithPagination).mock.calls.length).toBe(
        pages + 2,
      );
      expect(pendingCard()).toBeUndefined();
    });

    it('says the sync failed, and stops waiting for it', async () => {
      await render('/settings/knowledge?source=src-new');
      expect(vi.getTimerCount()).toBeGreaterThan(0);
      connectors.events = [ingest('source.ingest.failed')];
      await render('/settings/knowledge?source=src-new');
      const card = pendingCard()!;
      expect(card.textContent).toContain('settings.sources.ingestFailed');
      expect(card.textContent).not.toContain(
        'settings.sources.ingestProcessing',
      );
      expect(where()).toBe('');
      // Nothing left to poll for.
      expect(vi.getTimerCount()).toBe(0);
      // Its card can only be dismissed, which forgets the sync.
      const dismiss = card.querySelector<HTMLButtonElement>(
        'button[aria-label="settings.connectors.detail.dismissFailedSync"]',
      )!;
      await act(async () => dismiss.click());
      expect(dispatch).toHaveBeenCalledWith(syncForgotten(['src-new']));
    });

    it('checks the list every 30 s after 2 minutes, and opens the source once it appears', async () => {
      await render('/settings/knowledge?source=src-new');
      await advance(119_000);
      expect(getDocs).not.toHaveBeenCalled();
      await advance(1_000);
      expect(getDocs).toHaveBeenCalledTimes(1);
      await advance(30_000);
      expect(getDocs).toHaveBeenCalledTimes(2);
      expect(viewOf('file-tree')).toBeNull();
      expect(where()).toBe('?source=src-new');

      vi.mocked(getDocs).mockResolvedValue([fresh] as never);
      await advance(30_000);
      expect(getDocs).toHaveBeenCalledTimes(3);
      // The store hands the page the list read back.
      expect(knowledge.docs).toEqual([fresh]);
      await render('/settings/knowledge?source=src-new');
      expect(viewOf('file-tree')).not.toBeNull();
      expect(where()).toBe('');
    });

    it('gives up after 15 minutes: the link is dropped and never opens later', async () => {
      await render('/settings/knowledge?source=src-new');
      await advance(15 * 60_000);
      expect(where()).toBe('');
      const polls = vi.mocked(getDocs).mock.calls.length;
      expect(polls).toBeGreaterThan(0);
      await advance(10 * 60_000);
      expect(getDocs).toHaveBeenCalledTimes(polls);
      expect(vi.getTimerCount()).toBe(0);
      // Still indexing as far as the page knows.
      expect(pendingCard()?.textContent).toContain(
        'settings.sources.ingestProcessing',
      );

      // The list reloads for another reason and now holds the source: it
      // appears, but nothing opens.
      knowledge.docs = [fresh];
      await render('/settings/knowledge', [fresh]);
      expect(viewOf('file-tree')).toBeNull();
      expect(cards()).toHaveLength(1);
    });

    it('drops the link when another source is opened meanwhile', async () => {
      await render('/settings/knowledge?source=src-new', [doc()]);
      const open = container.querySelector<HTMLButtonElement>(
        'button[aria-label="Contracts"]',
      )!;
      await act(async () => open.click());
      expect(viewOf('chunks')).not.toBeNull();
      expect(where()).toBe('');
    });

    it('leaves no timers behind', async () => {
      await render('/settings/knowledge?source=src-new');
      expect(vi.getTimerCount()).toBeGreaterThan(0);
      await act(async () => root.unmount());
      expect(vi.getTimerCount()).toBe(0);
      root = createRoot(container);
    });
  });

  it('Back drops the link: the source opened again lists from the start', async () => {
    await render('/settings/knowledge?source=src-1&chunk=c7&q=Late', [doc()]);
    const back = viewOf('chunks')!.querySelector('button')!;
    await act(async () => back.click());
    const open = container.querySelector<HTMLButtonElement>(
      // The card's stretched open button: the one plain button in it.
      'button[aria-label="settings.sources.viewSource"], [data-slot="card"] button[aria-label]:not([data-slot])',
    );
    expect(open).not.toBeNull();
    await act(async () => open!.click());
    expect(viewOf('chunks')?.dataset.linked).toBe('');
  });
});

describe('Sources filters and usage', () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchPage = vi.mocked(getDocsWithPagination);

  const KIND_COUNTS = {
    all: 9,
    files: 4,
    websites: 2,
    synced: 0,
    wikis: 1,
    shared: 1,
  };
  const USAGE_COUNTS = { all: 9, in_use: 3, unused: 6 };

  beforeEach(() => {
    localStorage.clear();
    fetchPage.mockReset();
    fetchPage.mockResolvedValue({
      docs: [doc()],
      totalDocuments: 30,
      totalPages: 3,
      currentPage: 1,
      nextCursor: '',
      kindCounts: KIND_COUNTS,
      usageCounts: USAGE_COUNTS,
    });
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const where = () =>
    container.querySelector('[data-testid="where"]')!.textContent;
  const kindItems = () =>
    Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="toggle-group-item"]',
      ),
    );

  it('sends the kind and usage in the address to the listing', async () => {
    await mount(root, [doc()], {
      entry: '/settings/knowledge?kind=websites&usage=in_use',
    });
    expect(fetchPage.mock.calls[0][6]).toEqual({
      kind: 'websites',
      usage: 'in_use',
      origin: 'own',
    });
  });

  it("filters by kind with the server's counts, in the address, from page 1", async () => {
    await mount(root, [doc()], { entry: '/settings/knowledge?page=2' });
    // An empty kind is left out.
    expect(
      kindItems().map((item) => [
        item.firstChild?.textContent,
        item.querySelector('[data-slot="count"]')?.textContent,
      ]),
    ).toEqual([
      ['settings.sources.kinds.all', '9'],
      ['settings.sources.kinds.files', '4'],
      ['settings.sources.kinds.websites', '2'],
      ['settings.sources.kinds.wikis', '1'],
    ]);
    // The page toolbar's size.
    expect(
      container.querySelector('[data-slot="toggle-group"]')?.className,
    ).toContain('p-0.75');
    fetchPage.mockClear();
    await act(async () =>
      kindItems()
        .find(
          (item) =>
            item.firstChild?.textContent === 'settings.sources.kinds.websites',
        )!
        .click(),
    );
    expect(where()).toBe('?kind=websites');
    expect(fetchPage).toHaveBeenCalledTimes(1);
    expect(fetchPage.mock.calls[0][2]).toBe(1);
    expect(fetchPage.mock.calls[0][6]).toEqual({
      kind: 'websites',
      usage: 'all',
      origin: 'own',
    });
  });

  // One recipe per page: usage is the FilterSelect beside the kind track,
  // and its default reads Any use, never a second All.
  it('filters by usage with a pill Select that reads Any use', async () => {
    await mount(root, [doc()]);
    const trigger = container.querySelector<HTMLElement>(
      '[data-slot="select-trigger"][aria-label="settings.usage.filterLabel"]',
    )!;
    expect(trigger).not.toBeNull();
    expect(trigger.getAttribute('data-shape')).toBe('pill');
    expect(trigger.textContent).toBe('settings.usage.filters.all');
  });

  it('says no match under a filter, with no way in', async () => {
    fetchPage.mockResolvedValue({
      docs: [],
      totalDocuments: 0,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
      kindCounts: { ...KIND_COUNTS, wikis: 0 },
      usageCounts: USAGE_COUNTS,
    });
    await mount(root, [], { entry: '/settings/knowledge?kind=wikis' });
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('settings.sources.noResults');
    expect(empty.querySelector('button')).toBeNull();
  });

  it('says which agents use a source on its card and in its delete confirm', async () => {
    const used = doc({
      access: 'owner',
      allowed_actions: [...OWNER, 'use'],
      used_by: { agents: [{ id: 'a-1', name: 'Support bot' }], others: 1 },
    });
    await mount(root, [used]);
    const card = container.querySelector('[data-slot="card"]')!;
    expect(card.textContent).toContain('settings.usage.agents');
    await openMenu('menu-button-src-1');
    const item = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === 'settings.sources.delete')!;
    await act(async () => item.click());
    expect(
      document.querySelector('[role="dialog"] [data-slot="dialog-description"]')
        ?.textContent,
    ).toBe('settings.sources.deleteUsedBy');
  });

  it('keeps facts in the meta line and states in pills', async () => {
    const shared = doc({
      id: 'g',
      name: 'Graph',
      access: 'viewer',
      ownership: 'team',
      tokens: 0,
      config: { kind: 'graphrag' },
      ingestStatus: 'failed',
    } as Partial<Doc>);
    await mount(root, [shared]);
    const card = container.querySelector('[data-slot="card"]')!;
    const meta = Array.from(card.querySelectorAll('[data-slot="meta-item"]'));
    // No "0" tokens; Graph and the role are facts, not pills.
    expect(meta.map((item) => item.textContent)).toEqual([
      'settings.sources.graphrag.badge',
      'teamAccess.viewer',
    ]);
    expect(
      Array.from(card.querySelectorAll('[data-slot="badge"]')).map(
        (b) => b.textContent,
      ),
    ).toEqual(['settings.sources.ingestFailed']);
  });
});

describe('Sources needs attention', () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchPage = vi.mocked(getDocsWithPagination);

  const failed = doc({ id: 'f', name: 'Failed', ingestStatus: 'failed' });
  const running = doc({ id: 'p', name: 'Running', ingestStatus: 'processing' });
  const paused = doc({ id: 'r', name: 'Paused', connectionId: 'conn-1' });
  const fine = doc({ id: 'o', name: 'Fine' });

  beforeEach(() => {
    fetchPage.mockReset();
    fetchPage.mockResolvedValue({
      docs: [fine, failed],
      totalDocuments: 4,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
    });
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    withConnection('reconnect_needed');
    knowledge.docs = [running, fine, paused, failed];
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    knowledge.docs = undefined;
    connectors.connections = [];
  });

  /** Each section's eyebrow and the sources it holds, in order. */
  const sections = () =>
    Array.from(container.querySelectorAll('section')).map((section) => [
      section.querySelector('h2')?.textContent ?? null,
      Array.from(
        section.querySelectorAll<HTMLButtonElement>(
          // The card's stretched open button (the controls carry a slot).
          '[data-slot="card"] button[aria-label]:not([data-slot])',
        ),
      ).map((b) => b.getAttribute('aria-label')),
    ]);

  it('leads page 1 with failed and reconnect sources, listed once', async () => {
    fetchPage.mockResolvedValue({
      docs: [fine, failed, running],
      totalDocuments: 4,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
    });
    await mount(root, [fine, failed, running]);
    // Indexing needs no one, so a running source stays in the list.
    expect(sections()).toEqual([
      ['settings.sources.needsAttention2', ['Failed', 'Paused']],
      ['settings.sources.allKnowledge2', ['Fine', 'Running']],
    ]);
  });

  it.each([
    ['on page 2', '/settings/knowledge?page=2'],
    ['while filtered', '/settings/knowledge?kind=files'],
  ])('is not shown %s', async (_, entry) => {
    fetchPage.mockResolvedValue({
      docs: [fine, failed],
      totalDocuments: 30,
      totalPages: 3,
      currentPage: entry.includes('page=2') ? 2 : 1,
      nextCursor: '',
    });
    await mount(root, [fine, failed], { entry });
    expect(container.textContent).not.toContain(
      'settings.sources.needsAttention',
    );
  });

  it('is not shown while searching, and the failed card stays in the list', async () => {
    await mount(root, [fine, failed]);
    await typeSearch('a');
    expect(container.textContent).not.toContain(
      'settings.sources.needsAttention',
    );
    expect(
      container.querySelector('button[aria-label="Failed"]'),
    ).not.toBeNull();
  });

  // Page 1 lifts them into Needs attention; a later page has no such
  // section, so its own cards stay in its grid instead of leaving it blank.
  it('keeps attention cards in the grid on a later page', async () => {
    fetchPage.mockResolvedValue({
      docs: [failed],
      totalDocuments: 30,
      totalPages: 3,
      currentPage: 2,
      nextCursor: '',
    });
    await mount(root, [failed], { entry: '/settings/knowledge?page=2' });
    expect(
      container.querySelector('button[aria-label="Failed"]'),
    ).not.toBeNull();
    expect(container.textContent).not.toContain('settings.sources.noData');
  });

  // A team source the reader only uses: they can't reingest it, so it
  // stays in the list rather than asking them to act.
  it('leaves out a failed source the reader cannot edit', async () => {
    const shared = doc({
      id: 'v',
      name: 'Shared',
      ingestStatus: 'failed',
      access: 'viewer',
      allowed_actions: VIEWER,
    });
    connectors.connections = [];
    knowledge.docs = [fine, shared];
    fetchPage.mockResolvedValue({
      docs: [fine, shared],
      totalDocuments: 2,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
    });
    await mount(root, [fine, shared]);
    expect(container.textContent).not.toContain(
      'settings.sources.needsAttention',
    );
    expect(
      container.querySelector('button[aria-label="Shared"]'),
    ).not.toBeNull();
  });

  // Needs attention reads the app's knowledge list, so a reingest reads it
  // again: the source leaves the section even when it is off this page.
  it('reads the knowledge list again after a reingest', async () => {
    service.reingestSource.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ success: true }),
    });
    await mount(root, [fine, failed]);
    vi.mocked(getDocs).mockClear();
    await openMenu('menu-button-f');
    const item = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === 'settings.sources.reingest')!;
    await act(async () => item.click());
    expect(getDocs).toHaveBeenCalledTimes(1);
  });
});

describe('Sources list requests', () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchPage = vi.mocked(getDocsWithPagination);
  const page = (name: string) => ({
    docs: [doc({ id: name, name })],
    totalDocuments: 1,
    totalPages: 1,
    currentPage: 1,
    nextCursor: '',
  });

  beforeEach(() => {
    dispatch.mockReset();
    fetchPage.mockReset();
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  // A filter or search clicked while the previous page is loading: the
  // older answer, arriving last, does not replace the newer one.
  it('ignores a late answer to an older request', async () => {
    let answerFirst: (value: ReturnType<typeof page>) => void = () => {};
    fetchPage.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answerFirst = resolve;
        }),
    );
    fetchPage.mockResolvedValue(page('Newer'));
    await mount(root, []);
    await typeSearch('n');
    expect(fetchPage).toHaveBeenCalledTimes(2);
    await act(async () => answerFirst(page('Older')));
    const pages = dispatch.mock.calls
      .map(([action]) => action)
      .filter((action) => action?.type === 'preference/setPaginatedDocuments')
      .map((action) => action.payload.map((d: Doc) => d.name));
    expect(pages).toEqual([['Newer']]);
  });
});

describe('Sources toolbar', () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchPage = vi.mocked(getDocsWithPagination);
  const owned = doc({
    id: 'a',
    name: 'Alpha',
    access: 'owner',
    allowed_actions: [...OWNER, 'use'],
  });

  beforeEach(() => {
    dispatch.mockReset();
    fetchPage.mockReset();
    fetchPage.mockResolvedValue({
      docs: [owned],
      totalDocuments: 1,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
    });
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  it('offers New folder and Add knowledge: no Select mode, the card keeps its menu', async () => {
    await mount(root, [owned]);
    const labels = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="page-toolbar"] button',
      ),
    ).map((button) => button.textContent);
    expect(labels).toEqual(['folders.newFolder', 'settings.sources.addSource']);
    expect(container.querySelector('[role="checkbox"]')).toBeNull();
    expect(
      container.querySelector('[data-testid="menu-button-a"]'),
    ).not.toBeNull();
  });
});

describe('Sources folders', () => {
  let container: HTMLDivElement;
  let root: Root;
  const fetchPage = vi.mocked(getDocsWithPagination);

  const FOLDERS = [
    {
      id: 'f-car',
      name: 'Carriers',
      parent_id: null,
      item_count: 3,
      folder_count: 1,
    },
    { id: 'f-rate', name: 'Rate archive', parent_id: 'f-car', item_count: 4 },
    { id: 'f-cus', name: 'Customs', parent_id: null, item_count: 0 },
  ];
  const CAR = { id: 'f-car', name: 'Carriers' };
  const RATE = { id: 'f-rate', name: 'Rate archive' };
  const tenders = doc({
    id: 't',
    name: 'Tenders',
    folder_id: 'f-car',
    folder_path: [CAR],
  });
  const sheet = doc({
    id: 's',
    name: 'Rate sheet',
    folder_id: 'f-rate',
    folder_path: [CAR, RATE],
  });
  const loose = doc({ id: 'l', name: 'Loose', folder_id: null });

  const answer = (docs: Doc[], total = docs.length) =>
    fetchPage.mockResolvedValue({
      docs,
      totalDocuments: total,
      totalPages: 1,
      currentPage: 1,
      nextCursor: '',
    });

  beforeEach(() => {
    localStorage.clear();
    dispatch.mockReset();
    fetchPage.mockReset();
    uploadProps.mockReset();
    answer([loose]);
    service.getConfig.mockResolvedValue({ json: async () => ({}) });
    folderState.items = FOLDERS;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    folderState.items = undefined;
    folderState.failed = false;
    knowledge.docs = undefined;
    connectors.startedSyncs = [];
  });

  const where = () =>
    container.querySelector('[data-testid="where"]')!.textContent;
  const headings = () =>
    Array.from(container.querySelectorAll('section h2')).map(
      (h) => h.textContent,
    );
  const folderTiles = () =>
    Array.from(container.querySelectorAll('[data-folder-tile]')).map(
      (tile) => tile.querySelector('button')!.textContent,
    );
  /** The folder meta item on a source's card, by the source's name. */
  const folderMetaOf = (name: string) => {
    const card = container
      .querySelector(`[aria-label="${name}"]`)!
      .closest('[data-slot="card"]')!;
    return (
      card.querySelector('[data-slot="meta-item"][data-folder]')?.textContent ??
      null
    );
  };
  const button = (label: string) =>
    Array.from(container.querySelectorAll<HTMLButtonElement>('button')).find(
      (b) => b.textContent === label,
    );
  const searchLabel = () =>
    container.querySelector('label[for="document-search-input"]')?.textContent;

  it('lists the folders, then the sources in none, at the root', async () => {
    await mount(root, [loose]);
    expect(fetchPage.mock.calls[0][6]).toEqual({
      kind: 'all',
      usage: 'all',
      scope: { folder: 'root', direct: true },
      origin: 'own',
    });
    // Top-level folders only, by name; the loose sources under Sources.
    expect(folderTiles()).toEqual(['Carriers', 'Customs']);
    expect(headings()).toEqual([
      'settings.sources.sections.folders2',
      'settings.sources.sections.sources1',
    ]);
    expect(folderMetaOf('Loose')).toBeNull();
  });

  it('keeps one unheaded grid with no folders', async () => {
    folderState.items = [];
    await mount(root, [loose]);
    expect(folderTiles()).toEqual([]);
    expect(headings()).toEqual([]);
  });

  it('says the folders failed to load, with Retry, above the unfiled sources', async () => {
    folderState.items = [];
    folderState.failed = true;
    await mount(root, [loose]);
    // The root lists only sources in no folder: without the error the
    // filed ones would vanish without a word.
    expect(container.textContent).toContain('folders.errors.loadFailed');
    expect(button('retry')).toBeDefined();
    expect(container.textContent).toContain('Loose');
  });

  it('shows folders on page 1 only', async () => {
    fetchPage.mockResolvedValue({
      docs: [loose],
      totalDocuments: 40,
      totalPages: 2,
      currentPage: 2,
      nextCursor: '',
    });
    await mount(root, [loose], { entry: '/settings/knowledge?page=2' });
    expect(folderTiles()).toEqual([]);
  });

  it('opens a folder as a place: crumbs, a scoped toolbar and its contents', async () => {
    knowledge.docs = [doc({ id: 'x', name: 'Broken', ingestStatus: 'failed' })];
    answer([tenders]);
    await mount(root, [tenders]);
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-folder-tile="f-car"] button')!
        .click(),
    );
    expect(where()).toBe('?folder=f-car');
    expect(fetchPage.mock.lastCall![6]).toEqual({
      kind: 'all',
      usage: 'all',
      scope: { folder: 'f-car', direct: true },
    });
    const crumbs = container.querySelector('[data-slot="folder-crumb-row"]')!;
    expect(crumbs.textContent).toContain('folders.root.source');
    expect(crumbs.textContent).toContain('Carriers');
    expect(
      crumbs.querySelector('button[aria-label="folders.menuLabel"]'),
    ).not.toBeNull();
    expect(searchLabel()).toBe('folders.searchIn');
    expect(
      Array.from(
        container.querySelectorAll<HTMLButtonElement>(
          '[data-slot="page-toolbar"] button',
        ),
      ).map((b) => b.textContent),
    ).toEqual(['folders.newFolder', 'settings.sources.addSource']);
    // Its own folders and sources; nothing from outside it.
    expect(folderTiles()).toEqual(['Rate archive']);
    expect(headings()).toEqual([
      'settings.sources.sections.folders1',
      'settings.sources.sections.sources1',
    ]);
    expect(container.textContent).not.toContain(
      'settings.sources.needsAttention',
    );
    expect(folderMetaOf('Tenders')).toBeNull();
  });

  it('searches a folder and its subfolders, paths relative to it', async () => {
    answer([tenders, sheet]);
    await mount(root, [tenders, sheet], {
      entry: '/settings/knowledge?folder=f-car',
    });
    await typeSearch('rate');
    const [, , , , search, , options] = fetchPage.mock.lastCall!;
    expect(search).toBe('rate');
    expect(options).toEqual({
      kind: 'all',
      usage: 'all',
      scope: { folder: 'f-car', direct: false },
    });
    expect(folderTiles()).toEqual(['Rate archive']);
    expect(folderMetaOf('Rate sheet')).toBe('Rate archive');
    expect(folderMetaOf('Tenders')).toBeNull();
  });

  it('offers Add knowledge in an empty folder, filing into it', async () => {
    answer([], 0);
    await mount(root, [], { entry: '/settings/knowledge?folder=f-cus' });
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('folders.emptyTitle');
    expect(empty.textContent).toContain('settings.sources.folders.emptyHint');
    const add = Array.from(empty.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.sources.addSource',
    )!;
    await act(async () => add.click());
    expect(uploadProps.mock.lastCall![0]).toMatchObject({ folderId: 'f-cus' });
  });

  it('offers to search all knowledge when nothing in the folder matches', async () => {
    answer([], 0);
    await mount(root, [], { entry: '/settings/knowledge?folder=f-car' });
    await typeSearch('tariff');
    const empty = container.querySelector('[data-slot="empty-state"]')!;
    expect(empty.textContent).toContain('settings.sources.noResults');
    await act(async () =>
      Array.from(empty.querySelectorAll('button'))
        .find((b) => b.textContent === 'settings.sources.folders.searchAll')!
        .click(),
    );
    expect(where()).toBe('');
    expect(
      container.querySelector<HTMLInputElement>('#document-search-input')!
        .value,
    ).toBe('tariff');
    const [, , , , search, , options] = fetchPage.mock.lastCall!;
    expect(search).toBe('tariff');
    expect(options).toEqual({ kind: 'all', usage: 'all', origin: 'own' });
  });

  it('searches every folder from the root: matching folders first, each source with its folder', async () => {
    answer([sheet, loose]);
    await mount(root, [sheet, loose]);
    await typeSearch('rate');
    expect(fetchPage.mock.lastCall![6]).toEqual({
      kind: 'all',
      usage: 'all',
      origin: 'own',
    });
    expect(folderTiles()).toEqual(['Rate archive']);
    expect(
      container.querySelector('[data-folder-tile="f-rate"]')!.textContent,
    ).toContain('folders.inParent');
    expect(folderMetaOf('Rate sheet')).toBe('Carriers › Rate archive');
    expect(folderMetaOf('Loose')).toBeNull();
  });

  it('comes back to the root without the search it left there', async () => {
    answer([sheet, loose]);
    await mount(root, [sheet, loose]);
    await typeSearch('rate');
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-folder-tile="f-rate"] button')!
        .click(),
    );
    expect(where()).toBe('?folder=f-rate');
    const crumbs = container.querySelector('[data-slot="folder-crumb-row"]')!;
    await act(async () =>
      Array.from(crumbs.querySelectorAll<HTMLButtonElement>('button'))
        .find((b) => b.textContent === 'folders.root.source')!
        .click(),
    );
    expect(where()).toBe('');
    expect(
      container.querySelector<HTMLInputElement>('#document-search-input')!
        .value,
    ).toBe('');
    const [, , , , search, , options] = fetchPage.mock.lastCall!;
    expect(search).toBe('');
    expect(options).toEqual({
      kind: 'all',
      usage: 'all',
      scope: { folder: 'root', direct: true },
      origin: 'own',
    });
  });

  it('goes flat under a filter at the root, with no folder tiles', async () => {
    await mount(root, [sheet], { entry: '/settings/knowledge?kind=files' });
    expect(fetchPage.mock.calls[0][6]).toEqual({
      kind: 'files',
      usage: 'all',
      origin: 'own',
    });
    expect(folderTiles()).toEqual([]);
    expect(folderMetaOf('Rate sheet')).toBe('Carriers › Rate archive');
  });

  it('names the folder of a filed source that needs attention', async () => {
    const failed = doc({
      id: 'f',
      name: 'Failed',
      ingestStatus: 'failed',
      allowed_actions: ['edit'],
      folder_id: 'f-car',
      folder_path: [CAR],
    });
    knowledge.docs = [failed, loose];
    answer([loose], 1);
    await mount(root, [loose]);
    // The failed source isn't one of the root's own: Sources stays at 1.
    expect(headings()).toEqual([
      'settings.sources.needsAttention1',
      'settings.sources.sections.folders2',
      'settings.sources.sections.sources1',
    ]);
    expect(folderMetaOf('Failed')).toBe('Carriers');
  });

  it('keeps the folder in a source opened inside it, and returns to it', async () => {
    answer([tenders]);
    await mount(root, [tenders], { entry: '/settings/knowledge?folder=f-car' });
    await act(async () =>
      container.querySelector<HTMLElement>('[aria-label="Tenders"]')!.click(),
    );
    const trail = container.querySelector('[data-testid="folder-trail"]')!;
    expect(trail.textContent).toBe('Carriers');
    await act(async () => trail.querySelector('button')!.click());
    expect(container.querySelector('[data-testid="chunks"]')).toBeNull();
    expect(where()).toBe('?folder=f-car');
    // The Knowledge crumb leaves the folder for the root.
    await act(async () =>
      container.querySelector<HTMLElement>('[aria-label="Tenders"]')!.click(),
    );
    await act(async () => button('VIEW BACK')!.click());
    expect(where()).toBe('');
  });

  it('shows a sync started in a folder there, not at the root', async () => {
    connectors.startedSyncs = [
      {
        id: 'sync-1',
        name: 'Drive sync',
        connectionId: 'conn-1',
        startedAt: new Date().toISOString(),
        folderId: 'f-car',
      },
    ];
    knowledge.docs = [];
    await mount(root, [], { entry: '/settings/knowledge?folder=f-car' });
    expect(container.textContent).toContain('Drive sync');
    await act(async () => button('folders.root.source')!.click());
    expect(where()).toBe('');
    expect(container.textContent).not.toContain('Drive sync');
  });

  it('offers Move to folder after Share with team, before Delete', async () => {
    const owned = doc({
      access: 'owner',
      allowed_actions: [...OWNER, 'use', 'move_folder'],
    });
    answer([owned]);
    await mount(root, [owned]);
    const items = await openMenu('menu-button-src-1');
    expect(items.slice(-3)).toEqual([
      'settings.sources.shareWithTeam',
      'folders.moveToFolder',
      'settings.sources.delete',
    ]);
  });

  it('leaves Move to folder out without move_folder', async () => {
    const viewer = doc({ access: 'viewer', allowed_actions: VIEWER });
    answer([viewer]);
    await mount(root, [viewer]);
    expect(await openMenu('menu-button-src-1')).not.toContain(
      'folders.moveToFolder',
    );
  });
});
