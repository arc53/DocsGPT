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
  { ...node('broken', 'agent', 2), data: { model_id: 'local-model' } },
  node('busy', 'agent', 3),
  node('waiting', 'ask_person', 4),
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
  { ...step('waiting', 'waiting'), nodeType: 'ask_person' },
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
      byName[b.querySelector('[title]')!.textContent!] = b;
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
      waiting: 'warning',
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
  it('names failed and waiting steps beside their other details', () => {
    const r = rows();
    expect(r.broken.textContent).toContain(
      'activity.history.status.failed · local-model',
    );
    expect(r.waiting.textContent).toContain('activity.history.status.waiting');
  });

  it('uses the builder’s localized model names, including hosted aliases', () => {
    const modelNames = {
      alias: 'Reports / EU (hosted DocsGPT)',
      'local-model': 'Office model',
    };
    const models = ['docsgpt-local', 'alias', 'local-model'];
    act(() => {
      root.render(
        <WorkflowMiniMap
          nodes={models.map((model_id, index) => ({
            ...node(`Step ${index}`, 'agent', index),
            data: { model_id },
          }))}
          modelNames={modelNames}
          activeNodeId={null}
          executionSteps={models.map((_, index) =>
            step(`Step ${index}`, 'completed'),
          )}
        />,
      );
    });
    // A saved hosted id stays labelled even after it leaves the catalogue.
    expect(container.textContent).toContain(
      'conversation.models.hostedDocsGPT',
    );
    expect(container.textContent).not.toContain('docsgpt-local');
    for (const label of Object.values(modelNames)) {
      expect(container.textContent).toContain(label);
      expect(container.querySelector(`[title="${label}"]`)).not.toBeNull();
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
