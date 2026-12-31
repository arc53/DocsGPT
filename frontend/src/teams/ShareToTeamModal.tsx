import { ACTIONS } from '@/components/ui/actions';
import { ArrowRight, UserRound, UsersRound } from 'lucide-react';
import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import teamsService, {
  AccessLevel,
  ResourceSetting,
  ResourceSettingsResponse,
  ResourceShare,
  ResourceType,
  TeamMember,
  teamErrorMessage,
  teamItemsRefusal,
  type TeamItemsRefusal,
  type UsesTeamItems,
} from '../api/services/teamsService';
import connectorsService from '../api/services/connectorsService';
import AgentUsesSection from '../agents/components/AgentUsesSection';
import SearchInput from '../components/SearchInput';
import {
  Alert,
  AlertAction,
  AlertDescription,
  AlertTitle,
} from '../components/ui/alert';
import { Checkbox } from '../components/ui/checkbox';
import { Label } from '../components/ui/label';
import { Avatar } from '../components/ui/avatar';
import { Collapsible, CollapsibleTrigger } from '../components/ui/collapsible';
import { Button } from '../components/ui/button';
import { EmptyState } from '../components/ui/empty-state';
import { Combobox, type ComboboxOption } from '../components/ui/combobox';
import { IconButton } from '../components/ui/icon-button';
import { ListRow, ListRows } from '../components/ui/list-row';
import { LoadingState } from '../components/ui/loading-state';
import { Modal } from '../components/ui/modal';
import ConfirmationModal from '../modals/ConfirmationModal';
import { SectionHeader } from '../components/ui/section-header';
import { SettingRow, SettingRows } from '../components/ui/setting-row';
import { Switch } from '../components/ui/switch';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { selectToken } from '../preferences/preferenceSlice';
import { AppDispatch } from '../store';
import { can } from '../utils/accessUtils';
import { formatCount } from '../utils/dateTimeUtils';
import {
  personLabel,
  readerIdFromToken,
  truncateSub,
} from '../utils/personLabel';
import {
  anyChanged,
  editorHint,
  errorMessage,
  memberReachesTeamItems,
  resolveSettings,
  settingCopy,
  shownSettings,
  teamItemsLine,
  teamReachesTeamItems,
} from './accessSettings';
import { loadTeams, selectTeams } from './teamsSlice';
import MoveToWorkspaceModal from '../workspace/move/MoveToWorkspaceModal';
import { selectMoveWorkspaces } from '../workspace/move/moveTargets';
import { roleAtLeast } from '../workspace/workspaceSlice';
import TeamItemAccess, {
  isTeamItemShares,
  type TeamItemShares,
} from './TeamItemAccess';

/** A connection-backed tool: whose account shares of it run with. */
export type ShareCredentials = {
  toolId: string;
  connectorName: string;
  /** The connection's account; empty when the caller isn't its owner. */
  account: string;
  mode: 'owner' | 'member';
  /** Set when an admin forces one mode for every share of this connector. */
  forcedMode?: 'owner' | 'member' | null;
  /** Owner-mode shares of a tool with write actions need an explicit OK. */
  hasWrites: boolean;
  /**
   * An editor the owner lets share: the mode is the owner's choice, shown
   * but locked, and the write confirmation still applies.
   */
  readOnly?: boolean;
};

type Props = {
  resourceType: ResourceType;
  resourceId: string;
  resourceName?: string;
  credentials?: ShareCredentials;
  onClose: () => void;
  /**
   * An agent's: opens its Access details (the API write allowlist) from
   * "What this agent uses". The caller closes this dialog for it.
   */
  onOpenAccessDetails?: () => void;
  /**
   * After the item moved to a team from the dialog's offer, so the page can
   * reload its list (the dialog closes itself when the Move dialog does).
   */
  onMoved?: () => void;
};

// A grant as `resource_shares` lists it: the row carries who added it.
type ShareRow = ResourceShare & { granted_by?: string | null };

// A member by email, else their truncated sub (the shared person label).
const memberLabel = (member: TeamMember): string =>
  personLabel(member) ?? truncateSub(member.user_id);

const initialOf = (label: string): string => {
  const trimmed = label.trim();
  return trimmed ? trimmed[0].toUpperCase() : '?';
};

// Stable identity for a grant row: team + optional member target.
const shareKey = (share: ResourceShare): string =>
  `${share.team_id}:${share.target_user_id ?? ''}`;

// Up to this many grants the dialog lists them all; above it, You plus the
// PREVIEW_COUNT most recent and a "Show all" step.
const SHORT_LIST_MAX = 5;
const PREVIEW_COUNT = 3;

type AccessFilter = 'all' | 'teams' | 'people' | 'editors';

type Suggestion =
  | { kind: 'team'; key: string; teamId: string; teamName: string }
  | {
      kind: 'member';
      key: string;
      teamId: string;
      teamName: string;
      userId: string;
      label: string;
    };

// A suggestion as a Combobox row: an initial Avatar, square for a team.
const suggestionOption = (suggestion: Suggestion): ComboboxOption => {
  const label =
    suggestion.kind === 'team' ? suggestion.teamName : suggestion.label;
  return {
    value: suggestion.key,
    label,
    leading: (
      <Avatar
        alt=""
        variant="primary"
        size="xs"
        shape={suggestion.kind === 'team' ? 'square' : 'circle'}
      >
        {initialOf(label)}
      </Avatar>
    ),
  };
};

