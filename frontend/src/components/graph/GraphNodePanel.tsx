import { ChevronDown, ChevronUp, File } from 'lucide-react';
import {
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';

import { Button } from '../ui/button';
import { Card, CardFooter } from '../ui/card';
import { DescriptionItem, DescriptionList } from '../ui/description-list';
import { EmptyState } from '../ui/empty-state';
import { IconButton } from '../ui/icon-button';
import { ListRow } from '../ui/list-row';
import { SectionHeader } from '../ui/section-header';
import { PanelBody, PanelHeader } from '../ui/side-panel';
import { Skeleton } from '../ui/skeleton';
import { formatCount } from '../../utils/dateTimeUtils';
import { chunkPreviewText } from '../chunkUtils';
import {
  formatEdgeWeight,
  groupRelationships,
  type ForceGraphData,
  type GraphCitation,
  type GraphNodeChunk,
  type GraphNodeDetail,
  type FoldedGraphTypes,
  type RelationshipRow,
} from '../graphViewUtils';
import GraphChunkReader from './GraphChunkReader';
import GraphRelationshipEvidence from './GraphRelationshipEvidence';
import {
  chunkDocumentLabel,
  overviewRelationships,
  relationshipLabelText,
} from './graphCanvasUtils';
import { useGraphChunk } from './useGraphChunk';
import { GraphTypeBadge, GraphTypeDot } from './GraphTypeDot';
import type { GraphNodeDetailStatus } from './useGraphNodeDetail';

/** What the views know about a node before its detail loads. */
export interface GraphNodeRef {
  id: string;
  name: string;
  type?: string | null;
}

/** Relationship rows shown before "Show all". */
export const RELATIONSHIP_PREVIEW = 12;
/** A description longer than this gets a Show more toggle. */
const LONG_DESCRIPTION = 240;

/** A chunk the panel's second level shows: a tile's (loaded) or a citation's. */
interface OpenChunk {
  chunkId: string;
  /** The tile's chunk, shown while its facts load. */
  chunk?: GraphNodeChunk;
  /** The citation's quote, marked instead of the entity's name when found. */
  quote?: string | null;
}

interface GraphNodePanelProps {
  /** The source id (a chunk edit saves against it). */
  docId: string;
  node: GraphNodeRef;
  detail: GraphNodeDetail | null;
  status: GraphNodeDetailStatus;
  onRetry: () => void;
  fold: FoldedGraphTypes;
  /** Select another node (a relationship row). */
  onSelectNode: (node: GraphNodeRef) => void;
  /** An extra control under the type badge ("Show in graph"). */
  action?: ReactNode;
  /**
   * The loaded overview: its links around the node stand in for the
   * relationships when the detail has none (an API that predates them).
   */
  overview?: ForceGraphData;
  /** Show a chunk's file on the Files tab (the chunk drawer's "Open in Files"). */
  onOpenInFiles?: (path: string) => void;
  /** Refetch the detail after a chunk edit, keeping it on screen. */
  onChunkSaved?: () => void;
  /** Whether the chunk drawer offers Edit (`can(source, 'edit')`). */
  canEdit?: boolean;
}

/**
 * One entity's side panel content: its facts, the relationships you can
 * follow, then the chunks it was extracted from; a chunk opens as the
 * panel's second level. The node's body stays mounted, hidden, under an open
 * chunk, so Back returns to the disclosures, scroll position and button it
 * was opened from. Render it in the frame's docked SidePanel (a full-width
 * right sheet on a phone), keyed on the node id so the disclosures and the
 * open chunk reset per node.
 */
export default function GraphNodePanel({
  docId,
  node,
  detail,
  status,
  onRetry,
  fold,
  onSelectNode,
  action,
  overview,
  onOpenInFiles,
  onChunkSaved,
  canEdit = true,
}: GraphNodePanelProps) {
  const { t } = useTranslation();
  const [openChunk, setOpenChunk] = useState<OpenChunk | null>(null);
  const name = detail?.name ?? node.name;
  const type = detail ? detail.type : node.type;
  const bodyRef = useRef<HTMLDivElement>(null);
  // Where the body was when a chunk opened: Back scrolls and focuses there.
  const returnTo = useRef<{
    scrollTop: number;
    focus: HTMLElement | null;
  } | null>(null);

  const openChunkLevel = (chunk: OpenChunk) => {
    const body = bodyRef.current;
    const active = document.activeElement;
    returnTo.current = {
      scrollTop: body?.scrollTop ?? 0,
      focus:
        active instanceof HTMLElement && body?.contains(active) ? active : null,
    };
    setOpenChunk(chunk);
  };

  useLayoutEffect(() => {
    const back = returnTo.current;
    if (openChunk || !back) return;
    returnTo.current = null;
    if (back.focus?.isConnected) back.focus.focus({ preventScroll: true });
    if (bodyRef.current) bodyRef.current.scrollTop = back.scrollTop;
  }, [openChunk]);

  return (
    <>
      {openChunk ? (
        <GraphChunkLevel
          key={openChunk.chunkId}
          docId={docId}
          open={openChunk}
          nodeId={node.id}
          // The quote, or the name when the chunk no longer holds it.
          highlight={openChunk.quote ? [openChunk.quote, name] : name}
          onBack={() => setOpenChunk(null)}
          onOpenInFiles={onOpenInFiles}
          onSaved={onChunkSaved}
          canEdit={canEdit}
        />
      ) : (
        <PanelHeader
          title={name}
          description={<GraphTypeBadge fold={fold} type={type} />}
        >
          {action ? <div>{action}</div> : null}
        </PanelHeader>
      )}
      {/* Hidden, not unmounted, under an open chunk. */}
      <PanelBody ref={bodyRef} hidden={openChunk !== null}>
        {status === 'error' ? (
          <EmptyState
            size="sm"
            tone="destructive"
            illustration="none"
            title={t('settings.sources.graphrag.view.nodeLoadFailed')}
            onRetry={onRetry}
          />
        ) : detail && status === 'ready' ? (
          <NodeDetailBody
            detail={detail}
            fold={fold}
            onSelectNode={onSelectNode}
            onOpenChunk={openChunkLevel}
            overview={overview}
          />
        ) : (
          <div
            className="flex flex-col gap-3"
            aria-busy="true"
            aria-label={t('settings.sources.graphrag.view.loadingNode')}
          >
            <Skeleton className="h-3 w-1/2" />
            <Skeleton className="h-3 w-2/5" />
            <Skeleton className="mt-3 h-3 w-full" />
            <Skeleton className="h-3 w-5/6" />
            <Skeleton className="h-3 w-3/4" />
          </div>
        )}
      </PanelBody>
    </>
  );
}

/**
 * The panel's second level: a chunk with the facts it supports. A tile's
 * chunk shows at once while its facts load; a citation's chunk loads first.
 */
function GraphChunkLevel({
  docId,
  open,
  nodeId,
  highlight,
  onBack,
  onOpenInFiles,
  onSaved,
  canEdit,
}: {
  docId: string;
  open: OpenChunk;
  nodeId: string;
  highlight: string | readonly string[];
  onBack: () => void;
  onOpenInFiles?: (path: string) => void;
  onSaved?: () => void;
  canEdit: boolean;
}) {
  const { t } = useTranslation();
  const loaded = useGraphChunk(docId, open.chunkId);
  const chunk = loaded.chunk ?? open.chunk;

  if (!chunk) {
    return (
      <>
        <PanelHeader
          title={t('settings.sources.graphrag.view.chunk')}
          onBack={onBack}
        />
        <PanelBody>
          {loaded.status === 'error' ? (
            <EmptyState
              size="sm"
              tone="destructive"
              illustration="none"
              title={t('settings.sources.graphrag.view.chunkLoadFailed')}
              onRetry={loaded.retry}
            />
          ) : (
            <div
              className="flex flex-col gap-3"
              aria-busy="true"
              aria-label={t('settings.sources.graphrag.view.loadingChunk')}
            >
              <Skeleton className="h-3 w-full" />
              <Skeleton className="h-3 w-5/6" />
              <Skeleton className="h-3 w-3/4" />
            </div>
          )}
        </PanelBody>
      </>
    );
  }

  return (
    <GraphChunkReader
      docId={docId}
      chunk={chunk}
      highlight={highlight}
      facts={loaded.status === 'ready' ? loaded.facts : undefined}
      // A tile's chunk shows without its fetch; only its facts need a retry.
      onRetryFacts={loaded.status === 'error' ? loaded.retry : undefined}
      nodeId={nodeId}
      onBack={onBack}
      onOpenInFiles={onOpenInFiles}
      onSaved={onSaved}
      canEdit={canEdit}
    />
  );
}

/**
 * A relationship row's meta line: one edge reads "uses shipping · 8/10",
 * several "6 links · strongest 9/10"; a missing weight drops its part.
 */
function relationshipSummary(
  row: RelationshipRow,
  relatedTo: string,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  const strongest = formatEdgeWeight(row.strongest);
  if (row.edges.length <= 1) {
    const label = relationshipLabelText(row.labels, relatedTo);
    return strongest
      ? `${label} · ${t('settings.sources.graphrag.view.weight', { weight: strongest })}`
      : label;
  }
  const links = t('settings.sources.graphrag.view.linkCount', {
    count: row.edges.length,
    formatted: formatCount(row.edges.length),
  });
  return strongest
    ? `${links} · ${t('settings.sources.graphrag.view.strongest', { weight: strongest })}`
    : links;
}

function RelationshipItem({
  row,
  fold,
  relatedTo,
  onSelectNode,
  onOpenCitation,
}: {
  row: RelationshipRow;
  fold: FoldedGraphTypes;
  relatedTo: string;
  onSelectNode: (node: GraphNodeRef) => void;
  onOpenCitation: (citation: GraphCitation) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const evidenceId = useId();
  // The overview fallback knows no edges: nothing to open.
  const hasEvidence = row.edges.some((edge) => edge.edge_id);
  const summary = relationshipSummary(row, relatedTo, t);

  return (
    <>
      <ListRow
        interactive
        asChild
        size="sm"
        leading={
          <GraphTypeDot fold={fold} type={row.type} className="mt-1.5" />
        }
        title={
          <button
            type="button"
            data-relationship-select=""
            title={row.name}
            className="block max-w-full cursor-pointer truncate text-left outline-none after:absolute after:inset-0"
            onClick={() =>
              onSelectNode({ id: row.id, name: row.name, type: row.type })
            }
          >
            {row.name}
          </button>
        }
        description={<span title={summary}>{summary}</span>}
        trailing={
          hasEvidence ? (
            <div className="relative z-10 -my-0.5 shrink-0">
              <IconButton
                place="row"
                variant="ghost"
                icon={open ? ChevronUp : ChevronDown}
                label={
                  open
                    ? t('settings.sources.graphrag.view.hideEvidence')
                    : t('settings.sources.graphrag.view.showEvidence')
                }
                aria-expanded={open}
                aria-controls={evidenceId}
                onClick={() => setOpen((value) => !value)}
              />
            </div>
          ) : undefined
        }
      >
        {/* The row's box: it holds the stretched button, so it draws that
            button's focus ring (DESIGN "A clickable card that holds a link"). */}
        <div className="has-[[data-relationship-select]:focus-visible]:ring-ring/50 relative has-[[data-relationship-select]:focus-visible]:ring-3 has-[[data-relationship-select]:focus-visible]:ring-inset" />
      </ListRow>
      {open ? (
        <li className="mb-1">
          <GraphRelationshipEvidence
            id={evidenceId}
            row={row}
            onOpenCitation={onOpenCitation}
          />
        </li>
      ) : null}
    </>
  );
}

function NodeDetailBody({
  detail,
  fold,
  onSelectNode,
  onOpenChunk,
  overview,
}: {
  detail: GraphNodeDetail;
  fold: FoldedGraphTypes;
  onSelectNode: (node: GraphNodeRef) => void;
  onOpenChunk: (chunk: OpenChunk) => void;
  overview?: ForceGraphData;
}) {
  const { t } = useTranslation();
  const [descriptionOpen, setDescriptionOpen] = useState(false);
  const [allRelationships, setAllRelationships] = useState(false);
  const rows = useMemo(
    () =>
      groupRelationships(
        detail.relationships ??
          (overview
            ? overviewRelationships(detail.id, overview.links, overview.nodes)
            : []),
      ),
    [detail.relationships, detail.id, overview],
  );
  const mentions = detail.doc_freq ?? detail.chunks.length;
  const mentionsText = t('settings.sources.graphrag.view.chunkCount', {
    count: mentions,
    formatted: formatCount(mentions),
  });
  const documents = detail.documents_total;
  // The list is capped server-side; the total counts every edge.
  const returned = detail.relationships?.length ?? 0;
  const relationshipsTotal = detail.relationships_total ?? rows.length;
  const capped =
    detail.relationships_total !== undefined &&
    detail.relationships_total > returned;
  const shownRows = allRelationships
    ? rows
    : rows.slice(0, RELATIONSHIP_PREVIEW);
  const description = (detail.description ?? '').trim();
  const relatedTo = t('settings.sources.graphrag.view.relatedTo');
  // The chunks are capped server-side too; the total counts every one.
  const chunksTotal = Math.max(
    detail.chunks_total ?? detail.chunks.length,
    detail.chunks.length,
  );
  const notExtracted = detail.not_extracted ?? 0;

  return (
    <>
      <DescriptionList size="xs">
        <DescriptionItem
          label={t('settings.sources.graphrag.view.connections')}
        >
          <span className="tabular-nums">{formatCount(detail.degree)}</span>
        </DescriptionItem>
        <DescriptionItem
          label={t('settings.sources.graphrag.view.mentionedIn')}
        >
          <span className="tabular-nums">
            {typeof documents === 'number' && documents > 0
              ? t('settings.sources.graphrag.view.mentionedInDocuments', {
                  chunks: mentionsText,
                  documents: t('settings.sources.graphrag.view.documentCount', {
                    count: documents,
                    formatted: formatCount(documents),
                  }),
                  interpolation: { escapeValue: false },
                })
              : mentionsText}
          </span>
        </DescriptionItem>
      </DescriptionList>

      {description ? (
        <div className="flex flex-col gap-1">
          <p
            className={cn(
              'text-muted-foreground text-sm leading-relaxed wrap-break-word',
              !descriptionOpen && 'line-clamp-4',
            )}
          >
            {description}
          </p>
          {description.length > LONG_DESCRIPTION ? (
            <Button
              type="button"
              variant="link"
              size="inline"
              className="-ml-3 w-fit justify-start"
              aria-expanded={descriptionOpen}
              onClick={() => setDescriptionOpen((open) => !open)}
            >
              {descriptionOpen
                ? t('settings.sources.graphrag.view.showLess')
                : t('settings.sources.graphrag.view.showMore')}
            </Button>
          ) : null}
        </div>
      ) : null}

      <section className="flex flex-col gap-2">
        <SectionHeader
          as="h4"
          size="xs"
          title={t('settings.sources.graphrag.view.relationships')}
          count={relationshipsTotal}
        />
        {rows.length === 0 ? (
          <p className="text-muted-foreground text-xs">
            {t('settings.sources.graphrag.view.noRelationships')}
          </p>
        ) : (
          <ul className="-mx-2 flex flex-col">
            {shownRows.map((row) => (
              <RelationshipItem
                key={row.id}
                row={row}
                fold={fold}
                relatedTo={relatedTo}
                onSelectNode={onSelectNode}
                onOpenCitation={(citation) =>
                  onOpenChunk({
                    chunkId: citation.chunk_id,
                    chunk: detail.chunks.find(
                      (chunk) => chunk.chunk_id === citation.chunk_id,
                    ),
                    quote: citation.quote,
                  })
                }
              />
            ))}
          </ul>
        )}
        {rows.length > RELATIONSHIP_PREVIEW ? (
          <Button
            type="button"
            variant="link"
            size="inline"
            className="-ml-3 w-fit justify-start"
            aria-expanded={allRelationships}
            onClick={() => setAllRelationships((open) => !open)}
          >
            {allRelationships
              ? t('settings.sources.graphrag.view.showFewer')
              : t('settings.sources.graphrag.view.showAll', {
                  count: rows.length,
                  formatted: formatCount(rows.length),
                })}
          </Button>
        ) : null}
        {capped ? (
          <p className="text-muted-foreground text-xs">
            {t('settings.sources.graphrag.view.relationshipsCapped', {
              count: relationshipsTotal,
              shown: formatCount(returned),
              total: formatCount(relationshipsTotal),
            })}
          </p>
        ) : null}
      </section>

      <section className="flex flex-col gap-2">
        <SectionHeader
          as="h4"
          size="xs"
          title={t('settings.sources.graphrag.view.sourceChunks')}
          count={chunksTotal}
        />
        {detail.chunks.length === 0 ? (
          <p className="text-muted-foreground text-xs">
            {t('settings.sources.graphrag.view.noChunks')}
          </p>
        ) : (
          <div className="flex flex-col gap-2">
            {detail.chunks.map((chunk) => {
              const label = chunkDocumentLabel(chunk, t);
              return (
                <Card
                  key={chunk.chunk_id}
                  variant="filled"
                  padding="sm"
                  interactive
                  className="gap-2 text-left"
                  asChild
                >
                  <button
                    type="button"
                    onClick={() =>
                      onOpenChunk({ chunkId: chunk.chunk_id, chunk })
                    }
                  >
                    <p className="text-foreground line-clamp-3 text-xs leading-relaxed wrap-break-word">
                      {chunkPreviewText(chunk.text)}
                    </p>
                    {label ? (
                      <CardFooter className="min-w-0 gap-1.5">
                        <File className="size-3 shrink-0" aria-hidden="true" />
                        <span className="truncate" title={label}>
                          {label}
                        </span>
                      </CardFooter>
                    ) : null}
                  </button>
                </Card>
              );
            })}
          </div>
        )}
        {chunksTotal > detail.chunks.length ? (
          <p className="text-muted-foreground text-xs">
            {t('settings.sources.graphrag.view.chunksCapped', {
              count: chunksTotal,
              shown: formatCount(detail.chunks.length),
              total: formatCount(chunksTotal),
            })}
          </p>
        ) : null}
        {notExtracted > 0 ? (
          <p className="text-muted-foreground text-xs">
            {t('settings.sources.graphrag.view.mayHaveMore', {
              count: notExtracted,
              formatted: formatCount(notExtracted),
            })}
          </p>
        ) : null}
      </section>
    </>
  );
}
