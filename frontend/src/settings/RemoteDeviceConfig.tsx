import { Trash2 } from 'lucide-react';
import React from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useSelector, useStore } from 'react-redux';

import { ApiError } from '../api/services/apiError';
import devicesService, {
  ApprovalMode,
  Device,
} from '../api/services/devicesService';
import CopyButton from '../components/CopyButton';
import ToolIcon from '../components/ToolIcon';
import UnsavedChangesDialog from '../components/UnsavedChangesDialog';
import ViewOnlyNotice from '../components/ViewOnlyNotice';
import { ActionBar, ActionBarTitle } from '../components/ui/action-bar';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Card } from '../components/ui/card';
import { Collapsible, CollapsibleTrigger } from '../components/ui/collapsible';
import {
  DescriptionItem,
  DescriptionList,
} from '../components/ui/description-list';
import { EmptyState } from '../components/ui/empty-state';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { LoadingState } from '../components/ui/loading-state';
import { SectionHeader } from '../components/ui/section-header';
import { Separator } from '../components/ui/separator';
import { StatusTag } from '../components/ui/status-mark';
import { useLeaveGuard } from '../hooks/useLeaveGuard';
import { useQueuedSave } from '../hooks/useQueuedSave';
import { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import type { RootState } from '../store';
import { can } from '../utils/accessUtils';
import {
  EMPTY_VALUE,
  formatRelative,
  formatTimestamp,
} from '../utils/dateTimeUtils';
import { isDeviceOnline } from '../utils/deviceUtils';
import { readerIdFromToken } from '../utils/personLabel';
import DeviceApprovalField from './DeviceApprovalField';
import DeviceAuditList from './DeviceAuditList';
import RevokeDeviceModal from './RevokeDeviceModal';
import { UserToolType } from './types';

interface Props {
  tool: UserToolType;
  handleGoBack: () => void;
}

type DeviceChanges = Partial<
  Pick<Device, 'name' | 'description' | 'approval_mode'>
>;

const principalOf = (token: string | null) => {
  const readerId = readerIdFromToken(token);
  return readerId ? `user:${readerId}` : token && `token:${token}`;
};

export default function RemoteDeviceConfig(props: Props) {
  // A queued save reads the latest draft. Never share that queue between
  // devices or users, even if a different user opens the same device.
  const deviceId = (props.tool.config?.device_id as string | undefined) || '';
  const token = useSelector(selectToken);
  const store = useStore<RootState>();
  // A token without a subject only identifies that session. Use a generation
  // as the React key so it never contains the token itself.
  const principal = principalOf(token);
  const [scope, setScope] = React.useState({ principal, deviceId, version: 0 });
  if (scope.principal !== principal || scope.deviceId !== deviceId) {
    setScope({ principal, deviceId, version: scope.version + 1 });
  }

  // Back can unmount the whole page while a requested save waits. Only a
  // replacement editor invalidates that queue. Check the live account too,
  // since after unmount we no longer receive token changes from useSelector.
  const currentScope = React.useRef(scope);
  React.useLayoutEffect(() => {
    currentScope.current = scope;
  }, [scope]);
  const getSaveToken = () => {
    const latest = selectToken(store.getState());
    if (currentScope.current === scope && principalOf(latest) === principal)
      return latest;
  };
  return (
    <DeviceEditor
      key={scope.version}
      {...props}
      deviceId={deviceId}
      token={token}
      getSaveToken={getSaveToken}
    />
  );
}

function DeviceEditor({
  tool,
  handleGoBack,
  deviceId,
  token,
  getSaveToken,
}: Props & {
  deviceId: string;
  token: string | null;
  getSaveToken: () => string | null | undefined;
}) {
  const { t } = useTranslation();

  const canEdit = can(tool, 'edit');
  const canRevoke = !!deviceId && can(tool, 'delete');

  const [saved, setSaved] = React.useState<{
    device: Device;
    unconfirmed?: DeviceChanges;
  } | null>(null);
  const device = saved?.device;
  const [loading, setLoading] = React.useState(false);
  const [name, setName] = React.useState<string>('');
  const [description, setDescription] = React.useState<string>('');
  const [approvalMode, setApprovalMode] = React.useState<ApprovalMode>('ask');
  const [saving, setSaving] = React.useState(false);
  const [loadFailed, setLoadFailed] = React.useState(false);
  const [saveFailed, setSaveFailed] = React.useState(false);
  const loadRequestId = React.useRef(0);

  const [revokeState, setRevokeState] = React.useState<ActiveState>('INACTIVE');
  const [showLeaveModal, setShowLeaveModal] = React.useState(false);
  // Null until the first expansion, then keep the history across folds.
  const [auditOpen, setAuditOpen] = React.useState<boolean | null>(null);
  const auditId = React.useId();

  // A queued save can start before React renders the acknowledgement or
  // after Back unmounted the page. Keep the queue's baseline up to date.
  const storedDevice = React.useRef<typeof saved>(null);
  const remember = React.useCallback(
    (device: Device, unconfirmed?: DeviceChanges) => {
      storedDevice.current = { device, unconfirmed };
      setSaved(storedDevice.current);
    },
    [],
  );

  const applyDevice = React.useCallback(
    (d: Device) => {
      remember(d);
      setName(d.name || '');
      setDescription(d.description || '');
      setApprovalMode(d.approval_mode);
    },
    [remember],
  );

  const loadDevice = React.useCallback(() => {
    if (!deviceId) return;
    const requestId = ++loadRequestId.current;
    setLoading(true);
    setSaving(false);
    setShowLeaveModal(false);
    setRevokeState('INACTIVE');
    setLoadFailed(false);
    setSaveFailed(false);
    devicesService
      .get(deviceId, token)
      .then((d) => {
        if (requestId === loadRequestId.current) applyDevice(d);
      })
      .catch((err) => {
        if (requestId !== loadRequestId.current) return;
        console.error('load device failed', err);
        setLoadFailed(true);
      })
      .finally(() => {
        if (requestId === loadRequestId.current) setLoading(false);
      });
  }, [deviceId, token, applyDevice]);

  // Late saves and revokes must never navigate away from another page.
  const goBack = React.useRef<(() => void) | null>(null);
  React.useLayoutEffect(() => {
    goBack.current = handleGoBack;
    return () => {
      goBack.current = null;
    };
  }, [handleGoBack]);

  React.useLayoutEffect(() => {
    return () => {
      loadRequestId.current += 1;
    };
  }, []);

  // A failed reload shows only its error, and Retry replaces the form: no
  // edit is left to keep. While a save runs, even returning to the
  // original mode can require another save after the first succeeds.
  const hasUnsavedChanges =
    canEdit &&
    !!device &&
    !loadFailed &&
    (saving ||
      !!saved.unconfirmed ||
      (device.name || '') !== name ||
      (device.description || '') !== description ||
      device.approval_mode !== approvalMode);
  // A blank name can't be saved; leaving still asks about the edit.
  const canSave = hasUnsavedChanges && !!name.trim();

  // A same-user renewal supplies a fresh token for the next save. Do not
  // race a PATCH with a GET of the old settings or replace a newer draft.
  // Read the draft only on renewal, never reload as a side effect of editing.
  const keepDraft = React.useEffectEvent(
    () => hasUnsavedChanges || revokeState === 'ACTIVE',
  );
  React.useEffect(() => {
    if (!keepDraft()) loadDevice();
  }, [loadDevice]);

  // The crumb goes back through a callback, not a route, so it asks here;
  // the guard covers a reload or a closed tab.
  useLeaveGuard(hasUnsavedChanges);
  const handleBackClick = () => {
    if (hasUnsavedChanges) {
      setShowLeaveModal(true);
    } else {
      handleGoBack();
    }
  };

  // Rejects on failure, so the leave prompt can keep its error open. The
  // inline Save and the leave prompt's share one queue: a save asked for
  // while another runs waits, then sends the edit as it stands.
  const saveDevice = useQueuedSave(async (queued) => {
    const stored = storedDevice.current;
    const saveToken = getSaveToken();
    if (
      !canEdit ||
      saveToken === undefined ||
      !deviceId ||
      !stored ||
      loading ||
      loadFailed ||
      !name.trim()
    )
      return;
    const requestId = loadRequestId.current;
    const { device, unconfirmed } = stored;
    const payload: DeviceChanges = {};
    if (unconfirmed?.name !== undefined || (device.name || '') !== name)
      payload.name = name;
    if (
      unconfirmed?.description !== undefined ||
      (device.description || '') !== description
    )
      payload.description = description;
    if (unconfirmed?.approval_mode || device.approval_mode !== approvalMode)
      payload.approval_mode = approvalMode;
    if (Object.keys(payload).length === 0) return;

    setSaving(true);
    setSaveFailed(false);
    try {
      const next = await devicesService.update(deviceId, payload, saveToken);
      if (
        next?.id !== deviceId ||
        typeof next.name !== 'string' ||
        (next.approval_mode !== 'ask' && next.approval_mode !== 'full') ||
        (payload.name !== undefined && next.name !== name.trim()) ||
        (payload.description !== undefined &&
          (next.description ?? '') !== description.trim()) ||
        (payload.approval_mode && next.approval_mode !== payload.approval_mode)
      )
        throw new Error('Unconfirmed device update');
      remember(next);
      if (requestId !== loadRequestId.current) return;
      // Acknowledgements update saved facts immediately. Keep any later
      // edits, even when the user has not queued another save yet.
      if (!queued()) {
        setName((current) => (current === name ? next.name : current));
        setDescription((current) =>
          current === description ? (next.description ?? '') : current,
        );
        setApprovalMode((current) =>
          current === approvalMode ? next.approval_mode : current,
        );
      }
    } catch (error) {
      // A lost response can hide a committed change. Explicitly resend every
      // affected field on the next save, even a reversal to the previous
      // value. A refusal doesn't undo uncertainty from an earlier request.
      const refused =
        error instanceof ApiError &&
        error.status >= 400 &&
        error.status < 500 &&
        error.status !== 408;
      if (!refused) remember(device, payload);
      throw error;
    } finally {
      if (requestId === loadRequestId.current) setSaving(false);
    }
  });

  const handleSaveChanges = async () => {
    const requestId = loadRequestId.current;
    try {
      await saveDevice();
    } catch (err) {
      if (requestId !== loadRequestId.current) return;
      console.error('update device failed', err);
      setSaveFailed(true);
    }
  };

  const online = isDeviceOnline(device);
  const lastSeenAgo = formatRelative(device?.last_seen_at);
  const connectionState = online
    ? t('settings.devices.online')
    : t('settings.devices.offline');
  const connectionLabel = lastSeenAgo
    ? t('settings.devices.seen', { status: connectionState, time: lastSeenAgo })
    : connectionState;

  if (loading) {
    return <LoadingState fill="block" size="lg" />;
  }

  const savedName =
    (!loadFailed && device?.name) ||
    tool.customName ||
    tool.displayName ||
    tool.name;
  const header = (
    <ActionBar
      place="chrome"
      crumbs={[{ label: t('settings.tools.label'), onClick: handleBackClick }]}
      start={
        <>
          <ToolIcon name={tool.name} className="shrink-0" />
          <ActionBarTitle>{savedName}</ActionBarTitle>
        </>
      }
      status={
        hasUnsavedChanges ? t('settings.tools.unsavedChanges') : undefined
      }
      items={
        canEdit && !loadFailed
          ? [
              {
                look: 'main',
                label: t('settings.tools.save'),
                onClick: handleSaveChanges,
                disabled: !canSave,
                loading: saving,
              },
            ]
          : []
      }
      menu={
        canRevoke && !loadFailed
          ? [
              {
                label: t('settings.devices.revoke'),
                icon: Trash2,
                variant: 'destructive',
                onClick: () => setRevokeState('ACTIVE'),
              },
            ]
          : []
      }
      menuLabel={t('settings.tools.toolActions')}
    />
  );

  if (loadFailed) {
    return (
      <div className="flex flex-col gap-6">
        {header}
        <EmptyState
          tone="destructive"
          illustration="none"
          title={t('settings.devices.loadError')}
          onRetry={loadDevice}
        />
      </div>
    );
  }

  return (
    <div className="scrollbar-overlay flex flex-col gap-6">
      {header}
      {!canEdit && <ViewOnlyNotice />}

      {saveFailed && (
        <Alert variant="destructive">
          <AlertDescription>{t('common.actionFailed')}</AlertDescription>
        </Alert>
      )}

      <Card variant="subtle" padding="lg" className="@container gap-6">
        <section className="flex flex-col gap-5">
          <SectionHeader size="xs" title={t('settings.devices.identity')} />
          <div className="grid gap-x-4 gap-y-5 @2xl:grid-cols-2">
            <FormField
              label={t('settings.devices.nameLabel')}
              labelSurface="background"
              disabled={!canEdit}
              required
            >
              <Input value={name} onChange={(e) => setName(e.target.value)} />
            </FormField>
            <FormField
              label={t('settings.devices.descriptionLabel')}
              labelSurface="background"
              hint={t('settings.devices.descriptionHint')}
              disabled={!canEdit}
            >
              <Input
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder={t('settings.devices.descriptionPlaceholder')}
              />
            </FormField>
          </div>
        </section>

        <section className="flex flex-col gap-5">
          <SectionHeader size="xs" title={t('settings.devices.access')} />
          <DeviceApprovalField
            value={approvalMode}
            onChange={setApprovalMode}
            labelSurface="background"
            disabled={!canEdit}
          />
        </section>
      </Card>

      <Card variant="subtle" padding="lg" className="@container gap-6">
        <section className="flex flex-col gap-4">
          <SectionHeader
            size="xs"
            title={t('settings.devices.connection')}
            actions={
              <>
                <StatusTag
                  level={online ? 'success' : 'neutral'}
                  label={connectionLabel}
                />
                {device?.approval_mode === 'full' && (
                  <StatusTag
                    level="warning"
                    label={t('settings.devices.approvalFull')}
                  />
                )}
              </>
            }
          />
          <DescriptionList
            layout="columns"
            size="sm"
            className="@max-sm:grid-cols-1"
          >
            <DescriptionItem label={t('settings.devices.hostLabel')}>
              <span className="font-mono text-xs wrap-anywhere">
                {device?.hostname || EMPTY_VALUE}
              </span>
              {device?.os && <> · {device.os}</>}
              {device?.arch && <> · {device.arch}</>}
              {device?.cli_version && (
                <>
                  {' '}
                  ·{' '}
                  {t('settings.devices.cliVersion', {
                    interpolation: { escapeValue: false },
                    version: device.cli_version,
                  })}
                </>
              )}
            </DescriptionItem>
            <DescriptionItem label={t('settings.devices.deviceIdLabel')}>
              <div className="flex items-center gap-2">
                <code className="text-foreground bg-muted min-w-0 rounded-md px-2 py-0.5 font-mono text-xs wrap-anywhere">
                  {deviceId || EMPTY_VALUE}
                </code>
                {deviceId && <CopyButton textToCopy={deviceId} />}
              </div>
            </DescriptionItem>
            <DescriptionItem label={t('settings.devices.lastSeenLabel')}>
              {formatTimestamp(device?.last_seen_at)}
            </DescriptionItem>
          </DescriptionList>
          {!online && (
            <p className="text-muted-foreground text-xs">
              <Trans
                i18nKey="settings.devices.offlineHint"
                components={{ code: <code /> }}
                values={{ command: 'docsgpt-cli host' }}
              />
            </p>
          )}
        </section>

        <Separator />

        <section className="flex min-w-0 flex-col gap-3">
          <SectionHeader size="xs" title={t('settings.devices.auditTitle')} />
          <CollapsibleTrigger
            open={auditOpen ?? false}
            onOpenChange={setAuditOpen}
            controls={auditId}
          >
            <span className="text-left whitespace-normal">
              {auditOpen
                ? t('settings.devices.auditHide')
                : t('settings.devices.auditShow')}
            </span>
          </CollapsibleTrigger>
          <Collapsible open={auditOpen ?? false} id={auditId}>
            {auditOpen !== null && (
              <DeviceAuditList deviceId={deviceId} token={token} />
            )}
          </Collapsible>
        </section>
      </Card>

      {canRevoke && (
        <RevokeDeviceModal
          deviceId={deviceId}
          name={savedName}
          usage={tool.used_by}
          modalState={revokeState}
          setModalState={setRevokeState}
          onRevoked={() => goBack.current?.()}
        />
      )}
      {showLeaveModal && (
        <UnsavedChangesDialog
          name={device?.name}
          // Offered only while the edit can be saved; a blank name can't.
          onSave={
            canSave
              ? async () => {
                  const requestId = loadRequestId.current;
                  await saveDevice();
                  if (requestId !== loadRequestId.current) return;
                  setShowLeaveModal(false);
                  goBack.current?.();
                }
              : undefined
          }
          error={t('common.actionFailed')}
          onClose={() => setShowLeaveModal(false)}
          onLeave={handleGoBack}
        />
      )}
    </div>
  );
}
