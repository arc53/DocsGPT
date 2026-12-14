import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Button } from '../ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';
import { selectCanEditFolders } from './folderWorkspace';

type NewFolderButtonProps = {
  onClick: () => void;
  /** The folder open here is already 3 levels deep: no folder fits inside. */
  atDepthLimit?: boolean;
};

/**
 * "New folder" in a page's toolbar (Agents, Knowledge): the text-only
 * `outline field pill`. At the depth limit it is disabled and says why in a
 * tooltip (a disabled button gets no pointer events, so the tooltip hangs
 * on a focusable wrapper). Below Editor in a team it isn't drawn at all.
 * The Move dialog's New folder is its footer's extra.
 */
export default function NewFolderButton({
  onClick,
  atDepthLimit = false,
}: NewFolderButtonProps) {
  const { t } = useTranslation();
  const canEdit = useSelector(selectCanEditFolders);
  if (!canEdit) return null;
  const button = (
    <Button
      type="button"
      variant="outline"
      size="field"
      shape="pill"
      onClick={onClick}
      disabled={atDepthLimit}
    >
      {t('folders.newFolder')}
    </Button>
  );
  if (!atDepthLimit) return button;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} className="inline-flex">
          {button}
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom">{t('folders.depthLimit')}</TooltipContent>
    </Tooltip>
  );
}
