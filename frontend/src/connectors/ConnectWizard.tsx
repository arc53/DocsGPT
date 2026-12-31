import { ACTIONS } from '@/components/ui/actions';
import { nanoid } from '@reduxjs/toolkit';
import { Database, Plug } from 'lucide-react';
import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector, useStore } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import { envVar } from '@/env';
import { type LeaveTo, leaveNow } from '../hooks/useLeaveGuard';
import { baseURL } from '../api/client';
import connectorsService from '../api/services/connectorsService';
import userService from '../api/services/userService';
import { useConnectorAuth } from '../components/ConnectorAuth';
import { FilePicker } from '../components/FilePicker';
import GoogleDrivePicker from '../components/GoogleDrivePicker';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Avatar } from '../components/ui/avatar';
import { Button } from '../components/ui/button';
import { Collapsible, CollapsibleTrigger } from '../components/ui/collapsible';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { Modal, ModalActions } from '../components/ui/modal';
import { OptionCard } from '../components/ui/option-card';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { Separator } from '../components/ui/separator';
import { SettingRow, SettingRows } from '../components/ui/setting-row';
import { Switch } from '../components/ui/switch';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import {
  setConversation,
  updateConversationId,
} from '../conversation/conversationSlice';
import {
  selectToken,
  setSelectedAgent,
  setSelectedDocs,
  // The chat's picked folders; this wizard's own folder pick is local.
  setSelectedFolders as setChatFolders,
} from '../preferences/preferenceSlice';
import RetrievalOptions, {
  isPrescreenConfigValid,
  optionsToConfig,
  sourceHasFileLinks,
  sourceReadsFiles,
} from '../settings/components/RetrievalOptions';
import useNewSourceOptions from '../settings/components/useNewSourceOptions';
import useRetrievalAvailability from '../settings/components/useRetrievalAvailability';
import { knowledgeLink } from '../settings/knowledgeLink';
import DuplicateSourceActions from '../upload/DuplicateSourceActions';
import {
  type DuplicateSource,
  duplicateSourceOf,
} from '../upload/duplicateSource';
import type { AppDispatch } from '../store';
import { ingestLimitMessage } from '../upload/ingestLimits';
import { formatClock, formatCount } from '../utils/dateTimeUtils';
import { ACCOUNT_NAME_MAX } from './accounts';
import ConnectorIcon from './ConnectorIcon';
import CredentialForm, { credentialsComplete } from './CredentialForm';
import {
  connectionErrorCode,
  connectionErrorMessage,
} from './connectionErrors';
import {
  type ConnectorsState,
  reloadConnectors,
  selectConnections,
  selectCurrentTeamConnectors,
  syncStarted,
} from './connectorsSlice';
import {
  connectorDescription,
  connectorLocaleKey,
  connectorName,
  isKeyHint,
} from './i18n';
import { isMcpOpenPreset, reconnectsInPlace } from './launchRules';
import LinearPicker, {
  EMPTY_LINEAR_SELECTION,
  linearSourceName,
  linearSyncItems,
  type LinearSelection,
} from './LinearPicker';
import RepoPicker from './RepoPicker';
import { connectionCan, isTeamConnection } from './teamConnections';
import ToolPermissions from './ToolPermissions';
import useMcpOAuth, { type McpOAuthConfig } from './useMcpOAuth';
import useMcpServerChoice, { type McpServerChoice } from './useMcpServerChoice';
import { readerIdFromToken } from '../utils/personLabel';
import type {
  ConnectionSource,
  ConnectionTool,
  ConnectorAuthKind,
  ConnectorDefinition,
  McpTransport,
} from './types';
import {
  urlParameterValid,
  urlParametersValid,
  withUrlParameters,
} from './urlParameters';

export type WizardMode = 'connect' | 'reconnect' | 'sync' | 'done';

type McpSaveConfig =
  | McpOAuthConfig
  | {
      server_url: string;
      auth_type: 'none';
      timeout: number;
      transport_type?: McpTransport;
    };

/**
 * Why the wizard opened. `knowledge` (Add knowledge, Knowledge's Connect a
 * service) starts a first connect with Sync into Knowledge on; `tools`, or
 * none, leaves it off for the user to choose.
 */
export type LaunchPurpose = 'knowledge' | 'tools';

const FREQUENCIES = ['never', 'daily', 'weekly', 'monthly'] as const;
const PICKER_CONNECTORS = new Set([
  'google_drive',
  'share_point',
  'confluence',
]);

type CreatedSource = { id: string; name: string };

/** The store as the wizard reads it after a reload. */
type WizardRoot = {
  connectors: ConnectorsState;
  workspace?: { current: string };
};

/**
 * The one connect flow every entry point opens: sign in, choose what to set
 * up, then a summary whose footer follows what happened (Open in Knowledge,
 * Try it in chat, Sync content, or Done). A sync-only connector (S3, Drive,
 * SharePoint, Confluence, Reddit) offers two ways on, "Sync content now"
 * (picked) or "Just connect", with what to sync and its retrieval settings
 * under them. A connector with tools
 * and sync (GitHub, Linear) asks with a switch each (sync on when opened for
 * Knowledge). Tool connectors create their tools on sign-in, writes needing
 * approval, so they go from the credentials straight to the summary. Every
 * run that connects something ends on the summary.
 *
 * Args:
 *   onClose: Called as the wizard closes, with whether this run created or
 *     repaired a connection (a saved account, a reconnect, a sync set up);
 *     false on a plain cancel. Then the ids of the tools this run created
 *     (never ones it only showed or signed in again), for an opener that
 *     puts new tools on something.
 *   onNavigate: Leaves for a page (Try it in chat, Open in Knowledge); an
 *     opener with unsaved work asks first. The router's navigate otherwise.
 *   owner: `team` connects (and reconnects) the current team's accounts:
 *     the sync step shows only to whoever may browse the account, and an
 *     Admin reconnecting someone else's account is told it becomes theirs.
 */
