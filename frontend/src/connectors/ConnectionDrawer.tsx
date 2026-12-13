import {
  BookOpen,
  Pencil,
  Plus,
  RefreshCw,
  RotateCw,
  Trash2,
  Unplug,
  X,
} from 'lucide-react';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import connectorsService from '../api/services/connectorsService';
import userService from '../api/services/userService';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Avatar } from '../components/ui/avatar';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { Card } from '../components/ui/card';
import { ActionMenu, type MenuOption } from '../components/ui/dropdown-menu';
import { EmptyState } from '../components/ui/empty-state';
import { FormField } from '../components/ui/form-field';
import { IconButton } from '../components/ui/icon-button';
import { Input } from '../components/ui/input';
import { Label } from '../components/ui/label';
import { ListRow, ListRows } from '../components/ui/list-row';
import { LoadingState } from '../components/ui/loading-state';
import { Modal, ModalActions } from '../components/ui/modal';
import { SectionHeader } from '../components/ui/section-header';
import { Separator } from '../components/ui/separator';
import { SettingRow, SettingRows } from '../components/ui/setting-row';
import { Switch } from '../components/ui/switch';
import { PanelBody, PanelHeader, SidePanel } from '../components/ui/side-panel';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import { Spinner } from '../components/ui/spinner';
import { StatusTag } from '../components/ui/status-mark';
import { showActionToast } from '../notifications/actionToastSlice';
import type { SSEEvent } from '../notifications/notificationsSlice';
import ConfirmationModal from '../modals/ConfirmationModal';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import { knowledgeLink } from '../settings/knowledgeLink';
import {
  formatCount,
  formatDateTime,
  formatRelative,
} from '../utils/dateTimeUtils';
import { ACCOUNT_NAME_MAX } from './accounts';
import { CapabilityBadges } from './ConnectorCard';
import ConnectorIcon from './ConnectorIcon';
import ConnectorSetupNotice from './ConnectorSetupNotice';
import { readerIdFromToken } from '../utils/personLabel';
import {
  roleAtLeast,
  selectWorkspaceRoleOrNull,
} from '../workspace/workspaceSlice';
import {
  connectionNeedsSignIn,
  reloadConnectors,
  selectConnections,
  selectConnectorsFailed,
  selectConnectorsLoaded,
  selectCurrentTeamConnectors,
  selectStartedSyncs,
  type StartedSync,
  syncForgotten,
} from './connectorsSlice';
import {
  accountLine,
  connectorDescription,
  connectorName,
  isKeyHint,
} from './i18n';
import { requestSync, syncRefusal } from './syncRefusal';
import {
  connectedByText,
  connectionCan,
  connectionPauseText,
  isConnectionPaused,
} from './teamConnections';
import {
  isStillIndexing,
  partitionStartedSyncs,
  STARTED_SYNC_GIVE_UP_MS,
  syncIdsKey,
} from './startedSyncs';
import ToolPermissions from './ToolPermissions';
import type {
  Capability,
  ConnectionAction,
  ConnectionDetail,
  ConnectionSource,
  ConnectionTool,
  ConnectionStatus,
  ConnectorDefinition,
} from './types';
import type { LaunchOptions } from './useConnectorLauncher';

const STATUS_VARIANT: Record<
  ConnectionStatus,
  'success' | 'warning' | 'neutral' | 'destructive'
> = {
  connected: 'success',
  reconnect_needed: 'warning',
  // A team's account nobody can use until an Admin reconnects it.
  paused: 'warning',
  disconnected: 'neutral',
  error: 'warning',
  pending: 'neutral',
};

/**
 * An account's state: an expired or failing sign-in is one word, Reconnect,
 * as on every other connector surface.
 */
function StatusBadge({ detail }: { detail: ConnectionDetail }) {
  const { t } = useTranslation();
  return (
    <Badge variant={STATUS_VARIANT[detail.status]}>
      {connectionNeedsSignIn(detail)
        ? t('settings.connectors.status.reconnect')
        : t(`settings.connectors.connectionStatus.${detail.status}`)}
    </Badge>
  );
}

/**
 * What identifies an account under the name it was given, as the Tools
 * card's account line has it (the key hint for pasted credentials, else its
 * label). The status Badge beside it says whether it works.
 */
const accountIdentity = (t: TFunction, detail: ConnectionDetail) =>
  accountLine(t, { ...detail, account_name: null });

/**
 * The account a confirmation names: the name it was given, else its label;
 * a bare key hint reads worse than the service, so that falls back to the
 * account's own service (a part's, not its parent's).
 */
function confirmName(detail: ConnectionDetail, service: string) {
  return (
    detail.account_name ||
    (isKeyHint(detail.account_label) ? '' : detail.account_label) ||
    service
  );
}

/**
 * A tool's heading: the server adds " · account" to tell two accounts'
 * tools apart in pickers; here the account row already says which, so the
 * suffix goes (as on the Tools page's cards).
 */
function toolTitle(tool: ConnectionTool, detail: ConnectionDetail) {
  return detail.name && tool.display_name.startsWith(`${detail.name} · `)
    ? detail.name
    : tool.display_name;
}

/**
 * Whether the drawer can add a connection's tools back (skipped during setup,
 * or deleted from the Tools page since). The setup call recreates built-in
 * tool templates, GitHub's MCP tool and an MCP preset's (Notion, Linear…),
 * rebuilt from its sign-in. A custom server's tool comes only from its own
 * save, so it is not offered here.
 */
function recreatesTools(connector: ConnectorDefinition) {
  const templates = connector.tool_templates ?? [];
  if (connector.publisher === 'custom' || templates.length === 0) return false;
  if (connector.setup.tools === 'ask') return true;
  if (connector.publisher === 'preset') return templates.includes('mcp_tool');
  return (
    connector.setup.tools === 'auto' &&
    templates.some(
      (template) => template !== 'mcp_tool' && template !== 'api_tool',
    )
  );
}

/** What is wrong, in plain words rather than the provider's message. */
function useProblem() {
  const { t } = useTranslation();
  return (detail: ConnectionDetail): string | null =>
    detail.status === 'reconnect_needed'
      ? t('settings.connectors.detail.expired')
      : detail.status === 'error'
        ? t('settings.connectors.detail.broken')
        : detail.last_error;
}

/**
 * Forgets an account's sign-in and keeps the account, its knowledge and its
 * tools, so Reconnect brings it back. Nothing is deleted, so the submit is
 * the primary; it shows pending while the request runs and a failure stays
 * in the modal.
 */
