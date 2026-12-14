import { ACTIONS } from '@/components/ui/actions';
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
import { principalOf, useRequestScope } from '../hooks/useRequestScope';
import { ActiveState } from '../models/misc';
import type { RootState } from '../store';
import { can } from '../utils/accessUtils';
import {
  EMPTY_VALUE,
  formatRelative,
  formatTimestamp,
} from '../utils/dateTimeUtils';
import { isDeviceOnline } from '../utils/deviceUtils';
import { pythonStrip } from '../utils/pythonStrip';
import DeviceApprovalField from './DeviceApprovalField';
import DeviceAuditList from './DeviceAuditList';
import {
  dismissFailedSave,
  finishSave,
  keepFailedSave,
  queueSave,
} from './deviceSavesSlice';
import RevokeDeviceModal from './RevokeDeviceModal';
import {
  type DeviceChanges,
  DeviceConflict,
  type DeviceSave,
  isFreshRevision,
  saveDeviceChanges,
} from './saveDeviceChanges';
import { UserToolType } from './types';

interface Props {
  tool: UserToolType;
  handleGoBack: () => void;
}

export default function RemoteDeviceConfig(props: Props) {
  // A queued save reads the latest draft. Never share that queue between
  // devices or users, even if a different user opens the same device.
  const deviceId = (props.tool.config?.device_id as string | undefined) || '';
  const { version, token, getToken } = useRequestScope(deviceId);
  return (
    <DeviceEditor
      key={version}
      {...props}
      deviceId={deviceId}
      token={token}
      getSaveToken={getToken}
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
  const store = useStore<RootState>();
  const owner = React.useId();
  const waiting = useSelector((state: RootState) => {
    const queue = state.deviceSaves.byDevice[deviceId];
    return !!queue?.pending && queue.owner !== owner;
  });
  // Switching accounts invalidates the old queue even after switching back.
  const queuedToken = () => {
    if (store.getState().deviceSaves.byDevice[deviceId]?.owner === owner)
      return getSaveToken();
  };

  const canEdit = can(tool, 'edit');
  const canRevoke = !!deviceId && can(tool, 'delete');

  const [saved, setSaved] = React.useState<{
    device: Device;
    unconfirmed?: DeviceChanges;
    conflict?: DeviceSave['conflict'];
  } | null>(null);
  const device = saved?.device;
  const needsRefresh = saved?.conflict === 'refresh';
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
  // A Save already queued when a conflict arrives cannot confirm the
  // newly loaded revision. Only a fresh click can do that.
  const pendingConflict = React.useRef<DeviceConflict | null>(null);
  const remember = React.useCallback(
    (
      device: Device,
      unconfirmed?: DeviceChanges,
      conflict?: DeviceSave['conflict'],
    ) => {
      storedDevice.current = { device, unconfirmed, conflict };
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
        if (requestId !== loadRequestId.current) return;
        const queue = store.getState().deviceSaves.byDevice[deviceId];
        if (canEdit && queue?.failure && !queue.pending && d.id === deviceId) {
          // The editor takes over the retry. Show the server's current
          // settings alongside the unsaved draft, like a local failure.
          const { changes, device: previous, conflict } = queue.failure;
          const fresh = isFreshRevision(d, previous);
          const current = conflict && !fresh ? previous : d;
          remember(current, changes, conflict && fresh ? 'confirm' : conflict);
          setName(changes.name ?? current.name);
          setDescription(changes.description ?? current.description ?? '');
          setApprovalMode(changes.approval_mode ?? current.approval_mode);
          setSaveFailed(true);
          store.dispatch(dismissFailedSave({ deviceId, owner: queue.owner }));
        } else {
          applyDevice(d);
        }
      })
      .catch((err) => {
        if (requestId !== loadRequestId.current) return;
        console.error('load device failed', err);
        setLoadFailed(true);
      })
      .finally(() => {
        if (requestId === loadRequestId.current) setLoading(false);
      });
  }, [deviceId, token, applyDevice, canEdit, store, remember]);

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
  const canSave = hasUnsavedChanges && !!pythonStrip(name);

  // A same-user renewal supplies a fresh token for the next save. Do not
  // race a PATCH with a GET of the old settings or replace a newer draft.
  // Read the draft only on renewal, never reload as a side effect of editing.
  const keepDraft = React.useEffectEvent(
    () => hasUnsavedChanges || revokeState === 'ACTIVE',
  );
  React.useEffect(() => {
    if (!waiting && !keepDraft()) loadDevice();
  }, [loadDevice, waiting]);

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
  const saveInOrder = useQueuedSave(async (queued) => {
    const stored = storedDevice.current;
    if (
      !canEdit ||
      queuedToken() === undefined ||
      !deviceId ||
      !stored ||
      stored.device.id !== deviceId ||
      loading ||
      loadFailed ||
      !pythonStrip(name)
    )
      return;
    const requestId = loadRequestId.current;
    const { device, unconfirmed } = stored;
    // After Back the draft can't render a conflict refresh. Compare it to
    // the version it displayed, but keep the new revision for a later retry.
    const draftBase = pendingConflict.current && saved ? saved.device : device;
    const payload: DeviceChanges = {};
    if (unconfirmed?.name !== undefined || (draftBase.name || '') !== name)
      payload.name = name;
    if (
      unconfirmed?.description !== undefined ||
      (draftBase.description || '') !== description
    )
      payload.description = description;
    if (unconfirmed?.approval_mode || draftBase.approval_mode !== approvalMode)
      payload.approval_mode = approvalMode;
    if (Object.keys(payload).length === 0) return;

    setSaving(true);
    setSaveFailed(false);
    try {
      if (pendingConflict.current) throw pendingConflict.current;
      const next = await saveDeviceChanges(
        { device, changes: payload, conflict: stored.conflict },
        queuedToken,
      );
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
      const conflict = error instanceof DeviceConflict ? error : undefined;
      const baseline = conflict?.current ?? device;
      if (conflict) {
        pendingConflict.current = conflict;
        remember(baseline, payload, conflict.stage);
        // Cancelling the leave prompt returns to the same conflicted draft.
        setSaveFailed(true);
        // Keep local edits, but don't turn unrelated server changes
        // into edits that the next Save would silently overwrite.
        if (conflict.current && payload.name === undefined)
          setName((draft) => (draft === name ? baseline.name : draft));
        if (conflict.current && payload.description === undefined)
          setDescription((draft) =>
            draft === description ? (baseline.description ?? '') : draft,
          );
        if (conflict.current && payload.approval_mode === undefined)
          setApprovalMode((draft) =>
            draft === approvalMode ? baseline.approval_mode : draft,
          );
      }
      // A lost response can hide a committed change. Explicitly resend every
      // affected field on the next save, even a reversal to the previous
      // value. A refusal doesn't undo uncertainty from an earlier request.
      const refused =
        error instanceof ApiError &&
        error.status >= 400 &&
        error.status < 500 &&
        error.status !== 408;
      if (!conflict) {
        if (!refused) remember(baseline, payload);
        else if (stored.conflict) remember(device, unconfirmed);
      }
      // The modal or inline alert owns failures while mounted. After Back,
      // retain only the final request, never an edit superseded in the queue.
      if (!queued() && !goBack.current && queuedToken() !== undefined) {
        store.dispatch(
          keepFailedSave({
            deviceId,
            owner,
            save: {
              device: baseline,
              changes: payload,
              conflict: conflict?.stage,
            },
          }),
        );
      }
      throw error;
    } finally {
      if (requestId === loadRequestId.current) setSaving(false);
    }
  });

  const saveDevice = async () => {
    const current = getSaveToken();
    if (current === undefined) return;
    pendingConflict.current = null;
    store.dispatch(
      queueSave({ deviceId, owner, principal: principalOf(current) }),
    );
    try {
      await saveInOrder();
    } finally {
      store.dispatch(finishSave({ deviceId, owner }));
    }
  };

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

  if (loading || waiting) {
    return <LoadingState fill="block" size="lg" />;
  }

  const confirmAsk =
    saved?.conflict === 'confirm' &&
    device?.approval_mode === 'full' &&
    approvalMode === 'ask';
  const saveError = needsRefresh
    ? t('settings.devices.refreshConflict')
    : confirmAsk
      ? t('settings.devices.confirmAsk')
      : t('common.actionFailed');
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
                label: needsRefresh ? t('retry') : t('settings.tools.save'),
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
                icon: ACTIONS.delete.icon,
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

      {saveFailed && !showLeaveModal && (
        <Alert variant="destructive">
          <AlertDescription>{saveError}</AlertDescription>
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
          submitLabel={needsRefresh ? t('retry') : undefined}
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
          externalError={confirmAsk || needsRefresh ? saveError : undefined}
          onClose={() => setShowLeaveModal(false)}
          onLeave={handleGoBack}
        />
      )}
    </div>
  );
}
