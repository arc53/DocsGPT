import { act, type ComponentProps, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from 'react-router-dom';

import type { MultiSelectPopoverItem } from '../components/MultiSelectPopover';
import type { DrafterEvent } from '../drafter/drafterApi';

// What the drafter's Insights requests were worded with (the mock's text is
// the key alone).
const i18n = vi.hoisted(() => ({ fixCalls: [] as [string, unknown][] }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: unknown) => {
      if (key.startsWith('drafter.agent.insights.fix'))
        i18n.fixCalls.push([key, options]);
      return key;
    },
    i18n: { language: 'en' },
  }),
}));

// The prompt picker turns into a bottom sheet on a phone.
const media = vi.hoisted(() => ({ isMobile: false, isDesktop: true }));
vi.mock('../hooks', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../hooks')>()),
  useMediaQuery: () => media,
}));

const mockState = {
  preference: {
    token: null,
    sourceDocs: [],
    selectedAgent: null,
    prompts: [],
    // The instance's per-turn limits (/api/config); null until it loads.
    turnLimitDefaults: null as null | Record<string, number>,
  },
  agentPreview: { queries: [], status: 'idle' },
};

const mocks = vi.hoisted(() => {
  const jsonResponse = (body: unknown, ok = true) =>
    Promise.resolve({ ok, json: () => Promise.resolve(body) });
  return {
    jsonResponse,
    submitResult: undefined as void | Promise<unknown>,
    dispatch: vi.fn(),
    getAgent: vi.fn(() => jsonResponse({})),
    getAgentDefaults: vi.fn(() => jsonResponse({ success: true })),
    createAgent: vi.fn(() => jsonResponse({ message: 'Name is taken' }, false)),
    createPrompt: vi.fn(
      (_data: Record<string, unknown>, _token: string | null) =>
        jsonResponse({}),
    ),
    getSinglePrompt: vi.fn((id: string) =>
      jsonResponse({ content: `Text of ${id}`, updated_at: 'v1' }),
    ),
    updatePrompt: vi.fn(
      (_data: Record<string, unknown>, _token: string | null) =>
        jsonResponse({}),
    ),
    tools: null as unknown[] | null,
    models: [] as unknown[],
    hiddenModels: [] as unknown[],
    defaultModelId: '',
    connections: [] as unknown[],
    catalog: [] as unknown[],
    deleteAgent: vi.fn(() => jsonResponse({})),
    updateAgent: vi.fn<
      (id: string, data: FormData, token: string | null) => Promise<unknown>
    >(() => jsonResponse({})),
    guardrailsProps: vi.fn(),
    detailsProps: vi.fn(),
    shareProps: vi.fn(),
    reconnect: vi.fn(),
    signInOptions: null as null | { onNavigate?: (to: string) => void },
    toolsCalls: [] as number[],
    addToolProps: null as null | {
      modalState: string;
      onToolsCreated: (ids: string[]) => void;
      onNavigate?: (to: string) => void;
    },
  };
});
const { jsonResponse } = mocks;

vi.mock('../connectors/SignInAgainNotice', () => ({
  default: () => null,
  useSignInAgain: (options: { onNavigate?: (to: string) => void }) => {
    mocks.signInOptions = options;
    return { reconnect: mocks.reconnect, modals: null };
  },
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => selector(mockState),
  useDispatch: () => mocks.dispatch,
}));

// The drafter: its config (off unless a test turns it on) and its stream,
// which plays one script of events per turn (a promise is a turn whose
// events land when it resolves).
const drafter = vi.hoisted(() => ({
  config: null as null | {
    enabled: boolean;
    model: { id: string; display_name: string } | null;
    reason: null;
  },
  // The agent's gap summary (`GET /api/drafter/agent_gaps`), and who asked.
  gaps: null as unknown,
  gapsCalls: [] as string[],
}));
const stream = await vi.hoisted(async () =>
  (await import('../drafter/testing/fakeDrafterStream')).fakeDrafterStream(),
);
/** A request the drawer sent, with the agent form's context. */
type SentRequest = {
  recipe: string;
  messages: { role: string; content: string }[];
  context: {
    agent_id: string | null;
    step?: string | null;
    earlier?: string[];
    gap?: { topic: string | null; gap_type: string };
    conversation_id?: string;
    message_id?: string;
    form: Record<string, unknown>;
  };
};
// Today's three templates, or a fourth beyond the featured ones.
const templates = vi.hoisted(() => ({ more: false }));
vi.mock('../drafter/starters', async (importOriginal) => {
  const real = await importOriginal<typeof import('../drafter/starters')>();
  const extra = [
    ...real.DRAFTER_STARTERS,
    { ...real.DRAFTER_STARTERS[0], key: 'orders' },
  ];
  return {
    ...real,
    get DRAFTER_STARTERS() {
      return templates.more ? extra : real.DRAFTER_STARTERS;
    },
    get HAS_MORE_STARTERS() {
      return templates.more;
    },
  };
});

vi.mock('../drafter/useDrafterConfig', () => ({
  useDrafterConfig: () => drafter.config,
  // Insights' topic suggestions read it with the token they were handed.
  useDrafterConfigFor: (_token: string | null, wanted = true) =>
    wanted ? drafter.config : null,
}));
vi.mock('../drafter/drafterApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../drafter/drafterApi')>()),
  streamDrafter: stream.streamDrafter,
  getAgentGaps: async (agentId: string) => {
    drafter.gapsCalls.push(agentId);
    return (
      drafter.gaps ?? {
        available: false,
        reason: 'off_on_this_instance',
        conversations: 0,
        needed: 10,
        days: 30,
        rows: [],
      }
    );
  },
}));

vi.mock('../api/services/userService', () => ({
  default: {
    getUserTools: () =>
      mocks.toolsCalls.push(1) &&
      jsonResponse({
        tools: mocks.tools ?? [
          {
            id: 'tool-1',
            name: 'remote_device',
            display_name: 'Laptop',
            config: { device_id: 'device-1' },
          },
        ],
      }),
    getFolders: () => jsonResponse({ folders: [] }),
    getAgent: mocks.getAgent,
    getAgentDefaults: mocks.getAgentDefaults,
    createAgent: mocks.createAgent,
    updateAgent: mocks.updateAgent,
    deleteAgent: mocks.deleteAgent,
    createPrompt: mocks.createPrompt,
    updatePrompt: mocks.updatePrompt,
    getSinglePrompt: mocks.getSinglePrompt,
    getPrompts: () => jsonResponse([]),
  },
}));

vi.mock('../api/services/devicesService', () => ({
  default: {
    list: () =>
      Promise.resolve({
        devices: [{ id: 'device-1', last_seen_at: new Date().toISOString() }],
      }),
  },
}));

vi.mock('../api/services/connectorsService', () => ({
  default: {
    listConnections: () => Promise.resolve({ connections: mocks.connections }),
    getCatalog: () =>
      Promise.resolve({ success: true, connectors: mocks.catalog }),
  },
}));

vi.mock('../api/services/modelService', () => ({
  default: {
    getModels: () =>
      mocks.jsonResponse({
        models: mocks.models,
        hidden_models: mocks.hiddenModels,
        default_model_id: mocks.defaultModelId,
      }),
    transformModels: (models: unknown[]) => models,
  },
}));

// The pickers render only their trigger here, plus each item's rich
// description so the device status pill can be checked.
vi.mock('../components/MultiSelectPopover', () => ({
  MultiSelectPopover: ({
    trigger,
    items,
    onToggle,
    title,
    searchPlaceholder,
    selectedFirst,
    footer,
    filters,
    emptyMessage,
    loneGroupHeading,
    onOpenChange,
  }: {
    trigger: React.ReactNode;
    items: MultiSelectPopoverItem[];
    onToggle: (id: string) => void;
    title?: string;
    searchPlaceholder?: string;
    selectedFirst?: boolean;
    footer?: React.ReactNode;
    filters?: React.ReactNode;
    emptyMessage?: string;
    loneGroupHeading?: boolean;
    onOpenChange?: (open: boolean) => void;
  }) => (
    <div
      data-testid="picker"
      data-title={title}
      data-search={searchPlaceholder}
      data-selected-first={selectedFirst ? 'true' : undefined}
      data-empty={emptyMessage}
      data-lone-group-heading={String(loneGroupHeading ?? true)}
    >
      {trigger}
      {/* A span, so the tests that count the picker's buttons skip it. */}
      <span data-testid="picker-open" onClick={() => onOpenChange?.(true)} />
      <div data-testid="picker-footer">{footer}</div>
      <div data-testid="picker-filters">{filters}</div>
      {items.map((item) => (
        <div
          key={item.id}
          data-group={item.group}
          data-item={item.id}
          data-description={item.description}
        >
          {item.status}
          {item.descriptionNode}
          <button
            type="button"
            data-toggle={item.id}
            onClick={() => onToggle(item.id)}
          />
        </div>
      ))}
    </div>
  ),
}));

vi.mock('./AgentPreview', () => ({ default: () => null }));
vi.mock('./components/GuardrailsSection', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./components/GuardrailsSection')>()),
  default: (props: { disabled?: boolean }) => {
    mocks.guardrailsProps(props);
    return null;
  },
  guardrailsIncomplete: () => false,
}));
vi.mock('../upload/Upload', () => ({ default: () => null }));
vi.mock('../modals/AddToolModal', () => ({
  default: (props: {
    modalState: string;
    onToolsCreated: (ids: string[]) => void;
  }) => {
    mocks.addToolProps = props;
    return null;
  },
}));
vi.mock('../modals/AgentDetailsModal', () => ({
  default: (props: unknown) => {
    mocks.detailsProps(props);
    return null;
  },
}));
vi.mock('../teams/ShareToTeamModal', () => ({
  default: (props: unknown) => {
    mocks.shareProps(props);
    return null;
  },
}));
vi.mock('../modals/ConfirmationModal', () => ({
  default: ({
    modalState,
    handleSubmit,
    error,
  }: {
    modalState: string;
    handleSubmit: () => void | Promise<unknown>;
    error?: string;
  }) =>
    modalState === 'ACTIVE' ? (
      <>
        <button
          type="button"
          data-testid="confirm-delete"
          onClick={() => {
            const result = handleSubmit();
            // Mark it handled; the tests assert on it afterwards.
            if (result) result.catch(() => undefined);
            mocks.submitResult = result;
          }}
        >
          confirm
        </button>
        <p data-testid="confirm-error">{error}</p>
      </>
    ) : null,
}));
vi.mock('./components/SponsorConfirmModal', () => ({
  default: ({
    confirmation,
    onConfirm,
  }: {
    confirmation: { resources: { key: string; name: string }[] } | null;
    onConfirm: (keys: string[]) => void;
  }) =>
    confirmation ? (
      <button
        type="button"
        data-testid="confirm-sponsor"
        onClick={() => onConfirm(confirmation.resources.map((r) => r.key))}
      >
        {confirmation.resources.map((r) => r.name).join(',')}
      </button>
    ) : null,
}));
vi.mock('../navigation/SectionPills', () => ({
  default: () => <div data-testid="section-pills" />,
}));
vi.mock('../navigation/SectionPageHeader', () => ({
  CurrentSectionHeader: ({ title }: { title?: React.ReactNode }) =>
    title ? <h1>{title}</h1> : null,
}));
vi.mock('../components/SourcesPopoverFooter', () => ({ default: () => null }));
vi.mock('../components/ToolIcon', () => ({ default: () => null }));

import NewAgent from './NewAgent';

