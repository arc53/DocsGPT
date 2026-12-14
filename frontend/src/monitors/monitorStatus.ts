import type { StatusLevel } from '@/components/ui/status-level';
import type { MonitorStatus } from './types';

export type LinkState = 'active' | 'paused' | 'pending' | 'decided' | 'ended';

type Status = { level: StatusLevel; reasonKey?: string };

/** The list and chat share the same severity. Unknown pauses keep their raw reason. */
export function monitorStatus(
  status: MonitorStatus | LinkState,
  kind?: string | null,
): Status {
  switch (status) {
    case 'active':
    case 'decided':
      return { level: 'success' };
    case 'pending':
      return { level: 'progress' };
    case 'paused': {
      switch (kind) {
        case 'user':
          return { level: 'neutral', reasonKey: 'monitors.paused.user' };
        case 'budget':
          return { level: 'warning', reasonKey: 'monitors.paused.budget' };
        case 'errors':
        case 'unreachable':
        case 'breaker':
        case 'revoked':
          return { level: 'danger', reasonKey: `monitors.paused.${kind}` };
        default:
          return { level: 'danger' };
      }
    }
    default:
      return { level: 'neutral' };
  }
}