function DisconnectConnectionModal({
  detail,
  name,
  onClose,
  onDisconnected,
}: {
  detail: ConnectionDetail;
  /** The account, as `confirmName` gives it. */
  name: string;
  onClose: () => void;
  onDisconnected: () => void;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);

  const disconnect = () =>
    connectorsService.disconnect(detail.id, token).then((data) => {
      if (!data?.success) throw new Error('disconnect failed');
      onDisconnected();
    });

  // Say only what this account has: a sync-only one has no tools to stop.
  const sources = detail.sources.length;
  const body =
    sources > 0 && detail.tools.length > 0
      ? 'bodyBoth'
      : sources > 0
        ? 'bodySources'
        : detail.tools.length > 0
          ? 'bodyTools'
          : 'bodyNone';

  return (
    <ConfirmationModal
      modalState="ACTIVE"
      setModalState={(state) => state === 'INACTIVE' && onClose()}
      message={t('settings.connectors.disconnect.title', {
        name,
        interpolation: { escapeValue: false },
      })}
      description={t(`settings.connectors.disconnect.${body}`, {
        count: sources,
        formatted: formatCount(sources),
      })}
      submitLabel={t('settings.connectors.detail.disconnect')}
      handleSubmit={disconnect}
      error={t('settings.connectors.disconnect.failed')}
    />
  );
}

function RemoveConnectionModal({
  detail,
  name,
  onClose,
  onRemoved,
}: {
  detail: ConnectionDetail;
  /** The account, as `confirmName` gives it. */
  name: string;
  onClose: () => void;
  /** After the server removed it, with what became of its sources. */
  onRemoved: (sources: 'keep' | 'delete') => void;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [sources, setSources] = useState<'keep' | 'delete'>('keep');
  const [tools, setTools] = useState<'keep' | 'delete'>('delete');

  const remove = () =>
    connectorsService
      .remove(detail.id, { sources, tools }, token)
      .then((data) => {
        if (!data?.success) throw new Error('remove failed');
        onRemoved(sources);
      });

  return (
    <ConfirmationModal
      modalState="ACTIVE"
      setModalState={(state) => state === 'INACTIVE' && onClose()}
      message={t('settings.connectors.remove.title', {
        name,
        interpolation: { escapeValue: false },
      })}
      description={t('settings.connectors.remove.description')}
      submitLabel={t('settings.connectors.detail.remove')}
      handleSubmit={remove}
      error={t('settings.connectors.remove.failed')}
      variant="destructive"
    >
      <div className="flex flex-col gap-6">
        {detail.sources.length > 0 && (
          <FormField
            float={false}
            label={t('settings.connectors.remove.sourcesLabel', {
              count: detail.sources.length,
              formatted: formatCount(detail.sources.length),
            })}
          >
            <ToggleGroup
              type="single"
              fill
              value={sources}
              onValueChange={(value) =>
                value && setSources(value as 'keep' | 'delete')
              }
            >
              <ToggleGroupItem value="keep">
                {t('settings.connectors.remove.keepSources')}
              </ToggleGroupItem>
              <ToggleGroupItem value="delete">
                {t('settings.connectors.remove.deleteSources')}
              </ToggleGroupItem>
            </ToggleGroup>
          </FormField>
        )}
        {detail.tools.length > 0 && (
          <FormField
            float={false}
            label={t('settings.connectors.remove.toolsLabel', {
              count: detail.tools.length,
              formatted: formatCount(detail.tools.length),
            })}
          >
            <ToggleGroup
              type="single"
              fill
              value={tools}
              onValueChange={(value) =>
                value && setTools(value as 'keep' | 'delete')
              }
            >
              <ToggleGroupItem value="keep">
                {t('settings.connectors.remove.keepTools')}
              </ToggleGroupItem>
              <ToggleGroupItem value="delete">
                {t('settings.connectors.remove.deleteTools')}
              </ToggleGroupItem>
            </ToggleGroup>
          </FormField>
        )}
      </div>
    </ConfirmationModal>
  );
}

/** Names an account ("Alerts bot"), so two accounts of a service read apart. */
function RenameAccountModal({
  detail,
  onClose,
  onRenamed,
}: {
  detail: ConnectionDetail;
  onClose: () => void;
  onRenamed: () => void;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [name, setName] = useState(detail.account_name ?? '');
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);

  const save = () => {
    setPending(true);
    setFailed(false);
    connectorsService
      .renameConnection(detail.id, name.trim(), token)
      .then((data) => {
        if (!data?.success) throw new Error('rename failed');
        onRenamed();
      })
      .catch(() => setFailed(true))
      .finally(() => setPending(false));
  };

  return (
    <Modal
      open
      size="sm"
      onOpenChange={(open) => !open && onClose()}
      title={t('settings.connectors.rename.title')}
      description={t('settings.connectors.rename.description')}
      footer={
        <ModalActions
          cancelLabel={t('cancel')}
          onCancel={onClose}
          submitLabel={t('settings.connectors.rename.save')}
          onSubmit={save}
          pending={pending}
          disabled={name.trim() === (detail.account_name ?? '')}
        />
      }
    >
      <div className="flex flex-col gap-5">
        {failed && (
          <Alert variant="destructive">
            <AlertDescription>
              {t('settings.connectors.rename.failed')}
            </AlertDescription>
          </Alert>
        )}
        <Input
          id="rename-account"
          label={t('settings.connectors.rename.label')}
          autoComplete="off"
          maxLength={ACCOUNT_NAME_MAX}
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (
              e.key === 'Enter' &&
              name.trim() !== (detail.account_name ?? '')
            )
              save();
          }}
        />
      </div>
    </Modal>
  );
}

/**
 * A connection tool's "In my chats" switch: the owner's own preference, the
 * same one as on the tool's card. Teammates the tool is shared with keep
 * their own, so it never turns the tool off for them.
 */
function ToolSwitch({
  tool,
  onToggle,
}: {
  tool: ConnectionTool;
  onToggle: (toolId: string, on: boolean) => Promise<boolean>;
}) {
  const { t } = useTranslation();
  const [on, setOn] = useState(tool.status);
  useEffect(() => setOn(tool.status), [tool.status]);
  const id = `connection-tool-in-chats-${tool.id}`;
  return (
    <span className="flex shrink-0 items-center gap-2">
      <Label htmlFor={id} className="text-muted-foreground text-xs font-normal">
        {t('settings.tools.inMyChats')}
      </Label>
      <Switch
        id={id}
        checked={on}
        aria-label={t('settings.tools.useInMyChatsAria', {
          toolName: tool.display_name,
          interpolation: { escapeValue: false },
        })}
        onCheckedChange={async (checked) => {
          const next = checked === true;
          setOn(next);
          if (!(await onToggle(tool.id, next))) setOn(!next);
        }}
      />
    </span>
  );
}

