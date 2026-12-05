import { UserCheck } from 'lucide-react';

import { Avatar } from '@/components/ui/avatar';

/**
 * A request's leading tile, as Needs you draws its row (and a tool
 * approval's): the warning icon tile when it waits on the person looking,
 * the muted one when it waits on someone else.
 *
 * Args:
 *   tone: `warning` (the default) or `muted`.
 */
export default function RequestTile({
  tone = 'warning',
}: {
  tone?: 'warning' | 'muted';
}) {
  return (
    <Avatar
      variant={tone === 'muted' ? 'icon' : 'warning'}
      size="sm"
      shape="square"
    >
      <UserCheck aria-hidden className="size-4" />
    </Avatar>
  );
}
