import { ArrowRight } from 'lucide-react';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { Link } from 'react-router-dom';

import userService from '../api/services/userService';
import SearchInput from '../components/SearchInput';
import SkeletonLoader from '../components/SkeletonLoader';
import ToolIcon from '../components/ToolIcon';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { EmptyState } from '../components/ui/empty-state';
import { Modal } from '../components/ui/modal';
import { SectionHeader } from '../components/ui/section-header';
import type { LeaveTo } from '../hooks/useLeaveGuard';
import { useRequestScope } from '../hooks/useRequestScope';
import {
  loadConnectors,
  loadTeamConnectors,
  reloadConnectors,
  selectConnectorsFailed,
  selectConnectorCatalog,
  selectCurrentTeamConnectors,
  selectWorkspaceConnections,
} from '../connectors/connectorsSlice';
import ConnectionDrawer from '../connectors/ConnectionDrawer';
import ConnectorCard from '../connectors/ConnectorCard';
import ConnectorIcon from '../connectors/ConnectorIcon';
import ConnectorTile from '../connectors/ConnectorTile';
import { partsOf } from '../connectors/catalogCards';
import { connectorDescription, connectorName } from '../connectors/i18n';
import type { ConnectorDefinition } from '../connectors/types';
import useConnectorLauncher from '../connectors/useConnectorLauncher';
import PairDeviceModal from '../settings/PairDeviceModal';
import { selectCanCreateHere, selectInTeam } from '../settings/workspaceAccess';
import type { AppDispatch, RootState } from '../store';
import { readerIdFromToken } from '../utils/personLabel';
import { ActiveState } from '../models/misc';
import {
  roleAtLeast,
  selectWorkspaceRoleOrNull,
} from '../workspace/workspaceSlice';
import ConfigToolModal from './ConfigToolModal';
import TeamServiceToolDialog from './TeamServiceToolDialog';
import type { AvailableToolType } from './types';
import useCreateTool from './useCreateTool';

const isAvailableTool = (tool: AvailableToolType) =>
  typeof tool?.name === 'string' &&
  typeof tool.displayName === 'string' &&
  typeof tool.description === 'string' &&
  tool.configRequirements !== null &&
  typeof tool.configRequirements === 'object' &&
  !Array.isArray(tool.configRequirements) &&
  Array.isArray(tool.actions);

// A connector whose tools can be added: not a custom kind, turned on, and
// one that reads or acts (a sync-only one adds knowledge, not tools).
const isToolService = (connector: ConnectorDefinition) =>
  connector.publisher !== 'custom' &&
  connector.available &&
  connector.capabilities.some((c) => c === 'read' || c === 'write');

/**
 * Add a tool: a service to connect, a built-in tool, a custom MCP server or
 * API. Opened from the Tools page, the chat, and the builders' Tools pickers.
 *
 * Args:
 *   getUserTools: Reloads the opener's tool list (a drawer closed, a run
 *     ended with nothing new).
 *   onToolsCreated: Returns the ids
 *     of the tools any path created (a built-in, a configured one, a
 *     connected service or MCP server, a paired device), possibly none. It
 *     stands in for `getUserTools` after those: the opener reloads its list
 *     (and puts them on an agent, or opens the one it made).
 *   folderId: Destination folder on the Tools page.
 *   onBuiltInCreated: Tools uses this instead for a built-in that was
 *     filed at creation. Dismissed runs refresh without opening its editor.
 *   onNavigate: Leaves for a page (Browse all, the API tool editor, Try it in
 *     chat, a source in Knowledge); a builder asks first while it has unsaved
 *     work. The router's navigate otherwise.
 */
export default function AddToolModal(props: AddToolModalProps) {
  // An account or workspace switch ends the picker and every form it opened.
  const workspace = useSelector((state: RootState) => state.workspace?.current);
  const scope = useRequestScope(workspace);
  return (
    <WorkspacePicker
      key={scope.version}
      scope={scope}
      workspace={workspace}
      {...props}
    />
  );
}

type AddToolModalProps = {
  message: string;
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  getUserTools: () => void;
  onToolsCreated: (toolIds: string[]) => void;
  folderId?: string | null;
  onBuiltInCreated?: (id: string, dismissed: boolean) => void;
  onNavigate?: LeaveTo;
};

