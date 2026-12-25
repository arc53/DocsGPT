import { ACTIONS } from '@/components/ui/actions';
import { Code } from 'lucide-react';
import React, { useLayoutEffect, useRef, useState } from 'react';
import type { RenderResult } from 'mermaid';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import {
  oneLight,
  vscDarkPlus,
} from 'react-syntax-highlighter/dist/cjs/styles/prism';

import { selectStatus } from '../conversation/conversationSlice';
import { useDarkTheme } from '../hooks';
import { downloadBlob } from '../utils/browserUtils';
import { renderMermaidDiagram } from './mermaidSecurity';
import { Alert, AlertDescription } from './ui/alert';
import { Button } from './ui/button';
import { CodeFrame } from './ui/code-block';
import { IconButton } from './ui/icon-button';
import { Tooltip, TooltipContent, TooltipTrigger } from './ui/tooltip';
import { ActionMenu } from './ui/dropdown-menu';
import { MermaidRendererProps } from './types';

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

/** 14px text in a drawing never gets smaller than 12px; past that it scrolls. */
const SMALLEST_SCALE = 0.86;

/** Put a drawing in place, no smaller than its text can be read. */
function showDiagram(
  host: HTMLElement,
  { svg, bindFunctions }: Pick<RenderResult, 'svg' | 'bindFunctions'>,
): void {
  // Mermaid strict mode sanitizes this generated SVG before it is returned.
  host.innerHTML = svg;
  const drawing = host.querySelector('svg');
  const width = Number(drawing?.getAttribute('viewBox')?.split(' ')[2]);
  if (drawing && width) {
    drawing.style.minWidth = `${Math.round(width * SMALLEST_SCALE)}px`;
    drawing.style.height = 'auto';
  }
  bindFunctions?.(host);
  // A wide drawing opens where it starts: a tree at its root, not at an empty corner.
  const frame = host.parentElement;
  const first = host.querySelector('.node')?.getBoundingClientRect();
  if (frame && first)
    frame.scrollLeft +=
      first.x +
      first.width / 2 -
      frame.getBoundingClientRect().x -
      frame.clientWidth / 2;
}

