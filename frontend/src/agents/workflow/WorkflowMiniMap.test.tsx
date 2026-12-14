import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type { WorkflowNode } from '../types/workflow';
import type { WorkflowExecutionStep } from './workflowPreviewSlice';
import { WorkflowMiniMap } from './WorkflowPreview';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const node = (
  id: string,
  type: WorkflowNode['type'],
  y: number,
): WorkflowNode => ({
  id,
  type,
  title: id,
  position: { x: 0, y },
  data: {},
});

const nodes = [
  node('start', 'start', 0),
  node('done', 'agent', 1),
  node('broken', 'agent', 2),
  node('busy', 'agent', 3),
];

const step = (
  nodeId: string,
  status: WorkflowExecutionStep['status'],
): WorkflowExecutionStep => ({
  nodeId,
  nodeType: 'agent',
  nodeTitle: nodeId,
  status,
});

const steps = [
  step('done', 'completed'),
  step('broken', 'failed'),
  step('busy', 'running'),
];

describe('WorkflowMiniMap', () => {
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

  const rows = (activeNodeId: string | null = null) => {
    act(() => {
      root.render(
        <WorkflowMiniMap
          nodes={nodes}
          activeNodeId={activeNodeId}
          executionSteps={steps}
        />,
      );
    });
    const byName: Record<string, HTMLButtonElement> = {};
    container.querySelectorAll<HTMLButtonElement>('button').forEach((b) => {
      byName[b.textContent ?? ''] = b;
    });
    return byName;
  };

  // No i18n instance in this test: t() renders the key.
  const START = 'agents.workflow.nodes.start';

  const tokens = (el: HTMLElement) => el.className.split(/\s+/);

  it('gives each step a named glyph and tints only failed steps', () => {
    const r = rows();
    for (const [key, level] of Object.entries({
      done: 'success',
      broken: 'danger',
      busy: 'progress',
      [START]: 'neutral',
    })) {
      const glyph = r[key].querySelector('[data-slot="status-glyph"]');
      expect(glyph?.getAttribute('data-level')).toBe(level);
      expect(glyph?.getAttribute('aria-label')).toBeTruthy();
      expect(tokens(r[key]).includes('bg-destructive/10')).toBe(
        key === 'broken',
      );
      expect(tokens(r[key])).not.toContain('bg-success/10');
    }
  });
  it('keeps selection independent from failure', () => {
    const r = rows('broken');
    expect(tokens(r.broken)).toEqual(
      expect.arrayContaining(['ring-primary', 'ring-2', 'bg-destructive/10']),
    );
  });
  it('says a running step is retrying', () => {
    act(() => {
      root.render(
        <WorkflowMiniMap
          nodes={nodes}
          activeNodeId="busy"
          executionSteps={[
            { ...step('busy', 'running'), attempt: 2, maxAttempts: 3 },
          ]}
        />,
      );
    });
    expect(container.textContent).toContain(
      'agents.workflow.preview.retryingOf',
    );
  });
});
