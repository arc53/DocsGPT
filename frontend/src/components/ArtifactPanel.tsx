import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { MessageSquareText } from 'lucide-react';
import ReactMarkdown from 'react-markdown';
import { useSelector } from 'react-redux';
import remarkGfm from 'remark-gfm';

import { markdownCode, markdownHeadings, markdownTables } from '@/lib/markdown';
import { cn } from '@/lib/utils';

import userService from '../api/services/userService';
import { artifactKind } from '../conversation/artifactCards';
import { useDarkTheme } from '../hooks';
import { selectToken } from '../preferences/preferenceSlice';
import { useArtifactKindLabel } from './ArtifactCard';
import { isDocumentArtifact, type DocumentArtifact } from './artifactViewUtils';
import CopyButton from './CopyButton';
import DocumentArtifactView from './DocumentArtifactView';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { CodeBlock } from './ui/code-block';
import { PanelBody, PanelHeader, useOptionalSidePanel } from './ui/side-panel';

type TodoItem = {
  todo_id: number;
  title: string;
  status: 'open' | 'completed';
  created_at: string | null;
  updated_at: string | null;
};

type TodoArtifactData = {
  items: TodoItem[];
  total_count: number;
  open_count: number;
  completed_count: number;
};

type NoteArtifactData = {
  content: string;
  line_count: number;
  updated_at: string | null;
};

type ArtifactData =
  | { artifact_type: 'todo_list'; data: TodoArtifactData }
  | { artifact_type: 'note'; data: NoteArtifactData }
  | { artifact_type: 'memory'; data: Record<string, unknown> };

type ArtifactPanelProps = {
  artifactId: string | null;
  toolName?: string;
  /** The version to show first (the one its card names); else the current one. */
  version?: number;
  conversationId: string | null;
  /** Back to where it was opened from: an answer's files, or the preview's run. */
  onBack?: () => void;
  /** The Back arrow's name; "Back to files" by default. */
  backLabel?: string;
  /** The turn whose tool call produced an artifact version, or null. */
  promptIndexForVersion?: (
    artifactId: string,
    version: number,
  ) => number | null;
  /** Scrolls the chat to that turn's prompt. */
  onScrollToPrompt?: (index: number) => void;
};

const ARTIFACT_TITLE_KEY_BY_TYPE: Record<
  ArtifactData['artifact_type'],
  string
> = {
  todo_list: 'components.artifact.types.todoList',
  note: 'components.artifact.types.note',
  memory: 'components.artifact.types.memory',
};

function getArtifactTitle(
  t: TFunction,
  artifact: ArtifactData | null,
  toolName?: string,
) {
  if (artifact) {
    const key = ARTIFACT_TITLE_KEY_BY_TYPE[artifact.artifact_type];
    return key ? t(key) : t('components.artifact.fallbackTitle');
  }

  const formattedToolName = (toolName ?? '')
    .replace(/_/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/\b\w/g, (c) => c.toUpperCase());

  return formattedToolName || t('components.artifact.fallbackTitle');
}

