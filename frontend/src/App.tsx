import { envVar } from '@/env';
import './locale/i18n';

import { lazy, Suspense, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { Outlet, Route, Routes, useLocation } from 'react-router-dom';

import { cn } from '@/lib/utils';

import Admin from './admin';
import Agents from './agents';
import SharedAgentGate from './agents/SharedAgentGate';
import { selectWorkflowPreviewOpen } from './agents/workflow/workflowPreviewSlice';
import { onAccountDeactivated } from './api/accountRefusal';
import DocsGPTMark from './assets/logo-b.svg';
import DocsGPTMarkWhite from './assets/logo-w.svg';
import ActionButtons from './components/ActionButtons';
import AdminRoute from './components/AdminRoute';
import ErrorBoundary from './components/ErrorBoundary';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';
import { Button } from './components/ui/button';
import { ToastViewport } from './components/ui/toast';
import {
  createToastAvoidRegistry,
  ToastAvoidContext,
} from './components/ui/toast-layout';
import UploadToast from './components/UploadToast';
import Conversation from './conversation/Conversation';
import { SharedConversation } from './conversation/SharedConversation';
import { EventStreamProvider } from './events/EventStreamProvider';
import { useDarkTheme, useMediaQuery } from './hooks';
import useDataInitializer from './hooks/useDataInitializer';
import useTokenAuth from './hooks/useTokenAuth';
import ConnectorCallback from './connectors/ConnectorCallback';
import ApprovalPage from './monitors/ApprovalPage';
import Navigation from './Navigation';
import { outletBoundaryKey } from './navigation/outletBoundaryKey';
import { getSectionForPath } from './navigation/sections';
import { SidebarLevelProvider } from './navigation/SidebarLevelProvider';
import PageNotFound from './PageNotFound';
import useWorkspaceLanding from './workspace/useWorkspaceLanding';
import { selectWorkspaceId } from './workspace/workspaceSlice';

// Dev-only style guide (see frontend/DESIGN.md). The DEV guard around the
// import lets the bundler drop the chunk from production builds entirely.
const DesignSystem = import.meta.env.DEV
  ? lazy(() => import('./design/DesignSystem'))
  : null;
import Activity from './activity';
import Setting from './settings';
import Teams from './settings/Teams';
import Notification from './components/Notification';
import WaitingToast from './notifications/WaitingToast';
import TeamNotificationToast from './notifications/TeamNotificationToast';
import ActionToast from './notifications/ActionToast';
import ConnectionHealthToast from './notifications/ConnectionHealthToast';
import DeviceSaveToast from './notifications/DeviceSaveToast';
import BackgroundNotifications from './backgroundJobs/BackgroundNotifications';

function AuthWrapper({ children }: { children: React.ReactNode }) {
  const { t } = useTranslation();
  const {
    authType,
    authConfigFailed,
    isAuthLoading,
    oidcFailed,
    oidcErrorCode,
    oidcProviderName,
    retryOidcLogin,
  } = useTokenAuth();
  useDataInitializer(isAuthLoading || oidcFailed, authType);
  const [isDarkTheme] = useDarkTheme();
  // Every request is refused from then on, so the app gives way to the reason.
  const [accountDeactivated, setAccountDeactivated] = useState(false);
  useEffect(() => onAccountDeactivated(() => setAccountDeactivated(true)), []);

  if (authConfigFailed) {
    // Retry both startup config reads on this page without assuming SSO.
    return (
      <main className="bg-background flex min-h-dvh flex-col justify-center p-4">
        <EmptyState
          illustration="none"
          tone="destructive"
          titleAs="h1"
          title={t('auth.configLoadError')}
          onRetry={() => window.location.reload()}
        />
      </main>
    );
  }
  if (accountDeactivated && authType !== 'oidc') {
    return (
      <main className="bg-background flex min-h-dvh flex-col justify-center p-4">
        <EmptyState
          illustration="none"
          tone="destructive"
          titleAs="h1"
          title={t('auth.accountDisabled')}
          onRetry={() => window.location.reload()}
        />
      </main>
    );
  }
  // With SSO the same screen also offers to sign in with another account.
  if (oidcFailed || accountDeactivated) {
    const message =
      oidcErrorCode === 'not_authorized'
        ? t('auth.notAuthorized')
        : accountDeactivated || oidcErrorCode === 'account_disabled'
          ? t('auth.accountDisabled')
          : oidcErrorCode === 'auth_unavailable'
            ? t('auth.unavailable')
            : t('auth.signInToContinue');
    return (
      <div className="flex h-dvh flex-col items-center justify-center gap-6">
        <img
          src={isDarkTheme ? DocsGPTMarkWhite : DocsGPTMark}
          alt="DocsGPT"
          className="h-14 w-auto"
        />
        <p className="text-foreground max-w-md px-6 text-center text-sm">
          {message}
        </p>
        <Button
          place="row"
          type="button"
          onClick={retryOidcLogin}
          data-testid="oidc-signin"
        >
          {oidcProviderName
            ? t('auth.signInWith', { provider: oidcProviderName })
            : t('auth.signInWithSSO')}
        </Button>
      </div>
    );
  }
  if (isAuthLoading) {
    return <LoadingState fill="screen" />;
  }
  return <EventStreamProvider>{children}</EventStreamProvider>;
}

function MainLayout() {
  const { isMobile } = useMediaQuery();
  const [navOpen, setNavOpen] = useState(!isMobile);
  const location = useLocation();
  // Settings and admin pages keep the profile menu but drop the chat actions:
  // the conversation now survives the trip, so "share" would target a chat
  // that isn't on screen.
  const inSection = Boolean(getSectionForPath(location.pathname));
  // The workflow Preview drawer occupies the right edge; move the toast
  // stack to the bottom-left while it's open so it stays visible without
  // covering the drawer's attach/send controls.
  const previewOpen = useSelector(selectWorkflowPreviewOpen);
  // The composers the toast stack keeps clear of (see useAvoidToasts).
  const [toastAvoid] = useState(createToastAvoidRegistry);
  // A switch remounts the page, so every page loads its lists again from the
  // new workspace; the sidebar stays mounted and follows the id itself.
  const workspaceId = useSelector(selectWorkspaceId);
  useWorkspaceLanding();

  return (
    <SidebarLevelProvider>
      <ToastAvoidContext.Provider value={toastAvoid}>
        <div className="bg-background relative h-dvh overflow-hidden">
          <Navigation navOpen={navOpen} setNavOpen={setNavOpen} />
          <ActionButtons showShare={!inSection} />
          <div
            className={cn(
              'h-[calc(100dvh-56px)] overflow-auto transition-[margin] duration-300 ease-in-out lg:h-dvh',
              !isMobile ? (navOpen ? 'lg:ml-72' : 'lg:ml-14') : 'ml-0 lg:ml-16',
            )}
          >
            {/* Contain route render crashes so navigation stays usable;
            any navigation clears a crash, and leaving a page remounts it. */}
            <ErrorBoundary
              key={outletBoundaryKey(location.pathname)}
              resetKey={location.pathname}
            >
              <Outlet key={workspaceId} />
            </ErrorBoundary>
          </div>
          {/* The one toast stack (and live region) for the app. Each toast
          renders only its cards, top to bottom: team notifications, what
          waits for the person (requests, approvals, questions), uploads,
          action results. It rises above a composer it would cover. */}
          <ToastViewport
            className={cn(previewOpen && 'right-auto left-2')}
            onMouseDown={(e) => e.stopPropagation()}
          >
            <TeamNotificationToast />
            <BackgroundNotifications />
            <ConnectionHealthToast />
            <WaitingToast />
            <UploadToast />
            <DeviceSaveToast />
            <ActionToast />
          </ToastViewport>
        </div>
      </ToastAvoidContext.Provider>
    </SidebarLevelProvider>
  );
}
export default function App() {
  const [, , componentMounted] = useDarkTheme();
  const location = useLocation();
  const [showNotification, setShowNotification] = useState<boolean>(() => {
    const saved = localStorage.getItem('showNotification');
    return saved ? JSON.parse(saved) : true;
  });
  const notificationText = envVar('VITE_NOTIFICATION_TEXT');
  const notificationLink = envVar('VITE_NOTIFICATION_LINK');
  // Hide the changelog banner on public share routes — those pages are
  // embedded / shared externally and shouldn't carry product chrome — and in
  // the connector sign-in pop-up.
  const isPublicShareRoute =
    location.pathname.startsWith('/share/') ||
    location.pathname.startsWith('/shared/') ||
    location.pathname.startsWith('/approve/') ||
    location.pathname.startsWith('/connectors/callback');
  if (!componentMounted) {
    return <div />;
  }
  return (
    <div className="relative h-full overflow-hidden">
      {notificationLink &&
        notificationText &&
        showNotification &&
        !isPublicShareRoute && (
          <Notification
            notificationText={notificationText}
            notificationLink={notificationLink}
            handleCloseNotification={() => {
              setShowNotification(false);
              localStorage.setItem('showNotification', 'false');
            }}
          />
        )}
      <Routes>
        <Route
          element={
            <AuthWrapper>
              <MainLayout />
            </AuthWrapper>
          }
        >
          <Route index element={<Conversation />} />
          {/* One dynamic route (accepting "new" or a UUID) so the
              /c/new → /c/<id> replace doesn't remount Conversation. */}
          <Route path="/c/:conversationId" element={<Conversation />} />
          <Route
            path="/agents/:agentId/c/:conversationId"
            element={<Conversation />}
          />
          <Route path="/activity/*" element={<Activity />} />
          <Route path="/settings/*" element={<Setting />} />
          <Route path="/teams/*" element={<Teams />} />
          <Route path="/agents/*" element={<Agents />} />
          <Route
            path="/admin/*"
            element={
              <AdminRoute>
                <Admin />
              </AdminRoute>
            }
          />
        </Route>
        <Route path="/share/:identifier" element={<SharedConversation />} />
        <Route path="/shared/agent/:agentId" element={<SharedAgentGate />} />
        {/* Where connector OAuth sign-ins return; finished with the user's login. */}
        <Route
          path="/connectors/callback"
          element={
            <AuthWrapper>
              <ConnectorCallback />
            </AuthWrapper>
          }
        />
        {/* Public: a human approval link (the token is the credential). */}
        <Route path="/approve/:token" element={<ApprovalPage />} />
        {DesignSystem && (
          <Route
            path="/design"
            element={
              <Suspense fallback={null}>
                <DesignSystem />
              </Suspense>
            }
          />
        )}
        <Route path="/*" element={<PageNotFound />} />
      </Routes>
    </div>
  );
}
