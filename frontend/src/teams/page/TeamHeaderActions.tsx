import { ACTIONS } from '@/components/ui/actions';
import { ActionMenu, type MenuOption } from '@/components/ui/dropdown-menu';
import { Modal, ModalActions } from '@/components/ui/modal';
import { LogOut } from 'lucide-react';
import { PERSONAL_WORKSPACE } from '../../workspace/requestWorkspace';
import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import teamsService, {
  memberTeamRole,
  teamErrorMessage,
  type TeamMember,
  type TeamRole,
} from '../../api/services/teamsService';
import { AGENTS_MANAGE_ROOT } from '../../agents/paths';
import payerService, {
  payerErrorMessage,
} from '../../api/services/payerService';
import {
  Alert,
  AlertAction,
  AlertDescription,
  AlertTitle,
} from '../../components/ui/alert';
import { Button } from '../../components/ui/button';
import { Combobox } from '../../components/ui/combobox';
import { useDebouncedCallback } from '../../hooks';
import ConfirmationModal from '../../modals/ConfirmationModal';
import { ActiveState } from '../../models/misc';
import { showActionToast } from '../../notifications/actionToastSlice';
import { selectToken } from '../../preferences/preferenceSlice';
import { AppDispatch } from '../../store';
import { downloadBlob } from '../../utils/browserUtils';
import { decodeJwtPayload } from '../../utils/jwtUtils';
import {
  loadWorkspaces,
  roleAtLeast,
  selectWorkspaceId,
  selectWorkspaces,
  switchWorkspace,
} from '../../workspace/workspaceSlice';
import {
  deleteTeam,
  type DeleteTeamError,
  loadTeams,
  type Team,
} from '../teamsSlice';
import { truncateSub } from './teamGrants';
import { ownsTeam, TEAMS_ROOT } from './teamTabs';

/** The kinds a refused delete names; anything else counts as "other". */
const ITEM_KINDS = [
  'agent',
  'workflow',
  'source',
  'tool',
  'prompt',
  'folder',
  'connection',
  'custom_model',
] as const;

/** Where a team Admin removes the team's connections. */
const CONNECTORS_PATH = '/settings/connectors';
/** Where a team Admin removes the team's custom models. */
const CUSTOM_MODELS_PATH = '/settings/custom-models';

/**
 * The most members one answer of the transfer picker lists (the server's
 * page limit); the picker searches the server for the rest.
 */
const TRANSFER_PAGE_SIZE = 100;

/** Whom the team can go to: anyone but its owner (the caller). */
const isTransferCandidate = (m: TeamMember, me?: string): boolean =>
  memberTeamRole(m) !== 'owner' && m.user_id !== me;

type Props = {
  team: Team;
  role: TeamRole;
  /** Only the settings tab supplies a save, null when the draft isn't valid. */
  save?: (() => Promise<void>) | null;
  onRoleChanged?: () => void;
  onOpen?: (url: string, beforeLeave: () => void) => void;
};

