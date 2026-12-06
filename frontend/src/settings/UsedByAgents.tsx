import type { TFunction } from 'i18next';
import { Bot, Workflow } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import { agentChatPath, agentEditPath } from '../agents/paths';
import { Button } from '../components/ui/button';
import { MetaItem } from '../components/ui/meta-line';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '../components/ui/popover';
import { SectionHeader } from '../components/ui/section-header';
import { formatCount } from '../utils/dateTimeUtils';
import { agentUseCount, agentUseCounts } from '../utils/resourceUsage';
import type { ResourceUsage } from './types';

/**
 * What a resource's use reads as, workflows named apart from the other
 * agents: "Used by 2 agents and 1 workflow" (`label`) and "2 agents and 1
 * workflow" (`short`).
 *
 * Args:
 *   t: The translate function.
 *   usage: The resource's `used_by`.
 *
 * Returns:
 *   `label` and `short`; both empty for a resource nothing uses.
 */
export function usedByLabels(
  t: TFunction,
  usage: ResourceUsage | null | undefined,
): { label: string; short: string } {
  const { agents, workflows } = agentUseCounts(usage);
  const agentsShort = t('settings.usage.agentsShort', {
    count: agents,
    formatted: formatCount(agents),
  });
  const workflowsShort = t('settings.usage.workflowsShort', {
    count: workflows,
    formatted: formatCount(workflows),
  });
  if (agents > 0 && workflows > 0)
    return {
      label: t('settings.usage.agentsAndWorkflows', {
        agents: agentsShort,
        workflows: workflowsShort,
      }),
      short: t('settings.usage.agentsAndWorkflowsShort', {
        agents: agentsShort,
        workflows: workflowsShort,
      }),
    };
  if (workflows > 0)
    return {
      label: t('settings.usage.workflows', {
        count: workflows,
        formatted: formatCount(workflows),
      }),
      short: workflowsShort,
    };
  if (agents > 0)
    return {
      label: t('settings.usage.agents', {
        count: agents,
        formatted: formatCount(agents),
      }),
      short: agentsShort,
    };
  return { label: '', short: '' };
}

/**
 * The options of a sentence that names a resource's use ("Used by 2 agents
 * and 1 workflow, which …"): `usage` is `usedByLabels`' `short`, so it
 * reads as the tile does, and `count` is every use, which picks the
 * sentence's plural (a single use reads in the singular).
 *
 * Args:
 *   t: The translate function.
 *   usage: The resource's `used_by`.
 *
 * Returns:
 *   `count` and `usage`, to pass to `t`.
 */
export function usedBySentence(
  t: TFunction,
  usage: ResourceUsage | null | undefined,
): { count: number; usage: string } {
  return { count: agentUseCount(usage), usage: usedByLabels(t, usage).short };
}

type UsedByAgentsProps = {
  usage: ResourceUsage | null | undefined;
};

/**
 * "2 agents" with the Bot icon (workflows named apart: "2 agents and 1
 * workflow"), an item in a tile's meta line, in the line's
 * own colour (`link` with `tone="current"`): where an item is used is a fact, so it doesn't
 * take the link colour. When some of those agents are the caller's to open,
 * it opens a popover headed "Used by 2 agents" that lists them as links,
 * with the ones on teammates' agents counted under the list. A link opens
 * the agent's editor when the caller may edit it (`can_edit`), else its
 * chat: the editor's route would send a viewer back to the agent list. A
 * draft they can't edit is named without a link, as its card doesn't open
 * either. Draws nothing
 * for a resource no agent uses; callers check `agentUseCount` first so a
 * `MetaLine` doesn't keep a dot for it.
 */
export default function UsedByAgents({ usage }: UsedByAgentsProps) {
  const { t } = useTranslation();
  if (agentUseCount(usage) === 0) return null;
  const { label, short } = usedByLabels(t, usage);
  // Only workflows use it: their icon, not the agent's.
  const Icon = agentUseCounts(usage).agents === 0 ? Workflow : Bot;
  const agents = usage?.agents ?? [];
  const others = usage?.others ?? 0;
  if (agents.length === 0)
    return (
      <MetaItem icon={<Icon />} title={label}>
        {short}
      </MetaItem>
    );
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="link"
          tone="current"
          size="text"
          aria-label={label}
        >
          <Icon className="size-3.5" aria-hidden="true" />
          {short}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-64" aria-label={label}>
        <SectionHeader as="h3" size="xs" title={label} />
        <ul className="mt-3 flex flex-col gap-2 text-sm">
          {agents.map((agent) => (
            <li key={agent.id} className="flex min-w-0 items-center gap-2">
              {agent.agent_type === 'workflow' ? (
                <Workflow
                  className="text-muted-foreground size-4 shrink-0"
                  aria-hidden="true"
                />
              ) : (
                <Bot
                  className="text-muted-foreground size-4 shrink-0"
                  aria-hidden="true"
                />
              )}
              {agent.can_edit || agent.status !== 'draft' ? (
                <Button variant="link" size="text" asChild>
                  <Link
                    to={
                      agent.can_edit
                        ? agentEditPath(
                            agent.id,
                            agent.agent_type === 'workflow',
                          )
                        : agentChatPath(agent.id)
                    }
                    title={agent.name}
                    className="min-w-0 shrink"
                  >
                    <span className="truncate">{agent.name}</span>
                  </Link>
                </Button>
              ) : (
                <span title={agent.name} className="truncate">
                  {agent.name}
                </span>
              )}
            </li>
          ))}
        </ul>
        {others > 0 ? (
          <p className="text-muted-foreground mt-3 text-xs">
            {t('settings.usage.others', {
              count: others,
              formatted: formatCount(others),
            })}
          </p>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}
