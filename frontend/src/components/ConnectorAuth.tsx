import React, { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { selectToken } from '../preferences/preferenceSlice';
import { isTrustedConnectorMessage } from '../utils/connectorAuthUtils';
import { Alert, AlertAction, AlertDescription } from './ui/alert';
import { Button } from './ui/button';

interface ConnectorAuthOptions {
  provider: string;
  /** Reconnect this connection (the same account) rather than add one. */
  connectionId?: string;
  /**
   * GitHub: open the GitHub App's installation page (where the repositories
   * it can read are chosen) instead of the sign-in page.
   */
  install?: boolean;
  /**
   * `team`: a new account is connected for the current team (its Admins).
   * Explicit, never inferred from the workspace: a sign-in from a team's
   * chat still connects the person's own account.
   */
  owner?: 'team';
  onSuccess: (data: { connection_id: string; user_email: string }) => void;
  onError: (error: string) => void;
}

interface ConnectorAuthProps extends ConnectorAuthOptions {
  label?: string;
  /** The service's glyph on the sign-in button (e.g. a `ConnectorIcon`). */
  icon?: React.ReactNode;
  isConnected?: boolean;
  userEmail?: string;
  onDisconnect?: () => void;
  errorMessage?: string;
}

/**
 * The OAuth pop-up sign-in: returns the function to call from a click. It
 * opens the pop-up inside the gesture, points it at the provider and reports
 * the connection (or an error) once the app's callback page answers. That
 * page finishes the sign-in with the user's own login (see ConnectorCallback).
 */
export function useConnectorAuth({
  provider,
  connectionId,
  install = false,
  owner,
  onSuccess,
  onError,
}: ConnectorAuthOptions): () => void {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const completedRef = useRef(false);
  const intervalRef = useRef<number | null>(null);
  const authWindowRef = useRef<Window | null>(null);
  // Origin the OAuth callback page is served from, as reported by the backend.
  const callbackOriginRef = useRef<string | null>(null);
  // Hold the exact listener identity so unmount cleanup removes the same fn.
  const messageHandlerRef = useRef<((event: MessageEvent) => void) | null>(
    null,
  );
  // Tracks mount status so async ``fetch`` resolves after unmount don't
  // call ``onSuccess`` / ``onError`` on a vanished parent.
  const mountedRef = useRef(true);

  const cleanup = () => {
    if (intervalRef.current) {
      clearInterval(intervalRef.current);
      intervalRef.current = null;
    }
    if (messageHandlerRef.current) {
      window.removeEventListener('message', messageHandlerRef.current as any);
      messageHandlerRef.current = null;
    }
  };

  const handleAuthMessage = (event: MessageEvent) => {
    // Only the popup we opened, on the callback origin, may report a result.
    if (
      !isTrustedConnectorMessage(
        event,
        authWindowRef.current,
        callbackOriginRef.current,
      )
    ) {
      return;
    }
    const successGeneric = event.data?.type === 'connector_auth_success';
    const successProvider = event.data?.type === `${provider}_auth_success`;
    const errorProvider =
      event.data?.type === `${provider}_auth_error` ||
      event.data?.type === 'connector_auth_error';

    if (successGeneric || successProvider) {
      completedRef.current = true;
      cleanup();
      authWindowRef.current = null;
      onSuccess({
        connection_id: event.data.connection_id,
        user_email:
          event.data.user_email ||
          t('modals.uploadDoc.connectors.auth.connectedUser'),
      });
    } else if (errorProvider) {
      completedRef.current = true;
      cleanup();
      authWindowRef.current = null;
      onError(
        event.data.error || t('modals.uploadDoc.connectors.auth.authFailed'),
      );
    }
  };

  const handleAuth = () => {
    completedRef.current = false;
    // Close any popup left over from a previous click before wiping
    // the ref — otherwise the old window keeps living with no
    // interval watching it and no listener handling its messages.
    if (authWindowRef.current && !authWindowRef.current.closed) {
      authWindowRef.current.close();
    }
    authWindowRef.current = null;
    cleanup();

    // Synchronous popup inside the click; navigated below after the
    // async URL fetch resolves. Otherwise Safari blocks it as non-gesture.
    const authWindow = window.open(
      'about:blank',
      `${provider}-auth`,
      'width=500,height=600,scrollbars=yes,resizable=yes',
    );
    if (!authWindow) {
      onError(t('modals.uploadDoc.connectors.auth.popupBlocked'));
      return;
    }
    authWindowRef.current = authWindow;

    (async () => {
      try {
        const authResponse = await userService.getConnectorAuthUrl(
          provider,
          token,
          connectionId,
          install,
          owner,
        );
        if (!mountedRef.current) {
          authWindow.close();
          return;
        }

        if (!authResponse.ok) {
          authWindow.close();
          throw new Error(
            `${t('modals.uploadDoc.connectors.auth.authUrlFailed')}: ${authResponse.status}`,
          );
        }

        const authData = await authResponse.json();
        if (!mountedRef.current) {
          authWindow.close();
          return;
        }
        if (!authData.success || !authData.authorization_url) {
          authWindow.close();
          throw new Error(
            authData.error ||
              t('modals.uploadDoc.connectors.auth.authUrlFailed'),
          );
        }

        if (authWindow.closed) {
          // User closed the placeholder before we resolved.
          authWindowRef.current = null;
          onError(t('modals.uploadDoc.connectors.auth.authCancelled'));
          return;
        }
        callbackOriginRef.current = authData.callback_origin || null;
        authWindow.location.href = authData.authorization_url;

        messageHandlerRef.current = handleAuthMessage;
        window.addEventListener('message', handleAuthMessage as any);

        const checkClosed = window.setInterval(() => {
          if (authWindow.closed) {
            clearInterval(checkClosed);
            intervalRef.current = null;
            if (messageHandlerRef.current) {
              window.removeEventListener(
                'message',
                messageHandlerRef.current as any,
              );
              messageHandlerRef.current = null;
            }
            authWindowRef.current = null;
            if (!completedRef.current) {
              onError(t('modals.uploadDoc.connectors.auth.authCancelled'));
            }
          }
        }, 1000);
        intervalRef.current = checkClosed;
      } catch (error) {
        if (!authWindow.closed) {
          authWindow.close();
        }
        authWindowRef.current = null;
        if (!mountedRef.current) return;
        onError(
          error instanceof Error
            ? error.message
            : t('modals.uploadDoc.connectors.auth.authFailed'),
        );
      }
    })();
  };

  useEffect(() => {
    // Re-arm on mount; React 19 strict-mode's double-invoke would otherwise
    // leave this stuck at false from the prior cleanup, aborting later awaits.
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      cleanup();
      if (authWindowRef.current && !authWindowRef.current.closed) {
        authWindowRef.current.close();
      }
      authWindowRef.current = null;
    };
  }, []);

  return handleAuth;
}

