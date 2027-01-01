import { ChartColumn, RotateCw, Table2 } from 'lucide-react';
import {
  type ReactNode,
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch } from 'react-redux';

import { ACTIONS } from '../components/ui/actions';
import { Button } from '../components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '../components/ui/table';
import VisualCard, { VisualDetails } from '../components/VisualCard';
import { useDarkTheme } from '../hooks';
import { showActionToast } from '../notifications/actionToastSlice';
import { downloadBlob } from '../utils/browserUtils';
import { MovedSlidersContext } from './movedSliders';
import StreamingStatusLine from './StreamingStatusLine';
import type { ToolCallsType } from './types';
import { Visual as VisualHost, type VisualEvent } from './visualHost';
import { rememberedHeight } from './visualMemory';
import { cleanLabel } from './visualMessages';
import { useReadVisual, type VisualPage } from './visualPage';
import type { VisualBlock } from './visualText';
import { visualTheme, type VisualTheme } from './visualTheme';
import { cn } from '@/lib/utils';

/** A visual that loads faster than this says nothing about it. */
const QUIET_LOAD_MS = 400;
/** Nothing proves that a slider moves, so the buttons stay so long for a finger. */
const BUTTONS_STAY_MS = 3000;
/** Characters of its title that go with a question, as the server takes. */
const MAX_SENT_TITLE = 60;
const HAS_SCRIPT = /<script|\son[a-z]+\s*=/i;

/** The picture in a base64 data address, without a request for it. */
const pngBlob = (address: string) => {
  const bytes = atob(address.slice(address.indexOf(',') + 1));
  return new Blob([Uint8Array.from(bytes, (byte) => byte.charCodeAt(0))], {
    type: 'image/png',
  });
};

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
  /** The ordinary step, for a call that never came back. */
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
  if (toolCall.status === 'error') {
    // Why it was refused is written for the model.
    const reason = toolCall.error || toolCall.result;
    return (
      <div className="my-2 mr-5 ml-6 text-sm">
        <p role="status" className="text-muted-foreground">
          {t('conversation.visual.failed')}
        </p>
        {typeof reason === 'string' && reason && (
          <VisualDetails message={reason} />
        )}
      </div>
    );
  }
  if (!toolCall.visual) return fallback;
  const { id, title } = toolCall.visual;
  return <Visual key={id} id={id} title={title} />;
}

