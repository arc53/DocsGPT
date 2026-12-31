import { ACTIONS } from '@/components/ui/actions';
import copy from 'copy-to-clipboard';
import {
  ArchiveRestore,
  BookOpen,
  Copy,
  FileText,
  History,
} from 'lucide-react';
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import userService from '../api/services/userService';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import { formatCount, formatRelative } from '../utils/dateTimeUtils';
import { decodeJwtPayload } from '../utils/jwtUtils';
import SourceMarkdown from './SourceMarkdown';
import WikiHistoryPanel from './WikiHistoryPanel';
import PathHeader from './tree/PathHeader';
import ReaderPanel from './tree/ReaderPanel';
import SourceEditSheet from './tree/SourceEditSheet';
import SourceNavigator from './tree/SourceNavigator';
import { Alert, AlertDescription } from './ui/alert';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { ActionMenu } from './ui/dropdown-menu';
import { EmptyState } from './ui/empty-state';
import { Skeleton } from './ui/skeleton';
import {
  WikiPageNode,
  buildWikiNavigator,
  embedStatusKey,
  findWikiPage,
  stampWho,
  saveWikiPage,
  wikiLinkTarget,
} from './wikiViewerUtils';

interface WikiViewerProps {
  docId: string;
  sourceName: string;
  canEdit?: boolean;
  onBackToDocuments: () => void;
  /** Extra header control, right-aligned in the title row. */
  headerAction?: React.ReactNode;
  /** The source's ⋯, last in the title row. */
  headerMenu?: React.ReactNode;
  /** The page to open first, when it exists (a citation opened in Knowledge). */
  initialPath?: string;
}

type EditError = {
  kind: 'conflict' | 'deleted' | 'forbidden' | 'tooLarge' | 'failed';
} | null;

/** How often, and how many times, a page being indexed is asked for its status. */
const INDEX_POLL_MS = 3000;
const INDEX_POLL_LIMIT = 40;

/** Bars in the reader body while a page loads. */
function ReaderBars() {
  return (
    <div className="flex flex-col gap-3" data-testid="wiki-reader-loading">
      <Skeleton className="h-6 w-1/3" />
      <Skeleton className="h-4 w-full" />
      <Skeleton className="h-4 w-11/12" />
      <Skeleton className="h-4 w-4/5" />
    </div>
  );
}