function TodoListView({ data }: { data: TodoArtifactData }) {
  const { t } = useTranslation();
  return (
    <div className="flex h-full w-full flex-col overflow-hidden">
      <div className="mb-4 flex items-center justify-end">
        <div className="flex gap-2 text-xs">
          <Badge variant="success">
            {t('components.artifact.todo.done', {
              count: data.completed_count,
            })}
          </Badge>
          <Badge variant="info">
            {t('components.artifact.todo.open', { count: data.open_count })}
          </Badge>
        </div>
      </div>
      <div className="flex-1 overflow-y-auto">
        {data.items.length === 0 ? (
          <EmptyState
            size="sm"
            illustration="none"
            title={t('components.artifact.todo.empty')}
            className="h-full"
          />
        ) : (
          <ul className="space-y-2">
            {data.items.map((item, index) => (
              <li
                key={`${item.todo_id}-${index}`}
                className={cn(
                  'flex items-start gap-3 rounded-lg border p-3',
                  item.status === 'completed'
                    ? 'border-success/50'
                    : 'border-border',
                )}
              >
                <span
                  className={cn(
                    'mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border-2',
                    item.status === 'completed'
                      ? 'border-success bg-success text-success-foreground'
                      : 'border-input',
                  )}
                >
                  {item.status === 'completed' && (
                    <svg
                      className="size-3"
                      fill="none"
                      viewBox="0 0 24 24"
                      stroke="currentColor"
                    >
                      <path
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        strokeWidth={3}
                        d="M5 13l4 4L19 7"
                      />
                    </svg>
                  )}
                </span>
                <div className="flex-1">
                  <p
                    className={cn(
                      'text-sm',
                      item.status === 'completed'
                        ? 'text-muted-foreground line-through'
                        : 'text-foreground',
                    )}
                  >
                    {item.title}
                  </p>
                  <p className="text-muted-foreground mt-1 text-xs">
                    #{item.todo_id}
                  </p>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function NoteView({ data }: { data: NoteArtifactData }) {
  const { t } = useTranslation();
  const [isDarkTheme] = useDarkTheme();

  return (
    <div className="flex h-full w-full flex-col overflow-hidden">
      <div className="mb-4 flex items-center justify-end">
        <div className="flex items-center gap-2">
          <span className="text-muted-foreground text-xs">
            {t('components.artifact.note.lines', { count: data.line_count })}
          </span>
          <CopyButton textToCopy={data.content || ''} side="bottom" />
        </div>
      </div>
      <div className="flex-1 overflow-y-auto p-4">
        {data.content ? (
          <div className="text-foreground flex flex-col gap-3 text-sm leading-normal wrap-break-word whitespace-pre-wrap">
            <ReactMarkdown
              remarkPlugins={[remarkGfm]}
              components={{
                ...markdownHeadings,
                ...markdownTables,
                ...markdownCode({ surface: 'muted', isDarkTheme }),
                ul({ children }) {
                  return (
                    <ul className="list-inside list-disc pl-4 whitespace-normal">
                      {children}
                    </ul>
                  );
                },
                ol({ children }) {
                  return (
                    <ol className="list-inside list-decimal pl-4 whitespace-normal">
                      {children}
                    </ol>
                  );
                },
                a({ children, href }) {
                  return (
                    <Button variant="link" size="text" asChild>
                      <a href={href} target="_blank" rel="noopener noreferrer">
                        {children}
                      </a>
                    </Button>
                  );
                },
                p({ children }) {
                  return <p className="whitespace-pre-wrap">{children}</p>;
                },
                blockquote({ children }) {
                  return (
                    <blockquote className="border-border border-l-4 pl-4 italic">
                      {children}
                    </blockquote>
                  );
                },
              }}
            >
              {data.content}
            </ReactMarkdown>
          </div>
        ) : (
          <EmptyState
            size="sm"
            illustration="none"
            title={t('components.artifact.note.empty')}
            className="h-full"
          />
        )}
      </div>
    </div>
  );
}

/**
 * Content read alongside the chat (notes, todos, files): the header and body
 * of the chat's docked side panel (DESIGN.md "Side panels"). Render it inside
 * a SidePanel; the content owns its scroller.
 */
export default function ArtifactPanel({
  artifactId,
  toolName,
  version,
  conversationId,
  onBack,
  backLabel,
  promptIndexForVersion,
  onScrollToPrompt,
}: ArtifactPanelProps) {
  const lastSuccessfulTodoArtifactIdRef = React.useRef<string | null>(null);
  const currentFetchIdRef = React.useRef<string | null>(null);
  const panel = useOptionalSidePanel();
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [artifact, setArtifact] = useState<ArtifactData | null>(null);
  const [documentArtifact, setDocumentArtifact] =
    useState<DocumentArtifact | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshNonce, setRefreshNonce] = useState(0);
  // After a restore the view remounts on the new current version, not on
  // the version the card named.
  const [followCurrent, setFollowCurrent] = useState(false);
  const [shownVersion, setShownVersion] = useState<number | null>(null);
  const [effectiveArtifactId, setEffectiveArtifactId] = useState<string | null>(
    artifactId,
  );

  const title =
    documentArtifact?.title || getArtifactTitle(t, artifact, toolName);
  const kindLabel = useArtifactKindLabel();
  // A file names its kind under the title, as its card does.
  const currentRow = documentArtifact?.versions.find(
    (v) => v.version === documentArtifact.current_version,
  );
  const documentKind = documentArtifact
    ? artifactKind({
        filename: currentRow?.filename,
        mimeType: currentRow?.mime_type,
      })
    : null;
  const promptIndex =
    documentArtifact && shownVersion !== null && promptIndexForVersion
      ? promptIndexForVersion(documentArtifact.id, shownVersion)
      : null;
  const cancelShrink = panel?.expand?.cancelShrink;
  // A jump waits for the shrink to settle. Closing the panel, or swapping
  // the artifact or version under it, means that prompt is no longer the
  // one the panel is about: drop the pending jump rather than fire it.
  useEffect(() => {
    if (!cancelShrink) return;
    return () => cancelShrink();
  }, [cancelShrink, promptIndex, artifactId]);

  // Reset last successful todo artifact ID when conversation changes
  useEffect(() => {
    lastSuccessfulTodoArtifactIdRef.current = null;
  }, [conversationId]);

  // Reset effectiveArtifactId when artifactId changes
  useEffect(() => {
    setEffectiveArtifactId(artifactId);
  }, [artifactId]);

  // Fetch artifact when effectiveArtifactId changes
  useEffect(() => {
    if (!effectiveArtifactId) {
      setArtifact(null);
      setDocumentArtifact(null);
      setError(null);
      setLoading(false);
      currentFetchIdRef.current = null;
      return;
    }

    // Generate a unique ID for this fetch
    const artifactIdToFetch = effectiveArtifactId;
    const fetchId = `${artifactIdToFetch}-${Date.now()}`;
    currentFetchIdRef.current = fetchId;

    setLoading(true);
    setError(null);

    // Document/file artifacts live behind the generalized /api/artifacts/<id>
    // endpoint; notes/todos behind the legacy /api/artifact/<id>. Try the
    // document path first and fall back to the legacy flow on a non-document
    // shape so a single id resolves cleanly either way.
    userService
      .getDocumentArtifact(artifactIdToFetch, token)
      .then(async (res: Response) => {
        if (currentFetchIdRef.current !== fetchId) return true;
        if (!res.ok) return false;
        let data: any;
        try {
          data = await res.json();
        } catch {
          data = null;
        }
        if (currentFetchIdRef.current !== fetchId) return true;
        if (data?.success && isDocumentArtifact(data.artifact)) {
          setDocumentArtifact(data.artifact);
          setArtifact(null);
          setLoading(false);
          return true;
        }
        return false;
      })
      .catch(() => false)
      .then((handled) => {
        if (handled) return;
        if (currentFetchIdRef.current !== fetchId) return;
        setDocumentArtifact(null);
        fetchLegacyArtifact(fetchId);
      });

    // Legacy notes/todo fetch (unchanged behavior).
    function fetchLegacyArtifact(fetchId: string) {
      userService
        .getArtifact(artifactIdToFetch, token)
        .then(async (res: any) => {
          // Ignore if this is not the current fetch
          if (currentFetchIdRef.current !== fetchId) return;

          const isResponseLike = res && typeof res.json === 'function';
          const status = isResponseLike ? res.status : undefined;
          const ok = isResponseLike ? Boolean(res.ok) : true;

          let data: any = res;
          if (isResponseLike) {
            try {
              data = await res.json();
            } catch {
              data = null;
            }
          }

          // Check again after async operation
          if (currentFetchIdRef.current !== fetchId) return;

          if (ok && data?.success && data?.artifact) {
            setArtifact(data.artifact);
            // Remember the last successful todo artifact id so we can fallback if a newer id 404s.
            if (data.artifact?.artifact_type === 'todo_list') {
              lastSuccessfulTodoArtifactIdRef.current = effectiveArtifactId;
            }
            setLoading(false);
            return;
          }

          const isTodoTool = (toolName ?? '').toLowerCase().includes('todo');

          // If the latest todo artifact id is missing (404), fall back to the last known good one
          // so the backend can still resolve `tool_id` for the todo list.
          if (
            status === 404 &&
            isTodoTool &&
            lastSuccessfulTodoArtifactIdRef.current &&
            lastSuccessfulTodoArtifactIdRef.current !== effectiveArtifactId
          ) {
            // Update effectiveArtifactId to trigger a new fetch with the fallback id
            setEffectiveArtifactId(lastSuccessfulTodoArtifactIdRef.current);
            setLoading(false);
            return;
          }

          // Ensure we show a visible error state instead of rendering nothing.
          const message =
            data?.message ||
            (status === 404 ? t('components.artifact.notFound') : null) ||
            t('components.artifact.loadFailed');
          setError(message);
          setLoading(false);
        })
        .catch(() => {
          // Ignore if this is not the current fetch
          if (currentFetchIdRef.current !== fetchId) return;
          setError(t('components.artifact.fetchFailed'));
          setLoading(false);
        });
    }
  }, [effectiveArtifactId, token, toolName, conversationId, refreshNonce]);

  const renderContent = () => {
    if (loading) {
      return <LoadingState fill="parent" />;
    }
    if (error) {
      return (
        <EmptyState
          tone="destructive"
          size="sm"
          illustration="none"
          title={error}
          className="h-full"
          onRetry={() => setRefreshNonce((n) => n + 1)}
        />
      );
    }
    if (documentArtifact) {
      return (
        <DocumentArtifactView
          artifact={documentArtifact}
          initialVersion={followCurrent ? undefined : version}
          onRefresh={() => {
            setFollowCurrent(true);
            setRefreshNonce((n) => n + 1);
          }}
          onVersionChange={setShownVersion}
        />
      );
    }
    // Avoid rendering an empty panel if the artifact couldn't be loaded for any reason.
    if (!artifact) {
      return (
        <EmptyState
          size="sm"
          illustration="none"
          title={t('components.artifact.notFound')}
          className="h-full"
        />
      );
    }
    switch (artifact.artifact_type) {
      case 'todo_list':
        return <TodoListView data={artifact.data} />;
      case 'note':
        return <NoteView data={artifact.data} />;
      default:
        return (
          <CodeBlock maxHeight="parent" className="max-h-full">
            {JSON.stringify(artifact, null, 2)}
          </CodeBlock>
        );
    }
  };

  return (
    <>
      <PanelHeader
        title={title || t('components.artifact.preview')}
        description={documentKind ? kindLabel(documentKind) : undefined}
        actions={
          promptIndex !== null && onScrollToPrompt && !loading && !error ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => {
                const jump = () => onScrollToPrompt(promptIndex);
                if (panel?.expand) panel.expand.shrink(jump);
                else jump();
              }}
            >
              <MessageSquareText />
              {t('components.artifact.scrollToPrompt')}
            </Button>
          ) : undefined
        }
        onBack={onBack}
        backLabel={
          onBack
            ? (backLabel ?? t('conversation.artifacts.backToList'))
            : undefined
        }
      />
      <PanelBody scroll={false}>{renderContent()}</PanelBody>
    </>
  );
}
