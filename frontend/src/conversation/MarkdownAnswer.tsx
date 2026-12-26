import 'katex/dist/katex.min.css';
// Registers `\ce` and `\pu` with the KaTeX that rehype-katex renders with.
import 'katex/contrib/mhchem';

import {
  createContext,
  Fragment,
  memo,
  type ReactNode,
  useContext,
  useId,
  useMemo,
} from 'react';
import { useTranslation } from 'react-i18next';
import ReactMarkdown, { type Components } from 'react-markdown';
import rehypeKatex from 'rehype-katex';
import type { PluggableList } from 'unified';

import { markdownCode, markdownHeadings, markdownTables } from '@/lib/markdown';

import ChartRenderer from '../components/ChartRenderer';
import MermaidRenderer from '../components/MermaidRenderer';
import { badgeVariants } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '../components/ui/tooltip';
import { useDarkTheme } from '../hooks';
import classes from './ConversationBubble.module.css';
import {
  answerSyntaxPlugins,
  healStreamingMarkdown,
  normalizeMathFences,
  remarkNestedDiagrams,
  splitAnswerBlocks,
} from './markdown/answerMarkdown';
import { remarkCitations } from './markdown/remarkCitations';
import { remarkDisplayMath } from './markdown/remarkDisplayMath';
import {
  resolveSandboxLink,
  type SandboxArtifact,
  sandboxUrlTransform,
} from './sandboxLinks';
import { cn, focusRing } from '@/lib/utils';

// A formula KaTeX cannot typeset (a half-streamed one, most often) shows its
// source in the muted text colour rather than KaTeX's red.
const rehypePlugins: PluggableList = [
  [rehypeKatex, { errorColor: 'var(--muted-foreground)' }],
];

// One top-level block of the answer. Memoised, so while an answer streams only
// the block that is still growing is parsed and typeset again.
const MarkdownBlock = memo(function MarkdownBlock({
  content,
  remarkPlugins,
  components,
}: {
  content: string;
  remarkPlugins: PluggableList;
  components: Components;
}) {
  return (
    <ReactMarkdown
      remarkPlugins={remarkPlugins}
      rehypePlugins={rehypePlugins}
      urlTransform={sandboxUrlTransform}
      components={components}
    >
      {content}
    </ReactMarkdown>
  );
});

// Artifact lists are rebuilt on every render of the bubble; keep one identity
// per content so the memoised blocks are not re-rendered for nothing.
function useStableArtifacts(list?: SandboxArtifact[]) {
  const signature = JSON.stringify(
    list?.map(({ id, label, toolName, ref }) => [id, label, toolName, ref]),
  );
  return useMemo(() => list, [signature]);
}

const StreamingAnswerContext = createContext(false);

// Keep the pre component type stable so a nested chart retains its legend
// selection as the answer switches from streaming to complete.
const AnswerPre: NonNullable<Components['pre']> = ({ node, children }) => {
  const isStreaming = useContext(StreamingAnswerContext);
  const code = node?.children[0];
  if (code?.type === 'element' && code.tagName === 'code') {
    const type = code.properties['data-answer-diagram'];
    if (type === 'chart' || type === 'mermaid') {
      const text = code.children
        .map((child) => (child.type === 'text' ? child.value : ''))
        .join('')
        .trim();
      return type === 'chart' ? (
        <ChartRenderer code={text} />
      ) : (
        <MermaidRenderer code={text} isLoading={isStreaming} />
      );
    }
  }
  return <pre>{children}</pre>;
};

type AnswerGroup =
  | { type: 'markdown'; blocks: string[] }
  | { type: 'mermaid'; content: string }
  | { type: 'chart'; content: string };

