import {
  AppWindow,
  ArrowRightLeft,
  Bot,
  KeyRound,
  Pencil,
  RotateCcw,
  Trash2,
  User,
  type LucideIcon,
} from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { Link } from 'react-router-dom';

import userService from '../api/services/userService';
import { useScrollSentinel } from '../hooks/useLoadMore';
import { cn, fieldFrame } from '../lib/utils';
import ConfirmationModal from '../modals/ConfirmationModal';
import { selectToken } from '../preferences/preferenceSlice';
import { formatDateTime } from '../utils/dateTimeUtils';
import { countDiffChanges, diffText } from '../utils/textDiff';
import { Alert, AlertDescription } from './ui/alert';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { EmptyState } from './ui/empty-state';
import { ListRow } from './ui/list-row';
import { LoadMoreStatus } from './ui/load-more-status';
import { SectionHeader } from './ui/section-header';
import {
  PanelBody,
  PanelFooter,
  PanelHeader,
  SidePanel,
} from './ui/side-panel';
import { Skeleton } from './ui/skeleton';
import {
  restoreWikiRevision,
  revisionDetail,
  revisionLabel,
  type WikiRevisionNode,
} from './wikiHistoryUtils';
import { wikiPageLabel, type WikiPageNode } from './wikiViewerUtils';

const KEY = 'settings.sources.wiki.history';

/** Deleted pages per request; older ones load as the list's end scrolls into view. */
const DELETED_PAGE_SIZE = 50;

/**
 * The deleted pages' later loads: the last id listed, which the next load
 * continues after (null at the end), and whether one is loading or failed.
 * An id, not an offset: a page restored meanwhile would shift an offset past
 * a row never shown.
 */
interface MoreDeleted {
  next: string | null;
  loading: boolean;
  error: boolean;
  /** A later page was asked for, so the list ran past one page and its end is said. */
  paged: boolean;
}

// A next page refused because the wiki no longer holds its cursor's page.
const GONE = Symbol('cursor gone');

const NO_MORE: MoreDeleted = {
  next: null,
  loading: false,
  error: false,
  paged: false,
};

/** The mark before a revision: how it was made. */
function revisionIcon(revision: WikiRevisionNode): LucideIcon {
  if (revision.action === 'delete') return Trash2;
  if (revision.action === 'restore') return RotateCcw;
  switch (revision.channel) {
    case 'agent':
      return Bot;
    case 'widget':
      return AppWindow;
    case 'api_key':
      return KeyRound;
    case 'conversion':
      return ArrowRightLeft;
    case 'human':
      return User;
    default:
      return Pencil;
  }
}

function RevisionIcon({ revision }: { revision: WikiRevisionNode }) {
  const Icon = revisionIcon(revision);
  return (
    <span className="bg-muted text-muted-foreground flex size-8 shrink-0 items-center justify-center rounded-full">
      <Icon className="size-4" aria-hidden />
    </span>
  );
}

function ListBars() {
  return (
    <div className="flex flex-col gap-3" data-testid="wiki-history-loading">
      {[0, 1, 2].map((row) => (
        <div key={row} className="flex items-center gap-3">
          <Skeleton className="size-8 rounded-full" />
          <div className="flex flex-1 flex-col gap-1.5">
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-3 w-1/3" />
          </div>
        </div>
      ))}
    </div>
  );
}

type Load<T> =
  { state: 'loading' } | { state: 'failed' } | { state: 'ready'; value: T };

export interface WikiHistoryPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /**
   * `page`: the open page's history, each version against its text now.
   * `deleted`: the wiki's deleted pages, each one's last text.
   */
  mode: 'page' | 'deleted';
  docId: string;
  /** Editors restore; viewers read. */
  canEdit: boolean;
  /** The reader's user id, to name their own edits "you". */
  readerId?: string;
  /** The open page (`page` mode). */
  page: WikiPageNode | null;
  /** The open page's text as the reader sees it (`page` mode). */
  content: string;
  /** The name of the wiki's root index page. */
  homeLabel: string;
  /** A restore wrote this page (the panel then closes). */
  onRestored: (page: WikiPageNode) => void;
  /**
   * A restore was refused as stale (`page` mode): read the page again and
   * say how it is now. Without it, the refusal only shows in the confirm.
   */
  onStale?: () => Promise<'changed' | 'deleted' | 'failed'>;
}

