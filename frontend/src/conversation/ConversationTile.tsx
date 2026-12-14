import { SidebarButton } from '@/components/ui/button';
import { ACTIONS } from '@/components/ui/actions';
import { Check, Share, X } from 'lucide-react';
import {
  SyntheticEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useSelector } from 'react-redux';
import { Link } from 'react-router-dom';
import ConfirmationModal from '../modals/ConfirmationModal';
import { selectConversationId } from '../preferences/preferenceSlice';
import { ActiveState } from '../models/misc';
import { ShareConversationModal } from '../modals/ShareConversationModal';
import { useTranslation } from 'react-i18next';
import { IconButton } from '../components/ui/icon-button';
import { Input } from '../components/ui/input';
import { cn } from '../lib/utils';
import { ActionMenu, type MenuOption } from '../components/ui/dropdown-menu';
import { useOutsideAlerter } from '../hooks';
import ConversationMark from '../activity/ConversationMark';

interface ConversationProps {
  name: string;
  id: string;
}
interface ConversationTileProps {
  conversation: ConversationProps;
  selectConversation: (arg1: string) => void;
  onConversationClick: () => void; //Callback to handle click on conversation tile regardless of selected or not
  /** Return the request's promise: the confirm stays pending on it. */
  onDeleteConversation: (arg1: string) => void | Promise<unknown>;
  onSave: ({ name, id }: ConversationProps) => void;
}

