import { SidebarButton } from '@/components/ui/button';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { Link, NavLink, useNavigate } from 'react-router-dom';
import {
  Activity as ActivityIcon,
  LayoutGrid,
  PanelLeftClose,
  PanelLeftOpen,
  Pin,
  PinOff,
  Search,
  Settings,
  SquarePen,
} from 'lucide-react';

import ActivityNavBadge, { RAIL_STATUS_ID } from './activity/ActivityNavBadge';
import { ACTIVITY_ROOT } from './activity/paths';
import useActivityLoader from './activity/useActivityLoader';
import useWaitingLoader from './notifications/useWaitingLoader';
import {
  AGENTS_MANAGE_ROOT,
  agentChatPath,
  agentEditPathFor,
  sharedAgentPath,
} from './agents/paths';
import { canOpenAgentEditor } from './agents/agentAccess';
import { Agent } from './agents/types';
import conversationService from './api/services/conversationService';
import userService from './api/services/userService';
import Discord from './assets/discord.svg?react';
import Github from './assets/git_nav.svg?react';
import { Avatar } from './components/ui/avatar';
import { IconButton } from './components/ui/icon-button';
import { LoadingState } from '@/components/ui/loading-state';
import Twitter from './assets/TwitterX.svg?react';
import Help from './components/Help';
import {
  type ConversationAgentFields,
  handleAbort,
  loadConversation,
  selectConversationName,
  selectQueries,
  setConversation,
  updateConversationId,
} from './conversation/conversationSlice';
import ConversationTile from './conversation/ConversationTile';
import { useMediaQuery } from './hooks';
import useTokenAuth from './hooks/useTokenAuth';
import { cn, overlayScrim } from './lib/utils';
import ConfirmationModal from './modals/ConfirmationModal';
import JWTModal from './modals/JWTModal';
import SearchConversationsModal from './modals/SearchConversationsModal';
import { ActiveState } from './models/misc';
import { LoadMoreStatus } from './components/ui/load-more-status';
import { Skeleton } from './components/ui/skeleton';
import { useScrollSentinel } from './hooks/useLoadMore';
import useMonitorsLoader from './monitors/useMonitorsLoader';
import MobileTopBar from './navigation/MobileTopBar';
import SectionNav from './navigation/SectionNav';
import SectionRail from './navigation/SectionRail';
import SidebarLevel from './navigation/SidebarLevel';
import SidebarTeamEntry from './navigation/SidebarTeamEntry';
import {
  deleteAllChats,
  deleteAllChatsCopy,
  loadOlderChats,
  refreshChats,
} from './navigation/sidebarChats';
import useRecentAgents from './navigation/useRecentAgents';
import {
  getActiveItem,
  getSectionForPath,
  type Section,
} from './navigation/sections';
import { useSidebarLevel } from './navigation/SidebarLevelProvider';
import { useSectionContext } from './navigation/useSectionContext';
import { useLastAppPath } from './navigation/useLastAppPath';
import {
  selectAgents,
  selectConversationId,
  selectConversations,
  selectIsAdmin,
  selectModalStateDeleteConv,
  selectSelectedAgent,
  selectSharedAgents,
  selectToken,
  setAgents,
  removeConversation,
  renameConversation,
  setModalStateDeleteConv,
  setSelectedAgent,
  setSharedAgents,
} from './preferences/preferenceSlice';
import { AppDispatch } from './store';
import TeamSwitcher from './teams/TeamSwitcher';
import Upload from './upload/Upload';
import {
  selectCurrentWorkspace,
  selectWorkspaceId,
} from './workspace/workspaceSlice';

interface NavigationProps {
  navOpen: boolean;
  setNavOpen: React.Dispatch<React.SetStateAction<boolean>>;
}

