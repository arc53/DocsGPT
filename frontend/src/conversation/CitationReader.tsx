import { StatusTag } from '@/components/ui/status-mark';
import { ArrowRight } from 'lucide-react';
import { ExternalLink } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { Link } from 'react-router-dom';

import userService from '../api/services/userService';
import {
  UNKNOWN_TOKEN_COUNT,
  formatChunkTokens,
  labelLocation,
} from '../components/chunkUtils';
import { chunkFilePath } from '../components/graph/graphCanvasUtils';
import SourceMarkdown, { type SourceLink } from '../components/SourceMarkdown';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import {
  DescriptionItem,
  DescriptionList,
} from '../components/ui/description-list';
import { EmptyState } from '../components/ui/empty-state';
import { LoadingState } from '../components/ui/loading-state';
import {
  PanelBody,
  PanelFooter,
  PanelHeader,
} from '../components/ui/side-panel';
import { wikiLinkTarget } from '../components/wikiViewerUtils';
import { selectSourceDocs, selectToken } from '../preferences/preferenceSlice';
import { SEARCH_LENGTH, knowledgeLink } from '../settings/knowledgeLink';
import { formatDateOnly } from '../utils/dateTimeUtils';
import {
  type AnswerSource,
  isWebAddress,
  sourceExcerpt,
  sourceHref,
} from './chatCompanion';
import SourceRelevance from './SourceRelevance';

type Chunk = {
  doc_id: string;
  text: string;
  metadata: Record<string, unknown>;
};

/**
 * The provenance labels a chunk carries (`retriever/labels.py`): `location`
 * in English, and `loc`, the parts it is worded from.
 */
type ChunkLabels = {
  location?: string;
  loc?: unknown;
  date?: string;
  author?: string;
};

/** What `/api/sources/<id>/chunk` says about the chunk's source. */
type ChunkSource = {
  id: string;
  name?: string;
  kind?: string;
};

// Why only the answer's excerpt is shown: the message predates chunk keys,
// the passage left the source, or the source is out of the viewer's reach.
type ExcerptReason = 'excerptOnly' | 'missing' | 'forbidden';

type ReaderState =
  | { status: 'loading' }
  | {
      status: 'ready';
      chunk: Chunk;
      source: ChunkSource | null;
      /** A wiki chunk's page, which Knowledge opens. */
      pagePath?: string | null;
      /**
       * How the chunk was found: by its key (the passage is the one the
       * answer read), by the answer's excerpt with the whole cited text still
       * in its document word for word (`recut`: only the chunks were cut
       * differently), or by the excerpt alone (its text changed since).
       */
      matched?: 'key' | 'recut' | 'excerpt';
      /**
       * The chunk is another document's: the cited one holds neither the
       * passage nor its opening words. Its facts are not the cited passage's.
       */
      otherDocument?: boolean;
      /** When the chunk's document's current revision was indexed. */
      indexedAt?: string | null;
      /** The current chunk's location, origin date and author. */
      labels?: ChunkLabels;
    }
  | { status: 'excerpt'; reason: ExcerptReason }
  | { status: 'error' };

/**
 * One cited source, the second level of an answer's sources panel: a Back
 * arrow to the list, the full passage rendered, and what is known about the
 * chunk and its knowledge. The passage is fetched by the chunk key retrieval
 * labelled it with, in its own document when the citation names one; for a
 * re-chunked source the server searches the answer's excerpt in the same
 * call, and when neither finds it the excerpt is shown with a note saying why.
 * Its facts say where the passage came from (D37): its location, its
 * document's origin date and author as the answer was told them (today's
 * chunk fills in what the answer lacks), and when the document was indexed.
 * A passage found by its excerpt whose whole text is still there was only cut
 * into chunks differently: a note says so, and the answer's location stays.
 * One found only by its opening words changed after the answer: a warning says
 * so, and its facts are the current text's. A copy found in another document
 * than the one cited says so and shows only its file. Render it inside the
 * panel, keyed on the source.
 */