/** A visual's page; null while it loads, `failed` when it can't be read. */
function useVisualPage(id: string) {
  const readVisual = useReadVisual();
  const [page, setPage] = useState<VisualPage | 'failed' | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let isCurrent = true;
    readVisual(id).then(
      (visual) => isCurrent && setPage(visual),
      () => isCurrent && setPage('failed'),
    );
    return () => {
      isCurrent = false;
    };
  }, [id, readVisual, attempt]);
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
  const cardRef = useRef<HTMLDialogElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const hostRef = useRef<VisualHost | null>(null);
  const themeRef = useRef<VisualTheme>(null);
  const [run, setRun] = useState<'loading' | 'ready' | 'failed'>('loading');
  const [troubles, setTroubles] = useState<Troubles>({});
  const [charts, setCharts] = useState(0);
  const [asTable, setAsTable] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [inUse, setInUse] = useState(false);

  const sliders = useContext(MovedSlidersContext);
  const collapse = useCallback(
    () => cardRef.current?.dispatchEvent(new Event('cancel')),
    [],
  );
  const leftAt = useRef(-Infinity);
  const onRested = useCallback((elsewhere: boolean) => {
    if (elsewhere) leftAt.current = performance.now();
    setInUse(false);
  }, []);

  const sentTitle = cleanLabel(title, MAX_SENT_TITLE);
  const onEvent = useCallback(
    (event: VisualEvent) => {
      const note = (trouble: Troubles) =>
        setTroubles((known) => ({ ...trouble, ...known }));
      /** Open menus close, and the chat stops following its end. */
      const press = () => {
        if (cardRef.current?.open) return;
        for (const type of ['pointerdown', 'mousedown', 'click'])
          cardRef.current?.dispatchEvent(
            new MouseEvent(type, { bubbles: true }),
          );
      };
      switch (event.type) {
        case 'loading':
          sliders?.drop(id);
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
          sliders?.drop(id);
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
        case 'slider': {
          const { slider, label, value, moved } = event;
          // A finger that drags makes no press, and the chat would jump when
          // the values above the message box take their room.
          if (moved) press();
          if (sentTitle)
            sliders?.[moved ? 'move' : 'follow']({
              visualId: id,
              slider,
              value: { visual: sentTitle, label, value },
            });
          break;
        }
        case 'results':
          sliders?.show(
            id,
            event.results.map((result) => ({
              visual: sentTitle,
              ...result,
              result: true,
            })),
          );
          break;
        case 'key': {
          // The key never reached this page; the app's own listeners get it.
          if (event.key === 'Escape' && cardRef.current?.open) {
            collapse();
            break;
          }
          // At once: nothing can open over a modal dialog.
          cardRef.current?.close();
          const beforeShortcut = document.activeElement;
          const isTaken = !document.dispatchEvent(
            new KeyboardEvent('keydown', {
              key: event.key === 'Search' ? 'k' : 'Escape',
              metaKey: event.key === 'Search',
              bubbles: true,
              cancelable: true,
            }),
          );
          // Give the search a place to return to beside the visual, unless
          // it already moved focus into its own field.
          if (
            isTaken &&
            event.key === 'Search' &&
            document.activeElement === beforeShortcut
          )
            cardRef.current?.focus({ preventScroll: true });
          break;
        }
        case 'sliding':
          if (performance.now() - leftAt.current < BUTTONS_STAY_MS) break;
          if (!cardRef.current?.open) setInUse(true);
          break;
        case 'pressed':
          if (!cardRef.current?.open) setInUse(true);
          press();
          break;
      }
    },
    [collapse, sliders, id, sentTitle],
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
      title: t('conversation.visual.frameTitle', {
        title,
        interpolation: { escapeValue: false },
      }),
      theme: themeRef.current,
      scripts: mode === 'on',
      onEvent,
    });
    hostRef.current = host;
    return () => {
      hostRef.current = null;
      host.destroy();
      sliders?.drop(id);
    };
  }, [id, title, html, mode, onEvent, sliders, t]);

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

  const view = charts
    ? {
        label: t(
          asTable ? 'conversation.visual.chart' : 'conversation.visual.table',
        ),
        icon: asTable ? ChartColumn : Table2,
        onClick: toggleTable,
      }
    : undefined;
  const options = [
    ...(charts > 0
      ? [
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
    page &&
    page !== 'failed' &&
    (mode === 'off' || (isFailed && troubles.stopped !== 'froze'))
      ? page.blocks
      : null;
  // Needing the internet doesn't pass; anything else may work the next time.
  const canRetry =
    isFailed && (troubles.stopped || troubles.blocked === undefined);

  return (
    // Stretched to the column: a wide table of the text version scrolls inside
    // it and doesn't widen the answer.
    <div className="w-full min-w-0">
      <VisualCard
        title={title}
        cardRef={cardRef}
        isTitled={charts > 0}
        drawing={mode !== 'off' && <div ref={boxRef} />}
        isReady={run === 'ready'}
        view={view}
        options={options}
        expanded={expanded}
        onExpandedChange={setExpanded}
        inUse={inUse}
        onRested={onRested}
        // 8px wider on each side than the text: the page keeps 8px inside for
        // its focus rings, so its text lines up with the answer's.
        className="mr-3 ml-4"
      >
        {isLoading && isSlow && (
          <StreamingStatusLine
            label={t('conversation.streamingStatus.drawingVisual')}
            className="absolute top-2 left-2"
          />
        )}
        {words && (
          <div className="mx-2 mb-1 text-sm">
            <div
              className={cn(
                'flex min-h-8 flex-wrap items-center gap-x-3 gap-y-2',
                canRetry && 'mb-2',
              )}
            >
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
            {troubles.error && <VisualDetails message={troubles.error} />}
          </div>
        )}
      </VisualCard>
    </div>
  );
});

const isNumber = (text: string) => /\d/.test(text) && !/\p{L}/u.test(text);

/** A visual's words and tables: a stranger's text, so never read as Markdown. */
function TextVersion({ blocks }: { blocks: VisualBlock[] }) {
  return (
    <div className="flex flex-col gap-2 tabular-nums">
      {blocks.map((block, index) =>
        block.kind === 'text' ? (
          <p key={index} className="wrap-anywhere whitespace-pre-line">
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