/**
 * Lets agents make changes through a connection (GitHub's issues, comments
 * and pull requests) or only read. Switching re-reads the tool's actions.
 */
function WritesSwitch({
  detail,
  onSwitch,
}: {
  detail: ConnectionDetail;
  onSwitch: (detail: ConnectionDetail, allow: boolean) => Promise<void>;
}) {
  const { t } = useTranslation();
  const [pending, setPending] = useState(false);
  const id = `writes-${detail.id}`;
  return (
    <SettingRows>
      <SettingRow
        label={t('settings.connectors.github.writes')}
        description={t('settings.connectors.github.writesDescription')}
        htmlFor={id}
        alignStart
      >
        <Switch
          id={id}
          checked={!!detail.writes}
          disabled={pending || detail.status !== 'connected'}
          onCheckedChange={(checked) => {
            setPending(true);
            onSwitch(detail, checked === true).finally(() => setPending(false));
          }}
        />
      </SettingRow>
    </SettingRows>
  );
}

/**
 * The account to show from ``accounts``: the one picked, else one that needs
 * signing in again (so a problem is not hidden behind another account), else
 * the first.
 */
function shownAccount(
  accounts: ConnectionDetail[],
  picked: string | undefined,
): ConnectionDetail | undefined {
  return (
    accounts.find((account) => account.id === picked) ??
    accounts.find(connectionNeedsSignIn) ??
    accounts[0]
  );
}

/**
 * Whose accounts the drawer shows. In a team: the reader's id and the
 * team's name (for "Connected by you" and a pause's reason), and what the
 * reader may do with each account, as the server said.
 */
type TeamView = {
  me?: string;
  teamName?: string;
  language?: string;
  can: (detail: ConnectionDetail, action: ConnectionAction) => boolean;
};

/** The reader's own accounts: everything is theirs to do. */
const PERSONAL_VIEW: TeamView = { can: () => true };

type AccountHandlers = {
  onReconnect: (detail: ConnectionDetail) => void;
  onDisconnect: (detail: ConnectionDetail) => void;
  onRemove: (detail: ConnectionDetail) => void;
  onRename: (detail: ConnectionDetail) => void;
  onSyncMore: (detail: ConnectionDetail) => void;
  onRefreshTools: (detail: ConnectionDetail) => Promise<void>;
  /** Turns a tool of this connection on or off for agents and chat. */
  onToggleTool: (toolId: string, on: boolean) => Promise<boolean>;
  /** Starts a sync; resolves once the server answered. */
  onSyncNow: (source: ConnectionSource) => Promise<void>;
  /** Creates the tools a connection lacks (skipped at setup, or deleted).
   * Resolves to what went wrong, in plain words, or null. */
  onAddTools: (detail: ConnectionDetail) => Promise<string | null>;
  /** Lets its tool make changes or only read (GitHub's). */
  onSwitchWrites: (detail: ConnectionDetail, allow: boolean) => Promise<void>;
  /** Opens a synced source in Knowledge. */
  onOpenSource: (source: ConnectionSource) => void;
};

const NO_EVENTS: SSEEvent[] = [];
const selectEvents = (state: {
  notifications?: { recentEvents?: SSEEvent[] };
}) => state.notifications?.recentEvents ?? NO_EVENTS;

const NO_DETAILS: ConnectionDetail[] = [];

/** The ids of the sources the loaded accounts list. */
function listedSourceIds(details: ConnectionDetail[]): Set<string> {
  return new Set(
    details.flatMap((detail) => detail.sources.map((source) => source.id)),
  );
}

/**
 * One account in a service's account list: its name, account line, status
 * and ⋯. With several accounts the row picks which one's knowledge and tools
 * show below: a stretched button covers the row and the ⋯ sits above it, so
 * neither control is inside the other.
 */
function AccountRow({
  detail,
  view,
  selectable,
  selected,
  onSelect,
  onReconnect,
  onDisconnect,
  onRemove,
  onRename,
}: {
  detail: ConnectionDetail;
  view: TeamView;
  selectable: boolean;
  selected: boolean;
  onSelect: () => void;
} & Pick<
  AccountHandlers,
  'onReconnect' | 'onDisconnect' | 'onRemove' | 'onRename'
>) {
  const { t } = useTranslation();
  const broken = connectionNeedsSignIn(detail);
  // Reconnect, rename, disconnect and remove are the account's managers'
  // (a team's Admins); anyone else only reads the row.
  const canManage = view.can(detail, 'manage');
  const title = accountLine(t, detail);
  const connectedBy = connectedByText(t, detail, view.me);
  const menu: MenuOption[] = [
    {
      icon: Pencil,
      label: t('settings.connectors.detail.rename'),
      onClick: () => onRename(detail),
    },
  ];
  // Disconnect only forgets the sign-in (Reconnect undoes it), so it is an
  // ordinary item; Remove deletes, after a rule.
  if (detail.status !== 'disconnected') {
    menu.push({
      icon: Unplug,
      label: t('settings.connectors.detail.disconnect'),
      onClick: () => onDisconnect(detail),
    });
  }
  menu.push({
    icon: Trash2,
    label: t('settings.connectors.detail.remove'),
    onClick: () => onRemove(detail),
    variant: 'destructive',
  });

  return (
    <ListRow
      interactive={selectable}
      selected={selectable && selected}
      asChild={selectable}
      title={
        selectable ? (
          <button
            type="button"
            data-account-select=""
            aria-current={selected ? 'true' : undefined}
            className="block max-w-full cursor-pointer truncate text-left outline-none after:absolute after:inset-0"
            onClick={onSelect}
          >
            {title}
          </button>
        ) : (
          title
        )
      }
      description={
        [detail.account_name ? accountIdentity(t, detail) : '', connectedBy]
          .filter(Boolean)
          .join(' · ') ||
        (!broken && detail.last_error ? (
          <span title={detail.last_error}>{detail.last_error}</span>
        ) : undefined)
      }
      trailing={
        <div className="relative z-10 flex shrink-0 items-center gap-2">
          <StatusBadge detail={detail} />
          {canManage && !broken && detail.status !== 'connected' && (
            <Button
              type="button"
              size="sm"
              shape="pill"
              variant="outline"
              onClick={() => onReconnect(detail)}
            >
              <RefreshCw />
              {t('settings.connectors.status.reconnect')}
            </Button>
          )}
          {canManage && (
            <ActionMenu
              triggerLabel={t('settings.connectors.detail.accountMenu')}
              options={menu}
            />
          )}
        </div>
      }
    >
      {/* The row's box: it holds the stretched button, so it draws that
          button's focus ring (DESIGN "A clickable card that holds a link"). */}
      {selectable ? (
        <div className="has-[[data-account-select]:focus-visible]:ring-ring/50 relative has-[[data-account-select]:focus-visible]:ring-3 has-[[data-account-select]:focus-visible]:ring-inset" />
      ) : undefined}
    </ListRow>
  );
}