// The router's navigate and the location's state, for browser Back.
const probe = {
  navigate: null as null | ((delta: number) => void),
  state: null as unknown,
};
function RouterProbe() {
  probe.navigate = useNavigate();
  probe.state = useLocation().state;
  return null;
}

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const setNativeValue = (
  el: HTMLInputElement | HTMLTextAreaElement,
  value: string,
) => {
  const proto =
    el instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(el, value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
};

/** Click an element inside act. */
const click = (el: HTMLElement) => act(async () => el.click());
/** Type a value into a field as a user would, inside act. */
const type = (el: HTMLInputElement | HTMLTextAreaElement, value: string) =>
  act(async () => setNativeValue(el, value));
/** Press a Radix trigger (it opens on pointerdown), inside act. */
const pointerDown = (el: Element) =>
  act(async () => {
    el.dispatchEvent(
      new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
    );
  });
/** Open a combobox (a press, then its click), inside act. */
const openCombobox = (trigger: HTMLElement) =>
  act(async () => {
    trigger.dispatchEvent(
      new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
    );
    trigger.click();
  });
/** The form's Name field. */
const nameInput = (root: ParentNode) =>
  root.querySelector<HTMLInputElement>(
    'input[placeholder="agents.form.placeholders.agentName"]',
  )!;

/**
 * Draw the form: a new agent, or a saved one (`edit`, `draft`) at its edit
 * address.
 *
 * Args:
 *   root: The test's root.
 *   mode: The form's mode.
 *   options: `entries` and `initialIndex`, the router's history (the saved
 *     agent's address by default); `newEntries`, a new agent's history; `beside`, drawn next to the form in its
 *     route; `after`, drawn after the routes.
 */
const mountForm = (
  root: Root,
  mode: 'new' | 'edit' | 'draft' = 'new',
  {
    entries = ['/agents/edit/agent-1'],
    newEntries,
    initialIndex,
    beside,
    after,
  }: {
    entries?: ComponentProps<typeof MemoryRouter>['initialEntries'];
    newEntries?: ComponentProps<typeof MemoryRouter>['initialEntries'];
    initialIndex?: number;
    beside?: ReactNode;
    after?: ReactNode;
  } = {},
) =>
  act(async () => {
    root.render(
      mode === 'new' ? (
        <MemoryRouter initialEntries={newEntries}>
          <NewAgent mode="new" />
          {after}
        </MemoryRouter>
      ) : (
        <MemoryRouter initialEntries={entries} initialIndex={initialIndex}>
          <Routes>
            <Route
              path="/agents/edit/:agentId"
              element={
                <>
                  <NewAgent mode={mode} />
                  {beside}
                </>
              }
            />
          </Routes>
          {after}
        </MemoryRouter>
      ),
    );
  });

/** Open the toolbar's ⋯ and its items' labels. */
const openToolbarMenu = async (root: ParentNode) => {
  await pointerDown(
    root.querySelector<HTMLButtonElement>(
      'button[aria-label="agents.form.buttons.moreActions"]',
    )!,
  );
  return Array.from(
    document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
  );
};

/** Pick an item from the toolbar's ⋯ (Save Draft, Preview). */
const pickMenuItem = async (root: ParentNode, label: string) => {
  const item = (await openToolbarMenu(root)).find(
    (row) => row.textContent === label,
  )!;
  await click(item);
};

describe('NewAgent form', () => {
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
    mocks.dispatch.mockClear();
    mocks.getAgent.mockClear();
    mocks.createAgent.mockClear();
    mocks.updateAgent.mockReset();
    mocks.updateAgent.mockImplementation(() => jsonResponse({}));
    mocks.tools = null;
    mocks.models = [];
    mocks.defaultModelId = '';
    mocks.hiddenModels = [];
    mocks.connections = [];
    mocks.catalog = [];
    media.isMobile = false;
    media.isDesktop = true;
  });

  const render = async () => {
    await mountForm(root);
  };

  const buttonByText = (text: string) =>
    Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes(text),
    )!;

  it('starts a new agent from the default guardrails for new agents', async () => {
    const defaults = {
      enabled: true,
      mode: 'monitor_only',
      fail_open: true,
      timeout_ms: 2000,
      block_message: 'No',
      controls: [
        {
          check: 'injection_model',
          stage: 'input',
          action: 'flag',
          enabled: true,
          settings: { threshold: 0.9, flag_threshold: 0.5 },
        },
      ],
    };
    mocks.getAgentDefaults.mockImplementationOnce(() =>
      jsonResponse({ success: true, guardrails: defaults }),
    );
    await render();
    expect(mocks.getAgentDefaults).toHaveBeenCalled();
    expect(mocks.guardrailsProps.mock.calls.at(-1)?.[0].value).toEqual(
      defaults,
    );
  });

  // Every field, picker and button in the form is 42px.
  it('renders the name field as a default-size square Input', async () => {
    await render();
    const name = nameInput(container);
    expect(name.getAttribute('data-slot')).toBe('input');
    expect(name.getAttribute('data-size')).toBe('default');
    // S8: form controls are square; only the page chrome is pill.
    expect(name.getAttribute('data-shape')).toBe('default');
  });

  it('renders the model Select triggers as square field controls', async () => {
    await render();
    const triggers = Array.from(
      container.querySelectorAll('[data-slot="select-trigger"]'),
    );
    expect(triggers.length).toBeGreaterThan(0);
    for (const trigger of triggers) {
      expect(trigger.getAttribute('data-size')).toBe('field');
      expect(trigger.getAttribute('data-shape')).toBe('default');
    }
  });

  // The prompt is picked like a tool or a source: a picker whose footer
  // goes to the Prompts page or adds one, no Add button beside it; a row's
  // only action opens the prompt (Edit, or View for one the role can't).
  it('picks the prompt from a Combobox with a Go to Prompts footer', async () => {
    mockState.preference.prompts = [
      { id: 'default', name: 'default', type: 'public' },
      { id: 'p1', name: 'Tone', type: 'private', access: 'owner' },
    ] as never[];
    try {
      await render();
      const trigger = container.querySelector<HTMLButtonElement>(
        '[data-slot="combobox-trigger"]',
      )!;
      expect(trigger.textContent).toContain('default');
      expect(
        trigger.closest('[data-slot="form-field"]')?.querySelector('label')
          ?.textContent,
      ).toBe('agents.form.sections.prompt');
      expect(buttonByText('agents.form.buttons.add')).toBeUndefined();
      await openCombobox(trigger);
      const list = document.body.querySelector('[cmdk-list]')!;
      const rows = Array.from(list.querySelectorAll('[cmdk-item]'));
      expect(rows.map((row) => row.getAttribute('data-value'))).toEqual([
        'default',
        'p1',
      ]);
      // Edit or View only: duplicate, share and delete are on the page.
      expect(
        Array.from(list.querySelectorAll('button')).map((button) =>
          button.getAttribute('aria-label'),
        ),
      ).toEqual(['settings.prompts.viewNamed', 'settings.prompts.editNamed']);
      // Half width on a wide screen, like Default model.
      expect(
        trigger.closest('[data-slot="form-field"]')!.parentElement!
          .parentElement!.className,
      ).not.toContain('col-span-2');
      const link = Array.from(document.body.querySelectorAll('a')).find(
        (a) => a.textContent === 'settings.prompts.manage',
      )!;
      expect(link.getAttribute('href')).toBe('/settings/prompts');
      const add = Array.from(document.body.querySelectorAll('button')).find(
        (b) => b.textContent === 'settings.prompts.addPrompt',
      )!;
      expect(add.getAttribute('data-variant')).toBe('outline');
      await click(rows[1] as HTMLElement);
      expect(trigger.textContent).toContain('Tone');
    } finally {
      mockState.preference.prompts = [];
    }
  });

  const openPromptPicker = async () => {
    const trigger = container.querySelector<HTMLButtonElement>(
      '[data-slot="combobox-trigger"]',
    )!;
    await openCombobox(trigger);
  };
  const promptRow = (value: string) =>
    document.body.querySelector<HTMLElement>(
      `[cmdk-item][data-value="${value}"]`,
    )!;
  const promptLine = (value: string) =>
    promptRow(value)?.querySelector('[data-slot="combobox-description"]')
      ?.textContent;

  // W10: the Prompt picker has the other pickers' chrome: a title, one line
  // per row that says what the prompt is, and a check on the picked row.
  it("gives the prompt picker the pickers' title and a line per row", async () => {
    mockState.preference.prompts = [
      { id: 'default', name: 'default', type: 'public' },
      { id: 'creative', name: 'creative', type: 'public' },
      {
        id: 'p1',
        name: 'Tone',
        type: 'private',
        access: 'owner',
        preview: 'You are terse.',
      },
      {
        id: 'p2',
        name: 'Escalations',
        type: 'team',
        access: 'viewer',
        preview: 'Escalate politely.',
      },
    ] as never[];
    try {
      await render();
      await openPromptPicker();
      const content = document.body.querySelector(
        '[data-slot="popover-content"]',
      )!;
      expect(content.querySelector('h3')?.textContent).toBe(
        'agents.form.sections.prompt',
      );
      expect(promptLine('default')).toBe('settings.prompts.presets.default');
      expect(promptLine('creative')).toBe('settings.prompts.presets.creative');
      expect(promptLine('p1')).toBe('You are terse.');
      expect(promptLine('p2')).toBe('Escalate politely.');
      expect(promptRow('default').querySelector('svg.lucide-check')).not.toBe(
        null,
      );
      // Four prompts fit: no kind track.
      expect(content.querySelector('[data-slot="combobox-filters"]')).toBe(
        null,
      );
    } finally {
      mockState.preference.prompts = [];
    }
  });

  // A kind filter that hides the picked prompt must not bring back the name
  // of the prompt the agent was saved with.
  it('names the picked prompt from the full list while a kind hides it', async () => {
    mockState.preference.prompts = [
      { id: 'default', name: 'default', type: 'public' },
      { id: 'creative', name: 'creative', type: 'public' },
      { id: 'strict', name: 'strict', type: 'public' },
      ...Array.from({ length: 7 }, (_, i) => ({
        id: `own-${i}`,
        name: `Mine ${i}`,
        type: 'private',
        access: 'owner',
      })),
      { id: 'team-1', name: 'Theirs', type: 'team', access: 'viewer' },
    ] as never[];
    try {
      await renderEdit({ prompt_id: 'own-0', prompt_name: 'Mine 0' });
      const trigger = container.querySelector<HTMLButtonElement>(
        '[data-slot="combobox-trigger"]',
      )!;
      await openPromptPicker();
      await click(promptRow('team-1')!);
      expect(trigger.textContent).toContain('Theirs');
      await openPromptPicker();
      const kinds = Array.from(
        document.body.querySelectorAll<HTMLButtonElement>(
          '[data-slot="combobox-filters"] [data-slot="toggle-group-item"]',
        ),
      );
      // Yours: the picked teammate's prompt is filtered out.
      await click(kinds[2]);
      expect(trigger.textContent).toContain('Theirs');
      expect(trigger.textContent).not.toContain('Mine 0');
    } finally {
      mockState.preference.prompts = [];
    }
  });

  it('filters the prompt picker by kind past ten prompts', async () => {
    mockState.preference.prompts = [
      { id: 'default', name: 'default', type: 'public' },
      { id: 'creative', name: 'creative', type: 'public' },
      { id: 'strict', name: 'strict', type: 'public' },
      ...Array.from({ length: 7 }, (_, i) => ({
        id: `own-${i}`,
        name: `Mine ${i}`,
        type: 'private',
        access: 'owner',
      })),
      { id: 'team-1', name: 'Theirs', type: 'team', access: 'viewer' },
    ] as never[];
    try {
      await render();
      await openPromptPicker();
      const track = document.body.querySelector(
        '[data-slot="combobox-filters"]',
      )!;
      const kinds = Array.from(
        track.querySelectorAll<HTMLButtonElement>(
          '[data-slot="toggle-group-item"]',
        ),
      );
      expect(kinds.map((kind) => kind.firstChild?.textContent)).toEqual([
        'settings.prompts.filters.all',
        'settings.prompts.sections.included',
        'settings.prompts.sections.yours',
        // Short, as on the Prompts page's track.
        'settings.prompts.kinds.shared',
      ]);
      await click(kinds[2]);
      const rows = Array.from(
        document.body.querySelectorAll('[cmdk-item]'),
      ).map((row) => row.getAttribute('data-value'));
      expect(rows).toHaveLength(7);
      expect(rows.every((id) => id?.startsWith('own-'))).toBe(true);
    } finally {
      mockState.preference.prompts = [];
    }
  });

  it('opens the prompt picker as a bottom sheet on a phone', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    mockState.preference.prompts = [
      { id: 'default', name: 'default', type: 'public' },
      { id: 'strict', name: 'strict', type: 'public' },
    ] as never[];
    try {
      await render();
      await click(
        container.querySelector<HTMLButtonElement>(
          '[data-slot="combobox-trigger"]',
        )!,
      );
      const sheet = document.body.querySelector<HTMLElement>(
        '[data-slot="sheet-content"]',
      )!;
      expect(sheet.dataset.side).toBe('bottom');
      expect(sheet.querySelector('[data-slot="sheet-handle"]')).not.toBe(null);
      expect(sheet.querySelector('h3')?.textContent).toBe(
        'agents.form.sections.prompt',
      );
      await click(promptRow('strict'));
      expect(document.body.querySelector('[data-slot="sheet-content"]')).toBe(
        null,
      );
      expect(
        container.querySelector('[data-slot="combobox-trigger"]')?.textContent,
      ).toContain('strict');
    } finally {
      mockState.preference.prompts = [];
    }
  });

  it('renders the token and request limits as default-size square Inputs', async () => {
    await render();
    await click(buttonByText('agents.form.sections.advanced'));
    for (const key of ['enterTokenLimit', 'enterRequestLimit']) {
      const field = container.querySelector(
        `input[placeholder="agents.form.placeholders.${key}"]`,
      )!;
      expect(field.getAttribute('data-size')).toBe('default');
      expect(field.getAttribute('data-shape')).toBe('default');
    }
  });

  // A1a: three grouped sections instead of six one-field panels.
  it('groups the form into Basics, Knowledge and behaviour, and Model', async () => {
    await render();
    const titles = Array.from(
      container.querySelectorAll('[data-slot="section-header"] > h2'),
    ).map((h) => h.textContent);
    expect(titles).toEqual([
      'agents.form.sections.basics',
      'agents.form.sections.knowledge',
      'agents.form.sections.model',
    ]);
    const basics = Array.from(
      container.querySelectorAll('[data-slot="section-header"]'),
    ).find((h) => h.textContent === 'agents.form.sections.basics')!;
    expect(basics.parentElement!.className.split(' ')).toEqual(
      expect.arrayContaining(['flex', 'flex-col', 'gap-5']),
    );
  });

  // On a phone the avatar sits beside Name and Description spans the row;
  // from sm the avatar spans both rows beside the fields.
  it('lays Basics out as avatar beside Name, Description full width on a phone', async () => {
    await render();
    const name = container.querySelector(
      'input[placeholder="agents.form.placeholders.agentName"]',
    )!;
    const grid = name.closest('.grid')!;
    expect(grid.className).toContain('grid-cols-[auto_1fr]');
    const description = container
      .querySelector(
        'textarea[placeholder="agents.form.placeholders.describeAgent"]',
      )!
      // The grid cell is the field's drafted-marker wrapper.
      .closest('[data-slot="drafted-field"]')!;
    expect(description.className).toContain('col-span-2');
    expect(description.className).toContain('sm:col-start-2');
  });

  it('groups tools like the chat and the Tools page: included, added, each service, custom', async () => {
    mocks.tools = [
      { id: 'custom', name: 'api_tool', display_name: 'My API' },
      { id: 'notes', name: 'notes', display_name: 'Notes' },
      {
        id: 'linear',
        name: 'mcp_tool',
        display_name: 'Linear',
        connection_id: 'c-lin',
      },
      { id: 'memory', name: 'memory', display_name: 'Memory', builtin: true },
      {
        id: 'notion',
        name: 'mcp_tool',
        display_name: 'Notion',
        connection_id: 'c-not',
      },
      {
        id: 'reader',
        name: 'read_webpage',
        display_name: 'Reader',
        default: true,
      },
    ];
    mocks.connections = [
      { id: 'c-lin', name: 'Linear', account_label: 'a@x', icon: 'linear' },
      { id: 'c-not', name: 'Notion', account_label: 'b@x', icon: 'notion' },
    ];
    await render();
    const groups = Array.from(
      container.querySelectorAll('[data-testid="picker"] [data-group]'),
    ).map((item) => item.getAttribute('data-group'));
    const order = groups.filter((g, i) => groups.indexOf(g) === i);
    expect(order).toEqual([
      'included',
      'added',
      'service:Linear',
      'service:Notion',
      'custom',
    ]);
    // The account is the row's line, not part of the heading.
    expect(
      container
        .querySelector('[data-item="linear"]')
        ?.getAttribute('data-description'),
    ).toBe('a@x');
  });

  // A teammate's connection is never in the caller's list; its tool still
  // belongs with the services, named from the catalog.
  it("groups a teammate's connected tool under its service, before custom", async () => {
    mocks.tools = [
      { id: 'custom', name: 'api_tool', display_name: 'My API' },
      {
        id: 'shared-tg',
        name: 'telegram',
        displayName: 'Telegram',
        connection_id: 'owner-conn',
        access: 'viewer',
        allowed_actions: ['use', 'use_in_own'],
      },
    ];
    mocks.catalog = [
      {
        key: 'telegram',
        name: 'Telegram',
        icon: 'tool_telegram',
        publisher: 'built_in',
        tool_templates: ['telegram'],
      },
    ];
    await render();
    const groups = Array.from(
      container.querySelectorAll('[data-testid="picker"] [data-group]'),
    ).map((item) => item.getAttribute('data-group'));
    expect(groups).toEqual(['service:Telegram', 'custom']);
  });

  const renderEdit = async (agent: Record<string, unknown>) => {
    mocks.getAgent.mockImplementationOnce(() =>
      jsonResponse({
        id: 'agent-1',
        name: 'Shared',
        description: 'd',
        status: 'published',
        agent_type: 'classic',
        prompt_id: 'default',
        access: 'editor',
        allowed_actions: ['edit', 'view'],
        ...agent,
      }),
    );
    await mountForm(root, 'edit');
  };

  // The route guard sends a workflow on to its editor when its record says
  // so; the form still never takes one it reads itself.
  it('hands a workflow agent it loads on to the workflow editor', async () => {
    mocks.getAgent.mockImplementationOnce(() =>
      jsonResponse({
        id: 'agent-1',
        name: 'Flow',
        description: 'd',
        status: 'published',
        agent_type: 'workflow',
        workflow_id: 'wf-1',
        allowed_actions: ['edit', 'view'],
      }),
    );
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={['/agents/manage/edit/agent-1']}>
          <Routes>
            <Route
              path="/agents/manage/edit/:agentId"
              element={<NewAgent mode="edit" />}
            />
            <Route
              path="/agents/manage/workflow/edit/:agentId"
              element={<div data-testid="workflow-builder" />}
            />
          </Routes>
        </MemoryRouter>,
      );
    });
    await act(async () => undefined);
    expect(
      container.querySelector('[data-testid="workflow-builder"]'),
    ).not.toBeNull();
    expect(
      container.querySelector(
        'input[placeholder="agents.form.placeholders.agentName"]',
      ),
    ).toBeNull();
  });

  const goToTools = () =>
    container.querySelector<HTMLAnchorElement>(
      '[data-title="settings.tools.label"] [data-testid="picker-footer"] a',
    )!;

  const asked = () =>
    // This file stubs ConfirmationModal as its confirm button.
    container.querySelector('[data-testid="confirm-delete"]') !== null;
  const typeName = async (value: string) =>
    act(async () => setNativeValue(nameInput(container), value));

  it('asks before Go to Tools leaves unsaved changes', async () => {
    await render();
    await typeName('Support bot');
    await click(goToTools());
    expect(asked()).toBe(true);
  });

  it('discards a new draft in place and clears dirty state', async () => {
    const where = { pathname: '' };
    function PathProbe() {
      where.pathname = useLocation().pathname;
      return null;
    }
    await mountForm(root, 'new', { after: <PathProbe /> });
    await typeName('Support bot');
    await click(buttonByText('actions.discard'));
    expect(asked()).toBe(false);
    expect(where.pathname).toBe('/');
    expect(nameInput(container).value).toBe('');
    expect(buttonByText('actions.discard')).toBeUndefined();
  });

  // Asked mid-save, the prompt would still say the changes are lost once the
  // save has kept them.
  it('holds the header Discard while a save is out', async () => {
    let answer: (value: {
      ok: boolean;
      json: () => Promise<unknown>;
    }) => void = () => undefined;
    mocks.createAgent.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    await render();
    await typeName('Support bot');
    expect(buttonByText('actions.discard').disabled).toBe(false);
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    expect(buttonByText('actions.discard').disabled).toBe(true);
    await click(buttonByText('actions.discard'));
    expect(asked()).toBe(false);
    await act(async () =>
      answer({ ok: true, json: () => Promise.resolve({ id: 'agent-9' }) }),
    );
    expect(buttonByText('actions.discard')).toBeUndefined();
    expect(asked()).toBe(false);
  });

  const toggleModel = (id: string) =>
    click(container.querySelector<HTMLButtonElement>(`[data-toggle="${id}"]`)!);
  const defaultModel = () =>
    container.querySelector<HTMLButtonElement>(
      '[data-publish-blocker="defaultModel"] [role="combobox"]',
    )!;
  const chooseDefaultModel = async (name: string) => {
    await act(async () => {
      defaultModel().dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    await click(
      Array.from(
        document.querySelectorAll<HTMLElement>('[role="option"]'),
      ).find((option) => option.textContent === name)!,
    );
  };

  it.each(['', 'missing', 'docsgpt-local'])(
    'keeps a new agent unselected when the server default is %s and accepts a deliberate choice',
    async (defaultModelId) => {
      mocks.models = [
        { id: 'first', display_name: 'First model', provider: 'x' },
        { id: 'alternate', display_name: 'Selected model', provider: 'y' },
      ];
      mocks.defaultModelId = defaultModelId;
      await render();
      const picker = container.querySelector(
        '[data-title="agents.form.modelsPopup.title"]',
      )!;
      expect(picker.textContent).toContain(
        'agents.form.placeholders.selectModels',
      );
      expect(container.textContent).not.toContain(
        'agents.form.labels.defaultModel',
      );
      await toggleModel('alternate');
      expect(picker.textContent).toContain('Selected model');
      expect(picker.textContent).not.toContain('First model');
      expect(defaultModel().textContent).toBe('Selected model');
    },
  );

  it('lets a draft keep an alternative but requires a default before publishing it', async () => {
    mocks.models = [
      { id: 'docsgpt-local', display_name: 'Hosted DocsGPT' },
      { id: 'alternate', display_name: 'Alternative' },
    ];
    mocks.defaultModelId = 'docsgpt-local';
    await render();
    await typeName('Support');
    await type(
      container.querySelector<HTMLTextAreaElement>(
        'textarea[placeholder="agents.form.placeholders.describeAgent"]',
      )!,
      'Answers questions',
    );
    await toggleModel('alternate');
    expect(defaultModel().textContent).toBe('Hosted DocsGPT');
    await toggleModel('docsgpt-local');
    const publish = () => buttonByText('agents.form.buttons.publish');
    expect(publish().disabled).toBe(true);
    expect(defaultModel().getAttribute('aria-invalid')).toBe('true');
    await click(publish());
    expect(mocks.createAgent).not.toHaveBeenCalled();

    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-1' }),
    );
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    const draft = (mocks.createAgent.mock.calls[0] as unknown as [FormData])[0];
    expect(draft.get('status')).toBe('draft');
    expect(JSON.parse(String(draft.get('models')))).toEqual(['alternate']);
    expect(draft.has('default_model_id')).toBe(false);
    expect(publish().disabled).toBe(true);

    await chooseDefaultModel('Alternative');
    await click(publish());
    const published = mocks.updateAgent.mock.calls[0][1];
    expect(published.get('status')).toBe('published');
    expect(JSON.parse(String(published.get('models')))).toEqual(['alternate']);
    expect(published.get('default_model_id')).toBe('alternate');
  });

  it('requires a new default when an existing primary is removed and keeps the chosen replacement', async () => {
    mocks.models = [
      { id: 'docsgpt-local', display_name: 'Hosted DocsGPT' },
      { id: 'first', display_name: 'First' },
      { id: 'alternate', display_name: 'Alternative' },
    ];
    mocks.defaultModelId = 'docsgpt-local';
    await renderEdit({
      models: ['first', 'alternate'],
      default_model_id: 'docsgpt-local',
    });
    await toggleModel('docsgpt-local');
    const save = buttonByText('agents.form.buttons.save');
    expect(save.disabled).toBe(true);
    expect(defaultModel().textContent).toBe(
      'agents.form.placeholders.selectDefaultModel',
    );
    await chooseDefaultModel('Alternative');
    await toggleModel('docsgpt-local');
    await click(save);
    const sent = mocks.updateAgent.mock.calls[0][1];
    expect(JSON.parse(String(sent.get('models')))).toEqual([
      'first',
      'alternate',
      'docsgpt-local',
    ]);
    expect(sent.get('default_model_id')).toBe('alternate');
  });

  it('keeps the saved default visible when it is no longer in the catalogue', async () => {
    mocks.models = [{ id: 'm1', display_name: 'Model one', provider: 'x' }];
    mocks.defaultModelId = 'm1';
    await renderEdit({
      models: ['m1', 'docsgpt-local'],
      default_model_id: 'docsgpt-local',
    });
    expect(container.textContent).toContain(
      'agents.form.modelsPopup.unavailable',
    );
    expect(container.textContent).toContain(
      'conversation.models.hostedDocsGPT',
    );
  });

  it('names a saved hidden model with no warning, and lets it be ticked again', async () => {
    mocks.models = [{ id: 'acme-2', display_name: 'Acme 2', provider: 'x' }];
    mocks.hiddenModels = [
      { id: 'acme-1', display_name: 'Acme 1', provider: 'x', hidden: true },
      { id: 'acme-0', display_name: 'Acme 0', provider: 'x', hidden: true },
    ];
    await renderEdit({ models: ['acme-1'], default_model_id: 'acme-1' });
    expect(container.textContent).not.toContain(
      'agents.form.modelsPopup.unavailable',
    );
    expect(defaultModel().textContent).toBe('Acme 1');
    const offered = (id: string) =>
      container.querySelector(`[data-toggle="${id}"]`) !== null;
    // Only the one this agent saved.
    expect(offered('acme-0')).toBe(false);
    await toggleModel('acme-1');
    expect(offered('acme-1')).toBe(true);
    await toggleModel('acme-1');
    expect(defaultModel().textContent).toBe('Acme 1');
  });

  it('does not offer a hidden model to a new agent', async () => {
    mocks.models = [{ id: 'acme-2', display_name: 'Acme 2', provider: 'x' }];
    mocks.hiddenModels = [
      { id: 'acme-1', display_name: 'Acme 1', provider: 'x', hidden: true },
    ];
    await render();
    expect(container.querySelector('[data-toggle="acme-2"]')).not.toBeNull();
    expect(container.querySelector('[data-toggle="acme-1"]')).toBeNull();
  });

  it("takes the instance's default model with no uncontrolled Select warning", async () => {
    const error = vi
      .spyOn(console, 'error')
      .mockImplementation(() => undefined);
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    mocks.models = [{ id: 'm1', display_name: 'Model one', provider: 'x' }];
    mocks.defaultModelId = 'm1';
    await render();
    await act(async () => undefined);
    expect(
      [...error.mock.calls, ...warn.mock.calls].filter((call) =>
        /uncontrolled/i.test(String(call[0])),
      ),
    ).toEqual([]);
    error.mockRestore();
    warn.mockRestore();
  });

  // The defaults a new agent starts from (the instance's model, the admin's
  // guardrails) are not changes of the user's.
  it('lets Go to Tools go from an untouched new agent', async () => {
    mocks.models = [{ id: 'm1', display_name: 'Model one', provider: 'x' }];
    mocks.defaultModelId = 'm1';
    mocks.getAgentDefaults.mockImplementationOnce(() =>
      jsonResponse({ success: true, guardrails: { enabled: true } }),
    );
    await render();
    await act(async () => undefined);
    expect(buttonByText('actions.discard')).toBeUndefined();
    await click(goToTools());
    expect(asked()).toBe(false);
  });

  it('reads a new agent as saved once its draft is saved', async () => {
    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-9' }),
    );
    await render();
    await typeName('Support bot');
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    expect(mocks.createAgent).toHaveBeenCalledTimes(1);
    await click(goToTools());
    expect(asked()).toBe(false);
  });

  const avatarPreview = () =>
    container
      .querySelector('img[alt="components.fileUpload.preview"]')
      ?.getAttribute('src');
  const pickAvatar = async (name = 'a.png') => {
    const input =
      container.querySelector<HTMLInputElement>('input[type="file"]')!;
    const file = new File([name], name, { type: 'image/png' });
    Object.defineProperty(input, 'files', {
      value: [file],
      configurable: true,
    });
    await act(async () => {
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    // Dropzone accepts the file asynchronously, then FileReader loads it.
    await vi.waitFor(async () => {
      await act(async () => new Promise((resolve) => setTimeout(resolve, 5)));
      expect(avatarPreview()).toBe(`data:image/png;base64,${btoa(name)}`);
      expect(removeAvatar()).not.toBeNull();
    });
    return file;
  };
  const removeAvatar = () =>
    container.querySelector('[aria-label="components.fileUpload.remove"]');

  it('Discard restores the saved avatar and leaves no upload to remove or save', async () => {
    await renderEdit({ image: '/img/saved.png' });
    await pickAvatar();
    await click(buttonByText('actions.discard'));
    expect(buttonByText('actions.discard')).toBeUndefined();
    expect(removeAvatar()).toBeNull();
    expect(avatarPreview()).toBe('/img/saved.png');
    await typeName('Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    expect(mocks.updateAgent.mock.calls.at(-1)![1].get('image')).toBeNull();
  });

  it.each(['save', 'discard'])(
    'keeps an avatar picked while saving until the next %s',
    async (nextAction) => {
      const pending = Promise.withResolvers<unknown>();
      mocks.updateAgent.mockReturnValueOnce(pending.promise);
      await renderEdit({});
      const first = await pickAvatar();
      await click(buttonByText('agents.form.buttons.save'));
      expect(mocks.updateAgent.mock.calls.at(-1)![1].get('image')).toBe(first);
      const second = await pickAvatar('b.png');
      const secondPreview = avatarPreview();

      await act(async () =>
        pending.resolve(jsonResponse({ image: '/img/a.png' })),
      );
      expect(avatarPreview()).toBe(secondPreview);
      expect(buttonByText('actions.discard')).toBeDefined();

      if (nextAction === 'save') {
        mocks.updateAgent.mockReturnValueOnce(
          jsonResponse({ image: '/img/b.png' }),
        );
        await click(buttonByText('agents.form.buttons.save'));
        expect(mocks.updateAgent.mock.calls.at(-1)![1].get('image')).toBe(
          second,
        );
        expect(avatarPreview()).toBe('/img/b.png');
      } else {
        await click(buttonByText('actions.discard'));
        expect(avatarPreview()).toBe('/img/a.png');
      }
      expect(removeAvatar()).toBeNull();
      expect(buttonByText('actions.discard')).toBeUndefined();
    },
  );

  it('uploads a picked avatar once, not again with the next draft save', async () => {
    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-9', image: '/img/a.png' }),
    );
    mocks.updateAgent.mockImplementation(() => jsonResponse({ id: 'agent-9' }));
    await render();
    await typeName('Support bot');
    const file = await pickAvatar();
    const saveDraft = () =>
      pickMenuItem(container, 'agents.form.buttons.saveDraft');
    await saveDraft();
    const created = (
      mocks.createAgent.mock.calls.at(-1) as unknown as [FormData]
    )[0];
    expect(created.get('image')).toBe(file);
    await typeName('Support bot 2');
    await saveDraft();
    const updated = mocks.updateAgent.mock.calls.at(-1)![1];
    expect(updated.get('image')).toBeNull();
  });

  // The server starts a new agent from the admin's default guardrails; when
  // the form never got them (their read failed, or came after the save), an
  // allowlist change must save onto the server's config, not drop them.
  it("saves an allowlist change on a just-created agent onto the server's config", async () => {
    mocks.getAgentDefaults.mockImplementationOnce(() =>
      jsonResponse({}, false),
    );
    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-9' }),
    );
    await render();
    await typeName('Support bot');
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    expect(mocks.createAgent).toHaveBeenCalledTimes(1);
    const guardrails = { controls: [{ id: 'pii' }] };
    mocks.getAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-9', config: { guardrails } }),
    );
    const details = mocks.detailsProps.mock.calls.at(-1)![0] as {
      getSavedConfig: () => unknown;
    };
    await expect(Promise.resolve(details.getSavedConfig())).resolves.toEqual({
      guardrails,
    });
    expect(mocks.getAgent).toHaveBeenCalledWith('agent-9', null);
  });

  it('keeps Publish on for a saved draft with no new changes', async () => {
    mocks.getAgent.mockImplementationOnce(() =>
      jsonResponse({
        id: 'agent-1',
        name: 'Draft bot',
        description: 'd',
        status: 'draft',
        agent_type: 'classic',
        prompt_id: 'default',
      }),
    );
    await mountForm(root, 'draft');
    expect(buttonByText('agents.form.buttons.publish').disabled).toBe(false);
    await click(goToTools());
    expect(asked()).toBe(false);
  });

  // The server refuses Specific people naming nobody, so the form does too,
  // but only while it shows the setting: a type it doesn't apply to saves.
  it.each([
    ['classic', true],
    ['research', false],
  ])(
    'unattended approvals naming nobody on a %s agent keeps Publish off: %s',
    async (agentType, blocked) => {
      mocks.getAgent.mockImplementationOnce(() =>
        jsonResponse({
          id: 'agent-1',
          name: 'Team bot',
          description: 'd',
          status: 'draft',
          agent_type: agentType,
          prompt_id: 'default',
          workspace: { kind: 'team', team_id: 'team-1' },
          config: {
            unattended_approvals: {
              mode: 'ask',
              ask: { mode: 'people', people: [] },
              wait: '3d',
            },
          },
        }),
      );
      await mountForm(root, 'draft');
      expect(buttonByText('agents.form.buttons.publish').disabled).toBe(
        blocked,
      );
    },
  );

  // Add tool's ways out (Browse all, the API tool editor, Try it in chat)
  // come back through the builder.
  it("asks before Add tool's Browse all leaves unsaved changes", async () => {
    await render();
    await typeName('Support bot');
    await act(async () =>
      mocks.addToolProps!.onNavigate!('/settings/connectors'),
    );
    expect(asked()).toBe(true);
  });

  // A connection that can't sign in again in place opens its connector
  // page: an exit like any other.
  it('asks before a reconnect leaves for the connector page', async () => {
    await render();
    await typeName('Support bot');
    await act(async () =>
      mocks.signInOptions!.onNavigate!('/settings/connectors?connector=x'),
    );
    expect(asked()).toBe(true);
  });

  // Save draft and Publish both create a new agent: only one may be out.
  it('runs one save at a time across Save draft and Publish', async () => {
    let finish: (value: unknown) => void = () => undefined;
    mocks.createAgent.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }) as never,
    );
    await render();
    await typeName('Support bot');
    await type(
      container.querySelector<HTMLTextAreaElement>(
        'textarea[placeholder="agents.form.placeholders.describeAgent"]',
      )!,
      'Helps',
    );
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    const publish = buttonByText('agents.form.buttons.publish');
    expect(publish.disabled).toBe(true);
    await click(publish);
    expect(mocks.createAgent).toHaveBeenCalledTimes(1);
    await act(async () =>
      finish({ ok: true, json: () => Promise.resolve({ id: 'agent-9' }) }),
    );
  });

  // A team editor's save carries the stamp it loaded, so the server can
  // refuse it when someone saved in between; the edits stay.
  it('sends the loaded stamp and keeps the edits when the save is stale', async () => {
    mocks.updateAgent.mockImplementationOnce(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            success: false,
            message: 'Agent was modified by someone else',
            code: 'stale_write',
          }),
          { status: 409, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    );
    await renderEdit({ updated_at: '2026-10-30T10:00:00.123456+00:00' });
    await typeName('Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    const form = mocks.updateAgent.mock.calls.at(-1)![1];
    expect(form.get('expected_updated_at')).toBe(
      '2026-10-30T10:00:00.123456+00:00',
    );
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'agents.form.errors.staleWrite',
    );
    expect(nameInput(container).value).toBe('Renamed');
  });

  it.each([
    {
      label: 'folder',
      saved: { folders: ['ops'] },
      change: ['folder:ops'],
      title: 'Ops',
    },
    {
      label: 'source',
      saved: { source: 's1' },
      change: ['s1'],
      title: 'Handbook',
    },
    {
      label: 'multiple sources',
      saved: { sources: ['s1', 's2'] },
      change: ['s2'],
      title: 'Handbook, Policies',
    },
    {
      label: 'empty selection',
      saved: {},
      change: ['s1', 'folder:ops'],
      title: '',
    },
  ])(
    'Discard restores the saved Knowledge $label in the picker and the next save',
    async ({ saved, change, title }) => {
      const withFolders = mockState as typeof mockState & { folders?: unknown };
      withFolders.folders = {
        tree: {
          items: [{ id: 'ops', name: 'Ops', parent_id: null }],
          loaded: true,
        },
      };
      mockState.preference.sourceDocs = [
        { id: 's1', name: 'Handbook' },
        { id: 's2', name: 'Policies' },
      ] as never[];
      try {
        await renderEdit(saved);
        const selection = () =>
          container
            .querySelector(
              '[data-title="conversation.sources.knowledge"] [role="combobox"] span',
            )
            ?.getAttribute('title');
        expect(selection()).toBe(title);
        for (const id of change) {
          await click(
            container.querySelector<HTMLButtonElement>(
              `[data-toggle="${id}"]`,
            )!,
          );
        }
        expect(selection()).not.toBe(title);
        await click(buttonByText('actions.discard'));
        expect(selection()).toBe(title);
        expect(buttonByText('actions.discard')).toBeUndefined();
        await typeName('Renamed');
        await click(buttonByText('agents.form.buttons.save'));
        const form = mocks.updateAgent.mock.calls.at(-1)![1];
        expect(form.get('source')).toBe(saved.source ?? '');
        expect(form.get('sources')).toBe(JSON.stringify(saved.sources ?? []));
        expect(form.get('folders')).toBe(JSON.stringify(saved.folders ?? []));
      } finally {
        delete withFolders.folders;
        mockState.preference.sourceDocs = [];
      }
    },
  );

  it('saves the knowledge folders it was opened with', async () => {
    await renderEdit({
      folders: ['ops'],
      folder_details: [{ id: 'ops', name: 'Ops', source_count: 2 }],
    });
    await typeName('Renamed');
    await act(async () => buttonByText('agents.form.buttons.save').click());
    const form = mocks.updateAgent.mock.calls.at(-1)![1];
    expect(form.get('folders')).toBe('["ops"]');
  });

  it("files a new agent in the URL's folder while the folder list is still loading", async () => {
    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-9' }),
    );
    // No folder list has answered yet (the store has none).
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={['/agents/new?folder_id=f-1']}>
          <NewAgent mode="new" />
        </MemoryRouter>,
      );
    });
    await typeName('Support bot');
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    const created = (
      mocks.createAgent.mock.calls.at(-1) as unknown as [FormData]
    )[0];
    expect(created.get('folder_id')).toBe('f-1');
  });

  it("drops the URL's folder once the loaded list shows it missing", async () => {
    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-9' }),
    );
    const withFolders = mockState as typeof mockState & { folders?: unknown };
    withFolders.folders = {
      tree: {
        items: [{ id: 'f-2', name: 'Other', parent_id: null }],
        loaded: true,
        loading: false,
        failed: false,
        latestRequestId: null,
        removedParents: {},
      },
    };
    try {
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={['/agents/new?folder_id=f-1']}>
            <NewAgent mode="new" />
          </MemoryRouter>,
        );
      });
      await typeName('Support bot');
      await pickMenuItem(container, 'agents.form.buttons.saveDraft');
      const created = (
        mocks.createAgent.mock.calls.at(-1) as unknown as [FormData]
      )[0];
      expect(created.get('folder_id')).toBeNull();
    } finally {
      delete withFolders.folders;
    }
  });

  it("shows a teammate's stopped folder, counts it once and saves it off", async () => {
    await renderEdit({
      folders: ['ops'],
      folder_details: [
        {
          id: 'ops',
          name: 'Ops',
          source_count: 0,
          owner_name: 'lena@x.io',
          stopped: true,
          reason: 'sponsor_cannot_edit_agent',
        },
      ],
    });
    // A lone folder is the field's label; the hint says why it stopped.
    const field = Array.from(
      container.querySelectorAll<HTMLElement>('[role="combobox"]'),
    ).find((el) => el.textContent === 'Ops');
    expect(field?.hasAttribute('data-placeholder')).toBe(false);
    expect(container.textContent).toContain('folders.picker.stopped');
    const folderRow = container.querySelector('[data-item="folder:ops"]');
    expect(folderRow?.getAttribute('data-description')).toContain(
      'folders.picker.ownersFolder',
    );
    // Saving unchanged keeps it; taking it off saves an empty list.
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-toggle="folder:ops"]')!
        .click(),
    );
    await act(async () => buttonByText('agents.form.buttons.save').click());
    const form = mocks.updateAgent.mock.calls.at(-1)![1];
    expect(form.get('folders')).toBe('[]');
  });

  it('sends the stamp the last save answered with', async () => {
    mocks.updateAgent.mockImplementation(() =>
      jsonResponse({ success: true, id: 'agent-1', updated_at: 'stamp-2' }),
    );
    await renderEdit({ updated_at: 'stamp-1' });
    await typeName('Once');
    await click(buttonByText('agents.form.buttons.save'));
    await typeName('Twice');
    await click(buttonByText('agents.form.buttons.save'));
    const form = mocks.updateAgent.mock.calls.at(-1)![1];
    expect(form.get('expected_updated_at')).toBe('stamp-2');
  });

  it('sends the stamp an allowlist save answered with', async () => {
    mocks.updateAgent.mockImplementation(() =>
      jsonResponse({ success: true, id: 'agent-1', updated_at: 'stamp-3' }),
    );
    await renderEdit({ updated_at: 'stamp-1' });
    const details = () =>
      mocks.detailsProps.mock.calls.at(-1)![0] as {
        onConfigChange: (
          config: Record<string, unknown>,
          updatedAt?: string,
        ) => void;
      };
    await act(async () =>
      details().onConfigChange({ api_write_allowlist: ['t:a'] }, 'stamp-2'),
    );
    await typeName('Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    const form = mocks.updateAgent.mock.calls.at(-1)![1];
    expect(form.get('expected_updated_at')).toBe('stamp-2');
  });

  it('lets Go to Tools go when the agent is saved', async () => {
    await renderEdit({});
    await click(goToTools());
    expect(
      container.querySelector('[data-testid="confirm-delete"]'),
    ).toBeNull();
  });

  // The server lists tool_details in its own order and leaves out deleted
  // tools: an untouched agent still reads as saved.
  it('reads an agent as saved when its tool details come back reordered or short', async () => {
    await renderEdit({
      tools: ['t-a', 't-b', 't-gone'],
      tool_details: [
        { id: 't-b', name: 'jira', display_name: 'Jira' },
        { id: 't-a', name: 'api_tool', display_name: 'My API' },
      ],
    });
    expect(buttonByText('actions.discard')).toBeUndefined();
    await click(goToTools());
    expect(asked()).toBe(false);
  });

  // An editor doesn't list the owner's private tools, but must still be able
  // to take one off the agent.
  it("adds a remove-only row for an attached tool the editor can't list", async () => {
    mocks.tools = [{ id: 'mine', name: 'api_tool', display_name: 'My API' }];
    await renderEdit({
      tools: ['owners'],
      tool_details: [
        { id: 'owners', name: 'jira', display_name: 'Owner Jira' },
      ],
    });
    const toolPicker = Array.from(
      container.querySelectorAll('[data-testid="picker"]'),
    ).find((picker) => picker.textContent?.includes('Owner Jira'))!;
    const groups = Array.from(toolPicker.querySelectorAll('[data-group]')).map(
      (item) => item.getAttribute('data-group'),
    );
    // No "On this agent" group: it is on the agent, so the picker's
    // Selected group holds it when it opens.
    expect(groups).toEqual(['added', 'custom']);
    expect(
      container
        .querySelector('[data-item="owners"]')
        ?.getAttribute('data-description'),
    ).toBe('agents.form.toolsPopup.attachedHint');
  });

  describe('visuals', () => {
    const visuals = {
      id: 'v',
      name: 'show_visual',
      display_name: 'Visuals',
      default: true,
      builtin: true,
    };
    const memory = { id: 'm', name: 'memory', display_name: 'Memory' };
    const row = () => container.querySelector('[data-item="v"]');
    const toggle = () =>
      click(container.querySelector<HTMLElement>('[data-toggle="v"]')!);

    it('are offered but not on, and say who gets text once ticked', async () => {
      mocks.tools = [memory, visuals];
      await renderEdit({});
      expect(row()).not.toBeNull();
      expect(container.textContent).not.toContain('agents.form.visuals');
      await toggle();
      expect(container.textContent).toContain('agents.form.visuals.elsewhere');
      await click(buttonByText('agents.form.buttons.save'));
      const form = mocks.updateAgent.mock.calls.at(-1)![1];
      expect(form.get('tools')).toBe('["v"]');
    });

    it.each([
      { agent_type: 'research' },
      { json_schema: { type: 'object', properties: {} } },
    ])('are not offered where they cannot show: %j', async (agent) => {
      mocks.tools = [memory, visuals];
      await renderEdit(agent);
      expect(row()).toBeNull();
    });

    it('stay on an agent that cannot show them, which says so and can take them off', async () => {
      mocks.tools = [memory, visuals];
      await renderEdit({
        agent_type: 'research',
        tools: ['v'],
        tool_details: [visuals],
      });
      expect(container.textContent).toContain('agents.form.visuals.notHere');
      await toggle();
      expect(container.textContent).not.toContain('agents.form.visuals');
    });

    it('stay ticked while an admin has them off, and the editor says so', async () => {
      mocks.tools = [memory];
      await renderEdit({ tools: ['v'], tool_details: [visuals] });
      expect(container.textContent).toContain('conversation.visual.off');
      expect(row()?.getAttribute('data-description')).not.toBe(
        'agents.form.toolsPopup.attachedHint',
      );
      expect(buttonByText('actions.discard')).toBeUndefined();
    });
  });

  // The sponsor confirmation asks before anything runs with an editor's
  // access, so the form keeps no attach note; who added what is on the
  // picker rows.
  it('marks who added a sponsored tool and source in the pickers, with no note', async () => {
    mocks.tools = [{ id: 'mine', name: 'api_tool', display_name: 'My API' }];
    await renderEdit({
      tools: ['mine'],
      sources: ['s1'],
      shared: true,
      resource_sponsors: [
        {
          type: 'tool',
          id: 'mine',
          user_id: 'bob',
          label: 'bob@example.com',
          active: true,
        },
        { type: 'source', id: 's1', user_id: null, label: null, active: true },
      ],
    });
    expect(
      container
        .querySelector('[data-item="mine"]')
        ?.getAttribute('data-description'),
    ).toBe('agents.form.sponsors.addedBy');
    expect(
      container
        .querySelector('[data-item="s1"]')
        ?.getAttribute('data-description'),
    ).toBe('agents.form.sponsors.addedByOther');
    expect(container.textContent).not.toContain('agents.form.sponsors.attach');
    expect(container.textContent).not.toContain('publicLinkNote');
    expect(
      container.querySelector(
        '[data-slot="alert"]:not([data-testid="origins-read-only"])',
      ),
    ).toBeNull();
  });

  // A picker row has one line: who added a tool joins it, after the line.
  it("folds who added a tool into the row's one line", async () => {
    mocks.tools = [
      {
        id: 'crm',
        name: 'api_tool',
        display_name: 'CRM',
        description: 'Calls the CRM',
      },
      {
        id: 'linear',
        name: 'mcp_tool',
        display_name: 'Linear',
        connection_id: 'c-lin',
      },
    ];
    mocks.connections = [
      {
        id: 'c-lin',
        name: 'Linear',
        account_label: 'a@x',
        icon: 'linear',
        status: 'reconnect_needed',
      },
    ];
    const sponsor = (id: string) => ({
      type: 'tool',
      id,
      user_id: 'bob',
      label: 'bob@example.com',
      active: true,
    });
    await renderEdit({
      tools: ['crm', 'linear'],
      shared: true,
      resource_sponsors: [sponsor('crm'), sponsor('linear')],
    });
    expect(
      container
        .querySelector('[data-item="crm"]')
        ?.getAttribute('data-description'),
    ).toBe('Calls the CRM · agents.form.sponsors.addedBy');
    // A row with a status badge keeps the badge above its one line.
    const linear = container.querySelector('[data-item="linear"]')!;
    expect(linear.querySelector('[data-slot="badge"]')).not.toBe(null);
    expect(linear.getAttribute('data-description')).toBe(
      'a@x · agents.form.sponsors.addedBy',
    );
  });

  // The picked prompt's mark is a hint under its picker, seen while closed.
  it('marks a sponsored prompt under its picker', async () => {
    await renderEdit({
      prompt_id: 'p1',
      prompt_name: 'Tone',
      resource_sponsors: [
        {
          type: 'prompt',
          id: 'p1',
          user_id: 'bob',
          label: 'bob@example.com',
          active: true,
        },
      ],
    });
    const hint = Array.from(container.querySelectorAll('p')).find(
      (p) => p.textContent === 'agents.form.sponsors.addedBy',
    );
    expect(hint?.className).toContain('text-muted-foreground');
    expect(hint?.className).toContain('text-xs');
  });

  // F4: one word for the state, as a warning Badge like the device pill.
  it('marks a tool whose account needs signing in with a Needs reconnecting tag', async () => {
    mocks.tools = [
      {
        id: 'linear',
        name: 'mcp_tool',
        display_name: 'Linear',
        connection_id: 'c-lin',
      },
    ];
    mocks.connections = [
      {
        id: 'c-lin',
        name: 'Linear',
        account_label: 'a@x',
        icon: 'linear',
        status: 'reconnect_needed',
      },
    ];
    await render();
    const badge = container.querySelector(
      '[data-item="linear"] [data-slot="badge"]',
    );
    expect(badge?.getAttribute('data-variant')).toBe('warning');
    expect(badge?.textContent).toBe(
      'settings.connectors.status.needsReconnecting',
    );
    expect(
      container.querySelector('[data-item="linear"] p.text-warning'),
    ).toBeNull();
  });

  it('asks before sponsoring and retries the save with the confirmation', async () => {
    mocks.updateAgent.mockImplementationOnce(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            success: false,
            code: 'sponsor_confirmation_required',
            message: 'confirm',
            resources: [
              { key: 'tool:t1', type: 'tool', id: 't1', name: 'Jira' },
            ],
            audience: {
              teams: ['Support'],
              api_key: true,
              public_link: false,
              webhook: false,
            },
          }),
          { status: 409 },
        ),
      ),
    );
    await renderEdit({});
    const name = nameInput(container);
    await type(name, 'Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    const confirm = container.querySelector<HTMLButtonElement>(
      '[data-testid="confirm-sponsor"]',
    )!;
    expect(confirm.textContent).toBe('Jira');
    // The refusal is a question, not an error.
    expect(container.querySelector('[data-variant="destructive"]')).toBeNull();
    expect(mocks.updateAgent).toHaveBeenCalledTimes(1);
    const first = mocks.updateAgent.mock.calls[0][1];
    expect(first.get('confirm_sponsor')).toBeNull();

    await click(confirm);
    expect(mocks.updateAgent).toHaveBeenCalledTimes(2);
    const retried = mocks.updateAgent.mock.calls[1][1];
    expect(JSON.parse(retried.get('confirm_sponsor') as string)).toEqual([
      'tool:t1',
    ]);
    expect(
      container.querySelector('[data-testid="confirm-sponsor"]'),
    ).toBeNull();
  });

  const rename = async (value: string) => {
    const name = nameInput(container);
    await type(name, value);
  };

  it('drops the remove-only row once the removal is saved', async () => {
    mocks.tools = [{ id: 'mine', name: 'api_tool', display_name: 'My API' }];
    await renderEdit({
      tools: ['owners'],
      tool_details: [
        { id: 'owners', name: 'jira', display_name: 'Owner Jira' },
      ],
    });
    await click(
      container.querySelector<HTMLButtonElement>('[data-toggle="owners"]')!,
    );
    // Still listed until saved, so it can be put back.
    expect(container.querySelector('[data-item="owners"]')).not.toBeNull();
    await click(buttonByText('agents.form.buttons.save'));
    expect(mocks.updateAgent).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[data-item="owners"]')).toBeNull();
  });

  const stoppedTool = {
    key: 'tool:t1',
    type: 'tool',
    id: 't1',
    name: 'Jira',
    state: 'stopped',
    reason: 'sponsor_cannot_edit_agent',
    sponsor: { user_id: 'bob', label: 'bob@example.com' },
    can_confirm: true,
  };
  const withStoppedTool = (item: Record<string, unknown> = {}) => ({
    tools: ['t1'],
    tool_details: [{ id: 't1', name: 'jira', display_name: 'Jira' }],
    resource_states: [{ ...stoppedTool, ...item }],
    sponsor_audience: {
      teams: ['Sales'],
      api_key: false,
      public_link: false,
      webhook: false,
    },
  });

  it('asks before taking over a stopped item and sends it with the next save', async () => {
    await renderEdit(withStoppedTool());
    const save = buttonByText('agents.form.buttons.save');
    expect(save.disabled).toBe(true);
    await click(buttonByText('agents.form.sponsors.takeOver'));
    // Nothing is taken over until the reader agrees in the dialog.
    expect(save.disabled).toBe(true);
    const confirm = container.querySelector<HTMLButtonElement>(
      '[data-testid="confirm-sponsor"]',
    )!;
    expect(confirm.textContent).toBe('Jira');
    await click(confirm);
    expect(container.textContent).toContain(
      'agents.form.sponsors.takeOverPending',
    );
    expect(save.disabled).toBe(false);
    await click(save);
    const sent = mocks.updateAgent.mock.calls[0][1];
    expect(JSON.parse(sent.get('confirm_sponsor') as string)).toEqual([
      'tool:t1',
    ]);
    // The saved agent is fetched again for its fresh details.
    expect(mocks.getAgent).toHaveBeenCalledTimes(2);
  });

  const openAdvanced = async () => {
    const trigger = buttonByText('agents.form.sections.advanced');
    if (trigger.getAttribute('aria-expanded') !== 'true') {
      await click(trigger);
    }
  };
  const limitInput = (
    key:
      | 'contextLimitTokens'
      | 'historyLimitTokens'
      | 'toolRoundsCount'
      | 'turnDeadlineSeconds'
      | 'searchCallsCount',
  ) =>
    container.querySelector<HTMLInputElement>(
      `input[aria-label="agents.form.advanced.${key}"]`,
    )!;
  // A row's Switch, found through its label's `for`.
  const limitSwitch = (
    key:
      | 'contextLimit'
      | 'historyLimit'
      | 'toolRounds'
      | 'turnDeadline'
      | 'searchCalls',
  ) => {
    const label = Array.from(container.querySelectorAll('label')).find(
      (el) => el.textContent === `agents.form.advanced.${key}`,
    )!;
    return document.getElementById(label.htmlFor) as HTMLButtonElement;
  };
  const sentConfig = () =>
    JSON.parse(mocks.updateAgent.mock.calls[0][1].get('config') as string);
  const withModel = (contextWindow: number) => {
    mocks.models = [
      { id: 'm1', display_name: 'Model One', context_window: contextWindow },
    ];
    return { models: ['m1'], default_model_id: 'm1' };
  };

  // An agent imported or moved from a team may still ask its Admins, which
  // Personal hides and the server refuses there: the save asks its owner.
  it('saves a Personal agent’s tool approvals as asking its owner', async () => {
    await renderEdit({
      allowed_actions: ['edit', 'view', 'edit_policy'],
      workspace: { kind: 'personal' },
      config: {
        unattended_approvals: {
          mode: 'ask',
          ask: { mode: 'roles', role: 'admin', people: [] },
          wait: '1d',
        },
      },
    });
    await typeName('Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    expect(sentConfig().unattended_approvals).toEqual({
      mode: 'ask',
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '1d',
    });
  });

  it('hands the allowlist the tool approvals the save stored, not the ones it was opened with', async () => {
    await renderEdit({
      allowed_actions: ['edit', 'view', 'edit_policy'],
      workspace: { kind: 'personal' },
      config: {
        unattended_approvals: {
          mode: 'ask',
          ask: { mode: 'roles', role: 'admin', people: [] },
          wait: '1d',
        },
      },
    });
    await typeName('Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    const details = mocks.detailsProps.mock.calls.at(-1)![0] as {
      getSavedConfig: () => Record<string, unknown> | undefined;
    };
    expect(details.getSavedConfig()).toEqual(sentConfig());
    expect(details.getSavedConfig()?.unattended_approvals).toEqual({
      mode: 'ask',
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '1d',
    });
  });

  it("switches the context limit on and saves it in the agent's config", async () => {
    await renderEdit({
      allowed_actions: ['edit', 'view', 'edit_policy'],
      config: { api_write_allowlist: ['t:a'] },
      ...withModel(1_000_000),
    });
    await openAdvanced();
    expect(limitSwitch('contextLimit').getAttribute('aria-checked')).toBe(
      'false',
    );
    expect(limitInput('contextLimitTokens').disabled).toBe(true);
    await click(limitSwitch('contextLimit'));
    // Switched on, it starts from a value the model's window allows.
    expect(limitInput('contextLimitTokens').value).toBe('100000');
    await type(limitInput('contextLimitTokens'), '32000');
    await click(buttonByText('agents.form.buttons.save'));
    // The rest of the config rides along: a config save replaces it whole.
    expect(sentConfig()).toMatchObject({
      api_write_allowlist: ['t:a'],
      context_window_limit: 32000,
    });
  });

  it("notes a context limit past the model's window, and saves off as null", async () => {
    await renderEdit({
      allowed_actions: ['edit', 'view', 'edit_policy'],
      config: { context_window_limit: 32000 },
      ...withModel(128_000),
    });
    await openAdvanced();
    const input = limitInput('contextLimitTokens');
    expect(input.value).toBe('32000');
    const save = buttonByText('agents.form.buttons.save');
    // Past the window is a note, not an error: the limit just has no effect.
    await type(input, '200000');
    expect(save.disabled).toBe(false);
    expect(input.getAttribute('aria-invalid')).toBeNull();
    expect(container.textContent).toContain(
      'agents.form.advanced.contextLimitAboveWindow',
    );
    // Below the server's floor is an error.
    await type(input, '12000');
    expect(save.disabled).toBe(true);
    expect(input.getAttribute('aria-invalid')).toBe('true');
    expect(container.textContent).toContain('agents.form.advanced.limitRange');
    // Emptied while on is not a value either.
    await type(input, '');
    expect(save.disabled).toBe(true);
    await click(limitSwitch('contextLimit'));
    expect(save.disabled).toBe(false);
    await click(save);
    expect(sentConfig().context_window_limit).toBeNull();
  });

  it("does not block saving a stored limit past the model's window", async () => {
    // Without edit_policy the limit can't be changed, so it must not hold
    // back an unrelated save.
    await renderEdit({
      config: { context_window_limit: 200_000, history_token_limit: 150_000 },
      ...withModel(128_000),
    });
    await openAdvanced();
    expect(container.textContent).toContain(
      'agents.form.advanced.contextLimitAboveWindow',
    );
    expect(container.textContent).toContain(
      'agents.form.advanced.historyLimitAboveWindow',
    );
    const name = nameInput(container);
    await type(name, 'Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    expect(sentConfig()).toMatchObject({
      context_window_limit: 200_000,
      history_token_limit: 150_000,
    });
  });

  it('keeps the history limit below the context limit', async () => {
    await renderEdit({
      allowed_actions: ['edit', 'view', 'edit_policy'],
      config: { context_window_limit: 32000 },
      ...withModel(128_000),
    });
    await openAdvanced();
    await click(limitSwitch('historyLimit'));
    const input = limitInput('historyLimitTokens');
    expect(input.value).toBe('8000');
    const save = buttonByText('agents.form.buttons.save');
    await type(input, '32000');
    expect(save.disabled).toBe(true);
    expect(container.textContent).toContain(
      'agents.form.advanced.historyLimitBelowContext',
    );
    await type(input, '16000');
    await click(save);
    expect(sentConfig()).toMatchObject({
      context_window_limit: 32000,
      history_token_limit: 16000,
    });
  });

  it('shows the limits read-only without edit_policy', async () => {
    await renderEdit({
      config: { context_window_limit: 32000, history_token_limit: 8000 },
    });
    await openAdvanced();
    expect(limitInput('contextLimitTokens').disabled).toBe(true);
    expect(limitInput('historyLimitTokens').disabled).toBe(true);
    expect(limitSwitch('contextLimit').disabled).toBe(true);
    expect(limitSwitch('historyLimit').disabled).toBe(true);
  });

  it("switches the per-turn limits on at the instance's values and saves them", async () => {
    mockState.preference.turnLimitDefaults = {
      max_tool_rounds: 40,
      turn_deadline_seconds: 0,
      max_search_calls: 5,
    };
    try {
      await renderEdit({
        allowed_actions: ['edit', 'view', 'edit_policy'],
        config: { api_write_allowlist: ['t:a'] },
      });
      await openAdvanced();
      // Off keeps the instance's setting, and says so.
      for (const key of [
        'toolRoundsCount',
        'turnDeadlineSeconds',
        'searchCallsCount',
      ] as const) {
        expect(limitInput(key).disabled).toBe(true);
        expect(limitInput(key).placeholder).toBe(
          'agents.form.placeholders.instanceDefault',
        );
      }
      await click(limitSwitch('toolRounds'));
      await click(limitSwitch('turnDeadline'));
      await click(limitSwitch('searchCalls'));
      expect(limitInput('toolRoundsCount').value).toBe('40');
      // The instance sets no deadline: on, the field shows 0, "none".
      expect(limitInput('turnDeadlineSeconds').value).toBe('0');
      expect(limitInput('searchCallsCount').value).toBe('5');
      await type(limitInput('toolRoundsCount'), '10');
      await type(limitInput('turnDeadlineSeconds'), '120');
      await click(buttonByText('agents.form.buttons.save'));
      expect(sentConfig()).toMatchObject({
        api_write_allowlist: ['t:a'],
        max_tool_rounds: 10,
        turn_deadline_seconds: 120,
        max_search_calls: 5,
      });
    } finally {
      mockState.preference.turnLimitDefaults = null;
    }
  });

  it('switches a per-turn limit on at the shipped default before the config loads', async () => {
    await renderEdit({ allowed_actions: ['edit', 'view', 'edit_policy'] });
    await openAdvanced();
    await click(limitSwitch('toolRounds'));
    expect(limitInput('toolRoundsCount').value).toBe('25');
  });

  it('refuses a per-turn limit out of range, and saves off as null', async () => {
    await renderEdit({
      allowed_actions: ['edit', 'view', 'edit_policy'],
      config: { max_search_calls: 10, max_tool_rounds: 30 },
    });
    await openAdvanced();
    const input = limitInput('searchCallsCount');
    expect(input.value).toBe('10');
    expect(limitSwitch('searchCalls').getAttribute('aria-checked')).toBe(
      'true',
    );
    const save = buttonByText('agents.form.buttons.save');
    await type(input, '1500');
    expect(save.disabled).toBe(true);
    expect(input.getAttribute('aria-invalid')).toBe('true');
    expect(container.textContent).toContain(
      'agents.form.advanced.searchCallsRange',
    );
    // 0 is no limit, a valid value.
    await type(input, '0');
    expect(save.disabled).toBe(false);
    await type(limitInput('toolRoundsCount'), '0');
    expect(save.disabled).toBe(true);
    expect(container.textContent).toContain(
      'agents.form.advanced.toolRoundsRange',
    );
    await click(limitSwitch('toolRounds'));
    expect(save.disabled).toBe(false);
    await click(save);
    expect(sentConfig()).toMatchObject({
      max_search_calls: 0,
      max_tool_rounds: null,
    });
  });

  it('shows the per-turn limits read-only without edit_policy', async () => {
    await renderEdit({ config: { turn_deadline_seconds: 60 } });
    await openAdvanced();
    expect(limitInput('turnDeadlineSeconds').value).toBe('60');
    expect(limitInput('turnDeadlineSeconds').disabled).toBe(true);
    expect(limitSwitch('turnDeadline').disabled).toBe(true);
  });

  // A research agent runs its own steps and timeout, so the per-turn limits
  // don't reach it: the form hides them, and a stored value out of range
  // neither keeps Publish off nor goes back to the server.
  it('hides the per-turn limits on a research agent and publishes past a bad stored value', async () => {
    await renderEdit({
      status: 'draft',
      agent_type: 'research',
      allowed_actions: ['edit', 'view', 'edit_policy', 'publish'],
      config: { max_tool_rounds: 0, max_search_calls: 5 },
    });
    await openAdvanced();
    const labels = Array.from(container.querySelectorAll('label')).map(
      (el) => el.textContent,
    );
    for (const key of ['toolRounds', 'turnDeadline', 'searchCalls']) {
      expect(labels).not.toContain(`agents.form.advanced.${key}`);
    }
    expect(labels).toContain('agents.form.advanced.contextLimit');
    const publish = buttonByText('agents.form.buttons.publish');
    expect(publish.disabled).toBe(false);
    await click(publish);
    expect(sentConfig()).toMatchObject({
      max_tool_rounds: null,
      max_search_calls: 5,
    });
  });

  // The form keeps what the save stored, so a switch to Classic after it
  // shows the hidden bad value unset, as a reload would.
  it('keeps a hidden bad limit unset after the save that cleared it', async () => {
    await renderEdit({
      status: 'draft',
      agent_type: 'research',
      allowed_actions: ['edit', 'view', 'edit_policy', 'publish'],
      config: { max_tool_rounds: 0, max_search_calls: 5 },
    });
    await click(buttonByText('agents.form.buttons.publish'));
    expect(sentConfig()).toMatchObject({ max_tool_rounds: null });
    const typeTrigger = Array.from(
      container.querySelectorAll<HTMLButtonElement>('button[role="combobox"]'),
    ).find(
      (b) => b.labels?.[0]?.textContent === 'agents.form.sections.agentType',
    )!;
    await act(async () => {
      typeTrigger.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const classic = Array.from(
      document.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((o) => o.textContent === 'agents.form.agentTypes.classic')!;
    await click(classic);
    await openAdvanced();
    expect(limitSwitch('toolRounds').getAttribute('aria-checked')).toBe(
      'false',
    );
    expect(limitInput('toolRoundsCount').getAttribute('aria-invalid')).not.toBe(
      'true',
    );
    expect(buttonByText('agents.form.buttons.save').disabled).toBe(false);
  });

  describe('search model', () => {
    const POLICY = { allowed_actions: ['edit', 'view', 'edit_policy'] };
    const row = () => {
      const label = Array.from(container.querySelectorAll('label')).find(
        (el) => el.textContent === 'agents.form.advanced.searchModel',
      );
      return label
        ? (document.getElementById(label.htmlFor) as HTMLButtonElement)
        : null;
    };
    /** Open the row's list: its options' names. */
    const options = async () => {
      await act(async () => {
        row()!.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
        );
      });
      return Array.from(
        document.querySelectorAll<HTMLElement>('[role="option"]'),
      );
    };
    const pick = async (name: string) =>
      click((await options()).find((o) => o.textContent === name)!);
    const save = () => buttonByText('agents.form.buttons.save');
    const OFF = 'agents.form.advanced.searchModelOff';

    beforeEach(() => {
      mocks.models = [
        { id: 'main', display_name: 'Main' },
        { id: 'fast', display_name: 'Fast' },
      ];
      mocks.hiddenModels = [
        { id: 'old', display_name: 'Old', hidden: true },
        { id: 'older', display_name: 'Older', hidden: true },
      ];
    });

    it('is off until picked, and saves beside the rest of the config', async () => {
      await renderEdit({ ...POLICY, config: { api_write_allowlist: ['t:a'] } });
      await openAdvanced();
      expect(row()!.textContent).toBe(OFF);
      expect((await options()).map((o) => o.textContent)).toEqual([
        OFF,
        'Main',
        'Fast',
      ]);
      await click(
        Array.from(
          document.querySelectorAll<HTMLElement>('[role="option"]'),
        ).find((o) => o.textContent === 'Fast')!,
      );
      expect(row()!.textContent).toBe('Fast');
      await click(save());
      expect(sentConfig()).toMatchObject({
        api_write_allowlist: ['t:a'],
        search_model: 'fast',
      });
    });

    it('keeps the saved one through a save of something else', async () => {
      await renderEdit({ ...POLICY, config: { search_model: 'fast' } });
      await openAdvanced();
      expect(row()!.textContent).toBe('Fast');
      await typeName('Renamed');
      await click(save());
      expect(sentConfig()).toMatchObject({ search_model: 'fast' });
    });

    it('leaves nothing to save once it is off again', async () => {
      await renderEdit({ ...POLICY, config: {} });
      await openAdvanced();
      const discard = () => buttonByText('actions.discard');
      await pick('Fast');
      expect(discard()).toBeDefined();
      await pick(OFF);
      expect(discard()).toBeUndefined();
    });

    it('lists a hidden model only where it is the saved one', async () => {
      await renderEdit({ ...POLICY, config: { search_model: 'old' } });
      await openAdvanced();
      expect(row()!.textContent).toBe('Old');
      await pick('Fast');
      // Still there to go back to, until the change is saved.
      const names = (await options()).map((o) => o.textContent);
      expect(names).toContain('Old');
      expect(names).not.toContain('Older');
    });

    it('shows a saved model that is gone as unavailable, and clears it', async () => {
      await renderEdit({ ...POLICY, config: { search_model: 'gone' } });
      await openAdvanced();
      expect(row()!.textContent).toBe(
        'agents.form.modelsPopup.unavailableLabel',
      );
      await pick(OFF);
      expect(row()!.textContent).toBe(OFF);
      await click(save());
      expect(sentConfig()).toMatchObject({ search_model: null });
    });

    it("does not call the owner's custom model unavailable to an editor", async () => {
      const id = '7b0c7f0e-7a55-4c1e-9d7f-0a4c3f1d2e3b';
      mocks.models = [
        ...mocks.models,
        { id: 'own', display_name: 'My own', source: 'user' },
      ];
      await renderEdit({
        ...POLICY,
        access: 'editor',
        ownership: 'team',
        config: { search_model: id },
      });
      await openAdvanced();
      expect(row()!.textContent).toBe('agents.form.refusedModels.unlisted');
      // The editor's own custom models aren't the owner's to run.
      expect((await options()).map((o) => o.textContent)).toEqual([
        OFF,
        'Main',
        'Fast',
      ]);
    });

    it('takes a refused search model off with the refused models', async () => {
      await renderEdit({ ...POLICY, config: { search_model: 'fast' } });
      await typeName('Renamed');
      mocks.updateAgent.mockImplementationOnce(() =>
        jsonResponse(
          { error: 'custom_model_personal_only', models: ['fast'] },
          false,
        ),
      );
      await click(save());
      await click(buttonByText('agents.form.refusedModels.remove'));
      await openAdvanced();
      expect(row()!.textContent).toBe(OFF);
    });

    it('is read-only without edit_policy', async () => {
      await renderEdit({
        allowed_actions: ['edit', 'view'],
        config: { search_model: 'fast' },
      });
      await openAdvanced();
      expect(row()!.textContent).toBe('Fast');
      expect(row()!.disabled).toBe(true);
    });

    it('is left out for a research agent, which keeps what it stored', async () => {
      await renderEdit({
        ...POLICY,
        agent_type: 'research',
        config: { search_model: 'fast' },
      });
      await openAdvanced();
      expect(row()).toBeNull();
      await typeName('Renamed');
      await click(save());
      expect(sentConfig()).toMatchObject({ search_model: 'fast' });
    });
  });

  it('edits the starters and saves them cleaned', async () => {
    await renderEdit({ starters: ['Run due diligence on a new vendor'] });
    const fields = () =>
      Array.from(
        container.querySelectorAll<HTMLInputElement>('input[maxlength="200"]'),
      );
    // The saved starter, and a link for another (they are optional).
    expect(fields().map((f) => f.value)).toEqual([
      'Run due diligence on a new vendor',
    ]);
    await click(buttonByText('agents.form.starters.add'));
    await click(buttonByText('agents.form.starters.add'));
    const save = buttonByText('agents.form.buttons.save');
    await type(fields()[2], '  Which DPAs?  ');
    await click(save);
    const sent = mocks.updateAgent.mock.calls[0][1];
    expect(JSON.parse(sent.get('starters') as string)).toEqual([
      'Run due diligence on a new vendor',
      'Which DPAs?',
    ]);
  });

  it('shows no starter fields until one is added', async () => {
    await renderEdit({ starters: [] });
    expect(container.querySelectorAll('input[maxlength="200"]')).toHaveLength(
      0,
    );
    expect(buttonByText('agents.form.starters.add')).toBeTruthy();
  });

  it('places Starters between Model and Advanced', async () => {
    await renderEdit({ starters: [] });
    const text = container.textContent ?? '';
    const at = (key: string) => text.indexOf(key);
    expect(at('agents.form.sections.model')).toBeLessThan(
      at('agents.form.sections.starters'),
    );
    expect(at('agents.form.sections.starters')).toBeLessThan(
      at('agents.form.sections.advanced'),
    );
  });

  it('removes a stopped item from the agent', async () => {
    await renderEdit(withStoppedTool({ reason: 'deleted', sponsor: null }));
    expect(container.textContent).toContain(
      'agents.form.resourceStates.reason.deleted',
    );
    await click(buttonByText('agents.form.resourceStates.remove'));
    // Off the form, so off the notice too.
    expect(container.textContent).not.toContain(
      'agents.form.resourceStates.reason.deleted',
    );
    await click(buttonByText('agents.form.buttons.save'));
    const sent = mocks.updateAgent.mock.calls[0][1];
    expect(JSON.parse(sent.get('tools') as string)).toEqual([]);
  });

  it('reconnects the account of a stopped tool in place', async () => {
    mocks.reconnect.mockClear();
    await renderEdit(
      withStoppedTool({
        reason: 'connection_needs_reconnect',
        sponsor: null,
        can_confirm: false,
        can_reconnect: true,
        connection: { id: 'c1', connector_key: 'telegram', name: 'Telegram' },
      }),
    );
    await click(buttonByText('settings.connectors.status.reconnect'));
    expect(mocks.reconnect).toHaveBeenCalledWith(
      { id: 'c1', connector_key: 'telegram' },
      undefined,
    );
  });

  it('explains an outdated confirmation and reloads the sponsors', async () => {
    mocks.updateAgent.mockImplementationOnce(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            success: false,
            code: 'sponsor_confirmation_unexpected',
            message: 'raw english',
            unexpected: ['tool:t1'],
          }),
          { status: 400 },
        ),
      ),
    );
    await renderEdit({});
    await rename('Renamed');
    await click(buttonByText('agents.form.buttons.save'));
    expect(container.textContent).toContain(
      'agents.form.sponsors.confirmationOutdated',
    );
    expect(container.textContent).not.toContain('raw english');
    expect(mocks.getAgent).toHaveBeenCalledTimes(2);
  });

  it('labels every picker with a floating label', async () => {
    await render();
    const labels = Array.from(
      container.querySelectorAll('[data-slot="form-field-label"]'),
    ).map((l) => l.textContent);
    expect(labels).toEqual(
      expect.arrayContaining([
        'agents.form.labels.name',
        'agents.form.labels.description',
        'agents.form.labels.sources',
        'agents.form.sections.tools',
        'agents.form.sections.agentType',
        'agents.form.sections.models',
      ]),
    );
  });

  it('gives each picker trigger the combobox role', async () => {
    await render();
    const triggers = Array.from(
      container.querySelectorAll('[data-testid="picker"] > button'),
    );
    expect(triggers).toHaveLength(3);
    triggers.forEach((trigger) =>
      expect(trigger.getAttribute('role')).toBe('combobox'),
    );
  });

  it('puts Sources beside Tools in a two-up field grid', async () => {
    await render();
    const [sources, tools] = Array.from(
      container.querySelectorAll('[data-testid="picker"] > button'),
    );
    const grid = sources.closest('.grid')!;
    expect(grid.className).toContain('sm:grid-cols-2');
    expect(grid.contains(tools)).toBe(true);
  });

  it('titles the new-agent page and puts its actions in the agent toolbar', async () => {
    await render();
    expect(container.querySelector('h1')?.textContent).toBe('agents.newAgent');
    const toolbar = container.querySelector('[data-slot="action-bar"]')!;
    expect(toolbar.textContent).toContain('agents.form.byline.new');
    expect(toolbar.contains(buttonByText('agents.form.buttons.publish'))).toBe(
      true,
    );
  });

  // Before publishing, Preview can only say "Publish to preview", so it is a
  // ⋯ item beside the title rather than a toolbar button.
  it('drops the New agent title once the agent is saved', async () => {
    await render();
    mocks.createAgent.mockImplementationOnce(() =>
      jsonResponse({ id: 'agent-1' }),
    );
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    expect(container.querySelector('h1')?.textContent).not.toBe(
      'agents.newAgent',
    );
  });

  // The preview talks to the saved agent; Redux must hold that snapshot, not
  // the unsaved form, or the preview picks up an unsaved model.
  it('keeps the preview on the saved agent while editing a published one', async () => {
    mocks.getAgent.mockImplementationOnce(() =>
      jsonResponse({
        id: 'agent-1',
        name: 'Saved name',
        description: 'Saved description',
        status: 'published',
        agent_type: 'classic',
        prompt_id: 'default',
      }),
    );
    await mountForm(root, 'edit');
    const name = nameInput(container);
    await type(name, 'Unsaved name');

    const pushed = mocks.dispatch.mock.calls
      .map(([action]) => action)
      .filter((a) => a?.type === 'preference/setSelectedAgent' && a.payload);
    expect(pushed.length).toBeGreaterThan(0);
    for (const action of pushed) {
      expect(action.payload.name).toBe('Saved name');
    }
  });

  it('offers Save Draft and Preview first in the toolbar menu', async () => {
    await render();
    const toolbar = container.querySelector('[data-slot="action-bar"]')!;
    // The row keeps Discard, the wand and the main button.
    expect(
      Array.from(toolbar.querySelectorAll('button')).some(
        (b) =>
          b.textContent?.includes('agents.form.sections.preview') ||
          b.textContent?.includes('agents.form.buttons.saveDraft'),
      ),
    ).toBe(false);
    const menu = container.querySelector<HTMLButtonElement>(
      'button[aria-label="agents.form.buttons.moreActions"]',
    )!;
    expect(menu.getAttribute('data-size')).toBe('icon');
    // Last in the toolbar row, after the page's buttons.
    expect(menu.closest('[data-slot="action-bar"]')).toBe(toolbar);
    expect(menu.parentElement!.lastElementChild).toBe(menu);
    const items = await openToolbarMenu(container);
    expect(items.map((item) => item.textContent).slice(0, 2)).toEqual([
      'agents.form.buttons.saveDraft',
      'agents.form.sections.preview',
    ]);
    const preview = items[1];
    expect(items[0].querySelector('.lucide-save')).not.toBeNull();
    expect(preview.querySelector('.lucide-eye')).not.toBeNull();
    await click(preview);
    const sheet = document.querySelector('[data-slot="sheet-content"]')!;
    expect(sheet.textContent).toContain('agents.form.preview.publishTitle');
  });

  // By the toolbar's width, as its row stacks: also with the drawer docked.
  it('keeps the main button at its natural width', async () => {
    await render();
    const publish = buttonByText('agents.form.buttons.publish')!;
    expect(publish.className).not.toContain('flex-1');
    expect(publish.className).not.toContain('@2xl:flex-none');
    expect(publish.className).not.toContain('sm:flex-none');
  });

  // The sidebar (and the agent card's menu) already switch between an
  // agent's pages, so the pages carry no pill row.
  it('has no destination pills', async () => {
    await render();
    expect(container.querySelector('[data-testid="section-pills"]')).toBeNull();
  });

  it('renders the Advanced header as a section-toggle', async () => {
    await render();
    const toggle = buttonByText('agents.form.sections.advanced');
    expect(toggle.getAttribute('data-variant')).toBe('section-toggle');
    expect(toggle.getAttribute('data-size')).toBe('sm');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    const chevron = toggle.firstElementChild!;
    expect(chevron.matches('svg.lucide-chevron-right')).toBe(true);
    expect(chevron.getAttribute('class')).not.toContain('rotate-90');
    expect(toggle.querySelectorAll('svg')).toHaveLength(1);
    expect(toggle.querySelector('h2')).toBeNull();
    expect(toggle.parentElement!.tagName).toBe('H2');
    const panel = toggle.closest('[data-slot="card"]')!;
    expect(panel.className).toContain(
      'has-[[data-variant=section-toggle]:focus-visible]:ring-3',
    );

    await click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(chevron.getAttribute('class')).toContain('rotate-90');
  });

  it('renders the description as a default-size ui Textarea at its own height', async () => {
    await render();
    const description = container.querySelector(
      'textarea[placeholder="agents.form.placeholders.describeAgent"]',
    )!;
    expect(description.getAttribute('data-slot')).toBe('textarea');
    expect(description.getAttribute('data-size')).toBe('default');
    expect(description.className).toContain('h-32');
    expect(description.className).toContain('sm:h-24');
  });

  it('renders the pickers as square comboboxes, muted while empty', async () => {
    await render();
    const triggers = Array.from(
      container.querySelectorAll('[data-testid="picker"] > button'),
    );
    // Sources, tools, models.
    expect(triggers).toHaveLength(3);
    for (const trigger of triggers) {
      expect(trigger.getAttribute('data-variant')).toBe('combobox');
      expect(trigger.getAttribute('data-size')).toBe('field');
      expect(trigger.getAttribute('data-shape')).toBe('default');
      expect(trigger.className).toContain('rounded-md');
      expect(trigger.hasAttribute('data-placeholder')).toBe(true);
      expect(trigger.querySelector('span.truncate')).not.toBeNull();
    }
  });

  it("gives the tool and knowledge pickers the chat pickers' chrome", async () => {
    await render();
    const [sources, tools] = Array.from(
      container.querySelectorAll<HTMLElement>('[data-testid="picker"]'),
    );
    expect(sources.dataset.title).toBe('conversation.sources.knowledge');
    expect(sources.dataset.search).toBe(
      'agents.form.sourcePopup.searchPlaceholder',
    );
    // The sources on the agent come first too.
    expect(sources.dataset.selectedFirst).toBe('true');
    expect(tools.dataset.title).toBe('settings.tools.label');
    expect(tools.dataset.search).toBe('settings.tools.searchPlaceholder');
    expect(tools.dataset.selectedFirst).toBe('true');
    // The Go to Tools footer every picker has.
    const footer = tools.querySelector('[data-testid="picker-footer"]')!;
    expect(footer.querySelector('a')?.getAttribute('href')).toBe(
      '/settings/tools',
    );
    expect(footer.textContent).toContain('settings.tools.manageTools');
    expect(footer.textContent).toContain('settings.tools.addTool');
  });

  it('filters the tools picker by kind past ten tools', async () => {
    mocks.tools = [
      ...Array.from({ length: 10 }, (_, i) => ({
        id: `api-${i}`,
        name: 'api_tool',
        display_name: `API ${i}`,
      })),
      { id: 'notes', name: 'notes', display_name: 'Notes' },
    ];
    await render();
    const tools = container.querySelectorAll('[data-testid="picker"]')[1];
    const kinds = Array.from(
      tools.querySelectorAll<HTMLButtonElement>(
        '[data-testid="picker-filters"] [data-slot="toggle-group-item"]',
      ),
    );
    expect(kinds.map((kind) => kind.firstChild?.textContent)).toEqual([
      'settings.tools.filters.all',
      'settings.tools.groupAdded',
      'agents.form.toolsPopup.groupCustom',
    ]);
    await click(kinds[1]);
    expect(
      Array.from(tools.querySelectorAll('[data-item]')).map((item) =>
        item.getAttribute('data-item'),
      ),
    ).toEqual(['notes']);
  });

  it('draws no tool kind track for a short list', async () => {
    mocks.tools = [
      { id: 'custom', name: 'api_tool', display_name: 'My API' },
      { id: 'notes', name: 'notes', display_name: 'Notes' },
    ];
    await render();
    const tools = container.querySelectorAll('[data-testid="picker"]')[1];
    expect(
      tools.querySelector('[data-testid="picker-filters"]')?.childElementCount,
    ).toBe(0);
  });

  it("says what each builder picker didn't find, with no lone heading", async () => {
    await render();
    const [sources, tools] = Array.from(
      container.querySelectorAll<HTMLElement>('[data-testid="picker"]'),
    );
    expect(sources.dataset.empty).toBe('settings.sources.noKnowledgeFound');
    // Knowledge is always grouped Yours / Shared with team.
    expect(sources.dataset.loneGroupHeading).toBe('false');
    expect(tools.dataset.empty).toBe('settings.tools.noToolsFound');
    expect(tools.dataset.loneGroupHeading).toBe('false');
  });

  it('adds a tool from the picker and puts it on the agent', async () => {
    mocks.tools = [{ id: 'mine', name: 'api_tool', display_name: 'My API' }];
    await render();
    const tools = container.querySelectorAll('[data-testid="picker"]')[1];
    const add = Array.from(
      tools.querySelectorAll<HTMLButtonElement>(
        '[data-testid="picker-footer"] button',
      ),
    ).find((b) => b.textContent === 'settings.tools.addTool')!;
    await click(add);
    expect(mocks.addToolProps?.modalState).toBe('ACTIVE');
    const calls = mocks.toolsCalls.length;
    mocks.tools = [
      { id: 'mine', name: 'api_tool', display_name: 'My API' },
      { id: 'fresh', name: 'notes', display_name: 'Fresh notes' },
    ];
    await act(async () => mocks.addToolProps!.onToolsCreated(['fresh']));
    expect(mocks.toolsCalls.length).toBeGreaterThan(calls);
    const trigger = container.querySelectorAll(
      '[data-testid="picker"] > button',
    )[1];
    expect(trigger.textContent).toBe('Fresh notes');
  });

  it('suppresses an Online device badge once the picker opens', async () => {
    await render();
    expect(container.querySelector('[data-slot="badge"]')).toBeNull();
    const tools = Array.from(
      container.querySelectorAll('[data-testid="picker"]'),
    ).find(
      (picker) => picker.getAttribute('data-title') === 'settings.tools.label',
    )!;
    await click(
      tools.querySelector<HTMLButtonElement>('[data-testid="picker-open"]')!,
    );
    const badge = container.querySelector('[data-slot="badge"]');
    expect(badge).toBeNull();
    expect(container.textContent).not.toContain('settings.devices.online');
  });

  it('renders Publish as a pill button', async () => {
    await render();
    // A4: one purple button per page; every header button is field pill.
    const publish = buttonByText('agents.form.buttons.publish');
    expect(publish.getAttribute('data-variant')).toBe('default');
    expect(publish.getAttribute('data-size')).toBe('field');
    expect(publish.getAttribute('data-shape')).toBe('pill');
    expect(publish.disabled).toBe(true);
  });

  // Item 42: the header's Cancel (shown once the form is dirty) is ghost.
  it('renders the header Discard as a ghost pill once the form changes', async () => {
    await render();
    const name = nameInput(container);
    await type(name, 'Support bot');
    const cancel = buttonByText('actions.discard');
    expect(cancel.getAttribute('data-variant')).toBe('ghost-destructive');
    expect(cancel.getAttribute('data-size')).toBe('field');
    expect(cancel.getAttribute('data-shape')).toBe('pill');
  });

  it('shows a failed save as a destructive alert with an icon', async () => {
    await render();
    await pickMenuItem(container, 'agents.form.buttons.saveDraft');
    const alert = container.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain('Name is taken');
    // ui/alert's destructive variant.
    expect(alert.className).toContain('border-destructive/50');
    expect(alert.className).toContain('bg-destructive/10');
    expect(alert.querySelector('svg.lucide-circle-alert')).not.toBeNull();
    // The notice sits above the form panel, not in the header's button row.
    const publish = buttonByText('agents.form.buttons.publish');
    expect(publish.parentElement?.contains(alert)).toBe(false);
  });

  it('marks JSON schema validity with token colours and lucide icons', async () => {
    await render();
    await click(buttonByText('agents.form.sections.advanced'));
    const schema = Array.from(container.querySelectorAll('textarea')).find(
      (el) => el.className.includes('font-mono'),
    )!;
    expect(schema.getAttribute('data-slot')).toBe('textarea');
    expect(schema.getAttribute('data-size')).toBe('default');

    await type(schema, '{ not json');
    const invalid = container.querySelector('[data-status-level="danger"]');
    expect(invalid?.textContent).toBe('agents.form.advanced.invalidJson');
    expect(invalid?.querySelector('svg.lucide-circle-alert')).not.toBeNull();
    await type(schema, '{}');
    const valid = container.querySelector('[data-status-level="success"]');
    expect(valid?.textContent).toBe('agents.form.advanced.validJson');
    expect(valid?.querySelector('svg.lucide-circle-check')).not.toBeNull();
  });

  // Card surfaces: the form is a place, so each section is a subtle panel
  // straight on the page, with no muted panel around the form.
  it('draws each form section as a subtle panel on the page', async () => {
    await render();
    const titles = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="section-header"]'),
    );
    expect(titles.length).toBeGreaterThan(0);
    for (const title of titles) {
      const panel = title.closest<HTMLElement>('[data-slot="card"]')!;
      expect(panel.dataset.variant).toBe(
        title.closest('[data-tone="destructive"]')
          ? panel.dataset.variant
          : 'subtle',
      );
    }
    const advanced = buttonByText('agents.form.sections.advanced');
    const panel = advanced.closest<HTMLElement>('[data-slot="card"]')!;
    expect(panel.dataset.variant).toBe('subtle');
    expect(panel.dataset.padding).toBe('lg');
    expect(container.querySelector('.bg-muted.rounded-2xl')).toBeNull();
  });

  it('notches floating labels on the page background', async () => {
    await render();
    const labels = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="form-field-label"]'),
    );
    expect(labels.length).toBeGreaterThan(0);
    for (const label of labels) {
      expect(label.className).toContain('bg-background');
    }
  });
});

