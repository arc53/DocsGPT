import { useTranslation } from 'react-i18next';

import { FormField, type FormFieldProps } from '../components/ui/form-field';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import type { McpTransport } from './types';

/** The saved transport choice shared by the tool editor and the server form. */
export default function McpTransportField({
  value = 'auto',
  onChange,
  disabled,
  labelSurface,
}: {
  value?: McpTransport;
  onChange: (value: string) => void;
  disabled?: boolean;
  labelSurface?: FormFieldProps['labelSurface'];
}) {
  const { t } = useTranslation();
  return (
    <FormField
      label={t('settings.tools.mcp.transport')}
      hint={t('settings.tools.mcp.transportHint')}
      labelSurface={labelSurface}
    >
      <Select value={value} onValueChange={onChange} disabled={disabled}>
        <SelectTrigger size="field" className="w-full">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {(['auto', 'http', 'sse'] as const).map((transport) => (
            <SelectItem key={transport} value={transport}>
              {t(`settings.tools.mcp.transports.${transport}`)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </FormField>
  );
}
