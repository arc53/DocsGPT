import {
  useEffectEvent,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';

import { LoadingState } from '@/components/ui/loading-state';
import { cn } from '@/lib/utils';

import { baseURL } from '../api/client';
import endpoints from '../api/endpoints';
import { isBehindWindow } from '../utils/frameInteraction';
import { checkedLink } from './fileMessages';
import OpenLinkDialog from './OpenLinkDialog';

const START_TIMEOUT_MS = 20_000;

/** A saved document has its own page layout, independent of the chat's visuals setting. */
export default function DocumentPreview({
  html,
  fallback,
}: {
  html: string;
  fallback: ReactNode;
}) {
  const { t } = useTranslation();
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [status, setStatus] = useState<'loading' | 'ready' | 'failed'>(
    'loading',
  );
  const [link, setLink] = useState({ address: '', open: false });
  const ask = useEffectEvent((url: unknown) => {
    const frame = frameRef.current;
    if (
      !frame ||
      status !== 'ready' ||
      link.open ||
      document.activeElement !== frame ||
      isBehindWindow(frame) ||
      navigator.userActivation?.isActive === false
    )
      return;
    const address = checkedLink(url);
    if (address) setLink({ address, open: true });
  });

  useLayoutEffect(() => {
    const frame = frameRef.current;
    if (!frame) return;
    let started = false;
    const timer = window.setTimeout(
      () => setStatus('failed'),
      START_TIMEOUT_MS,
    );
    const receive = ({ source, data }: MessageEvent) => {
      if (
        !source ||
        source !== frame.contentWindow ||
        data?.documentPreview !== 1
      )
        return;
      if (!started) {
        if (data.type !== 'frame') return;
        started = true;
        frame.contentWindow?.postMessage({ type: 'start', html }, '*');
      } else if (data.type === 'ready') {
        clearTimeout(timer);
        setStatus('ready');
      } else if (data.type === 'link') {
        ask(data.url);
      } else if (data.type === 'stopped') {
        clearTimeout(timer);
        setStatus('failed');
      }
    };
    window.addEventListener('message', receive);
    frame.src = baseURL + endpoints.CONVERSATION.DOCUMENT_VIEWER;
    return () => {
      clearTimeout(timer);
      window.removeEventListener('message', receive);
    };
  }, [html]);

  if (status === 'failed') return <>{fallback}</>;
  return (
    <div className="relative h-full">
      {status === 'loading' && (
        <div className="absolute inset-0">
          <LoadingState fill="parent" />
        </div>
      )}
      <iframe
        ref={frameRef}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        title={t('components.artifact.preview')}
        // The reader needs its layout while it measures the first pictures.
        className={cn(
          'border-border h-full w-full rounded-md border bg-white',
          status === 'loading' && 'invisible',
        )}
      />
      <OpenLinkDialog
        {...link}
        onClose={() => setLink({ ...link, open: false })}
      />
    </div>
  );
}
