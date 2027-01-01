import { Maximize, Minus, Plus, ScanText } from 'lucide-react';
import { Tabs as TabsPrimitive } from 'radix-ui';
import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { IconButton } from '@/components/ui/icon-button';
import { InlineMessage } from '@/components/ui/inline-message';
import { Tabs, TabsTrigger } from '@/components/ui/tabs';
import { useAvoidToasts } from '@/components/ui/toast-layout';
import { cn } from '@/lib/utils';

import type { FileFit, FileSheet, FileState } from './fileHost';
import type { FileKind } from './fileMessages';

/** So much of the next sheet stays in sight, to be reached without a wheel. */
const NEXT_TAB_PX = 40;

/** Word and PDF have margins that a phone has no room for. */
export const hasTextFit = (kind: FileKind) => kind === 'docx' || kind === 'pdf';

/** What the last button does now; a workbook has no page to fit. */
function nextFit(kind: FileKind, zoom: FileState['zoom'], isPhone: boolean) {
  if (kind === 'xlsx') return null;
  if (!isPhone || !hasTextFit(kind) || !zoom.canFitText)
    return { to: 'page', label: 'fitWidth', icon: Maximize } as const;
  return zoom.fit === 'text'
    ? ({ to: 'page', label: 'showPage', icon: Maximize } as const)
    : ({ to: 'text', label: 'fitText', icon: ScanText } as const);
}

type FilePreviewBarProps = {
  kind: FileKind;
  state: FileState;
  isPhone: boolean;
  /** The id of the box with the file, which the sheets' tabs switch. */
  fileId: string;
  onZoom: (to: 'in' | 'out' | FileFit) => void;
  onSheet: (id: string) => void;
};

/**
 * The one bar under a file: its sheets, or the page in view, at the left and
 * the zoom at the right.
 */
export default function FilePreviewBar({
  kind,
  state,
  isPhone,
  fileId,
  onZoom,
  onSheet,
}: FilePreviewBarProps) {
  const { t } = useTranslation();
  const barRef = useRef<HTMLDivElement>(null);
  useAvoidToasts(barRef);
  const { place, sheets, zoom, originalCount } = state;
  const limited = originalCount !== undefined;
  const fit = nextFit(kind, zoom, isPhone);

  return (
    <div
      ref={barRef}
      data-slot="file-bar"
      className={cn(
        'border-border bg-background flex shrink-0 items-center gap-x-2 border-t pr-2',
        limited ? 'flex-wrap' : 'h-11',
        sheets ? 'pl-1' : 'pl-6',
      )}
    >
      {limited && (
        <InlineMessage
          level="warning"
          role="status"
          className={cn('mt-2 basis-full', sheets && 'ml-3')}
        >
          {sheets
            ? t('components.artifact.file.sheetsLimited', {
                shown: sheets.length,
                total: originalCount,
              })
            : t('components.artifact.file.pagesLimited', {
                shown: place?.count,
                total: originalCount,
              })}
        </InlineMessage>
      )}
      {sheets ? (
        <SheetTabs sheets={sheets} fileId={fileId} onSheet={onSheet} />
      ) : (
        <span
          className={cn(
            'text-muted-foreground min-w-0 flex-1 text-xs tabular-nums',
            !limited && 'truncate',
          )}
        >
          {place &&
            (kind === 'pptx'
              ? t('components.artifact.file.slide', {
                  at: place.at,
                  total: place.count,
                })
              : t('pagination.pageOf', {
                  currentPage: place.at,
                  totalPages: place.count,
                }))}
        </span>
      )}
      <div
        className={cn('flex shrink-0 items-center gap-0.5', limited && 'h-11')}
      >
        <IconButton
          place="row"
          variant="ghost-muted"
          label={t('agents.workflow.zoomOut')}
          icon={Minus}
          onClick={() => onZoom('out')}
        />
        <span className="text-foreground w-11 text-center text-xs tabular-nums">
          {Math.round(zoom.percent)}%
        </span>
        <IconButton
          place="row"
          variant="ghost-muted"
          label={t('agents.workflow.zoomIn')}
          icon={Plus}
          onClick={() => onZoom('in')}
        />
        {fit && (
          <IconButton
            place="row"
            variant="ghost-muted"
            label={t(`components.artifact.file.${fit.label}`)}
            icon={fit.icon}
            onClick={() => onZoom(fit.to)}
          />
        )}
      </div>
    </div>
  );
}

/** A workbook's sheets. Many of them scroll sideways, as in any workbook. */
function SheetTabs({
  sheets,
  fileId,
  onSheet,
}: {
  sheets: FileSheet[];
} & Pick<FilePreviewBarProps, 'fileId' | 'onSheet'>) {
  const { t } = useTranslation();
  const listRef = useRef<HTMLDivElement>(null);
  // The file needs a moment to switch; the tab doesn't. `after` is what the
  // file said last when the reader picked: its next word counts again.
  const [picked, setPicked] = useState<{ id: string; after: FileSheet[] }>();
  const asked = useRef<typeof picked>(undefined);
  const current =
    picked?.after === sheets
      ? picked.id
      : (sheets.find((sheet) => sheet.current)?.id ?? '');

  useLayoutEffect(() => {
    const list = listRef.current;
    const tab = list?.querySelector('[data-state="active"]');
    if (!list || !tab) return;
    const [around, own] = [list, tab].map((one) => one.getBoundingClientRect());
    const before = own.left - NEXT_TAB_PX - around.left;
    const after = own.right + NEXT_TAB_PX - around.right;
    if (before < 0) list.scrollLeft += before;
    else if (after > 0) list.scrollLeft += Math.min(after, before);
  }, [current]);

  return (
    <Tabs
      value={current}
      onValueChange={(id) => {
        // A press says it twice: Radix picks on the focus and on the press.
        if (asked.current?.id === id && asked.current.after === sheets) return;
        asked.current = { id, after: sheets };
        setPicked(asked.current);
        onSheet(id);
      }}
      className="min-w-0 flex-1"
    >
      <TabsPrimitive.List
        ref={listRef}
        aria-label={t('components.artifact.file.sheets')}
        // Room inside for the focus rings, which a scroller cuts off.
        className="no-scrollbar flex h-11 items-center overflow-x-auto px-1"
      >
        {sheets.map((sheet) => (
          <TabsTrigger
            key={sheet.id}
            value={sheet.id}
            aria-controls={fileId}
            className="shrink-0"
          >
            <span title={sheet.name} className="max-w-60 truncate">
              {sheet.name}
            </span>
          </TabsTrigger>
        ))}
      </TabsPrimitive.List>
    </Tabs>
  );
}
