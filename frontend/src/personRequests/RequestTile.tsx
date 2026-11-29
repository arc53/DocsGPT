import { UserCheck } from 'lucide-react';

import { Avatar } from '@/components/ui/avatar';

/**
 * A request's leading tile, as Needs you draws its row: the warning tile
 * when it waits on the person looking, the muted one when it waits on
 * someone else.
 *
 * Args:
 *   tone: `warning` (the default) or `muted`.
 */
export default function RequestTile({
  tone = 'warning',
}: {
  tone?: 'warning' | 'muted';
}) {
  if (tone === 'muted') {
    return (
      <Avatar variant="icon" size="sm" shape="square">
        <UserCheck aria-hidden className="size-4" />
      </Avatar>
    );
  }
  return (
    <span className="bg-warning/10 text-warning grid size-8 shrink-0 place-items-center rounded-md">
      <UserCheck aria-hidden className="size-4" />
    </span>
  );
}
