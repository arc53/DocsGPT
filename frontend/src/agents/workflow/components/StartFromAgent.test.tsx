import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type { Agent } from '../../types';
import type { Model } from '../../../models/types';

const media = vi.hoisted(() => ({ isMobile: false, isDesktop: true }));
vi.mock('../../../hooks', () => ({
  useMediaQuery: () => media,
  useDarkTheme: () => [false, () => undefined],
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values && ('name' in values || 'count' in values)
        ? `${key}:${[values.name, values.count].filter((v) => v !== undefined).join('|')}`
        : key,
  }),
}));

const store = vi.hoisted(() => ({
  state: {} as Record<string, unknown>,
  dispatch: vi.fn(),
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => selector(store.state),
  useDispatch: () => store.dispatch,
}));

const service = vi.hoisted(() => ({ getAgents: vi.fn() }));
vi.mock('../../../api/services/userService', () => ({ default: service }));

// The overwrite confirm, as its title and its two buttons while open.
vi.mock('../../../modals/ConfirmationModal', () => ({
  default: ({
    message,
    description,
    modalState,
    submitLabel,
    handleSubmit,
    handleCancel,
  }: {
    message: string;
    description?: string;
    modalState: string;
    submitLabel: string;
    handleSubmit: () => void;
    handleCancel?: () => void;
  }) =>
    modalState === 'ACTIVE' ? (
      <div data-testid="confirm">
        <p>{message}</p>
        <p>{description}</p>
        <button type="button" onClick={() => handleSubmit()}>
          {submitLabel}
        </button>
        <button type="button" onClick={() => handleCancel?.()}>
          cancel
        </button>
      </div>
    ) : null,
}));

import preferenceReducer from '../../../preferences/preferenceSlice';
import { setRequestWorkspace } from '../../../workspace/requestWorkspace';
import workspaceReducer, {
  switchWorkspace,
} from '../../../workspace/workspaceSlice';
import StartFromAgent from './StartFromAgent';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const agent = (fields: Partial<Agent>): Agent => ({
  id: 'a1',
  name: 'Support Assistant',
  description: '',
  image: '',
  source: 's1',
  sources: [],
  folders: [],
  chunks: '6',
  retriever: '',
  prompt_id: '',
  tools: [],
  agent_type: 'classic',
  status: 'published',
  ...fields,
});

const SUPPORT = agent({});
const HR = agent({
  id: 'a2',
  name: 'HR Policy Bot',
  source: '',
  prompt_id: 'p1',
  sources: ['s2'],
  tools: ['t1'],
  agent_type: 'research',
  default_model_id: 'm1',
  json_schema: { type: 'object' },
});
const TRIAGE = agent({
  id: 'w1',
  name: 'Helpdesk Triage',
  agent_type: 'workflow',
  workflow: 'wf1',
});
const TEAMMATE = agent({
  id: 'a3',
  name: "Lena's bot",
  prompt_id: 'p9',
  tools: ['t9'],
});

const MODELS = [
  { id: 'm1', provider: 'openai', display_name: 'One' },
] as Model[];
const TOOLS = [
  { id: 't1', name: 'search', display_name: 'Search', status: true },
] as never[];

type Copy = (patch: Record<string, unknown>, schemaText: string) => void;

