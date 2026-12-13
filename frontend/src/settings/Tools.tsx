import {
  Eye,
  Folder as FolderIcon,
  FolderInput,
  FolderOpen,
  Pencil,
  Plug,
  RefreshCw,
  Trash2,
  UserRound,
  Users,
} from 'lucide-react';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useLocation, useNavigate } from 'react-router-dom';

import userService from '../api/services/userService';
import FilterSelect from '../components/FilterSelect';
import PageToolbar from '../components/PageToolbar';
import { Pagination, pageRangeParams } from '../components/ui/pagination';
import { SHORT_LIST_PAGE_SIZE, useClientPage } from '../hooks/usePageState';
import SearchInput from '../components/SearchInput';
import RoleMeta, { showsRole } from '../components/RoleMeta';
import { folderCountLine } from '../components/folders/folderCopy';
import FolderCrumbRow from '../components/folders/FolderCrumbRow';
import { canMoveToFolder } from '../components/folders/folderFiling';
import { canCreateIn } from '../components/folders/folderTree';
import MoveToFolderModal from '../components/folders/MoveToFolderModal';
import NewFolderButton from '../components/folders/NewFolderButton';
import { useFolderActions } from '../components/folders/useFolderActions';
import { MetaItem, MetaLine } from '../components/ui/meta-line';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '../components/ui/tooltip';
import SkeletonLoader from '../components/SkeletonLoader';
import ToolIcon from '../components/ToolIcon';
import { StatusTag } from '../components/ui/status-mark';
import { Button } from '../components/ui/button';
import { ActionMenu, type MenuOption } from '../components/ui/dropdown-menu';
import { SectionHeader } from '../components/ui/section-header';
import { Switch } from '../components/ui/switch';
import { EmptyState } from '../components/ui/empty-state';
import { LoadingState } from '../components/ui/loading-state';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import ConnectorIcon from '../connectors/ConnectorIcon';
import ConnectorTile from '../connectors/ConnectorTile';
import {
  connectionNeedsSignIn,
  reloadConnectors,
  selectConnectorCatalog,
  selectConnectorsEnabled,
  selectWorkspaceConnections,
} from '../connectors/connectorsSlice';
import { accountLine, connectorDescription } from '../connectors/i18n';
import { useSignInAgain } from '../connectors/SignInAgainNotice';
import {
  connectedByText,
  connectionCan,
  connectionPauseText,
  isConnectionPaused,
  isTeamConnection,
} from '../connectors/teamConnections';
import { toolServiceOf } from '../connectors/toolService';
import { shownFilters, useUrlFilter } from '../hooks/useUrlFilter';
import useAvailableTools from '../modals/useAvailableTools';
import { toolListInvalidated } from '../modals/useCreateTool';
import AddToolModal from '../modals/AddToolModal';
import ConfirmationModal from '../modals/ConfirmationModal';
import MCPServerModal from '../modals/MCPServerModal';
import { ActiveState } from '../models/misc';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import ShareToTeamModal, {
  type ShareCredentials,
} from '../teams/ShareToTeamModal';
import {
  can,
  canOpenShare,
  isOwner,
  roleOf,
  type AccessFields,
} from '../utils/accessUtils';
import { readerIdFromToken } from '../utils/personLabel';
import { agentUseCount } from '../utils/resourceUsage';
import {
  canAddToolToOwn,
  isChatToolVisible,
  isSharedOAuthMcp,
  toolInChat,
} from '../utils/toolUtils';
import CreatorMeta, { showsCreator } from '../workspace/CreatorMeta';
import SharedFromMeta, { showsSharedFrom } from '../workspace/SharedFromMeta';
import { useMoveToWorkspace } from '../workspace/move/useMoveToWorkspace';
import { requestWorkspace } from '../workspace/requestWorkspace';
import { workspaceListenerMiddleware } from '../workspace/workspaceListener';
import {
  roleAtLeast,
  selectCurrentWorkspace,
  selectWorkspaceRoleOrNull,
} from '../workspace/workspaceSlice';
import {
  type FiledItem,
  filedAt,
  folderLabelOf,
  itemsWithin,
  listedFolders,
} from './folderListing';
import FolderSection from './FolderSection';
import RemoteDeviceConfig from './RemoteDeviceConfig';
import RevokeDeviceModal from './RevokeDeviceModal';
import ToolConfig from './ToolConfig';
import { toolGroupTitle } from './toolGroupTitle';
import {
  groupTools,
  TOOL_KINDS,
  toolKindLabel,
  toolKindOf,
  type ToolKindFilter,
} from './toolGroups';
import { APIToolType, UserToolType } from './types';
import UsedByAgents, { usedBySentence } from './UsedByAgents';
import { useFolderPage } from './useFolderPage';
import { selectCanCreateHere, selectInTeam } from './workspaceAccess';

/** A tool as the list carries it: its workspace fields and its filing. */
type ListedTool = UserToolType & AccessFields & FiledItem;

const pairedDeviceId = (tool: UserToolType | null): string | undefined =>
  tool?.name === 'remote_device' ? tool.config?.device_id : undefined;

const GRID =
  'grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4';

const USAGE_FILTERS = ['all', 'inUse', 'unused'] as const;
type UsageFilter = (typeof USAGE_FILTERS)[number];

/** A team tool that runs on each person's own account (no connection). */
const isEachPersonTool = (tool: UserToolType): boolean =>
  tool.credential_mode === 'member' && !tool.connection_id;

/** In use: an agent uses it, or it is on in the caller's own chats. */
const isToolInUse = (tool: UserToolType): boolean =>
  agentUseCount(tool.used_by) > 0 || toolInChat(tool);

