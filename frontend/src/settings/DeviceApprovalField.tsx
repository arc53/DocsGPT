import { useId } from 'react';
import { useTranslation } from 'react-i18next';

import type { ApprovalMode } from '../api/services/devicesService';
import { Alert, AlertDescription } from '../components/ui/alert';
import { FormField } from '../components/ui/form-field';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';

/** The draft approval choice and the consequence of that choice. */
export default function DeviceApprovalField({
  value,
  onChange,
  labelSurface,
  disabled = false,
}: {
  value: ApprovalMode;
  onChange: (value: ApprovalMode) => void;
  labelSurface: 'card' | 'background';
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  const warningId = useId();
  return (
    <div className="grid gap-x-4 gap-y-2 @2xl:grid-cols-2">
      <FormField
        label={t('settings.devices.approvalMode')}
        labelSurface={labelSurface}
        disabled={disabled}
        hint={
          value === 'ask'
            ? t('settings.devices.approvalAskDescription')
            : undefined
        }
      >
        <Select
          value={value}
          onValueChange={(mode) => onChange(mode as ApprovalMode)}
          disabled={disabled}
        >
          <SelectTrigger
            className="w-full"
            aria-describedby={value === 'full' ? warningId : undefined}
          >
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
      {value === 'full' && (
        <Alert variant="warning" id={warningId} className="col-span-full">
          <AlertDescription>
            {t('settings.devices.fullAccessWarning')}
          </AlertDescription>
        </Alert>
      )}
    </div>
  );
}
