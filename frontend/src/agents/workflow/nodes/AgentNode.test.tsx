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
  ) => {
    act(() => {
      root.render(
        <ReactFlowProvider>
          <WorkflowModelsContext.Provider value={{ m1: 'DocsGPT Model' }}>
            <WorkflowPromptNamesContext.Provider value={prompts}>
              <AgentNode
                data={{ title: 'People Ops answer', config }}
                selected={false}
              />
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

  it("names a step's own prompt", () => {
    render({ model_id: 'm1', system_prompt: 'Route it.', prompt_id: null });
    expect(lines()[0].textContent).toBe('agents.workflow.nodes.ownPrompt');
  });

  it('says own prompt for an older step saved without the text key', () => {
    render({ model_id: 'm1' });
    expect(lines()[0].textContent).toBe('agents.workflow.nodes.ownPrompt');
  });

  it('draws no prompt line while the step has none yet', () => {
    render({ model_id: 'm1', system_prompt: '', prompt_id: null });
    expect(container.textContent).not.toContain('ownPrompt');
    expect(lines()[0].textContent).toBe('DocsGPT Model');
  });

  it("names a preset by its id and a prompt it can't name as unknown", () => {
    render({ model_id: 'm1', prompt_id: 'creative' }, {});
    expect(lines()[0].textContent).toBe('creative');
    render({ model_id: 'm1', prompt_id: 'p9' }, {});
    expect(lines()[0].textContent).toBe('agents.form.sponsors.unknownItem');
  });
});
