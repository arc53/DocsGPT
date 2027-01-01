import {
  type ReactNode,
  useEffect,
  useEffectEvent,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';

import { LoadingState } from '@/components/ui/loading-state';

import {
  fetchArtifactBytes,
  readBoundedBytes,
  withPreviewTimeout,
} from '../components/useArtifactBytes';
import { useDarkTheme, useMediaQuery } from '../hooks';
import { type FileEvent, FileHost, type FileState } from './fileHost';
import { checkFile, type FileCheck, MAX_FILE_BYTES } from './fileKind';
import type { FileKind } from './fileMessages';
import FilePreviewBar, { hasTextFit } from './FilePreviewBar';
import { fileTheme } from './fileTheme';
import OpenLinkDialog from './OpenLinkDialog';
import { retainViewerAssets } from './viewerAssets';

/** Why there is no preview: no bytes, what they tell, or what the frame ran into. */
type Reason =
  | 'download'
  | Extract<FileEvent, { type: 'failed' }>['reason']
  | Extract<FileCheck, { kind: null }>['reason'];

/** The others are in the file itself, and stay. */
const MAY_PASS = new Set<Reason>(['download', 'crashed', 'slow']);
/** What only a password or a smaller file would help, and the reader can see to. */
const WORDS = new Map<Reason, string>([
  ['large', 'tooLarge'],
  ['password', 'password'],
]);

type FileRead =
  { kind: FileKind; bytes: ArrayBuffer } | { kind: null; reason: Reason };

const TOO_LARGE: FileRead = { kind: null, reason: 'large' };

async function readFile(
  artifactId: string,
  version: number,
  token: string | null,
  signal: AbortSignal,
): Promise<FileRead> {
  const response = await fetchArtifactBytes(artifactId, version, token, signal);
  const bytes = await readBoundedBytes(response, MAX_FILE_BYTES, signal);
  if (!bytes) return TOO_LARGE;
  const check = await checkFile(bytes, signal);
  return check.kind ? { kind: check.kind, bytes } : check;
}

type FilePreviewProps = {
  artifactId: string;
  version: number;
  /** What the version says it weighs; null when it doesn't. */
  size: number | null;
  name: string;
  token: string | null;
  /** The download card, with why there is no preview when there is a reason. */
  renderCard: (reason?: string, onRetry?: () => void) => ReactNode;
  /** What the file turned out to be; null when the card is shown instead. */
  onKind: (kind: FileKind | null) => void;
};

/**
 * One version of a Word, Excel, PowerPoint or PDF file, edge to edge with its
 * bar. Give every version its own `key`. The file's bytes are only counted here,
 * and drawn in the frame of `FileHost`.
 */
export default function FilePreview({
  artifactId,
  version,
  size,
  name,
  token,
  renderCard,
  onKind,
}: FilePreviewProps) {
  const { t } = useTranslation();
  const isTooLarge = size !== null && size > MAX_FILE_BYTES;
  const [read, setRead] = useState<FileRead | null>(
    isTooLarge ? TOO_LARGE : null,
  );
  const [failed, setFailed] = useState<Reason>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    setFailed(null);
    setRead(isTooLarge ? TOO_LARGE : null);
    if (isTooLarge) return;
    const left = new AbortController();
    withPreviewTimeout(
      (signal) => readFile(artifactId, version, token, signal),
      left.signal,
    ).then(
      (file) => !left.signal.aborted && setRead(file),
      () => !left.signal.aborted && setRead({ kind: null, reason: 'download' }),
    );
    return () => left.abort();
  }, [artifactId, version, token, isTooLarge, attempt]);

  /** Only a file that never came is downloaded again. */
  const retry = () => {
    setFailed(null);
    if (read?.kind) return;
    setRead(null);
    setAttempt(attempt + 1);
  };

  const file = read?.kind && !failed ? read : null;
  const report = useEffectEvent(onKind);
  const isKnown = read !== null;
  const kind = file?.kind ?? null;
  useLayoutEffect(() => {
    if (isKnown) report(kind);
  }, [isKnown, kind]);

  if (!read) return <LoadingState fill="parent" />;
  if (!file) {
    const reason = failed ?? (read.kind ? null : read.reason);
    if (!reason) return renderCard();
    return renderCard(
      t(`components.artifact.file.${WORDS.get(reason) ?? 'failed'}`),
      MAY_PASS.has(reason) ? retry : undefined,
    );
  }
  return <FileView file={file} name={name} onFailed={setFailed} />;
}

