import {
  ChartColumn,
  Maximize2,
  Minimize2,
  RotateCw,
  Table2,
} from 'lucide-react';
import {
  type MouseEvent as ReactMouseEvent,
  type ReactNode,
  memo,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import conversationService from '../api/services/conversationService';
import { ACTIONS } from '../components/ui/actions';
import { resetBottomTint } from '../components/ui/bar-tint-reset';
import { Button } from '../components/ui/button';
import { Collapsible, CollapsibleTrigger } from '../components/ui/collapsible';
import { ActionMenu } from '../components/ui/dropdown-menu';
import { IconButton } from '../components/ui/icon-button';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '../components/ui/table';
import { useDarkTheme } from '../hooks';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import { downloadBlob } from '../utils/browserUtils';
import StreamingStatusLine from './StreamingStatusLine';
import type { ToolCallsType } from './types';
import { Visual as VisualHost, type VisualEvent } from './visualHost';
import { rememberedHeight } from './visualMemory';
import { type VisualBlock, visualText } from './visualText';
import { visualTheme, type VisualTheme } from './visualTheme';
import { cn } from '@/lib/utils';

/** A visual that loads faster than this says nothing about it. */
const QUIET_LOAD_MS = 400;
const HAS_SCRIPT = /<script|\son[a-z]+\s*=/i;

/** The picture in a base64 data address, without a request for it. */
const pngBlob = (address: string) => {
  const bytes = atob(address.slice(address.indexOf(',') + 1));
  return new Blob([Uint8Array.from(bytes, (byte) => byte.charCodeAt(0))], {
    type: 'image/png',
  });
};

/** What the server keeps of a visual. With `off` it sends text, not the page. */
type VisualPage =
  | { mode: 'on' | 'no_scripts'; html: string }
  | { mode: 'off'; blocks: VisualBlock[] };

type StopReason = Extract<VisualEvent, { type: 'stopped' }>['reason'];

/** What went wrong in the current run, the first of each kind. */
type Troubles = {
  stopped?: StopReason;
  error?: string;
  /** The site it wanted something from; '' when unknown. */
  blocked?: string;
  field?: boolean;
};

type VisualViewProps = {
  toolCall: ToolCallsType;
  isLive: boolean;
  /** The ordinary step, for a call that drew nothing. */
  fallback: ReactNode;
};

/** A page the model wrote (`show_visual`), drawn in the answer as part of it. */
export default function VisualView({
  toolCall,
  isLive,
  fallback,
}: VisualViewProps) {
  const { t } = useTranslation();
  if (isLive)
    return (
      <StreamingStatusLine
        label={t('conversation.streamingStatus.drawingVisual')}
        className="my-2 ml-6"
      />
    );
  if (toolCall.status === 'error' || !toolCall.visual) return fallback;
  const { id, title } = toolCall.visual;
  return <Visual key={id} id={id} title={title} />;
}

/** Reads a visual's page; null while it loads, `failed` when it can't be read. */
function useVisualPage(id: string) {
  const token = useSelector(selectToken);
  const [page, setPage] = useState<VisualPage | 'failed' | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let isCurrent = true;
    const read = async () => {
      const response = await conversationService.getVisual(id, token);
      if (!response.ok) throw new Error();
      return (await response.json()).visual;
    };
    read().then(
      (visual) => isCurrent && setPage(visual),
      () => isCurrent && setPage('failed'),
    );
    return () => {
      isCurrent = false;
    };
  }, [id, token, attempt]);
  const readAgain = () => {
    setPage(null);
    setAttempt(attempt + 1);
  };
  return { page, readAgain };
}

