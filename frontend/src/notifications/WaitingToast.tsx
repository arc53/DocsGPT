import { X } from 'lucide-react';
import { useEffect, useId } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { Link, useLocation, useNavigate } from 'react-router-dom';

import { Button } from '../components/ui/button';
import {
  Toast,
  ToastActions,
  ToastContent,
  ToastFooter,
  ToastHeader,
  ToastItem,
  ToastStatus,
  ToastTitle,
} from '../components/ui/toast';
import { ACTIVITY_ROOT } from '../activity/paths';
import { conversationIdFromPath } from '../backgroundJobs/backgroundListener';
import { usePageAttended } from '../backgroundJobs/usePageVisible';
import { useDeadlineClock } from '../hooks/useDeadlineClock';
import {
  approvalTitle,
  NO_ESCAPE,
  REQUEST_PARAM,
  requestOrigin,
  requestPath,
} from '../personRequests/format';
import type { AppDispatch } from '../store';
import { formatCount } from '../utils/dateTimeUtils';
import { switchOnArrival } from '../workspace/landing';
import { PERSONAL_WORKSPACE } from '../workspace/requestWorkspace';
import {
  selectWorkspaceId,
  selectWorkspaces,
} from '../workspace/workspaceSlice';
import { showActionToast } from './actionToastSlice';
import {
  dismissKey,
  dismissWaiting,
  selectDismissedWaiting,
  selectWaitingItems,
  selectWaitingMore,
} from './waitingSlice';
import type { WaitingItem } from './waitingTypes';

/** Rows past this many scroll inside the card. */
const SCROLL_AFTER = 4;

/** When a row stops waiting on its own: a request's deadline, a pause's expiry. */
const endsAt = (item: WaitingItem): string | null | undefined =>
  item.kind === 'request' ? item.deadline : item.expires_at;

const newestFirst = (a: WaitingItem, b: WaitingItem) =>
  Date.parse(b.created_at ?? '') - Date.parse(a.created_at ?? '') || 0;

/**
 * One "Waiting for you" card for everything that waits for the person, from
 * every workspace: requests they are asked, tool approvals in their chats and
 * the assistant's questions (decision H6). Each row says what it is, and in
 * a muted line under it its workspace and where it comes from; Review goes
 * there (switching workspace first when it lives in another one).
 *
 * The rows are `waitingSlice`'s: loaded at start (so they survive a reload)
 * and kept current by the `request.*`, `tool.approval.*` and notice events.
 * A row leaves when it is settled, when its time runs out, or once its chat
 * is opened; it is out of the way while its chat or its request's panel is
 * on screen. Close hides the rows shown until something new waits.
 */