export default function ConnectWizard({
  connector,
  mode: initialMode = 'connect',
  connectionId: initialConnectionId = null,
  mcpToolId,
  mcpTransport,
  purpose,
  owner,
  folderId = null,
  onClose,
  onNavigate,
  onFinished,
  onSynced,
}: {
  connector: ConnectorDefinition;
  mode?: WizardMode;
  connectionId?: string | null;
  /** Reconnecting an MCP preset: the tool to update rather than add. */
  mcpToolId?: string;
  mcpTransport?: McpTransport;
  purpose?: LaunchPurpose;
  /** `team`: the current team's accounts; the caller's own otherwise. */
  owner?: 'team';
  /** The caller's Knowledge folder the synced sources are filed into. */
  folderId?: string | null;
  onClose: (connected: boolean, toolIds?: string[]) => void;
  onNavigate?: LeaveTo;
  onFinished?: () => void;
  /** The ids of the sources a sync just started, still ingesting. */
  onSynced?: (sourceIds: string[]) => void;
}) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const routerNavigate = useNavigate();
  const navigate: LeaveTo =
    onNavigate ?? ((path, options) => leaveNow(routerNavigate, path, options));
  const token = useSelector(selectToken);
  const store = useStore<WizardRoot>();
  const team = owner === 'team';
  const teamId = useSelector((state: WizardRoot) => state.workspace?.current);
  const ownConnections = useSelector(selectConnections);
  const teamConnections = useSelector(
    (state: WizardRoot) => selectCurrentTeamConnectors(state)?.connections,
  );
  const connections = team ? (teamConnections ?? []) : ownConnections;
  const name = connectorName(t, connector);
  /**
   * Whether the caller may browse an account to choose what to sync: their
   * own always; a team's only when the server says so (whoever connected
   * it, while an Admin). Read from the store, so it holds right after a
   * reload too.
   */
  const pickable = (id: string | null) => {
    if (!team) return true;
    const list = selectCurrentTeamConnectors(store.getState())?.connections;
    return connectionCan(
      list?.find((c) => c.id === id),
      'pick',
    );
  };

  // A picker whose sign-in expired switches the wizard to reconnect, then
  // back to the mode it came from (`resumeMode`).
  const [mode, setMode] = useState<WizardMode>(initialMode);
  const [resumeMode, setResumeMode] = useState<WizardMode | null>(null);
  // The account a sync step is fixed to: the opener's, or the one this run
  // connected once its summary offers Sync content. Without one, Sync more
  // from Add knowledge asks which account when there are several.
  const [fixedConnectionId, setFixedConnectionId] = useState<string | null>(
    initialConnectionId,
  );
  const [step, setStep] = useState<'signin' | 'setup' | 'done'>(
    initialMode === 'sync'
      ? 'setup'
      : initialMode === 'done'
        ? 'done'
        : 'signin',
  );
  const [connectionId, setConnectionId] = useState<string | null>(
    initialConnectionId,
  );
  // Whether this run saved, repaired or set up a connection (onClose's
  // argument). A finished MCP save opens the wizard on the summary.
  const connectedRef = useRef(initialMode === 'done');
  // Tools this run created (not ones it showed or signed in again), for an
  // opener that puts new tools on something.
  const createdToolIds = useRef<string[]>([]);
  const noteCreated = (ids: (string | undefined)[]) => {
    for (const id of ids)
      if (id && !createdToolIds.current.includes(id))
        createdToolIds.current.push(id);
  };
  // The account as the sign-in reported it, before the connections reload.
  const [accountLabel, setAccountLabel] = useState('');
  // Bumped to remount the pickers after a reconnect or an account switch.
  const [pickerKey, setPickerKey] = useState(0);
  const [mcpReconnectToolId, setMcpReconnectToolId] = useState(mcpToolId);
  const [reconnectTransport, setReconnectTransport] = useState(mcpTransport);
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [accountName, setAccountName] = useState('');
  const [setupValues, setSetupValues] = useState<Record<string, string>>({});
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  // The source a refused sync's selection already is (409 duplicate_source):
  // the wizard offers to open or sync that one instead of adding a copy.
  const [duplicate, setDuplicate] = useState<DuplicateSource | null>(null);
  const [tools, setTools] = useState<ConnectionTool[]>([]);
  const [sources, setSources] = useState<CreatedSource[]>([]);
  const [selectedFiles, setSelectedFiles] = useState<string[]>([]);
  const [selectedFolders, setSelectedFolders] = useState<string[]>([]);
  const [selectedRepo, setSelectedRepo] = useState<string | null>(null);
  const [linearSelection, setLinearSelection] = useState<LinearSelection>(
    EMPTY_LINEAR_SELECTION,
  );
  // The warning is about the selection that was refused: once the account or
  // what is picked changes, it and its "Sync now" are about something else.
  const pickedKey = [
    connectionId ?? '',
    selectedFiles.join(','),
    selectedFolders.join(','),
    selectedRepo ?? '',
    JSON.stringify(linearSelection),
    // What a service with setup fields syncs (an S3 bucket and prefix).
    JSON.stringify(setupValues),
  ].join('|');
  // The selection as it is now: an answer to a setup sent for another one
  // (the pickers stay usable while it is pending) is not about it.
  const pickedRef = useRef(pickedKey);
  // A size refusal shown for the selection: it goes with it, as the warning does.
  const sizeRefusalRef = useRef('');
  useEffect(() => {
    pickedRef.current = pickedKey;
    setDuplicate(null);
    const refused = sizeRefusalRef.current;
    if (refused) {
      sizeRefusalRef.current = '';
      setError((shown) => (shown === refused ? '' : shown));
    }
  }, [pickedKey]);
  // A connector that asks about its tools (GitHub) offers them switched on.
  const [toolsOn, setToolsOn] = useState(true);
  const [toolsOpen, setToolsOpen] = useState(false);
  const toolsId = useId();
  // Changes (GitHub's issues, comments, pull requests) are an opt-in on top.
  const [writesOn, setWritesOn] = useState(false);
  const [chosenMethod, setChosenMethod] = useState<ConnectorAuthKind | null>(
    null,
  );
  const [sourceName, setSourceName] = useState('');
  const [nameTouched, setNameTouched] = useState(false);
  const [frequency, setFrequency] = useState(
    connector.default_sync_frequency || 'weekly',
  );
  // One key per setup: a double click on Add source queues one ingest. A
  // sync started from the summary (Sync content) is a new setup.
  const [idempotencyKey, setIdempotencyKey] = useState(() => nanoid());

  // Sync more from Add knowledge names no account when the service has
  // several: the first setup field picks one (the first, until changed).
  const serviceAccounts = connections.filter(
    (c) =>
      c.connector_key === connector.key &&
      c.status === 'connected' &&
      (!team || connectionCan(c, 'pick')),
  );
  const pickingAccount = mode === 'sync' && !fixedConnectionId;
  const activeConnectionId =
    connectionId ?? (pickingAccount ? (serviceAccounts[0]?.id ?? null) : null);
  const chooseAccount = pickingAccount && serviceAccounts.length > 1;
  const connection = connections.find((c) => c.id === activeConnectionId);
  const syncCapable =
    connector.setup.sync !== 'off' && !!connector.sync_ingestor;
  // A team's account syncs only through whoever may browse it.
  const canSync = syncCapable && (!team || connectionCan(connection, 'pick'));
  // Another Admin reconnecting a team's account: their own account takes it
  // over (same connection, sources and tools), so they are told first.
  const me = readerIdFromToken(token);
  const replacing =
    team &&
    mode === 'reconnect' &&
    isTeamConnection(connection) &&
    connection?.connected_by?.user_id !== me;
  const [replacedSources, setReplacedSources] = useState<ConnectionSource[]>(
    [],
  );
  // A first connect asks whether to sync into Knowledge; Sync more is only
  // about syncing, so it never asks.
  const askSync = canSync && mode === 'connect';
  // Syncing is the only reason to connect it (S3, Drive): the setup step
  // offers Sync content now (picked, from any entry point) or Just connect.
  // A connector with tools too (GitHub, Linear) asks with switches.
  const syncOnly = syncCapable && connector.setup.tools === 'off';
  const [syncOn, setSyncOn] = useState(syncOnly || purpose === 'knowledge');
  const syncing = canSync && (mode === 'sync' || syncOn);
  const { value: retrievalOptions, setValue: setRetrievalOptions } =
    useNewSourceOptions(token, step === 'setup' && syncing);
  const {
    graphRAGAvailable,
    hybridAvailable,
    storeCapabilities,
    availableModels,
    decision,
    sourceOcr,
  } = useRetrievalAvailability(token, step === 'setup' && syncing);
  // Tools the user opts into while choosing what to sync, not on sign-in.
  const offerTools =
    connector.setup.tools === 'ask' &&
    connector.tool_templates.length > 0 &&
    mode !== 'sync';
  // GitHub signs in two ways: Sign in with GitHub (when an admin set up the
  // GitHub App) or a token. Reconnecting keeps the connection's own way.
  const methods = connector.sign_in_methods?.length
    ? connector.sign_in_methods
    : [connector.auth_kind];
  const method: ConnectorAuthKind =
    mode === 'reconnect' && connection?.auth_kind
      ? connection.auth_kind
      : (chosenMethod ?? methods[0]);
  const usesOAuth = method === 'oauth';

  // A finished MCP save or a reconnect lands here with only the connection id.
  // Its account is named from here until the lists are read again (a team's
  // sign-in is in no list yet).
  useEffect(() => {
    if (initialMode !== 'done' || !initialConnectionId) return;
    connectorsService.getConnection(initialConnectionId, token).then((data) => {
      if (!data?.success) return;
      setTools(data.connection.tools ?? []);
      if (data.connection.account_label)
        setAccountLabel(data.connection.account_label);
    });
  }, [initialMode, initialConnectionId, token]);

  // The account a replacing reconnect takes over: which sources it feeds.
  const replacedId = replacing ? activeConnectionId : null;
  useEffect(() => {
    if (!replacedId) return;
    let cancelled = false;
    connectorsService
      .getConnection(replacedId, token)
      .then((data) => {
        if (!cancelled && data?.success)
          setReplacedSources(data.connection.sources ?? []);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [replacedId, token]);

  // Both lists: the caller's own and, in a team, the team's.
  const refresh = () => dispatch(reloadConnectors({ token }));

  const close = () => {
    if (connectedRef.current) onClose(true, [...createdToolIds.current]);
    else onClose(false);
  };

  /** After a reconnect started from a picker: back to what it was doing. */
  const resumeAfterReconnect = () => {
    if (!resumeMode) return false;
    setMode(resumeMode);
    setResumeMode(null);
    // The file pickers keep their selection to themselves and remount
    // empty, so drop what they reported. The repository and Linear pickers
    // are drawn from the wizard's value and show it again.
    setSelectedFiles([]);
    setSelectedFolders([]);
    setPickerKey((key) => key + 1);
    setError('');
    setStep('setup');
    return true;
  };

  // A name tells two accounts of one service apart ("Alerts bot"). It is
  // set once the account exists, so it works the same for keys and sign-ins.
  const canName =
    mode === 'connect' &&
    (connector.auth_kind === 'api_key' || connector.auth_kind === 'oauth');

  const afterSignIn = async (id: string, label = '') => {
    setConnectionId(id);
    connectedRef.current = true;
    if (label) setAccountLabel(label);
    const name = accountName.trim();
    if (canName && name) {
      try {
        await connectorsService.renameConnection(id, name, token);
      } catch {
        // The account works without a name; it can be named in the drawer.
      }
    }
    // The summary names the account: wait for it rather than show a gap.
    await refresh();
    if (mode === 'reconnect') {
      if (!resumeAfterReconnect()) setStep('done');
      return;
    }
    if (connector.setup.tools === 'auto' && connector.tool_templates.length) {
      const setup = await connectorsService.setup(
        id,
        { create_tools: true },
        token,
      );
      if (setup?.success) {
        setTools(setup.tools ?? []);
        noteCreated((setup.tools ?? []).map((tool: ConnectionTool) => tool.id));
      }
    }
    // Whether the new account may be browsed is known once it is listed.
    setStep((syncCapable && pickable(id)) || offerTools ? 'setup' : 'done');
  };

  // MCP presets (Notion, Linear…) sign in over MCP OAuth: no URL or auth
  // form, just "Sign in to Notion". The tool is saved on success, and the
  // done step shows what it can do (for Linear, after choosing what to sync).
  const isMcpPreset =
    connector.auth_kind === 'mcp_oauth' && !!connector.mcp_url;
  const isOpenMcp = isMcpOpenPreset(connector);
  const mcp = useMcpOAuth();
  const serverChoice = useMcpServerChoice(!team && !mcpReconnectToolId);
  // A preset that needs URL parameters (Supabase's project ref) asks for
  // them before signing in; a reconnect starts from the ones it was saved
  // with, so it stays on the same project.
  const urlFields = useMemo(
    () => (isMcpPreset || isOpenMcp ? (connector.url_parameters ?? []) : []),
    [connector.url_parameters, isMcpPreset, isOpenMcp],
  );
  const savedUrlValues = connection?.url_parameters;
  const [urlValues, setUrlValues] = useState<Record<string, string>>(
    () => savedUrlValues ?? {},
  );
  const presetUrl = connector.mcp_url
    ? withUrlParameters(connector.mcp_url, urlFields, urlValues)
    : '';
  useEffect(() => {
    if (!isMcpPreset && !isOpenMcp) return;
    serverChoice.reset();
    mcp.cancel();
    setPending(false);
  }, [
    isMcpPreset,
    isOpenMcp,
    connector.key,
    presetUrl,
    mcpReconnectToolId,
    teamId,
    team,
    token,
    serverChoice.reset,
    mcp.cancel,
  ]);
  useEffect(() => {
    if (savedUrlValues)
      setUrlValues((current) =>
        Object.keys(current).length ? current : savedUrlValues,
      );
  }, [savedUrlValues]);
  const urlValuesReady = urlParametersValid(urlFields, urlValues);
  const urlErrors = Object.fromEntries(
    urlFields
      .filter(
        (field) =>
          (urlValues[field.key] ?? '').trim() &&
          !urlParameterValid(field, urlValues[field.key]),
      )
      .map((field) => [
        field.key,
        t('settings.connectors.wizard.urlParameterInvalid'),
      ]),
  );
  const mcpConfig = (): McpOAuthConfig => ({
    server_url: presetUrl,
    ...(reconnectTransport && { transport_type: reconnectTransport }),
    auth_type: 'oauth',
    oauth_scopes: connector.oauth_scopes ?? [],
    timeout: 30,
    redirect_uri: `${baseURL.replace(/\/$/, '')}/api/mcp_server/callback`,
  });

  const saveMcp = async (
    config: McpSaveConfig,
    taskId: string | null,
    choice?: McpServerChoice,
  ) => {
    const current = serverChoice.begin();
    setPending(true);
    try {
      const response = await userService.saveMCPServer(
        {
          displayName: name,
          config:
            config.auth_type === 'none'
              ? config
              : { ...config, oauth_task_id: taskId ?? '' },
          ...(choice?.on_duplicate !== 'update' && { status: true }),
          ...(mcpReconnectToolId &&
            (!team || config.auth_type === 'none') && {
              id: mcpReconnectToolId,
            }),
          ...mcpOwner(),
          ...choice,
        },
        token,
      );
      const result = await response.json();
      if (!current()) return;
      if (
        serverChoice.offer(
          { status: response.status, body: result },
          config.server_url,
          config.auth_type === 'oauth'
            ? startMcpSignIn
            : (next) => saveMcp(config, null, next),
        )
      )
        return;
      if (!response.ok || !result.success) throw new Error(result.error);
      connectedRef.current = true;
      // A reconnect updates the saved tool; only a new one is new.
      if (
        !mcpReconnectToolId &&
        choice?.on_duplicate !== 'update' &&
        typeof result.id === 'string'
      )
        noteCreated([result.id]);
      let savedConnectionId: string | null =
        typeof result.connection_id === 'string' ? result.connection_id : null;
      try {
        if (!savedConnectionId && !choice) {
          const list = await connectorsService.listConnections(
            token,
            team ? { owner: 'team', workspace: teamId } : {},
          );
          if (!current()) return;
          const saved = (
            (list?.connections ?? []) as {
              id: string;
              connector_key: string;
              updated_at: string | null;
            }[]
          )
            .filter((c) => c.connector_key === connector.key)
            .sort((a, b) =>
              (b.updated_at ?? '').localeCompare(a.updated_at ?? ''),
            )[0];
          savedConnectionId = saved?.id ?? null;
        }
        if (savedConnectionId) {
          setConnectionId(savedConnectionId);
          const detail = await connectorsService.getConnection(
            savedConnectionId,
            token,
          );
          if (!current()) return;
          if (detail?.success) {
            setTools(detail.connection.tools ?? []);
            if (detail.connection.account_label)
              setAccountLabel(detail.connection.account_label);
          }
        }
      } catch {
        // The server is saved; summary fetches must not turn that into a failure.
      }
      await refresh();
      if (!current()) return;
      if (mode === 'reconnect' && resumeAfterReconnect()) return;
      // One sign-in also syncs (Linear): choosing what to sync comes next.
      setStep(
        syncCapable &&
          savedConnectionId &&
          pickable(savedConnectionId) &&
          mode === 'connect'
          ? 'setup'
          : 'done',
      );
    } catch (err) {
      if (!current()) return;
      setError(
        (err instanceof Error && err.message) ||
          t('settings.tools.mcp.errors.saveFailed'),
      );
    } finally {
      if (current()) setPending(false);
    }
  };

  /** A team's sign-in names the team and, reconnecting, the connection. */
  const mcpOwner = () =>
    team
      ? {
          owner: 'team' as const,
          ...(mode === 'reconnect' &&
            activeConnectionId && { connection_id: activeConnectionId }),
        }
      : {};

  const connectOpenMcp = () => {
    setError('');
    saveMcp(
      {
        server_url: presetUrl,
        ...(reconnectTransport && { transport_type: reconnectTransport }),
        auth_type: 'none',
        timeout: 30,
      },
      null,
    );
  };

  const startMcpSignIn = (choice?: McpServerChoice) => {
    const current = serverChoice.begin();
    setError('');
    const config = mcpConfig();
    mcp.start(
      config,
      {
        onDone: ({ taskId }) => {
          if (current()) saveMcp(config, taskId, choice);
        },
        onError: (message, refusal) => {
          if (!current()) return;
          if (serverChoice.offer(refusal, config.server_url, startMcpSignIn))
            return;
          setError(
            connectionErrorMessage(
              t,
              { error: message },
              { fallback: t('settings.tools.mcp.errors.oauthFailed') },
            ),
          );
        },
      },
      {
        ...mcpOwner(),
        ...(!team && mcpReconnectToolId && { id: mcpReconnectToolId }),
        ...choice,
      },
    );
  };

  const startSignIn = useConnectorAuth({
    provider: connector.key,
    connectionId:
      mode === 'reconnect' ? (activeConnectionId ?? undefined) : undefined,
    // A reconnect goes by the connection's own owner on the server.
    owner: team && mode !== 'reconnect' ? 'team' : undefined,
    onSuccess: (data) => afterSignIn(data.connection_id),
    // A team refusal comes back as its code: say it in the app's words.
    onError: (message) =>
      setError(
        connectionErrorMessage(
          t,
          { error: message },
          { fallback: t('settings.connectors.wizard.connectFailed') },
        ),
      ),
  });

  const submitCredentials = async () => {
    setPending(true);
    setError('');
    try {
      const data =
        mode === 'reconnect' && activeConnectionId
          ? await connectorsService.reconnect(
              activeConnectionId,
              { credentials },
              token,
            )
          : await connectorsService.createConnection(
              {
                connector_key: connector.key,
                credentials,
                ...(team && { owner: 'team' as const }),
              },
              token,
            );
      if (!data?.success) {
        setError(
          connectionErrorCode(data)
            ? connectionErrorMessage(t, data)
            : data?.code === 'encryption_key_default'
              ? t('settings.connectors.error.defaultKey')
              : data?.code === 'invalid_credentials'
                ? t('settings.connectors.wizard.credentialsRejected', {
                    name,
                    interpolation: { escapeValue: false },
                  })
                : data?.code === 'rate_limited' && data.retry_at
                  ? t('settings.connectors.wizard.rateLimited', {
                      name,
                      time: formatClock(new Date(data.retry_at)),
                      interpolation: { escapeValue: false },
                    })
                  : t('settings.connectors.wizard.connectFailed'),
        );
        return;
      }
      await afterSignIn(
        data.connection.id,
        data.connection.account_label ?? '',
      );
    } catch {
      setError(t('settings.connectors.wizard.connectFailed'));
    } finally {
      setPending(false);
    }
  };

  const prefillName = (picked: string) => {
    if (!nameTouched && picked) setSourceName((current) => current || picked);
  };

  const isRepoPicker = connector.key === 'github';
  const isLinearPicker = connector.sync_ingestor === 'linear';
  const syncItems = (): Record<string, unknown> =>
    PICKER_CONNECTORS.has(connector.key)
      ? { file_ids: selectedFiles, folder_ids: selectedFolders }
      : isRepoPicker
        ? { repo_url: selectedRepo }
        : isLinearPicker
          ? linearSyncItems(linearSelection)
          : setupValues;

  const hasSyncSelection = PICKER_CONNECTORS.has(connector.key)
    ? selectedFiles.length + selectedFolders.length > 0
    : isRepoPicker
      ? !!selectedRepo
      : isLinearPicker
        ? linearSelection.teams.length + linearSelection.projects.length > 0
        : credentialsComplete(connector.setup_fields, setupValues);
  const wantsTools = offerTools && toolsOn;
  const offerWrites = wantsTools && !!connector.writes_allowed;
  const wantsWrites = offerWrites && writesOn;
  const syncReady = syncing && hasSyncSelection;
  // Off, there is nothing to pick: the button only finishes setting up.
  // On, it reads Add to Knowledge, so something must be picked, and an
  // incoherent prescreen config blocks it as in Upload; the backend would
  // refuse it.
  const canAddSource =
    !syncing || (hasSyncSelection && isPrescreenConfigValid(retrievalOptions));

  const toggleSync = (on: boolean) => {
    setSyncOn(on);
    // The file pickers start over when shown again; drop what they reported.
    if (!on) {
      setSelectedFiles([]);
      setSelectedFolders([]);
    }
  };

  /**
   * A refused setup in the user's language, by its code: the server's own
   * words are English, so a code without a key reads as the generic failure.
   */
  const setupRefusal = (code: unknown): string => {
    const named = { name, interpolation: { escapeValue: false } };
    switch (code) {
      case 'tools_unavailable':
        return t('settings.connectors.wizard.toolsUnavailable', named);
      case 'writes_forbidden':
        return t('settings.connectors.github.writesForbidden');
      // The account's sign-in stopped working since the wizard opened.
      case 'reconnect':
        return t('settings.connectors.wizard.setupReconnect', named);
      // An admin turned the connector (an MCP preset) off meanwhile.
      case 'disabled':
        return t('settings.connectors.wizard.setupDisabled', named);
      default:
        return t('settings.connectors.detail.syncFailed');
    }
  };

  const addSource = async () => {
    if (!activeConnectionId) return;
    if (!wantsTools && !syncReady) {
      // Connected, nothing more to set up.
      setStep('done');
      return;
    }
    setPending(true);
    setError('');
    setDuplicate(null);
    const submitted = pickedRef.current;
    try {
      const data = await connectorsService.setup(
        activeConnectionId,
        {
          create_tools: wantsTools,
          ...(wantsWrites && { allow_writes: true }),
          ...(syncReady && {
            sync: {
              items: syncItems(),
              frequency,
              name: sourceName.trim() || undefined,
              config: optionsToConfig(retrievalOptions),
              ...(folderId && { folder_id: folderId }),
            },
          }),
        },
        token,
        idempotencyKey,
      );
      if (!data?.success) {
        const copy = duplicateSourceOf(data);
        if (copy) {
          // Shown only while the selection is still the one that was refused.
          if (pickedRef.current === submitted) setDuplicate(copy);
          return;
        }
        // A selection over a size cap says so with its numbers, while it is
        // still the selection that was sent.
        const refusal = ingestLimitMessage(t, data);
        if (refusal) {
          if (pickedRef.current === submitted) {
            sizeRefusalRef.current = refusal;
            setError(refusal);
          }
          return;
        }
        setError(setupRefusal(data?.code));
        return;
      }
      connectedRef.current = true;
      if (wantsTools) {
        setTools(data.tools ?? []);
        noteCreated((data.tools ?? []).map((tool: ConnectionTool) => tool.id));
      }
      const created: CreatedSource[] = data.sources ?? [];
      setSources(created);
      if (created.length) {
        // The drawer lists them as indexing until the server does.
        const startedAt = new Date().toISOString();
        dispatch(
          syncStarted(
            created.map((source) => ({
              id: source.id,
              name: source.name,
              connectionId: activeConnectionId,
              startedAt,
              ...(folderId && { folderId }),
            })),
          ),
        );
        onSynced?.(created.map((source) => source.id));
      }
      refresh();
      setStep('done');
    } catch {
      setError(t('settings.connectors.detail.syncFailed'));
    } finally {
      setPending(false);
    }
  };

  // Offered only when the run turned tools on and synced nothing (a new
  // source opens in Knowledge instead), so the chat starts over no sources:
  // never the ones or the folders the last chat had picked.
  const tryInChat = () => {
    onFinished?.();
    close();
    // Cleared only once leaving is allowed: an opener with unsaved work
    // asks first, and a reader who stays keeps the chat's selection.
    navigate('/c/new', {
      beforeLeave: () => {
        dispatch(setConversation([]));
        dispatch(updateConversationId({ query: { conversationId: null } }));
        dispatch(setSelectedAgent(null));
        dispatch(setSelectedDocs([]));
        dispatch(setChatFolders([]));
      },
    });
  };

  const finish = () => {
    onFinished?.();
    close();
  };

  /** Opens the first source this run created in Knowledge. */
  const openInKnowledge = () => {
    const [first] = sources;
    onFinished?.();
    close();
    if (first) navigate(knowledgeLink({ sourceId: first.id }));
  };

  /** Drops what the pickers hold and remounts them empty. */
  const clearPicks = () => {
    setSelectedFiles([]);
    setSelectedFolders([]);
    setSelectedRepo(null);
    setLinearSelection(EMPTY_LINEAR_SELECTION);
    setPickerKey((key) => key + 1);
  };

  /** From a summary with nothing synced: the sync step, in place. */
  const syncContent = () => {
    setFixedConnectionId(activeConnectionId);
    setMode('sync');
    setSyncOn(true);
    setSources([]);
    // A new setup over pickers that remount empty: anything picked before
    // Just connect folded the form away is dropped, not synced unseen.
    clearPicks();
    setError('');
    setIdempotencyKey(nanoid());
    setStep('setup');
  };

  /** A picker's sign-in expired: sign the same account in again. */
  const reconnectFromPicker = async () => {
    if (!activeConnectionId) return;
    setConnectionId(activeConnectionId);
    setResumeMode(mode);
    setMode('reconnect');
    setError('');
    setStep('signin');
    // An MCP preset's reconnect updates its saved tool rather than adding one.
    if (isMcpPreset && !mcpReconnectToolId) {
      const detail = await connectorsService.getConnection(
        activeConnectionId,
        token,
      );
      const tool = (
        detail?.connection?.tools as ConnectionTool[] | undefined
      )?.find((item) => item.name === 'mcp_tool');
      if (tool) {
        setMcpReconnectToolId(tool.id);
        setReconnectTransport(tool.mcp_config?.transport_type);
      }
    }
  };
  const onReconnect = reconnectsInPlace(connector)
    ? reconnectFromPicker
    : undefined;

  const switchAccount = (id: string) => {
    setConnectionId(id);
    clearPicks();
  };

  // The account in words: its name, the key it was made with, or its label.
  const account = connection?.account_label || accountLabel;
  const accountText = (() => {
    const named = connection?.account_name;
    if (named) return named;
    if (!account) return '';
    return isKeyHint(account)
      ? t('settings.connectors.detail.keyEnding', {
          hint: account,
          interpolation: { escapeValue: false },
        })
      : account;
  })();

  // The account as a sentence: the key a pasted-key account was made with
  // ("Connected with the key ending …1c26."), else who signed in.
  const accountSentence = !accountText
    ? ''
    : !connection?.account_name && isKeyHint(account)
      ? t('settings.connectors.wizard.connectedWithKey', {
          hint: account,
          interpolation: { escapeValue: false },
        })
      : mode === 'sync'
        ? accountText
        : t('settings.connectors.wizard.signedInAs', {
            account: accountText,
            interpolation: { escapeValue: false },
          });

  const toolCount = tools.length;
  const summary = useMemo(() => {
    // Never "Connected as ." while the account is unknown: say nothing.
    const accountLine = !account
      ? ''
      : isKeyHint(account)
        ? t('settings.connectors.wizard.connectedWithKey', {
            hint: account,
            interpolation: { escapeValue: false },
          })
        : t('settings.connectors.wizard.doneSummaryNone', {
            account,
            interpolation: { escapeValue: false },
          });
    const sourcesText = t('settings.connectors.wizard.sourcesCount', {
      count: sources.length,
      formatted: formatCount(sources.length),
    });
    const toolsText = t('settings.connectors.wizard.toolsCount', {
      count: toolCount,
      formatted: formatCount(toolCount),
    });
    const countsLine =
      sources.length && toolCount
        ? t('settings.connectors.wizard.doneCounts', {
            sources: sourcesText,
            tools: toolsText,
          })
        : sources.length
          ? t('settings.connectors.wizard.doneSources', {
              sources: sourcesText,
            })
          : toolCount
            ? t('settings.connectors.wizard.doneTools', { tools: toolsText })
            : '';
    // A new account that syncs nothing yet says so; the footer's Sync
    // content is the way on, so the line gives no directions.
    const syncLine =
      mode === 'connect' && canSync && sources.length === 0
        ? t('settings.connectors.wizard.syncLater')
        : '';
    return [accountLine, countsLine, syncLine].filter(Boolean).join(' ');
  }, [account, sources, toolCount, mode, canSync, t]);

  /**
   * Taking over a team's account: the sources that sync from it, and what
   * happens to files the new account can't open.
   */
  const renderReplacing = () =>
    replacedSources.length > 0 && (
      <div className="flex flex-col gap-2 text-sm">
        <p>
          {t('settings.connectors.team.reconnect.sources', {
            count: replacedSources.length,
            formatted: formatCount(replacedSources.length),
          })}
        </p>
        <ul className="text-muted-foreground list-inside list-disc">
          {replacedSources.map((source) => (
            <li key={source.id} className="truncate">
              {source.name}
            </li>
          ))}
        </ul>
        <p className="text-muted-foreground">
          {t('settings.connectors.team.reconnect.dropNote')}
        </p>
      </div>
    );

  const renderSignIn = () => (
    <div className="flex flex-col gap-5">
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {replacing && renderReplacing()}
      {isMcpPreset && mcp.pending && (
        <p className="text-muted-foreground text-sm">
          {t('settings.connectors.wizard.waiting', {
            name,
            interpolation: { escapeValue: false },
          })}
        </p>
      )}
      {isMcpPreset && mcp.blockedUrl && (
        <Button variant="link" size="inline" asChild className="w-fit">
          <a href={mcp.blockedUrl} target="_blank" rel="noopener noreferrer">
            {t('settings.connectors.wizard.openSignIn', {
              name,
              interpolation: { escapeValue: false },
            })}
          </a>
        </Button>
      )}
      {mode !== 'reconnect' && methods.length > 1 && (
        <ToggleGroup
          type="single"
          fill
          value={method}
          onValueChange={(value) =>
            value && setChosenMethod(value as ConnectorAuthKind)
          }
          aria-label={t('settings.connectors.wizard.methodLabel')}
        >
          {methods.map((value) => (
            <ToggleGroupItem key={value} value={value}>
              {value === 'oauth'
                ? t('settings.connectors.wizard.methodOauth', {
                    name,
                    interpolation: { escapeValue: false },
                  })
                : t('settings.connectors.wizard.methodToken')}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
      )}
      {usesOAuth || isMcpPreset || isOpenMcp ? null : (
        <CredentialForm
          connectorKey={connector.key}
          idPrefix={`connect-${connector.key}`}
          fields={connector.credential_fields}
          values={credentials}
          onChange={setCredentials}
        />
      )}
      {urlFields.length > 0 && (
        <CredentialForm
          connectorKey={connectorLocaleKey(connector.key)}
          idPrefix={`connect-${connectorLocaleKey(connector.key)}`}
          fields={urlFields}
          values={urlValues}
          onChange={setUrlValues}
          errors={urlErrors}
        />
      )}
      {canName && (
        <FormField
          label={t('settings.connectors.wizard.accountName')}
          hint={t('settings.connectors.wizard.accountNameHint')}
        >
          <Input
            id="connect-account-name"
            autoComplete="off"
            maxLength={ACCOUNT_NAME_MAX}
            value={accountName}
            onChange={(e) => setAccountName(e.target.value)}
          />
        </FormField>
      )}
    </div>
  );

  const renderSetup = () => (
    <div className="flex flex-col gap-5">
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {duplicate && (
        <Alert variant="warning" data-duplicate-source={duplicate.id}>
          <AlertDescription>
            <p>
              {t('settings.sources.duplicate.message', {
                name: duplicate.name,
                interpolation: { escapeValue: false },
              })}
            </p>
            <DuplicateSourceActions
              source={duplicate}
              onDone={finish}
              onOpen={(source) => {
                onFinished?.();
                close();
                navigate(knowledgeLink({ sourceId: source.id }));
              }}
            />
          </AlertDescription>
        </Alert>
      )}
      {chooseAccount && (
        <FormField label={t('settings.connectors.wizard.account')}>
          <Select
            value={activeConnectionId ?? undefined}
            onValueChange={switchAccount}
          >
            <SelectTrigger size="field" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {serviceAccounts.map((item) => (
                <SelectItem key={item.id} value={item.id}>
                  {item.account_name || item.account_label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FormField>
      )}
      {(offerTools || (askSync && !syncOnly)) && (
        <SettingRows>
          {offerTools && (
            <SettingRow
              label={t('settings.connectors.wizard.addTools', {
                name,
                interpolation: { escapeValue: false },
              })}
              description={t(
                `settings.connectors.wizard.addToolsDescription.${
                  connector.capabilities.includes('write') || wantsWrites
                    ? 'readWrite'
                    : 'read'
                }`,
              )}
              htmlFor={`tools-${connector.key}`}
              alignStart
            >
              <Switch
                id={`tools-${connector.key}`}
                checked={toolsOn}
                onCheckedChange={(checked) => setToolsOn(checked === true)}
              />
            </SettingRow>
          )}
          {offerWrites && (
            <SettingRow
              label={t('settings.connectors.github.writes')}
              description={t('settings.connectors.github.writesDescription')}
              htmlFor={`tools-${connector.key}-writes`}
              alignStart
            >
              <Switch
                id={`tools-${connector.key}-writes`}
                checked={writesOn}
                onCheckedChange={(checked) => setWritesOn(checked === true)}
              />
            </SettingRow>
          )}
          {askSync && !syncOnly && (
            <SettingRow
              label={t('settings.connectors.wizard.syncToKnowledge')}
              description={t(
                'settings.connectors.wizard.syncToKnowledgeDescription',
                { name, interpolation: { escapeValue: false } },
              )}
              htmlFor={`knowledge-${connector.key}`}
              alignStart
            >
              <Switch
                id={`knowledge-${connector.key}`}
                checked={syncOn}
                onCheckedChange={(checked) => toggleSync(checked === true)}
              />
            </SettingRow>
          )}
        </SettingRows>
      )}
      {askSync && syncOnly ? (
        // No gap on the wrapper: a closed Collapsible is still a flex item.
        <div className="flex flex-col">
          <div
            role="radiogroup"
            aria-label={t('settings.connectors.wizard.syncChoice', {
              name,
              interpolation: { escapeValue: false },
            })}
            className="flex flex-col gap-3"
          >
            <OptionCard
              icon={<Database />}
              title={t('settings.connectors.wizard.syncNow')}
              description={t('settings.connectors.wizard.syncNowDescription', {
                name,
                interpolation: { escapeValue: false },
              })}
              selected={syncOn}
              onClick={() => setSyncOn(true)}
            />
            <OptionCard
              icon={<Plug />}
              title={t('settings.connectors.wizard.justConnect')}
              description={t(
                'settings.connectors.wizard.justConnectDescription',
              )}
              selected={!syncOn}
              onClick={() => setSyncOn(false)}
            />
          </div>
          {/* Folded, not dropped, on Just connect: what was typed or picked
              is still there on the way back. */}
          <Collapsible open={syncOn}>
            <div className="flex flex-col gap-5 pt-5">
              <Separator />
              {renderSyncForm()}
            </div>
          </Collapsible>
        </div>
      ) : (
        syncing && renderSyncForm()
      )}
    </div>
  );

  /** What to sync, its name and schedule, and its retrieval settings. */
  const renderSyncForm = () => (
    <>
      {isRepoPicker && activeConnectionId ? (
        <RepoPicker
          key={`${activeConnectionId}-${pickerKey}`}
          connectionId={activeConnectionId}
          token={token}
          value={selectedRepo}
          onChange={(fullName) => {
            setSelectedRepo(fullName);
            if (!nameTouched) setSourceName(fullName);
          }}
          onReconnect={onReconnect}
        />
      ) : isLinearPicker && activeConnectionId ? (
        <LinearPicker
          key={`${activeConnectionId}-${pickerKey}`}
          connectionId={activeConnectionId}
          token={token}
          value={linearSelection}
          onChange={(selection) => {
            setLinearSelection(selection);
            if (!nameTouched) setSourceName(linearSourceName(selection));
          }}
          onReconnect={onReconnect}
        />
      ) : connector.key === 'google_drive' &&
        (connector.picker_client_id || envVar('VITE_GOOGLE_CLIENT_ID')) ? (
        activeConnectionId ? (
          <GoogleDrivePicker
            key={`${activeConnectionId}-${pickerKey}`}
            token={token}
            clientId={connector.picker_client_id}
            connectionId={activeConnectionId}
            onFirstPickName={prefillName}
            onSelectionChange={(fileIds, folderIds = []) => {
              setSelectedFiles(fileIds);
              setSelectedFolders(folderIds);
            }}
            onReconnect={onReconnect}
          />
        ) : null
      ) : PICKER_CONNECTORS.has(connector.key) ? (
        activeConnectionId ? (
          <FilePicker
            key={`${activeConnectionId}-${pickerKey}`}
            provider={connector.key}
            token={token}
            connectionId={activeConnectionId}
            onFirstPickName={prefillName}
            onSelectionChange={(fileIds, folderIds = []) => {
              setSelectedFiles(fileIds);
              setSelectedFolders(folderIds);
            }}
            onReconnect={onReconnect}
          />
        ) : null
      ) : (
        <CredentialForm
          connectorKey={connector.key}
          idPrefix={`sync-${connector.key}`}
          fields={connector.setup_fields}
          values={setupValues}
          onChange={(values) => {
            setSetupValues(values);
            const first = Object.values(values).find(Boolean);
            if (first) prefillName(first);
          }}
        />
      )}
      <div className="grid grid-cols-1 gap-x-4 gap-y-5 sm:grid-cols-2">
        <Input
          label={t('modals.uploadDoc.name')}
          value={sourceName}
          onChange={(e) => {
            setNameTouched(true);
            setSourceName(e.target.value);
          }}
        />
        <FormField label={t('settings.connectors.wizard.syncFrequency')}>
          <Select value={frequency} onValueChange={setFrequency}>
            <SelectTrigger size="field" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {FREQUENCIES.map((value) => (
                <SelectItem key={value} value={value}>
                  {t(`settings.sources.syncFrequency.${value}`)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FormField>
      </div>
      <RetrievalOptions
        variant="create"
        title={t('settings.connectors.wizard.retrievalSettings')}
        value={retrievalOptions}
        onChange={setRetrievalOptions}
        hybridAvailable={hybridAvailable}
        graphRAGAvailable={graphRAGAvailable}
        storeCapabilities={storeCapabilities}
        availableModels={availableModels}
        decision={decision}
        linksAvailable={sourceHasFileLinks(connector.sync_ingestor)}
        // A drive or a bucket holds files that may be scans; a repo's code
        // or a feed's posts do not.
        sourceOcr={
          sourceReadsFiles(connector.sync_ingestor) ? sourceOcr : 'off'
        }
      />
    </>
  );

  const renderDone = () => (
    <div className="flex flex-col gap-5">
      {summary && (
        <Alert variant="success">
          <AlertDescription>{summary}</AlertDescription>
        </Alert>
      )}
      {toolCount > 0 && activeConnectionId && (
        <div>
          <CollapsibleTrigger
            open={toolsOpen}
            onOpenChange={setToolsOpen}
            controls={toolsId}
          >
            {t('settings.connectors.wizard.toolsHeading', {
              count: toolCount,
              formatted: formatCount(toolCount),
            })}
          </CollapsibleTrigger>
          <Collapsible open={toolsOpen} id={toolsId}>
            <div className="flex flex-col gap-3 pt-3">
              {tools.some((tool) => tool.actions.length > 0) && (
                <p className="text-muted-foreground text-sm">
                  {t('settings.connectors.wizard.permissionChanges')}
                </p>
              )}
              {tools.map((tool) => (
                <ToolPermissions
                  key={tool.id}
                  connectionId={activeConnectionId}
                  tool={tool}
                />
              ))}
            </div>
          </Collapsible>
        </div>
      )}
    </div>
  );

  /**
   * The summary's footer follows what happened: a reconnect ends on Done; a
   * new source opens in Knowledge; tools are tried in chat; with nothing
   * synced and no tools, Sync now starts the sync step in place.
   */
  const renderDoneFooter = () => {
    const done = {
      cancelLabel: t('settings.connectors.wizard.done'),
      onCancel: finish,
    };
    if (mode === 'reconnect') return <ModalActions {...done} />;
    const first = sources[0];
    const next = first
      ? {
          label: t('settings.connectors.openInKnowledge'),
          to: knowledgeLink({ sourceId: first.id }),
          onNavigate: openInKnowledge,
        }
      : toolCount > 0
        ? {
            label: t('settings.connectors.wizard.tryInChat'),
            to: '/c/new',
            onNavigate: tryInChat,
          }
        : null;
    if (next)
      return <ModalActions {...done} extra={{ kind: 'link', ...next }} />;
    if (canSync && activeConnectionId)
      return (
        <ModalActions
          {...done}
          extra={{
            kind: 'action',
            label: t('actions.syncNow'),
            icon: ACTIONS.syncNow.icon,
            onClick: syncContent,
          }}
        />
      );
    return <ModalActions {...done} />;
  };

  // The service is in every title, and the setup title stays put while the
  // choice changes.
  const title =
    step === 'signin' && replacing
      ? t('settings.connectors.team.reconnect.title')
      : step === 'signin'
        ? t(
            mode === 'reconnect'
              ? 'settings.connectors.wizard.reconnectTitle'
              : 'settings.connectors.wizard.connectTitle',
            { name, interpolation: { escapeValue: false } },
          )
        : step === 'setup'
          ? t(
              offerTools
                ? 'settings.connectors.wizard.chooseWhatToSetUpFor'
                : 'settings.connectors.wizard.chooseWhatToSyncFrom',
              { name, interpolation: { escapeValue: false } },
            )
          : t('settings.connectors.wizard.doneTitle', {
              name,
              interpolation: { escapeValue: false },
            });

  // Sign-in says what the service does; setup names the account it sets up
  // (unless the first field picks one). A sync-only service's choice also
  // says what the service does, since that is what the choice is about.
  const setupDescription =
    askSync && syncOnly
      ? [connectorDescription(t, connector), accountSentence]
          .filter(Boolean)
          .join(' ')
      : accountSentence;
  // Taking over someone's account says whose it was and who pays from now.
  const replacedBy = connection?.connected_by;
  const description =
    step === 'signin' && replacing
      ? replacedBy
        ? t('settings.connectors.team.reconnect.body', {
            name: replacedBy.label || replacedBy.user_id,
            interpolation: { escapeValue: false },
          })
        : t('settings.connectors.team.reconnect.bodyUnnamed')
      : step === 'signin'
        ? connectorDescription(t, connector)
        : step === 'setup' && !chooseAccount && setupDescription
          ? setupDescription
          : undefined;

  // Cancelling a reconnect a picker asked for goes back to the picker.
  const cancelSignIn = () => {
    serverChoice.reset();
    mcp.cancel();
    if (!resumeAfterReconnect()) close();
  };

  const footer =
    step === 'signin' ? (
      usesOAuth || isMcpPreset || isOpenMcp ? (
        <ModalActions
          cancelLabel={t('cancel')}
          onCancel={cancelSignIn}
          submitLabel={
            replacing
              ? t('settings.connectors.team.reconnect.confirm')
              : isOpenMcp
                ? t(
                    mode === 'reconnect'
                      ? 'settings.connectors.status.reconnect'
                      : 'settings.connectors.status.connect',
                  )
                : t('settings.connectors.wizard.signIn', {
                    name,
                    interpolation: { escapeValue: false },
                  })
          }
          onSubmit={
            isOpenMcp
              ? connectOpenMcp
              : isMcpPreset
                ? () => startMcpSignIn()
                : startSignIn
          }
          pending={
            isOpenMcp ? pending : isMcpPreset && (mcp.pending || pending)
          }
          disabled={!urlValuesReady}
        />
      ) : (
        <ModalActions
          cancelLabel={t('cancel')}
          onCancel={cancelSignIn}
          submitLabel={
            replacing
              ? t('settings.connectors.team.reconnect.confirm')
              : mode === 'reconnect'
                ? t('settings.connectors.status.reconnect')
                : t('settings.connectors.status.connect')
          }
          onSubmit={submitCredentials}
          pending={pending}
          disabled={
            !credentialsComplete(connector.credential_fields, credentials)
          }
        />
      )
    ) : step === 'setup' && mode === 'sync' ? (
      <ModalActions
        cancelLabel={t('cancel')}
        onCancel={close}
        submitLabel={t('modals.uploadDoc.train')}
        onSubmit={addSource}
        pending={pending}
        disabled={!canAddSource}
      />
    ) : step === 'setup' ? (
      // The account exists: nothing to skip, one submit named by what it does.
      <Button
        place="footer"
        type="button"
        onClick={addSource}
        loading={pending}
        disabled={!canAddSource}
      >
        {syncing
          ? t('modals.uploadDoc.train')
          : t('settings.connectors.wizard.finishSetup')}
      </Button>
    ) : (
      renderDoneFooter()
    );

  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (open) return;
        serverChoice.reset();
        mcp.cancel();
        if (step === 'done') finish();
        else close();
      }}
      title={title}
      description={description}
      leading={
        <Avatar size="xl" shape="square" variant="icon">
          <ConnectorIcon icon={connector.icon} className="size-7" />
        </Avatar>
      }
      size="lg"
      footer={footer}
    >
      {serverChoice.dialog}
      {step === 'signin' && renderSignIn()}
      {step === 'setup' && renderSetup()}
      {step === 'done' && renderDone()}
    </Modal>
  );
}
