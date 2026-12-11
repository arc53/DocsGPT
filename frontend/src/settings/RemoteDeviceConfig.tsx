import { Trash2 } from 'lucide-react';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import devicesService, {
  ApprovalMode,
  Device,
} from '../api/services/devicesService';
import CopyButton from '../components/CopyButton';
import ToolIcon from '../components/ToolIcon';
import UnsavedChangesDialog from '../components/UnsavedChangesDialog';
import DetailBreadcrumb from '../navigation/DetailBreadcrumb';
import DeviceAuditList from './DeviceAuditList';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { ActionMenu } from '../components/ui/dropdown-menu';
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { useLeaveGuard } from '../hooks/useLeaveGuard';
import { useQueuedSave } from '../hooks/useQueuedSave';
import ConfirmationModal from '../modals/ConfirmationModal';
import { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import {
  EMPTY_VALUE,
  formatRelative,
  formatTimestamp,
} from '../utils/dateTimeUtils';
import { isDeviceOnline } from '../utils/deviceUtils';
import { UserToolType } from './types';

interface Props {
  tool: UserToolType;
  handleGoBack: () => void;
}

export default function RemoteDeviceConfig({ tool, handleGoBack }: Props) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const deviceId = React.useMemo(
    () => (tool.config?.device_id as string | undefined) || '',
    [tool.config?.device_id],
  );

  const [device, setDevice] = React.useState<Device | null>(null);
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
  const [auditOpen, setAuditOpen] = React.useState(false);
  const [auditLoaded, setAuditLoaded] = React.useState(false);
  const auditId = React.useId();

  // The device as the server last stored it, set before the page renders
  // it: a save queued behind another compares with what that one stored.
  const storedDevice = React.useRef<Device | null>(null);

  const applyDevice = React.useCallback((d: Device) => {
    storedDevice.current = d;
    setDevice(d);
    setName(d.name || '');
    setDescription(d.description || '');
    setApprovalMode(d.approval_mode);
  }, []);

  const loadDevice = React.useCallback(() => {
    if (!deviceId) return;
    const requestId = ++loadRequestId.current;
    setLoading(true);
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

  React.useEffect(() => {
    loadDevice();
    return () => {
      loadRequestId.current += 1;
    };
  }, [loadDevice]);

  // A failed reload shows only its error, and Retry replaces the form: no
  // edit is left to keep.
  const hasUnsavedChanges =
    !!device &&
    !loadFailed &&
    ((device.name || '') !== name ||
      (device.description || '') !== description ||
      device.approval_mode !== approvalMode);
  // A blank name can't be saved; leaving still asks about the edit.
  const canSave = hasUnsavedChanges && !!name.trim();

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
    if (!deviceId || !stored || loadFailed || !name.trim()) return;
    const payload: Partial<
      Pick<Device, 'name' | 'description' | 'approval_mode'>
    > = {};
    if ((stored.name || '') !== name) payload.name = name;
    if ((stored.description || '') !== description)
      payload.description = description;
    if (stored.approval_mode !== approvalMode)
      payload.approval_mode = approvalMode;
    if (Object.keys(payload).length === 0) return;

    setSaving(true);
    setSaveFailed(false);
    try {
      const next = await devicesService.update(deviceId, payload, token);
      // A save waiting behind this one sends the edit made meanwhile, so
      // this answer mustn't put the older values back in the form first.
      if (queued()) {
        storedDevice.current = next;
        setDevice(next);
      } else {
        applyDevice(next);
      }
    } finally {
      setSaving(false);
    }
  });

  const handleSaveChanges = async () => {
    try {
      await saveDevice();
    } catch (err) {
      console.error('update device failed', err);
      setSaveFailed(true);
    }
  };

  // Returns the request: a failure keeps the confirm open with its error.
  const handleRevoke = async () => {
    if (!deviceId) return;
    await devicesService.revoke(deviceId, token);
    handleGoBack();
  };

  const online = isDeviceOnline(device);
  const lastSeenAgo = formatRelative(device?.last_seen_at);
  const pillText =
    (online ? t('settings.devices.online') : t('settings.devices.offline')) +
    (lastSeenAgo
      ? ` · ${t('settings.devices.seen', { time: lastSeenAgo })}`
      : '');

  if (loading) {
    return <LoadingState fill="block" size="lg" />;
  }

  if (loadFailed) {
    return (
      <div className="flex flex-col gap-6">
        <div className="mb-4 flex min-h-9.5 items-center">
          <DetailBreadcrumb
            parentLabel={t('settings.tools.label')}
            currentLabel={tool.customName || tool.displayName || tool.name}
            onParentClick={handleBackClick}
          />
        </div>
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
      <div className="mb-4 flex min-h-9.5 items-center justify-between gap-3">
        <DetailBreadcrumb
          parentLabel={t('settings.tools.label')}
          currentLabel={
            device?.name || tool.customName || tool.displayName || tool.name
          }
          onParentClick={handleBackClick}
        />
        <div className="flex shrink-0 items-center gap-2">
          <Button
            type="button"
            size="field"
            shape="pill"
            onClick={handleSaveChanges}
            disabled={!canSave || loading}
            loading={saving}
          >
            {t('settings.tools.save')}
          </Button>
          {/* Revoke is the device's ⋯, as Delete is an open tool's. */}
          <ActionMenu
            size="toolbar"
            triggerLabel={t('settings.tools.toolActions')}
            options={[
              {
                label: t('settings.devices.revoke'),
                icon: Trash2,
                variant: 'destructive',
                onClick: () => setRevokeState('ACTIVE'),
              },
            ]}
          />
        </div>
      </div>

      {saveFailed && (
        <Alert variant="destructive">
          <AlertDescription>{t('common.actionFailed')}</AlertDescription>
        </Alert>
      )}

      <div className="flex flex-wrap items-center gap-3">
        <ToolIcon
          name={tool.name}
          title={t('settings.tools.toolIconTitle', { name: tool.displayName })}
          className="size-7"
        />
        <SectionHeader
          size="title"
          title={
            device?.name ||
            tool.customName ||
            tool.displayName ||
            t('settings.devices.fallbackName')
          }
        />
        <Badge variant={online ? 'success' : 'neutral'}>{pillText}</Badge>
        {approvalMode === 'full' && (
          <Badge variant="destructive">
            {t('settings.devices.approvalFull')}
          </Badge>
        )}
      </div>

      {/* Identity */}
      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('settings.devices.identity')}
        />
        <FormField
          label={t('settings.devices.nameLabel')}
          labelSurface="background"
          className="w-full max-w-[340px]"
        >
          <Input
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </FormField>
        <FormField
          label={t('settings.devices.descriptionLabel')}
          labelSurface="background"
          className="w-full max-w-[340px]"
        >
          <Input
            type="text"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder={t('settings.devices.descriptionPlaceholder')}
          />
        </FormField>
      </section>

      {/* Access */}
      <section className="flex flex-col gap-5">
        <SectionHeader as="h3" size="xs" title={t('settings.devices.access')} />
        <div className="flex w-full max-w-[340px] flex-col gap-2">
          <FormField
            label={t('settings.devices.approvalMode')}
            labelSurface="background"
            hint={
              approvalMode === 'full'
                ? t('settings.devices.approvalFullDescription')
                : t('settings.devices.approvalAskDescription')
            }
          >
            <Select
              value={approvalMode}
              onValueChange={(value) => setApprovalMode(value as ApprovalMode)}
            >
              <SelectTrigger className="w-full" size="field">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="ask">
                  {t('settings.devices.approvalAsk')}
                </SelectItem>
                <SelectItem value="full">
                  {t('settings.devices.approvalFull')}
                </SelectItem>
              </SelectContent>
            </Select>
          </FormField>
          {approvalMode === 'full' && (
            <Alert variant="destructive">
              <AlertDescription>
                {t('settings.devices.fullAccessWarning')}
              </AlertDescription>
            </Alert>
          )}
        </div>
      </section>

      {/* Connection */}
      <section className="flex flex-col gap-4">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('settings.devices.connection')}
        />
        <DescriptionList layout="columns" size="sm">
          <DescriptionItem label={t('settings.devices.hostLabel')}>
            <span className="font-mono text-xs">
              {device?.hostname || 'unknown host'}
            </span>
            {device?.os ? ` · ${device.os}` : ''}
            {device?.arch ? ` · ${device.arch}` : ''}
            {device?.cli_version ? ` · cli ${device.cli_version}` : ''}
          </DescriptionItem>
          <DescriptionItem label={t('settings.devices.deviceIdLabel')}>
            <div className="flex flex-wrap items-center gap-2">
              <code
                className="text-foreground bg-muted max-w-full truncate rounded-md px-2 py-0.5 font-mono text-xs"
                title={deviceId || undefined}
              >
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
            {t('settings.devices.offlineHint')}
          </p>
        )}
      </section>

      {/* Recent activity */}
      <section className="flex flex-col gap-3">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('settings.devices.auditTitle')}
        />
        <CollapsibleTrigger
          open={auditOpen}
          onOpenChange={(open) => {
            setAuditOpen(open);
            setAuditLoaded(true);
          }}
          controls={auditId}
        >
          {auditOpen
            ? t('settings.devices.auditHide')
            : t('settings.devices.auditShow')}
        </CollapsibleTrigger>
        <Collapsible open={auditOpen} id={auditId}>
          {/* Fetched on first open, then kept so closing can animate. */}
          {auditLoaded && <DeviceAuditList deviceId={deviceId} token={token} />}
        </Collapsible>
      </section>

      <ConfirmationModal
        message={
          device
            ? t('settings.devices.revokeWarning', {
                interpolation: { escapeValue: false },
                name: device.name,
              })
            : ''
        }
        description={t('settings.devices.revokeConsequence')}
        modalState={revokeState}
        setModalState={setRevokeState}
        handleSubmit={handleRevoke}
        submitLabel={t('settings.devices.revoke')}
        variant="destructive"
      />
      {showLeaveModal && (
        <UnsavedChangesDialog
          name={device?.name}
          // Offered only while the edit can be saved; a blank name can't.
          onSave={
            canSave
              ? async () => {
                  await saveDevice();
                  setShowLeaveModal(false);
                  handleGoBack();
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
