import { act, type ComponentProps } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { type Node } from 'reactflow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import NodePanel from './NodePanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const agentNode: Node = {
  id: 'classify',
  type: 'agent',
  position: { x: 0, y: 0 },
  data: { title: 'Classify request' },
};

const startNode: Node = {
  id: 'start',
  type: 'start',
  position: { x: 0, y: 0 },
  data: { label: 'Start' },
};

describe('NodePanel', () => {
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
    subview = false,
    extra: Partial<ComponentProps<typeof NodePanel>> = {},
  ) => {
    const handlers = {
      onClose: vi.fn(),
      onDuplicate: vi.fn(),
      onDelete: vi.fn(),
      onUpdate: vi.fn(),
    };
    act(() => {
      root.render(
        <NodePanel node={node} subview={subview} {...handlers} {...extra}>
          <div data-testid="body">body</div>
        </NodePanel>,
      );
    });
    return handlers;
  };

  const menuTrigger = () =>
    container.querySelector(
      '[aria-label="agents.workflow.builder.nodeActions"]',
    ) as HTMLButtonElement | null;

  it('is a docked side panel with the tile, title, and type and id as its description', () => {
    render(agentNode);
    const panel = container.querySelector('[data-slot="side-panel"]')!;
    expect(panel.tagName).toBe('ASIDE');
    const header = panel.querySelector('[data-slot="panel-header"]')!;
    expect(header.querySelector('h2')!.textContent).toBe('Classify request');
    expect(header.textContent).toContain('agents.workflow.builder.aiAgent');
    expect(header.textContent).toContain('classify');
    expect(header.querySelector('.bg-secondary')).not.toBeNull();
  });

  it('can be expanded', () => {
    render(agentNode);
    expect(
      container.querySelector('[aria-label="sidePanel.expand"]'),
    ).not.toBeNull();
  });

  it('offers Duplicate and Delete node in the node menu', () => {
    const { onDuplicate, onDelete } = render(agentNode);
    const trigger = menuTrigger();
    expect(trigger).not.toBeNull();
    act(() => {
      trigger!.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const items = Array.from(
      document.querySelectorAll('[role="menuitem"]'),
    ) as HTMLElement[];
    expect(items.map((i) => i.textContent)).toEqual([
      'agents.workflow.builder.duplicateNode',
      'agents.workflow.builder.deleteNode',
    ]);
    expect(items[1].getAttribute('data-variant')).toBe('destructive');
    act(() => items[0].click());
    expect(onDuplicate).toHaveBeenCalled();
    expect(onDelete).not.toHaveBeenCalled();
  });

  it('has no node menu and no title field for the start node', () => {
    render(startNode);
    expect(menuTrigger()).toBeNull();
    expect(container.querySelector('input')).toBeNull();
    expect(container.textContent).not.toContain('cannotDeleteStart');
  });

  it('closes from the header', () => {
    const { onClose } = render(agentNode);
    const close = container.querySelector(
      '[aria-label="sidePanel.close"]',
    ) as HTMLButtonElement;
    act(() => close.click());
    expect(onClose).toHaveBeenCalled();
  });

  it('edits the title on the background surface and renders the body', () => {
    const { onUpdate } = render(agentNode);
    const label = container.querySelector(
      '[data-slot="form-field-label"]',
    ) as HTMLElement;
    expect(label.className).toContain('bg-background');
    expect(container.querySelector('[data-testid="body"]')).not.toBeNull();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  // A step's prompt fills the body: the title field steps aside and the
  // panel takes at least half the canvas, keeping the step's header.
  it('gives a subview the body and at least half the width', () => {
    Object.defineProperty(container, 'clientWidth', { value: 1200 });
    render(agentNode, true);
    const panel = container.querySelector<HTMLElement>(
      '[data-slot="side-panel"]',
    )!;
    expect(panel.dataset.width).toBe('600');
    expect(
      container
        .querySelector('[role="separator"]')
        ?.getAttribute('aria-valuemin'),
    ).toBe('600');
    expect(container.querySelector('input')).toBeNull();
    expect(container.querySelector('[data-testid="body"]')).not.toBeNull();
    expect(panel.querySelector('h2')!.textContent).toBe('Classify request');
  });

  // An AI Agent step's Start from an agent sits above its title, and its
  // Copy from agent… leads the node menu.
  it("puts the type's lead above the title and its items first in the menu", () => {
    const copy = vi.fn();
    render(agentNode, false, {
      lead: <div data-testid="lead">lead</div>,
      menuOptions: [{ label: 'copy-from-agent', onClick: copy }],
    });
    const lead = container.querySelector('[data-testid="lead"]')!;
    const title = container.querySelector('input')!;
    expect(
      lead.compareDocumentPosition(title) &
        globalThis.Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    act(() => {
      menuTrigger()!.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const items = Array.from(
      document.querySelectorAll('[role="menuitem"]'),
    ) as HTMLElement[];
    expect(items.map((i) => i.textContent)).toEqual([
      'copy-from-agent',
      'agents.workflow.builder.duplicateNode',
      'agents.workflow.builder.deleteNode',
    ]);
    act(() => items[0].click());
    expect(copy).toHaveBeenCalled();
  });

  it('drops the lead while a subview has the body', () => {
    render(agentNode, true, { lead: <div data-testid="lead">lead</div> });
    expect(container.querySelector('[data-testid="lead"]')).toBeNull();
  });
});
