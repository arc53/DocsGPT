import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { ListRow } from '@/components/ui/list-row';

import { useSignInAgain } from '../connectors/SignInAgainNotice';
import { isTeamConnection } from '../connectors/teamConnections';
import type { Connection } from '../connectors/types';
import { formatCount } from '../utils/dateTimeUtils';
import { formatRunTime } from './format';

// Names and times carry slashes: React escapes on render.
const NO_ESCAPE = { interpolation: { escapeValue: false } } as const;

/**
 * Needs you's rows for connections to sign in to again
 * (`selectActivityReconnects`). The caller's own account goes to its
 * Connectors page; a team's account, listed only to the team's owner and
 * Admins, says what it feeds and since when, and reconnects as the team's
 * in place (the team Connectors page's Reconnect), or on its connector page
 * when the wizard can't redo its sign-in.
 *
 * Args:
 *   connections: The connections to list.
 *   leading: The rows' leading tile, as Needs you draws its others.
 */
export default function ReconnectRows({
  connections,
  leading,
}: {
  connections: Connection[];
  leading: ReactNode;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { reconnect, modals } = useSignInAgain();

  const teamMeta = (connection: Connection) =>
    [
      t('activity.now.teamConnection'),
      connection.source_count > 0 &&
        t('activity.now.feedsSources', {
          count: connection.source_count,
          formatted: formatCount(connection.source_count),
        }),
      connection.broken_since &&
        t('activity.now.since', {
          ...NO_ESCAPE,
          time: formatRunTime(connection.broken_since),
        }),
    ]
      .filter(Boolean)
      .join(' · ');

  return (
    <>
      {connections.map((connection) => {
        const team = isTeamConnection(connection);
        return (
          <ListRow
            key={connection.id}
            leading={leading}
            title={t('activity.now.reconnect', {
              ...NO_ESCAPE,
              name: connection.display_name || connection.name,
            })}
            description={team ? teamMeta(connection) : connection.account_label}
            trailing={
              <Button
                type="button"
                variant="outline"
                size="sm"
                shape="pill"
                onClick={() =>
                  team
                    ? reconnect(connection)
                    : navigate('/settings/connectors')
                }
              >
                {t('activity.now.reconnectAction')}
              </Button>
            }
          />
        );
      })}
      {modals}
    </>
  );
}
