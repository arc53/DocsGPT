import { useCallback, useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { baseURL } from '../api/client';
import connectorsService from '../api/services/connectorsService';
import userService from '../api/services/userService';
import { ACTIONS } from '../components/ui/actions';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Collapsible, CollapsibleTrigger } from '../components/ui/collapsible';
import { Card } from '../components/ui/card';
import { Input } from '../components/ui/input';
import { FormField } from '../components/ui/form-field';
import { Label } from '../components/ui/label';
import { ListRow, ListRows } from '../components/ui/list-row';
import { RadioGroup, RadioGroupItem } from '../components/ui/radio-group';
import { SectionHeader } from '../components/ui/section-header';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import { Modal, ModalActions } from '../components/ui/modal';
import { formatCount } from '../utils/dateTimeUtils';
import McpTransportField from '../connectors/McpTransportField';
import {
  connectionErrorCode,
  connectionErrorMessage,
  suggestsSse,
} from '../connectors/connectionErrors';
import useMcpOAuth, { type McpOAuthRefusal } from '../connectors/useMcpOAuth';
import useMcpServerChoice, {
  type McpServerChoice,
} from '../connectors/useMcpServerChoice';
import { selectCanCreateHere, selectInTeam } from '../settings/workspaceAccess';
import {
  roleAtLeast,
  selectWorkspaceRoleOrNull,
} from '../workspace/workspaceSlice';
import useLeaveForPersonal from './useLeaveForPersonal';

/**
 * A test result, or the OAuth handshake's progress: `waiting` while the
 * sign-in runs (info), `popupBlocked` when the browser stopped the sign-in
 * window (warning, with a link to open it by hand).
 */
type TestResult = {
  success: boolean;
  message: string;
  status?: string;
  notice?: 'waiting' | 'popupBlocked';
  authorization_url?: string;
  tools?: { name: string; description?: string }[];
  tools_count?: number;
  /** The server advises choosing the SSE transport. */
  trySse?: boolean;
};

const NOTICE_VARIANT = { waiting: 'info', popupBlocked: 'warning' } as const;

/**
 * Who signs in to a new sign-in (OAuth) server added in a team: each person
 * with their own account (a tool that keeps no sign-in), or the team once,
 * with the Admin's account (the team's connection, naming them).
 */
type TeamSignIn = 'member' | 'team';

/**
 * A team or personal save names the exact connection for the
 * summary. A tool on each person's own sign-in has no team connection.
 */
export type McpSaved = {
  connectionId: string | null;
  personalAction?: McpServerChoice['on_duplicate'];
};

interface MCPServerModalProps {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  /**
   * The server to reconnect or the preset to add. A team's sign-in being
   * reconnected from its connection carries `owner: 'team'` and its
   * `connection_id`, and no tool `id`.
   */
  server?: any;
  /** Called with the saved server's tool id once it is saved. */
  onServerSaved: (toolId?: string, saved?: McpSaved) => void;
}

/**
 * The origin (scheme, host, port) of a URL, or '' while it doesn't parse.
 * Saved secrets follow the origin, like the server's rule: the same host over
 * http would send them in cleartext, and another port can be another service.
 */
function originOf(url: string): string {
  try {
    return new URL(url.trim()).origin.toLowerCase();
  } catch {
    return '';
  }
}

// The saved secret each auth type keeps, named for the host-change notice.
// Basic has no name: the server clears its username with the password, so
// its notice names both.
const SECRET_FIELDS: Record<string, { field: string; nameKey: string | null }> =
  {
    api_key: { field: 'api_key', nameKey: 'apiKey' },
    bearer: { field: 'bearer_token', nameKey: 'bearer' },
    basic: { field: 'password', nameKey: null },
  };

