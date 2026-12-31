import { StatusTag } from '@/components/ui/status-mark';
import { useEffect, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import AnswerBy from './AnswerBy';
import { Button } from '../components/ui/button';
import ConnectorIcon from '../connectors/ConnectorIcon';
import {
  loadConnectors,
  selectConnections,
  selectConnectorCatalog,
  selectConnectorsLoaded,
} from '../connectors/connectorsSlice';
import { connectorIconKey } from '../connectors/i18n';
import { reconnectsInPlace } from '../connectors/launchRules';
import useConnectorLauncher from '../connectors/useConnectorLauncher';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import { toolCallTitle } from '../utils/streamingStatusUtils';
import {
  HeldDecisionBadge,
  UndoDecisionButton,
  useTurnApprovals,
  WaitingForOthersNote,
} from './heldDecision';
import TellAdmins from './TellAdmins';
import ToolCallCard from './ToolCallCard';
import type { ToolCallsType } from './types';

/**
 * The approval card's "Connect to continue" variant: a paused call to a tool
 * whose account needs signing in. Connecting keeps the call pending; Continue
 * resumes it with the new connection, Skip denies it. A tool that runs on its
 * owner's account can only be fixed by the owner, so it offers Skip alone;
 * on a team's account, also "Tell the Admins" (who can reconnect it).
 * Beside other cards in the same turn, Continue or Skip is held until they
 * are decided too, and can be undone until then.
 */
export default function ConnectToolCallBar({
  toolCall,
  onToolAction,
}: {
  toolCall: ToolCallsType;
  onToolAction?: (callId: string, decision: 'approved' | 'denied') => void;
}) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  const catalog = useSelector(selectConnectorCatalog);
  const loaded = useSelector(selectConnectorsLoaded);
  const connections = useSelector(selectConnections);
  // The launcher refreshes the store whenever its dialog closes, cancelled or
  // not, so readiness comes from the connections themselves.
  const { launch, modals } = useConnectorLauncher();
  const required = toolCall.connection_required;
  const connector = catalog.find((c) => c.key === required?.connector_key);
  // A missing account is ready once one for the service works; an account
  // that needed signing in again, once it works again.
  const ready = required?.connection_id
    ? connections.some(
        (c) => c.id === required.connection_id && c.status === 'connected',
      )
    : connections.some(
        (c) =>
          c.connector_key === required?.connector_key &&
          c.status === 'connected',
      );
  const name = required?.connector_name || connector?.name || null;
  const ownerAccount = !!required?.owner_account;
  const missing = required?.status === 'missing';
  const noEscape = { interpolation: { escapeValue: false } } as const;
  const held = toolCall.local_decision;
  const { undecided } = useTurnApprovals(toolCall.call_id);
  useEffect(() => {
    if (!loaded) dispatch(loadConnectors({ token }));
  }, [loaded, dispatch, token]);

  const connect = () => {
    // No account yet: connect one. The caller's own account that needs
    // signing in again is reconnected right here (every tool and source on
    // it heals). Custom MCP servers and anyone else's account go to the
    // drawer.
    if (connector && required?.status === 'missing') {
      launch(connector);
      return;
    }
    const inPlace = !!connector && reconnectsInPlace(connector);
    if (connector && required?.connection_id && inPlace) {
      launch(connector, {
        mode: 'reconnect',
        connectionId: required.connection_id,
      });
      return;
    }
    navigate(
      `/settings/connectors${connector ? `?connector=${encodeURIComponent(connector.key)}` : ''}`,
    );
  };

  // The owner's account is theirs to reconnect; Continue would resume on it
  // while it is still broken.
  let message: string;
  let state: ReactNode;
  let primary: ReactNode = null;
  if (ownerAccount) {
    message =
      required?.owner_name && name
        ? t('conversation.toolApproval.ownerReconnect', {
            name,
            owner: required.owner_name,
            ...noEscape,
          })
        : t('conversation.toolApproval.ownerReconnectGeneric');
    state = (
      <StatusTag
        level="warning"
        label={t('settings.connectors.status.needsReconnecting')}
      />
    );
  } else if (ready) {
    message = name
      ? t('conversation.toolApproval.connectedTitle', { name, ...noEscape })
      : t('conversation.toolApproval.connectedGeneric');
    state = (
      <StatusTag
        level="success"
        label={t('settings.connectors.status.connected')}
      />
    );
    primary = (
      <Button
        place="row"
        type="button"
        onClick={() => onToolAction?.(toolCall.call_id, 'approved')}
      >
        {t('conversation.toolApproval.continue')}
      </Button>
    );
  } else if (missing) {
    message = name
      ? t('conversation.toolApproval.connectTitle', { name, ...noEscape })
      : t('conversation.toolApproval.connectTitleGeneric');
    state = (
      <StatusTag
        level="warning"
        label={t('conversation.toolApproval.state.notConnected')}
      />
    );
    primary = (
      <Button place="row" type="button" onClick={connect}>
        {name
          ? t('conversation.toolApproval.connect', { name, ...noEscape })
          : t('settings.connectors.status.connect')}
      </Button>
    );
  } else {
    message = name
      ? t('settings.connectors.health.pickerNotice', { name, ...noEscape })
      : t('conversation.toolApproval.reconnectGeneric');
    state = (
      <StatusTag
        level="warning"
        label={t('settings.connectors.status.needsReconnecting')}
      />
    );
    primary = (
      <Button place="row" type="button" onClick={connect}>
        {t('settings.connectors.status.reconnect')}
      </Button>
    );
  }

  return (
    <ToolCallCard
      icon={
        <ConnectorIcon
          icon={connector?.icon ?? connectorIconKey(required?.connector_key)}
          className="size-5"
        />
      }
      title={toolCallTitle(
        { ...toolCall, connector_name: toolCall.connector_name ?? name },
        t,
      )}
      state={held ? <HeldDecisionBadge decision={held} /> : state}
      actions={
        held ? (
          !held.sent && <UndoDecisionButton callId={toolCall.call_id} />
        ) : (
          <>
            {primary}
            <Button
              place="row"
              type="button"
              variant="ghost"
              onClick={() => onToolAction?.(toolCall.call_id, 'denied')}
            >
              {t('conversation.toolApproval.skip')}
            </Button>
            {ownerAccount && required?.team_connection_id && (
              <TellAdmins
                connectionId={required.team_connection_id}
                toldAt={required.admins_told_at}
              />
            )}
          </>
        )
      }
    >
      <p>{message}</p>
      {toolCall.expires_at && <AnswerBy expiresAt={toolCall.expires_at} />}
      {held && undecided > 0 && <WaitingForOthersNote />}
      {modals}
    </ToolCallCard>
  );
}