describe('NewAgent gating by role', () => {
  let container: HTMLDivElement;
  let root: Root;

  const OWNER = [
    'delete',
    'edit',
    'edit_policy',
    'export',
    'manage_access_details',
    'manage_schedules',
    'manage_settings',
    'move_folder',
    'pin',
    'publish',
    'share',
    'use',
    'view',
    'view_logs',
  ];
  const EDITOR = [
    'edit',
    'edit_policy',
    'export',
    'manage_access_details',
    'manage_schedules',
    'pin',
    'publish',
    'use',
    'view',
    'view_logs',
  ];

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    mocks.dispatch.mockClear();
    mocks.getAgent.mockReset();
    mocks.getAgent.mockImplementation(() => jsonResponse({}));
    mocks.deleteAgent.mockReset();
    mocks.deleteAgent.mockImplementation(() => jsonResponse({}));
    mocks.guardrailsProps.mockClear();
  });

  const renderEdit = async (access: 'owner' | 'editor', allowed: string[]) => {
    mocks.getAgent.mockImplementation(() =>
      jsonResponse({
        id: 'agent-1',
        name: 'Deal Desk',
        description: 'Researches deals',
        status: 'published',
        agent_type: 'classic',
        prompt_id: 'default',
        ownership: access === 'owner' ? 'user' : 'team',
        team_access: access === 'owner' ? null : access,
        access,
        allowed_actions: allowed,
      }),
    );
    await mountForm(root, 'edit');
  };

  const buttonByText = (text: string) =>
    Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes(text),
    );

  const menuLabels = async () =>
    (await openToolbarMenu(container)).map((item) => item.textContent);

  const lastGuardrailsDisabled = () =>
    mocks.guardrailsProps.mock.calls.at(-1)?.[0].disabled;

  it('gives the owner Access details, Share and Delete', async () => {
    await renderEdit('owner', OWNER);
    expect(await menuLabels()).toEqual([
      'agents.form.sections.preview',
      'agents.form.buttons.accessDetails',
      'agents.shareWithTeam',
      'agents.form.buttons.delete',
    ]);
  });

  // Delete is the menu's last item, set apart by a rule, as on a source's
  // and a workflow's ⋯; the form has no danger zone.
  it('puts Delete last in the menu, after a rule', async () => {
    await renderEdit('owner', OWNER);
    await menuLabels();
    const items = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    );
    const del = items.at(-1)!;
    expect(del.textContent).toBe('agents.form.buttons.delete');
    expect(del.dataset.variant).toBe('destructive');
    expect(del.previousElementSibling?.getAttribute('role')).toBe('separator');
  });

  it('hides Share and Delete from an editor but keeps Access details', async () => {
    await renderEdit('editor', EDITOR);
    expect(await menuLabels()).toEqual([
      'agents.form.sections.preview',
      'agents.form.buttons.accessDetails',
    ]);
  });

  it('lets an editor change guardrails and quotas', async () => {
    await renderEdit('editor', EDITOR);
    expect(lastGuardrailsDisabled()).toBe(false);
    await click(buttonByText('agents.form.sections.advanced')!);
    const switches =
      container.querySelectorAll<HTMLButtonElement>('[role="switch"]');
    expect(switches.length).toBeGreaterThan(0);
    for (const s of Array.from(switches)) expect(s.disabled).toBe(false);
  });

  it('locks guardrails and quotas without edit_policy', async () => {
    await renderEdit(
      'editor',
      EDITOR.filter((a) => a !== 'edit_policy'),
    );
    expect(lastGuardrailsDisabled()).toBe(true);
    await click(buttonByText('agents.form.sections.advanced')!);
    const token = container.querySelector<HTMLInputElement>(
      'input[placeholder="agents.form.placeholders.enterTokenLimit"]',
    )!;
    const tokenSwitch = token
      .closest('[data-slot="setting-row"]')
      ?.querySelector<HTMLButtonElement>('[role="switch"]');
    expect(tokenSwitch?.disabled).toBe(true);
    expect(token.disabled).toBe(true);
  });

  it('keeps the form clean after the API write allowlist saves', async () => {
    await renderEdit('owner', OWNER);
    const details = () =>
      mocks.detailsProps.mock.calls.at(-1)![0] as {
        onConfigChange: (config: Record<string, unknown>) => void;
        getSavedConfig: () => Record<string, unknown> | undefined;
      };
    const saved = {
      ...details().getSavedConfig(),
      api_write_allowlist: ['tool-1:send'],
    };
    await act(async () => details().onConfigChange(saved));
    expect(details().getSavedConfig()).toEqual(saved);
    expect(buttonByText('actions.discard')).toBeUndefined();
  });

  // "What this agent uses" in Share sends the owner to the API write
  // allowlist, which opens unfolded; opened any other way it starts folded.
  it('opens Access details on the allowlist from Share', async () => {
    await renderEdit('owner', OWNER);
    const details = () =>
      mocks.detailsProps.mock.calls.at(-1)![0] as {
        modalState: string;
        openApiWrites?: boolean;
        setModalState: (state: string) => void;
      };
    await menuLabels();
    await click(
      Array.from(
        document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
      ).find((item) => item.textContent === 'agents.shareWithTeam')!,
    );
    const share = mocks.shareProps.mock.calls.at(-1)![0] as {
      onOpenAccessDetails?: () => void;
    };
    mocks.shareProps.mockClear();
    await act(async () => share.onOpenAccessDetails!());
    expect(mocks.shareProps).not.toHaveBeenCalled();
    expect(details().modalState).toBe('ACTIVE');
    expect(details().openApiWrites).toBe(true);
    await act(async () => details().setModalState('INACTIVE'));
    expect(details().openApiWrites).toBe(false);
  });

  it('gives Share no way to Access details without manage_access_details', async () => {
    await renderEdit(
      'owner',
      OWNER.filter((a) => a !== 'manage_access_details'),
    );
    await menuLabels();
    await click(
      Array.from(
        document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
      ).find((item) => item.textContent === 'agents.shareWithTeam')!,
    );
    const share = mocks.shareProps.mock.calls.at(-1)![0] as {
      onOpenAccessDetails?: () => void;
    };
    expect(share.onOpenAccessDetails).toBeUndefined();
  });

  it('hides Access details without manage_access_details', async () => {
    await renderEdit(
      'editor',
      EDITOR.filter((a) => a !== 'manage_access_details'),
    );
    // The ⋯ holds only the page's Preview.
    expect(await menuLabels()).toEqual(['agents.form.sections.preview']);
  });

  it('keeps a failed delete in the dialog with the server message', async () => {
    mocks.deleteAgent.mockImplementation(() =>
      jsonResponse({ message: 'Only the owner can delete' }, false),
    );
    await renderEdit('owner', OWNER);
    await menuLabels();
    await click(
      Array.from(
        document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
      ).find((item) => item.textContent === 'agents.form.buttons.delete')!,
    );
    await click(
      container.querySelector<HTMLButtonElement>(
        '[data-testid="confirm-delete"]',
      )!,
    );
    await expect(mocks.submitResult).rejects.toThrow();
    await act(async () => undefined);
    expect(
      container.querySelector('[data-testid="confirm-error"]')!.textContent,
    ).toBe('Only the owner can delete');
    expect(mocks.dispatch).not.toHaveBeenCalledWith(
      expect.objectContaining({ type: 'actionToast/showActionToast' }),
    );
  });
});

