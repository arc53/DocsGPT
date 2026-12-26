import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { ReactFlowProvider } from 'reactflow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values && 'count' in values ? `${key}:${values.count}` : key,
  }),
}));

import { WorkflowModelsContext } from '../WorkflowModelsContext';
import {
  type DeletedNodeResources,
  WorkflowDeletedResourcesContext,
} from '../nodeResources';
import { WorkflowPromptNamesContext } from '../stepPrompt';
import { AgentNode } from './index';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

type Config = Record<string, unknown>;

describe('AgentNode', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = (
    config: Config,
    prompts: Record<string, string> = { p1: 'Support reply — cite sources' },
    deleted: DeletedNodeResources = { tool: new Set(), source: new Set() },
  ) => {
    act(() => {
      root.render(
        <ReactFlowProvider>
          <WorkflowModelsContext.Provider value={{ m1: 'DocsGPT Model' }}>
            <WorkflowPromptNamesContext.Provider value={prompts}>
              <WorkflowDeletedResourcesContext.Provider value={deleted}>
                <AgentNode
                  data={{ title: 'People Ops answer', config }}
                  selected={false}
                />
              </WorkflowDeletedResourcesContext.Provider>
            </WorkflowPromptNamesContext.Provider>
          </WorkflowModelsContext.Provider>
        </ReactFlowProvider>,
      );
    });
  };

  const lines = () =>
    Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="agent-node-line"]'),
    );

  it('distinguishes an inherited model from a missing selection', () => {
    render({ model_id: null });
    expect(container.textContent).toContain('modals.importAgent.inheritModel');
    render({ model_id: '' });
    expect(container.textContent).not.toContain(
      'modals.importAgent.inheritModel',
    );
  });

  it('leads with the saved prompt, then the model and counts, then the output', () => {
    render({
      agent_type: 'classic',
      model_id: 'm1',
      prompt_id: 'p1',
      sources: ['s1'],
      folders: [],
      tools: ['t1', 't2'],
      output_variable: 'draft',
    });
    expect(lines()).toHaveLength(2);
    const [prompt, meta] = lines();
    const output = container.querySelector<HTMLElement>('.font-mono')!;
    expect(
      meta.compareDocumentPosition(output) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(prompt.textContent).toBe('Support reply — cite sources');
    expect(prompt.querySelector('.truncate')).not.toBeNull();
    expect(meta.textContent).toContain('DocsGPT Model');
    const knowledge = meta.querySelector<HTMLElement>(
      '[data-slot="agent-node-knowledge"]',
    )!;
    expect(knowledge.textContent).toContain('1');
    expect(knowledge.getAttribute('title')).toBe(
      'agents.workflow.nodes.knowledgeCount:1',
    );
    const tools = meta.querySelector<HTMLElement>(
      '[data-slot="agent-node-tools"]',
    )!;
    expect(tools.getAttribute('title')).toBe(
      'agents.workflow.nodes.toolsCount:2',
    );
    expect(output.textContent).toBe('draft');
    // The agent type stays in the panel.
    expect(container.textContent).not.toContain('agents.form.agentTypes');
  });

  it("counts a step's knowledge folders with its sources", () => {
    render({ model_id: 'm1', sources: ['s1'], folders: ['f1', 'f2'] });
    expect(
      container.querySelector('[data-slot="agent-node-knowledge"]')!
        .textContent,
    ).toContain('3');
    expect(
      container.querySelector('[data-slot="agent-node-tools"]'),
    ).toBeNull();
  });

  it("doesn't count tools or sources that were deleted", () => {
    render(
      {
        model_id: 'm1',
        sources: ['S1', 's2'],
        folders: ['f1'],
        tools: ['T1', 't2'],
      },
      undefined,
      { tool: new Set(['t1', 't2']), source: new Set(['s1']) },
    );
    expect(
      container.querySelector('[data-slot="agent-node-knowledge"]')!
        .textContent,
    ).toContain('2');
    expect(
      container.querySelector('[data-slot="agent-node-tools"]'),
    ).toBeNull();
  });

  // The card names it as the panel's prompt picker does.
  it("names a step's own prompt as written for this agent", () => {
    render({ model_id: 'm1', system_prompt: 'Route it.', prompt_id: null });
    expect(lines()[0].textContent).toBe(
      'agents.workflow.builder.promptWritten',
    );
  });

  it('says written for this agent for an older step saved without the text key', () => {
    render({ model_id: 'm1' });
    expect(lines()[0].textContent).toBe(
      'agents.workflow.builder.promptWritten',
    );
  });

  it('says there is no prompt while the step has none yet', () => {
    render({ model_id: 'm1', system_prompt: '', prompt_id: null });
    const [prompt, meta] = lines();
    expect(prompt.textContent).toBe('agents.workflow.nodes.noPrompt');
    expect(prompt.querySelector('svg.text-warning')).not.toBeNull();
    expect(meta.textContent).toBe('DocsGPT Model');
  });

  // The API keeps a null text, which runs nothing: the step has no prompt.
  it('says there is no prompt for a step whose text is null', () => {
    render({ model_id: 'm1', system_prompt: null, prompt_id: null });
    const [prompt] = lines();
    expect(prompt.textContent).toBe('agents.workflow.nodes.noPrompt');
    expect(prompt.querySelector('svg.text-warning')).not.toBeNull();
  });

  it("names a preset by its id and a prompt it can't name as unknown", () => {
    render({ model_id: 'm1', prompt_id: 'creative' }, {});
    expect(lines()[0].textContent).toBe('creative');
    render({ model_id: 'm1', prompt_id: 'p9' }, {});
    expect(lines()[0].textContent).toBe('agents.form.sponsors.unknownItem');
  });
});
