import { IconButton } from '@/components/ui/icon-button';
import { ActionMenu } from '@/components/ui/dropdown-menu';
import ConfirmationModal from '../modals/ConfirmationModal';
import { ACTIONS, ActionButton } from '@/components/ui/actions';
import { FileText, History } from 'lucide-react';
import {
  lazy,
  Suspense,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ComponentProps,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import type { FileKind } from '../filePreview/fileMessages';
import type FilePreviewComponent from '../filePreview/FilePreview';
import { selectToken } from '../preferences/preferenceSlice';
import MarkdownPreview from './MarkdownPreview';
import { renderMermaidDiagram } from './mermaidSecurity';
import { LoadingState } from '@/components/ui/loading-state';
import {
  buildPreviewDocument,
  bytesPreviewModeForMime,
  claimedFileKind,
  displayFilename,
  findCurrentVersion,
  formatBytes,
  isGenerated,
  previewModeForKind,
  sortVersionsDesc,
  triggerResponseDownload,
  type ArtifactVersion,
  type BytesPreviewMode,
  type DocumentArtifact,
} from './artifactViewUtils';
import { Alert, AlertDescription } from './ui/alert';
import { Button } from './ui/button';
import { CodeBlock } from './ui/code-block';
import { useArtifactBytes } from './useArtifactBytes';
import { cn } from '@/lib/utils';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from './ui/select';

type FilePreviewProps = ComponentProps<typeof FilePreviewComponent>;

/** Loaded with the first file, so the chat doesn't carry it. */
const FilePreview = lazy(() =>
  import('../filePreview/FilePreview').catch(() => ({ default: NoPreview })),
);

/** Stands in when the browser can't get that part of the app. */
function NoPreview({ renderCard, onKind }: FilePreviewProps) {
  const { t } = useTranslation();
  const report = useEffectEvent(onKind);
  useLayoutEffect(() => report(null), []);
  return renderCard(t('components.artifact.file.failed'));
}

/** The version on screen, for the panel around it. */
export type ShownVersion = {
  version: ArtifactVersion | null;
  /** A file that fills the panel and brings its own bar. */
  isEdgeToEdge: boolean;
  /** The preview may not look like the file does in its own program. */
  canDiffer: boolean;
};

function asPreviewString(spec: unknown): string {
  if (typeof spec === 'string') return spec;
  if (spec && typeof spec === 'object') {
    const rec = spec as Record<string, unknown>;
    for (const key of ['html', 'svg', 'content', 'source', 'code']) {
      if (typeof rec[key] === 'string') return rec[key] as string;
    }
  }
  return '';
}

function FramePreview({
  artifactKind,
  source,
}: {
  artifactKind: string;
  source: string;
}) {
  const { t } = useTranslation();
  const [rendered, setRendered] = useState<string | null>(null);
  const [renderError, setRenderError] = useState(false);
  const isMermaid = artifactKind.toLowerCase() === 'mermaid';

  // `securityLevel: 'sandbox'` makes mermaid build the diagram's live DOM inside
  // its OWN opaque-origin `sandbox=""` iframe (not the app document) and return
  // an `<iframe src="data:text/html;base64,…">` wrapper, so untrusted diagram
  // text never becomes live nodes in the app origin. The wrapper is embedded
  // into the outer scriptless `sandbox=""` preview iframe below.
  useEffect(() => {
    if (!isMermaid) {
      setRendered(source);
      return;
    }
    let cancelled = false;
    setRendered(null);
    setRenderError(false);
    renderMermaidDiagram({
      id: `artifact-mermaid-${Date.now()}`,
      code: source,
      // The preview document is white in both themes.
      isDarkTheme: false,
      securityLevel: 'sandbox',
    })
      .then(({ svg }) => {
        if (!cancelled) setRendered(svg);
      })
      .catch(() => {
        if (!cancelled) setRenderError(true);
      });
    return () => {
      cancelled = true;
    };
  }, [isMermaid, source]);

  if (renderError) {
    return (
      <CodeBlock surface="pane" tone="muted">
        {source}
      </CodeBlock>
    );
  }
  if (rendered === null) {
    return <LoadingState fill="parent" />;
  }

  // For mermaid, `rendered` is mermaid's sandboxed-iframe wrapper; the 'mermaid'
  // preview document carries a CSP that permits its inner `data:` frame.
  const previewKind = isMermaid ? 'mermaid' : artifactKind;
  return (
    <iframe
      // No allow-same-origin: content is fully isolated from the app origin.
      sandbox=""
      title={t('components.artifact.preview')}
      className="border-border h-full w-full rounded-md border bg-white"
      srcDoc={buildPreviewDocument(previewKind, rendered)}
    />
  );
}

function DownloadCard({
  filename,
  size,
  onDownload,
  downloading,
  reason,
  onRetry,
}: {
  filename: string;
  size: number | null;
  onDownload: () => void;
  downloading: boolean;
  /** Why a file that has a preview shows none. */
  reason?: string;
  onRetry?: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex h-full flex-col items-center justify-center gap-4">
      <div
        className={cn(
          'border-border flex flex-col items-center gap-3 rounded-xl border p-8 text-center',
          reason && 'max-w-80',
        )}
      >
        <FileText className="text-muted-foreground size-12" />
        <div>
          <p className="text-foreground text-sm font-medium wrap-anywhere">
            {filename}
          </p>
          {size != null && (
            <p className="text-muted-foreground text-xs">{formatBytes(size)}</p>
          )}
        </div>
        {reason ? (
          <>
            <p role="status" className="text-muted-foreground text-sm">
              {reason}
            </p>
            <div className="flex flex-wrap justify-center gap-2">
              {onRetry && (
                <ActionButton verb="retry" place="row" onClick={onRetry} />
              )}
              <Button
                place="row"
                variant="outline"
                loading={downloading}
                onClick={onDownload}
              >
                <ACTIONS.download.icon aria-hidden />
                {t('components.artifact.download')}
              </Button>
            </div>
          </>
        ) : (
          <IconButton
            place="row"
            variant="ghost-muted"
            label={t('components.artifact.download')}
            icon={ACTIONS.download.icon}
            loading={downloading}
            onClick={onDownload}
          />
        )}
      </div>
    </div>
  );
}

/**
 * Render a version's downloadable BYTES inline by fetching them through the
 * authed download path. html/svg are embedded ONLY inside the scriptless
 * `sandbox=""` + CSP iframe (never the app DOM); images are shown via an inert
 * blob-URL `<img>`; text/markdown render as escaped React content. On fetch
 * error (or oversized text) it falls back to the supplied download card.
 */
function BytesPreview({
  artifactId,
  version,
  mode,
  token,
  fallback,
}: {
  artifactId: string;
  version: number;
  mode: Exclude<BytesPreviewMode, 'card'>;
  token: string | null;
  fallback: ReactNode;
}) {
  const { t } = useTranslation();
  const state = useArtifactBytes(artifactId, version, mode, token);

  if (state.status === 'loading') {
    return <LoadingState fill="parent" />;
  }
  if (state.status === 'error') {
    return <>{fallback}</>;
  }
  if (state.status === 'image') {
    return (
      <div className="flex h-full items-center justify-center overflow-auto p-4">
        <img
          src={state.url}
          alt={t('components.artifact.preview')}
          className="max-h-full max-w-full object-contain"
        />
      </div>
    );
  }
  // state.status === 'text'
  if (mode === 'iframe-html' || mode === 'iframe-svg') {
    return (
      <iframe
        // No allow-same-origin / no scripts: bytes are isolated from the app origin.
        sandbox=""
        title={t('components.artifact.preview')}
        className="border-border h-full w-full rounded-md border bg-white"
        srcDoc={buildPreviewDocument(
          mode === 'iframe-svg' ? 'svg' : 'html',
          state.text,
        )}
      />
    );
  }
  if (mode === 'text-markdown') {
    return <MarkdownPreview content={state.text} />;
  }
  return <CodeBlock surface="pane">{state.text}</CodeBlock>;
}

export default function DocumentArtifactView({
  artifact,
  initialVersion,
  onRefresh,
  onVersionSelect,
  renderPanel,
}: {
  artifact: DocumentArtifact;
  /** The version to show first (a card's); the current one when unset or gone. */
  initialVersion?: number;
  onRefresh: () => void;
  /** The user picked a version; not called for the one shown on open. */
  onVersionSelect?: (version: number) => void;
  renderPanel?: (
    body: ReactNode,
    picker: ReactNode,
    actions: ReactNode,
    shown: ShownVersion,
  ) => ReactNode;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const versionsDesc = useMemo(
    () => sortVersionsDesc(artifact.versions),
    [artifact.versions],
  );
  const startVersion =
    initialVersion !== undefined &&
    artifact.versions.some((v) => v.version === initialVersion)
      ? initialVersion
      : artifact.current_version;
  const [selectedVersion, setSelectedVersion] = useState<number>(startVersion);
  const [downloading, setDownloading] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  // Guards async setState after the sidebar closes mid-request (the download /
  // restore promises can resolve after unmount), mirroring the sidebar's
  // currentFetchIdRef discipline.
  const isMountedRef = useRef(true);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  // Another artifact or card shows its version; a restore (a new current
  // version of the same artifact) shows the new current one.
  const shownRef = useRef({
    id: artifact.id,
    initialVersion,
    current: artifact.current_version,
  });
  useEffect(() => {
    const shown = shownRef.current;
    shownRef.current = {
      id: artifact.id,
      initialVersion,
      current: artifact.current_version,
    };
    if (shown.id !== artifact.id || shown.initialVersion !== initialVersion) {
      setSelectedVersion(startVersion);
    } else if (shown.current !== artifact.current_version) {
      setSelectedVersion(artifact.current_version);
    }
    // startVersion follows from these three.
  }, [artifact.id, artifact.current_version, initialVersion]);

  const selectedRow: ArtifactVersion | null = useMemo(() => {
    return (
      artifact.versions.find((v) => v.version === selectedVersion) ??
      findCurrentVersion(artifact)
    );
  }, [artifact, selectedVersion]);

  const isCurrent = selectedVersion === artifact.current_version;
  const mode = previewModeForKind(artifact.kind, selectedRow?.mime_type);
  // Anything not previewable (old office docs, octet-stream) stays a card.
  const bytesMode: BytesPreviewMode = bytesPreviewModeForMime(
    selectedRow?.mime_type,
    artifact.kind,
  );
  const claimedKind =
    selectedRow && bytesMode === 'card' ? claimedFileKind(selectedRow) : null;
  const fileKey = `${artifact.id}:${selectedRow?.version}`;
  // What the preview found out about this file; its claim until then.
  const [found, setFound] = useState<{ key: string; kind: FileKind | null }>();
  const fileKind = found?.key === fileKey ? found.kind : claimedKind;
  const filename = displayFilename(artifact, selectedRow);

  const handleDownload = async () => {
    setActionError(null);
    setDownloading(true);
    try {
      const response = await userService.downloadArtifact(
        artifact.id,
        token,
        selectedVersion,
        'url',
      );
      const ok = await triggerResponseDownload(response, filename);
      if (!ok && isMountedRef.current)
        setActionError(t('components.artifact.downloadFailed'));
    } catch {
      if (isMountedRef.current)
        setActionError(t('components.artifact.downloadFailed'));
    } finally {
      if (isMountedRef.current) setDownloading(false);
    }
  };

  const [restoreOpen, setRestoreOpen] = useState(false);
  const handleRestore = async () => {
    setActionError(null);
    setRestoring(true);
    try {
      const response = await userService.restoreArtifactVersion(
        artifact.id,
        selectedVersion,
        token,
      );
      if (!response.ok) {
        if (isMountedRef.current)
          setActionError(t('components.artifact.restoreFailed'));
        return;
      }
      if (isMountedRef.current) onRefresh();
    } catch {
      if (isMountedRef.current)
        setActionError(t('components.artifact.restoreFailed'));
    } finally {
      if (isMountedRef.current) setRestoring(false);
    }
  };

  const renderCard = (reason?: string, onRetry?: () => void) => (
    <DownloadCard
      filename={filename}
      size={selectedRow?.size ?? null}
      onDownload={handleDownload}
      downloading={downloading}
      reason={reason}
      onRetry={onRetry}
    />
  );

  const renderPreview = () => {
    if (claimedKind && selectedRow) {
      return (
        <Suspense fallback={<LoadingState fill="parent" />}>
          <FilePreview
            key={fileKey}
            artifactId={artifact.id}
            version={selectedRow.version}
            size={selectedRow.size}
            name={filename}
            token={token}
            renderCard={renderCard}
            onKind={(kind) => setFound({ key: fileKey, kind })}
          />
        </Suspense>
      );
    }

    // Preferred path: the version's `spec` already carries renderable
    // html/svg/mermaid markup — render it in the sandboxed frame, no fetch.
    if (mode === 'frame') {
      const source = asPreviewString(
        isCurrent ? artifact.spec : selectedRow?.preview_text,
      );
      if (source) {
        return <FramePreview artifactKind={artifact.kind} source={source} />;
      }
      // No usable spec content: fall through to the bytes path below.
    }

    // Inline text already on hand (code/data kinds expose it as preview_text /
    // spec) — render it without a fetch.
    if (mode === 'text') {
      const text = isCurrent
        ? asPreviewString(artifact.spec) || (selectedRow?.preview_text ?? '')
        : (selectedRow?.preview_text ?? '');
      if (text) {
        return <CodeBlock surface="pane">{text}</CodeBlock>;
      }
      // No inline text: try fetching the bytes below.
    }

    // Bytes path: no usable spec/inline content, so fetch the stored bytes for
    // an inline render by the version's mime (kind fallback). Any fetch failure
    // falls back to the download card.
    if (bytesMode === 'card' || !selectedRow) {
      return renderCard();
    }
    return (
      <BytesPreview
        // Refetch on artifact/version/mode change via the key + hook deps.
        key={`${artifact.id}:${selectedVersion}:${bytesMode}`}
        artifactId={artifact.id}
        version={selectedVersion}
        mode={bytesMode}
        token={token}
        fallback={renderCard()}
      />
    );
  };

  const picker = (
    <Select
      value={String(selectedVersion)}
      onValueChange={(v) => {
        setSelectedVersion(Number(v));
        onVersionSelect?.(Number(v));
      }}
    >
      <SelectTrigger size="sm" className="w-auto">
        <History className="size-3.5" />
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {versionsDesc.map((v) => (
          <SelectItem key={v.version} value={String(v.version)}>
            {v.version === artifact.current_version
              ? t('components.artifact.versionCurrent', {
                  version: v.version,
                })
              : t('components.artifact.version', { version: v.version })}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
  const actions = (
    <>
      <IconButton
        place="row"
        variant="ghost-muted"
        label={t('components.artifact.download')}
        icon={ACTIONS.download.icon}
        loading={downloading}
        onClick={handleDownload}
      />

      {!isCurrent && (
        <ActionMenu
          size="panel"
          disabled={restoring}
          triggerLabel={t('components.artifact.restore')}
          options={[
            {
              icon: ACTIONS.reset.icon,
              label: t('components.artifact.restore'),
              onClick: () => setRestoreOpen(true),
            },
          ]}
        />
      )}
    </>
  );
  const body = (
    <div className="flex h-full w-full flex-col gap-3 overflow-hidden">
      {!renderPanel && (
        <div className="flex flex-wrap items-center gap-2">
          {picker}
          {actions}
        </div>
      )}
      <ConfirmationModal
        message={t('components.artifact.restoreConfirm')}
        modalState={restoreOpen ? 'ACTIVE' : 'INACTIVE'}
        setModalState={(v) => setRestoreOpen(v === 'ACTIVE')}
        submitLabel={t('components.artifact.restore')}
        handleSubmit={handleRestore}
        cancelLabel={t('actions.cancel')}
      />
      {actionError && (
        <Alert
          variant="destructive"
          className={cn(fileKind && 'mx-6 mt-6 w-auto')}
        >
          <AlertDescription>{actionError}</AlertDescription>
        </Alert>
      )}

      <div className="min-h-0 flex-1 overflow-hidden">{renderPreview()}</div>
    </div>
  );
  return renderPanel
    ? renderPanel(body, picker, actions, {
        version: selectedRow,
        isEdgeToEdge: fileKind !== null,
        canDiffer:
          fileKind !== null &&
          fileKind !== 'pdf' &&
          selectedRow !== null &&
          !isGenerated(selectedRow),
      })
    : body;
}