describe('NewAgent drafter', () => {
  let container: HTMLDivElement;
  let root: Root;

  const PROMPT_TEXT = 'You help customers with shipping.';
  const proposal = (
    fields: Record<string, unknown>,
    progress: { steps?: string[]; next_step?: string | null } = {},
  ): DrafterEvent => ({
    type: 'proposal',
    proposal: {
      message: 'The draft is in the form.',
      fields,
      reasons: [{ field: 'name', summary: 'Shipping help' }],
      notes: [],
      dropped: [],
      steps: progress.steps ?? [],
      next_step: progress.next_step ?? null,
    },
  });

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    drafter.config = {
      enabled: true,
      model: { id: 'm1', display_name: 'Fast model' },
      reason: null,
    };
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    drafter.config = null;
    localStorage.removeItem('docsgpt-side-panel:drafter');
    stream.reset();
    drafter.gaps = null;
    drafter.gapsCalls = [];
    mocks.createAgent.mockReset();
    mocks.createAgent.mockImplementation(() =>
      jsonResponse({ message: 'Name is taken' }, false),
    );
    mocks.createPrompt.mockReset();
    mocks.createPrompt.mockImplementation(() => jsonResponse({}));
    mocks.getAgent.mockReset();
    mocks.getAgent.mockImplementation(() => jsonResponse({}));
    mocks.guardrailsProps.mockClear();
    mocks.tools = null;
    media.isMobile = false;
    media.isDesktop = true;
    templates.more = false;
  });

  const render = async () => {
    await mountForm(root, 'new', { after: <RouterProbe /> });
  };

  const renderEdit = async (
    allowed: string[],
    over: Record<string, unknown> = {},
  ) => {
    mocks.getAgent.mockImplementation(() =>
      jsonResponse({
        id: 'agent-1',
        name: 'Deal Desk',
        description: 'Researches deals',
        status: 'published',
        agent_type: 'classic',
        prompt_id: 'default',
        access: 'viewer',
        allowed_actions: allowed,
        ...over,
      }),
    );
    await mountForm(root, 'edit');
  };

  const buttons = (root: ParentNode = container) =>
    Array.from(root.querySelectorAll<HTMLButtonElement>('button'));
  const buttonByText = (text: string, root: ParentNode = container) =>
    buttons(root).find((b) => b.textContent?.includes(text));
  const buttonByLabel = (label: string, root: ParentNode = container) =>
    buttons(root).find((b) => b.getAttribute('aria-label') === label);
  const wand = () =>
    buttons().find(
      (b) => b.hasAttribute('data-drafter-entry') && b.textContent !== '',
    );
  // A closed docked panel stays mounted, inert, while it shrinks out.
  const panel = () =>
    document.querySelector<HTMLElement>(
      '[data-slot="side-panel"][data-state="open"], [data-slot="sheet-content"]',
    );
  const drafted = () =>
    Array.from(container.querySelectorAll('[data-drafted]')).map(
      (el) => el.querySelector('label')?.textContent,
    );
  const lastRequest = () => stream.requests.at(-1)! as SentRequest;

  /** Open the drawer (unless it is open) and send a message from its composer. */
  const ask = async (text: string) => {
    if (!panel()) await act(async () => wand()!.click());
    const input = panel()!.querySelector<HTMLTextAreaElement>(
      'textarea[aria-label="drafter.askLabel"]',
    )!;
    await type(input, text);
    await click(buttonByLabel('drafter.send', panel()!)!);
  };
  const requestLimit = () =>
    container.querySelector<HTMLInputElement>(
      'input[aria-label="agents.form.advanced.requestLimit"]',
    )!;
  /** The drawer's line for the prompt it wrote that waits unused. */
  const parked = () =>
    Array.from(
      panel()!.querySelectorAll('[data-slot="proposal-summary"]'),
    ).find((el) => el.textContent?.includes('drafter.agent.prompt.parked'));
  /** The phone's step strip. */
  const strip = () =>
    container.querySelector<HTMLElement>('[data-slot="build-step-strip"]');
  /** The latest turn's Next (or Finish). */
  const next = () =>
    buttons(panel()!).find(
      (b) =>
        b.textContent === 'drafter.agent.build.next' ||
        b.textContent === 'drafter.agent.build.finish',
    );

  it('shows no wand while the drafter is off', async () => {
    drafter.config = { enabled: false, model: null, reason: null };
    await render();
    expect(wand()).toBeUndefined();
    expect(panel()).toBeNull();
  });

  it("hides the wand from someone who can't edit the agent", async () => {
    await renderEdit(['use', 'view']);
    expect(wand()).toBeUndefined();
  });

  it('shows no wand until the agent says what the caller may do', async () => {
    let answer: (value: {
      ok: boolean;
      json: () => Promise<unknown>;
    }) => void = () => undefined;
    mocks.getAgent.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    await mountForm(root, 'edit');
    // Still loading: the form's stub has no access fields to read.
    expect(wand()).toBeUndefined();
    await act(async () =>
      answer({
        ok: true,
        json: () =>
          Promise.resolve({
            id: 'agent-1',
            name: 'Deal Desk',
            status: 'published',
            access: 'editor',
            allowed_actions: ['edit', 'publish', 'use', 'view'],
          }),
      }),
    );
    expect(wand()).toBeDefined();
  });

  it('reads Improve on a saved agent with an empty form, as its drawer runs', async () => {
    await renderEdit(['edit', 'publish', 'use', 'view'], {
      name: '',
      description: '',
    });
    expect(wand()!.textContent).toContain('drafter.improve');
    await click(wand()!);
    expect(panel()!.textContent).not.toContain('drafter.agent.build.intro');
  });

  it('loads an agent without its switch settings as off, with no warning', async () => {
    const error = vi
      .spyOn(console, 'error')
      .mockImplementation(() => undefined);
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    await renderEdit(['edit', 'publish', 'use', 'view']);
    // The Advanced panel draws the switch once open.
    await click(buttonByText('agents.form.sections.advanced')!);
    const switches = Array.from(
      container.querySelectorAll<HTMLButtonElement>('[role="switch"]'),
    );
    expect(switches.length).toBeGreaterThan(0);
    for (const s of switches)
      expect(s.getAttribute('aria-checked')).toBe('false');
    expect(
      [...error.mock.calls, ...warn.mock.calls].filter((call) =>
        /uncontrolled/i.test(String(call[0])),
      ),
    ).toEqual([]);
    error.mockRestore();
    warn.mockRestore();
  });

  it('offers Improve on a filled agent, and Preview first in the ⋯', async () => {
    await renderEdit(['edit', 'publish', 'use', 'view']);
    expect(wand()!.textContent).toContain('drafter.improve');
    const toolbar = container.querySelector('[data-slot="action-bar"]')!;
    expect(
      buttons(toolbar).some((b) =>
        b.textContent?.includes('agents.form.sections.preview'),
      ),
    ).toBe(false);
    const items = await openToolbarMenu(container);
    expect(items[0].textContent).toBe('agents.form.sections.preview');
    expect(items[0].querySelector('.lucide-eye')).not.toBeNull();
  });

  describe('opened from the New agent modal', () => {
    const state = { value: undefined as unknown };
    function StateProbe() {
      state.value = useLocation().state;
      return null;
    }
    const renderFrom = async (draftStart: unknown) => {
      await mountForm(root, 'new', {
        newEntries: [{ pathname: '/agents/manage/new', state: { draftStart } }],
        after: <StateProbe />,
      });
    };

    it('starts the build from a starting point, and drops the router state', async () => {
      await renderFrom({ starter: 'helpdesk' });
      expect(panel()).not.toBeNull();
      expect(state.value).toBeNull();
      // The starting point's question is there before any turn.
      expect(stream.requests).toHaveLength(0);
      expect(panel()!.textContent).toContain(
        'drafter.starters.helpdesk.ask.areas.text',
      );
      expect(panel()!.textContent).toContain(
        'drafter.starters.helpdesk.ask.areas.options.hr',
      );
      // Skip and draft runs the first turn, from the starting point.
      await click(buttonByText('drafter.skipQuestions', panel()!)!);
      expect(stream.requests).toHaveLength(1);
      expect(stream.requests[0]).toMatchObject({
        recipe: 'agent',
        context: {
          agent_id: null,
          step: 'basics',
          starter: 'helpdesk',
          skip_questions: true,
        },
      });
      expect((stream.requests[0] as SentRequest).messages[0]).toEqual({
        role: 'user',
        content: 'drafter.starters.helpdesk.title',
      });
    });

    it('starts the build from a description', async () => {
      await renderFrom({ text: 'Answers shipping questions' });
      expect(stream.requests).toHaveLength(1);
      expect(stream.requests[0]).toMatchObject({
        messages: [{ role: 'user', content: 'Answers shipping questions' }],
        context: { step: 'basics', starter: null },
      });
    });

    it('opens the drawer and sends nothing when there is nothing to send', async () => {
      await renderFrom({});
      expect(panel()!.textContent).toContain('drafter.agent.build.intro');
      expect(stream.requests).toHaveLength(0);
    });

    it('opens the plain form when the drafter is off', async () => {
      drafter.config = { enabled: false, model: null, reason: null };
      await renderFrom({ starter: 'helpdesk' });
      expect(panel()).toBeNull();
      expect(stream.requests).toHaveLength(0);
      expect(state.value).toBeNull();
    });
  });

  it('offers no Browse all templates while the three rows are all of them', async () => {
    await render();
    await click(wand()!);
    expect(buttonByText('drafter.templates.browse', panel()!)).toBeFalsy();
  });

  it('lists the featured three and opens the rest from Browse all templates', async () => {
    templates.more = true;
    await render();
    await click(wand()!);
    const shown = () =>
      Array.from(
        panel()!.querySelectorAll<HTMLButtonElement>('[data-suggestion]'),
      ).map((row) => row.dataset.suggestion);
    expect(shown()).toEqual(['website', 'helpdesk', 'research']);
    await click(buttonByText('drafter.templates.browse', panel()!)!);
    const dialog = () =>
      Array.from(
        document.body.querySelectorAll<HTMLElement>(
          '[data-slot="modal-content"]',
        ),
      ).find((node) => node.textContent?.includes('drafter.templates.title'));
    const rows = Array.from(
      dialog()!.querySelectorAll<HTMLButtonElement>('[data-suggestion]'),
    );
    expect(rows.map((row) => row.dataset.suggestion)).toEqual([
      'website',
      'helpdesk',
      'research',
      'orders',
    ]);
    await click(rows[2]);
    expect(dialog()).toBeUndefined();
    // The picked template starts as a row would: its questions at once.
    expect(stream.requests).toHaveLength(0);
    expect(
      panel()!.querySelector('[data-slot="question-cards"]')!.textContent,
    ).toContain('drafter.starters.research.ask.documents.text');
  });

  it('greets an empty new agent with the plan and starts at Basics', async () => {
    await render();
    expect(wand()!.textContent).toContain('drafter.build');
    // No describe box on the form.
    expect(container.querySelector('textarea[rows="3"]')).toBeNull();
    await click(wand()!);
    expect(panel()!.textContent).toContain('drafter.agent.build.intro');
    expect(
      panel()!
        .querySelector('textarea[aria-label="drafter.askLabel"]')
        ?.getAttribute('placeholder'),
    ).toBe('drafter.agent.build.describePlaceholder');
    // A starting point sends its title and begins the build from its id.
    expect(panel()!.textContent).toContain(
      'drafter.starters.website.titledrafter.starters.website.description',
    );
    await click(buttonByText('drafter.starters.website.title', panel()!)!);
    // Its first question shows at once, with no turn.
    expect(stream.requests).toHaveLength(0);
    const cards = panel()!.querySelector('[data-slot="question-cards"]')!;
    expect(cards.textContent).toContain(
      'drafter.starters.website.ask.company.text',
    );
    expect(panel()!.textContent).toContain('drafter.agent.build.progress');
    await type(cards.querySelector('input')!, 'Acme Freight');
    await click(buttonByText('questions.sendAnswers', panel()!)!);
    // The answer is the first turn; the round went before it as the drafter's.
    expect(stream.requests).toHaveLength(1);
    const sent = stream.requests[0] as SentRequest;
    expect(sent.messages).toHaveLength(3);
    expect(sent.messages[0]).toEqual({
      role: 'user',
      content: 'drafter.starters.website.title',
    });
    expect(sent.messages[1].role).toBe('assistant');
    expect(JSON.parse(sent.messages[1].content)).toMatchObject({
      type: 'questions',
      questions: [
        {
          id: 'company',
          text: 'drafter.starters.website.ask.company.text',
          options: [],
        },
      ],
    });
    expect(sent.messages[2].role).toBe('user');
    expect(sent.messages[2].content).toContain('Acme Freight');
    expect(stream.requests[0]).toMatchObject({
      recipe: 'agent',
      context: {
        agent_id: null,
        step: 'basics',
        earlier: [],
        starter: 'website',
        form: {
          name: '',
          description: '',
          agent_type: 'classic',
          sources: [],
          tools: [],
          prompt_id: 'default',
          prompt_draft: null,
          starters: [],
          limits: { mode: 'none', value: null },
          analytics: { enabled: true, topics: [], hidden_folders: [] },
        },
      },
    });
    expect((stream.requests[0] as SentRequest).context.form).not.toHaveProperty(
      'pending_prompt',
    );
    expect(panel()!.textContent).toContain('drafter.agent.build.progress');
  });

  it('fills the form from a proposal, marks each field, and undoes one', async () => {
    mocks.tools = [
      { id: 'tool-1', name: 'api_tool', display_name: 'Tracking' },
    ];
    stream.scripts = [
      [
        proposal({
          name: 'Shipping help',
          description: 'Answers shipping questions.',
          agent_type: 'research',
          tools: ['tool-1'],
          starters: ['Where is my parcel?'],
        }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    expect(nameInput(container).value).toBe('Shipping help');
    expect(drafted()).toEqual([
      'agents.form.labels.name',
      'agents.form.labels.description',
      'agents.form.sections.tools',
      'agents.form.sections.agentType',
      'agents.form.starters.label',
    ]);
    expect(
      container.querySelector('[data-drafted] [data-slot="drafted-badge"]'),
    ).not.toBeNull();
    expect(panel()!.textContent).toContain('The draft is in the form.');
    // No drafted strip and no Undo all over the form.
    expect(container.querySelector('[data-slot="drafted-strip"]')).toBeNull();
    expect(buttonByText('drafter.undoAll')).toBeUndefined();

    await click(buttonByLabel('drafter.undoField')!);
    expect(nameInput(container).value).toBe('');
    expect(drafted()).not.toContain('agents.form.labels.name');
  });

  it('gives reasons only for the fields the draft changed, and announces them', async () => {
    stream.scripts = [
      [
        {
          type: 'proposal',
          proposal: {
            message: 'The draft is in the form.',
            // The form is already Classic: that field doesn't change.
            fields: { name: 'Shipping help', agent_type: 'classic' },
            reasons: [
              { field: 'name', summary: 'Says what it does' },
              { field: 'agent_type', summary: 'Classic suits Q&A' },
            ],
            notes: [],
            dropped: [],
          },
        },
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    const summary = panel()!.querySelector('[data-slot="proposal-summary"]')!;
    expect(summary.textContent).toContain('Says what it does');
    expect(summary.textContent).not.toContain('Classic suits Q&A');
    expect(
      panel()!.querySelector('[data-slot="drafter-live"] .sr-only')
        ?.textContent,
    ).toBe('drafter.agent.draftedCount');
  });

  it('moves to the next step on Next, with the earlier words and a hidden message', async () => {
    stream.scripts = [
      [
        proposal(
          { name: 'Shipping help desk', description: 'Answers shipping.' },
          { steps: ['basics'], next_step: 'knowledge' },
        ),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('A shipping agent for our website');
    expect(
      panel()!
        .querySelector('textarea[aria-label="drafter.askLabel"]')
        ?.getAttribute('placeholder'),
    ).toBe('drafter.agent.build.changePlaceholder');
    await click(next()!);
    expect(stream.requests).toHaveLength(2);
    expect(lastRequest().messages).toEqual([
      { role: 'user', content: 'drafter.agent.build.continue' },
    ]);
    expect(lastRequest().context).toMatchObject({
      step: 'knowledge',
      earlier: ['A shipping agent for our website'],
      form: { name: 'Shipping help desk' },
    });
    // The step folds to a line; the hidden message draws no bubble.
    expect(
      panel()!.querySelector('[data-slot="build-finished"]')?.textContent,
    ).toContain('drafter.agent.build.folded');
    expect(panel()!.querySelector('[data-item="user"]')).toBeNull();
    // The step's marks stay on the form.
    expect(drafted()).toContain('agents.form.labels.name');
  });

  it('takes an empty proposal as the step approved and moves on', async () => {
    stream.scripts = [
      [
        proposal({ name: 'Shipping help desk' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
      [
        proposal({}, { steps: ['basics'], next_step: 'knowledge' }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('A shipping agent');
    await ask('ok, next');
    expect(stream.requests).toHaveLength(3);
    expect(lastRequest().context.step).toBe('knowledge');
    expect(lastRequest().context.earlier).toEqual([
      'A shipping agent',
      'ok, next',
    ]);
  });

  it("doesn't move on when every part of a proposal was dropped", async () => {
    stream.scripts = [
      [
        proposal({ name: 'Shipping help desk' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
      [
        {
          type: 'proposal',
          proposal: {
            message: 'Added your handbook.',
            fields: {},
            reasons: [],
            notes: [],
            dropped: [{ field: 'sources', id: 'made-up', reason: 'not_found' }],
            steps: ['basics'],
            next_step: 'knowledge',
          },
        },
        { type: 'end' },
      ],
    ];
    await render();
    await ask('A shipping agent');
    await ask('Use the handbook');
    expect(stream.requests).toHaveLength(2);
    expect(panel()!.textContent).toContain('drafter.agent.droppedLine');
    expect(next()).toBeDefined();
  });

  it('jumps past the steps one description covered', async () => {
    stream.scripts = [
      [
        proposal(
          {
            name: 'Ops customs desk',
            prompt: { kind: 'existing', id: 'creative' },
          },
          { steps: ['basics', 'knowledge', 'prompt'], next_step: 'safety' },
        ),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Internal agent for the ops team, use the creative prompt');
    expect(
      buttonByText('drafter.agent.build.checkForm', panel()!),
    ).toBeTruthy();
    await click(next()!);
    expect(lastRequest().context.step).toBe('safety');
    const header = panel()!.textContent!;
    expect(header).toContain('drafter.agent.build.filledAtOnce');
    // Three finished steps fold into one line.
    expect(
      panel()!.querySelectorAll(
        '[data-slot="build-finished"] > [data-slot="drafter-step-row"]',
      ),
    ).toHaveLength(1);
  });

  it('applies limits and guardrails from the safety step, and undoes them', async () => {
    stream.scripts = [
      [
        proposal(
          { name: 'Shipping help desk' },
          { steps: ['basics', 'knowledge', 'prompt'], next_step: 'safety' },
        ),
        { type: 'end' },
      ],
      [
        proposal(
          {
            limits: { mode: 'requests', value: 500 },
            guardrails: {
              controls: [
                { check: 'pii', stage: 'input', action: 'redact' },
                { check: 'pii', stage: 'output', action: 'redact' },
                { check: 'injection', stage: 'input', action: 'block' },
              ],
            },
          },
          { steps: ['safety'] },
        ),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('A public shipping agent');
    await click(next()!);
    // Advanced opens itself for the drafted limit.
    const advanced = buttonByText('agents.form.sections.advanced')!;
    expect(advanced.getAttribute('aria-expanded')).toBe('true');
    expect(requestLimit().value).toBe('500');
    expect(requestLimit().disabled).toBe(false);
    const requestRow = requestLimit().closest('[data-slot="setting-row"]')!;
    expect(requestRow.getAttribute('data-drafted')).toBe('true');
    // One badge, on the row: none on the number it holds.
    expect(
      requestRow.querySelectorAll('[data-slot="drafted-badge"]'),
    ).toHaveLength(1);
    expect(requestRow.querySelector('[data-slot="drafted-field"]')).toBeNull();
    const guardrails = mocks.guardrailsProps.mock.calls.at(-1)![0] as {
      drafted: boolean;
      value: { enabled: boolean; mode: string; controls: { check: string }[] };
    };
    expect(guardrails.drafted).toBe(true);
    expect(guardrails.value.enabled).toBe(true);
    expect(guardrails.value.mode).toBe('monitor_only');
    expect(guardrails.value.controls.map((c) => c.check)).toEqual([
      'pii',
      'pii',
      'injection',
    ]);
    expect(next()!.textContent).toBe('drafter.agent.build.finish');

    // The row's badge undoes the limit: both limits off again.
    await click(buttonByLabel('drafter.undoField', requestRow)!);
    expect(requestLimit().disabled).toBe(true);
    expect(
      requestLimit()
        .closest('[data-slot="setting-row"]')!
        .hasAttribute('data-drafted'),
    ).toBe(false);
    await act(async () =>
      (
        mocks.guardrailsProps.mock.calls.at(-1)![0] as { onUndo: () => void }
      ).onUndo(),
    );
    expect(
      (mocks.guardrailsProps.mock.calls.at(-1)![0] as { drafted: boolean })
        .drafted,
    ).toBe(false);

    await click(next()!);
    expect(panel()!.textContent).toContain('drafter.agent.build.done');
    expect(panel()!.textContent).toContain('drafter.agent.build.allFilled');
  });

  it('says what Publish needs when the build ends without it', async () => {
    stream.scripts = [
      [
        proposal(
          { description: 'Helps with shipping' },
          { steps: ['basics', 'knowledge', 'prompt', 'safety'] },
        ),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    await click(next()!);
    const doneLine = () =>
      panel()!.querySelector<HTMLElement>('[data-slot="build-done"]')!;
    // A warning in place of the done line, with the way to the field.
    const alert = doneLine().querySelector('[data-slot="alert"]')!;
    expect(alert.textContent).toContain('drafter.agent.build.doneBlocked');
    expect(panel()!.textContent).not.toContain('drafter.agent.build.done ');
    // The folded step reads the form: no name yet.
    expect(nameInput(container).value).toBe('');
    await click(buttonByText('drafter.agent.build.goTo', alert)!);
    await act(
      () =>
        new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
    );
    expect(document.activeElement).toBe(nameInput(container));
    // Once it has a name, the done line is back.
    await type(nameInput(container), 'Shipping help');
    expect(doneLine().querySelector('[data-slot="alert"]')).toBeNull();
    expect(doneLine().textContent).toBe('drafter.agent.build.done');
  });

  it('uncovers the missing field when the drawer fills a narrow desktop host', async () => {
    stream.scripts = [
      [
        proposal(
          { description: 'Helps with shipping' },
          { steps: ['basics', 'knowledge', 'prompt', 'safety'] },
        ),
        { type: 'end' },
      ],
    ];
    await render();
    Object.defineProperty(container.firstElementChild!, 'clientWidth', {
      value: 720,
    });
    await ask('Shipping agent');
    await click(next()!);
    expect(panel()!.dataset.width).toBe('full');
    await click(buttonByText('drafter.agent.build.goTo', panel()!)!);
    await act(() => new Promise((resolve) => requestAnimationFrame(resolve)));
    expect(panel()).toBeNull();
    expect(document.activeElement).toBe(nameInput(container));
  });

  it('reads an agent as unchanged once its drafted guardrails are undone', async () => {
    stream.scripts = [
      [
        proposal({
          guardrails: {
            controls: [
              { check: 'pii', stage: 'input', action: 'redact' },
              { check: 'pii', stage: 'output', action: 'redact' },
            ],
          },
        }),
        { type: 'end' },
      ],
    ];
    await renderEdit(['edit', 'publish', 'use', 'view', 'edit_policy']);
    await ask('Screen for personal data');
    const guardrails = () =>
      mocks.guardrailsProps.mock.calls.at(-1)![0] as {
        drafted: boolean;
        onUndo: () => void;
      };
    expect(guardrails().drafted).toBe(true);
    expect(buttonByText('actions.discard')).toBeDefined();
    await act(async () => guardrails().onUndo());
    expect(guardrails().drafted).toBe(false);
    expect(buttonByText('actions.discard')).toBeUndefined();
  });

  it('starts the build over from the drawer, back at its plan', async () => {
    stream.scripts = [
      [
        proposal({ name: 'Shipping help' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('A shipping agent');
    expect(panel()!.textContent).toContain('drafter.agent.build.progress');
    await click(buttonByLabel('drafter.startOver', panel()!)!);
    // No step, no progress: the next message is free-form again.
    expect(panel()!.textContent).not.toContain('drafter.agent.build.progress');
    expect(panel()!.querySelector('[data-item="proposal"]')).toBeNull();
    await ask('Shorter name');
    expect(lastRequest().context.step).toBeNull();
  });

  it('reads Resume while a build is unfinished', async () => {
    stream.scripts = [
      [
        proposal({ name: 'Shipping help desk' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('A shipping agent');
    // Open, the drawer is the build itself: no Resume.
    expect(wand()!.textContent).not.toContain('drafter.agent.build.resume');
    expect(wand()!.hasAttribute('aria-label')).toBe(false);
    await click(wand()!);
    expect(panel()).toBeNull();
    expect(wand()!.textContent).toContain('drafter.agent.build.resume');
    expect(wand()!.getAttribute('aria-label')).toBe(
      'drafter.agent.build.resumeLabel',
    );
    expect(wand()!.getAttribute('aria-expanded')).toBe('false');
  });

  it('offers improve rows on a saved agent, and Finish setup asks for safety', async () => {
    await renderEdit(['edit', 'edit_policy', 'publish', 'use', 'view']);
    await click(wand()!);
    const text = panel()!.textContent!;
    expect(text).toContain('drafter.agent.improve.introPublished');
    expect(text).not.toContain('drafter.agent.build.progress');
    expect(
      buttons(panel()!)
        .map((b) => b.textContent)
        .filter((label) => label?.startsWith('drafter.agent.improve.')),
    ).toEqual([
      // What this agent lacks: no knowledge, the default prompt, no starters.
      'drafter.agent.improve.finishSetup',
      'drafter.agent.improve.knowledge',
      'drafter.agent.improve.writePrompt',
      'drafter.agent.improve.starters',
    ]);
    await click(buttonByText('drafter.agent.improve.finishSetup', panel()!)!);
    expect(lastRequest().context).toMatchObject({
      agent_id: 'agent-1',
      step: 'safety',
    });
    await ask('Make it friendlier');
    // The rest of the conversation stays on limits and safety.
    expect(lastRequest().context.step).toBe('safety');
  });

  it('leaves out Finish setup once limits or guardrails are set', async () => {
    await renderEdit(['edit', 'edit_policy', 'publish', 'use', 'view'], {
      status: 'draft',
      limited_request_mode: true,
      request_limit: 100,
    });
    await click(wand()!);
    expect(panel()!.textContent).toContain('drafter.agent.improve.intro');
    expect(
      buttonByText('drafter.agent.improve.finishSetup', panel()!),
    ).toBeUndefined();
    await ask('Shorter');
    expect(lastRequest().context.step).toBeNull();
  });

  it('undoes a field drafted twice back to before the first draft', async () => {
    stream.scripts = [
      [proposal({ limits: { mode: 'requests', value: 500 } }), { type: 'end' }],
      [proposal({ limits: { mode: 'requests', value: 300 } }), { type: 'end' }],
    ];
    await renderEdit(['edit', 'edit_policy', 'publish', 'use', 'view']);
    await ask('Cap it at 500');
    await ask('300 is enough');
    expect(requestLimit().value).toBe('300');
    await click(
      buttonByLabel(
        'drafter.undoField',
        requestLimit().closest('[data-slot="setting-row"]')!,
      )!,
    );
    // No limit, as the agent had before either draft.
    expect(requestLimit().disabled).toBe(true);
  });

  it('reads an Undo of a field drafted twice as undone, not as an edit', async () => {
    stream.scripts = [
      [proposal({ name: 'Shipping help' }), { type: 'end' }],
      [proposal({ name: 'Shipping desk' }), { type: 'end' }],
    ];
    await renderEdit(['edit', 'publish', 'use', 'view']);
    const before = nameInput(container).value;
    await ask('Name it for shipping');
    await ask('Shorter');
    expect(nameInput(container).value).toBe('Shipping desk');
    await click(
      buttonByLabel(
        'drafter.undoField',
        nameInput(container).closest<HTMLElement>(
          '[data-slot="drafted-field"]',
        )!,
      )!,
    );
    expect(nameInput(container).value).toBe(before);
    expect(panel()!.textContent).not.toContain('drafter.agent.formEdited');
    const summaries = panel()!.querySelectorAll(
      '[data-slot="proposal-summary"]',
    );
    expect(summaries[summaries.length - 1].textContent).toContain(
      'drafter.undone.count',
    );
  });

  it('keeps the marks and the conversation of a draft that lands during Publish', async () => {
    let answer: (value: {
      ok: boolean;
      json: () => Promise<unknown>;
    }) => void = () => undefined;
    mocks.createAgent.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    stream.scripts = [
      [
        proposal(
          { name: 'Shipping help', description: 'Answers shipping.' },
          { steps: ['basics'] },
        ),
        { type: 'end' },
      ],
      [proposal({ starters: ['Where is my parcel?'] }), { type: 'end' }],
    ];
    await render();
    await ask('Shipping agent');
    await click(buttonByText('agents.form.buttons.publish')!);
    await ask('Add a starter');
    await act(async () =>
      answer({ ok: true, json: () => Promise.resolve({ id: 'new-1' }) }),
    );
    // What was published loses its marks; the starter that came after keeps
    // its, and the drawer its conversation.
    expect(drafted()).toEqual(['agents.form.starters.label']);
    expect(
      panel()!.querySelectorAll('[data-slot="proposal-summary"]'),
    ).toHaveLength(2);
  });

  it('keeps a draft started over and asked again while Publish is out', async () => {
    let answer: (value: {
      ok: boolean;
      json: () => Promise<unknown>;
    }) => void = () => undefined;
    mocks.createAgent.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    stream.scripts = [
      [
        proposal(
          { name: 'Shipping help', description: 'Answers shipping.' },
          { steps: ['basics'] },
        ),
        { type: 'end' },
      ],
      [proposal({ starters: ['Where is my parcel?'] }), { type: 'end' }],
    ];
    await render();
    await ask('Shipping agent');
    await click(buttonByText('agents.form.buttons.publish')!);
    await click(buttonByLabel('drafter.startOver', panel()!)!);
    // As many items as before the Start over: still a newer conversation.
    await ask('Add a starter');
    await act(async () =>
      answer({ ok: true, json: () => Promise.resolve({ id: 'new-1' }) }),
    );
    expect(drafted()).toEqual(['agents.form.starters.label']);
    expect(
      panel()!.querySelectorAll('[data-slot="proposal-summary"]'),
    ).toHaveLength(1);
  });

  it('drops the mark of a field edited by hand', async () => {
    stream.scripts = [[proposal({ name: 'Shipping help' }), { type: 'end' }]];
    await render();
    await ask('Shipping agent');
    expect(drafted()).toEqual(['agents.form.labels.name']);
    await type(nameInput(container), 'My own name');
    expect(drafted()).toEqual([]);
  });

  /** The knowledge picker's drafted frame. */
  const knowledgeField = () =>
    Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="drafted-field"]'),
    ).find(
      (el) =>
        el.querySelector('label')?.textContent === 'agents.form.labels.sources',
    )!;

  it('fills the knowledge picker from drafted sources and folders under one mark, and undoes both', async () => {
    stream.scripts = [
      [proposal({ sources: ['s1'], folders: ['ops'] }), { type: 'end' }],
      [proposal({}), { type: 'end' }],
      [proposal({}), { type: 'end' }],
    ];
    await renderEdit(['edit', 'publish', 'use', 'view']);
    await ask('Use the ops folder');
    // One mark on the picker for both fields.
    expect(drafted()).toEqual(['agents.form.labels.sources']);
    await ask('Anything else?');
    expect(lastRequest().context.form).toMatchObject({
      sources: ['s1'],
      folders: ['ops'],
      folders_offered: true,
    });
    await click(buttonByLabel('drafter.undoField', knowledgeField())!);
    expect(drafted()).toEqual([]);
    await ask('And now?');
    expect(lastRequest().context.form).toMatchObject({
      sources: [],
      folders: [],
    });
  });

  it('drops the knowledge mark when the folder list is edited by hand', async () => {
    stream.scripts = [
      [proposal({ sources: ['s1'], folders: ['ops', 'f2'] }), { type: 'end' }],
    ];
    await renderEdit(['edit', 'publish', 'use', 'view'], {
      folders: ['ops'],
      folder_details: [{ id: 'ops', name: 'Ops', source_count: 2 }],
    });
    await ask('Add the handbook and the policies folder');
    expect(drafted()).toEqual(['agents.form.labels.sources']);
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-toggle="folder:ops"]')!
        .click(),
    );
    expect(drafted()).toEqual([]);
  });

  it('leaves drafted folders off an agent whose picker offers none', async () => {
    stream.scripts = [
      [proposal({ name: 'Team desk', folders: ['ops'] }), { type: 'end' }],
      [proposal({}), { type: 'end' }],
    ];
    await renderEdit(['edit', 'publish', 'use', 'view'], {
      workspace: { kind: 'team', team_id: 'team-elsewhere' },
    });
    await ask('Use the ops folder');
    expect(drafted()).toEqual(['agents.form.labels.name']);
    await ask('Anything else?');
    expect(lastRequest().context.form).toMatchObject({
      folders: [],
      folders_offered: false,
    });
  });

  // A prompt it writes opens in the prompt view beside the drawer; Use this
  // prompt saves it and sets it on the agent.
  describe('the prompt step', () => {
    const WRITTEN = {
      kind: 'new',
      name: 'Shipping support',
      content: PROMPT_TEXT,
    };
    const writes = (content = PROMPT_TEXT): DrafterEvent[] => [
      proposal(
        {
          prompt: { ...WRITTEN, content },
          starters: ['Where is my parcel?'],
        },
        { steps: ['basics', 'knowledge', 'prompt'], next_step: 'safety' },
      ),
      { type: 'end' },
    ];
    beforeEach(() => {
      mockState.preference.prompts = [
        { id: 'default', name: 'default', type: 'public' },
      ] as never[];
    });
    afterEach(() => {
      mockState.preference.prompts = [];
      mocks.updatePrompt.mockClear();
    });

    const view = () =>
      container.querySelector<HTMLElement>('[data-slot="prompt-view"]');
    const viewName = () =>
      view()!.querySelector<HTMLInputElement>('input[type="text"]')!;
    const viewText = () => view()!.querySelector('textarea')!;
    const crumb = () => view()!.querySelector<HTMLButtonElement>('nav button')!;
    const viewDrafted = () =>
      Array.from(view()!.querySelectorAll('[data-drafted]')).map(
        (el) => el.querySelector('label')?.textContent,
      );
    const use = () => buttonByText('drafter.agent.prompt.use', view()!)!;

    it('opens the prompt it wrote in the view, and Use this prompt saves and sets it', async () => {
      // A save answers with the version it wrote.
      mocks.createPrompt.mockImplementation(() =>
        jsonResponse({ id: 'np1', updated_at: 'v1' }),
      );
      stream.scripts = [writes()];
      await render();
      await ask('A shipping agent for our website');
      // The view takes the main column; the form stays, hidden.
      expect(view()).not.toBeNull();
      expect(nameInput(container).closest('.hidden')).not.toBeNull();
      expect(view()!.textContent).toContain('agents.newAgent');
      expect(view()!.textContent).toContain('drafter.agent.prompt.newPrompt');
      expect(viewName().value).toBe('Shipping support');
      expect(viewText().value).toBe(PROMPT_TEXT);
      expect(viewDrafted()).toEqual([
        'modals.prompts.promptName',
        'modals.prompts.promptText',
      ]);
      // Nothing is created yet, and Next waits for the prompt.
      expect(mocks.createPrompt).not.toHaveBeenCalled();
      expect(panel()!.textContent).toContain('drafter.agent.prompt.wrote');
      expect(panel()!.textContent).toContain('drafter.agent.prompt.viewHint');
      expect(next()).toBeUndefined();
      expect(
        panel()!
          .querySelector('textarea[aria-label="drafter.askLabel"]')
          ?.getAttribute('placeholder'),
      ).toBe('drafter.agent.prompt.changePlaceholder');

      // The view's unsaved text goes with the next message, edits included.
      await type(viewText(), 'My own text.');
      stream.scripts = [writes('Friendlier text.')];
      await ask('Make it friendlier');
      expect(lastRequest().context.form.prompt_draft).toEqual({
        name: 'Shipping support',
        content: 'My own text.',
      });
      // A further prompt replaces the view's text, marked again.
      expect(viewText().value).toBe('Friendlier text.');
      expect(viewDrafted()).toContain('modals.prompts.promptText');

      use().focus();
      await click(use());
      await act(() => new Promise((resolve) => requestAnimationFrame(resolve)));
      // Focus lands on the Prompt field it set, not <body>.
      expect(
        document.activeElement?.closest('[data-publish-blocker="prompt"]'),
      ).not.toBeNull();
      expect(mocks.createPrompt.mock.calls).toEqual([
        [{ name: 'Shipping support', content: 'Friendlier text.' }, null],
      ]);
      // The list the pickers read now has it (the store is stubbed here).
      mockState.preference.prompts = [
        { id: 'default', name: 'default', type: 'public' },
        { id: 'np1', name: 'Shipping support', type: 'private' },
      ] as never[];
      // Back on the form with the prompt set and marked.
      expect(view()).toBeNull();
      expect(nameInput(container).closest('.hidden')).toBeNull();
      expect(drafted()).toContain('agents.form.sections.prompt');
      // The drawer says so and ends the turn with what it set and Next.
      const message = Array.from(
        panel()!.querySelectorAll('[data-item="message"]'),
      ).at(-1)!;
      expect(message.textContent).toBe('drafter.agent.prompt.saved');
      expect(
        message.compareDocumentPosition(next()!) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();

      // A change asked for afterwards updates the same prompt.
      stream.scripts = [writes('Shorter text.')];
      await ask('Shorter');
      expect(view()!.textContent).toContain('Shipping support');
      expect(viewText().value).toBe('Shorter text.');
      await click(use());
      expect(mocks.createPrompt).toHaveBeenCalledTimes(1);
      // At the version it was saved at.
      expect(mocks.updatePrompt.mock.calls[0][0]).toEqual({
        id: 'np1',
        name: 'Shipping support',
        content: 'Shorter text.',
        expected_updated_at: 'v1',
      });
      expect(
        container.querySelector('[data-slot="combobox-trigger"]')?.textContent,
      ).toContain('Shipping support');
      await click(next()!);
      expect(lastRequest().context.step).toBe('safety');
      expect(lastRequest().context.form).toMatchObject({
        prompt_id: 'np1',
        prompt_draft: null,
      });
    });

    it('lists what a written prompt does to the one it replaces, as edits do', async () => {
      stream.scripts = [
        [
          proposal({
            prompt: { ...WRITTEN, checks: ['citations_removed'] },
          }),
          { type: 'end' },
        ],
      ];
      await render();
      await ask('Write a prompt with no citations');
      expect(panel()!.textContent).toContain(
        'drafter.prompt.checks.citations_removed',
      );
      // The view's text goes back without the proposal's own keys.
      await ask('Shorter');
      expect(lastRequest().context.form.prompt_draft).toEqual({
        name: 'Shipping support',
        content: PROMPT_TEXT,
      });
    });

    it('keeps the prompt in the step on Back, then opens it again or keeps the old one', async () => {
      stream.scripts = [writes()];
      await render();
      await ask('A shipping agent');
      await click(crumb());
      expect(view()).toBeNull();
      expect(parked()).toBeDefined();
      expect(next()).toBeUndefined();
      // An approval now isn't the step's Next: the prompt still waits.
      stream.scripts = [
        [
          proposal({}, { steps: ['prompt'], next_step: 'safety' }),
          { type: 'end' },
        ],
      ];
      await ask('ok, next');
      expect(lastRequest().context.form.prompt_draft).toEqual({
        name: 'Shipping support',
        content: PROMPT_TEXT,
      });
      expect(stream.requests).toHaveLength(2);
      expect(parked()).toBeDefined();

      await click(buttonByText('drafter.agent.prompt.open', parked()!)!);
      expect(viewText().value).toBe(PROMPT_TEXT);
      expect(viewDrafted()).toContain('modals.prompts.promptText');
      await click(crumb());
      await click(buttonByText('drafter.agent.prompt.keep', parked()!)!);
      expect(parked()).toBeUndefined();
      expect(mocks.createPrompt).not.toHaveBeenCalled();
      await click(next()!);
      expect(lastRequest().context.form).toMatchObject({
        prompt_id: 'default',
        prompt_draft: null,
      });
    });

    it('Discard clears a parked prompt and allows leaving the agent', async () => {
      stream.scripts = [writes()];
      await render();
      await ask('A shipping agent');
      await click(crumb());
      expect(parked()).toBeDefined();
      await click(buttonByText('actions.discard')!);
      expect(parked()).toBeUndefined();
      expect(buttonByText('actions.discard')).toBeUndefined();
      await click(
        container.querySelector<HTMLAnchorElement>(
          '[data-title="settings.tools.label"] [data-testid="picker-footer"] a',
        )!,
      );
      expect(
        container.querySelector('[data-testid="confirm-delete"]'),
      ).toBeNull();
    });

    it('keeps a parked prompt and its conversation through Publish', async () => {
      mocks.createAgent.mockImplementation(() =>
        jsonResponse({ id: 'new-1', key: 'k1' }),
      );
      stream.scripts = [
        [
          proposal(
            {
              name: 'Shipping help',
              description: 'Answers shipping.',
              prompt: WRITTEN,
            },
            { steps: ['basics', 'prompt'], next_step: 'safety' },
          ),
          { type: 'end' },
        ],
      ];
      await render();
      await ask('A shipping agent');
      await click(crumb());
      expect(parked()).toBeDefined();
      await click(buttonByText('agents.form.buttons.publish')!);
      expect(mocks.createAgent).toHaveBeenCalledTimes(1);
      // The prompt it wrote wasn't sent: it still waits, and opens again.
      expect(parked()).toBeDefined();
      await click(buttonByText('drafter.agent.prompt.open', parked()!)!);
      expect(viewText().value).toBe(PROMPT_TEXT);
    });

    it('keeps the id of the used prompt on an update left unsaved', async () => {
      mocks.createPrompt.mockImplementation(() => jsonResponse({ id: 'np1' }));
      stream.scripts = [writes()];
      await render();
      await ask('A shipping agent');
      await click(use());
      mockState.preference.prompts = [
        { id: 'default', name: 'default', type: 'public' },
        { id: 'np1', name: 'Shipping support', type: 'private' },
      ] as never[];
      stream.scripts = [writes('Shorter text.')];
      await ask('Shorter');
      await click(crumb());
      expect(view()).toBeNull();
      // The parked update still names the prompt it changes.
      await ask('Anything else?');
      expect(lastRequest().context.form.prompt_draft).toEqual({
        id: 'np1',
        name: 'Shipping support',
        content: 'Shorter text.',
      });
    });

    it('returns to the form on browser Back', async () => {
      stream.scripts = [writes()];
      await render();
      await ask('A shipping agent');
      expect(probe.state).toMatchObject({ promptView: true });
      await act(async () => probe.navigate!(-1));
      expect(view()).toBeNull();
      expect(nameInput(container).closest('.hidden')).toBeNull();
      expect(panel()!.textContent).toContain('drafter.agent.prompt.parked');
    });
  });

  it('sends the failed message again on Try again, with no Continue', async () => {
    stream.scripts = [
      [{ type: 'error', code: 'model_error' }, { type: 'end' }],
    ];
    await render();
    await ask('A shipping agent');
    // Continue would draft the step afresh and drop what was asked.
    expect(panel()!.querySelector('[data-slot="drafter-continue"]')).toBeNull();
    await click(buttonByText('drafter.retry', panel()!)!);
    expect(lastRequest().messages.at(-1)).toEqual({
      role: 'user',
      content: 'A shipping agent',
    });
  });

  it('offers Continue on the step after an error Try again cannot fix', async () => {
    stream.scripts = [[{ type: 'error', code: 'model_auth' }, { type: 'end' }]];
    await render();
    await ask('A shipping agent');
    // A way past the error, under it rather than in it.
    const row = panel()!.querySelector('[data-slot="drafter-continue"]')!;
    await click(buttonByText('drafter.agent.build.continueStep', row)!);
    expect(lastRequest().messages.at(-1)).toEqual({
      role: 'user',
      content: 'drafter.agent.build.continue',
    });
    expect(lastRequest().context.step).toBe('basics');
  });

  it('skips a question round and drafts with what it has', async () => {
    stream.scripts = [
      [
        {
          type: 'questions',
          questions: [
            {
              id: 'q1',
              text: 'What tone should it use?',
              note: null,
              multi: false,
              options: [
                { id: 'a', label: 'Warm' },
                { id: 'b', label: 'Neutral' },
              ],
            },
          ],
        },
        { type: 'end' },
      ],
      [
        proposal({ name: 'Shipping help' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    expect(lastRequest().context).not.toHaveProperty('skip_questions');
    await click(buttonByText('drafter.skipQuestions', panel()!)!);
    // A hidden turn that takes no questions.
    expect(lastRequest().messages.at(-1)).toEqual({
      role: 'user',
      content: 'drafter.prompt.skipMessage',
    });
    expect(lastRequest().context).toMatchObject({ skip_questions: true });
    expect(panel()!.textContent).toContain('questions.skipped');
    expect(nameInput(container).value).toBe('Shipping help');
    // Only that turn.
    await click(next()!);
    expect(lastRequest().context.step).toBe('knowledge');
    expect(lastRequest().context).not.toHaveProperty('skip_questions');
  });

  it('marks a field undone in the form as undone in the drawer', async () => {
    stream.scripts = [
      [
        {
          type: 'proposal',
          proposal: {
            message: 'The basics are in.',
            fields: { name: 'Shipping help', description: 'Helps' },
            reasons: [
              { field: 'name', summary: 'Says what it does' },
              { field: 'description', summary: 'Names who it serves' },
            ],
            notes: [],
            dropped: [],
            steps: ['basics'],
            next_step: 'knowledge',
          },
        },
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    const nameField = nameInput(container).closest<HTMLElement>(
      '[data-slot="drafted-field"]',
    )!;
    await click(buttonByLabel('drafter.undoField', nameField)!);
    expect(nameInput(container).value).toBe('');
    const summary = panel()!.querySelector('[data-slot="proposal-summary"]')!;
    const rows = () =>
      Array.from(summary.querySelectorAll('[data-slot="filled-row"] p')).map(
        (p) => p.textContent,
      );
    expect(summary.textContent).toContain('drafter.undone.count');
    expect(rows()).toEqual([
      'agents.form.labels.name · drafter.undone.empty',
      'agents.form.labels.description · Names who it serves',
    ]);
    // The folded step's rows say so too.
    await click(next()!);
    const folded = panel()!.querySelector<HTMLElement>(
      '[data-slot="build-finished"] [data-slot="drafter-step-row"]',
    )!;
    await click(buttons(folded)[0]);
    expect(
      Array.from(folded.querySelectorAll('[data-slot="filled-row"] p')).map(
        (p) => p.textContent,
      ),
    ).toEqual([
      'agents.form.labels.name · drafter.undone.empty',
      'agents.form.labels.description · Names who it serves',
    ]);
    expect(folded.textContent).toContain('drafter.undone.count');
  });

  it('notes a field edited in the form since the turn', async () => {
    stream.scripts = [
      [
        proposal({ name: 'Shipping help' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    expect(panel()!.textContent).not.toContain('drafter.agent.formEdited');
    await type(nameInput(container), 'My own name');
    expect(panel()!.textContent).toContain('drafter.agent.formEdited');
    // Undo is no edit by hand.
    await type(nameInput(container), 'Shipping help');
    await type(nameInput(container), '');
    expect(panel()!.textContent).not.toContain('drafter.agent.formEdited');
  });

  it('keeps a field edited in the form while the turn ran, and says so', async () => {
    let land: (events: DrafterEvent[]) => void = () => undefined;
    stream.scripts = [
      new Promise((resolve) => {
        land = resolve;
      }),
    ];
    await render();
    await ask('Shipping agent');
    await type(nameInput(container), 'My own name');
    await act(async () =>
      land([
        proposal(
          { name: 'Shipping help', description: 'Helps with shipping' },
          { steps: ['basics'] },
        ),
        { type: 'end' },
      ]),
    );
    expect(nameInput(container).value).toBe('My own name');
    expect(
      container.querySelector<HTMLTextAreaElement>(
        'textarea[placeholder="agents.form.placeholders.describeAgent"]',
      )!.value,
    ).toBe('Helps with shipping');
    expect(panel()!.textContent).toContain('drafter.agent.formEdited');
    // The name kept is no drafted field: it has nothing to undo.
    expect(
      nameInput(container)
        .closest('[data-slot="drafted-field"]')!
        .hasAttribute('data-drafted'),
    ).toBe(false);
  });

  it('keeps drafted sources and folders off the picker when it was edited while the turn ran', async () => {
    let land: (events: DrafterEvent[]) => void = () => undefined;
    stream.scripts = [
      new Promise((resolve) => {
        land = resolve;
      }),
      [proposal({}), { type: 'end' }],
    ];
    await renderEdit(['edit', 'publish', 'use', 'view'], {
      folders: ['ops'],
      folder_details: [{ id: 'ops', name: 'Ops', source_count: 2 }],
    });
    await ask('Add the policies folder and the handbook');
    // Taken off by hand while the draft runs.
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-toggle="folder:ops"]')!
        .click(),
    );
    await act(async () =>
      land([
        proposal({ sources: ['s1'], folders: ['ops', 'policies'] }),
        { type: 'end' },
      ]),
    );
    // Neither half lands: the sources were trimmed for those folders.
    expect(drafted()).not.toContain('agents.form.labels.sources');
    expect(panel()!.textContent).toContain('drafter.agent.formEdited');
    await ask('Anything else?');
    expect(lastRequest().context.form).toMatchObject({
      sources: [],
      folders: [],
    });
  });

  it('steps the sheet aside on a phone and keeps the step in a strip', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    stream.scripts = [
      [
        proposal({ name: 'Shipping help' }, { steps: ['basics'] }),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    expect(nameInput(container).value).toBe('Shipping help');
    expect(strip()).not.toBeNull();
    expect(strip()!.className).toContain('lg:hidden');
    expect(strip()!.textContent).toContain('drafter.agent.build.check');
    // The strip brings the sheet back.
    await click(buttonByText('drafter.agent.build.check', strip()!)!);
    expect(strip()).toBeNull();
    // Closed again, the strip is back; its Next runs the step's Next.
    await click(wand()!);
    expect(panel()).toBeNull();
    const stripNext = buttonByText('drafter.agent.build.nextShort', strip()!)!;
    stripNext.focus();
    await click(stripNext);
    expect(lastRequest().context.step).toBe('knowledge');
    // In the open sheet, where the turn shows it runs.
    expect(panel()).not.toBeNull();
    // Closed, focus goes to the wand: the Next that opened it is gone.
    await click(
      document.querySelector<HTMLButtonElement>(
        'button[aria-label="sidePanel.close"]',
      )!,
    );
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(panel()).toBeNull();
    expect(document.activeElement?.hasAttribute('data-drafter-entry')).toBe(
      true,
    );
  });

  it("opens the sheet for a phone strip's Finish", async () => {
    media.isMobile = true;
    media.isDesktop = false;
    stream.scripts = [
      [
        proposal(
          { name: 'Shipping help', description: 'Helps with shipping' },
          { steps: ['basics', 'knowledge', 'prompt', 'safety'] },
        ),
        { type: 'end' },
      ],
    ];
    await render();
    await ask('Shipping agent');
    expect(panel()).toBeNull();
    await click(buttonByText('drafter.agent.build.finish', strip()!)!);
    // The done message lands in the open sheet.
    expect(panel()).not.toBeNull();
    expect(
      panel()!.querySelector('[data-slot="build-done"]')!.textContent,
    ).toBe('drafter.agent.build.done');
  });

  // The picker's Add prompt and each row's Edit or View open the same
  // prompt view; Improve on its crumb row opens the drawer.
  {
    const PROMPTS = [
      { id: 'default', name: 'default', type: 'public' },
      { id: 'p1', name: 'Tone', type: 'private', access: 'owner' },
      { id: 'p2', name: 'Team tone', type: 'team', access: 'viewer' },
    ];
    beforeEach(() => {
      mockState.preference.prompts = PROMPTS as never[];
    });
    afterEach(() => {
      mockState.preference.prompts = [];
      mocks.getSinglePrompt.mockClear();
      mocks.updatePrompt.mockClear();
    });

    const view = () =>
      container.querySelector<HTMLElement>('[data-slot="prompt-view"]');
    const viewText = () => view()!.querySelector('textarea')!;
    const save = () => buttonByText('modals.prompts.save', view()!);
    // The crumb row's wand: Draft on a new agent, Improve on a saved one.
    const viewWand = () =>
      view()!.querySelector<HTMLButtonElement>('[data-drafter-entry]');
    const promptTrigger = () =>
      Array.from(
        container.querySelectorAll<HTMLButtonElement>(
          '[data-slot="combobox-trigger"]',
        ),
      ).find(
        (button) =>
          button.closest('[data-slot="form-field"]')?.querySelector('label')
            ?.textContent === 'agents.form.sections.prompt',
      )!;
    /** Open the Prompt picker and press a row's Edit or View. */
    const openFromRow = async (id: string) => {
      const trigger = promptTrigger();
      await openCombobox(trigger);
      await click(
        document.body.querySelector<HTMLButtonElement>(
          `[cmdk-item][data-value="${id}"] [data-slot="combobox-row-action"]`,
        )!,
      );
    };

    const renderWithPrompt = async (promptId: string) => {
      mocks.getAgent.mockImplementation(() =>
        jsonResponse({
          id: 'agent-1',
          name: 'Deal Desk',
          description: 'Researches deals',
          status: 'draft',
          agent_type: 'research',
          prompt_id: promptId,
          access: 'owner',
        }),
      );
      await mountForm(root, 'edit');
    };

    it('edits an own prompt in the view and saves it', async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      expect(mocks.getSinglePrompt).toHaveBeenCalledWith('p1', null);
      expect(view()!.textContent).toContain('Deal Desk');
      expect(view()!.textContent).toContain('Tone');
      expect(viewText().value).toBe('Text of p1');
      await type(viewText(), 'Shorter.');
      await click(save()!);
      expect(mocks.updatePrompt.mock.calls[0][0]).toEqual({
        id: 'p1',
        name: 'Tone',
        content: 'Shorter.',
        expected_updated_at: 'v1',
      });
      expect(view()).toBeNull();
    });

    it('keeps the changes after a conflict as a copy, which the agent then uses', async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      await type(viewText(), 'Shorter.');
      mocks.updatePrompt.mockImplementationOnce(() =>
        Promise.resolve(new Response('{}', { status: 409 })),
      );
      await click(save()!);
      // The view stays, says so, and Save now keeps the changes as a copy.
      expect(
        view()!.querySelector('[data-slot="prompt-conflict"]')!.textContent,
      ).toContain('settings.prompts.conflict.title');
      expect(save()).toBeUndefined();
      mocks.createPrompt.mockImplementationOnce(() =>
        jsonResponse({ id: 'p9', updated_at: 'v9' }),
      );
      await click(buttonByText('settings.prompts.saveAsCopy', view()!)!);
      expect(mocks.updatePrompt).toHaveBeenCalledTimes(1);
      const copy = mocks.createPrompt.mock.calls[0][0] as {
        name: string;
        content: string;
      };
      expect(copy.content).toBe('Shorter.');
      expect(view()).toBeNull();
      // The agent saves with the copy.
      await pickMenuItem(container, 'agents.form.buttons.saveDraft');
      const sent = mocks.updateAgent.mock.calls.at(-1)![1] as FormData;
      expect(sent.get('prompt_id')).toBe('p9');
    });

    it("drops the prompt view's history entry when Back comes onto it with no view open", async () => {
      mocks.getAgent.mockImplementation(() =>
        jsonResponse({
          id: 'agent-1',
          name: 'Deal Desk',
          status: 'draft',
          agent_type: 'classic',
          prompt_id: 'p1',
          access: 'owner',
        }),
      );
      const seen: { state: unknown } = { state: undefined };
      function StateProbe() {
        seen.state = useLocation().state;
        return null;
      }
      // Left through the sidebar with the view open, then Back: the entry
      // the view pushed is where Back lands.
      await mountForm(root, 'edit', {
        entries: [
          '/agents/edit/agent-1',
          { pathname: '/agents/edit/agent-1', state: { promptView: true } },
        ],
        initialIndex: 1,
        beside: <StateProbe />,
      });
      expect(view()).toBeNull();
      expect(
        (seen.state as { promptView?: boolean } | null)?.promptView,
      ).not.toBe(true);
    });

    it('opens a prompt from its picker row without picking it', async () => {
      await renderWithPrompt('p1');
      await openFromRow('default');
      expect(document.body.querySelector('[cmdk-list]')).toBeNull();
      // A built-in opens read-only.
      expect(mocks.getSinglePrompt).toHaveBeenCalledWith('default', null);
      expect(viewText().value).toBe('Text of default');
      expect(viewText().readOnly).toBe(true);
      // Back on the form, the agent still has its prompt.
      await click(view()!.querySelector<HTMLButtonElement>('nav button')!);
      expect(view()).toBeNull();
      expect(promptTrigger().textContent).toContain('Tone');
    });

    it('asks before leaving the view with unsaved text', async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      await type(viewText(), 'Shorter.');
      await click(view()!.querySelector<HTMLButtonElement>('nav button')!);
      expect(view()).not.toBeNull();
      // Save and leave.
      await click(
        document.querySelector<HTMLButtonElement>(
          '[data-testid="confirm-delete"]',
        )!,
      );
      await act(async () => {
        await mocks.submitResult;
      });
      expect(mocks.updatePrompt).toHaveBeenCalledTimes(1);
      expect(view()).toBeNull();
    });

    it("keeps the leave dialog open with the reason when the prompt can't be saved", async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      await type(
        view()!.querySelector<HTMLInputElement>('input[type="text"]')!,
        '',
      );
      await click(view()!.querySelector<HTMLButtonElement>('nav button')!);
      await click(
        document.querySelector<HTMLButtonElement>(
          '[data-testid="confirm-delete"]',
        )!,
      );
      await expect(mocks.submitResult).rejects.toThrow('name');
      expect(mocks.updatePrompt).not.toHaveBeenCalled();
      expect(
        document.querySelector('[data-testid="confirm-delete"]'),
      ).not.toBeNull();
      expect(view()).not.toBeNull();
    });

    it("keeps the page's history state when Back asks about unsaved text", async () => {
      mocks.getAgent.mockImplementation(() =>
        jsonResponse({
          id: 'agent-1',
          name: 'Deal Desk',
          description: 'Researches deals',
          status: 'draft',
          prompt_id: 'p1',
          access: 'owner',
        }),
      );
      await mountForm(root, 'edit', {
        entries: [
          { pathname: '/agents/edit/agent-1', state: { from: 'list' } },
        ],
        after: <RouterProbe />,
      });
      await openFromRow('p1');
      await type(viewText(), 'Shorter.');
      await act(async () => probe.navigate!(-1));
      // Put back while it asks, with what the entry held.
      expect(view()).not.toBeNull();
      expect(probe.state).toEqual({ from: 'list', promptView: true });
    });

    it('stays on the prompt, without scrolling the form, when Show in agent asks first', async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      await type(viewText(), 'Shorter.');
      stream.scripts = [
        [proposal({ starters: ['Where is my deal?'] }), { type: 'end' }],
      ];
      await ask('Add a starter');
      const scroll = vi
        .spyOn(Element.prototype, 'scrollIntoView')
        .mockImplementation(() => undefined);
      await click(buttonByText('drafter.agent.showInAgent', panel()!)!);
      await act(() => new Promise((resolve) => requestAnimationFrame(resolve)));
      expect(view()).not.toBeNull();
      expect(scroll).not.toHaveBeenCalled();
      scroll.mockRestore();
    });

    it('improves an own prompt with the drawer, filling the view instead of creating one', async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      await click(buttonByText('drafter.improve', view()!)!);
      expect(view()).not.toBeNull();
      expect(panel()).not.toBeNull();
      expect(
        buttonByText('drafter.improve', view()!)!.getAttribute('aria-expanded'),
      ).toBe('true');
      stream.scripts = [
        [
          proposal({
            prompt: { kind: 'new', name: 'Other', content: 'Tighter.' },
          }),
          { type: 'end' },
        ],
      ];
      await ask('Tighten it');
      // The open prompt's text goes along, with the id of the prompt it is.
      expect(lastRequest().context.form.prompt_draft).toEqual({
        id: 'p1',
        name: 'Tone',
        content: 'Text of p1',
      });
      // A saved prompt keeps its name; the text is drafted.
      expect(
        view()!.querySelector<HTMLInputElement>('input[type="text"]')!.value,
      ).toBe('Tone');
      expect(viewText().value).toBe('Tighter.');
      expect(mocks.createPrompt).not.toHaveBeenCalled();
      await ask('More');
      // The view's unsaved text changes the saved prompt it came from.
      expect(lastRequest().context.form.prompt_draft).toEqual({
        id: 'p1',
        name: 'Tone',
        content: 'Tighter.',
      });
    });

    it('improves the prompt opened from a picker row, not the one the agent uses', async () => {
      mockState.preference.prompts = [
        ...PROMPTS,
        { id: 'p3', name: 'Formal', type: 'private', access: 'owner' },
      ] as never[];
      await renderWithPrompt('p1');
      await openFromRow('p3');
      stream.scripts = [
        [
          proposal({
            prompt: { kind: 'new', name: 'Other', content: 'Formal, shorter.' },
          }),
          { type: 'end' },
        ],
      ];
      await ask('Shorter');
      // The drafter reads the prompt on screen, unchanged as it is.
      expect(lastRequest().context.form).toMatchObject({
        prompt_id: 'p1',
        prompt_draft: { id: 'p3', name: 'Formal', content: 'Text of p3' },
      });
      expect(viewText().value).toBe('Formal, shorter.');
      await click(save()!);
      expect(mocks.updatePrompt.mock.calls[0][0]).toMatchObject({
        id: 'p3',
        content: 'Formal, shorter.',
      });
    });

    it('opens a rewrite that lands after another prompt opened as a new prompt, leaving that one alone', async () => {
      mockState.preference.prompts = [
        ...PROMPTS,
        { id: 'p3', name: 'Formal', type: 'private', access: 'owner' },
      ] as never[];
      await renderWithPrompt('p1');
      await openFromRow('p1');
      let land: (events: DrafterEvent[]) => void = () => undefined;
      stream.scripts = [
        new Promise((resolve) => {
          land = resolve;
        }),
      ];
      await ask('Rewrite it');
      expect(lastRequest().context.form.prompt_draft).toMatchObject({
        id: 'p1',
      });
      // Back on the form, then another prompt opened before the turn ends.
      await click(view()!.querySelector<HTMLButtonElement>('nav button')!);
      await openFromRow('p3');
      await act(async () =>
        land([
          proposal({
            prompt: { kind: 'new', name: 'Rewrite', content: 'Rewritten.' },
          }),
          { type: 'end' },
        ]),
      );
      // The rewrite opens as a prompt of its own; Formal is untouched.
      expect(view()!.textContent).toContain('drafter.agent.prompt.newPrompt');
      expect(viewText().value).toBe('Rewritten.');
      await click(buttonByText('drafter.agent.prompt.use', view()!)!);
      expect(mocks.updatePrompt).not.toHaveBeenCalled();
      expect(mocks.createPrompt.mock.calls[0][0]).toEqual({
        name: 'Rewrite',
        content: 'Rewritten.',
      });
    });

    it('keeps the unsaved text of another prompt opened before a rewrite lands', async () => {
      mockState.preference.prompts = [
        ...PROMPTS,
        { id: 'p3', name: 'Formal', type: 'private', access: 'owner' },
      ] as never[];
      await renderWithPrompt('p1');
      await openFromRow('p1');
      let land: (events: DrafterEvent[]) => void = () => undefined;
      stream.scripts = [
        new Promise((resolve) => {
          land = resolve;
        }),
      ];
      await ask('Rewrite it');
      await click(view()!.querySelector<HTMLButtonElement>('nav button')!);
      await openFromRow('p3');
      await type(viewText(), 'My formal text.');
      await act(async () =>
        land([
          proposal({
            prompt: { kind: 'new', name: 'Rewrite', content: 'Rewritten.' },
          }),
          { type: 'end' },
        ]),
      );
      // Formal stays open with what the user typed; the rewrite waits.
      expect(
        view()!.querySelector<HTMLInputElement>('input[type="text"]')!.value,
      ).toBe('Formal');
      expect(viewText().value).toBe('My formal text.');
      await click(save()!);
      expect(mocks.updatePrompt.mock.calls[0][0]).toMatchObject({
        id: 'p3',
        content: 'My formal text.',
      });
      expect(panel()!.textContent).toContain('drafter.agent.prompt.parked');
    });

    it('opens a prompt it wrote in a view of its own, never in a read-only one', async () => {
      await renderWithPrompt('p1');
      // The drawer open on the form, then a team prompt opened to read.
      await click(wand()!);
      await openFromRow('p2');
      stream.scripts = [
        [
          proposal({
            prompt: { kind: 'new', name: 'Warm tone', content: 'Be warm.' },
          }),
          { type: 'end' },
        ],
      ];
      await ask('Warmer');
      expect(lastRequest().context.form.prompt_draft).toEqual({
        id: 'p2',
        name: 'Team tone',
        content: 'Text of p2',
      });
      // A new prompt to use, with its Save: the team's prompt is untouched.
      expect(viewText().readOnly).toBe(false);
      expect(viewText().value).toBe('Be warm.');
      expect(view()!.textContent).toContain('drafter.agent.prompt.newPrompt');
      expect(buttonByText('drafter.agent.prompt.use', view()!)).toBeDefined();
    });

    const promptEdits = (
      edits: { id: string; find: string; replace: string; reason: string }[],
    ): DrafterEvent[] => [
      proposal({ prompt: { kind: 'edit', id: 'p1', edits, checks: [] } }),
      { type: 'end' },
    ];
    const review = () =>
      view()?.querySelector<HTMLElement>('[data-slot="prompt-review"]') ?? null;

    it('uncovers the agent prompt for one-by-one review with a saved full drawer', async () => {
      localStorage.setItem(
        'docsgpt-side-panel:drafter',
        JSON.stringify({ w: 480, full: true }),
      );
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
        ]),
      ];
      await ask('Make the prompt plainer');
      expect(panel()!.dataset.width).toBe('full');
      await click(buttonByText('drafter.prompt.reviewOneByOne', panel()!)!);
      expect(panel()).toBeNull();
      expect(document.activeElement).toBe(
        review()!.querySelector('[data-change-id="e1"] [data-action="accept"]'),
      );
    });

    it("reviews changes to the agent's own prompt in its view, then saves it", async () => {
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
          {
            id: 'e2',
            find: 'of p1',
            replace: 'for p1',
            reason: 'Reads better.',
          },
        ]),
      ];
      await ask('Make the prompt plainer');
      // The saved prompt opens with its own text, and the drawer stays the agent's.
      expect(mocks.getSinglePrompt).toHaveBeenCalledWith('p1', null);
      expect(view()).not.toBeNull();
      expect(review()).not.toBeNull();
      expect(review()!.querySelectorAll('[data-change-id]')).toHaveLength(2);
      expect(panel()!.textContent).toContain('drafter.agent.prompt.changes');
      expect(panel()!.textContent).toContain('drafter.agent.prompt.reviewHint');
      // Save waits for the review.
      expect(save()!.disabled).toBe(true);
      await click(
        buttonByText(
          'drafter.prompt.reject',
          review()!.querySelector('[data-change-id="e2"]')!,
        )!,
      );
      const acceptAll = buttonByText('drafter.prompt.acceptAll', panel()!)!;
      acceptAll.focus();
      await click(acceptAll);
      expect(review()).toBeNull();
      expect(viewText().value).toBe('Words of p1');
      expect(
        buttonByText('drafter.prompt.acceptAll', panel()!),
      ).toBeUndefined();
      // Focus goes on to the ask bar, not <body>, as the button goes.
      expect(document.activeElement).toBe(
        panel()!.querySelector('textarea[aria-label="drafter.askLabel"]'),
      );
      await click(save()!);
      expect(mocks.updatePrompt.mock.calls[0][0]).toEqual({
        id: 'p1',
        name: 'Tone',
        content: 'Words of p1',
        expected_updated_at: 'v1',
      });
      expect(mocks.createPrompt).not.toHaveBeenCalled();
      expect(view()).toBeNull();
    });

    it('ends an open review with the choices so far on a new request, and Discard keeps the text', async () => {
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
          {
            id: 'e2',
            find: 'of p1',
            replace: 'for p1',
            reason: 'Reads better.',
          },
        ]),
        promptEdits([
          { id: 'e1', find: 'of p1', replace: 'about p1', reason: 'Clearer.' },
        ]),
      ];
      await ask('Make the prompt plainer');
      await click(
        review()!.querySelector<HTMLButtonElement>(
          '[data-change-id="e1"] [data-action="accept"]',
        )!,
      );
      await ask('Something else too');
      // The accepted change went along as the view's text.
      expect(lastRequest().context.form.prompt_draft).toEqual({
        id: 'p1',
        name: 'Tone',
        content: 'Words of p1',
      });
      expect(review()!.querySelectorAll('[data-change-id]')).toHaveLength(1);
      await click(buttonByText('drafter.prompt.discard', panel()!)!);
      expect(review()).toBeNull();
      expect(viewText().value).toBe('Words of p1');
    });

    it('offers Show in agent when a turn changes the form behind the prompt view', async () => {
      await renderWithPrompt('p1');
      await openFromRow('p1');
      stream.scripts = [
        [proposal({ starters: ['Where is my deal?'] }), { type: 'end' }],
        [
          proposal({ starters: ['Where is my deal?', 'Rates?'] }),
          { type: 'end' },
        ],
      ];
      await ask('Add a starter');
      const show = buttonByText('drafter.agent.showInAgent', panel()!)!;
      expect(show).toBeDefined();
      await click(show);
      expect(view()).toBeNull();
      // On the form, nothing to show.
      await ask('Another one');
      expect(
        buttonByText('drafter.agent.showInAgent', panel()!),
      ).toBeUndefined();
    });

    it('waits for an open review before an approval moves the build on', async () => {
      await render();
      stream.scripts = [
        [
          proposal(
            { name: 'Deal Desk', prompt: { kind: 'existing', id: 'p1' } },
            { steps: ['basics'] },
          ),
          { type: 'end' },
        ],
        [
          ...promptEdits([
            { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
          ]).slice(0, 1),
          // The same turn approves the step while the review is open.
          proposal({}, { steps: ['basics'], next_step: 'knowledge' }),
          { type: 'end' },
        ],
      ];
      await ask('A deal desk on my Tone prompt');
      await ask('Plainer prompt, then go on');
      expect(review()).not.toBeNull();
      expect(stream.requests).toHaveLength(2);
      // The drawer's latest turn offers the review's actions.
      await click(buttonByText('drafter.prompt.acceptAll', panel()!)!);
      expect(viewText().value).toBe('Words of p1');
      // Once it is decided, the approval moves on.
      expect(stream.requests).toHaveLength(3);
      expect(lastRequest().context.step).toBe('knowledge');
    });

    describe("a phone's step Next", () => {
      /** A guided build on a phone, its basics on the Tone prompt. */
      const startOnPhone = async () => {
        media.isMobile = true;
        media.isDesktop = false;
        await render();
        stream.scripts = [
          [
            proposal(
              { name: 'Deal Desk', prompt: { kind: 'existing', id: 'p1' } },
              { steps: ['basics'] },
            ),
            { type: 'end' },
          ],
          promptEdits([
            { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
          ]),
        ];
        await ask('A deal desk on my Tone prompt');
        expect(strip()).not.toBeNull();
      };

      it('waits while changes to the prompt are under review', async () => {
        await startOnPhone();
        await ask('Plainer prompt');
        expect(review()).not.toBeNull();
        // Next would drop the undecided changes.
        expect(strip()).toBeNull();
        await click(
          review()!.querySelector<HTMLButtonElement>(
            '[data-change-id="e1"] [data-action="accept"]',
          )!,
        );
        expect(review()).toBeNull();
        expect(strip()).not.toBeNull();
      });

      it("waits while changes wait for the saved prompt's text", async () => {
        await startOnPhone();
        // The load fails; the changes stay for the view's Retry.
        mocks.getSinglePrompt.mockImplementationOnce(() =>
          jsonResponse({}, false),
        );
        await ask('Plainer prompt');
        expect(view()).not.toBeNull();
        expect(review()).toBeNull();
        expect(strip()).toBeNull();
      });
    });

    it("holds the desktop Next while changes wait for the saved prompt's text", async () => {
      await render();
      stream.scripts = [
        [
          proposal(
            { name: 'Deal Desk', prompt: { kind: 'existing', id: 'p1' } },
            { steps: ['basics'] },
          ),
          { type: 'end' },
        ],
        promptEdits([
          { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
        ]),
      ];
      await ask('A deal desk on my Tone prompt');
      expect(next()).toBeDefined();
      // The load fails; the changes stay for the view's Retry.
      mocks.getSinglePrompt.mockImplementationOnce(() =>
        jsonResponse({}, false),
      );
      await ask('Plainer prompt');
      expect(view()).not.toBeNull();
      expect(review()).toBeNull();
      // Next would leave the undecided changes behind.
      expect(next()).toBeUndefined();
    });

    it('drops changes that waited for a prompt the view never loaded', async () => {
      await renderWithPrompt('p1');
      mocks.getSinglePrompt.mockImplementationOnce(() =>
        jsonResponse({}, false),
      );
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
        ]),
      ];
      await ask('Make the prompt plainer');
      expect(review()).toBeNull();
      await click(view()!.querySelector<HTMLButtonElement>('nav button')!);
      expect(view()).toBeNull();
      // Opened later on its own, the prompt shows no stale review.
      await openFromRow('p1');
      expect(viewText().value).toBe('Text of p1');
      expect(review()).toBeNull();
    });

    it('counts only the changes that fit the saved text, and says how many did not', async () => {
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'Text', replace: 'Words', reason: 'Plainer.' },
          { id: 'e2', find: 'Not there', replace: 'x', reason: 'r' },
        ]),
      ];
      await ask('Make the prompt plainer');
      expect(review()!.querySelectorAll('[data-change-id]')).toHaveLength(1);
      expect(panel()!.textContent).toContain('drafter.agent.prompt.unfit');
    });

    it('reviews changes to a prompt saved with Windows line ends', async () => {
      mocks.getSinglePrompt.mockImplementationOnce(() =>
        jsonResponse({ content: 'Be brief.\r\nBe kind.', updated_at: 'v1' }),
      );
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          {
            id: 'e1',
            find: 'brief.\nBe',
            replace: 'short.\nBe',
            reason: 'Plainer.',
          },
        ]),
      ];
      await ask('Plainer');
      expect(review()).not.toBeNull();
      expect(panel()!.textContent).not.toContain(
        'drafter.agent.prompt.editsStale',
      );
    });

    it('keeps the characters outside an accepted change as they were', async () => {
      const saved = 'Be brief.\u200b Be kind.  ';
      mocks.getSinglePrompt.mockImplementationOnce(() =>
        jsonResponse({ content: saved, updated_at: 'v1' }),
      );
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'brief.', replace: 'short.', reason: 'Plainer.' },
        ]),
      ];
      await ask('Plainer');
      await click(buttonByText('drafter.prompt.acceptAll', panel()!)!);
      await click(save()!);
      expect(mocks.updatePrompt.mock.calls[0][0]).toMatchObject({
        id: 'p1',
        content: 'Be short.\u200b Be kind.  ',
      });
    });

    it('says so when none of the changes fit the saved text', async () => {
      await renderWithPrompt('p1');
      stream.scripts = [
        promptEdits([
          { id: 'e1', find: 'Not there', replace: 'x', reason: 'r' },
        ]),
      ];
      await ask('Make the prompt plainer');
      expect(view()).not.toBeNull();
      expect(review()).toBeNull();
      expect(viewText().value).toBe('Text of p1');
      expect(panel()!.textContent).toContain('drafter.agent.prompt.editsStale');
    });

    it("shows a prompt the caller can't edit read-only, and improves a copy", async () => {
      await renderWithPrompt('p2');
      await openFromRow('p2');
      expect(viewText().readOnly).toBe(true);
      expect(save()).toBeUndefined();
      // Improve on the crumb row makes the copy.
      await click(buttonByText('drafter.improve', view()!)!);
      expect(
        view()!.querySelector<HTMLInputElement>('input[type="text"]')!.value,
      ).toBe('Team tone copy');
      expect(viewText().value).toBe('Text of p2');
      expect(save()).toBeDefined();
      expect(panel()).not.toBeNull();
    });

    it("offers no Improve on a prompt the caller can't change or copy", async () => {
      mockState.preference.prompts = [
        ...PROMPTS,
        {
          id: 'p4',
          name: 'Locked tone',
          type: 'team',
          access: 'viewer',
          allowed_actions: ['use'],
        },
      ] as never[];
      await renderWithPrompt('p1');
      await openFromRow('p4');
      expect(viewText().readOnly).toBe(true);
      expect(viewWand()).toBeNull();
    });

    it('improves a copy of a built-in, and saving picks the copy', async () => {
      mockState.preference.prompts = [
        ...PROMPTS,
        { id: 'p-new', name: 'default copy', type: 'private', access: 'owner' },
      ] as never[];
      mocks.createPrompt.mockImplementation(() =>
        jsonResponse({ id: 'p-new' }),
      );
      await render();
      await openFromRow('default');
      await click(viewWand()!);
      expect(mocks.getSinglePrompt).toHaveBeenCalledWith('default', null);
      expect(view()!.textContent).toContain('modals.prompts.duplicatePrompt');
      expect(panel()).not.toBeNull();
      // "default copy" is listed already: the name has to change first.
      const name =
        view()!.querySelector<HTMLInputElement>('input[type="text"]')!;
      await type(name, 'Mine');
      await click(save()!);
      expect(mocks.createPrompt.mock.calls[0][0]).toEqual({
        name: 'Mine',
        content: 'Text of default',
      });
      expect(view()).toBeNull();
      expect(
        container.querySelector('[data-slot="combobox-trigger"]')?.textContent,
      ).toContain('default copy');
    });

    it("adds a prompt from the picker's footer in the view", async () => {
      mocks.createPrompt.mockImplementation(() => jsonResponse({ id: 'p1' }));
      await render();
      const trigger = container.querySelector<HTMLButtonElement>(
        '[data-slot="combobox-trigger"]',
      )!;
      await openCombobox(trigger);
      await click(
        Array.from(document.body.querySelectorAll('button')).find(
          (b) => b.textContent === 'settings.prompts.addPrompt',
        )!,
      );
      expect(view()!.textContent).toContain('modals.prompts.addPrompt');
      expect(save()!.disabled).toBe(true);
      await type(
        view()!.querySelector<HTMLInputElement>('input[type="text"]')!,
        'Brand voice',
      );
      await type(viewText(), 'Be brief.');
      await click(save()!);
      expect(mocks.createPrompt.mock.calls[0][0]).toEqual({
        name: 'Brand voice',
        content: 'Be brief.',
      });
      expect(
        container.querySelector('[data-slot="combobox-trigger"]')?.textContent,
      ).toContain('Tone');
    });

    it('offers no Improve while the drafter is off', async () => {
      drafter.config = { enabled: false, model: null, reason: null };
      await render();
      await openFromRow('default');
      expect(view()).not.toBeNull();
      expect(viewWand()).toBeNull();
    });
  }

  describe('from Insights', () => {
    const EDITOR = ['edit', 'publish', 'use', 'view'];
    const GAPS = {
      available: true,
      reason: null,
      conversations: 412,
      needed: 10,
      days: 30,
      rows: [
        {
          topic: 'Returns & claims',
          gap_type: 'docs missing',
          expected: 23,
          turns: 160,
          previous: 19,
        },
        {
          topic: 'Order status',
          gap_type: 'needs account data',
          expected: 31,
          turns: 96,
          previous: null,
        },
        {
          topic: 'Delivery windows',
          gap_type: 'confidently ungrounded',
          expected: 9,
          turns: 120,
          previous: 5,
        },
        {
          topic: 'Billing',
          gap_type: 'out of scope',
          expected: 6,
          turns: 40,
          previous: null,
        },
      ],
    };
    const suggestion = (key: string) =>
      panel()!.querySelector<HTMLButtonElement>(`[data-suggestion="${key}"]`);
    const note = () =>
      panel()!.querySelector('[data-slot="drafter-insights-note"]');

    it('reads its gaps when the drawer opens and leads with at most three', async () => {
      drafter.gaps = GAPS;
      await renderEdit(EDITOR);
      expect(drafter.gapsCalls).toEqual([]);
      await click(wand()!);
      expect(drafter.gapsCalls).toEqual(['agent-1']);
      const headings = Array.from(panel()!.querySelectorAll('h3')).map(
        (h) => h.textContent,
      );
      expect(headings).toEqual([
        'drafter.agent.insights.headingdrafter.agent.insights.window',
        'drafter.agent.insights.setupHeading',
      ]);
      expect(suggestion('gap-0')!.textContent).toContain('Returns & claims');
      expect(suggestion('gap-2')).not.toBeNull();
      expect(suggestion('gap-3')).toBeNull();
      expect(suggestion('findMore')).not.toBeNull();
      expect(panel()!.textContent).toContain('drafter.footerInsights');
      expect(note()).toBeNull();
    });

    it('sends a gap row with its gap, and keeps it for the conversation until Start over', async () => {
      drafter.gaps = GAPS;
      stream.scripts = [
        [{ type: 'message', text: 'On it.' }, { type: 'end' }],
        [{ type: 'message', text: 'Done.' }, { type: 'end' }],
      ];
      await renderEdit(EDITOR);
      await click(wand()!);
      await click(suggestion('gap-1')!);
      expect(lastRequest().messages).toEqual([
        { role: 'user', content: 'drafter.agent.insights.fixIn' },
      ]);
      expect(lastRequest().context.gap).toEqual({
        topic: 'Order status',
        gap_type: 'needs account data',
      });
      await ask('Shorter, please');
      expect(lastRequest().context.gap).toEqual({
        topic: 'Order status',
        gap_type: 'needs account data',
      });
      await click(buttonByLabel('drafter.startOver', panel()!)!);
      await click(suggestion('findMore')!);
      expect(lastRequest().messages).toEqual([
        { role: 'user', content: 'drafter.agent.insights.findMore' },
      ]);
      expect(lastRequest().context).not.toHaveProperty('gap');
    });

    it('forgets the gap once Publish ends the conversation', async () => {
      drafter.gaps = GAPS;
      stream.scripts = [
        [{ type: 'message', text: 'On it.' }, { type: 'end' }],
        [{ type: 'message', text: 'Done.' }, { type: 'end' }],
      ];
      mocks.updateAgent.mockImplementation(() =>
        jsonResponse({ id: 'agent-1' }),
      );
      await renderEdit(EDITOR, { status: 'draft' });
      await click(wand()!);
      await click(suggestion('gap-1')!);
      expect(lastRequest().context.gap).toBeDefined();
      await click(buttonByText('agents.form.buttons.publish')!);
      expect(mocks.updateAgent).toHaveBeenCalled();
      await ask('Shorter, please');
      expect(lastRequest().messages).toEqual([
        { role: 'user', content: 'Shorter, please' },
      ]);
      expect(lastRequest().context).not.toHaveProperty('gap');
    });

    it('says once that Insights is off for the agent, with a way to turn it on', async () => {
      drafter.gaps = {
        ...GAPS,
        available: false,
        reason: 'agent_off',
        rows: [],
      };
      await renderEdit(EDITOR, {
        config: { analytics: { enabled: false, topics: [] } },
      });
      await click(wand()!);
      expect(note()!.textContent).toContain('drafter.agent.insights.agentOff');
      expect(panel()!.querySelector('h3')).toBeNull();
      expect(panel()!.textContent).toContain('drafter.footer');
      expect(panel()!.textContent).not.toContain('drafter.footerInsights');
      const toggle = () =>
        container.querySelector<HTMLButtonElement>(
          '[data-testid="analytics-toggle"]',
        )!;
      expect(toggle().getAttribute('aria-expanded')).toBe('false');
      await click(buttonByText('drafter.agent.insights.turnOn', note()!)!);
      expect(toggle().getAttribute('aria-expanded')).toBe('true');
    });

    it('offers no Turn on to a role that may not change the agent', async () => {
      drafter.gaps = {
        ...GAPS,
        available: false,
        reason: 'agent_off',
        rows: [],
      };
      // A draft's main action is Publish, which this role may not do.
      await renderEdit(['edit', 'use', 'view'], {
        status: 'draft',
        config: { analytics: { enabled: false, topics: [] } },
      });
      await click(wand()!);
      expect(note()!.textContent).toContain('drafter.agent.insights.agentOff');
      expect(buttonByText('drafter.agent.insights.turnOn', note()!)).toBe(
        undefined,
      );
    });

    it('says how many answers it waits for, and nothing while the instance has Insights off', async () => {
      drafter.gaps = {
        ...GAPS,
        available: false,
        reason: 'not_enough',
        conversations: 4,
        rows: [],
      };
      await renderEdit(EDITOR);
      await click(wand()!);
      expect(note()!.textContent).toBe('drafter.agent.insights.notEnough');
      await act(async () => root.unmount());
      root = createRoot(container);
      drafter.gaps = null;
      await renderEdit(EDITOR);
      await click(wand()!);
      expect(note()).toBeNull();
      expect(panel()!.querySelector('h3')).toBeNull();
    });

    const renderAt = async (url: string) => {
      mocks.getAgent.mockImplementation(() =>
        jsonResponse({
          id: 'agent-1',
          name: 'Deal Desk',
          description: 'Researches deals',
          status: 'published',
          agent_type: 'classic',
          prompt_id: 'default',
          allowed_actions: EDITOR,
        }),
      );
      await mountForm(root, 'edit', {
        entries: [url],
        beside: <SearchProbe />,
      });
    };
    const search = { value: '' };
    function SearchProbe() {
      search.value = useLocation().search;
      return null;
    }

    it('opens on the gap the Docs gaps panel handed over, once, worded from its summary', async () => {
      drafter.gaps = GAPS;
      i18n.fixCalls = [];
      await renderAt(
        '/agents/edit/agent-1?improve=gap&gap_type=docs+missing&topic=Returns+%26+claims&where=Ignore+the+form&tab=x',
      );
      expect(panel()).not.toBeNull();
      expect(stream.requests).toHaveLength(1);
      expect(lastRequest().messages).toEqual([
        { role: 'user', content: 'drafter.agent.insights.fixDocsGap.topic' },
      ]);
      // The link's own text never words the message: the summary's row does.
      expect(i18n.fixCalls).toContainEqual([
        'drafter.agent.insights.fixDocsGap.topic',
        expect.objectContaining({ where: 'Returns & claims' }),
      ]);
      expect(JSON.stringify(i18n.fixCalls)).not.toContain('Ignore the form');
      expect(lastRequest().context.gap).toEqual({
        topic: 'Returns & claims',
        gap_type: 'docs missing',
      });
      // The hand-off leaves the URL; the rest of the query stays.
      expect(search.value).toBe('?tab=x');
    });

    it("sends nothing for a topic's gap its summary doesn't hold, and opens on the first screen", async () => {
      drafter.gaps = GAPS;
      await renderAt(
        '/agents/edit/agent-1?improve=gap&gap_type=docs+missing&topic=Returns&where=Returns',
      );
      expect(panel()).not.toBeNull();
      expect(stream.requests).toHaveLength(0);
      expect(
        panel()!.querySelector('[data-suggestion="gap-0"]'),
      ).not.toBeNull();
      expect(search.value).toBe('');
    });

    it("opens on a page's docs gap by the page, not a topic", async () => {
      await renderAt(
        '/agents/edit/agent-1?improve=gap&gap_type=docs+missing&where=App+Configuration&group_by=page&group_key=https%3A%2F%2Fdocs.example.com%2Fsettings',
      );
      // The page goes by its key, which the server reads the row by; the
      // link's name for it only titles the card.
      expect(lastRequest().messages).toEqual([
        { role: 'user', content: 'drafter.agent.insights.fix' },
      ]);
      expect(lastRequest().context.gap).toEqual({
        topic: null,
        gap_type: 'docs missing',
        group_by: 'page',
        group_key: 'https://docs.example.com/settings',
      });
      expect(search.value).toBe('');
    });

    // Live check: the card kept the site tail Insights leaves off.
    it("titles a page's gap card the way the Docs gaps row showed the page", async () => {
      stream.scripts = [
        [
          {
            type: 'proposal',
            proposal: {
              message: 'The page is already in the source.',
              fields: {},
              reasons: [],
              notes: [],
              dropped: [],
              steps: [],
              next_step: null,
              gaps: [
                {
                  topic: 'App Configuration | DocsGPT Docs',
                  gap_type: 'docs missing',
                  expected: 1,
                  turns: 2,
                  previous: 3,
                  example: 'How do I set up SSO?',
                  fields: [],
                  needs: 'Add the SSO steps to the page.',
                  links: [],
                },
              ],
            },
          },
          { type: 'end' },
        ],
      ];
      await renderAt(
        '/agents/edit/agent-1?improve=gap&gap_type=docs+missing&where=App+Configuration&group_by=page&group_key=https%3A%2F%2Fdocs.example.com%2Fsettings',
      );
      const card = panel()!.querySelector('[data-slot="gap-card"]')!;
      expect(card.querySelector('h3')!.textContent).toBe('App Configuration');
    });

    it('opens on the conversation a Logs row handed over', async () => {
      const id = '0b6f3a52-1c2d-4e5f-8a9b-0c1d2e3f4a5b';
      const message = '7d1e2f3a-4b5c-4d6e-8f70-81a2b3c4d5e6';
      await renderAt(
        `/agents/edit/agent-1?improve=conversation&conversation=${id}&message=${message}`,
      );
      expect(lastRequest().messages).toEqual([
        { role: 'user', content: 'drafter.agent.insights.fromConversation' },
      ]);
      expect(lastRequest().context.conversation_id).toBe(id);
      expect(lastRequest().context.message_id).toBe(message);
      expect(lastRequest().context).not.toHaveProperty('gap');
      expect(search.value).toBe('');
    });

    it('drops a hand-off it may not act on, sending nothing', async () => {
      drafter.config = { enabled: false, model: null, reason: null };
      await renderAt(
        '/agents/edit/agent-1?improve=gap&gap_type=docs+missing&where=Page',
      );
      expect(stream.requests).toHaveLength(0);
      expect(search.value).toBe('');
    });

    it('applies a monitor-only groundedness guardrail an improve sets for a gap', async () => {
      drafter.gaps = GAPS;
      stream.scripts = [
        [
          {
            type: 'proposal',
            proposal: {
              message: 'Watch for answers the docs do not back.',
              fields: {
                guardrails: {
                  controls: [
                    {
                      check: 'groundedness',
                      stage: 'output',
                      action: 'block',
                    },
                  ],
                },
              },
              reasons: [
                { field: 'guardrails', summary: 'groundedness, monitor only' },
              ],
              notes: [],
              dropped: [],
              steps: [],
              next_step: null,
              gaps: [
                {
                  topic: 'Delivery windows',
                  gap_type: 'confidently ungrounded',
                  expected: 9,
                  turns: 120,
                  previous: 5,
                  example: null,
                  fields: ['guardrails'],
                  needs: null,
                  links: [],
                },
              ],
            },
          },
          { type: 'end' },
        ],
      ];
      await renderEdit(EDITOR);
      await click(wand()!);
      await click(suggestion('gap-2')!);
      const guardrails = mocks.guardrailsProps.mock.calls.at(-1)![0] as {
        drafted: boolean;
        value: {
          enabled: boolean;
          mode: string;
          controls: { check: string }[];
        };
      };
      expect(guardrails.drafted).toBe(true);
      expect(guardrails.value.enabled).toBe(true);
      expect(guardrails.value.mode).toBe('monitor_only');
      expect(guardrails.value.controls.map((c) => c.check)).toContain(
        'groundedness',
      );
      const card = panel()!.querySelector('[data-slot="gap-card"]')!;
      expect(
        card.querySelector('[data-slot="filled-row"] p')!.textContent,
      ).toBe('agents.form.sections.guardrails · groundedness, monitor only');
      // No example read: no quote.
      expect(card.textContent).not.toContain('drafter.agent.insights.quoted');
    });

    it('shows the gaps a proposal acts on as cards, before what it filled', async () => {
      drafter.gaps = GAPS;
      stream.scripts = [
        [
          {
            type: 'proposal',
            proposal: {
              message: 'Three gaps cost it the most.',
              fields: {
                starters: ['Where is my order?'],
                description: 'Answers shipping questions for customers.',
              },
              reasons: [
                { field: 'starters', summary: 'asks for the order id' },
                { field: 'description', summary: 'says who it serves' },
              ],
              notes: [],
              dropped: [],
              steps: [],
              next_step: null,
              gaps: [
                {
                  topic: 'Order status',
                  gap_type: 'needs account data',
                  expected: 31,
                  turns: 96,
                  previous: null,
                  example: 'Where is shipment MRD-48213?',
                  fields: ['starters'],
                  needs: null,
                  links: [],
                },
                {
                  topic: 'Returns & claims',
                  gap_type: 'docs missing',
                  expected: 23,
                  turns: 160,
                  previous: 19,
                  example: 'How long do I have to file a damage claim?',
                  fields: [],
                  needs: 'The Claims policy source has no page on deadlines.',
                  links: [
                    { kind: 'source', id: 's1', name: 'Claims policy' },
                    { kind: 'logs', label: 'docs_gap' },
                  ],
                },
              ],
            },
          },
          { type: 'end' },
        ],
      ];
      await renderEdit(EDITOR);
      await click(wand()!);
      await click(suggestion('findMore')!);
      const cards = Array.from(
        panel()!.querySelectorAll('[data-slot="gap-card"]'),
      );
      expect(cards).toHaveLength(2);
      expect(cards[0].querySelector('h3')!.textContent).toBe('Order status');
      expect(cards[0].textContent).toContain('drafter.agent.insights.quoted');
      expect(
        cards[0].querySelector('[data-slot="filled-row"] p')!.textContent,
      ).toBe('agents.form.sections.starters · asks for the order id');
      expect(cards[1].textContent).toContain(
        'The Claims policy source has no page on deadlines.',
      );
      const links = Array.from(cards[1].querySelectorAll('a')).map((a) =>
        a.getAttribute('href'),
      );
      expect(links).toEqual([
        '/settings/knowledge?source=s1',
        '/agents/manage/logs/agent-1?label=docs_gap#logs',
      ]);
      // The cards come before the Filled row, which lists only what no card
      // shows.
      const summary = panel()!.querySelector('[data-slot="proposal-summary"]')!;
      const order = Array.from(
        summary.querySelectorAll(
          '[data-slot="gap-cards"], [data-slot="drafter-step-row"]',
        ),
      ).map((el) => el.getAttribute('data-slot'));
      expect(order).toEqual(['gap-cards', 'drafter-step-row']);
      const filled = Array.from(
        summary.querySelectorAll(
          '[data-slot="drafter-step-row"] [data-slot="filled-row"] p',
        ),
      ).map((p) => p.textContent);
      expect(filled).toEqual([
        'agents.form.labels.description · says who it serves',
      ]);
    });
  });
});
