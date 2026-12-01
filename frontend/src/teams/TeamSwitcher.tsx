import { useId, type ReactElement } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';
import { Check, ChevronsUpDown, Plus, Settings, User } from 'lucide-react';

import DocsGPTMark from '../assets/logo-b.svg';
import DocsGPTMarkWhite from '../assets/logo-w.svg';
import { useDarkTheme } from '../hooks';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '../components/ui/dropdown-menu';
import { Avatar } from '../components/ui/avatar';
import { Button } from '../components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '../components/ui/tooltip';
import { cn, focusRing } from '../lib/utils';
import { selectNeedsYouCounts } from '../notifications/waitingSlice';
import { formatCount } from '../utils/dateTimeUtils';
import useWorkspace from '../workspace/useWorkspace';
import {
  selectWorkspaces,
  type WorkspaceRole,
  type WorkspaceRow,
} from '../workspace/workspaceSlice';

type TeamSwitcherProps = {
  // Called after a navigation/selection so callers (e.g. the mobile nav) can
  // close themselves. Optional.
  onNavigate?: () => void;
  // Icon-only trigger for the collapsed sidebar (no label/chevron).
  collapsed?: boolean;
};

const ROLE_KEYS: Record<WorkspaceRole, string> = {
  owner: 'workspace.common.roles.owner',
  admin: 'workspace.common.roles.admin',
  editor: 'workspace.common.roles.editor',
  viewer: 'workspace.common.roles.viewer',
};

/** A team's initial in a square, the team's mark wherever it is named. */
function TeamInitial({
  name,
  className,
}: {
  name: string;
  className?: string;
}) {
  return (
    <Avatar size="xs" shape="square" variant="icon" className={className}>
      <span className="text-foreground text-sm font-semibold">
        {name.charAt(0).toUpperCase()}
      </span>
    </Avatar>
  );
}

/** The warning dot of something waiting; its words are said beside it. */
function WaitingDot({ className }: { className?: string }) {
  return (
    <span
      aria-hidden
      className={cn('bg-warning size-2 shrink-0 rounded-full', className)}
    />
  );
}

/**
 * Brand header that doubles as the workspace switcher.
 *
 * The row names the workspace the app is in and the caller's place there:
 * "Personal · Only you", or a team's initial, name and "Team · Admin". The
 * menu lists Personal and every team with how many people are in it and the
 * caller's role, checks the current one, and ends in "Manage teams" (or
 * "Create team" while the user has none). Picking one switches every list,
 * chats included.
 *
 * What waits for the person shows here too (decision H6): the button carries
 * a warning dot on its mark's corner (the name keeps its width) while
 * another workspace than the open one has something
 * waiting (the open one's is the Activity row's dot), and each workspace row
 * with something waiting ends in a dot and its count, "2 need you" in its
 * tooltip and for a screen reader. The counts are `waitingSlice`'s (requests
 * the person may answer, chat turns paused for them; not team reconnects).
 */