/** Memoized: the answer around it renders again with every word that arrives. */
const Visual = memo(function Visual({
  id,
  title,
}: {
  id: string;
  title: string;
}) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const [isDark] = useDarkTheme();
  const { page, readAgain } = useVisualPage(id);
  const slotRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDialogElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const expandRef = useRef<HTMLButtonElement>(null);
  const hostRef = useRef<VisualHost | null>(null);
  const themeRef = useRef<VisualTheme>(null);
  const [run, setRun] = useState<'loading' | 'ready' | 'failed'>('loading');
  const [troubles, setTroubles] = useState<Troubles>({});
  const [charts, setCharts] = useState(0);
  const [asTable, setAsTable] = useState(false);
  const [expanded, setExpanded] = useState(false);

  const collapse = useCallback(() => cardRef.current?.close(), []);

  const onEvent = useCallback(
    (event: VisualEvent) => {
      const note = (trouble: Troubles) =>
        setTroubles((known) => ({ ...trouble, ...known }));
      switch (event.type) {
        case 'loading':
          setRun('loading');
          setTroubles({});
          setCharts(0);
          setAsTable(false);
          break;
        case 'ready':
          setRun('ready');
          break;
        case 'stopped':
          note({ stopped: event.reason });
        // falls through
        case 'failed':
          collapse();
          setRun('failed');
          break;
        case 'error':
          note({ error: event.message });
          break;
        case 'blocked':
          note({ blocked: event.host });
          break;
        case 'field':
          note({ field: true });
          break;
        case 'charts':
          setCharts(event.count);
          break;
        case 'key': {
          // The key never reached this page; the app's own listeners get it.
          const wasOpen = cardRef.current?.open;
          collapse();
          if (event.key === 'Escape' && wasOpen) break;
          document.dispatchEvent(
            new KeyboardEvent('keydown', {
              key: event.key === 'Search' ? 'k' : 'Escape',
              metaKey: event.key === 'Search',
              bubbles: true,
            }),
          );
          break;
        }
        case 'pressed':
          // Open menus close, and the chat stops following its end.
          if (cardRef.current?.open) break;
          for (const type of ['pointerdown', 'mousedown', 'click'])
            slotRef.current?.dispatchEvent(
              new MouseEvent(type, { bubbles: true }),
            );
          break;
      }
    },
    [collapse],
  );

  // Keeps the place of a visual seen before while its page is being read.
  useLayoutEffect(() => {
    const box = boxRef.current;
    if (page || !box) return;
    box.style.minHeight = `${rememberedHeight(id, box.clientWidth) ?? 0}px`;
    return () => {
      box.style.minHeight = '';
    };
  }, [page, id]);

  // The running frame only gets the new colours; only a new page restarts it.
  useLayoutEffect(() => {
    const theme = visualTheme(isDark ? 'dark' : 'light');
    if (expanded) theme.vars['--background'] = theme.vars['--card'];
    themeRef.current = theme;
    hostRef.current?.setTheme(theme);
  }, [isDark, expanded]);

  const mode = page && page !== 'failed' ? page.mode : null;
  const html = page && page !== 'failed' && page.mode !== 'off' && page.html;
  useLayoutEffect(() => {
    if (!html || !boxRef.current || !themeRef.current) return;
    const host = new VisualHost(boxRef.current, {
      id,
      html,
      title: t('conversation.visual.frameTitle', { title }),
      theme: themeRef.current,
      scripts: mode === 'on',
      onEvent,
    });
    hostRef.current = host;
    return () => {
      hostRef.current = null;
      host.destroy();
    };
  }, [id, title, html, mode, onEvent, t]);

  const isFailed = page === 'failed' || run === 'failed';
  const isLoading = !isFailed && mode !== 'off' && run === 'loading';
  const [isSlow, setIsSlow] = useState(false);
  useEffect(() => {
    if (!isLoading) return;
    const timer = setTimeout(() => setIsSlow(true), QUIET_LOAD_MS);
    return () => {
      clearTimeout(timer);
      setIsSlow(false);
    };
  }, [isLoading]);

  // Only once the visual is back in the answer: a slot that is empty for a
  // moment makes the chat shorter, and it jumps.
  useLayoutEffect(() => {
    if (!expanded && slotRef.current) slotRef.current.style.minHeight = '';
  }, [expanded]);

  // Chrome lets Tab go from a modal dialog into a frame behind it.
  useEffect(() => {
    if (!expanded) return;
    const takeBack = () =>
      setTimeout(() => {
        const card = cardRef.current;
        const { activeElement } = document;
        if (
          activeElement?.tagName === 'IFRAME' &&
          !card?.contains(activeElement)
        )
          card?.querySelector('button')?.focus();
      });
    window.addEventListener('blur', takeBack);
    return () => window.removeEventListener('blur', takeBack);
  }, [expanded]);

  const expand = () => {
    const slot = slotRef.current;
    if (slot) slot.style.minHeight = `${slot.offsetHeight}px`;
    cardRef.current?.showModal();
    setExpanded(true);
  };
  const onClose = () => {
    setExpanded(false);
    resetBottomTint();
    requestAnimationFrame(() =>
      expandRef.current?.focus({ preventScroll: true }),
    );
  };
  const onPressCard = (event: ReactMouseEvent<HTMLDialogElement>) => {
    const card = event.currentTarget;
    if (!card.open || event.target !== card) return;
    const { left, right, top, bottom } = card.getBoundingClientRect();
    const { clientX, clientY } = event;
    const isInside =
      clientX >= left &&
      clientX <= right &&
      clientY >= top &&
      clientY <= bottom;
    if (!isInside) collapse();
  };

  const toggleTable = () => {
    hostRef.current?.showAsTable(!asTable);
    setAsTable(!asTable);
  };
  const download = async (format: 'csv' | 'png') => {
    const name = title.replace(/[^\p{L}\p{N} _-]+/gu, '').trim() || 'visual';
    for (let chart = 0; chart < charts; chart++) {
      const file = await hostRef.current?.exportChart(format, chart);
      if (!file) {
        dispatch(
          showActionToast({
            variant: 'destructive',
            message: t('common.actionFailed'),
          }),
        );
        return;
      }
      const blob =
        format === 'png'
          ? pngBlob(file)
          : new Blob([file], { type: 'text/csv;charset=utf-8' });
      downloadBlob(blob, `${name}${chart ? ` ${chart + 1}` : ''}.${format}`);
    }
  };

  const TableIcon = asTable ? ChartColumn : Table2;
  const tableLabel = t(
    asTable ? 'conversation.visual.chart' : 'conversation.visual.table',
  );
  const options = [
    ...(charts > 0
      ? [
          { label: tableLabel, icon: TableIcon, onClick: toggleTable },
          {
            label: t('conversation.visual.csv'),
            icon: ACTIONS.download.icon,
            onClick: () => void download('csv'),
          },
          {
            label: t('conversation.visual.png'),
            icon: ACTIONS.download.icon,
            onClick: () => void download('png'),
          },
        ]
      : []),
    {
      label: t('conversation.visual.reload'),
      icon: RotateCw,
      onClick: () => void hostRef.current?.reload(),
    },
  ];

  const line = () => {
    const { stopped, blocked, field, error } = troubles;
    const site = blocked ? ` (${blocked})` : '';
    if (mode === 'off') return t('conversation.visual.off');
    if (isLoading) return '';
    if (stopped)
      return t(
        `conversation.visual.${stopped === 'left' || stopped === 'froze' ? stopped : 'slow'}`,
      );
    if (isFailed)
      return blocked === undefined
        ? t('conversation.visual.failed')
        : t('conversation.visual.internet', { site });
    if (field) return t('conversation.visual.field');
    if (blocked !== undefined)
      return t('conversation.visual.partInternet', { site });
    if (error) return t('conversation.visual.part');
    return mode === 'no_scripts' && html && HAS_SCRIPT.test(html)
      ? t('conversation.visual.still')
      : '';
  };
  const words = line();
  const blocks =
    page && page !== 'failed' && page.mode === 'off'
      ? page.blocks
      : isFailed && html && troubles.stopped !== 'froze'
        ? visualText(html)
        : null;
  // Needing the internet doesn't pass; anything else may work the next time.
  const canRetry =
    isFailed && (troubles.stopped || troubles.blocked === undefined);

  return (
    // Stretched to the column: a wide table of the text version scrolls inside
    // it and doesn't widen the answer.
    <div className="w-full min-w-0">
      <div
        ref={slotRef}
        data-visual
        // 8px wider on each side than the text: the page keeps 8px inside for
        // its focus rings, so its text lines up with the answer's.
        className="group/visual relative mt-8 mr-3 mb-4 ml-4 min-h-6 min-w-0 [overflow-anchor:none]"
      >
        {mode !== 'off' && (
          // One element for both sizes: a frame that moves in the page restarts.
          <dialog
            ref={cardRef}
            tabIndex={-1} // Firefox makes a dialog a stop of its own
            aria-label={title}
            role={expanded ? undefined : 'group'}
            onClose={onClose}
            onClick={onPressCard}
            onKeyDown={(event) => {
              // The dialog closes itself; nothing behind it may close too.
              if (expanded && event.key === 'Escape') event.stopPropagation();
            }}
            className={cn(
              'text-foreground static m-0 block h-auto max-h-none w-auto max-w-none overflow-visible border-0 bg-transparent p-0',
              expanded &&
                'bg-card shadow-modal fixed inset-0 m-auto h-fit max-h-[min(86dvh,calc(100dvh-80px))] w-[min(92vw,1176px)] overflow-auto overscroll-contain rounded-2xl p-4 backdrop:bg-black/25 backdrop:backdrop-blur-xs max-sm:h-dvh max-sm:max-h-none max-sm:w-screen max-sm:rounded-none dark:backdrop:bg-black/50',
            )}
          >
            {expanded ? (
              <div className="bg-card sticky top-0 z-10 mb-2 flex justify-end gap-2">
                {charts > 0 && (
                  <Button place="row" variant="ghost" onClick={toggleTable}>
                    <TableIcon aria-hidden />
                    {tableLabel}
                  </Button>
                )}
                <Button
                  place="row"
                  variant="ghost"
                  autoFocus
                  onClick={collapse}
                >
                  <Minimize2 aria-hidden />
                  {t('sidePanel.collapse')}
                </Button>
              </div>
            ) : (
              run === 'ready' && (
                // In the gap above the page: a slider's value in its top right
                // corner stays readable while the reader drags it.
                <div className="bg-background absolute -top-7 right-2 z-20 flex rounded-full border opacity-0 shadow-xs transition-opacity group-focus-within/visual:opacity-100 group-hover/visual:opacity-100 has-data-[state=open]:opacity-100 motion-reduce:transition-none pointer-coarse:opacity-100">
                  <ActionMenu
                    size="panel"
                    options={options}
                    triggerLabel={t('conversation.visual.more')}
                  />
                  <IconButton
                    ref={expandRef}
                    place="row"
                    variant="ghost-muted"
                    side="bottom"
                    label={t('sidePanel.expand')}
                    icon={Maximize2}
                    onClick={expand}
                  />
                </div>
              )
            )}
            <div ref={boxRef} />
          </dialog>
        )}
        {isLoading && isSlow && (
          <StreamingStatusLine
            label={t('conversation.streamingStatus.drawingVisual')}
            className="absolute top-0 left-2"
          />
        )}
        {words && (
          <div className="mx-2 text-sm">
            <div className="flex min-h-8 flex-wrap items-center gap-x-3">
              <p role="status" className="text-muted-foreground">
                {words}
              </p>
              {canRetry && (
                <Button
                  place="row"
                  variant="outline"
                  onClick={() =>
                    html ? void hostRef.current?.reload() : readAgain()
                  }
                >
                  <ACTIONS.retry.icon aria-hidden />
                  {t(
                    troubles.stopped
                      ? 'conversation.visual.again'
                      : 'actions.retry',
                  )}
                </Button>
              )}
            </div>
            {!!blocks?.length && (
              <>
                <p className="text-muted-foreground mb-2">
                  {t('conversation.visual.asText')}
                </p>
                <TextVersion blocks={blocks} />
              </>
            )}
            {troubles.error && <Details message={troubles.error} />}
          </div>
        )}
      </div>
    </div>
  );
});