export default function WaitingToast() {
  const { t, i18n } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const location = useLocation();
  const attended = usePageAttended();
  const items = useSelector(selectWaitingItems);
  const more = useSelector(selectWaitingMore);
  const dismissed = useSelector(selectDismissedWaiting);
  const currentWorkspace = useSelector(selectWorkspaceId);
  const workspaces = useSelector(selectWorkspaces);
  const idBase = useId();

  const onChat = conversationIdFromPath(location.pathname);
  const openPanel =
    location.pathname === ACTIVITY_ROOT ||
    location.pathname.startsWith(`${ACTIVITY_ROOT}/`)
      ? new URLSearchParams(location.search).get(REQUEST_PARAM)
      : null;

  // When a row closed on the toast may show again.
  const lapses = items.flatMap((item) => {
    const until = dismissed.get(dismissKey(item));
    return until === undefined ? [] : [new Date(until).toISOString()];
  });
  // Read again when the soonest row runs out, so it leaves on time, or when
  // a closure lapses, so its row comes back.
  const now = useDeadlineClock([...items.map(endsAt), ...lapses]);
  const shown: WaitingItem[] = [];
  const seen: string[] = [];
  for (const item of items) {
    const key = dismissKey(item);
    if ((dismissed.get(key) ?? 0) > now) continue;
    const end = Date.parse(endsAt(item) ?? '');
    if (Number.isFinite(end) && end <= now) continue;
    if (item.kind === 'request' && item.request_id === openPanel) continue;
    if (onChat && item.conversation_id === onChat) {
      // Its chat is open: the chat asks. Seen once the person can look at it.
      if (attended && item.kind !== 'request') seen.push(key);
      continue;
    }
    shown.push(item);
  }
  shown.sort(newestFirst);

  const seenKey = seen.join(' ');
  useEffect(() => {
    if (seenKey) dispatch(dismissWaiting(seenKey.split(' ')));
  }, [seenKey, dispatch]);

  if (shown.length === 0) return null;

  const workspaceName = (item: WaitingItem) => {
    const id = item.workspace?.id ?? null;
    if (!id) return t('workspace.switcher.personal');
    return workspaces.find((row) => row.id === id)?.name || item.workspace.name;
  };

  const title = (item: WaitingItem): string => {
    if (item.kind === 'request')
      return item.title || t('personRequests.request');
    if (item.kind === 'question') return t('activity.now.waitingForAnswer');
    return approvalTitle(t, item.tools, i18n.language);
  };

  const source = (item: WaitingItem): string =>
    item.kind === 'request'
      ? item.source?.name ||
        requestOrigin(t, {
          trigger: item.trigger,
          source: item.source ?? undefined,
        })
      : item.conversation_name || item.agent_name || '';

  const meta = (item: WaitingItem) => {
    const workspace = workspaceName(item);
    const from = source(item);
    return from
      ? t('notifications.waitingMeta', {
          ...NO_ESCAPE,
          workspace,
          source: from,
        })
      : workspace;
  };

  const kindLabel = (item: WaitingItem) =>
    item.kind === 'request'
      ? t('personRequests.request')
      : item.kind === 'approval'
        ? t('activity.now.approval')
        : t('activity.now.question');

  const review = (item: WaitingItem) => {
    const path =
      item.kind === 'request'
        ? requestPath(item.request_id)
        : `/c/${encodeURIComponent(item.conversation_id)}`;
    // A chat opened is seen; a request stays until it is answered.
    if (item.kind !== 'request') dispatch(dismissWaiting([dismissKey(item)]));
    const target = item.workspace?.id ?? PERSONAL_WORKSPACE;
    if (target === currentWorkspace) {
      navigate(path);
      return;
    }
    // Go there first; the layout switches once the page has rendered, and a
    // `link` switch keeps the page (the panel, the chat) instead of landing
    // on a list (`useWorkspaceLanding`).
    navigate(path, { state: switchOnArrival(target, 'link') });
    dispatch(
      showActionToast({
        variant: 'info',
        message: t('workspace.notices.switched', {
          ...NO_ESCAPE,
          name: workspaceName(item),
        }),
      }),
    );
  };

  return (
    <Toast data-testid="waiting-toast">
      <ToastHeader variant="warning">
        <ToastTitle>{t('activity.marks.needsYou')}</ToastTitle>
        <ToastActions>
          <Button
            type="button"
            variant="ghost-muted"
            size="icon-sm"
            onClick={() => dispatch(dismissWaiting(shown.map(dismissKey)))}
            aria-label={t('notifications.dismiss')}
          >
            <X />
          </Button>
        </ToastActions>
      </ToastHeader>
      <ToastContent scrollable={shown.length > SCROLL_AFTER}>
        {shown.map((item, index) => {
          const labelId = `${idBase}-${index}`;
          const label = title(item);
          return (
            <ToastItem
              key={item.id}
              wrap
              data-kind={item.kind}
              icon={<ToastStatus status="warning" label={kindLabel(item)} />}
              label={<span id={labelId}>{label}</span>}
              meta={meta(item)}
            >
              <Button
                type="button"
                size="xs"
                shape="pill"
                aria-describedby={labelId}
                onClick={() => review(item)}
              >
                {t('activity.now.review')}
              </Button>
            </ToastItem>
          );
        })}
      </ToastContent>
      {more > 0 && (
        // The rows stop at the newest 50 requests and 50 paused chats (approvals
        // and questions together); Activity lists the rest.
        <ToastFooter>
          <Button variant="link" size="text" asChild>
            <Link to={ACTIVITY_ROOT}>
              {t('notifications.waitingMore', {
                count: more,
                formatted: formatCount(more),
              })}
            </Link>
          </Button>
        </ToastFooter>
      )}
    </Toast>
  );
}