export default function Navigation({ navOpen, setNavOpen }: NavigationProps) {
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();

  const { t } = useTranslation();

  const token = useSelector(selectToken);
  useMonitorsLoader();
  useActivityLoader();
  // What waits in every workspace: the toast's rows and the switcher's marks.
  useWaitingLoader();
  const queries = useSelector(selectQueries);
  const conversations = useSelector(selectConversations);
  const conversationId = useSelector(selectConversationId);
  const conversationName = useSelector(selectConversationName);
  const modalStateDeleteConv = useSelector(selectModalStateDeleteConv);
  const agents = useSelector(selectAgents);
  const sharedAgents = useSelector(selectSharedAgents);
  const selectedAgent = useSelector(selectSelectedAgent);
  const isAdmin = useSelector(selectIsAdmin);
  // Chats, pins and recent agents are the current workspace's.
  const workspaceId = useSelector(selectWorkspaceId);
  const workspace = useSelector(selectCurrentWorkspace);
  const recentAgents = useRecentAgents();

  const { isMobile } = useMediaQuery();
  const { showTokenModal, handleTokenSubmit } = useTokenAuth();

  // Section state is derived from the route, so deep links and the browser
  // back button keep working without a second source of truth.
  const { section: routeSection, item: routeSectionItem } = useSectionContext();
  const { pending, goToLevel } = useSidebarLevel();

  // While a level change is in flight the sidebar runs ahead of the route,
  // so it can start moving on the click rather than on the commit.
  const activeSection = pending ? pending.section : routeSection;
  const activeSectionItem =
    pending && pending.section
      ? getActiveItem(pending.section, pending.pathname)
      : pending
        ? null
        : routeSectionItem;
  const lastAppPath = useLastAppPath();
  const inSection = Boolean(activeSection);

  // The sidebar is a stack: chats, a section, and a record inside it. A
  // section that declares a parent sits on the third level, above its
  // parent's nav.
  const nestedSection = activeSection?.parentPath ? activeSection : null;
  const topSection = nestedSection
    ? getSectionForPath(nestedSection.parentPath ?? '')
    : activeSection;
  const sidebarDepth = nestedSection ? 2 : activeSection ? 1 : 0;

  // Panels stay mounted after being left so they have something to animate
  // out, and so the one behind is already there to be revealed on the way
  // back. They park off screen, so the cost is a subtree nobody can see.
  const lastTopSection = useRef<Section | null>(null);
  const lastNestedSection = useRef<Section | null>(null);
  if (topSection) lastTopSection.current = topSection;
  if (nestedSection) lastNestedSection.current = nestedSection;
  const topPanel = topSection ?? lastTopSection.current;
  const nestedPanel = nestedSection ?? lastNestedSection.current;

  // Back means "up one level": out of an agent lands on the agent list, out
  // of a top-level section lands back in the app.
  const backLabelFor = (section: Section) =>
    section.parentLabelKey
      ? t(section.parentLabelKey)
      : t('navigation.backToApp');

  const closeButton = useRef<HTMLButtonElement>(null);
  const railButton = useRef<HTMLButtonElement>(null);
  const mobileButton = useRef<HTMLButtonElement>(null);
  const focusToggle = useRef(false);
  const toggleSidebar = () => {
    focusToggle.current = true;
    setNavOpen(!navOpen);
  };

  const closeNavOnMobile = () => {
    if (isMobile && navOpen) toggleSidebar();
  };

  const exitSectionFrom = (section: Section | null) => () => {
    closeNavOnMobile();
    goToLevel(section?.parentPath ?? lastAppPath.current ?? '/');
  };

  const exitSection = exitSectionFrom(activeSection);
  const backLabel = activeSection
    ? backLabelFor(activeSection)
    : t('navigation.backToApp');

  const openManageAgents = () => {
    dispatch(setSelectedAgent(null));
    closeNavOnMobile();
    goToLevel(AGENTS_MANAGE_ROOT);
  };

  const [isDeletingConversation, setIsDeletingConversation] = useState(false);
  const [uploadModalState, setUploadModalState] =
    useState<ActiveState>('INACTIVE');
  const [searchOpen, setSearchOpen] = useState(false);

  // Opening unmounts the rail button and closing hides the sidebar button.
  // Follow the user's toggle, without moving focus on mount or resize.
  useLayoutEffect(() => {
    if (!focusToggle.current) return;
    focusToggle.current = false;
    const next = navOpen ? closeButton : isMobile ? mobileButton : railButton;
    next.current?.focus({ preventScroll: true });
  }, [navOpen, isMobile]);

  const handleSidebarKey = (event: React.KeyboardEvent<HTMLElement>) => {
    // A portaled menu, dialog or rename field handles its own Escape.
    if (
      !isMobile ||
      !navOpen ||
      event.defaultPrevented ||
      !event.currentTarget.contains(event.target as Node)
    )
      return;
    if (event.key === 'Escape') {
      event.preventDefault();
      toggleSidebar();
    } else if (event.key === 'Tab') {
      const controls = Array.from(
        event.currentTarget.querySelectorAll<HTMLElement>(
          'a[href],button:not(:disabled),input:not(:disabled),[tabindex="0"]',
        ),
      ).filter(
        (node) =>
          node.tabIndex >= 0 &&
          !node.closest('[inert]') &&
          node.getClientRects().length &&
          getComputedStyle(node).visibility !== 'hidden',
      );
      const first = controls[0];
      const last = controls[controls.length - 1];
      if (event.target === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    }
  };

  useEffect(() => {
    function handleSearchShortcut(event: KeyboardEvent) {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setSearchOpen(true);
      }
    }

    document.addEventListener('keydown', handleSearchShortcut);
    return () => document.removeEventListener('keydown', handleSearchShortcut);
  }, []);

  // Older chats load as the end of the list scrolls into view; the list
  // scrolls with the sidebar column, so there is no inner scroller.
  const [olderLoading, setOlderLoading] = useState(false);
  const [olderError, setOlderError] = useState(false);
  const loadOlderConversations = () => {
    const list = conversations?.data ?? [];
    const last = list[list.length - 1];
    if (!last?.date || olderLoading) return;
    setOlderLoading(true);
    setOlderError(false);
    dispatch(loadOlderChats(token, { date: last.date, id: last.id }))
      .then((result) => {
        if (result === 'failed') setOlderError(true);
      })
      .finally(() => setOlderLoading(false));
  };
  // A page of the last workspace's older chats failed: not this one's.
  useEffect(() => {
    setOlderError(false);
  }, [workspaceId]);
  const olderSentinelRef = useScrollSentinel(
    loadOlderConversations,
    !!conversations?.hasMore &&
      !conversations.loading &&
      !olderLoading &&
      !olderError,
    conversations?.data?.length,
  );

  function fetchConversations() {
    return dispatch(refreshChats(token));
  }

  useEffect(() => {
    if (queries.length === 0) resetConversation();
  }, [conversations?.data, dispatch]);

  // Both return the request to ConfirmationModal: pending while it runs,
  // a failure stays in the dialog.
  // Clears the current workspace's chats only, as the dialog says.
  const deleteAllCopy = deleteAllChatsCopy(t, workspace);
  const handleDeleteAllConversations = () => {
    setIsDeletingConversation(true);
    return dispatch(deleteAllChats(token, workspaceId));
  };

  const handleDeleteConversation = (id: string) => {
    setIsDeletingConversation(true);
    return conversationService
      .delete(id, {}, token)
      .then((response: Response) => {
        if (!response.ok) throw new Error('Failed to delete conversation');
        // Out of the list at once, wherever it is, then refresh the top.
        dispatch(removeConversation(id));
        fetchConversations();
        resetConversation();
      });
  };

  const handleAgentClick = (agent: Agent) => {
    resetConversation();
    dispatch(setSelectedAgent(agent));
    closeNavOnMobile();
    navigate(agent.id ? agentChatPath(agent.id) : '/c/new');
  };

  const handleTogglePin = (agent: Agent) => {
    userService.togglePinAgent(agent.id ?? '', token).then((response) => {
      if (response.ok) {
        const updatePinnedStatus = (a: Agent) =>
          a.id === agent.id ? { ...a, pinned: !a.pinned } : a;
        dispatch(setAgents(agents?.map(updatePinnedStatus)));
        dispatch(setSharedAgents(sharedAgents?.map(updatePinnedStatus)));
      }
    });
  };

  // Where a loaded chat lives (owned agent / shared agent / none) and the
  // agent its page shows.
  const resolveConversationRoute = async (
    index: string,
    data: ConversationAgentFields,
  ): Promise<{ path: string; agent: Agent | null }> => {
    const plain = { path: `/c/${index}`, agent: null };
    if (!data.agent_id) return plain;

    if (data.is_shared_usage) {
      if (!data.shared_token) return plain;
      const sharedResponse = await userService.getSharedAgent(
        data.shared_token,
        token,
      );
      if (!sharedResponse.ok) return plain;
      const agent: Agent = await sharedResponse.json();
      return { path: sharedAgentPath(agent.shared_token), agent: null };
    }

    const agentResponse = await userService.getAgent(data.agent_id, token);
    if (!agentResponse.ok) return plain;
    const agent: Agent = await agentResponse.json();
    if (agent.shared_token) {
      return { path: sharedAgentPath(agent.shared_token), agent: null };
    }
    return { path: agentChatPath(data.agent_id, index), agent };
  };

  const handleConversationClick = async (index: string) => {
    try {
      // The agent resolves before the chat is applied, so the old chat
      // keeps its card until the new one shows with its own.
      let path = `/c/${index}`;
      const result = await dispatch(
        loadConversation({
          id: index,
          force: true,
          resolveAgent: async (data) => {
            const route = await resolveConversationRoute(index, data);
            path = route.path;
            return route.agent;
          },
        }),
      ).unwrap();
      // Stale: a newer load has already updated Redux; the URL is
      // wherever that newer flow lands, leave it alone.
      if (result.stale) return;
      navigate(result.data ? path : '/c/new');
    } catch (error) {
      console.error('Error handling conversation click:', error);
      navigate('/c/new');
    }
  };

  const resetConversation = () => {
    handleAbort();
    dispatch(setConversation([]));
    dispatch(
      updateConversationId({
        query: { conversationId: null },
      }),
    );
    dispatch(setSelectedAgent(null));
  };

  const newChat = () => {
    if (queries && queries?.length > 0) {
      resetConversation();
    }
    navigate('/c/new');
  };

  async function updateConversationName(updatedConversation: {
    name: string;
    id: string;
  }) {
    await conversationService
      .update(updatedConversation, token)
      .then((response) => response.json())
      .then((data) => {
        if (data?.success) {
          // A rename keeps the chat's date, so a chat past the newest page
          // is not in the refetch below: set its name here.
          const { id, name } = updatedConversation;
          dispatch(renameConversation({ id, name }));
          fetchConversations();
        }
      })
      .catch((err) => {
        console.error(err);
      });
  }

  useEffect(() => {
    setNavOpen(!isMobile);
  }, [isMobile]);

  // What the phone top bar names: the open chat, else the agent a new chat
  // is with. A plain new chat and every section (settings, admin, agent
  // pages) have none; sections carry their own page heading. A chat past the
  // sidebar's loaded page (opened from a link or search) takes the name its
  // load returned.
  const currentConversation = conversationId
    ? conversations?.data?.find((c) => c.id === conversationId)
    : undefined;
  // Edit agent is offered to a role that may open the edit page.
  const canEditSelectedAgent = canOpenAgentEditor(selectedAgent, agents);
  const mobileTitle = routeSection
    ? undefined
    : (currentConversation?.name ?? conversationName ?? selectedAgent?.name);

  return (
    <>
      {isMobile && navOpen && (
        <div
          className={cn(
            'animate-in fade-in-0 fixed inset-0 z-20',
            overlayScrim,
          )}
          onClick={toggleSidebar}
        />
      )}

      {/* Icon rail (desktop only, when sidebar collapsed) */}
      {!navOpen && !isMobile && (
        <nav className="bg-sidebar border-border scrollbar-overlay fixed top-0 left-0 z-10 hidden h-full w-14 flex-col items-center gap-2 overflow-x-hidden overflow-y-auto border-r py-3 lg:flex">
          <IconButton
            place="chrome"
            ref={railButton}
            aria-controls="app-sidebar"
            aria-expanded={false}
            label={t('navigation.openSidebar')}
            side="right"
            variant="ghost-muted"
            onClick={toggleSidebar}
          >
            <PanelLeftOpen aria-hidden />
          </IconButton>
          {activeSection ? (
            <SectionRail
              section={activeSection}
              activeItemKey={activeSectionItem?.key}
              isAdmin={isAdmin}
              onBack={exitSection}
              backLabel={backLabel}
            />
          ) : (
            <>
              {queries?.length > 0 && (
                <IconButton
                  place="chrome"
                  label={t('newChat')}
                  side="right"
                  variant="ghost-muted"
                  onClick={() => newChat()}
                >
                  <SquarePen aria-hidden />
                </IconButton>
              )}
              <IconButton
                place="chrome"
                label={t('activity.label')}
                aria-describedby={RAIL_STATUS_ID}
                side="right"
                variant="ghost-muted"
                className="relative"
                onClick={() => goToLevel(ACTIVITY_ROOT)}
              >
                <ActivityIcon aria-hidden />
                <ActivityNavBadge variant="rail" />
              </IconButton>
              <SidebarTeamEntry rail onNavigate={goToLevel} />
              <IconButton
                place="chrome"
                label={t('manageAgents')}
                side="right"
                variant="ghost-muted"
                onClick={() => {
                  dispatch(setSelectedAgent(null));
                  goToLevel(AGENTS_MANAGE_ROOT);
                }}
              >
                <LayoutGrid aria-hidden />
              </IconButton>
              {conversations?.data && conversations.data.length > 0 && (
                <IconButton
                  place="chrome"
                  label={t('modals.searchConversations.searchPlaceholder')}
                  side="right"
                  variant="ghost-muted"
                  onClick={() => setSearchOpen(true)}
                >
                  <Search aria-hidden />
                </IconButton>
              )}
              <div className="mt-auto flex flex-col items-center gap-2">
                <IconButton
                  place="chrome"
                  label={t('settings.label')}
                  side="right"
                  variant="ghost-muted"
                  onClick={() => goToLevel('/settings')}
                >
                  <Settings aria-hidden />
                </IconButton>
              </div>
            </>
          )}
        </nav>
      )}
      <nav
        id="app-sidebar"
        inert={!navOpen}
        onKeyDown={handleSidebarKey}
        className={cn(
          'bg-sidebar text-foreground fixed top-0 z-20 flex h-full w-72 flex-col border-r border-b-0 transition-[margin] duration-300 ease-in-out',
          !navOpen && '-ml-96 md:-ml-72',
        )}
      >
        <div
          className={
            'visible mt-2 flex h-12 w-full items-center justify-between gap-1 px-2'
          }
        >
          <div className="min-w-0 flex-1">
            <TeamSwitcher onNavigate={closeNavOnMobile} />
          </div>
          <IconButton
            place="chrome"
            ref={closeButton}
            closesOnEscape={isMobile}
            aria-controls="app-sidebar"
            aria-expanded={navOpen}
            label={
              navOpen
                ? t('navigation.closeSidebar')
                : t('navigation.openSidebar')
            }
            side="bottom"
            variant="ghost-muted"
            className="shrink-0"
            onClick={toggleSidebar}
          >
            {navOpen ? (
              <PanelLeftClose aria-hidden />
            ) : (
              <PanelLeftOpen aria-hidden />
            )}
          </IconButton>
        </div>
        {/* The chat list and the section nav swap places here. Both stay
            mounted so the conversation list keeps its scroll position while
            the user is away in a section. */}
        <div className="relative flex min-h-0 flex-1 overflow-hidden">
          <SidebarLevel depth={0} current={sidebarDepth}>
            <SidebarButton asChild className="mx-4 mt-4 flex">
              <NavLink
                to="/c/new"
                onClick={(event) => {
                  if (event.metaKey || event.ctrlKey || event.shiftKey) return;
                  closeNavOnMobile();
                  resetConversation();
                }}
              >
                <SquarePen
                  className="text-muted-foreground size-5 shrink-0"
                  aria-hidden
                />
                <span className="truncate">{t('newChat')}</span>
              </NavLink>
            </SidebarButton>
            <SidebarButton asChild className="mx-4 mt-2 flex">
              <NavLink
                to={ACTIVITY_ROOT}
                onClick={(event) => {
                  if (event.metaKey || event.ctrlKey || event.shiftKey) return;
                  event.preventDefault();
                  closeNavOnMobile();
                  goToLevel(ACTIVITY_ROOT);
                }}
              >
                <ActivityIcon
                  className="text-muted-foreground size-5 shrink-0"
                  aria-hidden
                />
                <span className="truncate">{t('activity.label')}</span>
                <ActivityNavBadge />
              </NavLink>
            </SidebarButton>
            <SidebarTeamEntry
              onNavigate={(path) => {
                closeNavOnMobile();
                goToLevel(path);
              }}
            />
            <div
              id="conversationsMainDiv"
              className="scrollbar-overlay min-h-0 flex-1 overflow-x-hidden overflow-y-auto"
            >
              {conversations?.loading && !isDeletingConversation && (
                <LoadingState
                  fill="parent"
                  size="sm"
                  className="pointer-events-none absolute inset-0"
                />
              )}
              {recentAgents?.length > 0 ? (
                <div>
                  <div className="my-auto mt-2 ml-2.75 flex h-9 items-center justify-between gap-4 rounded-3xl p-1">
                    <p className="mt-1 ml-4 text-sm font-semibold">
                      {t('navigation.agents')}
                    </p>
                    <IconButton
                      place="chrome"
                      label={t('manageAgents')}
                      variant="ghost-muted"
                      className="mr-1"
                      onClick={openManageAgents}
                    >
                      <LayoutGrid aria-hidden />
                    </IconButton>
                  </div>
                  <div>
                    <div>
                      {recentAgents.map((agent, idx) => {
                        const isCurrent =
                          agent.id === selectedAgent?.id && !conversationId;
                        return (
                          <div key={idx} className="group relative mx-4 mt-4">
                            <SidebarButton
                              asChild
                              /* eslint-disable-next-line shadcn/no-restyle -- the link and its pin button are siblings, so the row keeps its fill while the pointer is on the pin, and pr-10 keeps the name clear of it */
                              className="group-hover:bg-sidebar-accent flex w-full pr-10"
                            >
                              <Link
                                to={
                                  agent.id ? agentChatPath(agent.id) : '/c/new'
                                }
                                aria-current={isCurrent ? 'page' : undefined}
                                onClick={(event) => {
                                  if (
                                    event.metaKey ||
                                    event.ctrlKey ||
                                    event.shiftKey
                                  )
                                    return;
                                  event.preventDefault();
                                  handleAgentClick(agent);
                                }}
                              >
                                <div className="flex w-6 shrink-0 justify-center">
                                  <Avatar
                                    src={agent.image}
                                    alt=""
                                    shape="circle"
                                    className="overflow-hidden"
                                    imgClassName="size-6 object-contain"
                                  />
                                </div>
                                <span className="truncate" title={agent.name}>
                                  {agent.name}
                                </span>
                              </Link>
                            </SidebarButton>
                            <div
                              className={cn(
                                'absolute top-0.5 right-1.5 flex items-center',
                                !isMobile &&
                                  'invisible group-focus-within:visible group-hover:visible',
                              )}
                            >
                              <IconButton
                                place="row"
                                label={
                                  agent.pinned
                                    ? t('agents.card.unpin')
                                    : t('agents.card.pin')
                                }
                                icon={agent.pinned ? PinOff : Pin}
                                variant="ghost-on-accent"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  handleTogglePin(agent);
                                }}
                              />
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                </div>
              ) : (
                <SidebarButton asChild className="mx-4 my-auto mt-2 flex">
                  <NavLink
                    to={AGENTS_MANAGE_ROOT}
                    end
                    onClick={(event) => {
                      if (event.metaKey || event.ctrlKey || event.shiftKey)
                        return;
                      event.preventDefault();
                      closeNavOnMobile();
                      dispatch(setSelectedAgent(null));
                      goToLevel(AGENTS_MANAGE_ROOT);
                    }}
                  >
                    <LayoutGrid
                      className="text-muted-foreground size-5 shrink-0"
                      aria-hidden
                    />
                    <span className="truncate">{t('manageAgents')}</span>
                  </NavLink>
                </SidebarButton>
              )}
              {conversations?.data && conversations.data.length > 0 ? (
                <div className="mt-7">
                  <div className="my-auto mt-2 ml-2.75 flex h-9 items-center justify-between gap-4 rounded-3xl p-1">
                    <p className="mt-1 ml-4 text-sm font-semibold">
                      {t('chats')}
                    </p>
                    <IconButton
                      place="chrome"
                      label={t('modals.searchConversations.searchPlaceholder')}
                      variant="ghost-muted"
                      onClick={() => setSearchOpen(true)}
                      className="mr-1"
                    >
                      <Search aria-hidden />
                    </IconButton>
                  </div>
                  <div>
                    {(conversations.data ?? []).map((conversation) => (
                      <ConversationTile
                        key={conversation.id}
                        conversation={conversation}
                        selectConversation={(id) => handleConversationClick(id)}
                        onConversationClick={closeNavOnMobile}
                        onDeleteConversation={(id) =>
                          handleDeleteConversation(id)
                        }
                        onSave={(conversation) =>
                          updateConversationName(conversation)
                        }
                      />
                    ))}
                    {olderLoading
                      ? Array.from({ length: 3 }, (_, i) => (
                          <div
                            key={i}
                            aria-hidden="true"
                            className="mx-4 mt-4 flex h-9 items-center px-3"
                          >
                            <Skeleton className="h-3 w-3/4" />
                          </div>
                        ))
                      : null}
                    {olderError ? (
                      <LoadMoreStatus
                        loading={false}
                        error
                        done={false}
                        onRetry={() => {
                          setOlderError(false);
                          loadOlderConversations();
                        }}
                      />
                    ) : null}
                    <div
                      ref={olderSentinelRef}
                      aria-hidden="true"
                      className="h-px"
                    />
                  </div>
                </div>
              ) : (
                <></>
              )}
            </div>
          </SidebarLevel>
          <SidebarLevel depth={1} current={sidebarDepth}>
            {topPanel && (
              <SectionNav
                section={topPanel}
                activeItemKey={
                  topPanel === activeSection
                    ? activeSectionItem?.key
                    : undefined
                }
                isAdmin={isAdmin}
                onBack={exitSectionFrom(topPanel)}
                backLabel={backLabelFor(topPanel)}
                onNavigate={closeNavOnMobile}
              />
            )}
          </SidebarLevel>
          <SidebarLevel depth={2} current={sidebarDepth}>
            {nestedPanel && (
              <SectionNav
                section={nestedPanel}
                activeItemKey={
                  nestedPanel === activeSection
                    ? activeSectionItem?.key
                    : undefined
                }
                isAdmin={isAdmin}
                onBack={exitSectionFrom(nestedPanel)}
                backLabel={backLabelFor(nestedPanel)}
                onNavigate={closeNavOnMobile}
              />
            )}
          </SidebarLevel>
        </div>
        <div className="text-foreground flex h-auto shrink-0 flex-col justify-end">
          {/* Inside a section its own nav is the way around, so this entry
              would only duplicate what is already on screen. Entering settings
              no longer clears the conversation either, so the section's back
              button can return to it. */}
          <div
            className={cn(
              'flex flex-col gap-2 border-b py-2',
              inSection && 'hidden',
            )}
          >
            <SidebarButton asChild className="mx-4 my-auto flex">
              <Link
                to="/settings"
                onClick={(event) => {
                  if (event.metaKey || event.ctrlKey || event.shiftKey) return;
                  event.preventDefault();
                  closeNavOnMobile();
                  goToLevel('/settings');
                }}
              >
                <Settings
                  className="text-muted-foreground size-5 shrink-0"
                  aria-hidden
                />
                <p className="text-foreground text-sm">{t('settings.label')}</p>
              </Link>
            </SidebarButton>
          </div>
          <div className="text-foreground flex flex-col justify-end">
            <div className="flex items-center justify-between py-1">
              <Help />

              <div className="flex items-center gap-1 pr-4">
                {[
                  {
                    href: 'https://discord.gg/vN7YFfdMpj',
                    label: t('navigation.social.discord'),
                    Icon: Discord,
                  },
                  {
                    href: 'https://x.com/docsgptai',
                    label: t('navigation.social.x'),
                    Icon: Twitter,
                  },
                  {
                    href: 'https://github.com/arc53/docsgpt',
                    label: t('navigation.social.github'),
                    Icon: Github,
                  },
                ].map(({ href, label, Icon }) => (
                  <IconButton
                    key={href}
                    asChild
                    place="row"
                    variant="ghost-muted"
                    label={label}
                    hint={label + ' · ' + t('conversation.opensInNewTab')}
                  >
                    <a
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-description={t('conversation.opensInNewTab')}
                    >
                      <Icon aria-hidden />
                    </a>
                  </IconButton>
                ))}
              </div>
            </div>
          </div>
        </div>
      </nav>
      <MobileTopBar
        sidebarOpen={navOpen}
        sidebarButtonRef={mobileButton}
        onOpenSidebar={toggleSidebar}
        onNewChat={routeSection ? undefined : newChat}
        title={mobileTitle}
        agentImage={
          !routeSection && selectedAgent
            ? (selectedAgent.image ?? '')
            : undefined
        }
        conversationId={routeSection ? null : conversationId}
        onRename={updateConversationName}
        onDelete={handleDeleteConversation}
        editAgentPath={
          !routeSection && canEditSelectedAgent && selectedAgent
            ? agentEditPathFor(selectedAgent)
            : undefined
        }
      />
      <ConfirmationModal
        message={deleteAllCopy.message}
        description={deleteAllCopy.description}
        modalState={modalStateDeleteConv}
        setModalState={(state) => dispatch(setModalStateDeleteConv(state))}
        submitLabel={t('modals.deleteConv.delete')}
        handleSubmit={handleDeleteAllConversations}
        variant="destructive"
      />
      {uploadModalState === 'ACTIVE' && (
        <Upload
          receivedFile={[]}
          setModalState={setUploadModalState}
          isOnboarding={false}
          renderTab={null}
          close={() => setUploadModalState('INACTIVE')}
          onBrowseConnectors={() =>
            navigate('/settings/connectors?capability=sync')
          }
        ></Upload>
      )}
      <JWTModal
        modalState={showTokenModal ? 'ACTIVE' : 'INACTIVE'}
        handleTokenSubmit={handleTokenSubmit}
      />
      {searchOpen && (
        <SearchConversationsModal
          close={() => setSearchOpen(false)}
          conversations={conversations?.data ?? []}
          token={token}
          onSelectConversation={(id) => {
            handleConversationClick(id);
            closeNavOnMobile();
          }}
        />
      )}
    </>
  );
}
