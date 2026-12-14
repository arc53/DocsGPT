import { ACTIONS } from '@/components/ui/actions';
import {
  Bot,
  Check,
  ChevronDown,
  PanelLeft,
  Share,
  SquarePen,
  X,
  type LucideIcon,
} from 'lucide-react';
import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import ProfileButton from '../components/ProfileButton';
import { Avatar } from '../components/ui/avatar';
import { Button } from '../components/ui/button';
import { ActionMenu, type MenuOption } from '../components/ui/dropdown-menu';
import { IconButton } from '../components/ui/icon-button';
import { Input } from '../components/ui/input';
import ConfirmationModal from '../modals/ConfirmationModal';
import { ShareConversationModal } from '../modals/ShareConversationModal';
import { ActiveState } from '../models/misc';

interface MobileTopBarProps {
  onOpenSidebar: () => void;
  sidebarOpen?: boolean;
  sidebarButtonRef?: React.Ref<HTMLButtonElement>;
  /** Omitted in sections (settings, admin), where there is no chat to leave. */
  onNewChat?: () => void;
  /** Chat or agent name. An empty chat and a section have none. */
  title?: string;
  /** Present on an agent chat: its image, shown before the title. */
  agentImage?: string;
  /** The open conversation; turns on Share, Rename and Delete. */
  conversationId?: string | null;
  onRename?: (conversation: { id: string; name: string }) => void;
  /** Return the request's promise: the confirm stays pending on it. */
  onDelete?: (id: string) => void | Promise<unknown>;
  /** Set for an agent the user owns; adds "Edit agent" to the title menu. */
  editAgentPath?: string;
}

type TitleAction = {
  key: string;
  icon: LucideIcon;
  label: string;
  onSelect: () => void;
  destructive?: boolean;
};

/**
 * The phone-width top bar (below `lg`): sidebar toggle, the current chat or
 * agent name, then new chat and the account menu.
 *
 * It sits on the page surface with no border; the content fades out under a
 * gradient instead. On a conversation or agent the title opens a menu with
 * the chat's actions, so they are reachable without opening the sidebar.
 *
 * @param onOpenSidebar Opens the sidebar sheet.
 * @param onNewChat Starts a new chat; omit it to hide the button.
 * @param title The name shown next to the toggle.
 * @param agentImage The agent's image, when the chat belongs to one.
 * @param conversationId The open conversation, which enables its actions.
 * @param onRename Saves a new conversation name.
 * @param onDelete Deletes the conversation after confirmation.
 * @param editAgentPath The agent's editor route, for an owned agent.
 */