export default function MarkdownAnswer({
  content,
  isStreaming,
  sourceCount,
  artifacts: artifactsProp,
  turnArtifacts: turnArtifactsProp,
  onOpenArtifact,
  onOpenSource,
}: {
  content: string;
  isStreaming?: boolean;
  /**
   * How many sources the answer cites from; ``[N]`` beyond it is left as
   * text, with no source to jump to. Unset links every ``[N]``.
   */
  sourceCount?: number;
  /**
   * Every artifact in the conversation, in creation order (``A1`` is the
   * first) — refs are conversation-scoped, so a link may name an earlier turn's
   * file.
   */
  artifacts?: SandboxArtifact[];
  /** This turn's own artifacts; the filename fallback prefers them. */
  turnArtifacts?: SandboxArtifact[];
  onOpenArtifact?: (artifact: { id: string; toolName: string }) => void;
  /** Opens the cited source (0-based index into the answer's sources). */
  onOpenSource?: (index: number) => void;
}) {
  const { t } = useTranslation();
  const [isDarkTheme] = useDarkTheme();
  // Every web link opens a new tab; one hidden description per answer says
  // so to screen readers without landing in copied text. Always rendered:
  // guessing from the markdown misses links with no URL text (an email
  // autolink, a shortcut reference), and a hidden span costs nothing.
  const newTabHintId = useId();
  const artifacts = useStableArtifacts(artifactsProp);
  const turnArtifacts = useStableArtifacts(turnArtifactsProp);

  const groups = useMemo(() => {
    const normalized = normalizeMathFences(content);
    const blocks = splitAnswerBlocks(
      isStreaming ? healStreamingMarkdown(normalized) : normalized,
    );
    // Consecutive markdown blocks share one column; a diagram breaks it.
    const grouped: AnswerGroup[] = [];
    for (const block of blocks) {
      const last = grouped[grouped.length - 1];
      if (block.type !== 'markdown') grouped.push(block);
      else if (last?.type === 'markdown') last.blocks.push(block.content);
      else grouped.push({ type: 'markdown', blocks: [block.content] });
    }
    return grouped;
  }, [content, isStreaming]);

  const remarkPlugins = useMemo<PluggableList>(
    () => [
      ...answerSyntaxPlugins,
      remarkDisplayMath,
      remarkNestedDiagrams,
      [remarkCitations, { sourceCount }],
    ],
    [sourceCount],
  );

  const components = useMemo<Components>(() => {
    // Shared by the `a` and `img` renderers: a generated file is already on the
    // turn as a download chip, so both point at the chip rather than at a URL no
    // browser can open.
    const renderArtifactChip = (
      artifact: SandboxArtifact,
      content: ReactNode,
    ) => {
      if (!onOpenArtifact) return <>{content}</>;
      return (
        <Button
          type="button"
          variant="link"
          size="text"
          onClick={() =>
            onOpenArtifact({
              id: artifact.id,
              toolName: artifact.toolName ?? '',
            })
          }
        >
          {content}
        </Button>
      );
    };

    return {
      ...markdownHeadings,
      ...markdownTables,
      ...markdownCode({ surface: 'answer', isDarkTheme }),
      pre: AnswerPre,
      a({ href, children, id, title }) {
        // A generated file is already on the turn as a download
        // chip, but the model links it with a `sandbox:`/`artifact:`
        // URL no browser can open. Point the link at the chip
        // instead, and never leave a dead anchor behind.
        const sandboxLink = resolveSandboxLink(href, artifacts, turnArtifacts);
        if (sandboxLink.kind === 'plain') {
          return <>{children}</>;
        }
        if (sandboxLink.kind === 'artifact') {
          return renderArtifactChip(sandboxLink.artifact, children);
        }
        if (href?.startsWith('#cite-')) {
          const num = href.replace('#cite-', '');
          const sourceIdx = parseInt(num, 10) - 1;
          const label = t('conversation.sources.open', { num });
          return (
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label={label}
                  onClick={() => onOpenSource?.(sourceIdx)}
                  className={cn(
                    badgeVariants(),
                    focusRing,
                    'hover:bg-secondary/80 mx-0.5 h-5 min-w-5 border-0 font-sans transition outline-none',
                  )}
                >
                  {num}
                </button>
              </TooltipTrigger>
              <TooltipContent>{label}</TooltipContent>
            </Tooltip>
          );
        }
        return (
          <Button variant="link" size="text" asChild>
            <a
              href={href}
              id={id}
              title={title}
              target="_blank"
              rel="noopener noreferrer"
              aria-describedby={newTabHintId}
            >
              {children}
            </a>
          </Button>
        );
      },
      img({ src, alt }) {
        // `![chart](sandbox:/mnt/data/chart.png)` is how a model
        // announces a plot it produced. react-markdown runs
        // urlTransform over `src` too, so without this the invented
        // scheme survives and renders a broken-image box beside the
        // chip that opens the very same file.
        const source = typeof src === 'string' ? src : undefined;
        const sandboxLink = resolveSandboxLink(
          source,
          artifacts,
          turnArtifacts,
        );
        if (sandboxLink.kind === 'artifact') {
          const { artifact } = sandboxLink;
          return renderArtifactChip(
            artifact,
            alt || artifact.label || t('conversation.openFile'),
          );
        }
        if (sandboxLink.kind === 'plain') {
          return <>{alt ?? ''}</>;
        }
        return <img src={source} alt={alt} className="max-w-full" />;
      },
      ul({ children }) {
        return (
          <ul
            className={cn(
              'list-inside list-disc pl-4 whitespace-normal',
              classes.list,
            )}
          >
            {children}
          </ul>
        );
      },
      ol({ children }) {
        return (
          <ol
            className={cn(
              'list-inside list-decimal pl-4 whitespace-normal',
              classes.list,
            )}
          >
            {children}
          </ol>
        );
      },
    };
  }, [
    t,
    isDarkTheme,
    artifacts,
    turnArtifacts,
    onOpenArtifact,
    onOpenSource,
    newTabHintId,
  ]);

  return (
    <StreamingAnswerContext.Provider value={Boolean(isStreaming)}>
      {groups.map((group, index) => (
        <Fragment key={index}>
          {group.type === 'markdown' ? (
            <div
              className={cn(
                'animate-in fade-in flex flex-col gap-3 leading-normal wrap-break-word whitespace-pre-wrap duration-160 ease-out motion-reduce:animate-none',
                classes.answer,
              )}
            >
              {group.blocks.map((block, blockIndex) => (
                <MarkdownBlock
                  key={blockIndex}
                  content={block}
                  remarkPlugins={remarkPlugins}
                  components={components}
                />
              ))}
            </div>
          ) : (
            <div className="my-4 w-full min-w-full">
              {group.type === 'chart' ? (
                <ChartRenderer code={group.content} />
              ) : (
                <MermaidRenderer code={group.content} isLoading={isStreaming} />
              )}
            </div>
          )}
        </Fragment>
      ))}
      <span id={newTabHintId} hidden>
        {t('conversation.opensInNewTab')}
      </span>
    </StreamingAnswerContext.Provider>
  );
}
