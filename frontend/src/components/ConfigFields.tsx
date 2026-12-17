import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';

import { ConfigRequirements } from '../modals/types';
import { FormField, type FormFieldProps } from './ui/form-field';
import { Input } from './ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from './ui/select';

type ConfigValues = { [key: string]: any };

interface ConfigFieldsProps {
  configRequirements: ConfigRequirements;
  values: ConfigValues;
  onChange: (key: string, value: any) => void;
  errors?: { [key: string]: string };
  isEditing?: boolean;
  paired?: boolean;
  hasEncryptedCredentials?: boolean;
  /** Surface behind the fields, for the floating labels' notch. */
  labelSurface?: FormFieldProps['labelSurface'];
}

export function shouldShowField(
  spec: ConfigRequirements[string],
  values: ConfigValues,
): boolean {
  if (!spec.depends_on) return true;
  return Object.entries(spec.depends_on).every(
    ([depKey, depValue]) => values[depKey] === depValue,
  );
}

export default function ConfigFields({
  configRequirements,
  values,
  onChange,
  errors = {},
  isEditing = false,
  paired = false,
  hasEncryptedCredentials = false,
  labelSurface,
}: ConfigFieldsProps) {
  const { t } = useTranslation();
  const sortedFields = useMemo(
    () =>
      Object.entries(configRequirements).sort(
        ([, a], [, b]) => (a.order ?? 99) - (b.order ?? 99),
      ),
    [configRequirements],
  );

  if (sortedFields.length === 0) return null;

  return (
    <div
      className={
        paired
          ? 'grid grid-cols-1 gap-x-4 gap-y-5 @xl:grid-cols-2'
          : 'flex flex-col gap-5'
      }
    >
      {sortedFields.map(([key, spec]) => {
        if (!shouldShowField(spec, values)) return null;

        const value = values[key] ?? spec.default ?? '';
        // A saved secret never comes back: the field stays empty and the
        // hint says it is saved.
        const hasEncrypted =
          isEditing && spec.secret && hasEncryptedCredentials;
        const error = errors[key] || undefined;

        if (spec.enum) {
          return (
            <FormField
              key={key}
              label={spec.label || key}
              required={!!spec.required}
              error={error}
              labelSurface={labelSurface}
            >
              <Select
                value={value || spec.default || ''}
                onValueChange={(v) => onChange(key, v)}
              >
                <SelectTrigger size="field" className="w-full">
                  <SelectValue placeholder={spec.label || key} />
                </SelectTrigger>
                <SelectContent>
                  {spec.enum.map((v) => (
                    <SelectItem key={v} value={v}>
                      {v.charAt(0).toUpperCase() +
                        v.slice(1).replace(/_/g, ' ')}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
          );
        }

        return (
          <FormField
            key={key}
            label={spec.label || key}
            required={!!spec.required}
            hint={hasEncrypted ? t('common.savedSecretHint') : undefined}
            error={error}
            labelSurface={labelSurface}
          >
            <Input
              type={
                spec.secret
                  ? 'password'
                  : spec.type === 'number'
                    ? 'number'
                    : 'text'
              }
              value={value}
              onChange={(e) => {
                const v = e.target.value;
                if (spec.type === 'number') {
                  if (v === '') onChange(key, '');
                  else {
                    const num = parseInt(v, 10);
                    if (!isNaN(num)) onChange(key, num);
                  }
                } else {
                  onChange(key, v);
                }
              }}
              placeholder={spec.description || ''}
              min={spec.type === 'number' ? 1 : undefined}
              max={
                spec.type === 'number' && key === 'timeout' ? 300 : undefined
              }
            />
          </FormField>
        );
      })}
    </div>
  );
}