export default function ConversationTile({
  conversation,
  selectConversation,
  onConversationClick,
  onDeleteConversation,
  onSave,
}: ConversationTileProps) {
  const conversationId = useSelector(selectConversationId);
  const tileRef = useRef<HTMLDivElement>(null);
  const returnToMenu = useRef(false);
  const [isEdit, setIsEdit] = useState(false);
  const [conversationName, setConversationsName] = useState('');
  const [isOpen, setOpen] = useState<boolean>(false);
  const [isShareModalOpen, setShareModalState] = useState<boolean>(false);
  const [deleteModalState, setDeleteModalState] =
    useState<ActiveState>('INACTIVE');
  const { t } = useTranslation();
  const isCurrent = conversationId === conversation.id;
  useEffect(() => {
    setConversationsName(conversation.name);
  }, [conversation.name]);

  useLayoutEffect(() => {
    if (!isEdit && returnToMenu.current) {
      returnToMenu.current = false;
      tileRef.current
        ?.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"]')
        ?.focus({ preventScroll: true });
    }
  }, [isEdit]);

  function handleEditConversation() {
    setIsEdit(true);
    setOpen(false);
  }

  function handleSaveConversation(changedConversation: ConversationProps) {
    returnToMenu.current = true;
    if (
      changedConversation.name.trim().length &&
      changedConversation.name.trim() !== conversation.name.trim()
    ) {
      onSave(changedConversation);
      setIsEdit(false);
    } else {
      onClear();
    }
  }

  const preventScroll = useCallback((event: WheelEvent | TouchEvent) => {
    event.preventDefault();
  }, []);

  useEffect(() => {
    const conversationsMainDiv = document.getElementById(
      'conversationsMainDiv',
    );

    if (conversationsMainDiv) {
      if (isOpen) {
        conversationsMainDiv.addEventListener('wheel', preventScroll, {
          passive: false,
        });
        conversationsMainDiv.addEventListener('touchmove', preventScroll, {
          passive: false,
        });
      } else {
        conversationsMainDiv.removeEventListener('wheel', preventScroll);
        conversationsMainDiv.removeEventListener('touchmove', preventScroll);
      }

      return () => {
        conversationsMainDiv.removeEventListener('wheel', preventScroll);
        conversationsMainDiv.removeEventListener('touchmove', preventScroll);
      };
    }
  }, [isOpen]);

  function onClear(restoreFocus = true) {
    returnToMenu.current = restoreFocus;
    setConversationsName(conversation.name);
    setIsEdit(false);
  }

  const handleRenameKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    e.stopPropagation();
    if (e.key === 'Enter') {
      handleSaveConversation({
        id: conversation.id,
        name: conversationName,
      });
    } else if (e.key === 'Escape') {
      onClear();
    }
  };

  const menuOptions: MenuOption[] = [
    {
      icon: Share,
      label: t('convTile.share'),
      onClick: () => {
        setShareModalState(true);
        setOpen(false);
      },
    },
    {
      icon: ACTIONS.edit.icon,
      label: t('convTile.rename'),
      onClick: handleEditConversation,
    },
    {
      icon: ACTIONS.delete.icon,
      label: t('convTile.delete'),
      onClick: () => {
        setDeleteModalState('ACTIVE');
        setOpen(false);
      },
      variant: 'destructive',
    },
  ];

  useOutsideAlerter(
    tileRef,
    () => {
      if (isEdit) {
        onClear(false);
      }
    },
    [isEdit],
    true,
  );

  return (
    <>
      <div ref={tileRef} className="group relative mx-4 mt-4">
        {isEdit ? (
          // The rename field takes the row's place; the row keeps its fill
          // and the Save / Cancel buttons sit where the menu was.
          <div className="bg-sidebar-accent flex h-9 items-center rounded-full pr-20 pl-3">
            <Input
              autoFocus
              aria-label={t('convTile.rename')}
              type="text"
              variant="bare"
              className="w-full"
              value={conversationName}
              onChange={(e) => setConversationsName(e.target.value)}
              onKeyDown={handleRenameKeyDown}
            />
          </div>
        ) : (
          <SidebarButton
            asChild
            /* eslint-disable shadcn/no-restyle -- the link and its menu
               button are siblings, so the row keeps its fill while the
               pointer is on the button or the menu is open, and pr-10 keeps
               the label clear of the button. */
            className={cn(
              'group-hover:bg-sidebar-accent flex w-full pr-10',
              isOpen && 'bg-sidebar-accent',
            )}
            /* eslint-enable shadcn/no-restyle */
          >
            <Link
              to={`/c/${conversation.id}`}
              aria-current={isCurrent ? 'page' : undefined}
              onClick={(event) => {
                if (event.metaKey || event.ctrlKey || event.shiftKey) return;
                event.preventDefault();
                onConversationClick();
                if (!isCurrent) selectConversation(conversation.id);
              }}
            >
              <span
                className="min-w-0 flex-1 truncate"
                title={conversationName}
              >
                {conversationName}
              </span>
              {/* Pinned to the row's right end, just before the menu slot that
                  pr-10 keeps clear, so a long name truncates before them and
                  they never move when the menu shows on hover. */}
              <span
                className="flex shrink-0 items-center gap-1.5"
                data-testid="conversation-marks"
              >
                <ConversationMark conversationId={conversation.id} />
              </span>
            </Link>
          </SidebarButton>
        )}
        {/* Always mounted so Tab reaches every row's menu; opacity hides it
            until hover or focus, and a touch screen (no hover) always shows
            it. The open chat, an open menu and the rename keep it shown. */}
        <div
          className={cn(
            'absolute top-0.5 right-2 flex transition-opacity',
            isCurrent || isOpen || isEdit
              ? 'opacity-100'
              : 'opacity-0 group-focus-within:opacity-100 group-hover:opacity-100 pointer-coarse:opacity-100',
          )}
        >
          {isEdit ? (
            <div className="flex gap-1">
              <IconButton
                label={t('convTile.save')}
                icon={Check}
                variant="ghost-on-accent"
                place="row"
                onClick={(event: SyntheticEvent) => {
                  event.stopPropagation();
                  handleSaveConversation({
                    id: conversation.id,
                    name: conversationName,
                  });
                }}
              />
              <IconButton
                label={t('cancel')}
                icon={X}
                variant="ghost-on-accent"
                place="row"
                id={`img-${conversation.id}`}
                onClick={(event: SyntheticEvent) => {
                  event.stopPropagation();
                  onClear();
                }}
              />
            </div>
          ) : (
            <ActionMenu
              options={menuOptions}
              triggerLabel={t('convTile.menu')}
              open={isOpen}
              onOpenChange={setOpen}
            />
          )}
        </div>
      </div>
      <ConfirmationModal
        message={
          conversation.name
            ? t('convTile.deleteWarning', {
                interpolation: { escapeValue: false },
                name: conversation.name,
              })
            : t('convTile.deleteWarningUnnamed')
        }
        description={t('convTile.deleteConsequence')}
        modalState={deleteModalState}
        setModalState={setDeleteModalState}
        handleSubmit={() => onDeleteConversation(conversation.id)}
        submitLabel={t('convTile.delete')}
        variant="destructive"
      />
      {isShareModalOpen && (
        <ShareConversationModal
          close={() => {
            setShareModalState(false);
          }}
          conversationId={conversation.id}
        />
      )}
    </>
  );
}
