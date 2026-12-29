import { Code, Workflow } from 'lucide-react';
import {
  type UIEvent,
  memo,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import type { RenderResult } from 'mermaid';
import { useTranslation } from 'react-i18next';

import StreamingStatusLine from '../conversation/StreamingStatusLine';
import { loadFont } from '../conversation/visualHost';
import { useDarkTheme } from '../hooks';
import { downloadBlob } from '../utils/browserUtils';
import { renderMermaidDiagram } from './mermaidSecurity';
import { hasTitle, onAnyGround } from './mermaidTheme';
import { ACTIONS } from './ui/actions';
import VisualCard, { VisualDetails } from './VisualCard';
import { CodeFence } from '@/lib/markdown';
import { cn } from '@/lib/utils';

/**
 * Diagrams already drawn, by theme and source. Mermaid renders
 * asynchronously, so a reopened chat showed each diagram's empty frame and
 * then grew it; drawn from here it is there in the first paint. The oldest
 * entry goes once the cache is full.
 */
const DRAWN_CACHE_SIZE = 32;
const drawnDiagrams = new Map<
  string,
  Pick<RenderResult, 'svg' | 'bindFunctions'>
>();

function rememberDiagram(
  key: string,
  diagram: Pick<RenderResult, 'svg' | 'bindFunctions'>,
): void {
  drawnDiagrams.delete(key);
  drawnDiagrams.set(key, diagram);
  if (drawnDiagrams.size > DRAWN_CACHE_SIZE)
    drawnDiagrams.delete(drawnDiagrams.keys().next().value as string);
}

/** 14px text in a drawing stays at 12px or more; past that the drawing scrolls. */
const SMALLEST_SCALE = 0.86;
/** Down to here it still shrinks when all of it fits then, rather than hide an edge. */
const SMALLEST_TO_FIT = 0.74;

/** Fades the side of a wide drawing that has more, as a visual's table does. */
const FADES = {
  left: 'mask-l-from-[calc(100%-40px)]',
  right: 'mask-r-from-[calc(100%-40px)]',
  both: 'mask-x-from-[calc(100%-40px)]',
};

/** Cut the empty sides Mermaid leaves, 50px at a sequence: a phone has no room for them. */
function cutSides(drawing: SVGSVGElement): void {
  const { x, y, width, height } = drawing.viewBox.baseVal;
  const drawn = drawing.getBBox();
  const left = Math.max(x, drawn.x - 8);
  const right = Math.min(x + width, drawn.x + drawn.width + 8);
  drawing.setAttribute('viewBox', `${left} ${y} ${right - left} ${height}`);
  drawing.style.maxWidth = `${right - left}px`;
}

/** Put a drawing in place, no smaller than its text can be read. Returns the `middle` it opens at. */
function showDiagram(
  host: HTMLElement,
  { svg, bindFunctions }: Pick<RenderResult, 'svg' | 'bindFunctions'>,
): number {
  // Mermaid strict mode sanitizes this generated SVG before it is returned.
  host.innerHTML = svg;
  const drawing = host.querySelector('svg');
  // Behind the code view there is nothing to measure.
  if (drawing?.hasAttribute('viewBox') && host.clientWidth) cutSides(drawing);
  const [, , width, height] = (drawing?.getAttribute('viewBox') ?? '')
    .split(' ')
    .map(Number);
  if (drawing && width) {
    const readable = Math.round(width * SMALLEST_SCALE);
    const fitting = Math.round(width * SMALLEST_TO_FIT);
    // 100% is the place: a drawing that fits it from `fitting` on takes it, others stop at `readable`.
    drawing.style.setProperty(
      '--smallest-width',
      `min(${readable}px, max(100%, (${fitting}px - 100%) * 9999))`,
    );
    drawing.style.height = 'auto';
    // For the large view: as wide as makes it fit the height too, up to twice its size, and no smaller than above.
    // 32px: the space of its own around it, and a scroll bar.
    const room = `(var(--card-height) - var(--around) - 32px) * ${+(width / height).toFixed(4)}`;
    drawing.style.setProperty(
      '--large-width',
      `clamp(min(${readable}px, max(${room}, (${fitting}px - ${room}) * 9999)), ${room}, ${2 * width}px)`,
    );
  }
  bindFunctions?.(host);
  // A wide drawing opens where it starts: a tree at its root, not at an empty corner.
  const box = host.parentElement!;
  const first = host.querySelector('.node')?.getBoundingClientRect();
  if (!first) return 0;
  const { x } = box.getBoundingClientRect();
  return (
    (first.x + first.width / 2 - x + box.scrollLeft) / box.scrollWidth || 0
  );
}

/** The app's font as a style for a picture, which can't use the fonts of the page. */
async function fontStyle(): Promise<string> {
  const font = await loadFont();
  if (!font) return '';
  const address = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(new Blob([font]));
  });
  return `<style>@font-face{font-family:Inter;font-weight:100 900;src:url(${address})}</style>`;
}

