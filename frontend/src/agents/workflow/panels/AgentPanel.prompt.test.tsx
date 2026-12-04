import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import type { Node } from 'reactflow';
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
    }: {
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
            nodes={[node]}
            edges={[]}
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
  const button = (text: string) =>
    Array.from(container.querySelectorAll<HTMLButtonElement>('button')).find(
      (item) => item.textContent?.includes(text),
    );
  const stepTextarea = () =>
    container.querySelector<HTMLTextAreaElement>(
      'textarea[aria-label="agents.form.sections.prompt"]',
    );

  it("starts on the step's own prompt, written in the variables editor", async () => {
    await render(makeNode({ system_prompt: 'Route it.' }));
    expect(promptTrigger().textContent).toContain(
      'agents.workflow.builder.promptWritten',
    );
    const textarea = stepTextarea()!;
    expect(textarea.value).toBe('Route it.');
    expect(textarea.getAttribute('placeholder')).toBe(
      'agents.workflow.builder.stepPromptPlaceholder',
    );
    // Not the fixed 3-row box: the message's editor, with Add context.
    expect(textarea.getAttribute('rows')).not.toBe('3');
    expect(
      container.textContent!.split('agents.workflow.variables.addContext'),
    ).toHaveLength(3);
    await openPicker();
    const leading = document.body.querySelector<HTMLElement>('[cmdk-item]')!;
    expect(leading.textContent).toContain(
      'agents.workflow.builder.promptWriteHere',
    );
    expect(leading.textContent).toContain(
      'agents.workflow.builder.promptWriteHereDescription',
    );
    expect(leading.getAttribute('data-checked')).toBe('true');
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
    expect(stepTextarea()).toBeNull();
    expect(promptTrigger().textContent).toContain('Support reply');
    const preview = container.querySelector('[data-slot="prompt-preview"]')!;
    expect(preview.textContent).toContain('You answer from the wiki.');
    await openPicker();
    await act(async () =>
      document.body.querySelector<HTMLElement>('[cmdk-item]')!.click(),
    );
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({ prompt_id: null }),
    });
  });

  it("names a prompt the list doesn't hold from the workflow's ref details", async () => {
    await render(makeNode({ prompt_id: 'p9' }), {
      attachedPrompts: [{ id: 'p9', label: "Lena's rules" }],
      promptAddedBy: (id) => (id === 'p9' ? 'Added by lena@example.com' : null),
    });
    expect(promptTrigger().textContent).toContain("Lena's rules");
    // Remove-only: no preview to open it from, and who added it under it.
    expect(container.querySelector('[data-slot="prompt-preview"]')).toBeNull();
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
    await act(async () =>
      button('agents.workflow.builder.saveAsPrompt')!.click(),
    );
    expect(onPromptViewChange).toHaveBeenLastCalledWith(true);
    const view = container.querySelector('[data-slot="prompt-view"]')!;
    expect(view).not.toBeNull();
    // Crumbed by what was pressed, not Add prompt.
    expect(view.textContent).toContain('agents.workflow.builder.saveAsPrompt');
    expect(view.textContent).not.toContain('modals.prompts.addPrompt');
    const content = view.querySelector<HTMLTextAreaElement>('textarea')!;
    expect(content.value).toBe('Route it.');
    const name = view.querySelector<HTMLInputElement>('input')!;
    expect(name.value).toBe('People Ops answer');
    await act(async () => button('modals.prompts.save')!.click());
    await act(async () => undefined);
    expect(service.createPrompt).toHaveBeenCalledWith(
      { name: 'People Ops answer', content: 'Route it.', folder_id: 'f1' },
      'tok',
    );
    expect(onUpdate).toHaveBeenLastCalledWith({
      config: expect.objectContaining({ prompt_id: 'new-1' }),
    });
    expect(container.querySelector('[data-slot="prompt-view"]')).toBeNull();
    expect(onPromptViewChange).toHaveBeenLastCalledWith(false);
  });

  it('offers Save as prompt only once the step has text', async () => {
    await render(makeNode({ system_prompt: '  ' }));
    expect(button('agents.workflow.builder.saveAsPrompt')).toBeUndefined();
  });

  it('opens a saved prompt in the panel, warns who else uses it, and goes back to the step', async () => {
    const { onPromptViewChange } = await render(makeNode({ prompt_id: 'p1' }));
    const preview = container.querySelector('[data-slot="prompt-preview"]')!;
    await act(async () =>
      preview.querySelector<HTMLButtonElement>('button')!.click(),
    );
    await act(async () => undefined);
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
    const preview = container.querySelector('[data-slot="prompt-preview"]')!;
    await act(async () =>
      preview.querySelector<HTMLButtonElement>('button')!.click(),
    );
    await act(async () => undefined);
    const view = container.querySelector('[data-slot="prompt-view"]')!;
    expect(view.textContent).toContain(
      'agents.workflow.builder.promptChangesApply:settings.usage.agentsShort',
    );
    expect(view.textContent).not.toContain('settings.usage.workflowsShort');
  });

  it('warns of nothing on a prompt only the open workflow uses', async () => {
    await render(makeNode({ prompt_id: 'p2' }), { agentId: 'w1' });
    const preview = container.querySelector('[data-slot="prompt-preview"]')!;
    await act(async () =>
      preview.querySelector<HTMLButtonElement>('button')!.click(),
    );
    await act(async () => undefined);
    const view = container.querySelector('[data-slot="prompt-view"]')!;
    expect(view).not.toBeNull();
    expect(view.textContent).not.toContain(
      'agents.workflow.builder.promptChangesApply',
    );
  });

  it('opens a built-in prompt to read, without the shared-changes warning', async () => {
    await render(makeNode({ prompt_id: 'default' }));
    const preview = container.querySelector('[data-slot="prompt-preview"]')!;
    const view = preview.querySelector<HTMLButtonElement>('button')!;
    expect(view.textContent).toBe('settings.prompts.viewPrompt');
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
    const openView = async () => {
      const preview = container.querySelector('[data-slot="prompt-preview"]')!;
      await act(async () =>
        preview.querySelector<HTMLButtonElement>('button')!.click(),
      );
      await act(async () => undefined);
    };
    const typeInView = async (text: string) => {
      const content = container.querySelector<HTMLTextAreaElement>(
        '[data-slot="prompt-view"] textarea',
      )!;
      const setter = Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        'value',
      )!.set!;
      await act(async () => {
        setter.call(content, text);
        content.dispatchEvent(new Event('input', { bubbles: true }));
      });
    };
    const leaveButton = () =>
      Array.from(document.body.querySelectorAll('button')).find(
        (item) => item.textContent === 'settings.prompts.leaveWithoutSaving',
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

    it('lets go of the step once its panel is gone', async () => {
      const leaveRef = { current: null as ((then: () => void) => void) | null };
      await render(makeNode(), { leaveRef });
      expect(leaveRef.current).not.toBeNull();
      await act(async () => root.render(<div />));
      expect(leaveRef.current).toBeNull();
    });
  });
});
