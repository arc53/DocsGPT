import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { type Node } from 'reactflow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import LoopPanel from './LoopPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const HINT = 'agents.workflow.builder.loopConcurrencyHint';

const loopNode = (concurrency: number): Node => ({
  id: 'each',
  type: 'loop',
  position: { x: 0, y: 0 },
  data: { title: 'Each', config: { items: 'extracted.items', concurrency } },
});

describe('LoopPanel', () => {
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

  it.each([1, 4])(
    'says once, under both number fields, what one item at a time does (set to %i)',
    (concurrency) => {
      act(() => {
        root.render(
          <LoopPanel node={loopNode(concurrency)} onUpdate={vi.fn()} />,
        );
      });

      const hints = Array.from(container.querySelectorAll('p')).filter(
        (p) => p.textContent === HINT,
      );
      expect(hints).toHaveLength(1);
      // The row above it holds Items at once and Most items, and nothing else.
      const row = hints[0].previousElementSibling!;
      expect(row.querySelectorAll('input[type="number"]')).toHaveLength(2);
      expect(row.textContent).toContain(
        'agents.workflow.builder.loopConcurrency',
      );
      expect(row.textContent).toContain('agents.workflow.builder.loopMaxItems');
    },
  );
});
