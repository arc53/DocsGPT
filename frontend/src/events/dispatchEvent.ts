import { REQUEST_EVENTS } from '../personRequests/types';
import type { AppDispatch } from '../store';
import {
  sseEventReceived,
  sseLastEventIdReset,
  type SSEEvent,
} from '../notifications/notificationsSlice';

// Envelope types this build knows about. Hitting an unknown type means
// the backend published something the frontend hasn't been taught yet
// — worth a single debug line so it's visible in devtools without
// drowning the console in known per-progress traffic.
const KNOWN_TYPES: ReadonlySet<string> = new Set([
  'backlog.truncated',
  'source.ingest.queued',
  'source.ingest.progress',
  'source.ingest.completed',
  'source.ingest.failed',
  'attachment.queued',
  'attachment.progress',
  'attachment.completed',
  'attachment.failed',
  'mcp.oauth.awaiting_redirect',
  'mcp.oauth.in_progress',
  'mcp.oauth.completed',
  'mcp.oauth.failed',
  // A chat turn paused for a tool approval, and the pause over (decided,
  // moved past, expired); consumed by waitingSlice (the "Waiting for you"
  // toast), activitySlice and the open chat.
  'tool.approval.required',
  'tool.approval.cleared',
  // Scheduler envelopes (scheduler_worker.py); consumed by schedulesSlice.
  'schedule.run.completed',
  'schedule.run.failed',
  // A run refused for its payer after it was announced as started.
  'schedule.run.skipped',
  'schedule.autopaused',
  // Revoke a stale schedule.autopaused / surface a once-schedule finish.
  'schedule.resumed',
  'schedule.cancelled',
  'schedule.completed',
  'schedule.message.appended',
  // Team-sharing notifications (teams/routes.py); consumed by
  // TeamNotificationToast via selectRecentEvents.
  'team.member_added',
  'resource.shared',
  // Someone else removed the caller from a team or changed their role
  // (teams/routes.py); workspaceListener reloads the workspace list.
  'team.membership_changed',
  // GraphRAG extraction progress (worker.py); consumed by graphBuildSlice.
  'graph.extract.progress',
  'graph.extract.completed',
  'graph.extract.failed',
  // A connection's sign-in stopped working (connectors/service.py);
  // consumed by ConnectionHealthToast via selectRecentEvents.
  'connection.reconnect_needed',
  // A monitor checked, woke the agent, paused or ended; consumed by monitorsSlice.
  'monitor.updated',
  // Background jobs and notifications (docsgpt/background, docsgpt/notifications);
  // consumed by backgroundJobs/ and the conversation listener.
  'job.updated',
  // An agent's automatic memory update was queued, started or ended
  // (docsgpt/memory/events.py); consumed by activitySlice (Now, History).
  'memory.updated',
  'conversation.continued',
  // A listed chat got its generated title; consumed by the conversation listener.
  'conversation.renamed',
  'notification.created',
  // A chat answer started or ended, a scheduled run started, a webhook run
  // started or ended (docsgpt/activity), a workflow run started a step
  // (workflow_agent.py); consumed by activitySlice.
  'message.started',
  'message.finished',
  'schedule.run.started',
  'activity.updated',
  'workflow.run.step',
  // A run started from a chat ended at its Ask a Person step without going
  // on (person_requests/resume.py); consumed by conversationSlice.
  'conversation.request_ended',
  // A run asked people for an answer, and it was answered, expired or was
  // cancelled (docsgpt/person_requests/notices.py); consumed by activitySlice
  // (Now, History), an open request's panel (usePersonRequest) and
  // waitingSlice (the "Waiting for you" toast, the switcher's marks).
  ...REQUEST_EVENTS,
]);

/**
 * Single fan-out point for inbound SSE envelopes. Always dispatches
 * ``sseEventReceived`` so any slice can ``extraReducers``-listen
 * (uploadSlice does this for source-ingest events), then handles the
 * small set of envelope-types that need centralised side effects (e.g.
 * ``backlog.truncated``).
 */
export function dispatchSSEEvent(
  envelope: SSEEvent,
  dispatch: AppDispatch,
): void {
  if (!KNOWN_TYPES.has(envelope.type)) {
    console.debug('[dispatchSSEEvent] unknown envelope type', envelope.type);
  }

  switch (envelope.type) {
    case 'backlog.truncated':
      // Backlog window slid past the client's Last-Event-ID. Drop the
      // cursor so the next reconnect doesn't try to resume past the
      // retained window. Slices that care about full-state freshness
      // can subscribe to ``sseEventReceived`` and refetch.
      dispatch(sseLastEventIdReset());
      break;
    default:
      // No central side effect; rely on slice-level extraReducers.
      break;
  }

  dispatch(sseEventReceived(envelope));
}
