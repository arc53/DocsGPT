import { ExternalLink } from 'lucide-react';
import { type ReactNode, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import { selectToken } from '../../preferences/preferenceSlice';
import {
  formatCount,
  formatDateOnly,
  formatDateTime,
} from '../../utils/dateTimeUtils';
import { formatBytes } from '../../utils/stringUtils';
import { ocrLanguageMessage } from '../../utils/ocrLanguageWarning';
import { Alert, AlertDescription, AlertTitle } from '../ui/alert';
import { Button } from '../ui/button';
import { DescriptionItem, DescriptionList } from '../ui/description-list';
import { EmptyState } from '../ui/empty-state';
import { IconButton } from '../ui/icon-button';
import { LoadingState } from '../ui/loading-state';
import { SectionHeader } from '../ui/section-header';
import { PanelBody, PanelHeader, SidePanel } from '../ui/side-panel';
import { STATUS_LEVELS } from '../ui/status-level';
import {
  documentTypeLabel,
  originTitle,
  parseSeconds,
  type SourceDocumentResponse,
  versionLabel,
  warningText,
} from './documentDetails';
import { FileFetchTag } from './FetchMarks';
import { fetchLevel } from './fetchLevels';
import { pageAddress } from './pages';
import { providerLabel, WEB_PROVIDERS } from './providerLabel';
import type { FetchFailure, FileNode } from './types';

interface DocumentDetailsPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The source the document belongs to. */
  sourceId: string;
  /** The file's path in the source's tree; null while nothing is open. */
  path: string | null;
  /**
   * The document id of the chunk the panel was opened from: picks its row
   * when several documents share the path.
   */
  docId?: string;
  /** The name the tree shows for it (its display name, or a page's title). */
  name: string;
  /** Its tree node: the indexed copy's type, size and tokens. */
  node?: FileNode;
  /** How many chunks it has, when its chunk list has loaded. */
  chunks?: number | null;
  /** The source's provider (`/api/directory_structure`'s `provider`: "google_drive", "github"). */
  provider?: string | null;
  /** A Website source's page. */
  web?: boolean;
  /** The tree's failed-fetch mark for it, until the document says its own. */
  fetchFailure?: FetchFailure;
}

// Each lookup's result keeps the document it was for (`of`).
type Loaded =
  | { status: 'loading' }
  | { status: 'failed'; of: string }
  | ({ status: 'ready'; of: string } & SourceDocumentResponse);

/** One `DescriptionList` group under a sub-heading; nothing when it has no rows. */
function Section({ title, rows }: { title: string; rows: ReactNode[] }) {
  const shown = rows.filter(Boolean);
  if (shown.length === 0) return null;
  return (
    <section className="flex flex-col gap-3">
      <SectionHeader as="h3" size="xs" title={title} />
      <DescriptionList>{shown}</DescriptionList>
    </section>
  );
}

/**
 * A document's details (D36): its title, path and link, where it came from
 * (author, dates, version), what DocsGPT holds of it and what read it, from
 * its catalog row. Read-only, so it has no footer. Rows with no value are
 * left out and so is an empty section; a document indexed before the
 * catalog existed says so in one line and shows what the tree knows, as
 * does one whose details could not be looked up just now, with a Retry.
 */
