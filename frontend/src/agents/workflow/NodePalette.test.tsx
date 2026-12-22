import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key} ${JSON.stringify(values)}` : key,
  }),
}));

import NodePalette from './NodePalette';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('NodePalette', () => {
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

  const render = (onAdd = vi.fn(), onDragStart = vi.fn(), nodeCount = 51) => {
    act(() => {
      root.render(
        <NodePalette
          onAdd={onAdd}
          onDragStart={onDragStart}
          limits={{ visits: 50, fileNodes: 120 }}
          nodeCount={nodeCount}
        />,
      );
    });
    return { onAdd, onDragStart };
  };

  const pill = (labelKey: string) =>
    Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes(labelKey),
    ) as HTMLButtonElement;

  it('shows both limits and warns about files without locking a large canvas', () => {
    render();
    expect(container.textContent).toContain(
      'agents.workflow.limits.visits {"limit":50}',
    );
    expect(container.textContent).toContain(
      'agents.workflow.limits.file {"nodes":51,"limit":120}',
    );
    expect(container.querySelector('[data-level="warning"]')).toBeNull();
    const { onAdd } = render(vi.fn(), vi.fn(), 121);
    expect(
      container.querySelector('[data-level="warning"]')?.textContent,
    ).toContain('agents.workflow.limits.fileOver {"nodes":121,"limit":120}');
    act(() => pill('agents.workflow.nodes.condition').click());
    expect(onAdd).toHaveBeenCalledWith('condition');
  });

  it('renders each node type as a draggable button', () => {
    render();
    const buttons = container.querySelectorAll('button');
    expect(buttons).toHaveLength(8);
    buttons.forEach((button) => {
      expect(button.getAttribute('type')).toBe('button');
      expect(button.getAttribute('draggable')).toBe('true');
    });
  });

  it('adds a node of the pill type on click', () => {
    const { onAdd } = render();
    act(() => pill('agents.workflow.nodes.condition').click());
    expect(onAdd).toHaveBeenCalledWith('condition');
    act(() => pill('agents.workflow.builder.aiAgent').click());
    expect(onAdd).toHaveBeenLastCalledWith('agent');
  });

  it('starts a drag with the pill type', () => {
    const { onDragStart } = render();
    const button = pill('agents.workflow.nodes.code');
    act(() => {
      button.dispatchEvent(new Event('dragstart', { bubbles: true }));
    });
    expect(onDragStart).toHaveBeenCalledWith(expect.anything(), 'code');
  });

  it('shows the shared tone on the icon square, with no hover swap', () => {
    render();
    const square = pill('agents.workflow.nodes.end').querySelector(
      'span',
    ) as HTMLElement;
    expect(square.className).toContain('bg-success/10');
    // Radius by role: a tinted icon square at size-8 is rounded-md.
    expect(square.className).toContain('rounded-md');
    expect(container.innerHTML).not.toContain('group-hover:');
  });

  it('explains click-to-add under the groups', () => {
    render();
    expect(container.textContent).toContain(
      'agents.workflow.builder.paletteHint',
    );
  });

  it('lists Ask a Person under Logic & Data with its hint and warning tone', () => {
    const { onAdd } = render();
    const button = pill('agents.workflow.nodes.askPerson');
    expect(button.textContent).toContain(
      'agents.workflow.builder.askPersonHint',
    );
    expect(button.querySelector('span')!.className).toContain('bg-warning/10');
    // After If / Else, in the Logic group.
    const labels = Array.from(container.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    const ask = labels.findIndex((l) =>
      l?.includes('agents.workflow.nodes.askPerson'),
    );
    expect(labels[ask - 1]).toContain('agents.workflow.nodes.condition');
    act(() => button.click());
    expect(onAdd).toHaveBeenCalledWith('ask_person');
  });
});
