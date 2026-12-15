import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { type Node } from 'reactflow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
  Trans: ({ i18nKey }: { i18nKey: string }) => i18nKey,
}));

import ConditionPanel from './ConditionPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const node: Node = {
  id: 'condition_1',
  type: 'condition',
  position: { x: 0, y: 0 },
  data: {
    title: 'Route',
    config: {
      mode: 'simple',
      cases: [
        {
          name: 'People Ops',
          expression: 'category.contains("people")',
          sourceHandle: 'case_0',
        },
      ],
    },
  },
};

const aiNode: Node = {
  ...node,
  data: {
    title: 'Route',
    config: {
      mode: 'ai',
      cases: [
        {
          name: 'Billing',
          description: 'Invoices and payments',
          expression: '',
          sourceHandle: 'case_0',
        },
      ],
    },
  },
};

describe('ConditionPanel', () => {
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

  const render = (target: Node = node) => {
    const onUpdate = vi.fn();
    act(() => {
      root.render(
        <ConditionPanel
          node={target}
          onUpdate={onUpdate}
          onRemoveBranch={vi.fn()}
          nodes={[target]}
          edges={[]}
        />,
      );
    });
    return { onUpdate };
  };

  const fieldLabels = () =>
    Array.from(
      container.querySelectorAll('[data-slot="form-field-label"]'),
    ).map((l) => l.textContent);

  it('picks the mode with a ToggleGroup that fills its row', () => {
    const { onUpdate } = render();
    const group = container.querySelector('[role="radiogroup"]')!;
    // The group draws its own track; no hand-built wrapper around it.
    expect(group.className).toContain('bg-muted');
    expect(group.classList.contains('w-full')).toBe(true);
    expect(group.parentElement!.className).not.toContain('bg-muted');
    const advanced = Array.from(group.querySelectorAll('button')).find(
      (b) => b.textContent === 'agents.workflow.builder.modeAdvanced',
    )!;
    act(() => advanced.click());
    expect(onUpdate).toHaveBeenCalledWith({
      config: expect.objectContaining({ mode: 'advanced' }),
    });
  });

  it('labels the branch name, variable, operator and value fields', () => {
    render();
    const labels = Array.from(
      container.querySelectorAll('[data-slot="form-field-label"]'),
    ).map((l) => l.textContent);
    expect(labels).toEqual([
      'agents.workflow.builder.branchName',
      'agents.workflow.builder.variable',
      'agents.workflow.builder.operator',
      'agents.workflow.builder.value',
    ]);
  });

  it('wires the operator label to its select, with no aria-label', () => {
    render();
    const trigger = container.querySelector('[role="combobox"]')!;
    expect(trigger.hasAttribute('aria-label')).toBe(false);
    const label = container.querySelector(`label[for="${trigger.id}"]`);
    expect(label?.textContent).toBe('agents.workflow.builder.operator');
  });

  it('adds a condition with an outline pill button', () => {
    const { onUpdate } = render();
    const add = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('agents.workflow.builder.addCondition'),
    )!;
    expect(add.getAttribute('data-variant')).toBe('outline');
    act(() => add.click());
    const cases = onUpdate.mock.calls[0][0].config.cases;
    expect(cases).toHaveLength(2);
    expect(cases[1].sourceHandle).toBe('case_1');
  });

  it('switches to AI mode', () => {
    const { onUpdate } = render();
    const ai = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'agents.workflow.builder.modeAi',
    )!;
    act(() => ai.click());
    expect(onUpdate).toHaveBeenCalledWith({
      config: expect.objectContaining({ mode: 'ai' }),
    });
  });

  it('asks an AI decision for its input, question and described branches', () => {
    render(aiNode);
    const labels = fieldLabels();
    expect(labels).toEqual(
      expect.arrayContaining([
        'agents.workflow.builder.aiInput',
        'agents.workflow.builder.aiInstructions',
        'agents.workflow.builder.branchName',
        'agents.workflow.builder.branchDescription',
        'agents.workflow.builder.outputVariable',
        'agents.workflow.builder.minConfidence',
      ]),
    );
    expect(labels).not.toContain('agents.workflow.builder.variable');
    expect(container.textContent).toContain('agents.workflow.nodes.branch');
    const description = Array.from(container.querySelectorAll('textarea')).find(
      (area) => area.value === 'Invoices and payments',
    );
    expect(description).toBeDefined();
  });

  it('offers Else when no branch fits as an opt-in with a threshold', () => {
    const { onUpdate } = render(aiNode);
    expect(container.textContent).toContain(
      'agents.workflow.builder.elseWhenNoFit',
    );
    expect(fieldLabels()).not.toContain('agents.workflow.builder.fitThreshold');
    const toggle = container.querySelector<HTMLButtonElement>(
      '[data-slot="switch"]',
    )!;
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    act(() => toggle.click());
    expect(onUpdate).toHaveBeenCalledWith({
      config: expect.objectContaining({ else_when_no_fit: true }),
    });

    render({
      ...aiNode,
      data: {
        ...aiNode.data,
        config: { ...aiNode.data.config, else_when_no_fit: true },
      },
    });
    expect(fieldLabels()).toContain('agents.workflow.builder.fitThreshold');
  });

  it('adds a branch to an AI decision', () => {
    const { onUpdate } = render(aiNode);
    const add = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('agents.workflow.builder.addBranch'),
    )!;
    act(() => add.click());
    const cases = onUpdate.mock.calls[0][0].config.cases;
    expect(cases).toHaveLength(2);
    expect(cases[1].sourceHandle).toBe('case_1');
  });
});