function Details({ message }: { message: string }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <>
      <CollapsibleTrigger open={open} onOpenChange={setOpen} controls={id}>
        {t('conversation.toolApproval.details')}
      </CollapsibleTrigger>
      <Collapsible id={id} open={open}>
        <p className="text-muted-foreground">
          {t('conversation.visual.reported')}{' '}
          <code className="text-xs wrap-anywhere">{message}</code>
        </p>
      </Collapsible>
    </>
  );
}

const isNumber = (text: string) => /\d/.test(text) && !/\p{L}/u.test(text);

/** A visual's words and tables: a stranger's text, so never read as Markdown. */
function TextVersion({ blocks }: { blocks: VisualBlock[] }) {
  return (
    <div className="flex flex-col gap-2 tabular-nums">
      {blocks.map((block, index) =>
        block.kind === 'text' ? (
          <p key={index} className="wrap-anywhere">
            {block.text}
          </p>
        ) : (
          <TextTable key={index} rows={block.rows} />
        ),
      )}
    </div>
  );
}

function TextTable({
  rows,
}: Pick<Extract<VisualBlock, { kind: 'table' }>, 'rows'>) {
  const columns = Math.max(0, ...rows.map((row) => row.length));
  const isNumeric = Array.from(
    { length: columns },
    (_, column) =>
      column > 0 && rows.some((row) => isNumber(row[column]?.text ?? '')),
  );
  const drawRow = (row: (typeof rows)[number], index: number) => (
    <TableRow key={index}>
      {row.map((cell, column) => {
        const Cell = cell.head ? TableHeader : TableCell;
        return (
          <Cell key={column} align={isNumeric[column] ? 'right' : 'left'}>
            {cell.text}
          </Cell>
        );
      })}
    </TableRow>
  );
  const heads = rows[0]?.every((cell) => cell.head) ? 1 : 0;
  return (
    <TableContainer>
      <Table minWidth="min-w-0">
        {heads > 0 && <TableHead>{drawRow(rows[0], 0)}</TableHead>}
        <TableBody>{rows.slice(heads).map(drawRow)}</TableBody>
      </Table>
    </TableContainer>
  );
}
