import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';

import ConfigFields from '../components/ConfigFields';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { Modal, ModalActions } from '../components/ui/modal';
import { ActiveState } from '../models/misc';
import type { AvailableToolType } from './types';
import type useCreateTool from './useCreateTool';

type FieldValue = string | number | boolean;

interface ConfigToolModalProps {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  tool: AvailableToolType | null;
  creation: ReturnType<typeof useCreateTool>;
}

export function ToolCreationAlert({
  creation: { notice, confirmChecked },
}: Pick<ConfigToolModalProps, 'creation'>) {
  const { t } = useTranslation();
  if (!notice) return null;
  return (
    <Alert variant={notice.variant}>
      <AlertDescription>
        {notice.message}{' '}
        {notice.reviewTool && (
          <AlertAction onClick={confirmChecked}>
            {t('settings.tools.addChecked')}
          </AlertAction>
        )}
      </AlertDescription>
    </Alert>
  );
}

export default function ConfigToolModal({
  modalState,
  setModalState,
  tool,
  creation,
}: ConfigToolModalProps) {
  const { create, pending } = creation;
  const { t } = useTranslation();
  const [configValues, setConfigValues] = useState<Record<string, FieldValue>>(
    {},
  );
  const [customName, setCustomName] = useState('');
  const [errors, setErrors] = useState<{ [key: string]: string }>({});

  const configRequirements = useMemo(
    () => tool?.configRequirements ?? {},
    [tool],
  );

  const hasConfig = Object.keys(configRequirements).length > 0;

  const handleFieldChange = (key: string, value: FieldValue) => {
    setConfigValues((prev) => ({ ...prev, [key]: value }));
    if (errors[key]) setErrors((prev) => ({ ...prev, [key]: '' }));
  };

  const validate = () => {
    const newErrors: { [key: string]: string } = {};
    Object.entries(configRequirements).forEach(([key, spec]) => {
      if (spec.depends_on) {
        const visible = Object.entries(spec.depends_on).every(
          ([dk, dv]) => configValues[dk] === dv,
        );
        if (!visible) return;
      }
      if (spec.required && !configValues[key]?.toString().trim()) {
        newErrors[key] = t('modals.configTool.fieldRequired', {
          field: spec.label || key,
        });
      }
      if (spec.type === 'number' && configValues[key] !== undefined) {
        const num = Number(configValues[key]);
        if (isNaN(num) || num < 1) {
          newErrors[key] = t('modals.configTool.positiveNumber');
        }
        if (key === 'timeout' && num > 300) {
          newErrors[key] = t('modals.configTool.maxTimeout');
        }
      }
    });
    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleClose = () => {
    setModalState('INACTIVE');
    setConfigValues({});
    setCustomName('');
    setErrors({});
  };

  const handleAddTool = () => {
    if (!tool || !validate()) return;

    const config: Record<string, FieldValue> = {};
    Object.entries(configRequirements).forEach(([key, spec]) => {
      const val = configValues[key];
      if (val !== undefined && val !== '') {
        config[key] = val;
      } else if (spec.default !== undefined) {
        config[key] = spec.default;
      }
    });

    void create(tool, handleClose, config, customName);
  };

  if (!tool) return null;
  const saving = pending.includes(tool.name);

  return (
    <Modal
      open={modalState === 'ACTIVE'}
      onOpenChange={(o) => !o && handleClose()}
      title={t('modals.configTool.title')}
      size="lg"
      footer={
        <ModalActions
          cancelLabel={t('modals.configTool.closeButton')}
          onCancel={handleClose}
          submitLabel={t('modals.configTool.addButton')}
          onSubmit={handleAddTool}
          pending={saving}
        />
      }
    >
      <div>
        <p className="text-muted-foreground mt-2 text-sm">
          {t('modals.configTool.type')}:{' '}
          <span className="text-foreground font-medium">
            {tool.displayName}
          </span>
        </p>

        <fieldset
          className="mt-6 flex min-w-0 flex-col gap-5"
          disabled={saving}
        >
          <FormField label={t('modals.configTool.customNamePlaceholder')}>
            <Input
              type="text"
              value={customName}
              onChange={(e) => setCustomName(e.target.value)}
              placeholder={tool.displayName}
            />
          </FormField>

          {hasConfig && (
            <ConfigFields
              configRequirements={configRequirements}
              values={configValues}
              onChange={handleFieldChange}
              errors={errors}
            />
          )}
          <ToolCreationAlert creation={creation} />
        </fieldset>
      </div>
    </Modal>
  );
}