/** As on the source card, include a schedule only when it has one. */
function lastSyncText(t: TFunction, source: ConnectionSource) {
  if (!source.last_sync) return;
  const when =
    formatRelative(source.last_sync) ?? formatDateTime(source.last_sync);
  return source.sync_frequency && source.sync_frequency !== 'never'
    ? t('settings.sources.website.synced', {
        frequency: t(
          `settings.sources.syncFrequency.${source.sync_frequency}`,
          {
            defaultValue: source.sync_frequency,
          },
        ),
        when,
        interpolation: { escapeValue: false },
      })
    : t('settings.connectors.detail.lastSync', {
        when,
        interpolation: { escapeValue: false },
      });
}

/** Status below the source name leaves the whole row width for the name. */
function SyncDescription({
  status,
  text,
}: {
  status: ReactNode;
  text?: string;
}) {
  if (!status && !text) return null;
  return (
    <span className="flex flex-wrap items-center gap-1">
      {status}
      {text && (
        <span className="truncate" title={text}>
          {text}
        </span>
      )}
    </span>
  );
}

/** The shown account's knowledge and tools, under the service's account list. */
function AccountContent({
  connector,
  detail,
  view,
  indexing,
  failedFirst,
  onSyncMore,
  onRefreshTools,
  onToggleTool,
  onSyncNow,
  onAddTools,
  onSwitchWrites,
  onOpenSource: openSource,
}: {
  connector: ConnectorDefinition;
  detail: ConnectionDetail;
  view: TeamView;
  /** This account's syncs that are still on their first ingest. */
  indexing: StartedSync[];
  /** This account's syncs whose first ingest failed, until dismissed. */
  failedFirst: StartedSync[];
} & Omit<
  AccountHandlers,
  'onReconnect' | 'onDisconnect' | 'onRemove' | 'onRename'
>) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const [refreshing, setRefreshing] = useState(false);
  // Sources whose Sync now the server hasn't answered yet: one start each.
  const [syncingIds, setSyncingIds] = useState<string[]>([]);
  const [addingTools, setAddingTools] = useState(false);
  const [addToolsError, setAddToolsError] = useState<string | null>(null);
  // On a team's account: Admins manage it, Editors sync its sources, and
  // only whoever connected it browses it to choose what to sync.
  const canManage = view.can(detail, 'manage');
  const canSyncNow = view.can(detail, 'sync');
  const connected = detail.status === 'connected';
  const canPick = connected && view.can(detail, 'pick');
  const canAddTools =
    canManage &&
    recreatesTools(connector) &&
    detail.tools.length === 0 &&
    connected;
  const canSync = connector.setup.sync !== 'off' && !!connector.sync_ingestor;
  // An Admin who didn't connect it learns who can choose what it syncs.
  const ownerName = detail.connected_by?.label || detail.connected_by?.user_id;
  const pickerOwner =
    canManage &&
    !canPick &&
    connected &&
    ownerName &&
    detail.connected_by?.user_id !== view.me
      ? t('settings.connectors.team.pickerOwnerOnly', {
          name: ownerName,
          interpolation: { escapeValue: false },
        })
      : undefined;
  const hasSources =
    detail.sources.length + indexing.length + failedFirst.length > 0;
  const isMcp = detail.tools.some((tool) => tool.name === 'mcp_tool');

  const syncNow = async (source: ConnectionSource) => {
    if (syncingIds.includes(source.id)) return;
    setSyncingIds((ids) => [...ids, source.id]);
    try {
      await onSyncNow(source);
    } finally {
      setSyncingIds((ids) => ids.filter((id) => id !== source.id));
    }
  };

  /**
   * A source row's ⋯: Sync now (only while the account works, the source
   * isn't paused for it and isn't a wiki, which is edited in place and
   * never syncs), then Open in Knowledge. Further source actions join this
   * list.
   */
  const sourceOptions = (source: ConnectionSource): MenuOption[] => [
    ...(canSyncNow &&
    connected &&
    source.sync_state !== 'paused_reconnect' &&
    source.kind !== 'wiki'
      ? [
          {
            icon: RotateCw,
            label: t('settings.connectors.detail.syncNow'),
            onClick: () => void syncNow(source),
            disabled: syncingIds.includes(source.id),
          },
        ]
      : []),
    {
      icon: BookOpen,
      label: t('settings.connectors.openInKnowledge'),
      onClick: () => openSource(source),
    },
  ];
  // Hidden once an admin forbids changes; its tool then only reads anyway.
  const canSwitchWrites =
    canManage &&
    !!connector.writes_allowed &&
    detail.writes !== null &&
    detail.writes !== undefined;

  return (
    <>
      {canSync && (
        <section className="flex flex-col gap-2">
          <SectionHeader
            as="h4"
            size="xs"
            title={t('settings.connectors.detail.sources')}
            description={hasSources ? pickerOwner : undefined}
            actions={
              canPick && hasSources ? (
                <Button
                  type="button"
                  variant="link"
                  size="sm"
                  className="-mr-2.5"
                  onClick={() => onSyncMore(detail)}
                >
                  <Plus />
                  {t('settings.connectors.detail.syncMore')}
                </Button>
              ) : undefined
            }
          />
          {!hasSources ? (
            <EmptyState
              size="sm"
              illustration="none"
              title={t('settings.connectors.detail.noSources')}
              description={
                canPick
                  ? t('settings.connectors.detail.noSourcesHint', {
                      name: connectorName(t, connector),
                      interpolation: { escapeValue: false },
                    })
                  : pickerOwner
              }
              action={
                canPick ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    shape="pill"
                    onClick={() => onSyncMore(detail)}
                  >
                    {t('settings.connectors.syncContent')}
                  </Button>
                ) : undefined
              }
            />
          ) : (
            <Card variant="subtle" padding="none" className="overflow-hidden">
              <ListRows>
                {[
                  ...indexing.map((sync) => ({ sync, failed: false })),
                  ...failedFirst.map((sync) => ({ sync, failed: true })),
                ].map(({ sync, failed }) => (
                  <ListRow
                    key={sync.id}
                    title={sync.name}
                    description={
                      <SyncDescription
                        status={
                          <StatusTag
                            level={failed ? 'danger' : 'progress'}
                            label={
                              failed
                                ? t('settings.sources.ingestFailed')
                                : t('settings.connectors.detail.indexing')
                            }
                          />
                        }
                        text={t('settings.connectors.detail.firstSyncStarted', {
                          time: formatRelative(sync.startedAt) ?? '',
                          interpolation: { escapeValue: false },
                        })}
                      />
                    }
                    trailing={
                      failed && (
                        <IconButton
                          variant="ghost-on-accent"
                          size="icon-xs"
                          icon={X}
                          label={t(
                            'settings.connectors.detail.dismissFailedSync',
                            {
                              name: sync.name,
                              interpolation: { escapeValue: false },
                            },
                          )}
                          onClick={() => dispatch(syncForgotten([sync.id]))}
                        />
                      )
                    }
                  />
                ))}
                {detail.sources.map((source) => (
                  <ListRow
                    key={source.id}
                    interactive
                    asChild
                    title={
                      // A stretched button opens the source; the ⋯ sits
                      // above it, so neither control is inside the other.
                      <button
                        type="button"
                        data-source-open=""
                        title={source.name}
                        className="block max-w-full cursor-pointer truncate text-left outline-none after:absolute after:inset-0"
                        onClick={() => openSource(source)}
                      >
                        {source.name}
                      </button>
                    }
                    description={
                      <SyncDescription
                        status={
                          source.sync_state === 'paused_reconnect' && (
                            <StatusTag
                              level="warning"
                              label={t('settings.connectors.detail.paused')}
                            />
                          )
                        }
                        text={lastSyncText(t, source)}
                      />
                    }
                    trailing={
                      <div className="relative z-10 flex shrink-0 items-center gap-2">
                        {syncingIds.includes(source.id) && (
                          <Spinner
                            size="xs"
                            label={t('settings.connectors.detail.syncStarting')}
                          />
                        )}
                        <ActionMenu
                          triggerLabel={t(
                            'settings.connectors.detail.sourceMenu',
                          )}
                          options={sourceOptions(source)}
                        />
                      </div>
                    }
                  >
                    {/* The row's box holds the stretched button, so it draws
                        that button's focus ring (as an account row does). */}
                    <div className="has-[[data-source-open]:focus-visible]:ring-ring/50 relative has-[[data-source-open]:focus-visible]:ring-3 has-[[data-source-open]:focus-visible]:ring-inset" />
                  </ListRow>
                ))}
              </ListRows>
            </Card>
          )}
        </section>
      )}
      {canAddTools && (
        <section className="flex flex-col gap-2">
          <SectionHeader
            as="h4"
            size="xs"
            title={t('settings.connectors.detail.tools')}
            actions={
              <Button
                type="button"
                variant="link"
                size="sm"
                className="-mr-2.5"
                loading={addingTools}
                onClick={() => {
                  setAddingTools(true);
                  setAddToolsError(null);
                  onAddTools(detail)
                    .then(setAddToolsError)
                    .finally(() => setAddingTools(false));
                }}
              >
                <Plus />
                {t('settings.connectors.detail.addTools')}
              </Button>
            }
          />
          <EmptyState
            size="xs"
            illustration="none"
            title={t('settings.connectors.detail.noTools')}
          />
          {addToolsError && (
            <Alert variant="destructive">
              <AlertDescription>{addToolsError}</AlertDescription>
            </Alert>
          )}
        </section>
      )}
      {detail.tools.length > 0 && (
        <section className="flex flex-col gap-2">
          <SectionHeader
            as="h4"
            size="xs"
            title={t('settings.connectors.detail.tools')}
            description={t('settings.connectors.detail.toolsHint')}
            actions={
              canManage && isMcp && detail.status === 'connected' ? (
                <Button
                  type="button"
                  variant="link"
                  size="sm"
                  className="-mr-2.5"
                  loading={refreshing}
                  onClick={() => {
                    setRefreshing(true);
                    onRefreshTools(detail).finally(() => setRefreshing(false));
                  }}
                >
                  <RotateCw />
                  {t('settings.connectors.detail.refreshTools')}
                </Button>
              ) : undefined
            }
          />
          {detail.tools.map((tool) => (
            <div key={tool.id} className="flex flex-col gap-2">
              <SectionHeader
                as="h5"
                size="xs"
                title={toolTitle(tool, detail)}
                actions={
                  canManage ? (
                    <ToolSwitch tool={tool} onToggle={onToggleTool} />
                  ) : undefined
                }
              />
              {/* Read-only for anyone who can't manage it; the drawer says
                  why at its top. */}
              <ToolPermissions
                connectionId={detail.id}
                tool={tool}
                readOnly={!canManage}
                groupHeadingAs="h6"
                variant="subtle"
              >
                {canSwitchWrites && tool.name === 'mcp_tool' ? (
                  <WritesSwitch detail={detail} onSwitch={onSwitchWrites} />
                ) : null}
              </ToolPermissions>
            </div>
          ))}
        </section>
      )}
    </>
  );
}