const ConnectorAuth: React.FC<ConnectorAuthProps> = ({
  provider,
  connectionId,
  onSuccess,
  onError,
  label,
  icon,
  isConnected = false,
  userEmail = '',
  onDisconnect,
  errorMessage,
}) => {
  const { t } = useTranslation();
  const handleAuth = useConnectorAuth({
    provider,
    connectionId,
    onSuccess,
    onError,
  });

  return (
    <div className="flex flex-col gap-4">
      {errorMessage && (
        <Alert variant="destructive">
          <AlertDescription>{errorMessage}</AlertDescription>
        </Alert>
      )}

      {isConnected ? (
        <Alert variant="success">
          <AlertDescription className="flex items-center justify-between">
            <span className="min-w-0">
              {t('modals.uploadDoc.connectors.auth.connectedAs', {
                email: userEmail,
              })}
            </span>
            {onDisconnect && (
              <AlertAction onClick={onDisconnect} className="ml-2 shrink-0">
                {t('modals.uploadDoc.connectors.auth.disconnect')}
              </AlertAction>
            )}
          </AlertDescription>
        </Alert>
      ) : (
        <Button
          place="row"
          type="button"
          onClick={handleAuth}
          className="w-full"
        >
          {icon}
          {label}
        </Button>
      )}
    </div>
  );
};

export default ConnectorAuth;
