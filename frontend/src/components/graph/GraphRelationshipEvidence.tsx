import { File } from 'lucide-react';
import { Fragment, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Card } from '../ui/card';
import { Separator } from '../ui/separator';
import {
  formatEdgeWeight,
  type GraphCitation,
  type GraphRelationship,
  type RelationshipRow,
} from '../graphViewUtils';
import { formatCount } from '../../utils/dateTimeUtils';
import { chunkDocumentLabel, directedEdgeLabel } from './graphCanvasUtils';

/** Edges shown before "Show all". */
export const EDGE_PREVIEW = 3;

/**
 * A relationship row's links to one neighbour, opened under the row: each
 * edge's label and direction, strength, description, the quote that states
 * it and the chunk it came from. A `subtle sm` Card, a place you read in.
 */
export default function GraphRelationshipEvidence({
  id,
  row,
  onOpenCitation,
}: {
  /** The id the row's toggle names in `aria-controls`. */
  id: string;
  row: RelationshipRow;
  onOpenCitation: (citation: GraphCitation) => void;
}) {
  const { t } = useTranslation();
  const [all, setAll] = useState(false);
  const shown = all ? row.edges : row.edges.slice(0, EDGE_PREVIEW);

  return (
    <Card id={id} variant="subtle" padding="sm" className="mx-2">
      {shown.map((edge, index) => (
        <Fragment key={edge.edge_id ?? index}>
          {index > 0 ? <Separator /> : null}
          <EdgeEvidence edge={edge} onOpenCitation={onOpenCitation} />
        </Fragment>
      ))}
      {row.edges.length > EDGE_PREVIEW ? (
        <Button
          type="button"
          variant="link"
          size="inline"
          className="-ml-3 w-fit justify-start"
          aria-expanded={all}
          onClick={() => setAll((open) => !open)}
        >
          {all
            ? t('settings.sources.graphrag.view.showFewer')
            : t('settings.sources.graphrag.view.showAll', {
                count: row.edges.length,
                formatted: formatCount(row.edges.length),
              })}
        </Button>
      ) : null}
    </Card>
  );
}

function EdgeEvidence({
  edge,
  onOpenCitation,
}: {
  edge: GraphRelationship;
  onOpenCitation: (citation: GraphCitation) => void;
}) {
  const { t } = useTranslation();
  const [allCitations, setAllCitations] = useState(false);
  const citations = edge.citations ?? [];
  const shown = allCitations ? citations : citations.slice(0, 1);
  const hidden = citations.length - shown.length;
  const weight = formatEdgeWeight(edge.edge_weight);
  const description = (edge.edge_description ?? '').trim();
  const quoted = citations.some((citation) => citation.quote);
  const chunkLabel = t('settings.sources.graphrag.view.chunk');

  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-baseline justify-between gap-3">
        <p className="text-foreground text-xs font-semibold wrap-break-word">
          {directedEdgeLabel(
            edge,
            t('settings.sources.graphrag.view.relatedTo'),
          )}
        </p>
        {weight ? (
          <span className="text-muted-foreground shrink-0 text-xs tabular-nums">
            {t('settings.sources.graphrag.view.strength', { weight })}
          </span>
        ) : null}
      </div>
      {description ? (
        <p className="text-muted-foreground text-sm wrap-break-word">
          {description}
        </p>
      ) : null}
      {shown.map((citation) => (
        <Fragment key={citation.chunk_id}>
          {citation.quote ? (
            <blockquote className="border-border text-foreground border-l-2 pl-3 text-xs leading-relaxed wrap-break-word">
              {t('settings.sources.graphrag.view.quote', {
                quote: citation.quote,
                interpolation: { escapeValue: false },
              })}
            </blockquote>
          ) : null}
          <div className="text-xs font-medium">
            <Button
              type="button"
              variant="link"
              size="text"
              className="max-w-full justify-start text-left"
              onClick={() => onOpenCitation(citation)}
            >
              <File className="shrink-0" aria-hidden="true" />
              <span className="wrap-anywhere">
                {chunkDocumentLabel(citation, t) || chunkLabel}
              </span>
            </Button>
          </div>
        </Fragment>
      ))}
      {hidden > 0 ? (
        <div className="text-xs font-medium">
          <Button
            type="button"
            variant="link"
            size="text"
            onClick={() => setAllCitations(true)}
          >
            {t('settings.sources.graphrag.view.moreCitations', {
              count: hidden,
              formatted: formatCount(hidden),
            })}
          </Button>
        </div>
      ) : null}
      {citations.length > 0 && !quoted ? (
        <p className="text-muted-foreground text-xs">
          {t('settings.sources.graphrag.view.noQuote')}
        </p>
      ) : null}
    </div>
  );
}