/**
 * One service in the drawer (the connector, or a part of it such as Jira &
 * Confluence under Confluence): a header row with "Connect another account",
 * every account as a row, then the shown account's knowledge and tools.
 * Each service is the same section, so a part never reads as a subsection
 * of the parent's account.
 */
function ServiceSection({
  service,
  heading,
  description,
  accounts,
  picked,
  onPick,
  onConnect,
  canConnect,
  view,
  indexing,
  failedFirst,
  ...handlers
}: {
  service: ConnectorDefinition;
  heading: string;
  /** False for a team's members other than Admins: no connect buttons. */
  canConnect: boolean;
  view: TeamView;
  /** Syncs still on their first ingest, any account's. */
  indexing: StartedSync[];
  /** Syncs whose first ingest failed, any account's. */
  failedFirst: StartedSync[];
  /** A part's own description; the parent's is in the panel header. */
  description?: string;
  accounts: ConnectionDetail[];
  picked: string | undefined;
  onPick: (id: string) => void;
  onConnect: () => void;
} & AccountHandlers) {
  const { t } = useTranslation();
  const problem = useProblem();
  const shown = shownAccount(accounts, picked);
  const selectable = accounts.length > 1;
  // In a team, every connect here is for the team, and says so.
  const forTeam = view !== PERSONAL_VIEW;

  return (
    <section className="flex flex-col gap-6">
      <div className="flex flex-col gap-3">
        <div className="flex flex-col gap-1">
          <SectionHeader
            as="h3"
            size="xs"
            title={heading}
            actions={
              canConnect && service.available && accounts.length > 0 ? (
                <Button
                  type="button"
                  variant="link"
                  size="sm"
                  className="-mr-2.5"
                  onClick={onConnect}
                >
                  <Plus />
                  {forTeam
                    ? t('settings.connectors.team.connectForTeam')
                    : t('settings.connectors.detail.connectAnother')}
                </Button>
              ) : undefined
            }
          />
          {description && (
            <p className="text-muted-foreground text-sm">{description}</p>
          )}
        </div>
        {accounts.length === 0 ? (
          service.needs_setup ? (
            <ConnectorSetupNotice connector={service} />
          ) : (
            <EmptyState
              size="xs"
              illustration="none"
              title={t('settings.connectors.detail.noAccounts')}
              action={
                canConnect && service.available ? (
                  <Button type="button" shape="pill" onClick={onConnect}>
                    {forTeam
                      ? t('settings.connectors.team.connectForTeam')
                      : t('settings.connectors.status.connect')}
                  </Button>
                ) : undefined
              }
            />
          )
        ) : (
          <Card variant="subtle" padding="none" className="overflow-hidden">
            <ListRows>
              {accounts.map((account) => (
                <AccountRow
                  key={account.id}
                  detail={account}
                  view={view}
                  selectable={selectable}
                  selected={account.id === shown?.id}
                  onSelect={() => onPick(account.id)}
                  onReconnect={handlers.onReconnect}
                  onDisconnect={handlers.onDisconnect}
                  onRemove={handlers.onRemove}
                  onRename={handlers.onRename}
                />
              ))}
            </ListRows>
          </Card>
        )}
        {/* An expired or failing sign-in gets its own box under the list,
            with room to say what happened at any width. */}
        {/* A team's paused account: why, and what can be done about it. */}
        {shown && isConnectionPaused(shown) && (
          <Alert variant="warning">
            <AlertDescription>
              <p>
                {connectionPauseText(t, shown, view)}{' '}
                {view.can(shown, 'manage') ? (
                  <>
                    {t('settings.connectors.team.pausedHintAdmin')}{' '}
                    <AlertAction onClick={() => handlers.onReconnect(shown)}>
                      {t('settings.connectors.status.reconnect')}
                    </AlertAction>
                  </>
                ) : (
                  t('settings.connectors.team.pausedHintMember')
                )}
              </p>
            </AlertDescription>
          </Alert>
        )}
        {shown && connectionNeedsSignIn(shown) && (
          <Alert variant="warning">
            {/* The provider's own message stays on hover, for debugging.
                Reconnect fixes it: a link at the end of the text. */}
            <AlertDescription title={shown.last_error ?? undefined}>
              <p>
                {problem(shown)}{' '}
                {view.can(shown, 'manage') && (
                  <AlertAction onClick={() => handlers.onReconnect(shown)}>
                    {t('settings.connectors.status.reconnect')}
                  </AlertAction>
                )}
              </p>
            </AlertDescription>
          </Alert>
        )}
      </div>
      {shown && (
        <AccountContent
          key={shown.id}
          connector={service}
          detail={shown}
          view={view}
          indexing={indexing.filter((sync) => sync.connectionId === shown.id)}
          failedFirst={failedFirst.filter(
            (sync) => sync.connectionId === shown.id,
          )}
          onSyncMore={handlers.onSyncMore}
          onRefreshTools={handlers.onRefreshTools}
          onToggleTool={handlers.onToggleTool}
          onSyncNow={handlers.onSyncNow}
          onAddTools={handlers.onAddTools}
          onSwitchWrites={handlers.onSwitchWrites}
          onOpenSource={handlers.onOpenSource}
        />
      )}
    </section>
  );
}