export default function MobileTopBar({
  onOpenSidebar,
  sidebarOpen,
  sidebarButtonRef,
  onNewChat,
  title,
  agentImage,
  conversationId,
  onRename,
  onDelete,
  editAgentPath,
}: MobileTopBarProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [isEditing, setIsEditing] = useState(false);
  const [draftName, setDraftName] = useState('');
  const [isShareOpen, setIsShareOpen] = useState(false);
  const [deleteModalState, setDeleteModalState] =
    useState<ActiveState>('INACTIVE');
  // A rename, share or delete belongs to the chat it started on. The bar
  // stays mounted across chats, so drop any that is open when the chat changes.
  const [actionsFor, setActionsFor] = useState(conversationId);
  if (actionsFor !== conversationId) {
    setActionsFor(conversationId);
    setIsEditing(false);
    setIsShareOpen(false);
    setDeleteModalState('INACTIVE');
  }

  const actions: TitleAction[] = [];
  if (editAgentPath) {
    actions.push({
      key: 'edit-agent',
      icon: Bot,
      label: t('navigation.editAgent'),
      onSelect: () => navigate(editAgentPath),
    });
  }
  if (conversationId) {
    actions.push(
      {
        key: 'share',
        icon: Share,
        label: t('convTile.share'),
        onSelect: () => setIsShareOpen(true),
      },
      {
        key: 'rename',
        icon: ACTIONS.edit.icon,
        label: t('convTile.rename'),
        onSelect: () => {
          setDraftName(title ?? '');
          setIsEditing(true);
        },
      },
      {
        key: 'delete',
        icon: ACTIONS.delete.icon,
        label: t('convTile.delete'),
        onSelect: () => setDeleteModalState('ACTIVE'),
        destructive: true,
      },
    );
  }

  const titleRef = useRef<HTMLButtonElement>(null);
  const returnToTitle = useRef(false);
  const finishRename = () => {
    returnToTitle.current = true;
    setIsEditing(false);
  };
  useLayoutEffect(() => {
    if (!isEditing && returnToTitle.current) {
      returnToTitle.current = false;
      titleRef.current?.focus({ preventScroll: true });
    }
  }, [isEditing]);

  const saveName = () => {
    const name = draftName.trim();
    if (conversationId && name && name !== title?.trim()) {
      onRename?.({ id: conversationId, name });
    }
    finishRename();
  };

  const agentMark = agentImage !== undefined && (
    <Avatar
      src={agentImage}
      alt=""
      shape="circle"
      className="shrink-0 overflow-hidden"
      imgClassName="size-5 object-contain"
    />
  );

  const renderTitle = () => {
    if (isEditing) {
      return (
        <div className="bg-accent flex h-8 min-w-0 flex-1 items-center gap-1 rounded-md pr-1 pl-2">
          <Input
            autoFocus
            type="text"
            variant="bare"
            className="min-w-0 flex-1"
            aria-label={t('convTile.rename')}
            value={draftName}
            onChange={(e) => setDraftName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') saveName();
              else if (e.key === 'Escape') finishRename();
            }}
          />
          <IconButton
            place="row"
            label={t('convTile.save')}
            icon={Check}
            variant="ghost-on-accent"
            onClick={saveName}
          />
          <IconButton
            place="row"
            label={t('cancel')}
            icon={X}
            variant="ghost-on-accent"
            onClick={finishRename}
          />
        </div>
      );
    }
    if (actions.length === 0) {
      if (!title) return null;
      return (
        <span
          data-testid="mobile-title"
          className="text-foreground flex min-w-0 items-center gap-1.5 px-2 text-sm font-medium"
        >
          {agentMark}
          <span className="truncate" title={title}>
            {title}
          </span>
        </span>
      );
    }
    return (
      <ActionMenu
        align="start"
        menuWidth="lg"
        options={actions.map((action): MenuOption => ({
          label: action.label,
          icon: action.icon,
          variant: action.destructive ? 'destructive' : 'default',
          onClick: action.onSelect,
        }))}
        trigger={
          <Button
            place="row"
            type="button"
            variant="ghost"
            ref={titleRef}
            data-testid="mobile-title"
            // Button is shrink-0; shrink lets it narrow to its slot so the
            // name truncates instead of running under New Chat.
            className="min-w-0 shrink"
          >
            {agentMark}
            <span className="truncate" title={title || undefined}>
              {title || t('newChat')}
            </span>
            <ChevronDown className="text-muted-foreground" aria-hidden />
          </Button>
        }
      />
    );
  };

  return (
    <>
      <div
        inert={sidebarOpen}
        className="bg-background relative z-10 flex h-14 w-full items-center gap-1 px-2 lg:hidden"
      >
        <IconButton
          place="chrome"
          ref={sidebarButtonRef}
          aria-controls="app-sidebar"
          aria-expanded={sidebarOpen}
          label={t('navigation.openSidebar')}
          side="bottom"
          variant="ghost-muted"
          icon={PanelLeft}
          onClick={onOpenSidebar}
        />
        <div className="flex min-w-0 flex-1">{renderTitle()}</div>
        <div className="flex shrink-0 items-center gap-1 pr-1">
          {onNewChat && (
            <IconButton
              place="chrome"
              label={t('newChat')}
              side="bottom"
              variant="ghost-muted"
              icon={SquarePen}
              onClick={onNewChat}
            />
          )}
          <ProfileButton />
        </div>
        {/* Replaces a border: the content dissolves under the bar. */}
        <div
          aria-hidden
          className="from-background pointer-events-none absolute inset-x-0 top-full h-6 bg-linear-to-b to-transparent"
        />
      </div>
      {conversationId && (
        <ConfirmationModal
          message={
            title
              ? t('convTile.deleteWarning', {
                  interpolation: { escapeValue: false },
                  name: title,
                })
              : t('convTile.deleteWarningUnnamed')
          }
          description={t('convTile.deleteConsequence')}
          modalState={deleteModalState}
          setModalState={setDeleteModalState}
          handleSubmit={() => onDelete?.(conversationId)}
          submitLabel={t('convTile.delete')}
          variant="destructive"
        />
      )}
      {isShareOpen && conversationId && (
        <ShareConversationModal
          close={() => setIsShareOpen(false)}
          conversationId={conversationId}
        />
      )}
    </>
  );
}
