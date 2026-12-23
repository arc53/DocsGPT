import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

// A name is shown after its key, escaped the way i18next does unless the
// call turns escaping off (React escapes it already).
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (
      key: string,
      options?: {
        name?: string;
        interpolation?: { escapeValue?: boolean };
        nodes?: number;
        visits?: number;
        limit?: number;
      },
    ) => {
      if (options?.limit)
        return `${key} ${options.nodes ?? options.visits ?? ''}/${options.limit}`;
      if (options?.name === undefined) return key;
      const name =
        options.interpolation?.escapeValue === false
          ? options.name
          : options.name.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
      return `${key}:${name}`;
    },
  }),
}));

const folderList = (items: unknown[]) => ({
  items,
  loaded: true,
  loading: false,
  failed: false,
  latestRequestId: null,
  removedParents: {},
});
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      preference: {
        token: 'token',
        workflowLimits: service.limits,
        sourceDocs: [
          { id: 'd-1', name: 'Rate sheets' },
          { id: 'd-2', name: 'Handbook' },
          { id: 'd-3', name: 'Handbook', folder_path: [{ name: 'Europe' }] },
          { id: 'd-4', name: 'Shared only', ownership: 'team' },
        ],
      },
      folders: {
        tree: folderList([
          { id: 'f-1', name: 'Carriers', parent_id: null },
          { id: 'f-2', name: 'Rate archive', parent_id: 'f-1' },
        ]),
      },
    }),
  useDispatch: () => vi.fn(),
}));

vi.mock('react-router-dom', () => ({ useNavigate: () => vi.fn() }));

// The picker is exercised through its onDrop handler: happy-dom can't drive a
// real drag or a file chooser, and the drop is what stages the YAML.
const dropzone = vi.hoisted(() => ({
  onDrop: null as null | ((accepted: File[], rejected: unknown[]) => void),
}));
vi.mock('react-dropzone', () => ({
  useDropzone: (options: {
    onDrop: (accepted: File[], rejected: unknown[]) => void;
  }) => {
    dropzone.onDrop = options.onDrop;
    return {
      getRootProps: () => ({}),
      getInputProps: () => ({}),
      isDragActive: false,
      isDragReject: false,
    };
  },
}));

const service = vi.hoisted(() => ({
  planImportAgent: vi.fn(),
  importAgent: vi.fn(),
  limits: { visits: 50, fileNodes: 50 },
}));
vi.mock('../api/services/userService', () => ({ default: service }));

import ImportAgentModal from './ImportAgentModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const jsonResponse = (body: unknown) =>
  ({ ok: true, json: async () => body }) as Response;

const flush = () => act(async () => new Promise((r) => setTimeout(r, 0)));

const clickButton = async (label: string) => {
  const button = Array.from(document.querySelectorAll('button')).find(
    (b) => b.textContent === label,
  );
  expect(button).toBeDefined();
  await act(async () => button!.click());
  await flush();
};