/**
 * Everything about one connector: its accounts, the sources each syncs and
 * the tools each provides, with their permissions. Opens from a Connectors
 * page card; `/settings/connectors?connector=<key>&connection=<id>` opens it
 * on one account.
 */
export default function ConnectionDrawer({
  connector,
  parts = [],
  owner,
  initialConnectionId,
  onClose,
  onConnect,
  onNavigate,
  onToolsCreated,
}: {
  connector: ConnectorDefinition | null;
  /** The same service offered another way, shown here (Jira & Confluence). */
  parts?: ConnectorDefinition[];
  /** `team`: the current team's accounts; the reader's own otherwise. */
  owner?: 'team';
  /** The account to show first, e.g. the one behind the tool it opened from. */
  initialConnectionId?: string;
  onClose: () => void;
  onConnect: (connector: ConnectorDefinition, options?: LaunchOptions) => void;
  /**
   * Leaves for a page (a source in Knowledge); an opener with unsaved work
   * asks first. The router's navigate otherwise.
   */
  onNavigate?: (to: string) => void;
  /** The tools an account's Add tools created, for an opener that puts them on. */
  onToolsCreated?: (toolIds: string[]) => void;
}) {
  const { t, i18n } = useTranslation();
  const routerNavigate = useNavigate();
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const team = owner === 'team';
  const teamEntry = useSelector(selectCurrentTeamConnectors);
  const teamName = useSelector(
    (state: {
      workspace?: {
        current: string;
        workspaces?: { id: string; name?: string | null }[];
      };
    }) =>
      state.workspace?.workspaces?.find(
        (row) => row.id === state.workspace?.current,
      )?.name ?? undefined,
  );
  const ownConnections = useSelector(selectConnections);
  const ownLoaded = useSelector(selectConnectorsLoaded);
  const ownFailed = useSelector(selectConnectorsFailed);
  const connections = team ? (teamEntry?.connections ?? []) : ownConnections;
  const listLoaded = team ? !!teamEntry?.loaded : ownLoaded;
  const listFailed = team ? !!teamEntry?.failed : ownFailed;
  // A team's account the server sent without its access fields allows
  // nothing: `owner` is filled in so the check fails closed.
  const view: TeamView = team
    ? {
        me: readerIdFromToken(token),
        teamName,
        language: i18n?.language,
        can: (detail, action) =>
          connectionCan({ ...detail, owner: detail.owner ?? 'team' }, action),
      }
    : PERSONAL_VIEW;
  // Connecting for the team and managing its accounts is an Admin's.
  const role = useSelector(selectWorkspaceRoleOrNull);
  const canConnect = !team || roleAtLeast(role, 'admin');
  // The details belong to the connector they were loaded for, so opening
  // another one never shows the last one's accounts (or none) meanwhile.
  // `reload` is the `reloadKey` the read started under.
  const [loaded, setLoaded] = useState<{
    key: string;
    details: ConnectionDetail[];
    reload: number;
  } | null>(null);
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [toDisconnect, setToDisconnect] = useState<ConnectionDetail | null>(
    null,
  );
  const [toRemove, setToRemove] = useState<ConnectionDetail | null>(null);
  const [toRename, setToRename] = useState<ConnectionDetail | null>(null);
  // The account shown per service (the connector and each of its parts).
  const [picked, setPicked] = useState<Record<string, string>>({});
  useEffect(() => {
    setPicked({});
  }, [connector?.key, initialConnectionId]);
  const pickedIn = (key: string, accounts: ConnectionDetail[]) =>
    picked[key] ??
    (accounts.some((account) => account.id === initialConnectionId)
      ? initialConnectionId
      : undefined);

  const keys = [connector?.key, ...parts.map((part) => part.key)];
  const accountIds = connections
    .filter((connection) => keys.includes(connection.connector_key))
    .map((connection) => `${connection.id}:${connection.status}`)
    .join(',');

  useEffect(() => {
    // Until the connections list is in, "no account" would be a guess.
    if (!connector || !listLoaded) return;
    const key = connector.key;
    const ids = accountIds
      ? accountIds.split(',').map((entry) => entry.split(':')[0])
      : [];
    let cancelled = false;
    setFailedKey(null);
    Promise.all(ids.map((id) => connectorsService.getConnection(id, token)))
      .then((responses) => {
        if (cancelled) return;
        if (responses.some((response) => !response?.success)) {
          setFailedKey(key);
          return;
        }
        setLoaded({
          key,
          details: responses.map((response) => response.connection),
          reload: reloadKey,
        });
      })
      .catch(() => !cancelled && setFailedKey(key));
    return () => {
      cancelled = true;
    };
  }, [connector, listLoaded, accountIds, token, reloadKey]);

  const refresh = useCallback(() => {
    dispatch(reloadConnectors({ token }));
    setReloadKey((key) => key + 1);
  }, [dispatch, token]);

  // A sync started this session shows as indexing until the server lists
  // it, which it does once the first ingest finishes: reload then. Only the
  // syncs of the accounts shown count: closed, or open on another connector,
  // the drawer leaves a sync to the drawer that shows its account.
  const startedSyncs = useSelector(selectStartedSyncs);
  const events = useSelector(selectEvents);
  // Bumped when the oldest shown sync reaches its give-up age.
  const [now, setNow] = useState(() => Date.now());
  const shownDetails =
    connector && loaded?.key === connector.key ? loaded.details : NO_DETAILS;
  const ownSyncs = startedSyncs.filter((sync) =>
    shownDetails.some((detail) => detail.id === sync.connectionId),
  );
  const listed = listedSourceIds(shownDetails);
  const { unlisted, listedFinished } = partitionStartedSyncs(
    ownSyncs,
    (id) => listed.has(id),
    events,
  );
  // Indexing until a terminal event or the give-up (STARTED_SYNC_GIVE_UP_MS),
  // so a source deleted after its sync, or an event this tab missed, never
  // shows as indexing for the rest of the session. A failed one stays until
  // dismissed.
  const indexing = unlisted.filter((sync) =>
    isStillIndexing(sync, events, now),
  );
  const failedFirst = unlisted.filter((sync) => sync.state === 'failed');
  const finishedKey = syncIdsKey(unlisted, 'completed');
  // Each finished sync's reload, by the `reloadKey` it starts under.
  const reloadFor = useRef(new Map<string, number>());
  useEffect(() => {
    if (!finishedKey) return;
    for (const id of finishedKey.split(','))
      if (!reloadFor.current.has(id)) reloadFor.current.set(id, reloadKey + 1);
    refresh();
    // reloadKey is read, not watched: the reload it starts changes it.
  }, [finishedKey, refresh]);
  // Once its reload is in, a finished sync is the source's own row, or one
  // the caller can't list: forget it either way, so no later drawer reloads
  // for it again.
  useEffect(() => {
    if (!loaded) return;
    const done = Array.from(reloadFor.current)
      .filter(([, reload]) => loaded.reload >= reload)
      .map(([id]) => id);
    if (done.length === 0) return;
    done.forEach((id) => reloadFor.current.delete(id));
    dispatch(syncForgotten(done));
  }, [loaded, dispatch]);
  // A finished sync already listed (a source synced again): forget it.
  const forgetKey = listedFinished.join(',');
  useEffect(() => {
    if (forgetKey) dispatch(syncForgotten(forgetKey.split(',')));
  }, [forgetKey, dispatch]);
  // The give-up is a moment, so a sync started after the drawer mounted
  // still gives up on time.
  const nextGiveUp = Math.min(
    ...indexing.map(
      (sync) => Date.parse(sync.startedAt) + STARTED_SYNC_GIVE_UP_MS,
    ),
  );
  useEffect(() => {
    if (!Number.isFinite(nextGiveUp)) return;
    const timer = setTimeout(
      () => setNow(Date.now()),
      Math.max(0, nextGiveUp - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [nextGiveUp]);

  const serviceOf = (detail: ConnectionDetail) =>
    parts.find((part) => part.key === detail.connector_key) ?? connector;

  const reconnect = (detail: ConnectionDetail) => {
    if (!connector) return;
    // A part's account (Jira & Confluence under Confluence) reconnects
    // through its own connector.
    const target = serviceOf(detail) ?? connector;
    const mcpTool = detail.tools.find((tool) => tool.name === 'mcp_tool');
    onConnect(target, {
      mode: 'reconnect',
      connectionId: detail.id,
      mcpServer:
        mcpTool && detail.server_url
          ? {
              id: mcpTool.id,
              displayName: mcpTool.display_name,
              server_url: detail.server_url,
              auth_type: detail.auth_kind === 'mcp_oauth' ? 'oauth' : 'none',
            }
          : undefined,
    });
  };

  const toggleTool = async (toolId: string, on: boolean) => {
    try {
      const response = await userService.updateToolStatus(
        { id: toolId, status: on },
        token,
      );
      if (!response.ok) throw new Error('toggle failed');
      return true;
    } catch {
      dispatch(
        showActionToast({
          variant: 'destructive',
          message: t('settings.connectors.detail.toolSwitchFailed'),
        }),
      );
      return false;
    }
  };

  const syncNow = async (source: ConnectionSource) => {
    try {
      const { accepted, status, data } = await requestSync(
        source.id,
        source.type,
        token,
      );
      if (!accepted) {
        // The server says why it refused (a wiki, a paused account).
        dispatch(
          showActionToast({
            variant: 'destructive',
            message: syncRefusal(t, data, { status }),
          }),
        );
        return;
      }
      dispatch(
        showActionToast({
          variant: 'success',
          message: t('settings.sources.syncStarted', {
            name: source.name,
            interpolation: { escapeValue: false },
          }),
        }),
      );
    } catch {
      dispatch(
        showActionToast({
          variant: 'destructive',
          message: t('settings.connectors.detail.syncFailed'),
        }),
      );
    }
  };

  const serviceName = (detail: ConnectionDetail) => {
    const service = serviceOf(detail);
    return service ? connectorName(t, service) : detail.name;
  };

  const addTools = async (detail: ConnectionDetail) => {
    const data = await connectorsService
      .setup(detail.id, { create_tools: true }, token)
      .catch(() => null);
    // Reloaded either way: a rejected sign-in flags the account to reconnect.
    refresh();
    if (data?.success) {
      onToolsCreated?.(
        ((data.tools ?? []) as { id?: string }[])
          .map((tool) => tool.id)
          .filter((id): id is string => typeof id === 'string'),
      );
      return null;
    }
    return data?.code === 'tools_unavailable'
      ? t('settings.connectors.detail.toolsUnavailable', {
          name: serviceName(detail),
          interpolation: { escapeValue: false },
        })
      : t('settings.connectors.detail.addToolsFailed');
  };

  const switchWrites = async (detail: ConnectionDetail, allow: boolean) => {
    const data = await connectorsService
      .setWrites(detail.id, allow, token)
      .catch(() => null);
    if (!data?.success) {
      dispatch(
        showActionToast({
          variant: 'destructive',
          message:
            data?.code === 'writes_forbidden'
              ? t('settings.connectors.github.writesForbidden')
              : data?.code === 'tools_unavailable'
                ? t('settings.connectors.wizard.toolsUnavailable', {
                    name: serviceName(detail),
                    interpolation: { escapeValue: false },
                  })
                : t('settings.connectors.github.writesFailed'),
        }),
      );
    }
    refresh();
  };

  const refreshTools = async (detail: ConnectionDetail) => {
    const data = await connectorsService.refreshTools(detail.id, token);
    dispatch(
      showActionToast(
        data?.success
          ? {
              variant: 'success',
              message: t('settings.connectors.detail.refreshed', {
                added: formatCount(data.added?.length ?? 0),
                removed: formatCount(data.removed?.length ?? 0),
              }),
            }
          : {
              variant: 'destructive',
              message: t('settings.connectors.detail.refreshFailed'),
            },
      ),
    );
    refresh();
  };

  if (!connector) return null;
  const name = connectorName(t, connector);
  const ready = loaded?.key === connector.key;
  const failed = failedKey === connector.key || (!listLoaded && listFailed);
  const details = ready ? loaded.details : [];
  // What the service does, all its parts included, once in the header.
  const capabilities = Array.from(
    new Set<Capability>(
      [connector, ...parts].flatMap((service) => service.capabilities),
    ),
  );

  const handlers: AccountHandlers = {
    onReconnect: reconnect,
    onDisconnect: setToDisconnect,
    onRemove: setToRemove,
    onRename: setToRename,
    onSyncMore: (detail) => {
      const service = serviceOf(detail);
      if (service)
        onConnect(service, { mode: 'sync', connectionId: detail.id });
    },
    onRefreshTools: refreshTools,
    onToggleTool: toggleTool,
    onSyncNow: syncNow,
    onAddTools: addTools,
    onSwitchWrites: switchWrites,
    onOpenSource: (source) =>
      (onNavigate ?? routerNavigate)(knowledgeLink({ sourceId: source.id })),
  };

  const sections = [connector, ...parts]
    .map((service) => ({
      service,
      accounts: details.filter(
        (detail) => detail.connector_key === service.key,
      ),
    }))
    // A service that still needs admin setup and has no account says so in
    // its setup notice; an empty "Accounts" under it would be a dead end.
    .filter(
      ({ service, accounts }) =>
        !(service === connector && service.needs_setup && !accounts.length),
    )
    .map(({ service, accounts }) => (
      <ServiceSection
        key={service.key}
        service={service}
        // With parts, each service is headed by its own name.
        heading={
          parts.length > 0
            ? connectorName(t, service)
            : t('settings.connectors.detail.accounts')
        }
        description={
          service === connector ? undefined : connectorDescription(t, service)
        }
        accounts={accounts}
        picked={pickedIn(service.key, accounts)}
        onPick={(id) => setPicked((state) => ({ ...state, [service.key]: id }))}
        onConnect={() => onConnect(service)}
        canConnect={canConnect}
        view={view}
        indexing={indexing}
        failedFirst={failedFirst}
        {...handlers}
      />
    ));

  return (
    <>
      <SidePanel open onOpenChange={(open) => !open && onClose()}>
        <PanelHeader
          title={name}
          description={connectorDescription(t, connector)}
          leading={
            <Avatar size="xl" shape="square" variant="icon">
              <ConnectorIcon icon={connector.icon} className="size-7" />
            </Avatar>
          }
        >
          {capabilities.length > 0 && (
            <CapabilityBadges capabilities={capabilities} />
          )}
        </PanelHeader>
        <PanelBody>
          {connector.publisher === 'custom' && (
            <Alert variant="warning" role="note">
              <AlertDescription>
                {t('settings.connectors.unverified')}
              </AlertDescription>
            </Alert>
          )}

          {connector.needs_setup && (
            <ConnectorSetupNotice connector={connector} />
          )}

          {/* Why a team member sees no way to change anything here. */}
          {!canConnect && (
            <Alert variant="info" role="note">
              <AlertDescription>
                {t('settings.connectors.team.adminOnly')}
              </AlertDescription>
            </Alert>
          )}

          {failed ? (
            <EmptyState
              tone="destructive"
              size="sm"
              illustration="none"
              title={t('settings.connectors.detail.failed')}
              onRetry={refresh}
            />
          ) : !ready ? (
            <LoadingState fill="block" />
          ) : (
            sections.flatMap((section, index) =>
              index === 0
                ? [section]
                : [<Separator key={`rule-${section.key}`} />, section],
            )
          )}
        </PanelBody>
      </SidePanel>
      {toDisconnect && (
        <DisconnectConnectionModal
          detail={toDisconnect}
          name={confirmName(toDisconnect, serviceName(toDisconnect))}
          onClose={() => setToDisconnect(null)}
          onDisconnected={() => {
            setToDisconnect(null);
            refresh();
          }}
        />
      )}
      {toRename && (
        <RenameAccountModal
          detail={toRename}
          onClose={() => setToRename(null)}
          onRenamed={() => {
            setToRename(null);
            refresh();
          }}
        />
      )}
      {toRemove && (
        <RemoveConnectionModal
          detail={toRemove}
          name={confirmName(toRemove, serviceName(toRemove))}
          onClose={() => setToRemove(null)}
          onRemoved={(sources) => {
            // Its deleted sources' syncs no longer show as indexing.
            if (sources === 'delete')
              dispatch(
                syncForgotten(
                  startedSyncs
                    .filter((sync) => sync.connectionId === toRemove.id)
                    .map((sync) => sync.id),
                ),
              );
            setToRemove(null);
            refresh();
          }}
        />
      )}
    </>
  );
}
