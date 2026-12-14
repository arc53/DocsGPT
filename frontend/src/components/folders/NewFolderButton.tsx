import { ACTIONS } from '@/components/ui/actions';
import { useRef, useState, useLayoutEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Button } from '../ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';
import { selectCanEditFolders } from './folderWorkspace';

type NewFolderButtonProps = {
  onClick: () => void;
  /** The folder open here is already 3 levels deep: no folder fits inside. */
  atDepthLimit?: boolean;
  compact?: boolean;
  measuring?: boolean;
};

/**
 * The framed folder action keeps its name and icon in narrow toolbars.
 * At the depth limit a focusable wrapper carries the disabled reason
 * tooltip (a disabled button gets no pointer events, so the tooltip hangs
 * on a focusable wrapper). Below Editor in a team it isn't drawn at all.
 * The Move dialog's New folder is its footer's extra.
 */
export default function NewFolderButton({
  onClick,
  atDepthLimit = false,
  compact,
  measuring,
}: NewFolderButtonProps) {
  const { t } = useTranslation();
  const canEdit = useSelector(selectCanEditFolders);
  if (!canEdit) return null;
  const label = t('folders.newFolder');
  if (measuring)
    return (
      <Button asChild place="chrome" variant="outline" iconOnly={compact}>
        <span>
          <ACTIONS.newFolder.icon aria-hidden />
          {!compact && label}
        </span>
      </Button>
    );
  const button = (
    <FolderAction
      compact={compact}
      label={label}
      disabled={atDepthLimit}
      onClick={onClick}
    />
  );
  if (!atDepthLimit) return button;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} aria-label={label} className="inline-flex">
          {button}
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom">{t('folders.depthLimit')}</TooltipContent>
    </Tooltip>
  );
}

function FolderAction({
  label,
  disabled,
  onClick,
  compact,
}: {
  label: string;
  disabled: boolean;
  onClick: () => void;
  compact?: boolean;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const [narrow, setNarrow] = useState(false);
  useLayoutEffect(() => {
    const container =
      ref.current?.closest('[data-slot="page-toolbar"]') ??
      ref.current?.parentElement?.parentElement;
    if (
      !container ||
      compact !== undefined ||
      typeof ResizeObserver === 'undefined'
    )
      return;
    const observer = new ResizeObserver(([entry]) =>
      setNarrow(entry.contentRect.width < 550),
    );
    observer.observe(container);
    return () => observer.disconnect();
  }, [compact]);
  const small = compact ?? narrow;
  const action = (
    <Button
      ref={ref}
      place="chrome"
      type="button"
      variant="outline"
      iconOnly={small}
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
    >
      <ACTIONS.newFolder.icon aria-hidden />
      {!small && label}
    </Button>
  );
  return disabled ? (
    action
  ) : (
    <Tooltip>
      <TooltipTrigger asChild>{action}</TooltipTrigger>
      {small && <TooltipContent side="bottom">{label}</TooltipContent>}
    </Tooltip>
  );
}
