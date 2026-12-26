import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import type { Edge, Node } from 'reactflow';
import type { Mock } from 'vitest';

import type { Prompt } from '../../../models/misc';

const media = vi.hoisted(() => ({ isMobile: false, isDesktop: true }));
vi.mock('../../../hooks', () => ({
  useMediaQuery: () => media,
  useDarkTheme: () => [false, () => undefined],
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts && typeof opts === 'object' && 'usage' in opts
        ? `${key}:${String(opts.usage)}`
        : key === 'components.unsavedChanges.saveDescriptionNamed'
          ? `${key}:${String(opts?.name)}`
          : key,
    i18n: { language: 'en' },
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

const service = vi.hoisted(() => ({
  getSinglePrompt: vi.fn(),
  createPrompt: vi.fn(),
  updatePrompt: vi.fn(),
  getPrompts: vi.fn(),
  getUserTools: vi.fn(),
}));
vi.mock('../../../api/services/userService', () => ({ default: service }));
vi.mock('../../../upload/Upload', () => ({ default: () => null }));
vi.mock('../../../modals/AddToolModal', () => ({ default: () => null }));
vi.mock('../../../api/services/devicesService', () => ({
  default: { list: async () => ({ devices: [] }) },
}));
vi.mock('../components/NodeDocumentsControl', () => ({ default: () => null }));

import AgentPanel from './AgentPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const response = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });

const OWN: Prompt = {
  id: 'p1',
  name: 'Support reply',
  type: 'private',
  origin: 'own',
  access: 'owner',
  allowed_actions: ['edit'],
  preview: 'You answer from the wiki.',
  used_by: {
    agents: [
      { id: 'a1', name: 'Helpdesk', can_edit: true },
      { id: 'w1', name: 'Triage', agent_type: 'workflow', can_edit: true },
    ],
    others: 0,
  },
};
// Used only by the workflow open in the builder (`w1`).
const ONLY_HERE: Prompt = {
  ...OWN,
  id: 'p2',
  name: 'Triage reply',
  used_by: {
    agents: [
      { id: 'w1', name: 'Triage', agent_type: 'workflow', can_edit: true },
    ],
    others: 0,
  },
};
const PRESET: Prompt = { id: 'default', name: 'default', type: 'public' };

type UpdateFn = (data: Record<string, unknown>) => void;

const makeNode = (config: Record<string, unknown> = {}): Node => ({
  id: 'agent_1',
  type: 'agent',
  position: { x: 0, y: 0 },
  data: {
    title: 'People Ops answer',
    config: {
      agent_type: 'classic',
      system_prompt: '',
      prompt_template: '',
      stream_to_user: true,
      sources: [],
      tools: [],
      ...config,
    },
  },
});

describe('AgentPanel prompt', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    Object.values(service).forEach((fn) => fn.mockReset());
    service.getSinglePrompt.mockImplementation(() =>
      response({ content: 'Answer from the wiki.', updated_at: 'v1' }),
    );
    service.getPrompts.mockImplementation(() => response([OWN, PRESET]));
    // The prompt view's Tool variables menu.
    service.getUserTools.mockImplementation(() => response({ tools: [] }));
    service.createPrompt.mockImplementation(() =>
      response({ id: 'new-1', updated_at: 'v1' }),
    );
    store.dispatch.mockClear();
    store.state = {
      preference: {
        token: 'tok',
        sourceDocs: [],
        prompts: [PRESET, OWN, ONLY_HERE],
      },
      connectors: { connections: [], catalog: [], loaded: true },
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
    };
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (
    node: Node,
    {
      onUpdate = vi.fn<UpdateFn>(),
      onPromptViewChange = vi.fn(),
      onPromptDirtyChange = vi.fn(),
      attachedPrompts = [],
      promptAddedBy,
      holderFolderId = null,
      leaveRef,
      agentId,
      nodes = [node],
      edges = [],
    }: {
      nodes?: Node[];
      edges?: Edge[];
      leaveRef?: { current: ((then: () => void) => void) | null };
      agentId?: string;
      onUpdate?: Mock<UpdateFn>;
      onPromptViewChange?: Mock;
      onPromptDirtyChange?: Mock;
      attachedPrompts?: { id: string; label: string }[];
      promptAddedBy?: (id: string) => string | null;
      holderFolderId?: string | null;
    } = {},
  ) => {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <AgentPanel
            node={node}
            onUpdate={onUpdate}
            nodes={nodes}
            edges={edges}
            availableModels={[]}
            availableTools={[]}
            attachedPrompts={attachedPrompts}
            promptAddedBy={promptAddedBy}
            documentOptions={[]}
            jsonSchemaText=""
            jsonSchemaError={null}
            modelSupportsStructuredOutput
            onJsonSchemaChange={vi.fn()}
            onReloadTools={vi.fn(async () => [])}
            onPromptViewChange={onPromptViewChange}
            onPromptDirtyChange={onPromptDirtyChange}
            holderFolderId={holderFolderId}
            leaveRef={leaveRef}
            agentId={agentId}
          />
        </MemoryRouter>,
      ),
    );
    return { onUpdate, onPromptViewChange, onPromptDirtyChange };
  };

  const promptTrigger = () =>
    Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="combobox-trigger"]',
      ),
    )[0];
  const openPicker = () =>
    act(async () => {
      promptTrigger().dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      promptTrigger().click();
    });
  const row = (value: string) =>
    Array.from(document.body.querySelectorAll<HTMLElement>('[cmdk-item]')).find(
      (item) => item.getAttribute('data-value') === value,
    )!;
  // A saved prompt opens from its row's Edit or View in the picker.
  const rowAction = async (value: string) => {
    await openPicker();
    return row(value).querySelector<HTMLButtonElement>(
      '[data-slot="combobox-row-action"]',
    )!;
  };
  const openPromptView = async (value: string) => {
    const action = await rowAction(value);
    await act(async () => action.click());
    await act(async () => undefined);
  };
  const button = (text: string) =>
    Array.from(container.querySelectorAll<HTMLButtonElement>('button')).find(
      (item) => item.textContent?.includes(text),
    );
  const shownView = () => container.querySelector('[data-slot="prompt-view"]');
  const viewText = () =>
    container.querySelector<HTMLTextAreaElement>(
      '[data-slot="prompt-view"] textarea',
    );
  const typeInView = async (text: string) => {
    const content = viewText()!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLTextAreaElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setter.call(content, text);
      content.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };
  const firstRow = () =>
    document.body.querySelector<HTMLElement>('[cmdk-item]')!;
  // The step's own text opens from the first row's pencil.
  const openOwnView = async () => {
    await openPicker();
    const action = firstRow().querySelector<HTMLButtonElement>(
      '[data-slot="combobox-row-action"]',
    )!;
    await act(async () => action.click());
    await act(async () => undefined);
  };

  it("starts on the step's own prompt, kept out of the panel", async () => {
    await render(makeNode({ system_prompt: 'Route it.' }));
    expect(promptTrigger().textContent).toContain(
      'agents.workflow.builder.promptWritten',
    );
    // No editor under the field: only the message's has Add context.
    expect(viewText()).toBeNull();
    expect(container.querySelector('textarea')?.value).not.toBe('Route it.');
    expect(
      container.textContent!.split('agents.workflow.variables.addContext'),
    ).toHaveLength(2);
    await openPicker();
    const leading = firstRow();
    expect(leading.textContent).toContain(
      'agents.workflow.builder.promptWriteHere',
    );
    expect(leading.textContent).toContain(
      'agents.workflow.builder.promptWriteHereDescription',
    );
    expect(leading.getAttribute('data-checked')).toBe('true');
    // Its pencil ends the row, as the prompts' Edit does.
    const edit = leading.querySelector('[data-slot="combobox-row-action"]')!;
    expect(edit.getAttribute('aria-label')).toBe(
      'agents.workflow.builder.promptOwnEdit',
    );
    expect(edit.querySelector('svg.lucide-pencil')).not.toBeNull();
    expect(leading.lastElementChild).toBe(edit);
  });

  it("edits the step's own text in the prompt view, and Save puts it on the step", async () => {
    const { onUpdate, onPromptViewChange, onPromptDirtyChange } = await render(
      makeNode({ system_prompt: 'Route it.' }),
    );
    await openOwnView();
    expect(onPromptViewChange).toHaveBeenLastCalledWith(true);
    const shown = shownView()!;
    expect(shown.textContent).toContain('People Ops answer');
    expect(shown.textContent).toContain(
      'agents.workflow.builder.promptOwnTitle',
    );
    expect(shown.textContent).toContain(
      'agents.workflow.builder.promptWriteHereDescription',
    );
    // No name: only this step holds it.
    expect(shown.querySelector('input')).toBeNull();
    expect(shown.textContent).not.toContain('modals.prompts.promptName');
    expect(viewText()!.value).toBe('Route it.');
    // The step's variables, then the prompts' own that a step fills in.
    expect(shown.textContent).toContain(
      'agents.workflow.variables.workflowVariables',
    );
    expect(shown.textContent).toContain(
      'modals.prompts.systemVariablesDropdownLabel',
    );
    expect(shown.textContent).not.toContain('modals.prompts.toolVariables');
    // The panel's sections step aside for it.
    expect(container.textContent).not.toContain(
      'agents.form.sections.knowledge',
    );
    const save = () => button('modals.prompts.save')!;
    expect(save().disabled).toBe(true);
    await typeInView('Route by team.');
    expect(onPromptDirtyChange).toHaveBeenLastCalledWith(true);
    // Nothing reaches the step before Save.
    expect(onUpdate).not.toHaveBeenCalled();
    expect(save().disabled).toBe(false);
    await act(async () => save().click());
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({ system_prompt: 'Route by team.' }),
    });
    expect(shownView()).toBeNull();
    expect(onPromptViewChange).toHaveBeenLastCalledWith(false);
    expect(onPromptDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it('opens the own text from its row too, and leaves from the crumb at once with nothing changed', async () => {
    const { onUpdate } = await render(makeNode({ system_prompt: 'Route it.' }));
    await openPicker();
    await act(async () => firstRow().click());
    await act(async () => undefined);
    expect(viewText()!.value).toBe('Route it.');
    const crumb = Array.from(shownView()!.querySelectorAll('button')).find(
      (item) => item.textContent === 'People Ops answer',
    )!;
    await act(async () => crumb.click());
    expect(shownView()).toBeNull();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  // Only the built-in globals are left to the System variables menu: a
  // step titled as their section keeps its outputs.
  it('offers the steps before it as Workflow variables, without the global ones', async () => {
    const step = makeNode({ system_prompt: 'Route it.' });
    const before: Node = {
      id: 'agent_0',
      type: 'agent',
      position: { x: 0, y: 0 },
      data: { title: 'Global context', config: {} },
    };
    await render(step, {
      nodes: [before, step],
      edges: [{ id: 'e1', source: 'agent_0', target: 'agent_1' }],
    });
    await openOwnView();
    const menu = shownView()!.querySelector<HTMLElement>(
      '[data-slot="select-trigger"]',
    )!;
    expect(menu.textContent).toBe(
      'agents.workflow.variables.workflowVariables',
    );
    await act(async () => {
      menu.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const offered = Array.from(
      document.querySelectorAll('[data-slot="select-item"]'),
    ).map((item) => item.textContent);
    expect(offered).toContain('agent.query');
    expect(offered).toContain('agent.node_agent_0_output');
    expect(offered).not.toContain('source.content');
    expect(offered).not.toContain('system.date');
  });

  it('says a broken template under the text and holds Save', async () => {
    await render(makeNode({ system_prompt: 'Route it.' }));
    await openOwnView();
    await typeInView('Route {{ agent.query }} {% if x %} it.');
    expect(shownView()!.textContent).toContain('modals.prompts.templateBroken');
    expect(button('modals.prompts.save')!.disabled).toBe(true);
  });

  it('runs a saved prompt once one is picked, and its own text again from the first row', async () => {
    const { onUpdate } = await render(makeNode({ system_prompt: 'Route it.' }));
    await openPicker();
    await act(async () => row('p1').click());
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({
        prompt_id: 'p1',
        system_prompt: 'Route it.',
      }),
    });

    await render(makeNode({ system_prompt: 'Route it.', prompt_id: 'p1' }), {
      onUpdate,
    });
    expect(promptTrigger().textContent).toContain('Support reply');
    // No card under the field: the picker opens the prompt.
    expect(container.querySelector('[data-slot="prompt-preview"]')).toBeNull();
    expect(container.textContent).not.toContain('You answer from the wiki.');
    await openPicker();
    await act(async () => firstRow().click());
    await act(async () => undefined);
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({ prompt_id: null }),
    });
    // Back on its own text, which opens to be written.
    expect(viewText()!.value).toBe('Route it.');
  });

  it("names a prompt the list doesn't hold from the workflow's ref details", async () => {
    await render(makeNode({ prompt_id: 'p9' }), {
      attachedPrompts: [{ id: 'p9', label: "Lena's rules" }],
      promptAddedBy: (id) => (id === 'p9' ? 'Added by lena@example.com' : null),
    });
    expect(promptTrigger().textContent).toContain("Lena's rules");
    // Remove-only: who added it shows under it.
    expect(container.textContent).toContain('Added by lena@example.com');
    await openPicker();
    const kept = row('p9');
    expect(kept.textContent).toContain('Added by lena@example.com');
    expect(kept.querySelector('[data-slot="combobox-row-action"]')).toBeNull();
  });

  it('says someone else added an unlisted prompt with no sponsor on record', async () => {
    await render(makeNode({ prompt_id: 'p9' }), {
      attachedPrompts: [{ id: 'p9', label: 'Owner rules' }],
    });
    expect(container.textContent).toContain(
      'agents.form.sponsors.addedByOther',
    );
  });

  // Filed in the workflow's folder, as the agent form files its prompts.
  it("saves the step's text as a prompt and switches the step to it", async () => {
    const { onUpdate, onPromptViewChange } = await render(
      makeNode({ system_prompt: 'Route it.' }),
      { holderFolderId: 'f1' },
    );
    await openOwnView();
    await typeInView('Route by team.');
    await act(async () =>
      button('agents.workflow.builder.saveAsPrompt')!.click(),
    );
    // The text as typed goes on the step first, so leaving the new prompt
    // unsaved loses nothing.
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({ system_prompt: 'Route by team.' }),
    });
    expect(onPromptViewChange).toHaveBeenLastCalledWith(true);
    const shown = shownView()!;
    // Crumbed by what was pressed, not Add prompt.
    expect(shown.textContent).toContain('agents.workflow.builder.saveAsPrompt');
    expect(shown.textContent).not.toContain('modals.prompts.addPrompt');
    expect(viewText()!.value).toBe('Route by team.');
    const name = shown.querySelector<HTMLInputElement>('input')!;
    expect(name.value).toBe('People Ops answer');
    await act(async () => button('modals.prompts.save')!.click());
    await act(async () => undefined);
    expect(service.createPrompt).toHaveBeenCalledWith(
      { name: 'People Ops answer', content: 'Route by team.', folder_id: 'f1' },
      'tok',
    );
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({ prompt_id: 'new-1' }),
    });
    expect(container.querySelector('[data-slot="prompt-view"]')).toBeNull();
    expect(onPromptViewChange).toHaveBeenLastCalledWith(false);
  });

  it('holds Save as prompt on a broken template, as Save', async () => {
    const { onUpdate } = await render(makeNode({ system_prompt: 'Route it.' }));
    await openOwnView();
    // The unchanged text can still be saved as a prompt.
    expect(button('agents.workflow.builder.saveAsPrompt')!.disabled).toBe(
      false,
    );
    await typeInView('Route {{ agent.query }} {% if x %} it.');
    const saveAs = button('agents.workflow.builder.saveAsPrompt')!;
    expect(saveAs.disabled).toBe(true);
    await act(async () => saveAs.click());
    expect(onUpdate).not.toHaveBeenCalled();
    expect(service.createPrompt).not.toHaveBeenCalled();
  });

  it('offers Save as prompt only once the step has text', async () => {
    await render(makeNode({ system_prompt: '  ' }));
    await openOwnView();
    expect(button('agents.workflow.builder.saveAsPrompt')).toBeUndefined();
    await typeInView('Route it.');
    expect(button('agents.workflow.builder.saveAsPrompt')).toBeDefined();
  });

  it('opens a saved prompt in the panel, warns who else uses it, and goes back to the step', async () => {
    const { onPromptViewChange } = await render(makeNode({ prompt_id: 'p1' }));
    await openPromptView('p1');
    expect(onPromptViewChange).toHaveBeenLastCalledWith(true);
    const view = container.querySelector('[data-slot="prompt-view"]')!;
    expect(view.textContent).toContain(
      'agents.workflow.builder.promptChangesApply',
    );
    // The panel's sections step aside for the view.
    expect(container.textContent).not.toContain(
      'agents.form.sections.knowledge',
    );
    const crumb = Array.from(view.querySelectorAll('button')).find(
      (item) => item.textContent === 'People Ops answer',
    )!;
    await act(async () => crumb.click());
    expect(container.querySelector('[data-slot="prompt-view"]')).toBeNull();
    expect(onPromptViewChange).toHaveBeenLastCalledWith(false);
    expect(promptTrigger().textContent).toContain('Support reply');
  });

  it('leaves the open workflow out of who else a change reaches', async () => {
    await render(makeNode({ prompt_id: 'p1' }), { agentId: 'w1' });
    await openPromptView('p1');
    const view = container.querySelector('[data-slot="prompt-view"]')!;
    expect(view.textContent).toContain(
      'agents.workflow.builder.promptChangesApply:settings.usage.agentsShort',
    );
    expect(view.textContent).not.toContain('settings.usage.workflowsShort');
  });

  it('warns of nothing on a prompt only the open workflow uses', async () => {
    await render(makeNode({ prompt_id: 'p2' }), { agentId: 'w1' });
    await openPromptView('p2');
    const view = container.querySelector('[data-slot="prompt-view"]')!;
    expect(view).not.toBeNull();
    expect(view.textContent).not.toContain(
      'agents.workflow.builder.promptChangesApply',
    );
  });

  it('opens a built-in prompt to read, without the shared-changes warning', async () => {
    await render(makeNode({ prompt_id: 'default' }));
    const view = await rowAction('default');
    expect(view.getAttribute('aria-label')).toBe('settings.prompts.viewNamed');
    await act(async () => view.click());
    await act(async () => undefined);
    const shown = container.querySelector('[data-slot="prompt-view"]')!;
    expect(shown).not.toBeNull();
    expect(shown.textContent).not.toContain(
      'agents.workflow.builder.promptChangesApply',
    );
    expect(button('modals.prompts.save')).toBeUndefined();
  });

  it('names the message, says what empty sends, and sits with the output', async () => {
    await render(makeNode());
    const headings = Array.from(container.querySelectorAll('h3')).map(
      (h) => h.textContent,
    );
    expect(headings).toEqual([
      'agents.form.sections.knowledge',
      'agents.form.sections.model',
      'agents.workflow.builder.inputOutput',
    ]);
    const io = Array.from(container.querySelectorAll('section'))[2];
    expect(io.textContent).toContain('agents.workflow.builder.message');
    expect(io.textContent).toContain('agents.workflow.builder.messageHint');
    expect(io.textContent).toContain('agents.workflow.builder.outputVariable');
    expect(container.textContent).not.toContain('promptTemplate"');
    expect(container.textContent).not.toContain(
      'agents.workflow.builder.systemPrompt',
    );
  });

  // Closing the node panel or opening another node leaves the prompt view:
  // unsaved text asks first, as the crumb does.
  describe('leaving the step', () => {
    const openView = () => openPromptView('p1');
    const leaveButton = () =>
      Array.from(document.body.querySelectorAll('button')).find(
        (item) => item.textContent === 'components.unsavedChanges.dontSave',
      );

    it('goes on at once with nothing unsaved', async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      const { onPromptViewChange } = await render(
        makeNode({ prompt_id: 'p1' }),
        { leaveRef },
      );
      const then = vi.fn();
      await act(async () => leaveRef.current!(then));
      expect(then).toHaveBeenCalledTimes(1);

      await openView();
      await act(async () => leaveRef.current!(then));
      expect(then).toHaveBeenCalledTimes(2);
      expect(container.querySelector('[data-slot="prompt-view"]')).toBeNull();
      expect(onPromptViewChange).toHaveBeenLastCalledWith(false);
      expect(leaveButton()).toBeUndefined();
    });

    it("asks while the prompt has unsaved text, and goes on once it's left", async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      await render(makeNode({ prompt_id: 'p1' }), { leaveRef });
      await openView();
      await typeInView('Answer from the handbook.');
      const then = vi.fn();
      await act(async () => leaveRef.current!(then));
      expect(then).not.toHaveBeenCalled();
      expect(
        container.querySelector('[data-slot="prompt-view"]'),
      ).not.toBeNull();
      await act(async () => leaveButton()!.click());
      expect(then).toHaveBeenCalledTimes(1);
      expect(container.querySelector('[data-slot="prompt-view"]')).toBeNull();
    });

    // Its text isn't in the graph: the builder's own exits ask for it.
    it('tells the builder while the prompt has unsaved text', async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      const { onPromptDirtyChange } = await render(
        makeNode({ prompt_id: 'p1' }),
        { leaveRef },
      );
      await openView();
      expect(onPromptDirtyChange).not.toHaveBeenCalledWith(true);
      await typeInView('Answer from the handbook.');
      expect(onPromptDirtyChange).toHaveBeenLastCalledWith(true);
      await act(async () => leaveRef.current!(vi.fn()));
      await act(async () => leaveButton()!.click());
      expect(onPromptDirtyChange).toHaveBeenLastCalledWith(false);
    });

    it("asks about the step's own unsaved text, and Save and leave puts it on the step", async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      const { onUpdate, onPromptDirtyChange } = await render(
        makeNode({ system_prompt: 'Route it.' }),
        { leaveRef },
      );
      await openOwnView();
      await typeInView('Route by team.');
      expect(onPromptDirtyChange).toHaveBeenLastCalledWith(true);
      const then = vi.fn();
      await act(async () => leaveRef.current!(then));
      expect(then).not.toHaveBeenCalled();
      expect(shownView()).not.toBeNull();
      // The dialog names the step, as it names a saved prompt.
      expect(document.body.textContent).toContain(
        'components.unsavedChanges.saveDescriptionNamed:People Ops answer',
      );
      const saveAndLeave = Array.from(
        document.body.querySelectorAll('button'),
      ).find((item) => item.textContent === 'components.unsavedChanges.save')!;
      await act(async () => saveAndLeave.click());
      await act(async () => undefined);
      expect(onUpdate).toHaveBeenLastCalledWith({
        config: expect.objectContaining({ system_prompt: 'Route by team.' }),
      });
      expect(then).toHaveBeenCalledTimes(1);
      expect(shownView()).toBeNull();
      expect(onPromptDirtyChange).toHaveBeenLastCalledWith(false);
    });

    it("drops the step's own unsaved text on Leave without saving", async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      const { onUpdate } = await render(
        makeNode({ system_prompt: 'Route it.' }),
        { leaveRef },
      );
      await openOwnView();
      await typeInView('Route by team.');
      const then = vi.fn();
      await act(async () => leaveRef.current!(then));
      await act(async () => leaveButton()!.click());
      expect(then).toHaveBeenCalledTimes(1);
      expect(shownView()).toBeNull();
      expect(onUpdate).not.toHaveBeenCalled();
    });

    it('lets go of the step once its panel is gone', async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      await render(makeNode(), { leaveRef });
      expect(leaveRef.current).not.toBeNull();
      await act(async () => root.render(<div />));
      expect(leaveRef.current).toBeNull();
    });
  });
});
