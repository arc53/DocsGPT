import type { ResourceUsage } from '../settings/types';

/**
 * How many agents use a resource: the ones the caller can open and the
 * ones they can't. A missing `used_by` (an older server) counts as none.
 *
 * Args:
 *   usage: The resource's `used_by`.
 *
 * Returns:
 *   The number of agents.
 */
export const agentUseCount = (
  usage: ResourceUsage | null | undefined,
): number => (usage?.agents?.length ?? 0) + (usage?.others ?? 0);

/**
 * A resource's use with one agent left out (the workflow open in the
 * builder, which a change to its own prompt reaches anyway).
 *
 * Args:
 *   usage: The resource's `used_by`.
 *   agentId: The agent to leave out; none leaves the use as it is.
 *
 * Returns:
 *   The use without that agent.
 */
export const usageWithout = (
  usage: ResourceUsage | null | undefined,
  agentId: string | null | undefined,
): ResourceUsage | null | undefined =>
  usage && agentId
    ? {
        ...usage,
        agents: (usage.agents ?? []).filter((agent) => agent.id !== agentId),
      }
    : usage;

/**
 * How many workflows and how many other agents use a resource, the ones the
 * caller can open and the ones they can't (`others`, of which
 * `others_workflows` are workflows). An older server sends no
 * `others_workflows`, so its hidden uses all count as agents.
 *
 * Args:
 *   usage: The resource's `used_by`.
 *
 * Returns:
 *   `agents` (classic and research) and `workflows`.
 */
export const agentUseCounts = (
  usage: ResourceUsage | null | undefined,
): { agents: number; workflows: number } => {
  const listed = usage?.agents ?? [];
  const workflows =
    listed.filter((agent) => agent.agent_type === 'workflow').length +
    (usage?.others_workflows ?? 0);
  return { agents: agentUseCount(usage) - workflows, workflows };
};