/** A Mermaid diagram, drawn in the answer as part of it. Memoized like a visual. */
const MermaidRenderer = memo(function MermaidRenderer({
  code,
}: {
  code: string;
}) {
  const { t } = useTranslation();
  const [isDarkTheme] = useDarkTheme();
  const diagramId = useRef(
    `mermaid-${Date.now()}-${Math.random().toString(36).substring(2)}`,
  );
  const renderSequence = useRef(0);
  const cardRef = useRef<HTMLDialogElement>(null);
  const diagramRef = useRef<HTMLPreElement>(null);
  const [isDrawn, setIsDrawn] = useState(false);
  const [failure, setFailure] = useState({ code: '', message: '' });
  // Of this source only: the next one starts with its host in place.
  const error = failure.code === code ? failure.message : '';
  const [isTitled, setIsTitled] = useState(false);
  const [showCode, setShowCode] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [inUse, setInUse] = useState(false);
  // The sides of the drawing that have more to scroll to.
  const boxRef = useRef<HTMLDivElement>(null);
  const [more, setMore] = useState<'' | 'left' | 'right' | 'both'>('');
  /** Which part of a wide drawing is in the middle, from 0 to 1: it stays there at another width. */
  const middle = useRef(0);
  const placedAt = useRef('');
  const placedCode = useRef('');
  const goToMiddle = () => {
    const box = boxRef.current;
    if (!box) return;
    placedAt.current = `${box.clientWidth} ${box.scrollWidth}`;
    box.scrollLeft = middle.current * box.scrollWidth - box.clientWidth / 2;
    lookForMore();
  };
  const onScroll = (event: UIEvent<HTMLDivElement>) => {
    const { scrollLeft, scrollWidth, clientWidth } = event.currentTarget;
    // The browser moved it, for another width.
    if (placedAt.current !== `${clientWidth} ${scrollWidth}`)
      return goToMiddle();
    const own = middle.current * scrollWidth - clientWidth / 2;
    const reached = Math.max(0, Math.min(own, scrollWidth - clientWidth));
    // Not where it was put: the reader moved it.
    if (Math.abs(scrollLeft - reached) > 2)
      middle.current = (scrollLeft + clientWidth / 2) / scrollWidth;
    lookForMore();
  };
  const lookForMore = () => {
    const box = boxRef.current;
    if (!box) return;
    const left = box.scrollLeft > 2;
    const right = box.scrollWidth - box.clientWidth - box.scrollLeft > 2;
    setMore(left && right ? 'both' : left ? 'left' : right ? 'right' : '');
  };

  // A layout effect, so a diagram drawn before goes in ahead of the paint.
  useLayoutEffect(() => {
    if (error) return;
    let cancelled = false;
    const key = `${isDarkTheme ? 'dark' : 'light'}\n${code}`;
    const show = (diagram: Pick<RenderResult, 'svg' | 'bindFunctions'>) => {
      const host = diagramRef.current;
      if (host) {
        const start = showDiagram(host, diagram);
        // The other theme draws it again: it stays where the reader left it.
        if (placedCode.current !== code) middle.current = start;
        placedCode.current = code;
        setIsTitled(hasTitle(host));
      }
      setIsDrawn(true);
      goToMiddle();
    };
    const renderDiagram = async () => {
      try {
        const { svg, bindFunctions } = await renderMermaidDiagram({
          // Mermaid owns and removes this temporary ID while rendering. It
          // must never match the visible host's ID.
          id: `${diagramId.current}-render-${++renderSequence.current}`,
          code,
          isDarkTheme,
          securityLevel: 'strict',
        });
        if (cancelled) return;
        const diagram = { svg: onAnyGround(svg, isDarkTheme), bindFunctions };
        rememberDiagram(key, diagram);
        show(diagram);
      } catch (err) {
        if (cancelled) return;
        console.error('Error rendering mermaid diagram:', err);
        setFailure({ code, message: (err as Error)?.message || String(err) });
      }
    };
    const drawn = drawnDiagrams.get(key);
    if (drawn) show(drawn);
    else void renderDiagram();
    return () => {
      cancelled = true;
    };
  }, [code, isDarkTheme, error]);

  useLayoutEffect(() => {
    if (!boxRef.current || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(goToMiddle);
    observer.observe(boxRef.current);
    return () => observer.disconnect();
  }, [error]);

  // Has a tall drawing more below in the large view?
  const endRef = useRef<HTMLDivElement>(null);
  const [below, setBelow] = useState(false);
  useEffect(() => {
    if (!expanded || showCode || !endRef.current) return;
    const observer = new IntersectionObserver(
      (entries) => setBelow(!entries.at(-1)!.isIntersecting),
      { root: cardRef.current },
    );
    observer.observe(endRef.current);
    return () => {
      observer.disconnect();
      setBelow(false);
    };
  }, [expanded, showCode]);

  /** The drawing for a file: always the light look, on white, at its own size. */
  const fileSvg = async (style = '') => {
    const { svg } = await renderMermaidDiagram({
      id: `${diagramId.current}-render-${++renderSequence.current}`,
      code,
      isDarkTheme: false,
      securityLevel: 'strict',
    });
    const host = document.createElement('div');
    host.innerHTML = svg;
    const drawing = host.querySelector('svg')!;
    const [, , width, height] = drawing
      .getAttribute('viewBox')!
      .split(' ')
      .map(Number);
    drawing.setAttribute('width', String(width));
    drawing.setAttribute('height', String(height));
    drawing.style.background = '#fff';
    drawing.insertAdjacentHTML('afterbegin', style);
    return {
      text: new XMLSerializer().serializeToString(drawing),
      width,
      height,
    };
  };

  const downloadSvg = async (): Promise<void> => {
    const { text } = await fileSvg();
    downloadBlob(new Blob([text], { type: 'image/svg+xml' }), 'diagram.svg');
  };

  const downloadPng = async (): Promise<void> => {
    try {
      // Without the font's file the letters are the system's own.
      const font = await fontStyle().catch(() => '');
      const { text, width, height } = await fileSvg(font);
      const img = new Image();
      img.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(text)}`;
      await img.decode();
      const canvas = document.createElement('canvas');
      // Twice the size, so the text is sharp in a document. Browsers draw at most 32,767px a side.
      const scale = Math.min(2, 32000 / Math.max(width, height));
      canvas.width = width * scale;
      canvas.height = height * scale;
      const ctx = canvas.getContext('2d')!;
      ctx.fillStyle = '#fff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      const png = await new Promise<Blob | null>((done) =>
        canvas.toBlob(done, 'image/png'),
      );
      if (!png) throw new Error('The drawing is too big for a PNG');
      downloadBlob(png, 'diagram.png');
    } catch (e) {
      console.error('Failed to create PNG:', e);
      await downloadSvg();
    }
  };

  const downloadMmd = (): void =>
    downloadBlob(new Blob([code], { type: 'text/plain' }), 'diagram.mmd');

  const options = [
    { label: 'SVG', onClick: () => void downloadSvg() },
    { label: 'PNG', onClick: () => void downloadPng() },
    { label: 'MMD', onClick: downloadMmd },
  ].map(({ label, onClick }) => ({
    label: t('mermaid.downloadAs', { format: label }),
    icon: ACTIONS.download.icon,
    onClick,
  }));
  const fence = (
    <CodeFence
      language="mermaid"
      source={code}
      surface="answer"
      isDarkTheme={isDarkTheme}
    />
  );

  if (error)
    return (
      <div className="my-4 flex flex-col items-stretch gap-2 text-sm">
        <p role="status" className="text-muted-foreground">
          {t('conversation.visual.failed')}
        </p>
        {fence}
        <div>
          <VisualDetails message={error} />
        </div>
      </div>
    );

  return (
    <VisualCard
      title={t('mermaid.title')}
      cardRef={cardRef}
      isTitled={isTitled}
      // 8px wider on each side than the text, with 8px inside, as a visual is.
      className="-mx-2"
      // In the header of the code, beside its copy button.
      buttonsAt={showCode ? 'top-4 right-12' : undefined}
      isReady={isDrawn}
      view={{
        label: t(showCode ? 'mermaid.showDrawing' : 'mermaid.showCode'),
        icon: showCode ? Workflow : Code,
        onClick: () => setShowCode(!showCode),
      }}
      options={options}
      expanded={expanded}
      onExpandedChange={setExpanded}
      inUse={inUse}
      onRested={() => setInUse(false)}
      drawing={
        <>
          {/* The focus ring is out here: the fade would cut it off. */}
          <div
            className={cn(
              'has-[>:focus-visible]:ring-ring/50 rounded-lg has-[>:focus-visible]:ring-3',
              more && !expanded && 'mb-2', // or the text below touches the scrollbar
              expanded && 'ring-inset', // the scrolling body would cut it
            )}
          >
            <div
              ref={boxRef}
              onScroll={onScroll}
              // On touch the buttons are always there: a tap shows what is under them.
              onClick={() => setInUse(!expanded)}
              // A stop for the arrow keys: Safari's Tab passes a box that only scrolls.
              {...((more || expanded) && {
                tabIndex: 0,
                role: 'group',
                'aria-label': t('mermaid.title'),
              })}
              className={cn(
                'overflow-x-auto overscroll-x-contain p-2 outline-none',
                showCode && 'hidden',
                more && FADES[more],
              )}
            >
              <pre
                ref={diagramRef}
                id={diagramId.current}
                className={cn(
                  'font-sans whitespace-normal [&>svg]:mx-auto [&>svg]:min-w-(--smallest-width)',
                  expanded &&
                    '[--diagram-ground:var(--card)] [&>svg]:max-w-(--large-width)! [&>svg]:min-w-[min(var(--smallest-width),var(--large-width))]',
                )}
              />
            </div>
          </div>
          {showCode && (
            <div data-sheet-text className="px-2 py-3">
              {fence}
            </div>
          )}
          {/* In sight at the end of the drawing. */}
          <div ref={endRef} className="-mt-0.5 h-0.5" />
          {below && (
            // Fades the bottom edge of the large view.
            <div
              aria-hidden
              className="from-card pointer-events-none sticky bottom-0 -mt-10 h-10 bg-linear-to-t to-transparent"
            />
          )}
        </>
      }
    >
      {!isDrawn && (
        // Only when it takes a while: most are drawn at once.
        <StreamingStatusLine
          label={t('conversation.streamingStatus.drawingVisual')}
          className="animate-in fade-in fill-mode-backwards absolute top-2 left-2 delay-400"
        />
      )}
    </VisualCard>
  );
});

export default MermaidRenderer;
