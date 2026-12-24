import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

// The caller's role in the current workspace (null reads as Personal).
const mockWorkspace: { role: string | null } = { role: null };
vi.mock('react-redux', () => ({
  useDispatch: () => vi.fn(),
  useSelector: (selector: { name?: string }) =>
    selector.name === 'selectWorkflowLimits'
      ? api.limits
      : selector.name === 'selectToken'
        ? 'token'
        : selector.name === 'selectWorkspaceRoleOrNull'
          ? mockWorkspace.role
          : [],
}));

const mockT = (key: string) => key;
const mockI18n = { language: 'en' };
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: mockT, i18n: mockI18n }),
  Trans: ({ i18nKey }: { i18nKey: string }) => <>{i18nKey}</>,
}));

// The node React Flow reports as measured, and the canvas's pans.
const flowState = vi.hoisted(() => ({
  node: null as Record<string, unknown> | null,
  setViewport: vi.fn(),
}));
// The canvas as one button per node, so a test can select one.
vi.mock('reactflow', () => {
  const noop = () => undefined;
  const flow = {
    fitView: noop,
    getViewport: () => ({ x: 0, y: 0, zoom: 1 }),
    getNode: () => flowState.node,
    setViewport: (...a: unknown[]) => flowState.setViewport(...a),
    screenToFlowPosition: (p: unknown) => p,
    project: (p: unknown) => p,
    setCenter: noop,
    zoomIn: noop,
    zoomOut: noop,
    getNodes: () => [],
    getEdges: () => [],
  };
  type FlowNode = { id: string };
  return {
    default: ({
      nodes,
      onNodeClick,
      children,
    }: {
      nodes: FlowNode[];
      onNodeClick: (event: unknown, node: FlowNode) => void;
      children?: React.ReactNode;
    }) => (
      // React Flow's own renderer class: the builder reads canvas keys by it.
      <div
        data-testid="canvas"
        ref={(el) => el?.classList.add('react-flow__renderer')}
      >
        {nodes.map((node) => (
          <button
            key={node.id}
            type="button"
            data-node={node.id}
            onClick={(event) => onNodeClick(event, node)}
          >
            {node.id}
          </button>
        ))}
        {children}
      </div>
    ),
    ReactFlowProvider: ({ children }: { children: React.ReactNode }) => (
      <>{children}</>
    ),
    Background: () => null,
    useReactFlow: () => flow,
    addEdge: (_e: unknown, edges: unknown) => edges,
    applyEdgeChanges: (_c: unknown, edges: unknown) => edges,
    applyNodeChanges: (_c: unknown, nodes: unknown) => nodes,
  };
});
vi.mock('reactflow/dist/style.css', () => ({}));

// The leave confirm, drawn as its message while it is open.
vi.mock('../../modals/ConfirmationModal', () => ({
  default: ({
    message,
    modalState,
  }: {
    message: string;
    modalState: string;
  }) =>
    modalState === 'ACTIVE' ? <p data-testid="confirm">{message}</p> : null,
}));
// Every Access details dialog drawn: the desktop builder's and the phone
// stand-in's.
const dialogs = vi.hoisted(() => ({ props: [] as Record<string, unknown>[] }));
vi.mock('../../modals/AgentDetailsModal', () => ({
  default: (props: Record<string, unknown>) => {
    dialogs.props.push(props);
    return null;
  },
}));
// The sponsor confirmation, as a button that agrees.
vi.mock('../components/SponsorConfirmModal', () => ({
  default: ({
    confirmation,
    onConfirm,
  }: {
    confirmation: { resources: { key: string }[] } | null;
    onConfirm: (keys: string[]) => void;
  }) =>
    confirmation ? (
      <button
        type="button"
        data-testid="confirm-sponsor"
        onClick={() => onConfirm(confirmation.resources.map((r) => r.key))}
      />
    ) : null,
}));
vi.mock('../../teams/ShareToTeamModal', () => ({ default: () => null }));
vi.mock('../components/KnowledgePicker', () => ({ default: () => null }));
vi.mock('../components/ToolsPicker', () => ({ default: () => null }));
vi.mock('../components/AgentPreviewSheet', () => ({
  default: (props: React.PropsWithChildren<{ open: boolean }>) =>
    props.open ? props.children : null,
}));
vi.mock('./WorkflowPreview', () => ({ default: vi.fn(() => null) }));
// One add button per palette type.
vi.mock('./NodePalette', () => ({
  default: ({ onAdd }: { onAdd: (type: string) => void }) => (
    <>
      {[
        'agent',
        'end',
        'note',
        'state',
        'condition',
        'ask_person',
        'code',
        'loop',
      ].map((type) => (
        <button
          key={type}
          type="button"
          data-add={type}
          onClick={() => onAdd(type)}
        >
          add {type}
        </button>
      ))}
    </>
  ),
}));
// The canvas toolbar's props (its Undo and Redo) are read, not drawn.
const controls = vi.hoisted(() => ({
  props: null as Record<string, unknown> | null,
}));
vi.mock('./CanvasControls', () => ({
  default: (props: Record<string, unknown>) => {
    controls.props = props;
    return null;
  },
}));
// The node panel's own props (its lead and extra menu items) are read, not drawn.
const nodePanel = vi.hoisted(() => ({
  props: null as Record<string, unknown> | null,
}));
vi.mock('./panels/NodePanel', () => ({
  default: (props: { children: React.ReactNode }) => {
    nodePanel.props = props;
    return (
      <div data-testid="node-panel" data-slot="side-panel">
        {props.children}
      </div>
    );
  },
}));
const panel = vi.hoisted(() => ({
  props: null as Record<string, unknown> | null,
}));
// The node's Tools picker, as its trigger and its footer's Go to Tools link.
vi.mock('./panels/AgentPanel', () => ({
  default: (props: Record<string, unknown>) => {
    panel.props = props;
    return (
      <>
        <button type="button" role="combobox" data-testid="tools-picker">
          tools
        </button>
        <a
          href="/settings/tools"
          data-testid="go-to-tools"
          onClick={(event) => {
            (props.onNavigateAway as (e: unknown) => void)?.(event);
            if (!event.defaultPrevented) event.preventDefault();
          }}
        >
          go
        </a>
      </>
    );
  },
}));
const sheet = vi.hoisted(() => ({
  props: null as Record<string, unknown> | null,
}));
vi.mock('./components/WorkflowDetailsSheet', () => ({
  default: (props: Record<string, unknown>) => {
    sheet.props = props;
    return null;
  },
}));

const ok = (body: unknown) =>
  Promise.resolve({ ok: true, json: () => Promise.resolve(body) });

const AGENT = {
  id: 'a1',
  name: 'Renewal desk',
  agent_type: 'workflow',
  workflow: 'w1',
  allowed_actions: ['view', 'edit', 'publish', 'delete'],
  config: {},
};
const workflowWith = (agentData: Record<string, unknown>) => ({
  workflow: { name: 'Renewal desk', description: '' },
  nodes: [
    { id: 'start', type: 'start', title: 'Start', position: { x: 0, y: 0 } },
    {
      id: 'agent',
      type: 'agent',
      title: 'Agent',
      position: { x: 0, y: 100 },
      data: agentData,
    },
    { id: 'end', type: 'end', title: 'End', position: { x: 0, y: 200 } },
  ],
  edges: [
    { id: 'e1', source: 'start', target: 'agent' },
    { id: 'e2', source: 'agent', target: 'end' },
  ],
});
const api = vi.hoisted(() => ({
  limits: { visits: 50, fileNodes: 50 },
  workflow: null as unknown,
  tools: [] as unknown[],
  agentStatus: undefined as string | undefined,
  agentExtra: {} as Record<string, unknown>,
  getWorkflow: vi.fn(),
  createAgent: vi.fn(),
  updateAgent: vi.fn(),
}));
vi.mock('../../api/services/userService', () => ({
  default: {
    getAgent: () =>
      ok({
        ...AGENT,
        ...(api.agentStatus ? { status: api.agentStatus } : {}),
        ...api.agentExtra,
      }),
    createAgent: (...a: unknown[]) => api.createAgent(...a),
    updateAgent: (...a: unknown[]) => api.updateAgent(...a),
    getUserTools: () => ok({ tools: api.tools }),
    getWorkflow: (...a: unknown[]) => api.getWorkflow(...a),
  },
}));
const modelList = vi.hoisted(() => ({
  defaultId: 'm1' as string | null,
  hidden: [] as unknown[],
}));
const MODEL = {
  id: 'm1',
  value: 'm1',
  provider: 'openai',
  display_name: 'Model one',
  context_window: 128000,
  supported_attachment_types: [],
  supports_tools: true,
  supports_structured_output: true,
  supports_streaming: true,
};
vi.mock('../../api/services/modelService', () => ({
  default: {
    getModels: () =>
      ok({
        models: [MODEL],
        hidden_models: modelList.hidden,
        default_model_id: modelList.defaultId,
      }),
    transformModels: (models: unknown[]) => models,
  },
}));