export default function TeamSwitcher({
  onNavigate,
  collapsed = false,
}: TeamSwitcherProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { id: currentId, workspace, role, isTeam, switchTo } = useWorkspace();
  const workspaces = useSelector(selectWorkspaces);
  const counts = useSelector(selectNeedsYouCounts);
  const [isDarkTheme] = useDarkTheme();
  const elsewhereId = useId();

  const waitingIn = (id: string) => counts?.workspaces[id]?.total ?? 0;
  const waitingElsewhere = Object.entries(counts?.workspaces ?? {}).some(
    ([id, entry]) => id !== currentId && entry.total > 0,
  );
  // The dot's words, for a screen reader: the button's name is its label.
  const elsewhere = waitingElsewhere ? (
    <span id={elsewhereId} className="sr-only">
      {t('workspace.switcher.waitingElsewhere')}
    </span>
  ) : null;
  const describedBy = waitingElsewhere ? elsewhereId : undefined;

  /**
   * A workspace row, with its dot and count when something waits there; the
   * tooltip opens while the row is under the pointer or the arrow keys.
   */
  const withMark = (id: string, row: ReactElement) => {
    const count = waitingIn(id);
    if (!count) return row;
    const label = t('activity.nav.needsYou', {
      count,
      formatted: formatCount(count),
    });
    return (
      <Tooltip key={id}>
        <TooltipTrigger asChild>{row}</TooltipTrigger>
        <TooltipContent side="right">{label}</TooltipContent>
      </Tooltip>
    );
  };

  const mark = (id: string) => {
    const count = waitingIn(id);
    if (!count) return null;
    return (
      <span className="flex shrink-0 items-center gap-1.5">
        <WaitingDot />
        <span
          aria-hidden
          className="text-muted-foreground text-xs tabular-nums"
        >
          {formatCount(count)}
        </span>
        <span className="sr-only">
          {t('activity.nav.needsYou', {
            count,
            formatted: formatCount(count),
          })}
        </span>
      </span>
    );
  };

  const roleWord = (r: WorkspaceRole | null | undefined) =>
    t(ROLE_KEYS[r ?? 'viewer']);
  const teams = workspaces.filter((row) => row.kind === 'team');
  const hasTeams = teams.length > 0;

  const currentName = isTeam
    ? workspace.name
    : t('workspace.switcher.personal');
  const currentSubtitle = isTeam
    ? t('workspace.switcher.teamRole', { role: roleWord(role) })
    : t('workspace.switcher.onlyYou');

  // The mark leading the row: the team's initial, or the DocsGPT mark in
  // Personal. A solid square reads heavier than the dino, so the team mark
  // keeps a little margin to align with the labels below it.
  const logo = isTeam ? (
    <TeamInitial name={workspace.name} className="mx-1" />
  ) : (
    <img
      className="h-6 w-auto shrink-0"
      src={isDarkTheme ? DocsGPTMarkWhite : DocsGPTMark}
      alt={t('teams.switcher.logoAlt')}
    />
  );
  // The mark with the waiting dot on its corner, on the rail and in the open
  // sidebar alike, so the dot never takes width from the name.
  const markedLogo = (
    <span className="relative flex shrink-0">
      {logo}
      {waitingElsewhere && <WaitingDot className="absolute -top-0.5 right-0" />}
    </span>
  );

  const goToManage = () => {
    navigate('/teams');
    onNavigate?.();
  };

  // Land on /teams with the create modal already open.
  const goToCreate = () => {
    navigate('/teams', { state: { create: true } });
    onNavigate?.();
  };

  const select = (id: string) => {
    if (id === currentId) return;
    switchTo(id);
    onNavigate?.();
  };

  const teamMeta = (team: WorkspaceRow) =>
    t('workspace.switcher.teamMeta', {
      count: team.member_count ?? 0,
      role: roleWord(team.role),
    });

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        {collapsed ? (
          <button
            type="button"
            aria-label={t('teams.switcher.ariaLabel')}
            aria-describedby={describedBy}
            title={currentName}
            className={`${focusRing} hover:bg-sidebar-accent flex items-center justify-center rounded-full p-1 transition-colors outline-none`}
          >
            {markedLogo}
            {elsewhere}
          </button>
        ) : (
          <Button
            type="button"
            variant="sidebar-item"
            size="lg"
            aria-label={t('teams.switcher.ariaLabel')}
            aria-describedby={describedBy}
            className="w-full"
          >
            {markedLogo}
            <span className="min-w-0 flex-1 text-left">
              <span
                className="text-foreground block truncate text-sm leading-tight font-semibold"
                title={currentName}
              >
                {currentName}
              </span>
              <span className="text-muted-foreground block truncate text-xs leading-tight font-normal">
                {currentSubtitle}
              </span>
            </span>
            {elsewhere}
            {/* sidebar-item rows carry no right padding, so the chevron's
                margin keeps it clear of the pill's end. */}
            <ChevronsUpDown className="text-muted-foreground mr-3 size-4" />
          </Button>
        )}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-62">
        {withMark(
          'personal',
          <DropdownMenuItem onSelect={() => select('personal')}>
            <Avatar size="xs" shape="square" variant="icon">
              <User className="text-foreground size-4" />
            </Avatar>
            <span className="min-w-0 flex-1">
              <span className="block truncate font-medium">
                {t('workspace.switcher.personal')}
              </span>
              <span className="text-muted-foreground block truncate text-xs">
                {t('workspace.switcher.onlyYou')}
              </span>
            </span>
            {mark('personal')}
            {!isTeam && <Check className="text-primary size-4 shrink-0" />}
          </DropdownMenuItem>,
        )}

        {hasTeams && (
          <DropdownMenuLabel>
            <span className="text-muted-foreground text-xs">
              {t('workspace.switcher.teams')}
            </span>
          </DropdownMenuLabel>
        )}
        {teams.map((team) =>
          withMark(
            team.id,
            <DropdownMenuItem key={team.id} onSelect={() => select(team.id)}>
              <TeamInitial name={team.name} />
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium" title={team.name}>
                  {team.name}
                </span>
                <span className="text-muted-foreground block truncate text-xs">
                  {teamMeta(team)}
                </span>
              </span>
              {mark(team.id)}
              {team.id === currentId && (
                <Check className="text-primary size-4 shrink-0" />
              )}
            </DropdownMenuItem>,
          ),
        )}

        <DropdownMenuSeparator />

        {/* With no teams there is nothing to manage yet, so offer creation;
            once one exists, the teams page covers both. */}
        {hasTeams ? (
          <DropdownMenuItem onSelect={goToManage}>
            <Settings className="size-4" />
            <span>{t('teams.switcher.manageTeams')}</span>
          </DropdownMenuItem>
        ) : (
          <DropdownMenuItem onSelect={goToCreate}>
            <Plus className="size-4" />
            <span>{t('teams.switcher.createTeam')}</span>
          </DropdownMenuItem>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