export default function ShareToTeamModal({
  resourceType,
  resourceId,
  resourceName,
  credentials,
  onClose,
  onOpenAccessDetails,
  onMoved,
}: Props) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const teams = useSelector(selectTeams);
  const workspaces = useSelector(selectMoveWorkspaces);
  // The caller's own OIDC sub — you're the owner, so you're excluded from the
  // "share with a specific person" suggestions (can't share with yourself).
  const currentUserId = useMemo(() => readerIdFromToken(token), [token]);

  const [shares, setShares] = useState<ResourceShare[]>([]);
  // A personal agent's: the teams' items it uses, which keep its shares to
  // people who can use them.
  const [usesTeamItems, setUsesTeamItems] = useState<UsesTeamItems[]>([]);
  // The last share the server refused over those items, with its move offer.
  const [refusal, setRefusal] = useState<TeamItemsRefusal | null>(null);
  // An item a team owns has no grants: the answer says where access comes
  // from instead, and the dialog shows that.
  const [teamItem, setTeamItem] = useState<TeamItemShares | null>(null);
  // The first answer (or failure) is in: until then neither body shows.
  const [sharesLoaded, setSharesLoaded] = useState(false);
  // The team the "Should <team> own this?" offer opened the Move dialog for.
  const [moveTeamId, setMoveTeamId] = useState<string | null>(null);
  const [moved, setMoved] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  // The remove confirm's Alert text after a failed remove.
  const [removeError, setRemoveError] = useState<string>();
  // The grant waiting on its remove confirm (it takes access away).
  const [shareToRemove, setShareToRemove] = useState<ResourceShare | null>(
    null,
  );

  const savedCredentialMode =
    credentials?.forcedMode ?? credentials?.mode ?? 'owner';
  const [credentialMode, setCredentialMode] = useState<'owner' | 'member'>(
    savedCredentialMode,
  );
  // The caller may open the dialog before the tool's connection has loaded:
  // follow the mode (or an admin's forced one) when it arrives or changes.
  const [seenCredentialMode, setSeenCredentialMode] =
    useState(savedCredentialMode);
  if (savedCredentialMode !== seenCredentialMode) {
    setSeenCredentialMode(savedCredentialMode);
    setCredentialMode(savedCredentialMode);
  }
  const [writesConfirmed, setWritesConfirmed] = useState(false);
  const needsWriteConfirm =
    !!credentials && credentialMode === 'owner' && credentials.hasWrites;
  const changeCredentialMode = (mode: 'owner' | 'member') => {
    if (!credentials || credentials.readOnly || mode === credentialMode) return;
    const previous = credentialMode;
    setCredentialMode(mode);
    connectorsService
      .setCredentialMode(credentials.toolId, mode, token)
      .then((data) => {
        if (!data?.success) throw new Error('save failed');
      })
      .catch(() => {
        setCredentialMode(previous);
        setActionError(t('settings.connectors.share.saveFailed'));
      });
  };

  // The owner's per-resource switches and the caller's own access, from
  // GET /api/resource_settings. Null until loaded (or when it fails: the hint
  // then uses the defaults and the settings group stays hidden).
  const [settingsInfo, setSettingsInfo] =
    useState<ResourceSettingsResponse | null>(null);
  // Access settings is collapsed by default and opens itself once when a
  // switch is off its default; after that it follows the user's clicks.
  const [settingsOpen, setSettingsOpen] = useState(false);
  const settingsId = useId();
  const [savingSettings, setSavingSettings] = useState<Set<string>>(new Set());

  // 'all' is the "People with access" step with search and filters.
  const [step, setStep] = useState<'main' | 'all'>('main');
  const [accessQuery, setAccessQuery] = useState('');
  const [accessFilter, setAccessFilter] = useState<AccessFilter>('all');

  // The access level applied to the next suggestion picked from the combobox.
  const [accessLevel, setAccessLevel] = useState<AccessLevel>('viewer');

  // Combobox state.
  const [pickerOpen, setPickerOpen] = useState(false);
  const [query, setQuery] = useState('');

  // Per-team member cache (deduped per user). Loaded lazily for People
  // suggestions and to resolve per-member labels in the access list.
  const [membersByTeam, setMembersByTeam] = useState<
    Record<string, TeamMember[]>
  >({});
  // Team ids with an in-flight members fetch, so a re-run of the fan-out effect
  // (e.g. a teams reload) doesn't fire a duplicate request before its cache write.
  const membersInFlight = useRef<Set<string>>(new Set());

  // Committing = a suggestion pick is in flight (blocks ESC/overlay close).
  const [committing, setCommitting] = useState(false);
  // Per-row busy keys so one in-flight row doesn't freeze the whole list.
  const [busyKeys, setBusyKeys] = useState<Set<string>>(new Set());
  // Ref mirror, kept in sync *synchronously* with each setRowBusy call, so a
  // reconcile after a settle reads the current busy set rather than a closure-
  // stale or not-yet-committed-render value.
  const busyKeysRef = useRef<Set<string>>(busyKeys);

  const setRowBusy = (key: string, busy: boolean) => {
    const next = new Set(busyKeysRef.current);
    if (busy) next.add(key);
    else next.delete(key);
    busyKeysRef.current = next;
    setBusyKeys(next);
  };

  const inFlight = committing || busyKeys.size > 0;

  const refreshShares = () => {
    setLoadError(false);
    return teamsService
      .listResourceShares(resourceType, resourceId, token)
      .then((r) => {
        if (isTeamItemShares(r)) {
          setTeamItem(r);
          setShares([]);
          return;
        }
        setTeamItem(null);
        setUsesTeamItems(
          Array.isArray(r?.uses_team_items) ? r.uses_team_items : [],
        );
        const server = (r?.shares ?? []) as ResourceShare[];
        // Server state is authoritative, but a reconcile triggered by one
        // action's settle must not stomp a *different* row whose optimistic
        // edit is still in flight. Keep the local row for any key still busy,
        // and append still-busy local rows the server hasn't returned yet.
        setShares((prev) => {
          const busy = busyKeysRef.current;
          if (busy.size === 0) return server;
          const serverByKey = new Map(server.map((s) => [shareKey(s), s]));
          const prevBusy = prev.filter((s) => busy.has(shareKey(s)));
          const merged = server.map(
            (s) => prevBusy.find((p) => shareKey(p) === shareKey(s)) ?? s,
          );
          for (const p of prevBusy) {
            if (!serverByKey.has(shareKey(p))) merged.push(p);
          }
          return merged;
        });
      })
      .catch(() => {
        // Distinguish a failed load from a genuinely empty list: keep any
        // previously known shares and surface an error rather than silently
        // rendering "no access" on a fetch failure.
        setLoadError(true);
      })
      .finally(() => setSharesLoaded(true));
  };

  useEffect(() => {
    dispatch(loadTeams({ token }));
    refreshShares();
    setSettingsInfo(null);
    teamsService
      .getResourceSettings(resourceType, resourceId, token)
      .then((r) => {
        setSettingsInfo(r);
        const shown = shownSettings(
          resourceType,
          resolveSettings(resourceType, r?.settings),
          !!credentials,
        );
        if (anyChanged(shown)) {
          setSettingsOpen(true);
        }
      })
      .catch(() => {
        // Without settings the hint falls back to the defaults and the
        // owner-only group stays hidden; sharing itself still works.
      });
  }, [resourceType, resourceId]);

  // A connected tool hides "Editors can change credentials": its secret is
  // the owner's connection, which editors never change.
  const settings = useMemo<ResourceSetting[]>(
    () =>
      shownSettings(
        resourceType,
        resolveSettings(resourceType, settingsInfo?.settings),
        !!credentials,
      ),
    [resourceType, settingsInfo, credentials],
  );
  const canManageSettings = can(settingsInfo, 'manage_settings');

  // Optimistically flip one switch, then adopt the server's answer; revert
  // and show an Alert when the PUT fails.
  const toggleSetting = async (key: string, value: boolean) => {
    if (!settingsInfo) return;
    const previous = settingsInfo;
    setActionError(null);
    setSettingsInfo({
      ...previous,
      settings: resolveSettings(resourceType, previous.settings).map((s) =>
        s.key === key ? { ...s, value } : s,
      ),
    });
    setSavingSettings((prev) => new Set(prev).add(key));
    try {
      const r = await teamsService.updateResourceSettings(
        resourceType,
        resourceId,
        { [key]: value },
        token,
      );
      if (r?.settings) setSettingsInfo(r);
    } catch (error) {
      setSettingsInfo(previous);
      setActionError(
        errorMessage(error, t('settings.teams.accessSettings.saveError')),
      );
    } finally {
      setSavingSettings((prev) => {
        const next = new Set(prev);
        next.delete(key);
        return next;
      });
    }
  };

  // Stable signature of the current team set; lets the fan-out effect below
  // depend on team identity rather than the array reference (which is a fresh
  // object on every loadTeams.fulfilled and would otherwise re-fire on reload).
  const teamIdsKey = useMemo(
    () =>
      teams
        .map((team) => team.id)
        .sort()
        .join(','),
    [teams],
  );

  // Lazily load every team's members once we have the team list, so People
  // suggestions and per-member labels are available. Cached per team, with an
  // in-flight guard so a re-run can't duplicate a not-yet-cached fetch.
  useEffect(() => {
    teams.forEach((team) => {
      if (membersByTeam[team.id] || membersInFlight.current.has(team.id))
        return;
      membersInFlight.current.add(team.id);
      teamsService
        .listMembers(team.id, token)
        .then((r) => {
          const members = (r?.members ?? []) as TeamMember[];
          // Collapse the per-(role, source) rows the API returns into one
          // entry per member, matching the previous modal's dedupe.
          const unique = Array.from(
            new Map(members.map((m) => [m.user_id, m])).values(),
          );
          setMembersByTeam((prev) =>
            prev[team.id] ? prev : { ...prev, [team.id]: unique },
          );
        })
        .catch(() => {
          // A members fetch failure just means fewer People suggestions /
          // sub fallbacks for that team; not a hard error for the modal.
        })
        .finally(() => {
          membersInFlight.current.delete(team.id);
        });
    });
    // membersByTeam is intentionally read but omitted from deps: it's only an
    // already-cached guard, and including it would re-fire on every cache write.
  }, [teamIdsKey, token]);

  const teamName = (teamId: string): string =>
    teams.find((team) => team.id === teamId)?.name ?? teamId;

  // Resolve a member's display label from the loaded cache, falling back to a
  // truncated sub when the email isn't known.
  const memberDisplay = (teamId: string, userId: string): string => {
    const member = (membersByTeam[teamId] ?? []).find(
      (m) => m.user_id === userId,
    );
    return member ? memberLabel(member) : truncateSub(userId);
  };

  // Set of granted keys (team + optional member) for fast exclusion.
  const grantedKeys = useMemo(() => new Set(shares.map(shareKey)), [shares]);

  const matches = (haystack: string, q: string): boolean => {
    const needle = q.trim().toLowerCase();
    if (!needle) return true;
    return haystack.toLowerCase().includes(needle);
  };

  const teamSuggestions = useMemo<Suggestion[]>(
    () =>
      teams
        // Exclude teams already whole-team-shared.
        .filter((team) => !grantedKeys.has(`${team.id}:`))
        // A team's items stay with people who can use them.
        .filter((team) => teamReachesTeamItems(usesTeamItems, team.id))
        .filter((team) => matches(team.name, query))
        .map((team) => ({
          kind: 'team' as const,
          key: `team:${team.id}`,
          teamId: team.id,
          teamName: team.name,
        })),
    [teams, grantedKeys, query, usesTeamItems],
  );

  const memberSuggestions = useMemo<Suggestion[]>(() => {
    const out: Suggestion[] = [];
    teams.forEach((team) => {
      // Skip teams already whole-team-shared: their members are covered by the
      // team grant, so offering them would only create redundant per-member
      // grants. (Whole-team key convention is `${team_id}:`.)
      if (grantedKeys.has(`${team.id}:`)) return;
      (membersByTeam[team.id] ?? []).forEach((member) => {
        // You can't share a resource with yourself — you own it.
        if (member.user_id === currentUserId) return;
        const key = `${team.id}:${member.user_id}`;
        // Exclude (team, member) pairs already granted.
        if (grantedKeys.has(key)) return;
        if (
          !memberReachesTeamItems(usesTeamItems, membersByTeam, member.user_id)
        )
          return;
        const label = memberLabel(member);
        if (!matches(`${label} ${member.user_id} ${team.name}`, query)) return;
        out.push({
          kind: 'member',
          key: `member:${key}`,
          teamId: team.id,
          teamName: team.name,
          userId: member.user_id,
          label,
        });
      });
    });
    return out;
  }, [teams, membersByTeam, grantedKeys, query, currentUserId, usesTeamItems]);

  // A refused share: over the agent's team items it says which and offers
  // the move; anything else is the app's words for the code.
  const shareFailed = (error: unknown) => {
    const refused = teamItemsRefusal(error);
    if (refused) {
      setRefusal(refused);
      return;
    }
    setActionError(
      teamErrorMessage(t, error, t('settings.teams.share.shareError')),
    );
  };

  // Mutations update `shares` optimistically for instant feedback, then
  // reconcile against the server once the request settles: refreshShares() runs
  // on BOTH success and failure so server state is authoritative. This avoids
  // the pitfalls of a manual revert-by-shareKey (stomping a concurrent change,
  // re-adding a duplicate row on remove-failure, clobbering a newer value on
  // role-change-failure). Per-row busy keys still gate each row's controls.

  // Optimistically commit a picked suggestion, then reconcile with the server.
  const commitSuggestion = async (suggestion: Suggestion) => {
    setPickerOpen(false);
    setQuery('');
    setActionError(null);
    setRefusal(null);
    setCommitting(true);

    const optimistic: ResourceShare =
      suggestion.kind === 'team'
        ? {
            team_id: suggestion.teamId,
            team_name: suggestion.teamName,
            access_level: accessLevel,
            target_user_id: null,
          }
        : {
            team_id: suggestion.teamId,
            team_name: suggestion.teamName,
            access_level: accessLevel,
            target_user_id: suggestion.userId,
          };
    setShares((prev) => [...prev, optimistic]);

    try {
      await teamsService.share(
        suggestion.teamId,
        {
          resource_type: resourceType,
          resource_id: resourceId,
          access_level: accessLevel,
          target_user_id:
            suggestion.kind === 'member' ? suggestion.userId : undefined,
        },
        token,
      );
    } catch (error) {
      shareFailed(error);
    } finally {
      // Clear this action's in-flight flag *before* reconciling so the refresh
      // adopts the server's canonical state for this pick (while still
      // preserving any other row whose optimistic edit is still in flight).
      setCommitting(false);
      // Reconcile against the server on success and failure alike: a successful
      // grant gets its canonical row, a failed one drops the optimistic row.
      await refreshShares();
    }
  };

  // Optimistically change a grant's access level (upsert, last-write-wins),
  // then reconcile with the server.
  const changeAccess = async (share: ResourceShare, level: AccessLevel) => {
    if (share.access_level === level) return;
    const key = shareKey(share);
    setActionError(null);
    setRefusal(null);
    setRowBusy(key, true);
    setShares((prev) =>
      prev.map((s) =>
        shareKey(s) === key ? { ...s, access_level: level } : s,
      ),
    );
    try {
      await teamsService.share(
        share.team_id,
        {
          resource_type: resourceType,
          resource_id: resourceId,
          access_level: level,
          target_user_id: share.target_user_id ?? undefined,
        },
        token,
      );
    } catch (error) {
      shareFailed(error);
    } finally {
      // Free this row before reconciling so the refresh adopts server state for
      // it; other rows still busy keep their in-flight optimistic edits.
      setRowBusy(key, false);
      await refreshShares();
    }
  };

  // Optimistically remove a grant, then reconcile with the server. A
  // failure rethrows, so the confirm stays open with removeError (the
  // server's message, else unshareError).
  const removeAccess = async (share: ResourceShare) => {
    const key = shareKey(share);
    setActionError(null);
    setRowBusy(key, true);
    setShares((prev) => prev.filter((s) => shareKey(s) !== key));
    try {
      await teamsService.unshare(
        share.team_id,
        {
          resource_type: resourceType,
          resource_id: resourceId,
          target_user_id: share.target_user_id ?? undefined,
        },
        token,
      );
    } catch (error) {
      setRemoveError(
        teamErrorMessage(t, error, t('settings.teams.share.unshareError')),
      );
      throw error;
    } finally {
      setRowBusy(key, false);
      await refreshShares();
    }
  };

  // The remove confirm: the title names who loses access, the body what
  // and through which team. Rendered inside the Modal so it stacks on it.
  const removeConfirm = (() => {
    if (!shareToRemove) return null;
    const team = shareToRemove.team_name ?? teamName(shareToRemove.team_id);
    const person = shareToRemove.target_user_id
      ? memberDisplay(shareToRemove.team_id, shareToRemove.target_user_id)
      : null;
    const resource =
      resourceName || t(`settings.teams.resourceType.${resourceType}`);
    const noEscape = { interpolation: { escapeValue: false } };
    return (
      <ConfirmationModal
        message={t('settings.teams.share.removeConfirm', {
          ...noEscape,
          name: person ?? team,
        })}
        description={
          person
            ? t('settings.teams.share.removeConfirmPerson', {
                ...noEscape,
                name: person,
                resource,
                team,
              })
            : t('settings.teams.share.removeConfirmTeam', {
                ...noEscape,
                team,
                resource,
              })
        }
        modalState="ACTIVE"
        setModalState={(state) =>
          state === 'INACTIVE' && setShareToRemove(null)
        }
        submitLabel={t('settings.teams.remove')}
        handleSubmit={() => removeAccess(shareToRemove)}
        error={removeError}
        variant="destructive"
      />
    );
  })();

  const title = resourceName
    ? t('settings.teams.share.titleNamed', {
        interpolation: { escapeValue: false },
        name: resourceName,
      })
    : t('settings.teams.share.titleGeneric', {
        interpolation: { escapeValue: false },
        type: t(`settings.teams.resourceType.${resourceType}`).toLowerCase(),
      });

  const renderRoleControl = (share: ResourceShare) => {
    const key = shareKey(share);
    const rowBusy = busyKeys.has(key);
    return (
      <>
        <Select
          value={share.access_level}
          disabled={rowBusy}
          onValueChange={(value) => changeAccess(share, value as AccessLevel)}
        >
          <SelectTrigger
            size="sm"
            className="w-28 shrink-0"
            aria-label={t('settings.teams.share.access')}
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {(['viewer', 'editor'] as AccessLevel[]).map((level) => (
              <SelectItem key={level} value={level}>
                {t(`settings.teams.share.accessLevel.${level}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <IconButton
          place="row"
          variant="ghost-destructive"
          icon={ACTIONS.remove.icon}
          disabled={rowBusy}
          label={t('settings.teams.share.removeAccess')}
          onClick={() => setShareToRemove(share)}
        />
      </>
    );
  };

  const renderShareRow = (share: ResourceShare) => {
    const isTeam = !share.target_user_id;
    const name = share.team_name ?? teamName(share.team_id);
    const primary = isTeam
      ? name
      : memberDisplay(share.team_id, share.target_user_id!);
    // Where the access comes from: a team the item is shared with (it stays
    // the owner's), or a person added by the caller or through a team.
    const secondary = isTeam
      ? t('settings.teams.share.notOwnedByTeam')
      : currentUserId && (share as ShareRow).granted_by === currentUserId
        ? t('settings.teams.share.addedByYou')
        : t('settings.teams.share.viaTeam', {
            interpolation: { escapeValue: false },
            team: name,
          });
    return (
      <ListRow
        key={shareKey(share)}
        leading={
          <Avatar
            alt=""
            variant="primary"
            size="default"
            shape={isTeam ? 'square' : 'circle'}
          >
            {initialOf(primary)}
          </Avatar>
        }
        title={<span title={primary}>{primary}</span>}
        description={<span title={secondary}>{secondary}</span>}
        trailing={renderRoleControl(share)}
      />
    );
  };

  // Grant rows for the preview: the most recent first (by created_at when
  // the server sends it, else the server's order, newest last).
  const recentShares = useMemo(() => {
    const indexed = shares.map((share, index) => ({ share, index }));
    indexed.sort((x, y) => {
      const ax = x.share.created_at ?? '';
      const ay = y.share.created_at ?? '';
      if (ax !== ay) return ax < ay ? 1 : -1;
      return y.index - x.index;
    });
    return indexed.map((entry) => entry.share);
  }, [shares]);

  const isLongList = shares.length > SHORT_LIST_MAX;
  const previewShares = isLongList
    ? recentShares.slice(0, PREVIEW_COUNT)
    : shares;

  const teamGrantCount = shares.filter((s) => !s.target_user_id).length;

  // "Should <team> own this?": once per team the item is shared with where
  // the caller may add items, when the caller may move it at all.
  const ownOffers = can(settingsInfo, 'move_to_team')
    ? Array.from(new Set(shares.map((share) => share.team_id))).flatMap(
        (teamId) => {
          const row = workspaces?.find((w) => w.id === teamId);
          if (row?.kind !== 'team' || !roleAtLeast(row.role, 'editor'))
            return [];
          return [{ teamId, name: row.name || teamName(teamId) }];
        },
      )
    : [];
  const personGrantCount = shares.length - teamGrantCount;
  const editorGrantCount = shares.filter(
    (s) => s.access_level === 'editor',
  ).length;

  const shareLabel = (share: ResourceShare): string => {
    const name = share.team_name ?? teamName(share.team_id);
    return share.target_user_id
      ? `${memberDisplay(share.team_id, share.target_user_id)} ${share.target_user_id} ${name}`
      : name;
  };

  const filteredShares = shares.filter((share) => {
    if (accessFilter === 'teams' && share.target_user_id) return false;
    if (accessFilter === 'people' && !share.target_user_id) return false;
    if (accessFilter === 'editors' && share.access_level !== 'editor')
      return false;
    return matches(shareLabel(share), accessQuery);
  });

  const openAllStep = () => {
    setAccessQuery('');
    setAccessFilter('all');
    setStep('all');
  };

  // The caller's own row: the owner, or an editor the owner let share.
  const yourRole =
    settingsInfo?.access === 'editor'
      ? t('settings.teams.share.accessLevel.editor')
      : t('settings.teams.share.owner');

  const youRow = (
    <ListRow
      leading={
        <Avatar alt="" variant="primary" size="default" shape="circle">
          {initialOf(t('settings.teams.share.you'))}
        </Avatar>
      }
      title={t('settings.teams.share.you')}
      trailing={
        <span className="text-muted-foreground shrink-0 pr-3 text-sm">
          {yourRole}
        </span>
      }
    />
  );

  const errors = (
    <>
      {loadError && (
        <Alert variant="destructive">
          <AlertDescription>
            {t('settings.teams.share.loadError')}
          </AlertDescription>
        </Alert>
      )}
      {actionError && (
        <Alert variant="destructive">
          <AlertDescription>{actionError}</AlertDescription>
        </Alert>
      )}
    </>
  );

  const filterOptions: Array<{ value: AccessFilter; count: number }> = [
    { value: 'all', count: shares.length },
    { value: 'teams', count: teamGrantCount },
    { value: 'people', count: personGrantCount },
    { value: 'editors', count: editorGrantCount },
  ];

  const allStep = (
    <div className="flex flex-col gap-4">
      {errors}
      <SearchInput
        placeholder={t('settings.teams.share.searchAccess')}
        labelSurface="card"
        value={accessQuery}
        onChange={(e) => setAccessQuery(e.target.value)}
      />
      <ToggleGroup
        type="single"
        size="xs"
        value={accessFilter}
        onValueChange={(value) =>
          value && setAccessFilter(value as AccessFilter)
        }
        aria-label={t('settings.teams.share.filterLabel')}
      >
        {filterOptions.map((option) => (
          <ToggleGroupItem
            key={option.value}
            value={option.value}
            count={option.count}
          >
            {t(`settings.teams.share.filter.${option.value}`)}
          </ToggleGroupItem>
        ))}
      </ToggleGroup>
      <ListRows>
        {accessFilter === 'all' && !accessQuery.trim() && youRow}
        {filteredShares.map(renderShareRow)}
      </ListRows>
      {filteredShares.length === 0 && (
        <EmptyState
          size="xs"
          illustration="none"
          title={t('settings.teams.share.noMatches')}
        />
      )}
    </div>
  );

  const accessSettings = canManageSettings && (
    <section className="flex flex-col">
      {/* An inline disclosure: no Card around it draws section-toggle's
          ring, so the link button shows its own focus. The 12px gap sits
          inside the body, so it folds away with it. */}
      <CollapsibleTrigger
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        controls={settingsId}
      >
        {t('settings.teams.accessSettings.title')}
      </CollapsibleTrigger>
      <Collapsible open={settingsOpen} id={settingsId}>
        <SettingRows className="mt-3">
          {settings.map((setting) => {
            const copy = settingCopy(
              t,
              resourceType,
              setting.key,
              credentials ? credentialMode : undefined,
            );
            const id = `share-setting-${setting.key}`;
            return (
              <SettingRow
                key={setting.key}
                htmlFor={id}
                label={copy.label}
                description={copy.description || undefined}
              >
                <Switch
                  id={id}
                  checked={setting.value}
                  disabled={savingSettings.has(setting.key)}
                  onCheckedChange={(value) => toggleSetting(setting.key, value)}
                />
              </SettingRow>
            );
          })}
        </SettingRows>
      </Collapsible>
    </section>
  );

  const mainStep = (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-3">
        <p className="text-muted-foreground text-sm">
          {t('settings.teams.share.subtitle')}
        </p>
        {errors}
      </div>

      {teams.length === 0 ? (
        <EmptyState
          size="sm"
          illustration="none"
          title={t('settings.teams.share.noTeams')}
        />
      ) : (
        <>
          {credentials && (
            <section className="flex flex-col gap-3">
              <SectionHeader
                as="h3"
                size="xs"
                title={t('settings.connectors.share.heading')}
              />
              {/* A compact one-of-two; the line under it says what the
                  choice means. */}
              <ToggleGroup
                className="self-start"
                type="single"
                size="xs"
                value={credentialMode}
                aria-label={t('settings.connectors.share.heading')}
                onValueChange={(value) =>
                  value && changeCredentialMode(value as 'owner' | 'member')
                }
              >
                {(['owner', 'member'] as const).map((mode) => (
                  <ToggleGroupItem
                    key={mode}
                    value={mode}
                    disabled={
                      !!credentials.readOnly ||
                      (!!credentials.forcedMode &&
                        credentials.forcedMode !== mode)
                    }
                  >
                    {mode === 'owner' ? <UserRound /> : <UsersRound />}
                    {/* "Your account" to the owner; an editor sees the
                        owner's, like the agent's "What this agent uses". */}
                    {t(
                      mode === 'owner' && credentials.readOnly
                        ? 'settings.connectors.sharing.ownerShortShared'
                        : `settings.connectors.sharing.${mode}Short`,
                    )}
                  </ToggleGroupItem>
                ))}
              </ToggleGroup>
              {credentials.forcedMode ? (
                <p className="text-muted-foreground text-xs">
                  {t('settings.connectors.share.forced')}
                </p>
              ) : (
                credentials.readOnly && (
                  <p className="text-muted-foreground text-xs">
                    {t('settings.connectors.share.ownerChooses')}
                  </p>
                )
              )}
              {credentialMode === 'owner' ? (
                // A tool that can act asks for the confirmation below, which
                // says the same; one that only reads gets a plain line.
                needsWriteConfirm ? null : (
                  <p className="text-muted-foreground text-sm">
                    {credentials.readOnly
                      ? t('settings.connectors.share.ownerWarningShared', {
                          name: credentials.connectorName,
                          interpolation: { escapeValue: false },
                        })
                      : credentials.account
                        ? t('settings.connectors.share.ownerWarning', {
                            account: credentials.account,
                            name: credentials.connectorName,
                            interpolation: { escapeValue: false },
                          })
                        : t('settings.connectors.share.ownerWarningNoAccount', {
                            name: credentials.connectorName,
                            interpolation: { escapeValue: false },
                          })}
                  </p>
                )
              ) : (
                <p className="text-muted-foreground text-sm">
                  {t('settings.connectors.share.memberNote', {
                    name: credentials.connectorName,
                    interpolation: { escapeValue: false },
                  })}
                </p>
              )}
              {needsWriteConfirm && (
                <div className="flex items-start gap-2">
                  <Checkbox
                    id="share-confirm-writes"
                    checked={writesConfirmed}
                    onCheckedChange={(checked) =>
                      setWritesConfirmed(checked === true)
                    }
                  />
                  <Label
                    htmlFor="share-confirm-writes"
                    className="text-sm font-normal"
                  >
                    {credentials.readOnly
                      ? t('settings.connectors.share.confirmWriteShared', {
                          name: credentials.connectorName,
                          interpolation: { escapeValue: false },
                        })
                      : t('settings.connectors.share.confirmWrite')}
                  </Label>
                </div>
              )}
            </section>
          )}

          <div>
            {/* Add row: type-ahead combobox + access level select. */}
            <div className="flex items-center gap-2">
              <Combobox
                mode="add"
                groups={[
                  {
                    heading: t('settings.teams.share.teamsGroup'),
                    options: teamSuggestions.map(suggestionOption),
                  },
                  {
                    heading: t('settings.teams.share.peopleGroup'),
                    options: memberSuggestions.map(suggestionOption),
                  },
                ]}
                onValueChange={(key) => {
                  const suggestion = [
                    ...teamSuggestions,
                    ...memberSuggestions,
                  ].find((s) => s.key === key);
                  if (suggestion) commitSuggestion(suggestion);
                }}
                renderItem={(option) => {
                  const suggestion = memberSuggestions.find(
                    (s) => s.key === option.value,
                  );
                  if (suggestion?.kind !== 'member') {
                    return (
                      <>
                        {option.leading}
                        <span
                          className="min-w-0 flex-1 truncate"
                          title={option.label}
                        >
                          {option.label}
                        </span>
                      </>
                    );
                  }
                  return (
                    <>
                      {option.leading}
                      <span
                        className="min-w-0 flex-1 truncate"
                        title={`${suggestion.label} · ${suggestion.teamName}`}
                      >
                        {suggestion.label}
                        <span className="text-muted-foreground">
                          {' · '}
                          {suggestion.teamName}
                        </span>
                      </span>
                    </>
                  );
                }}
                open={pickerOpen}
                onOpenChange={setPickerOpen}
                shouldFilter={false}
                search={query}
                onSearchChange={setQuery}
                placeholder={t('settings.teams.share.addPlaceholder')}
                searchPlaceholder={t('settings.teams.share.searchPlaceholder')}
                emptyText={t('settings.teams.share.noMatches')}
                disabled={committing || (needsWriteConfirm && !writesConfirmed)}
                className="min-w-0 flex-1"
              />

              <Select
                value={accessLevel}
                disabled={committing}
                onValueChange={(value) => setAccessLevel(value as AccessLevel)}
              >
                <SelectTrigger
                  className="w-28 shrink-0"
                  aria-label={t('settings.teams.share.access')}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="viewer">
                    {t('settings.teams.share.accessLevel.viewer')}
                  </SelectItem>
                  <SelectItem value="editor">
                    {t('settings.teams.share.accessLevel.editor')}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
            <p
              data-testid="share-editor-hint"
              className="text-muted-foreground mt-1.5 text-xs"
            >
              {editorHint(t, resourceType, settings, !!credentials)}
            </p>
          </div>

          {refusal ? (
            <Alert variant="info" role="note">
              <AlertTitle>
                {t('settings.teams.errors.usesTeamItems')}
              </AlertTitle>
              <AlertDescription>
                <p>
                  {teamItemsLine(t, refusal.usesTeamItems)}{' '}
                  {refusal.moveTo && can(settingsInfo, 'move_to_team') ? (
                    <AlertAction
                      onClick={() => setMoveTeamId(refusal.moveTo!.team_id)}
                    >
                      {t('workspace.share.outside.uses.moveTo', {
                        team:
                          refusal.moveTo.name ??
                          teamName(refusal.moveTo.team_id),
                        interpolation: { escapeValue: false },
                      })}
                    </AlertAction>
                  ) : (
                    t('workspace.share.outside.uses.remove')
                  )}
                </p>
              </AlertDescription>
            </Alert>
          ) : usesTeamItems.length > 0 ? (
            <Alert variant="info" role="note">
              <AlertDescription>
                {t('workspace.share.outside.uses.note')}
              </AlertDescription>
            </Alert>
          ) : null}

          {/* People with access. */}
          <section className="flex flex-col gap-1">
            <SectionHeader
              as="h3"
              size="xs"
              title={t('settings.teams.share.peopleWithAccess')}
              actions={
                isLongList && (
                  <Button
                    type="button"
                    variant="link"
                    size="inline"
                    onClick={openAllStep}
                  >
                    {t('settings.teams.share.showAll', {
                      formatted: formatCount(shares.length),
                    })}
                    <ArrowRight aria-hidden />
                  </Button>
                )
              }
            />
            <ListRows>
              {youRow}
              {previewShares.map(renderShareRow)}
            </ListRows>
            {isLongList && (
              <p className="text-muted-foreground px-4 text-xs">
                {t('settings.teams.share.andMore', {
                  count: shares.length - previewShares.length,
                  formatted: formatCount(shares.length - previewShares.length),
                })}
              </p>
            )}
          </section>

          {ownOffers.map((offer) => (
            <Alert key={offer.teamId} variant="info" role="note">
              <AlertTitle>
                {t('settings.teams.share.ownOfferTitle', {
                  team: offer.name,
                  interpolation: { escapeValue: false },
                })}
              </AlertTitle>
              <AlertDescription>
                <p>
                  {t('settings.teams.share.ownOfferBody')}{' '}
                  <AlertAction onClick={() => setMoveTeamId(offer.teamId)}>
                    {t('workspace.menu.moveToTeam')}
                  </AlertAction>
                </p>
              </AlertDescription>
            </Alert>
          ))}
        </>
      )}

      {/* Whose access each of the agent's tools, sources and prompt runs
          with, for the people it is shared with (owners and editors only:
          viewers never open this dialog). */}
      {resourceType === 'agent' && (
        <AgentUsesSection
          agentId={resourceId}
          readerId={currentUserId}
          onOpenAccessDetails={onOpenAccessDetails}
        />
      )}

      {accessSettings}
    </div>
  );

  const moveDialog = moveTeamId ? (
    <MoveToWorkspaceModal
      subject={{
        type: resourceType,
        id: resourceId,
        name: resourceName || t(`settings.teams.resourceType.${resourceType}`),
      }}
      from={{ kind: 'personal', team_id: null }}
      initialTeamId={moveTeamId}
      onClose={() => {
        setMoveTeamId(null);
        // The item is the team's now: this dialog's grants are gone.
        if (moved) onClose();
      }}
      onMoved={() => {
        setMoved(true);
        onMoved?.();
      }}
    />
  ) : null;

  if (teamItem) {
    return (
      <Modal
        open
        onOpenChange={(open) => !open && onClose()}
        title={
          resourceName
            ? t('workspace.share.teamTitle', {
                interpolation: { escapeValue: false },
                name: resourceName,
              })
            : t('workspace.share.teamTitleGeneric', {
                type: t(
                  `settings.teams.resourceType.${resourceType}`,
                ).toLowerCase(),
              })
        }
        footer={
          <Button place="footer" onClick={onClose}>
            {t('settings.teams.share.done')}
          </Button>
        }
      >
        <TeamItemAccess
          resourceType={resourceType}
          resourceId={resourceId}
          resourceName={resourceName}
          info={teamItem}
          currentUserId={currentUserId}
          onNavigate={onClose}
          onChanged={refreshShares}
        />
      </Modal>
    );
  }

  return (
    <Modal
      open
      onOpenChange={(open) => {
        // Don't allow ESC / overlay close while a request is in flight.
        if (!open && !inFlight) onClose();
      }}
      isPerformingTask={inFlight}
      // The "all" step is a second level: a Back arrow beside its title,
      // the share counts as the dialog's description.
      title={
        step === 'all' ? t('settings.teams.share.peopleWithAccess') : title
      }
      description={
        step === 'all'
          ? t('settings.teams.share.allSummary', {
              interpolation: { escapeValue: false },
              name: resourceName ?? '',
              teams: formatCount(teamGrantCount),
              people: formatCount(personGrantCount),
            })
          : undefined
      }
      onBack={step === 'all' ? () => setStep('main') : undefined}
      footer={
        <Button place="footer" disabled={inFlight} onClick={onClose}>
          {t('settings.teams.share.done')}
        </Button>
      }
    >
      {!sharesLoaded ? (
        <LoadingState fill="block" size="sm" />
      ) : step === 'all' ? (
        allStep
      ) : (
        mainStep
      )}
      {removeConfirm}
      {moveDialog}
    </Modal>
  );
}