import WorkflowBuilder from './WorkflowBuilder';
import WorkflowPreview from './WorkflowPreview';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('WorkflowBuilder canvas', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    api.limits = { visits: 50, fileNodes: 50 };
    modelList.defaultId = 'm1';
    modelList.hidden = [];
    api.workflow = workflowWith({
      model_id: 'm1',
      llm_name: 'openai',
      prompt_template: 'Hi',
    });
    api.tools = [];
    api.agentStatus = undefined;
    api.agentExtra = {};
    api.getWorkflow
      .mockReset()
      .mockImplementation(() => ok({ success: true, data: api.workflow }));
    api.createAgent.mockReset();
    api.updateAgent.mockReset().mockImplementation(() => ok({ id: 'a1' }));
    vi.mocked(WorkflowPreview).mockClear();
    panel.props = null;
    nodePanel.props = null;
    controls.props = null;
    sheet.props = null;
    dialogs.props = [];
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (path = '/agents/workflow/edit/a1') => {
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route
              path="/agents/workflow/edit/:agentId"
              element={<WorkflowBuilder />}
            />
            <Route
              path="/agents/manage/workflow/new"
              element={<WorkflowBuilder />}
            />
          </Routes>
        </MemoryRouter>,
      );
    });
    await act(async () => undefined);
  };

  const nodeButton = (id: string) =>
    container.querySelector<HTMLButtonElement>(`[data-node="${id}"]`);
  const select = async (id: string) => act(async () => nodeButton(id)!.click());
  const press = async (target: EventTarget, init: KeyboardEventInit) =>
    act(async () => {
      target.dispatchEvent(
        new KeyboardEvent('keydown', { bubbles: true, ...init }),
      );
    });

  describe('shortcuts', () => {
    // A modal or popover over the canvas (Add tool, a picker) owns its keys:
    // Backspace on one of its buttons must not delete the selected node.
    it.each([['dialog'], ['alertdialog'], ['listbox'], ['menu']])(
      'ignores Delete, Backspace and undo from inside a %s',
      async (role) => {
        await render();
        await select('end');
        const layer = document.createElement('div');
        layer.setAttribute('role', role);
        const button = document.createElement('button');
        layer.appendChild(button);
        document.body.appendChild(layer);

        await press(button, { key: 'Backspace' });
        await press(button, { key: 'Delete' });
        expect(nodeButton('end')).not.toBeNull();

        // The canvas itself still deletes and undoes.
        await press(document.body, { key: 'Backspace' });
        expect(nodeButton('end')).toBeNull();
        await press(button, { key: 'z', ctrlKey: true });
        expect(nodeButton('end')).toBeNull();
        await press(document.body, { key: 'z', ctrlKey: true });
        expect(nodeButton('end')).not.toBeNull();
      },
    );
  });

  describe('Delete and Backspace', () => {
    // Focus on a control in the node panel (the Tools picker's trigger once
    // a tool is picked, a link) or elsewhere off the canvas is not the
    // canvas: the key must not delete the selected node.
    it.each([['tools-picker'], ['go-to-tools']])(
      'leave the selected node alone from the panel %s',
      async (testId) => {
        await render();
        await select('agent');
        const control = container.querySelector<HTMLElement>(
          `[data-testid="${testId}"]`,
        )!;
        await press(control, { key: 'Backspace' });
        await press(control, { key: 'Delete' });
        expect(nodeButton('agent')).not.toBeNull();
      },
    );

    it('leave the selected node alone from a button off the canvas', async () => {
      await render();
      await select('end');
      await press(container.querySelector('[data-add="agent"]')!, {
        key: 'Delete',
      });
      expect(nodeButton('end')).not.toBeNull();
    });

    it('delete the selected node from the canvas or the page', async () => {
      await render();
      await select('end');
      await press(nodeButton('end')!, { key: 'Delete' });
      expect(nodeButton('end')).toBeNull();
      await select('agent');
      await press(document.body, { key: 'Backspace' });
      expect(nodeButton('agent')).toBeNull();
    });
  });

  it('disables adding and deleting steps while the panel covers the canvas', async () => {
    // Exercise the real resize controls and palette together.
    const palette = await import('./NodePalette');
    const config = await import('./panels/NodePanel');
    const realPalette = await vi.importActual<typeof palette>('./NodePalette');
    const realConfig =
      await vi.importActual<typeof config>('./panels/NodePanel');
    const pills = vi
      .spyOn(palette, 'default')
      .mockImplementation(realPalette.default);
    const panel = vi
      .spyOn(config, 'default')
      .mockImplementation(realConfig.default);
    const key = 'docsgpt-side-panel:workflow-node';
    const control = (name: string) =>
      container.querySelector<HTMLButtonElement>(
        `[aria-label="sidePanel.${name}"]`,
      )!;
    try {
      localStorage.setItem(key, JSON.stringify({ w: 480, full: true }));
      await render();
      await select('end');
      const add =
        container.querySelector<HTMLButtonElement>('button[draggable]')!;
      expect(add.disabled).toBe(true);
      expect(add.getAttribute('draggable')).toBe('false');
      await act(async () => add.click());
      expect(container.querySelectorAll('[data-node]')).toHaveLength(3);
      await press(document.body, { key: 'Delete' });
      await press(document.body, { key: 'Backspace' });
      expect(nodeButton('end')).not.toBeNull();

      await act(async () => control('collapse').click());
      expect(add.disabled).toBe(false);
      expect(add.getAttribute('draggable')).toBe('true');
      // A focused palette button becomes disabled as the panel covers the canvas.
      add.focus();
      await act(async () => control('expand').click());
      expect(add.disabled).toBe(true);
      expect(document.activeElement).toBe(
        container.querySelector('[data-slot="side-panel"]'),
      );
      await act(async () => control('close').click());
      expect(add.disabled).toBe(false);
      await act(async () => add.click());
      expect(container.querySelectorAll('[data-node]')).toHaveLength(4);
    } finally {
      localStorage.removeItem(key);
      pills.mockRestore();
      panel.mockRestore();
    }
  });

  it('tells the step panel about hidden models and never offers one for a run', async () => {
    modelList.hidden = [{ ...MODEL, id: 'old', value: 'old', hidden: true }];
    await render();
    await select('agent');
    expect(
      (panel.props!.availableModels as { id: string }[]).map((m) => m.id),
    ).toEqual(['m1', 'old']);
    await act(async () =>
      [...container.querySelectorAll('button')]
        .find((b) => b.textContent === 'agents.form.sections.preview')!
        .click(),
    );
    expect(
      vi
        .mocked(WorkflowPreview)
        .mock.lastCall?.[0].runModels.map((model) => model.id),
    ).toEqual(['m1']);
  });

  describe('a node without a model', () => {
    beforeEach(() => {
      api.workflow = workflowWith({ prompt_template: 'Hi' });
    });

    it.each([null, 'removed', 'docsgpt-local'])(
      'does not fill an existing or new step from the first option with server default %s',
      async (defaultId) => {
        modelList.defaultId = defaultId;
        await render();
        await select('agent');
        const config = () =>
          (panel.props!.node as { data: { config: Record<string, unknown> } })
            .data.config;
        expect(config().model_id).toBeFalsy();
        expect(config().llm_name).toBeFalsy();
        await act(async () =>
          container
            .querySelector<HTMLButtonElement>('[data-add="agent"]')!
            .click(),
        );
        const added = container.querySelector<HTMLButtonElement>(
          '[data-node^="agent_"]',
        )!;
        await act(async () => added.click());
        expect(config().model_id).toBeFalsy();
        expect(config().llm_name).toBeFalsy();
      },
    );

    it('preserves a saved step model even when the list no longer offers it', async () => {
      api.workflow = workflowWith({
        model_id: 'docsgpt-local',
        llm_name: 'docsgpt',
        prompt_template: 'Hi',
      });
      await render();
      await select('agent');
      const node = panel.props!.node as {
        data: { config: Record<string, unknown> };
      };
      expect(node.data.config.model_id).toBe('docsgpt-local');
    });

    it('gets the default model on select without marking the workflow changed', async () => {
      await render();
      expect(container.textContent).not.toContain(
        'agents.workflow.builder.unsavedChanges',
      );
      await select('agent');
      const node = panel.props!.node as {
        data: { config: Record<string, unknown> };
      };
      expect(node.data.config.model_id).toBe('m1');
      expect(container.textContent).not.toContain(
        'agents.workflow.builder.unsavedChanges',
      );
      const saveButton = [...container.querySelectorAll('button')].find(
        (button) => button.textContent === 'agents.form.buttons.save',
      );
      expect(saveButton?.disabled).toBe(true);
    });

    // Older nodes carry a provider, or an empty model, before the prompt.
    it.each([
      [{ llm_name: 'openai', prompt_template: 'Hi' }],
      [{ model_id: '', llm_name: '', prompt_template: 'Hi' }],
    ])(
      'reads an older node %j as unchanged once selected',
      async (agentData) => {
        api.workflow = workflowWith(agentData);
        await render();
        await select('agent');
        const node = panel.props!.node as {
          data: { config: Record<string, unknown> };
        };
        expect(node.data.config.model_id).toBe('m1');
        expect(container.textContent).not.toContain(
          'agents.workflow.builder.unsavedChanges',
        );
        await act(async () =>
          container
            .querySelector<HTMLAnchorElement>('[data-testid="go-to-tools"]')!
            .click(),
        );
        expect(container.querySelector('[data-testid="confirm"]')).toBeNull();
      },
    );

    it('saves the filled model and stays saved afterwards', async () => {
      await render();
      await select('agent');
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: 'Answers renewals',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      const sent = JSON.parse(form.get('workflow_graph') as string) as {
        nodes: { id: string; data: Record<string, unknown> }[];
      };
      expect(sent.nodes.find((n) => n.id === 'agent')!.data.model_id).toBe(
        'm1',
      );
      expect(container.textContent).not.toContain(
        'agents.workflow.builder.unsavedChanges',
      );
    });
  });

  describe('the description', () => {
    const saveWith = async (description: string) => {
      await render();
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description,
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
      return api.updateAgent.mock.calls.at(-1)![1] as FormData;
    };

    it('sends what the user typed', async () => {
      const form = await saveWith('Answers renewals');
      expect(form.get('description')).toBe('Answers renewals');
    });

    // A made-up English one is not what the user typed; a workflow
    // agent's description may be blank, so clearing it saves.
    it('sends a blank description as blank', async () => {
      const form = await saveWith('');
      expect(form.get('description')).toBe('');
    });
  });

  describe('a refused save', () => {
    const saveAndRead = async (status: number, body: unknown) => {
      api.updateAgent.mockImplementation(
        async () =>
          new Response(JSON.stringify(body), {
            status,
            headers: { 'Content-Type': 'application/json' },
          }),
      );
      await render();
      const onOpenChange = sheet.props!.onOpenChange as (o: boolean) => void;
      await act(async () => onOpenChange(true));
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: '',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
      return sheet.props!.errors as string[];
    };

    it('says what the caller may not run with their access', async () => {
      const errors = await saveAndRead(403, {
        code: 'sponsor_not_allowed',
        resources: [{ key: 'tool:t1', type: 'tool', id: 't1', name: 'Jira' }],
      });
      expect(errors).toEqual(['agents.form.sponsors.notAllowed']);
    });

    it('says a confirmation is outdated', async () => {
      const errors = await saveAndRead(400, {
        code: 'sponsor_confirmation_unexpected',
      });
      expect(errors).toEqual(['agents.form.sponsors.confirmationOutdated']);
    });

    it("gives the server's own message", async () => {
      const errors = await saveAndRead(400, { message: 'Bad graph' });
      expect(errors).toEqual(['Bad graph']);
    });
  });

  describe('the node Tools picker', () => {
    it('offers the tools a node can run, workflow-only ones included', async () => {
      api.tools = [
        { id: 'own', name: 'brave' },
        {
          id: 'doc',
          name: 'read_document',
          builtin: true,
          workflow_only: true,
        },
        { id: 'job', name: 'check_job', builtin: true },
        {
          id: 'shared',
          name: 'brave',
          access: 'viewer',
          allowed_actions: ['use'],
        },
      ];
      await render();
      await select('agent');
      const tools = panel.props!.availableTools as { id: string }[];
      expect(tools.map((tool) => tool.id)).toEqual(['own', 'doc']);
    });
  });

  // The notice's Remove for a stopped tool, with the node's panel open:
  // the panel edits from the selected node, so it must not hand the tool
  // back on the next edit.
  describe("a stopped tool removed while its node's panel is open", () => {
    beforeEach(() => {
      api.workflow = {
        ...workflowWith({
          model_id: 'm1',
          llm_name: 'openai',
          prompt_template: 'Hi',
          tools: ['t1', 't2'],
        }),
        resource_states: [
          {
            key: 'tool:t1',
            type: 'tool',
            id: 't1',
            name: 'Jira',
            state: 'stopped',
            reason: 'connection_removed',
          },
        ],
      };
    });

    const removeJira = async () =>
      act(async () =>
        [...container.querySelectorAll('button')]
          .find((b) => b.textContent === 'agents.form.resourceStates.remove')!
          .click(),
      );
    const panelTools = () =>
      (panel.props!.node as { data: { config: { tools: string[] } } }).data
        .config.tools;

    it('leaves it off the panel and off the next save', async () => {
      await render();
      await select('agent');
      expect(panelTools()).toEqual(['t1', 't2']);
      await removeJira();
      expect(panelTools()).toEqual(['t2']);

      // The panel's next edit spreads the node it was handed.
      const onUpdate = panel.props!.onUpdate as (data: object) => void;
      const node = panel.props!.node as { data: { config: object } };
      await act(async () =>
        onUpdate({ config: { ...node.data.config, prompt_template: 'Bye' } }),
      );
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: '',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      const sent = JSON.parse(form.get('workflow_graph') as string) as {
        nodes: { id: string; data: Record<string, unknown> }[];
      };
      const agentData = sent.nodes.find((n) => n.id === 'agent')!.data;
      expect(agentData.tools).toEqual(['t2']);
      expect(agentData.prompt_template).toBe('Bye');
    });
  });

  describe('unsaved changes', () => {
    const NEW = '/agents/manage/workflow/new';
    const unsaved = () =>
      container.textContent?.includes('agents.workflow.builder.unsavedChanges');
    const goToTools = async () =>
      act(async () =>
        container
          .querySelector<HTMLAnchorElement>('[data-testid="go-to-tools"]')!
          .click(),
      );
    const asked = () =>
      container.querySelector('[data-testid="confirm"]')?.textContent ===
      'components.unsavedChanges.leaveTitle';
    const addAgent = async () =>
      act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="agent"]')!
          .click(),
      );
    const agentNodeId = () =>
      [...container.querySelectorAll<HTMLElement>('[data-node]')]
        .map((el) => el.dataset.node!)
        .find((id) => id.startsWith('agent'))!;

    // The builder covers the sidebar: the header's crumb and tabs are its
    // main exits, and they ask like every other one.
    it("asks before the header's Agents crumb leaves an edit", async () => {
      await render();
      const headerLink = (href: string) =>
        container.querySelector<HTMLAnchorElement>(`a[href="${href}"]`)!;
      await select('agent');
      const onUpdate = panel.props!.onUpdate as (data: object) => void;
      const node = panel.props!.node as { data: { config: object } };
      await act(async () =>
        onUpdate({ config: { ...node.data.config, prompt_template: 'Bye' } }),
      );
      await act(async () => headerLink('/agents/manage').click());
      expect(asked()).toBe(true);
      expect(nodeButton('end')).not.toBeNull();
    });

    it("lets the header's Agents crumb leave a clean workflow at once", async () => {
      await render();
      await act(async () =>
        container
          .querySelector<HTMLAnchorElement>('a[href="/agents/manage"]')!
          .click(),
      );
      expect(asked()).toBe(false);
      expect(nodeButton('end')).toBeNull();
    });

    it('reads an untouched new workflow as saved', async () => {
      await render(NEW);
      expect(unsaved()).toBe(false);
    });

    it('asks before a new workflow with work on it is left', async () => {
      await render(NEW);
      await addAgent();
      expect(unsaved()).toBe(true);
      await select(agentNodeId());
      await goToTools();
      expect(asked()).toBe(true);
    });

    it('asks while a saved workflow has an edit, and not after it is saved', async () => {
      await render();
      await select('agent');
      await goToTools();
      expect(asked()).toBe(false);

      const onUpdate = panel.props!.onUpdate as (data: object) => void;
      const node = panel.props!.node as { data: { config: object } };
      await act(async () =>
        onUpdate({ config: { ...node.data.config, prompt_template: 'Bye' } }),
      );
      await goToTools();
      expect(asked()).toBe(true);

      await render();
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: '',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
      expect(unsaved()).toBe(false);
    });
  });

  describe('drafts and the one-request save', () => {
    const NEW = '/agents/manage/workflow/new';
    const json = (status: number, body: unknown) =>
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    const button = (label: string) =>
      [...container.querySelectorAll('button')].find(
        (b) => b.textContent === label,
      );
    const unsaved = () =>
      container.textContent?.includes('agents.workflow.builder.unsavedChanges');
    const graphOf = (form: FormData) =>
      JSON.parse(form.get('workflow_graph') as string) as {
        nodes: { id: string; type: string; data?: Record<string, unknown> }[];
        edges: unknown[];
        retry_defaults: unknown;
      };
    const previewAgent = async () => {
      await act(async () => button('agents.form.sections.preview')!.click());
      const data = vi.mocked(WorkflowPreview).mock.lastCall?.[0].workflowData;
      return data?.nodes.find((node) => node.id === 'agent')?.data;
    };

    it('saves a new, unfinished workflow as a draft in one request', async () => {
      const sent: Record<string, unknown>[] = [];
      api.createAgent.mockImplementation(async (form: FormData) => {
        sent.push(Object.fromEntries(form.entries()));
        return json(201, { id: 'a9', key: '', image: '', workflow_id: 'w9' });
      });
      await render(NEW);
      // A draft: no Published badge, and Save draft beside Publish.
      expect(container.textContent).toContain('agents.card.draft');
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="agent"]')!
          .click(),
      );
      expect(unsaved()).toBe(true);
      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      await act(async () => undefined);
      expect(api.createAgent).toHaveBeenCalledTimes(1);
      expect(sent[0]).toMatchObject({
        name: 'New Workflow',
        description: '',
        status: 'draft',
        agent_type: 'workflow',
      });
      const graph = JSON.parse(sent[0].workflow_graph as string);
      // No end node yet: a draft saves it anyway.
      expect(graph.nodes.map((n: { type: string }) => n.type)).toEqual([
        'start',
        'agent',
      ]);
      expect(graph.retry_defaults).toBeNull();
      // Saved: the leave guard starts over, and it is still a draft.
      expect(unsaved()).toBe(false);
      expect(container.textContent).toContain('agents.card.draft');
      expect(button('agents.form.buttons.publish')).toBeDefined();
    });

    it("makes Save draft the main button for a team's Editor, who can't publish", async () => {
      mockWorkspace.role = 'editor';
      try {
        await render(NEW);
        expect(button('agents.form.buttons.publish')).toBeUndefined();
        expect(button('agents.form.buttons.saveDraft')?.dataset.variant).toBe(
          'default',
        );
      } finally {
        mockWorkspace.role = null;
      }
    });

    it("keeps Publish for a team's Admin", async () => {
      mockWorkspace.role = 'admin';
      try {
        await render(NEW);
        expect(button('agents.form.buttons.publish')).toBeDefined();
      } finally {
        mockWorkspace.role = null;
      }
    });

    it('asks before a new workflow runs something with the caller access, then creates it', async () => {
      const confirms: (string | null)[] = [];
      api.createAgent.mockImplementation(async (form: FormData) => {
        confirms.push(form.get('confirm_sponsor') as string | null);
        return confirms.length === 1
          ? json(409, {
              code: 'sponsor_confirmation_required',
              resources: [
                { key: 'tool:t1', type: 'tool', id: 't1', name: 'Jira' },
              ],
              audience: {
                teams: [],
                api_key: false,
                public_link: false,
                webhook: false,
              },
            })
          : json(201, { id: 'a9', key: '', image: '', workflow_id: 'w9' });
      });
      await render(NEW);
      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-testid="confirm-sponsor"]')!
          .click(),
      );
      await act(async () => undefined);
      expect(confirms).toEqual([null, JSON.stringify(['tool:t1'])]);
      expect(unsaved()).toBe(false);
      // The new workflow's sponsors and run states are read once it exists.
      expect(api.getWorkflow).toHaveBeenCalledWith('w9', 'token');
    });

    it.each([
      ['flat', 'm1'],
      ['flat', null],
      ['nested', 'm1'],
      ['nested', null],
    ])(
      'keeps a %s step on the run model through preview, selection and publication with default %s',
      async (shape, defaultId) => {
        modelList.defaultId = defaultId;
        api.agentStatus = 'draft';
        const step = { model_id: null, prompt_template: 'Hi' };
        api.workflow = workflowWith(
          shape === 'nested' ? { config: step } : step,
        );
        api.updateAgent.mockImplementation(async () =>
          json(200, { success: true, id: 'a1', workflow_id: 'w1', key: 'k' }),
        );
        await render();
        // Preview must work before the user opens the step.
        expect(await previewAgent()).toEqual(step);
        await select('agent');
        const node = panel.props!.node as {
          data: { config: Record<string, unknown> };
        };
        expect(node.data.config.model_id).toBeNull();
        expect(unsaved()).toBe(false);
        await act(async () => button('agents.form.buttons.publish')!.click());
        expect(api.updateAgent).toHaveBeenCalledOnce();
        const form = api.updateAgent.mock.calls[0][1] as FormData;
        expect(form.get('status')).toBe('published');
        expect(graphOf(form).nodes[1].data).toEqual(step);
      },
    );

    it('keeps shadowed settings out of the active step when flattening an import', async () => {
      const step = { model_id: null, prompt_template: 'Hi' };
      api.workflow = workflowWith({
        model_id: 'stale',
        llm_name: 'old',
        config: {
          ...step,
          config: { model_id: 'unused' },
          parent_id: 'unused',
        },
      });
      await render();
      expect(await previewAgent()).toEqual(step);
    });

    const inherit = 'modals.importAgent.inheritModel';
    const unavailable = 'agents.form.modelsPopup.unavailableLabel';
    it.each([
      ['nested', null, 'm1', inherit],
      ['nested', 'm1', null, MODEL.display_name],
      ['nested', 'gone', 'm1', unavailable],
      ['flat', null, 'm1', inherit],
      ['flat', 'm1', null, MODEL.display_name],
    ] as const)(
      'previews and publishes a %s step changed from %s to %s',
      async (shape, before, after, currentLabel) => {
        const agentPanel = await import('./panels/AgentPanel');
        const real = await vi.importActual<typeof agentPanel>(
          './panels/AgentPanel',
        );
        const picker = vi
          .spyOn(agentPanel, 'default')
          .mockImplementation(real.default);
        const settings = {
          prompt_template: 'Hi',
          tools: ['t1'],
          retry: { max_attempts: 2 },
        };
        const step = {
          ...settings,
          model_id: before,
          llm_name: before ? 'old' : undefined,
        };
        api.agentStatus = 'draft';
        api.workflow = workflowWith(
          shape === 'nested' ? { config: step } : step,
        );
        try {
          await render();
          await select('agent');
          expect(unsaved()).toBe(false);
          const trigger = button(currentLabel);
          expect(trigger).toBeDefined();
          await act(async () => trigger!.click());
          const nextLabel = after ? MODEL.display_name : inherit;
          const option = [
            ...document.querySelectorAll<HTMLElement>('[role="option"]'),
          ].find((el) => el.textContent === nextLabel);
          expect(option).toBeDefined();
          await act(async () => option!.click());
          expect(unsaved()).toBe(true);
          const expected = {
            ...settings,
            model_id: after,
            ...(after && { llm_name: MODEL.provider }),
          };
          expect(await previewAgent()).toEqual(expected);
          await act(async () => button('agents.form.buttons.publish')!.click());
          const form = api.updateAgent.mock.calls[0][1] as FormData;
          expect(form.get('status')).toBe('published');
          const saved = graphOf(form);
          expect(saved.nodes[1].data).toStrictEqual(expected);
          expect(unsaved()).toBe(false);

          await act(async () => root.render(null));
          api.workflow = workflowWith(saved.nodes[1].data!);
          api.agentStatus = 'published';
          await render();
          await select('agent');
          expect(button(nextLabel)).toBeDefined();
          expect(unsaved()).toBe(false);
        } finally {
          picker.mockRestore();
        }
      },
    );

    it('refuses duplicate connection IDs before Preview or Publish even on a short path', async () => {
      api.agentStatus = 'draft';
      const graph = workflowWith({ model_id: 'm1', prompt_template: 'Hi' });
      graph.edges[1].id = graph.edges[0].id;
      api.workflow = graph;
      await render();
      for (const action of [
        'agents.form.sections.preview',
        'agents.form.buttons.publish',
      ]) {
        await act(async () => button(action)!.click());
        expect(container.textContent).toContain(
          'agents.workflow.validation.duplicateIds',
        );
      }
      expect(api.updateAgent).not.toHaveBeenCalled();
    });

    it('checks visits before Preview and Publish while allowing a draft save', async () => {
      api.agentStatus = 'draft';
      api.limits = { visits: 2, fileNodes: 200 };
      await render();
      await act(async () => button('agents.form.sections.preview')!.click());
      expect(container.textContent).toContain(
        'agents.workflow.builder.unablePreview',
      );
      expect(container.textContent).toContain(
        'agents.workflow.limits.pathOver',
      );
      await act(async () => button('agents.form.buttons.publish')!.click());
      expect(container.textContent).toContain(
        'agents.workflow.builder.unablePublish',
      );
      expect(container.textContent).toContain(
        'agents.workflow.limits.pathOver',
      );
      expect(api.updateAgent).not.toHaveBeenCalled();
      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      expect(api.updateAgent).toHaveBeenCalledTimes(1);
      expect(api.updateAgent.mock.calls[0][1].get('status')).toBe('draft');
    });

    describe('a published workflow whose saved path is over the limit', () => {
      const alert = () => container.querySelector('[role="alert"]');
      const saveDetails = async (name: string) => {
        const onSave = sheet.props!.onSave as (values: object) => void;
        await act(async () =>
          onSave({
            name,
            description: '',
            allowPromptOverride: false,
            imageFile: null,
          }),
        );
        await act(async () => undefined);
      };

      beforeEach(async () => {
        api.agentStatus = 'published';
        api.limits = { visits: 2, fileNodes: 200 };
        api.updateAgent.mockImplementation(async () =>
          json(200, { success: true, id: 'a1', warnings: ['Shorten it'] }),
        );
        await render();
      });

      it('saves an edit that leaves the path alone, and warns until closed', async () => {
        await saveDetails('Renamed');
        expect(api.updateAgent).toHaveBeenCalledTimes(1);
        expect(alert()!.getAttribute('data-variant')).toBe('warning');
        expect(alert()!.textContent).toContain(
          'agents.workflow.limits.savedOver',
        );
        expect(alert()!.textContent).toContain(
          'agents.workflow.limits.pathOver',
        );
        await act(async () => alert()!.querySelector('button')!.click());
        expect(alert()).toBeNull();
      });

      it('refuses an edit that changes the path and leaves it too long', async () => {
        await act(async () =>
          container
            .querySelector<HTMLButtonElement>('[data-add="state"]')!
            .click(),
        );
        await act(async () => button('agents.form.buttons.save')!.click());
        expect(api.updateAgent).not.toHaveBeenCalled();
        expect(alert()!.getAttribute('data-variant')).toBe('destructive');
        expect(alert()!.textContent).toContain(
          'agents.workflow.limits.pathOver',
        );
      });

      it('shows the server warning when its limit is lower than the one here', async () => {
        api.limits = { visits: 50, fileNodes: 200 };
        await saveDetails('Renamed');
        expect(alert()!.textContent).toContain('Shorten it');
      });
    });

    it('publishes a draft at the visit limit even when its file would be too large', async () => {
      api.limits = { visits: 3, fileNodes: 2 };
      api.agentStatus = 'draft';
      api.updateAgent.mockImplementation(async () =>
        json(200, { success: true, id: 'a1', workflow_id: 'w1', key: 'k' }),
      );
      await render();
      expect(container.textContent).toContain('agents.card.draft');
      expect(button('agents.form.buttons.saveDraft')).toBeDefined();
      const publish = button('agents.form.buttons.publish')!;
      expect(publish.disabled).toBe(false);
      await act(async () => publish.click());
      await act(async () => undefined);
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      expect(form.get('status')).toBe('published');
      expect(graphOf(form).nodes.map((n) => n.id)).toEqual([
        'start',
        'agent',
        'end',
      ]);
      expect(container.textContent).toContain('agents.form.status.published');
      expect(button('agents.form.buttons.saveDraft')).toBeUndefined();
      expect(button('agents.form.buttons.save')!.disabled).toBe(true);
    });

    it('lists each problem the server finds in the graph', async () => {
      api.agentStatus = 'draft';
      api.updateAgent.mockImplementation(async () =>
        json(400, {
          success: false,
          message: 'Workflow validation failed',
          error: 'Workflow validation failed',
          errors: ['Agent node needs a model', 'End is unreachable'],
        }),
      );
      await render();
      await act(async () => button('agents.form.buttons.publish')!.click());
      await act(async () => undefined);
      const alert = container.querySelector('[role="alert"]')!;
      expect(alert.textContent).toContain(
        'agents.workflow.builder.unablePublish',
      );
      expect(alert.textContent).toContain('Agent node needs a model');
      expect(alert.textContent).toContain('End is unreachable');
      expect(alert.textContent).not.toContain('Workflow validation failed');
      expect(container.textContent).toContain('agents.card.draft');
    });

    // The schema text that doesn't parse lives only in the panel: a draft
    // save would send the last valid one and lose the edit.
    it('refuses a draft save while an output schema is unfinished, and counts it as unsaved', async () => {
      api.agentStatus = 'draft';
      await render();
      await select('agent');
      const onSchema = panel.props!.onJsonSchemaChange as (
        text: string,
      ) => void;
      await act(async () => onSchema('{ "type": '));
      expect(unsaved()).toBe(true);
      await act(async () =>
        container
          .querySelector<HTMLAnchorElement>('[data-testid="go-to-tools"]')!
          .click(),
      );
      expect(container.querySelector('[data-testid="confirm"]')).not.toBeNull();

      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      await act(async () => undefined);
      expect(api.updateAgent).not.toHaveBeenCalled();
      expect(container.querySelector('[role="alert"]')!.textContent).toContain(
        'agents.workflow.validation.agentSchema',
      );

      // Back to what the node holds: nothing unsaved.
      await act(async () => onSchema(''));
      expect(unsaved()).toBe(false);
    });

    it('keeps a draft a draft when its details are saved', async () => {
      api.agentStatus = 'draft';
      await render();
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: 'x',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      expect(form.get('status')).toBe('draft');
    });
  });

  describe('while the saved graph loads', () => {
    const button = (label: string) =>
      [...container.querySelectorAll('button')].find(
        (b) => b.textContent === label,
      );
    const saveDetails = async () => {
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: '',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
    };

    // A save before the graph arrives would store an empty graph over it.
    it('saves nothing until the graph has loaded', async () => {
      api.agentStatus = 'draft';
      let finish: (value: unknown) => void = () => undefined;
      api.getWorkflow.mockImplementation(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await render();
      expect(button('agents.form.buttons.saveDraft')!.disabled).toBe(true);
      expect(button('agents.form.buttons.publish')!.disabled).toBe(true);
      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      await saveDetails();
      expect(api.updateAgent).not.toHaveBeenCalled();
      await act(async () =>
        finish({
          ok: true,
          json: () => Promise.resolve({ success: true, data: api.workflow }),
        }),
      );
      await act(async () => undefined);
      expect(button('agents.form.buttons.saveDraft')!.disabled).toBe(false);
    });

    it('shows a failed load with Retry instead of an empty canvas, and never saves it', async () => {
      api.agentStatus = 'draft';
      api.getWorkflow.mockImplementation(() =>
        Promise.resolve({ ok: false, json: () => Promise.resolve({}) }),
      );
      await render();
      const alert = container.querySelector('[role="alert"]');
      expect(alert?.textContent).toContain(
        'agents.workflow.builder.loadFailedTitle',
      );
      expect(container.querySelector('[data-testid="canvas"]')).toBeNull();
      expect(button('agents.form.buttons.saveDraft')!.disabled).toBe(true);
      await saveDetails();
      expect(api.updateAgent).not.toHaveBeenCalled();

      api.getWorkflow.mockImplementation(() =>
        ok({ success: true, data: api.workflow }),
      );
      await act(async () => button('retry')!.click());
      await act(async () => undefined);
      expect(container.querySelector('[data-testid="canvas"]')).not.toBeNull();
      expect(nodeButton('end')).not.toBeNull();
      expect(button('agents.form.buttons.saveDraft')!.disabled).toBe(false);
    });

    // An older workflow agent kept a made-up description on the agent and
    // none on its workflow: the agent's fields are what the builder shows
    // and saves, so it opens clean.
    it("opens clean on the agent's own name and description", async () => {
      api.agentExtra = { description: 'Workflow agent: Renewal desk' };
      api.workflow = {
        ...workflowWith({ model_id: 'm1', llm_name: 'openai' }),
        workflow: { name: 'Old name', description: '' },
      };
      await render();
      expect(
        container.textContent?.includes(
          'agents.workflow.builder.unsavedChanges',
        ),
      ).toBe(false);
      expect(
        (sheet.props!.details as { description: string }).description,
      ).toBe('Workflow agent: Renewal desk');
      expect((sheet.props!.details as { name: string }).name).toBe(
        'Renewal desk',
      );
    });

    // A save from a new builder creates an agent and a workflow, so a
    // `?workflow_id=` it loaded would stay unchanged while a copy was made.
    it('opens new, not the workflow a workflow_id query names', async () => {
      await render('/agents/manage/workflow/new?workflow_id=w1');
      expect(api.getWorkflow).not.toHaveBeenCalled();
      expect(nodeButton('end')).toBeNull();
    });

    // The server starts a new agent from the admin's default guardrails,
    // which the create response doesn't return: an allowlist change right
    // after the first save must save onto the server's config, not drop them.
    it("an allowlist change after a first save keeps the server's guardrails", async () => {
      api.createAgent.mockImplementation(
        async () =>
          new Response(
            JSON.stringify({
              id: 'a9',
              key: 'k',
              image: '',
              workflow_id: 'w9',
            }),
            { status: 201, headers: { 'Content-Type': 'application/json' } },
          ),
      );
      await render('/agents/manage/workflow/new');
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="agent"]')!
          .click(),
      );
      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      await act(async () => undefined);
      expect(api.createAgent).toHaveBeenCalledTimes(1);
      const guardrails = { controls: [{ id: 'pii', action: 'block' }] };
      api.agentExtra = { id: 'a9', config: { guardrails } };
      const opened = dialogs.props.filter(
        (props) => (props.agent as { id?: string } | null)?.id === 'a9',
      );
      expect(opened.length).toBeGreaterThan(0);
      for (const props of opened.slice(-2)) {
        const getSavedConfig = props.getSavedConfig as
          (() => unknown) | undefined;
        expect(getSavedConfig).toBeTypeOf('function');
        await expect(Promise.resolve(getSavedConfig!())).resolves.toEqual({
          guardrails,
        });
      }
    });

    // The graph just saved is the one on the canvas: reading it back would
    // drop the undo history and edits made while the save was out.
    it('does not read back the graph a first save just wrote', async () => {
      api.createAgent.mockImplementation(
        async () =>
          new Response(
            JSON.stringify({ id: 'a9', key: '', image: '', workflow_id: 'w9' }),
            { status: 201, headers: { 'Content-Type': 'application/json' } },
          ),
      );
      await render('/agents/manage/workflow/new');
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="agent"]')!
          .click(),
      );
      await act(async () => button('agents.form.buttons.saveDraft')!.click());
      await act(async () => undefined);
      expect(api.createAgent).toHaveBeenCalledTimes(1);
      // The canvas is what was built, not the fixture's saved graph.
      expect(nodeButton('end')).toBeNull();
    });
  });

  describe("a team editor's stale save", () => {
    const saveDetails = async () => {
      const onSave = sheet.props!.onSave as (values: object) => void;
      await act(async () =>
        onSave({
          name: 'Renewal desk',
          description: 'x',
          allowPromptOverride: false,
          imageFile: null,
        }),
      );
      await act(async () => undefined);
    };

    it('sends the stamp it loaded, then the one each save answered with', async () => {
      api.agentExtra = { updated_at: 'stamp-1' };
      api.updateAgent.mockImplementation(
        async () =>
          new Response(
            JSON.stringify({ success: true, id: 'a1', updated_at: 'stamp-2' }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
      );
      await render();
      await saveDetails();
      const first = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      expect(first.get('expected_updated_at')).toBe('stamp-1');
      await saveDetails();
      const second = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      expect(second.get('expected_updated_at')).toBe('stamp-2');
    });

    it('says someone else saved and keeps the canvas', async () => {
      api.agentExtra = { updated_at: 'stamp-1' };
      api.updateAgent.mockImplementation(
        async () =>
          new Response(
            JSON.stringify({
              success: false,
              message: 'Agent was modified by someone else',
              code: 'stale_write',
            }),
            { status: 409, headers: { 'Content-Type': 'application/json' } },
          ),
      );
      await render();
      const onOpenChange = sheet.props!.onOpenChange as (o: boolean) => void;
      await act(async () => onOpenChange(true));
      await saveDetails();
      expect(sheet.props!.errors).toEqual(['agents.form.errors.staleWrite']);
      expect(nodeButton('end')).not.toBeNull();
      expect(
        container.textContent?.includes(
          'agents.workflow.builder.unsavedChanges',
        ),
      ).toBe(true);
    });
  });

  describe('an Ask a Person step', () => {
    const json = (status: number, body: unknown) =>
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    const button = (label: string) =>
      [...container.querySelectorAll('button')].find(
        (b) => b.textContent === label,
      );
    const ASK_CONFIG = {
      message: 'Refund {{ agent.amount }}?',
      answers: [
        { label: 'Approve', sourceHandle: 'approve' },
        { label: 'Reject', sourceHandle: 'reject' },
      ],
      fields: [
        {
          key: 'refund_amount',
          label: 'Refund amount',
          type: 'number',
          default: '{{ agent.amount }}',
          options: [],
        },
      ],
      ask: { mode: 'roles', role: 'admin', people: [] },
      wait: '3d',
      output_variable: 'review',
    };
    const withAsk = (edges: Record<string, unknown>[]) => ({
      workflow: { name: 'Refunds', description: '' },
      nodes: [
        {
          id: 'start',
          type: 'start',
          title: 'Start',
          position: { x: 0, y: 0 },
        },
        {
          id: 'agent',
          type: 'agent',
          title: 'Agent',
          position: { x: 0, y: 100 },
          data: { model_id: 'm1', llm_name: 'openai', prompt_template: 'Hi' },
        },
        {
          id: 'ask',
          type: 'ask_person',
          title: 'Approve refund',
          position: { x: 0, y: 200 },
          data: ASK_CONFIG,
        },
        { id: 'end', type: 'end', title: 'End', position: { x: 0, y: 300 } },
      ],
      edges: [
        { id: 'e1', source: 'start', target: 'agent' },
        { id: 'e2', source: 'agent', target: 'ask' },
        ...edges,
      ],
    });

    const publishAsk = async () => {
      api.agentStatus = 'draft';
      api.workflow = withAsk([
        { id: 'e3', source: 'ask', target: 'end', sourceHandle: 'approve' },
        { id: 'e4', source: 'ask', target: 'end', sourceHandle: 'reject' },
      ]);
      api.updateAgent.mockImplementation(async () =>
        json(200, { success: true, id: 'a1', workflow_id: 'w1', key: 'k' }),
      );
      await render();
      expect(button('agents.form.buttons.publish')!.disabled).toBe(false);
      await act(async () => button('agents.form.buttons.publish')!.click());
      await act(async () => undefined);
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      const graph = JSON.parse(form.get('workflow_graph') as string) as {
        nodes: { id: string; type: string; data: { ask: unknown } }[];
      };
      return graph.nodes.find((n) => n.id === 'ask')!;
    };

    it('asks whoever started the run once the workflow is in Personal', async () => {
      // Moved from a team: the saved step still asks the Admins, which the
      // backend refuses in Personal.
      const ask = await publishAsk();
      expect(ask.data.ask).toEqual({ ...ASK_CONFIG.ask, mode: 'starter' });
    });

    it('saves its config as the node data, as it was loaded', async () => {
      api.agentExtra = { workspace: { kind: 'team', team_id: 't1' } };
      api.agentStatus = 'draft';
      api.workflow = withAsk([
        { id: 'e3', source: 'ask', target: 'end', sourceHandle: 'approve' },
        { id: 'e4', source: 'ask', target: 'end', sourceHandle: 'reject' },
      ]);
      api.updateAgent.mockImplementation(async () =>
        json(200, { success: true, id: 'a1', workflow_id: 'w1', key: 'k' }),
      );
      await render();
      await act(async () => button('agents.form.buttons.publish')!.click());
      await act(async () => undefined);
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      const graph = JSON.parse(form.get('workflow_graph') as string) as {
        nodes: { id: string; type: string; data: unknown }[];
      };
      const ask = graph.nodes.find((n) => n.id === 'ask')!;
      expect(ask.type).toBe('ask_person');
      expect(ask.data).toEqual(ASK_CONFIG);
    });

    it('refuses to publish while an answer leads nowhere', async () => {
      api.agentStatus = 'draft';
      api.workflow = withAsk([
        { id: 'e3', source: 'ask', target: 'end', sourceHandle: 'approve' },
      ]);
      await render();
      await act(async () => button('agents.form.buttons.publish')!.click());
      await act(async () => undefined);
      expect(api.updateAgent).not.toHaveBeenCalled();
      expect(container.querySelector('[role="alert"]')!.textContent).toContain(
        'agents.workflow.validation.askPerson.answerNoConnection',
      );
    });
  });

  describe("an AI Agent step's prompt", () => {
    const button = (label: string) =>
      [...container.querySelectorAll('button')].find(
        (b) => b.textContent === label,
      );
    const config = () =>
      (panel.props!.node as { data: { config: Record<string, unknown> } }).data
        .config;
    const publishErrors = async () => {
      await act(async () => button('agents.form.buttons.publish')!.click());
      await act(async () => undefined);
      return container.querySelector('[role="alert"]')?.textContent ?? '';
    };

    // As a new agent does: the default prompt, so the step runs as added.
    // Its own text stays empty until the first row is picked.
    it('starts a new step on the default prompt', async () => {
      await render();
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="agent"]')!
          .click(),
      );
      const added = [
        ...container.querySelectorAll<HTMLButtonElement>('[data-node]'),
      ].find((b) => b.dataset.node!.startsWith('agent_'))!;
      await act(async () => added.click());
      expect(config()).toEqual(
        expect.objectContaining({ system_prompt: '', prompt_id: 'default' }),
      );
      // Named as the palette names it, translated, not "agent node".
      expect(
        (panel.props!.node as { data: { title: string; label: string } }).data,
      ).toEqual(
        expect.objectContaining({
          title: 'agents.workflow.builder.aiAgent',
          label: 'agents.workflow.builder.aiAgent',
        }),
      );
    });

    // Like a step's model: a draft saves without it, publishing asks for it.
    it('asks for a prompt before publishing a step with neither text nor a saved one', async () => {
      api.agentStatus = 'draft';
      api.workflow = workflowWith({
        model_id: 'm1',
        llm_name: 'openai',
        system_prompt: '  ',
        prompt_id: null,
      });
      await render();
      expect(await publishErrors()).toContain(
        'agents.workflow.validation.agentPrompt',
      );
    });

    // A null text runs nothing, unlike a graph saved without the key.
    it('asks for a prompt before publishing a step whose text is null', async () => {
      api.agentStatus = 'draft';
      api.workflow = workflowWith({
        model_id: 'm1',
        llm_name: 'openai',
        system_prompt: null,
        prompt_id: null,
      });
      await render();
      expect(await publishErrors()).toContain(
        'agents.workflow.validation.agentPrompt',
      );
    });

    it('publishes a step that runs a saved prompt over empty text', async () => {
      api.agentStatus = 'draft';
      api.updateAgent.mockImplementation(() =>
        ok({ success: true, id: 'a1', workflow_id: 'w1', key: 'k' }),
      );
      api.workflow = workflowWith({
        model_id: 'm1',
        llm_name: 'openai',
        system_prompt: '',
        prompt_id: 'p1',
      });
      await render();
      expect(await publishErrors()).toBe('');
      const form = api.updateAgent.mock.calls.at(-1)![1] as FormData;
      expect(form.get('status')).toBe('published');
      // An agent step's saved data is its config.
      const graph = JSON.parse(form.get('workflow_graph') as string) as {
        nodes: { id: string; data: Record<string, unknown> }[];
      };
      expect(graph.nodes.find((n) => n.id === 'agent')!.data).toEqual(
        expect.objectContaining({ prompt_id: 'p1' }),
      );
    });

    it("hands the panel the prompts' names and who added them", async () => {
      api.workflow = {
        ...workflowWith({ model_id: 'm1', prompt_id: 'p9' }),
        ref_details: {
          tools: [],
          sources: [],
          folders: [],
          prompts: [{ id: 'p9', name: "Lena's rules" }],
        },
        resource_sponsors: [
          {
            key: 'prompt:p9',
            type: 'prompt',
            id: 'p9',
            user_id: 'lena',
            label: 'lena@example.com',
            active: true,
          },
        ],
      };
      await render();
      await select('agent');
      expect(panel.props!.attachedPrompts).toEqual([
        { id: 'p9', label: "Lena's rules" },
      ]);
      const addedBy = panel.props!.promptAddedBy as (id: string) => string;
      expect(addedBy('p9')).toBe('agents.form.sponsors.addedBy');
      expect(addedBy('p1')).toBeNull();
    });
  });

  // Every type the palette adds is named as the palette names it, in the
  // user's language, not "state node" or a literal English name.
  describe("a new step's title", () => {
    it.each([
      ['agent', 'agents.workflow.builder.aiAgent'],
      ['end', 'agents.workflow.nodes.end'],
      ['note', 'agents.workflow.nodes.note'],
      ['state', 'agents.workflow.nodes.setState'],
      ['condition', 'agents.workflow.nodes.condition'],
      ['ask_person', 'agents.workflow.nodes.askPerson'],
      ['code', 'agents.workflow.nodes.code'],
      ['loop', 'agents.workflow.nodes.loop'],
    ])('names a new %s step %s', async (type, key) => {
      await render();
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>(`[data-add="${type}"]`)!
          .click(),
      );
      const added = [
        ...container.querySelectorAll<HTMLButtonElement>('[data-node]'),
      ].find((b) => b.dataset.node!.startsWith(`${type}_`))!;
      await act(async () => added.click());
      expect(
        (nodePanel.props!.node as { data: { title: string; label: string } })
          .data,
      ).toEqual(expect.objectContaining({ title: key, label: key }));
    });

    it('keeps the title a saved step already has', async () => {
      await render();
      await select('agent');
      expect(
        (nodePanel.props!.node as { data: { title: string } }).data.title,
      ).toBe('Agent');
    });
  });

  // An AI Agent step's prompt view (or Expand) widens the docked panel,
  // narrowing the canvas: a step it hid pans back into view.
  describe('the docked panel widening', () => {
    const observed = new Map<Element, (width: number) => void>();

    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      flowState.setViewport.mockReset();
      // The step sits at 600..800 across, 100..160 down.
      flowState.node = {
        positionAbsolute: { x: 600, y: 100 },
        width: 200,
        height: 60,
      };
      vi.stubGlobal(
        'ResizeObserver',
        class {
          constructor(
            callback: (
              entries: { target: Element; contentRect: { width: number } }[],
            ) => void,
          ) {
            this.observe = (target: Element) => {
              observed.set(target, (width) =>
                callback([{ target, contentRect: { width } }]),
              );
            };
          }
          observe: (target: Element) => void;
          disconnect() {}
        },
      );
    });

    afterEach(() => {
      vi.useRealTimers();
      vi.unstubAllGlobals();
      observed.clear();
    });

    const canvasWidth = (width: number) => {
      const canvas = container.querySelector(
        '[data-testid="canvas"]',
      )!.parentElement!;
      canvas.getBoundingClientRect = () =>
        ({ left: 0, top: 0, right: width, width, height: 600 }) as DOMRect;
      const drawer = container.querySelector('[data-testid="node-panel"]')!;
      drawer.getBoundingClientRect = () => ({ left: width }) as DOMRect;
      act(() => observed.get(canvas)!(width));
    };

    it('pans a step the panel now covers into what is left, once it settles', async () => {
      await render();
      await select('agent');
      canvasWidth(1000);
      canvasWidth(700);
      expect(flowState.setViewport).not.toHaveBeenCalled();
      act(() => vi.runAllTimers());
      expect(flowState.setViewport).toHaveBeenCalledTimes(1);
      expect(flowState.setViewport.mock.calls[0][0]).toEqual({
        x: 350 - 700,
        y: 0,
        zoom: 1,
      });
    });

    it('waits for the resize to finish even if the pointer pauses', async () => {
      await render();
      await select('agent');
      const host = container.querySelector('[data-testid="canvas"]')!
        .parentElement!.parentElement!;
      canvasWidth(1000);
      host.setAttribute('data-resizing-panel', '');
      canvasWidth(700);
      act(() => vi.runAllTimers());
      expect(flowState.setViewport).not.toHaveBeenCalled();
      host.removeAttribute('data-resizing-panel');
      host.dispatchEvent(new Event('panelresizeend'));
      act(() => vi.runAllTimers());
      expect(flowState.setViewport).toHaveBeenCalledTimes(1);
    });

    it.each(['click', 'double-click', 'cancel'])(
      'keeps a manually panned viewport after a resize %s with no width change',
      async (action) => {
        await render();
        await select('agent');
        const host = container.querySelector('[data-testid="canvas"]')!
          .parentElement!.parentElement!;
        // The user has panned the selected step partly out of view.
        canvasWidth(700);
        act(() => vi.runAllTimers());
        host.setAttribute('data-resizing-panel', '');
        if (action === 'cancel') {
          canvasWidth(400);
          act(() => vi.runAllTimers());
        }
        host.removeAttribute('data-resizing-panel');
        host.dispatchEvent(new Event('panelresizeend'));
        if (action === 'cancel') canvasWidth(700);
        if (action === 'double-click') {
          host.dispatchEvent(new Event('panelresizeend'));
        }
        act(() => vi.runAllTimers());
        expect(flowState.setViewport).not.toHaveBeenCalled();
      },
    );

    it('reveals the step when a remembered full panel collapses over a fixed-width canvas', async () => {
      await render();
      await select('agent');
      canvasWidth(700);
      const drawer = container.querySelector('[data-testid="node-panel"]')!;
      const panelWidth = (width: number) => {
        drawer.getBoundingClientRect = () =>
          ({ left: 1180 - width, width }) as DOMRect;
        act(() => observed.get(drawer)?.(width));
      };
      panelWidth(1180);
      act(() => vi.runAllTimers());
      expect(flowState.setViewport).not.toHaveBeenCalled();

      panelWidth(800);
      panelWidth(480);
      act(() => vi.runAllTimers());
      expect(flowState.setViewport).toHaveBeenCalledTimes(1);
      expect(flowState.setViewport.mock.calls[0][0]).toEqual({
        x: 350 - 700,
        y: 0,
        zoom: 1,
      });
    });

    it('leaves the canvas where it is while the step stays in view', async () => {
      await render();
      await select('agent');
      canvasWidth(1200);
      canvasWidth(900);
      act(() => vi.runAllTimers());
      expect(flowState.setViewport).not.toHaveBeenCalled();
    });
  });

  describe('Start from an agent', () => {
    type Lead = {
      props: {
        requested: boolean;
        onCopy: (patch: Record<string, unknown>, schemaText: string) => void;
      };
    };
    const lead = () => nodePanel.props!.lead as Lead;
    const menu = () =>
      (nodePanel.props!.menuOptions ?? []) as {
        label: string;
        onClick: () => void;
      }[];

    it("offers Copy from agent… in an AI Agent step's menu, which opens the picker", async () => {
      await render();
      await select('agent');
      expect(lead().props.requested).toBe(false);
      expect(menu().map((option) => option.label)).toEqual([
        'agents.workflow.builder.fromAgent.menu',
      ]);
      await act(async () => menu()[0].onClick());
      expect(lead().props.requested).toBe(true);

      // Another node has neither.
      await select('end');
      expect(nodePanel.props!.lead).toBeUndefined();
      expect(menu()).toEqual([]);
      await select('agent');
      expect(lead().props.requested).toBe(false);
    });

    it("puts the copy on the step, its schema in the step's schema field", async () => {
      await render();
      await select('agent');
      const schemaText = '{\n  "type": "object"\n}';
      await act(async () =>
        lead().props.onCopy(
          {
            prompt_id: 'p1',
            tools: ['t1'],
            sources: [],
            folders: [],
            agent_type: 'research',
            json_schema: { type: 'object' },
          },
          schemaText,
        ),
      );
      const config = (
        panel.props!.node as { data: { config: Record<string, unknown> } }
      ).data.config;
      expect(config).toEqual(
        expect.objectContaining({
          prompt_id: 'p1',
          tools: ['t1'],
          agent_type: 'research',
          json_schema: { type: 'object' },
          // Not copied: the step's own message stays.
          prompt_template: 'Hi',
        }),
      );
      expect(panel.props!.jsonSchemaText).toBe(schemaText);
      expect(panel.props!.jsonSchemaError).toBeNull();
    });
  });

  // The open step's prompt view may hold unsaved text: closing the panel or
  // opening another node waits for its answer.
  describe("leaving an AI Agent step's prompt view", () => {
    type Leave = { current: ((then: () => void) => void) | null };
    const shownNode = () => (nodePanel.props!.node as { id: string }).id;

    it('opens another node only once the step lets go', async () => {
      await render();
      await select('agent');
      const leaveRef = panel.props!.leaveRef as Leave;
      let held: (() => void) | null = null;
      leaveRef.current = (then) => {
        held = then;
      };
      await select('end');
      expect(shownNode()).toBe('agent');
      await act(async () => held!());
      expect(shownNode()).toBe('end');
    });

    it('closes the panel only once the step lets go', async () => {
      await render();
      await select('agent');
      const leaveRef = panel.props!.leaveRef as Leave;
      let held: (() => void) | null = null;
      leaveRef.current = (then) => {
        held = then;
      };
      const onClose = nodePanel.props!.onClose as () => void;
      await act(async () => onClose());
      expect(
        container.querySelector('[data-testid="node-panel"]'),
      ).not.toBeNull();
      await act(async () => held!());
      expect(container.querySelector('[data-testid="node-panel"]')).toBeNull();
    });

    // Its text isn't in the graph, so the step reports it: the header's
    // exits and a reload ask for it too.
    it("asks before the header's Agents crumb leaves unsaved prompt text", async () => {
      await render();
      await select('agent');
      const onDirty = panel.props!.onPromptDirtyChange as (d: boolean) => void;
      await act(async () => onDirty(true));
      const unload = new Event('beforeunload', { cancelable: true });
      window.dispatchEvent(unload);
      expect(unload.defaultPrevented).toBe(true);
      await act(async () =>
        container
          .querySelector<HTMLAnchorElement>('a[href="/agents/manage"]')!
          .click(),
      );
      expect(
        container.querySelector('[data-testid="confirm"]')?.textContent,
      ).toBe('components.unsavedChanges.leaveTitle');
      expect(nodeButton('end')).not.toBeNull();
    });

    it('asks on Escape too, and reselecting the same node does not ask', async () => {
      await render();
      await select('agent');
      const leaveRef = panel.props!.leaveRef as Leave;
      const guard = vi.fn();
      leaveRef.current = guard;
      await select('agent');
      expect(guard).not.toHaveBeenCalled();
      await press(document.body, { key: 'Escape' });
      expect(guard).toHaveBeenCalledTimes(1);
      expect(
        container.querySelector('[data-testid="node-panel"]'),
      ).not.toBeNull();
    });

    // Undo and Redo that would remove the open step leave it first: its
    // unsaved prompt text isn't in the graph history.
    const nodeIds = () =>
      Array.from(container.querySelectorAll<HTMLElement>('[data-node]')).map(
        (el) => el.dataset.node!,
      );
    const panelOpen = () =>
      container.querySelector('[data-testid="node-panel"]') !== null;
    const holdLeave = () => {
      const leaveRef = panel.props!.leaveRef as Leave;
      const held: { then: (() => void) | null } = { then: null };
      const guard = vi.fn((then: () => void) => {
        held.then = then;
      });
      leaveRef.current = guard;
      return { guard, held };
    };
    const addAgentStep = async () => {
      const before = nodeIds();
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="agent"]')!
          .click(),
      );
      const added = nodeIds().find((id) => !before.includes(id))!;
      await select(added);
      return added;
    };

    it.each([
      ['Cmd+Z', { key: 'z', metaKey: true }],
      ['Ctrl+Z', { key: 'z', ctrlKey: true }],
      ['the toolbar', null],
    ])(
      'asks before %s undoes the open step away, and changes nothing until it lets go',
      async (_label, keys) => {
        await render();
        const added = await addAgentStep();
        expect(shownNode()).toBe(added);
        const { guard, held } = holdLeave();

        if (keys) await press(document.body, keys);
        else await act(async () => (controls.props!.onUndo as () => void)());
        expect(guard).toHaveBeenCalledTimes(1);
        // Cancelled (still unanswered): the step, its panel and its prompt
        // view stay as they were.
        expect(nodeIds()).toContain(added);
        expect(panelOpen()).toBe(true);
        expect(shownNode()).toBe(added);

        await act(async () => held.then!());
        expect(nodeIds()).not.toContain(added);
        expect(panelOpen()).toBe(false);
      },
    );

    it.each([
      ['Cmd+Shift+Z', { key: 'z', metaKey: true, shiftKey: true }],
      ['Ctrl+Y', { key: 'y', ctrlKey: true }],
      ['the toolbar', null],
    ])('asks before %s redoes the open step away', async (_label, keys) => {
      await render();
      await select('end');
      await press(document.body, { key: 'Backspace' });
      expect(nodeIds()).not.toContain('end');
      await press(document.body, { key: 'z', ctrlKey: true });
      expect(nodeIds()).toContain('end');
      await select('agent');
      const { guard, held } = holdLeave();
      await select('end');
      await act(async () => held.then!());
      expect(shownNode()).toBe('end');
      guard.mockClear();
      held.then = null;

      if (keys) await press(document.body, keys);
      else await act(async () => (controls.props!.onRedo as () => void)());
      expect(guard).toHaveBeenCalledTimes(1);
      expect(nodeIds()).toContain('end');
      expect(shownNode()).toBe('end');

      await act(async () => held.then!());
      expect(nodeIds()).not.toContain('end');
      expect(panelOpen()).toBe(false);
    });

    it('undoes at once while the open step stays in the graph', async () => {
      await render();
      await select('agent');
      const { guard } = holdLeave();
      const before = nodeIds();
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>('[data-add="note"]')!
          .click(),
      );
      expect(nodeIds()).toHaveLength(before.length + 1);

      await press(document.body, { key: 'z', ctrlKey: true });
      expect(guard).not.toHaveBeenCalled();
      expect(nodeIds()).toEqual(before);
      expect(shownNode()).toBe('agent');
    });

    // Duplicate and Delete from the panel's menu, and Delete from the
    // canvas, leave the open step first: Duplicate opens the copy, Delete
    // closes the panel.
    it('asks before the menu duplicates the open step, and opens the copy only once it lets go', async () => {
      await render();
      await select('agent');
      const { guard, held } = holdLeave();
      const before = nodeIds();

      await act(async () => (nodePanel.props!.onDuplicate as () => void)());
      expect(guard).toHaveBeenCalledTimes(1);
      // Stayed (still unanswered): no copy, the step stays open.
      expect(nodeIds()).toEqual(before);
      expect(shownNode()).toBe('agent');

      await act(async () => held.then!());
      const copy = nodeIds().find((id) => !before.includes(id));
      expect(copy).toBeDefined();
      expect(shownNode()).toBe(copy);
    });

    // Save and leave puts the prompt view's text (or a new saved prompt) on
    // the step just before it lets go: the copy holds it; Leave without
    // saving copies the step as it was.
    type Config = { system_prompt?: string; prompt_id?: string | null };
    it.each([
      ['its own text', { system_prompt: 'Saved now' }],
      ['a new saved prompt', { prompt_id: 'p2' }],
      ['nothing (left without saving)', null],
    ])(
      'duplicates the step with %s saved on the way out',
      async (_label, saved) => {
        api.workflow = workflowWith({
          model_id: 'm1',
          llm_name: 'openai',
          system_prompt: 'Saved before',
          prompt_id: null,
        });
        await render();
        await select('agent');
        const leaveRef = panel.props!.leaveRef as Leave;
        leaveRef.current = (then) => {
          if (saved) {
            const onUpdate = panel.props!.onUpdate as (data: object) => void;
            const node = panel.props!.node as { data: { config: Config } };
            onUpdate({ config: { ...node.data.config, ...saved } });
          }
          then();
        };
        const before = nodeIds();

        await act(async () => (nodePanel.props!.onDuplicate as () => void)());
        const copy = nodeIds().find((id) => !before.includes(id))!;
        expect(shownNode()).toBe(copy);
        const shownConfig = () =>
          (nodePanel.props!.node as { data: { config: Config } }).data.config;
        const expected = {
          system_prompt: 'Saved before',
          prompt_id: null,
          ...saved,
        };
        expect(shownConfig()).toMatchObject(expected);
        // The graph's copy too: picked again from the canvas.
        await select(copy);
        expect(shownConfig()).toMatchObject(expected);
      },
    );

    it.each([
      ['the menu', null],
      ['Delete on the canvas', { key: 'Delete' }],
      ['Backspace on the page', { key: 'Backspace' }],
    ])(
      'asks before %s deletes the open step, and deletes it only once it lets go',
      async (_label, keys) => {
        await render();
        await select('agent');
        const { guard, held } = holdLeave();

        if (keys)
          await press(
            keys.key === 'Delete' ? nodeButton('agent')! : document.body,
            keys,
          );
        else await act(async () => (nodePanel.props!.onDelete as () => void)());
        expect(guard).toHaveBeenCalledTimes(1);
        // Stayed (still unanswered): the step and its panel stay.
        expect(nodeIds()).toContain('agent');
        expect(panelOpen()).toBe(true);
        expect(shownNode()).toBe('agent');

        await act(async () => held.then!());
        expect(nodeIds()).not.toContain('agent');
        expect(panelOpen()).toBe(false);
      },
    );

    it('deletes at once once no step is open', async () => {
      await render();
      await select('agent');
      const { guard, held } = holdLeave();
      await act(async () => (nodePanel.props!.onClose as () => void)());
      await act(async () => held.then!());
      expect(panelOpen()).toBe(false);
      guard.mockClear();

      // The closed step is still the selection: the canvas deletes it as is.
      await press(document.body, { key: 'Delete' });
      expect(guard).not.toHaveBeenCalled();
      expect(nodeIds()).not.toContain('agent');
    });
  });
});