const WikiViewer: React.FC<WikiViewerProps> = ({
  docId,
  sourceName,
  canEdit = false,
  onBackToDocuments,
  headerAction,
  headerMenu,
  initialPath,
}) => {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const currentUserSub = token
    ? ((decodeJwtPayload(token)?.sub as string | undefined) ?? null)
    : null;

  const [pages, setPages] = useState<WikiPageNode[]>([]);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [page, setPage] = useState<WikiPageNode | null>(null);
  const [content, setContent] = useState<string>('');
  const [loadingPages, setLoadingPages] = useState(true);
  const [pagesFailed, setPagesFailed] = useState(false);
  const [pagesAttempt, setPagesAttempt] = useState(0);
  const [loadingContent, setLoadingContent] = useState(false);
  const [contentFailed, setContentFailed] = useState(false);
  const [contentAttempt, setContentAttempt] = useState(0);

  const [editorOpen, setEditorOpen] = useState(false);
  const [draft, setDraft] = useState<string>('');
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState<EditError>(null);
  // The history panel: the open page's versions, or the wiki's deleted
  // pages. The mode outlives a close, so the panel keeps its content as it
  // slides out.
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyMode, setHistoryMode] = useState<'page' | 'deleted'>('page');
  const openHistory = (mode: 'page' | 'deleted') => {
    setHistoryMode(mode);
    setHistoryOpen(true);
  };

  // The loads read the token through a ref: a refresh (setToken during SSE
  // 401 recovery) is the same user, so it must not refetch, and above all not
  // reset the page and close an open editor with its draft.
  const tokenRef = useRef(token);
  tokenRef.current = token;
  // A path whose page a refresh already read in place: opening it must not
  // load it again behind a loading state.
  const refreshedPath = useRef<string | null>(null);
  // The open page as of now, for answers that land after another was opened.
  const selectedPathRef = useRef(selectedPath);
  selectedPathRef.current = selectedPath;

  useEffect(() => {
    let cancelled = false;
    setLoadingPages(true);
    setPagesFailed(false);
    userService
      .getWikiPages(docId, tokenRef.current)
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data) => {
        if (cancelled) return;
        const list: WikiPageNode[] = data?.pages ?? [];
        setPages(list);
        // The cited page opens first, else the first page.
        const wanted = initialPath
          ? findWikiPage(list, initialPath)
          : undefined;
        setSelectedPath((prev) =>
          prev && list.some((p) => p.path === prev)
            ? prev
            : ((wanted ?? list[0])?.path ?? null),
        );
      })
      .catch((error) => {
        console.error('Error loading wiki pages:', error);
        if (!cancelled) setPagesFailed(true);
      })
      .finally(() => {
        if (!cancelled) setLoadingPages(false);
      });
    return () => {
      cancelled = true;
    };
  }, [docId, pagesAttempt]);

  useEffect(() => {
    if (selectedPath && selectedPath === refreshedPath.current) {
      refreshedPath.current = null;
      return;
    }
    setEditorOpen(false);
    setEditError(null);
    setContentFailed(false);
    // Drop the last page before the next loads, so a failed load never shows
    // its stamp (editor, version) or its text under the new path.
    setPage(null);
    setContent('');
    if (!selectedPath) return;
    let cancelled = false;
    setLoadingContent(true);
    userService
      .getWikiPage(docId, selectedPath, tokenRef.current)
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data) => {
        if (cancelled) return;
        const node: WikiPageNode | null = data?.page ?? null;
        setPage(node);
        setContent((data?.page?.content as string) ?? '');
      })
      .catch((error) => {
        console.error('Error loading wiki page:', error);
        if (!cancelled) setContentFailed(true);
      })
      .finally(() => {
        if (!cancelled) setLoadingContent(false);
      });
    return () => {
      cancelled = true;
    };
  }, [docId, selectedPath, contentAttempt]);

  // A saved page is indexed in the background: while it is pending, ask again
  // now and then and take only its status, so the "indexing" stamp clears
  // without touching the text shown or an open editor's draft.
  const indexingVersion =
    page?.embed_status === 'pending' ? page.version : undefined;
  useEffect(() => {
    if (!selectedPath || indexingVersion === undefined) return;
    let cancelled = false;
    let polls = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // The signal keeps a poll's GET to itself: the API client shares an
    // identical GET still out only when it has none, and a reload after a
    // restore or a refused write must not get the text from before it.
    const controller = new AbortController();
    const poll = () => {
      timer = setTimeout(async () => {
        polls += 1;
        try {
          const response = await userService.getWikiPage(
            docId,
            selectedPath,
            tokenRef.current,
            controller.signal,
          );
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const data = await response.json();
          if (cancelled) return;
          const fresh: WikiPageNode | null = data?.page ?? null;
          // Changed again since: its status isn't this version's.
          if (!fresh || fresh.version !== indexingVersion) return;
          if (fresh.embed_status !== 'pending') {
            setPage((current) =>
              current?.version === indexingVersion
                ? { ...current, embed_status: fresh.embed_status }
                : current,
            );
            return;
          }
        } catch (error) {
          if (cancelled) return;
          console.error('Error refreshing wiki page status:', error);
        }
        if (!cancelled && polls < INDEX_POLL_LIMIT) poll();
      }, INDEX_POLL_MS);
    };
    poll();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      controller.abort();
    };
  }, [docId, selectedPath, indexingVersion]);

  const homeLabel = t('settings.sources.wiki.home');
  const navigatorNodes = useMemo(
    () => buildWikiNavigator(pages, homeLabel),
    [pages, homeLabel],
  );
  const totalTokens = useMemo(
    () => pages.reduce((sum, p) => sum + (p.token_count ?? 0), 0),
    [pages],
  );

  const startEditing = () => {
    setDraft(content);
    setEditError(null);
    setEditorOpen(true);
  };

  const closeEditor = () => {
    setEditorOpen(false);
    setEditError(null);
  };

  const handleSave = async () => {
    if (!selectedPath) return;
    setSaving(true);
    setEditError(null);
    try {
      const outcome = await saveWikiPage(
        userService,
        docId,
        selectedPath,
        draft,
        page?.version,
        token,
      );
      switch (outcome.status) {
        case 'saved':
          if (outcome.page) {
            const saved = outcome.page;
            setPage(saved);
            // The list feeds the byline's token total and the navigator's
            // labels; keep its entry in step (the list carries no content).
            setPages((list) =>
              list.map((p) =>
                p.path === selectedPath
                  ? { ...p, ...saved, content: p.content }
                  : p,
              ),
            );
          }
          setContent(draft);
          setEditorOpen(false);
          break;
        case 'conflict':
          if (outcome.page) {
            setPage(outcome.page);
            setContent(outcome.page.content ?? '');
          }
          setEditError({ kind: 'conflict' });
          break;
        case 'deleted': {
          // Gone from its path: a page renamed meanwhile is found by its id
          // and opened at its new path, a change like any other, so the
          // draft is not saved as a new page at the old one. A page really
          // deleted reads as version 0: saving again creates it anew, and
          // version 0 is create-only, so a page someone recreated meanwhile
          // comes back as a conflict.
          const now = await refreshPage();
          setEditError({
            kind:
              now === 'changed'
                ? 'conflict'
                : now === 'deleted'
                  ? 'deleted'
                  : 'failed',
          });
          break;
        }
        case 'forbidden':
          setEditError({ kind: 'forbidden' });
          break;
        case 'tooLarge':
          setEditError({ kind: 'tooLarge' });
          break;
        default:
          setEditError({ kind: 'failed' });
      }
    } catch (error) {
      console.error('Error saving wiki page:', error);
      setEditError({ kind: 'failed' });
    } finally {
      setSaving(false);
    }
  };

  // A restore or a save refused as stale: read the open page again in place
  // (no loading state, so the history panel keeps the version it shows), so
  // its diff and the next write go against the latest text and version. A page
  // renamed since is found by its id and opened at its new path; one gone
  // since reads as deleted (version 0), which a restore brings back.
  const refreshPage = async (): Promise<'changed' | 'deleted' | 'failed'> => {
    const path = selectedPath;
    if (!path) return 'failed';
    const pageId = page?.id;
    try {
      let response = await userService.getWikiPage(
        docId,
        path,
        tokenRef.current,
      );
      let moved: { list: WikiPageNode[]; path: string } | null = null;
      if (response.status === 404 && pageId) {
        const listed = await userService.getWikiPages(docId, tokenRef.current);
        if (!listed.ok) throw new Error(`HTTP ${listed.status}`);
        const list: WikiPageNode[] = (await listed.json())?.pages ?? [];
        const renamed = list.find((p) => p.id === pageId);
        if (renamed && renamed.path !== path) {
          moved = { list, path: renamed.path };
          response = await userService.getWikiPage(
            docId,
            renamed.path,
            tokenRef.current,
          );
        }
      }
      // Another page was opened meanwhile: this answer is not about it.
      if (selectedPathRef.current !== path) return 'failed';
      if (response.status === 404) {
        setPage((current) => (current ? { ...current, version: 0 } : current));
        return 'deleted';
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      const fresh: WikiPageNode | null = data?.page ?? null;
      if (!fresh || selectedPathRef.current !== path) return 'failed';
      if (moved) {
        setPages(moved.list);
        refreshedPath.current = moved.path;
        setSelectedPath(moved.path);
      }
      setPage(fresh);
      setContent(fresh.content ?? '');
      return 'changed';
    } catch (error) {
      console.error('Error reloading wiki page:', error);
      return 'failed';
    }
  };

  // A restore is a new write: reload the page (and, for a page that comes
  // back, the list it comes back to), then open it where the restore put it.
  // A page deleted under the reader can come back at an older path (a
  // version from before a rename), so its path is the one the restore gave.
  const handleRestored = (restored: WikiPageNode) => {
    const recreated =
      historyMode === 'deleted' ||
      page?.version === 0 ||
      (!!restored.path && restored.path !== selectedPath);
    if (recreated) {
      setSelectedPath(restored.path);
      setPagesAttempt((n) => n + 1);
      setContentAttempt((n) => n + 1);
    } else {
      setPages((list) =>
        list.map((p) =>
          p.path === restored.path
            ? { ...p, ...restored, content: p.content }
            : p,
        ),
      );
      setContentAttempt((n) => n + 1);
    }
    dispatch(
      showActionToast({
        variant: 'success',
        message: t('settings.sources.wiki.history.restoredToast'),
      }),
    );
  };

  const stamp = (): string | null => {
    if (!page) return null;
    const who = stampWho(page, currentUserSub, t);
    const when = formatRelative(page.updated_at);
    // A converted page's stamp says so on its own: no one edited it yet.
    const parts = [
      page.updated_via === 'conversion'
        ? who
        : t('settings.sources.wiki.stamp.editedBy', {
            who,
            interpolation: { escapeValue: false },
          }),
    ];
    if (when) parts.push(when);
    // Version 0 is a deleted page the next save recreates.
    if (page.version) {
      parts.push(
        t('settings.sources.wiki.stamp.version', { version: page.version }),
      );
    }
    const indexed = embedStatusKey(page.embed_status);
    if (indexed) parts.push(t(`settings.sources.wiki.stamp.${indexed}`));
    return parts.join(' · ');
  };

  const explainer = canEdit
    ? t('settings.sources.wiki.explainerEditable')
    : t('settings.sources.wiki.explainer');
  const byline = loadingPages
    ? explainer
    : `${t('settings.sources.wiki.byline', {
        count: pages.length,
        pages: formatCount(pages.length),
        tokens: formatCount(totalTokens),
      })} · ${explainer}`;

  const renderEditError = () => {
    if (!editError) return null;
    if (editError.kind === 'conflict' || editError.kind === 'deleted') {
      return (
        <Alert variant="warning">
          <AlertDescription>
            {editError.kind === 'deleted'
              ? t('settings.sources.wiki.deleted')
              : t('settings.sources.wiki.conflict')}
          </AlertDescription>
        </Alert>
      );
    }
    return (
      <Alert variant="destructive">
        <AlertDescription>
          {editError.kind === 'forbidden'
            ? t('settings.sources.wiki.forbidden')
            : editError.kind === 'tooLarge'
              ? t('settings.sources.wiki.tooLarge')
              : t('settings.sources.wiki.saveFailed')}
        </AlertDescription>
      </Alert>
    );
  };

  // The chunk reader's actions: Edit (editors only), then the toolbar ⋯.
  const readerActions =
    loadingContent || contentFailed ? null : (
      <>
        {canEdit ? (
          <Button
            place="row"
            type="button"
            variant="outline"
            onClick={startEditing}
          >
            <ACTIONS.edit.icon />
            {t('settings.sources.wiki.edit')}
          </Button>
        ) : null}
        <ActionMenu
          size="panel"
          triggerLabel={t('settings.sources.menuAlt')}
          options={[
            {
              icon: Copy,
              label: t('settings.sources.copyText'),
              onClick: () => {
                copy(content);
                dispatch(
                  showActionToast({
                    variant: 'success',
                    message: t('conversation.copied'),
                  }),
                );
              },
            },
            {
              icon: History,
              label: t('settings.sources.wiki.history.menu'),
              onClick: () => openHistory('page'),
            },
            // The deleted pages are for editors: the API refuses them to a viewer.
            ...(canEdit
              ? [
                  {
                    icon: ArchiveRestore,
                    label: t('settings.sources.wiki.history.deletedMenu'),
                    onClick: () => openHistory('deleted'),
                  },
                ]
              : []),
          ]}
        />
      </>
    );

  const readerMeta = selectedPath ? (
    <>
      <span className="font-mono wrap-anywhere">{selectedPath}</span>
      {!loadingContent && !contentFailed && stamp() ? (
        <span>{stamp()}</span>
      ) : null}
    </>
  ) : null;

  // A link to another page of this wiki opens it here; one to a page the
  // wiki does not have reads as text. Web links open in a new tab.
  const resolveLink = useCallback(
    (href: string) => {
      const target = wikiLinkTarget(href, selectedPath ?? '');
      if (target === null) return null;
      const linked = findWikiPage(pages, target);
      return linked ? { onOpen: () => setSelectedPath(linked.path) } : 'text';
    },
    [pages, selectedPath],
  );

  const readerBody = () => {
    if (loadingContent) return <ReaderBars />;
    if (contentFailed) {
      return (
        <EmptyState
          size="xs"
          tone="destructive"
          illustration="none"
          title={t('settings.sources.wiki.pageLoadFailed')}
          onRetry={() => setContentAttempt((n) => n + 1)}
        />
      );
    }
    return <SourceMarkdown content={content} resolveLink={resolveLink} />;
  };

  const renderBody = () => {
    if (loadingPages) {
      return (
        <div
          className="flex flex-col gap-4 lg:flex-row lg:gap-6"
          data-testid="wiki-loading"
        >
          <div className="flex w-full shrink-0 flex-col gap-2 lg:w-64">
            <Skeleton className="h-9.5 w-full" />
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-5/6" />
            <Skeleton className="h-8 w-4/6" />
            <Skeleton className="h-8 w-5/6" />
          </div>
          <ReaderPanel
            className="min-w-0 flex-1"
            meta={<Skeleton className="h-3 w-40" />}
          >
            <ReaderBars />
          </ReaderPanel>
        </div>
      );
    }
    if (pagesFailed) {
      return (
        <EmptyState
          tone="destructive"
          illustration="none"
          title={t('settings.sources.wiki.loadFailed')}
          onRetry={() => setPagesAttempt((n) => n + 1)}
        />
      );
    }
    if (pages.length === 0) {
      return (
        <EmptyState
          size="xs"
          illustration="none"
          title={t('settings.sources.wiki.empty')}
          action={
            canEdit ? (
              <Button
                place="row"
                type="button"
                variant="outline"
                onClick={() => openHistory('deleted')}
              >
                <ArchiveRestore />
                {t('settings.sources.wiki.history.deletedMenu')}
              </Button>
            ) : undefined
          }
        />
      );
    }
    const reader = selectedPath ? (
      <ReaderPanel meta={readerMeta} actions={readerActions}>
        {readerBody()}
      </ReaderPanel>
    ) : (
      <EmptyState
        size="xs"
        illustration="none"
        title={t('settings.sources.wiki.selectPage')}
      />
    );
    // One page: nothing to choose between, so no navigator; the reader takes
    // the full width, as TreeBrowser does for a one-file source.
    if (pages.length === 1) return reader;
    return (
      <div className="flex flex-col gap-4 lg:flex-row lg:gap-6">
        <SourceNavigator
          nodes={navigatorNodes}
          selectedId={selectedPath}
          onSelect={(node) => {
            if (node.kind === 'leaf') setSelectedPath(node.id);
          }}
          filterLabel={t('settings.sources.wiki.filterPages')}
          emptyLabel={t('settings.sources.noResults')}
          title={t('settings.sources.wiki.pagesTitle')}
          folderMode="groups"
          leafIcon={FileText}
        />
        <div className="min-w-0 flex-1">{reader}</div>
      </div>
    );
  };

  return (
    <div className="flex flex-col gap-4">
      <PathHeader
        root={{
          label: t('settings.sources.label'),
          onSelect: onBackToDocuments,
        }}
        segments={[{ label: sourceName }]}
        badge={
          <Badge variant="neutral">
            <BookOpen />
            {t('settings.sources.wiki.badge')}
          </Badge>
        }
        byline={byline}
        actions={headerAction}
        menu={headerMenu}
      />
      {renderBody()}
      <WikiHistoryPanel
        open={historyOpen}
        onOpenChange={setHistoryOpen}
        mode={historyMode}
        docId={docId}
        canEdit={canEdit}
        readerId={currentUserSub ?? undefined}
        page={page}
        content={content}
        homeLabel={homeLabel}
        onRestored={handleRestored}
        onStale={refreshPage}
      />
      {canEdit && selectedPath ? (
        <SourceEditSheet
          open={editorOpen}
          onClose={closeEditor}
          title={t('settings.sources.wiki.editTitle')}
          description={
            page?.version
              ? `${selectedPath} · ${t('settings.sources.wiki.stamp.version', {
                  version: page.version,
                })}`
              : selectedPath
          }
          value={draft}
          onChange={setDraft}
          dirty={draft !== content}
          onSave={handleSave}
          saving={saving}
          saveLabel={t('settings.sources.wiki.save')}
          alert={renderEditError()}
          fieldLabel={t('modals.chunk.bodyText')}
          placeholder={t('settings.sources.wiki.editPlaceholder')}
        />
      ) : null}
    </div>
  );
};

export default WikiViewer;