/**
 * Settings › Tools in the current workspace: the line saying whose they are,
 * the workspace's folders, its tools grouped by kind and, in Personal, the
 * ones shared with the caller. A folder opens in place (`?folder=`) with its
 * crumb row; a search or a filter lists everything in reach, each tool
 * naming its folder. A tool added inside a folder is filed there. Opening a
 * tool shows its editor in place of the list.
 */
export default function Tools() {
  const { t, i18n } = useTranslation();
  const token = useSelector(selectToken);
  const dispatch = useDispatch<AppDispatch>();
  // The workspace's accounts: the team's in a team (its tools run on
  // them), else the caller's own.
  const connectorsEnabled = useSelector(selectConnectorsEnabled);
  const workspaceConnections = useSelector(selectWorkspaceConnections);
  const connectorCatalog = useSelector(selectConnectorCatalog);
  const connections = connectorsEnabled ? workspaceConnections : [];
  const catalog = connectorsEnabled ? connectorCatalog : [];
  const inTeam = useSelector(selectInTeam);
  const canCreate = useSelector(selectCanCreateHere);
  const role = useSelector(selectWorkspaceRoleOrNull);
  const isTeamAdmin = inTeam && roleAtLeast(role, 'admin');
  const teamName = useSelector(
    (state: Parameters<typeof selectCurrentWorkspace>[0]) =>
      state.workspace ? selectCurrentWorkspace(state).name : '',
  );
  const me = readerIdFromToken(token);
  const location = useLocation();
  const navigate = useNavigate();

  const [searchTerm, setSearchTerm] = React.useState('');
  // The address holds the kind and usage filters, so Back and a reload
  // keep them.
  const [kind, setKind] = useUrlFilter(TOOL_KINDS, { name: 'kind' });
  const [usage, setUsage] = useUrlFilter(USAGE_FILTERS, { name: 'usage' });
  const [addToolModalState, setAddToolModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [userTools, setUserTools] = React.useState<ListedTool[]>([]);
  const [selectedTool, setSelectedTool] = React.useState<
    UserToolType | APIToolType | null
  >(null);
  // ToolConfig seeds its form from the tool once; a bump remounts it on the
  // tool as saved (after a reconnect from its ⋯).
  const [toolConfigVersion, setToolConfigVersion] = React.useState(0);
  // A newer list request can take over a reconnect refresh. Leaving the
  // editor cancels it, even if the same tool is opened again.
  const selectedToolId = React.useRef(selectedTool?.id);
  const pendingReopenId = React.useRef<string | undefined>(undefined);
  React.useLayoutEffect(() => {
    selectedToolId.current = selectedTool?.id;
    pendingReopenId.current = undefined;
  }, [selectedTool?.id]);
  const [loading, setLoading] = React.useState(false);
  const listRequest = React.useRef(0);
  // The first load failed: an error with Retry, not the empty state.
  const [loadFailed, setLoadFailed] = React.useState(false);
  const [deleteModalState, setDeleteModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [toolToDelete, setToolToDelete] = React.useState<UserToolType | null>(
    null,
  );
  const [reconnectModalState, setReconnectModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [reconnectTool, setReconnectTool] = React.useState<any>(null);
  const [toolToShare, setToolToShare] = React.useState<UserToolType | null>(
    null,
  );
  const [toolToFile, setToolToFile] = React.useState<ListedTool | null>(null);
  const page = useFolderPage('tool', () => getUserTools());
  const { folderId, folder, tree } = page;
  const inFolder = folderId !== null;
  const folderActions = useFolderActions('tool');
  const moveToWorkspace = useMoveToWorkspace('tool');
  // Opening a folder (or leaving one) starts a fresh search there.
  React.useEffect(() => {
    setSearchTerm('');
  }, [folderId]);
  const [mcpStatuses, setMcpStatuses] = React.useState<{
    [toolId: string]: string;
  }>({});
  // Under a usage filter, a tool whose In my chats switch moved keeps the
  // usage it had before (by id), so its tile doesn't vanish mid-click. It
  // settles on the next search or filter change (`key`) or reload.
  const filterKey = `${kind}\n${usage}\n${searchTerm}`;
  const [heldUsage, setHeldUsage] = React.useState<{
    key: string;
    inUse: Record<string, boolean>;
  }>({ key: '', inUse: {} });
  // A new search or filter drops what was held, so coming back to the
  // first filter doesn't bring it back.
  if (heldUsage.key !== '' && heldUsage.key !== filterKey)
    setHeldUsage({ key: '', inUse: {} });
  const heldInUse = heldUsage.key === filterKey ? heldUsage.inUse : {};

  // A connection-backed tool shares its connection's account or asks each
  // member to connect their own; the share dialog shows that choice. Whose
  // account it is stays the owner's choice: an editor the owner lets share
  // sees it locked, and still confirms before sharing a tool that can act.
  const shareCredentials = (
    tool: UserToolType,
  ): ShareCredentials | undefined => {
    if (!tool.connection_id) return undefined;
    const owner = isOwner(tool);
    const service = toolServiceOf(tool, connections, catalog);
    // The owner's own connection names the account; until it loads there
    // is nothing to show them.
    if (!service || (owner && !service.connection)) return undefined;
    const policy = service.connector?.credential_policy;
    return {
      toolId: tool.id,
      connectorName: service.name,
      account: owner ? (service.connection?.account_label ?? '') : '',
      mode: tool.credential_mode === 'member' ? 'member' : 'owner',
      forcedMode: policy === 'owner' || policy === 'member' ? policy : null,
      hasWrites: (tool.actions ?? []).some(
        (action) => action.access === 'write',
      ),
      readOnly: !owner,
    };
  };

  const handleDeleteTool = (tool: UserToolType) => {
    setToolToDelete(tool);
    setDeleteModalState('ACTIVE');
  };

  const deviceToRevoke = pairedDeviceId(toolToDelete);
  const onToolRemoved = () => {
    getUserTools();
    fetchMcpStatuses();
    // Deleted from its own page: back to the list.
    if (
      selectedTool &&
      'id' in selectedTool &&
      selectedTool.id === toolToDelete?.id
    )
      setSelectedTool(null);
    setDeleteModalState('INACTIVE');
    setToolToDelete(null);
  };

  const confirmDeleteTool = async () => {
    if (!toolToDelete) return;
    const response = await userService.deleteTool(
      { id: toolToDelete.id },
      token,
    );
    if (!response.ok) throw new Error('Failed to delete tool');
    onToolRemoved();
  };

  const handleReconnect = (tool: UserToolType) => {
    const config = tool.config as Record<string, any>;
    const oauthScopes = Array.isArray(config.oauth_scopes)
      ? config.oauth_scopes.join(', ')
      : config.oauth_scopes || '';
    setReconnectTool({
      id: tool.id,
      displayName: tool.customName || tool.displayName,
      server_url: config.server_url || '',
      auth_type: config.auth_type || 'none',
      timeout: config.timeout || 30,
      oauth_scopes: oauthScopes,
      has_encrypted_credentials: !!config.has_encrypted_credentials,
      access: roleOf(tool),
      owner_label: tool.owner_label ?? null,
    });
    setReconnectModalState('ACTIVE');
  };

  // `detail`: the open tool's own ⋯, which leaves out Edit / View.
  const getMenuOptions = (tool: ListedTool, detail = false): MenuOption[] => {
    const canEdit = can(tool, 'edit') || can(tool, 'edit_credentials');
    const options: MenuOption[] = [];
    const connection = connectionOf(tool);
    // The owner's connected tool is managed with its connection: open the
    // Connectors drawer on that account.
    const connectorKey =
      connection?.connector_key ??
      toolServiceOf(tool, connections, catalog)?.connector?.key;
    // A team's account is managed there by its Admins.
    const managesConnection = isTeamConnection(connection)
      ? connectionCan(connection, 'manage')
      : isOwner(tool);
    if (tool.connection_id && managesConnection && connectorKey) {
      const params = new URLSearchParams({
        connector: connectorKey,
        connection: tool.connection_id,
      });
      options.push({
        icon: Plug,
        label: t('settings.tools.manageInConnectors'),
        onClick: () => navigate(`/settings/connectors?${params.toString()}`),
        variant: 'default',
      });
    }
    // The caller's own connection that needs reconnecting (the badge says
    // so) is reconnected from here, in place where it can be; a team's is
    // reconnected on Connectors.
    if (
      connection &&
      !isTeamConnection(connection) &&
      connectionNeedsSignIn(connection)
    )
      options.push({
        icon: RefreshCw,
        label: t('settings.connectors.status.reconnect'),
        onClick: () =>
          reconnect(connection, tool.name === 'mcp_tool' ? tool.id : undefined),
        variant: 'default',
      });
    // The owner's connected tool (its connection is theirs) is managed on
    // the Connectors page, so it has no editor here; a teammate's opens the
    // tool editor like any other shared tool.
    if (!detail && !(tool.connection_id && isOwner(tool)))
      options.push(
        canEdit
          ? {
              icon: Pencil,
              label: t('settings.tools.edit'),
              onClick: () => setSelectedTool(tool),
              variant: 'default',
            }
          : {
              icon: Eye,
              label: t('settings.tools.view'),
              onClick: () => setSelectedTool(tool),
              variant: 'default',
            },
      );
    // A connected server signs in again through its connection (Reconnect
    // above, for the caller's own); only an MCP tool without one keeps
    // the server form. The tool's own connection id decides, for everyone: a
    // teammate never sees the owner's connection, and the owner's loads
    // after the tools. A shared OAuth server's sign-in is the owner's to redo.
    if (
      tool.name === 'mcp_tool' &&
      !tool.connection_id &&
      can(tool, 'edit_credentials') &&
      !isSharedOAuthMcp(tool)
    ) {
      options.push({
        icon: RefreshCw,
        label: t('settings.tools.reconnect'),
        onClick: () => handleReconnect(tool),
        variant: 'default',
      });
    }
    // A default chat tool has no row to file or move.
    if (!tool.default && canCreate && canMoveToFolder(tool, inTeam))
      options.push({
        icon: FolderInput,
        label: t('folders.moveToFolder'),
        onClick: () => setToolToFile(tool),
        variant: 'default',
      });
    const moveOut = tool.default
      ? null
      : moveToWorkspace.menuOption(
          {
            ...tool,
            name: tool.customName || tool.displayName,
          },
          { onMoved: () => getUserTools() },
        );
    if (moveOut) options.push(moveOut);
    if (canOpenShare(tool)) {
      options.push({
        icon: Users,
        label: t('settings.tools.shareWithTeam'),
        onClick: () => setToolToShare(tool),
        variant: 'default',
      });
    }
    if (can(tool, 'delete')) {
      options.push({
        icon: Trash2,
        label: pairedDeviceId(tool)
          ? t('settings.devices.revoke')
          : t('settings.tools.delete'),
        onClick: () => handleDeleteTool(tool),
        variant: 'destructive',
      });
    }
    return options;
  };

  const fetchMcpStatuses = React.useCallback(() => {
    userService
      .getMCPAuthStatus(token)
      .then((res) => res.json())
      .then((data) => {
        if (data.success && data.statuses) {
          setMcpStatuses(data.statuses);
        }
      })
      .catch(() => {});
  }, [token]);

  const { reconnect, modals: signInModals } = useSignInAgain({
    onConnected: () => getUserTools(),
  });

  const getUserTools = (reconnectedId?: string) => {
    if (reconnectedId) pendingReopenId.current = reconnectedId;
    // Dismissed creates may finish together. Only the latest reload owns
    // the list, the spinner and the error state.
    const request = ++listRequest.current;
    setLoading(true);
    userService
      .getUserTools(token)
      .then((res) => {
        if (!res.ok) throw new Error(`Failed to load tools (${res.status})`);
        return res.json();
      })
      .then((data) => {
        if (request !== listRequest.current) return;
        // Pure builtins (agent-only, e.g. a future builtin without an
        // agentless path) carry no per-user state and only apply when
        // added to an agent, so hide them from the management page. Dual-
        // registered tools (``scheduler``: builtin + default) stay visible
        // here so the user can toggle the default off in agentless chats.
        // Server-attached tools (check_job) are not the user's to toggle.
        const filtered = (data.tools || []).filter((tool: ListedTool) =>
          isChatToolVisible(tool),
        );
        setUserTools(filtered);
        setHeldUsage({ key: '', inUse: {} });
        const reopenId = pendingReopenId.current;
        pendingReopenId.current = undefined;
        const reopened =
          reopenId && selectedToolId.current === reopenId
            ? filtered.find((tool: UserToolType) => tool.id === reopenId)
            : undefined;
        if (reopened) {
          setSelectedTool(reopened);
          setToolConfigVersion((version) => version + 1);
        }
        setLoadFailed(false);
        setLoading(false);
      })
      .catch((error) => {
        if (request !== listRequest.current) return;
        // A later list refresh must preserve edits made after this failure.
        pendingReopenId.current = undefined;
        console.error('Error fetching tools:', error);
        setLoadFailed(true);
        setLoading(false);
      });
  };

  const setToolInChat = (toolId: string, value: boolean) =>
    setUserTools((prevTools) =>
      prevTools.map((tool) =>
        tool.id !== toolId
          ? tool
          : isOwner(tool)
            ? { ...tool, status: value, in_chat: value }
            : { ...tool, in_chat: value },
      ),
    );

  // The switch moves at once and flips back when the server refuses it.
  const updateToolStatus = (toolId: string, newStatus: boolean) => {
    const tool = userTools.find((candidate) => candidate.id === toolId);
    if (tool && usage !== 'all' && !(toolId in heldInUse))
      setHeldUsage({
        key: filterKey,
        inUse: { ...heldInUse, [toolId]: isToolInUse(tool) },
      });
    setToolInChat(toolId, newStatus);
    const fail = () => {
      setToolInChat(toolId, !newStatus);
      dispatch(
        showActionToast({
          variant: 'destructive',
          message: t('settings.tools.statusUpdateFailed'),
        }),
      );
    };
    userService
      .updateToolStatus({ id: toolId, status: newStatus }, token)
      .then((response: Response) => {
        if (!response.ok) fail();
      })
      .catch((error: unknown) => {
        console.error('Failed to update tool status:', error);
        fail();
      });
  };

  // The caller's own connection behind a connected tool (only their own
  // connections are loaded): the card names its account.
  const connectionOf = (tool: UserToolType) =>
    tool.connection_id
      ? connections.find((c) => c.id === tool.connection_id)
      : undefined;

  const handleGoBack = () => {
    setSelectedTool(null);
    getUserTools();
    fetchMcpStatuses();
  };

  const handleToolAdded = (toolId: string) => {
    userService
      .getUserTools(token)
      .then((res) => res.json())
      .then((data) => {
        const newTool = data.tools.find(
          (tool: UserToolType) => tool.id === toolId,
        );
        if (newTool) {
          setSelectedTool(newTool);
        } else {
          console.error('Newly added tool not found');
        }
      })
      .catch((error) => console.error('Error fetching tools:', error));
  };

  // The original opener supplies the destination folder. Use the latest
  // credentials for follow-up requests if the session renewed in between.
  const afterCreate = React.useRef({
    folderActions,
    getUserTools,
    handleToolAdded,
  });
  React.useLayoutEffect(() => {
    afterCreate.current = { folderActions, getUserTools, handleToolAdded };
  });

  const showCreated = (toolIds: string[], dismissed = false) => {
    afterCreate.current.getUserTools();
    if (!dismissed && toolIds.length === 1)
      afterCreate.current.handleToolAdded(toolIds[0]);
  };

  // Built-ins are filed by create_tool. Connections and paired devices
  // still need filing after the tools they made are known.
  const handleToolsCreated = (toolIds: string[]) => {
    if (!folderId || toolIds.length === 0) {
      showCreated(toolIds);
      return;
    }
    afterCreate.current.folderActions
      .fileItems(toolIds, folderId)
      .catch(() =>
        dispatch(
          showActionToast({
            variant: 'destructive',
            message: t('settings.tools.fileFailed'),
          }),
        ),
      )
      .finally(() => showCreated(toolIds));
  };

  React.useEffect(() => {
    getUserTools();
    fetchMcpStatuses();
    // A previous picker can finish after this page loaded its own snapshot.
    return workspaceListenerMiddleware.startListening({
      actionCreator: toolListInvalidated,
      effect: ({ payload }) => {
        if (payload === requestWorkspace()) afterCreate.current.getUserTools();
      },
    });
  }, []);
  React.useEffect(() => {
    if (connectorsEnabled) dispatch(reloadConnectors({ token }));
  }, [connectorsEnabled, dispatch, token]);

  // Both the picker and Connectors open an unsaved OpenAPI draft here.
  const routeState = location.state as {
    openToolId?: string;
    newApiTool?: boolean;
    newMcpServer?: Record<string, unknown>;
  } | null;
  const openToolId = routeState?.openToolId;
  const newApiTool = routeState?.newApiTool;
  // A team's MCP form sends the adder here, in Personal, to sign in to the
  // server themselves first: the form opens again, filled in.
  const newMcpServer = routeState?.newMcpServer;
  React.useEffect(() => {
    if (!newMcpServer) return;
    navigate(location.pathname, { replace: true, state: null });
    setReconnectTool(newMcpServer);
    setReconnectModalState('ACTIVE');
  }, [newMcpServer]);
  React.useEffect(() => {
    if (!openToolId) return;
    handleToolAdded(openToolId);
    navigate(location.pathname, { replace: true, state: null });
  }, [openToolId]);
  // Keep the launch in route state until a template arrives or the user cancels.
  const apiTemplates = useAvailableTools(!!newApiTool);
  const apiTemplate = apiTemplates.tools.find(
    (item) => item.name === 'api_tool',
  );
  const clearLaunch = () =>
    navigate(location.pathname, { replace: true, state: null });
  React.useEffect(() => {
    if (!newApiTool || !apiTemplate) return;
    setSelectedTool({
      id: '',
      name: apiTemplate.name,
      displayName: apiTemplate.displayName,
      customName: '',
      description: apiTemplate.description,
      config: { actions: {} },
      status: true,
    });
    clearLaunch();
  }, [newApiTool, apiTemplate]);

  const matchesUsage = (tool: UserToolType, key: UsageFilter) =>
    key === 'all' ||
    (key === 'inUse') === (heldInUse[tool.id] ?? isToolInUse(tool));
  const matchesKind = (tool: UserToolType, key: ToolKindFilter) =>
    key === 'all' || toolKindOf(tool, connections, catalog) === key;
  const matchesSearch = (tool: UserToolType) =>
    (tool.customName || tool.displayName)
      .toLowerCase()
      .includes(searchTerm.toLowerCase());
  const query = searchTerm.trim();
  // A search or a filter lists everything in reach, folders' contents too;
  // otherwise the level shows what is filed right here.
  const flat = query !== '' || kind !== 'all' || usage !== 'all';
  const inReach = itemsWithin(tree, userTools, folderId);
  const searchedTools = inReach.filter(matchesSearch);
  // Each filter counts with the other one and the search applied, as
  // Knowledge's do, so a pill never leads to "No tools found".
  const kindCounts = Object.fromEntries(
    TOOL_KINDS.map((key) => [
      key,
      searchedTools.filter(
        (tool) => matchesUsage(tool, usage) && matchesKind(tool, key),
      ).length,
    ]),
  ) as Record<ToolKindFilter, number>;
  const usageCounts = Object.fromEntries(
    USAGE_FILTERS.map((key) => [
      key,
      searchedTools.filter(
        (tool) => matchesKind(tool, kind) && matchesUsage(tool, key),
      ).length,
    ]),
  ) as Record<UsageFilter, number>;
  // No pill leads to an empty list; with only All left there is no track.
  const kinds = shownFilters(TOOL_KINDS, kind, kindCounts);

  const filteredTools = flat
    ? searchedTools.filter(
        (tool) => matchesKind(tool, kind) && matchesUsage(tool, usage),
      )
    : searchedTools.filter((tool) => filedAt(tree, tool, folderId));
  // The workspace's own tools in their groups; then, each in a section of
  // its own, the ones other teams shared with a team and the ones shared
  // with the caller in Personal.
  const isShared = (tool: ListedTool) => tool.origin === 'shared';
  const isReceived = (tool: ListedTool) => tool.origin === 'team_shared';
  const isOwn = (tool: ListedTool) => !isShared(tool) && !isReceived(tool);
  const ownTools = filteredTools.filter(isOwn);
  const receivedTools = filteredTools.filter(isReceived);
  const sharedTools = filteredTools.filter(isShared);
  // A section's count is its whole group, not the part on this page.
  const groupSizes = new Map(
    groupTools(ownTools, connections, catalog).map((group) => [
      group.key,
      group.tools.length,
    ]),
  );
  // Grouped like the pickers. Paged in group order, so a group that runs
  // past a page carries on (under its header) on the next one.
  const orderedTools = [
    ...groupTools(ownTools, connections, catalog).flatMap(
      (group) => group.tools,
    ),
    ...receivedTools,
    ...sharedTools,
  ];
  const {
    page: toolsPage,
    setPage: setToolsPage,
    pageItems: pageTools,
  } = useClientPage(
    orderedTools,
    SHORT_LIST_PAGE_SIZE,
    `${filterKey}|${folderId}`,
  );
  const pageGroups = groupTools(pageTools.filter(isOwn), connections, catalog);
  const pageReceived = pageTools.filter(isReceived);
  const pageShared = pageTools.filter(isShared);
  // The level's folders, on the first page; a filter alone lists tools
  // only, a search also finds folders.
  const folders =
    toolsPage !== 1 || (flat && !query)
      ? []
      : listedFolders(tree, 'tool', folderId, query);

  // The state leads the badge row: the caller's own connection needing a
  // sign-in, or a custom MCP server's sign-in. "Configured" is not a
  // health check, so it gets none.
  const stateBadge = (tool: UserToolType) => {
    const connection = connectionOf(tool);
    // A team's account paused: nothing runs on it until it is reconnected.
    if (isConnectionPaused(connection))
      return (
        <StatusTag
          level="warning"
          label={t('settings.connectors.status.paused')}
          hint={connectionPauseText(t, connection, {
            teamName,
            me,
            language: i18n.language,
          })}
        />
      );
    // A tool on each person's own sign-in has no state of its own: each
    // person signs in when they use it.
    const mcpStatus =
      tool.name === 'mcp_tool' && !connection && !isEachPersonTool(tool)
        ? mcpStatuses[tool.id]
        : undefined;
    if (connectionNeedsSignIn(connection) || mcpStatus === 'needs_auth')
      return (
        <StatusTag
          level="warning"
          label={t('settings.connectors.status.needsReconnecting')}
        />
      );
    if (mcpStatus === 'connected')
      return (
        <StatusTag
          level="success"
          label={t('settings.connectors.status.connected')}
        />
      );
    return null;
  };

  const renderTile = (tool: ListedTool) => {
    const connection = connectionOf(tool);
    const service = toolServiceOf(tool, connections, catalog);
    const connector = service?.connector;
    // A catalog service reads as the catalog describes it; a custom server
    // keeps the description it came with. The account is on the tile's own
    // line, so the title drops the " · account" the server adds to tell
    // accounts apart in pickers.
    const fullName = tool.customName || tool.displayName;
    const title =
      connection && fullName.startsWith(`${connection.name} · `)
        ? connection.name
        : fullName;
    const description =
      connector && connector.publisher !== 'custom'
        ? connectorDescription(t, connector)
        : tool.description;
    const account = connection ? accountLine(t, connection) : null;
    // A team's account names who connected it; a tool on each person's own
    // account names none.
    const connectedBy = connectedByText(t, connection, me);
    const eachPerson = isEachPersonTool(tool)
      ? t('settings.tools.team.eachPersonMeta')
      : null;
    // Where a tool a search or filter found is filed.
    const folderLabel = flat ? folderLabelOf(tree, tool, folderId) : null;
    // The meta line: where it is filed, the account, who added it (a team's)
    // or owns it (shared with the caller) and the caller's role on a shared
    // one, then the agents that use it. Whether it is in the reader's chats
    // is the switch's to say.
    const meta = (
      <MetaLine>
        {folderLabel ? (
          <MetaItem icon={<FolderIcon />} title={folderLabel}>
            {folderLabel}
          </MetaItem>
        ) : null}
        {account ? (
          <MetaItem icon={<UserRound />} title={account}>
            {account}
          </MetaItem>
        ) : null}
        {connectedBy ? (
          <MetaItem icon={<Users />} title={connectedBy}>
            {connectedBy}
          </MetaItem>
        ) : null}
        {eachPerson ? (
          <MetaItem icon={<UserRound />} title={eachPerson}>
            {eachPerson}
          </MetaItem>
        ) : null}
        {showsCreator(tool) ? <CreatorMeta item={tool} /> : null}
        {showsSharedFrom(tool) ? <SharedFromMeta item={tool} /> : null}
        {showsRole(tool) ? <RoleMeta item={tool} /> : null}
        {agentUseCount(tool.used_by) > 0 ? (
          <UsedByAgents usage={tool.used_by} />
        ) : null}
      </MetaLine>
    );
    const hasMeta =
      !!folderLabel ||
      !!account ||
      !!connectedBy ||
      !!eachPerson ||
      showsCreator(tool) ||
      showsSharedFrom(tool) ||
      showsRole(tool) ||
      agentUseCount(tool.used_by) > 0;
    return (
      <ConnectorTile
        key={tool.id}
        // A connected tool shows its service's logo, as the composer does.
        icon={
          service?.icon ? (
            <ConnectorIcon icon={service.icon} className="size-6 shrink-0" />
          ) : (
            <ToolIcon
              name={tool.name}
              title={t('settings.tools.toolIconTitle', {
                interpolation: { escapeValue: false },
                name: tool.displayName,
              })}
              className="size-6 shrink-0"
            />
          )
        }
        title={title}
        titleAs="h3"
        description={description}
        menu={
          !tool.default ? (
            <ActionMenu
              options={getMenuOptions(tool)}
              triggerLabel={t('settings.tools.settingsIconAlt')}
            />
          ) : undefined
        }
        badges={stateBadge(tool)}
        // Which account this is (each account of a service is its own
        // tool), where it is used (agents, the caller's chats) and the
        // caller's own "In my chats" switch, named for screen readers only.
        // A shared tool without use_in_own can't be in the caller's chats
        // at all, so it has no switch.
        footer={
          hasMeta || canAddToolToOwn(tool) ? (
            <>
              {meta}
              {canAddToolToOwn(tool) && (
                // No visible label: the switch shows the state, and its
                // tooltip says what it does. The tooltip hangs on a wrapper:
                // as the trigger itself it would set the switch's data-state.
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="ml-auto flex shrink-0">
                      <Switch
                        className="shrink-0"
                        checked={toolInChat(tool)}
                        onCheckedChange={(checked) =>
                          updateToolStatus(tool.id, checked)
                        }
                        aria-label={t('settings.tools.useInMyChatsAria', {
                          interpolation: { escapeValue: false },
                          toolName: tool.customName || tool.displayName,
                        })}
                      />
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>
                    {toolInChat(tool)
                      ? t('settings.usage.inChatsOn')
                      : t('settings.usage.inChatsOff')}
                  </TooltipContent>
                </Tooltip>
              )}
            </>
          ) : undefined
        }
      />
    );
  };

  // The open folder before the tree has loaded: wait for it (or say it
  // failed) rather than draw a folder with no name.
  const folderPending = inFolder && !folder;
  const foldersFailed = page.list.failed && !page.list.loaded;
  const addToolButton = (
    <Button
      type="button"
      size="field"
      shape="pill"
      onClick={() => setAddToolModalState('ACTIVE')}
    >
      {t('settings.tools.addTool')}
    </Button>
  );

  if (newApiTool) {
    const cancel = (
      <Button variant="ghost" size="sm" shape="pill" onClick={clearLaunch}>
        {t('settings.tools.cancel')}
      </Button>
    );
    return apiTemplates.loading || apiTemplate ? (
      <div className="flex flex-col items-center">
        <LoadingState fill="block" />
        {cancel}
      </div>
    ) : (
      <EmptyState
        tone="destructive"
        title={t('settings.tools.openApiLoadFailed')}
        action={cancel}
        onRetry={apiTemplates.retry}
      />
    );
  }

  // The open tool's ⋯ (none for a draft without an id, or with no items).
  const detailMenuOptions =
    selectedTool && 'id' in selectedTool && selectedTool.id
      ? getMenuOptions(selectedTool as ListedTool, true)
      : [];

  return (
    <div>
      {selectedTool ? (
        selectedTool.name === 'remote_device' ? (
          <RemoteDeviceConfig
            tool={selectedTool as UserToolType}
            handleGoBack={handleGoBack}
          />
        ) : (
          <ToolConfig
            key={toolConfigVersion}
            tool={selectedTool}
            setTool={setSelectedTool}
            handleGoBack={handleGoBack}
            menuOptions={detailMenuOptions}
          />
        )
      ) : (
        <div>
          <div className="relative flex flex-col">
            {/* Inside a folder its crumb row stands where the intro was: the
                trail, its count line, what else it holds, and its ⋯ last. */}
            {folder ? (
              <div className="mb-5">
                <FolderCrumbRow
                  kind="tool"
                  trail={page.trail}
                  onNavigate={page.openFolder}
                  meta={folderCountLine(t, folder, 'tool')}
                  menu={page.folderMenu.crumbMenu(folder)}
                />
              </div>
            ) : inFolder ? null : (
              <div className="mb-5">
                <p className="text-muted-foreground text-sm leading-6">
                  {t('settings.tools.subtitle')}
                </p>
              </div>
            )}
            <PageToolbar
              search={
                <SearchInput
                  maxLength={256}
                  label={
                    folder
                      ? t('folders.searchIn', {
                          name: folder.name,
                          interpolation: { escapeValue: false },
                        })
                      : t('settings.tools.searchPlaceholder')
                  }
                  name="Document-search-input"
                  id="tool-search-input"
                  value={searchTerm}
                  onChange={(e) => setSearchTerm(e.target.value)}
                />
              }
              // Below Editor in a team nothing can be added here.
              action={
                canCreate ? (
                  <div className="flex w-full items-center gap-2 *:flex-1 sm:w-auto sm:*:flex-none">
                    <NewFolderButton
                      atDepthLimit={!canCreateIn(tree, folderId)}
                      onClick={page.newFolder}
                    />
                    {addToolButton}
                  </div>
                ) : undefined
              }
              divider
            >
              {/* A picked filter stays drawn while the search empties the
                  list, so it can still be seen and changed. */}
              {!loading && !loadFailed && inReach.length > 0 ? (
                <div className="mb-6 flex flex-wrap items-center gap-3 empty:hidden">
                  {kinds.length > 0 ? (
                    <ToggleGroup
                      type="single"
                      value={kind}
                      onValueChange={(value) =>
                        value && setKind(value as ToolKindFilter)
                      }
                      aria-label={t('settings.tools.kindFilterLabel')}
                    >
                      {kinds.map((key) => (
                        <ToggleGroupItem
                          key={key}
                          value={key}
                          count={kindCounts[key]}
                        >
                          {toolKindLabel(t, key)}
                        </ToggleGroupItem>
                      ))}
                    </ToggleGroup>
                  ) : null}
                  <FilterSelect
                    value={usage}
                    onValueChange={setUsage}
                    values={USAGE_FILTERS}
                    counts={usageCounts}
                    labelOf={(value) => t(`settings.usage.filters.${value}`)}
                    ariaLabel={t('settings.usage.filterLabel')}
                  />
                </div>
              ) : null}
            </PageToolbar>
            {folderPending && foldersFailed ? (
              <FolderSection
                kind="tool"
                page={page}
                folders={[]}
                query=""
                title=""
              />
            ) : loading || folderPending ? (
              <div className={GRID}>
                <SkeletonLoader component="toolCards" count={6} />
              </div>
            ) : loadFailed ? (
              <EmptyState
                tone="destructive"
                illustration="none"
                title={t('settings.tools.loadError')}
                onRetry={() => getUserTools()}
              />
            ) : !inFolder &&
              userTools.length === 0 &&
              folders.length === 0 &&
              !foldersFailed ? (
              <EmptyState
                title={t('settings.tools.noToolsYet')}
                action={
                  canCreate ? (
                    <div className="flex flex-wrap justify-center gap-2">
                      <Button
                        type="button"
                        shape="pill"
                        onClick={() => setAddToolModalState('ACTIVE')}
                      >
                        {t('settings.tools.addTool')}
                      </Button>
                      {/* A team's accounts are its Admins' to connect. */}
                      {!connectorsEnabled || (inTeam && !isTeamAdmin) ? null : (
                        <Button
                          type="button"
                          variant="outline"
                          shape="pill"
                          onClick={() =>
                            navigate('/settings/connectors?capability=tools')
                          }
                        >
                          {t('settings.tools.connectService')}
                        </Button>
                      )}
                    </div>
                  ) : undefined
                }
              />
            ) : filteredTools.length === 0 &&
              folders.length === 0 &&
              !foldersFailed ? (
              folder && !flat ? (
                <EmptyState
                  size="sm"
                  icon={FolderOpen}
                  title={t('folders.emptyTitle')}
                  description={t('settings.tools.folders.emptyHint')}
                  action={canCreate ? addToolButton : undefined}
                />
              ) : (
                <EmptyState
                  size="xs"
                  illustration="none"
                  title={t('settings.tools.noToolsFound')}
                />
              )
            ) : (
              <>
                <div className="flex flex-col gap-8">
                  <FolderSection
                    kind="tool"
                    page={page}
                    folders={folders}
                    query={query}
                    title={t('settings.tools.sections.folders')}
                  />
                  {pageGroups.map((group) => (
                    <section key={group.key} className="flex flex-col gap-3">
                      <SectionHeader
                        size="sm"
                        title={toolGroupTitle(t, group)}
                        count={groupSizes.get(group.key)}
                      />
                      <div className={GRID}>{group.tools.map(renderTile)}</div>
                    </section>
                  ))}
                  {pageReceived.length > 0 ? (
                    <section className="flex flex-col gap-3">
                      <SectionHeader
                        size="sm"
                        title={t('workspace.page.sharedFromTeams.title')}
                        count={receivedTools.length}
                      />
                      <div className={GRID}>{pageReceived.map(renderTile)}</div>
                    </section>
                  ) : null}
                  {pageShared.length > 0 ? (
                    <section className="flex flex-col gap-3">
                      <SectionHeader
                        size="sm"
                        title={t('workspace.page.sharedWithYou')}
                        count={sharedTools.length}
                      />
                      <div className={GRID}>{pageShared.map(renderTile)}</div>
                    </section>
                  ) : null}
                </div>
                <Pagination
                  page={toolsPage}
                  pageSize={SHORT_LIST_PAGE_SIZE}
                  total={filteredTools.length}
                  onPageChange={setToolsPage}
                  rangeLabel={(range) =>
                    t('settings.tools.pageRange', pageRangeParams(range))
                  }
                />
              </>
            )}
          </div>
        </div>
      )}
      {/* A dismissed create can finish while another tool is open. */}
      <AddToolModal
        message={t('settings.tools.selectToolSetup')}
        modalState={addToolModalState}
        setModalState={setAddToolModalState}
        getUserTools={() => getUserTools()}
        onToolsCreated={handleToolsCreated}
        folderId={folderId}
        onBuiltInCreated={(id, dismissed) => showCreated([id], dismissed)}
      />
      {page.dialogs}
      {/* The tool's dialogs serve its tile and its open page alike. */}
      {deviceToRevoke && toolToDelete ? (
        <RevokeDeviceModal
          deviceId={deviceToRevoke}
          name={
            toolToDelete.customName ||
            toolToDelete.displayName ||
            toolToDelete.name
          }
          usage={toolToDelete.used_by}
          modalState={deleteModalState}
          setModalState={setDeleteModalState}
          onRevoked={onToolRemoved}
        />
      ) : (
        <ConfirmationModal
          message={t('settings.tools.deleteWarning', {
            interpolation: { escapeValue: false },
            toolName:
              toolToDelete?.customName || toolToDelete?.displayName || '',
          })}
          description={
            agentUseCount(toolToDelete?.used_by) > 0
              ? t('settings.tools.deleteUsedBy', {
                  ...usedBySentence(t, toolToDelete?.used_by),
                  interpolation: { escapeValue: false },
                })
              : t('settings.tools.deleteConsequence')
          }
          modalState={deleteModalState}
          setModalState={setDeleteModalState}
          handleSubmit={confirmDeleteTool}
          error={t('settings.tools.deleteFailed')}
          submitLabel={t('settings.tools.delete')}
          variant="destructive"
        />
      )}
      {signInModals}
      <MCPServerModal
        modalState={reconnectModalState}
        setModalState={setReconnectModalState}
        server={reconnectTool}
        onServerSaved={() => {
          setReconnectTool(null);
          getUserTools(reconnectTool?.id);
          fetchMcpStatuses();
        }}
      />
      {toolToFile ? (
        <MoveToFolderModal
          open
          onOpenChange={(open) => !open && setToolToFile(null)}
          kind="tool"
          subject={{
            kind: 'items',
            ids: [toolToFile.id],
            name: toolToFile.customName || toolToFile.displayName,
            folderId: toolToFile.folder_id ?? null,
          }}
          onMoved={() => {
            setToolToFile(null);
            getUserTools();
          }}
        />
      ) : null}
      {moveToWorkspace.dialog}
      {toolToShare && (
        <ShareToTeamModal
          resourceType="tool"
          resourceId={toolToShare.id}
          resourceName={toolToShare.customName || toolToShare.displayName}
          credentials={shareCredentials(toolToShare)}
          onClose={() => {
            setToolToShare(null);
            getUserTools();
          }}
          onMoved={() => getUserTools()}
        />
      )}
    </div>
  );
}
