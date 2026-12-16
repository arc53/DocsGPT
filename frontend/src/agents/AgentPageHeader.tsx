import {
  ActionBar,
  ActionBarTitle,
  type ActionBarProps,
} from '@/components/ui/action-bar';
import { ChevronDown } from 'lucide-react';
import { type MouseEvent, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Avatar } from '@/components/ui/avatar';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

import { buildAgentSection, getVisibleGroups } from '../navigation/sections';
import { selectAnalyticsEnabled } from '../preferences/preferenceSlice';
import { type AccessFields } from '../utils/accessUtils';
import { useOwnerInactiveBadge } from './OwnerInactiveNotice';
import { AGENTS_MANAGE_ROOT } from './paths';

type AgentPageHeaderProps = {
  agentId?: string;
  agentName?: string;
  /** Optional className wrapper for layout tweaks per page. */
  className?: string;
  bar?: Pick<ActionBarProps, 'items' | 'status' | 'menu'>;
  /** The agent's avatar URL; the robot is drawn when it's empty. */
  agentImage?: string;
  /**
   * The current crumb is a button (avatar, name, chevron) that opens the
   * agent's details.
   */
  onNameClick: () => void;
  /** A status Badge placed after the crumbs. */
  status?: ReactNode;
  /**
   * The agent's access fields: each tab shows only when the role allows its
   * page. Omitted (a new workflow, not yet loaded), every tab shows.
   */
  access?: (AccessFields & { status?: string }) | null;
  /**
   * The click handler for the header's links (the Agents crumb and the
   * tabs). The builder covers the sidebar, so these are its main exits; it
   * passes its leave guard's `onNavigate()` so they ask before leaving
   * unsaved work.
   */
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
};

/** The builder has no sidebar. All routes share its leave guard. */
export default function AgentPageHeader({
  agentId,
  agentName,
  className,
  bar,
  agentImage,
  onNameClick,
  status,
  access,
  onNavigate,
}: AgentPageHeaderProps) {
  const { t } = useTranslation();
  const analyticsEnabled = useSelector(selectAnalyticsEnabled);
  const ownerBadge = useOwnerInactiveBadge();

  // The builder only edits workflows, so Overview is the builder's path.
  const visibleTabs = agentId
    ? getVisibleGroups(buildAgentSection(agentId, agentName, true, access), {
        features: { analytics: analyticsEnabled === true },
      }).flatMap((group) => group.items)
    : [];
  const displayName = agentName?.trim() || t('agents.pageHeader.fallbackName');

  return (
    <ActionBar
      place="chrome"
      className={cn('w-full', className)}
      crumbs={[
        {
          label: t('agents.pageHeader.crumbs.agents'),
          to: AGENTS_MANAGE_ROOT,
          onClick: onNavigate,
        },
      ]}
      start={
        <div className="flex min-w-0 items-center gap-2">
          <Button
            type="button"
            variant="ghost"
            place="row"
            aria-haspopup="dialog"
            onClick={onNameClick}
            className="min-w-0 shrink"
          >
            <Avatar
              src={agentImage}
              alt=""
              shape="circle"
              className="shrink-0 overflow-hidden"
              imgClassName="size-5 object-contain"
            />
            <ActionBarTitle>{displayName}</ActionBarTitle>
            <ChevronDown className="text-muted-foreground" aria-hidden />
          </Button>
          {status}
          {ownerBadge}
        </div>
      }
      views={
        agentId
          ? {
              label: t('agents.pageHeader.subnavAriaLabel'),
              value: 'overview',
              options: visibleTabs.map((tab) => ({
                value: tab.key,
                label: t(tab.labelKey),
                to: tab.path,
                icon: tab.icon,
              })),
              onNavigate,
            }
          : undefined
      }
      items={bar?.items ?? []}
      status={bar?.status}
      menu={bar?.menu}
      menuLabel={t('agents.form.buttons.moreActions')}
    />
  );
}