describe('StartFromAgent', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    service.getAgents.mockReset();
    store.dispatch.mockClear();
    store.state = {
      preference: {
        token: 'tok',
        agents: [SUPPORT, HR, TRIAGE, TEAMMATE],
        prompts: [
          { id: 'default', name: 'default', type: 'public' },
          { id: 'p1', name: 'People policy', type: 'private' },
        ],
        sourceDocs: [
          { id: 's1', name: 'Help center' },
          { id: 's2', name: 'Handbook' },
        ],
      },
      folders: {
        tree: {
          items: [],
          loaded: true,
          loading: false,
          failed: false,
          latestRequestId: null,
          removedParents: {},
        },
      },
      workspace: workspaceReducer(undefined, { type: 'init' }),
    };
    setRequestWorkspace('personal', 0);
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const BLANK = {
    agent_type: 'classic',
    model_id: 'm1',
    system_prompt: '',
    prompt_id: null,
    sources: [],
    tools: [],
  };

  const render = async ({
    config = BLANK as Record<string, unknown>,
    requested = false,
    onRequestedChange = vi.fn(),
    onCopy = vi.fn<Copy>(),
  } = {}) => {
    await act(async () =>
      root.render(
        <StartFromAgent
          config={config}
          requested={requested}
          onRequestedChange={onRequestedChange}
          availableTools={TOOLS}
          availableModels={MODELS}
          onCopy={onCopy}
        />,
      ),
    );
    return { onCopy, onRequestedChange };
  };

  // A switch as the slices and the workspace listener take it.
  const switchTo = (id: string) => {
    const action = switchWorkspace(id, { reason: 'lost' });
    const workspace = workspaceReducer(store.state.workspace as never, action);
    store.state = {
      ...store.state,
      preference: preferenceReducer(store.state.preference as never, action),
      workspace,
    };
    setRequestWorkspace(workspace.current, workspace.epoch);
  };

  const trigger = () =>
    container.querySelector<HTMLButtonElement>(
      '[data-slot="combobox-trigger"]',
    );
  const openPicker = () =>
    act(async () => {
      trigger()!.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger()!.click();
    });
  const rows = () =>
    Array.from(document.body.querySelectorAll<HTMLElement>('[cmdk-item]'));
  const row = (value: string) =>
    rows().find((item) => item.getAttribute('data-value') === value)!;
  const button = (text: string) =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button'),
    ).find((item) => item.textContent === text);

  it("offers the caller's classic agents on a new step, each with what it would copy", async () => {
    await render();
    expect(container.textContent).toContain(
      'agents.workflow.builder.fromAgent.title',
    );
    expect(container.textContent).toContain(
      'agents.workflow.builder.fromAgent.description',
    );
    expect(trigger()!.textContent).toContain(
      'agents.workflow.builder.fromAgent.placeholder',
    );
    await openPicker();
    expect(rows().map((item) => item.getAttribute('data-value'))).toEqual([
      'a1',
      'a2',
      'a3',
    ]);
    const hr = row('a2').textContent!;
    expect(hr).toContain('HR Policy Bot');
    expect(hr).toContain('agents.form.agentTypes.research');
    expect(hr).toContain('People policy');
    expect(hr).toContain('agents.workflow.builder.fromAgent.sources:1');
    expect(hr).toContain('agents.workflow.builder.fromAgent.tools:1');
    expect(row('a1').textContent).toContain('default');
  });

  it('counts a source the agent lists twice once', async () => {
    (store.state.preference as { agents: Agent[] }).agents = [
      agent({ source: 's1', sources: ['s1', 's2'] }),
    ];
    await render();
    await openPicker();
    expect(row('a1').textContent).toContain(
      'agents.workflow.builder.fromAgent.sources:2',
    );
  });

  it('names each agent by its own type', async () => {
    (store.state.preference as { agents: Agent[] }).agents = [
      agent({ id: 'a1', agent_type: 'agentic' }),
      agent({ id: 'a2', agent_type: 'react' }),
      agent({ id: 'a3', agent_type: '' }),
    ];
    await render();
    await openPicker();
    expect(row('a1').textContent).toContain('agents.form.agentTypes.agentic');
    expect(row('a2').textContent).toContain('agents.form.agentTypes.react');
    expect(row('a3').textContent).toContain('agents.form.agentTypes.classic');
  });

  it('copies the picked agent onto a blank step at once, its prompt by reference', async () => {
    const { onCopy } = await render();
    await openPicker();
    await act(async () => row('a2').click());
    expect(document.querySelector('[data-testid="confirm"]')).toBeNull();
    expect(onCopy).toHaveBeenCalledWith(
      {
        prompt_id: 'p1',
        sources: ['s2'],
        folders: [],
        tools: ['t1'],
        agent_type: 'research',
        model_id: 'm1',
        llm_name: 'openai',
        json_schema: { type: 'object' },
      },
      '{\n  "type": "object"\n}',
    );
    // A full copy needs no word.
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('is not shown on a step that already has settings', async () => {
    await render({ config: { ...BLANK, system_prompt: 'Route it.' } });
    expect(trigger()).toBeNull();
    expect(container.textContent).not.toContain('fromAgent.title');
  });

  it('opens from the node menu and asks before it replaces what the step has', async () => {
    const { onCopy, onRequestedChange } = await render({
      config: { ...BLANK, system_prompt: 'Route it.' },
      requested: true,
    });
    expect(trigger()).not.toBeNull();
    // Opened for the pick, without another click.
    expect(rows().length).toBe(3);
    await act(async () => row('a1').click());
    const confirm = document.querySelector('[data-testid="confirm"]')!;
    expect(confirm.textContent).toContain(
      'agents.workflow.builder.fromAgent.confirmTitle:Support Assistant',
    );
    expect(confirm.textContent).toContain(
      'agents.workflow.builder.fromAgent.confirmDescription',
    );
    expect(onCopy).not.toHaveBeenCalled();
    expect(onRequestedChange).toHaveBeenCalledWith(false);
    await act(async () =>
      button('agents.workflow.builder.fromAgent.confirmSubmit')!.click(),
    );
    expect(onCopy).toHaveBeenCalledWith(
      expect.objectContaining({ prompt_id: 'default', sources: ['s1'] }),
      '',
    );
  });

  it('copies nothing when the replace is cancelled', async () => {
    const { onCopy } = await render({
      config: { ...BLANK, tools: ['t1'] },
      requested: true,
    });
    await act(async () => row('a1').click());
    await act(async () => button('cancel')!.click());
    expect(onCopy).not.toHaveBeenCalled();
    expect(document.querySelector('[data-testid="confirm"]')).toBeNull();
  });

  it("says what it couldn't copy: a prompt the caller can't attach and items they can't use", async () => {
    const { onCopy } = await render();
    await openPicker();
    await act(async () => row('a3').click());
    const patch = onCopy.mock.calls[0][0];
    expect('prompt_id' in patch).toBe(false);
    expect(patch.tools).toEqual([]);
    const notice = container.querySelector('[role="alert"]')!;
    expect(notice.textContent).toContain(
      "agents.workflow.builder.fromAgent.promptKept:Lena's bot",
    );
    expect(notice.textContent).toContain(
      "agents.workflow.builder.fromAgent.leftOut:Lena's bot|1",
    );
  });

  it('loads the agents when the list has not been read yet', async () => {
    (store.state.preference as Record<string, unknown>).agents = null;
    service.getAgents.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve([SUPPORT]),
    });
    await render();
    await act(async () => undefined);
    expect(service.getAgents).toHaveBeenCalledWith('tok');
    expect(store.dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ payload: [SUPPORT] }),
    );
  });

  it('says the list is loading, not that there are no agents', async () => {
    (store.state.preference as Record<string, unknown>).agents = null;
    service.getAgents.mockReturnValue(new Promise(() => undefined));
    await render();
    await openPicker();
    const list = document.body.querySelector('[cmdk-empty]')!;
    expect(list.textContent).toBe('loading');
    expect(container.querySelector('[data-slot="empty-state"]')).toBeNull();
  });

  it('says a failed load, with Retry that loads again', async () => {
    (store.state.preference as Record<string, unknown>).agents = null;
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    service.getAgents.mockResolvedValueOnce({ ok: false });
    await render();
    await act(async () => undefined);
    const error = container.querySelector<HTMLElement>(
      '[data-slot="empty-state"]',
    )!;
    expect(error.getAttribute('role')).toBe('alert');
    expect(error.textContent).toContain(
      'agents.workflow.builder.fromAgent.loadError',
    );
    service.getAgents.mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve([SUPPORT]),
    });
    await act(async () => button('retry')!.click());
    expect(service.getAgents).toHaveBeenCalledTimes(2);
    expect(store.dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ payload: [SUPPORT] }),
    );
    expect(container.querySelector('[data-slot="empty-state"]')).toBeNull();
  });

  it("loads the new workspace's agents after a switch, not the old one's load error", async () => {
    (store.state.preference as Record<string, unknown>).agents = null;
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    service.getAgents.mockResolvedValueOnce({ ok: false });
    await render();
    await act(async () => undefined);
    expect(container.querySelector('[data-slot="empty-state"]')).not.toBeNull();
    switchTo('team-1');
    service.getAgents.mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve([HR]),
    });
    await render();
    await act(async () => undefined);
    expect(service.getAgents).toHaveBeenCalledTimes(2);
    expect(store.dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ payload: [HR] }),
    );
    expect(container.querySelector('[data-slot="empty-state"]')).toBeNull();
  });

  it("loads the new workspace's agents when a switch comes while the old load is out", async () => {
    (store.state.preference as Record<string, unknown>).agents = null;
    let answerOld: (value: unknown) => void = () => undefined;
    service.getAgents.mockReturnValueOnce(
      new Promise((resolve) => {
        answerOld = resolve;
      }),
    );
    await render();
    switchTo('team-1');
    service.getAgents.mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve([HR]),
    });
    await render();
    await act(async () => undefined);
    expect(service.getAgents).toHaveBeenCalledTimes(2);
    expect(store.dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ payload: [HR] }),
    );
    // The old answer is dropped.
    await act(async () =>
      answerOld({ ok: true, json: () => Promise.resolve([SUPPORT]) }),
    );
    expect(store.dispatch).not.toHaveBeenCalledWith(
      expect.objectContaining({ payload: [SUPPORT] }),
    );
  });
});
