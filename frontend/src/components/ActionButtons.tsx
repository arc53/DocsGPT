import { Share } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { ShareConversationModal } from '../modals/ShareConversationModal';
import { useState } from 'react';
import { selectConversationId } from '../preferences/preferenceSlice';
import { IconButton } from './ui/icon-button';
import ProfileButton from './ProfileButton';
import { cn } from '@/lib/utils';

interface ActionButtonsProps {
  className?: string;
  showShare?: boolean;
}

/**
 * Share and the account menu in the desktop top-right corner. Below `lg`
 * the same actions live in `MobileTopBar`.
 */
export default function ActionButtons({
  className = '',
  showShare = true,
}: ActionButtonsProps) {
  const { t } = useTranslation();
  const conversationId = useSelector(selectConversationId);
  const [isShareModalOpen, setShareModalState] = useState<boolean>(false);

  return (
    <div
      className={cn(
        // z-10: a docked side panel (z-20) covers the corner while open.
        'fixed top-0 right-4 z-10 hidden h-16 flex-col justify-center lg:flex',
      )}
    >
      <div className={cn('flex items-center gap-2 sm:gap-4', className)}>
        {showShare && conversationId && (
          <>
            <IconButton
              place="chrome"
              label={t('actionButtons.share')}
              side="bottom"
              variant="ghost-muted"
              onClick={() => setShareModalState(true)}
            >
              <Share aria-hidden />
            </IconButton>
            {isShareModalOpen && (
              <ShareConversationModal
                // The dialog's link and settings are one chat's.
                key={conversationId}
                close={() => setShareModalState(false)}
                conversationId={conversationId}
              />
            )}
          </>
        )}
        <ProfileButton />
      </div>
    </div>
  );
}
