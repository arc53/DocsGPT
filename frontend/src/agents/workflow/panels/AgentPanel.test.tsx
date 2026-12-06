import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { type Node } from 'reactflow';

vi.mock('../../../modals/AddToolModal', () => ({ default: () => null }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

// The Knowledge and Tools pickers read the sources and connections from the
// store (AgentPanel.pickers.test.tsx covers them).
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      preference: { token: null, sourceDocs: [] },
      connectors: { connections: [], catalog: [] },
    }),
  useDispatch: () => vi.fn(),
}));

import type { UserTool } from '../workflowHelpers';
import AgentPanel from './AgentPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const makeNode = (config: Record<string, unknown> = {}): Node => ({
  id: 'agent_1',
  type: 'agent',
  position: { x: 0, y: 0 },
  data: {
    title: 'Classify',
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

describe('AgentPanel', () => {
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
    document.body.innerHTML = '';
  });

  const render = (
    node: Node,
    jsonSchemaText = '',
    availableTools: UserTool[] = [],
  ) => {
    const onUpdate = vi.fn();
    act(() => {
      root.render(
        <MemoryRouter>
          <AgentPanel
            node={node}
            onUpdate={onUpdate}
            nodes={[node]}
            edges={[]}
            availableModels={[]}
            availableTools={availableTools}
            documentOptions={[]}
            jsonSchemaText={jsonSchemaText}
            jsonSchemaError={null}
            modelSupportsStructuredOutput
            onJsonSchemaChange={vi.fn()}
            onReloadTools={vi.fn(async () => [])}
          />
        </MemoryRouter>,
      );
    });
    return { onUpdate };
  };

  const advancedToggle = () =>
    Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('agents.workflow.builder.advancedSettings'),
    ) as HTMLButtonElement;

  // The agent form's order and names, then the step's own input and output.
  it('groups the fields like the agent form, then Input and output', () => {
    render(makeNode());
    const headings = Array.from(container.querySelectorAll('h3')).map(
      (h) => h.textContent,
    );
    expect(headings).toEqual([
      'agents.form.sections.knowledge',
      'agents.form.sections.model',
      'agents.workflow.builder.inputOutput',
    ]);
  });

  it("labels its fields in sentence case with the agent form's names", () => {
    render(makeNode());
    const text = container.textContent ?? '';
    expect(text).toContain('agents.form.sections.agentType');
    expect(text).toContain('agents.form.sections.prompt');
    expect(text).not.toContain('agents.workflow.builder.agentType');
    const labels = Array.from(container.querySelectorAll('label')).map(
      (label) => label.textContent,
    );
    expect(labels).toContain('agents.form.sections.model');
    expect(labels).not.toContain('agents.workflow.builder.model');
  });

  it('stacks Agent type and Model at full width in the narrow panel', () => {
    render(makeNode());
    const modelSection = container.querySelectorAll('section')[1];
    expect(modelSection.querySelector('.grid')).toBeNull();
    const triggers = modelSection.querySelectorAll('[role="combobox"]');
    expect(triggers).toHaveLength(2);
    triggers.forEach((trigger) =>
      expect(trigger.className).toContain('w-full'),
    );
  });

  it('streams through a Switch with a description, not a Checkbox', () => {
    const { onUpdate } = render(makeNode());
    expect(container.querySelector('[role="checkbox"]')).toBeNull();
    const toggle = container.querySelector(
      '[role="switch"]',
    ) as HTMLButtonElement;
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(container.textContent).toContain(
      'agents.workflow.builder.streamToUserDescription',
    );
    act(() => toggle.click());
    expect(onUpdate).toHaveBeenCalledWith({
      config: expect.objectContaining({ stream_to_user: false }),
    });
  });

  it('keeps advanced settings closed when none is set', () => {
    render(makeNode());
    const toggle = advancedToggle();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    // Folded: the fields wait in a closed, inert Collapsible.
    const body = document.getElementById(
      toggle.getAttribute('aria-controls')!,
    )!;
    expect(body.dataset.state).toBe('closed');
    expect(body.hasAttribute('inert')).toBe(true);
    act(() => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(body.dataset.state).toBe('open');
    expect(container.textContent).toContain(
      'agents.workflow.builder.filePassing',
    );
  });

  it('opens advanced settings when one of them is set', () => {
    render(makeNode({ file_passing: 'native' }));
    expect(advancedToggle().getAttribute('aria-expanded')).toBe('true');
  });

  it('opens advanced settings when the step streams other than a summary', () => {
    render(makeNode({ stream_output: 'none' }));
    expect(advancedToggle().getAttribute('aria-expanded')).toBe('true');
    expect(container.textContent).toContain(
      'agents.workflow.builder.streamOutput',
    );
  });

  it('opens advanced settings when a schema is present', () => {
    render(makeNode({ json_schema: { type: 'object' } }), '{"type":"object"}');
    expect(advancedToggle().getAttribute('aria-expanded')).toBe('true');
  });
  it('opens advanced settings on a retry policy and edits what it retries', () => {
    const { onUpdate } = render(makeNode({ retry: { max_attempts: 3 } }));
    expect(advancedToggle().getAttribute('aria-expanded')).toBe('true');
    const chip = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'agents.workflow.retry.onChoice.invalid_output',
    ) as HTMLButtonElement;
    expect(chip.getAttribute('aria-pressed')).toBe('true');
    act(() => chip.click());
    expect(onUpdate).toHaveBeenCalledWith({
      config: expect.objectContaining({
        retry: { max_attempts: 3, on: ['transient'] },
      }),
    });
  });

  it('leaves the retry choices off while the node never retries', () => {
    render(makeNode());
    const chip = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'agents.workflow.retry.onChoice.transient',
    ) as HTMLButtonElement;
    expect(chip.disabled).toBe(true);
  });

  const refundTool = (requireApproval: boolean): UserTool => ({
    id: 'tool_1',
    name: 'refunds',
    displayName: 'Refunds',
    actions: [
      { name: 'look_up', active: true, require_approval: false },
      { name: 'issue_refund', active: true, require_approval: requireApproval },
    ],
  });

  const approvalWarning = () =>
    Array.from(container.querySelectorAll('[data-slot="alert"]')).find((a) =>
      a.textContent?.includes('agents.workflow.builder.approvalToolWarning'),
    );

  it('warns when a picked tool has an action that asks for approval', () => {
    render(makeNode({ tools: ['tool_1'] }), '', [refundTool(true)]);
    const alert = approvalWarning();
    expect(alert).toBeDefined();
    expect(alert!.getAttribute('data-variant')).toBe('warning');
  });

  it('does not warn when the picked tools never ask', () => {
    render(makeNode({ tools: ['tool_1'] }), '', [refundTool(false)]);
    expect(approvalWarning()).toBeUndefined();
  });

  it('does not warn about a gated tool the step does not use', () => {
    render(makeNode({ tools: [] }), '', [refundTool(true)]);
    expect(approvalWarning()).toBeUndefined();
  });
});
