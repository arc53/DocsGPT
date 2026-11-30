import { Check } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { formatRunTime } from '../activity/format';
import connectorsService from '../api/services/connectorsService';
import { Button } from '../components/ui/button';
import { useDeadlineClock } from '../hooks/useDeadlineClock';
import { selectToken } from '../preferences/preferenceSlice';

/**
 * The Connect card's "Tell the Admins" on a team's broken account, which
 * only the team's owner and Admins can reconnect: it sends them the
 * reconnect notice again, then reads "Admins were told at 09:12". The server
 * allows one tell a day per account, across members, and says when it
 * happened and until when it holds; the card asks it on mount, so the line
 * survives a reload and shows a tell another member made, and gives the link
 * back once the tell no longer holds.
 *
 * Args:
 *   connectionId: The team's connection (`team_connection_id`).
 *   toldAt: When they were told, as the card was saved; shown until the
 *     server answers.
 */
export default function TellAdmins({
  connectionId,
  toldAt: savedToldAt,
}: {
  connectionId: string;
  toldAt?: string | null;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [toldAt, setToldAt] = useState<string | null>(savedToldAt ?? null);
  // When the tell stops holding, as the server says; unknown for the saved
  // time until the mount's read answers.
  const [toldUntil, setToldUntil] = useState<string | null>(null);
  const now = useDeadlineClock([toldUntil]);
  const lapsed = toldUntil !== null && Date.parse(toldUntil) <= now;
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  // A tell made here outranks the mount's read, should that answer later.
  const toldHere = useRef(false);

  useEffect(() => {
    let current = true;
    connectorsService
      .getAdminsTold(connectionId, token)
      .then((response) => {
        if (current && response?.success && !toldHere.current) {
          setToldAt(response.told_at ?? null);
          setToldUntil(response.told_until ?? null);
        }
      })
      .catch(() => undefined);
    return () => {
      current = false;
    };
  }, [connectionId, token]);

  const tell = async () => {
    setBusy(true);
    setFailed(false);
    let told = false;
    try {
      const response = await connectorsService.tellAdmins(connectionId, token);
      if (response?.success && response.told_at) {
        toldHere.current = true;
        told = true;
        setToldAt(response.told_at);
        setToldUntil(response.told_until ?? null);
      }
    } catch {
      // Said below; the link stays, to try again.
    } finally {
      setBusy(false);
      if (!told) setFailed(true);
    }
  };

  if (toldAt && !lapsed) {
    return (
      <span
        role="status"
        className="text-muted-foreground inline-flex items-center gap-1.5 text-xs"
      >
        <Check aria-hidden className="size-3.5" />
        {t('conversation.toolApproval.adminsTold', {
          time: formatRunTime(toldAt),
          interpolation: { escapeValue: false },
        })}
      </span>
    );
  }
  return (
    <>
      <Button
        type="button"
        variant="link"
        size="xs"
        disabled={busy}
        onClick={() => void tell()}
      >
        {t('conversation.toolApproval.tellAdmins')}
      </Button>
      {failed && (
        <p role="alert" className="text-destructive basis-full text-xs">
          {t('conversation.toolApproval.tellAdminsFailed')}
        </p>
      )}
    </>
  );
}