/**
 * A wiki page's history (or the wiki's deleted pages) in a modal side panel:
 * the versions newest first, then one version against the page's text now,
 * then Restore (editors only) behind a confirm. A restore is a new write, so
 * it loses nothing; a page changed meanwhile is refused (409): the page is
 * read again, the version is shown against its latest text with a note, and
 * the reader restores again or not. A page deleted meanwhile shows the
 * version's text and comes back where that version was.
 */
export default function WikiHistoryPanel({
  open,
  onOpenChange,
  mode,
  docId,
  canEdit,
  readerId,
  page,
  content,
  homeLabel,
  onRestored,
  onStale,
}: WikiHistoryPanelProps) {
  const { t } = useTranslation();
  const [list, setList] = useState<Load<WikiRevisionNode[]>>({
    state: 'loading',
  });
  const [listAttempt, setListAttempt] = useState(0);
  const [more, setMore] = useState<MoreDeleted>(NO_MORE);
  // Bumped by each first load and each close, so an older page that lands
  // after a close or a reopen is dropped.
  const listGeneration = useRef(0);
  const [selected, setSelected] = useState<WikiRevisionNode | null>(null);
  const [lastViewed, setLastViewed] = useState<string | null>(null);
  const [version, setVersion] = useState<Load<string>>({ state: 'loading' });
  const [versionAttempt, setVersionAttempt] = useState(0);
  const [confirming, setConfirming] = useState(false);
  // A restore was refused because the page changed since it was read.
  const [changedNotice, setChangedNotice] = useState(false);
  // Said above the Deleted pages list once it is read again: a restore was
  // refused (another page took its path, or it was restored meanwhile), or
  // the next page was refused because the list changed under its cursor.
  const [deletedNotice, setDeletedNotice] = useState<
    'deletedConflictNotice' | 'deletedListChangedNotice' | null
  >(null);
  // The list was read again after a refused next page; a second refusal before
  // a page loads shows the error instead, so a list that keeps changing (or a
  // server that refuses every cursor) cannot start it over and over.
  const restartedAfterGone = useRef(false);
  // Bumped to read the list again after a refusal, keeping the version open.
  const [listRefresh, setListRefresh] = useState(0);
  const keepSelection = useRef(false);
  // Read through a ref: a token refresh is the same reader and must not refetch.
  const token = useSelector(selectToken);
  const tokenRef = useRef(token);
  tokenRef.current = token;

  const pageId = page?.id;
  const pagePath = page?.path;

  useEffect(() => {
    // Reset as it opens, not as it closes, so the panel keeps its content
    // while it slides out. Closing ends the list's generation, so a next page
    // that lands while it is closed is dropped and cannot carry its selection
    // or notice into the next open.
    if (!open) {
      listGeneration.current += 1;
      return;
    }
    if (!keepSelection.current) {
      setSelected(null);
      setLastViewed(null);
      setConfirming(false);
      setChangedNotice(false);
      setDeletedNotice(null);
      restartedAfterGone.current = false;
    }
    keepSelection.current = false;
    let cancelled = false;
    listGeneration.current += 1;
    setList({ state: 'loading' });
    setMore(NO_MORE);
    const request =
      mode === 'deleted'
        ? userService.getDeletedWikiPages(
            docId,
            { limit: DELETED_PAGE_SIZE },
            tokenRef.current,
          )
        : userService.getWikiRevisions(
            docId,
            pageId ? { pageId } : { path: pagePath ?? '' },
            tokenRef.current,
          );
    request
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data) => {
        if (cancelled) return;
        const value: WikiRevisionNode[] =
          (mode === 'deleted' ? data?.pages : data?.revisions) ?? [];
        setList({ state: 'ready', value });
        if (mode === 'deleted' && data?.has_more && value.length) {
          setMore({ ...NO_MORE, next: value[value.length - 1].id });
        }
      })
      .catch((error) => {
        console.error('Error loading wiki history:', error);
        if (!cancelled) setList({ state: 'failed' });
      });
    return () => {
      cancelled = true;
    };
  }, [open, mode, docId, pageId, pagePath, listAttempt, listRefresh]);

  // The next page of deleted pages, after the last one listed, appended (a
  // page already listed is skipped); a failure keeps the rows loaded.
  const loadMoreDeleted = () => {
    const after = more.next;
    if (mode !== 'deleted' || after === null || more.loading) return;
    const generation = listGeneration.current;
    setMore((m) => ({ ...m, loading: true, error: false, paged: true }));
    userService
      .getDeletedWikiPages(
        docId,
        { limit: DELETED_PAGE_SIZE, after },
        tokenRef.current,
      )
      .then((response) => {
        if (response.status === 409 && !restartedAfterGone.current) {
          return GONE;
        }
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data) => {
        if (generation !== listGeneration.current) return;
        // The wiki no longer holds the page the cursor names (it was restored
        // and its tombstone pruned): read the list again from the start.
        if (data === GONE) {
          restartedAfterGone.current = true;
          setDeletedNotice('deletedListChangedNotice');
          keepSelection.current = true;
          setListRefresh((n) => n + 1);
          return;
        }
        restartedAfterGone.current = false;
        const batch: WikiRevisionNode[] = data?.pages ?? [];
        setList((current) => {
          if (current.state !== 'ready') return current;
          const seen = new Set(current.value.map((r) => r.id));
          return {
            state: 'ready',
            value: [...current.value, ...batch.filter((r) => !seen.has(r.id))],
          };
        });
        setMore((m) => ({
          ...m,
          loading: false,
          next:
            data?.has_more && batch.length ? batch[batch.length - 1].id : null,
        }));
      })
      .catch((error) => {
        console.error('Error loading deleted wiki pages:', error);
        if (generation === listGeneration.current) {
          setMore((m) => ({ ...m, loading: false, error: true }));
        }
      });
  };
  const sentinelRef = useScrollSentinel(
    loadMoreDeleted,
    mode === 'deleted' &&
      list.state === 'ready' &&
      more.next !== null &&
      !more.loading &&
      !more.error,
    list.state === 'ready' ? list.value.length : 0,
  );

  const selectedId = selected?.id;
  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
    setVersion({ state: 'loading' });
    userService
      .getWikiRevision(docId, selectedId, tokenRef.current)
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data) => {
        if (cancelled) return;
        setVersion({ state: 'ready', value: data?.revision?.content ?? '' });
      })
      .catch((error) => {
        console.error('Error loading wiki revision:', error);
        if (!cancelled) setVersion({ state: 'failed' });
      });
    return () => {
      cancelled = true;
    };
  }, [docId, selectedId, versionAttempt]);

  const revisions = list.state === 'ready' ? list.value : [];
  const label = (revision: WikiRevisionNode) =>
    revisionLabel(revision, revisions, readerId, t);
  const when = (revision: WikiRevisionNode) =>
    revision.created_at ? formatDateTime(revision.created_at) : null;
  const isCurrent = (revision: WikiRevisionNode) =>
    mode === 'page' &&
    !!page?.version &&
    revision.version === page.version &&
    (!page.id || revision.page_id === page.id);

  // Version 0: the page was deleted since it was read, so it has no text now
  // to compare with; a restore brings it back (sending 0, create-only).
  const pageDeleted = mode === 'page' && page?.version === 0;
  const diff = useMemo(
    () =>
      mode === 'page' && !pageDeleted && version.state === 'ready'
        ? diffText(version.value, content)
        : null,
    [mode, pageDeleted, version, content],
  );
  const parts = diff?.parts ?? [];
  const changes = countDiffChanges(parts);

  const pageLabel = page ? wikiPageLabel(page, homeLabel) : '';
  const noEscape = { interpolation: { escapeValue: false } };
  // A restore writes the version's title back too (a version without one
  // keeps the page's), so a title-only difference is a change to restore.
  const versionTitle = selected?.title?.trim() || null;
  const titleChanged =
    mode === 'page' &&
    !!versionTitle &&
    versionTitle !== (page?.title?.trim() || null);

  const openRevision = (revision: WikiRevisionNode) => {
    setDeletedNotice(null);
    setSelected(revision);
    setLastViewed(revision.id);
  };

  const restore = async () => {
    if (!selected) return;
    const outcome = await restoreWikiRevision(
      userService,
      docId,
      selected.id,
      mode === 'page' ? page?.version : 0,
      tokenRef.current,
    );
    // Stale: read the page (and its history) again and close the confirm, so
    // the reader sees the version against the latest text before restoring
    // again. Nothing was written, and the next try sends the new version.
    // The version is read again too: its text can change under the same id
    // (folded into a later edit), and the retry restores what it holds then.
    if (outcome.status === 'conflict' && mode === 'page' && onStale) {
      const now = await onStale();
      if (now !== 'failed') {
        setChangedNotice(now === 'changed');
        keepSelection.current = true;
        setListRefresh((n) => n + 1);
        setVersionAttempt((n) => n + 1);
        return;
      }
    }
    // A deleted page refused: back to the list, read again, and say why
    // above it; nothing was written.
    if (outcome.status === 'conflict' && mode === 'deleted') {
      setDeletedNotice('deletedConflictNotice');
      setConfirming(false);
      setSelected(null);
      keepSelection.current = true;
      setListRefresh((n) => n + 1);
      return;
    }
    if (outcome.status !== 'restored') throw outcome.status;
    if (outcome.page) onRestored(outcome.page);
    onOpenChange(false);
  };

  const restoreError = (reason: unknown) => {
    if (reason === 'conflict') return t(`${KEY}.conflict`);
    if (reason === 'forbidden') return t('settings.sources.wiki.forbidden');
    return t('common.actionFailed');
  };

  const renderRow = (revision: WikiRevisionNode) => {
    const { fromPath, origins } = revisionDetail(revision, revisions);
    const meta =
      mode === 'deleted'
        ? [revision.path, label(revision), when(revision)]
        : [
            when(revision),
            t('settings.sources.wiki.stamp.version', {
              version: revision.version,
            }),
            fromPath
              ? t(`${KEY}.fromPath`, { path: fromPath, ...noEscape })
              : null,
            origins.length ? origins.join(', ') : null,
          ];
    const long = Boolean(fromPath || origins.length);
    return (
      <ListRow
        key={revision.id}
        asChild
        interactive
        size="md"
        wrap={long}
        selected={revision.id === lastViewed}
        leading={<RevisionIcon revision={revision} />}
        title={
          mode === 'deleted'
            ? wikiPageLabel(revision, homeLabel)
            : label(revision)
        }
        description={meta.filter(Boolean).join(' · ')}
        trailing={
          isCurrent(revision) ? (
            <Badge variant="neutral">{t(`${KEY}.current`)}</Badge>
          ) : null
        }
      >
        <button type="button" onClick={() => openRevision(revision)} />
      </ListRow>
    );
  };

  const renderList = () => {
    if (list.state === 'loading') return <ListBars />;
    if (list.state === 'failed') {
      return (
        <EmptyState
          size="xs"
          tone="destructive"
          illustration="none"
          title={t(`${KEY}.loadFailed`)}
          onRetry={() => setListAttempt((n) => n + 1)}
        />
      );
    }
    if (list.value.length === 0) {
      return (
        <EmptyState
          size="xs"
          illustration="none"
          title={
            mode === 'deleted' ? t(`${KEY}.deletedEmpty`) : t(`${KEY}.empty`)
          }
        />
      );
    }
    return (
      <>
        <ul className="-mx-3 flex flex-col">{list.value.map(renderRow)}</ul>
        {mode === 'page' ? (
          <p className="text-muted-foreground text-xs">{t(`${KEY}.kept`)}</p>
        ) : null}
        {mode === 'deleted' && (more.next !== null || more.paged) ? (
          <>
            <div ref={sentinelRef} aria-hidden className="h-px" />
            <LoadMoreStatus
              loading={more.loading}
              error={more.error}
              done={more.next === null}
              onRetry={loadMoreDeleted}
            />
          </>
        ) : null}
      </>
    );
  };

  const diffBox = cn(
    fieldFrame,
    'bg-background rounded-2xl px-4 py-3 text-sm wrap-break-word whitespace-pre-wrap',
  );

  const renderVersion = (revision: WikiRevisionNode) => {
    if (version.state === 'loading') {
      return (
        <div className="flex flex-col gap-3" data-testid="wiki-version-loading">
          <Skeleton className="h-4 w-1/2" />
          <Skeleton className="h-24 w-full" />
        </div>
      );
    }
    if (version.state === 'failed') {
      return (
        <EmptyState
          size="xs"
          tone="destructive"
          illustration="none"
          title={t(`${KEY}.versionLoadFailed`)}
          onRetry={() => setVersionAttempt((n) => n + 1)}
        />
      );
    }
    // The chat an agent edited in, for the person whose chat it is.
    const chat =
      revision.channel === 'agent' &&
      revision.conversation_id &&
      readerId &&
      revision.actor === readerId ? (
        <Button variant="link" size="text" className="self-start" asChild>
          <Link to={`/c/${revision.conversation_id}`}>
            {t(`${KEY}.openChat`)}
          </Link>
        </Button>
      ) : null;
    if (mode === 'deleted') {
      return (
        <>
          {chat}
          <section className="flex flex-col gap-2">
            <SectionHeader as="h4" size="xs" title={t(`${KEY}.lastText`)} />
            <div className={diffBox}>{version.value}</div>
          </section>
        </>
      );
    }
    // Deleted since it was read: nothing to compare with, so the version's
    // text, and where a restore brings the page back (its path then).
    if (pageDeleted) {
      return (
        <>
          <Alert variant="warning">
            <AlertDescription>
              {t(`${KEY}.pageDeleted`, { path: revision.path, ...noEscape })}
            </AlertDescription>
          </Alert>
          {chat}
          <section className="flex flex-col gap-2">
            <SectionHeader as="h4" size="xs" title={t(`${KEY}.versionText`)} />
            <div className={diffBox} data-testid="wiki-version-text">
              {version.value}
            </div>
          </section>
        </>
      );
    }
    const changedLine = changedNotice ? (
      <Alert variant="warning">
        <AlertDescription>{t(`${KEY}.pageChanged`)}</AlertDescription>
      </Alert>
    ) : null;
    const titleLine = titleChanged ? (
      <p className="text-sm">
        {t(`${KEY}.titleChange`, {
          title: versionTitle,
          current: pageLabel,
          ...noEscape,
        })}
      </p>
    ) : null;
    if (changes === 0) {
      return (
        <>
          {changedLine}
          {chat}
          {titleLine}
          <p className="text-muted-foreground text-sm">
            {titleChanged ? t(`${KEY}.sameText`) : t(`${KEY}.noChanges`)}
          </p>
        </>
      );
    }
    // Too many or too different lines to mark: the version's own text, not
    // the whole page struck through and added back as "1 change".
    if (diff?.whole) {
      return (
        <>
          {changedLine}
          {chat}
          {titleLine}
          <Alert variant="info" role="note">
            <AlertDescription>{t(`${KEY}.tooDifferent`)}</AlertDescription>
          </Alert>
          <section className="flex flex-col gap-2">
            <SectionHeader as="h4" size="xs" title={t(`${KEY}.versionText`)} />
            <div className={diffBox} data-testid="wiki-version-text">
              {version.value}
            </div>
          </section>
        </>
      );
    }
    return (
      <>
        {changedLine}
        {chat}
        {titleLine}
        <section className="flex flex-col gap-2">
          <SectionHeader
            as="h4"
            size="xs"
            title={t(`${KEY}.changesSince`)}
            count={changes}
          />
          <p className="text-muted-foreground text-xs">
            <Trans
              t={t}
              i18nKey={`${KEY}.legend`}
              components={{
                del: <del className="line-through" />,
                ins: (
                  <ins className="bg-secondary text-foreground rounded-sm no-underline" />
                ),
              }}
            />
          </p>
          <div
            role="region"
            aria-label={t(`${KEY}.changesSince`)}
            tabIndex={0}
            className={diffBox}
            data-testid="wiki-version-diff"
          >
            {parts.map((part, index) =>
              part.kind === 'same' ? (
                <span key={index}>{part.text}</span>
              ) : part.kind === 'del' ? (
                <del key={index} className="text-muted-foreground line-through">
                  <span className="sr-only">{t(`${KEY}.removedText`)}</span>
                  {part.text}
                </del>
              ) : (
                <ins
                  key={index}
                  className="bg-secondary text-foreground rounded-sm no-underline"
                >
                  <span className="sr-only">{t(`${KEY}.addedText`)}</span>
                  {part.text}
                </ins>
              ),
            )}
          </div>
        </section>
      </>
    );
  };

  const canRestore =
    canEdit &&
    !!selected &&
    version.state === 'ready' &&
    (mode === 'deleted' || pageDeleted || changes > 0 || titleChanged);

  const listHeader =
    mode === 'deleted' ? (
      <PanelHeader
        title={t(`${KEY}.deletedTitle`)}
        description={t(`${KEY}.deletedDescription`)}
      />
    ) : (
      <PanelHeader
        title={t(`${KEY}.title`)}
        description={
          <>
            {pageLabel} ·{' '}
            <span className="font-mono text-xs wrap-anywhere">
              {page?.path}
            </span>
          </>
        }
      />
    );

  const versionHeader = (revision: WikiRevisionNode) => (
    <PanelHeader
      onBack={() => setSelected(null)}
      title={
        mode === 'deleted'
          ? wikiPageLabel(revision, homeLabel)
          : t(`${KEY}.versionTitle`, { version: revision.version })
      }
      description={[
        mode === 'deleted' ? revision.path : null,
        label(revision),
        when(revision),
      ]
        .filter(Boolean)
        .join(' · ')}
    />
  );

  return (
    <>
      <SidePanel open={open} onOpenChange={onOpenChange}>
        {selected ? versionHeader(selected) : listHeader}
        <PanelBody>
          {selected ? (
            renderVersion(selected)
          ) : (
            <>
              {/* Said once the list is read again: while it loads that is not
                  yet so, and beside a failed read it is not so at all. */}
              {deletedNotice && list.state === 'ready' ? (
                <Alert variant="warning">
                  <AlertDescription>
                    {t(`${KEY}.${deletedNotice}`)}
                  </AlertDescription>
                </Alert>
              ) : null}
              {renderList()}
            </>
          )}
        </PanelBody>
        {canRestore ? (
          <PanelFooter>
            <Button
              type="button"
              shape="pill"
              size="lg"
              onClick={() => setConfirming(true)}
            >
              <RotateCcw />
              {t(`${KEY}.restore`)}
            </Button>
          </PanelFooter>
        ) : null}
      </SidePanel>
      {selected ? (
        <ConfirmationModal
          modalState={confirming ? 'ACTIVE' : 'INACTIVE'}
          setModalState={(state) => setConfirming(state === 'ACTIVE')}
          message={
            mode === 'deleted'
              ? t(`${KEY}.confirmDeletedTitle`, {
                  title: wikiPageLabel(selected, homeLabel),
                  ...noEscape,
                })
              : t(`${KEY}.confirmTitle`, {
                  version: selected.version,
                  title: pageLabel,
                  ...noEscape,
                })
          }
          description={
            mode === 'deleted' || pageDeleted
              ? t(`${KEY}.confirmDeletedDescription`, {
                  path: selected.path,
                  ...noEscape,
                })
              : t(`${KEY}.confirmDescription`)
          }
          submitLabel={t(`${KEY}.confirmSubmit`)}
          handleSubmit={restore}
          error={restoreError}
        />
      ) : null}
    </>
  );
}
