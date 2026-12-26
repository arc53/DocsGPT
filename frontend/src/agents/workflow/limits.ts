import type { TFunction } from 'i18next';
import isEqual from 'lodash/isEqual';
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

// Longest simple paths through arbitrary cycles can take exponential work.
// Bound extra edge and ancestor checks across the graph, including Loop bodies.
const MAX_CYCLE_CHECKS = 50_000;
type CycleBudget = { remaining: number };

/** A path can leave the cyclic region only once. Count just its longest tail. */
function branchFits(
  entry: string,
  outgoing: Map<string, string[]>,
  tails: Map<string, number>,
  active: Set<string>,
  blocked: Set<string>,
  limit: number,
  budget: CycleBudget,
) {
  const seen = new Set([entry]);
  const pending = [entry];
  let longestTail = 0;
  while (pending.length) {
    for (const target of outgoing.get(pending.pop()!) ?? []) {
      if (--budget.remaining <= 0) return false;
      if (active.has(target)) {
        blocked.add(target);
      } else if (tails.has(target)) {
        longestTail = Math.max(longestTail, tails.get(target)!);
      } else if (!seen.has(target)) {
        seen.add(target);
        pending.push(target);
      }
      if (active.size + seen.size + longestTail > limit) return false;
    }
  }
  return true;
}

/**
 * A suffix checked at a greater depth still fits if every exit skipped
 * there is still blocked by an ancestor. More blocked exits can only
 * shorten it. Record those ancestors as each branch finishes.
 */
function checkCycles(
  entry: string,
  outgoing: Map<string, string[]>,
  tails: Map<string, number>,
  limit: number,
  budget: CycleBudget,
) {
  const active = new Set([entry]);
  const checked = new Map<string, { depth: number; blocked: Set<string> }>();
  const frame = (id: string) => ({ id, next: 0, blocked: new Set<string>() });
  const stack = [frame(entry)];
  // Leave unresolved cycles to the engine's visit guard.
  while (stack.length && budget.remaining > 0) {
    const current = stack[stack.length - 1];
    const { id, blocked } = current;
    const target = outgoing.get(id)![current.next++];
    if (target === undefined) {
      blocked.delete(id);
      checked.set(id, { depth: stack.length, blocked });
      stack.pop();
      active.delete(id);
      const parent = stack[stack.length - 1];
      if (parent) {
        budget.remaining -= blocked.size;
        for (const ancestor of blocked) parent.blocked.add(ancestor);
      }
      continue;
    }

    budget.remaining--;
    if (active.has(target)) {
      blocked.add(target);
    } else if (tails.has(target)) {
      const visits = stack.length + tails.get(target)!;
      if (visits > limit) return visits;
    } else if (stack.length === limit) {
      return stack.length + 1;
    } else {
      const previous = checked.get(target);
      if (previous) {
        budget.remaining -= previous.blocked.size;
        if (
          previous.depth >= stack.length + 1 &&
          [...previous.blocked].every((ancestor) => active.has(ancestor))
        ) {
          for (const ancestor of previous.blocked) blocked.add(ancestor);
          continue;
        }
      }
      if (
        outgoing.get(id)!.length > 1 &&
        branchFits(target, outgoing, tails, active, blocked, limit, budget)
      ) {
        continue;
      }
      active.add(target);
      stack.push(frame(target));
    }
  }
  return null;
}

/**
 * Ignoring back edges gives a real path and exact lengths for all nodes
 * that cannot reach a cycle. Check alternate entries only when they could
 * change whether the run fits. Keep in sync with workflows/limits.py.
 */
function pathLengths(
  entry: string,
  outgoing: Map<string, string[]>,
  limit: number,
  budget: CycleBudget,
) {
  const lengths = new Map<string, number>();
  const tails = new Map<string, number>();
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
      if (targets.every((target) => tails.has(target))) {
        tails.set(id, longest + 1);
      }
    } else if (!active.has(id) && !lengths.has(id)) {
      active.add(id);
      stack.push({ id, finishing: true });
      for (let i = targets.length - 1; i >= 0; i--) {
        stack.push({ id: targets[i], finishing: false });
      }
    }
  }
  if (
    !tails.has(entry) &&
    lengths.get(entry)! <= limit &&
    limit < lengths.size
  ) {
    const visits = checkCycles(entry, outgoing, tails, limit, budget);
    if (visits) lengths.set(entry, visits);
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

  // Decisions have the same choices in both actions, regardless of edge order.
  for (const [source, targets] of outgoing) {
    if (targets.length > 1) outgoing.set(source, [...new Set(targets)].sort());
  }
  const budget = { remaining: MAX_CYCLE_CHECKS };
  const lengths = pathLengths(start.id, outgoing, limit, budget);
  const visits = lengths.get(start.id)!;
  if (visits > limit) return { visits };
  for (const [loop, candidates] of entries) {
    if (!lengths.has(loop) || candidates.size !== 1) continue;
    const [entry] = candidates;
    const itemVisits = pathLengths(entry, outgoing, limit, budget).get(entry)!;
    if (itemVisits > limit) {
      return { visits: itemVisits, loop: byId.get(loop)?.data.title || loop };
    }
  }
  return null;
}

type SentGraph = {
  nodes: { id: string; type?: string; data?: unknown }[];
  edges: { id: string; source: string; target: string }[];
};

/** What the path check reads of a graph as it is sent, by node and edge id. */
function pathInputs({ nodes, edges }: SentGraph) {
  return {
    nodes: Object.fromEntries(
      nodes.map(({ id, type, data }) => [
        id,
        [type, (data as { parent_id?: string } | null)?.parent_id ?? null],
      ]),
    ),
    edges: Object.fromEntries(
      edges.map(({ id, source, target }) => [id, [source, target]]),
    ),
  };
}

/**
 * Whether a save leaves every path as last saved, so a published workflow
 * may keep one over the limit. Keep in sync with workflows/limits.py.
 */
export function samePathInputs(saved: string | null, sent: SentGraph) {
  return (
    saved !== null &&
    isEqual(pathInputs(JSON.parse(saved) as SentGraph), pathInputs(sent))
  );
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
