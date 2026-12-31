import { ACTIONS } from '@/components/ui/actions';
import copy from 'copy-to-clipboard';
import { Check } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from './ui/button';
import { IconButton, type IconButtonProps } from './ui/icon-button';

type CopyButtonProps = {
  /** The text, or a function that reads it once it is asked for. */
  textToCopy: string | (() => Promise<string>);
  /** A 32px row control or a text-only Main in a dialog footer. */
  size?: 'sm' | 'lg';
  /** Include the copy label beside the icon. */
  showText?: boolean;
  copiedDuration?: number;
  /** The idle label (default `conversation.copy`). */
  copyLabel?: string;
  /** The label after a copy (default `conversation.copied`). */
  copiedLabel?: string;
  className?: string;
  /** Tooltip side of the icon-only button: `bottom` in a header or toolbar. */
  side?: IconButtonProps['side'];
};

const DEFAULT_COPIED_DURATION = 2000;

/** Starts the write before the text is there: Safari refuses one that waits. */
const copyOnceRead = async (text: Promise<string>) => {
  try {
    const blob = text.then((read) => new Blob([read], { type: 'text/plain' }));
    await navigator.clipboard.write([
      new ClipboardItem({ 'text/plain': blob }),
    ]);
    return true;
  } catch {
    // Not a secure page, or an older browser.
    return copy(await text);
  }
};

export default function CopyButton({
  textToCopy,
  size = 'sm',
  showText = false,
  copiedDuration = DEFAULT_COPIED_DURATION,
  copyLabel,
  copiedLabel,
  className,
  side,
}: CopyButtonProps) {
  const { t } = useTranslation();
  const [isCopied, setIsCopied] = useState(false);
  const timeoutIdRef = useRef<number | null>(null);
  // `copy` is async, so `isCopied` only catches up after it resolves. Guard
  // that window so rapid clicks cannot start a second write. The button is
  // never disabled, so the copied confirmation does not fade.
  const copyInFlightRef = useRef(false);

  const IconComponent = isCopied ? Check : ACTIONS.copy.icon;

  const buttonTitle = isCopied
    ? (copiedLabel ?? t('conversation.copied'))
    : (copyLabel ?? t('conversation.copy'));

  const handleCopy = useCallback(async () => {
    if (isCopied || copyInFlightRef.current) return;
    copyInFlightRef.current = true;

    try {
      const success = await (typeof textToCopy === 'string'
        ? copy(textToCopy)
        : copyOnceRead(textToCopy()));
      if (success) {
        setIsCopied(true);

        if (timeoutIdRef.current) {
          clearTimeout(timeoutIdRef.current);
        }

        timeoutIdRef.current = setTimeout(() => {
          setIsCopied(false);
          timeoutIdRef.current = null;
        }, copiedDuration);
      } else {
        console.warn('Copy command failed.');
      }
    } catch (error) {
      console.error('Failed to copy text:', error);
    } finally {
      copyInFlightRef.current = false;
    }
  }, [textToCopy, copiedDuration, isCopied]);

  useEffect(() => {
    return () => {
      if (timeoutIdRef.current) {
        clearTimeout(timeoutIdRef.current);
      }
    };
  }, []);
  const liveRegion = (
    <span className="sr-only" aria-live="polite" aria-atomic="true">
      {isCopied ? t('conversation.copied', 'Copied to clipboard') : ''}
    </span>
  );
  const variant = isCopied ? 'ghost' : 'ghost-muted';

  if (size === 'lg') {
    // The visible label is the name; the live region announces the copy.
    return (
      <Button
        place="footer"
        type="button"
        onClick={handleCopy}
        className={className}
      >
        {buttonTitle}
        {liveRegion}
      </Button>
    );
  }

  if (showText) {
    return (
      <Button
        place="row"
        type="button"
        variant={variant}
        data-copied={isCopied || undefined}
        onClick={handleCopy}
        className={className}
        aria-label={buttonTitle}
      >
        <IconComponent aria-hidden="true" />
        <span>{buttonTitle}</span>
        {liveRegion}
      </Button>
    );
  }

  return (
    <IconButton
      place="row"
      label={buttonTitle}
      variant={variant}
      data-copied={isCopied || undefined}
      onClick={handleCopy}
      className={className}
      side={side}
    >
      <IconComponent aria-hidden="true" />
      {liveRegion}
    </IconButton>
  );
}
