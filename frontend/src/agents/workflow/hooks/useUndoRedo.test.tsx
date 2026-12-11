import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type { Edge, Node } from 'reactflow';

import { useUndoRedo } from './useUndoRedo';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const node = (id: string): Node => ({
  id,
  position: { x: 0, y: 0 },
  data: {},
});

describe('useUndoRedo', () => {
  let container: HTMLDivElement;
  let root: Root;
  let history: ReturnType<typeof useUndoRedo>;
  let setNodes: (nodes: Node[]) => void;
  let shown: Node[];

  function Probe() {
    const [nodes, setNodesState] = useState<Node[]>([node('a')]);
    const [edges, setEdges] = useState<Edge[]>([]);
    setNodes = setNodesState;
    shown = nodes;
    history = useUndoRedo({
      nodes,
      edges,
      setNodes: setNodesState,
      setEdges,
    });
    return null;
  }

  beforeEach(async () => {
    container = document.createElement('div');
    root = createRoot(container);
    await act(async () => root.render(<Probe />));
  });

  afterEach(() => {
    act(() => root.unmount());
  });

  const ids = (nodes: Node[] | undefined) => nodes?.map((n) => n.id);

  // What Undo or Redo would restore, read without restoring it.
  it('peeks at the snapshot Undo and Redo would restore', async () => {
    expect(history.peekUndo()).toBeUndefined();
    expect(history.peekRedo()).toBeUndefined();

    await act(async () => history.takeSnapshot());
    await act(async () => setNodes([node('a'), node('b')]));
    expect(ids(history.peekUndo()?.nodes)).toEqual(['a']);
    expect(history.peekRedo()).toBeUndefined();
    expect(ids(shown)).toEqual(['a', 'b']);

    await act(async () => history.undo());
    expect(ids(shown)).toEqual(['a']);
    expect(history.peekUndo()).toBeUndefined();
    expect(ids(history.peekRedo()?.nodes)).toEqual(['a', 'b']);
    expect(ids(shown)).toEqual(['a']);
  });
});