function WorkspacePicker({
  scope,
  workspace,
  modalState,
  setModalState,
  getUserTools,
  onToolsCreated,
  folderId,
  onBuiltInCreated,
  onNavigate,
}: AddToolModalProps & {
  workspace?: string;
  scope: ReturnType<typeof useRequestScope>;
}) {
  const { t } = useTranslation();
  const { token } = scope;
  const dispatch = useDispatch<AppDispatch>();
  const catalog = useSelector(selectConnectorCatalog);
  const connections = useSelector(selectWorkspaceConnections);
  const me = readerIdFromToken(token);
  const inTeam = useSelector(selectInTeam);
  const canCreate = useSelector(selectCanCreateHere);
  const role = useSelector(selectWorkspaceRoleOrNull);
  const isTeamAdmin = inTeam && roleAtLeast(role, 'admin');
  // The team's catalog says which services the team holds an account for.
  const team = useSelector(selectCurrentTeamConnectors);
  const personalFailed = useSelector(selectConnectorsFailed);
  const personalLoading = useSelector((state: RootState) =>
    Boolean(state.connectors.latestRequestId),
  );
  const teamLoading = canCreate && Boolean(team?.latestRequestId);
  const teamFailed = canCreate && team?.failed;
  const retryConnectors = () => {
    if (personalFailed) dispatch(loadConnectors({ token }));
    if (teamFailed && workspace)
      dispatch(loadTeamConnectors({ token, teamId: workspace }));
  };
  // A service a team adds a tool for: each person's own account, or the
  // team's (see TeamServiceToolDialog).
  const [teamService, setTeamService] =
    React.useState<ConnectorDefinition | null>(null);
  const { launch, modals: connectModals } = useConnectorLauncher({
    onConnected: onToolsCreated,
    onNavigate,
  });
  const [availableTools, setAvailableTools] = React.useState<
    AvailableToolType[]
  >([]);
  const [selectedTool, setSelectedTool] =
    React.useState<AvailableToolType | null>(null);
  const [configModalState, setConfigModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [pairModalState, setPairModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [loading, setLoading] = React.useState(true);
  const [loadFailed, setLoadFailed] = React.useState(false);
  const [attempt, retryTools] = React.useReducer((n: number) => n + 1, 0);
  // A connected service's drawer, opened over the Tools page.
  const [drawerKey, setDrawerKey] = React.useState<string | null>(null);
  // Tools an account's Add tools made in the open drawer.
  const drawerCreated = React.useRef<string[]>([]);

  const [query, setQuery] = React.useState('');
  const search = query.trim().toLowerCase();
  const matches = (name: string) => name.toLowerCase().includes(search);
  const matchesConnector = (connector: ConnectorDefinition) =>
    matches(connectorName(t, connector));

  // Services come from the connector catalog (tool connectors and MCP
  // presets), first in the list. In Personal they are added by connecting
  // the service; in a team (Editors and up) by choosing whose account the
  // tool runs on, from the team's catalog.
  const serviceCatalog = inTeam
    ? canCreate
      ? (team?.catalog ?? [])
      : []
    : catalog;
  const services = serviceCatalog
    .filter(isToolService)
    .filter(matchesConnector);
  // The team holds an account for a service: the server's `member_only`
  // on its tool says so; an MCP preset (no tool there) by its card.
  const teamHasAccount = (connector: ConnectorDefinition) => {
    const tool = availableTools.find(
      (item) =>
        item.group === 'service' && item.connector_key === connector.key,
    );
    return typeof tool?.member_only === 'boolean'
      ? !tool.member_only
      : connector.connection_count > 0;
  };
  const builtIn = availableTools.filter(
    (tool) =>
      (tool.group ?? 'built_in') === 'built_in' && matches(tool.displayName),
  );
  // An MCP server or an OpenAPI spec: each click makes a new tool, in place
  // (the MCP form over Tools, the API tool editor on Tools).
  const custom = catalog.filter(
    (connector) =>
      connector.publisher === 'custom' && matchesConnector(connector),
  );
  const complete =
    !loading &&
    !personalLoading &&
    !teamLoading &&
    !loadFailed &&
    !personalFailed &&
    !teamFailed;
  const empty = !services.length && !builtIn.length && !custom.length;

  // A part (Jira & Confluence's actions) is managed on its parent's drawer.
  const drawerTarget = catalog.find((c) => c.key === drawerKey);
  const drawerConnector =
    (drawerTarget?.part_of &&
      catalog.find((c) => c.key === drawerTarget.part_of)) ||
    drawerTarget ||
    null;

  const openService = (connector: ConnectorDefinition) => {
    setModalState('INACTIVE');
    // A team's tool never connects an account here: a personal one would
    // not reach the team, and the team's is connected on Connectors.
    if (inTeam) {
      setTeamService(connector);
      return;
    }
    // Already connected: its tools exist; open its drawer to manage them.
    if (connector.connection_count > 0) {
      setDrawerKey(connector.key);
      return;
    }
    launch(connector);
  };

  const close = () => setModalState('INACTIVE');

  // The picker and its form share a request guard, even after Escape.
  const creation = useCreateTool({
    dialog:
      configModalState === 'ACTIVE'
        ? 'configuration'
        : modalState === 'ACTIVE'
          ? 'picker'
          : null,
    getToken: scope.getToken,
    folderId,
    onCreated: onBuiltInCreated ?? ((id) => onToolsCreated([id])),
  });
  const { create, pending, error } = creation;

  const handleAddTool = (tool: AvailableToolType) => {
    // ``remote_device`` is created server-side via the pairing redeem
    // endpoint, not the standard create_tool path.
    if (tool.name === 'remote_device') {
      setModalState('INACTIVE');
      setPairModalState('ACTIVE');
      return;
    }
    // A service's tool is added by connecting the service: the key goes on
    // a connection and the tool is created with write actions needing
    // approval.
    const connector = catalog.find((c) => c.key === tool.connector_key);
    if (tool.group === 'service' && connector) {
      setModalState('INACTIVE');
      launch(connector);
      return;
    }
    if (Object.keys(tool.configRequirements).length === 0) {
      void create(tool, close);
    } else {
      setModalState('INACTIVE');
      setConfigModalState('ACTIVE');
    }
  };

  // A paired device's tool is made by the pairing: found by its device.
  const reportPairedDevice = async (deviceId: string) => {
    let toolIds: string[] = [];
    try {
      const response = await userService.getUserTools(token);
      if (response.ok) {
        const data = await response.json();
        const tool = (
          (data.tools ?? []) as {
            id: string;
            name: string;
            config?: { device_id?: string };
          }[]
        ).find(
          (item) =>
            item.name === 'remote_device' &&
            item.config?.device_id === deviceId,
        );
        if (tool) toolIds = [tool.id];
      }
    } catch {
      // The opener still reloads its list.
    }
    onToolsCreated(toolIds);
  };

  React.useEffect(() => {
    if (modalState !== 'ACTIVE') {
      // Pairing, configuration and navigation can all close the picker.
      setQuery('');
    } else {
      // The caller's own connections and, in a team, the team's.
      dispatch(reloadConnectors({ token }));
    }
  }, [dispatch, modalState, token]);

  React.useEffect(() => {
    if (modalState !== 'ACTIVE') return;
    let active = true;
    setLoading(true);
    setLoadFailed(false);
    setAvailableTools([]);
    const load = async () => {
      try {
        const response = await userService.getAvailableTools(token);
        const body = response.ok ? await response.json() : null;
        if (!Array.isArray(body?.data) || !body.data.every(isAvailableTool)) {
          throw new Error('Invalid available tools response');
        }
        if (active) setAvailableTools(body.data);
      } catch {
        if (active) setLoadFailed(true);
      } finally {
        if (active) setLoading(false);
      }
    };
    void load();
    return () => {
      active = false;
    };
  }, [attempt, modalState, token]);

  return (
    <>
      <Modal
        open={modalState === 'ACTIVE'}
        onOpenChange={(o) => !o && close()}
        title={t('settings.tools.selectToolSetup')}
        description={
          pending.length > 0 && (
            <span role="status">{t('settings.tools.adding')}</span>
          )
        }
        size="xl"
        // A picker: its tiles do the work, so no footer; the X closes it.
      >
        <div className="flex flex-col gap-6">
          <SearchInput
            type="search"
            placeholder={t('settings.tools.searchPlaceholder')}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {(personalFailed || teamFailed) && (
            <Alert variant="destructive">
              <AlertDescription>
                {t('settings.connectors.loadFailed')}{' '}
                <AlertAction onClick={retryConnectors}>
                  {t('retry')}
                </AlertAction>
              </AlertDescription>
            </Alert>
          )}
          {services.length > 0 && (
            <section className="flex flex-col gap-3">
              <SectionHeader
                as="h3"
                size="sm"
                title={t('settings.tools.groupService')}
              />
              <div className="grid auto-rows-fr grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {services.map((connector) => (
                  <ConnectorCard
                    key={connector.key}
                    connector={connector}
                    accounts={connections.filter(
                      (account) => account.connector_key === connector.key,
                    )}
                    me={me}
                    variant="outline"
                    onOpen={openService}
                    testId={`add-tool-service-${connector.key}`}
                  />
                ))}
              </div>
            </section>
          )}
          {loading && (
            <div className="grid auto-rows-fr grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
              <SkeletonLoader component="addToolCards" count={6} />
            </div>
          )}
          {loadFailed && (
            <Alert variant="destructive">
              <AlertDescription>
                {t('settings.tools.availableLoadFailed')}{' '}
                <AlertAction onClick={retryTools}>{t('retry')}</AlertAction>
              </AlertDescription>
            </Alert>
          )}
          {error && (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          {builtIn.length > 0 && (
            <section className="flex flex-col gap-3">
              <SectionHeader
                as="h3"
                size="sm"
                title={t('settings.tools.groupBuiltIn')}
              />
              <div className="grid auto-rows-fr grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {builtIn.map((tool) => (
                  <ConnectorTile
                    key={tool.name}
                    disabled={pending.includes(tool.name)}
                    variant="outline"
                    icon={
                      <ToolIcon
                        name={tool.name}
                        className="size-6 shrink-0"
                        title={t('settings.tools.toolIconTitle', {
                          name: tool.displayName,
                        })}
                      />
                    }
                    title={tool.displayName}
                    description={tool.description}
                    onClick={() => {
                      setSelectedTool(tool);
                      handleAddTool(tool);
                    }}
                  />
                ))}
              </div>
            </section>
          )}
          {custom.length > 0 && (
            <section className="flex flex-col gap-3">
              <SectionHeader
                as="h3"
                size="sm"
                title={t('agents.form.toolsPopup.groupCustom')}
              />
              <div className="grid auto-rows-fr grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {custom.map((connector) => (
                  <ConnectorTile
                    key={connector.key}
                    variant="outline"
                    icon={
                      <ConnectorIcon
                        icon={connector.icon}
                        className="size-6 shrink-0"
                      />
                    }
                    title={connectorName(t, connector)}
                    description={connectorDescription(t, connector)}
                    onClick={() => {
                      close();
                      launch(connector);
                    }}
                    testId={`add-tool-custom-${connector.key}`}
                  />
                ))}
              </div>
            </section>
          )}
          {complete && empty && (
            <EmptyState
              size="xs"
              role="status"
              illustration="none"
              title={t('settings.tools.noToolsFound')}
            />
          )}
          {/* In a team the Connectors page holds the team's accounts,
              which only Admins connect. */}
          {inTeam && !isTeamAdmin ? null : (
            <Button variant="link" size="inline" className="self-start" asChild>
              <Link
                to="/settings/connectors"
                onClick={(event) => {
                  close();
                  // A new tab leaves the opener where it is.
                  if (
                    !onNavigate ||
                    event.metaKey ||
                    event.ctrlKey ||
                    event.shiftKey ||
                    event.button !== 0
                  )
                    return;
                  event.preventDefault();
                  onNavigate('/settings/connectors');
                }}
              >
                {t('settings.connectors.browseAll')}
                <ArrowRight />
              </Link>
            </Button>
          )}
        </div>
      </Modal>
      <ConnectionDrawer
        connector={drawerConnector}
        parts={drawerConnector ? partsOf(catalog, drawerConnector.key) : []}
        onClose={() => {
          setDrawerKey(null);
          // Tools the drawer's Add tools made go on, like any new tool.
          const created = drawerCreated.current;
          drawerCreated.current = [];
          if (created.length > 0) onToolsCreated(created);
          else getUserTools();
        }}
        onToolsCreated={(toolIds) => {
          drawerCreated.current = [
            ...drawerCreated.current,
            ...toolIds.filter((id) => !drawerCreated.current.includes(id)),
          ];
        }}
        onConnect={(connector, options) => {
          setDrawerKey(null);
          // A reconnect or Sync more leaves the drawer without closing it:
          // what its Add tools made goes on now, not with a later close.
          const created = drawerCreated.current;
          drawerCreated.current = [];
          if (created.length > 0) onToolsCreated(created);
          launch(connector, options);
        }}
        onNavigate={onNavigate}
      />
      <ConfigToolModal
        modalState={configModalState}
        setModalState={setConfigModalState}
        tool={selectedTool}
        creation={creation}
      />
      {connectModals}
      <TeamServiceToolDialog
        connector={teamService}
        teamHasAccount={teamService ? teamHasAccount(teamService) : false}
        onClose={() => setTeamService(null)}
        onCreated={(toolId) => onToolsCreated([toolId])}
        onNavigate={onNavigate}
      />
      <PairDeviceModal
        modalState={pairModalState}
        setModalState={setPairModalState}
        onPaired={(deviceId) => {
          setPairModalState('INACTIVE');
          setModalState('INACTIVE');
          void reportPairedDevice(deviceId);
        }}
      />
    </>
  );
}
