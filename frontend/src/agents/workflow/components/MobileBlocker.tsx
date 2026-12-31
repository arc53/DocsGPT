import { StatusTag } from '@/components/ui/status-mark';
import { Monitor } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';

import { BackLink } from '../../../navigation/SectionPageHeader';
import SectionShell from '../../../navigation/SectionShell';
import {
  buildAgentSection,
  getVisibleGroups,
} from '../../../navigation/sections';
import { selectAnalyticsEnabled } from '../../../preferences/preferenceSlice';
import AgentPageToolbar, {
  LastUsedMeta,
} from '../../components/AgentPageToolbar';
import type { GetSavedConfig } from '../../ApiWriteAllowlist';
import { useAgentMenu } from '../../hooks/useAgentMenu';
import { AGENTS_MANAGE_ROOT } from '../../paths';
import type { Agent, AgentConfig } from '../../types';

/**
 * Stands in for the builder below ``lg``, where it has no layout.
 *
 * A saved workflow gets its agent page's frame (back link, Overview title,
 * the name byline and links to its other pages, which do work on a phone)
 * so the screen isn't a dead end. The links are the agent sidebar's
 * (`buildAgentSection`) after Overview, in its order. A new one only has the way
 * back to the agent list.
 *
 * Args:
 *   agent: The saved workflow, or null for a new one.
 *   loading: The saved workflow is still loading; a spinner, so a phone
 *     doesn't show the new-workflow screen first.
 *   onDeleted: After a delete from the agent ⋯ (the builder's way back).
 *   onKeyRegenerated: A key regenerated in Access details, for the builder.
 *   onConfigChange: The config Access details saved, for the builder.
 *   getSavedConfig: The agent's saved config its allowlist saves onto.
 */
export default function MobileBlocker({
  agent,
  loading = false,
  onDeleted,
  onKeyRegenerated,
  onConfigChange,
  getSavedConfig,
}: {
  agent: Agent | null;
  loading?: boolean;
  onDeleted?: () => void;
  onKeyRegenerated?: (key: string) => void;
  onConfigChange?: (config: AgentConfig, updatedAt?: string) => void;
  getSavedConfig?: GetSavedConfig;
}) {
  const { t } = useTranslation();
  const analyticsEnabled = useSelector(selectAnalyticsEnabled);
  // The desktop builder's ⋯ offers Access details and Share on a draft too.
  const agentMenu = useAgentMenu({
    agent,
    shareable: true,
    onDeleted,
    onKeyRegenerated,
    onConfigChange,
    getSavedConfig,
  });
  if (loading) {
    return (
      <div className="h-full lg:hidden">
        <LoadingState fill="parent" />
      </div>
    );
  }
  const blocker = (titleAs: 'p' | 'h1') => (
    <EmptyState
      icon={Monitor}
      titleAs={titleAs}
      title={t('agents.workflow.mobileBlocker.title')}
      description={t('agents.workflow.mobileBlocker.body')}
    />
  );

  if (!agent?.id) {
    return (
      // h-full, not h-dvh: the page area already sits under the 56px top bar.
      <div className="bg-background flex h-full flex-col p-4 lg:hidden">
        <BackLink to={AGENTS_MANAGE_ROOT} className="self-start">
          {t('agents.title')}
        </BackLink>
        <div className="flex flex-1 flex-col justify-center">
          {blocker('h1')}
        </div>
      </div>
    );
  }

  const tabs = getVisibleGroups(
    buildAgentSection(agent.id, agent.name, true, agent),
    { features: { analytics: analyticsEnabled === true } },
  ).flatMap((group) => group.items);

  return (
    <div className="h-full lg:hidden">
      <SectionShell>
        <AgentPageToolbar
          name={agent.name}
          status={
            agent.status !== 'draft' ? (
              <StatusTag
                level="success"
                label={t('agents.form.status.published')}
              />
            ) : (
              <StatusTag level="neutral" label={t('agents.card.draft')} />
            )
          }
          meta={<LastUsedMeta lastUsedAt={agent.last_used_at} />}
          bar={{
            items: [],
            menu: agentMenu.options,
            menuLabel: t('agents.form.buttons.moreActions'),
            views: {
              label: t('agents.pageHeader.subnavAriaLabel'),
              value: 'overview',
              options: tabs.map((tab) => ({
                value: tab.key,
                label: t(tab.labelKey),
                icon: tab.icon,
                to: tab.path,
              })),
            },
          }}
        />
        {agentMenu.modals}
        {blocker('p')}
      </SectionShell>
    </div>
  );
}