/** The file in its frame; the ring until there is something to see. */
function FileView({
  file,
  name,
  onFailed,
}: {
  file: Extract<FileRead, { bytes: ArrayBuffer }>;
  name: string;
  onFailed: (reason: Reason) => void;
}) {
  const { t } = useTranslation();
  const [isDark] = useDarkTheme();
  const { isMobile } = useMediaQuery();
  const boxId = useId();
  const boxRef = useRef<HTMLDivElement>(null);
  const hostRef = useRef<FileHost | null>(null);
  const [isDrawn, setIsDrawn] = useState(false);
  const [state, setState] = useState<FileState | null>(null);
  const [link, setLink] = useState({ address: '', isOpen: false });

  const scheme = isDark ? 'dark' : 'light';
  const fit = hasTextFit(file.kind) && isMobile ? 'text' : 'page';
  const fitRef = useRef(fit);

  const frameTitle = t('components.artifact.file.frameTitle', {
    name,
    interpolation: { escapeValue: false },
  });

  /**
   * For what opens a window: a window gives the keyboard back to where it was.
   * That is beside the file, one Tab away from it.
   */
  const leaveFile = () => boxRef.current?.focus({ preventScroll: true });

  const onEvent = useEffectEvent((event: FileEvent) => {
    switch (event.type) {
      case 'drawn':
        setIsDrawn(true);
        break;
      case 'state':
        setState(event.state);
        break;
      case 'failed':
        onFailed(event.reason);
        break;
      case 'link':
        if (link.isOpen) break;
        leaveFile();
        setLink({ address: event.url, isOpen: true });
        break;
      case 'key':
        if (event.key === 'Search') leaveFile();
        // The key never reached this page; the app's own listeners get it.
        document.dispatchEvent(
          new KeyboardEvent('keydown', {
            key: event.key === 'Search' ? 'k' : 'Escape',
            metaKey: event.key === 'Search',
            bubbles: true,
          }),
        );
        break;
      case 'pressed':
        // Open menus close.
        for (const type of ['pointerdown', 'mousedown', 'click'])
          boxRef.current?.dispatchEvent(
            new MouseEvent(type, { bubbles: true }),
          );
        break;
    }
  });

  const start = useEffectEvent(
    (
      box: HTMLElement,
      { kind, bytes }: typeof file,
      listener: (event: FileEvent) => void,
    ) => {
      fitRef.current = fit;
      return new FileHost(box, {
        kind,
        name,
        // The frame keeps what it gets, and Retry needs the file again.
        bytes: bytes.slice(0),
        title: frameTitle,
        theme: fileTheme(scheme),
        fit,
        onEvent: listener,
      });
    },
  );
  useLayoutEffect(() => {
    if (!boxRef.current) return;
    let isCurrent = true;
    const host = start(boxRef.current, file, (event) => {
      if (isCurrent) onEvent(event);
    });
    const releaseAssets = retainViewerAssets();
    hostRef.current = host;
    return () => {
      isCurrent = false;
      hostRef.current = null;
      host.destroy();
      releaseAssets();
    };
  }, [file]);

  // The running file only gets the new colours.
  useLayoutEffect(() => {
    hostRef.current?.setTheme(fileTheme(scheme));
  }, [scheme]);

  // A window that turns into a phone, or back, fits Word and PDF anew.
  useEffect(() => {
    if (!isDrawn || fitRef.current === fit) return;
    fitRef.current = fit;
    hostRef.current?.zoom(fit);
  }, [isDrawn, fit]);

  const sheet = state?.sheets?.find((one) => one.current);
  return (
    <div className="flex h-full flex-col">
      <div className="bg-muted relative min-h-0 flex-1">
        <div
          ref={boxRef}
          id={boxId}
          tabIndex={-1}
          role={state?.sheets ? 'tabpanel' : 'group'}
          aria-label={sheet?.name ?? frameTitle}
          className="h-full outline-none"
        />
        {!isDrawn && (
          <div className="bg-background absolute inset-0">
            <LoadingState fill="parent" />
          </div>
        )}
      </div>
      {isDrawn && state && (
        <FilePreviewBar
          kind={file.kind}
          state={state}
          isPhone={isMobile}
          fileId={boxId}
          onZoom={(to) => hostRef.current?.zoom(to)}
          onSheet={(id) => hostRef.current?.openSheet(id)}
        />
      )}
      <OpenLinkDialog
        address={link.address}
        open={link.isOpen}
        onClose={() => setLink({ ...link, isOpen: false })}
      />
    </div>
  );
}