const MermaidRenderer: React.FC<MermaidRendererProps> = ({
  code,
  isLoading,
}) => {
  const { t } = useTranslation();
  const [isDarkTheme] = useDarkTheme();
  const diagramId = useRef(
    `mermaid-${Date.now()}-${Math.random().toString(36).substring(2)}`,
  );
  const renderSequence = useRef(0);
  const status = useSelector(selectStatus);
  const [error, setError] = useState<string | null>(null);
  const [showCode, setShowCode] = useState<boolean>(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const diagramRef = useRef<HTMLPreElement>(null);
  const [hoverPosition, setHoverPosition] = useState<{
    x: number;
    y: number;
  } | null>(null);
  const [isHovering, setIsHovering] = useState<boolean>(false);
  const [zoomFactor, setZoomFactor] = useState<number>(2);

  const handleMouseMove = (event: React.MouseEvent) => {
    if (!containerRef.current) return;

    const rect = containerRef.current.getBoundingClientRect();
    const x = (event.clientX - rect.left) / rect.width;
    const y = (event.clientY - rect.top) / rect.height;

    setHoverPosition({ x, y });
  };

  const handleMouseEnter = () => setIsHovering(true);
  const handleMouseLeave = () => {
    setIsHovering(false);
    setHoverPosition(null);
  };

  const handleKeyDown = (event: React.KeyboardEvent) => {
    if (!isHovering) return;

    if (event.key === '+' || event.key === '=') {
      setZoomFactor((prev) => Math.min(6, prev + 0.5)); // Cap at 6x
      event.preventDefault();
    } else if (event.key === '-') {
      setZoomFactor((prev) => Math.max(1, prev - 0.5)); // Minimum 1x
      event.preventDefault();
    }
  };

  const handleWheel = (event: React.WheelEvent) => {
    if (!isHovering) return;

    if (event.ctrlKey || event.metaKey) {
      event.preventDefault();

      if (event.deltaY < 0) {
        setZoomFactor((prev) => Math.min(6, prev + 0.25));
      } else {
        setZoomFactor((prev) => Math.max(1, prev - 0.25));
      }
    }
  };

  const getTransformOrigin = () => {
    if (!hoverPosition) return 'center center';
    return `${hoverPosition.x * 100}% ${hoverPosition.y * 100}%`;
  };

  const isCurrentlyLoading =
    isLoading !== undefined ? isLoading : status === 'loading';

  // A layout effect, so a diagram drawn before goes in ahead of the paint.
  useLayoutEffect(() => {
    let cancelled = false;
    const key = `${isDarkTheme ? 'dark' : 'light'}\n${code}`;
    const drawn = drawnDiagrams.get(key);
    const host = diagramRef.current;
    if (!isCurrentlyLoading && code && drawn && host) {
      setError(null);
      showDiagram(host, drawn);
      return;
    }
    const renderDiagram = async () => {
      if (!isCurrentlyLoading && code) {
        try {
          setError(null);
          const { svg, bindFunctions } = await renderMermaidDiagram({
            // Mermaid owns and removes this temporary ID while rendering. It
            // must never match the visible host's ID.
            id: `${diagramId.current}-render-${++renderSequence.current}`,
            code,
            isDarkTheme,
            securityLevel: 'strict',
          });
          if (cancelled) return;
          rememberDiagram(key, { svg, bindFunctions });

          const element = diagramRef.current;
          if (element) showDiagram(element, { svg, bindFunctions });
        } catch (err) {
          if (cancelled) return;
          console.error('Error rendering mermaid diagram:', err);
          setError(
            t('mermaid.renderFailed', {
              message: err instanceof Error ? err.message : String(err),
            }),
          );
        }
      }
    };

    renderDiagram();
    return () => {
      cancelled = true;
    };
  }, [code, isDarkTheme, isCurrentlyLoading]);

  /** The drawing for a file: always the light look, on white, at its own size. */
  const fileSvg = async () => {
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
      const { text, width, height } = await fileSvg();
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

  const downloadOptions = [
    { label: t('mermaid.downloadAs', { format: 'SVG' }), action: downloadSvg },
    { label: t('mermaid.downloadAs', { format: 'PNG' }), action: downloadPng },
    { label: t('mermaid.downloadAs', { format: 'MMD' }), action: downloadMmd },
  ];

  const showDiagramOptions = !isCurrentlyLoading && !error;
  const errorRender = !isCurrentlyLoading && error;

  return (
    <CodeFrame
      label="mermaid"
      copyText={String(code).replace(/\n$/, '')}
      actions={
        <>
          {showDiagramOptions && (
            <ActionMenu
              icon={ACTIONS.download.icon}
              triggerLabel={t('mermaid.download')}
              size="panel"
              menuWidth="fixed"
              options={downloadOptions.map((option) => ({
                label: option.label,
                onClick: () => option.action(),
              }))}
            />
          )}

          {showDiagramOptions && (
            <IconButton
              place="row"
              icon={Code}
              pressed={showCode}
              label={t('mermaid.code')}
              onClick={() => setShowCode(!showCode)}
            />
          )}
        </>
      }
    >
      <div className="bg-background">
        {/* The loading box and the diagram's frame share a min-height: the
            frame is empty until Mermaid has drawn, and the turn shrank by
            the difference when the answer stopped streaming. */}
        {isCurrentlyLoading ? (
          <div className="bg-background flex min-h-13 items-center justify-center p-4">
            <div className="text-muted-foreground text-sm">
              {t('mermaid.loading')}
            </div>
          </div>
        ) : errorRender ? (
          <Alert variant="destructive" className="m-2 w-auto">
            <AlertDescription className="wrap-break-word whitespace-normal">
              {error}
            </AlertDescription>
          </Alert>
        ) : (
          <>
            <div
              ref={containerRef}
              className="no-scrollbar bg-background relative block min-h-13 w-full p-4"
              style={{
                overflow: 'auto',
                scrollbarWidth: 'none',
                msOverflowStyle: 'none',
                width: '100%',
              }}
              onMouseMove={handleMouseMove}
              onMouseEnter={handleMouseEnter}
              onMouseLeave={handleMouseLeave}
              onKeyDown={handleKeyDown}
              onWheel={handleWheel}
              tabIndex={0}
            >
              {isHovering && (
                <>
                  <div className="absolute top-2 right-2 z-10 flex items-center gap-2 rounded-sm bg-black/70 px-2 py-1 text-xs text-white">
                    <IconButton
                      place="row"
                      label={t('mermaid.decreaseZoom')}
                      side="bottom"
                      variant="ghost"
                      onClick={() =>
                        setZoomFactor((prev) => Math.max(1, prev - 0.5))
                      }
                      /* eslint-disable-next-line shadcn/no-restyle --
                       zoom controls sit on the bg-black/70 overlay; ghost's accent hover would paint a light square on it */
                      className="hover:bg-white/20 hover:text-white"
                    >
                      -
                    </IconButton>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          type="button"
                          variant="link"
                          size="text"
                          tone="current"
                          onClick={() => setZoomFactor(2)}
                        >
                          {zoomFactor.toFixed(1)}x
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>{t('mermaid.resetZoom')}</TooltipContent>
                    </Tooltip>
                    <IconButton
                      place="row"
                      label={t('mermaid.increaseZoom')}
                      side="bottom"
                      variant="ghost"
                      onClick={() =>
                        setZoomFactor((prev) => Math.min(6, prev + 0.5))
                      }
                      /* eslint-disable-next-line shadcn/no-restyle --
                       zoom controls sit on the bg-black/70 overlay; ghost's accent hover would paint a light square on it */
                      className="hover:bg-white/20 hover:text-white"
                    >
                      +
                    </IconButton>
                  </div>
                </>
              )}
              <pre
                ref={diagramRef}
                className="w-full font-sans whitespace-normal select-none [&>svg]:mx-auto"
                id={diagramId.current}
                key={`mermaid-${diagramId.current}`}
                style={{
                  transform: isHovering ? `scale(${zoomFactor})` : `scale(1)`,
                  transformOrigin: getTransformOrigin(),
                  transition: 'transform 0.2s ease',
                  cursor: 'default',
                  width: '100%',
                }}
              />
            </div>

            {showCode && (
              <div className="border-border border-t">
                <div className="bg-muted p-2">
                  <span className="text-foreground text-xs font-medium">
                    {t('mermaid.codeTitle')}
                  </span>
                </div>
                <SyntaxHighlighter
                  language="mermaid"
                  style={isDarkTheme ? vscDarkPlus : oneLight}
                  customStyle={{
                    margin: 0,
                    borderRadius: 0,
                    scrollbarWidth: 'thin',
                    maxHeight: '300px',
                  }}
                >
                  {code}
                </SyntaxHighlighter>
              </div>
            )}
          </>
        )}
      </div>
    </CodeFrame>
  );
};

export default MermaidRenderer;