/** Actions for the team as a whole stay in the crumb row on every tab. */
export default function TeamHeaderActions({
  team,
  role,
  save,
  onRoleChanged,
  onOpen,
}: Props) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  const workspaceId = useSelector(selectWorkspaceId);
  const workspaces = useSelector(selectWorkspaces);
  // The instance setting comes on the team's workspace row.
  const chatExport =
    roleAtLeast(role, 'admin') &&
    workspaces.some((row) => row.id === team.id && row.chat_export === true);
  const [exporting, setExporting] = useState(false);

  // Only search the member list while the transfer picker is open.
  const [members, setMembers] = useState<TeamMember[]>([]);
  const [membersLoading, setMembersLoading] = useState(false);
  // Whether the team has anyone to hand it to, from the unsearched list.
  const [hasCandidates, setHasCandidates] = useState(false);
  const [memberQuery, setMemberQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const searchMembers = useDebouncedCallback(setDebouncedQuery, 250);
  const [newOwnerRow, setNewOwnerRow] = useState<TeamMember | null>(null);
  const [transferState, setTransferState] = useState<ActiveState>('INACTIVE');

  const [deleteState, setDeleteState] = useState<ActiveState>('INACTIVE');
  const [notEmpty, setNotEmpty] = useState<Record<string, number> | null>(null);

  const currentUserId = useMemo(() => {
    const payload = token ? decodeJwtPayload(token) : null;
    return typeof payload?.sub === 'string' ? payload.sub : undefined;
  }, [token]);
  const isOwner = ownsTeam(team, role, currentUserId);

  const [choosing, setChoosing] = useState(false);
  const closePicker = () => {
    setChoosing(false);
    searchMembers.cancel();
    setMemberQuery('');
    setDebouncedQuery('');
  };
  const [leaveState, setLeaveState] = useState<ActiveState>('INACTIVE');
  const [saving, setSaving] = useState(false);
  const [loadFailure, setLoadFailure] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    if (!isOwner || !choosing) return;
    setLoadFailure(false);
    let cancelled = false;
    setMembersLoading(true);
    teamsService
      .listMembers(team.id, token, {
        q: debouncedQuery || undefined,
        page: 1,
        pageSize: TRANSFER_PAGE_SIZE,
      })
      .then((r) => {
        if (cancelled) return;
        const rows: TeamMember[] = r?.members ?? [];
        setMembers(rows);
        if (!debouncedQuery)
          setHasCandidates(
            rows.some((m) => isTransferCandidate(m, currentUserId)),
          );
      })
      .catch(() => {
        // The picker stays empty; Transfer stays off.
        if (!cancelled) {
          setMembers([]);
          setLoadFailure(true);
        }
      })
      .finally(() => {
        if (!cancelled) setMembersLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [
    isOwner,
    choosing,
    reload,
    team.id,
    token,
    debouncedQuery,
    currentUserId,
  ]);

  const memberLabel = (m: TeamMember): string =>
    m.email?.trim() || truncateSub(m.user_id);
  const candidates = members.filter((m) =>
    isTransferCandidate(m, currentUserId),
  );

  const refreshTeams = () => {
    dispatch(loadTeams({ token }));
    dispatch(loadWorkspaces({ token }));
  };

  const handleExport = async () => {
    if (exporting) return;
    setExporting(true);
    try {
      const { blob, filename } = await payerService.exportTeamChats(
        team.id,
        token,
      );
      downloadBlob(blob, filename);
    } catch (error) {
      dispatch(
        showActionToast({
          variant: 'destructive',
          message: payerErrorMessage(t, error, t('payer.team.export.failed')),
        }),
      );
    } finally {
      setExporting(false);
    }
  };

  const confirmTransfer = async () => {
    if (!isOwner || !newOwnerRow) return;
    await teamsService.transferOwner(team.id, newOwnerRow.user_id, token);
    setNewOwnerRow(null);
    refreshTeams();
    onRoleChanged?.();
  };

  const confirmDelete = async () => {
    if (!isOwner) return;
    setNotEmpty(null);
    try {
      await dispatch(deleteTeam({ id: team.id, token })).unwrap();
    } catch (error) {
      const refused = error as DeleteTeamError | null;
      if (refused?.code === 'team_not_empty') {
        // Not a failure of the dialog: the page says what is left.
        setNotEmpty(refused.counts ?? {});
        return;
      }
      throw error;
    }
    navigate(TEAMS_ROOT);
  };

  // Moving or deleting the team's items happens inside the team, and so
  // does removing its connections.
  const openTeam = (path: string = AGENTS_MANAGE_ROOT) => {
    const enter = () => {
      if (workspaceId !== team.id) dispatch(switchWorkspace(team.id));
    };
    if (onOpen) onOpen(path, enter);
    else {
      enter();
      navigate(path);
    }
  };

  // Connections and custom models never move: they are removed, so each
  // gets its own line.
  const holdsConnections = !!notEmpty?.connection;
  const holdsModels = !!notEmpty?.custom_model;
  const holdsItems =
    !!notEmpty &&
    Object.entries(notEmpty).some(
      ([kind, count]) =>
        kind !== 'connection' && kind !== 'custom_model' && count > 0,
    );

  const countLines = (counts: Record<string, number>): string[] => {
    const lines: string[] = [];
    let other = 0;
    Object.entries(counts).forEach(([kind, count]) => {
      if (!count) return;
      if (!(ITEM_KINDS as readonly string[]).includes(kind)) other += count;
    });
    ITEM_KINDS.forEach((kind) => {
      const count = counts[kind];
      if (count)
        lines.push(t(`settings.teams.notEmpty.counts.${kind}`, { count }));
    });
    if (other)
      lines.push(t('settings.teams.notEmpty.counts.other', { count: other }));
    return lines;
  };

  // Returns the request so the confirm stays open on a refusal (the last
  // admin) and says why. Gone from the team, the caller is taken out of its
  // workspace and back to their teams.
  const confirmLeave = async () => {
    if (!currentUserId || isOwner) return;
    await teamsService.removeMember(team.id, currentUserId, token);
    dispatch(
      showActionToast({
        variant: 'success',
        message: t('settings.teams.leave.done', {
          team: team.name,
          interpolation: { escapeValue: false },
        }),
      }),
    );
    if (workspaceId === team.id) dispatch(switchWorkspace(PERSONAL_WORKSPACE));
    dispatch(loadTeams({ token }));
    dispatch(loadWorkspaces({ token }));
    navigate(TEAMS_ROOT, { replace: true });
  };

  const options: MenuOption[] = [];
  if (chatExport)
    options.push({
      label: t('payer.team.export.title'),
      icon: ACTIONS.export.icon,
      onClick: handleExport,
      disabled: exporting,
    });
  if (isOwner) {
    options.push(
      {
        label: t('settings.teams.transfer.title'),
        icon: ACTIONS.transfer.icon,
        onClick: () => {
          setChoosing(true);
          setNewOwnerRow(null);
          setHasCandidates(false);
          setMembers([]);
        },
      },
      {
        label: t('settings.teams.deleteTeam'),
        icon: ACTIONS.delete.icon,
        variant: 'destructive',
        onClick: () => setDeleteState('ACTIVE'),
      },
    );
  } else if (
    role !== 'owner' &&
    currentUserId &&
    (team.role !== null || team.member_role)
  ) {
    options.push({
      label: t('settings.teams.leave.action'),
      icon: LogOut,
      variant: 'destructive',
      onClick: () => setLeaveState('ACTIVE'),
    });
  }
  const handleSave = async () => {
    if (!save || saving) return;
    setSaving(true);
    try {
      await save();
    } catch {
      /* The settings form keeps its draft and explains the error. */
    } finally {
      setSaving(false);
    }
  };
  return (
    <>
      {save !== undefined && (
        <Button
          place="chrome"
          type="button"
          disabled={!save}
          loading={saving}
          onClick={handleSave}
        >
          {t('settings.teams.save')}
        </Button>
      )}
      {options.length > 0 && (
        <ActionMenu
          size="toolbar"
          triggerLabel={t('settings.teams.actionsFor', {
            name: team.name,
            interpolation: { escapeValue: false },
          })}
          options={options}
        />
      )}
      {isOwner && (
        <Modal
          open={choosing}
          size="sm"
          onOpenChange={(open) => {
            if (!open) closePicker();
          }}
          title={t('settings.teams.transfer.title')}
          description={t('settings.teams.transfer.description')}
          footer={
            <ModalActions
              cancelLabel={t('actions.cancel')}
              onCancel={closePicker}
              submitLabel={t('settings.teams.transfer.action')}
              disabled={!newOwnerRow || membersLoading}
              onSubmit={() => {
                closePicker();
                setTransferState('ACTIVE');
              }}
            />
          }
        >
          {loadFailure ? (
            <Alert variant="destructive">
              <AlertDescription>
                {t('settings.teams.membersLoadError')}{' '}
                <AlertAction onClick={() => setReload((v) => v + 1)}>
                  {t('actions.retry')}
                </AlertAction>
              </AlertDescription>
            </Alert>
          ) : (
            <>
              <Combobox
                options={candidates.map((m) => ({
                  value: m.user_id,
                  label: memberLabel(m),
                }))}
                value={newOwnerRow?.user_id ?? null}
                valueOption={
                  newOwnerRow
                    ? {
                        value: newOwnerRow.user_id,
                        label: memberLabel(newOwnerRow),
                      }
                    : undefined
                }
                onValueChange={(id) =>
                  setNewOwnerRow(
                    candidates.find((m) => m.user_id === id) ?? null,
                  )
                }
                shouldFilter={false}
                search={memberQuery}
                onSearchChange={(query) => {
                  setMemberQuery(query);
                  searchMembers(query.trim());
                }}
                placeholder={t('settings.teams.transfer.placeholder')}
                searchPlaceholder={t('settings.teams.searchMembers')}
                emptyText={
                  membersLoading
                    ? t('loading')
                    : t('settings.teams.transfer.noMatches')
                }
                aria-label={t('settings.teams.transfer.memberLabel')}
                disabled={!hasCandidates}
                className="w-full"
              />

              {!hasCandidates && !membersLoading && (
                <p className="text-muted-foreground mt-2 text-sm">
                  {t('settings.teams.transfer.noMatches')}
                </p>
              )}
            </>
          )}
        </Modal>
      )}
      {isOwner && notEmpty && (
        <Modal
          open
          onOpenChange={(open) => {
            if (!open) setNotEmpty(null);
          }}
          title={t('settings.teams.deleteTeam')}
        >
          <Alert variant="warning">
            <AlertTitle>
              {t('settings.teams.notEmpty.title', {
                interpolation: { escapeValue: false },
                name: team.name,
              })}
            </AlertTitle>
            <AlertDescription>
              <ul className="list-inside list-disc">
                {countLines(notEmpty).map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
              {holdsItems || (!holdsConnections && !holdsModels) ? (
                <p>
                  {t('settings.teams.notEmpty.hint')}{' '}
                  <AlertAction onClick={() => openTeam()}>
                    {t('settings.teams.notEmpty.open', {
                      interpolation: { escapeValue: false },
                      name: team.name,
                    })}
                  </AlertAction>
                </p>
              ) : null}
              {holdsConnections ? (
                <p>
                  {t('settings.teams.notEmpty.connectionsHint')}{' '}
                  <AlertAction onClick={() => openTeam(CONNECTORS_PATH)}>
                    {t('settings.teams.notEmpty.openConnectors')}
                  </AlertAction>
                </p>
              ) : null}
              {holdsModels ? (
                <p>
                  {t('settings.teams.notEmpty.customModelsHint')}{' '}
                  <AlertAction onClick={() => openTeam(CUSTOM_MODELS_PATH)}>
                    {t('settings.teams.notEmpty.openCustomModels')}
                  </AlertAction>
                </p>
              ) : null}
            </AlertDescription>
          </Alert>
        </Modal>
      )}
      <ConfirmationModal
        message={t('settings.teams.transfer.confirm', {
          interpolation: { escapeValue: false },
          name: newOwnerRow ? memberLabel(newOwnerRow) : '',
          team: team.name,
        })}
        description={t('settings.teams.transfer.consequence')}
        modalState={isOwner ? transferState : 'INACTIVE'}
        setModalState={setTransferState}
        submitLabel={t('settings.teams.transfer.submit')}
        handleSubmit={confirmTransfer}
        error={(e) =>
          teamErrorMessage(t, e, t('settings.teams.transfer.error'))
        }
      />
      <ConfirmationModal
        message={t('settings.teams.deleteTeamConfirmation', {
          interpolation: { escapeValue: false },
          name: team.name,
        })}
        description={t('settings.teams.deleteTeamConsequence')}
        modalState={isOwner ? deleteState : 'INACTIVE'}
        setModalState={setDeleteState}
        submitLabel={t('settings.teams.delete')}
        handleSubmit={confirmDelete}
        error={(e) =>
          teamErrorMessage(t, e, t('settings.teams.deleteTeamError'))
        }
        variant="destructive"
      />
      <ConfirmationModal
        message={t('settings.teams.leave.title', {
          interpolation: { escapeValue: false },
          team: team.name,
        })}
        description={t('settings.teams.leave.description', {
          interpolation: { escapeValue: false },
          team: team.name,
        })}
        modalState={!isOwner ? leaveState : 'INACTIVE'}
        setModalState={setLeaveState}
        submitLabel={t('settings.teams.leave.action')}
        handleSubmit={confirmLeave}
        error={(e) => teamErrorMessage(t, e, t('settings.teams.leave.error'))}
        variant="destructive"
      />
    </>
  );
}
