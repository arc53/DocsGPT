import { useTranslation } from 'react-i18next';

import { SettingRow } from '@/components/ui/setting-row';
import { Switch } from '@/components/ui/switch';

import { memoryOf } from '../memoryConfig';
import type { MemoryConfig } from '../types';

// Each switch's locale keys under `agents.form.advanced.memory`.
const ROWS: { key: keyof MemoryConfig; label: string; description: string }[] =
  [
    {
      key: 'update_after_conversation',
      label: 'update',
      description: 'updateDescription',
    },
    {
      key: 'save_before_compression',
      label: 'beforeCompression',
      description: 'beforeCompressionDescription',
    },
    { key: 'search', label: 'search', description: 'searchDescription' },
  ];

interface MemoryRowsProps {
  value?: Partial<MemoryConfig> | null;
  /** Whether the agent has a Memory tool, which the switches act on. */
  hasMemoryTool: boolean;
  onChange: (memory: MemoryConfig) => void;
}

/**
 * The memory switches of an agent's Advanced settings, independent of each
 * other. They can be set before the Memory tool is added; a note says they
 * need it.
 *
 * Render inside a `SettingRows`.
 */
export default function MemoryRows({
  value,
  hasMemoryTool,
  onChange,
}: MemoryRowsProps) {
  const { t } = useTranslation();
  const memory = memoryOf(value);
  return (
    <>
      {ROWS.map(({ key, label, description }, index) => (
        <SettingRow
          key={key}
          data-memory-switch={key}
          label={t(`agents.form.advanced.memory.${label}`)}
          description={t(`agents.form.advanced.memory.${description}`)}
          after={
            index === 0 && !hasMemoryTool ? (
              <p className="text-muted-foreground text-xs">
                {t('agents.form.advanced.memory.needsTool')}
              </p>
            ) : undefined
          }
        >
          <Switch
            checked={memory[key]}
            onCheckedChange={(checked) =>
              onChange({ ...memory, [key]: checked })
            }
          />
        </SettingRow>
      ))}
    </>
  );
}
