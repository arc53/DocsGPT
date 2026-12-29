import type { Edge, Node } from 'reactflow';

import { overlongPath, samePathInputs, workflowLimits } from './limits';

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

function cyclicChain(count: number, shortcutFirst = true) {
  const nodes = [
    node('start', 'start'),
    node('A', 'condition'),
    ...Array.from({ length: count - 4 }, (_, i) => node(`n${i}`, 'state')),
    node('B', 'condition'),
    node('end', 'end'),
  ];
  const edges = connect(...nodes.map((n) => n.id));
  edges.splice(shortcutFirst ? 1 : 2, 0, {
    id: shortcutFirst ? '0' : 'z',
    source: 'A',
    target: 'B',
  });
  edges.splice(-1, 0, ...connect('B', 'n0'));
  return { nodes, edges };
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

  it.each(['preview', 'publish'] as const)(
    'checks both entries to a cycle in either order before %s',
    (action) => {
      for (const count of [50, 51]) {
        for (const first of [true, false]) {
          const { nodes, edges } = cyclicChain(count, first);
          nodes.push(node('unreachable', 'note'));
          expect(overlongPath(nodes, edges, 50, action)).toEqual(
            count === 51 ? { visits: 51 } : null,
          );
        }
      }
    },
  );

  it.each([50, 51])(
    'keeps dense short cycles separate from a %i-visit branch',
    (count) => {
      const { nodes, edges } = cyclicChain(count);
      const group = Array.from({ length: 15 }, (_, i) => `a${i}`);
      const exits = Array.from({ length: 50 }, (_, i) => `end${i}`);
      nodes.push(...group.map((id) => node(id, 'condition')));
      nodes.push(...exits.map((id) => node(id, 'end')));
      edges.push(...connect('A', group[0]));
      for (const from of group) {
        for (const to of [...group, 'A', ...exits]) {
          if (from !== to) edges.push(...connect(from, to));
        }
      }
      expect(overlongPath(nodes, edges, 50)).toEqual(
        count === 51 ? { visits: 51 } : null,
      );
    },
  );

  it('keeps short cycles valid when many exits exhaust the search', () => {
    const decisions = Array.from({ length: 15 }, (_, i) => `d${i}`);
    const exits = Array.from({ length: 50 }, (_, i) => `end${i}`);
    const nodes = [
      node('start', 'start'),
      ...decisions.map((id) => node(id, 'condition')),
      ...exits.map((id) => node(id, 'condition')),
      node('end', 'end'),
    ];
    const edges = connect('start', decisions[0]);
    for (const id of exits) edges.push(...connect(id, id, 'end'));
    for (const from of decisions) {
      for (const to of [...decisions, ...exits]) {
        if (from !== to) edges.push(...connect(from, to));
      }
    }
    expect(overlongPath(nodes, edges, 50)).toBeNull();
  });

  it.each([50, 51])(
    'checks a %i-visit cycle with 23 splits and joins',
    (count) => {
      const { nodes, edges } = cyclicChain(count);
      for (let i = 0; i < 46; i += 2) {
        nodes[i + 2].type = 'condition';
        const other = `other${i}`;
        nodes.push(node(other, 'state'));
        edges.push(...connect(`n${i}`, other, nodes[i + 4].id));
      }
      expect(overlongPath(nodes, edges, 50)).toEqual(
        count === 51 ? { visits: 51 } : null,
      );
    },
  );

  it('uses the configured visit limit for a cycle inside a Loop item', () => {
    const body = cyclicChain(8);
    body.nodes[0].type = body.nodes[body.nodes.length - 1].type = 'state';
    const nodes = [
      node('begin', 'start'),
      node('Orders', 'loop'),
      node('done', 'end'),
      ...body.nodes.map((n) => ({ ...n, parentNode: 'Orders' })),
    ];
    const edges = [...connect('begin', 'Orders', 'done'), ...body.edges];
    expect(overlongPath(nodes, edges, 8)).toBeNull();
    expect(overlongPath(nodes, edges, 7)).toEqual({
      visits: 8,
      loop: 'Orders',
    });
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

describe('samePathInputs', () => {
  const graph = () => ({
    nodes: [
      { id: 'start', type: 'start', title: 'Start' },
      { id: 'loop', type: 'loop', data: { max_items: 5 } },
      { id: 'body', type: 'agent', data: { parent_id: 'loop' } as object },
    ],
    edges: [{ id: 'e1', source: 'start', target: 'loop' }],
  });
  type Graph = ReturnType<typeof graph>;
  const edited = (change: (g: Graph) => void) => {
    const next = graph();
    change(next);
    return samePathInputs(JSON.stringify(graph()), next);
  };

  it.each<[string, (g: Graph) => void]>([
    ['a title', (g) => (g.nodes[0].title = 'Begin')],
    ['a Loop cap', (g) => (g.nodes[1].data = { max_items: 9 })],
    ['a prompt', (g) => Object.assign(g.nodes[2].data!, { prompt: 'Hi' })],
    ['the order', (g) => g.nodes.reverse()],
  ])('ignores %s', (_, change) => expect(edited(change)).toBe(true));

  it.each<[string, (g: Graph) => void]>([
    ['a node type', (g) => (g.nodes[2].type = 'code')],
    ['a parent', (g) => (g.nodes[2].data = {})],
    [
      'an added node',
      (g) => g.nodes.push({ id: 'n', type: 'note', title: '' }),
    ],
    ['an edge end', (g) => (g.edges[0].target = 'body')],
    ['an edge id', (g) => (g.edges[0].id = 'e2')],
  ])('sees %s', (_, change) => expect(edited(change)).toBe(false));

  it('has nothing to keep before a first save', () =>
    expect(samePathInputs(null, graph())).toBe(false));
});
