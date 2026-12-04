import type { Node } from 'reactflow';

import type { ResourceState } from '../types';
import {
  deletedNodeResources,
  liveResourceCount,
  nodeResourceIds,
  stoppedNodeResources,
  withoutNodeResource,
} from './nodeResources';

const agentNode = (id: string, config: Record<string, unknown>): Node => ({
  id,
  type: 'agent',
  position: { x: 0, y: 0 },
  data: { title: id, config },
});

const nodes: Node[] = [
  { id: 'start', type: 'start', position: { x: 0, y: 0 }, data: {} },
  agentNode('a1', { tools: ['T1', 't2'], sources: ['s1'] }),
  agentNode('a2', { tools: ['t1'], sources: [], prompt_id: 'P1' }),
  agentNode('a3', { tools: [], prompt_id: 'default' }),
];

const state = (over: Partial<ResourceState>): ResourceState => ({
  key: 'tool:t1',
  type: 'tool',
  id: 't1',
  state: 'stopped',
  reason: 'deleted',
  ...over,
});

describe('nodeResources', () => {
  it('collects every agent node tool and source, lowercased', () => {
    const ids = nodeResourceIds(nodes);
    expect([...ids.tool].sort()).toEqual(['t1', 't2']);
    expect([...ids.source]).toEqual(['s1']);
    expect([...ids.prompt]).toEqual(['p1', 'default']);
  });

  it('keeps only stopped items still on the canvas', () => {
    const states = [
      state({}),
      state({ key: 'tool:t2', id: 't2', state: 'active', reason: null }),
      state({ key: 'source:gone', type: 'source', id: 'gone' }),
      state({ key: 'prompt:p1', type: 'prompt', id: 'p1' }),
      state({ key: 'prompt:p2', type: 'prompt', id: 'p2' }),
    ];
    expect(
      stoppedNodeResources(states, nodeResourceIds(nodes)).map((s) => s.key),
    ).toEqual(['tool:t1', 'prompt:p1']);
  });

  it('takes a tool off every agent node and leaves the rest alone', () => {
    const next = withoutNodeResource(nodes, { type: 'tool', id: 't1' });
    expect(next[1].data.config.tools).toEqual(['t2']);
    expect(next[2].data.config.tools).toEqual([]);
    expect(next[0]).toBe(nodes[0]);
    expect(next[1].data.config.sources).toEqual(['s1']);
    expect(nodeResourceIds(next).tool.has('t1')).toBe(false);
  });

  // The step goes back to its own text, which it kept.
  it('takes a prompt off the steps that run it', () => {
    const next = withoutNodeResource(nodes, { type: 'prompt', id: 'p1' });
    expect(next[2].data.config.prompt_id).toBeNull();
    expect(next[1]).toBe(nodes[1]);
    expect(next[3]).toBe(nodes[3]);
    expect(nodeResourceIds(next).prompt.has('p1')).toBe(false);
  });

  it('collects the deleted tools and sources, lowercased', () => {
    const deleted = deletedNodeResources([
      state({ id: 'T1' }),
      state({ key: 'tool:t2', id: 't2', reason: 'owner_lost_access' }),
      state({ key: 'tool:t3', id: 't3', state: 'active', reason: null }),
      state({ key: 'source:S1', type: 'source', id: 'S1' }),
      state({ key: 'prompt:p1', type: 'prompt', id: 'p1' }),
    ]);
    expect([...deleted.tool]).toEqual(['t1']);
    expect([...deleted.source]).toEqual(['s1']);
  });

  it('counts the ids that are not deleted', () => {
    const deleted = new Set(['t1']);
    expect(liveResourceCount(['T1', 't2'], deleted)).toBe(1);
    expect(liveResourceCount(undefined, deleted)).toBe(0);
  });
});