export default function CitationReader({
  source,
  number,
  onBack,
  answeredAt,
}: {
  source: AnswerSource;
  /** 1-based, the `[n]` the answer cites it by. */
  number: number;
  onBack: () => void;
  /** When the server saved the turn; unset when the server sent none. */
  answeredAt?: string;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const knowledge = useSelector(selectSourceDocs);
  const [state, setState] = useState<ReaderState>({ status: 'loading' });
  const [attempt, setAttempt] = useState(0);

  const sourceId = source.source_id;
  const chunkKey = source.chunk_key;
  const docId = source.doc_id;
  // A withheld source's text is a placeholder: nothing to search or show.
  const withheld = Boolean(source.withheld);
  const excerpt = withheld ? '' : sourceExcerpt(source);

  useEffect(() => {
    if (!sourceId || !chunkKey) {
      setState({ status: 'excerpt', reason: 'excerptOnly' });
      return;
    }
    let cancelled = false;
    const settle = (next: ReaderState) => {
      if (!cancelled) setState(next);
    };

    setState({ status: 'loading' });
    userService
      .getSourceChunk(
        sourceId,
        chunkKey,
        token,
        excerpt.slice(0, SEARCH_LENGTH).trim() || undefined,
        docId,
      )
      .then(async (response) => {
        if (response.ok) {
          const body = await response.json();
          return settle({
            status: 'ready',
            chunk: body.chunk,
            source: body.source,
            pagePath: body.page_path,
            matched: body.matched,
            otherDocument: body.other_document === true,
            indexedAt: body.indexed_at,
            labels: body.labels,
          });
        }
        const body = await response.json().catch(() => ({}));
        // Neither the key nor the excerpt is in the source any more.
        if (body?.reason === 'chunk_missing') {
          return settle({ status: 'excerpt', reason: 'missing' });
        }
        // The store cannot look chunks up; a retry would not change that.
        if (body?.reason === 'unsupported') {
          return settle({ status: 'excerpt', reason: 'excerptOnly' });
        }
        // Any other 404 is a source removed or out of reach: the API does
        // not say which.
        if ([401, 403, 404].includes(response.status)) {
          return settle({ status: 'excerpt', reason: 'forbidden' });
        }
        settle({ status: 'error' });
      })
      .catch(() => settle({ status: 'error' }));

    return () => {
      cancelled = true;
    };
  }, [sourceId, chunkKey, docId, excerpt, token, attempt]);

  const ready = state.status === 'ready' ? state : null;
  // Another document's copy of the passage: none of its facts are the cited
  // passage's, and the answer's describe text that is not shown.
  const otherDocument = Boolean(ready?.otherDocument);
  // The cited page's address would open a document other than the one shown,
  // so another document's copy names its own file instead.
  const href = otherDocument ? null : sourceHref(source);
  const listed = knowledge?.find((doc) => doc.id && doc.id === sourceId);
  const knowledgeName = ready?.source?.name || listed?.name;
  const kind =
    ready?.source?.kind ??
    (listed?.type === 'wiki' ? 'wiki' : listed?.config?.kind);
  const metadata = ready?.chunk.metadata ?? {};
  // A live chunk can still carry its web address when the answer omitted
  // links. Keep that address out of the file row as well.
  const path = [
    metadata.path,
    metadata.source,
    otherDocument ? undefined : source.source,
  ].find(
    (value): value is string =>
      typeof value === 'string' &&
      !!value.trim() &&
      !isWebAddress(value.trim()),
  );
  // A passage found only by the answer's excerpt is today's text, not the
  // one the answer read: its facts come from today's chunk first.
  const changed = !otherDocument && ready?.matched === 'excerpt';
  // The cited text is unchanged, only the chunk around it was cut again.
  const recut = !otherDocument && ready?.matched === 'recut';
  // Each location is worded in the UI language from its parts; an answer
  // saved before they were sent keeps its English one.
  const told: ChunkLabels = otherDocument
    ? {}
    : {
        location: labelLocation(source, t) ?? undefined,
        date: source.date,
        author: source.author,
      };
  const today = otherDocument ? {} : (ready?.labels ?? {});
  const current: ChunkLabels = {
    ...today,
    location: labelLocation(today, t) ?? undefined,
  };
  const [first, second] = changed ? [current, told] : [told, current];
  // A location is the passage's place in its document. A text edit drops it,
  // so the answer's would describe text that is no longer there; after a
  // re-cut the found chunk's covers other text, so only the answer's holds.
  const location = changed
    ? current.location
    : recut
      ? told.location
      : first.location || second.location;
  // The document's origin date: modified, else created or published.
  const dated = first.date || second.date;
  const author = first.author || second.author;
  const indexedAt = (!otherDocument && ready?.indexedAt) || undefined;
  const indexedAfter = Boolean(
    indexedAt && answeredAt && Date.parse(indexedAt) > Date.parse(answeredAt),
  );
  const tokens = formatChunkTokens(
    metadata as Parameters<typeof formatChunkTokens>[0],
  );
  // The source is one the viewer can open in Knowledge: the API answered for
  // it, or the app's knowledge list has it.
  const reachable = Boolean(sourceId && (ready?.source || listed));
  // A wiki chunk's page: where its links to other pages are read from.
  const wikiPage =
    kind === 'wiki'
      ? (ready?.pagePath ??
        (typeof metadata.source === 'string' ? metadata.source : undefined) ??
        source.source)
      : undefined;
  // The passage in Knowledge: the cited chunk, or a wiki chunk's page.
  const inKnowledge =
    ready && sourceId && reachable
      ? knowledgeLink(
          kind === 'wiki'
            ? { sourceId, wikiPage }
            : {
                sourceId,
                chunk: {
                  id: ready.chunk.doc_id,
                  search: excerpt || ready.chunk.text,
                  path: chunkFilePath(metadata) || undefined,
                },
              },
        )
      : null;
  // A wiki passage links other pages by their wiki path; those open in
  // Knowledge at that page. Any other link that is not a web address (a page
  // of a source out of reach, a relative link in a document) leads nowhere
  // from the chat, so it reads as text rather than a dead route of this app.
  const resolveLink = useCallback(
    (href: string): SourceLink | null => {
      const target = wikiLinkTarget(href, wikiPage ?? '');
      if (target === null) return null;
      return sourceId && wikiPage && reachable
        ? { to: knowledgeLink({ sourceId, wikiPage: target }) }
        : 'text';
    },
    [sourceId, wikiPage, reachable],
  );

  const renderBody = () => {
    if (state.status === 'loading') return <LoadingState />;
    if (state.status === 'error') {
      return (
        <EmptyState
          tone="destructive"
          size="sm"
          illustration="none"
          title={t('conversation.sources.reader.loadFailed')}
          onRetry={() => setAttempt((n) => n + 1)}
        />
      );
    }
    return (
      <>
        {withheld ? (
          <Alert variant="warning" data-testid="citation-withheld">
            <AlertDescription>
              {t('conversation.sources.reader.withheld')}
            </AlertDescription>
          </Alert>
        ) : null}
        {changed ? (
          <Alert variant="warning">
            <AlertDescription>
              {t('conversation.sources.reader.changed')}
            </AlertDescription>
          </Alert>
        ) : null}
        {otherDocument ? (
          <Alert variant="warning">
            <AlertDescription>
              {t(
                ready?.matched === 'key'
                  ? 'conversation.sources.reader.otherDocument'
                  : 'conversation.sources.reader.otherDocumentChanged',
              )}
            </AlertDescription>
          </Alert>
        ) : null}
        {recut ? (
          <Alert variant="info" role="note">
            <AlertDescription>
              {t('conversation.sources.reader.recut')}
            </AlertDescription>
          </Alert>
        ) : null}
        {state.status === 'excerpt' ? (
          <Alert variant="info" role="note">
            <AlertDescription>
              {t(`conversation.sources.reader.${state.reason}`)}
            </AlertDescription>
          </Alert>
        ) : null}
        <DescriptionList size="xs">
          {knowledgeName ? (
            <DescriptionItem label={t('conversation.sources.reader.knowledge')}>
              {reachable && sourceId ? (
                <Button variant="link" size="text" asChild>
                  <Link to={knowledgeLink({ sourceId })}>{knowledgeName}</Link>
                </Button>
              ) : (
                knowledgeName
              )}
            </DescriptionItem>
          ) : null}
          {href ? (
            <DescriptionItem label={t('conversation.sources.reader.link')}>
              {/* Inline, so a long address wraps instead of overflowing. */}
              <Button
                variant="link"
                size="text"
                className="inline wrap-anywhere whitespace-normal"
                asChild
              >
                <a href={href} target="_blank" rel="noopener noreferrer">
                  {href}
                </a>
              </Button>
            </DescriptionItem>
          ) : path ? (
            <DescriptionItem
              label={t(
                kind === 'wiki'
                  ? 'conversation.sources.reader.page'
                  : 'conversation.sources.reader.file',
              )}
            >
              <span className="wrap-anywhere">{path}</span>
            </DescriptionItem>
          ) : null}
          {location ? (
            <DescriptionItem label={t('conversation.sources.reader.location')}>
              <span className="wrap-break-word">{location}</span>
            </DescriptionItem>
          ) : null}
          {dated ? (
            <DescriptionItem label={t('conversation.sources.reader.date')}>
              {formatDateOnly(dated)}
            </DescriptionItem>
          ) : null}
          {author ? (
            <DescriptionItem label={t('conversation.sources.reader.author')}>
              <span className="wrap-break-word">{author}</span>
            </DescriptionItem>
          ) : null}
          {indexedAt ? (
            <DescriptionItem label={t('conversation.sources.reader.indexed')}>
              {indexedAfter
                ? t('conversation.sources.reader.indexedAfter', {
                    date: formatDateOnly(indexedAt),
                    interpolation: { escapeValue: false },
                  })
                : formatDateOnly(indexedAt)}
            </DescriptionItem>
          ) : null}
          {ready && tokens !== UNKNOWN_TOKEN_COUNT ? (
            <DescriptionItem label={t('conversation.sources.reader.length')}>
              <span className="tabular-nums">
                {t('conversation.sources.reader.tokens', { tokens })}
              </span>
            </DescriptionItem>
          ) : null}
        </DescriptionList>
        <SourceMarkdown
          content={ready ? ready.chunk.text : excerpt}
          resolveLink={resolveLink}
        />
      </>
    );
  };

  return (
    <>
      <PanelHeader
        title={source.title}
        description={knowledgeName}
        metadata={
          <>
            {withheld ? (
              <StatusTag
                level="warning"
                label={t('conversation.sources.withheld')}
              />
            ) : (
              <SourceRelevance relevance={source.relevance} />
            )}
            <Badge className="tabular-nums">{number}</Badge>
          </>
        }
        onBack={onBack}
        backLabel={t('conversation.sources.reader.back')}
      />
      <PanelBody>{renderBody()}</PanelBody>
      {href || inKnowledge ? (
        <PanelFooter>
          {href ? (
            <Button variant="link" size="inline" asChild>
              <a href={href} target="_blank" rel="noopener noreferrer">
                {t('conversation.sources.reader.openLink')}
                <ExternalLink aria-hidden />
              </a>
            </Button>
          ) : null}
          {inKnowledge ? (
            <Button variant="link" size="inline" asChild>
              <Link to={inKnowledge}>
                {t('conversation.sources.reader.openInKnowledge')}
                <ArrowRight aria-hidden />
              </Link>
            </Button>
          ) : null}
        </PanelFooter>
      ) : null}
    </>
  );
}
