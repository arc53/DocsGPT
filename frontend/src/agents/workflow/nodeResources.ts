import { createContext } from 'react';
import type { Node } from 'reactflow';

import type { ResourceState } from '../types';

/** Tool, source and prompt ids a workflow's agent nodes reference, lowercased. */
export type NodeResourceIds = {
  tool: Set<string>;
  source: Set<string>;
  prompt: Set<string>;
};

const KEYS = { tool: 'tools', source: 'sources', prompt: 'prompt_id' } as const;

function idsOf(value: unknown): string[] {
  if (Array.isArray(value)) return value.map(String);
  return value ? [String(value)] : [];
}

/**
 * The tool, source and prompt ids the agent nodes reference now.
 *
 * Args:
 *   nodes: The canvas nodes (an agent node keeps them in `data.config`).
 */
export function nodeResourceIds(nodes: Node[]): NodeResourceIds {
  const ids: NodeResourceIds = {
    tool: new Set(),
    source: new Set(),
    prompt: new Set(),
  };
  for (const node of nodes) {
    if (node.type !== 'agent') continue;
    const config = (node.data?.config ?? {}) as Record<string, unknown>;
    for (const type of ['tool', 'source', 'prompt'] as const)
      idsOf(config[KEYS[type]]).forEach((id) =>
        ids[type].add(id.toLowerCase()),
      );
  }
  return ids;
}

/**
 * Stopped node resources still on the canvas, so one removed here (not yet
 * saved) leaves the notice.
 *
 * Args:
 *   states: `resource_states` from the workflow read.
 *   ids: What the nodes reference now.
 */
export function stoppedNodeResources(
  states: ResourceState[],
  ids: NodeResourceIds,
): ResourceState[] {
  return states.filter(
    (item) =>
      item.state === 'stopped' && ids[item.type].has(item.id.toLowerCase()),
  );
}

/** Tool and source ids `resource_states` marks deleted, lowercased. */
export type DeletedNodeResources = {
  tool: ReadonlySet<string>;
  source: ReadonlySet<string>;
};

/**
 * The deleted tools and sources, provided by the builder so the canvas
 * nodes (rendered by React Flow, out of reach of props) leave them out of
 * their counts.
 */
export const WorkflowDeletedResourcesContext =
  createContext<DeletedNodeResources>({ tool: new Set(), source: new Set() });

/**
 * The tools and sources that were deleted: a step still lists them until
 * they are taken off, but they don't run.
 *
 * Args:
 *   states: `resource_states` from the workflow read.
 */
export function deletedNodeResources(
  states: ResourceState[],
): DeletedNodeResources {
  const deleted = { tool: new Set<string>(), source: new Set<string>() };
  for (const item of states)
    if (
      item.state === 'stopped' &&
      item.reason === 'deleted' &&
      item.type !== 'prompt'
    )
      deleted[item.type].add(item.id.toLowerCase());
  return deleted;
}

/**
 * How many of a step's tools or sources weren't deleted.
 *
 * Args:
 *   ids: The step's ids.
 *   deleted: The deleted ids of that type, lowercased.
 */
export function liveResourceCount(
  ids: readonly string[] | undefined,
  deleted: ReadonlySet<string>,
): number {
  return (ids ?? []).filter((id) => !deleted.has(id.toLowerCase())).length;
}

/**
 * The nodes with one tool, source or prompt taken off every agent node; a
 * step that loses its prompt runs its own text again.
 *
 * Args:
 *   nodes: The canvas nodes.
 *   item: The tool, source or prompt to take off.
 */
export function withoutNodeResource(
  nodes: Node[],
  item: Pick<ResourceState, 'type' | 'id'>,
): Node[] {
  const key = KEYS[item.type];
  const id = item.id.toLowerCase();
  return nodes.map((node) => {
    const config = node.data?.config;
    if (node.type !== 'agent' || !config || config[key] === undefined)
      return node;
    const kept = idsOf(config[key]).filter((ref) => ref.toLowerCase() !== id);
    if (kept.length === idsOf(config[key]).length) return node;
    return {
      ...node,
      data: {
        ...node.data,
        config: {
          ...config,
          [key]: Array.isArray(config[key])
            ? kept
            : (kept[0] ?? (item.type === 'prompt' ? null : '')),
        },
      },
    };
  });
}
