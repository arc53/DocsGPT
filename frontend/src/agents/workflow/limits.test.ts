import type { Edge, Node } from 'reactflow';

import { overlongPath, workflowLimits } from './limits';

const node = (id: string, type: string, parentNode?: string): Node => ({
  id,
  type,
  parentNode,
  data: { title: id },
  position: { x: 0, y: 0 },
});
const connect = (...ids: string[]): Edge[] =>
  ids.slice(1).map((target, i) => ({
    id: `${ids[i]}-${target}`,
    source: ids[i],
    target,
  }));

function chain(count: number) {
  const nodes = [
    node('start', 'start'),
    ...Array.from({ length: count - 2 }, (_, i) => node(`n${i}`, 'state')),
    node('end', 'end'),
  ];
  return { nodes, edges: connect(...nodes.map((n) => n.id)) };
}

describe('workflow limits', () => {
  it('reads the file and execution limits independently', () => {
    expect(
      workflowLimits({
        workflow_max_visits: 50,
        agent_import_max_workflow_nodes: 200,
      }),
    ).toEqual({ visits: 50, fileNodes: 200 });
    expect(
      workflowLimits({
        workflow_max_visits: 20,
        agent_import_max_workflow_nodes: 3,
      }),
    ).toEqual({ visits: 20, fileNodes: 3 });
    for (const value of [0, null, -2, 2.5, '25', Infinity, undefined]) {
      expect(
        workflowLimits({
          workflow_max_visits: value,
          agent_import_max_workflow_nodes: value,
        }),
      ).toEqual({ visits: 50, fileNodes: 50 });
    }
    expect(workflowLimits(null)).toEqual({ visits: 50, fileNodes: 50 });
  });

  it.each([49, 50, 51, 200])(
    'counts both endpoints of a %i-visit path',
    (count) => {
      const { nodes, edges } = chain(count);
      expect(overlongPath(nodes, edges, 50)).toEqual(
        count > 50 ? { visits: count } : null,
      );
    },
  );

  it.each(['condition', 'ask_person'])(
    'keeps the exits of a %s separate through a join',
    (kind) => {
      const { nodes, edges } = chain(50);
      nodes[1].type = kind;
      const second = Array.from({ length: 46 }, (_, i) =>
        node(`b${i}`, 'agent'),
      );
      nodes.push(...second);
      edges.push(...connect('n0', ...second.map((n) => n.id), 'n47'));
      expect(overlongPath(nodes, edges, 50)).toBeNull();

      nodes.push(node('extra', 'state'));
      edges.pop();
      edges.push(...connect('b45', 'extra', 'n47'));
      expect(overlongPath(nodes, edges, 50)).toEqual({ visits: 51 });
    },
  );

  it('stops at End and leaves repeats for the runtime guard', () => {
    const { nodes, edges } = chain(201);
    edges[1].target = 'n0';
    expect(overlongPath(nodes, edges, 50)).toBeNull();
    edges[1].target = 'end';
    edges.push(...connect('end', 'n1'));
    expect(overlongPath(nodes, edges, 50)).toBeNull();
  });

  it('takes only the first ordinary edge in preview or stored order', () => {
    const { nodes, edges } = chain(51);
    edges.unshift({ id: 'z', source: 'start', target: 'end' });
    expect(overlongPath(nodes, edges, 50, 'preview')).toBeNull();
    expect(overlongPath(nodes, edges, 50, 'publish')).toEqual({ visits: 51 });
  });

  it('starts a separate count at the entry of a reachable Loop body', () => {
    const { nodes, edges } = chain(3);
    nodes[1].type = 'loop';
    nodes[1].data.title = 'Invoices';
    const body = Array.from({ length: 50 }, (_, i) =>
      node(`b${i}`, 'state', 'n0'),
    );
    nodes.push(node('note', 'note', 'n0'), ...body);
    edges.push(...connect(...body.map((n) => n.id)));
    expect(overlongPath(nodes, edges, 50)).toBeNull();
    nodes.push(node('extra', 'state', 'n0'));
    edges.push(...connect('b49', 'extra'));
    expect(overlongPath(nodes, edges, 50)).toEqual({
      visits: 51,
      loop: 'Invoices',
    });

    edges[0].target = 'end';
    expect(overlongPath(nodes, edges, 50)).toBeNull();
  });

  it('handles deep paths without growing the call stack', () => {
    const { nodes, edges } = chain(15000);
    expect(overlongPath(nodes, edges, 50)).toEqual({ visits: 15000 });
  });
});