export default function DocumentDetailsPanel({
  open,
  onOpenChange,
  sourceId,
  path,
  docId,
  name,
  node,
  chunks,
  provider,
  web = false,
  fetchFailure,
}: DocumentDetailsPanelProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [stored, setLoaded] = useState<Loaded>({ status: 'loading' });
  // Bumped by Retry to run the lookup again.
  const [attempt, setAttempt] = useState(0);
  // The panel stays open as the reader moves to another document: until
  // its lookup is back, the last one's result is not this one's.
  const of = JSON.stringify([sourceId, path, docId ?? null]);
  const loaded: Loaded =
    stored.status !== 'loading' && stored.of !== of
      ? { status: 'loading' }
      : stored;

  useEffect(() => {
    if (!open || !path) return;
    let live = true;
    setLoaded({ status: 'loading' });
    userService
      .getSourceDocument(sourceId, path, token, docId)
      .then(async (response) => {
        const data = await response.json().catch(() => null);
        if (!live) return;
        if (!response.ok || !data?.success) {
          setLoaded({ status: 'failed', of });
          return;
        }
        setLoaded({
          status: 'ready',
          of,
          document: data.document ?? null,
          unavailable: data.unavailable === true,
          shared_path: data.shared_path === true,
          fetch_failure: data.fetch_failure ?? null,
        });
      })
      .catch(() => live && setLoaded({ status: 'failed', of }));
    return () => {
      live = false;
    };
  }, [open, sourceId, path, docId, token, attempt, of]);

  const ready = loaded.status === 'ready' ? loaded : null;
  const doc = ready?.document ?? null;
  const parse = doc?.parse ?? null;
  const languageWarning = parse?.ocr?.language_warning;
  const failure = ready ? ready.fetch_failure : (fetchFailure ?? null);
  const level = fetchLevel(failure);
  const label = 'settings.sources.documentDetails';

  const title = doc?.title || doc?.filename || name;
  const shownPath = doc?.path || path || '';
  const url = doc?.url ?? null;
  const tokens = Number(node?.token_count) || 0;
  const size = Number(node?.size_bytes) || 0;
  const typeLabel = documentTypeLabel(t, doc?.media_type, node?.type);
  const version = versionLabel(doc?.version, doc?.origin_modified_at);
  const seconds = parseSeconds(parse?.duration_ms);
  const engine = parse?.engine
    ? [parse.engine, parse.engine_version].filter(Boolean).join(' ')
    : null;
  const warnings = parse?.warnings ?? [];
  const webOrigin = web || WEB_PROVIDERS.has((provider ?? '').toLowerCase());
  const providerName = provider && !webOrigin ? providerLabel(provider) : null;
  const synced = !!providerName || webOrigin;

  // The tag and the Alert take the fetch level's look (DESIGN.md › Status marks).
  const fetchBadge = level ? <FileFetchTag failure={failure} /> : null;
  const alertTone = level ? STATUS_LEVELS[level].tone : null;

  const openLink = url ? (
    <IconButton
      place="row"
      variant="ghost-muted"
      side="bottom"
      label={
        providerName
          ? t(`${label}.openIn`, {
              provider: providerName,
              interpolation: { escapeValue: false },
            })
          : t(`${label}.openLink`)
      }
      asChild
    >
      <a href={url} target="_blank" rel="noopener noreferrer">
        <ExternalLink aria-hidden="true" />
      </a>
    </IconButton>
  ) : null;

  const failureAlert =
    level && alertTone && failure ? (
      <Alert variant={alertTone} role={level === 'info' ? 'note' : 'alert'}>
        {level === 'warning' && failure.since ? (
          <AlertTitle>
            {t(`${label}.fetch.failingSince`, {
              when: formatDateOnly(failure.since),
              interpolation: { escapeValue: false },
            })}
          </AlertTitle>
        ) : null}
        <AlertDescription>
          {[
            t(
              level === 'warning'
                ? `${label}.fetch.failingRuns`
                : `${label}.fetch.retryingRuns`,
              {
                count: Number(failure.failures) || 0,
                formatted: formatCount(Number(failure.failures) || 0),
              },
            ),
            failure.error
              ? t(`${label}.fetch.lastError`, {
                  error: failure.error,
                  interpolation: { escapeValue: false },
                })
              : null,
            level === 'warning' && doc?.indexed_at
              ? t(`${label}.fetch.keptCopy`, {
                  when: formatDateOnly(doc.indexed_at),
                  interpolation: { escapeValue: false },
                })
              : level === 'info'
                ? t(`${label}.fetch.retryNext`)
                : null,
          ]
            .filter(Boolean)
            .join(' ')}
        </AlertDescription>
      </Alert>
    ) : null;

  const renderBody = () => {
    if (loaded.status === 'loading') return <LoadingState />;
    return (
      <>
        {failureAlert}
        {loaded.status === 'failed' || ready?.unavailable ? (
          // A lookup that failed, here or on the server, can work on a retry;
          // what the tree knows stays below it.
          <EmptyState
            size="sm"
            tone="destructive"
            illustration="none"
            title={t(
              ready?.unavailable
                ? `${label}.unavailable`
                : `${label}.loadError`,
            )}
            onRetry={() => setAttempt((n) => n + 1)}
          />
        ) : !doc ? (
          <p className="text-muted-foreground text-sm">
            {t(`${label}.legacy`)}
          </p>
        ) : ready?.shared_path ? (
          <p className="text-muted-foreground text-sm">
            {t(`${label}.sharedPath`)}
          </p>
        ) : null}
        <Section
          title={t(`${label}.document`)}
          rows={[
            doc?.filename && doc.filename !== title ? (
              <DescriptionItem key="file" label={t(`${label}.fileName`)}>
                <span className="wrap-anywhere">{doc.filename}</span>
              </DescriptionItem>
            ) : null,
            url ? (
              <DescriptionItem key="link" label={t(`${label}.link`)}>
                <Button
                  variant="link"
                  size="text"
                  className="inline wrap-anywhere whitespace-normal"
                  asChild
                >
                  <a href={url} target="_blank" rel="noopener noreferrer">
                    {pageAddress(url)}
                  </a>
                </Button>
              </DescriptionItem>
            ) : null,
            typeLabel ? (
              <DescriptionItem key="type" label={t('settings.sources.type')}>
                {typeLabel}
              </DescriptionItem>
            ) : null,
            size > 0 ? (
              <DescriptionItem key="size" label={t('settings.sources.size')}>
                <span className="tabular-nums">{formatBytes(size)}</span>
              </DescriptionItem>
            ) : null,
          ]}
        />
        <Section
          title={originTitle(t, { provider: providerName, web: webOrigin })}
          rows={[
            doc?.author ? (
              <DescriptionItem
                key="author"
                label={t(
                  provider === 'google_drive'
                    ? `${label}.owner`
                    : `${label}.author`,
                )}
              >
                {doc.author}
              </DescriptionItem>
            ) : null,
            doc?.origin_created_at ? (
              <DescriptionItem key="created" label={t(`${label}.created`)}>
                {formatDateTime(doc.origin_created_at)}
              </DescriptionItem>
            ) : null,
            doc?.origin_modified_at ? (
              <DescriptionItem key="modified" label={t(`${label}.modified`)}>
                {formatDateTime(doc.origin_modified_at)}
              </DescriptionItem>
            ) : null,
            version ? (
              <DescriptionItem key="version" label={t(`${label}.version`)}>
                <span className="font-mono wrap-anywhere">{version}</span>
              </DescriptionItem>
            ) : null,
          ]}
        />
        <Section
          title={t(`${label}.inDocsgpt`)}
          rows={[
            doc?.indexed_at ? (
              <DescriptionItem key="indexed" label={t(`${label}.indexed`)}>
                {formatDateTime(doc.indexed_at)}
              </DescriptionItem>
            ) : null,
            doc?.fetched_at ? (
              <DescriptionItem
                key="fetched"
                label={t(synced ? `${label}.lastFetched` : `${label}.uploaded`)}
              >
                {formatDateTime(doc.fetched_at)}
              </DescriptionItem>
            ) : null,
            chunks != null ? (
              <DescriptionItem
                key="chunks"
                label={t('settings.sources.chunks')}
              >
                <span className="tabular-nums">{formatCount(chunks)}</span>
              </DescriptionItem>
            ) : null,
            tokens > 0 ? (
              <DescriptionItem
                key="tokens"
                label={t('settings.sources.tokens')}
              >
                <span className="tabular-nums">{formatCount(tokens)}</span>
              </DescriptionItem>
            ) : null,
          ]}
        />
        <Section
          title={t(`${label}.parsing`)}
          rows={[
            engine ? (
              <DescriptionItem key="parser" label={t(`${label}.parser`)}>
                {engine}
              </DescriptionItem>
            ) : null,
            parse?.pages ? (
              <DescriptionItem key="pages" label={t(`${label}.pages`)}>
                <span className="tabular-nums">{formatCount(parse.pages)}</span>
              </DescriptionItem>
            ) : null,
            parse?.ocr?.pages ? (
              <DescriptionItem key="ocr" label={t(`${label}.ocr`)}>
                {t(`${label}.pageCount`, {
                  count: parse.ocr.pages,
                  formatted: formatCount(parse.ocr.pages),
                })}
              </DescriptionItem>
            ) : null,
            seconds !== null ? (
              <DescriptionItem key="time" label={t(`${label}.parseTime`)}>
                <span className="tabular-nums">
                  {t(`${label}.seconds`, { seconds: formatCount(seconds) })}
                </span>
              </DescriptionItem>
            ) : null,
          ]}
        />
        {warnings.length > 0 || parse?.partial || languageWarning ? (
          <Alert variant="warning">
            <AlertTitle>{t(`${label}.withWarnings`)}</AlertTitle>
            <AlertDescription>
              {languageWarning ? (
                <p className="wrap-anywhere">
                  {ocrLanguageMessage(
                    t,
                    languageWarning,
                    'source',
                    shownPath || title,
                  )}
                </p>
              ) : parse?.partial ? (
                <p>{t(`${label}.partial`)}</p>
              ) : null}
              {warnings.map((warning, index) => (
                <p key={index}>{warningText(t, warning)}</p>
              ))}
            </AlertDescription>
          </Alert>
        ) : null}
      </>
    );
  };

  return (
    <SidePanel open={open} onOpenChange={onOpenChange}>
      <PanelHeader
        title={title}
        description={
          shownPath ? (
            <span className="font-mono text-xs wrap-anywhere">{shownPath}</span>
          ) : undefined
        }
        actions={
          fetchBadge || openLink ? (
            <>
              {fetchBadge}
              {openLink}
            </>
          ) : undefined
        }
      />
      <PanelBody>{renderBody()}</PanelBody>
    </SidePanel>
  );
}
