import { Plus, Upload } from 'lucide-react';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import ConfigFields, { shouldShowField } from '../components/ConfigFields';
import ViewOnlyNotice from '../components/ViewOnlyNotice';
import ToolActions from './ToolActions';
import UnsavedChangesDialog from '../components/UnsavedChangesDialog';
import { Alert, AlertDescription } from '../components/ui/alert';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { EmptyState } from '../components/ui/empty-state';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { SectionHeader } from '../components/ui/section-header';
import {
  ApiParameters,
  bodyValue,
  BuiltInParameters,
  needsValue,
} from './ToolParameters';
import AddActionModal from '../modals/AddActionModal';
import ConfirmationModal from '../modals/ConfirmationModal';
import type { ActionPermission } from '../connectors/types';
import McpTransportField from '../connectors/McpTransportField';
import ToolIcon from '../components/ToolIcon';
import { ActionBar, ActionBarTitle } from '../components/ui/action-bar';
import type { MenuOption } from '../components/ui/dropdown-menu';
import { Card } from '../components/ui/card';
import { SettingRow } from '../components/ui/setting-row';
import ImportSpecModal from '../modals/ImportSpecModal';
import { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import { can, isOwner } from '../utils/accessUtils';
import { canFixToolValues, isSharedOAuthMcp } from '../utils/toolUtils';
import { areObjectsEqual } from '../utils/objectUtils';
import { APIActionType, APIToolType, UserToolType } from './types';

const BODY_TYPE_HINT_KEYS: Record<string, string> = {
  'application/json': 'json',
  'application/x-www-form-urlencoded': 'formUrlencoded',
  'multipart/form-data': 'multipart',
  'text/plain': 'text',
  'application/xml': 'xml',
  'application/octet-stream': 'octetStream',
};

/**
 * What the caller may change on the open tool (`utils/accessUtils` `can`):
 * `canEdit` covers the name and the actions, `canEditCredentials` the
 * secrets, URLs and header / query values, and `canFixValues` whether a
 * parameter is filled by the AI or fixed, and its fixed value.
 */
const ToolAccessContext = React.createContext({
  canEdit: true,
  canEditCredentials: true,
  canFixValues: true,
});

type Permissioned = { active: boolean; require_approval?: boolean };

/** The action with `permission` written onto its `active` / `require_approval`. */
function withPermission<T extends Permissioned>(
  action: T,
  permission: ActionPermission,
): T {
  return {
    ...action,
    active: permission !== 'off',
    require_approval: permission === 'ask',
  };
}

/** Maps a body content type to its hint's locale key suffix (JSON by default). */
function bodyTypeHintKey(contentType?: string): string {
  return BODY_TYPE_HINT_KEYS[contentType || 'application/json'] ?? 'json';
}

export default function ToolConfig({
  tool,
  setTool,
  handleGoBack,
  menuOptions = [],
}: {
  tool: UserToolType | APIToolType;
  setTool: (tool: UserToolType | APIToolType) => void;
  handleGoBack: () => void;
  /** The tool's ⋯ (its tile's menu less Edit / View), last in the crumb row. */
  menuOptions?: MenuOption[];
}) {
  const token = useSelector(selectToken);
  const configRequirements = React.useMemo(
    () => tool.configRequirements ?? {},
    [tool.configRequirements],
  );
  const [configValues, setConfigValues] = React.useState<{
    [key: string]: any;
  }>(() => {
    const vals: { [key: string]: any } = {};
    const cfg = tool.config as { [key: string]: any } | undefined;
    if (tool.name === 'mcp_tool' && cfg?.transport_type) {
      vals.transport_type = cfg.transport_type;
    }
    Object.keys(configRequirements).forEach((key) => {
      if (cfg && key in cfg) {
        vals[key] = cfg[key];
      }
    });
    return vals;
  });
  const [customName, setCustomName] = React.useState<string>(
    tool.customName || '',
  );
  const [actionModalState, setActionModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [importModalState, setImportModalState] =
    React.useState<ActiveState>('INACTIVE');
  const [initialState, setInitialState] = React.useState({
    customName: tool.customName || '',
    configValues: { ...configValues } as { [key: string]: any },
    config: tool.config,
    actions: 'actions' in tool ? tool.actions : [],
  });
  const [hasUnsavedChanges, setHasUnsavedChanges] = React.useState(false);
  const [showUnsavedModal, setShowUnsavedModal] = React.useState(false);
  const [configErrors, setConfigErrors] = React.useState<{
    [key: string]: string;
  }>({});
  const [saving, setSaving] = React.useState(false);
  const [saveError, setSaveError] = React.useState('');
  const { t } = useTranslation();
  const canEdit = can(tool, 'edit');
  // A shared OAuth server's connection stays with its owner (the backend
  // refuses it), so its fields lock like credentials the caller can't change.
  const sharedOAuth = isSharedOAuthMcp(tool);
  // A connected tool's secret lives on the owner's connection, which the
  // server lets only its owner change, whatever the owner's switch says.
  const ownerOnlyConnection =
    'connection_id' in tool && !!tool.connection_id && !isOwner(tool);
  const canEditCredentials =
    can(tool, 'edit_credentials') && !sharedOAuth && !ownerOnlyConnection;
  // Neither: the tool opens as a read-only view with no Save.
  const readOnly = !canEdit && !canEditCredentials;
  const canFixValues = canFixToolValues(tool);
  const access = React.useMemo(
    () => ({ canEdit, canEditCredentials, canFixValues }),
    [canEdit, canEditCredentials, canFixValues],
  );

  const handleBackClick = () => {
    if (hasUnsavedChanges) {
      setShowUnsavedModal(true);
    } else {
      handleGoBack();
    }
  };

  const handleFieldChange = (key: string, value: any) => {
    setConfigValues((prev) => ({ ...prev, [key]: value }));
    if (configErrors[key]) setConfigErrors((prev) => ({ ...prev, [key]: '' }));
  };

  const validateConfig = () => {
    if (tool.name === 'api_tool' || !canEditCredentials) return true;
    const newErrors: { [key: string]: string } = {};
    Object.entries(configRequirements).forEach(([key, spec]) => {
      if (!shouldShowField(spec, configValues)) return;
      if (spec.required && !configValues[key]?.toString().trim()) {
        const hasEncCreds = !!(tool as any).config?.has_encrypted_credentials;
        if (!(spec.secret && hasEncCreds)) {
          newErrors[key] = t('settings.tools.configErrors.required', {
            field: spec.label || key,
          });
        }
      }
      if (
        spec.type === 'number' &&
        configValues[key] !== undefined &&
        configValues[key] !== ''
      ) {
        const num = Number(configValues[key]);
        if (isNaN(num) || num < 1) {
          newErrors[key] = t('settings.tools.configErrors.positiveNumber');
        }
        if (key === 'timeout' && num > 300) {
          newErrors[key] = t('settings.tools.configErrors.maxTimeout');
        }
      }
    });
    setConfigErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const buildConfigToSave = () => {
    if (tool.name === 'api_tool') {
      // Locked values must round-trip exactly, including legacy JSON text.
      if (!canFixValues) return tool.config;
      const config = structuredClone((tool as APIToolType).config);
      const saved = (initialState.config as APIToolType['config'])?.actions;
      for (const [key, action] of Object.entries(config.actions ?? {})) {
        for (const [name, field] of Object.entries(
          action.body?.properties ?? {},
        )) {
          // An unrelated edit must not convert or reject a saved legacy value.
          const prior = saved?.[key]?.body?.properties?.[name];
          if (
            tool.id &&
            prior &&
            prior.type === field.type &&
            prior.filled_by_llm === field.filled_by_llm &&
            areObjectsEqual(prior.value, field.value)
          )
            continue;
          const value = bodyValue(field);
          if (value === undefined) {
            setSaveError(
              t('settings.tools.parameterValueInvalid', {
                name: `${action.name} / ${name}`,
                type: t(`settings.tools.parameterTypes.${field.type}`),
                interpolation: { escapeValue: false },
              }),
            );
            return null;
          }
          field.value = value;
        }
      }
      return config;
    }
    const config: { [key: string]: any } = {};
    if (tool.name === 'mcp_tool' && configValues.transport_type) {
      config.transport_type = configValues.transport_type;
    }
    Object.entries(configRequirements).forEach(([key, spec]) => {
      const val = configValues[key];
      if (val !== undefined && val !== '') {
        config[key] = val;
      } else if (spec.secret) {
        return;
      } else {
        const cfg = tool.config as { [key: string]: any } | undefined;
        if (cfg && key in cfg) {
          config[key] = cfg[key];
        } else if (spec.default !== undefined) {
          config[key] = spec.default;
        }
      }
    });
    return config;
  };

  React.useEffect(() => {
    const currentState = {
      customName,
      configValues,
      config: tool.config,
      actions: 'actions' in tool ? tool.actions : [],
    };

    setHasUnsavedChanges(!areObjectsEqual(initialState, currentState));
  }, [customName, configValues, tool]);

  /** Sets these actions (by index) to one permission, for Save to store. */
  const setUserPermissions = (
    indices: number[],
    permission: ActionPermission,
  ) => {
    if (!('actions' in tool)) return;
    setTool({
      ...tool,
      actions: tool.actions.map((action, index) =>
        indices.includes(index) ? withPermission(action, permission) : action,
      ),
    });
  };

  // Saves the tool; a draft without an id (a new OpenAPI tool) is created
  // on its first save, so leaving without saving leaves nothing behind. A
  // non-2xx response throws so the caller shows it.
  const persistTool = async (configToSave: Record<string, unknown>) => {
    const payload = {
      name: tool.name,
      displayName: tool.displayName,
      customName: customName,
      description: tool.description,
      // Locked config isn't sent, so a rename or action edit still saves.
      ...((canEditCredentials || tool.name === 'api_tool') && {
        config: configToSave,
      }),
      actions: 'actions' in tool ? tool.actions : [],
      status: tool.status,
    };
    const response = tool.id
      ? await userService.updateTool({ id: tool.id, ...payload }, token)
      : await userService.createTool(payload, token);
    if (!response?.ok) throw new Error('Failed to save tool');
  };

  const handleSaveChanges = async () => {
    if (!validateConfig()) return;
    const configToSave = buildConfigToSave();
    if (!configToSave) return;

    setSaving(true);
    setSaveError('');

    try {
      await persistTool(configToSave);
      setInitialState({
        customName,
        configValues: { ...configValues },
        config: tool.config,
        actions: 'actions' in tool ? tool.actions : [],
      });
      setHasUnsavedChanges(false);
      handleGoBack();
    } catch {
      setSaveError(t('settings.tools.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  const handleAddNewAction = (actionName: string) => {
    const toolCopy = tool as APIToolType;

    if (Object.hasOwn(toolCopy.config.actions ?? {}, actionName)) return false;

    const newAction: APIActionType = {
      name: actionName,
      method: 'GET',
      url: '',
      description: '',
      body: {
        properties: {},
        type: 'object',
      },
      headers: {
        properties: {},
        type: 'object',
      },
      query_params: {
        properties: {},
        type: 'object',
      },
      active: true,
      body_content_type: 'application/json',
      body_encoding_rules: {},
    };

    setTool({
      ...toolCopy,
      config: {
        ...toolCopy.config,
        actions: { ...toolCopy.config.actions, [actionName]: newAction },
      },
    });
    return true;
  };

  const handleImportActions = (actions: APIActionType[]) => {
    const toolCopy = tool as APIToolType;
    const existingActions = toolCopy.config.actions || {};
    const newActions: { [key: string]: APIActionType } = {};

    actions.forEach((action) => {
      let actionName = action.name;
      let counter = 1;
      while (existingActions[actionName] || newActions[actionName]) {
        actionName = `${action.name}_${counter}`;
        counter++;
      }
      newActions[actionName] = { ...action, name: actionName };
    });

    setTool({
      ...toolCopy,
      config: {
        ...toolCopy.config,
        actions: { ...existingActions, ...newActions },
      },
    });
  };
  const displayName = tool.displayName || tool.name;
  const showAuth =
    tool.name !== 'api_tool' &&
    Object.values(configRequirements).some((spec) =>
      shouldShowField(spec, configValues),
    );
  return (
    <div className="scrollbar-overlay flex min-w-0 flex-col gap-6">
      <ActionBar
        place="chrome"
        className="mb-2"
        crumbs={[
          { label: t('settings.tools.label'), onClick: handleBackClick },
        ]}
        start={
          <>
            <ToolIcon name={tool.name} className="shrink-0" />
            <ActionBarTitle>{tool.customName || displayName}</ActionBarTitle>
          </>
        }
        status={
          hasUnsavedChanges ? t('settings.tools.unsavedChanges') : undefined
        }
        items={
          readOnly
            ? []
            : [
                {
                  look: 'main',
                  label: t('settings.tools.save'),
                  onClick: handleSaveChanges,
                  disabled: !hasUnsavedChanges && !!tool.id,
                  loading: saving,
                },
              ]
        }
        menu={menuOptions}
        menuLabel={t('settings.tools.toolActions')}
      />
      {readOnly && <ViewOnlyNotice />}
      {!readOnly && !canEditCredentials && (
        <ViewOnlyNotice
          message={
            sharedOAuth
              ? t('settings.tools.mcp.sharedOAuthOwnerOnly')
              : t('common.credentialsLockedNotice')
          }
        />
      )}
      {saveError && (
        <Alert variant="destructive">
          <AlertDescription>{saveError}</AlertDescription>
        </Alert>
      )}
      <Card
        variant="subtle"
        padding="lg"
        className="@container flex flex-col gap-6"
      >
        <SettingRow
          stack
          label={t('settings.tools.customName')}
          description={
            <span className="wrap-anywhere">
              {t('settings.tools.customNameHint', {
                name: displayName,
                interpolation: { escapeValue: false },
              })}
            </span>
          }
        >
          <Input
            type="text"
            value={customName}
            onChange={(e) => setCustomName(e.target.value)}
            placeholder={displayName}
            disabled={!canEdit}
            className="sm:w-64 @2xl:w-96"
          />
        </SettingRow>
        {showAuth && (
          <div className="flex flex-col gap-5">
            <SectionHeader
              as="h2"
              size="xs"
              title={t('settings.tools.authentication')}
            />
            <fieldset
              disabled={!canEditCredentials}
              className="flex min-w-0 flex-col gap-5"
            >
              <ConfigFields
                paired
                labelSurface="background"
                configRequirements={configRequirements}
                values={configValues}
                onChange={handleFieldChange}
                errors={configErrors}
                isEditing
                hasEncryptedCredentials={
                  !!tool.config &&
                  'has_encrypted_credentials' in tool.config &&
                  !!tool.config.has_encrypted_credentials
                }
              />
              {tool.name === 'mcp_tool' &&
                !configRequirements.transport_type && (
                  <McpTransportField
                    labelSurface="background"
                    value={configValues.transport_type}
                    onChange={(value) =>
                      handleFieldChange('transport_type', value)
                    }
                    disabled={!canEditCredentials}
                  />
                )}
            </fieldset>
          </div>
        )}
      </Card>
      <div className="flex flex-col gap-4">
        <ActionBar
          place="chrome"
          start={<SectionHeader title={t('settings.tools.actions')} />}
          menuLabel={t('settings.tools.toolActions')}
          items={
            tool.name === 'api_tool' && canEdit
              ? [
                  {
                    look: 'secondary',
                    label: t('settings.tools.importSpec'),
                    icon: Upload,
                    onClick: () => setImportModalState('ACTIVE'),
                  },
                  {
                    look: 'secondary',
                    label: t('settings.tools.addAction'),
                    icon: Plus,
                    priority: 1,
                    onClick: () => setActionModalState('ACTIVE'),
                  },
                ]
              : []
          }
        />
        {tool.name === 'api_tool' ? (
          <>
            {tool.config.actions &&
            Object.keys(tool.config.actions).length > 0 ? (
              <ToolAccessContext.Provider value={access}>
                <APIToolConfig tool={tool as APIToolType} setTool={setTool} />
              </ToolAccessContext.Provider>
            ) : (
              <EmptyState
                size="sm"
                title={t('settings.tools.noActionsFound')}
              />
            )}
          </>
        ) : (
          <div className="flex flex-col gap-4">
            {'actions' in tool && tool.actions && tool.actions.length > 0 ? (
              <ToolActions
                items={tool.actions.map((action, key) => ({ action, key }))}
                canEdit={canEdit}
                onPermission={setUserPermissions}
              >
                {(action, originalIndex) => (
                  <fieldset
                    disabled={!canEdit}
                    className="flex min-w-0 flex-col gap-5 p-5"
                  >
                    <Input
                      label={t('settings.tools.descriptionPlaceholder')}
                      labelSurface="background"
                      value={action.description}
                      onChange={(e) =>
                        setTool({
                          ...tool,
                          actions: tool.actions.map((item, index) =>
                            index === originalIndex
                              ? { ...item, description: e.target.value }
                              : item,
                          ),
                        })
                      }
                    />
                    <BuiltInParameters
                      action={action}
                      canFixValues={canFixValues}
                      onChange={(key, patch) => {
                        const properties = action.parameters.properties;
                        const next = {
                          ...action,
                          parameters: {
                            ...action.parameters,
                            properties: {
                              ...properties,
                              [key]: { ...properties[key], ...patch },
                            },
                          },
                        };
                        setTool({
                          ...tool,
                          actions: tool.actions.map((item, index) =>
                            index === originalIndex ? next : item,
                          ),
                        });
                      }}
                    />
                  </fieldset>
                )}
              </ToolActions>
            ) : (
              <EmptyState
                size="sm"
                title={t('settings.tools.noActionsFound')}
              />
            )}
          </div>
        )}
        <AddActionModal
          modalState={actionModalState}
          setModalState={setActionModalState}
          handleSubmit={handleAddNewAction}
        />
        <ImportSpecModal
          modalState={importModalState}
          setModalState={setImportModalState}
          onImport={handleImportActions}
        />
        {showUnsavedModal && (
          <UnsavedChangesDialog
            name={tool.customName || tool.displayName || tool.name}
            // A failed save rejects, so the error stays in the dialog and
            // the page stays put.
            onSave={async () => {
              if (!validateConfig()) {
                setShowUnsavedModal(false);
                return;
              }
              const configToSave = buildConfigToSave();
              if (!configToSave) {
                setShowUnsavedModal(false);
                return;
              }
              setSaving(true);
              setSaveError('');

              try {
                await persistTool(configToSave);
              } finally {
                setSaving(false);
              }
              setShowUnsavedModal(false);
              handleGoBack();
            }}
            error={t('settings.tools.saveFailed')}
            onClose={() => setShowUnsavedModal(false)}
            onLeave={handleGoBack}
          />
        )}
      </div>
    </div>
  );
}

function APIToolConfig({
  tool,
  setTool,
}: {
  tool: APIToolType;
  setTool: (tool: APIToolType) => void;
}) {
  // Controlled by `tool`: a local copy mirrored both ways through effects
  // swapped values with the page forever when two edits landed in one commit.
  // Updates chain through the ref so each one builds on the one before it.
  const apiTool = tool;
  const latestTool = React.useRef(tool);
  React.useLayoutEffect(() => {
    latestTool.current = tool;
  }, [tool]);
  const setApiTool = (update: (prevApiTool: APIToolType) => APIToolType) => {
    latestTool.current = update(latestTool.current);
    setTool(latestTool.current);
  };
  const { t } = useTranslation();
  const { canEdit, canEditCredentials, canFixValues } =
    React.useContext(ToolAccessContext);
  const [actionToDelete, setActionToDelete] = React.useState<string | null>(
    null,
  );
  const [deleteModalState, setDeleteModalState] =
    React.useState<ActiveState>('INACTIVE');
  const handleDeleteActionClick = (actionName: string) => {
    setActionToDelete(actionName);
    setDeleteModalState('ACTIVE');
  };
  const handleConfirmedDelete = () => {
    if (actionToDelete) {
      setApiTool((prevApiTool) => {
        const { [actionToDelete]: deletedAction, ...remainingActions } =
          prevApiTool.config.actions;
        return {
          ...prevApiTool,
          config: {
            ...prevApiTool.config,
            actions: remainingActions,
          },
        };
      });
      setActionToDelete(null);
      setDeleteModalState('INACTIVE');
    }
  };

  /** Applies an update to one action, read from the latest tool state. */
  const handleActionChange = (
    actionName: string,
    update: (action: APIActionType) => APIActionType,
  ) => {
    setApiTool((prevApiTool) => {
      const updatedActions = { ...prevApiTool.config.actions };
      updatedActions[actionName] = update(updatedActions[actionName]);
      return {
        ...prevApiTool,
        config: { ...prevApiTool.config, actions: updatedActions },
      };
    });
  };

  /** Sets these actions (by name) to one permission, for Save to store. */
  const setPermissions = (names: string[], permission: ActionPermission) => {
    setApiTool((prevApiTool) => {
      const updatedActions = { ...prevApiTool.config.actions };
      for (const name of names)
        updatedActions[name] = withPermission(updatedActions[name], permission);
      return {
        ...prevApiTool,
        config: { ...prevApiTool.config, actions: updatedActions },
      };
    });
  };

  return (
    <>
      <ToolActions
        items={Object.entries(apiTool.config.actions).map(([key, action]) => ({
          key,
          action,
        }))}
        canEdit={canEdit}
        onPermission={setPermissions}
        onDelete={handleDeleteActionClick}
        needsValue={needsValue}
      >
        {(action, actionName) => {
          const update = (patch: Partial<APIActionType>) =>
            handleActionChange(actionName, (prev) => ({ ...prev, ...patch }));
          return (
            <fieldset
              disabled={!canEdit}
              className="flex min-w-0 flex-col gap-5 p-5"
            >
              <div className="grid min-w-0 grid-cols-1 gap-x-4 gap-y-5 @xl:grid-cols-2">
                <Input
                  type="text"
                  value={action.url}
                  disabled={!canEditCredentials}
                  onChange={(e) => update({ url: e.target.value })}
                  label={t('settings.tools.urlPlaceholder')}
                  labelSurface="background"
                />
                <FormField
                  label={t('settings.tools.method')}
                  labelSurface="background"
                >
                  <Select
                    value={action.method}
                    onValueChange={(value) =>
                      update({ method: value as APIActionType['method'] })
                    }
                  >
                    <SelectTrigger className="w-full" size="field">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {[
                        'GET',
                        'POST',
                        'PUT',
                        'DELETE',
                        'PATCH',
                        'HEAD',
                        'OPTIONS',
                      ].map((method) => (
                        <SelectItem key={method} value={method}>
                          {method}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </FormField>
              </div>
              <Input
                value={action.description}
                onChange={(e) => update({ description: e.target.value })}
                label={t('settings.tools.descriptionPlaceholder')}
                labelSurface="background"
              />
              {['POST', 'PUT', 'PATCH', 'HEAD', 'OPTIONS'].includes(
                action.method,
              ) && (
                <FormField
                  label={t('settings.tools.bodyContentType')}
                  hint={t(
                    `settings.tools.bodyTypeHint.${bodyTypeHintKey(action.body_content_type)}`,
                  )}
                  labelSurface="background"
                  className="w-full max-w-80"
                >
                  <Select
                    value={action.body_content_type || 'application/json'}
                    onValueChange={(value) =>
                      update({
                        body_content_type:
                          value as APIActionType['body_content_type'],
                      })
                    }
                  >
                    <SelectTrigger className="w-full" size="field">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {Object.keys(BODY_TYPE_HINT_KEYS).map((ct) => (
                        <SelectItem key={ct} value={ct}>
                          {ct}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </FormField>
              )}
              {(['headers', 'query_params', 'body'] as const).map((section) => (
                <ApiParameters
                  key={section}
                  action={action}
                  section={section}
                  canEdit={canEdit}
                  canEditCredentials={canEditCredentials}
                  canFixValues={canFixValues}
                  onChange={(fn) => handleActionChange(actionName, fn)}
                />
              ))}
            </fieldset>
          );
        }}
      </ToolActions>

      {deleteModalState === 'ACTIVE' && actionToDelete && (
        <ConfirmationModal
          message={t('settings.tools.deleteActionWarning', {
            interpolation: { escapeValue: false },
            name: actionToDelete,
          })}
          description={t('settings.tools.deleteActionConsequence')}
          modalState={deleteModalState}
          setModalState={setDeleteModalState}
          handleSubmit={handleConfirmedDelete}
          handleCancel={() => {
            setDeleteModalState('INACTIVE');
            setActionToDelete(null);
          }}
          submitLabel={t('settings.tools.delete')}
          variant="destructive"
        />
      )}
    </>
  );
}
