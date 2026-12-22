import type { TFunction } from 'i18next';
import type { Edge, Node } from 'reactflow';

export type WorkflowLimits = { visits: number; fileNodes: number };
export const DEFAULT_WORKFLOW_LIMITS: WorkflowLimits = {
  visits: 50,
  fileNodes: 50,
};

/** Read the two independent limits from /api/config, including file overrides. */
export function workflowLimits(config: unknown): WorkflowLimits {
  const data = (config ?? {}) as Record<string, unknown>;
  const limit = (value: unknown, fallback: number) =>
    typeof value === 'number' && Number.isSafeInteger(value) && value > 0
      ? value
      : fallback;
  return {
    visits: limit(data.workflow_max_visits, DEFAULT_WORKFLOW_LIMITS.visits),
    fileNodes: limit(
      data.agent_import_max_workflow_nodes,
      DEFAULT_WORKFLOW_LIMITS.fileNodes,
    ),
  };
}

export type OverlongPath = { visits: number; loop?: string };

/** A file counts every branch, including nodes a run might never visit. */
export function fileLimitMessage(t: TFunction, nodes: number, limit: number) {
  return nodes > limit
    ? t('agents.workflow.limits.fileOver', { nodes, limit })
    : null;
}

/** A file or instance limit can change after the browser's last check. */
export function fileLimitRefusal(
  t: TFunction,
  data: Record<string, unknown> | null,
) {
  if (
    data?.code !== 'workflow_file_node_limit' ||
    typeof data.nodes !== 'number' ||
    typeof data.limit !== 'number'
  )
    return null;
  return fileLimitMessage(t, data.nodes, data.limit);
}

/**
 * Count each reachable path through a branch once, including its shared tail.
 * Finish each node after its successors. A way back to an active ancestor
 * has no length yet. Only the runtime knows how often it will be taken.
 * Keep this in sync with docsgpt/agents/workflows/limits.py.
 */
function pathLengths(entry: string, outgoing: Map<string, string[]>) {
  const lengths = new Map<string, number>();
  const active = new Set<string>();
  const stack = [{ id: entry, finishing: false }];
  while (stack.length) {
    const { id, finishing } = stack.pop()!;
    const targets = outgoing.get(id) ?? [];
    if (finishing) {
      active.delete(id);
      let longest = 0;
      for (const target of targets) {
        longest = Math.max(longest, lengths.get(target) ?? 0);
      }
      lengths.set(id, longest + 1);
    } else if (!active.has(id) && !lengths.has(id)) {
      active.add(id);
      stack.push({ id, finishing: true });
      for (let i = targets.length - 1; i >= 0; i--) {
        stack.push({ id: targets[i], finishing: false });
      }
    }
  }
  return lengths;
}

/** A reachable path that needs too many visits even without repeating a node. */
export function overlongPath(
  nodes: Node[],
  edges: Edge[],
  limit: number,
  action: 'preview' | 'publish' = 'publish',
): OverlongPath | null {
  if (nodes.length <= limit) return null;
  const start = nodes.find((n) => n.type === 'start');
  if (!start) return null;

  const byId = new Map(nodes.map((n) => [n.id, n]));
  const entries = new Map<string, Set<string>>();
  for (const { id, type, parentNode } of nodes) {
    if (!parentNode || type === 'note') continue;
    const body = entries.get(parentNode) ?? new Set<string>();
    body.add(id);
    entries.set(parentNode, body);
  }

  // The stored graph reads edges by id. A preview uses the order sent.
  const ordered =
    action === 'preview'
      ? edges
      : [...edges].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const outgoing = new Map<string, string[]>();
  for (const { source, target } of ordered) {
    const from = byId.get(source);
    const to = byId.get(target);
    if (!from || !to || from.parentNode !== to.parentNode) continue;
    if (from.parentNode && from.type !== 'note') {
      entries.get(from.parentNode)?.delete(target);
    }
    const targets = outgoing.get(source) ?? [];
    // The engine stops at End. Only decisions and answers can choose an exit.
    if (
      from.type !== 'end' &&
      (from.type === 'condition' ||
        from.type === 'ask_person' ||
        !targets.length)
    ) {
      targets.push(target);
      outgoing.set(source, targets);
    }
  }

  const lengths = pathLengths(start.id, outgoing);
  const visits = lengths.get(start.id)!;
  if (visits > limit) return { visits };
  for (const [loop, candidates] of entries) {
    if (!lengths.has(loop) || candidates.size !== 1) continue;
    const [entry] = candidates;
    const itemVisits = pathLengths(entry, outgoing).get(entry)!;
    if (itemVisits > limit) {
      return { visits: itemVisits, loop: byId.get(loop)?.data.title || loop };
    }
  }
  return null;
}

export function pathLimitMessage(
  t: TFunction,
  path: OverlongPath,
  limit: number,
) {
  return t(
    path.loop
      ? 'agents.workflow.limits.loopOver'
      : 'agents.workflow.limits.pathOver',
    { ...path, limit, interpolation: { escapeValue: false } },
  );
}