export default function MCPServerModal({
  modalState,
  setModalState,
  server,
  onServerSaved,
}: MCPServerModalProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  // The sign-in (OAuth) handshake: the same one the connector wizard runs.
  const oauth = useMcpOAuth();

  // In a team a new server may sign in (OAuth): on each person's own
  // account (Editors and up) or once for the team (Admins). A team server
  // saved without sign-in keeps its kind; a server that signs in keeps its
  // value shown.
  const inTeam = useSelector(selectInTeam);
  const canCreate = useSelector(selectCanCreateHere);
  const role = useSelector(selectWorkspaceRoleOrNull);
  const isTeamAdmin = inTeam && roleAtLeast(role, 'admin');
  const isNewServer = !server?.id;
  const serverChoice = useMcpServerChoice(isNewServer && !inTeam);
  const [signInChoice, setSignInChoice] = useState<McpServerChoice>();
  const offerOAuth =
    !inTeam || server?.auth_type === 'oauth' || (isNewServer && canCreate);
  // The team's own sign-in, reconnected from its connection.
  const teamReconnectId =
    server?.owner === 'team' && typeof server?.connection_id === 'string'
      ? (server.connection_id as string)
      : null;
  const [teamSignIn, setTeamSignIn] = useState<TeamSignIn>('member');
  const leaveForPersonal = useLeaveForPersonal();
  // The adder has no sign-in of their own to the server yet.
  const [personalFirst, setPersonalFirst] = useState(false);
  const authTypes = [
    { label: t('settings.tools.mcp.authTypes.none'), value: 'none' },
    { label: t('settings.tools.mcp.authTypes.apiKey'), value: 'api_key' },
    { label: t('settings.tools.mcp.authTypes.bearer'), value: 'bearer' },
    { label: t('settings.tools.mcp.authTypes.basic'), value: 'basic' },
    ...(offerOAuth
      ? [{ label: t('settings.tools.mcp.authTypes.oauth'), value: 'oauth' }]
      : []),
  ];

  const [formData, setFormData] = useState({
    name: server?.displayName || t('settings.tools.mcp.defaultServerName'),
    server_url: server?.server_url || '',
    transport_type: server?.transport_type || 'auto',
    auth_type: server?.auth_type || 'none',
    api_key: '',
    header_name: server?.api_key_header || '',
    bearer_token: '',
    username: '',
    password: '',
    timeout: server?.timeout || 30,
    oauth_scopes: server?.oauth_scopes || '',
    oauth_task_id: '',
  });

  const [loading, setLoading] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<TestResult | null>(null);
  const [discoveredTools, setDiscoveredTools] = useState<
    { name: string; description?: string }[]
  >([]);
  const [errors, setErrors] = useState<{ [key: string]: string }>({});
  // A new sign-in server in a team asks who signs in; only an Admin may
  // sign in for the team, so anyone else adds it for each person.
  const asksWhoSignsIn =
    inTeam && isNewServer && !teamReconnectId && formData.auth_type === 'oauth';
  const memberMode =
    asksWhoSignsIn && (teamSignIn === 'member' || !isTeamAdmin);
  const teamMode =
    !!teamReconnectId ||
    (asksWhoSignsIn && teamSignIn === 'team' && isTeamAdmin);
  // The failed save came with the server's advice to choose SSE.
  const [saveTrySse, setSaveTrySse] = useState(false);
  const [saveActive, setSaveActive] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const advancedId = useId();
  // A timeout error opens the section so the message is never hidden.
  const advancedOpen = showAdvanced || !!errors.timeout;

  // A tool shared with the caller (an editor reconnecting the owner's
  // server): its saved secrets stay hidden and a new entry replaces them.
  const isShared = !!server?.access && server.access !== 'owner';
  // Only the owner can change or re-run an OAuth server's sign-in (the tokens
  // are theirs), so the modal is read-only for a teammate. The Tools menu
  // doesn't offer it to them; this guards any other way in.
  const oauthOwnerOnly = isShared && server?.auth_type === 'oauth';
  const savedSecret = SECRET_FIELDS[formData.auth_type];
  const hasSavedSecret =
    !!server?.has_encrypted_credentials &&
    !!savedSecret &&
    formData.auth_type === server?.auth_type;
  // The server clears the saved secret when the origin changes, so the key
  // can't be pointed at another server, port or plain http.
  const serverChanged =
    hasSavedSecret &&
    originOf(formData.server_url) !== originOf(server?.server_url || '');
  const keepSavedSecret = hasSavedSecret && !serverChanged;

  const resetConnection = useCallback(() => {
    serverChoice.reset();
    oauth.cancel();
    setSignInChoice(undefined);
    setSaveActive(false);
    setLoading(false);
    setTesting(false);
    setTestResult(null);
    setDiscoveredTools([]);
  }, [serverChoice.reset, oauth.cancel]);

  useEffect(resetConnection, [
    modalState,
    server?.id,
    server?.server_url,
    server?.transport_type,
    server?.auth_type,
    inTeam,
    resetConnection,
  ]);

  useEffect(() => {
    if (modalState === 'ACTIVE' && server) {
      const oauthScopes = Array.isArray(server.oauth_scopes)
        ? server.oauth_scopes.join(', ')
        : server.oauth_scopes || '';
      setFormData({
        name: server.displayName || t('settings.tools.mcp.defaultServerName'),
        server_url: server.server_url || '',
        transport_type: server.transport_type || 'auto',
        auth_type: server.auth_type || 'none',
        api_key: '',
        header_name: server.api_key_header || '',
        bearer_token: '',
        username: '',
        password: '',
        timeout: server.timeout || 30,
        oauth_scopes: oauthScopes,
        oauth_task_id: '',
      });
      setErrors({});
      setTestResult(null);
      setDiscoveredTools([]);
      setSaveActive(false);
      setTeamSignIn('member');
      setPersonalFirst(false);
    }
  }, [modalState, server]);

  const resetForm = () => {
    // Stops a sign-in still running, on the server too.
    resetConnection();
    setFormData({
      name: t('settings.tools.mcp.defaultServerName'),
      server_url: '',
      transport_type: 'auto',
      auth_type: 'none',
      api_key: '',
      header_name: '',
      bearer_token: '',
      username: '',
      password: '',
      timeout: 30,
      oauth_scopes: '',
      oauth_task_id: '',
    });
    setErrors({});
    setTeamSignIn('member');
    setPersonalFirst(false);
  };

  // A sign-in for one choice is never saved under the other.
  const pickTeamSignIn = (value: string) => {
    if (value !== 'member' && value !== 'team') return;
    resetConnection();
    setTeamSignIn(value);
    setErrors((prev) => ({ ...prev, general: '' }));
    setPersonalFirst(false);
  };

  // `owner: 'team'` signs in for the header's team (an Admin), and names
  // the team's connection when it is the one being reconnected.
  const teamOwner = () =>
    teamMode
      ? {
          owner: 'team' as const,
          ...(teamReconnectId && { connection_id: teamReconnectId }),
        }
      : {};

  const validateForm = () => {
    const requiredFields: { [key: string]: boolean } = {
      name: !formData.name.trim(),
      server_url: !formData.server_url.trim(),
    };

    const authFieldChecks: { [key: string]: () => void } = {
      api_key: () => {
        if (!formData.api_key.trim() && !keepSavedSecret)
          newErrors.api_key = t('settings.tools.mcp.errors.apiKeyRequired');
      },
      bearer: () => {
        if (!formData.bearer_token.trim() && !keepSavedSecret)
          newErrors.bearer_token = t('settings.tools.mcp.errors.tokenRequired');
      },
      // The username is saved with the password and never sent back: an
      // empty one keeps the saved one, as the password does.
      basic: () => {
        if (!formData.username.trim() && !keepSavedSecret)
          newErrors.username = t('settings.tools.mcp.errors.usernameRequired');
        if (!formData.password.trim() && !keepSavedSecret)
          newErrors.password = t('settings.tools.mcp.errors.passwordRequired');
      },
    };

    const newErrors: { [key: string]: string } = {};
    Object.entries(requiredFields).forEach(([field, isEmpty]) => {
      if (isEmpty)
        newErrors[field] = t(
          `settings.tools.mcp.errors.${field === 'name' ? 'nameRequired' : 'urlRequired'}`,
        );
    });

    if (formData.server_url.trim()) {
      try {
        new URL(formData.server_url);
      } catch {
        newErrors.server_url = t('settings.tools.mcp.errors.invalidUrl');
      }
    }

    const timeoutValue = formData.timeout === '' ? 30 : formData.timeout;
    if (
      typeof timeoutValue === 'number' &&
      (timeoutValue < 1 || timeoutValue > 300)
    )
      newErrors.timeout = t('settings.tools.mcp.errors.timeoutRange');

    if (authFieldChecks[formData.auth_type])
      authFieldChecks[formData.auth_type]();

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleInputChange = (name: string, value: string | number) => {
    // Never use a test result, choice or sign-in for a different configuration.
    const needsTest = name !== 'name' || loading;
    if (needsTest) resetConnection();
    setFormData((prev) => ({
      ...prev,
      [name]: value,
      ...(needsTest && { oauth_task_id: '' }),
    }));
    if (errors[name]) {
      setErrors((prev) => ({ ...prev, [name]: '' }));
    }
    setTestResult(null);
  };

  const buildToolConfig = () => {
    const config: any = {
      server_url: formData.server_url.trim(),
      transport_type: formData.transport_type,
      auth_type: formData.auth_type,
      timeout: formData.timeout === '' ? 30 : formData.timeout,
    };

    if (formData.auth_type === 'api_key') {
      config.api_key = formData.api_key.trim();
      // The header name can be encrypted with the saved key. Omit a blank
      // field on reconnect so the server keeps the account's actual header.
      const header = formData.header_name.trim();
      if (header || !keepSavedSecret) {
        config.api_key_header = header || 'X-API-Key';
      }
    } else if (formData.auth_type === 'bearer') {
      config.bearer_token = formData.bearer_token.trim();
    } else if (formData.auth_type === 'basic') {
      config.username = formData.username.trim();
      // Spaces can be part of a password: send it as typed. Spaces alone
      // count as empty, which keeps the saved password.
      config.password = formData.password.trim() ? formData.password : '';
    } else if (formData.auth_type === 'oauth') {
      config.oauth_scopes = formData.oauth_scopes
        .split(',')
        .map((s: string) => s.trim())
        .filter(Boolean);
      config.oauth_task_id = formData.oauth_task_id.trim();
      config.redirect_uri = `${baseURL.replace(/\/$/, '')}/api/mcp_server/callback`;
    }
    return config;
  };

  // A refused test (a team's sign-in it already holds, say) in the app's
  // words; any other refusal in the server's.
  const refusalMessage = ({ body, status }: McpOAuthRefusal): string =>
    connectionErrorCode(body)
      ? connectionErrorMessage(t, body, { status })
      : typeof body.message === 'string'
        ? body.message
        : '';

  /**
   * Signs in to the server over OAuth. Runs inside the Test click, before
   * anything is awaited, so the sign-in window opens as part of the click.
   */
  const signIn = (choice?: McpServerChoice) => {
    const current = serverChoice.begin();
    const config = { ...buildToolConfig(), oauth_task_id: '' };
    setSignInChoice(undefined);
    setSaveActive(false);
    oauth.start(
      config,
      {
        onDone: ({ taskId, tools, message }) => {
          if (!current()) return;
          setSignInChoice(choice);
          setTestResult(
            taskId
              ? {
                  success: true,
                  status: 'completed',
                  message: t('settings.tools.mcp.oauthCompleted'),
                }
              : { success: true, message: message ?? '' },
          );
          if (tools) setDiscoveredTools(tools);
          setFormData((prev) => ({ ...prev, oauth_task_id: taskId ?? '' }));
          setSaveActive(true);
        },
        onError: (message, refusal, trySse) => {
          if (!current()) return;
          if (serverChoice.offer(refusal, config.server_url, signIn)) return;
          setTestResult({
            success: false,
            message: refusal
              ? refusalMessage(refusal)
              : message || t('settings.tools.mcp.errors.testFailed'),
            trySse,
          });
          setSaveActive(false);
        },
      },
      // The id lets the server test with the saved settings.
      { ...(server?.id && { id: server.id }), ...teamOwner(), ...choice },
    );
  };

  const testConnection = async () => {
    if (!validateForm()) return;
    setTestResult(null);
    setDiscoveredTools([]);
    if (formData.auth_type === 'oauth') {
      signIn();
      return;
    }
    oauth.cancel();
    const current = serverChoice.begin();
    setTesting(true);
    setSaveActive(false);
    try {
      const config = buildToolConfig();
      // The id lets the server test with the saved secret left empty.
      const response = await userService.testMCPConnection(
        { config, ...(server?.id && { id: server.id }), ...teamOwner() },
        token,
      );
      const result = await response.json();
      if (!current()) return;
      setTestResult(
        connectionErrorCode(result)
          ? {
              success: false,
              message: refusalMessage({
                body: result,
                status: response.status,
              }),
            }
          : { ...result, trySse: suggestsSse(result) },
      );
      if (result.success && result.tools && Array.isArray(result.tools)) {
        setDiscoveredTools(result.tools);
      }
      setSaveActive(result.success === true);
    } catch {
      if (!current()) return;
      setTestResult({
        success: false,
        message: t('settings.tools.mcp.errors.testFailed'),
      });
      setSaveActive(false);
    } finally {
      if (current()) setTesting(false);
    }
  };

  // A team's tool on each person's own sign-in keeps no sign-in: the
  // server reads its actions with the adder's own (made in Personal).
  const saveForEachPerson = async () => {
    const result = await connectorsService.createMemberTool(
      {
        connector_key: 'custom_mcp',
        server_url: formData.server_url.trim(),
        transport_type: formData.transport_type,
        displayName: formData.name.trim(),
      },
      token,
    );
    if (result?.success && result.id) {
      onServerSaved(result.id, { connectionId: null });
      setModalState('INACTIVE');
      resetForm();
      return;
    }
    setPersonalFirst(connectionErrorCode(result) === 'connect_personal_first');
    setSaveTrySse(suggestsSse(result));
    setErrors({
      general: connectionErrorMessage(t, result, {
        fallback: t('settings.tools.mcp.errors.saveFailed'),
      }),
    });
  };

  const handleSave = async (choice?: McpServerChoice) => {
    if (!validateForm()) return;
    const current = serverChoice.begin();
    setLoading(true);
    setPersonalFirst(false);
    setSaveTrySse(false);
    try {
      if (memberMode) {
        await saveForEachPerson();
        return;
      }
      const config = buildToolConfig();
      const serverData = {
        displayName: formData.name,
        config,
        ...(choice?.on_duplicate !== 'update' && { status: true }),
        ...(server?.id && { id: server.id }),
        ...teamOwner(),
        ...choice,
      };

      const response = await userService.saveMCPServer(serverData, token);
      const result = await response.json();
      if (!current()) return;
      if (
        serverChoice.offer(
          { status: response.status, body: result },
          config.server_url,
          config.auth_type === 'oauth' ? signIn : handleSave,
        )
      )
        return;

      if (response.ok && result.success) {
        setTestResult({
          success: true,
          message: result.message,
        });
        const personalAction =
          inTeam || teamMode
            ? undefined
            : (choice?.on_duplicate ?? (server?.id ? 'update' : 'create'));
        onServerSaved(
          typeof result.id === 'string' ? result.id : undefined,
          teamMode || personalAction
            ? {
                ...(personalAction && { personalAction }),
                connectionId:
                  typeof result.connection_id === 'string'
                    ? result.connection_id
                    : null,
              }
            : undefined,
        );
        setModalState('INACTIVE');
        resetForm();
      } else {
        setSaveTrySse(suggestsSse(result));
        setErrors({
          general: connectionErrorMessage(t, result, {
            status: response.status,
            fallback: t('settings.tools.mcp.errors.saveFailed'),
          }),
        });
      }
    } catch {
      if (!current()) return;
      setErrors({ general: t('settings.tools.mcp.errors.saveFailed') });
    } finally {
      if (current()) setLoading(false);
    }
  };

  // While a sign-in runs, its progress: the wait, or a blocked window with
  // the link to open it by hand.
  const oauthNotice: TestResult | null = !oauth.pending
    ? null
    : oauth.blockedUrl
      ? {
          success: false,
          notice: 'popupBlocked',
          message: t('settings.tools.mcp.oauthPopupBlocked'),
          authorization_url: oauth.blockedUrl,
        }
      : oauth.awaiting
        ? {
            success: false,
            notice: 'waiting',
            message: t('settings.tools.mcp.oauthInProgress'),
          }
        : null;
  const shownResult = oauthNotice ?? testResult;

  // Advice under a failed connection, naming the picker as it is labelled.
  // Gone once another transport is picked.
  const sseHint = formData.transport_type === 'auto' && (
    <p>
      {t('settings.tools.mcp.sseHint', {
        interpolation: { escapeValue: false },
        section: t('settings.tools.mcp.advanced'),
        field: t('settings.tools.mcp.transport'),
        option: t('settings.tools.mcp.transports.sse'),
      })}
    </p>
  );

  const renderAuthFields = () => {
    switch (formData.auth_type) {
      case 'api_key':
        return (
          <div className="flex flex-col gap-5">
            <FormField
              label={t('settings.tools.mcp.authTypes.apiKey')}
              required
              error={errors.api_key}
              hint={
                keepSavedSecret
                  ? t('settings.tools.mcp.savedKeyHint')
                  : undefined
              }
            >
              <Input
                type="password"
                autoComplete="off"
                value={formData.api_key}
                onChange={(e) => handleInputChange('api_key', e.target.value)}
                placeholder={t('settings.tools.mcp.placeholders.apiKey')}
              />
            </FormField>
            <FormField label={t('settings.tools.mcp.headerName')}>
              <Input
                type="text"
                value={formData.header_name}
                onChange={(e) =>
                  handleInputChange('header_name', e.target.value)
                }
                placeholder={
                  keepSavedSecret
                    ? t('settings.tools.mcp.placeholders.savedHeader')
                    : t('settings.tools.mcp.placeholders.apiKeyHeader')
                }
              />
            </FormField>
          </div>
        );
      case 'bearer':
        return (
          <FormField
            label={t('settings.tools.mcp.authTypes.bearer')}
            required
            error={errors.bearer_token}
            hint={
              keepSavedSecret ? t('settings.tools.mcp.savedKeyHint') : undefined
            }
          >
            <Input
              type="password"
              autoComplete="off"
              value={formData.bearer_token}
              onChange={(e) =>
                handleInputChange('bearer_token', e.target.value)
              }
              placeholder={t('settings.tools.mcp.placeholders.bearerToken')}
            />
          </FormField>
        );
      case 'basic':
        return (
          <div className="flex flex-col gap-5">
            <FormField
              label={t('settings.tools.mcp.username')}
              required
              error={errors.username}
              hint={
                keepSavedSecret
                  ? t('settings.tools.mcp.savedUsernameHint')
                  : undefined
              }
            >
              <Input
                type="text"
                value={formData.username}
                onChange={(e) => handleInputChange('username', e.target.value)}
                placeholder={t('settings.tools.mcp.placeholders.username')}
              />
            </FormField>
            <FormField
              label={t('settings.tools.mcp.password')}
              required
              error={errors.password}
              hint={
                keepSavedSecret
                  ? t('settings.tools.mcp.savedPasswordHint')
                  : undefined
              }
            >
              <Input
                type="password"
                value={formData.password}
                onChange={(e) => handleInputChange('password', e.target.value)}
                placeholder={t('settings.tools.mcp.placeholders.password')}
              />
            </FormField>
          </div>
        );
      default:
        return null;
    }
  };

  return (
    <Modal
      longForm
      open={modalState === 'ACTIVE'}
      onOpenChange={(o) => {
        if (!o) {
          setModalState('INACTIVE');
          resetForm();
        }
      }}
      title={
        server?.id
          ? t('settings.tools.mcp.reconnectServer')
          : server?.preset
            ? t('settings.connectors.wizard.connectTitle', {
                name: server.displayName,
                interpolation: { escapeValue: false },
              })
            : t('settings.tools.mcp.addServer')
      }
      description={
        isShared
          ? t('settings.tools.mcp.sharedByEditor', {
              interpolation: { escapeValue: false },
              owner: server.owner_label || t('settings.tools.mcp.aTeammate'),
            })
          : undefined
      }
      size="lg"
      footer={
        <ModalActions
          // Each person's own sign-in is tested when they sign in.
          extra={
            oauthOwnerOnly || memberMode
              ? undefined
              : {
                  kind: 'action',
                  label: t('settings.tools.mcp.test'),
                  icon: ACTIONS.test.icon,
                  onClick: testConnection,
                  disabled: loading,
                  loading: testing || oauth.pending,
                }
          }
          cancelLabel={t('settings.tools.mcp.cancel')}
          onCancel={() => {
            setModalState('INACTIVE');
            resetForm();
          }}
          submitLabel={t('settings.tools.mcp.save')}
          onSubmit={() => handleSave(signInChoice)}
          pending={loading}
          disabled={memberMode ? false : !saveActive || oauthOwnerOnly}
        />
      }
    >
      {serverChoice.dialog}
      <div className="flex flex-col gap-5">
        {errors.general && (
          <Alert variant={personalFirst ? 'warning' : 'destructive'}>
            <AlertDescription>
              <p>
                {errors.general}
                {/* The adder signs in to the server in Personal, where the
                    form opens again with it filled in. */}
                {personalFirst ? (
                  <>
                    {' '}
                    <AlertAction
                      onClick={() => {
                        const newMcpServer = {
                          displayName: formData.name.trim(),
                          server_url: formData.server_url.trim(),
                          transport_type: formData.transport_type,
                          auth_type: 'oauth',
                          oauth_scopes: formData.oauth_scopes,
                        };
                        setModalState('INACTIVE');
                        resetForm();
                        leaveForPersonal('/settings/tools', { newMcpServer });
                      }}
                    >
                      {t('settings.tools.mcp.team.signInInPersonal')}
                    </AlertAction>
                  </>
                ) : null}
              </p>
              {saveTrySse && sseHint}
            </AlertDescription>
          </Alert>
        )}
        {!server?.preset && (
          <Alert variant="warning" role="note">
            <AlertDescription>
              {t('settings.connectors.unverified')}
            </AlertDescription>
          </Alert>
        )}
        {isShared && (
          <Alert variant="info" role="note">
            <AlertDescription>
              {t('settings.tools.mcp.sharedCredentialsNotice')}
              {oauthOwnerOnly &&
                ` ${t('settings.tools.mcp.sharedOAuthOwnerOnly')}`}
            </AlertDescription>
          </Alert>
        )}
        <FormField
          label={t('settings.tools.mcp.serverName')}
          required
          error={errors.name}
        >
          <Input
            type="text"
            value={formData.name}
            onChange={(e) => handleInputChange('name', e.target.value)}
          />
        </FormField>

        <FormField
          label={t('settings.tools.mcp.serverUrl')}
          required
          error={errors.server_url}
        >
          <Input
            type="text"
            value={formData.server_url}
            onChange={(e) => handleInputChange('server_url', e.target.value)}
            placeholder="https://example.com/mcp"
            disabled={oauthOwnerOnly}
          />
        </FormField>
        {serverChanged && (
          <Alert variant="warning">
            <AlertDescription>
              {savedSecret.nameKey
                ? t('settings.tools.mcp.serverChangedNotice', {
                    interpolation: { escapeValue: false },
                    credential: t(
                      `settings.tools.mcp.credentialNames.${savedSecret.nameKey}`,
                    ),
                  })
                : t('settings.tools.mcp.serverChangedNoticeBasic')}
            </AlertDescription>
          </Alert>
        )}

        <FormField
          label={t('settings.tools.mcp.authType')}
          hint={
            offerOAuth
              ? undefined
              : t('settings.tools.mcp.team.oauthNewServerOnly')
          }
        >
          <Select
            value={formData.auth_type}
            onValueChange={(v) => handleInputChange('auth_type', v)}
            disabled={oauthOwnerOnly}
          >
            <SelectTrigger size="field" className="w-full">
              <SelectValue placeholder={t('settings.tools.mcp.authType')} />
            </SelectTrigger>
            <SelectContent>
              {authTypes.map((type) => (
                <SelectItem key={type.value} value={type.value}>
                  {type.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FormField>

        {renderAuthFields()}

        {asksWhoSignsIn &&
          (isTeamAdmin ? (
            <RadioGroup
              value={teamSignIn}
              onValueChange={pickTeamSignIn}
              aria-label={t('settings.tools.mcp.team.whoSignsIn')}
            >
              {(['member', 'team'] as const).map((option) => {
                const id = `mcp-team-sign-in-${option}`;
                const key = option === 'member' ? 'eachPerson' : 'teamOnce';
                return (
                  <div key={option} className="flex items-start gap-3">
                    <RadioGroupItem
                      id={id}
                      value={option}
                      aria-describedby={`${id}-hint`}
                      className="mt-0.5"
                    />
                    <div className="flex min-w-0 flex-col gap-1">
                      <Label htmlFor={id}>
                        {t(`settings.tools.mcp.team.${key}`)}
                      </Label>
                      <p
                        id={`${id}-hint`}
                        className="text-muted-foreground text-sm"
                      >
                        {t(`settings.tools.mcp.team.${key}Hint`)}
                      </p>
                    </div>
                  </div>
                );
              })}
            </RadioGroup>
          ) : (
            <Alert variant="info" role="note">
              <AlertDescription>
                {t('settings.tools.mcp.team.eachPersonHint')}
              </AlertDescription>
            </Alert>
          ))}

        {/* Each person's sign-in owns its scopes and timeout. The
            transport belongs to the server in either sharing mode. */}
        <div>
          <CollapsibleTrigger
            open={advancedOpen}
            onOpenChange={() => setShowAdvanced((open) => !open)}
            controls={advancedId}
            chevron="sm"
          >
            <span>{t('settings.tools.mcp.advanced')}</span>
          </CollapsibleTrigger>
          <Collapsible open={advancedOpen} id={advancedId}>
            <div className="flex flex-col gap-5 pt-5">
              <McpTransportField
                value={formData.transport_type}
                onChange={(value) => handleInputChange('transport_type', value)}
                disabled={oauthOwnerOnly}
              />
              {!memberMode && formData.auth_type === 'oauth' && (
                <FormField
                  label={t('settings.tools.mcp.placeholders.oauthScopes')}
                >
                  <Input
                    type="text"
                    value={formData.oauth_scopes}
                    onChange={(e) =>
                      handleInputChange('oauth_scopes', e.target.value)
                    }
                    placeholder="read, write"
                    disabled={oauthOwnerOnly}
                  />
                </FormField>
              )}
              {!memberMode && (
                <FormField
                  label={t('settings.tools.mcp.timeout')}
                  error={errors.timeout}
                >
                  <Input
                    type="number"
                    value={formData.timeout}
                    onChange={(e) => {
                      const value = e.target.value;
                      if (value === '') {
                        handleInputChange('timeout', '');
                      } else {
                        const numValue = parseInt(value);
                        if (!isNaN(numValue) && numValue >= 1) {
                          handleInputChange('timeout', numValue);
                        }
                      }
                    }}
                    placeholder="30"
                    min={1}
                    max={300}
                    disabled={oauthOwnerOnly}
                  />
                </FormField>
              )}
            </div>
          </Collapsible>
        </div>
        {shownResult && (
          <Alert
            variant={
              shownResult.notice
                ? NOTICE_VARIANT[shownResult.notice]
                : shownResult.success
                  ? 'success'
                  : 'destructive'
            }
          >
            <AlertDescription>
              <p>
                {shownResult.message}
                {shownResult.authorization_url && (
                  <>
                    {' '}
                    <AlertAction asChild>
                      <a
                        href={shownResult.authorization_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        onClick={(e) => {
                          e.preventDefault();
                          oauth.openBlocked();
                        }}
                      >
                        {t('settings.tools.mcp.openAuthPage')}
                      </a>
                    </AlertAction>
                  </>
                )}
              </p>
              {shownResult.trySse && sseHint}
            </AlertDescription>
          </Alert>
        )}

        {discoveredTools.length > 0 && testResult?.success && (
          <div className="flex flex-col gap-2">
            <SectionHeader
              as="h3"
              size="xs"
              title={t('settings.tools.mcp.discoveredTools', {
                count: discoveredTools.length,
                formatted: formatCount(discoveredTools.length),
              })}
            />
            <Card padding="none" className="overflow-hidden">
              <ListRows>
                {discoveredTools.map((tool) => (
                  <ListRow
                    key={tool.name}
                    title={tool.name}
                    description={tool.description}
                  />
                ))}
              </ListRows>
            </Card>
          </div>
        )}
        {!saveActive && !oauthOwnerOnly && !memberMode && (
          <p className="text-muted-foreground text-xs">
            {t('settings.tools.mcp.testBeforeSave')}
          </p>
        )}
      </div>
    </Modal>
  );
}
