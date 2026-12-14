import { ComposerButton, type ComposerFit } from './ComposerButton';
import { Wrench } from 'lucide-react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { formatCount } from '../../utils/dateTimeUtils';
import {
  MultiSelectPopover,
  type MultiSelectPopoverItem,
} from '../MultiSelectPopover';
import PickerFooter from '../PickerFooter';
import { Badge } from '../ui/badge';

type ToolsTriggerProps = ComposerFit & {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  items: MultiSelectPopoverItem[];
  selectedIds: string[];
  onToggle: (id: string) => void;
  loading: boolean;
  /** Shown above the link, e.g. connections that need signing in again. */
  notice?: ReactNode;
  /** Opens the add-tool modal; the picker closes first. */
  onAddTool: () => void;
  /** The kind filter drawn under the search (`useToolKindFilter`). */
  filters?: ReactNode;
};

export default function ToolsTrigger({
  compact = false,
  measuring = false,
  open,
  onOpenChange,
  items,
  selectedIds,
  onToggle,
  loading,
  notice,
  onAddTool,
  filters,
}: ToolsTriggerProps) {
  const { t } = useTranslation();
  const count = selectedIds.length;

  const trigger = (
    <ComposerButton
      measuring={measuring}
      compact={compact && count < 1}

      type="button"
      variant="outline"

      className="max-w-[130px] justify-start"
      label={
        count > 0
          ? t('settings.tools.triggerLabel', {
              count,
              formatted: formatCount(count),
            })
          : t('settings.tools.label')
      }
    >
      <Wrench className="size-4" />
      {!compact && (
        <span className="text-foreground truncate overflow-hidden">
          {t('settings.tools.label')}
        </span>
      )}
      {/* The tools on in this chat, so the pill shows it without opening
              the picker. The aria-label says it for screen readers. */}
      {count > 0 && (
        <Badge className="tabular-nums" aria-hidden="true">
          {formatCount(count)}
        </Badge>
      )}
    </ComposerButton>
  );
  if (measuring) return trigger;
  return (
    <MultiSelectPopover
      open={open}
      onOpenChange={onOpenChange}
      title={t('settings.tools.label')}
      items={items}
      selectedIds={selectedIds}
      onToggle={onToggle}
      searchPlaceholder={t('settings.tools.searchPlaceholder')}
      emptyMessage={t('settings.tools.noToolsFound')}
      loading={loading}
      // What is on when it opens comes first; a lone group needs no heading.
      selectedFirst
      loneGroupHeading={false}
      filters={filters}
      footer={
        <div className="flex flex-col gap-3">
          {notice}
          <PickerFooter
            to="/settings/tools"
            linkLabel={t('settings.tools.manageTools')}
            onNavigate={() => onOpenChange(false)}
            actionLabel={t('settings.tools.addTool')}
            onAction={() => {
              onOpenChange(false);
              onAddTool();
            }}
          />
        </div>
      }
      trigger={trigger}
    />
  );
}