describe('ImportAgentModal', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    service.planImportAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        plan: {
          target: { action: 'create', agent_id: null, matched_by: null },
          sources: [],
          tools: [],
          prompt: { status: 'default' },
          models: [],
        },
      }),
    );
    service.importAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        agent_id: 'agent-1',
        agent_type: 'classic',
        status: 'draft',
        warnings: [
          "Source 'Carrier Rate Cards' not found; left unattached",
          "Model 'gpt-4o' not available; skipped",
        ],
      }),
    );
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    service.limits.fileNodes = 50;
    vi.clearAllMocks();
  });

  const reviewWorkflow = async (workflow: unknown) => {
    service.planImportAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        plan: {
          target: { action: 'update', agent_id: 'existing', matched_by: 'id' },
          sources: [],
          tools: [],
          prompt: { status: 'default' },
          models: [],
          workflow,
        },
      }),
    );
    act(() =>
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      ),
    );
    const file = new File(['name: Agent\n'], 'workflow.agent.yaml');
    await act(async () => dropzone.onDrop!([file], []));
    await flush();
    await clickButton('modals.importAgent.review');
  };

  it.each([
    [50, 50],
    [51, 50],
    [125, 124],
    [200, 200],
  ])(
    'checks the reviewed %i nodes against the file limit of %i before applying an import',
    async (nodes, limit) => {
      service.limits.fileNodes = limit;
      await reviewWorkflow({ action: 'create', nodes, edges: nodes - 1 });
      if (nodes > limit) {
        expect(document.body.textContent).toContain(
          `agents.workflow.limits.fileOver ${nodes}/${limit}`,
        );
        expect(document.body.textContent).not.toContain(
          'modals.importAgent.import',
        );
        expect(service.importAgent).not.toHaveBeenCalled();
      } else {
        await clickButton('modals.importAgent.import');
        expect(service.importAgent).toHaveBeenCalledTimes(1);
      }
    },
  );

  it.each([
    [undefined, 'pathOver'],
    ['Invoices', 'loopOver'],
  ])(
    'shows the visit refusal from a runnable workflow update for %s',
    async (loop, key) => {
      service.limits.fileNodes = 200;
      await reviewWorkflow({
        action: 'update',
        nodes: 75,
        edges: 74,
        overlong_path: { visits: 51, limit: 50, loop },
      });
      expect(document.body.textContent).toContain(
        `agents.workflow.limits.${key} 51/50`,
      );
      expect(document.body.textContent).not.toContain(
        'modals.importAgent.import',
      );
      expect(service.importAgent).not.toHaveBeenCalled();
    },
  );

  it('translates an oversized file refused by the server during review', async () => {
    service.planImportAgent.mockResolvedValueOnce({
      ok: false,
      json: async () => ({
        success: false,
        code: 'workflow_file_node_limit',
        nodes: 140,
        limit: 100,
      }),
    });
    await reviewWorkflow(null);
    expect(document.body.textContent).toContain(
      'agents.workflow.limits.fileOver 140/100',
    );
    expect(service.importAgent).not.toHaveBeenCalled();
  });

  it('accepts a file after the operator raises the limit in an open tab', async () => {
    await reviewWorkflow({
      action: 'create',
      nodes: 51,
      edges: 50,
      file_node_limit: 200,
    });
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).toHaveBeenCalledTimes(1);
  });

  it('checks the latest limit if config finishes loading during review', async () => {
    await reviewWorkflow({ action: 'update', nodes: 50, edges: 50 });
    expect(document.body.textContent).toContain('modals.importAgent.import');
    service.limits.fileNodes = 45;
    act(() =>
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      ),
    );
    expect(document.body.textContent).toContain(
      'agents.workflow.limits.fileOver 50/45',
    );
    expect(document.body.textContent).not.toContain(
      'modals.importAgent.import',
    );
    expect(service.importAgent).not.toHaveBeenCalled();
  });

  it('shows the new server limit if it changed since review', async () => {
    service.limits.fileNodes = 200;
    service.importAgent.mockResolvedValueOnce({
      ok: false,
      json: async () => ({
        success: false,
        code: 'workflow_file_node_limit',
        nodes: 96,
        limit: 50,
      }),
    });
    await reviewWorkflow({ action: 'update', nodes: 96, edges: 96 });
    await clickButton('modals.importAgent.import');
    expect(document.body.textContent).toContain(
      'agents.workflow.limits.fileOver 96/50',
    );
  });

  it('shows post-import warnings as a polite warning alert', async () => {
    act(() => {
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      );
    });

    const file = new File(['name: Agent\n'], 'agent.yaml', {
      type: 'application/x-yaml',
    });
    await act(async () => dropzone.onDrop!([file], []));
    await flush();
    await clickButton('modals.importAgent.review');
    await clickButton('modals.importAgent.import');

    const notice = document.querySelector('[role="status"]');
    expect(notice).not.toBeNull();
    expect(notice!.className).toContain('bg-warning/10');
    expect(notice!.className).toContain('text-warning');
    expect(notice!.querySelector('svg')?.getAttribute('aria-hidden')).toBe(
      'true',
    );
    expect(notice!.querySelector('h5')?.textContent).toBe(
      'modals.importAgent.warningsTitle',
    );
    const items = Array.from(notice!.querySelectorAll('ul > li')).map(
      (li) => li.textContent,
    );
    expect(items).toEqual([
      "Source 'Carrier Rate Cards' not found; left unattached",
      "Model 'gpt-4o' not available; skipped",
    ]);
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });
  it('draws plan warnings and a failed import as Alerts', async () => {
    service.planImportAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        plan: {
          target: { action: 'update', agent_id: 'a1', matched_by: 'name' },
          // This counts the previous graph, not nodes in the file.
          workflow: { action: 'delete', nodes: 125 },
          sources: [],
          tools: [{ key: 't1', type: 'brave', status: 'unavailable' }],
          prompt: { status: 'default' },
          models: [],
        },
      }),
    );
    service.importAgent.mockResolvedValue(
      jsonResponse({ success: false, message: 'Import blew up' }),
    );
    act(() => {
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      );
    });

    const file = new File(['name: Agent\n'], 'agent.yaml', {
      type: 'application/x-yaml',
    });
    await act(async () => dropzone.onDrop!([file], []));
    await flush();
    await clickButton('modals.importAgent.review');

    const warnings = Array.from(
      document.querySelectorAll('[data-slot="alert"][data-variant="warning"]'),
    ).map((a) => a.textContent);
    expect(warnings).toEqual([
      'modals.importAgent.workflowDelete',
      'modals.importAgent.toolUnavailable',
    ]);
    // The target line is a static note: an info Alert, not announced.
    const note = document.querySelector(
      '[data-slot="alert"][data-variant="info"]',
    );
    expect(note?.getAttribute('role')).toBe('note');
    expect(note?.textContent).toContain('modals.importAgent.willUpdate');

    await clickButton('modals.importAgent.import');
    const error = document.querySelector(
      '[data-slot="alert"][data-variant="destructive"]',
    );
    expect(error?.getAttribute('role')).toBe('alert');
    expect(error?.textContent).toBe('Import blew up');
    expect(error?.querySelector('svg')?.getAttribute('aria-hidden')).toBe(
      'true',
    );
  });

  it.each([
    [
      {
        success: false,
        error: "This agent is shared with people who can't use it.",
        code: 'team_item_shared_outside',
        message: "This agent is shared with people who can't use it.",
      },
      'settings.teams.errors.teamItemSharedOutside',
    ],
    [
      {
        success: false,
        error: 'team_connection_outside',
        code: 'team_connection_outside',
        message: 'It uses a tool on an account connected for the team.',
      },
      'settings.connectors.team.errors.teamConnectionOutside',
    ],
  ])(
    'words an import over an agent reaching outside its team by its code',
    async (body, key) => {
      service.importAgent.mockResolvedValue({
        ok: false,
        status: 409,
        json: async () => body,
      } as Response);
      act(() => {
        root.render(
          <ImportAgentModal
            modalState="ACTIVE"
            setModalState={() => undefined}
          />,
        );
      });
      const file = new File(['name: Agent\n'], 'agent.yaml', {
        type: 'application/x-yaml',
      });
      await act(async () => dropzone.onDrop!([file], []));
      await flush();
      await clickButton('modals.importAgent.review');
      await clickButton('modals.importAgent.import');
      const error = document.querySelector(
        '[data-slot="alert"][data-variant="destructive"]',
      );
      expect(error?.textContent).toBe(key);
    },
  );

  it('lists folder entries, the plan warnings, and maps a missing folder', async () => {
    service.planImportAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        plan: {
          target: { action: 'create', agent_id: null, matched_by: null },
          sources: [
            {
              name: 'Customs',
              type: 'folder',
              status: 'matched',
              target_id: 'f-9',
            },
            { name: 'Ops', type: 'folder', status: 'missing', target_id: null },
          ],
          tools: [],
          prompt: { status: 'default' },
          models: [],
          warnings: ["Folder 'Ops' not found; left unattached"],
        },
      }),
    );
    act(() => {
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      );
    });
    const file = new File(['name: Agent\n'], 'agent.yaml', {
      type: 'application/x-yaml',
    });
    await act(async () => dropzone.onDrop!([file], []));
    await flush();
    await clickButton('modals.importAgent.review');

    const warning = document.querySelector(
      '[data-slot="alert"][data-variant="warning"]',
    );
    expect(warning?.textContent).toContain(
      "Folder 'Ops' not found; left unattached",
    );
    const body = document.body.textContent ?? '';
    expect(body).toContain('modals.importAgent.folderMatched');
    expect(body).toContain('modals.importAgent.folderMissing');
    // Left unmapped, the folder goes unattached: no folder resolution.
    await clickButton('modals.importAgent.import');
    expect(service.importAgent.mock.calls[0][0].resolution).toMatchObject({
      sources: {},
      folders: {},
    });
  });
  const pickOption = async (field: string, option: string) => {
    const trigger = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        'button[role="combobox"]',
      ),
    ).find((b) => b.labels?.[0]?.textContent === field);
    expect(trigger).toBeDefined();
    await act(async () => {
      trigger!.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const items = Array.from(
      document.body.querySelectorAll<HTMLElement>('[role="option"]'),
    );
    const item = items.find((o) => o.textContent === option);
    const labels = items.map((o) => o.textContent);
    expect(item).toBeDefined();
    await act(async () => item!.click());
    await flush();
    return labels;
  };

  const review = {
    token: 'reviewed',
    target_name: 'Ops & "Rates"',
    slug_collision: true,
    removals: [
      { kind: 'source', count: 2 },
      {
        kind: 'approver',
        count: 1,
        step_id: 'ask-1',
        step_title: 'Review & act',
      },
    ],
  };

  const updatePlan = {
    target: {
      action: 'update',
      agent_id: 'bot',
      matched_by: 'slug',
      status: 'published',
    },
    sources: [],
    tools: [],
    prompt: { status: 'default' },
    models: [],
    review,
  };

  const reviewUpdate = async (overrides: Record<string, unknown> = {}) => {
    service.planImportAgent.mockResolvedValue(
      jsonResponse({ success: true, plan: { ...updatePlan, ...overrides } }),
    );
    act(() => {
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      );
    });
    const file = new File(['name: Agent\n'], 'agent.yaml', {
      type: 'application/x-yaml',
    });
    await act(async () => dropzone.onDrop!([file], []));
    await flush();
    await clickButton('modals.importAgent.review');
  };

  const confirmChanges = async () => {
    const box = document.querySelector<HTMLButtonElement>('[role="checkbox"]');
    expect(box?.getAttribute('aria-checked')).toBe('false');
    await act(async () => box!.click());
  };

  it('warns about omitted approvers on a new draft without needing removal consent', async () => {
    await reviewUpdate({
      target: { action: 'create', agent_id: null, matched_by: null },
      review: {
        ...review,
        target_name: null,
        slug_collision: false,
        removals: [],
      },
      approvers_omitted: true,
    });
    expect(document.body.textContent).toContain(
      'modals.importAgent.approversOmitted',
    );
    expect(document.querySelector('[role="checkbox"]')).toBeNull();
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).toHaveBeenCalledTimes(1);
  });

  it('requires confirmation to delete a workflow even with no other losses', async () => {
    await reviewUpdate({
      target: { ...updatePlan.target, matched_by: 'id', status: 'draft' },
      workflow: { action: 'delete', nodes: 12, edges: 11 },
      review: {
        ...review,
        slug_collision: false,
        deletes_workflow: true,
        removals: [],
      },
    });
    expect(document.body.textContent).toContain(
      'modals.importAgent.workflowDelete',
    );
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).not.toHaveBeenCalled();
    await confirmChanges();
    await clickButton('modals.importAgent.import');
    expect(service.importAgent.mock.calls[0][0].resolution).toMatchObject({
      confirm_removals: 'reviewed',
    });
  });

  it('requires explicit confirmation of the matched live agent and per-step losses', async () => {
    await reviewUpdate();
    const body = document.body.textContent ?? '';
    expect(body).toContain('modals.importAgent.slugCollision:Ops & "Rates"');
    expect(body).toContain('modals.importAgent.liveUpdate');
    expect(body).toContain('modals.importAgent.removalKinds.source');
    expect(body).toContain('modals.importAgent.removalKinds.approver');
    expect(body).toContain('Review & act');
    expect(body).not.toContain('&amp;');
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).not.toHaveBeenCalled();
    await confirmChanges();
    await clickButton('modals.importAgent.import');
    expect(service.importAgent.mock.calls[0][0].resolution).toMatchObject({
      confirm_removals: 'reviewed',
      review_token: 'reviewed',
    });
  });

  it('confirms a slug collision even with no removals', async () => {
    await reviewUpdate({ review: { ...review, removals: [] } });
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).not.toHaveBeenCalled();
    await confirmChanges();
    await clickButton('modals.importAgent.import');
    expect(
      service.importAgent.mock.calls[0][0].resolution.confirm_removals,
    ).toBe('reviewed');
  });

  it('reviews hand-picked mappings again and no longer asks for a resolved removal', async () => {
    await reviewUpdate({
      sources: [
        { name: 'Rates', key: 'source-0', type: 'file', status: 'missing' },
      ],
    });
    await confirmChanges();
    await pickOption(
      'modals.importAgent.sourceFor:Rates · source-0',
      'Rate sheets',
    );
    service.planImportAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        plan: {
          ...updatePlan,
          sources: [
            {
              name: 'Rates',
              key: 'source-0',
              type: 'file',
              status: 'matched',
              target_id: 'd-1',
            },
          ],
          review: {
            ...review,
            slug_collision: false,
            token: 'after-map',
            removals: [],
          },
        },
      }),
    );
    await clickButton('modals.importAgent.review');
    expect(service.planImportAgent).toHaveBeenLastCalledWith(
      'name: Agent\n',
      'token',
      { sources: { 'source-0': 'd-1' }, folders: {} },
    );
    expect(document.querySelector('[role="checkbox"]')).toBeNull();
    expect(document.body.textContent).not.toContain(
      'modals.importAgent.sourceMissing:Rates',
    );
    await clickButton('modals.importAgent.import');
    const { resolution } = service.importAgent.mock.calls[0][0];
    expect(resolution.sources).toEqual({ 'source-0': 'd-1' });
    expect(resolution.review_token).toBe('after-map');
    expect(resolution.confirm_removals).toBeUndefined();
  });

  it('distinguishes both file entries and destination sources with the same name', async () => {
    const warnings = ['Omitted source-0', 'Omitted source-1'];
    await reviewUpdate({
      target: { action: 'create', agent_id: null, matched_by: null },
      review: { ...review, removals: [], slug_collision: false },
      warnings: [...warnings, 'Unrelated warning'],
      sources: ['source-0', 'source-1'].map((key, index) => ({
        name: 'Handbook',
        key,
        type: 'file',
        status: 'missing',
        reason: 'ambiguous',
        warning: warnings[index],
        target_id: null,
      })),
    });
    expect(document.body.textContent).toContain(
      'modals.importAgent.sourceAmbiguous:Handbook · source-0',
    );
    expect(document.body.textContent).not.toContain(
      'modals.importAgent.sourceMissing',
    );
    const labels = await pickOption(
      'modals.importAgent.sourceFor:Handbook · source-0',
      'Handbook · Europe · d-3',
    );
    expect(labels).not.toContain('Shared only');
    expect(document.body.textContent).toContain(
      'modals.importAgent.sourceAmbiguous:Handbook · source-1',
    );
    await pickOption(
      'modals.importAgent.sourceFor:Handbook · source-1',
      'Handbook · d-2',
    );
    expect(document.body.textContent).not.toContain('Omitted source-');
    expect(document.body.textContent).not.toContain(
      'modals.importAgent.sourceAmbiguous',
    );
    expect(document.body.textContent).toContain('Unrelated warning');
    await clickButton('modals.importAgent.import');
    expect(service.importAgent.mock.calls[0][0].resolution.sources).toEqual({
      'source-0': 'd-3',
      'source-1': 'd-2',
    });
  });

  it.each([
    ['modals.importAgent.inheritModel', { decision: 'inherit' }],
    ['Team model', { decision: 'replace', model_id: 'team-1' }],
  ])(
    'requires a per-step decision and sends %s explicitly',
    async (label, decision) => {
      await reviewUpdate({
        review: { ...review, slug_collision: false, removals: [] },
        model_choices: [{ step_id: 'step-1', step_title: 'Answer & check' }],
        replacement_models: [{ id: 'team-1', name: 'Team model' }],
      });
      await clickButton('modals.importAgent.import');
      expect(service.importAgent).not.toHaveBeenCalled();
      await pickOption(
        'modals.importAgent.stepModel:Answer & check',
        label as string,
      );
      await clickButton('modals.importAgent.import');
      const { resolution } = service.importAgent.mock.calls[0][0];
      expect(resolution.workflow_models).toEqual({ 'step-1': decision });
      expect(resolution.confirm_removals).toBeUndefined();
    },
  );

  it.each([
    ['modals.importAgent.useInstanceDefault', { decision: 'inherit' }],
    ['Team model', { decision: 'replace', model_id: 'team-1' }],
  ])(
    'resolves the workflow default with %s independently of a step with a similar id',
    async (label, decision) => {
      await reviewUpdate({
        review: { ...review, slug_collision: false, removals: [] },
        model_choices: [
          { workflow_default: true },
          { step_id: 'workflow_default', step_title: 'Answer' },
        ],
        replacement_models: [{ id: 'team-1', name: 'Team model' }],
      });
      await pickOption(
        'modals.importAgent.stepModel:Answer',
        'modals.importAgent.inheritModel',
      );
      await clickButton('modals.importAgent.import');
      expect(service.importAgent).not.toHaveBeenCalled();
      await pickOption(
        'modals.importAgent.workflowDefaultModel',
        label as string,
      );
      await clickButton('modals.importAgent.import');
      const { resolution } = service.importAgent.mock.calls[0][0];
      expect(resolution.workflow_default).toEqual(decision);
      expect(resolution.workflow_models).toEqual({
        workflow_default: { decision: 'inherit' },
      });
    },
  );

  it('keeps the key for a workflow default when the step switches to inheritance', async () => {
    await reviewUpdate({
      review: { ...review, slug_collision: false, removals: [] },
      models: [{ display_name: 'Portable', status: 'create' }],
      model_choices: [
        { workflow_default: true, create_model: 'Portable' },
        { step_id: 's', step_title: 'Answer', create_model: 'Portable' },
      ],
    });
    const input = document.querySelector<HTMLInputElement>(
      'input[type="password"]',
    );
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, 'sk-needed');
      input!.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await pickOption(
      'modals.importAgent.stepModel:Answer',
      'modals.importAgent.inheritModel',
    );
    await clickButton('modals.importAgent.import');
    const { resolution } = service.importAgent.mock.calls[0][0];
    expect(resolution.models).toEqual({ Portable: { api_key: 'sk-needed' } });
    expect(resolution.workflow_default).toBeUndefined();
    expect(resolution.workflow_models).toEqual({ s: { decision: 'inherit' } });
  });

  it('labels hosted aliases in the model picker and key fields', async () => {
    await reviewUpdate({
      review: { ...review, slug_collision: false, removals: [] },
      models: [
        { display_name: 'A & B', status: 'create', hosted_docsgpt: true },
      ],
      model_choices: [{ step_id: 'step', step_title: 'Answer' }],
      replacement_models: [
        { id: 'alias', name: 'Spare', hosted_docsgpt: true },
      ],
    });
    expect(document.body.textContent).toContain(
      'modals.importAgent.modelCustom:conversation.models.hostedAlias:A & B',
    );
    await pickOption(
      'modals.importAgent.stepModel:Answer',
      'conversation.models.hostedAlias:Spare',
    );
    await clickButton('modals.importAgent.import');
    expect(
      service.importAgent.mock.calls[0][0].resolution.workflow_models,
    ).toEqual({
      step: { decision: 'replace', model_id: 'alias' },
    });
  });

  it('distinguishes steps, model choices and key fields with identical names', async () => {
    await reviewUpdate({
      review: { ...review, slug_collision: false, removals: [] },
      models: [
        { key: 'custom-model-0', display_name: 'Local', status: 'create' },
        { key: 'custom-model-1', display_name: 'Local', status: 'create' },
      ],
      model_choices: [
        { step_id: 'a', step_title: 'Answer', create_model: 'custom-model-0' },
        { step_id: 'b', step_title: 'Answer', create_model: 'custom-model-1' },
      ],
      replacement_models: [
        { id: 'team-1', name: 'Team model' },
        { id: 'team-2', name: 'Team model' },
      ],
    });
    const labels = Array.from(
      document.querySelectorAll<HTMLInputElement>('input[type="password"]'),
      (input) => input.labels?.[0]?.textContent,
    );
    expect(labels).toEqual([
      'modals.importAgent.modelCustom:Local · custom-model-0',
      'modals.importAgent.modelCustom:Local · custom-model-1',
    ]);
    expect(document.body.textContent).toContain(
      'modals.importAgent.modelKeyAlternative:custom-model-0',
    );
    await pickOption(
      'modals.importAgent.stepModel:Answer · a',
      'Team model · team-2',
    );
    await pickOption(
      'modals.importAgent.stepModel:Answer · b',
      'Team model · team-1',
    );
    await clickButton('modals.importAgent.import');
    expect(
      service.importAgent.mock.calls[0][0].resolution.workflow_models,
    ).toEqual({
      a: { decision: 'replace', model_id: 'team-2' },
      b: { decision: 'replace', model_id: 'team-1' },
    });
  });

  it.each([
    'import_review_stale',
    'import_confirmation_required',
    'import_model_resolution_required',
  ])('drops consent and requests a fresh review after %s', async (error) => {
    await reviewUpdate();
    await confirmChanges();
    service.importAgent.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ error, message: 'Server text' }),
    });
    await clickButton('modals.importAgent.import');
    expect(document.body.textContent).toContain(
      error === 'import_model_resolution_required'
        ? 'modals.importAgent.modelReviewRequired'
        : 'modals.importAgent.reviewChanged',
    );
    expect(document.body.textContent).not.toContain('Server text');
    await clickButton('modals.importAgent.review');
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).toHaveBeenCalledTimes(1);
    expect(
      document.querySelector('[role="checkbox"]')?.getAttribute('aria-checked'),
    ).toBe('false');
  });

  it('can resolve a missing model with its own key, including file keys named like object properties', async () => {
    await reviewUpdate({
      review: { ...review, slug_collision: false, removals: [] },
      models: [
        { key: 'constructor', display_name: 'Imported', status: 'create' },
      ],
      model_choices: [
        {
          step_id: '__proto__',
          step_title: 'Answer',
          create_model: 'constructor',
        },
      ],
    });
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).not.toHaveBeenCalled();
    const input = document.querySelector<HTMLInputElement>(
      'input[type="password"]',
    );
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, 'sk-test');
      input!.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await clickButton('modals.importAgent.import');
    expect(service.importAgent.mock.calls[0][0].resolution).toMatchObject({
      models: { constructor: { api_key: 'sk-test' } },
      workflow_models: {},
    });
  });

  it('does not send a spare key after switching a step to inheritance', async () => {
    await reviewUpdate({
      review: { ...review, slug_collision: false, removals: [] },
      models: [{ display_name: 'Portable', status: 'create' }],
      model_choices: [
        {
          step_id: '__proto__',
          step_title: 'Answer',
          create_model: 'Portable',
        },
      ],
    });
    const input = document.querySelector<HTMLInputElement>(
      'input[type="password"]',
    );
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, 'sk-unneeded');
      input!.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await pickOption(
      'modals.importAgent.stepModel:Answer',
      'modals.importAgent.inheritModel',
    );
    await clickButton('modals.importAgent.import');
    const { resolution } = service.importAgent.mock.calls[0][0];
    expect(resolution.models).toEqual({});
    expect(Object.entries(resolution.workflow_models)).toEqual([
      ['__proto__', { decision: 'inherit' }],
    ]);
    expect(JSON.stringify(resolution)).not.toContain('sk-unneeded');
  });

  const reviewMissing = async () => {
    service.planImportAgent.mockResolvedValue(
      jsonResponse({
        success: true,
        plan: {
          target: { action: 'create', agent_id: null, matched_by: null },
          sources: [
            { name: 'Ops & "Rates"', type: 'folder', status: 'missing' },
            { name: 'Q4 & Q3', type: 'local', status: 'missing' },
          ],
          tools: [],
          prompt: { status: 'default' },
          models: [],
        },
      }),
    );
    act(() => {
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      );
    });
    const file = new File(['name: Agent\n'], 'agent.yaml', {
      type: 'application/x-yaml',
    });
    await act(async () => dropzone.onDrop!([file], []));
    await flush();
    await clickButton('modals.importAgent.review');
  };

  it('labels each mapping select with the folder or source it stands for, names unescaped', async () => {
    await reviewMissing();
    const labels = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        'button[role="combobox"]',
      ),
    ).map((b) => b.labels?.[0]?.textContent);
    expect(labels).toEqual([
      'modals.importAgent.folderFor:Ops & "Rates"',
      'modals.importAgent.sourceFor:Q4 & Q3',
    ]);
    const body = document.body.textContent ?? '';
    expect(body).toContain('modals.importAgent.folderMissing:Ops & "Rates"');
    expect(body).toContain('modals.importAgent.sourceMissing:Q4 & Q3');
    expect(body).not.toContain('&amp;');
  });

  it('sends a missing folder and source mapped by hand', async () => {
    await reviewMissing();
    await pickOption(
      'modals.importAgent.folderFor:Ops & "Rates"',
      'Carriers › Rate archive',
    );
    await pickOption('modals.importAgent.sourceFor:Q4 & Q3', 'Rate sheets');
    await clickButton('modals.importAgent.import');
    expect(service.importAgent.mock.calls[0][0].resolution).toMatchObject({
      sources: { 'Q4 & Q3': 'd-1' },
      folders: { 'Ops & "Rates"': 'f-2' },
    });
  });

  it('takes a mapping back with Leave unattached', async () => {
    await reviewMissing();
    const folderField = 'modals.importAgent.folderFor:Ops & "Rates"';
    const sourceField = 'modals.importAgent.sourceFor:Q4 & Q3';
    await pickOption(folderField, 'Carriers › Rate archive');
    await pickOption(sourceField, 'Rate sheets');
    await pickOption(folderField, 'modals.importAgent.leaveUnattached');
    await pickOption(sourceField, 'modals.importAgent.leaveUnattached');
    await clickButton('modals.importAgent.import');
    const { resolution } = service.importAgent.mock.calls[0][0];
    expect(resolution.folders).toEqual({});
    expect(resolution.sources).toEqual({});
  });

  it('drops a review of a file that is no longer picked, and never imports another file with it', async () => {
    const planFor = (name: string) =>
      jsonResponse({
        success: true,
        plan: {
          target: { action: 'create', agent_id: null, matched_by: null },
          sources: [
            { name, type: 'local', status: 'missing', target_id: null },
          ],
          tools: [],
          prompt: { status: 'default' },
          models: [],
        },
      });
    let answerA: (response: Response) => void = () => undefined;
    service.planImportAgent.mockImplementationOnce(
      () => new Promise<Response>((resolve) => (answerA = resolve)),
    );
    act(() => {
      root.render(
        <ImportAgentModal
          modalState="ACTIVE"
          setModalState={() => undefined}
        />,
      );
    });
    const fileA = new File(['name: A\n'], 'a.yaml', {
      type: 'application/x-yaml',
    });
    const fileB = new File(['name: B\n'], 'b.yaml', {
      type: 'application/x-yaml',
    });
    await act(async () => dropzone.onDrop!([fileA], []));
    await flush();
    await clickButton('modals.importAgent.review');
    // B is picked while A is still being read.
    await act(async () => dropzone.onDrop!([fileB], []));
    await flush();
    await act(async () => answerA(planFor('Only in A')));
    await flush();

    const body = () => document.body.textContent ?? '';
    expect(body()).not.toContain('Only in A');
    expect(
      Array.from(document.querySelectorAll('button')).some(
        (b) => b.textContent === 'modals.importAgent.import',
      ),
    ).toBe(false);

    // Reviewing B shows B's plan, and Import sends the file that plan read.
    service.planImportAgent.mockResolvedValueOnce(planFor('Only in B'));
    await clickButton('modals.importAgent.review');
    expect(service.planImportAgent.mock.calls[1][0]).toBe('name: B\n');
    expect(body()).toContain('Only in B');
    expect(body()).not.toContain('Only in A');
    await clickButton('modals.importAgent.import');
    expect(service.importAgent).toHaveBeenCalledTimes(1);
    expect(service.importAgent.mock.calls[0][0].yaml).toBe('name: B\n');
  });

  describe("a team's custom models", () => {
    const reviewModels = async (models: unknown[]) => {
      service.planImportAgent.mockResolvedValue(
        jsonResponse({
          success: true,
          plan: {
            target: { action: 'create', agent_id: null, matched_by: null },
            sources: [],
            tools: [],
            prompt: { status: 'default' },
            models,
          },
        }),
      );
      act(() => {
        root.render(
          <ImportAgentModal
            modalState="ACTIVE"
            setModalState={() => undefined}
          />,
        );
      });
      const file = new File(['name: Agent\n'], 'agent.yaml', {
        type: 'application/x-yaml',
      });
      await act(async () => dropzone.onDrop!([file], []));
      await flush();
      await clickButton('modals.importAgent.review');
    };

    it.each([
      [
        'custom_model_admin_required',
        'settings.customModels.team.errors.adminRequired',
      ],
      [
        'not_available_to_tokens',
        'settings.customModels.team.errors.notAvailableToTokens',
      ],
    ])('says why a model is left off (%s)', async (reason, key) => {
      await reviewModels([
        {
          display_name: 'Ops Mistral',
          status: 'unavailable',
          requires_secrets: [],
          reason,
        },
      ]);
      const warning = Array.from(
        document.querySelectorAll(
          '[data-slot="alert"][data-variant="warning"]',
        ),
      ).find((a) => a.textContent?.includes('Ops Mistral'));
      expect(warning?.textContent).toContain(
        'modals.importAgent.modelLeftOff:Ops Mistral',
      );
      expect(warning?.textContent).toContain(key);
      expect(
        document.querySelector(
          'input[placeholder="modals.importAgent.apiKeyPlaceholder"]',
        ),
      ).toBeNull();
    });

    it('asks a team Admin for the key of a model it adds to the team, and sends it', async () => {
      await reviewModels([
        {
          display_name: 'Ops Mistral',
          status: 'create',
          requires_secrets: ['api_key'],
        },
      ]);
      const input = document.querySelector<HTMLInputElement>(
        'input[placeholder="modals.importAgent.apiKeyPlaceholder"]',
      );
      expect(input).not.toBeNull();
      await act(async () => {
        Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          'value',
        )!.set!.call(input, 'sk-team');
        input!.dispatchEvent(new Event('input', { bubbles: true }));
      });
      await clickButton('modals.importAgent.import');
      const { resolution } = service.importAgent.mock.calls[0][0];
      expect(resolution.models).toEqual({
        'Ops Mistral': { api_key: 'sk-team' },
      });
    });
  });
});
